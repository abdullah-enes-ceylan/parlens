"""3-way shared chat room manager (User + Claude + Antigravity) for parlens."""

from __future__ import annotations

import datetime as dt
import json
import logging
import os
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .backends import (
    AGENT_NAMES,
    CLAUDE_EFFORT_LEVELS,
    CLAUDE_MODEL_RE,
    WRITE_MODES,
    ClaudeStream,
    NoReplyError,
    claude_command,
    claude_model_mismatch,
    claude_session_missing,
    claude_turn_env,
    discover_claude_path,
    main_model_from_usage,
    no_reply_text,
)
from .caller import UNKNOWN_NAME, describe_client
from .config import BridgeConfig
from .live import _replace_with_retry
from .runner import (
    ALLOWED_MODES,
    EFFORT_LEVELS,
    EFFORT_SUFFIX_RE,
    MODEL_RE,
    AgyRunner,
    BridgeError,
    exec_stream,
    truncate,
)

log = logging.getLogger("parlens.room")

MENTION_AGY_RE = re.compile(r"@(agy|antigravity|gemini)\b", re.I)
MENTION_CLAUDE_RE = re.compile(r"@claude\b", re.I)
MENTION_ALL_RE = re.compile(r"@(all|herkes|both|ikisi)\b", re.I)

# Error notices are included in agent context, but only this many characters of them.
SYSTEM_NOTE_CHARS = 300
HISTORY_CHARS = 2500  # per message, for older history an agent gets on its first turn
MAX_MESSAGE_BYTES = 120_000  # one posted message
CONTEXT_BYTES = 150_000  # all messages in one prompt; agy takes 180,000 bytes in total


ROOM_AGENTS = ("agy", "claude")
MODE_ORDER = ("plan", "accept-edits", "auto")
SENDER_OF = {"agy": "antigravity", "claude": "claude"}
AGENT_OF_SENDER = {v: k for k, v in SENDER_OF.items()}
# Told to every agent with the transcript, so it doesn't act on a request meant for the other.
ADDRESSING_RULE = (
    "Lines marked [USER → name] are addressed to that participant. Act only on requests "
    "addressed to you or to all; read the others as context, do not carry them out."
)


def speaker_label(msg: dict[str, Any]) -> str:
    """Transcript label for a room message: who wrote it and, for the user, to whom.

    [USER → Antigravity], [USER → all], [USER (note)]; plain [USER] for messages saved
    before targets were recorded. Agent and system messages keep their sender name.
    """
    sender = str(msg.get("sender") or "user")
    if sender == "guest":  # the suffix keeps a client called "user" from passing for the user
        return f"{str(msg.get('name') or UNKNOWN_NAME).upper()} ({UNKNOWN_NAME})"
    if sender != "user":
        return sender.upper()
    targets = msg.get("targets")
    if not isinstance(targets, list):
        return "USER"
    names = [AGENT_NAMES[a] for a in ROOM_AGENTS if a in targets]
    if not names:
        return "USER (note)"
    if len(names) == len(ROOM_AGENTS):
        return "USER → all"
    return f"USER → {', '.join(names)}"


# Room system notes kept in agent context (others are UI-only).
CONTEXT_NOTE_STATUSES = ("ERROR", "SETTINGS", "WARNING")


# agy's message, on stderr and (JSON-escaped) in its result: conversation "<id>" not found
_AGY_CONVERSATION_MISSING_RE = re.compile(r'\bconversation\s+(?:\\?"[^"\n]{1,80}\\?"\s+)?not found', re.I)


def agy_conversation_missing(error_text: str) -> bool:
    """agy could not find the conversation to resume: `conversation "<id>" not found`."""
    return bool(_AGY_CONVERSATION_MISSING_RE.search(error_text or ""))


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def resolve_targets(text: str, explicit_target: str | None = None) -> set[str]:
    """Determine which agents should respond ('agy', 'claude', or both)."""
    if explicit_target in ("agy", "claude", "both", "none"):
        if explicit_target == "none":
            return set()
        if explicit_target == "both":
            return {"agy", "claude"}
        return {explicit_target}

    targets: set[str] = set()
    if MENTION_ALL_RE.search(text):
        return {"agy", "claude"}
    if MENTION_AGY_RE.search(text):
        targets.add("agy")
    if MENTION_CLAUDE_RE.search(text):
        targets.add("claude")
    return targets


@dataclass
class SharedMessage:
    """A message to several agents (@all) that not all of them have dealt with yet."""

    seq: int
    pending: list[str]  # agents that still have to, in the order in which writers take turns
    done: list[tuple[str, bool]] = field(default_factory=list)  # (agent, whether its turn failed)


def first_blocked_seq(
    agent: str,
    mode: str | None,
    shared: list[SharedMessage],
    modes: dict[str, str | None],
    running: dict[str, dict[str, Any]],
    after: int = 0,
) -> int | None:
    """The first shared message (past `after`) that `agent` may not start on yet, or None.

    Agents that may change files take a message to several of them one at a time, in the
    message's order; an agent that only reads never waits and is never waited for. `modes` are
    the room's settings, `running` the turns under way, which keep the mode they started with.

    The order must be the same for every message: agents that wait only for those ahead of
    them in one common order can never end up waiting for each other.
    """
    if mode not in WRITE_MODES:
        return None
    for msg in shared:
        if msg.seq <= after or agent not in msg.pending:
            continue
        place = msg.pending.index(agent)
        for i, other in enumerate(msg.pending):
            if other == agent:
                continue
            run = running.get(other)
            if run and run["upto"] >= msg.seq:  # working on it right now
                blocks = run["settings"].get("mode") in WRITE_MODES
            else:
                blocks = i < place and modes.get(other) in WRITE_MODES
            if blocks:
                return msg.seq
    return None


