"""Streamlit UI: chat with the agent and inspect each turn's trace.

Run with:  uv run streamlit run app.py
"""

import html
import time
from pathlib import Path

import streamlit as st
import streamlit_shadcn_ui as ui
from pydantic_ai.exceptions import UserError

import backend
from tracing import Step

STYLES = Path(__file__).with_name("styles.css")
REFRESH_SECONDS = 0.25

ICONS = {
    "instructions": ":material/description:",
    "prompt": ":material/person:",
    "model": ":material/auto_awesome:",
    "tool": ":material/build:",
    "retry": ":material/replay:",
    "check": ":material/rule:",
}

COPY_ICON = (
    '<svg class="copy" viewBox="0 0 24 24"><rect x="8" y="8" width="13" height="13" rx="3"/>'
    '<path d="M16 8V5.5A2.5 2.5 0 0 0 13.5 3h-8A2.5 2.5 0 0 0 3 5.5v8A2.5 2.5 0 0 0 5.5 16H8"/></svg>'
    '<svg class="done" viewBox="0 0 24 24"><path d="M5 12.5l4.5 4.5L19 7.5"/></svg>'
)

copy_button = st.components.v2.component(
    "copy_button",
    html=f'<button type="button" title="Copy" aria-label="Copy reply">{COPY_ICON}</button>',
    css="""
button {
  display: inline-flex; align-items: center; justify-content: center;
  width: 28px; height: 28px; padding: 0; border: none; border-radius: 8px;
  background: transparent; color: inherit; opacity: 0.55; cursor: pointer;
  transition: background 0.15s ease, opacity 0.15s ease;
}
button:hover { background: rgba(128, 128, 128, 0.16); opacity: 0.9; }
svg { width: 16px; height: 16px; fill: none; stroke: currentColor; stroke-width: 1.8;
      stroke-linecap: round; stroke-linejoin: round; }
.done, button.copied .copy { display: none; }
button.copied .done { display: block; }
""",
    js="""
export default function ({ parentElement, data }) {
  const button = parentElement.querySelector("button");
  button.onclick = async () => {
    await navigator.clipboard.writeText(data);
    button.classList.add("copied");
    button.title = "Copied";
    setTimeout(() => {
      button.classList.remove("copied");
      button.title = "Copy";
    }, 1500);
  };
}
""",
)


def model_label() -> str:
    model = backend.model_name()
    roles = [
        f"{role} {name}"
        for role, name in (
            ("writer", backend.model_name("WRITER_MODEL")),
            ("reviewer", backend.model_name("REVIEWER_MODEL")),
        )
        if name != model
    ]
    return " · ".join([model, *roles])


def new_chat() -> None:
    st.session_state.turns = []
    st.session_state.session = backend.Session()


def turn_label(turns: list[backend.Turn], index: int) -> str:
    prompt = " ".join(turns[index].prompt.split())
    if len(prompt) > 24:
        prompt = prompt[:24].rstrip() + "…"
    return f"Turn {index + 1} · {prompt}"


def render_header(has_turns: bool) -> None:
    title, actions = st.columns([3, 1], vertical_alignment="center")
    title.markdown(
        f'<p class="app-title">Blogger <span class="muted">· {model_label()}</span></p>',
        unsafe_allow_html=True,
    )
    with actions, st.container(horizontal=True, horizontal_alignment="right"):
        ui.button(
            "New chat",
            key="new_chat",
            variant="secondary",
            size="sm",
            disabled=not has_turns,
            on_click=new_chat,
        )


def render_reply(turn: backend.Turn, index: int) -> None:
    with st.chat_message("assistant", avatar=":material/edit_note:"):
        if turn.error:
            st.error(turn.error, icon=":material/error:")
            return
        for warning in turn.warnings:
            st.caption(f":orange[:material/warning:] {warning}")
        st.markdown(turn.output)
        copy_button(key=f"copy_{index}", data=turn.output)


def render_conversation(agent, prompt: str | None, trace_slot) -> None:
    turns = st.session_state.turns
    if not turns and not prompt:
        st.markdown(
            '<p class="muted">Start a conversation below. The trace panel shows '
            "each reply's model calls and tool calls.</p>",
            unsafe_allow_html=True,
        )
    for index, turn in enumerate(turns):
        with st.chat_message("user", avatar=":material/person:"):
            st.markdown(turn.prompt)
        render_reply(turn, index)
    if prompt:
        with st.chat_message("user", avatar=":material/person:"):
            st.markdown(prompt)
        with st.chat_message("assistant", avatar=":material/edit_note:"):
            with st.spinner("Working…"):
                live = backend.LiveTurn(agent, prompt, st.session_state.session)
                while not live.done:
                    render_live(trace_slot, live, len(turns) + 1)
                    time.sleep(REFRESH_SECONDS)
                turn = live.result()
        turns.append(turn)
        st.rerun()


