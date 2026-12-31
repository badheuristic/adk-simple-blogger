"""Live trace recording: steps appear while runs are in progress."""

import asyncio
import threading

from pydantic_ai import Agent, ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import backend
from tests.scripted import Script
from tracing import Lane, Step, traced_run


def test_snapshot_shows_waiting_model_and_running_tool():
    release_model = asyncio.Event()
    release_tool = asyncio.Event()
    seen = {}

    async def model(messages, info):
        if len(messages) == 1:
            await release_model.wait()
            return ModelResponse(parts=[ToolCallPart("slow", {})])
        return ModelResponse(parts=[TextPart("done")])

    agent = Agent(FunctionModel(function=model), name="Probe")

    @agent.tool_plain
    async def slow() -> str:
        await release_tool.wait()
        return "ok"

    async def main():
        lane = Lane()
        task = asyncio.create_task(traced_run(agent, "go", lane))
        await asyncio.sleep(0.01)
        seen["waiting"] = [(s.kind, s.running) for s in lane.snapshot()]
        release_model.set()
        await asyncio.sleep(0.01)
        seen["tool"] = [(s.kind, s.title, s.running) for s in lane.snapshot() if s.kind == "tool"]
        release_tool.set()
        await task
        seen["done"] = [s.running for s in lane.snapshot()]

    asyncio.run(main())
    assert seen["waiting"][-1] == ("pending", True)
    assert seen["tool"] == [("tool", "slow", True)]
    assert not any(seen["done"])


def test_lanes_keep_their_reserved_order():
    lane = Lane()
    first, second = lane.lane(), lane.lane()
    second.add(Step("stage", "Writer", "B"))
    first.add(Step("stage", "Writer", "A"))
    assert [s.title for s in lane.snapshot()] == ["A", "B"]


def test_live_turn_streams_steps_then_returns_the_turn():
    gate = threading.Event()
    script = Script(blogger=("write_post", {"topic": "retries"}))
    original = script.write

    def write(prompt, attempt):
        gate.wait(5)
        return original(prompt, attempt)

    script.write = write
    live = backend.LiveTurn(backend.make_agent(script.model()), "Write it", backend.Session())
    for _ in range(200):
        if any(s.kind == "stage" for s in live.steps()):
            break
        threading.Event().wait(0.01)
    partial = live.steps()
    assert not live.done
    assert any(s.agent == "Planner" for s in partial)
    assert any(s.kind == "stage" and s.running for s in partial)

    gate.set()
    turn = live.result()
    assert turn.error == "" and turn.output.startswith("# Retries")
    assert not any(s.running for s in turn.steps)


def test_text_output_retries_are_shown():
    replies = iter(["bad", "good"])
    agent = Agent(
        FunctionModel(lambda messages, info: ModelResponse(parts=[TextPart(next(replies))])),
        name="Editor",
        retries=2,
    )

    @agent.output_validator
    def reject_bad(text: str) -> str:
        if text == "bad":
            raise ModelRetry("Return prose only.")
        return text

    lane = Lane()
    asyncio.run(traced_run(agent, "fix", lane))
    retries = [s for s in lane.snapshot() if s.kind == "retry"]
    assert [(s.body, s.failed) for s in retries] == [("Return prose only.", True)]
