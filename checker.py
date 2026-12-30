"""Coverage checker: a fixed checklist with quoted evidence, verified in Python.

For each point the model says whether the text covers it and, if so, copies
the sentence that does. Python rejects answers that skip or repeat points, or
whose evidence does not appear in the text, and sends them back as retries.
"""

import re
from dataclasses import dataclass

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput

MAX_CHECK_RETRIES = 2

INSTRUCTIONS = """
You check whether one part of a technical blog post covers each point on a
numbered checklist. Judge every point on its own.

CASE A: the text states the point's claim, or a clearly equivalent one.
  covered = true. Copy the one sentence that best covers it into `evidence`,
  exactly as written in the text.

CASE B: the text only mentions the point's topic, or covers part of it.
  covered = false, evidence = "".

CASE C: the text contradicts the point.
  covered = false, evidence = "".

Return exactly one entry per checklist point, using its number.
"""


class PointCheck(BaseModel):
    point: int = Field(description="The checklist number, starting at 1.")
    covered: bool
    evidence: str = Field(description="Exact sentence from the text, or empty.")


class Coverage(BaseModel):
    points: list[PointCheck]


@dataclass
class CoverageInput:
    body: str
    points: list[str]


def normalize(text: str) -> str:
    return " ".join(re.sub(r"[*_`]", "", text).split()).lower()


def checklist_prompt(body: str, points: list[str]) -> str:
    numbered = "\n".join(f"{n}. {p}" for n, p in enumerate(points, start=1))
    return f"Text:\n\n{body}\n\nChecklist:\n{numbered}\n"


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
        expected = list(range(1, len(ctx.deps.points) + 1))
        if sorted(c.point for c in coverage.points) != expected:
            raise ModelRetry(f"Return exactly one entry for each point {expected}.")
        text = normalize(ctx.deps.body)
        problems = [
            f"point {c.point}: covered but `evidence` is empty"
            if not c.evidence.strip()
            else f"point {c.point}: evidence is not in the text; copy a sentence exactly"
            for c in coverage.points
            if c.covered and (not c.evidence.strip() or normalize(c.evidence) not in text)
        ]
        if problems:
            raise ModelRetry("\n".join(problems))
        return Coverage(points=sorted(coverage.points, key=lambda c: c.point))

    return checker
