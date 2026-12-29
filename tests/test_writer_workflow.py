"""Routing and retry tests for WriterWorkflow, using stub agents (no LLM)."""

import asyncio

from google.adk.agents import BaseAgent
from google.adk.events import Event, EventActions
from google.adk.runners import InMemoryRunner
from google.genai import types

from agents.agent import WriterWorkflow

GOOD = " ".join(["word"] * 55)  # passes the style gate
BAD = "Too short."  # fails the style gate
PASS = {"verdict": "pass", "findings": []}
GAP = {"verdict": "content_gap", "findings": ["missing section"]}
DRIFT = {"verdict": "meaning_drift", "findings": ["changed a fact"]}


MODES = []  # (agent, mode it was given)
LOG = []  # module-level: pydantic would copy a list passed as a field


class Stub(BaseAgent):
    """Each run pops the next state delta from `outputs` and logs its name."""

    outputs: list

    async def _run_async_impl(self, ctx):
        LOG.append(self.name)
        MODES.append((self.name, ctx.session.state.get(f"{self.name}_mode")))
        yield Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            actions=EventActions(state_delta=self.outputs.pop(0)),
        )


def run(drafts, posts, reviews, max_repair_cycles=3):
    LOG.clear()
    MODES.clear()
    workflow = WriterWorkflow(
        name="Writer",
        drafter=Stub(name="drafter", outputs=[{"blog_draft": d} for d in drafts]),
        humanizer=Stub(name="humanizer", outputs=[{"blog_post": p} for p in posts]),
        semantic_checker=Stub(
            name="checker", outputs=[{"semantic_findings": r} for r in reviews]
        ),
        max_repair_cycles=max_repair_cycles,
    )

    async def go():
        runner = InMemoryRunner(agent=workflow, app_name="test")
        session = await runner.session_service.create_session(app_name="test", user_id="u")
        text = None
        async for event in runner.run_async(
            user_id="u",
            session_id=session.id,
            new_message=types.Content(role="user", parts=[types.Part(text="go")]),
        ):
            if event.content and event.content.parts and event.content.parts[0].text:
                text = event.content.parts[0].text
        return text

    return asyncio.run(go()), list(LOG)


def test_passes_first_time():
    text, log = run(["draft"], [GOOD], [PASS])
    assert text == GOOD
    assert log == ["drafter", "humanizer", "checker"]


def test_content_gap_goes_back_to_drafter():
    text, log = run(["d1", "d2"], [GOOD, GOOD], [GAP, PASS])
    assert text == GOOD
    assert log == ["drafter", "humanizer", "checker", "drafter", "humanizer", "checker"]


def test_meaning_drift_goes_back_to_humanizer_only():
    text, log = run(["d1"], [GOOD, GOOD], [DRIFT, PASS])
    assert text == GOOD
    assert log == ["drafter", "humanizer", "checker", "humanizer", "checker"]


def test_style_failure_goes_back_to_humanizer_and_rechecks():
    text, log = run(["d1"], [BAD, GOOD], [PASS, PASS])
    assert text == GOOD
    assert log == ["drafter", "humanizer", "checker", "humanizer", "checker"]


def test_exhausted_retries_report_failure():
    text, log = run(["d1"], [BAD, BAD], [PASS, PASS], max_repair_cycles=1)
    assert text.startswith("WRITER FAILED")
    assert "short_paragraph" in text
    assert log.count("humanizer") == 2


def test_writer_tool_result_is_not_validated_as_semantic_review():
    # AgentTool validates against the last sub-agent's output_schema; a
    # "WRITER FAILED" string would otherwise crash as invalid JSON.
    from google.adk.tools.agent_tool import _get_output_schema
    from agents.agent import robust_blog_writer

    assert _get_output_schema(robust_blog_writer) is None


def test_each_agent_is_told_which_case_applies():
    run(["d1", "d2"], [GOOD, GOOD, BAD, GOOD], [GAP, DRIFT, PASS, PASS])
    assert [m for m in MODES if m[0] != "checker"] == [
        ("drafter", "first_draft"),
        ("humanizer", "first_pass"),
        ("drafter", "fix_content_gaps"),   # after content_gap
        ("humanizer", "first_pass"),       # fresh rewrite of the new draft
        ("humanizer", "fix_meaning_drift"),
        ("humanizer", "fix_style"),
    ]
