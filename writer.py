"""Article writer: drafts the whole post in one call, then repairs it in parts.

One Writer sees the whole plan and writes every section, so the post builds on
itself. Python splits the draft at the plan's headings and adds the title.

1. Draft: one Writer call. A draft whose headings differ from the plan is sent
   back as a retry.
2. Style: the style gate checks each part, and Python and JSON snippets must
   parse. Each flagged paragraph or code block alone goes to the Editor and is
   replaced, up to MAX_STYLE_ROUNDS times.
3. Review: one Reviewer call reads the whole article for wrong claims, buggy
   code, contradictions and claims it cannot back up. Each quoted paragraph
   or code block goes to the Editor, then through the style gate again.
4. Coverage: one Checker call confirms every point of every part with a quoted
   sentence from that part. A part with missing points is rewritten on its own,
   with the whole article as context, up to MAX_CONTENT_ROUNDS times.

Whatever is still wrong after that is reported in `Article.warnings`.
"""

import ast
import asyncio
import json
import textwrap
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from pydantic_ai import Agent, ModelRetry, RunContext
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.usage import RunUsage, UsageLimits

from checker import CheckedPart, CoverageInput, checklist_prompt, make_checker
from editor import (
    FENCE,
    EditTarget,
    edit_prompt,
    findings_by_block,
    is_code_block,
    make_editor,
    split_blocks,
)
from planner import MAX_CODE_SECTIONS, Outline, to_markdown
from reviewer import Issue, ReviewInput, make_reviewer, quoted_block, review_prompt
from style_gate import AI_ISMS, MIN_PARAGRAPH_WORDS, StyleFinding, check_style
from tracing import Lane, Step, to_json, traced_run

MAX_CONTENT_ROUNDS = 2
MAX_STYLE_ROUNDS = 2
MAX_DRAFT_RETRIES = 2
PIPELINE_LIMITS = UsageLimits(request_limit=200)

INSTRUCTIONS = f"""
You write technical blog posts for software engineers from a plan.

CASE A: you are asked to write the post.
  Write the whole post in Markdown, in this order:
  - The opening: one or two paragraphs from the plan's intro, with no heading.
    Start from the concrete problem; do not list what the post will cover.
  - Every section under its exact "## " heading from the plan, in the plan's
    order. Give each point of the section its own paragraph, in order: state
    it in your own words, say why it matters, and show it with an example, a
    failure case or a trade-off. A section usually runs 150 to 250 words.
  - "## Conclusion": one or two paragraphs from the conclusion points, without
    restating every section.
  Each section builds on the ones before it. Explain an idea once, where it
  first belongs, and afterwards use it without explaining it again.

CASE B: you are asked to rewrite one part because points are missing.
  Add the missing points where they fit and keep the rest of the part as it
  is. Return only that part's body, without its heading.

Rules for both cases:
- Use only the plan's "## " headings. Write no title line and no other
  headings; the title is added for you.
- Write prose paragraphs that explain and connect the points; do not copy
  them as bullets. Use a list only for short enumerations, at most 30 words
  per item.
- Every prose paragraph has at least {MIN_PARAGRAPH_WORDS} words. A one-line lead-in ending in
  ":" directly before a code block or list is fine.
- Be concrete: failure cases, trade-offs, worked examples, and widely used
  tools or APIs. Use a number only as an example you set up ("a bucket of 50
  tokens") or as a fixed part of a standard (HTTP 429). Never state versions,
  release dates, benchmark results, prices or statistics; you have no source
  for them.
- Code is optional. The plan marks sections where a code example may help.
  Add a short, realistic snippet there only if it shows what prose cannot,
  and skip it otherwise. Use at most {MAX_CODE_SECTIONS} code blocks in the post. Inline
  `identifiers` are always fine.
- No emoji, no em dash characters, no horizontal rules, and no paragraphs
  starting with "(1)", "Step 1:" or "**1.**".
- Never use these phrases: {", ".join(f'"{p}"' for p in AI_ISMS)}.
"""


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


@dataclass
class Team:
    writer: Agent
    checker: Agent
    editor: Agent
    reviewer: Agent
    usage: RunUsage = field(default_factory=RunUsage)

    def sharing(self, usage: RunUsage) -> "Team":
        return replace(self, usage=usage)

    def run(self, agent: Agent, prompt: str, lane: Lane, **kwargs):
        return traced_run(
            agent, prompt, lane, usage=self.usage, usage_limits=PIPELINE_LIMITS, **kwargs
        )


