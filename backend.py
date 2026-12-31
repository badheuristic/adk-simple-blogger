"""Pydantic AI backend for the Streamlit UI.

The Blogger agent only routes. Text to check goes to `check_style`. Topics go
to output functions that run fixed Python pipelines, and their result is the
turn's reply unchanged:

- `plan_outline`: Planner -> outline.
- `write_post`: Planner (unless the current outline is reused) -> Writer,
  which drafts the whole article in one call. Python splits it into parts;
  the style gate checks each part and the Editor fixes flagged paragraphs.
  One Reviewer call and one Checker call then read the whole article, and a
  part with missing points is rewritten on its own.

Each turn returns the reply plus a flat list of trace steps; a pipeline's
steps follow the call that ran it.
"""

import asyncio
import os
import threading
import time
from dataclasses import asdict, dataclass, field

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

from dotenv import load_dotenv
from google.genai.types import HttpRetryOptions
from pydantic_ai import Agent, ModelRetry, RunContext, ToolOutput
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import ModelMessage
from pydantic_ai.models import Model
from pydantic_ai.models.google import GoogleModel
from pydantic_ai.providers.google import GoogleProvider

from planner import Outline, make_planner, to_markdown
from style_gate import check_style as _check_style
from tracing import Lane, LiveRun, Step, dedupe_instructions, traced_run
from writer import PIPELINE_LIMITS, make_team, write_article

load_dotenv()

AGENT_NAME = "Blogger"
INSTRUCTIONS = """
You are a writing assistant for technical blog posts. You route each message
to the right tool; you never write outlines or articles yourself.

CASE 1: the user gives you text to check.
  Call the `check_style` tool with the exact text, then explain each finding
  in one short line and suggest a fix.

CASE 2: the user gives only a topic, or asks for an outline or plan.
  Call `plan_outline` with the topic and any audience, angle or scope the
  user asked for.

CASE 3: the user asks to change the current outline.
  Call `plan_outline` with the original topic and `changes` describing what
  to change.

CASE 4: the user asks for a full post, article or draft.
  Call `write_post` with the topic, including any audience, angle or scope.
  Set `use_current_outline` to true only when the user refers to the current
  outline ("write it", "draft this"); then pass its title as the topic.

CASE 5: anything else (a question about writing, a greeting).
  Answer briefly and directly in Markdown.
"""


def model_name(variable: str = "MODEL") -> str:
    """A model from the environment, with Gemini names mapped to their provider.

    WRITER_MODEL and REVIEWER_MODEL, when set, are the models that draft and review the
    article; each falls back to MODEL.
    """
    name = os.getenv(variable) or os.getenv("MODEL", "gemini-flash-latest")
    if name == "test" or ":" in name:
        return name
    return f"google:{name}"


RETRY = HttpRetryOptions(attempts=5, initial_delay=2.0, max_delay=30.0)


def make_model(
    retry: HttpRetryOptions = RETRY, http_client=None, variable: str = "MODEL"
) -> Model | str:
    """The configured model; Gemini retries rate limits and server errors with backoff."""
    name = model_name(variable)
    if not name.startswith("google:"):
        return name
    provider = GoogleProvider(retry_options=retry, http_client=http_client)
    return GoogleModel(name.removeprefix("google:"), provider=provider)


def check_style(text: str) -> list[dict]:
    """Check Markdown text against the blog style rules.

    Returns one finding per violation (rule, line, excerpt); empty means pass.
    """
    return [asdict(f) for f in _check_style(text)]


@dataclass
class Session:
    """What carries over between turns of one conversation."""

    history: list[ModelMessage] = field(default_factory=list)
    outline: Outline | None = None


@dataclass
class TurnDeps:
    outline: Outline | None = None
    live: LiveRun = field(default_factory=lambda: LiveRun(AGENT_NAME))
    warnings: list[str] = field(default_factory=list)


@dataclass
class Turn:
    prompt: str
    output: str = ""
    steps: list[Step] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    seconds: float = 0.0
    requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    usage_by_model: dict[str, dict[str, int]] = field(default_factory=dict)
    error: str = ""


def planner_prompt(topic: str, changes: str, current: Outline | None) -> str:
    if changes and current is not None:
        return (
            f"Topic: {topic}\n\nCurrent plan:\n\n{to_markdown(current)}\n"
            f"Revise the current plan with these changes and keep the rest:\n{changes}\n"
        )
    return f"Topic: {topic}"


def require_topic(topic: str) -> str:
    topic = topic.strip()
    if not topic:
        raise ModelRetry("`topic` is empty. Pass the topic the user asked about.")
    return topic


