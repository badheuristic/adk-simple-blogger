"""Writer pipeline tests with a scripted model (no LLM calls)."""

import asyncio

import pytest
from pydantic_ai.exceptions import UnexpectedModelBehavior

from editor import findings_by_block, split_blocks
from planner import Outline
from style_gate import check_style
from tests.scripted import (
    BAD,
    GOOD,
    LABELS,
    Script,
    article,
    checklist,
    cover_all,
    is_rewrite,
    outline,
)
from tracing import Lane, dedupe_instructions
from writer import (
    MAX_CONTENT_ROUNDS,
    MAX_DRAFT_RETRIES,
    MAX_STYLE_ROUNDS,
    article_brief,
    code_findings,
    heading_findings,
    make_team,
    parts_of,
    split_article,
    write_article,
)

PLAN = Outline.model_validate(outline())
OTHER = " ".join(["other"] * 55)
FIXED = " ".join(["fixed"] * 55)


def run(script: Script):
    lane = Lane()
    result = asyncio.run(write_article(make_team(script.model()), PLAN, lane))
    return result, dedupe_instructions(lane.snapshot())


def stages(steps):
    return {s.title: s for s in steps if s.kind == "stage"}


def drafting(bodies: dict):
    """A Writer that drafts `bodies` and answers every rewrite with GOOD."""
    return lambda prompt, attempt: GOOD if is_rewrite(prompt) else article(bodies)


def test_parts_are_opening_sections_and_conclusion():
    assert [p.label for p in parts_of(PLAN)] == LABELS


def test_brief_is_the_plan_and_one_instruction():
    text = article_brief(PLAN)
    assert text.startswith("Plan of the post:\n\n# Retries That Do Not Melt Your Database")
    assert text.endswith("\nWrite the post.\n")


def test_brief_shows_where_code_is_suggested():
    sections = outline()["sections"]
    sections[1]["code"] = True
    text = article_brief(Outline.model_validate(outline(sections=sections)))
    assert "## Section B\n\n*Code example suggested.*" in text
    assert text.count("Code example suggested") == 1


def test_draft_is_split_at_headings_outside_code():
    draft = f"# A Title\n\n{GOOD}\n\n## Section A\n\n{OTHER}\n\n```sh\n## not a heading\n```\n\n## Conclusion\n\n{GOOD}"
    headings, bodies = split_article(draft)
    assert headings == ["Section A", "Conclusion"]
    assert bodies == [GOOD, f"{OTHER}\n\n```sh\n## not a heading\n```", GOOD]


def test_headings_inside_code_blocks_are_not_findings():
    body = f"{GOOD}\n\n```python\n# a comment\n```\n\n### Stray heading"
    assert [f.excerpt for f in heading_findings(body)] == ["### Stray heading"]


def test_blocks_keep_code_fences_whole_and_map_findings():
    body = f"{GOOD}\n\n{BAD}\nHere:\n```python\nx = 1\n\ny = 2\n```\n\n{OTHER}"
    blocks = split_blocks(body)
    assert [text.splitlines()[0] for _, text in blocks] == [GOOD, BAD, "```python", OTHER]
    grouped = findings_by_block(blocks, check_style(body))
    assert list(grouped) == [1]


def test_clean_article_takes_one_draft_one_review_and_one_check():
    script = Script()
    result, steps = run(script)

    headings = [line for line in result.markdown.splitlines() if line.startswith("#")]
    assert headings == [
        "# Retries That Do Not Melt Your Database",
        "## Section A", "## Section B", "## Section C", "## Section D",
        "## Conclusion",
    ]
    assert result.warnings == []
    assert stages(steps)["Draft"].meta == "6 parts"
    assert all(stages(steps)[label].meta == "passed" for label in LABELS)
    assert [len(script.prompts[a]) for a in ("Writer", "Reviewer", "Checker")] == [1, 1, 1]
    assert script.prompts["Editor"] == []


def test_draft_with_other_headings_is_sent_back():
    def write(prompt, attempt):
        return article(headings=["Section A", "Conclusion"]) if attempt == 1 else article()

    script = Script(write=write)
    result, steps = run(script)

    assert result.warnings == []
    retries = [s for s in steps if s.kind == "retry"]
    assert len(retries) == 1
    assert "## Section A\n## Section B\n## Section C\n## Section D\n## Conclusion" in retries[0].body


def test_draft_with_an_empty_part_is_sent_back():
    def write(prompt, attempt):
        return article({"Section C": ""}) if attempt == 1 else article()

    result, steps = run(Script(write=write))

    assert result.warnings == []
    retries = [s for s in steps if s.kind == "retry"]
    assert len(retries) == 1 and 'These parts have no text: "## Section C".' in retries[0].body


