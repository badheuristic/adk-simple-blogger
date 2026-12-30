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

    assert len(at.chat_message) == 2
    labels = [e.label for e in at.expander]
    assert any("check_style" in label for label in labels)
    assert any("Prompt" in label for label in labels)


def test_trace_shows_latest_turn(monkeypatch):
    monkeypatch.setenv("MODEL", "test")
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.chat_input[0].set_value("first question").run()
    at.chat_input[0].set_value("second question").run()
    assert not at.exception
    assert len(at.chat_message) == 4
    prompts = [e.label for e in at.sidebar.expander if e.label.startswith("Prompt")]
    assert prompts == ["Prompt · second question"]


def test_missing_api_key_shows_error(monkeypatch):
    monkeypatch.setenv("MODEL", "gemini-flash-latest")
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *args, **kwargs: False)
    at = AppTest.from_file(APP, default_timeout=30).run()
    assert not at.exception
    assert "GOOGLE_API_KEY" in at.error[0].value


def test_trace_renders_in_sidebar(monkeypatch):
    monkeypatch.setenv("MODEL", "test")
    at = AppTest.from_file(APP, default_timeout=30).run()
    at.chat_input[0].set_value("Check this text please").run()
    assert any("check_style" in e.label for e in at.sidebar.expander)
    assert not at.main.expander
