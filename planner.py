"""Outline planner: a typed outline whose structure is checked in Python.

Pydantic validates the outline. When validation fails, Pydantic AI sends the
errors back to the model as a retry, up to MAX_OUTLINE_RETRIES times.
"""

import re

from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_ai import Agent, ToolOutput

from style_gate import numbered_headings

MAX_OUTLINE_RETRIES = 3
MAX_INTRO_WORDS = 80
MAX_POINT_WORDS = 30
MAX_CODE_SECTIONS = 2

INSTRUCTIONS = f"""
You are a technical content strategist. Plan a blog post for software
engineers on the topic you are given.

CASE A: the topic is clear.
  Plan the post directly.

CASE B: the topic is broad (for example "Python").
  Pick one practical angle an engineer would search for and plan that.

Every plan has:
- title: the finished article's title, not numbered.
- intro: two or three sentences that set up the problem the post solves.
  Write it as the article's opening; never mention the word "outline".
- sections: 4 to 6 main sections. Each has a heading (not numbered, not
  "Conclusion") and 2 or 3 points. Each point is one specific claim, example,
  trade-off or failure case to cover, in at most 30 words.
- conclusion: 1 to 3 points that close the post.
- code: true on a section suggests a code example there. Set it only when
  the section's points are about writing, calling or configuring something
  and a snippet would show what prose cannot. Mark at most {MAX_CODE_SECTIONS} sections.
  A post about concepts, design or process may mark none.

If you are told the plan failed validation, fix exactly the listed problems
and keep everything else the same.
"""


def _check_heading(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("must not be empty")
    if numbered_headings([value]):
        raise ValueError(f"must not be numbered: {value!r}")
    return value


def _check_point(value: str) -> str:
    value = value.strip()
    words = len(value.split())
    if words == 0:
        raise ValueError("must not be empty")
    if words > MAX_POINT_WORDS:
        raise ValueError(f"has {words} words, at most {MAX_POINT_WORDS} allowed")
    return value


class Section(BaseModel):
    heading: str
    points: list[str] = Field(min_length=2, max_length=3)
    code: bool = Field(default=False, description="True to suggest a code example in this section.")

    @field_validator("heading")
    @classmethod
    def heading_is_plain(cls, value: str) -> str:
        value = _check_heading(value)
        if value.lower().rstrip(":") in {"conclusion", "conclusions", "summary"}:
            raise ValueError("the conclusion belongs in `conclusion`, not in `sections`")
        return value

    @field_validator("points")
    @classmethod
    def points_are_short(cls, values: list[str]) -> list[str]:
        return [_check_point(v) for v in values]


class Outline(BaseModel):
    title: str
    intro: str
    sections: list[Section] = Field(min_length=4, max_length=6)
    conclusion: list[str] = Field(min_length=1, max_length=3)

    @field_validator("title")
    @classmethod
    def title_is_plain(cls, value: str) -> str:
        return _check_heading(value)

    @field_validator("intro")
    @classmethod
    def intro_reads_as_opening(cls, value: str) -> str:
        value = value.strip()
        words = len(value.split())
        if words == 0:
            raise ValueError("must not be empty")
        if words > MAX_INTRO_WORDS:
            raise ValueError(f"has {words} words, at most {MAX_INTRO_WORDS} allowed")
        if re.search(r"\boutline\b", value, re.IGNORECASE):
            raise ValueError('must not mention the word "outline"')
        return value

    @model_validator(mode="after")
    def sections_are_not_a_numbered_run(self) -> "Outline":
        numbered = numbered_headings([s.heading for s in self.sections])
        if numbered:
            raise ValueError(f"section headings must not be numbered: {numbered}")
        return self

    @model_validator(mode="after")
    def code_is_rare(self) -> "Outline":
        marked = [s.heading for s in self.sections if s.code]
        if len(marked) > MAX_CODE_SECTIONS:
            raise ValueError(
                f"{len(marked)} sections have code: true, at most {MAX_CODE_SECTIONS} allowed: {marked}"
            )
        return self

    @field_validator("conclusion")
    @classmethod
    def conclusion_points_are_short(cls, values: list[str]) -> list[str]:
        return [_check_point(v) for v in values]


def to_markdown(outline: Outline) -> str:
    lines = [f"# {outline.title}", "", outline.intro, ""]
    for section in outline.sections:
        lines += [f"## {section.heading}", ""]
        if section.code:
            lines += ["*Code example suggested.*", ""]
        lines += [f"- {point}" for point in section.points]
        lines.append("")
    lines += ["## Conclusion", ""]
    lines += [f"- {point}" for point in outline.conclusion]
    return "\n".join(lines) + "\n"


def make_planner(model) -> Agent[None, Outline]:
    return Agent(
        model,
        name="Planner",
        instructions=INSTRUCTIONS,
        output_type=ToolOutput(Outline, name="submit_outline", max_retries=MAX_OUTLINE_RETRIES),
    )
