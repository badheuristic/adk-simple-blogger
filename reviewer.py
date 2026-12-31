"""Reviewer: one read of the whole article for correctness.

It flags wrong claims, buggy code, contradictions between sections or between
prose and code, and claims a model cannot back up. Each issue quotes one
sentence or line of code from the part to fix; Python checks the quote is
really there before that paragraph or code block goes to the Editor.
"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput

from checker import CheckedPart, normalize
from editor import split_blocks

MAX_REVIEW_RETRIES = 2
MAX_ISSUES = 8

INSTRUCTIONS = f"""
You review a technical blog post, shown part by part, for correctness. Report
only errors you are confident about, at most {MAX_ISSUES}. Most posts have few;
return an empty list when there are none. Do not report style, wording or
repetition.

CASE incorrect: a technical claim that is wrong, advice that would not work,
  or code with a bug that defeats what the post says the code does.

CASE contradicts: two parts disagree, or prose describes code differently
  from what the code does. Report it in the part that is wrong.

CASE unsupported: a specific version, date, benchmark, price or statistic, or
  a claim credited to a named person or source.

For every issue:
- `part` is the number of the part to fix.
- `quote` is one sentence of prose or one line of code from that part,
  copied exactly. Never quote a heading.
- `reason` is one line saying what is wrong and what is right, so the editor
  can fix it. Name other sections by their heading, never by part number.
"""


class Issue(BaseModel):
    kind: Literal["incorrect", "contradicts", "unsupported"]
    part: int = Field(description="Number of the part to fix, starting at 1.")
    quote: str = Field(description="One exact sentence or line of code from that part.")
    reason: str


class Review(BaseModel):
    issues: list[Issue] = Field(max_length=MAX_ISSUES)


@dataclass
class ReviewInput:
    parts: list[CheckedPart]


def review_prompt(review: ReviewInput) -> str:
    return "\n".join(
        f"=== Part {i}: {part.label} ===\n{part.body}\n"
        for i, part in enumerate(review.parts, start=1)
    )


def quoted_block(body: str, quote: str) -> int | None:
    """Index of the block of `body`, prose or code, that contains `quote`."""
    wanted = normalize(quote)
    for index, (_, text) in enumerate(split_blocks(body)):
        if wanted in normalize(text):
            return index
    return None


def make_reviewer(model) -> Agent[ReviewInput, Review]:
    reviewer = Agent(
        model,
        name="Reviewer",
        instructions=INSTRUCTIONS,
        deps_type=ReviewInput,
        output_type=ToolOutput(Review, name="submit_review", max_retries=MAX_REVIEW_RETRIES),
    )

    @reviewer.output_validator
    def quotes_are_in_their_part(ctx: RunContext[ReviewInput], review: Review) -> Review:
        parts = ctx.deps.parts
        problems = []
        for n, issue in enumerate(review.issues, start=1):
            if not 1 <= issue.part <= len(parts):
                problems.append(f"issue {n}: there is no Part {issue.part}")
            elif not issue.quote.strip():
                problems.append(f"issue {n}: `quote` is empty")
            elif quoted_block(parts[issue.part - 1].body, issue.quote) is None:
                problems.append(
                    f"issue {n}: the quote is not in Part {issue.part}; "
                    "copy one sentence or one line of code exactly"
                )
        if problems:
            raise ModelRetry("\n".join(problems))
        return review

    return reviewer
