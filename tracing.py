"""Trace steps: a flat, UI-friendly view of what agents and checks did."""

import json
from dataclasses import dataclass
from typing import Literal

from pydantic_ai import capture_run_messages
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

StepKind = Literal["stage", "instructions", "prompt", "model", "tool", "check", "retry"]


@dataclass
class Step:
    kind: StepKind
    agent: str
    title: str
    body: str = ""
    result: str = ""
    meta: str = ""
    failed: bool = False


def to_json(value) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return value
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


def _model_meta(message: ModelResponse) -> str:
    parts = []
    if message.duration:
        parts.append(f"{message.duration.total_seconds():.1f} s")
    if message.usage:
        parts.append(f"{message.usage.input_tokens:,} in / {message.usage.output_tokens:,} out")
    return " · ".join(parts)


def steps_from_messages(
    messages: list[ModelMessage],
    agent: str,
    nested: dict[str, list[Step]] | None = None,
) -> list[Step]:
    """Flatten messages into trace steps; a tool call and its result share a step.

    `nested` maps a tool call id to the steps of the work that call ran; they
    are placed right after the call. Instructions are shown once, and again
    only when they change.
    """
    nested = nested or {}
    steps: list[Step] = []
    tool_steps: dict[str, Step] = {}
    last_instructions = None
    for message in messages:
        if isinstance(message, ModelRequest):
            if message.instructions and message.instructions != last_instructions:
                steps.append(
                    Step("instructions", agent, "Instructions", message.instructions.strip())
                )
                last_instructions = message.instructions
            for part in message.parts:
                if isinstance(part, SystemPromptPart):
                    steps.append(Step("instructions", agent, "System prompt", part.content))
                elif isinstance(part, UserPromptPart):
                    content = part.content if isinstance(part.content, str) else str(part.content)
                    steps.append(Step("prompt", agent, "Prompt", content))
                elif isinstance(part, ToolReturnPart):
                    step = tool_steps.get(part.tool_call_id)
                    if step is not None:
                        step.result = to_json(part.content)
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
            calls = [p for p in message.parts if isinstance(p, ToolCallPart)]
            summary = text or (
                "Calls " + ", ".join(f"`{c.tool_name}`" for c in calls) if calls else ""
            )
            if any(isinstance(p, ThinkingPart) for p in message.parts):
                summary = "*Thinking hidden*\n\n" + summary
            steps.append(
                Step("model", agent, message.model_name or "Model", summary, meta=_model_meta(message))
            )
            for call in calls:
                step = Step("tool", agent, call.tool_name, to_json(call.args))
                tool_steps[call.tool_call_id] = step
                steps.append(step)
                steps.extend(nested.get(call.tool_call_id, []))
    return steps


async def traced_run(agent, prompt: str, steps: list[Step], history=(), **kwargs):
    """Run `agent` and append its trace steps, also when the run fails."""
    history = list(history)
    with capture_run_messages() as messages:
        try:
            return await agent.run(prompt, message_history=history, **kwargs)
        finally:
            steps.extend(steps_from_messages(messages[len(history):], agent.name))


def dedupe_instructions(steps: list[Step]) -> list[Step]:
    """Keep only the first instructions step per agent and text."""
    seen = set()
    kept = []
    for step in steps:
        if step.kind == "instructions":
            if (step.agent, step.body) in seen:
                continue
            seen.add((step.agent, step.body))
        kept.append(step)
    return kept
