"""Ready commands (MCP prompts): requests the user picks from the menu of their app instead of typing.

A prompt does nothing by itself. It is a text that the app hands to its model as if the user had
typed it, so each one only says which tool to call, with what, and what to do with the answer.

Claude Code shows them as /mcp__<entry>__<name> and passes on only the first word after it, unless
the words are in quotes. Hence one argument at most, and it has to make sense as a single word.
"""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from .backends import AGENT_NAMES

AgentOrNote = Annotated[str, Field(description="Who does it: agy, claude or codex. Or a note, in quotes")]

PLAN_FOCUS = (
    "Nothing in this plan has been done yet. Open the files it talks about and check what it says about them. Look "
    "for wrong assumptions, missing steps and steps in the wrong order, what it forgets (tests, existing data, a way "
    "back), and a simpler way to the same goal; say also what should be left out. For each finding: the step, what "
    "goes wrong, how you know (file and line, or that it is a guess), and the smallest change to the plan. At most 10 "
    "findings, the most important first, no praise and no summary. Last line: ready, or what must change first."
)

CHECK = (
    "Then check every finding yourself in the files; a reviewer can be wrong. Tell me which ones are right, which are "
    "not and why, and what you would do about them."
)

# These texts are English, but the user may not be.
LANGUAGE = "Write to me in the language of our conversation; if this is its first message, in English."


def _review(what: str, call: str, last: str, said: str, agents: list[str]) -> str:
    """`said`: what the user wrote after the command, an agent or a note."""
    said = said.strip()
    named = {**{a: a for a in agents}, **{AGENT_NAMES[a].lower(): a for a in agents}}.get(said.lower())
    lines = [what, "", f"Call the Parlens tool `adversarial_review` with `folder` = the folder of the project, and {call}"]
    if named:
        lines.append(f"Set `agent` = '{named}'.")
    elif "agy" not in agents and len(agents) > 1:  # the tool's own choice would be the first one, maybe the model itself
        lines.append("Set `agent` to one that isn't you.")
    if said and not named:
        lines += ["", f"I added: {said}"]
    return "\n".join([*lines, "", f"{CHECK} {last}", "", LANGUAGE])


def add_commands(mcp: MCPServer, agents: list[str]) -> None:
    """`agents`: the ones an MCP client can use here."""
    if not agents:
        return

    @mcp.prompt(title="Review this plan", description="Another agent looks for faults in the plan before any code is written")
    def review_plan(agent: AgentOrNote = "") -> str:
        return _review(
            "Have another AI agent review the plan we are working on: the one from our conversation, else a plan that lies "
            "in the project as a file. If several could be meant or there is none, ask me first.",
            "`target` = the whole plan with its goal and what we decided on the way. The reviewer sees the files of the "
            "project but not our conversation; if the plan is a file in the project, its path is enough. "
            f"Give it this `focus`:\n\n{PLAN_FOCUS}\n",
            "Don't change the plan or any file until I say so.", agent, agents,
        )

    @mcp.prompt(title="Review my changes", description="Another agent reviews the git changes")
    def review_changes(agent: AgentOrNote = "") -> str:
        return _review(
            "Have another AI agent review my git changes.",
            "`changes` = 'auto'; Parlens collects them itself, so don't paste a diff. If you know what the changes are "
            "for, say it in `target`, in a few sentences.",
            "Don't fix anything until I say so.", agent, agents,
        )

    if len(agents) < 2:
        return

    @mcp.prompt(title="Ask the others", description="Puts the question at hand to the other agents at once and compares their answers")
    def ask_others() -> str:
        return (
            "Get the opinion of the other AI agents on the question we are discussing. If you can't tell which question I "
            "mean, ask me first.\n\n"
            "Call the Parlens tool `ask_agents` with `folder` = the folder of the project, and `prompt` = the question with "
            "everything they need to answer it: they see the files of the project but not our conversation. Ask it openly, "
            "without your own opinion or mine, so that they don't just agree.\n\n"
            "Then compare the answers: where they agree, where they differ and who is right "
            "there (look into the files if they can tell), and what you recommend now. Don't change any file.\n\n"
            f"{LANGUAGE}"
        )
