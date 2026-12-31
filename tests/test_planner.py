"""Outline validation and the planner's retry loop, with a scripted model."""

import pytest
from pydantic import ValidationError
from pydantic_ai.exceptions import UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, ToolCallPart, ToolReturnPart
from pydantic_ai.models.function import FunctionModel

from planner import MAX_OUTLINE_RETRIES, Outline, make_planner, to_markdown
from tests.scripted import outline


def test_valid_outline_passes():
    assert len(Outline.model_validate(outline()).sections) == 4


@pytest.mark.parametrize(
    "overrides, message",
    [
        ({"sections": outline()["sections"][:3]}, "at least 4"),
        ({"title": "1. Retries"}, "must not be numbered"),
        ({"intro": "This outline covers retries."}, '"outline"'),
        (
            {"sections": outline()["sections"][:3]
             + [{"heading": "Conclusion", "points": ["a", "b"]}]},
            "belongs in `conclusion`",
        ),
        (
            {"sections": [{"heading": "Step 2: Backoff", "points": ["a", "b"]}]
             + outline()["sections"][1:]},
            "must not be numbered",
        ),
        (
            {"sections": [{"heading": "Backoff", "points": ["word " * 31, "b"]}]
             + outline()["sections"][1:]},
            "31 words",
        ),
        ({"conclusion": []}, "at least 1"),
        (
            {"sections": [{"heading": f"{n} Topic {n}", "points": ["a", "b"]}
                          for n in range(1, 5)]},
            "section headings must not be numbered",
        ),
    ],
)
def test_invalid_outline_names_the_problem(overrides, message):
    with pytest.raises(ValidationError, match=message):
        Outline.model_validate(outline(**overrides))


def test_one_heading_starting_with_a_number_is_allowed():
    sections = outline()["sections"]
    sections[0] = {"heading": "10 Mistakes Teams Make", "points": ["a", "b"]}
    assert Outline.model_validate(outline(sections=sections, title="5 Retry Rules"))


def test_markdown_has_one_title_sections_and_conclusion():
    markdown = to_markdown(Outline.model_validate(outline()))
    lines = markdown.splitlines()
    assert lines[0] == "# Retries That Do Not Melt Your Database"
    assert [l for l in lines if l.startswith("## ")][-1] == "## Conclusion"
    assert sum(l.startswith("## ") for l in lines) == 5


def test_planner_retries_with_validation_errors_then_succeeds():
    attempts = []

    def model(messages, info):
        attempts.append(messages[-1])
        data = outline(title="1. Retries") if len(attempts) == 1 else outline()
        return ModelResponse(parts=[ToolCallPart("submit_outline", data)])

    result = make_planner(FunctionModel(model)).run_sync("retries")

    assert result.output.title == "Retries That Do Not Melt Your Database"
    retry = next(p for p in attempts[1].parts if isinstance(p, ToolReturnPart))
    assert retry.outcome == "retried"
    assert "must not be numbered" in str(retry.content)


def test_planner_fails_after_max_retries():
    calls = []

    def model(messages, info):
        calls.append(1)
        return ModelResponse(parts=[ToolCallPart("submit_outline", outline(title="1. Bad"))])

    with pytest.raises(UnexpectedModelBehavior):
        make_planner(FunctionModel(model)).run_sync("retries")
    assert len(calls) == MAX_OUTLINE_RETRIES + 1


def coded(count: int) -> list[dict]:
    return [
        {"heading": f"Section {n}", "points": ["First point.", "Second point."], "code": n < count}
        for n in range(4)
    ]


def test_at_most_two_sections_get_code():
    assert Outline.model_validate(outline(sections=coded(2)))
    with pytest.raises(ValidationError, match="3 sections have code: true, at most 2"):
        Outline.model_validate(outline(sections=coded(3)))


def test_markdown_marks_sections_with_code():
    markdown = to_markdown(Outline.model_validate(outline(sections=coded(1))))
    assert "## Section 0\n\n*Code example suggested.*\n\n- First point." in markdown
    assert markdown.count("Code example suggested") == 1
