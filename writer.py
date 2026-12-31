"""Section writer: drafts an article one part at a time from an Outline.

Python adds the title and headings.

1. Draft: every part is written concurrently from the plan and its points.
2. Style: the style gate checks each part. Each flagged paragraph alone goes
   to the Editor and is replaced, up to MAX_STYLE_ROUNDS times.
3. Review: one Reviewer call reads the whole article for repetition and
   contradictions between parts and for claims it cannot back up. Each
   quoted paragraph goes to the Editor, then through the style gate again.
4. Coverage: one Checker call confirms every point of every part with a quoted
   sentence from that part. Parts with missing points are rewritten from their
   current text and style-checked again, up to MAX_CONTENT_ROUNDS times.

Whatever is still wrong after that is reported in `Article.warnings`.
"""

import asyncio
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from pydantic_ai import Agent
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.usage import RunUsage, UsageLimits

from checker import CheckedPart, CoverageInput, checklist_prompt, make_checker
from editor import edit_prompt, findings_by_block, make_editor, split_blocks
from planner import Outline, to_markdown
from reviewer import Issue, ReviewInput, make_reviewer, quoted_block, review_prompt
from style_gate import AI_ISMS, MIN_PARAGRAPH_WORDS, StyleFinding, check_style
from tracing import Lane, Step, to_json, traced_run

MAX_CONTENT_ROUNDS = 2
MAX_STYLE_ROUNDS = 2
PIPELINE_LIMITS = UsageLimits(request_limit=200)

INSTRUCTIONS = f"""
You write one part of a technical blog post for software engineers. You are
given the plan of the whole post, which part to write, and the points that
part must cover.

CASE A: you are asked to write the opening.
  Write one or two paragraphs that open the post from the plan's intro. Start
  from the concrete problem; do not list what the post will cover.

CASE B: you are asked to write a main section.
  Cover every listed point, in order, as connected prose. Do not repeat what
  other sections cover and do not summarise the post.

CASE C: you are asked to write the conclusion.
  Close the post from the listed points in one or two paragraphs without
  restating every section.

CASE D: you are told some points are missing from your part.
  Add them where they fit and keep the rest of the part as it is. Return the
  whole part.

Rules for every part:
- Output only the part's body in Markdown. Never write headings; the title
  and section headings are added for you.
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
- Include a fenced code block only when your task asks for one. Inline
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


def brief(outline: Outline, parts: list[Part], index: int) -> str:
    part = parts[index]
    if part.kind == "opening":
        task = f'Write the opening. It comes before "## {parts[1].heading}".'
    elif part.kind == "conclusion":
        task = f'Write the conclusion. It comes after "## {parts[index - 1].heading}".'
    else:
        before = parts[index - 1].label
        after = parts[index + 1].label
        task = (
            f'Write the section "## {part.heading}". '
            f'It comes after "{before}" and before "{after}".'
        )
    if part.code:
        task += " Include one short, realistic code snippet where it shows what prose cannot."
    else:
        task += " Do not include a code block."
    points = "\n".join(f"- {p}" for p in part.points)
    return f"Plan of the post:\n\n{to_markdown(outline)}\n{task}\n\nPoints to cover:\n{points}\n"


def repair_brief(outline: Outline, parts: list[Part], index: int, body: str, missing: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in missing)
    return (
        f"{brief(outline, parts, index)}\nYour part as it stands:\n\n{body}\n\n"
        "The coverage check found these points missing from your part. Add "
        f"them where they fit, keep the rest, and return the whole part.\n\n{listed}\n"
    )


def heading_findings(body: str) -> list[StyleFinding]:
    return [
        StyleFinding("heading", start, text.splitlines()[0])
        for start, text in split_blocks(body)
        if text.lstrip().startswith("#")
    ]


def findings_for(body: str) -> list[StyleFinding]:
    return sorted(heading_findings(body) + check_style(body), key=lambda f: f.line)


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
    result = await team.run(team.editor, edit_prompt(blocks, index, findings), lane)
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


async def write_part(
    team: Team,
    outline: Outline,
    parts: list[Part],
    index: int,
    lane: Lane,
    current: PartResult | None = None,
    missing: list[str] = (),
) -> PartResult:
    part = parts[index]
    if current is None:
        title, prompt = part.label, brief(outline, parts, index)
    else:
        title = f"{part.label} · adding {plural(len(missing), 'point')}"
        prompt = repair_brief(outline, parts, index, current.body, missing)
    stage = lane.add(Step("stage", "Writer", title, running=True))
    result = await team.run(team.writer, prompt, lane)
    body, findings = await fix_style(team, result.output.strip(), lane)
    outcome = PartResult(part, body, findings)
    stage.failed = bool(outcome.problems)
    stage.meta = " · ".join(outcome.problems) or "passed"
    stage.running = False
    return outcome


def assemble(outline: Outline, results: list[PartResult]) -> str:
    blocks = [f"# {outline.title}"]
    for result in results:
        if result.part.kind != "opening":
            blocks.append(f"## {result.part.heading}")
        blocks.append(result.body)
    return "\n\n".join(blocks) + "\n"


async def write_parts(team: Team, outline: Outline, lane: Lane, jobs: dict[int, tuple]) -> dict:
    """Write the parts in `jobs` (index -> (current, missing)) concurrently, each in its own lane."""
    parts = parts_of(outline)
    lanes = {index: lane.lane() for index in jobs}
    written = await gather_all(
        write_part(team, outline, parts, index, lanes[index], *job) for index, job in jobs.items()
    )
    return dict(zip(jobs, written))


async def write_article(team: Team, outline: Outline, lane: Lane) -> Article:
    """Write every part, review the whole article once, then check coverage once."""
    parts = parts_of(outline)
    written = await write_parts(team, outline, lane, {i: () for i in range(len(parts))})
    results = [written[i] for i in range(len(parts))]

    issues = await review_article(team, results, lane)
    by_part: dict[int, list[Issue]] = {}
    for issue in issues or []:
        by_part.setdefault(issue.part - 1, []).append(issue)
    lanes = {index: lane.lane() for index in by_part}
    fixed = await gather_all(
        fix_issues(team, results[index], found, lanes[index]) for index, found in by_part.items()
    )
    for index, result in zip(by_part, fixed):
        results[index] = result

    missing = await check_coverage(team, results, lane)
    for _ in range(MAX_CONTENT_ROUNDS):
        if not missing or not any(missing):
            break
        jobs = {i: (results[i], points) for i, points in enumerate(missing) if points}
        for index, result in (await write_parts(team, outline, lane, jobs)).items():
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


def make_writer(model) -> Agent[None, str]:
    return Agent(model, name="Writer", instructions=INSTRUCTIONS)


def make_team(model) -> Team:
    return Team(make_writer(model), make_checker(model), make_editor(model), make_reviewer(model))
