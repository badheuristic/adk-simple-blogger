import os
import datetime
from dataclasses import asdict
from typing import AsyncGenerator, Literal

from dotenv import load_dotenv
from google.adk.agents import Agent, BaseAgent, LoopAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.adk.tools import agent_tool
from google.adk.tools.tool_context import ToolContext
from google.genai import types
from pydantic import BaseModel

from .style_gate import check_style

# env/config
load_dotenv()
MODEL = os.getenv("MODEL", "gemini-flash-latest")
MAX_REPAIR_CYCLES = 3


def exit_loop(tool_context: ToolContext) -> dict[str, str]:
    """Stop the current loop after validation succeeds."""
    tool_context.actions.escalate = True
    return {}


# ---------------------------------------------------------------- planner

blog_planner = Agent(
    name="BlogPlanner",
    model=MODEL,
    description="Creates a practical, skimmable outline in Markdown.",
    instruction="""
        You are a technical content strategist who writes Markdown outlines.

        Inputs:
        - Previous outline: {blog_outline?}
        - Checker findings: {outline_findings?}

        Decide which case applies, then follow only that case.

        CASE A: "Checker findings" is empty.
          Write a new outline for the user's topic.

        CASE B: "Checker findings" lists problems.
          Start from "Previous outline". Fix every listed problem and keep
          everything else the same.

        Every outline, in either case, has exactly this shape:
        - one "#" title, written as the finished article's title
        - a short intro paragraph (never mention the word "outline")
        - 4-6 "##" main sections, each with 2-3 bullets of points to cover
        - a final "## Conclusion" section
        Do not number headings. If `codebase_context` exists in state, weave
        in specific sections/snippets. Output only the outline in Markdown.
    """,
    output_key="blog_outline",
)

outline_checker = Agent(
    name="OutlineChecker",
    model=MODEL,
    description="Validates that the outline is usable.",
    instruction="""
        Outline to check:
        {blog_outline}

        Requirements: a "#" title, a short intro, 4-6 "##" main sections with
        2-3 bullets each, and a "## Conclusion".

        CASE A: every requirement is met.
          Call the `exit_loop` tool. Write no text.

        CASE B: one or more requirements are not met.
          Do not call any tool. Output one bullet per problem, in the form
          "- <requirement>: <what is wrong>", e.g.
          "- section_count: only 3 main sections, need 4-6".
    """,
    tools=[exit_loop],
    output_key="outline_findings",
)


def reset_planner_state(callback_context):
    """Start each planning run clean, so CASE A applies to the first attempt."""
    callback_context.state["blog_outline"] = ""
    callback_context.state["outline_findings"] = ""


def return_outline(callback_context) -> types.Content:
    """The loop ends on an `exit_loop` call with no text, so the tool result
    would be empty. Return the accepted outline as the tool result instead."""
    return types.Content(
        role="model",
        parts=[types.Part(text=callback_context.state.get("blog_outline", ""))],
    )


robust_blog_planner = LoopAgent(
    name="RobustBlogPlanner",
    description="Retries planning if the outline check fails.",
    sub_agents=[blog_planner, outline_checker],
    max_iterations=MAX_REPAIR_CYCLES,
    before_agent_callback=reset_planner_state,
    after_agent_callback=return_outline,
)

# ----------------------------------------------------------------- writer

ARTICLE_RULES = """
        Article rules (apply in every case):
        - Audience: software engineers; skip basics, focus on practical insight.
        - Start with the outline's title as the one "#" heading; use its
          section titles as "##" headings, without numbers.
        - Write prose paragraphs that explain and connect the outline's
          points; do not copy the bullets. Use a list only for short
          enumerations (at most 30 words per item).
        - Every prose paragraph has at least 50 words. A one-line lead-in
          ending in ":" directly before a code block or list is fine.
        - Give concrete specifics: numbers, failure cases, trade-offs, named
          tools or APIs. For software topics include at least one short,
          realistic code snippet.
        - No emoji, no em dash characters, no horizontal rules, no paragraphs
          starting with "(1)", "Step 1:" or "**1.**".
        - Avoid stock phrases such as "delve", "dive into", "at the heart
          of", "bridge the gap", "it's important to note", "game-changer",
          "unprecedented", "seamless".
        - Output only the article in Markdown (no fence around the whole post).
"""

drafter = Agent(
    name="Drafter",
    model=MODEL,
    description="Writes the article from the outline; fixes content gaps.",
    instruction="""
        You write technical articles.

        Mode: {drafter_mode}

        CASE "first_draft":
          Inputs: Outline below.
          Write the complete article from the outline.

        CASE "fix_content_gaps":
          Inputs: Outline, Previous draft, Review findings below.
          Rewrite the previous draft so every review finding is fixed. Keep
          the parts that the findings do not mention.

        Outline:
        {blog_outline}

        Previous draft (only used in "fix_content_gaps"):
        {blog_draft?}

        Review findings (only used in "fix_content_gaps"):
        {semantic_findings?}
"""
    + ARTICLE_RULES,
    output_key="blog_draft",
    # Inputs come from state; chat history only distracts it.
    include_contents="none",
)

