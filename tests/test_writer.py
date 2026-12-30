"""Section writer tests with a scripted model (no LLM calls)."""

import asyncio

from pydantic_ai.messages import ModelResponse, TextPart
from pydantic_ai.models.function import FunctionModel
from pydantic_ai.usage import RunUsage

from planner import Outline
from tests.test_planner import outline
from writer import (
    MAX_SECTION_ATTEMPTS,
    brief,
    heading_findings,
    make_writer,
    parts_of,
    write_article,
)

GOOD = " ".join(["word"] * 55)
BAD = "Too short."


def writer_model(reply):
    """`reply(prompt, attempt)` gives the body for each writer call."""
    attempts: dict[str, int] = {}

    def model(messages, info):
        first_prompt = messages[0].parts[-1].content
        attempts[first_prompt] = attempts.get(first_prompt, 0) + 1
        return ModelResponse(parts=[TextPart(reply(first_prompt, attempts[first_prompt]))])

    return FunctionModel(model)


def run(model, plan: Outline):
    steps = []
    article = asyncio.run(write_article(make_writer(model), plan, RunUsage(), steps))
    return article, steps


def test_parts_are_opening_sections_and_conclusion():
    plan = Outline.model_validate(outline())
    labels = [p.label for p in parts_of(plan)]
    assert labels == ["Opening", "Section A", "Section B", "Section C", "Section D", "Conclusion"]


def test_brief_names_the_part_its_neighbours_and_points():
    plan = Outline.model_validate(outline())
    text = brief(plan, parts_of(plan), 2)
    assert 'Write the section "## Section B"' in text
    assert 'after "Section A" and before "Section C"' in text
    assert text.endswith("- First point.\n- Second point.\n")


def test_headings_inside_code_blocks_are_not_findings():
    body = f"{GOOD}\n\n```python\n# a comment\n```\n\n## Stray heading"
    assert [f.excerpt for f in heading_findings(body)] == ["## Stray heading"]


def test_article_assembles_title_and_headings_in_order():
    plan = Outline.model_validate(outline())
    article, steps = run(writer_model(lambda prompt, attempt: GOOD), plan)

    headings = [l for l in article.markdown.splitlines() if l.startswith("#")]
    assert headings == [
        "# Retries That Do Not Melt Your Database",
        "## Section A", "## Section B", "## Section C", "## Section D",
        "## Conclusion",
    ]
    assert article.warnings == []
    stages = [s for s in steps if s.kind == "stage"]
    assert [s.title for s in stages] == [p.label for p in parts_of(plan)]
    assert all(s.meta == "passed · 1 attempt" for s in stages)


def test_failing_part_gets_its_findings_and_is_rewritten():
    seen = []

    def reply(prompt, attempt):
        if 'Write the section "## Section B"' in prompt:
            seen.append(attempt)
            return BAD if attempt == 1 else GOOD
        return GOOD

    plan = Outline.model_validate(outline())
    article, steps = run(writer_model(reply), plan)

    assert seen == [1, 2]
    assert article.warnings == []
    repair = next(s for s in steps if s.kind == "prompt" and "style gate rejected" in s.body)
    assert "short_paragraph" in repair.body
    checks = [s.failed for s in steps if s.kind == "check"]
    assert checks.count(True) == 1


def test_part_that_never_passes_keeps_fewest_findings_and_warns():
    bodies = {1: f"{BAD}\n\n## Heading", 2: BAD, 3: f"{BAD}\n\n---"}

    def reply(prompt, attempt):
        if "Write the conclusion" in prompt:
            return bodies[attempt]
        return GOOD

    plan = Outline.model_validate(outline())
    article, steps = run(writer_model(reply), plan)

    assert article.markdown.endswith(f"## Conclusion\n\n{BAD}\n")
    assert article.warnings == [
        f"Conclusion: 1 style finding left after {MAX_SECTION_ATTEMPTS} attempts"
    ]
    conclusion = next(s for s in steps if s.kind == "stage" and s.title == "Conclusion")
    assert conclusion.failed
    assert conclusion.meta == f"1 finding left · best of {MAX_SECTION_ATTEMPTS}"
