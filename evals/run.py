"""Run fixed topics against the real model and record what each run cost.

    uv run python -m evals.run             run the pipeline on every topic
    uv run python -m evals.run --topics 2  only the first two topics
    uv run python -m evals.run --report    compare every run so far

Each run appends requests, seconds and tokens per topic to results.jsonl and
saves the article at evals/outputs/<topic>/<run id>-<system>.md, so every
version of a topic sits side by side for reading. The outline it was written
from is saved next to it as .outline.md. Quality is judged by reading them.

The `adk` rows are the original Google ADK agent, run at commit 6686f06
before it was removed. The `adk-tutorial` rows are the tutorial agent this
project started from (INITIAL_ADK_TUTORIAL_VERSION.md), run once with
google-adk. Its loops have no exit, so it always makes 15 requests, and its
writer's later iterations overwrite the article; two of its five replies
contain no article.
"""

import argparse
import json
import os
import re
import subprocess
import uuid
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

ROOT = Path(__file__).parent
RESULTS = ROOT / "results.jsonl"
OUTPUTS = ROOT / "outputs"
SYSTEM = "pydantic"

PRICES = {
    "gemini-3.5-flash-lite": (0.30, 2.50),
    "gemini-4-neon": (3.00, 15.00),
}
"""Paid-tier dollars per million input and output tokens, thinking billed as output (2026-12-31)."""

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
    ok: bool
    error: str
    seconds: float
    requests: int
    input_tokens: int
    output_tokens: int
    usage_by_model: dict


def slug(topic: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", topic.lower()).strip("-")


def run_topic(topic: str) -> tuple[Result, str, str]:
    from backend import Session, make_agent, run_turn
    from planner import to_markdown

    session = Session()
    turn = run_turn(make_agent(), f"Write a full blog post about {topic}.", session)
    result = Result(
        SYSTEM,
        topic,
        ok=not turn.error and turn.output.startswith("# "),
        error=turn.error,
        seconds=round(turn.seconds, 2),
        requests=turn.requests,
        input_tokens=turn.input_tokens,
        output_tokens=turn.output_tokens,
        usage_by_model=turn.usage_by_model,
    )
    outline = to_markdown(session.outline) if session.outline else ""
    return result, turn.output or turn.error, outline


def commit() -> str:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], capture_output=True, text=True, cwd=ROOT).stdout.strip()

    dirty = git("status", "--porcelain", "--untracked-files=no")
    return git("rev-parse", "--short", "HEAD") + ("+dirty" if dirty else "")


def run(topics: list[str]) -> None:
    now = datetime.now(timezone.utc)
    run_id = now.strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:4]
    header = {
        "run": run_id,
        "date": now.isoformat(timespec="seconds"),
        "commit": commit(),
        "model": os.getenv("MODEL", ""),
        "writer_model": os.getenv("WRITER_MODEL") or os.getenv("MODEL", ""),
        "reviewer_model": os.getenv("REVIEWER_MODEL") or os.getenv("MODEL", ""),
    }
    for topic in topics:
        result, output, outline = run_topic(topic)
        path = OUTPUTS / slug(topic) / f"{run_id}-{SYSTEM}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output)
        if outline:
            path.with_suffix(".outline.md").write_text(outline)
        with RESULTS.open("a") as file:
            file.write(json.dumps({**header, **asdict(result)}) + "\n")
        status = "ok" if result.ok else f"FAILED {result.error[:80]}"
        print(
            f"{topic:48} {result.requests:3} req {result.seconds:6.1f} s "
            f"{result.input_tokens + result.output_tokens:7} tokens  {status}"
        )
    print(f"\nArticles: {OUTPUTS}/<topic>/{run_id}-{SYSTEM}.md")
    report(run_id)


def mean(rows: list[dict], key: str) -> float:
    return sum(r[key] for r in rows) / len(rows)


def cost(row: dict) -> float | None:
    """Dollars for one post, from its usage per model, or None when a price is unknown."""
    usage = row.get("usage_by_model")
    if usage is None and row.get("writer_model", row["model"]) == row.get("reviewer_model", row["model"]):
        usage = {row["model"]: row}
    total = 0.0
    for model, used in (usage or {}).items():
        if model not in PRICES:
            return None
        price_in, price_out = PRICES[model]
        total += used["input_tokens"] * price_in / 1e6 + used["output_tokens"] * price_out / 1e6
    return total if usage else None


def report(only_run: str | None = None) -> None:
    groups = defaultdict(list)
    for line in RESULTS.read_text().splitlines():
        row = json.loads(line)
        if only_run is None or row["run"] == only_run:
            models = [row["model"], row.get("writer_model"), row.get("reviewer_model")]
            label = "/".join(m.removeprefix("gemini-") for m in models if m) or "-"
            groups[(row["run"], row["system"], row["commit"], label)].append(row)
    print(
        f"\n{'run':24} {'system':12} {'commit':14} {'model/writer/reviewer':40} {'ok':>5} "
        f"{'req':>5} {'sec':>6} {'in tok':>8} {'out tok':>8} {'$/post':>8}"
    )
    for (run_id, system, sha, label), rows in groups.items():
        costs = [cost(r) for r in rows]
        price = f"{sum(costs) / len(costs):8.4f}" if None not in costs else f"{'-':>8}"
        print(
            f"{run_id:24} {system:12} {sha:14} {label:40} {sum(r['ok'] for r in rows):>2}/{len(rows):<2} "
            f"{mean(rows, 'requests'):5.1f} {mean(rows, 'seconds'):6.1f} "
            f"{mean(rows, 'input_tokens'):8.0f} {mean(rows, 'output_tokens'):8.0f} {price}"
        )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--topics", type=int, default=len(TOPICS))
    parser.add_argument("--report", action="store_true")
    args = parser.parse_args()
    if args.report:
        report()
    else:
        run(TOPICS[: args.topics])


if __name__ == "__main__":
    main()
