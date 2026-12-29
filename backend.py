"""Simple Pydantic AI backend for the Streamlit UI.

One agent, one tool. Each turn returns the answer plus a flat list of trace
steps (instructions, prompt, model responses, tool calls with their results)
that the UI renders. Later stages add more agents; every step already records
which agent produced it.
"""

import json
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Literal

os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")
os.environ.setdefault("PYDANTIC_AI_NO_VERSION_CHECK", "1")

from dotenv import load_dotenv
from pydantic_ai import Agent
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

from style_gate import check_style as _check_style

load_dotenv()

AGENT_NAME = "Blogger"
INSTRUCTIONS = """
You are a writing assistant for technical blog posts.

CASE 1: the user gives you text to check.
  Call the `check_style` tool with the exact text, then explain each finding
  in one short line and suggest a fix.

CASE 2: anything else (a topic, a question, a request for a draft).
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


def make_agent(model=None) -> Agent:
    return Agent(
        model or model_name(),
        name=AGENT_NAME,
        instructions=INSTRUCTIONS,
        tools=[check_style],
    )


# ---------------------------------------------------------------- trace

StepKind = Literal["instructions", "prompt", "model", "tool", "retry"]


@dataclass
class Step:
    kind: StepKind
    agent: str
    title: str
    body: str = ""  # Markdown text, or JSON for tool args
    result: str = ""  # tool result (JSON), only for kind == "tool"
    meta: str = ""  # short right-hand detail: duration, tokens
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


def steps_from_messages(messages: list[ModelMessage], agent: str) -> list[Step]:
    """Flatten messages into trace steps; a tool call and its result share a step."""
    steps: list[Step] = []
    tool_steps: dict[str, Step] = {}
    last_instructions = None
    for message in messages:
        if isinstance(message, ModelRequest):
            # Instructions ride on every request; show them once, or when they change.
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
                    f"{message.duration.total_seconds():.1f} s"
                    if getattr(message, "duration", None)
                    else "",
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
    return steps


def run_turn(
    agent: Agent, prompt: str, history: list[ModelMessage]
) -> tuple[Turn, list[ModelMessage]]:
    """Run one user turn. Never raises: errors are returned on the Turn."""
    turn = Turn(prompt=prompt)
    start = time.perf_counter()
    try:
        result = agent.run_sync(prompt, message_history=history)
    except Exception as error:  # surfaced in the UI, not swallowed
        turn.seconds = time.perf_counter() - start
        turn.error = f"{type(error).__name__}: {error}"
        turn.steps = [Step("prompt", agent.name or AGENT_NAME, "Prompt", prompt)]
        return turn, history
    turn.seconds = time.perf_counter() - start
    turn.output = str(result.output)
    turn.steps = steps_from_messages(result.new_messages(), agent.name or AGENT_NAME)
    usage = result.usage
    turn.requests = usage.requests
    turn.tool_calls = usage.tool_calls
    turn.input_tokens = usage.input_tokens or 0
    turn.output_tokens = usage.output_tokens or 0
    return turn, result.all_messages()
