"""The ready commands as MCP prompts (see commands.py)."""

from __future__ import annotations

from typing import Annotated

from mcp.server.mcpserver import MCPServer
from pydantic import Field

from .backends import AGENT_NAMES
from .commands import ANY_AGENT, REVIEW_CHANGES, REVIEW_PLAN, ask_others_text, debate_text, review_text

AgentOrNote = Annotated[str, Field(description=f"Who does it: {ANY_AGENT}. Or a note, in quotes")]


def _who(said: str, agents: list[str]) -> list[str]:
    """`said`: what the user wrote after the command, an agent or a note."""
    said = said.strip()
    named = {**{a: a for a in agents}, **{AGENT_NAMES[a].lower(): a for a in agents}}.get(said.lower())
    lines = []
    if named:
        lines.append(f"Set `agent` = '{named}'.")
    elif "agy" not in agents and len(agents) > 1:  # the tool's own choice would be the first one, maybe the model itself
        lines.append("Set `agent` to one that isn't you.")
    if said and not named:
        lines += ["", f"I added: {said}"]
    return lines


def add_commands(mcp: MCPServer, agents: list[str]) -> None:
    """`agents`: the ones an MCP client can use here."""
    if not agents:
        return

    @mcp.prompt(title="Review this plan", description="Another agent looks for faults in the plan before any code is written")
    def review_plan(agent: AgentOrNote = "") -> str:
        return review_text(REVIEW_PLAN, _who(agent, agents))

    @mcp.prompt(title="Review my changes", description="Another agent reviews the git changes")
    def review_changes(agent: AgentOrNote = "") -> str:
        return review_text(REVIEW_CHANGES, _who(agent, agents))

    if len(agents) < 2:
        return

    @mcp.prompt(title="Ask the others", description="Puts the question at hand to the other agents at once and compares their answers")
    def ask_others() -> str:
        return ask_others_text()

    @mcp.prompt(title="Let them debate", description="The other agents answer the question at hand, then look for errors in each other's answers (about twice the quota)")
    def debate() -> str:
        return debate_text()
