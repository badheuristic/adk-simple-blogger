"""Streamlit UI: chat with the agent and inspect each turn's trace.

Run with:  uv run streamlit run app.py
"""

import streamlit as st

import backend

st.set_page_config(
    page_title="Blogger",
    page_icon=":material/edit_note:",
    layout="centered",
    initial_sidebar_state="expanded",
)

st.html(
    """
<style>
  @import url("https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600&display=swap");
  /* SF on Apple devices, Inter elsewhere; icons and code keep their own fonts. */
  .stApp :is(p, li, h1, h2, h3, h4, label, input, textarea, button p) {
    font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Inter",
                 "Helvetica Neue", Arial, sans-serif;
  }
  /* Keep the toolbar (it holds the sidebar's expand button), drop its menu. */
  #MainMenu, footer, [data-testid="stMainMenu"], [data-testid="stToolbarActions"],
  [data-testid="stDecoration"], [data-testid="stAppDeployButton"] { display: none; }
  header[data-testid="stHeader"] { background: transparent; }
  .block-container { padding-top: 2.25rem; padding-bottom: 6rem; }
  h1, h2, h3 { letter-spacing: -0.02em; font-weight: 600; }
  .app-title { font-size: 1.1rem; font-weight: 600; letter-spacing: -0.01em; margin: 0; }
  .muted { color: rgba(128, 128, 128, 0.95); font-size: 0.9rem; }

  /* Trace sidebar: a tinted panel with a hairline edge, like a source list. */
  [data-testid="stSidebar"] {
    border-right: 1px solid rgba(128, 128, 128, 0.2);
    box-shadow: 1px 0 12px rgba(0, 0, 0, 0.04);
  }
  [data-testid="stSidebarHeader"] { padding-bottom: 0; }
  .trace-title { font-size: 0.95rem; font-weight: 600; margin: 0; }

  /* Panel toggles: rounded frame with an inset bar (wide = open, sliver = closed).
     Drawn as SVG masks so they take the theme's text colour. */
  [data-testid="stSidebarCollapseButton"] { display: block !important; visibility: visible !important; }
  :is([data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"])
    [data-testid="stIconMaterial"] {
    font-size: 0; display: inline-flex; width: 1.25rem; height: 1.25rem;
  }
  :is([data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"])
    [data-testid="stIconMaterial"]::after {
    content: ""; display: block; width: 1.25rem; height: 1.25rem;
    background-color: currentColor;
    -webkit-mask: var(--panel-icon) center / contain no-repeat;
            mask: var(--panel-icon) center / contain no-repeat;
  }
  [data-testid="stSidebarCollapseButton"] { --panel-icon: url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 20 20'%3E%3Crect x='1.75' y='3.25' width='16.5' height='13.5' rx='3.5' fill='none' stroke='black' stroke-width='1.5'/%3E%3Crect x='4' y='5.5' width='4.5' height='9' rx='1.5' fill='black'/%3E%3C/svg%3E\"); }
  [data-testid="stExpandSidebarButton"] { --panel-icon: url(\"data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 20 20'%3E%3Crect x='1.75' y='3.25' width='16.5' height='13.5' rx='3.5' fill='none' stroke='black' stroke-width='1.5'/%3E%3Crect x='4' y='5.5' width='2' height='9' rx='1' fill='black'/%3E%3C/svg%3E\"); }
  :is([data-testid="stSidebarCollapseButton"], [data-testid="stExpandSidebarButton"]) {
    border-radius: 8px;
  }
  :is([data-testid="stSidebarCollapseButton"] button, [data-testid="stExpandSidebarButton"]) {
    padding: 0.3rem; border-radius: 8px;
  }
  :is([data-testid="stSidebarCollapseButton"] button, [data-testid="stExpandSidebarButton"]):hover {
    background: rgba(128, 128, 128, 0.14);
  }

  /* New chat: quiet filled pill that darkens on hover. */
  .st-key-new_chat button {
    background: rgba(128, 128, 128, 0.12); border: none; border-radius: 999px;
    padding: 0.3rem 0.9rem; min-height: 0; transition: background 0.15s ease;
  }
  .st-key-new_chat button:hover:not(:disabled) { background: rgba(128, 128, 128, 0.24); color: inherit; }
  .st-key-new_chat button:active:not(:disabled) { background: rgba(128, 128, 128, 0.32); }

  [data-testid="stExpander"] details {
    border-radius: 12px;
    border-color: rgba(128, 128, 128, 0.18);
  }
  [data-testid="stSidebar"] [data-testid="stExpander"] details {
    background: rgba(255, 255, 255, 0.04);
  }
  [data-testid="stExpander"] summary { padding-block: 0.55rem; }
  [data-testid="stChatMessage"] { background: transparent; padding-inline: 0; }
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

title, actions = st.columns([3, 1], vertical_alignment="center")
title.markdown(
    f'<p class="app-title">Blogger <span class="muted">· {backend.model_name()}</span></p>',
    unsafe_allow_html=True,
)
with actions:
    st.button("New chat", icon=":material/add:", on_click=new_chat,
              disabled=not state.turns, key="new_chat", width="stretch")

prompt = st.chat_input("Ask for a draft, or paste text to check its style")

# ---------------------------------------------------------------- conversation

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


with st.sidebar:
    render_trace()