@dataclass
class Part:
    kind: Literal["opening", "section", "conclusion"]
    heading: str
    points: list[str]
    code: bool = False

    @property
    def label(self) -> str:
        return {"opening": "Opening", "conclusion": "Conclusion"}.get(self.kind, self.heading)


@dataclass
class PartResult:
    part: Part
    body: str = ""
    findings: list[StyleFinding] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    @property
    def problems(self) -> list[str]:
        problems = []
        if self.findings:
            problems.append(f"{plural(len(self.findings), 'style finding')} left")
        if self.missing:
            problems.append(f"{plural(len(self.missing), 'point')} not covered")
        return problems


@dataclass
class Article:
    markdown: str
    warnings: list[str]
    issues: list[Issue] = field(default_factory=list)


def parts_of(outline: Outline) -> list[Part]:
    return [
        Part("opening", "", [outline.intro]),
        *(Part("section", s.heading, s.points, s.code) for s in outline.sections),
        Part("conclusion", "Conclusion", outline.conclusion),
    ]


@dataclass
class Draft:
    """What the Writer was asked for: `headings` for a whole post, None for one part."""

    headings: list[str] | None = None


def split_article(text: str) -> tuple[list[str], list[str]]:
    """The "## " headings of a draft and the bodies around them, opening first.

    Lines inside code fences are never headings, and a leading "# " title is dropped.
    """
    headings: list[str] = []
    bodies: list[list[str]] = [[]]
    fence = None
    for line in text.strip().splitlines():
        match = FENCE.match(line)
        if match and fence is None:
            fence = match[1]
        elif match and match[1] == fence:
            fence = None
        elif fence is None and line.startswith("## "):
            headings.append(line[3:].strip())
            bodies.append([])
            continue
        elif fence is None and line.startswith("# ") and not headings and not any(bodies[0]):
            continue
        bodies[-1].append(line)
    return headings, ["\n".join(lines).strip() for lines in bodies]


def article_brief(outline: Outline) -> str:
    return f"Plan of the post:\n\n{to_markdown(outline)}\nWrite the post.\n"


def rewrite_brief(outline: Outline, results: list["PartResult"], index: int, missing: list[str]) -> str:
    part = results[index].part
    name = f'the section "## {part.heading}"' if part.kind == "section" else f"the {part.kind}"
    listed = "\n".join(f"- {p}" for p in missing)
    return (
        f"Plan of the post:\n\n{to_markdown(outline)}\n"
        f"The post as it stands:\n\n{assemble(outline, results)}\n"
        f"Rewrite {name}. The coverage check found these points missing from it. Add "
        f"them where they fit, keep the rest, and return only that part's body.\n\n{listed}\n"
    )


def heading_findings(body: str) -> list[StyleFinding]:
    return [
        StyleFinding("heading", start, text.splitlines()[0])
        for start, text in split_blocks(body)
        if text.lstrip().startswith("#")
    ]


