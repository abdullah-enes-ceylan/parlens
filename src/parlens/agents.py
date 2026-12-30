"""The agents that Parlens can call, and what is known of each without starting it.

Whatever goes through all agents starts from this list. A new one needs an entry here and a
Backend (how it is run and what its output means), a place in BACKENDS and AgyRunner in
runner.py, a check in `parlens doctor` (cli.py), and its name, logo and colour on the page
(web/messages.js, web/rooms.js, web/base.css).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Agent:
    id: str  # in tools, settings and the log; also the name of its program
    name: str  # the name people see
    sender: str  # its name as the writer of a message, in the log and in rooms
    mentions: tuple[str, ...]  # what it is called with after an @ in a room
    session_fields: tuple[str, str]  # where a room keeps its conversation and the last message it read


# In the order in which they are listed and take turns.
AGENTS: dict[str, Agent] = {a.id: a for a in (
    Agent("agy", "Antigravity", "antigravity", ("agy", "antigravity", "gemini"), ("agy_conversation_id", "agy_last_seq")),
    Agent("claude", "Claude", "claude", ("claude",), ("claude_session_id", "claude_last_seq")),
    Agent("codex", "Codex", "codex", ("codex",), ("codex_session_id", "codex_last_seq")),
    Agent("opencode", "OpenCode", "opencode", ("opencode",), ("opencode_session_id", "opencode_last_seq")),
)}
