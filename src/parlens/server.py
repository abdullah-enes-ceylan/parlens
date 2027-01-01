"""The MCP server that an app starts: puts the tools together and runs them.

The larger groups of tools have files of their own: tools_agents.py, tools_review.py, tools_rooms.py.
What all tools share is in tool_kit.py, the question about a folder in folder_question.py. The order
in which they are added here is the order in which the app sees them.
"""

from __future__ import annotations

import base64
import logging
import os
import signal
import sys
import threading
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import Icon

from . import __version__, tools_agents, tools_review, tools_rooms
from .backends import AGENT_NAMES
from .chat_store import ViewerStore
from .config import BridgeConfig, ConfigError, load_config
from .folder_question import FolderAccess  # needed at runtime: the MCP package looks it up here
from .notify import done_notice
from .npm_tools import NPM_LOG_TAIL_DEFAULT, NpmCall, NpmManager
from .open_tasks import OpenTasks
from .past import PastConversations
from .processes import NESTED_TEXT
from .prompts import add_commands
from .runner import AgyRunner
from .service import ServiceClient, load_or_create_token
from .tool_kit import LOOKS, STOPS, WORKS, ParlensServer, ToolKit
from .viewer import start_viewer_in_background

log = logging.getLogger("parlens")


def _configure_logging() -> None:
    # stdout belongs exclusively to the MCP stdio protocol; logs go to stderr only.
    root = logging.getLogger()
    if not root.handlers:
        logging.basicConfig(
            stream=sys.stderr,
            level=logging.INFO,
            format="%(asctime)s parlens %(levelname)s %(message)s",
        )


def _logo() -> list[Icon]:
    """For apps that show one next to the name; inside the answer, so that nobody has to fetch it."""
    folder = Path(__file__).resolve().parent / "icons"
    return [
        Icon(src=f"data:{kind};base64,{base64.b64encode((folder / name).read_bytes()).decode()}", mime_type=kind, sizes=[size])
        for name, kind, size in (("parlens.png", "image/png", "64x64"), ("parlens.svg", "image/svg+xml", "any"))
    ]


