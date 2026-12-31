"""Block editor: fixes style and review findings one paragraph or code block at a time.

Python splits a part into blocks the same way the style gate does, sends only
the flagged block (with its neighbours as context) to the Editor, and puts
the replacement back. Blocks without findings are never sent, so they cannot
drift. A code block must come back as a code block, and prose as prose.
"""

import re
from dataclasses import dataclass

from pydantic_ai import Agent, ModelRetry, RunContext

from style_gate import MIN_PARAGRAPH_WORDS, StyleFinding

FENCE = re.compile(r"^ {0,3}(```|~~~)")

INSTRUCTIONS = f"""
You fix one paragraph or one code block of a technical blog post. You get the
text to fix, its findings from the style gate or the reviewer, and the text
before and after it for context. Fix each finding by its rule:

CASE short_paragraph: expand the paragraph to at least {MIN_PARAGRAPH_WORDS} words with
  specifics that follow from the context (a worked example, a failure case,
  a trade-off), or turn a one-line lead-in into a sentence ending in ":".
CASE long_list_item: rewrite the item in at most 30 words, or turn the whole
  list into a prose paragraph.
CASE heading: turn the heading into a sentence that opens the paragraph.
CASE horizontal_rule: remove it.
CASE em_dash, emoji, ai_ism, numbered_paragraph, numbered_heading: change
  only the words the finding points at.
CASE incorrect: correct the quoted claim or line of code as the finding says.
  If the finding does not say what is right, remove the claim.
CASE contradicts: change the quoted text so it agrees with what the finding
  says the other section or the code does.
CASE unsupported: remove the quoted claim or make it general, and rewrite the
  sentence so it still reads naturally. Never invent a replacement number,
  version or name, and never leave a placeholder.
CASE code_syntax: the code block does not parse. Fix the error the finding
  names and change nothing else.

Rules for every case:
- Keep every fact, number, name and code identifier the text already has,
  except what a finding asks you to change.
- Add no claims the context does not support.
- Never refer to other sections or parts ("as discussed earlier", "Part 2").
- Output only the replacement. For a paragraph: no headings, no notes, no
  code fence around it. For a code block: the whole corrected block inside
  its code fence, in the same language.
"""


@dataclass
class EditTarget:
    is_code: bool = False


def is_code_block(text: str) -> bool:
    return bool(FENCE.match(text))


def split_blocks(body: str) -> list[tuple[int, str]]:
    """(start line, text) per block; a fenced code block is one block."""
    blocks: list[tuple[int, str]] = []
    current: list[str] = []
    start = 0
    in_fence = False

    def flush() -> None:
        if current:
            blocks.append((start, "\n".join(current)))
            current.clear()

    for number, line in enumerate(body.splitlines(), start=1):
        if FENCE.match(line):
            if not in_fence:
                flush()
                start = number
            current.append(line)
            in_fence = not in_fence
            if not in_fence:
                flush()
            continue
        if in_fence:
            current.append(line)
            continue
        if not line.strip():
            flush()
            continue
        if not current:
            start = number
        current.append(line)
    flush()
    return blocks


def findings_by_block(
    blocks: list[tuple[int, str]], findings: list[StyleFinding]
) -> dict[int, list[StyleFinding]]:
    """Group findings by the index of the block whose lines contain them."""
    grouped: dict[int, list[StyleFinding]] = {}
    for finding in findings:
        for index, (start, text) in enumerate(blocks):
            if start <= finding.line < start + len(text.splitlines()):
                grouped.setdefault(index, []).append(finding)
                break
    return grouped


def edit_prompt(blocks: list[tuple[int, str]], index: int, findings: list[StyleFinding]) -> str:
    before = blocks[index - 1][1] if index > 0 else "(start of the part)"
    after = blocks[index + 1][1] if index + 1 < len(blocks) else "(end of the part)"
    listed = "\n".join(f"- {f.rule}: {f.excerpt}" for f in findings)
    return (
        f"Text before:\n{before}\n\n"
        f"{'Code block' if is_code_block(blocks[index][1]) else 'Paragraph'} to fix:\n"
        f"{blocks[index][1]}\n\n"
        f"Text after:\n{after}\n\n"
        f"Findings:\n{listed}\n"
    )


def make_editor(model) -> Agent[EditTarget, str]:
    editor = Agent(
        model, name="Editor", instructions=INSTRUCTIONS, deps_type=EditTarget, retries=2
    )

    @editor.output_validator
    def replacement_has_the_right_shape(ctx: RunContext[EditTarget], text: str) -> str:
        lines = text.strip().splitlines()
        if ctx.deps.is_code:
            if len(lines) < 2 or not FENCE.match(lines[0]) or not FENCE.match(lines[-1]):
                raise ModelRetry("Return the whole corrected code block inside its code fence.")
            return text.strip()
        if any(line.lstrip().startswith("#") for line in lines):
            raise ModelRetry("Return prose only, without headings.")
        if lines and FENCE.match(lines[0]):
            raise ModelRetry("Return the paragraph itself, not wrapped in a code fence.")
        return text.strip()

    return editor
