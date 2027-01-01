"""Shared chat rooms of the user and two or more agents: the messages on disk, and whose turn it is.

Both are under one lock on purpose: a message is written and its agents are put in line at once,
so none is lost and no agent starts twice. The agents' settings are in room_agents.py, what an
agent gets to read in room_context.py.
"""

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
from typing import Any, Callable, Iterable

from .agy_backend import EFFORT_SUFFIX_RE
from .backends import (
    AGENT_NAMES,
    WRITE_MODES,
    AgentOutcome,
    BridgeError,
    NoReplyError,
    no_reply_text,
    truncate,
)
from .caller import UNKNOWN_NAME, describe_client
from .config import BridgeConfig
from .decisions import FILE as DECISIONS_FILE, Decisions, known_then, notes as decision_notes, read_reply
from .live import _ends_with_newline, _read_with_retry, _replace_with_retry
from .notify import done_text, question_text
from .room_agents import DEFAULT_MEMBERS, MODE_ORDER, ROOM_AGENTS, RoomSettings, resolve_targets, room_members
from .room_context import CONTEXT_NOTE_STATUSES, TRANSCRIPT_HEAD, coordination_notes, label_code, transcript
from .runner import ALLOWED_MODES, CANCELLED_TEXT, AgyRunner

log = logging.getLogger("parlens.room")

