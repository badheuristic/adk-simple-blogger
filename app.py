"""Streamlit UI: chat with the agent and inspect each turn's trace.

Run with:  uv run streamlit run app.py
"""

import streamlit as st

import backend

st.set_page_config(page_title="Blogger", page_icon=":material/edit_note:", layout="wide")

st.html(
    """
<style>
  @import url("https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&display=swap");
  /* SF on Apple devices, Inter elsewhere; icons and code keep their own fonts. */
  .stApp :is(p, li, h1, h2, h3, h4, label, input, textarea, button p) {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter",
                 "Helvetica Neue", Arial, sans-serif;
  }
  #MainMenu, footer, [data-testid="stToolbar"], [data-testid="stDecoration"] { display: none; }
  header[data-testid="stHeader"] { background: transparent; }
  .block-container { padding-top: 2rem; padding-bottom: 6rem; max-width: 1280px; }
  h1, h2, h3 { letter-spacing: -0.02em; font-weight: 600; }
  .app-title { font-size: 1.1rem; font-weight: 600; letter-spacing: -0.01em; margin: 0; }
  .st-key-trace_toggle [data-testid="stIconMaterial"] { font-size: 1.3rem; }
  .trace-title { font-size: 0.95rem; font-weight: 600; margin: 0.25rem 0 0; }
  /* Trace panel stays in view while the conversation scrolls. */
  .st-key-trace {
    position: sticky; top: 1rem; align-self: flex-start;
    max-height: calc(100vh - 9rem); overflow-y: auto; padding-right: 0.25rem;
  }
  [data-testid="stExpander"] details {
    border-radius: 12px;
    border-color: rgba(128, 128, 128, 0.18);
  }
  [data-testid="stExpander"] summary { padding-block: 0.55rem; }
  [data-testid="stChatMessage"] { background: transparent; padding-inline: 0; }
  .muted { color: rgba(128, 128, 128, 0.95); font-size: 0.9rem; }
</style>
"""
)

ICONS = {
    "instructions": ":material/description:",
    "prompt": ":material/person:",
    "model": ":material/auto_awesome:",
    "tool": ":material/build:",
    "retry": ":material/replay:",
}

state = st.session_state
state.setdefault("turns", [])  # list[backend.Turn]
state.setdefault("history", [])  # Pydantic AI message history
state.setdefault("show_trace", True)
if "agent" not in state:
    state.agent = backend.make_agent()


def toggle_trace() -> None:
    state.show_trace = not state.show_trace


def new_chat() -> None:
    state.turns, state.history = [], []
    state.pop("selected_turn", None)


# ---------------------------------------------------------------- header

toggle, title, actions = st.columns([0.03, 0.77, 0.2], gap="small", vertical_alignment="center")
toggle.button(
    "",
    icon=":material/side_navigation:" if state.show_trace else ":material/crop_landscape:",
    type="tertiary",
    on_click=toggle_trace,
    help="Hide trace" if state.show_trace else "Show trace",
    key="trace_toggle",
)
title.markdown(
    f'<p class="app-title">Blogger <span class="muted">· {backend.model_name()}</span></p>',
    unsafe_allow_html=True,
)
with actions:
    st.button("New chat", icon=":material/add:", type="tertiary", on_click=new_chat,
              disabled=not state.turns, width="stretch")

prompt = st.chat_input("Ask for a draft, or paste text to check its style")

# ---------------------------------------------------------------- layout

if state.show_trace:
    trace_col, chat_col = st.columns([1, 1.6], gap="large")
else:
    trace_col, chat_col = None, st.container()

# ---------------------------------------------------------------- conversation

with chat_col:
    if not state.turns and not prompt:
        st.markdown(
            '<p class="muted">Start a conversation below. The trace panel shows '
            "each reply's model calls and tool calls.</p>",
            unsafe_allow_html=True,
        )
    for turn in state.turns:
        with st.chat_message("user", avatar=":material/person:"):
            st.markdown(turn.prompt)
        with st.chat_message("assistant", avatar=":material/edit_note:"):
            if turn.error:
                st.error(turn.error, icon=":material/error:")
            else:
                st.markdown(turn.output)
    if prompt:
        with st.chat_message("user", avatar=":material/person:"):
            st.markdown(prompt)
        with st.chat_message("assistant", avatar=":material/edit_note:"):
            with st.spinner("Thinking…"):
                turn, state.history = backend.run_turn(state.agent, prompt, state.history)
        state.turns.append(turn)
        state.selected_turn = len(state.turns) - 1
        st.rerun()

# ---------------------------------------------------------------- trace


def render_step(step: backend.Step, show_agent: bool) -> None:
    prefix = f"{step.agent} · " if show_agent else ""
    if step.kind == "tool":
        label = f"{prefix}`{step.title}`"
        icon = ":material/error:" if step.failed else ICONS["tool"]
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


def render_trace() -> None:
    st.markdown('<p class="trace-title">Trace</p>', unsafe_allow_html=True)
    if not state.turns:
        st.markdown('<p class="muted">Nothing to show yet.</p>', unsafe_allow_html=True)
    else:
        if len(state.turns) > 1:
            st.segmented_control(
                "Turn",
                options=list(range(len(state.turns))),
                format_func=lambda i: f"Turn {i + 1}",
                key="selected_turn",
                label_visibility="collapsed",
                required=True,
            )
        turn = state.turns[state.get("selected_turn", len(state.turns) - 1)]
        if turn.error:
            st.caption(f"{turn.seconds:.1f} s · failed")
        else:
            calls = f"{turn.tool_calls} tool call" + ("" if turn.tool_calls == 1 else "s")
            st.caption(
                f"{turn.seconds:.1f} s · {turn.requests} model "
                f"request{'' if turn.requests == 1 else 's'} · {calls} · "
                f"{turn.input_tokens:,} in / {turn.output_tokens:,} out tokens"
            )
        show_agent = len({s.agent for s in turn.steps}) > 1
        for step in turn.steps:
            render_step(step, show_agent)
        if turn.error:
            st.error(turn.error, icon=":material/error:")


if trace_col is not None:
    with trace_col, st.container(key="trace"):
        render_trace()
