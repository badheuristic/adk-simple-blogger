"""Deterministic style gate for the blog writer. Plain Python, no LLM.

Markdown handling (kept deliberately simple):
- Text is split into blocks on blank lines.
- Fenced code blocks (``` or ~~~) are skipped entirely.
- A block is "prose" unless it is a heading, list, blockquote, table, or
  horizontal rule. Only prose blocks get the paragraph rules.
- Words are whitespace-separated tokens.
"""

import re
from dataclasses import dataclass

MIN_PARAGRAPH_WORDS = 50
MAX_LIST_ITEM_WORDS = 30

AI_ISMS = (
    "delve",
    "delves",
    "delving",
    "it's important to note",
    "it is important to note",
    "it's worth noting",
    "it is worth noting",
    "in today's fast-paced",
    "ever-evolving",
    "game-changer",
    "a testament to",
    "unlock the power",
    "let's dive in",
    "in the realm of",
    "rich tapestry",
    "dive into",
    "deep dive",
    "demystify",
    "demystifying",
    "at the heart of",
    "bridge the gap",
    "unprecedented",
    "seamless",
    "seamlessly",
)

_AI_ISM_RE = re.compile(
    r"\b(" + "|".join(re.escape(p) for p in AI_ISMS) + r")\b", re.IGNORECASE
)
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF\uFE0F]")
_HR_RE = re.compile(r"^ {0,3}([-*_])( *\1){2,} *$")
_FENCE_RE = re.compile(r"^ {0,3}(```|~~~)")
_NOT_PROSE_RE = re.compile(r"^ {0,3}(#|>|\||[-*+] |\d+[.)] )")
_LIST_ITEM_RE = re.compile(r"^ {0,3}([-*+]|\d+[.)]) ")
_HEADING_RE = re.compile(r"^ {0,3}#+\s+(.*)$")
_MARKED_NUMBER_RE = re.compile(
    r"^(\d+[.):]|\(\d+\)|step \d+[:.]?|part \d+[:.]?|[ivx]+[.)])(\s|$)", re.IGNORECASE
)
_BARE_NUMBER_RE = re.compile(r"^\d+\s+\S")
_NUMBERED_PROSE_RE = re.compile(
    r"^(\(\d+\)|step \d+[:.]|\*\*\d+[.)]\*\*)\s", re.IGNORECASE
)


@dataclass(frozen=True)
class StyleFinding:
    """`line` is the 1-based line where the offending block starts."""

    rule: str
    line: int
    excerpt: str


def numbered_headings(headings: list[str]) -> list[str]:
    """Headings that number themselves.

    "1. Intro", "3) Errors" and "Step 2: Act" always count. A bare leading
    number ("1 Intro") counts only when two or more headings use one, so a
    single "10 Mistakes to Avoid" is allowed.
    """
    marked = {h for h in headings if _MARKED_NUMBER_RE.match(h)}
    bare = {h for h in headings if _BARE_NUMBER_RE.match(h)} - marked
    flagged = marked | (bare if len(bare) >= 2 else set())
    return [h for h in headings if h in flagged]


def _blocks(text: str) -> list[tuple[int, list[str]]]:
    """Return (start_line, lines) per block. A fenced code block is one block
    with lines == ["```"] so callers can see where code sits but not its text."""
    blocks, current, start, in_fence = [], [], 0, False
    for number, line in enumerate(text.splitlines(), start=1):
        if _FENCE_RE.match(line):
            if current:
                blocks.append((start, current))
                current = []
            if not in_fence:
                blocks.append((number, ["```"]))
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not line.strip():
            if current:
                blocks.append((start, current))
                current = []
            continue
        if not current:
            start = number
        current.append(line)
    if current:
        blocks.append((start, current))
    return blocks


def _list_items(start: int, lines: list[str]) -> list[tuple[int, str]]:
    """Split a list block into (line, text) items; wrapped lines join their item."""
    items = []
    for i, line in enumerate(lines):
        if _LIST_ITEM_RE.match(line) or not items:
            items.append((start + i, _LIST_ITEM_RE.sub("", line, count=1)))
        else:
            items[-1] = (items[-1][0], items[-1][1] + " " + line)
    return items


def _excerpt(text: str, limit: int = 60) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 3] + "..."


def check_style(text: str) -> list[StyleFinding]:
    """Return every style violation in `text`. Empty list means pass.

    Plain "1. " starts a Markdown ordered list and is allowed; "(1)",
    "Step 1:" and "**1.**" at the start of a prose paragraph are not. A
    one-line lead-in ending in ":" right before code or a list is not a
    paragraph, so it is exempt from the length rule.
    """
    findings = []
    headings: list[tuple[int, str, str]] = []
    blocks = _blocks(text)
    for index, (start, lines) in enumerate(blocks):
        if lines == ["```"]:
            continue
        block = "\n".join(lines)
        next_lines = blocks[index + 1][1] if index + 1 < len(blocks) else [""]

        if any(_HR_RE.match(line) for line in lines):
            findings.append(StyleFinding("horizontal_rule", start, _excerpt(block)))
            continue

        if m := _EMOJI_RE.search(block):
            findings.append(StyleFinding("emoji", start, m.group()))
        if "—" in block:
            findings.append(StyleFinding("em_dash", start, _excerpt(block)))
        for m in _AI_ISM_RE.finditer(block):
            findings.append(StyleFinding("ai_ism", start, m.group()))

        for i, line in enumerate(lines):
            if m := _HEADING_RE.match(line):
                headings.append((start + i, m.group(1).strip(), line.strip()))
        if _LIST_ITEM_RE.match(lines[0]):
            for item_line, item in _list_items(start, lines):
                words = len(item.split())
                if words > MAX_LIST_ITEM_WORDS:
                    findings.append(
                        StyleFinding(
                            "long_list_item",
                            item_line,
                            f"{words} words (max {MAX_LIST_ITEM_WORDS}), write it as a "
                            f"paragraph: {_excerpt(item)}",
                        )
                    )
        if _NOT_PROSE_RE.match(lines[0]):
            continue
        if _NUMBERED_PROSE_RE.match(lines[0].lstrip()):
            findings.append(StyleFinding("numbered_paragraph", start, _excerpt(block)))
        is_lead_in = (
            len(lines) == 1
            and block.rstrip().endswith(":")
            and (next_lines == ["```"] or _LIST_ITEM_RE.match(next_lines[0]))
        )
        words = len(block.split())
        if words < MIN_PARAGRAPH_WORDS and not is_lead_in:
            findings.append(
                StyleFinding(
                    "short_paragraph",
                    start,
                    f"{words} words (min {MIN_PARAGRAPH_WORDS}): {' '.join(block.split())}",
                )
            )
    flagged = set(numbered_headings([title for _, title, _ in headings]))
    findings += [
        StyleFinding("numbered_heading", line, raw)
        for line, title, raw in headings
        if title in flagged
    ]
    return sorted(findings, key=lambda f: f.line)