humanizer = Agent(
    name="Humanizer",
    model=MODEL,
    description="Rewrites the article for natural flow without changing meaning.",
    instruction="""
        You edit technical articles so they read like a careful human wrote
        them. Never change a claim, fact, code snippet, or heading, and never
        add facts that are not in the original draft.

        Mode: {humanizer_mode}

        CASE "first_pass":
          Input: Original draft.
          Rewrite the whole draft for natural, varied, specific prose.

        CASE "fix_meaning_drift":
          Inputs: Original draft, Current article, Review findings.
          Each finding names a place where the current article changed the
          draft's meaning. Restore the draft's meaning at exactly those
          places. Leave everything else in the current article untouched.

        CASE "fix_style":
          Inputs: Current article, Style findings.
          Fix each style finding and change nothing else. Per rule:
          - short_paragraph: the excerpt is the paragraph's full text. Merge
            it with the paragraph right before or after it in the same
            section, or add a detail the original draft supports, so it
            reaches at least 50 words.
          - long_list_item: turn the item into a prose paragraph.
          - ai_ism: replace the phrase with plain wording.
          - em_dash: replace with a comma, colon, or parentheses.
          - emoji / horizontal_rule: delete it.
          - numbered_heading / numbered_paragraph: remove the number.

        In every case, output the complete article, never comments about it.

        Original draft:
        {blog_draft}

        Current article (empty in "first_pass"):
        {blog_post?}

        Review findings (only used in "fix_meaning_drift"):
        {semantic_findings?}

        Style findings (only used in "fix_style"):
        {style_findings?}
"""
    + ARTICLE_RULES,
    output_key="blog_post",
    # Inputs come from state; chat history only distracts it.
    include_contents="none",
)


class SemanticReview(BaseModel):
    verdict: Literal["pass", "content_gap", "meaning_drift"]
    findings: list[str]


semantic_checker = Agent(
    name="SemanticChecker",
    model=MODEL,
    description="Checks the article against the outline and the original draft.",
    instruction="""
        Outline:
        {blog_outline}

        Original draft:
        {blog_draft}

        Current article:
        {blog_post}

        Check the cases in this order and use the FIRST that applies.

        CASE "content_gap": the current article is missing outline content,
          its sections do not match the outline, it is technically unclear,
          it reads like an expanded outline (sections that are mostly bullet
          lists), it stays generic with no concrete examples, or it is about
          software and has no code snippet.

        CASE "meaning_drift": compared to the original draft, the current
          article changed a claim, fact, or code snippet, or added facts the
          draft does not support.

        CASE "pass": neither of the above.

        Set `verdict` to the case name. Put one concrete, fixable finding per
        item in `findings`, naming the section it is in (empty list on pass).
    """,
    output_schema=SemanticReview,
    output_key="semantic_findings",
    # Inputs come from state; chat history only distracts it.
    include_contents="none",
)