def test_draft_that_never_matches_the_plan_fails_the_article():
    script = Script(write=lambda prompt, attempt: GOOD)
    lane = Lane()
    with pytest.raises(UnexpectedModelBehavior):
        asyncio.run(write_article(make_team(script.model()), PLAN, lane))

    assert len(script.prompts["Writer"]) == 1 + MAX_DRAFT_RETRIES
    assert stages(lane.snapshot())["Draft"].failed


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


def test_a_part_with_missing_points_is_rewritten_with_the_article_as_context():
    def check(prompt):
        coverage = cover_all(prompt)
        bodies, points = checklist(prompt)
        for n, (part, point) in enumerate(points):
            if bodies[part - 1].startswith("other") and point == "Second point.":
                coverage["points"][n].update(covered=False, evidence="")
        return coverage

    script = Script(write=drafting({"Section B": OTHER}), check=check)
    result, steps = run(script)

    assert result.warnings == []
    rewrites = [p for p in script.prompts["Writer"] if is_rewrite(p)]
    assert len(rewrites) == 1
    assert f"The post as it stands:\n\n# Retries That Do Not Melt Your Database\n\n{GOOD}" in rewrites[0]
    assert f"## Section B\n\n{OTHER}\n" in rewrites[0]
    assert rewrites[0].endswith(
        'Rewrite the section "## Section B". The coverage check found these points '
        "missing from it. Add them where they fit, keep the rest, and return only "
        "that part's body.\n\n- Second point.\n"
    )
    assert f"## Section B\n\n{GOOD}\n" in result.markdown
    assert len(script.prompts["Checker"]) == 2
    assert stages(steps)["Section B · adding 1 point"].meta == "passed"


def test_points_still_missing_after_rounds_are_reported():
    def check(prompt):
        coverage = cover_all(prompt)
        coverage["points"][-1].update(covered=False, evidence="")
        return coverage

    script = Script(check=check)
    result, _ = run(script)

    assert result.warnings == ["Conclusion: 1 point not covered"]
    rewrites = [p for p in script.prompts["Writer"] if is_rewrite(p, "the conclusion.")]
    assert len(rewrites) == MAX_CONTENT_ROUNDS
    assert len(script.prompts["Checker"]) == 1 + MAX_CONTENT_ROUNDS


def test_only_the_flagged_paragraph_is_edited():
    script = Script(
        write=drafting({"Section C": f"{GOOD}\n\n{BAD}\n\n{OTHER}"}), edit=lambda prompt: FIXED
    )
    result, _ = run(script)

    assert len(script.prompts["Editor"]) == 1
    editor_prompt = script.prompts["Editor"][0]
    assert f"Paragraph to fix:\n{BAD}\n" in editor_prompt
    assert f"Text before:\n{GOOD}" in editor_prompt and f"Text after:\n{OTHER}" in editor_prompt
    assert f"## Section C\n\n{GOOD}\n\n{FIXED}\n\n{OTHER}\n" in result.markdown
    assert result.warnings == []
    assert len(script.prompts["Checker"]) == 1


def test_paragraph_that_stays_bad_is_reported():
    script = Script(write=drafting({"Opening": f"{GOOD}\n\n{BAD}"}), edit=lambda prompt: BAD)
    result, steps = run(script)

    assert len(script.prompts["Editor"]) == MAX_STYLE_ROUNDS
    assert result.warnings == ["Opening: 1 style finding left"]
    assert stages(steps)["Opening"].failed


def test_checker_evidence_must_appear_in_the_text():
    calls = []

    def check(prompt):
        coverage = cover_all(prompt)
        calls.append(prompt)
        if len(calls) == 1:
            coverage["points"][0]["evidence"] = "a sentence that is not there"
        return coverage

    result, steps = run(Script(check=check))

    assert result.warnings == []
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

    result, steps = run(Script(write=drafting({"Opening": OTHER}), check=check))

    assert result.warnings == []
    retried = [s for s in steps if s.title == "submit_coverage" and s.failed]
    assert len(retried) == 1 and "evidence is not in Part 2" in retried[0].result


def test_checker_that_never_answers_validly_is_reported_not_fatal():
    def check(prompt):
        return {"points": [{"point": 1, "covered": True, "evidence": "not in the text"}]}

    result, _ = run(Script(check=check))
    assert result.warnings == ["Coverage could not be verified"]


def issue(kind, part, quote, reason="Backoff doubles, it does not triple."):
    return {"kind": kind, "part": part, "quote": quote, "reason": reason}


def test_review_issues_send_only_the_quoted_paragraph_to_the_editor():
    script = Script(
        write=drafting({"Section B": f"{GOOD}\n\n{OTHER}"}),
        review=lambda prompt: {"issues": [issue("incorrect", 3, "other other other")]},
        edit=lambda prompt: FIXED,
    )
    result, steps = run(script)

    assert len(script.prompts["Editor"]) == 1
    editor_prompt = script.prompts["Editor"][0]
    assert f"Paragraph to fix:\n{OTHER}\n" in editor_prompt
    assert '- incorrect: "other other other" (Backoff doubles, it does not triple.)' in editor_prompt
    assert f"## Section B\n\n{GOOD}\n\n{FIXED}\n" in result.markdown
    assert [i.kind for i in result.issues] == ["incorrect"]
    assert stages(steps)["Section B · 1 review issue"].meta == "fixed"
    checked, _ = checklist(script.prompts["Checker"][0])
    assert FIXED in checked[2]


