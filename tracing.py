"""Trace steps: a flat, UI-friendly view of what agents and checks did.

Work is recorded live into a tree while it runs:

- `LiveRun` is one agent run. Its messages are refreshed after every model
  request and every round of tool calls.
- `Lane` is an ordered list of runs, plain steps (stages, checks) and sub-lanes.
  Concurrent work gets its own sub-lane, reserved up front, so the order of
  the trace does not depend on which task finishes first.

`Lane.snapshot()` flattens the tree into steps at any moment, from any thread.
"""

import json
import threading
from dataclasses import dataclass, field
from typing import Literal

from pydantic_ai import Agent
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ModelResponse,
    RetryFeedbackPart,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ThinkingPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

StepKind = Literal[
    "stage", "instructions", "prompt", "model", "tool", "check", "retry", "pending"
]

LOCK = threading.RLock()


@dataclass
class Step:
    kind: StepKind
    agent: str
    title: str
    body: str = ""
    result: str = ""
    meta: str = ""
    failed: bool = False
    running: bool = False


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
                elif isinstance(part, RetryFeedbackPart):
                    steps.append(Step("retry", agent, "Retry", str(part.content), failed=True))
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


@dataclass
class LiveRun:
    agent: str
    messages: list[ModelMessage] = field(default_factory=list)
    waiting: bool = False
    active: bool = True
    nested: dict[str, "Lane"] = field(default_factory=dict)

    def nested_lane(self, tool_call_id: str) -> "Lane":
        with LOCK:
            return self.nested.setdefault(tool_call_id, Lane())

    def update(self, messages: list[ModelMessage], waiting: bool, active: bool = True) -> None:
        with LOCK:
            self.messages, self.waiting, self.active = list(messages), waiting, active

    def responses(self) -> list[ModelResponse]:
        """Every model response of this run and of the work its tool calls ran."""
        with LOCK:
            own = [m for m in self.messages if isinstance(m, ModelResponse)]
            return own + [r for lane in self.nested.values() for r in lane.responses()]

    def snapshot(self) -> list[Step]:
        with LOCK:
            nested = {call_id: lane.snapshot() for call_id, lane in self.nested.items()}
            steps = steps_from_messages(self.messages, self.agent, nested)
            if self.active:
                for step in steps:
                    if step.kind == "tool" and not step.result and step.agent == self.agent:
                        step.running = True
            if self.waiting:
                steps.append(Step("pending", self.agent, "Waiting for the model", running=True))
            return steps


class Lane:
    def __init__(self) -> None:
        self.items: list[Step | LiveRun | Lane] = []

    def add(self, item):
        with LOCK:
            self.items.append(item)
        return item

    def lane(self) -> "Lane":
        return self.add(Lane())

    def responses(self) -> list[ModelResponse]:
        with LOCK:
            return [r for item in self.items if not isinstance(item, Step) for r in item.responses()]

    def snapshot(self) -> list[Step]:
        with LOCK:
            steps: list[Step] = []
            for item in self.items:
                steps.extend(item.snapshot() if not isinstance(item, Step) else [item])
            return steps


async def traced_run(agent, prompt: str, lane: Lane, history=(), live: LiveRun | None = None, **kwargs):
    """Run `agent`, recording its messages into `lane` as the run progresses."""
    history = list(history)
    live = lane.add(live or LiveRun(agent.name))
    async with agent.iter(prompt, message_history=history, **kwargs) as run:
        try:
            async for node in run:
                messages = run.all_messages()[len(history):]
                waiting = Agent.is_model_request_node(node)
                if waiting and node.request not in messages:
                    messages = [*messages, node.request]
                live.update(messages, waiting=waiting)
        finally:
            live.update(run.all_messages()[len(history):], waiting=False, active=False)
    return run.result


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
