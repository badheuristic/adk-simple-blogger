"""Backend trace tests with a scripted model (no LLM calls)."""

from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import backend
from planner import MAX_OUTLINE_RETRIES
from tests.test_planner import outline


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


def routed(planner_outline):
    """Blogger calls plan_outline; the Planner submits `planner_outline`."""

    def model(messages, info):
        if any(t.name == "submit_outline" for t in info.output_tools):
            return ModelResponse(parts=[ToolCallPart("submit_outline", planner_outline)])
        return ModelResponse(parts=[ToolCallPart("plan_outline", {"topic": "retries"})])

    return FunctionModel(model)


def test_topic_returns_planner_outline_as_reply():
    agent = backend.make_agent(routed(outline()))
    turn, history = backend.run_turn(agent, "Write about retries", [])

    assert turn.error == ""
    assert turn.output.startswith("# Retries That Do Not Melt Your Database\n")
    assert turn.requests == 2
    assert turn.tool_calls == 2


def test_planner_steps_follow_the_plan_outline_call():
    agent = backend.make_agent(routed(outline()))
    turn, _ = backend.run_turn(agent, "Write about retries", [])

    names = [(s.agent, s.kind, s.title) for s in turn.steps if s.kind in ("tool", "prompt")]
    assert names == [
        ("Blogger", "prompt", "Prompt"),
        ("Blogger", "tool", "plan_outline"),
        ("Planner", "prompt", "Prompt"),
        ("Planner", "tool", "submit_outline"),
    ]


def test_failed_planner_reports_error_with_its_attempts():
    agent = backend.make_agent(routed(outline(title="1. Numbered")))
    turn, history = backend.run_turn(agent, "Write about retries", [])

    assert "UnexpectedModelBehavior" in turn.error
    assert history == []
    planner_calls = [s for s in turn.steps if s.agent == "Planner" and s.kind == "tool"]
    assert len(planner_calls) == MAX_OUTLINE_RETRIES + 1
    assert all(s.failed for s in planner_calls)