CODE = "```python\nretry(other)\n```"
FIXED_CODE = "```python\nretry(other, jitter=True)\n```"


def test_review_quotes_must_be_in_the_named_part():
    calls = []

    def review(prompt):
        calls.append(prompt)
        if len(calls) == 1:
            return {"issues": [issue("contradicts", 2, "not there"), issue("unsupported", 9, "x")]}
        return {"issues": []}

    script = Script(review=review)
    result, steps = run(script)

    assert result.warnings == []
    retried = [s for s in steps if s.title == "submit_review" and s.failed]
    assert len(retried) == 1
    assert "issue 1: the quote is not in Part 2" in retried[0].result
    assert "issue 2: there is no Part 9" in retried[0].result
    assert script.prompts["Editor"] == []


def test_a_review_issue_in_code_sends_the_code_block_to_the_editor():
    script = Script(
        write=drafting({"Section A": f"{GOOD}\n\n{CODE}"}),
        review=lambda prompt: {"issues": [issue("incorrect", 2, "retry(other)", "Add jitter.")]},
        edit=lambda prompt: FIXED_CODE,
    )
    result, _ = run(script)

    assert len(script.prompts["Editor"]) == 1
    assert f"Code block to fix:\n{CODE}\n" in script.prompts["Editor"][0]
    assert f"## Section A\n\n{GOOD}\n\n{FIXED_CODE}\n" in result.markdown
    assert result.warnings == []


def test_a_code_block_must_come_back_as_a_code_block():
    replies = iter(["Just add jitter to the call.", FIXED_CODE])
    script = Script(
        write=drafting({"Section A": f"{GOOD}\n\n{CODE}"}),
        review=lambda prompt: {"issues": [issue("incorrect", 2, "retry(other)", "Add jitter.")]},
        edit=lambda prompt: next(replies),
    )
    result, steps = run(script)

    retries = [s for s in steps if s.kind == "retry" and s.agent == "Editor"]
    assert [s.body for s in retries] == ["Return the whole corrected code block inside its code fence."]
    assert FIXED_CODE in result.markdown


def test_snippets_that_do_not_parse_are_findings():
    body = "\n\n".join([
        GOOD,
        "```python\ndef retry(:\n    pass\n```",
        '```json\n{"key": "value",}\n```',
        "```python\nasync def run():\n    await call()\n\nawait run()\n```",
        '```json\n{"key": "value"}\n```',
        "```go\nfunc broken( {\n```",
    ])
    found = code_findings(body)
    assert [f.rule for f in found] == ["code_syntax", "code_syntax"]
    assert found[0].excerpt.startswith("Python does not parse:") and found[0].line == 3
    assert found[1].excerpt.startswith("JSON does not parse:")


def test_a_snippet_that_does_not_parse_is_fixed_by_the_editor():
    broken = "```python\ndef retry(:\n    pass\n```"
    script = Script(
        write=drafting({"Section D": f"{GOOD}\n\n{broken}"}), edit=lambda prompt: FIXED_CODE
    )
    result, _ = run(script)

    assert len(script.prompts["Editor"]) == 1
    assert "- code_syntax: Python does not parse:" in script.prompts["Editor"][0]
    assert f"## Section D\n\n{GOOD}\n\n{FIXED_CODE}\n" in result.markdown
    assert result.warnings == []


def test_reviewer_that_never_answers_validly_is_reported_not_fatal():
    script = Script(review=lambda prompt: {"issues": [issue("incorrect", 1, "not in the text")]})
    result, _ = run(script)
    assert result.warnings == ["Review could not be completed"]
    assert script.prompts["Editor"] == []


def test_the_writer_can_use_its_own_model():
    rest, writer = Script(), Script()
    team = make_team(rest.model(), writer.model())
    result = asyncio.run(write_article(team, PLAN, Lane()))

    assert result.warnings == []
    assert len(writer.prompts["Writer"]) == 1 and rest.prompts["Writer"] == []
    assert len(rest.prompts["Reviewer"]) == 1 and len(rest.prompts["Checker"]) == 1
    assert writer.prompts["Reviewer"] == [] and writer.prompts["Checker"] == []


def test_the_reviewer_can_use_its_own_model():
    rest, reviewer = Script(), Script()
    team = make_team(rest.model(), reviewer_model=reviewer.model())
    result = asyncio.run(write_article(team, PLAN, Lane()))

    assert result.warnings == []
    assert len(reviewer.prompts["Reviewer"]) == 1 and rest.prompts["Reviewer"] == []
    assert reviewer.prompts["Writer"] == [] and len(rest.prompts["Writer"]) == 1