def make_agent(model=None, writer_model=None, reviewer_model=None) -> Agent[TurnDeps, str]:
    writer_model = writer_model or model or make_model(variable="WRITER_MODEL")
    reviewer_model = reviewer_model or model or make_model(variable="REVIEWER_MODEL")
    model = model or make_model()
    planner = make_planner(model)
    team = make_team(model, writer_model, reviewer_model)

    async def run_planner(ctx: RunContext[TurnDeps], prompt: str, lane: Lane) -> Outline:
        result = await traced_run(
            planner, prompt, lane, usage=ctx.usage, usage_limits=PIPELINE_LIMITS
        )
        ctx.deps.outline = result.output
        return result.output

    async def plan_outline(ctx: RunContext[TurnDeps], topic: str, changes: str = "") -> str:
        """Plan a blog post outline, or revise the current one, and return it."""
        topic = require_topic(topic)
        lane = ctx.deps.live.nested_lane(ctx.tool_call_id)
        outline = await run_planner(ctx, planner_prompt(topic, changes, ctx.deps.outline), lane)
        return to_markdown(outline)

    async def write_post(
        ctx: RunContext[TurnDeps], topic: str, use_current_outline: bool = False
    ) -> str:
        """Write a full blog post on `topic`, reusing the current outline if asked."""
        outline = ctx.deps.outline if use_current_outline else None
        if outline is None:
            topic = require_topic(topic)
        lane = ctx.deps.live.nested_lane(ctx.tool_call_id)
        if outline is None:
            outline = await run_planner(ctx, planner_prompt(topic, "", None), lane)
        article = await write_article(team.sharing(ctx.usage), outline, lane)
        ctx.deps.warnings.extend(article.warnings)
        return article.markdown

    agent = Agent(
        model,
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        deps_type=TurnDeps,
        tools=[check_style],
        output_type=[
            ToolOutput(plan_outline, name="plan_outline"),
            ToolOutput(write_post, name="write_post"),
            str,
        ],
    )

    @agent.instructions
    def current_outline(ctx: RunContext[TurnDeps]) -> str:
        if ctx.deps.outline is None:
            return "There is no current outline."
        return f'The current outline is "{ctx.deps.outline.title}".'

    return agent


def usage_by_model(lane: Lane) -> dict[str, dict[str, int]]:
    """Requests and tokens per model name, over every model response in `lane`."""
    totals: dict[str, dict[str, int]] = {}
    for response in lane.responses():
        total = totals.setdefault(
            response.model_name or "unknown", {"requests": 0, "input_tokens": 0, "output_tokens": 0}
        )
        total["requests"] += 1
        total["input_tokens"] += response.usage.input_tokens or 0
        total["output_tokens"] += response.usage.output_tokens or 0
    return totals


def finish_steps(lane: Lane, error: str) -> list[Step]:
    steps = dedupe_instructions(lane.snapshot())
    for step in steps:
        step.running = False
        if error and step.kind == "tool" and not step.result:
            step.result, step.failed = error, True
    return steps


async def run_turn_async(
    agent: Agent[TurnDeps, str], prompt: str, session: Session, lane: Lane
) -> Turn:
    """Run one user turn, recording it live into `lane`; update `session` on success.

    Model and run failures are returned on the Turn and leave `session` as it was.
    """
    turn = Turn(prompt=prompt)
    deps = TurnDeps(outline=session.outline, live=LiveRun(agent.name or AGENT_NAME))
    start = time.perf_counter()
    try:
        result = await traced_run(
            agent, prompt, lane, history=session.history, live=deps.live, deps=deps
        )
    except AgentRunError as error:
        turn.seconds = time.perf_counter() - start
        turn.error = f"{type(error).__name__}: {error}"
        turn.steps = finish_steps(lane, turn.error)
        return turn
    turn.seconds = time.perf_counter() - start
    turn.output = result.output
    turn.warnings = deps.warnings
    turn.steps = finish_steps(lane, "")
    usage = result.usage
    turn.requests = usage.requests
    turn.tool_calls = sum(step.kind in ("tool", "check") for step in turn.steps)
    turn.input_tokens = usage.input_tokens or 0
    turn.output_tokens = usage.output_tokens or 0
    turn.usage_by_model = usage_by_model(lane)
    session.history = result.all_messages()
    session.outline = deps.outline
    return turn


def run_turn(agent: Agent[TurnDeps, str], prompt: str, session: Session) -> Turn:
    """Run one user turn to completion."""
    return asyncio.run(run_turn_async(agent, prompt, session, Lane()))


class LiveTurn:
    """A turn running in a background thread, observable while it runs."""

    def __init__(self, agent: Agent[TurnDeps, str], prompt: str, session: Session) -> None:
        self.prompt = prompt
        self.lane = Lane()
        self.started = time.perf_counter()
        self._turn: Turn | None = None
        self._error: BaseException | None = None
        self._thread = threading.Thread(
            target=self._run, args=(agent, prompt, session), daemon=True
        )
        self._thread.start()

    def _run(self, agent, prompt, session) -> None:
        try:
            self._turn = asyncio.run(run_turn_async(agent, prompt, session, self.lane))
        except BaseException as error:
            self._error = error

    @property
    def done(self) -> bool:
        return not self._thread.is_alive()

    @property
    def seconds(self) -> float:
        return time.perf_counter() - self.started

    def steps(self) -> list[Step]:
        return dedupe_instructions(self.lane.snapshot())

    def result(self) -> Turn:
        """The finished Turn; re-raises anything the turn raised besides run errors."""
        self._thread.join()
        if self._error is not None:
            raise self._error
        return self._turn
