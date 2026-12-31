"""Backend routing and trace tests with a scripted model (no LLM calls)."""

from pydantic_ai import Agent
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import FunctionModel

import backend
from planner import MAX_OUTLINE_RETRIES, Outline
from tests.scripted import GOOD, Script, outline


def scripted(messages, info):
    """First request: call check_style. After the tool result: answer."""
    if len(messages) == 1:
        return ModelResponse(parts=[ToolCallPart("check_style", {"text": "Too short."})])
    return ModelResponse(parts=[TextPart("One paragraph is too short.")])


def test_turn_records_answer_usage_and_steps():
    session = backend.Session()
    turn = backend.run_turn(backend.make_agent(FunctionModel(scripted)), "Check: Too short.", session)

    assert turn.error == ""
    assert turn.output == "One paragraph is too short."
    assert turn.requests == 2 and turn.tool_calls == 1
    assert [s.kind for s in turn.steps] == ["instructions", "prompt", "model", "tool", "model"]
    assert len(session.history) == 4


def test_tool_call_and_result_share_one_step():
    agent = backend.make_agent(FunctionModel(scripted))
    turn = backend.run_turn(agent, "Check: Too short.", backend.Session())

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
    session = backend.Session()
    backend.run_turn(agent, "first", session)
    backend.run_turn(agent, "second", session)
    assert seen == [1, 3]


def test_errors_are_returned_not_raised():
    def boom(messages, info):
        raise ModelHTTPError(503, "scripted", body="model down")

    session = backend.Session()
    turn = backend.run_turn(backend.make_agent(FunctionModel(boom)), "hi", session)
    assert "model down" in turn.error
    assert session.history == []


def test_model_name_maps_gemini_to_google_provider(monkeypatch):
    monkeypatch.setenv("MODEL", "gemini-3.5-flash-lite")
    assert backend.model_name() == "google:gemini-3.5-flash-lite"
    monkeypatch.setenv("MODEL", "test")
    assert backend.model_name() == "test"


def test_topic_returns_planner_outline_as_reply():
    script = Script(blogger=("plan_outline", {"topic": "retries"}))
    session = backend.Session()
    turn = backend.run_turn(backend.make_agent(script.model()), "Retries", session)

    assert turn.error == ""
    assert turn.output.startswith("# Retries That Do Not Melt Your Database\n")
    assert turn.requests == 2 and turn.tool_calls == 2
    assert session.outline.title == "Retries That Do Not Melt Your Database"


def test_planner_steps_follow_the_plan_outline_call():
    script = Script(blogger=("plan_outline", {"topic": "retries"}))
    turn = backend.run_turn(backend.make_agent(script.model()), "Retries", backend.Session())

    names = [(s.agent, s.kind, s.title) for s in turn.steps if s.kind in ("tool", "prompt")]
    assert names == [
        ("Blogger", "prompt", "Prompt"),
        ("Blogger", "tool", "plan_outline"),
        ("Planner", "prompt", "Prompt"),
        ("Planner", "tool", "submit_outline"),
    ]


def test_changes_revise_the_current_outline():
    script = Script(blogger=("plan_outline", {"topic": "retries", "changes": "Add jitter."}))
    session = backend.Session(outline=Outline.model_validate(outline()))
    backend.run_turn(backend.make_agent(script.model()), "Add jitter", session)

    prompt = script.prompts["Planner"][0]
    assert "Current plan:" in prompt and "# Retries That Do Not Melt" in prompt
    assert prompt.endswith("Add jitter.\n")


def test_write_post_plans_then_drafts_the_whole_article():
    script = Script(blogger=("write_post", {"topic": "retries", "use_current_outline": False}))
    session = backend.Session()
    turn = backend.run_turn(backend.make_agent(script.model()), "Write it", session)

    assert turn.error == "" and turn.warnings == []
    assert len(script.prompts["Planner"]) == 1
    assert len(script.prompts["Writer"]) == 1
    assert turn.output.startswith("# Retries That Do Not Melt Your Database\n\n" + GOOD)
    assert session.outline is not None
    stages = [s.title for s in turn.steps if s.kind == "stage"]
    assert stages[:2] == ["Draft", "Opening"] and stages[-1] == "Conclusion"