def render_step(step: Step, show_agent: bool) -> None:
    prefix = f"{step.agent} · " if show_agent else ""
    if step.kind == "pending":
        st.markdown(
            f'<p class="trace-pending"><span class="spinner"></span>'
            f"{html.escape(prefix + step.title)}</p>",
            unsafe_allow_html=True,
        )
        return
    if step.kind == "stage":
        state = "running" if step.running else "failed" if step.failed else "passed"
        meta = "working…" if step.running else step.meta
        st.markdown(
            f'<p class="trace-stage {state}">{html.escape(step.agent)} · '
            f'{html.escape(step.title)} <span>{html.escape(meta)}</span></p>',
            unsafe_allow_html=True,
        )
        return
    if step.kind == "check":
        icon = ":material/error:" if step.failed else ICONS["check"]
        with st.expander(f"{prefix}`{step.title}`  :gray[{step.meta}]", icon=icon):
            st.code(step.result, language="json", wrap_lines=True)
        return
    if step.kind == "tool":
        icon = ":material/error:" if step.failed else ICONS["tool"]
        label = f"{prefix}`{step.title}`"
        if step.running:
            icon, label = ":material/progress_activity:", label + "  :gray[running…]"
        with st.expander(label, icon=icon):
            st.caption("Arguments")
            st.code(step.body or "{}", language="json")
            st.caption("Error" if step.failed else "Result")
            st.code(step.result or "(no result)", language="json", wrap_lines=True)
        return

    label = prefix + step.title
    if step.kind == "prompt":
        label += " · " + (step.body[:60] + "…" if len(step.body) > 60 else step.body)
    if step.meta:
        label += f"  :gray[{step.meta}]"
    with st.expander(label, icon=ICONS[step.kind]):
        if step.kind == "instructions":
            st.code(step.body, language="markdown", wrap_lines=True)
        else:
            st.markdown(step.body or "_(empty)_")


def turn_summary(turn: backend.Turn) -> str:
    if turn.error:
        return f"{turn.seconds:.1f} s · failed"
    requests = f"{turn.requests} model request" + ("" if turn.requests == 1 else "s")
    calls = f"{turn.tool_calls} tool call" + ("" if turn.tool_calls == 1 else "s")
    tokens = f"{turn.input_tokens:,} in / {turn.output_tokens:,} out tokens"
    return f"{turn.seconds:.1f} s · {requests} · {calls} · {tokens}"


def render_steps(steps: list[Step]) -> None:
    show_agent = len({s.agent for s in steps}) > 1
    for step in steps:
        render_step(step, show_agent)


def render_live(slot, live: backend.LiveTurn, number: int) -> None:
    steps = live.steps()
    with slot.container():
        st.markdown('<p class="trace-title">Trace</p>', unsafe_allow_html=True)
        st.caption(f"Turn {number} · running · {live.seconds:.1f} s")
        render_steps(steps)


def render_trace() -> None:
    turns = st.session_state.turns
    st.markdown('<p class="trace-title">Trace</p>', unsafe_allow_html=True)
    if not turns:
        st.markdown('<p class="muted">Nothing to show yet.</p>', unsafe_allow_html=True)
        return

    latest = len(turns) - 1
    selected = ui.select(
        "",
        options=list(range(len(turns))),
        index=latest,
        format_func=lambda i: turn_label(turns, i),
        key=f"turn_select_{len(turns)}",
    )
    turn = turns[latest if selected is None else selected]
    st.caption(turn_summary(turn))
    render_steps(turn.steps)
    if turn.error:
        st.error(turn.error, icon=":material/error:")


def main() -> None:
    st.set_page_config(
        page_title="Blogger",
        page_icon=":material/edit_note:",
        layout="centered",
        initial_sidebar_state="expanded",
    )
    st.html(STYLES)
    st.session_state.setdefault("turns", [])
    st.session_state.setdefault("session", backend.Session())

    if "agent" not in st.session_state:
        try:
            st.session_state.agent = backend.make_agent()
        except UserError as error:
            st.error(str(error), icon=":material/error:")
            st.stop()

    render_header(has_turns=bool(st.session_state.turns))
    prompt = st.chat_input("Ask for a draft, or paste text to check its style")
    trace_slot = st.sidebar.empty()
    render_conversation(st.session_state.agent, prompt, trace_slot)
    with trace_slot.container():
        render_trace()


main()
