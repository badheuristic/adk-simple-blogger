"""Section writer: drafts an article one part at a time from an Outline.

Python adds the title and headings. Every part goes through the style gate;
a failing part gets its findings back and is rewritten, up to
MAX_SECTION_ATTEMPTS times. A part that never passes keeps its attempt with
the fewest findings and is listed in `Article.warnings`.
"""

import asyncio
from dataclasses import asdict, dataclass, field
from typing import Literal

from pydantic_ai import Agent, capture_run_messages
from pydantic_ai.usage import RunUsage

from planner import Outline, to_markdown
from style_gate import AI_ISMS, StyleFinding, check_style
from tracing import Step, steps_from_messages, to_json

MAX_SECTION_ATTEMPTS = 3


def plural(count: int, noun: str) -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"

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

CASE D: you are told the style gate rejected your part.
  Fix every listed finding and change nothing else. Return the whole part.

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
    attempts: int = 0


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


def heading_findings(body: str) -> list[StyleFinding]:
    findings = []
    fence = None
    for number, line in enumerate(body.splitlines(), start=1):
        marker = line.lstrip()[:3]
        if marker in ("```", "~~~"):
            fence = None if fence == marker else fence or marker
        elif fence is None and line.lstrip().startswith("#"):
            findings.append(StyleFinding("heading", number, line.strip()))
    return findings


def findings_for(body: str) -> list[StyleFinding]:
    return heading_findings(body) + check_style(body)


def repair_prompt(findings: list[StyleFinding]) -> str:
    listed = "\n".join(f"- {f.rule}, line {f.line}: {f.excerpt}" for f in findings)
    return (
        "The style gate rejected this part. Fix every finding below, change "
        f"nothing else, and return the whole part again.\n\n{listed}\n"
    )


async def write_part(
    writer: Agent,
    outline: Outline,
    parts: list[Part],
    index: int,
    usage: RunUsage,
    steps: list[Step],
) -> PartResult:
    part = parts[index]
    stage = Step("stage", "Writer", part.label)
    steps.append(stage)
    best = PartResult(part)
    history = []
    prompt = brief(outline, parts, index)
    for attempt in range(1, MAX_SECTION_ATTEMPTS + 1):
        with capture_run_messages() as messages:
            try:
                result = await writer.run(prompt, message_history=history, usage=usage)
            finally:
                steps.extend(
                    steps_from_messages(
                        messages[len(history):],
                        writer.name,
                        show_instructions=index == 0 and attempt == 1,
                    )
                )
        body = result.output.strip()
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
        if attempt == 1 or len(findings) <= len(best.findings):
            best = PartResult(part, body, findings, attempt)
        if not findings:
            break
        history = result.all_messages()
        prompt = repair_prompt(findings)
    best.attempts = attempt
    stage.failed = bool(best.findings)
    stage.meta = (
        f"passed · {plural(attempt, 'attempt')}"
        if not best.findings
        else f"{plural(len(best.findings), 'finding')} left · best of {attempt}"
    )
    return best


def assemble(outline: Outline, results: list[PartResult]) -> str:
    blocks = [f"# {outline.title}"]
    for result in results:
        if result.part.kind != "opening":
            blocks.append(f"## {result.part.heading}")
        blocks.append(result.body)
    return "\n\n".join(blocks) + "\n"


async def write_article(
    writer: Agent, outline: Outline, usage: RunUsage, steps: list[Step]
) -> Article:
    """Write every part concurrently; trace steps are appended in part order."""
    parts = parts_of(outline)
    part_steps: list[list[Step]] = [[] for _ in parts]
    try:
        async with asyncio.TaskGroup() as group:
            tasks = [
                group.create_task(write_part(writer, outline, parts, i, usage, part_steps[i]))
                for i in range(len(parts))
            ]
    except ExceptionGroup as group:
        raise group.exceptions[0]
    finally:
        for collected in part_steps:
            steps.extend(collected)
    results = [task.result() for task in tasks]
    warnings = [
        f"{r.part.label}: {plural(len(r.findings), 'style finding')} left "
        f"after {plural(r.attempts, 'attempt')}"
        for r in results
        if r.findings
    ]
    return Article(assemble(outline, results), warnings)


def make_writer(model) -> Agent[None, str]:
    return Agent(model, name="Writer", instructions=INSTRUCTIONS)
