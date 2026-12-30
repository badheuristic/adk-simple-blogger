"""Pydantic AI backend for the Streamlit UI.

The Blogger agent checks text with `check_style` and hands topics to the
Planner through the `plan_outline` output function, whose outline becomes the
turn's reply unchanged. Each turn returns the reply plus a flat list of trace
steps; the Planner's steps follow the `plan_outline` call that ran it.
"""

import json
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Literal

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

from dotenv import load_dotenv
from pydantic_ai import Agent, RunContext, ToolOutput, capture_run_messages
from pydantic_ai.exceptions import AgentRunError
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

from planner import make_planner, to_markdown
from style_gate import check_style as _check_style

load_dotenv()

AGENT_NAME = "Blogger"
INSTRUCTIONS = """
You are a writing assistant for technical blog posts.

CASE 1: the user gives you text to check.
  Call the `check_style` tool with the exact text, then explain each finding
  in one short line and suggest a fix.

CASE 2: the user gives a topic, or asks for a post or an outline.
  Call `plan_outline` with the topic and any audience, angle or scope the
  user asked for. Its result is shown to the user as your reply.

CASE 3: the user asks to change an outline you produced.
  Call `plan_outline` with the original topic plus the requested changes.

CASE 4: anything else (a question about writing, a greeting).
  Answer briefly and directly in Markdown.
"""


def model_name() -> str:
    """MODEL from the environment, with Gemini names mapped to their provider."""
    name = os.getenv("MODEL", "gemini-flash-latest")
    if name == "test" or ":" in name:
        return name
    return f"google:{name}"


def check_style(text: str) -> list[dict]:
    """Check Markdown text against the blog style rules.

    Returns one finding per violation (rule, line, excerpt); empty means pass.
    """
    return [asdict(f) for f in _check_style(text)]


@dataclass
class TurnDeps:
    nested_steps: dict[str, list["Step"]] = field(default_factory=dict)


def make_agent(model=None) -> Agent[TurnDeps, str]:
    model = model or model_name()
    planner = make_planner(model)

    async def plan_outline(ctx: RunContext[TurnDeps], topic: str) -> str:
        """Plan a blog post outline for a topic and return it as Markdown."""
        with capture_run_messages() as messages:
            try:
                result = await planner.run(topic, usage=ctx.usage)
            finally:
                ctx.deps.nested_steps[ctx.tool_call_id] = steps_from_messages(
                    messages, planner.name
                )
        return to_markdown(result.output)

    return Agent(
        model,
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        deps_type=TurnDeps,
        tools=[check_style],
        output_type=[ToolOutput(plan_outline, name="plan_outline"), str],
    )


StepKind = Literal["instructions", "prompt", "model", "tool", "retry"]


@dataclass
class Step:
    kind: StepKind
    agent: str
    title: str
    body: str = ""
    result: str = ""
    meta: str = ""
    failed: bool = False


@dataclass
class Turn:
    prompt: str
    output: str = ""
    steps: list[Step] = field(default_factory=list)
    seconds: float = 0.0
    requests: int = 0
    tool_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    error: str = ""


def _json(value) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def steps_from_messages(
    messages: list[ModelMessage],
    agent: str,
    nested: dict[str, list[Step]] | None = None,
) -> list[Step]:
    """Flatten messages into trace steps; a tool call and its result share a step.

    `nested` maps a tool call id to the steps of the agent that call ran; they
    are placed right after the call.
    """
    nested = nested or {}
    steps: list[Step] = []
    tool_steps: dict[str, Step] = {}
    last_instructions = None
    for message in messages:
        if isinstance(message, ModelRequest):
            if message.instructions and message.instructions != last_instructions:
                last_instructions = message.instructions
                steps.append(
                    Step("instructions", agent, "Instructions", message.instructions.strip())
                )
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    steps.append(Step("instructions", agent, "System prompt", part.content))
                elif isinstance(part, UserPromptPart):
                    content = part.content if isinstance(part.content, str) else str(part.content)
                    steps.append(Step("prompt", agent, "Prompt", content))
                elif isinstance(part, ToolReturnPart):
                    step = tool_steps.get(part.tool_call_id)
                    if step is not None:
                        step.result = _json(part.content)
                        step.failed = part.outcome != "success"
                elif isinstance(part, RetryPromptPart):
                    step = tool_steps.get(part.tool_call_id) if part.tool_name else None
                    if step is not None:
                        step.result, step.failed = str(part.content), True
                    else:
                        steps.append(
                            Step("retry", agent, "Retry", str(part.content), failed=True)
                        )
        elif isinstance(message, ModelResponse):
            text = "\n\n".join(
                p.content for p in message.parts if isinstance(p, TextPart) and p.content
            )
            thinking = [p for p in message.parts if isinstance(p, ThinkingPart)]
            calls = [p for p in message.parts if isinstance(p, ToolCallPart)]
            usage = message.usage
            meta = " · ".join(
                x
                for x in (
                    f"{message.duration.total_seconds():.1f} s" if message.duration else "",
                    f"{usage.input_tokens:,} in / {usage.output_tokens:,} out" if usage else "",
                )
                if x
            )
            summary = text or (
                "Calls " + ", ".join(f"`{c.tool_name}`" for c in calls) if calls else ""
            )
            if thinking:
                summary = "*Thinking hidden*\n\n" + summary
            steps.append(Step("model", agent, message.model_name or "Model", summary, meta=meta))
            for call in calls:
                step = Step("tool", agent, call.tool_name, _json(call.args))
                tool_steps[call.tool_call_id] = step
                steps.append(step)
                steps.extend(nested.get(call.tool_call_id, []))
    return steps


def run_turn(
    agent: Agent[TurnDeps, str], prompt: str, history: list[ModelMessage]
) -> tuple[Turn, list[ModelMessage]]:
    """Run one user turn. Model and run failures are returned on the Turn."""
    turn = Turn(prompt=prompt)
    deps = TurnDeps()
    name = agent.name or AGENT_NAME
    start = time.perf_counter()
    with capture_run_messages() as messages:
        try:
            result = agent.run_sync(prompt, message_history=history, deps=deps)
        except AgentRunError as error:
            turn.seconds = time.perf_counter() - start
            turn.error = f"{type(error).__name__}: {error}"
            turn.steps = steps_from_messages(messages[len(history):], name, deps.nested_steps)
            for step in turn.steps:
                if step.kind == "tool" and not step.result:
                    step.result, step.failed = turn.error, True
            return turn, history
    turn.seconds = time.perf_counter() - start
    turn.output = result.output
    turn.steps = steps_from_messages(result.new_messages(), name, deps.nested_steps)
    usage = result.usage
    turn.requests = usage.requests
    turn.tool_calls = sum(step.kind == "tool" for step in turn.steps)
    turn.input_tokens = usage.input_tokens or 0
    turn.output_tokens = usage.output_tokens or 0
    return turn, result.all_messages()