def create_server(
    config: BridgeConfig | None = None,
) -> tuple[MCPServer, AgyRunner, NpmManager, ViewerStore, BridgeConfig, RoomManager]:
    """Construct and wire the MCPServer, AgyRunner, NpmManager, ViewerStore, and RoomManager."""
    cfg = config or load_config()
    store = ViewerStore(cfg.log_dir, write_md=cfg.chat_md)

    def _safe_log_event(event: dict[str, Any]) -> None:
        try:
            store.append_event(event)
        except Exception as e:
            log.warning("failed to record chat event: %s", e)

    runner = AgyRunner(cfg, on_event=_safe_log_event)
    runner.is_mcp_server = True
    npm_mgr = NpmManager(cfg, runner.check_folder)
    # Rooms run only in the Parlens service; the room tools reach it over HTTP.
    room_mgr = None
    service = ServiceClient(cfg)

    agents = runner.available_agents()
    has_agy = not agents or "agy" in agents  # also with no agent at all: the error then says what to install
    ways = ["ask_agy (or ask_agy_start + ask_agy_result for long tasks)"] if has_agy else []
    if any(a != "agy" for a in agents):
        ways.append("ask_agent (or ask_agent_start + ask_agy_result)")
    several = " ask_agents puts one question to several of them at once, to compare their answers." if len(agents) > 1 else ""

    mcp = ParlensServer(
        "parlens",
        title="Parlens",
        website_url="https://github.com/abdullah-enes-ceylan/parlens",
        icons=_logo(),
        version=__version__,
        instructions=(
            f"Hands work to other AI agents on this computer: {', '.join(AGENT_NAMES[a] for a in agents or ['agy'])}. "
            f"Use {' or '.join(ways)} to delegate work, "
            "analyze_files / deep_search to offload heavy context, and adversarial_review for "
            "independent second opinions (with `changes` it collects the git changes to review itself)."
            f"{several} Every task needs a folder inside allowed_roots; how far an agent can reach "
            "from there depends on the agent and its mode, and in `auto` mode agy and Claude are not limited to it."
            f"{'' if runner.nested() else ' agy_conversations finds and reads what was said in past conversations with any of them.'}"
        ),
    )

    mcp.runner, mcp.service, mcp.tasks = runner, service, OpenTasks(runner)
    kit = ToolKit(mcp, agents)

    tools_agents.add(kit)
    tools_review.add(kit)

    # --- Session history & analytics tools ----------------------------------

    past = PastConversations(store, runner)

    # Not inside an agent we started: it has its task, and no business in other projects' conversations.
    if not runner.nested():

        @kit.tool("List, search or read past conversations", LOOKS)
        async def agy_conversations(
            folder: str | None = None, limit: int = 15, query: str | None = None,
            conversation_id: str | None = None, from_turn: int | None = None,
        ) -> str:
            """List, search or read past conversations with any agent, from Parlens's own log. Starts no agent.

            Without query and conversation_id it lists the newest ones, each with the id to resume it.

            Args:
                folder: Only from this project. Give the one you work in, unless the user means all of them.
                query: Words that must all occur in one question and its answer. Finds the conversation and the turn.
                conversation_id: Read this one: its last turns.
                from_turn: Read from this turn on instead.
                limit: At most this many conversations or turns.
            """
            if runner.nested():  # noticed only after the start
                raise ToolError(NESTED_TEXT)
            if conversation_id:
                return await kit.in_thread(past.read, conversation_id, from_turn, limit)
            if query and query.strip():
                return await kit.in_thread(past.search, query, folder, limit)
            return await kit.in_thread(past.list, folder, limit)

    @kit.tool("Show usage statistics", LOOKS)
    def agy_stats() -> str:
        """Return aggregated token usage, cache hit rate, latency, and error statistics from bridge logs."""
        s = store.compute_stats()
        lines = [
            f"Requests: {s['requests']} | Responses: {s['responses']} | Errors: {s['errors']} | Cancelled: {s['cancelled']}",
            f"Total tokens: {s['total_tokens']:,} | Cache tokens: {s['cache_tokens']:,} ({s['cache_hit_pct']}%)",
            f"Average latency: {s['avg_elapsed_s']}s | Sessions: {s['sessions']}",
        ]
        if s["by_model"]:
            lines.append("By model:")
            for m, info in s["by_model"].items():
                lines.append(f"  - {m}: {info['count']} calls, {info['tokens']:,} tokens, avg {info['avg_s']}s")
        return "\n".join(lines)

    if not runner.nested():  # an agent we started can't hand out work
        add_commands(mcp, agents)

    # --- Room tools ----------------------------------------------------------
    # Not inside an agent we started: one that posts into rooms itself could loop.
    if not runner.nested():
        tools_rooms.add(kit, service)

    # --- Optional allowlisted npm tools -------------------------------------

    # Not inside an agent we started either: a read-only one could change files through scripts.
    if cfg.enable_npm_tools and not runner.nested():

        @kit.tool("Run an npm task", WORKS)
        async def npm_run(folder: str, task: str, access: FolderAccess) -> str:
            """Run an allowlisted npm task inside an allowed project folder.

            task: 'install' | 'ci' | 'build' | 'test' | 'lint' (sync)
                  'dev' | 'preview' (background; inspect with npm_log, stop with npm_stop)
            """
            if runner.nested():
                raise ToolError(NESTED_TEXT)
            call = NpmCall()
            return await kit.in_thread(npm_mgr.run, folder, task, call, on_cancel=lambda: npm_mgr.cancel(call))

        @kit.tool("Read the log of an npm task", LOOKS)
        def npm_log(folder: str, task: str, lines: int = NPM_LOG_TAIL_DEFAULT) -> str:
            """Return the tail of an npm task log file (including background dev/preview servers)."""
            return kit.wrap(npm_mgr.log, folder, task, lines)

        @kit.tool("Stop an npm task", STOPS)
        def npm_stop(folder: str, task: str) -> str:
            """Stop a background npm task (dev/preview) along with its entire process tree."""
            return kit.wrap(npm_mgr.stop, folder, task)

        @kit.tool("List npm tasks", LOOKS)
        def npm_status() -> str:
            """List background npm processes managed by the bridge."""
            return npm_mgr.status()

    return mcp, runner, npm_mgr, store, cfg, room_mgr


def run_mcp_server(config: BridgeConfig | None = None) -> None:
    """Start the live viewer (if enabled) and run the MCP server over stdio."""
    _configure_logging()
    try:
        mcp, runner, npm_mgr, store, cfg, room_mgr = create_server(config)
    except ConfigError as e:
        raise SystemExit(f"Parlens could not start. {e}") from None

    if not cfg.allowed_roots:
        # Keep running: every tool call then says how to allow a folder, which is easier to
        # find than a server that failed to start, and applies without a restart.
        log.warning("no folder is allowed yet; run `parlens init` or `parlens allow <folder>`")

    def _cleanup() -> None:
        runner.cleanup_all()
        npm_mgr.cleanup_all()

    def _exit_now() -> None:
        try:
            _cleanup()
        finally:
            os._exit(0)

    def _on_signal(*_args: Any) -> None:
        # In a thread, because the main one may hold a lock that the cleanup needs. And without
        # waiting for the server: it reads stdin until the client closes it.
        threading.Thread(target=_exit_now, name="parlens-exit", daemon=True).start()

    for sig_name in ("SIGTERM", "SIGINT"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (OSError, ValueError):
                pass

    if not runner.nested():
        runner.on_done = done_notice(cfg)
    if runner.nested():
        log.info("started inside an agent of ours: no live viewer, no room tools, no delegation")
    elif cfg.viewer_enabled:
        # A fallback viewer (live stream, no rooms) while the Parlens service is down: it
        # takes the port when it is free and hands it to the service when that starts.
        start_viewer_in_background(
            store=store,
            host=cfg.viewer_host,
            port=cfg.viewer_port,
            runner=runner,
            npm_mgr=npm_mgr,
            retry_s=10,
            token=load_or_create_token(cfg.log_dir),
        )

    try:
        mcp.run(transport="stdio")
    finally:
        _cleanup()
