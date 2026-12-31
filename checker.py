"""Coverage checker: one checklist for the whole article, with quoted evidence.

Every part of the article is shown with its own points. For each point the
model says whether its part covers it and, if so, copies the sentence that
does. Python rejects answers that skip or repeat points, or whose evidence does
not appear in that point's own part, and sends them back as retries.
"""

import re
from dataclasses import dataclass

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput

MAX_CHECK_RETRIES = 2

INSTRUCTIONS = """
You check whether each part of a technical blog post covers the points on a
numbered checklist. Each point names the part it belongs to. Judge every point
on its own, and only against the text of its own part.

CASE A: the part states the point's claim, or a clearly equivalent one.
  covered = true. Copy the one sentence from that part that best covers it
  into `evidence`, exactly as written.

CASE B: the part only mentions the point's topic, or covers part of it.
  covered = false, evidence = "".

CASE C: the part contradicts the point, or only another part covers it.
  covered = false, evidence = "".

Return exactly one entry per checklist point, using its number.
"""


class PointCheck(BaseModel):
    point: int = Field(description="The checklist number, starting at 1.")
    covered: bool
    evidence: str = Field(description="Exact sentence from the point's part, or empty.")


class Coverage(BaseModel):
    points: list[PointCheck]


@dataclass
class CheckedPart:
    label: str
    body: str
    points: list[str]


@dataclass
class CoverageInput:
    parts: list[CheckedPart]

    @property
    def checklist(self) -> list[tuple[int, str]]:
        """(part index, point) for every point, in checklist order."""
        return [(i, point) for i, part in enumerate(self.parts) for point in part.points]


def normalize(text: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", text).split()).lower()


def checklist_prompt(coverage: CoverageInput) -> str:
    parts = "\n".join(
        f"=== Part {i}: {part.label} ===\n{part.body}\n"
        for i, part in enumerate(coverage.parts, start=1)
    )
    numbered = "\n".join(
        f"{n}. [Part {i + 1}] {point}"
        for n, (i, point) in enumerate(coverage.checklist, start=1)
    )
    return f"{parts}\nChecklist:\n{numbered}\n"


def make_checker(model) -> Agent[CoverageInput, Coverage]:
    checker = Agent(
        model,
        name="Checker",
        instructions=INSTRUCTIONS,
        deps_type=CoverageInput,
        output_type=ToolOutput(Coverage, name="submit_coverage", max_retries=MAX_CHECK_RETRIES),
    )

    @checker.output_validator
    def evidence_is_quoted(ctx: RunContext[CoverageInput], coverage: Coverage) -> Coverage:
        checklist = ctx.deps.checklist
        expected = list(range(1, len(checklist) + 1))
        if sorted(c.point for c in coverage.points) != expected:
            raise ModelRetry(f"Return exactly one entry for each point {expected}.")
        bodies = [normalize(part.body) for part in ctx.deps.parts]
        problems = []
        for c in coverage.points:
            part = checklist[c.point - 1][0]
            if not c.covered:
                continue
            if not c.evidence.strip():
                problems.append(f"point {c.point}: covered but `evidence` is empty")
            elif normalize(c.evidence) not in bodies[part]:
                problems.append(
                    f"point {c.point}: evidence is not in Part {part + 1}; "
                    "copy a sentence from that part exactly"
                )
        if problems:
            raise ModelRetry("\n".join(problems))
        return Coverage(points=sorted(coverage.points, key=lambda c: c.point))

    return checker
