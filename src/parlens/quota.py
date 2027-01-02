"""How much of each agent's quota is left, and when it is renewed. Asking costs no quota.

Every agent tells it in its own way:
- agy: `agy usage --json`, asked by the process that serves the viewer, at most every few minutes.
- Codex: its app-server, asked like agy. The session files hold the numbers of its last answers as well, also of
  those outside of Parlens; they count while it doesn't answer (OpenAI calls the app-server experimental).
- Claude: `claude -p /usage`, asked like agy. Every run says it too, and the last one is remembered in the
  log folder: for a Claude that is too old for the question, or while it doesn't answer.

Only what an agent says when it is asked counts what was used elsewhere, such as in their apps, so each
number carries the time it is from.

A number that isn't understood is left out: the formats belong to the CLIs and may change with any
update. Next to these numbers stand account data and other people's conversations, so only the
fields of `_limit` are passed on, and nothing that was read is ever logged.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from .filelock import file_lock
from .live import _read_with_retry, _replace_with_retry

log = logging.getLogger("parlens.quota")

ASK_EVERY_S = 300.0
RETRY_S = 60.0  # after it failed
FRESH_S = 60.0  # for somebody who opens the quota window
CODEX_FILES = 5  # look into this many of the newest session files
CODEX_TAIL_BYTES = 262_144  # the numbers follow every answer, so they stand near the end
HOURS_5, WEEK = 300, 10_080  # minutes
_AGY_WINDOWS = {"5h": HOURS_5, "weekly": WEEK}
_CLAUDE_WINDOWS = {"five_hour": HOURS_5, "seven_day": WEEK}
_CLAUDE_KINDS = {"session": HOURS_5, "weekly_all": WEEK}

Limit = dict[str, Any]


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _when(value: Any) -> float | None:
    """Seconds since 1970 from such a number or an ISO time."""
    if isinstance(value, str):
        try:
            made = datetime.fromisoformat(value)
            return made.timestamp() if made.tzinfo else None
        except (ValueError, OverflowError, OSError):
            return None
    seconds = _number(value)
    return seconds if seconds is not None and 1e9 < seconds < 1e10 else None


def _limit(minutes: Any, left: float | None, resets_at: Any, group: str = "", main: bool = True) -> Limit | None:
    """One limit; `left` is the share that is left (0 to 1), `minutes` the length of its window."""
    length = _number(minutes)
    if length is None or length <= 0 or left is None or not 0 <= left <= 1:
        return None
    # Rounded as agy does it, so that both show the same number.
    return {"group": group, "main": main, "minutes": int(length), "left": round(left * 100), "resets_at": _when(resets_at)}


def _left(used: Any) -> float | None:
    """The share that is left; a little more than all of it can be used."""
    share = _number(used)
    return None if share is None or not 0 <= share <= 1.5 else max(0.0, 1 - share)


def parse_agy(text: str) -> list[Limit]:
    """The limits in the output of `agy usage --json`; empty if it isn't understood."""
    try:
        data = _dict(_dict(_dict(json.loads(text)).get("command")).get("data"))
    except ValueError:
        return []
    limits = []
    for group in map(_dict, _list(data.get("groups"))):
        name = str(group.get("name") or "")[:60]
        for bucket in map(_dict, _list(group.get("buckets"))):
            limits.append(_limit(
                _AGY_WINDOWS.get(str(bucket.get("window"))), _number(bucket.get("remaining_fraction")),
                bucket.get("reset_time"), name, "gemini" in name.lower(),
            ))
    known = [q for q in limits if q]
    if not any(q["main"] for q in known):
        for q in known:
            q["main"] = True
    return known


def parse_claude(info: Any) -> list[Limit]:
    """The limits in the `rate_limit_info` of a rate_limit_event."""
    windows = _dict(_dict(info).get("unifiedWindows"))
    limits = []
    for name, minutes in _CLAUDE_WINDOWS.items():
        window = _dict(windows.get(name))
        limits.append(_limit(minutes, _left(window.get("utilization")), window.get("resetsAt")))
    return [q for q in limits if q]


