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
    assert len(script.prompts["Writer"]) == 6 and len(script.prompts["Checker"]) == 1
    assert len(script.prompts["Reviewer"]) == 1
    assert script.prompts["Editor"] == []


def test_instructions_are_shown_once_per_agent():
    _, steps = run(Script())
    shown = [s.agent for s in steps if s.kind == "instructions"]
    assert shown == ["Writer", "Reviewer", "Checker"]


def test_one_check_covers_every_part_with_its_own_points():
    script = Script()
    run(script)

    bodies, points = checklist(script.prompts["Checker"][0])
    assert len(bodies) == 6 and len(points) == 1 + 4 * 2 + 1
    assert points[1:3] == [(2, "First point."), (2, "Second point.")]


def test_missing_points_go_back_to_the_writer_with_its_current_text():
    def check(prompt):
        coverage = cover_all(prompt)
        bodies, points = checklist(prompt)
        for n, (part, point) in enumerate(points):
            if bodies[part - 1].startswith("other") and point == "Second point.":
                coverage["points"][n].update(covered=False, evidence="")
        return coverage

    def write(prompt, attempt):
        first = is_part(prompt, "Section B") and "Your part as it stands" not in prompt
        return OTHER if first else GOOD

    script = Script(write=write, check=check)
    article, steps = run(script)

    assert article.warnings == []
    repairs = [p for p in script.prompts["Writer"] if "Your part as it stands" in p]
    assert len(repairs) == 1
    assert repairs[0].endswith(
        f"Your part as it stands:\n\n{OTHER}\n\n"
        "The coverage check found these points missing from your part. Add them "
        "where they fit, keep the rest, and return the whole part.\n\n- Second point.\n"
    )
    assert len(script.prompts["Checker"]) == 2
    assert stages(steps)["Section B · adding 1 point"].meta == "passed"


def test_points_still_missing_after_rounds_are_reported():
    def check(prompt):
        coverage = cover_all(prompt)
        coverage["points"][-1].update(covered=False, evidence="")
        return coverage

    script = Script(check=check)
    article, steps = run(script)

    assert article.warnings == ["Conclusion: 1 point not covered"]
    conclusion = [p for p in script.prompts["Writer"] if is_part(p, "Conclusion")]
    assert len(conclusion) == 1 + MAX_CONTENT_ROUNDS
    assert len(script.prompts["Checker"]) == 1 + MAX_CONTENT_ROUNDS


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
    assert len(script.prompts["Checker"]) == 1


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
    assert len(retried) == 1 and "evidence is not in Part 1" in retried[0].result


def test_evidence_from_another_part_is_rejected():
    calls = []

    def check(prompt):
        coverage = cover_all(prompt)
        calls.append(prompt)
        if len(calls) == 1:
            coverage["points"][1]["evidence"] = "other other other"
        return coverage

    def write(prompt, attempt):
        return OTHER if is_part(prompt, "Opening") else GOOD

    script = Script(write=write, check=check)
    article, steps = run(script)

    assert article.warnings == []
    retried = [s for s in steps if s.title == "submit_coverage" and s.failed]
    assert len(retried) == 1 and "evidence is not in Part 2" in retried[0].result


def test_checker_that_never_answers_validly_is_reported_not_fatal():
    def check(prompt):
        return {"points": [{"point": 1, "covered": True, "evidence": "not in the text"}]}

    article, _ = run(Script(check=check))
    assert article.warnings == ["Coverage could not be verified"]


def issue(kind, part, quote, reason="Section A already explains this."):
    return {"kind": kind, "part": part, "quote": quote, "reason": reason}


def test_review_issues_send_only_the_quoted_paragraph_to_the_editor():
    flagged = f"{GOOD}\n\n{OTHER}"
    fixed = " ".join(["fixed"] * 55)

    def write(prompt, attempt):
        return flagged if is_part(prompt, "Section B") else GOOD

    script = Script(
        write=write,
        review=lambda prompt: {"issues": [issue("repeated", 3, "other other other")]},
        edit=lambda prompt: fixed,
    )
    article, steps = run(script)

    assert len(script.prompts["Editor"]) == 1
    editor_prompt = script.prompts["Editor"][0]
    assert f"Paragraph to fix:\n{OTHER}\n" in editor_prompt
    assert '- repeated: "other other other" (Section A already explains this.)' in editor_prompt
    assert f"## Section B\n\n{GOOD}\n\n{fixed}\n" in article.markdown
    assert [i.kind for i in article.issues] == ["repeated"]
    assert stages(steps)["Section B · 1 review issue"].meta == "fixed"
    checked, _ = checklist(script.prompts["Checker"][0])
    assert fixed in checked[2]


def test_review_quotes_must_be_prose_of_the_named_part():
    code = "Here is the call:\n\n```python\nretry(other)\n```"
    calls = []

    def review(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return {"issues": [issue("contradicts", 2, "retry(other)"), issue("unsupported", 9, "x")]}
        return {"issues": []}

    def write(prompt, attempt):
        return f"{GOOD}\n\n{code}" if is_part(prompt, "Section A") else GOOD

    script = Script(write=write, review=review)
    article, steps = run(script)

    assert article.warnings == []
    retried = [s for s in steps if s.title == "submit_review" and s.failed]
    assert len(retried) == 1
    assert "issue 1: the quote is not a prose sentence of Part 2" in retried[0].result
    assert "issue 2: there is no Part 9" in retried[0].result
    assert script.prompts["Editor"] == []


def test_reviewer_that_never_answers_validly_is_reported_not_fatal():
    script = Script(review=lambda prompt: {"issues": [issue("repeated", 1, "not in the text")]})
    article, _ = run(script)
    assert article.warnings == ["Review could not be completed"]
    assert script.prompts["Editor"] == []


def test_only_sections_marked_for_code_are_asked_for_code():
    sections = outline()["sections"]
    sections[1]["code"] = True
    plan = Outline.model_validate(outline(sections=sections))
    briefs = [brief(plan, parts_of(plan), i) for i in range(len(parts_of(plan)))]
    asked = [b for b in briefs if "Include one short, realistic code snippet" in b]
    assert len(asked) == 1 and 'Write the section "## Section B"' in asked[0]
    assert sum("Do not include a code block." in b for b in briefs) == 5
