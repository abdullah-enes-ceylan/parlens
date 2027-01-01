"""Who called Parlens: the MCP client's own name, from the connection it opened.

Clients introduce themselves once per connection (`clientInfo` in the MCP handshake). Every
logged event carries that as `caller`, so the viewer and chat.md show Codex as Codex. It is
the client's claim, good for display only: never decide permissions with it.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # the viewer uses this module too and doesn't need the MCP SDK
    from mcp.server.mcpserver import Context

# clientInfo.name prefix -> (kind, shown name). The kind picks the colour in the viewer.
_KNOWN = (
    # The desktop app calls itself "local-agent-mode-" and the name of the server's entry in its settings.
    (re.compile(r"claude|local-agent-mode-", re.I), "claude", "Claude"),
    (re.compile(r"codex", re.I), "codex", "Codex"),
    (re.compile(r"opencode", re.I), "opencode", "OpenCode"),
    # Cursor until 2026-11-30. Its terminal tool is "grok-shell-" and the name of the server's entry.
    (re.compile(r"cursor|grok-shell|grok[-_ ]?build", re.I), "cursor", "Grok Build"),
    (re.compile(r"antigravity", re.I), "antigravity", "Antigravity"),
)
UNKNOWN_NAME = "MCP client"
# Events written before callers were recorded: they were always shown as Claude.
LEGACY_NAME = "Claude"


def _clean(value: Any, limit: int = 40) -> str:
    """One short printable line: the name ends up in headings and agent prompts."""
    text = "".join(c if c.isprintable() else " " for c in str(value or ""))
    return " ".join(re.sub(r"[\[\]`<>|]", " ", text).split())[:limit].strip()


def describe_client(name: Any, title: Any = None, version: Any = None) -> dict[str, str] | None:
    """{"kind", "name", "client", "version"} for a clientInfo; None when it has no name."""
    client = _clean(name, 64)
    shown = _clean(title) or _clean(name)
    if not shown:
        return None
    kind, label = "other", shown
    for pattern, known_kind, known_label in _KNOWN:
        if pattern.match(client):
            kind, label = known_kind, known_label
            break
    return {"kind": kind, "name": label, "client": client, "version": _clean(version, 24)}


def caller_from_context(ctx: Context | None) -> dict[str, str] | None:
    """The client behind a tool call; None if it didn't say (or outside a connection)."""
    if ctx is None:
        return None
    try:
        params = ctx.session.client_params
        info = params.client_info if params else None
        if info is not None:
            return describe_client(info.name, info.title, info.version)
        from mcp_types import CLIENT_INFO_META_KEY

        # Newer protocol: sent with each request; client_params stays empty without capabilities.
        raw = (ctx.request_context.meta or {}).get(CLIENT_INFO_META_KEY)
        if isinstance(raw, dict):
            return describe_client(raw.get("name"), raw.get("title"), raw.get("version"))
    except (AttributeError, ValueError, LookupError, ImportError):
        pass
    return None


def caller_name(event: dict[str, Any]) -> str:
    """The caller's name for a logged event."""
    if str(event.get("tool") or "").startswith("room_"):
        return "Room"
    if "caller" not in event:
        return LEGACY_NAME
    caller = event["caller"]
    if not isinstance(caller, dict):
        return UNKNOWN_NAME
    # Looked up again: older versions logged some known clients as unknown ones.
    known = describe_client(caller.get("client"))
    return known["name"] if known and known["kind"] != "other" else str(caller.get("name") or UNKNOWN_NAME)
