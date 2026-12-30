"""Backend trace tests with a scripted model (no LLM calls)."""

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import backend


def scripted(messages, info):
    """First request: call check_style. After the tool result: answer."""
    if len(messages) == 1:
        return ModelResponse(parts=[ToolCallPart("check_style", {"text": "Too short."})])
    return ModelResponse(parts=[TextPart("One paragraph is too short.")])


def test_turn_records_answer_usage_and_steps():
    agent = backend.make_agent(FunctionModel(scripted))
    turn, history = backend.run_turn(agent, "Check: Too short.", [])

    assert turn.error == ""
    assert turn.output == "One paragraph is too short."
    assert turn.requests == 2 and turn.tool_calls == 1
    assert [s.kind for s in turn.steps] == ["instructions", "prompt", "model", "tool", "model"]
    assert len(history) == 4


def test_tool_call_and_result_share_one_step():
    agent = backend.make_agent(FunctionModel(scripted))
    turn, _ = backend.run_turn(agent, "Check: Too short.", [])

    tool = next(s for s in turn.steps if s.kind == "tool")
    assert tool.title == "check_style"
    assert '"text": "Too short."' in tool.body
    assert '"short_paragraph"' in tool.result
    assert not tool.failed


def test_history_carries_into_next_turn():
    seen = []

    def echo(messages, info):
        seen.append(len(messages))
        return ModelResponse(parts=[TextPart("ok")])

    agent = backend.make_agent(FunctionModel(echo))
    _, history = backend.run_turn(agent, "first", [])
    backend.run_turn(agent, "second", history)
    assert seen == [1, 3]


def test_errors_are_returned_not_raised():
    def boom(messages, info):
        raise ModelHTTPError(503, "scripted", body="model down")

    agent = backend.make_agent(FunctionModel(boom))
    turn, history = backend.run_turn(agent, "hi", [])
    assert "model down" in turn.error
    assert history == []


def test_model_name_maps_gemini_to_google_provider(monkeypatch):
    monkeypatch.setenv("MODEL", "gemini-3.5-flash-lite")
    assert backend.model_name() == "google:gemini-3.5-flash-lite"
    monkeypatch.setenv("MODEL", "test")
    assert backend.model_name() == "test"