def parse_claude_usage(text: str) -> list[Limit]:
    """The limits in what `claude -p /usage` prints as stream-json; empty if it isn't understood, or if Claude
    doesn't know them: without a subscription, and also without the internet."""
    limits = []
    for line in text.splitlines():
        if '"usage_report"' not in line:
            continue
        try:
            report = _dict(_dict(json.loads(line)).get("usage_report"))
        except ValueError:
            continue
        for said in map(_dict, _list(_dict(report.get("rate_limits")).get("limits"))):
            used = _number(said.get("percent"))
            if not said.get("scope"):  # with one it is for a single model
                limits.append(_limit(
                    _CLAUDE_KINDS.get(str(said.get("kind"))), None if used is None else _left(used / 100), said.get("resets_at"),
                ))
    return [q for q in limits if q]


def _parse_codex(line: bytes) -> tuple[list[Limit], float] | None:
    """The limits in one line of a session file, and when it was written."""
    if b'"rate_limits"' not in line:
        return None
    try:
        event = _dict(json.loads(line))
    except ValueError:
        return None
    payload = _dict(event.get("payload"))
    said, seen = _dict(payload.get("rate_limits")), _when(event.get("timestamp"))
    # Other ids are limits of one model only.
    if payload.get("type") != "token_count" or said.get("limit_id") not in (None, "codex") or seen is None:
        return None
    limits = []
    for name in ("primary", "secondary"):
        window = _dict(said.get(name))
        used = _number(window.get("used_percent"))
        limits.append(_limit(window.get("window_minutes"), None if used is None else _left(used / 100), window.get("resets_at")))
    known = [q for q in limits if q]
    return (known, seen) if known else None


def parse_codex_usage(text: str) -> list[Limit]:
    """The limits in the answer of `codex app-server` to account/rateLimits/read; empty if it isn't understood."""
    try:
        said = _dict(_dict(_dict(json.loads(text)).get("result")).get("rateLimits"))
    except ValueError:
        return []
    if said.get("limitId") not in (None, "codex"):
        return []
    limits = []
    for window in (_dict(said.get("primary")), _dict(said.get("secondary"))):
        used = _number(window.get("usedPercent"))
        limits.append(_limit(window.get("windowDurationMins"), None if used is None else _left(used / 100), window.get("resetsAt")))
    return [q for q in limits if q]


def read_codex() -> tuple[list[Limit], float] | None:
    """What Codex was told last, in Parlens or anywhere else on this computer."""
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    files = []
    try:
        for path in (home / "sessions").rglob("*.jsonl"):
            files.append((path.stat().st_mtime, path))
    except OSError:
        pass  # one that was just deleted, or a folder that can't be read: go on with the others found
    # By time, not by name: a conversation that goes on writes into its old file.
    files.sort(reverse=True)
    found = []
    for _, path in files[:CODEX_FILES]:
        try:
            with path.open("rb") as f:
                f.seek(max(0, f.seek(0, os.SEEK_END) - CODEX_TAIL_BYTES))
                lines = f.read(CODEX_TAIL_BYTES).splitlines()
        except OSError:
            continue
        found.append(next((got for line in reversed(lines) if (got := _parse_codex(line))), None))
    return max((got for got in found if got), key=lambda got: got[1], default=None)


def recall(log_dir: Path, agent: str) -> tuple[list[Limit], float] | None:
    """What remember() kept."""
    try:
        data = _dict(json.loads(_read_with_retry(log_dir / f"quota-{agent}.json")))
    except (OSError, ValueError):
        return None
    seen, limits = _when(data.get("observed_at")), []
    for kept in map(_dict, _list(data.get("limits"))):
        left = _number(kept.get("left"))
        limits.append(_limit(kept.get("minutes"), None if left is None else left / 100, kept.get("resets_at")))
    known = [q for q in limits if q]
    return (known, seen) if known and seen is not None else None


def remember(log_dir: Path, agent: str, limits: list[Limit], observed_at: float) -> None:
    """Keep what an agent said during a run, for the process with the viewer. Best effort."""
    tmp = log_dir / f".quota-{agent}-{uuid.uuid4().hex[:8]}.tmp"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(log_dir / "quota.lock") as locked:
            kept = recall(log_dir, agent)
            # (One from the future was kept while the clock was wrong.)
            if not locked or (kept and observed_at < kept[1] <= time.time()):
                return
            tmp.write_text(json.dumps({"observed_at": observed_at, "limits": limits}), encoding="utf-8")
            _replace_with_retry(tmp, log_dir / f"quota-{agent}.json")
    except OSError as e:
        log.warning("the quota of %s could not be kept: %s", agent, type(e).__name__)
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


