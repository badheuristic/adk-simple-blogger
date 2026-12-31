# Blogger agent

A Pydantic AI agent that plans and writes technical blog posts, with a
Streamlit chat UI that shows a live trace of every model call, tool call and
check. It replaced an earlier Google ADK version. Its eval results are kept in
`evals/` for comparison.

## Running it

```sh
uv run streamlit run app.py
```

It reads `MODEL` and `GOOGLE_API_KEY` from `.env`. Set `MODEL=test` to run the
UI without API calls. Gemini requests are retried with backoff on rate limits
and server errors.

## How a message is handled

The Blogger agent (`backend.py`) only routes. It never writes outlines or
articles itself.

- **Text to check:** the Blogger calls the `check_style` tool, then explains
  each finding and suggests a fix.
- **A topic, or a change to the outline:** `plan_outline` runs the Planner
  (`planner.py`), which returns a typed `Outline`. It has a title, an intro,
  4-6 sections of 2-3 points, and 1-3 conclusion points. It may suggest a
  code example for at most 2 sections; the Writer can skip it. Pydantic validates
  the counts, the point lengths and that headings are unnumbered. Validation
  errors go back to the model, up to 3 retries. The outline is the reply
  as-is.
- **A full post:** `write_post` runs a fixed Python pipeline (`writer.py`) on
  a new outline, or on the current one for "write it":
  1. **Draft:** one Writer call writes the whole post under the plan's exact
     headings, so later sections build on earlier ones. Python splits the
     draft at those headings and adds the title. A draft whose headings
     differ from the plan is sent back, up to 2 times.
  2. **Style:** the style gate checks each part, and Python and JSON
     snippets must parse. Each flagged paragraph or code block goes alone to
     the Editor (`editor.py`), with its neighbours as context, up to 2 rounds.
     Blocks without findings are never rewritten.
  3. **Review:** one Reviewer call (`reviewer.py`) reads the whole article for
     correctness: wrong claims, buggy code, contradictions, and claims a
     model cannot back up. Each issue quotes a sentence or a line of code,
     and Python checks that the quote exists. Only the quoted block is edited.
  4. **Coverage:** one Checker call (`checker.py`) confirms every point of
     every part by quoting a sentence from that part, and Python checks the
     quotes. A part with missing points is rewritten on its own, with the
     whole article as context, up to 2 rounds.

  Anything still wrong appears as a warning above the reply.
- **Anything else:** the Blogger answers directly.

The current outline carries over between turns, so "write it" or "add a
section on X" works on the outline you just saw.

## Style gate

`style_gate.py` is plain Python. It rejects:

- emoji, em dashes and horizontal rules;
- numbered headings and numbered prose paragraphs;
- list items over 30 words;
- a curated list of AI-isms;
- prose paragraphs under 25 words.

The 25-word rule skips headings, lists, quotes, tables, code blocks and
one-line lead-ins ending in ":". These rules flag known patterns; they do not
detect AI writing.

## Tests and evals

```sh
uv run pytest                          # scripted model, no API calls
uv run python -m evals.run             # 5 fixed topics, real model
uv run python -m evals.run --report    # compare every run so far
```

Each eval run appends requests, seconds and tokens per topic to
`evals/results.jsonl`. It saves every article as
`evals/outputs/<topic>/<run id>-<system>.md`, so all versions of a topic sit
side by side for reading. The `adk` files are the original ADK agent.
