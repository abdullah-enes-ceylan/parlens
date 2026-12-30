"""The tools for the shared rooms. The rooms themselves run in the Parlens service, reached over HTTP."""

from __future__ import annotations

import urllib.parse
from typing import Any

from mcp.server.mcpserver import Context  # needed at runtime for injection
from mcp.server.mcpserver.exceptions import ToolError

from .backends import AGENT_NAMES
from .caller import UNKNOWN_NAME, caller_from_context
from .processes import NESTED_TEXT
from .room_agents import room_members
from .room_context import ADDRESSING_RULE, CODE_RULE, label_code, quote_labels, speaker_label
from .runner import BridgeError
from .service import ServiceClient
from .tool_kit import LOOKS, WORKS, ToolKit


def add(kit: ToolKit, service: ServiceClient) -> None:
    runner = kit.runner

    # A room belongs to its folder: its messages tell about it, and its agents work there.
    def _room_allowed(room: dict[str, Any]) -> bool:
        try:
            runner.check_room_folder(room["folder"])
        except BridgeError:
            return False
        return True

    @kit.tool("List rooms", LOOKS)
    def room_list() -> str:
        """List the shared chat rooms (the user and two or more agents)."""
        rooms = (kit.wrap(service.call, "GET", "/api/rooms") or {}).get("rooms") or []
        if not rooms:
            return "No rooms created yet. Create one from the Parlens viewer, under Rooms."
        allowed = [r for r in rooms if _room_allowed(r)]
        hidden = len(rooms) - len(allowed)
        lines = [
            f"{r['room_id']} | {r['name']} | {r['folder']} | members={','.join(room_members(r))} | "
            f"{r.get('message_count', 0)} msgs | updated={r.get('updated_at', '')}"
            for r in allowed
        ]
        if hidden:
            lines.append(f"({hidden} room{'s' if hidden > 1 else ''} in folders outside allowed_roots not shown)")
        return "\n".join(lines)

    @kit.tool("Read a room", LOOKS)
    def room_read(room_id: str, since_seq: int = 0) -> str:
        """Read messages from a shared room (optionally only messages after since_seq)."""
        path = f"/api/rooms/{urllib.parse.quote(room_id, safe='')}/messages?since_seq={max(0, int(since_seq))}"
        data = kit.wrap(service.call, "GET", path) or {}
        meta, msgs = data.get("room") or {}, data.get("messages") or []
        kit.wrap(runner.check_room_folder, meta["folder"])
        agents = " | ".join(
            f"{AGENT_NAMES.get(a, a)}: {s.get('model') or 'default'}, {s.get('mode')}" for a, s in meta["agents"].items()
        )
        header = f"[room={meta['room_id']} | name={meta['name']} | folder={meta['folder']} | {agents}]"
        if not msgs:
            return f"{header}\n(no new messages)"
        code = label_code(str(m.get("text") or "") for m in msgs)
        lines = [header, ADDRESSING_RULE, CODE_RULE.format(code=code)]
        for m in msgs:
            lines.append(f"\n#{m['_seq']} [{code} {speaker_label(m, room_members(meta))} | {m.get('ts', '')}]\n{quote_labels(str(m.get('text') or ''))}")
        return "\n".join(lines)

    @kit.tool("Post into a room", WORKS)
    def room_post(
        room_id: str,
        text: str,
        caller_model: str | None = None,
        trigger_agy: bool = False,
        ctx: Context | None = None,
    ) -> str:
        """Post your reply into a shared room, under your own app's name.

        Args:
            room_id: Target room ID from room_list.
            text: Message content to post.
            caller_model: Optional name of the model you are.
            trigger_agy: Set True to also prompt Antigravity to respond in the room.
        """
        who = caller_from_context(ctx) or {"kind": "other", "name": UNKNOWN_NAME}
        if runner.nested():
            raise ToolError(NESTED_TEXT)
        room_path = f"/api/rooms/{urllib.parse.quote(room_id, safe='')}"
        room = (kit.wrap(service.call, "GET", f"{room_path}/messages?since_seq={2**53}") or {}).get("room") or {}
        kit.wrap(runner.check_room_folder, room["folder"])
        # Claude is one of the room's own agents; any other client joins as a guest.
        sender = {"sender": "claude"} if who["kind"] == "claude" else {
            "sender": "guest", "name": who["name"], "kind": who["kind"],
        }
        rec = kit.wrap(
            service.call, "POST", f"{room_path}/agent-messages",
            {**sender, "text": text, "model": caller_model, "trigger_agy": trigger_agy},
        )
        note = " | Antigravity triggered" if trigger_agy else ""
        return f"Posted to room={room_id} (id={rec['id']}{note})"
