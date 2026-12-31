import unittest

from style_checks import check_style


def paragraph(word_count: int) -> str:
    return " ".join(f"word{index}" for index in range(word_count))


class CheckStyleTests(unittest.TestCase):
    def test_accepts_paragraph_at_minimum_length(self) -> None:
        self.assertEqual(check_style(paragraph(50)), [])

    def test_reports_hard_fail_style_patterns(self) -> None:
        article = (
            paragraph(50)
            + " 🙂 — It's important to note that."
            + "\n\n---\n\n"
            + paragraph(50)
        )

        rules = {finding.rule for finding in check_style(article)}
        self.assertEqual(
            rules,
            {"emoji", "em_dash", "ai_ism", "horizontal_rule"},
        )

    def test_ignores_headings_lists_and_fenced_code_for_paragraph_length(self) -> None:
        article = """# Short heading

- Short list item
* Another short list item

1. First ordered item
2. Second ordered item

```text
---
— 🙂
```
"""

        self.assertEqual(check_style(article), [])

    def test_flags_numbered_short_prose_with_line_number(self) -> None:
        for prefix in ("1. ", "2) ", "(3) ", "Paragraph 4: "):
            with self.subTest(prefix=prefix):
                findings = check_style(f"# Heading\n\n{prefix}{paragraph(12)}")

                self.assertEqual(
                    {(finding.rule, finding.line) for finding in findings},
                    {("numbered_prose", 3), ("paragraph_min_words", 3)},
                )

    def test_flags_curated_ai_ism_case_insensitively(self) -> None:
        article = paragraph(50) + " We should DELVE INTO this topic."

        findings = check_style(article)

        self.assertEqual(
            [finding.rule for finding in findings],
            ["ai_ism"],
        )


if __name__ == "__main__":
    unittest.main()
