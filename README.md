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
  4-6 sections of 2-3 points, and 1-3 conclusion points. Pydantic validates
  the counts, the point lengths and that headings are unnumbered. Validation
  errors go back to the model, up to 3 retries. The outline is the reply
  as-is.
- **A full post:** `write_post` runs a fixed Python pipeline (`writer.py`) on
  a new outline, or on the current one for "write it":
  1. **Draft:** the opening, every section and the conclusion are written at
     the same time. Each Writer sees the whole plan and its own points.
     Python adds the title and headings.
  2. **Style:** the style gate checks each part. Each flagged paragraph goes
     alone to the Editor (`editor.py`), with its neighbours as context, up to
     2 rounds. Paragraphs without findings are never rewritten.
  3. **Review:** one Reviewer call (`reviewer.py`) reads the whole article. It
     looks for repetition and contradictions between parts, and for claims a
     model cannot back up. Each issue quotes a prose sentence, and Python
     checks that the sentence exists. Only the quoted paragraph is edited.
  4. **Coverage:** one Checker call (`checker.py`) confirms every point of
     every part by quoting a sentence from that part, and Python checks the
     quotes. A part with missing points is rewritten from its current text,
     up to 2 rounds.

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
- prose paragraphs under 50 words.

The 50-word rule skips headings, lists, quotes, tables, code blocks and
one-line lead-ins ending in ":". These rules flag known patterns; they do not
detect AI writing.

## Tests and evals

```sh
uv run pytest                                   # scripted model, no API calls
uv run python -m evals.run                      # 5 fixed topics, real model
uv run python -m evals.run --judge <run id>     # rerun the Reviewer on saved articles
uv run python -m evals.run --report             # compare every run so far
```

Each eval run appends its scores to `evals/results.jsonl` and saves the
articles under `evals/outputs/`. Scores are requests, latency, tokens, words,
style findings and warnings per post. The judge scores in `evals/judged.jsonl`
come from the pipeline's own Reviewer, so they favour this pipeline's
articles.
