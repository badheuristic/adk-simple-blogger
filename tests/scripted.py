"""One scripted model that plays every agent, chosen by its instructions."""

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


def checklist(prompt: str) -> tuple[str, int]:
    text, _, listed = prompt.partition("\n\nChecklist:\n")
    return text.removeprefix("Text:\n\n"), len(listed.strip().splitlines())


def cover_all(prompt: str) -> dict:
    text, count = checklist(prompt)
    evidence = " ".join(text.split()[:3])
    return {"points": [{"point": n, "covered": True, "evidence": evidence} for n in range(1, count + 1)]}


class Script:
    """Scripted replies per agent; every prompt each agent receives is recorded.

    blogger: the Blogger's tool call, as (tool name, args).
    plan:    the Planner's outline.
    write:   (first prompt of the part, attempt) -> Writer body.
    check:   Checker prompt -> submit_coverage args.
    edit:    Editor prompt -> replacement paragraph.
    """

    def __init__(self, blogger=None, plan=None, write=None, check=None, edit=None):
        self.blogger = blogger
        self.plan = plan or outline()
        self.write = write or (lambda prompt, attempt: GOOD)
        self.check = check or cover_all
        self.edit = edit or (lambda prompt: GOOD)
        self.prompts: dict[str, list[str]] = defaultdict(list)
        self.attempts: dict[str, int] = defaultdict(int)

    def model(self) -> FunctionModel:
        return FunctionModel(self)

    def __call__(self, messages, info):
        instructions = messages[-1].instructions or ""
        prompts = [p.content for m in messages for p in m.parts if isinstance(p, UserPromptPart)]
        latest = prompts[-1] if prompts else ""
        if instructions.startswith("You write one part"):
            self.prompts["Writer"].append(latest)
            self.attempts[prompts[0]] += 1
            return ModelResponse(parts=[TextPart(self.write(prompts[0], self.attempts[prompts[0]]))])
        if instructions.startswith("You check whether"):
            self.prompts["Checker"].append(latest)
            return ModelResponse(parts=[ToolCallPart("submit_coverage", self.check(latest))])
        if instructions.startswith("You fix one paragraph"):
            self.prompts["Editor"].append(latest)
            return ModelResponse(parts=[TextPart(self.edit(latest))])
        if any(t.name == "submit_outline" for t in info.output_tools):
            self.prompts["Planner"].append(latest)
            return ModelResponse(parts=[ToolCallPart("submit_outline", self.plan)])
        self.prompts["Blogger"].append(latest)
        return ModelResponse(parts=[ToolCallPart(*self.blogger)])
