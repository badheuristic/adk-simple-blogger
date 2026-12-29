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
  .block-container { padding-top: 1.5rem; padding-bottom: 5rem; max-width: 1280px; }
  h1, h2, h3 { letter-spacing: -0.02em; font-weight: 600; }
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
if "agent" not in state:
    state.agent = backend.make_agent()


def new_chat() -> None:
    state.turns, state.history = [], []
    state.pop("selected_turn", None)


# ---------------------------------------------------------------- header

title, actions = st.columns([4, 1], vertical_alignment="bottom")
title.title("Blogger")
with actions:
    st.button("New chat", icon=":material/add:", type="tertiary", on_click=new_chat,
              disabled=not state.turns, width="stretch")
st.markdown(f'<p class="muted">{backend.model_name()}</p>', unsafe_allow_html=True)

prompt = st.chat_input("Ask for a draft, or paste text to check its style")

chat_col, trace_col = st.columns([1.1, 1], gap="large")

# ---------------------------------------------------------------- conversation

with chat_col:
    st.subheader("Conversation")
    chat = st.container(height=520, border=False, autoscroll=True)
    with chat:
        if not state.turns and not prompt:
            st.markdown(
                '<p class="muted">Start a conversation below. Each reply has a '
                "trace on the right showing the model calls and tool calls behind it.</p>",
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


with trace_col:
    st.subheader("Trace")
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
        with st.container(height=470, border=False):
            show_agent = len({s.agent for s in turn.steps}) > 1
            for step in turn.steps:
                render_step(step, show_agent)
            if turn.error:
                st.error(turn.error, icon=":material/error:")
