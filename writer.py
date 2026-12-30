"""Section writer: drafts an article one part at a time from an Outline.

Python adds the title and headings. Each part, written concurrently, goes
through:

1. Draft: the Writer writes the part from the plan and its points.
2. Coverage: the Checker confirms each point with a quoted sentence. Missing
   points go back to the Writer, up to MAX_CONTENT_ROUNDS times.
3. Style: the style gate checks the part. Each flagged paragraph alone goes
   to the Editor and is replaced, up to MAX_STYLE_ROUNDS times.
4. Recheck: if the Editor changed anything, the Checker runs once more.

Whatever is still wrong after that is reported in `Article.warnings`.
"""

import asyncio
from dataclasses import asdict, dataclass, field, replace
from typing import Literal

from pydantic_ai import Agent
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.usage import RunUsage, UsageLimits

from checker import CoverageInput, checklist_prompt, make_checker
from editor import edit_prompt, findings_by_block, make_editor, split_blocks
from planner import Outline, to_markdown
from style_gate import AI_ISMS, StyleFinding, check_style
from tracing import Step, dedupe_instructions, to_json, traced_run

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
- Every prose paragraph has at least 50 words. A one-line lead-in ending in
  ":" directly before a code block or list is fine.
- Give concrete specifics: numbers, failure cases, trade-offs, named tools or
  APIs. When a point involves code or an API, include a short, realistic
  snippet in a fenced code block.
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
    usage: RunUsage = field(default_factory=RunUsage)

    def sharing(self, usage: RunUsage) -> "Team":
        return replace(self, usage=usage)

    def run(self, agent: Agent, prompt: str, steps: list[Step], **kwargs):
        return traced_run(
            agent, prompt, steps, usage=self.usage, usage_limits=PIPELINE_LIMITS, **kwargs
        )


@dataclass
class Part:
    kind: Literal["opening", "section", "conclusion"]
    heading: str
    points: list[str]

    @property
    def label(self) -> str:
        return {"opening": "Opening", "conclusion": "Conclusion"}.get(self.kind, self.heading)


@dataclass
class PartResult:
    part: Part
    body: str = ""
    findings: list[StyleFinding] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    unverified: bool = False

    @property
    def problems(self) -> list[str]:
        problems = []
        if self.findings:
            problems.append(f"{plural(len(self.findings), 'style finding')} left")
        if self.missing:
            problems.append(f"{plural(len(self.missing), 'point')} not covered")
        if self.unverified:
            problems.append("coverage could not be verified")
        return problems


@dataclass
class Article:
    markdown: str
    warnings: list[str]


def parts_of(outline: Outline) -> list[Part]:
    return [
        Part("opening", "", [outline.intro]),
        *(Part("section", s.heading, s.points) for s in outline.sections),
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
    points = "\n".join(f"- {p}" for p in part.points)
    return f"Plan of the post:\n\n{to_markdown(outline)}\n{task}\n\nPoints to cover:\n{points}\n"


def missing_prompt(missing: list[str]) -> str:
    listed = "\n".join(f"- {p}" for p in missing)
    return (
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


async def check_coverage(team: Team, body: str, points: list[str], steps: list[Step]):
    """Missing points, or None when the Checker could not give a valid answer."""
    try:
        result = await team.run(
            team.checker, checklist_prompt(body, points), steps, deps=CoverageInput(body, points)
        )
    except UnexpectedModelBehavior as error:
        steps.append(
            Step("check", "Checker", "coverage", result=str(error), meta="unverified", failed=True)
        )
        return None
    missing = [points[c.point - 1] for c in result.output.points if not c.covered]
    steps.append(
        Step(
            "check",
            "Checker",
            "coverage",
            result=to_json([c.model_dump() for c in result.output.points]),
            meta="all points covered" if not missing else f"{plural(len(missing), 'point')} missing",
            failed=bool(missing),
        )
    )
    return missing


def gate(body: str, steps: list[Step]) -> list[StyleFinding]:
    findings = findings_for(body)
    steps.append(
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


async def edit_block(team: Team, blocks, index: int, findings, steps: list[Step]) -> str:
    result = await team.run(team.editor, edit_prompt(blocks, index, findings), steps)
    return result.output


async def fix_style(
    team: Team, body: str, steps: list[Step]
) -> tuple[str, list[StyleFinding], bool]:
    findings = gate(body, steps)
    edited = False
    for _ in range(MAX_STYLE_ROUNDS):
        if not findings:
            break
        blocks = split_blocks(body)
        targets = sorted(findings_by_block(blocks, findings).items())
        edit_steps: list[list[Step]] = [[] for _ in targets]
        try:
            replacements = await gather_all(
                edit_block(team, blocks, index, block_findings, edit_steps[n])
                for n, (index, block_findings) in enumerate(targets)
            )
        finally:
            for collected in edit_steps:
                steps.extend(collected)
        texts = [text for _, text in blocks]
        for (index, _), replacement in zip(targets, replacements):
            texts[index] = replacement
        body = "\n\n".join(texts)
        edited = True
        findings = gate(body, steps)
    return body, findings, edited


async def write_part(
    team: Team, outline: Outline, parts: list[Part], index: int, steps: list[Step]
) -> PartResult:
    part = parts[index]
    stage = Step("stage", "Writer", part.label)
    steps.append(stage)

    result = await team.run(team.writer, brief(outline, parts, index), steps)
    history = result.all_messages()
    body = result.output.strip()
    missing = await check_coverage(team, body, part.points, steps)
    for _ in range(MAX_CONTENT_ROUNDS):
        if not missing:
            break
        result = await team.run(team.writer, missing_prompt(missing), steps, history=history)
        history = result.all_messages()
        body = result.output.strip()
        missing = await check_coverage(team, body, part.points, steps)

    body, findings, edited = await fix_style(team, body, steps)
    if edited and missing is not None:
        missing = await check_coverage(team, body, part.points, steps)

    outcome = PartResult(part, body, findings, missing or [], unverified=missing is None)
    stage.failed = bool(outcome.problems)
    stage.meta = " · ".join(outcome.problems) or "passed"
    return outcome


def assemble(outline: Outline, results: list[PartResult]) -> str:
    blocks = [f"# {outline.title}"]
    for result in results:
        if result.part.kind != "opening":
            blocks.append(f"## {result.part.heading}")
        blocks.append(result.body)
    return "\n\n".join(blocks) + "\n"


async def write_article(team: Team, outline: Outline, steps: list[Step]) -> Article:
    """Write every part concurrently; trace steps are appended in part order."""
    parts = parts_of(outline)
    part_steps: list[list[Step]] = [[] for _ in parts]
    try:
        results = await gather_all(
            write_part(team, outline, parts, i, part_steps[i]) for i in range(len(parts))
        )
    finally:
        steps.extend(dedupe_instructions([s for collected in part_steps for s in collected]))
    warnings = [f"{r.part.label}: {', '.join(r.problems)}" for r in results if r.problems]
    return Article(assemble(outline, results), warnings)


def make_writer(model) -> Agent[None, str]:
    return Agent(model, name="Writer", instructions=INSTRUCTIONS)


def make_team(model) -> Team:
    return Team(make_writer(model), make_checker(model), make_editor(model))
