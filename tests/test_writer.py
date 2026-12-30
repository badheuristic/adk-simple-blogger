"""Writer pipeline tests with a scripted model (no LLM calls)."""

import asyncio

from planner import Outline
from editor import findings_by_block, split_blocks
from style_gate import check_style
from tests.scripted import BAD, GOOD, Script, checklist, cover_all, outline
from tracing import Lane, dedupe_instructions
from writer import (
    MAX_CONTENT_ROUNDS,
    MAX_STYLE_ROUNDS,
    brief,
    heading_findings,
    make_team,
    parts_of,
    write_article,
)

PLAN = Outline.model_validate(outline())
OTHER = " ".join(["other"] * 55)


def run(script: Script):
    lane = Lane()
    article = asyncio.run(write_article(make_team(script.model()), PLAN, lane))
    return article, dedupe_instructions(lane.snapshot())


def stages(steps):
    return {s.title: s for s in steps if s.kind == "stage"}


def is_part(prompt: str, label: str) -> bool:
    return f'Write the section "## {label}"' in prompt or f"Write the {label.lower()}." in prompt


def test_parts_are_opening_sections_and_conclusion():
    labels = [p.label for p in parts_of(PLAN)]
    assert labels == ["Opening", "Section A", "Section B", "Section C", "Section D", "Conclusion"]


def test_brief_names_the_part_its_neighbours_and_points():
    text = brief(PLAN, parts_of(PLAN), 2)
    assert 'Write the section "## Section B"' in text
    assert 'after "Section A" and before "Section C"' in text
    assert text.endswith("- First point.\n- Second point.\n")


def test_headings_inside_code_blocks_are_not_findings():
    body = f"{GOOD}\n\n```python\n# a comment\n```\n\n## Stray heading"
    assert [f.excerpt for f in heading_findings(body)] == ["## Stray heading"]


def test_blocks_keep_code_fences_whole_and_map_findings():
    body = f"{GOOD}\n\n{BAD}\nHere:\n```python\nx = 1\n\ny = 2\n```\n\n{OTHER}"
    blocks = split_blocks(body)
    assert [text.splitlines()[0] for _, text in blocks] == [GOOD, BAD, "```python", OTHER]
    grouped = findings_by_block(blocks, check_style(body))
    assert list(grouped) == [1]


def test_clean_parts_pass_with_one_draft_and_one_check():
    script = Script()
    article, steps = run(script)

    headings = [l for l in article.markdown.splitlines() if l.startswith("#")]
    assert headings == [
        "# Retries That Do Not Melt Your Database",
        "## Section A", "## Section B", "## Section C", "## Section D",
        "## Conclusion",
    ]
    assert article.warnings == []
    assert all(s.meta == "passed" for s in stages(steps).values())
    assert len(script.prompts["Writer"]) == 6 and len(script.prompts["Checker"]) == 6
    assert script.prompts["Editor"] == []


def test_instructions_are_shown_once_per_agent():
    _, steps = run(Script())
    shown = [s.agent for s in steps if s.kind == "instructions"]
    assert shown == ["Writer", "Checker"]


def test_missing_points_go_back_to_the_writer():
    def check(prompt):
        coverage = cover_all(prompt)
        text, _ = checklist(prompt)
        if text.startswith("other"):
            coverage["points"][1].update(covered=False, evidence="")
        return coverage

    def write(prompt, attempt):
        return OTHER if is_part(prompt, "Section B") and attempt == 1 else GOOD

    script = Script(write=write, check=check)
    article, steps = run(script)

    assert article.warnings == []
    repair = [p for p in script.prompts["Writer"] if p.startswith("The coverage check")]
    assert repair == [
        "The coverage check found these points missing from your part. Add them "
        "where they fit, keep the rest, and return the whole part.\n\n- Second point.\n"
    ]
    assert stages(steps)["Section B"].meta == "passed"


def test_points_still_missing_after_rounds_are_reported():
    def check(prompt):
        coverage = cover_all(prompt)
        if prompt.endswith("1. Budget retries like any other resource.\n"):
            coverage["points"][0].update(covered=False, evidence="")
        return coverage

    script = Script(check=check)
    article, steps = run(script)

    assert article.warnings == ["Conclusion: 1 point not covered"]
    conclusion = next(p for p in script.attempts if is_part(p, "Conclusion"))
    assert script.attempts[conclusion] == 1 + MAX_CONTENT_ROUNDS


def test_only_the_flagged_paragraph_is_edited():
    flagged = f"{GOOD}\n\n{BAD}\n\n{OTHER}"

    def write(prompt, attempt):
        return flagged if is_part(prompt, "Section C") else GOOD

    script = Script(write=write, edit=lambda prompt: " ".join(["fixed"] * 55))
    article, steps = run(script)

    assert len(script.prompts["Editor"]) == 1
    editor_prompt = script.prompts["Editor"][0]
    assert f"Paragraph to fix:\n{BAD}\n" in editor_prompt
    assert f"Text before:\n{GOOD}" in editor_prompt and f"Text after:\n{OTHER}" in editor_prompt
    fixed = " ".join(["fixed"] * 55)
    assert f"## Section C\n\n{GOOD}\n\n{fixed}\n\n{OTHER}\n" in article.markdown
    assert article.warnings == []
    section_c = [s for s in steps if s.kind == "check" and s.title == "coverage"]
    assert len(section_c) == 7


def test_paragraph_that_stays_bad_is_reported():
    def write(prompt, attempt):
        return f"{GOOD}\n\n{BAD}" if is_part(prompt, "Opening") else GOOD

    script = Script(write=write, edit=lambda prompt: BAD)
    article, steps = run(script)

    assert len(script.prompts["Editor"]) == MAX_STYLE_ROUNDS
    assert article.warnings == ["Opening: 1 style finding left"]
    assert stages(steps)["Opening"].failed


def test_checker_evidence_must_appear_in_the_text():
    calls = []

    def check(prompt):
        coverage = cover_all(prompt)
        calls.append(prompt)
        if len(calls) == 1:
            coverage["points"][0]["evidence"] = "a sentence that is not there"
        return coverage

    script = Script(check=check)
    article, steps = run(script)

    assert article.warnings == []
    retried = [s for s in steps if s.title == "submit_coverage" and s.failed]
    assert len(retried) == 1 and "evidence is not in the text" in retried[0].result


def test_checker_that_never_answers_validly_is_reported_not_fatal():
    def check(prompt):
        return {"points": [{"point": 1, "covered": True, "evidence": "not in the text"}]}

    article, _ = run(Script(check=check))
    assert "Opening: coverage could not be verified" in article.warnings
    assert len(article.warnings) == 6
