"""Run fixed topics against the real model and append the scores to results.jsonl.

    uv run python -m evals.run                      the Pydantic AI pipeline
    PYTHONPATH=.. uv run python -m evals.run adk    the original ADK agent
    uv run python -m evals.run --judge <run id>     review a run's saved articles
    uv run python -m evals.run --report             summarise every run so far

Each run saves its articles under evals/outputs/<run id>/<system>/. Most
numbers are computed from the article and the usage counters. The one
exception is `--judge`: it runs the pipeline's own Reviewer over the saved
articles of any system and records the issues it finds in judged.jsonl. That
Reviewer already edited the Pydantic articles, so it is a biased judge of
them; compare runs of the same system over time more than systems.
"""

import argparse
import asyncio
import json
import os
import re
import subprocess
import time
import uuid
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from style_gate import check_style

ROOT = Path(__file__).parent
RESULTS = ROOT / "results.jsonl"
JUDGED = ROOT / "judged.jsonl"
OUTPUTS = ROOT / "outputs"

TOPICS = [
    "Idempotency keys for payment APIs",
    "Token bucket rate limiting",
    "Retries with exponential backoff and jitter",
    "Database connection pooling",
    "Feature flags in continuous delivery",
]


@dataclass
class Result:
    system: str
    topic: str
    ok: bool = False
    error: str = ""
    seconds: float = 0.0
    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    words: int = 0
    sections: int = 0
    code_blocks: int = 0
    style_findings: int = 0
    review_issues: int = 0
    warnings: list[str] = field(default_factory=list)


def slug(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")


def score(result: Result, article: str) -> Result:
    result.words = len(re.sub(r"```.*?```", "", article, flags=re.S).split())
    result.sections = len(re.findall(r"^## ", article, flags=re.M))
    result.code_blocks = len(re.findall(r"^```\w", article, flags=re.M))
    result.style_findings = len(check_style(article))
    return result


def run_pydantic(topic: str) -> tuple[Result, str]:
    from backend import Session, make_agent, run_turn

    turn = run_turn(make_agent(), f"Write a full blog post about {topic}.", Session())
    result = Result(
        "pydantic",
        topic,
        ok=not turn.error and turn.output.startswith("# "),
        error=turn.error,
        seconds=turn.seconds,
        requests=turn.requests,
        input_tokens=turn.input_tokens,
        output_tokens=turn.output_tokens,
        warnings=turn.warnings,
        review_issues=sum(
            len(json.loads(step.result))
            for step in turn.steps
            if step.agent == "Reviewer" and step.title == "review" and step.meta != "unverified"
        ),
    )
    return score(result, turn.output), turn.output


@contextmanager
def counting_gemini_calls(usage: dict):
    from google.adk.models.google_llm import Gemini

    original = Gemini.generate_content_async

    async def counted(self, llm_request, stream=False):
        async for response in original(self, llm_request, stream):
            if not response.partial:
                usage["requests"] += 1
                meta = response.usage_metadata
                if meta:
                    usage["input_tokens"] += meta.prompt_token_count or 0
                    usage["output_tokens"] += meta.candidates_token_count or 0
            yield response

    Gemini.generate_content_async = counted
    try:
        yield
    finally:
        Gemini.generate_content_async = original


async def adk_reply(topic: str) -> str:
    from agents.agent import root_agent
    from google.adk.runners import InMemoryRunner
    from google.genai import types

    runner = InMemoryRunner(agent=root_agent, app_name="eval")
    session = await runner.session_service.create_session(app_name="eval", user_id="eval")
    message = types.Content(role="user", parts=[types.Part(text=topic)])
    texts = []
    async for event in runner.run_async(
        user_id="eval", session_id=session.id, new_message=message
    ):
        if event.author == root_agent.name and event.content and not event.partial:
            texts.extend(p.text for p in event.content.parts if p.text)
    return "\n\n".join(texts)


def run_adk(topic: str) -> tuple[Result, str]:
    from google.genai.errors import APIError

    usage = defaultdict(int)
    result = Result("adk", topic)
    start = time.perf_counter()
    reply = ""
    with counting_gemini_calls(usage):
        try:
            reply = asyncio.run(adk_reply(topic))
        except (APIError, RuntimeError, ValueError) as error:
            result.error = f"{type(error).__name__}: {error}"
    result.seconds = time.perf_counter() - start
    result.requests = usage["requests"]
    result.input_tokens = usage["input_tokens"]
    result.output_tokens = usage["output_tokens"]
    article = reply.split("\n## Alternate titles")[0].strip()
    if "WRITER FAILED" in reply:
        result.error = reply.strip()
    result.ok = not result.error and article.startswith("# ")
    return score(result, article), reply


SYSTEMS = {"pydantic": run_pydantic, "adk": run_adk}


def commit() -> str:
    sha = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, cwd=ROOT
    ).stdout.strip()
    dirty = subprocess.run(
        ["git", "status", "--porcelain", "--untracked-files=no"],
        capture_output=True,
        text=True,
        cwd=ROOT,
    ).stdout.strip()
    return f"{sha}{'+dirty' if dirty else ''}"