def test_write_post_reuses_the_current_outline():
    script = Script(blogger=("write_post", {"topic": "", "use_current_outline": True}))
    session = backend.Session(outline=Outline.model_validate(outline()))
    turn = backend.run_turn(backend.make_agent(script.model()), "Write it", session)

    assert turn.error == ""
    assert script.prompts["Planner"] == []
    assert len(script.prompts["Writer"]) == 1


def test_blogger_is_told_about_the_current_outline():
    seen = []

    def model(messages, info):
        seen.append(messages[-1].instructions)
        return ModelResponse(parts=[TextPart("ok")])

    agent = backend.make_agent(FunctionModel(model))
    backend.run_turn(agent, "hi", backend.Session())
    backend.run_turn(agent, "hi", backend.Session(outline=Outline.model_validate(outline())))
    assert seen[0].endswith("There is no current outline.")
    assert seen[1].endswith('The current outline is "Retries That Do Not Melt Your Database".')


def test_failed_planner_reports_error_and_keeps_session():
    script = Script(blogger=("plan_outline", {"topic": "retries"}), plan=outline(title="1. Numbered"))
    previous = Outline.model_validate(outline())
    session = backend.Session(outline=previous)
    turn = backend.run_turn(backend.make_agent(script.model()), "Retries", session)

    assert "UnexpectedModelBehavior" in turn.error
    assert session.history == [] and session.outline is previous
    planner_calls = [s for s in turn.steps if s.agent == "Planner" and s.kind == "tool"]
    assert len(planner_calls) == MAX_OUTLINE_RETRIES + 1
    assert all(s.failed for s in planner_calls)


def test_write_post_without_topic_is_sent_back_to_the_blogger():
    calls = [("write_post", {"topic": " ", "use_current_outline": False}),
             ("write_post", {"topic": "token buckets", "use_current_outline": False})]

    class Retrying(Script):
        def __call__(self, messages, info):
            if self.prompts["Blogger"]:
                self.blogger = calls[1]
            return super().__call__(messages, info)

    script = Retrying(blogger=calls[0])
    turn = backend.run_turn(backend.make_agent(script.model()), "Rate limits", backend.Session())

    assert turn.error == ""
    assert script.prompts["Planner"] == ["Topic: token buckets"]
    failed = next(s for s in turn.steps if s.title == "write_post")
    assert failed.failed and "`topic` is empty" in failed.result


def test_gemini_retries_rate_limits(monkeypatch):
    import httpx2
    from google.genai.types import HttpRetryOptions

    from backend import make_model

    monkeypatch.setenv("MODEL", "gemini-test")
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key")
    statuses = []

    def handler(request):
        statuses.append(429 if not statuses else 200)
        if statuses[-1] == 429:
            return httpx2.Response(429, json={"error": {"code": 429, "message": "slow down", "status": "RESOURCE_EXHAUSTED"}})
        return httpx2.Response(200, json={
            "candidates": [{"content": {"role": "model", "parts": [{"text": "hello"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 1, "candidatesTokenCount": 1},
        })

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler), timeout=60)
    model = make_model(HttpRetryOptions(attempts=3, initial_delay=0, jitter=0), http_client=client)
    result = Agent(model).run_sync("hi")

    assert result.output == "hello" and statuses == [429, 200]


def test_usage_is_split_by_model():
    script = Script(blogger=("write_post", {"topic": "retries", "use_current_outline": False}))
    writer = Script()
    agent = backend.make_agent(script.model("small"), writer_model=writer.model("large"))
    turn = backend.run_turn(agent, "Write it", backend.Session())

    by_model = turn.usage_by_model
    assert by_model["large"]["requests"] == 1
    assert by_model["small"]["requests"] == turn.requests - 1
    assert sum(m["requests"] for m in by_model.values()) == turn.requests
    assert sum(m["input_tokens"] for m in by_model.values()) == turn.input_tokens
    assert sum(m["output_tokens"] for m in by_model.values()) == turn.output_tokens