def syntax_error(block: str) -> str | None:
    """Why a fenced Python or JSON block does not parse, or None."""
    lines = block.splitlines()
    language = lines[0].strip().lstrip("`~").strip().lower()
    code = textwrap.dedent("\n".join(lines[1:-1]))
    try:
        if language in ("python", "py"):
            compile(code, "<snippet>", "exec", ast.PyCF_ONLY_AST | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
        elif language == "json":
            json.loads(code)
    except SyntaxError as error:
        return f"Python does not parse: {error.msg} (line {error.lineno})"
    except json.JSONDecodeError as error:
        return f"JSON does not parse: {error.msg} (line {error.lineno})"
    return None


def code_findings(body: str) -> list[StyleFinding]:
    findings = []
    for start, text in split_blocks(body):
        error = syntax_error(text) if is_code_block(text) else None
        if error:
            findings.append(StyleFinding("code_syntax", start, error))
    return findings


def findings_for(body: str) -> list[StyleFinding]:
    found = heading_findings(body) + code_findings(body) + check_style(body)
    return sorted(found, key=lambda f: f.line)


async def gather_all(coroutines) -> list:
    """Run coroutines concurrently; on failure cancel the rest and raise the first error."""
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [group.create_task(c) for c in coroutines]
    except ExceptionGroup as group:
        raise group.exceptions[0]
    return [task.result() for task in tasks]


async def check_coverage(team: Team, results: list[PartResult], lane: Lane):
    """Missing points per part, or None when the Checker could not give a valid answer."""
    coverage = CoverageInput([CheckedPart(r.part.label, r.body, r.part.points) for r in results])
    try:
        result = await team.run(team.checker, checklist_prompt(coverage), lane, deps=coverage)
    except UnexpectedModelBehavior as error:
        lane.add(
            Step("check", "Checker", "coverage", result=str(error), meta="unverified", failed=True)
        )
        return None
    missing = [[] for _ in results]
    for check in result.output.points:
        if not check.covered:
            part, point = coverage.checklist[check.point - 1]
            missing[part].append(point)
    count = sum(map(len, missing))
    parts = sum(bool(m) for m in missing)
    lane.add(
        Step(
            "check",
            "Checker",
            "coverage",
            result=to_json([c.model_dump() for c in result.output.points]),
            meta="all points covered"
            if not count
            else f"{plural(count, 'point')} missing in {plural(parts, 'part')}",
            failed=bool(count),
        )
    )
    return missing


async def review_article(team: Team, results: list[PartResult], lane: Lane):
    """The Reviewer's issues, or None when it could not give a valid answer."""
    review = ReviewInput([CheckedPart(r.part.label, r.body, r.part.points) for r in results])
    try:
        result = await team.run(team.reviewer, review_prompt(review), lane, deps=review)
    except UnexpectedModelBehavior as error:
        lane.add(
            Step("check", "Reviewer", "review", result=str(error), meta="unverified", failed=True)
        )
        return None
    issues = result.output.issues
    lane.add(
        Step(
            "check",
            "Reviewer",
            "review",
            result=to_json([i.model_dump() for i in issues]),
            meta=plural(len(issues), "issue") if issues else "no issues",
            failed=bool(issues),
        )
    )
    return issues


async def fix_issues(team: Team, result: PartResult, issues: list[Issue], lane: Lane) -> PartResult:
    stage = lane.add(
        Step("stage", "Editor", f"{result.part.label} · {plural(len(issues), 'review issue')}", running=True)
    )
    blocks = split_blocks(result.body)
    targets: dict[int, list[StyleFinding]] = {}
    for issue in issues:
        index = quoted_block(result.body, issue.quote)
        finding = StyleFinding(issue.kind, blocks[index][0], f'"{issue.quote}" ({issue.reason})')
        targets.setdefault(index, []).append(finding)
    body = await edit_blocks(team, result.body, targets, lane)
    body, findings = await fix_style(team, body, lane)
    fixed = replace(result, body=body, findings=findings)
    stage.failed = bool(fixed.problems)
    stage.meta = " · ".join(fixed.problems) or "fixed"
    stage.running = False
    return fixed


def gate(body: str, lane: Lane) -> list[StyleFinding]:
    findings = findings_for(body)
    lane.add(
        Step(
            "check",
            "Style gate",
            "check_style",
            result=to_json([asdict(f) for f in findings]),
            meta="passed" if not findings else plural(len(findings), "finding"),
            failed=bool(findings),
        )
    )
    return findings


async def edit_block(team: Team, blocks, index: int, findings, lane: Lane) -> str:
    target = EditTarget(is_code_block(blocks[index][1]))
    result = await team.run(team.editor, edit_prompt(blocks, index, findings), lane, deps=target)
    return result.output


async def edit_blocks(team: Team, body: str, targets: dict, lane: Lane) -> str:
    """Replace each block index in `targets` with the Editor's fix for its findings."""
    blocks = split_blocks(body)
    ordered = sorted(targets.items())
    edit_lanes = [lane.lane() for _ in ordered]
    replacements = await gather_all(
        edit_block(team, blocks, index, findings, edit_lanes[n])
        for n, (index, findings) in enumerate(ordered)
    )
    texts = [text for _, text in blocks]
    for (index, _), replacement in zip(ordered, replacements):
        texts[index] = replacement
    return "\n\n".join(texts)


async def fix_style(team: Team, body: str, lane: Lane) -> tuple[str, list[StyleFinding]]:
    findings = gate(body, lane)
    for _ in range(MAX_STYLE_ROUNDS):
        if not findings:
            break
        body = await edit_blocks(team, body, findings_by_block(split_blocks(body), findings), lane)
        findings = gate(body, lane)
    return body, findings


async def draft_article(team: Team, outline: Outline, lane: Lane) -> list[PartResult]:
    parts = parts_of(outline)
    stage = lane.add(Step("stage", "Writer", "Draft", running=True))
    try:
        result = await team.run(
            team.writer,
            article_brief(outline),
            lane,
            deps=Draft([part.heading for part in parts[1:]]),
        )
    except UnexpectedModelBehavior:
        stage.failed, stage.meta, stage.running = True, "headings never matched the plan", False
        raise
    stage.meta, stage.running = plural(len(parts), "part"), False
    _, bodies = split_article(result.output)
    return [PartResult(part, body) for part, body in zip(parts, bodies)]


async def style_part(team: Team, result: PartResult, lane: Lane, title: str) -> PartResult:
    stage = lane.add(Step("stage", "Style gate", title, running=True))
    body, findings = await fix_style(team, result.body, lane)
    styled = replace(result, body=body, findings=findings)
    stage.failed = bool(styled.problems)
    stage.meta = " · ".join(styled.problems) or "passed"
    stage.running = False
    return styled


async def rewrite_part(
    team: Team, outline: Outline, results: list[PartResult], index: int, missing: list[str], lane: Lane
) -> PartResult:
    part = results[index].part
    title = f"{part.label} · adding {plural(len(missing), 'point')}"
    result = await team.run(
        team.writer, rewrite_brief(outline, results, index, missing), lane, deps=Draft()
    )
    return await style_part(team, PartResult(part, result.output.strip()), lane, title)


def assemble(outline: Outline, results: list[PartResult]) -> str:
    blocks = [f"# {outline.title}"]
    for result in results:
        if result.part.kind != "opening":
            blocks.append(f"## {result.part.heading}")
        blocks.append(result.body)
    return "\n\n".join(blocks) + "\n"


async def in_lanes(lane: Lane, jobs: dict) -> dict:
    """Run `jobs` (index -> function of a lane) concurrently, each in its own lane, in order."""
    lanes = {index: lane.lane() for index in jobs}
    done = await gather_all(job(lanes[index]) for index, job in jobs.items())
    return dict(zip(jobs, done))


async def write_article(team: Team, outline: Outline, lane: Lane) -> Article:
    """Draft the whole article once, then style, review and check it part by part."""
    results = await draft_article(team, outline, lane)
    styled = await in_lanes(
        lane,
        {
            i: lambda part_lane, r=r: style_part(team, r, part_lane, r.part.label)
            for i, r in enumerate(results)
        },
    )
    results = [styled[i] for i in range(len(results))]

    issues = await review_article(team, results, lane)
    by_part: dict[int, list[Issue]] = {}
    for issue in issues or []:
        by_part.setdefault(issue.part - 1, []).append(issue)
    fixed = await in_lanes(
        lane,
        {
            i: lambda part_lane, i=i, found=found: fix_issues(team, results[i], found, part_lane)
            for i, found in by_part.items()
        },
    )
    for index, result in fixed.items():
        results[index] = result

    missing = await check_coverage(team, results, lane)
    for _ in range(MAX_CONTENT_ROUNDS):
        if not missing or not any(missing):
            break
        current = list(results)
        rewritten = await in_lanes(
            lane,
            {
                i: lambda part_lane, i=i, points=points: rewrite_part(
                    team, outline, current, i, points, part_lane
                )
                for i, points in enumerate(missing)
                if points
            },
        )
        for index, result in rewritten.items():
            results[index] = result
        missing = await check_coverage(team, results, lane)

    for result, points in zip(results, missing or [[] for _ in results]):
        result.missing = points
    warnings = [f"{r.part.label}: {', '.join(r.problems)}" for r in results if r.problems]
    if issues is None:
        warnings.append("Review could not be completed")
    if missing is None:
        warnings.append("Coverage could not be verified")
    return Article(assemble(outline, results), warnings, issues or [])


def make_writer(model) -> Agent[Draft, str]:
    writer = Agent(
        model, name="Writer", instructions=INSTRUCTIONS, deps_type=Draft, retries=MAX_DRAFT_RETRIES
    )

    @writer.output_validator
    def headings_match_the_plan(ctx: RunContext[Draft], text: str) -> str:
        expected = ctx.deps.headings
        if expected is None:
            return text
        headings, bodies = split_article(text)
        listed = "\n".join(f"## {h}" for h in expected)
        if headings != expected:
            raise ModelRetry(
                f'Use exactly these "## " headings, in this order, and no others:\n{listed}'
            )
        empty = ["the opening", *(f'"## {h}"' for h in expected)]
        missing = [name for name, body in zip(empty, bodies) if not body]
        if missing:
            raise ModelRetry(f"These parts have no text: {', '.join(missing)}.")
        return text

    return writer


def make_team(model, writer_model=None, reviewer_model=None) -> Team:
    """Every agent on `model`, except the Writer and Reviewer when given their own models."""
    return Team(
        make_writer(writer_model or model),
        make_checker(model),
        make_editor(model),
        make_reviewer(reviewer_model or model),
    )