class RoomManager:
    """Manages shared 3-way rooms stored as JSONL files under <log_dir>/rooms/."""

    def __init__(self, config: BridgeConfig, runner: AgyRunner) -> None:
        self.config = config
        self.runner = runner
        self.rooms_dir = config.log_dir / "rooms"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.rooms_dir / "index.json"
        self.claude_path = discover_claude_path(getattr(config, "claude_path", None))
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._version = 0
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agy-room")
        # room_id -> {"agy": bool, "claude": bool}
        self._busy: dict[str, dict[str, bool]] = {}
        # room_id -> agent -> ids of messages that arrived while that agent was busy.
        # They are not lost: the agent's next turn reads every message since its last one.
        self._queued: dict[str, dict[str, list[str]]] = {}
        # room_id -> messages to several agents that some of them still have to deal with
        self._shared: dict[str, list[SharedMessage]] = {}
        # room_id -> agent -> the running turn: start time, settings, last seq it covers, what it's on.
        self._running: dict[str, dict[str, dict[str, Any]]] = {}
        # (room_id, agent) -> cancel signal of its current turn. Made when the agent is marked
        # busy, so Stop also reaches a turn that is waiting or just starting, and dropped when it
        # is marked free, so a late Stop never reaches the next turn.
        self._turn_cancel: dict[tuple[str, str], threading.Event] = {}
        # room_id -> live progress of the running Claude turn (agy's comes from the runner)
        self._claude_live: dict[str, dict[str, Any]] = {}
        # room_id -> list of active agy job_ids
        self._agy_jobs: dict[str, list[str]] = {}

    def _notify(self) -> None:
        with self._cond:
            self._version += 1
            self._cond.notify_all()

    def wait_for_update(self, last_version: int, timeout: float = 0.5) -> int:
        with self._cond:
            if self._version == last_version:
                self._cond.wait(timeout=timeout)
            return self._version

    def _load_index(self) -> dict[str, dict[str, Any]]:
        if not self.index_path.is_file():
            return {}
        try:
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, json.JSONDecodeError):
            return {}

    def _save_index(self, data: dict[str, dict[str, Any]]) -> None:
        # Atomic: a crash or a concurrent reader never sees a half-written index.
        tmp = self.index_path.with_name(f".{self.index_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _replace_with_retry(tmp, self.index_path)

    def _room_file(self, room_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,40}", room_id):
            raise BridgeError(f"Invalid room_id: {room_id!r}")
        return self.rooms_dir / f"{room_id}.jsonl"

    def capabilities(self) -> dict[str, Any]:
        return {
            "agy_cli": bool(self.config.agy_path and Path(self.config.agy_path).is_file()),
            "claude_cli": bool(self.claude_path),
            "claude_mode": "cli" if self.claude_path else "mcp",
            "allowed_roots": [str(r) for r in self.config.refresh_allowed_roots()],
        }

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            index = self._load_index()
        rooms = list(index.values())
        for r in rooms:
            rid = r["room_id"]
            r["busy"] = dict(self._busy.get(rid, {"agy": False, "claude": False}))
            r["queued"] = self._queued_snapshot(rid)
            r["agents"] = self._agents_from_meta(r)
        rooms.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
        return rooms

    # --- Per-agent room settings (model, effort, mode) --------------------------

    def agy_model_families(self, refresh: bool = False) -> list[dict[str, Any]]:
        """`agy models` grouped into families: gemini-helium-{low,medium,...} -> one entry."""
        families: dict[str, dict[str, Any]] = {}
        for e in self.runner.list_model_entries(refresh=refresh):
            m = EFFORT_SUFFIX_RE.match(e["id"])
            base = m["base"] if m else e["id"]
            label = re.sub(r"\s*\([^)]*\)\s*$", "", e["label"]) if m else e["label"]
            fam = families.setdefault(base, {"base": base, "label": label or base, "levels": [], "blocked": True})
            if m and m["level"] not in fam["levels"]:
                fam["levels"].append(m["level"])
            fam["blocked"] = fam["blocked"] and bool(e["blocked"])
        for fam in families.values():
            fam["levels"].sort(key=EFFORT_LEVELS.index)
        return list(families.values())

    @staticmethod
    def _pick_level(levels: list[str], wanted: str | None) -> str | None:
        if not levels:
            return None
        if wanted in levels:
            return wanted
        if "medium" in levels:
            return "medium"
        return levels[len(levels) // 2]

    def _default_mode(self) -> str:
        mode = str(self.config.default_mode or "plan")
        return mode if mode in ALLOWED_MODES else "plan"

    def _default_agy_settings(self) -> tuple[dict[str, Any], str | None]:
        """Resolve config.room_agy_model (a name fragment) against `agy models`.

        Returns (settings, note); note says why another model was picked.
        """
        wanted = str(getattr(self.config, "room_agy_model", "") or "").strip()
        effort = str(getattr(self.config, "room_effort", "") or "").strip().lower() or None
        settings: dict[str, Any] = {"model": self.config.default_model, "effort": effort, "mode": self._default_mode()}
        try:
            usable = [f for f in self.agy_model_families() if not f["blocked"]]
        except (BridgeError, OSError):
            return settings, None  # agy unavailable: keep agy's own default model
        if not usable:
            return settings, None
        w = wanted.lower()
        pick = None
        if w:
            pick = next((f for f in usable if w == f["base"].lower()), None) or next(
                (f for f in usable if w in f["base"].lower() or w in f["label"].lower()), None
            )
        note = None
        if pick is None:
            pick = usable[0]
            if w:
                note = f"Antigravity default model '{wanted}' was not found; using {pick['label']}."
        level = self._pick_level(pick["levels"], effort)
        settings["model"] = f"{pick['base']}-{level}" if level else pick["base"]
        settings["effort"] = level
        return settings, note

    def _default_claude_settings(self) -> dict[str, Any]:
        effort = str(getattr(self.config, "room_effort", "") or "").strip().lower()
        return {
            "model": str(getattr(self.config, "room_claude_model", "") or "sonnet"),
            "effort": effort if effort in CLAUDE_EFFORT_LEVELS else "medium",
            "mode": self._default_mode(),
        }

    def _agents_from_meta(self, meta: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """Each agent's settings; rooms created before per-agent settings are read from
        their old single `mode` / `agy_model` / `claude_model` fields."""
        agents = meta.get("agents")
        if isinstance(agents, dict) and all(isinstance(agents.get(a), dict) for a in ROOM_AGENTS):
            return {a: dict(agents[a]) for a in ROOM_AGENTS}
        mode = str(meta.get("mode") or "plan")
        agy_model = meta.get("agy_model") or None
        m = EFFORT_SUFFIX_RE.match(agy_model) if agy_model else None
        return {
            "agy": {"model": agy_model, "effort": m["level"] if m else None, "mode": mode},
            "claude": {
                "model": meta.get("claude_model") or self._default_claude_settings()["model"],
                "effort": self._default_claude_settings()["effort"],
                "mode": mode,
            },
        }

    def room_options(self, refresh: bool = False) -> dict[str, Any]:
        """Choices for the room settings bar."""
        agy: dict[str, Any] = {"available": False, "families": [], "error": None}
        try:
            agy["families"] = self.agy_model_families(refresh=refresh)
            agy["available"] = True
        except (BridgeError, OSError) as e:
            agy["error"] = str(e)
        return {
            "modes": [m for m in MODE_ORDER if m in ALLOWED_MODES],
            "agy": agy,
            "claude": {
                "available": bool(self.claude_path),
                "models": list(getattr(self.config, "room_claude_models", []) or []),
                "efforts": list(CLAUDE_EFFORT_LEVELS),
            },
        }

    def _check_model(self, agent: str, model: str, ids: set[str] | None) -> None:
        """Refuse a model that is malformed (it becomes a command-line argument), blocked or unknown."""
        if agent == "claude":
            if not CLAUDE_MODEL_RE.fullmatch(model):
                raise BridgeError(f"Invalid Claude model: {model!r}")
            return
        if not MODEL_RE.fullmatch(model):
            raise BridgeError(f"Invalid model id: {model!r}")
        if self.runner.is_model_blocked(model):
            raise BridgeError(f"Model is blocked by bridge policy: {model}")
        if ids is not None and model not in ids:
            raise BridgeError(f"Unknown Antigravity model: {model} (see agy models).")

    def update_agent_settings(
        self,
        room_id: str,
        agent: str,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Change one agent's model / effort / mode. Applies from that agent's next turn
        (a running turn keeps its settings) and posts a note both agents will see."""
        if agent not in ROOM_AGENTS:
            raise BridgeError(f"Invalid agent: {agent!r}. Allowed: {', '.join(ROOM_AGENTS)}")
        if agent == "claude" and not self.claude_path and (model is not None or effort is not None):
            raise BridgeError("Claude runs through Claude Desktop (MCP) here; Desktop decides its model.")
        if mode is not None and mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {', '.join(MODE_ORDER)}")

        model = model.strip() if isinstance(model, str) else None
        effort = (effort.strip().lower() or None) if isinstance(effort, str) else None
        ids = self.runner._available_model_ids() if agent == "agy" and (model or effort) else None
        if model:
            self._check_model(agent, model, ids)
        if agent == "agy" and effort and effort not in EFFORT_LEVELS:
            raise BridgeError(f"Invalid effort: {effort}. Allowed: {', '.join(EFFORT_LEVELS)}")
        if agent == "claude" and effort and effort not in CLAUDE_EFFORT_LEVELS:
            raise BridgeError(f"Invalid effort: {effort}. Allowed: {', '.join(CLAUDE_EFFORT_LEVELS)}")

        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
            if not meta:
                raise BridgeError(f"Room not found: {room_id!r}")
            agents = self._agents_from_meta(meta)
            cur = agents[agent]
            new = dict(cur)
            if model:
                new["model"] = model
            if effort is not None:
                new["effort"] = effort
            elif model and agent == "agy":
                new["effort"] = None  # set from the new id's level below, if it has one
            if agent == "agy" and new.get("model"):
                # The level is part of agy model ids (gemini-helium-medium): keep them in step.
                m = EFFORT_SUFFIX_RE.match(str(new["model"]))
                if m and effort and effort != m["level"]:  # an explicit effort wins over the id's level
                    target = f"{m['base']}-{effort}"
                    if ids is not None and target not in ids:
                        raise BridgeError(f"{m['base']} has no '{effort}' effort level.")
                    new["model"], m = target, EFFORT_SUFFIX_RE.match(target)
                if m:
                    new["effort"] = m["level"]
            if mode is not None:
                new["mode"] = mode
            changes = [
                f"{k} {cur.get(k) or 'default'} → {new.get(k) or 'default'}"
                for k in ("model", "effort", "mode")
                if cur.get(k) != new.get(k)
            ]
            if changes:
                agents[agent] = new
                meta["agents"] = agents
                self._save_index(index)
        if changes:
            self._append_message(room_id, {
                "sender": "system",
                "status": "SETTINGS",
                "agent": agent,
                "text": f"{AGENT_NAMES[agent]} settings: {', '.join(changes)}. Applies from its next turn.",
            })
            self._start_ready(room_id)  # an agent that now only reads has nobody to wait for
        return {"room_id": room_id, "agent": agent, "settings": new, "changed": bool(changes)}

    def create_room(
        self,
        name: str,
        folder: str,
        mode: str | None = None,
        agy_model: str | None = None,
        claude_model: str | None = None,
    ) -> dict[str, Any]:
        """Create a room. Both agents start from the room defaults in config; `mode` /
        `agy_model` / `claude_model` override them (each agent can be changed later)."""
        cwd = self.runner.check_folder(folder)
        if mode is not None and mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {sorted(ALLOWED_MODES)}")
        if agy_model:
            self._check_model("agy", agy_model, self.runner._available_model_ids())
        if claude_model:
            self._check_model("claude", claude_model, None)
        agy, note = self._default_agy_settings()
        claude = self._default_claude_settings()
        if agy_model:
            agy["model"] = agy_model
            m = EFFORT_SUFFIX_RE.match(agy_model)
            agy["effort"] = m["level"] if m else agy["effort"]
            note = None
        if claude_model:
            claude["model"] = claude_model
        if mode:
            agy["mode"] = claude["mode"] = mode
        clean_name = (name or cwd.name).strip()[:80] or cwd.name
        room_id = uuid.uuid4().hex[:10]
        now = _now_iso()
        meta: dict[str, Any] = {
            "room_id": room_id,
            "name": clean_name,
            "folder": str(cwd),
            "agents": {"agy": agy, "claude": claude},
            "agy_conversation_id": None,
            "claude_session_id": None,
            "created_at": now,
            "updated_at": now,
            "message_count": 0,
        }
        with self._lock:
            index = self._load_index()
            index[room_id] = meta
            self._save_index(index)
            self._room_file(room_id).touch(exist_ok=True)
        self._notify()
        if note:
            self._append_message(room_id, {"sender": "system", "status": "SETTINGS", "agent": "agy", "text": note})
        return meta

    def get_room(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
        if not meta:
            raise BridgeError(f"Room not found: {room_id!r}")
        meta = dict(meta)
        meta["busy"] = dict(self._busy.get(room_id, {"agy": False, "claude": False}))
        meta["queued"] = self._queued_snapshot(room_id)
        meta["live"] = self.live_snapshot(room_id)
        meta["agents"] = self._agents_from_meta(meta)
        return meta

    def get_messages(self, room_id: str, since_seq: int = 0) -> list[dict[str, Any]]:
        path = self._room_file(room_id)
        if not path.is_file():
            return []
        msgs: list[dict[str, Any]] = []
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for idx, raw in enumerate(f, start=1):
                if idx <= since_seq:
                    continue
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        obj["_seq"] = idx
                        msgs.append(obj)
                except json.JSONDecodeError:
                    continue
        return msgs

    def _append_message(self, room_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            rec = self._append_locked(room_id, msg)
        self._notify()
        return rec

    def _append_locked(self, room_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        path = self._room_file(room_id)
        rec = dict(msg)
        rec.setdefault("ts", _now_iso())
        rec.setdefault("id", uuid.uuid4().hex[:10])
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
        index = self._load_index()
        if room_id in index:
            index[room_id]["updated_at"] = rec["ts"]
            index[room_id]["message_count"] = int(index[room_id].get("message_count", 0)) + 1
            self._save_index(index)
            rec["_seq"] = index[room_id]["message_count"]  # line number in the room file
        return rec

    def _update_room_meta(self, room_id: str, **updates: Any) -> None:
        with self._lock:
            index = self._load_index()
            if room_id in index:
                index[room_id].update(updates)
                self._save_index(index)

    # --- One turn per room and agent; messages to a busy agent wait --------------

    def _queued_snapshot(self, room_id: str) -> dict[str, list[str]]:
        with self._lock:
            q = self._queued.get(room_id, {})
            return {a: [m for m in q.get(a, []) if m] for a in ROOM_AGENTS}

    def _request_turn(self, room_id: str, agent: str, msg_id: str | None = None) -> bool:
        """Start a turn for `agent`, or queue it if that agent is already working in this room
        or has to wait for another one. Returns True if its turn started now."""
        with self._lock:
            self._queued.setdefault(room_id, {}).setdefault(agent, []).append(msg_id or "")
        return agent in self._start_ready(room_id)

    def _start_ready(self, room_id: str) -> list[str]:
        """Start a turn for every agent that has messages waiting, is free and has nobody to
        wait for (see `first_blocked_seq`)."""
        with self._lock:
            ready = self._claim_ready(room_id)
        self._notify()
        for agent in ready:
            self._submit_turn(room_id, agent)
        return ready

    def _claim_ready(self, room_id: str) -> list[str]:
        """Mark the agents that can start as busy and return them; the lock must be held.

        Claiming happens here, before the turns run, so two quick messages can never both start
        a turn. The turn keeps the settings the agent has now: whether it had to wait depends
        on its mode."""
        queues = self._queued.get(room_id, {})
        if not any(queues.values()):
            return []
        agents = self._agents_from_meta(self._load_index().get(room_id) or {})
        slot = self._busy.setdefault(room_id, {"agy": False, "claude": False})
        ready: list[str] = []
        for agent in ROOM_AGENTS:
            if not queues.get(agent) or slot.get(agent) or self._blocked_seq(room_id, agent, agents) is not None:
                continue
            queues.pop(agent)
            slot[agent] = True
            self._turn_cancel[(room_id, agent)] = threading.Event()
            self._running.setdefault(room_id, {})[agent] = self._describe_turn(room_id, agent, agents[agent])
            ready.append(agent)
        return ready

    def _blocked_seq(
        self, room_id: str, agent: str, agents: dict[str, dict[str, Any]],
        mode: str | None = None, after: int = 0,
    ) -> int | None:
        modes = {a: s.get("mode") for a, s in agents.items()}
        return first_blocked_seq(
            agent, mode or modes.get(agent), self._shared.get(room_id, []), modes,
            self._running.get(room_id, {}), after,
        )

    def _describe_turn(self, room_id: str, agent: str, settings: dict[str, Any]) -> dict[str, Any]:
        """What a starting turn covers (every message so far) and what it is about, for the
        other agents' status line and for whoever waits for it."""
        msgs = self.get_messages(room_id)
        on = next(
            (m for m in reversed(msgs)
             if m.get("sender") == "user" and (not isinstance(m.get("targets"), list) or agent in m["targets"])),
            None,
        )
        return {
            "started": time.time(),
            "settings": dict(settings),
            "upto": msgs[-1]["_seq"] if msgs else 0,
            "on": truncate(" ".join(str(on.get("text") or "").split()), 140) if on else "",
        }

    def _submit_turn(self, room_id: str, agent: str) -> None:
        run = self._run_agy_turn if agent == "agy" else self._run_claude_cli_turn
        try:
            self._executor.submit(run, room_id)
        except RuntimeError:  # executor shut down (bridge exiting)
            with self._lock:
                self._running.get(room_id, {}).pop(agent, None)
                self._turn_cancel.pop((room_id, agent), None)
                self._busy.setdefault(room_id, {})[agent] = False
            self._notify()

    def _begin_turn(self, room_id: str, agent: str) -> tuple[dict[str, Any], int, threading.Event]:
        """Called by a turn as it starts: its settings, the last message it may read and its
        cancel signal.

        It reads what arrived since it was claimed too, but stops before a shared message on
        which it has to wait for another agent: having read it, it would act on it."""
        with self._lock:
            agents = self._agents_from_meta(self._load_index().get(room_id) or {})
            self._busy.setdefault(room_id, {"agy": False, "claude": False})[agent] = True
            runs = self._running.setdefault(room_id, {})
            if agent not in runs:  # run directly, not through _claim_ready
                runs[agent] = self._describe_turn(room_id, agent, agents[agent])
            run = runs[agent]
            msgs = self.get_messages(room_id)
            blocked = self._blocked_seq(room_id, agent, agents, run["settings"].get("mode"), after=run["upto"])
            run["upto"] = blocked - 1 if blocked is not None else (msgs[-1]["_seq"] if msgs else 0)
            cancel = self._turn_cancel.setdefault((room_id, agent), threading.Event())
            result = dict(run["settings"]), int(run["upto"]), cancel
        self._notify()
        return result

    def _has_news_for(self, room_id: str, own_sender: str, since_seq: int, upto_seq: int) -> bool:
        """Whether others wrote anything up to `upto_seq` that an agent resuming at `since_seq`
        hasn't seen."""
        return any(
            m.get("sender") not in ("system", own_sender) or m.get("status") in CONTEXT_NOTE_STATUSES
            for m in self.get_messages(room_id, since_seq=since_seq)
            if m.get("sender") != own_sender and m["_seq"] <= upto_seq
        )

    def _finish_turn(self, room_id: str, agent: str, failed: bool = False) -> None:
        """End of a turn, whether it succeeded or not: mark the agent free, take it off the
        shared messages the turn covered, and start whoever can go now. That can be the same
        agent again: messages that queued up meanwhile all go in its next turn."""
        with self._lock:
            run = self._running.get(room_id, {}).pop(agent, None)
            if run is None:  # not a claimed turn: it covered everything
                msgs = self.get_messages(room_id)
                upto = msgs[-1]["_seq"] if msgs else 0
            else:
                upto = int(run["upto"])
            self._turn_cancel.pop((room_id, agent), None)
            self._busy.setdefault(room_id, {"agy": False, "claude": False})[agent] = False
            shared = self._shared.get(room_id, [])
            for msg in shared:
                if msg.seq <= upto and agent in msg.pending:
                    msg.pending.remove(agent)
                    msg.done.append((agent, failed))
            self._shared[room_id] = [msg for msg in shared if msg.pending]
        self._start_ready(room_id)

    def _build_room_context(
        self,
        room_id: str,
        for_agent: str,
        own_sender: str,
        since_seq: int = 0,
        limit: int = 14,
        upto_seq: int | None = None,
    ) -> tuple[str, int]:
        """Build the prompt for an agent turn and return (prompt, last_seq_included).

        Messages after `upto_seq` are left out: the agent's next turn gets them.

        When since_seq > 0 the agent is resuming its own session and already remembers
        everything up to its previous turn, so only newer messages from the *other*
        participants are sent (delta mode). This avoids re-sending the whole transcript
        on every turn, which is a significant token cost with long agent sessions.
        """
        all_msgs = [m for m in self.get_messages(room_id) if upto_seq is None or m["_seq"] <= upto_seq]
        last_seq = all_msgs[-1]["_seq"] if all_msgs else 0
        # Plain system notices carry no conversational value; error notices are kept (shortened)
        # so an agent still knows that a previous turn failed.
        convo = [
            m for m in all_msgs
            if m.get("sender") != "system" or m.get("status") in CONTEXT_NOTE_STATUSES
        ]

        if since_seq > 0:
            msgs = [m for m in convo if m["_seq"] > since_seq and m.get("sender") != own_sender]
            if not msgs:
                msgs = convo[-1:]
            lines = [
                f"(Shared room, continued. You are {for_agent}. {ADDRESSING_RULE}) "
                "New messages since your last reply:",
            ]
        else:
            msgs = convo[-limit:]
            lines = [
                "You are participating in a shared 3-way engineering room (User + Claude + Antigravity).",
                f"You are replying as {for_agent}. Be concise, collaborative, and build on what others already said.",
                ADDRESSING_RULE,
                "",
                "Recent room transcript:",
            ]
        # What the agent has to answer goes in full: everything new to it or, on its first
        # turn, everything from the user's last message on. Newest first, so that if it is too
        # much in total, the oldest messages are the ones shortened.
        asked = 0 if since_seq > 0 else max(
            (m["_seq"] for m in msgs if m.get("sender") == "user"), default=last_seq
        )
        left = CONTEXT_BYTES
        shown: list[str] = []
        for m in reversed(msgs):
            text = str(m.get("text") or "")
            if m.get("sender") == "system":
                text = truncate(text, SYSTEM_NOTE_CHARS)
            elif m["_seq"] < asked:
                text = truncate(text, HISTORY_CHARS)
            raw = text.encode("utf-8", "replace")
            if len(raw) > left:
                text = raw[:left].decode("utf-8", "ignore") + "\n...[truncated]"
            left = max(0, left - len(raw))
            shown.append(f"[{speaker_label(m)}]: {text}")
        lines.extend(reversed(shown))
        lines.extend(self._coordination_notes(room_id, own_sender, all_msgs, last_seq))
        return "\n".join(lines), last_seq

    def _coordination_notes(
        self, room_id: str, own_sender: str, all_msgs: list[dict[str, Any]], last_seq: int
    ) -> list[str]:
        """Lines the bridge adds on its own (the user never writes them):
        - what the other agents are working on right now, so they don't collide;
        - on a message agents take in turns, who already worked on it."""
        agent = AGENT_OF_SENDER.get(own_sender)
        if agent is None:
            return []
        with self._lock:
            busy = self._busy.get(room_id, {})
            runs = {
                a: dict(run) for a, run in self._running.get(room_id, {}).items() if a != agent and busy.get(a)
            }
            before = [
                (msg.seq, len(msg.done) + len(msg.pending), list(msg.done))
                for msg in self._shared.get(room_id, [])
                if msg.done and msg.seq <= last_seq and agent in msg.pending
            ]
        notes: list[str] = []
        for other, run in runs.items():
            mins = int((time.time() - float(run["started"])) // 60)
            about = f' on: "{run["on"]}"' if run.get("on") else ""
            notes.append(
                f"(Status: {AGENT_NAMES[other]} is working right now ({mins} min so far){about}. "
                "Avoid changing the same files at the same time.)"
            )
        by_seq = {m["_seq"]: m for m in all_msgs}
        for seq, count, done in before:
            msg_text = truncate(" ".join(str((by_seq.get(seq) or {}).get("text") or "").split()), 140)
            to = "both of you" if count == 2 else "all of you"
            worked = [AGENT_NAMES[a] for a, failed in done if not failed]
            failures = [AGENT_NAMES[a] for a, failed in done if failed]
            parts = [f'The message "{msg_text}" was sent to {to}.']
            if worked:
                parts.append(
                    f"{' and '.join(worked)} went first; the reply is above. "
                    "Do not redo that work: check it and add only what is missing or wrong."
                )
            if failures:
                parts.append(
                    f"{' and '.join(failures)} went first but did not finish (see the error above); "
                    "some of the work may already be done, so look at the current state before you start."
                )
            notes.append(f"({' '.join(parts)})")
        return [""] + notes if notes else []

    @staticmethod
    def _check_message(text: str) -> None:
        if not text or not text.strip():
            raise BridgeError("Message cannot be empty.")
        size = len(text.encode("utf-8", "replace"))
        if size > MAX_MESSAGE_BYTES:
            raise BridgeError(
                f"Message too long: {size:,} bytes, the limit is {MAX_MESSAGE_BYTES:,}. "
                "Put the long part in a file in the room's folder and mention the file."
            )

    def post_user_message(
        self,
        room_id: str,
        text: str,
        target: str | None = None,
    ) -> dict[str, Any]:
        self._check_message(text)
        self.get_room(room_id)  # raises for an unknown room
        targets = resolve_targets(text, explicit_target=target)
        first = self.config.room_all_first
        runnable = sorted(
            (a for a in ROOM_AGENTS if a in targets and (a == "agy" or self.claude_path)),
            key=lambda a: (a != first, ROOM_AGENTS.index(a)),
        )
        with self._lock:
            # In one go: no turn may read the message before it is known who has to wait on it.
            rec = self._append_locked(room_id, {
                "sender": "user",
                "text": text.strip(),
                "targets": sorted(targets),
            })
            if len(runnable) > 1 and rec.get("_seq"):
                self._shared.setdefault(room_id, []).append(SharedMessage(int(rec["_seq"]), runnable))
            for a in runnable:
                self._queued.setdefault(room_id, {}).setdefault(a, []).append(rec["id"])
        self._start_ready(room_id)
        if "claude" in targets and not self.claude_path:
            # Claude through Claude Desktop (MCP): it has to be asked there.
            self._append_message(room_id, {
                "sender": "system",
                "text": (
                    f"Waiting for Claude via MCP (`claude` CLI not installed). "
                    f"Ask Claude Desktop to call `room_read(room_id='{room_id}')` and `room_post(...)`."
                ),
            })
        return rec

    def post_agent_message_from_mcp(
        self,
        room_id: str,
        text: str,
        sender: str = "claude",
        model: str | None = None,
        trigger_agy: bool = False,
        name: str | None = None,
        kind: str | None = None,
    ) -> dict[str, Any]:
        """`sender="guest"` is an MCP client other than Claude (e.g. Codex), shown by `name`."""
        self._check_message(text)
        self.get_room(room_id)  # raises for an unknown room
        guest: dict[str, Any] = {}
        if sender == "guest":
            who = describe_client(name) or {"name": UNKNOWN_NAME}
            guest = {"name": who["name"], "kind": kind if kind in ("codex", "cursor") else "other"}
        rec = self._append_message(room_id, {
            "sender": sender if sender in ("claude", "antigravity", "user", "guest") else "claude",
            **guest,
            "model": model or None,
            "text": text.strip(),
        })
        if trigger_agy:
            self._request_turn(room_id, "agy", rec["id"])
        return rec

    def _run_agy_turn(self, room_id: str, meta: dict[str, Any] | None = None) -> None:
        agy, upto, cancel_ev = self._begin_turn(room_id, "agy")
        # Re-read meta: a previous turn may have stored a new conversation_id / last_seq.
        meta = self.get_room(room_id)
        conv_id = meta.get("agy_conversation_id")
        since = int(meta.get("agy_last_seq") or 0) if conv_id else 0
        started = time.monotonic()
        failed = False

        def _attempt(conv: str | None, since_seq: int) -> tuple[str, int]:
            if cancel_ev.is_set():
                raise BridgeError("status=CANCELLED: stopped by the user before it started.")
            prompt, included_seq = self._build_room_context(
                room_id, for_agent="Antigravity", own_sender="antigravity", since_seq=since_seq, upto_seq=upto
            )
            job_id = self.runner.start_job(
                prompt=prompt,
                folder=meta["folder"],
                model=agy.get("model"),
                mode=agy.get("mode") or "plan",
                effort=agy.get("effort"),
                conversation_id=conv,
                tool_name="room_agy",
            )
            with self._lock:
                self._agy_jobs.setdefault(room_id, []).append(job_id)
            if cancel_ev.is_set():  # Stop came while the job was being started
                self.runner.cancel_job(job_id)
            try:
                # Wait for completion in 30s slices
                while True:
                    state, out = self.runner.get_job_result(job_id, wait_s=30)
                    if state != "RUNNING":
                        return out, included_seq
            finally:
                with self._lock:
                    ids = self._agy_jobs.get(room_id, [])
                    if job_id in ids:
                        ids.remove(job_id)

        try:
            if conv_id and not self._has_news_for(room_id, "antigravity", since, upto):
                return  # a queued message was already read by the turn that just ended
            try:
                output, last_seq = _attempt(conv_id, since)
            except BridgeError as first_err:
                if not conv_id or not agy_conversation_missing(str(first_err)):
                    raise
                # The saved conversation is gone: start a fresh one with the recent transcript.
                # (Other failures keep it; resetting it would lose the agent's memory.)
                log.warning("room %s: agy conversation %s not found, starting a fresh one", room_id, conv_id)
                self._update_room_meta(room_id, agy_conversation_id=None, agy_last_seq=0)
                output, last_seq = _attempt(None, 0)

            elapsed = round(time.monotonic() - started, 1)
            # Extract clean response body and conversation_id
            conv_m = re.search(r"conversation_id=([0-9a-fA-F-]{36})", output)
            if conv_m:
                self._update_room_meta(
                    room_id, agy_conversation_id=conv_m.group(1), agy_last_seq=last_seq
                )
            marker = "<<< Antigravity response:\n"
            clean = output.split(marker, 1)[1].strip() if marker in output else output.strip()
            self._append_message(room_id, {
                "sender": "antigravity",
                "model": agy.get("model") or "default",
                "elapsed_s": elapsed,
                "text": clean,
            })
        except Exception as e:
            failed = True
            elapsed = round(time.monotonic() - started, 1)
            no_reply = e.info if isinstance(e, NoReplyError) else None
            self._append_message(room_id, {
                "sender": "system",
                "status": "ERROR",
                "elapsed_s": elapsed,
                "text": no_reply_text(no_reply) if no_reply else f"Antigravity error: {e}",
                **({"no_reply": no_reply} if no_reply else {}),
            })
        finally:
            self._finish_turn(room_id, "agy", failed)

    def _run_claude_cli_turn(self, room_id: str, meta: dict[str, Any] | None = None) -> None:
        """One Claude turn via `claude -p` with streaming output.

        No total time limit: like agy, the turn is stopped only after `watchdog_idle_s` of
        silence (no event at all) or by the user; either way the text written so far is kept.
        """
        assert self.claude_path is not None
        claude, upto, cancel_ev = self._begin_turn(room_id, "claude")
        meta = self.get_room(room_id)
        session_id = meta.get("claude_session_id")
        since = int(meta.get("claude_last_seq") or 0) if session_id else 0
        started = time.monotonic()
        failed = False
        streams: list[ClaudeStream] = []
        # Rooms are never held back by it; it keeps an MCP client's agent out of these files.
        write_key = f"room:{room_id}:claude"

        def _on_line(st: ClaudeStream, line: str) -> None:
            st.feed(line)
            with self._lock:
                live = self._claude_live.get(room_id)
                if live is not None:
                    live.update(last_signal=time.time(), steps=st.steps, current=st.current)

        def _attempt(session: str | None, since_seq: int) -> tuple[ClaudeStream, int]:
            assert self.claude_path is not None
            if cancel_ev.is_set():
                raise BridgeError("status=CANCELLED: stopped by the user before it started.")
            prompt, included_seq = self._build_room_context(
                room_id, for_agent="Claude", own_sender="claude", since_seq=since_seq, upto_seq=upto
            )
            cmd = claude_command(
                self.claude_path, str(claude.get("mode") or "plan"), claude.get("model"), claude.get("effort"),
                session, strict_mcp=getattr(self.config, "room_claude_strict_mcp", False),
            )
            st = ClaudeStream()
            streams.append(st)
            now = time.time()
            with self._lock:
                self._claude_live[room_id] = {
                    "started": now, "last_signal": now, "steps": 0, "current": st.current,
                    "watchdog_idle_s": self.config.watchdog_idle_s,
                }
            pids: list[int] = []

            def _on_start(proc: Any) -> None:
                pids.append(proc.pid)
                self.runner.agent_started(proc.pid)

            try:
                rc, out, err = exec_stream(
                    cmd, meta["folder"], label="claude",
                    idle_s=self.config.watchdog_idle_s or None,
                    stdin_text=prompt, env=claude_turn_env(), cancel=cancel_ev,
                    on_line=lambda line: _on_line(st, line), on_start=_on_start,
                )
            finally:
                for pid in pids:
                    self.runner.agent_ended(pid)
            res = st.result
            if res is None:
                raise BridgeError(
                    f"claude exited {rc} without a result: {truncate((err or out[-800:]).strip(), 1500)}"
                )
            if res.get("is_error") or res.get("subtype") != "success":
                detail = str(res.get("result") or "").strip() or err.strip() or "no details"
                raise BridgeError(f"claude reported {res.get('subtype') or 'an error'}: {truncate(detail, 1500)}")
            return st, included_seq

        try:
            if session_id and not self._has_news_for(room_id, "claude", since, upto):
                return  # a queued message was already read by the turn that just ended
            self.runner.claim_writes(write_key, Path(meta["folder"]), "claude", str(claude.get("mode") or "plan"))
            try:
                st, last_seq = _attempt(session_id, since)
            except BridgeError as first_err:
                if not session_id or not claude_session_missing(str(first_err)):
                    raise
                # The saved session is gone: start a fresh one with the recent transcript.
                # (Other quick failures keep the session; resetting it would lose its memory.)
                log.warning("room %s: claude session %s not found, starting a fresh one", room_id, session_id)
                self._update_room_meta(room_id, claude_session_id=None, claude_last_seq=0)
                st, last_seq = _attempt(None, 0)
            elapsed = round(time.monotonic() - started, 1)
            res = st.result or {}
            text = str(res.get("result") or "").strip() or st.partial_text
            # The model that actually wrote the reply (an alias like "sonnet" resolves to the
            # latest model; an alias the CLI doesn't know silently falls back to its default).
            model_used = st.model or main_model_from_usage(res.get("modelUsage")) or claude.get("model")
            if st.session_id:
                self._update_room_meta(room_id, claude_session_id=st.session_id, claude_last_seq=last_seq)
            mismatch = claude_model_mismatch(claude.get("model"), model_used)
            self._append_message(room_id, {
                "sender": "claude",
                "model": model_used or "claude-cli",
                "elapsed_s": elapsed,
                "text": text or "(empty output)",
            })
            if mismatch:
                self._append_message(room_id, {"sender": "system", "status": "WARNING", "text": mismatch})
        except Exception as e:
            failed = True
            elapsed = round(time.monotonic() - started, 1)
            st = streams[-1] if streams else None
            partial = st.partial_text if st else ""
            if partial and isinstance(e, BridgeError):
                # Watchdog or Stop: keep what Claude had written so far.
                self._append_message(room_id, {
                    "sender": "claude",
                    "model": (st.model if st else None) or claude.get("model") or "claude-cli",
                    "elapsed_s": elapsed,
                    "partial": True,
                    "text": partial,
                })
            self._append_message(room_id, {
                "sender": "system",
                "status": "ERROR",
                "elapsed_s": elapsed,
                "text": f"Claude CLI error: {e}" + (" (its partial reply is above)" if partial else ""),
            })
        finally:
            with self._lock:
                self._claude_live.pop(room_id, None)
            self.runner.release_writes(write_key)
            self._finish_turn(room_id, "claude", failed)

    def cancel_room(self, room_id: str) -> None:
        """Stop the room's running turns and drop queued ones (Stop means stop)."""
        with self._lock:
            self._queued.pop(room_id, None)
            self._shared.pop(room_id, None)
            agy_ids = list(self._agy_jobs.pop(room_id, []))
            for agent in ROOM_AGENTS:
                if self._busy.get(room_id, {}).get(agent):
                    self._turn_cancel.setdefault((room_id, agent), threading.Event()).set()  # a running Claude turn kills its process within a second
        for jid in agy_ids:
            self.runner.cancel_job(jid)

    def live_snapshot(self, room_id: str) -> dict[str, Any]:
        """Live progress of the room's running turns, for the room view."""
        now = time.time()
        out: dict[str, Any] = {"agy": None, "claude": None}
        with self._lock:
            c = dict(self._claude_live.get(room_id) or {})
            job_ids = set(self._agy_jobs.get(room_id, []))
        if c:
            out["claude"] = {
                "current": c.get("current"), "steps": c.get("steps", 0),
                "elapsed_s": round(now - float(c["started"]), 1),
                "idle_s": round(now - float(c["last_signal"]), 1),
                "watchdog_idle_s": c.get("watchdog_idle_s"),
            }
        if job_ids:
            try:
                runs = self.runner.live_status()
            except Exception:
                runs = []
            run = next((r for r in runs if r.get("job_id") in job_ids), None)
            if run:
                out["agy"] = {k: run.get(k) for k in ("current", "steps", "elapsed_s", "idle_s", "watchdog_idle_s")}
        return out

    def cleanup_all(self) -> None:
        with self._lock:
            room_ids = list(set(self._agy_jobs) | {rid for rid, _agent in self._turn_cancel})
        for rid in room_ids:
            self.cancel_room(rid)
        self._executor.shutdown(wait=False, cancel_futures=True)
