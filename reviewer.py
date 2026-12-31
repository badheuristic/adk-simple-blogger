"""Reviewer: one read of the whole article for problems no single part can see.

The Writers run concurrently and only share the plan, so parts can repeat or
contradict each other. The Reviewer also flags claims a model cannot back up.
Each issue quotes one prose sentence from the part to fix; Python checks the
quote is really there, outside code, before the paragraph goes to the Editor.
"""

from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput

from checker import CheckedPart, normalize
from editor import FENCE, split_blocks

MAX_REVIEW_RETRIES = 2
MAX_ISSUES = 8

INSTRUCTIONS = f"""
You review a technical blog post whose parts were written separately. Find
the problems that matter to a reader, at most {MAX_ISSUES}. Most posts have
few; return an empty list when there are none.

CASE repeated: a part explains something another part already explained.
  Report it in the later part. Mentioning a term again is fine; explaining
  it again is not.

CASE contradicts: two parts disagree, including prose that describes code
  differently from what the code does. Report it in the part that is wrong,
  and say in `reason` what the other part says.

CASE unsupported: a specific version, date, benchmark, price or statistic,
  or a claim about a named tool that is likely false.

For every issue:
- `part` is the number of the part to fix.
- `quote` is one sentence from that part's prose, copied exactly. Never quote
  code or a heading.
- `reason` is one line the editor can act on.
"""


class Issue(BaseModel):
    kind: Literal["repeated", "contradicts", "unsupported"]
    part: int = Field(description="Number of the part to fix, starting at 1.")
    quote: str = Field(description="One exact prose sentence from that part.")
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
    """Index of the prose block of `body` that contains `quote`."""
    wanted = normalize(quote)
    for index, (_, text) in enumerate(split_blocks(body)):
        if not FENCE.match(text) and wanted in normalize(text):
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
    def quotes_are_prose(ctx: RunContext[ReviewInput], review: Review) -> Review:
        parts = ctx.deps.parts
        problems = []
        for n, issue in enumerate(review.issues, start=1):
            if not 1 <= issue.part <= len(parts):
                problems.append(f"issue {n}: there is no Part {issue.part}")
            elif not issue.quote.strip():
                problems.append(f"issue {n}: `quote` is empty")
            elif quoted_block(parts[issue.part - 1].body, issue.quote) is None:
                problems.append(
                    f"issue {n}: the quote is not a prose sentence of Part {issue.part}; "
                    "copy one exactly, never from code"
                )
        if problems:
            raise ModelRetry("\n".join(problems))
        return review

    return reviewer