MAX_MESSAGE_BYTES = 120_000  # one posted message
MAX_TURNS = 16  # turns running at the same time, in all rooms together


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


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
    """Manages shared rooms stored as JSONL files under <log_dir>/rooms/."""

    def __init__(self, config: BridgeConfig, runner: AgyRunner) -> None:
        self.config = config
        self.runner = runner
        self.settings = RoomSettings(config, runner)
        self.decisions = Decisions(config.log_dir)
        self._deciding = threading.Lock()
        self.rooms_dir = config.log_dir / "rooms"
        self.rooms_dir.mkdir(parents=True, exist_ok=True)
        self.index_path = self.rooms_dir / "index.json"
        self._lock = threading.Lock()
        self._cond = threading.Condition()
        self._version = 0
        self._executor = ThreadPoolExecutor(max_workers=MAX_TURNS, thread_name_prefix="agy-room")
        # room_id -> agent -> whether a turn of it is running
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
        # (room_id, agent) -> the runner's job of its current turn
        self._jobs: dict[tuple[str, str], str] = {}
        # room_id -> (file size in bytes, line count) so _append_locked doesn't re-read the file
        self._room_lines: dict[str, tuple[int, int]] = {}
        # Who still owes an answer, on disk for note_interrupted(): room_id -> agent -> its mode,
        # or "" if its turn has not begun.
        self.open_turns_path = self.rooms_dir / "open-turns.json"
        self._open_turns: dict[str, dict[str, str]] = {}
        self._open_turns_lock = threading.Lock()
        self.on_done: Callable[..., None] | None = None  # see notify.py

    def _save_open_turns(self) -> None:
        with self._open_turns_lock:
            with self._lock:
                now: dict[str, dict[str, str]] = {}
                for room_id in {*self._busy, *self._queued}:
                    runs, busy = self._running.get(room_id, {}), self._busy.get(room_id, {})
                    waiting = self._queued.get(room_id, {})
                    owing = {
                        a: str(runs.get(a, {}).get("settings", {}).get("mode") or "") if busy.get(a) else ""
                        for a in ROOM_AGENTS if busy.get(a) or waiting.get(a)
                    }
                    if owing:
                        now[room_id] = owing
            if now == self._open_turns:
                return
            try:
                if now:
                    tmp = self.open_turns_path.with_name(f".{self.open_turns_path.name}.{os.getpid()}.tmp")
                    tmp.write_text(json.dumps(now), encoding="utf-8")
                    _replace_with_retry(tmp, self.open_turns_path)
                else:
                    self.open_turns_path.unlink(missing_ok=True)
                self._open_turns = now
            except OSError as e:
                log.warning("could not note which agents are working in rooms: %s", e)

    def note_interrupted(self) -> None:
        """Say in the rooms which agents were still to answer when the last service ended without
        being able to stop them (a crash, the Task Manager). Only for the service, once it has the port."""
        try:
            self._check_questions()
        except (BridgeError, OSError) as e:
            log.warning("could not check the open questions: %s", e)
        try:
            found = json.loads(_read_with_retry(self.open_turns_path))
        except FileNotFoundError:
            return
        except (OSError, ValueError) as e:
            log.warning("could not read %s: %s", self.open_turns_path, e)
            found = {}
        for room_id, agents in found.items() if isinstance(found, dict) else ():
            for agent, mode in agents.items() if isinstance(agents, dict) else ():
                if agent not in ROOM_AGENTS:
                    continue
                may_have_changed = mode in WRITE_MODES
                text = f"Parlens was closed before {AGENT_NAMES[agent]} had answered. Send the message again."
                if may_have_changed:
                    text += " It may already have changed files."
                try:
                    self._append_message(room_id, {
                        "sender": "system", "status": "ERROR", "agent": agent, "interrupted": True,
                        "may_have_changed": may_have_changed, "text": text,
                    })
                except (BridgeError, OSError) as e:  # the room was deleted, for example
                    log.warning("room %s: could not note that %s was interrupted: %s", room_id, agent, e)
        try:
            self.open_turns_path.unlink(missing_ok=True)
        except OSError as e:
            log.warning("could not remove %s: %s", self.open_turns_path, e)

    def _notify(self) -> None:
        self._save_open_turns()
        with self._cond:
            self._version += 1
            self._cond.notify_all()

    def wait_for_update(self, last_version: int, timeout: float = 0.5) -> int:
        with self._cond:
            if self._version == last_version:
                self._cond.wait(timeout=timeout)
            return self._version

    def _load_index(self) -> dict[str, dict[str, Any]]:
        try:
            raw = _read_with_retry(self.index_path)
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as e:
            msg = f"Cannot read {self.index_path}: {e}. Nothing was changed."
            raise BridgeError(msg, code="rooms_unreadable", detail=msg) from None
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as e:
            msg = f"{self.index_path} is not valid JSON ({e}). Nothing was changed."
            raise BridgeError(msg, code="rooms_unreadable", detail=msg) from None
        if not isinstance(data, dict):
            msg = f"{self.index_path} must be a JSON object. Nothing was changed."
            raise BridgeError(msg, code="rooms_unreadable", detail=msg)
        return data

    def _save_index(self, data: dict[str, dict[str, Any]]) -> None:
        # Atomic: a crash or a concurrent reader never sees a half-written index.
        tmp = self.index_path.with_name(f".{self.index_path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        _replace_with_retry(tmp, self.index_path)

    def _room_file(self, room_id: str) -> Path:
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,40}", room_id):
            raise BridgeError(f"Invalid room_id: {room_id!r}")
        return self.rooms_dir / f"{room_id}.jsonl"

    def list_rooms(self) -> list[dict[str, Any]]:
        with self._lock:
            index = self._load_index()
        rooms = list(index.values())
        for r in rooms:
            rid = r["room_id"]
            members = r["members"] = room_members(r)
            r["busy"], r["queued"] = self._busy_snapshot(rid, members), self._queued_snapshot(rid, members)
            r["agents"] = self.settings.agents_from_meta(r)
            r["questions"] = self._open_questions(r, members)
        rooms.sort(key=lambda x: x.get("updated_at") or x.get("created_at") or "", reverse=True)
        return rooms

    # --- Per-agent room settings (model, effort, mode) --------------------------

    def update_agent_settings(
        self,
        room_id: str,
        agent: str,
        model: str | None = None,
        effort: str | None = None,
        mode: str | None = None,
    ) -> dict[str, Any]:
        """Change one agent's model / effort / mode. Applies from that agent's next turn
        (a running turn keeps its settings) and posts a note every agent will see."""
        if agent not in ROOM_AGENTS:
            raise BridgeError(
                f"Invalid agent: {agent!r}. Allowed: {', '.join(ROOM_AGENTS)}",
                code="agent_unknown", agent=str(agent),
            )
        if not self.settings.can_run(agent) and (model is not None or effort is not None):
            if agent == "claude":
                raise BridgeError(
                    "Claude runs through Claude Desktop (MCP) here; Desktop decides its model.",
                    code="claude_desktop_model",
                )
            raise BridgeError(f"{AGENT_NAMES[agent]} CLI not found.", code="agent_missing", agent=agent)
        if mode is not None and mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {', '.join(MODE_ORDER)}", code="mode_invalid", mode=mode)

        model = model.strip() if isinstance(model, str) else None
        effort = (effort.strip().lower() or None) if isinstance(effort, str) else None
        ids = self.runner.agy.model_ids() if agent == "agy" and (model or effort) else None
        if model:
            self.settings.check_model(agent, model, ids)
        levels = ROOM_AGENTS[agent].backend.effort_levels
        if effort and not levels:
            raise BridgeError(f"{AGENT_NAMES[agent]} has no effort levels.", code="effort_invalid", effort=effort)
        if effort and effort not in levels:
            raise BridgeError(f"Invalid effort: {effort}. Allowed: {', '.join(levels)}", code="effort_invalid", effort=effort)

        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
            if not meta:
                raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
            agents = self.settings.agents_from_meta(meta)
            if agent not in agents:
                raise BridgeError(f"{AGENT_NAMES[agent]} is not in this room.", code="agent_not_in_room", agent=agent)
            cur = agents[agent]
            new = self.settings.changed(agent, cur, model, effort, mode, ids)
            changed = {k: new.get(k) for k in ("model", "effort", "mode") if cur.get(k) != new.get(k)}
            changes = [
                f"{k} {cur.get(k) or 'default'} → {v or 'default'}"
                for k, v in changed.items()
            ]
            if changes:
                agents[agent] = new
                saved = meta.get("agents")
                meta["agents"] = {**(saved if isinstance(saved, dict) else {}), **agents}
                self._save_index(index)
        if changes:
            self._append_message(room_id, {
                "sender": "system",
                "status": "SETTINGS",
                "agent": agent,
                "settings": changed,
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
        members: Iterable[str] | None = None,
    ) -> dict[str, Any]:
        """Create a room. Its agents start from the room defaults in config; `mode` /
        `agy_model` / `claude_model` override them (each agent can be changed later)."""
        cwd = self.runner.check_folder(folder)
        for agent in members or ():
            self.settings.check_member(agent)
        chosen = set(DEFAULT_MEMBERS if members is None else members)
        if len(chosen) < 2:
            raise BridgeError("A room needs at least two agents.", code="too_few_members")
        if mode is not None and mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {sorted(ALLOWED_MODES)}", code="mode_invalid", mode=mode)
        if agy_model:
            self.settings.check_model("agy", agy_model, self.runner.agy.model_ids())
        if claude_model:
            self.settings.check_model("claude", claude_model, None)
        note = None
        agents: dict[str, dict[str, Any]] = {}
        for agent in (a for a in ROOM_AGENTS if a in chosen):
            if agent == "agy":
                agents[agent], note = self.settings.default_agy_settings()
            else:
                agents[agent] = self.settings.default_settings(agent)
            if mode:
                agents[agent]["mode"] = mode
        if agy_model and "agy" in agents:
            m = EFFORT_SUFFIX_RE.match(agy_model)
            agents["agy"].update(model=agy_model, effort=m["level"] if m else agents["agy"]["effort"])
            note = None
        if claude_model and "claude" in agents:
            agents["claude"]["model"] = claude_model
        clean_name = " ".join((name or cwd.name).split())[:80] or cwd.name
        room_id = uuid.uuid4().hex[:10]
        now = _now_iso()
        meta: dict[str, Any] = {
            "room_id": room_id,
            "name": clean_name,
            "folder": str(cwd),
            "members": list(agents),
            "agents": agents,
            **{ROOM_AGENTS[a].session_fields[0]: None for a in agents},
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

    def rename_room(self, room_id: str, name: str) -> dict[str, Any]:
        """Rename a room without posting a message."""
        clean = " ".join((name if isinstance(name, str) else "").split())[:80]
        if not clean:
            raise BridgeError("Room name cannot be empty.", code="room_name_empty")
        changed = False
        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
            if not meta:
                raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
            if meta.get("name") != clean:
                meta["name"] = clean
                self._save_index(index)
                changed = True
        if changed:
            self._notify()
        return self.get_room(room_id)

    def delete_room(self, room_id: str) -> dict[str, Any]:
        """Move a room into <rooms_dir>/deleted/ and take it out of the index so it can be undone by hand."""
        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
            if not meta:
                raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
            src = self._room_file(room_id)
            if any(self._busy.get(room_id, {}).values()) or any(self._queued.get(room_id, {}).values()):
                raise BridgeError(
                    "An agent is still working or has messages waiting in this room. Wait until it is done, or press Stop.",
                    code="room_busy",
                )
            # Write the saved entry and move the messages before touching index.json:
            # a crash in between leaves the messages safely on disk.
            deleted_dir = self.rooms_dir / "deleted"
            deleted_dir.mkdir(parents=True, exist_ok=True)
            tmp_meta = deleted_dir / f".{room_id}.json.{os.getpid()}.tmp"
            tmp_meta.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            _replace_with_retry(tmp_meta, deleted_dir / f"{room_id}.json")
            if src.is_file():
                _replace_with_retry(src, deleted_dir / f"{room_id}.jsonl")
            del index[room_id]
            self._save_index(index)
            self._busy.pop(room_id, None)
            self._queued.pop(room_id, None)
            self._shared.pop(room_id, None)
            self._running.pop(room_id, None)
            self._room_lines.pop(room_id, None)
            for key in [k for k in self._turn_cancel if k[0] == room_id]:
                self._turn_cancel.pop(key, None)
            for key in [k for k in self._jobs if k[0] == room_id]:
                self._jobs.pop(key, None)
        self._notify()
        return {"ok": True, "room_id": room_id}

    def set_member(self, room_id: str, agent: str, present: bool) -> dict[str, Any]:
        """Add an agent to a room, or take it out. Its settings and its conversation are kept,
        so that it goes on where it was if it comes back."""
        members = self.get_room(room_id)["members"]  # raises for an unknown room
        if present:
            self.settings.check_member(agent)
        elif agent not in ROOM_AGENTS:
            raise BridgeError(
                f"Unknown agent: {agent!r}. Allowed: {', '.join(ROOM_AGENTS)}",
                code="agent_unknown", agent=str(agent),
            )
        if (agent in members) == present:
            return self.get_room(room_id)
        # Outside the lock: it may ask agy for its models.
        settings = self.settings.default_agy_settings()[0] if agent == "agy" else self.settings.default_settings(agent)
        with self._lock:
            index = self._load_index()
            meta = index[room_id]
            now = set(room_members(meta))
            if present:
                now.add(agent)
                saved = meta.get("agents")
                meta["agents"] = {agent: settings, **(saved if isinstance(saved, dict) else self.settings.agents_from_meta(meta))}
            else:
                now.discard(agent)
                if len(now) < 2:
                    raise BridgeError("A room needs at least two agents.", code="too_few_members")
                if self._busy.get(room_id, {}).get(agent) or self._queued.get(room_id, {}).get(agent):
                    raise BridgeError(
                        f"{AGENT_NAMES[agent]} is still working or has messages waiting. Wait until it is done, or press Stop.",
                        code="member_busy", agent=agent,
                    )
                (meta.get("questions") or {}).pop(agent, None)
            meta["members"] = [a for a in ROOM_AGENTS if a in now]
            self._save_index(index)
        self._append_message(room_id, {
            "sender": "system",
            "status": "SETTINGS",  # the other agents see it too
            "agent": agent,
            "member": present,
            "text": f"{AGENT_NAMES[agent]} {'joined' if present else 'left'} the room.",
        })
        return self.get_room(room_id)

    def get_room(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            index = self._load_index()
            meta = index.get(room_id)
        if not meta:
            raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
        meta = dict(meta)
        members = meta["members"] = room_members(meta)
        meta["busy"] = self._busy_snapshot(room_id, members)
        meta["queued"] = self._queued_snapshot(room_id, members)
        meta["live"] = self.live_snapshot(room_id, members)
        meta["agents"] = self.settings.agents_from_meta(meta)
        meta["questions"] = self._open_questions(meta, members)
        meta["decisions"] = self._read_decisions(meta["folder"])
        return meta

    def _read_decisions(self, folder: str) -> list[str] | None:
        """None if they can't be read, or no longer may be."""
        try:
            path = Path(folder).resolve(strict=True)
            return self.decisions.read(path) if self.runner.folder_allowed(path) else None
        except (OSError, RuntimeError):
            return None

    def _open_questions(self, meta: dict[str, Any], members: list[str]) -> dict[str, str]:
        """Those that can be answered: see _track_question."""
        saved = meta.get("questions")
        return {a: m for a, m in saved.items() if a in members and self.settings.can_run(a)} if isinstance(saved, dict) else {}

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

    @staticmethod
    def _count_lines(path: Path) -> int:
        try:
            with path.open("r", encoding="utf-8", errors="replace") as f:
                return sum(1 for _ in f)
        except FileNotFoundError:
            return 0

    def _append_locked(self, room_id: str, msg: dict[str, Any]) -> dict[str, Any]:
        path = self._room_file(room_id)
        index: dict[str, dict[str, Any]] | None = None
        index_err: Exception | None = None
        try:
            index = self._load_index()
        except (BridgeError, OSError) as e:
            index_err = e
        # Refuse to recreate a deleted room's file; if index.json itself is unreadable, still
        # allow recording an error in a room whose file already exists.
        if index is not None and room_id not in index:
            raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
        if index is None and not path.is_file():
            raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
        rec = dict(msg)
        rec.setdefault("ts", _now_iso())
        rec.setdefault("id", uuid.uuid4().hex[:10])
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            size = 0
        cached = self._room_lines.get(room_id)
        lines = cached[1] if cached is not None and cached[0] == size else self._count_lines(path)
        prefix = "\n" if size > 0 and not _ends_with_newline(path) else ""
        raw = (prefix + json.dumps(rec, ensure_ascii=False) + "\n").encode("utf-8", "replace")
        with path.open("ab") as f:
            f.write(raw)
            f.flush()
        seq = lines + 1
        self._room_lines[room_id] = (size + len(raw), seq)
        rec["_seq"] = seq  # real line number in the room file
        if index is not None:
            try:
                self._track_question(index[room_id], rec)
                index[room_id]["updated_at"] = rec["ts"]
                index[room_id]["message_count"] = seq
                self._save_index(index)
            except (BridgeError, OSError) as e:
                log.warning("room %s: message saved, but could not update index: %s", room_id, e)
        elif index_err is not None:
            log.warning("room %s: message saved, but could not update index: %s", room_id, index_err)
        return rec

    @staticmethod
    def _track_question(meta: dict[str, Any], rec: dict[str, Any]) -> None:
        """Which agent waits for an answer, and in which message it asked. It is over when the agent or the
        user says something new to each other. In the index, so that the list of rooms can show it."""
        saved = meta.get("questions")
        waiting = {a: m for a, m in saved.items() if isinstance(m, str)} if isinstance(saved, dict) else {}
        sender = next((a for a, info in ROOM_AGENTS.items() if info.sender == rec.get("sender")), None)
        over = [sender] if sender else rec.get("targets") or [] if rec.get("sender") == "user" else []
        for agent in over:
            waiting.pop(agent, None)
        if sender and rec.get("question"):
            waiting[sender] = rec["id"]
        meta["questions"] = waiting

    def _tell_decisions(self, room_id: str, agent: str, told: list[str]) -> None:
        """Note which decisions this agent knows now."""
        with self._lock:
            index = self._load_index()
            if room_id in index:
                known = index[room_id].get("decisions_told")
                if not isinstance(known, dict):
                    known = index[room_id]["decisions_told"] = {}
                if known.get(agent) != told:
                    known[agent] = told
                    self._save_index(index)

    def _write_decisions(self, room_id: str, agent: str, decided: list[str], since: int, last_seq: int) -> list[str]:
        """Add what the agent wrote down at the end of a turn that read the messages after `since`.

        Several agents that got the same message would each write the same decision, in words of their own, so
        only the first one's counts, unless this agent also had a message of its own to answer."""
        asked = [
            m for m in self.get_messages(room_id, since)
            if m["_seq"] <= last_seq and m.get("sender") == "user" and agent in (m.get("targets") or [])
        ]
        shared = [str(m.get("id")) for m in asked if len(m["targets"]) > 1]
        with self._deciding:
            meta = self.get_room(room_id)
            done = meta.get("decided_for") or []
            if shared and len(shared) == len(asked) and all(i in done for i in shared):
                return []
            written = self.decisions.add(self.runner.check_folder(meta["folder"]), decided, AGENT_NAMES[agent])
            if shared:
                try:
                    self._note_decided(room_id, shared)
                except (BridgeError, OSError) as e:  # then another agent may write it too
                    log.warning("room %s: could not note what was decided: %s", room_id, e)
        return written

    def _note_decided(self, room_id: str, messages: list[str]) -> None:
        with self._lock:
            index = self._load_index()
            if room_id in index:
                done = index[room_id].get("decided_for") or []
                index[room_id]["decided_for"] = [*(i for i in done if i not in messages), *messages][-20:]
                self._save_index(index)

    def remove_decision(self, room_id: str, message_id: str, number: Any) -> dict[str, Any]:
        """The user takes back a decision that an agent wrote with this message."""
        meta = self.get_room(room_id)
        written = next((m for m in self.get_messages(room_id) if m.get("id") == message_id), {}).get("decisions") or []
        if type(number) is not int or not 0 <= number < len(written):
            raise BridgeError("There is no such decision.")
        self.decisions.remove(self.runner.check_folder(meta["folder"]), written[number])
        self._notify()
        return {"decisions": self._read_decisions(meta["folder"])}

    def _close_question(self, room_id: str, agent: str) -> None:
        """The lock must be held."""
        index = self._load_index()
        saved = (index.get(room_id) or {}).get("questions")
        if isinstance(saved, dict) and saved.pop(agent, None):
            try:
                self._save_index(index)
            except OSError as e:
                log.warning("room %s: could not close the question of %s: %s", room_id, agent, e)

    def _check_questions(self) -> None:
        """Close those that the messages say are over: a crash between a message and the index, or an older
        Parlens, which doesn't know of questions."""
        with self._lock:
            index = self._load_index()
            changed = False
            for room_id, meta in index.items():
                if not (saved := meta.get("questions")):
                    continue
                told: dict[str, Any] = {}
                for msg in self.get_messages(room_id):
                    self._track_question(told, msg)
                real = told.get("questions") or {}
                meta["questions"] = {a: m for a, m in saved.items() if real.get(a) == m} if isinstance(saved, dict) else {}
                changed = changed or meta["questions"] != saved
            if changed:
                self._save_index(index)

    def _update_room_meta(self, room_id: str, **updates: Any) -> None:
        with self._lock:
            index = self._load_index()
            if room_id in index:
                index[room_id].update(updates)
                self._save_index(index)

    # --- One turn per room and agent; messages to a busy agent wait --------------

    def _busy_snapshot(self, room_id: str, members: Iterable[str]) -> dict[str, bool]:
        with self._lock:
            slot = self._busy.get(room_id, {})
            return {a: bool(slot.get(a)) for a in members}

    def _queued_snapshot(self, room_id: str, members: Iterable[str]) -> dict[str, list[str]]:
        with self._lock:
            q = self._queued.get(room_id, {})
            return {a: [m for m in q.get(a, []) if m] for a in members}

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
        meta = self._load_index().get(room_id)
        if not meta:
            return []
        agents = self.settings.agents_from_meta(meta)
        slot = self._busy.setdefault(room_id, {})
        msgs: list[dict[str, Any]] | None = None
        ready: list[str] = []
        for agent in agents:
            if not queues.get(agent) or slot.get(agent) or self._blocked_seq(room_id, agent, agents) is not None:
                continue
            if msgs is None:
                msgs = self.get_messages(room_id)
            queues.pop(agent)
            slot[agent] = True
            self._close_question(room_id, agent)  # whoever started the turn, and however it ends
            self._turn_cancel[(room_id, agent)] = threading.Event()
            self._running.setdefault(room_id, {})[agent] = self._describe_turn(room_id, agent, agents[agent], msgs)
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

    def _describe_turn(
        self, room_id: str, agent: str, settings: dict[str, Any], msgs: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """What a starting turn covers (every message so far) and what it is about, for the
        other agents' status line and for whoever waits for it."""
        if msgs is None:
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
        try:
            self._executor.submit(self._run_turn, room_id, agent)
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
            meta = self._load_index().get(room_id)
            if not meta:
                raise BridgeError(f"Room not found: {room_id!r}", code="room_not_found")
            agents = self.settings.agents_from_meta(meta)
            self._busy.setdefault(room_id, {})[agent] = True
            runs = self._running.setdefault(room_id, {})
            if agent not in runs:  # run directly, not through _claim_ready
                runs[agent] = self._describe_turn(room_id, agent, agents[agent])
            run = runs[agent]
            msgs = self.get_messages(room_id)
            blocked = self._blocked_seq(room_id, agent, agents, run["settings"].get("mode"), after=run["upto"])
            run["upto"] = blocked - 1 if blocked is not None else (msgs[-1]["_seq"] if msgs else 0)
            if waiting := self._queued.get(room_id, {}).get(agent):  # those it reads now wait no longer
                read = {m.get("id") for m in msgs if m["_seq"] <= run["upto"]}
                self._queued[room_id][agent] = [i for i in waiting if i not in read]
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
            self._turn_cancel.pop((room_id, agent), None)
            if room_id in self._busy:
                self._busy[room_id][agent] = False
            shared = self._shared.get(room_id)
            if shared is not None:
                if run is None:  # not a claimed turn: it covered everything
                    try:
                        msgs = self.get_messages(room_id)
                        upto = msgs[-1]["_seq"] if msgs else 0
                    except (BridgeError, OSError) as e:
                        log.warning("room %s: could not read messages at end of %s turn: %s", room_id, agent, e)
                        upto = max((m.seq for m in shared), default=0)
                else:
                    upto = int(run["upto"])
                for msg in shared:
                    if msg.seq <= upto and agent in msg.pending:
                        msg.pending.remove(agent)
                        msg.done.append((agent, failed))
                self._shared[room_id] = [msg for msg in shared if msg.pending]
        try:
            self._start_ready(room_id)
        except (BridgeError, OSError) as e:
            log.warning("room %s: could not start waiting turns after %s: %s", room_id, agent, e)
            self._notify()

    def _build_room_context(
        self,
        room_id: str,
        for_agent: str,
        own_sender: str,
        since_seq: int = 0,
        limit: int = 14,
        upto_seq: int | None = None,
        decisions: tuple[list[str], list[str] | None] | None = None,
    ) -> tuple[str, int]:
        """Build the prompt for an agent turn and return (prompt, last_seq_included).

        Messages after `upto_seq` are left out: the agent's next turn gets them. `since_seq`:
        see transcript(); `decisions`: those of the project, and what the agent knows of them."""
        with self._lock:
            meta = self._load_index().get(room_id) or {}
        members = room_members(meta)
        all_msgs = [m for m in self.get_messages(room_id) if upto_seq is None or m["_seq"] <= upto_seq]
        last_seq = all_msgs[-1]["_seq"] if all_msgs else 0
        code = label_code([*(str(m.get("text") or "") for m in all_msgs), *(decisions[0] if decisions else ())])
        lines = transcript(all_msgs, members, for_agent, own_sender, code, since_seq, limit)
        agent = next((a for a, info in ROOM_AGENTS.items() if info.sender == own_sender), None)
        if agent is not None:
            lines += coordination_notes(*self._others_at_work(room_id, agent, last_seq), all_msgs, code, self._open_questions(meta, members))
        if decisions and (decided := decision_notes(*decisions, code)):
            at = len(lines) if since_seq > 0 else lines.index(TRANSCRIPT_HEAD) - 1
            lines[at:at] = ["", *decided]
        return "\n".join(lines), last_seq

    def _others_at_work(
        self, room_id: str, agent: str, last_seq: int
    ) -> tuple[dict[str, dict[str, Any]], list[tuple[int, int, list[tuple[str, bool]]]]]:
        """The turns of other agents under way, and who already worked on messages `agent` takes in turns."""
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
        return runs, before

    @staticmethod
    def _check_message(text: str) -> None:
        if not text or not text.strip():
            raise BridgeError("Message cannot be empty.", code="message_empty")
        size = len(text.encode("utf-8", "replace"))
        if size > MAX_MESSAGE_BYTES:
            raise BridgeError(
                f"Message too long: {size:,} bytes, the limit is {MAX_MESSAGE_BYTES:,}. "
                "Put the long part in a file in the room's folder and mention the file.",
                code="message_too_long", size=size, limit=MAX_MESSAGE_BYTES,
            )

    def post_user_message(
        self,
        room_id: str,
        text: str,
        target: str | None = None,
    ) -> dict[str, Any]:
        self._check_message(text)
        members = self.get_room(room_id)["members"]  # raises for an unknown room
        named = resolve_targets(text, target, members)
        rec = self._post(room_id, text, named, members)
        for agent in ROOM_AGENTS:
            if agent in named - set(members):
                self._append_message(room_id, {
                    "sender": "system", "agent": agent, "absent": True, "text": f"{AGENT_NAMES[agent]} is not in this room.",
                })
        if "claude" in named.intersection(members) and not self.settings.can_run("claude"):
            # Claude through Claude Desktop (MCP): it has to be asked there.
            self._append_message(room_id, {
                "sender": "system",
                "waiting_desktop": True,
                "text": (
                    f"Waiting for Claude via MCP (`claude` CLI not installed). "
                    f"Ask Claude Desktop to call `room_read(room_id='{room_id}')` and `room_post(...)`."
                ),
            })
        return rec

    def answer_question(self, room_id: str, message_id: str, option: Any) -> dict[str, Any]:
        """The user's answer to a question of an agent: one of its options, to this agent only."""
        closed = BridgeError("This question has been answered already, or the conversation went on.", code="question_closed")
        meta = self.get_room(room_id)
        agent = next((a for a, m in (meta.get("questions") or {}).items() if m == message_id), None)
        if agent not in meta["members"] or not self.settings.can_run(agent):
            raise closed
        asked = next((m for m in self.get_messages(room_id) if m.get("id") == message_id), {})
        options = (asked.get("question") or {}).get("options") or []
        if type(option) is not int or not 0 <= option < len(options):
            raise BridgeError("There is no such option.")

        def still_open() -> None:  # a double click, or an answer in another window
            now = self._load_index().get(room_id, {})
            if (now.get("questions") or {}).get(agent) != message_id or agent not in room_members(now):
                raise closed

        return self._post(room_id, options[option], {agent}, meta["members"], {"answer_to": message_id}, still_open)

    def _post(
        self, room_id: str, text: str, named: set[str], members: list[str], more: dict[str, Any] | None = None,
        check: Callable[[], None] = lambda: None,
    ) -> dict[str, Any]:
        """Save a message of the user and start the agents it is for. `check` may refuse it at the last moment."""
        targets = named.intersection(members)
        first = self.config.room_all_first
        runnable = sorted(
            (a for a in members if a in targets and self.settings.can_run(a)), key=lambda a: a != first
        )
        with self._lock:
            check()
            # In one go: no turn may read the message before it is known who has to wait on it.
            rec = self._append_locked(room_id, {
                "sender": "user",
                "text": text.strip(),
                "targets": sorted(targets),
                **(more or {}),
            })
            if len(runnable) > 1 and rec.get("_seq"):
                self._shared.setdefault(room_id, []).append(SharedMessage(int(rec["_seq"]), runnable))
            for a in runnable:
                self._queued.setdefault(room_id, {}).setdefault(a, []).append(rec["id"])
        self._start_ready(room_id)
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
        members = self.get_room(room_id)["members"]  # raises for an unknown room
        if trigger_agy and "agy" not in members:
            raise BridgeError(
                "Antigravity is not in this room; post without trigger_agy.",
                code="agent_not_in_room", agent="agy",
            )
        guest: dict[str, Any] = {}
        if sender == "guest":
            who = describe_client(name) or {"name": UNKNOWN_NAME}
            guest = {"name": who["name"], "kind": kind if kind in ("codex", "opencode", "cursor") else "other"}
        rec = self._append_message(room_id, {
            "sender": sender if sender in {"user", "guest", *(info.sender for info in ROOM_AGENTS.values())} else "claude",
            **guest,
            "model": model or None,
            "text": text.strip(),
        })
        if trigger_agy:
            self._request_turn(room_id, "agy", rec["id"])
        return rec

    def _run_turn(self, room_id: str, agent: str) -> None:
        """One turn of an agent, as a job of the runner, like the ones MCP clients start.

        No total time limit: the turn is stopped only after `watchdog_idle_s` of silence or by
        the user; either way the text written so far is kept."""
        started = time.monotonic()
        failed = ran = goes_on = False
        question = None
        cancel_ev = threading.Event()
        settings: dict[str, Any] = {}
        name = AGENT_NAMES.get(agent, agent)
        sender = ROOM_AGENTS[agent].sender if agent in ROOM_AGENTS else agent

        try:
            settings, upto, cancel_ev = self._begin_turn(room_id, agent)
            # Read after _begin_turn: a previous turn may have stored a new session / last_seq.
            meta = self.get_room(room_id)
            session_field, seen_field = ROOM_AGENTS[agent].session_fields
            session = meta.get(session_field)
            since = int(meta.get(seen_field) or 0) if session else 0

            def _attempt(session: str | None, since_seq: int) -> tuple[AgentOutcome, int, list[str]]:
                if cancel_ev.is_set():
                    raise BridgeError(CANCELLED_TEXT)
                known = meta.get("decisions_told")
                told = known.get(agent) if since_seq > 0 and isinstance(known, dict) else None
                now = self._read_decisions(meta["folder"])
                if now is None:  # it can't be read: nothing has changed for the agent
                    now = told or []
                prompt, included_seq = self._build_room_context(
                    room_id, for_agent=name, own_sender=sender, since_seq=since_seq, upto_seq=upto,
                    decisions=(now, told),
                )
                job_id = self.runner.start_job(
                    prompt=prompt,
                    folder=meta["folder"],
                    model=settings.get("model"),
                    mode=settings.get("mode") or "plan",
                    effort=settings.get("effort"),
                    conversation_id=session,
                    tool_name=f"room_{agent}",
                    agent=agent,
                )
                with self._lock:
                    self._jobs[(room_id, agent)] = job_id
                if cancel_ev.is_set():  # Stop came while the job was being started
                    self.runner.cancel_job(job_id)
                try:
                    return self.runner.wait_job(job_id), included_seq, known_then(now, told)
                finally:
                    with self._lock:
                        self._jobs.pop((room_id, agent), None)

            if session and not self._has_news_for(room_id, sender, since, upto):
                return  # a queued message was already read by the turn that just ended
            ran = True
            try:
                end, last_seq, told = _attempt(session, since)
            except BridgeError as first_err:
                if not session or not self.runner.backends[agent].session_missing(str(first_err)):
                    raise
                # The saved session is gone: start a fresh one with the recent transcript.
                # (Other failures keep it; resetting it would lose the agent's memory.)
                log.warning("room %s: %s session %s not found, starting a fresh one", room_id, agent, session)
                self._update_room_meta(room_id, **{session_field: None, seen_field: 0})
                end, last_seq, told = _attempt(None, 0)
            if end.session:
                self._update_room_meta(room_id, **{session_field: end.session, seen_field: last_seq})
            question, decided = read_reply(end.text or "")
            written: list[str] = []
            not_written = ""
            if decided:
                try:
                    written = self._write_decisions(room_id, agent, decided, since, last_seq)
                except (BridgeError, OSError) as e:
                    not_written = f"What {name} wanted to add to {DECISIONS_FILE} was not written: {e}"
            with self._lock:
                goes_on = bool(self._queued.get(room_id, {}).get(agent))  # its next turn closes the question at once
            self._append_message(room_id, {
                "sender": sender,
                "model": end.model or "default",
                "elapsed_s": round(time.monotonic() - started, 1),
                "text": end.text or "(empty output)",
                **({"tokens": end.tokens} if end.tokens else {}),
                **({"files": end.files} if end.files else {}),
                **({"question": question} if question else {}),
                **({"decisions": written} if decided and not not_written else {}),
            })
            try:
                self._tell_decisions(room_id, agent, told + written)
            except (BridgeError, OSError) as e:  # then it is told once more
                log.warning("room %s: could not note the decisions that %s knows: %s", room_id, agent, e)
            if not_written:
                self._append_message(room_id, {"sender": "system", "status": "WARNING", "text": not_written})
            if end.note:
                self._append_message(room_id, {"sender": "system", "status": "WARNING", "text": end.note})
        except Exception as e:
            failed = True
            elapsed = round(time.monotonic() - started, 1)
            no_reply = e.info if isinstance(e, NoReplyError) else None
            partial = e.partial if isinstance(e, BridgeError) else ""
            if partial:  # watchdog or Stop: keep what it had written so far
                try:
                    self._append_message(room_id, {
                        "sender": sender,
                        "model": getattr(e, "model", None) or settings.get("model") or "default",
                        "elapsed_s": elapsed,
                        "partial": True,
                        "text": partial,
                    })
                except Exception as write_err:
                    log.warning("room %s: could not save partial reply for %s: %s", room_id, agent, write_err)
            reason = str(getattr(e, "reason", None) or e)
            text = f"{name} error: {reason}"
            extra: dict[str, Any] = (
                {"no_reply": no_reply}
                if no_reply
                else {"agent": agent, "failed": True, "reason": reason, **({"partial_above": True} if partial else {})}
            )
            if files := getattr(e, "files", None):
                extra["files"] = files
            try:
                self._append_message(room_id, {
                    "sender": "system",
                    "status": "ERROR",
                    "elapsed_s": elapsed,
                    "text": no_reply_text(no_reply) if no_reply
                    else text + (" (its partial reply is above)" if partial else ""),
                    **extra,
                })
            except Exception as write_err:
                log.warning("room %s: could not write error message for %s: %s", room_id, agent, write_err)
        finally:
            if ran and not cancel_ev.is_set():
                self._tell_done(room_id, name, time.monotonic() - started, failed, bool(question) and not failed and not goes_on)
            self._finish_turn(room_id, agent, failed)

    def _tell_done(self, room_id: str, name: str, seconds: float, failed: bool, asks: bool) -> None:
        """A word on the desktop (notify.py)."""
        if self.on_done is None:
            return
        try:
            room = str(self.get_room(room_id)["name"])
            self.on_done(*(question_text(name, room) if asks else done_text([name], room, seconds, failed)), None if asks else seconds)
        except Exception as e:  # e.g. the room was deleted meanwhile
            log.warning("room %s: no message that %s is done: %s", room_id, name, e)

    def cancel_room(self, room_id: str, agent: str | None = None) -> None:
        """Stop the room's running turns and drop queued ones (Stop means stop); with `agent`, only its own."""
        if agent is not None and agent not in self.get_room(room_id)["members"]:
            raise BridgeError(f"{agent!r} is not in this room.")
        idle = False
        with self._lock:
            if agent is None:
                self._queued.pop(room_id, None)
                self._shared.pop(room_id, None)
            else:
                self._queued.get(room_id, {}).pop(agent, None)
                run = self._running.get(room_id, {}).get(agent)
                shared = self._shared.get(room_id, [])
                for msg in shared:
                    # What its running turn covers is settled when that turn ends (_finish_turn). On
                    # the others it never worked, so nobody is told that it went first.
                    if agent in msg.pending and (run is None or msg.seq > int(run["upto"])):
                        msg.pending.remove(agent)
                self._shared[room_id] = [msg for msg in shared if msg.pending]
                idle = run is None
            job_ids = [job for (rid, a), job in self._jobs.items() if rid == room_id and agent in (None, a)]
            for a, busy in self._busy.get(room_id, {}).items():
                if busy and agent in (None, a):
                    self._turn_cancel.setdefault((room_id, a), threading.Event()).set()
        for job_id in job_ids:
            self.runner.cancel_job(job_id)
        if agent is not None and idle:  # else when its turn has ended: until then it may still write
            self._start_ready(room_id)  # somebody may have waited for it

    def live_snapshot(self, room_id: str, members: Iterable[str]) -> dict[str, Any]:
        """Live progress of the room's running turns, for the room view."""
        with self._lock:
            jobs = {agent: self._jobs.get((room_id, agent)) for agent in members}
        runs = {run.get("job_id"): run for run in self.runner.live_status()} if any(jobs.values()) else {}
        return {
            agent: {k: runs[job].get(k) for k in ("current", "steps", "elapsed_s", "idle_s", "watchdog_idle_s")}
            if job and job in runs else None
            for agent, job in jobs.items()
        }

    def cleanup_all(self) -> None:
        with self._lock:
            room_ids = list({rid for rid, _agent in [*self._jobs, *self._turn_cancel]})
        for rid in room_ids:
            self.cancel_room(rid)
        self._executor.shutdown(wait=False, cancel_futures=True)