class _Asked:
    """An agent that says it when it is asked. That takes a few seconds, so a thread does it."""

    def __init__(self, agent: str, ask: Callable[[], str | None], parse: Callable[[str], list[Limit]]) -> None:
        """`ask` gives None if this agent can't say it."""
        self._agent, self._ask, self._parse = agent, ask, parse
        self._lock = threading.Lock()
        self._said: tuple[list[Limit], float] | None = None
        self._asked_at: float | None = None
        self._asking = False
        self._failed = 0  # times in a row

    def _is_due(self, now: float, fresh: bool) -> bool:
        wait_s = RETRY_S if self._failed == 1 else FRESH_S if fresh else ASK_EVERY_S
        if self._asked_at is None or not 0 <= now - self._asked_at < wait_s:
            return True
        limits = self._said[0] if self._said else []
        return any(q["resets_at"] and self._asked_at < q["resets_at"] <= now for q in limits)

    def _run(self, now: float) -> None:
        said, failed, began = self._said, self._failed + 1, time.monotonic()
        try:
            text = self._ask()
            if text is None:
                said, failed = None, 0
            elif limits := self._parse(text):
                # From when it answered: a run may have ended meanwhile, with an older number.
                said, failed = (limits, now + round(time.monotonic() - began)), 0
            # Otherwise what it said before stays, with its time.
        except Exception as e:  # its text could hold what the agent printed
            log.warning("%s did not say how much quota is left: %s", self._agent, type(e).__name__)
        finally:
            with self._lock:
                self._said, self._failed, self._asking = said, failed, False

    def get(self, now: float, fresh: bool) -> tuple[tuple[list[Limit], float] | None, bool]:
        """(what it said last, whether it is being asked right now)"""
        with self._lock:
            ask = not self._asking and self._is_due(now, fresh)
            if ask:
                self._asking, self._asked_at = True, now
        if ask:
            threading.Thread(target=self._run, args=(now,), name=f"parlens-quota-{self._agent}", daemon=True).start()
        with self._lock:
            return self._said, self._asking


class QuotaBoard:
    """The quotas of the installed agents, for the viewer."""

    def __init__(self, runner: Any) -> None:
        self._runner = runner
        self._agy = _Asked("agy", runner.agy_usage, parse_agy)
        self._claude = _Asked("claude", runner.claude_usage, parse_claude_usage)
        self._codex = _Asked("codex", runner.codex_usage, parse_codex_usage)

    def snapshot(self, now: float | None = None, fresh: bool = False) -> dict[str, Any]:
        """What is known now. Doesn't wait for an answer: `refreshing` says that an agent is being asked.
        `fresh`: somebody wants to see it right now."""
        now = time.time() if now is None else now
        # Not available_agents(): an agent turned off for MCP clients still works in rooms.
        installed = self._runner.backends
        (agy, a), (claude, b), (codex, c) = (
            asked.get(now, fresh) if there else (None, False)
            for asked, there in ((self._agy, self._runner.agy_installed()), (self._claude, "claude" in installed), (self._codex, "codex" in installed))
        )
        refreshing = a or b or c
        said = {
            "agy": agy if self._runner.agy_installed() else None,
            "codex": _newest(now, codex, read_codex()) if "codex" in installed else None,
            "claude": _newest(now, claude, recall(self._runner.config.log_dir, "claude")) if "claude" in installed else None,
        }
        agents = []
        for agent, known in said.items():
            if known:
                limits, seen = known
                agents.append({"agent": agent, "observed_at": seen, "limits": [_as_of(q, seen, now) for q in limits]})
        return {"refreshing": refreshing, "agents": agents}


def _newest(now: float, *said: tuple[list[Limit], float] | None) -> tuple[list[Limit], float] | None:
    """One from the future was written while the clock was wrong: only if there is no other."""
    return max((got for got in said if got), key=lambda got: (got[1] <= now + 60, got[1]), default=None)


def _as_of(limit: Limit, seen: float, now: float) -> Limit:
    """A limit whose window has ended says nothing about the new one: `left` is None then."""
    ends = limit["resets_at"] or seen + limit["minutes"] * 60  # without a time: at the latest then
    return {**limit, "left": None} if ends <= now else limit
