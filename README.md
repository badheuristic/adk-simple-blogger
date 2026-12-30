# Blogger agent

This Google ADK app creates an outline and a technical blog article. The root
agent calls a planner tool followed by a writer tool.

## Workflow

- The planner creates an outline. An outline checker verifies the title,
  introduction, 4-6 sections with 2-3 bullets each, and conclusion. Failed
  reviews return specific feedback to the planner.
- The writer workflow drafts and humanizes the article, then runs semantic
  review and deterministic style checks. Semantic findings route back to the
  drafter for content gaps or to the humanizer for meaning drift. Style
  findings go to the humanizer for targeted corrections.
- Every changed article goes through semantic review and the style gate again.
  The workflow allows at most three repair attempts and explicitly returns a
  failure result if the article still does not pass.

## Deterministic style checks

The style gate is implemented in `style_gate.py` and always runs as plain
Python inside the writer workflow. It rejects emoji, em dashes, Markdown
horizontal rules, numbered headings and numbered prose paragraphs, list items
over 30 words, curated AI-ism phrases, and prose paragraphs shorter than 50
words. Headings, lists, quotes, tables, fenced code blocks, and one-line
lead-ins ending in ":" before code or a list are excluded from the
paragraph-length check.

The curated phrase list is intentionally visible and should be adjusted with
tests as false positives or additional patterns are identified. These checks
flag known patterns; they do not determine whether text was written by AI.

## Streamlit UI

A chat UI with a per-turn trace (instructions, prompt, each model response with
timing and tokens, and every tool call with its arguments and result):

```sh
uv run streamlit run app.py
```

It uses the Pydantic AI backend in `backend.py` and reads `MODEL` and
`GOOGLE_API_KEY` from `.env`. Set `MODEL=test` to run it without API calls.

The Blogger agent routes each message:

- Text to check goes to the `check_style` tool.
- A topic goes to the Planner (`planner.py`) through the `plan_outline`
  output function. The Planner returns a typed `Outline`: a title, a short
  intro, 4-6 sections with 2-3 points each, and 1-3 conclusion points.
  Pydantic validates the counts, unnumbered headings, point length and the
  intro. Validation errors go back to the model as retries, and after 3
  failed retries the turn ends with an error. The validated outline is the
  reply, so the Blogger never retypes it.
- A request for a full post goes to `write_post`, a fixed Python pipeline:
  the Planner (or the current outline, for "write it"), then the Writer
  (`writer.py`), which handles the opening, each section and the conclusion
  as separate, concurrent parts that each see the whole plan. Python adds the
  title and headings. Each part goes through:
  1. Draft: the Writer writes the part.
  2. Coverage: the Checker (`checker.py`) answers a fixed checklist of the
     part's points, quoting the sentence that covers each one. Python rejects
     answers whose quote is not in the text. Missing points go back to the
     Writer, up to 2 times.
  3. Style: the style gate checks the part. Each flagged paragraph alone,
     with its neighbours as context, goes to the Editor (`editor.py`) and is
     replaced, up to 2 rounds. Unflagged paragraphs are never rewritten.
  4. Recheck: if the Editor changed anything, the Checker runs again.

  Anything still wrong is shown as a warning above the reply, and the trace
  shows every draft, check and edit.

The current outline carries over between turns, so "write it" or "add a
section on X" works on the outline you just reviewed.

## Validation

Run the tests (style gate rules and writer routing, no LLM calls) with:

```sh
uv run pytest
```
