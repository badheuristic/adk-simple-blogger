from style_gate import MIN_PARAGRAPH_WORDS, check_style

# 55 plain words, no violations.
LONG = " ".join(["word"] * 55)


def rules(text):
    return [f.rule for f in check_style(text)]


def test_clean_article_passes():
    text = f"# Title\n\n{LONG}\n\n## Section\n\n{LONG}\n"
    assert check_style(text) == []


def test_emoji():
    assert rules(f"{LONG} 🚀") == ["emoji"]


def test_em_dash():
    assert rules(f"{LONG} — {LONG}") == ["em_dash"]


def test_en_dash_and_hyphen_are_fine():
    assert rules(f"{LONG} 2020–2024 well-known") == []


def test_horizontal_rules():
    for hr in ("---", "***", "___", "- - -"):
        assert rules(f"{LONG}\n\n{hr}\n\n{LONG}") == ["horizontal_rule"], hr


def test_short_paragraph():
    findings = check_style("Too short.")
    assert [f.rule for f in findings] == ["short_paragraph"]
    assert findings[0].line == 1
    assert "2 words" in findings[0].excerpt


def test_paragraph_at_the_minimum_passes_and_one_below_fails():
    assert rules(" ".join(["word"] * MIN_PARAGRAPH_WORDS)) == []
    assert rules(" ".join(["word"] * (MIN_PARAGRAPH_WORDS - 1))) == ["short_paragraph"]


def test_headings_lists_quotes_tables_are_not_paragraphs():
    text = "\n\n".join([
        "## Short heading",
        "- one\n- two",
        "* star item",
        "1. first\n2. second",
        "> a short quote",
        "| a | b |\n|---|---|\n| 1 | 2 |",
    ])
    assert rules(text) == []


def test_code_blocks_are_ignored():
    text = f"{LONG}\n\n```python\nx = 1  # — 🚀 delve\n\n---\n```\n\n{LONG}"
    assert rules(text) == []


def test_numbered_prose_paragraphs():
    for prefix in ("(1)", "Step 1:", "**1.**"):
        assert rules(f"{prefix} {LONG}") == ["numbered_paragraph"], prefix


def test_markdown_ordered_list_is_not_numbered_prose():
    assert rules("1. short step\n2. another step") == []


def test_long_list_items_are_flagged():
    findings = check_style(f"- short item\n- {LONG}\n- also short")
    assert [(f.rule, f.line) for f in findings] == [("long_list_item", 2)]


def test_wrapped_list_item_counts_all_its_lines():
    words = " ".join(["word"] * 20)
    assert rules(f"- {words}\n  {words}") == ["long_list_item"]


def test_numbered_headings():
    for heading in ("## 1. Core Ideas", "### Step 2: Act", "## 3) Errors"):
        assert rules(f"{heading}\n\n{LONG}") == ["numbered_heading"], heading


def test_headings_with_numbers_elsewhere_are_fine():
    assert rules(f"## Python 3.12 Changes\n\n{LONG}") == []


def test_ai_isms_case_insensitive():
    findings = check_style(f"It's important to note that we Delve here. {LONG}")
    assert [(f.rule, f.excerpt) for f in findings] == [
        ("ai_ism", "It's important to note"),
        ("ai_ism", "Delve"),
    ]


def test_ai_isms_match_whole_words_only():
    assert rules(f"The delver used a gamechanger. {LONG}") == []


def test_line_numbers_point_at_block_start():
    findings = check_style(f"# Title\n\n{LONG}\n\nshort one")
    assert [(f.rule, f.line) for f in findings] == [("short_paragraph", 5)]


def test_lead_in_before_code_or_list_is_not_a_paragraph():
    assert rules(f"{LONG}\n\nHere is the loop:\n\n```python\nx = 1\n```") == []
    assert rules(f"{LONG}\n\nHere is the loop:\n```python\nx = 1\n```") == []
    assert rules(f"{LONG}\n\nThe phases are:\n\n- observe\n- act") == []


def test_short_paragraph_ending_in_colon_without_code_still_fails():
    assert rules(f"{LONG}\n\nThe phases are:\n\n{LONG}") == ["short_paragraph"]


def test_short_paragraph_finding_has_full_text():
    text = "one two three four five six seven eight nine ten eleven twelve"
    assert check_style(text)[0].excerpt.endswith(text)


def test_bare_numbers_count_only_as_a_run():
    run = f"## 1 Introduction\n\n{LONG}\n\n## 2 Design\n\n{LONG}"
    assert rules(run) == ["numbered_heading", "numbered_heading"]
    assert rules(f"## 10 Mistakes to Avoid\n\n{LONG}") == []