class WriterWorkflow(BaseAgent):
    """Drafter -> humanizer -> semantic check -> deterministic style gate.

    Routing:
      content_gap   -> drafter, then humanizer
      meaning_drift -> humanizer
      style issues  -> humanizer
    The style gate is plain Python and always runs; it is not an LLM tool.
    """

    drafter: BaseAgent
    humanizer: BaseAgent
    semantic_checker: BaseAgent
    max_repair_cycles: int = MAX_REPAIR_CYCLES

    def __init__(self, *, drafter, humanizer, semantic_checker, **kwargs):
        super().__init__(
            drafter=drafter,
            humanizer=humanizer,
            semantic_checker=semantic_checker,
            # Order matters: AgentTool validates the tool result against the
            # LAST sub-agent's output_schema, so the checker must not be last.
            sub_agents=[semantic_checker, drafter, humanizer],
            **kwargs,
        )

    def _set_state(self, ctx: InvocationContext, **delta) -> Event:
        return Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            actions=EventActions(state_delta=delta),
        )

    def _reply(self, ctx: InvocationContext, text: str) -> Event:
        return Event(
            author=self.name,
            invocation_id=ctx.invocation_id,
            content=types.Content(role="model", parts=[types.Part(text=text)]),
        )

    async def _run_async_impl(
        self, ctx: InvocationContext
    ) -> AsyncGenerator[Event, None]:
        state = ctx.session.state

        # Fresh start: clear anything left over from an earlier topic.
        yield self._set_state(
            ctx,
            blog_draft="",
            blog_post="",
            semantic_findings="",
            style_findings="",
            final_article="",
            drafter_mode="first_draft",
            humanizer_mode="first_pass",
        )
        async for event in self.drafter.run_async(ctx):
            yield event
        async for event in self.humanizer.run_async(ctx):
            yield event

        repairs = 0
        while True:
            # 1) semantic review
            async for event in self.semantic_checker.run_async(ctx):
                yield event
            review = state.get("semantic_findings") or {}
            verdict = review.get("verdict")
            if verdict not in ("pass", "content_gap", "meaning_drift"):
                raise RuntimeError(f"Semantic checker gave no valid verdict: {review!r}")

            # 2) deterministic style gate (only once semantics pass)
            style_findings = []
            if verdict == "pass":
                style_findings = [asdict(f) for f in check_style(state["blog_post"])]
                yield self._set_state(ctx, style_findings=style_findings)
                if not style_findings:
                    # Only a checked article is stored here; the root agent's
                    # callback shows it verbatim (see attach_article).
                    yield self._set_state(ctx, final_article=state["blog_post"])
                    yield self._reply(ctx, state["blog_post"])
                    return

            # 3) out of retries -> explicit failure, never a silent pass
            if repairs >= self.max_repair_cycles:
                problems = review.get("findings") if verdict != "pass" else style_findings
                yield self._reply(
                    ctx,
                    f"WRITER FAILED after {repairs} repair cycles.\n"
                    f"Last check: {verdict if verdict != 'pass' else 'style_gate'}\n"
                    f"Unresolved findings: {problems}",
                )
                return
            repairs += 1

            # 4) route the repair
            # The *_mode keys tell each agent which CASE of its prompt applies.
            if verdict == "content_gap":
                yield self._set_state(
                    ctx, style_findings="", drafter_mode="fix_content_gaps"
                )
                async for event in self.drafter.run_async(ctx):
                    yield event
                # humanizer starts over from the new draft
                yield self._set_state(
                    ctx, blog_post="", semantic_findings="", humanizer_mode="first_pass"
                )
            elif verdict == "meaning_drift":
                yield self._set_state(
                    ctx, style_findings="", humanizer_mode="fix_meaning_drift"
                )
            else:  # style gate failed
                yield self._set_state(
                    ctx, semantic_findings="", humanizer_mode="fix_style"
                )
            async for event in self.humanizer.run_async(ctx):
                yield event


robust_blog_writer = WriterWorkflow(
    name="RobustBlogWriter",
    description="Drafts, humanizes, and checks the article; retries on failure.",
    drafter=drafter,
    humanizer=humanizer,
    semantic_checker=semantic_checker,
)

# expose planner/writer as tools so that root agent can call them explicitly
planner_tool = agent_tool.AgentTool(agent=robust_blog_planner)
writer_tool = agent_tool.AgentTool(agent=robust_blog_writer)

# root agent: plan -> write
def attach_article(callback_context, llm_response):
    """Put the checked article in front of the root agent's final reply.

    The root model is unreliable at copying a ~1000-word tool result into its
    answer (it often skips it), so code attaches the exact text instead.
    """
    article = callback_context.state.get("final_article")
    content = llm_response.content
    if (
        not article
        or llm_response.partial
        or not content
        or not content.parts
        or any(part.function_call for part in content.parts)
    ):
        return None
    content.parts.insert(0, types.Part(text=article + "\n\n"))
    callback_context.state["final_article"] = ""  # attach once
    return llm_response


root_agent = Agent(
    name="Blogger",
    model=MODEL,
    description="Minimal multi-agent blogger that plans and writes.",
    instruction=f"""
    You coordinate a blog-writing pipeline. Decide which case applies to the
    latest message, then follow only that case.

    CASE 1: the user gives a topic (and no tool has run yet for it).
      Call the planner tool with the topic. Then call the writer tool with
      the outline it returns.

    CASE 2: the writer tool result starts with "WRITER FAILED".
      Reply that the article did not pass its checks and list the
      unresolved findings. Stop there. Never write an article yourself.

    CASE 3: the writer tool returned an article.
      Do NOT repeat the article; it is attached to your reply
      automatically. Reply with only an "## Alternate titles" section (3
      titles) and a "## Hooks" section (2 tweet-length hooks). Write them
      plainly: no emoji, no em dashes, no hype words such as "dive into",
      "demystifying", "unlock", "unprecedented", "game-changer".

    CASE 4: anything else (a question, a greeting, an unclear request).
      Answer briefly and ask for a blog topic. Do not call any tool.

    Date: {datetime.datetime.now().strftime("%Y-%m-%d")}
    """,
    tools=[planner_tool, writer_tool],
    after_model_callback=attach_article,
)