def run(system: str, topics: list[str]) -> None:
    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:4]
    folder = OUTPUTS / run_id / system
    folder.mkdir(parents=True)
    header = {
        "run": run_id,
        "date": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "commit": commit(),
        "model": os.getenv("MODEL", ""),
    }
    for topic in topics:
        result, output = SYSTEMS[system](topic)
        (folder / f"{slug(topic)}.md").write_text(output)
        with RESULTS.open("a") as file:
            file.write(json.dumps({**header, **asdict(result)}) + "\n")
        status = "ok" if result.ok else f"FAILED {result.error[:80]}"
        print(
            f"{topic:48} {result.requests:3} req {result.seconds:6.1f} s "
            f"{result.style_findings:2} findings  {status}"
        )
    report(run_id)


def split_parts(article: str):
    from checker import CheckedPart

    chunks = re.split(r"^## (.+)$", article, flags=re.M)
    opening = re.sub(r"^# .*$", "", chunks[0], count=1, flags=re.M).strip()
    parts = [CheckedPart("Opening", opening, [])]
    for heading, body in zip(chunks[1::2], chunks[2::2]):
        parts.append(CheckedPart(heading.strip(), body.strip(), []))
    return parts


async def judge_article(reviewer, article: str) -> list[dict]:
    from reviewer import ReviewInput, review_prompt

    review = ReviewInput(split_parts(article))
    result = await reviewer.run(review_prompt(review), deps=review)
    return [issue.model_dump() for issue in result.output.issues]


def judge(run_id: str) -> None:
    from backend import make_model
    from reviewer import make_reviewer
    from pydantic_ai.exceptions import UnexpectedModelBehavior

    reviewer = make_reviewer(make_model())
    for path in sorted((OUTPUTS / run_id).glob("*/*.md")):
        article = path.read_text().split("\n## Alternate titles")[0].strip()
        if not article.startswith("# "):
            continue
        try:
            issues = asyncio.run(judge_article(reviewer, article))
        except UnexpectedModelBehavior as error:
            print(f"{path.parent.name:9} {path.stem:48} could not judge: {error}")
            continue
        row = {"run": run_id, "system": path.parent.name, "topic": path.stem, "issues": issues}
        with JUDGED.open("a") as file:
            file.write(json.dumps(row) + "\n")
        kinds = ", ".join(sorted({i["kind"] for i in issues})) or "none"
        print(f"{path.parent.name:9} {path.stem:48} {len(issues)} issues ({kinds})")


def judged_counts() -> dict:
    counts = defaultdict(list)
    if JUDGED.exists():
        for line in JUDGED.read_text().splitlines():
            row = json.loads(line)
            counts[(row["run"], row["system"])].append(len(row["issues"]))
    return counts


def mean(rows: list[dict], value) -> float:
    return sum(value(r) for r in rows) / len(rows)


def judge_column(counts: list[int] | None) -> str:
    return f"{sum(counts) / len(counts):5.1f}" if counts else f"{'-':>5}"


def report(only_run: str | None = None) -> None:
    rows = [json.loads(line) for line in RESULTS.read_text().splitlines()]
    groups = defaultdict(list)
    for row in rows:
        if only_run is None or row["run"] == only_run:
            groups[(row["run"], row["system"], row["commit"])].append(row)
    judged = judged_counts()
    print(
        f"\n{'run':24} {'system':9} {'commit':14} {'ok':>5} {'req':>5} {'sec':>6} "
        f"{'tokens':>8} {'words':>6} {'style':>5} {'warn':>5} {'fixed':>5} {'judge':>5}"
    )
    for (run_id, system, sha), group in groups.items():
        n = len(group)
        tokens = mean(group, lambda r: r["input_tokens"] + r["output_tokens"])
        print(
            f"{run_id:24} {system:9} {sha:14} {sum(r['ok'] for r in group):>2}/{n:<2} "
            f"{mean(group, lambda r: r['requests']):5.1f} "
            f"{mean(group, lambda r: r['seconds']):6.1f} {tokens:8.0f} "
            f"{mean(group, lambda r: r['words']):6.0f} "
            f"{mean(group, lambda r: r['style_findings']):5.1f} "
            f"{mean(group, lambda r: len(r['warnings'])):5.1f} "
            f"{mean(group, lambda r: r.get('review_issues', 0)):5.1f} "
            f"{judge_column(judged.get((run_id, system)))}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("system", nargs="?", default="pydantic", choices=SYSTEMS)
    parser.add_argument("--topics", type=int, default=len(TOPICS))
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--judge", metavar="RUN")
    args = parser.parse_args()
    if args.report:
        report()
    elif args.judge:
        judge(args.judge)
    else:
        run(args.system, TOPICS[: args.topics])


if __name__ == "__main__":
    main()
