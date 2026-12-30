"""What the MCP tools have in common: what they say of themselves, and how they call an agent.

The tools stand in files of their own (tools_agents.py, tools_review.py, tools_rooms.py), each with one
function `add(kit)`; server.py puts them together. They are written inside of that function, because
some depend on the agents that are installed: `agent_tool` writes them into the tool itself.
"""

from __future__ import annotations

from functools import partial
from typing import Any, Callable, Literal

import anyio
import anyio.to_thread
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations

from .caller import caller_from_context
from .runner import AgyRunner, BridgeError
from .service import ServiceClient


def _hints(*, reads: bool, breaks: bool, repeatable: bool, online: bool) -> ToolAnnotations:
    return ToolAnnotations(read_only_hint=reads, destructive_hint=breaks, idempotent_hint=repeatable, open_world_hint=online)


# What a tool does, for the app that calls it. Many apps run a tool that only reads without asking
# the user, and Claude Code refuses all others in its plan mode. So a tool that can change files in
# any of its modes is WORKS. All four are always given: an app takes a missing one for the worst.
LOOKS = _hints(reads=True, breaks=False, repeatable=True, online=False)
LOOKS_ONLINE = _hints(reads=True, breaks=False, repeatable=True, online=True)
# Starts agents, but always in `plan` mode.
CONSULTS = _hints(reads=True, breaks=False, repeatable=False, online=True)
WORKS = _hints(reads=False, breaks=True, repeatable=False, online=True)
STOPS = _hints(reads=False, breaks=True, repeatable=True, online=False)


class ParlensServer(MCPServer):
    """MCPServer plus what the folder question needs, see folder_question.py (resolvers are module functions)."""

    runner: AgyRunner
    service: ServiceClient


class ToolKit:
    """What a group of tools gets to work with."""

    def __init__(self, mcp: ParlensServer, agents: list[str]) -> None:
        """`agents`: the ones an MCP client can use here."""
        self.mcp = mcp
        self.runner = mcp.runner
        self.agents = agents
        self.has_agy = not agents or "agy" in agents  # also with no agent at all: the error then says what to install
        self.default_agent = "agy" if self.has_agy else agents[0]

    # --- Adding a tool --------------------------------------------------------

    def tool(self, title: str, hints: ToolAnnotations) -> Callable[[Any], Any]:
        return self.mcp.tool(title=title, annotations=hints)

    def agy_tool(self, title: str, hints: ToolAnnotations) -> Callable[[Any], Any]:
        """Register a tool that only works with agy."""
        return self.tool(title, hints) if self.has_agy else lambda fn: fn

    def agent_tool(self, title: str, hints: ToolAnnotations) -> Callable[[Any], Any]:
        """Register a tool whose `agent` can only be one that is installed and turned on."""
        def register(fn: Any) -> Any:
            fn.__annotations__["agent"] = Literal[tuple(self.agents or ["agy"])]
            return self.tool(title, hints)(fn)

        return register

    # --- What a tool does -----------------------------------------------------

    @staticmethod
    def wrap(fn: Any, *args: Any, **kwargs: Any) -> Any:
        try:
            return fn(*args, **kwargs)
        except BridgeError as e:
            raise ToolError(str(e)) from None

    async def in_thread(self, fn: Any, *args: Any, on_cancel: Callable[[], Any] | None = None, **kwargs: Any) -> Any:
        """wrap() for a call that takes long. When the client cancels it or goes away, nobody
        waits for it any more: the server could not end until the agent has."""
        try:
            return await anyio.to_thread.run_sync(partial(self.wrap, fn, *args, **kwargs), abandon_on_cancel=True)
        except anyio.get_cancelled_exc_class():
            if on_cancel:
                with anyio.CancelScope(shield=True):
                    await anyio.to_thread.run_sync(on_cancel)
            raise

    async def ask(self, ctx: Context | None, **request: Any) -> str:
        call = self.runner.new_call()
        return await self.in_thread(
            self.runner.ask_sync, call=call, caller=caller_from_context(ctx), on_cancel=lambda: self.runner.cancel_call(call), **request
        )
