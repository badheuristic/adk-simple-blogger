"""One scripted model that plays every agent, chosen by its instructions."""

import re
from collections import defaultdict

from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, UserPromptPart
from pydantic_ai.models.function import FunctionModel

GOOD = " ".join(["word"] * 55)
BAD = "Too short."


def outline(**overrides) -> dict:
    data = {
        "title": "Retries That Do Not Melt Your Database",
        "intro": "Retries hide transient failures until they amplify an outage.",
        "sections": [
            {"heading": f"Section {name}", "points": ["First point.", "Second point."]}
            for name in ("A", "B", "C", "D")
        ],
        "conclusion": ["Budget retries like any other resource."],
    }
    data.update(overrides)
    return data


LABELS = ["Opening", "Section A", "Section B", "Section C", "Section D", "Conclusion"]


def article(bodies: dict | None = None, headings: list[str] = LABELS[1:]) -> str:
    """A draft with GOOD in every part, except the labels given in `bodies`."""
    bodies = bodies or {}
    chunks = [bodies.get("Opening", GOOD)]
    for heading in headings:
        chunks += [f"## {heading}", bodies.get(heading, GOOD)]
    return "\n\n".join(chunks)


def is_rewrite(prompt: str, label: str = "") -> bool:
    return f"\nRewrite {label}" in prompt


def checklist(prompt: str) -> tuple[list[str], list[tuple[int, str]]]:
    """The part bodies and the (part number, point) checklist of a Checker prompt."""
    text, _, listed = prompt.partition("\nChecklist:\n")
    bodies = [body.strip() for body in re.split(r"^=== Part \d+: .* ===$", text, flags=re.M)[1:]]
    points = [
        (int(match[1]), match[2])
        for match in re.finditer(r"^\d+\. \[Part (\d+)\] (.*)$", listed, flags=re.M)
    ]
    return bodies, points


def cover_all(prompt: str) -> dict:
    bodies, points = checklist(prompt)
    return {
        "points": [
            {"point": n, "covered": True, "evidence": " ".join(bodies[part - 1].split()[:3])}
            for n, (part, _) in enumerate(points, start=1)
        ]
    }


class Script:
    """Scripted replies per agent; every prompt each agent receives is recorded.

    blogger: the Blogger's tool call, as (tool name, args).
    plan:    the Planner's outline.
    write:   (Writer prompt, attempt) -> the whole draft, or one part's body for a rewrite.
    check:   Checker prompt -> submit_coverage args.
    review:  Reviewer prompt -> submit_review args.
    edit:    Editor prompt -> replacement paragraph.
    """

    def __init__(self, blogger=None, plan=None, write=None, check=None, edit=None, review=None):
        self.blogger = blogger
        self.plan = plan or outline()
        self.write = write or (lambda prompt, attempt: GOOD if is_rewrite(prompt) else article())
        self.check = check or cover_all
        self.edit = edit or (lambda prompt: GOOD)
        self.review = review or (lambda prompt: {"issues": []})
        self.prompts: dict[str, list[str]] = defaultdict(list)
        self.attempts: dict[str, int] = defaultdict(int)

    def model(self, name: str | None = None) -> FunctionModel:
        return FunctionModel(self, model_name=name)

    def __call__(self, messages, info):
        instructions = messages[-1].instructions or ""
        prompts = [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)]
        latest = prompts[-1] if prompts else ""
        if instructions.startswith("You write technical blog posts"):
            self.prompts["Writer"].append(latest)
            self.attempts[prompts[0]] += 1
            return ModelResponse(parts=[TextPart(self.write(prompts[0], self.attempts[prompts[0]]))])
        if instructions.startswith("You check whether"):
            self.prompts["Checker"].append(latest)
            return ModelResponse(parts=[ToolCallPart("submit_coverage", self.check(latest))])
        if instructions.startswith("You review"):
            self.prompts["Reviewer"].append(latest)
            return ModelResponse(parts=[ToolCallPart("submit_review", self.review(latest))])
        if instructions.startswith("You fix one paragraph"):
            self.prompts["Editor"].append(latest)
            return ModelResponse(parts=[TextPart(self.edit(latest))])
        if any(t.name == "submit_outline" for t in info.output_tools):
            self.prompts["Planner"].append(latest)
            return ModelResponse(parts=[ToolCallPart("submit_outline", self.plan)])
        self.prompts["Blogger"].append(latest)
        return ModelResponse(parts=[ToolCallPart(*self.blogger)])
