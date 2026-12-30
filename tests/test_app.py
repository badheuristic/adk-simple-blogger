"""Smoke test of the Streamlit UI with Pydantic AI's built-in test model."""

from pathlib import Path

from streamlit.testing.v1 import AppTest

APP = str(Path(__file__).parent.parent / "app.py")


def test_chat_turn_shows_reply_and_trace(monkeypatch):
    monkeypatch.setenv("MODEL", "test")
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception

    at.chat_input[0].set_value("Check this text please").run()
    assert not at.exception

    assert len(at.chat_message) == 2  # user + assistant
    labels = [e.label for e in at.expander]
    assert any("check_style" in label for label in labels)  # tool call in trace
    assert any("Prompt" in label for label in labels)


def test_second_turn_adds_turn_picker(monkeypatch):
    monkeypatch.setenv("MODEL", "test")
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.chat_input[0].set_value("one").run()
    at.chat_input[0].set_value("two").run()
    assert not at.exception
    assert len(at.chat_message) == 4
    assert at.session_state.selected_turn == 1


def test_trace_panel_toggles(monkeypatch):
    monkeypatch.setenv("MODEL", "test")
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.chat_input[0].set_value("Check this text please").run()
    assert any("check_style" in e.label for e in at.expander)

    at.button(key="trace_toggle").click().run()
    assert not at.exception
    assert not at.expander  # trace hidden
    assert len(at.chat_message) == 2  # conversation still there

    at.button(key="trace_toggle").click().run()
    assert any("check_style" in e.label for e in at.expander)
