"""Zero-dependency live conversation recorder and web viewer for parlens."""

from __future__ import annotations

import datetime as dt
import hmac
import html
import json
import logging
import os
import secrets
import socket
import socketserver
import sys
import threading
import time
import urllib.parse
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from . import __version__
from .backends import agent_name
from .caller import caller_name
from .config import IS_WINDOWS, ConfigError, add_allowed_root
from .filelock import file_lock
from .live import LiveBoard, _ends_with_newline, tail_lines
from .permissions import DECISIONS, answer_request, find_request, open_requests, still_the_same

log = logging.getLogger("parlens.viewer")

_BENIGN_NET_ERRORS = (
    ConnectionAbortedError,
    ConnectionResetError,
    BrokenPipeError,
    TimeoutError,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_WILDCARD_HOSTS = frozenset({"", "0.0.0.0", "::"})


def _hostname_of(value: str) -> str | None:
    """Extract a lowercase hostname from a Host header or Origin URL (None if malformed)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        target = value if "//" in value else f"//{value}"
        return urllib.parse.urlsplit(target).hostname
    except ValueError:
        return None


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _now_hms() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _is_error_event(ev: dict[str, Any]) -> bool:
    kind = ev.get("event")
    if kind in ("error", "cancelled"):
        return True
    return kind == "response" and bool(ev.get("status")) and ev.get("status") != "SUCCESS"


def _member_list(value: Any) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(a, str) for a in value):
        raise ValueError("`members` must be a list of agent names.")
    return value


def _is_room_item(item: dict[str, Any]) -> bool:
    """True for log events, live runs and jobs that belong to a room turn (tool "room_*").

    Room turns go through the same runner and chat.jsonl as MCP calls, but their prompt is
    the room transcript, not a message from an MCP client. They are shown only in the Room tab;
    the stream panel (conversation list, SSE, live runs, job count) leaves them out.
    Stats still count them, so total usage stays complete.
    """
    return str(item.get("tool") or "").startswith("room_")


class _ConvIndex:
    """Incremental in-memory index over chat.jsonl.

    Each refresh reads only the bytes appended since the previous one, so conversation
    lists, per-conversation loading and stats never re-read the whole history. For every
    conversation it keeps a lightweight summary plus the byte span of each of its lines,
    so one conversation's events can be loaded with a few seeks.

    Grouping: an event belongs to its conversation_id; events of a brand-new conversation
    (request before agy assigned an id) are grouped as ``turn:<turn_id>`` and merged into
    the real conversation once an event carrying both ids arrives.
    """

    def __init__(self) -> None:
        self.generation = 0
        self.reset()

    def reset(self) -> None:
        self.generation += 1
        self.offset = 0
        self.seq = 0
        self.line_ends: list[int] = []  # line_ends[i] = byte offset right after line i+1
        self.groups: dict[str, dict[str, Any]] = {}
        self.alias: dict[str, str] = {}  # "turn:<id>" -> conversation_id
        self.folders: set[str] = set()
        self.requests = self.responses = self.errors = self.cancelled = 0
        self.total_tokens = self.cache_tokens = 0
        self.elapsed_sum = 0.0
        self.elapsed_n = 0
        self.sessions: set[str] = set()
        self.by_model: dict[str, dict[str, Any]] = {}

    # --- keys -----------------------------------------------------------------

    def key_for(self, ev: dict[str, Any], seq: int) -> str:
        conv = ev.get("conversation_id")
        if conv:
            return str(conv)
        turn = ev.get("turn_id")
        if turn:
            tk = f"turn:{turn}"
            return self.alias.get(tk, tk)
        return f"seq:{seq}"

    # --- ingestion ------------------------------------------------------------

    @staticmethod
    def _new_group(key: str) -> dict[str, Any]:
        return {
            "key": key, "conversation_id": None, "folder": "", "first_ts": "", "last_ts": "",
            "first_seq": 0, "last_seq": 0, "count": 0, "preview": "", "errors": 0,
            "fallbacks": 0, "tokens": 0, "cache_tokens": 0, "room": False, "agent": "agy", "spans": [],
        }

    def _merge(self, src_key: str, dst_key: str) -> None:
        src = self.groups.pop(src_key, None)
        if src is None:
            return
        dst = self.groups.get(dst_key)
        if dst is None:
            src["key"] = dst_key
            self.groups[dst_key] = src
            return
        earlier, later = (src, dst) if src["first_seq"] <= dst["first_seq"] else (dst, src)
        dst["first_seq"], dst["first_ts"] = earlier["first_seq"], earlier["first_ts"]
        dst["preview"] = earlier["preview"] or later["preview"]
        dst["folder"] = earlier["folder"] or later["folder"]
        if src["last_seq"] > dst["last_seq"]:
            dst["last_seq"], dst["last_ts"] = src["last_seq"], src["last_ts"]
        for k in ("count", "errors", "fallbacks", "tokens", "cache_tokens"):
            dst[k] += src[k]
        dst["room"] = bool(src.get("room") or dst.get("room"))
        dst["spans"] = sorted(src["spans"] + dst["spans"])

    def ingest(self, ev: dict[str, Any], seq: int, start: int, length: int) -> None:
        conv = ev.get("conversation_id")
        turn = ev.get("turn_id")
        if conv and turn:
            tk = f"turn:{turn}"
            if self.alias.get(tk) != conv:
                self.alias[tk] = str(conv)
                if tk in self.groups:
                    self._merge(tk, str(conv))
        key = self.key_for(ev, seq)
        g = self.groups.get(key)
        if g is None:
            g = self.groups[key] = self._new_group(key)
            g["first_seq"] = seq
            g["first_ts"] = str(ev.get("ts") or "")
            g["agent"] = str(ev.get("agent") or "agy")  # a conversation belongs to one agent
        kind = ev.get("event")
        folder = str(ev.get("folder") or "")
        if conv:
            g["conversation_id"] = str(conv)
            self.sessions.add(str(conv))
        if folder and not g["folder"]:
            g["folder"] = folder
        if folder:
            self.folders.add(folder)
        if _is_room_item(ev):
            g["room"] = True
        g["count"] += 1
        g["last_seq"] = seq
        g["last_ts"] = str(ev.get("ts") or g["last_ts"])
        g["spans"].append((seq, start, length))
        if kind == "request" and not g["preview"]:
            g["preview"] = " ".join(str(ev.get("text") or "").split())[:120]
        if _is_error_event(ev):
            g["errors"] += 1
        if kind == "fallback":
            g["fallbacks"] += 1

        tok, ctok, el = ev.get("tokens"), ev.get("cache_tokens"), ev.get("elapsed_s")
        if kind == "request":
            self.requests += 1
        elif kind == "response":
            if _is_error_event(ev):
                self.errors += 1
            else:
                self.responses += 1
            model = str(ev.get("model") or "default")
            entry = self.by_model.setdefault(model, {"count": 0, "tokens": 0, "el_sum": 0.0, "el_n": 0})
            entry["count"] += 1
            if isinstance(tok, (int, float)):
                self.total_tokens += int(tok)
                g["tokens"] += int(tok)
                entry["tokens"] += int(tok)
            if isinstance(ctok, (int, float)):
                self.cache_tokens += int(ctok)
                g["cache_tokens"] += int(ctok)
            if isinstance(el, (int, float)):
                self.elapsed_sum += float(el)
                self.elapsed_n += 1
                entry["el_sum"] += float(el)
                entry["el_n"] += 1
        elif kind == "cancelled":
            self.cancelled += 1
        elif kind == "error":
            self.errors += 1

    # --- queries --------------------------------------------------------------

    @staticmethod
    def summary(g: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in g.items() if k != "spans"}

    def stats(self) -> dict[str, Any]:
        denom = self.total_tokens + self.cache_tokens
        return {
            "requests": self.requests,
            "responses": self.responses,
            "errors": self.errors,
            "cancelled": self.cancelled,
            "total_tokens": self.total_tokens,
            "cache_tokens": self.cache_tokens,
            "cache_hit_pct": round((self.cache_tokens / denom) * 100, 1) if denom > 0 else 0.0,
            "avg_elapsed_s": round(self.elapsed_sum / self.elapsed_n, 1) if self.elapsed_n else 0.0,
            "sessions": len(self.sessions),
            "by_model": {
                m: {
                    "count": e["count"],
                    "tokens": e["tokens"],
                    "avg_s": round(e["el_sum"] / e["el_n"], 1) if e["el_n"] else 0.0,
                }
                for m, e in self.by_model.items()
            },
        }


def _folder_basename(path: str) -> str:
    parts = [p for p in str(path or "").replace("\\", "/").split("/") if p]
    return parts[-1] if parts else ""


_SEARCH_FIELDS = ("text", "folder", "model", "tool", "conversation_id")
_SEARCH_CACHE_MAX = 32


def _group_meta_matches(g: dict[str, Any], q: str) -> bool:
    return q in f"{g['preview']} {g['folder']} {g['conversation_id'] or ''}".lower()


def _event_matches_query(ev: dict[str, Any], q: str) -> bool:
    for field in _SEARCH_FIELDS:
        val = ev.get(field)
        if val and q in str(val).lower():
            return True
    return False


def _raw_line_matches(raw: bytes, q: str, q_ascii_bytes: bytes | None, q_safe: bool) -> bool:
    r"""Case-insensitive substring match against one JSONL line.

    Skips JSON parsing on lines that cannot match when `q` has no JSON-escaped characters
    and the line has no \u escapes; candidate lines are always parsed so escapes (\", \\, \n)
    and JSON keys never cause missed or false matches.
    """
    if q_safe and b"\\u" not in raw:
        if q_ascii_bytes is not None and raw.isascii():
            if q_ascii_bytes not in raw.lower():
                return False
            text = raw.decode("ascii")
        else:
            text = raw.decode("utf-8", errors="replace")
            if q not in text.lower():
                return False
    else:
        text = raw.decode("utf-8", errors="replace")
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        return False
    return isinstance(obj, dict) and _event_matches_query(obj, q)


class ViewerStore:
    """Thread-safe JSONL event store with instant in-process SSE notifications.

    With `write_md` every event also goes to chat.md, for reading in a text editor.
    """

    def __init__(self, log_dir: Path, write_md: bool = False) -> None:
        self.log_dir = log_dir
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.chat_jsonl = self.log_dir / "chat.jsonl"
        self.chat_md = self.log_dir / "chat.md"
        self.write_md = write_md
        self._write_lock = threading.Lock()
        self._cond = threading.Condition()
        self._version = 0
        self._index = _ConvIndex()
        self._index_lock = threading.Lock()
        self._search_cache: OrderedDict[tuple[str, str | None, str | None], tuple[int, int, frozenset[str]]] = OrderedDict()

    # --- Incremental conversation index ------------------------------------

    def _refresh_index_locked(self) -> None:
        idx = self._index
        try:
            size = self.chat_jsonl.stat().st_size
        except OSError:
            if idx.seq:
                idx.reset()
                self._search_cache.clear()
            return
        if size < idx.offset:  # truncated / rotated: rebuild
            idx.reset()
            self._search_cache.clear()
        if size == idx.offset:
            return
        with self.chat_jsonl.open("rb") as f:
            f.seek(idx.offset)
            data = f.read(size - idx.offset)
        pos = 0
        while True:
            nl = data.find(b"\n", pos)
            if nl == -1:
                break  # incomplete trailing line: picked up next time
            start = idx.offset + pos
            raw = data[pos:nl]
            idx.seq += 1
            idx.line_ends.append(idx.offset + nl + 1)
            text = raw.decode("utf-8", errors="replace").strip()
            if text:
                try:
                    obj = json.loads(text)
                except json.JSONDecodeError:
                    obj = None
                if isinstance(obj, dict):
                    idx.ingest(obj, idx.seq, start, len(raw))
            pos = nl + 1
        idx.offset += pos

    def refresh_index(self) -> None:
        with self._index_lock:
            self._refresh_index_locked()

    def conv_key_of(self, ev: dict[str, Any]) -> str:
        """Final conversation key for an event (resolves new-conversation merges)."""
        with self._index_lock:
            return self._index.key_for(ev, int(ev.get("_seq") or 0))

    def last_seq(self) -> int:
        with self._index_lock:
            self._refresh_index_locked()
            return self._index.seq

    def offset_after_seq(self, seq: int) -> int | None:
        """Byte offset right after line `seq` (0 -> 0); None if seq is unknown (file rotated)."""
        with self._index_lock:
            self._refresh_index_locked()
            if seq <= 0:
                return 0
            if seq > len(self._index.line_ends):
                return None
            return self._index.line_ends[seq - 1]

    def _plan_search_locked(
        self,
        groups: list[dict[str, Any]],
        q: str,
        folder_scope: str | None,
        kind_scope: str | None,
        gen: int,
        alias: dict[str, str],
    ) -> tuple[set[str], list[tuple[int, int, str]], bool]:
        """Use cached search results (exact or shorter substring) to decide which spans to read."""
        exact: tuple[int, frozenset[str]] | None = None
        exact_key_hit = False
        for (q_prev, f_prev, k_prev), (c_gen, c_seq, c_keys) in self._search_cache.items():
            if c_gen != gen or q_prev != q:
                continue
            if f_prev not in (None, folder_scope) or k_prev not in (None, kind_scope):
                continue
            same_scope = f_prev == folder_scope and k_prev == kind_scope
            if exact is None or c_seq > exact[0] or (c_seq == exact[0] and same_scope):
                exact = (c_seq, c_keys)
                exact_key_hit = same_scope

        matched: set[str] = set()
        spans_to_scan: list[tuple[int, int, str]] = []

        if exact is not None:
            prev_seq, prev_matched = exact
            resolved = {alias.get(k, k) for k in prev_matched}
            for g in groups:
                key = g["key"]
                if key in resolved:
                    matched.add(key)
                elif g["last_seq"] > prev_seq:
                    if _group_meta_matches(g, q):
                        matched.add(key)
                    else:
                        spans_to_scan.extend((start, length, key) for _, start, length in g["spans"])
            return matched, spans_to_scan, exact_key_hit and prev_seq == self._index.seq

        # Narrow from the tightest cached substring query (q_prev in q) of a covering scope.
        narrow: tuple[int, frozenset[str]] | None = None
        for (q_prev, f_prev, k_prev), (c_gen, c_seq, c_keys) in self._search_cache.items():
            if c_gen != gen or q_prev not in q:
                continue
            if f_prev not in (None, folder_scope) or k_prev not in (None, kind_scope):
                continue
            if narrow is None or len(c_keys) < len(narrow[1]):
                narrow = (c_seq, c_keys)

        resolved_narrow = {alias.get(k, k) for k in narrow[1]} if narrow is not None else None
        narrow_seq = narrow[0] if narrow is not None else -1

        for g in groups:
            key = g["key"]
            if resolved_narrow is not None and key not in resolved_narrow and g["last_seq"] <= narrow_seq:
                continue
            if _group_meta_matches(g, q):
                matched.add(key)
            else:
                spans_to_scan.extend((start, length, key) for _, start, length in g["spans"])
        return matched, spans_to_scan, False

    def _store_search_cache_locked(
        self, cache_key: tuple[str, str | None, str | None], gen: int, seq: int, matched: set[str]
    ) -> None:
        if self._index.generation != gen:
            return
        self._search_cache[cache_key] = (gen, seq, frozenset(matched))
        self._search_cache.move_to_end(cache_key)
        while len(self._search_cache) > _SEARCH_CACHE_MAX:
            self._search_cache.popitem(last=False)

    def _scan_spans(
        self,
        spans: list[tuple[int, int, str]],
        q: str,
        already_matched: set[str],
    ) -> tuple[set[str], bool]:
        """Read candidate line spans in file order, skipping a conversation once it matches."""
        q_safe = all(ord(c) >= 0x20 and c not in '"\\/σς' for c in q)
        q_ascii_bytes = q.encode("ascii") if (q_safe and q.isascii()) else None
        found: set[str] = set()
        spans.sort(key=lambda item: item[0])
        try:
            with self.chat_jsonl.open("rb", buffering=65536) as f:
                for start, length, gkey in spans:
                    if gkey in already_matched or gkey in found:
                        continue
                    f.seek(start)
                    raw = f.read(length)
                    if len(raw) < length:
                        return found, True
                    if _raw_line_matches(raw, q, q_ascii_bytes, q_safe):
                        found.add(gkey)
        except OSError:
            return found, True
        return found, False

    def conversation_page(
        self,
        limit: int = 10,
        offset: int = 0,
        folder: str | None = None,
        kind: str | None = None,
        query: str | None = None,
    ) -> dict[str, Any]:
        """Lightweight conversation summaries, newest first; searches message text on demand."""
        q = (query or "").strip().lower()
        folder_scope = folder if folder and folder != "ALL" else None
        kind_scope = kind if kind in ("ERRORS", "FALLBACKS") else None

        with self._index_lock:
            self._refresh_index_locked()
            idx = self._index
            all_non_room = [g for g in idx.groups.values() if not g.get("room")]
            folders = sorted({_folder_basename(g["folder"]) for g in all_non_room if _folder_basename(g["folder"])})
            last = idx.seq
            gen = idx.generation

            groups = all_non_room
            if folder_scope:
                groups = [g for g in groups if _folder_basename(g["folder"]) == folder_scope]
            if kind_scope == "ERRORS":
                groups = [g for g in groups if g["errors"]]
            elif kind_scope == "FALLBACKS":
                groups = [g for g in groups if g["fallbacks"]]

            if not q:
                groups.sort(key=lambda g: g["last_seq"], reverse=True)
                lim = max(1, min(int(limit), 500))
                off = max(0, int(offset))
                return {
                    "total": len(groups),
                    "items": [_ConvIndex.summary(g) for g in groups[off : off + lim]],
                    "folders": folders,
                    "last_seq": last,
                }

            # Snapshot summaries + only the spans that need a disk scan, then release _index_lock.
            summaries = {g["key"]: _ConvIndex.summary(g) for g in groups}
            matched, spans_to_scan, cache_fresh = self._plan_search_locked(
                groups, q, folder_scope, kind_scope, gen, idx.alias
            )
            cache_key = (q, folder_scope, kind_scope)
            if not spans_to_scan:
                if cache_fresh:
                    self._search_cache.move_to_end(cache_key)
                else:
                    self._store_search_cache_locked(cache_key, gen, last, matched)

        # Scan message lines outside _index_lock so writers and other requests are never blocked.
        if spans_to_scan:
            scanned, truncated = self._scan_spans(spans_to_scan, q, matched)
            matched |= scanned
            if not truncated:
                with self._index_lock:
                    self._store_search_cache_locked(cache_key, gen, last, matched)

        hit_items = [summaries[k] for k in matched if k in summaries]
        hit_items.sort(key=lambda g: g["last_seq"], reverse=True)
        lim = max(1, min(int(limit), 500))
        off = max(0, int(offset))
        return {
            "total": len(hit_items),
            "items": hit_items[off : off + lim],
            "folders": folders,
            "last_seq": last,
        }

    def conversation_events(self, key: str) -> list[dict[str, Any]]:
        """Load only the events of one conversation, via the byte spans in the index."""
        with self._index_lock:
            self._refresh_index_locked()
            g = self._index.groups.get(key)
            if g is None:
                # The key may be a merged-away "turn:<id>" placeholder.
                resolved = self._index.alias.get(key)
                g = self._index.groups.get(resolved) if resolved else None
            spans = list(g["spans"]) if g else []
            final_key = g["key"] if g else key
        events: list[dict[str, Any]] = []
        if not spans:
            return events
        try:
            with self.chat_jsonl.open("rb") as f:
                lines = [(seq, f.seek(start), f.read(length)) for seq, start, length in spans]
        except OSError:  # deleted since the index was read
            return events
        for seq, _, data in lines:
            try:
                obj = json.loads(data.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                obj["_seq"] = seq
                obj["_conv"] = final_key
                events.append(obj)
        return events

    def append_event(self, event: dict[str, Any]) -> dict[str, Any]:
        record = dict(event)
        record.setdefault("ts", _now_iso())
        line = json.dumps(record, ensure_ascii=False) + "\n"
        md_block = ""
        if self.write_md:
            md_block = self._format_markdown(record).replace("\r\n", "\n").replace("\n", os.linesep)

        # Other bridge processes append to the same files, and appending is not atomic on
        # Windows. If one of them hangs with the lock, the event is written without it: a
        # small risk of a mixed-up line is better than losing the event or stopping agy.
        with self._write_lock, file_lock(self.log_dir / "chat.lock"):
            if not _ends_with_newline(self.chat_jsonl):
                line = "\n" + line  # a process died while writing: don't join its line
            with self.chat_jsonl.open("ab") as f:
                f.write(line.encode("utf-8", "replace"))
            if md_block:
                with self.chat_md.open("ab") as f:
                    f.write(md_block.encode("utf-8", "replace"))

        with self._cond:
            self._version += 1
            self._cond.notify_all()
        return record

    def wake(self) -> None:
        with self._cond:
            self._cond.notify_all()

    def wait_for_update(self, last_version: int, timeout: float = 0.5) -> int:
        with self._cond:
            if self._version == last_version:
                self._cond.wait(timeout=timeout)
            return self._version

    @staticmethod
    def _format_markdown(rec: dict[str, Any]) -> str:
        kind = rec.get("event", "message")
        who, agent = caller_name(rec), agent_name(rec)
        ts = _now_hms()
        folder = Path(str(rec.get("folder", ""))).name or str(rec.get("folder", ""))
        model = rec.get("model") or "default"
        mode = rec.get("mode") or "-"
        tool = rec.get("tool") or "ask_agy"
        conv = rec.get("conversation_id") or "new"
        text = str(rec.get("text") or "").strip() or "(empty)"

        if kind == "request":
            return (
                f"\n---\n"
                f"### [{ts}] {who} -> {agent}  "
                f"`tool={tool}` | `mode={mode}` | `model={model}` | `folder={folder}` | `conv={conv}`\n\n"
                f"{text}\n"
            )
        if kind == "response":
            status = rec.get("status") or "?"
            elapsed = rec.get("elapsed_s")
            elapsed_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "?"
            tokens = rec.get("tokens", "?")
            return (
                f"\n### [{ts}] {agent} -> {who}  "
                f"`status={status}` | `{elapsed_str}` | `tokens={tokens}` | `conv={conv}`\n\n"
                f"{text}\n"
            )
        if kind == "fallback":
            return f"\n> **[{ts}] Fallback:** {text}\n"
        status = rec.get("status") or kind.upper()
        elapsed = rec.get("elapsed_s")
        elapsed_str = f"{elapsed:.1f}s" if isinstance(elapsed, (int, float)) else "?"
        return f"\n### [{ts}] {status} ({elapsed_str} | conv={conv})\n\n```\n{text}\n```\n"

    def read_all_events(self) -> list[dict[str, Any]]:
        if not self.chat_jsonl.is_file():
            return []
        events: list[dict[str, Any]] = []
        with self.chat_jsonl.open("r", encoding="utf-8", errors="replace") as f:
            for idx, raw in enumerate(f, start=1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    obj = json.loads(raw)
                    if isinstance(obj, dict):
                        obj["_seq"] = idx
                        events.append(obj)
                except json.JSONDecodeError:
                    continue
        return events

    def read_events_from_offset(self, offset: int, seq_start: int) -> tuple[list[dict[str, Any]], int, int]:
        """Incrementally read only newly appended JSONL lines starting at byte offset."""
        if not self.chat_jsonl.is_file():
            return [], 0, 0
        try:
            size = self.chat_jsonl.stat().st_size
        except OSError:
            return [], offset, seq_start

        if size < offset:
            # File was truncated or rotated; start from beginning
            offset = 0
            seq_start = 0
        if size == offset:
            return [], offset, seq_start

        events: list[dict[str, Any]] = []
        seq = seq_start
        with self.chat_jsonl.open("rb") as f:
            f.seek(offset)
            data = f.read()
            new_offset = offset + len(data)

        # Only consume complete lines ending with \n
        last_nl = data.rfind(b"\n")
        if last_nl == -1:
            return [], offset, seq_start
        complete = data[: last_nl + 1]
        new_offset = offset + len(complete)

        for raw_bytes in complete.splitlines():
            seq += 1
            raw = raw_bytes.decode("utf-8", errors="replace").strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    obj["_seq"] = seq
                    events.append(obj)
            except json.JSONDecodeError:
                continue
        return events, new_offset, seq

    def list_conversations(self, folder_filter: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        """Recent conversations that have a conversation_id (for the agy_conversations tool)."""
        ff = (folder_filter or "").lower()
        with self._index_lock:
            self._refresh_index_locked()
            # Not those of a room: whoever goes on in one would mix into the room.
            groups = [g for g in self._index.groups.values() if g["conversation_id"] and not g["room"]]
        if ff:
            groups = [g for g in groups if ff in g["folder"].lower()]
        groups.sort(key=lambda g: g["last_seq"], reverse=True)
        return [
            {
                "conversation_id": g["conversation_id"],
                "agent": g["agent"],
                "folder": g["folder"],
                "count": g["count"],
                "last_ts": g["last_ts"],
                "preview": g["preview"][:90],
            }
            for g in groups[: max(1, int(limit))]
        ]

    def compute_stats(self) -> dict[str, Any]:
        """Aggregated stats, maintained incrementally (no full-file re-read)."""
        with self._index_lock:
            self._refresh_index_locked()
            return self._index.stats()

    def list_npm_logs(self) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        if not self.log_dir.is_dir():
            return items
        try:
            paths = list(self.log_dir.glob("*.log"))
        except OSError:
            return items
        for p in paths:
            if p.name.lower() == "service.log":  # Parlens' own log, not an npm task
                continue
            try:
                st = p.stat()
            except OSError:
                continue
            items.append({"name": p.name, "size": st.st_size, "mtime": st.st_mtime})
        items.sort(key=lambda item: item["mtime"], reverse=True)
        return items

    def read_npm_log(self, name: str, lines: int = 250) -> str:
        if "/" in name or "\\" in name or ".." in name or not name.endswith(".log"):
            return "(invalid log name)"
        if name.lower() == "service.log":
            return "(log not found)"
        target = (self.log_dir / name).resolve()
        if target.parent != self.log_dir.resolve() or not target.is_file():
            return "(log not found)"
        text = tail_lines(target, max(1, min(lines, 1000)))
        if text is None:
            return "(log not found)"
        return text or "(empty)"


# --- Upgraded HTML / CSS / JS Live Viewer -----------------------------------

# Only the page's own <script> (it carries this load's nonce) may run: text from a message
# can't become code even if it were ever rendered without escaping. No page may show the viewer
# in a frame: it could hide it under its own buttons and so collect clicks on "Always allow".
PAGE_CSP = (
    "default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; "
    "font-src 'self'; img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)

HTML_PAGE = r"""<!DOCTYPE html>
<html lang="en" data-theme="dark">
<head>
<meta charset="utf-8">
<meta name="parlens-token" content="__PARLENS_TOKEN__">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Parlens · Live Viewer</title>
<link rel="icon" type="image/svg+xml" href="/icons/parlens.svg">
<link rel="preload" href="/fonts/Geist-Variable.woff2" as="font" type="font/woff2" crossorigin>
<style>
  /* Geist fonts ship with Parlens and are served by this viewer: no request leaves the machine. */
  @font-face {
    font-family: "Geist"; src: url("/fonts/Geist-Variable.woff2") format("woff2");
    font-weight: 100 900; font-style: normal; font-display: swap;
  }
  @font-face {
    font-family: "Geist Mono"; src: url("/fonts/GeistMono-Variable.woff2") format("woff2");
    font-weight: 100 900; font-style: normal; font-display: swap;
  }
  :root, [data-theme="dark"] {
    color-scheme: dark;
    --font-sans: "Geist", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --font-mono: "Geist Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    /* shadcn/ui Neutral (OKLCH) – Dark */
    --bg: #0a0a0a;
    --sidebar: #0f0f0f;
    --card: #171717;
    --popover: #171717;
    --muted-bg: #262626;
    --hover: rgba(255, 255, 255, 0.06);
    --input-bg: rgba(255, 255, 255, 0.055);
    --input-bg-hover: rgba(255, 255, 255, 0.085);
    --select-bg: #1e1e1e;
    --select-bg-hover: #262626;
    --border: rgba(255, 255, 255, 0.10);
    --border-strong: rgba(255, 255, 255, 0.18);
    --text: #fafafa;
    --text-secondary: #d4d4d4;
    --muted: #a3a3a3;
    --primary: #e5e5e5;
    --primary-fg: #171717;
    --code-bg: #0c0c0c;
    --shadow: none;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.35);
    --shadow-lg: 0 20px 50px rgba(0, 0, 0, 0.65), 0 0 0 1px rgba(255, 255, 255, 0.08);
    --dot-claude: #f59e0b;
    --dot-codex: #34d399;
    --dot-cursor: #a78bfa;
    --dot-other: #a3a3a3;
    --dot-agy: #38bdf8;
    --dot-ok: #22c55e;
    --dot-err: #f87171;
    --dot-warn: #eab308;
    --ok-text: #22c55e;
    --err-text: #f87171;
    --warn-text: #f59e0b;
    --focus: #a3a3a3;
    --destructive-bg: rgba(248, 113, 113, 0.12);
    --destructive-border: rgba(248, 113, 113, 0.28);
    --radius-sm: 6px;
    --radius-md: 8px;
    --radius-lg: 10px;
    --radius-xl: 14px;
    --radius-2xl: 16px;
    --radius-pill: 9999px;
  }
  [data-theme="light"] {
    color-scheme: light;
    /* shadcn/ui Neutral (OKLCH) – Light */
    --bg: #ffffff;
    --sidebar: #fafafa;
    --card: #ffffff;
    --popover: #ffffff;
    --muted-bg: #f5f5f5;
    --hover: #f5f5f5;
    --input-bg: #f5f5f5;
    --input-bg-hover: #ebebeb;
    --select-bg: #f5f5f5;
    --select-bg-hover: #ebebeb;
    --border: #e5e5e5;
    --border-strong: #d4d4d4;
    --text: #0a0a0a;
    --text-secondary: #262626;
    --muted: #666666;
    --primary: #171717;
    --primary-fg: #fafafa;
    --code-bg: #fafafa;
    --shadow: none;
    --shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.06);
    --shadow-lg: 0 16px 40px rgba(0, 0, 0, 0.10), 0 0 0 1px rgba(0, 0, 0, 0.05);
    --dot-claude: #d97706;
    --dot-codex: #059669;
    --dot-cursor: #7c3aed;
    --dot-other: #737373;
    --dot-agy: #0284c7;
    --dot-ok: #16a34a;
    --dot-err: #dc2626;
    --dot-warn: #ca8a04;
    --ok-text: #15803d;
    --err-text: #b91c1c;
    --warn-text: #a14a07;
    --focus: #525252;
    --destructive-bg: rgba(220, 38, 38, 0.08);
    --destructive-border: rgba(220, 38, 38, 0.25);
  }

  * { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: var(--border); border-radius: var(--radius-pill); }
  ::-webkit-scrollbar-thumb:hover { background: var(--border-strong); }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--bg); color: var(--text);
    font-family: var(--font-sans);
    font-size: 14px; line-height: 1.5;
    font-synthesis-weight: none;
    text-rendering: optimizeLegibility;
    -webkit-text-size-adjust: 100%;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }
  button, input, select, textarea { font-family: inherit; }
  :focus-visible { outline: 2px solid var(--focus); outline-offset: 1px; }
  .conv-item:focus-visible, .content:focus-visible { outline-offset: -2px; }  /* these boxes cut off what is outside */
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { transition-duration: 0.01ms !important; }
  }

  .shell { display: flex; height: 100vh; height: 100dvh; overflow: hidden; }

  /* Sidebar */
  .sidebar {
    width: var(--sidebar-w, 268px); min-width: 200px; max-width: 440px; flex-shrink: 0;
    background: var(--sidebar); border-right: 1px solid var(--border);
    display: flex; flex-direction: column;
    transition: width 0.16s ease, min-width 0.16s ease, opacity 0.16s ease;
    overflow: hidden;
  }
  .sidebar.resizing { transition: none; user-select: none; }
  .sidebar.collapsed { width: 0 !important; min-width: 0 !important; border-right: none; opacity: 0; pointer-events: none; visibility: hidden; }
  .resizer {
    width: 5px; flex-shrink: 0; cursor: col-resize; background: transparent;
    margin-left: -2px; margin-right: -3px; z-index: 20; position: relative;
    transition: background 0.12s;
  }
  .resizer:hover, .resizer.active, .resizer:focus-visible { background: var(--border-strong); }
  .sidebar.collapsed + .resizer { display: none; }
  .sidebar-head {
    height: 56px; padding: 0 14px;
    display: flex; align-items: center; justify-content: space-between;
    border-bottom: 1px solid var(--border);
  }
  .brand {
    display: inline-flex; align-items: center; gap: 9px;
    font-weight: 600; font-size: 14px; letter-spacing: -0.025em;
  }
  .brand-mark {
    width: 24px; height: 24px; border-radius: var(--radius-md);
    background: var(--primary); color: var(--primary-fg);
    display: inline-flex; align-items: center; justify-content: center;
  }
  .live-chip {
    display: inline-flex; align-items: center; gap: 6px;
    font-size: 11px; font-weight: 500; color: var(--muted);
    padding: 3px 9px; border-radius: var(--radius-pill);
    border: 1px solid var(--border); background: var(--bg);
  }
  .live-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--dot-ok); }
  .live-chip:not(.offline) .live-dot { box-shadow: 0 0 0 2px rgba(34, 197, 94, 0.22); }
  .live-chip.offline .live-dot { background: var(--dot-warn); }

  .sidebar-nav { padding: 10px 10px 6px; display: flex; flex-direction: column; gap: 2px; }
  .nav-btn {
    width: 100%; border: 1px solid transparent; background: transparent; color: var(--muted);
    display: flex; align-items: center; gap: 9px;
    padding: 7px 10px; border-radius: var(--radius-md); font-size: 13px; font-weight: 500;
    cursor: pointer; text-align: left; transition: background 0.12s, color 0.12s, border-color 0.12s;
  }
  .nav-btn:hover { background: var(--hover); color: var(--text); }
  .nav-btn.active { background: var(--muted-bg); color: var(--text); }
  .nav-backdrop { display: none; }
  .nav-btn svg { width: 15px; height: 15px; opacity: 0.85; flex-shrink: 0; }

  .sidebar-label {
    padding: 14px 14px 6px; font-size: 11px; font-weight: 500;
    color: var(--muted); letter-spacing: 0.05em; text-transform: uppercase;
    display: flex; align-items: center; justify-content: space-between;
  }
  .conv-list {
    flex: 1; overflow-y: auto; padding: 0 10px 12px;
    display: flex; flex-direction: column; gap: 2px;
  }
  .conv-item {
    padding: 8px 10px; border-radius: var(--radius-md); cursor: pointer;
    border: 1px solid transparent; transition: background 0.12s, border-color 0.12s;
  }
  .conv-item:hover { background: var(--hover); }
  .conv-item.selected { background: var(--muted-bg); border-color: var(--border); }
  .conv-row { display: flex; align-items: center; justify-content: space-between; gap: 6px; }
  .conv-name {
    font-weight: 500; font-size: 12.5px; color: var(--text); letter-spacing: -0.01em;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }
  .conv-time { font-size: 11px; color: var(--muted); font-variant-numeric: tabular-nums; flex-shrink: 0; }
  .conv-sub {
    font-size: 11.5px; color: var(--muted); margin-top: 2px;
    white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
  }

  .sidebar-foot {
    padding: 10px 12px; border-top: 1px solid var(--border);
    display: flex; align-items: center; justify-content: space-between; gap: 6px;
  }

  /* Main area */
  .main { flex: 1; display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--bg); }
  .topbar {
    height: 56px; padding: 0 20px; flex-shrink: 0;
    background: var(--bg);
    border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 10px;
  }
  .crumb {
    display: flex; align-items: center; gap: 8px; min-width: 0;
    font-weight: 600; font-size: 14px; letter-spacing: -0.02em;
  }
  .crumb-text { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .spacer { flex: 1; }

  /* Controls (shadcn/ui Neutral style) */
  .input-wrap { position: relative; display: flex; align-items: center; }
  .input-wrap svg { position: absolute; left: 10px; width: 14px; height: 14px; color: var(--muted); pointer-events: none; }
  .search {
    height: 32px; width: 228px; padding: 0 30px 0 32px;
    background: var(--input-bg); color: var(--text);
    border: 1px solid transparent; border-radius: var(--radius-md);
    font-size: 12.5px; transition: background 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .search::placeholder { color: var(--muted); }
  .search:hover { background: var(--input-bg-hover); }
  .search:focus { background: var(--card); border-color: var(--border-strong); }
  .kbd {
    position: absolute; right: 7px; font-size: 10px; color: var(--muted);
    background: var(--bg); border: 1px solid var(--border); border-radius: 5px; padding: 0 5px;
    font-family: var(--font-mono); pointer-events: none;
  }

  .btn {
    height: 32px; padding: 0 12px; border-radius: var(--radius-2xl);
    background: var(--bg); color: var(--text);
    border: 1px solid var(--border); font-size: 12.5px; font-weight: 500;
    cursor: pointer; display: inline-flex; align-items: center; justify-content: center; gap: 6px;
    transition: background 0.12s, border-color 0.12s, color 0.12s, transform 0.08s, opacity 0.12s;
  }
  .btn:hover { background: var(--hover); border-color: var(--border-strong); }
  .btn:active { transform: translateY(1px); }
  .btn.ghost { border-color: transparent; background: transparent; color: var(--muted); }
  .btn.ghost:hover { background: var(--hover); border-color: transparent; color: var(--text); }
  .btn.sm { height: 28px; padding: 0 10px; font-size: 12px; }
  .btn.icon { width: 32px; height: 32px; padding: 0; justify-content: center; border-radius: var(--radius-md); }
  .btn.active { background: var(--muted-bg); border-color: var(--border-strong); color: var(--text); }
  .btn.primary { background: var(--primary); color: var(--primary-fg); border-color: var(--primary); }
  .btn.primary:hover { opacity: 0.9; background: var(--primary); border-color: var(--primary); }
  .btn.destructive { color: var(--err-text); border-color: var(--destructive-border); background: transparent; }
  .btn.destructive:hover { background: var(--destructive-bg); border-color: var(--destructive-border); }
  .btn svg { width: 14px; height: 14px; flex-shrink: 0; }
  .pill-count {
    min-width: 17px; height: 17px; padding: 0 5px; border-radius: var(--radius-pill);
    background: var(--primary); color: var(--primary-fg); font-size: 10px; font-weight: 700;
    display: inline-flex; align-items: center; justify-content: center;
  }

  /* Filter Popover */
  .popover-wrap { position: relative; }
  .popover {
    position: absolute; top: calc(100% + 8px); right: 0; z-index: 50;
    width: 268px; padding: 16px; border-radius: var(--radius-2xl);
    background: var(--popover); border: 1px solid var(--border);
    box-shadow: var(--shadow-lg); display: none; flex-direction: column; gap: 14px;
  }
  .popover.open { display: flex; }
  .field { display: flex; flex-direction: column; gap: 6px; }
  .field label { font-size: 11.5px; font-weight: 500; color: var(--muted); }
  .select {
    height: 32px; padding: 0 10px; border-radius: var(--radius-md);
    background-color: var(--select-bg); color: var(--text); border: 1px solid var(--border);
    font-size: 12.5px; transition: background-color 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .select:hover { background-color: var(--select-bg-hover); }
  .select:focus { background-color: var(--popover); border-color: var(--border-strong); }
  select, select option, select optgroup { background-color: var(--popover); color: var(--text); }
  select option:checked, select option:hover { background-color: var(--muted-bg); color: var(--text); }

  /* Content scroll */
  .content { flex: 1; min-height: 0; overflow-y: auto; padding: 20px 24px 48px; }
  .content.fill { display: flex; flex-direction: column; padding: 16px 24px; }
  .container { width: 100%; display: flex; flex-direction: column; gap: 16px; }
  .content.fill .container { flex: 1; min-height: 0; }

  /* KPI Grid (shadcn Bento Cards) */
  .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
  .kpi {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius-xl);
    padding: 16px 18px;
  }
  .kpi-label {
    font-size: 11px; font-weight: 500; color: var(--muted);
    letter-spacing: 0.03em; text-transform: uppercase;
  }
  .kpi-val {
    font-size: 24px; font-weight: 600; letter-spacing: -0.03em;
    font-variant-numeric: tabular-nums; margin-top: 6px; line-height: 1.15;
  }
  .kpi-sub { font-size: 12px; color: var(--muted); margin-top: 4px; font-variant-numeric: tabular-nums; }
  .kpi-val.err { color: var(--err-text); }

  .offline-bar { padding: 8px 24px; border-bottom: 1px solid var(--border); font-size: 12.5px; color: var(--warn-text); flex-shrink: 0; }
  .offline-bar:empty { display: none; }

  /* Folder permission requests: above every tab, until answered */
  .perm-bar { display: flex; flex-direction: column; gap: 8px; max-height: 45vh; max-height: 45dvh; overflow-y: auto; flex-shrink: 0; }
  .perm-bar:not(:empty) { padding: 12px 24px; border-bottom: 1px solid var(--border); }
  .perm {
    flex-shrink: 0;
    display: flex; align-items: center; gap: 10px 16px; flex-wrap: wrap; padding: 12px 16px;
    background: var(--card); border: 1px solid var(--dot-warn); border-radius: var(--radius-xl);
  }
  .perm-text { flex: 1 1 320px; min-width: 0; font-size: 13px; }
  .perm-text .role { vertical-align: middle; margin-right: 4px; }
  .perm-text code { display: block; margin-top: 4px; overflow-wrap: anywhere; }
  .perm-note { margin-top: 4px; font-size: 12px; color: var(--muted); }
  .perm-actions { display: flex; gap: 8px; flex-wrap: wrap; }

  /* Timeline Cards */
  .stream { display: flex; flex-direction: column; gap: 14px; }
  .empty {
    margin: 48px auto; text-align: center; max-width: 420px;
    padding: 36px 28px; border: 1px dashed var(--border-strong); border-radius: var(--radius-2xl);
    background: var(--card); color: var(--muted);
  }
  .empty h3 { margin: 0 0 6px; font-size: 15px; font-weight: 600; color: var(--text); letter-spacing: -0.02em; }
  .empty p { margin: 0; font-size: 13px; }

  .card {
    background: var(--card); border: 1px solid var(--border); border-radius: var(--radius-xl);
    overflow: hidden; flex-shrink: 0;
    width: fit-content; min-width: min(460px, 100%); max-width: 72%;
  }
  .from-claude { --caller: var(--dot-claude); }
  .from-codex { --caller: var(--dot-codex); }
  .from-cursor { --caller: var(--dot-cursor); }
  .from-antigravity { --caller: var(--dot-agy); }
  .from-other { --caller: var(--dot-other); }
  .card.msg-caller {
    align-self: flex-end;
    margin-left: auto;
    max-width: 68%;
    border-bottom-right-radius: 5px;
    border-color: color-mix(in srgb, var(--caller) 30%, transparent);
  }
  .card.msg-agy {
    align-self: flex-start;
    margin-right: auto;
    max-width: 74%;
    border-bottom-left-radius: 5px;
  }
  .card.msg-bridge {
    align-self: center;
    min-width: 0; max-width: 64%;
  }
  .card.msg-user {
    align-self: flex-end;
    margin-left: auto;
    margin-right: 0;
    max-width: 70%;
    min-width: min(180px, 100%);
    border-bottom-right-radius: 5px;
    border-color: rgba(168, 85, 247, 0.32);
  }
  .room-feed .card.msg-agy,
  .room-feed .card.msg-caller {
    align-self: flex-start;
    margin-left: 0;
    margin-right: auto;
    max-width: 76%;
    min-width: min(240px, 100%);
    border-bottom-left-radius: 5px;
    border-bottom-right-radius: var(--radius-xl);
  }
  .room-feed .card.msg-agy {
    border-color: color-mix(in srgb, var(--dot-agy) 28%, transparent);
  }
  .members { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .member {
    display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 10px; color: var(--text);
    border: 1px solid var(--border); border-radius: 999px; background: var(--card); font: inherit; font-size: 12px; font-weight: 500;
  }
  .member .role-icon { width: 14px; height: 14px; }
  .member .warn { color: var(--warn-text); cursor: help; }
  .member .leave {
    border: none; background: transparent; color: var(--muted); cursor: pointer; font-size: 14px; line-height: 1;
    padding: 4px 3px; margin-right: -5px; border-radius: 999px;
  }
  .member .leave:hover, .member .leave:focus-visible { color: var(--text); background: var(--muted-bg); }
  button.member { cursor: pointer; }
  button.member.join { border-style: dashed; color: var(--muted); }
  button.member.join:hover { color: var(--text); border-color: var(--border-strong); }
  button.member.pick { color: var(--muted); }
  button.member.pick[aria-pressed="true"] { color: var(--text); border-color: var(--text); }
  button.member:disabled { opacity: .4; cursor: not-allowed; }
  .room-form .field.folder, .room-form .field.agents { grid-column: span 2; }
  .room-form .field.agents .note { color: var(--muted); font-size: 11.5px; }
  .role-dot.user { background: #a855f7; }
  .room-panel { display: none; flex-direction: column; gap: 14px; flex: 1; min-height: 0; }
  .room-panel.active { display: flex; }
  .room-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .room-bar #roomSelect { flex: 1 1 150px; min-width: 0; max-width: 240px; }
  .room-folder { flex-basis: 100%; font-size: 11.5px; color: var(--muted); overflow-wrap: anywhere; }
  .room-folder:empty { display: none; }
  .ask {
    width: min(420px, calc(100vw - 32px)); padding: 18px; border: 1px solid var(--border-strong); border-radius: var(--radius-xl);
    background: var(--card); color: var(--text); box-shadow: 0 16px 48px rgba(0, 0, 0, .35);
  }
  .ask::backdrop { background: rgba(0, 0, 0, .5); }
  .ask p { margin: 0 0 14px; font-size: 13.5px; line-height: 1.5; overflow-wrap: anywhere; }
  .ask .room-input { margin-bottom: 14px; }
  .ask-buttons { display: flex; justify-content: flex-end; gap: 8px; }
  .room-form {
    display: none; grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) auto; gap: 10px; align-items: end;
    padding: 16px; border: 1px solid var(--border); border-radius: var(--radius-xl); background: var(--card);
    flex-shrink: 0;
  }
  .room-form.open { display: grid; }
  .room-input {
    height: 32px; padding: 0 11px; border-radius: var(--radius-md);
    background: var(--input-bg); color: var(--text); border: 1px solid transparent;
    font-size: 12.5px; width: 100%;
    transition: background 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .room-input::placeholder { color: var(--muted); }
  .room-input:hover { background: var(--input-bg-hover); }
  .room-input:focus { background: var(--card); border-color: var(--border-strong); }
  .room-feed {
    flex: 1; overflow-y: auto; display: flex; flex-direction: column; gap: 14px;
    padding: 6px 2px 14px; min-height: 0;
  }
  .composer {
    border: 1px solid var(--border); border-radius: var(--radius-2xl); background: var(--card);
    padding: 12px 14px; display: flex; flex-direction: column; gap: 10px; flex-shrink: 0;
    transition: border-color 0.15s, box-shadow 0.15s;
  }
  .composer:focus-within {
    border-color: var(--border-strong);
    box-shadow: 0 0 0 3px rgba(163, 163, 163, 0.10);
  }
  .composer-top { display: flex; align-items: center; justify-content: space-between; gap: 8px; flex-wrap: wrap; }
  .seg {
    display: inline-flex; align-items: center; height: 32px; gap: 2px;
    background: var(--muted-bg); padding: 3px; border-radius: var(--radius-lg);
  }
  .seg button {
    border: none; background: transparent; color: var(--muted); font-size: 12px; font-weight: 500;
    height: 100%; padding: 0 11px; border-radius: var(--radius-sm); cursor: pointer;
    transition: background 0.12s, color 0.12s, box-shadow 0.12s;
  }
  .seg button:hover { color: var(--text); }
  .seg button.active { background: var(--bg); color: var(--text); box-shadow: var(--shadow-sm); }
  .composer-row { display: flex; gap: 10px; align-items: flex-end; }
  .room-settings {
    display: flex; align-items: center; gap: 8px 18px; flex-wrap: wrap;
    padding-bottom: 10px; border-bottom: 1px solid var(--border); font-size: 12px;
  }
  .room-settings .rs-agent { display: inline-flex; align-items: center; gap: 7px; flex-wrap: wrap; }
  .room-settings .rs-name { font-weight: 600; display: inline-flex; align-items: center; gap: 6px; letter-spacing: -0.01em; }
  .room-settings .select { height: 28px; font-size: 12px; padding: 0 8px; border-radius: var(--radius-md); }
  .room-settings .select:disabled { opacity: .5; cursor: not-allowed; }
  .room-settings .rs-hint { color: var(--muted); font-size: 11px; margin-left: auto; }
  .composer textarea {
    flex: 1; min-height: 48px; max-height: 150px; resize: vertical;
    padding: 10px 13px; border-radius: var(--radius-xl);
    background: var(--input-bg); color: var(--text); border: 1px solid transparent;
    font-family: inherit; font-size: 13.5px; line-height: 1.5;
    transition: background 0.12s, border-color 0.12s, box-shadow 0.12s;
  }
  .composer textarea::placeholder { color: var(--muted); }
  .composer textarea:hover { background: var(--input-bg-hover); }
  .composer textarea:focus { background: var(--bg); border-color: var(--border-strong); }
  .card.pending { border-style: dashed; align-self: flex-start; margin-right: auto; min-width: 300px; }
  .card-head {
    padding: 10px 16px; border-bottom: 1px solid var(--border);
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    background: transparent;
  }
  .role { display: inline-flex; align-items: center; gap: 7px; font-weight: 600; font-size: 13px; letter-spacing: -0.01em; }
  .role-dot { width: 8px; height: 8px; border-radius: 50%; flex-shrink: 0; }
  .role-dot.caller { background: var(--caller); }
  .role-dot.error { background: var(--dot-err); }
  .role-dot.fallback { background: var(--dot-warn); }
  /* Agent logos ship with Parlens (icons/), served by this viewer like the fonts. */
  .role-icon { width: 16px; height: 16px; flex-shrink: 0; background: center / contain no-repeat; }
  .role-icon.claude { background-image: url("/icons/claude.svg"); }
  .role-icon.codex { background-image: url("/icons/codex.svg"); }
  .role-icon.antigravity { background-image: url("/icons/antigravity.svg"); }
  .role-icon.cursor {  /* one-colour logo: takes the text colour, so it shows in both themes */
    background: currentColor;
    -webkit-mask: url("/icons/cursor.svg") center / contain no-repeat;
    mask: url("/icons/cursor.svg") center / contain no-repeat;
  }

  .badge {
    display: inline-flex; align-items: center; height: 22px; padding: 0 9px;
    border-radius: var(--radius-pill); font-size: 11.5px; font-weight: 500;
    background: var(--muted-bg); color: var(--muted);
    border: 1px solid var(--border);
    font-family: var(--font-mono);
  }
  .badge.clickable { cursor: pointer; transition: color 0.12s, border-color 0.12s; }
  .badge.clickable:hover { color: var(--text); border-color: var(--border-strong); }
  .badge.ok { color: var(--ok-text); }
  .badge.err { color: var(--err-text); }
  .badge.wait { color: var(--warn-text); border-color: currentColor; }

  .card-actions { margin-left: auto; display: inline-flex; align-items: center; gap: 6px; }
  .time { font-size: 11.5px; color: var(--muted); font-variant-numeric: tabular-nums; margin-left: 4px; }

  .card-body { padding: 14px 16px; color: var(--text-secondary); word-break: break-word; }
  .files { padding: 0 16px 12px; font-size: 12px; color: var(--muted); }
  .files summary { cursor: pointer; width: fit-content; }
  .files ul { margin: 6px 0 0; padding: 0; list-style: none; font-family: var(--font-mono); word-break: break-all; }
  .files .new { color: var(--ok-text); }
  .files .gone { color: var(--err-text); }
  .card-body.collapsed { max-height: 220px; overflow: hidden; position: relative; }
  .card-body.collapsed::after {
    content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 64px;
    background: linear-gradient(transparent, var(--card)); pointer-events: none;
  }
  .card-body p { margin: 0 0 9px; }
  .card-body p:last-child { margin-bottom: 0; }
  .card-body h1, .card-body h2, .card-body h3, .card-body h4 {
    margin: 12px 0 6px; color: var(--text); font-weight: 600; letter-spacing: -0.02em;
  }
  .card-body h1 { font-size: 17px; } .card-body h2 { font-size: 15px; } .card-body h3 { font-size: 14px; }
  .card-body ul, .card-body ol { margin: 4px 0 10px; padding-left: 20px; }
  .card-body blockquote { margin: 8px 0; padding: 4px 12px; border-left: 2px solid var(--border-strong); color: var(--muted); }
  .card-body code {
    background: var(--muted-bg); color: var(--text); padding: 1.5px 5.5px; border-radius: var(--radius-sm);
    font-family: var(--font-mono); font-size: 12.5px;
    border: 1px solid var(--border);
  }
  .code-wrap { margin: 10px 0; border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden; background: var(--code-bg); }
  .code-bar {
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 12px; border-bottom: 1px solid var(--border);
    font-size: 11.5px; color: var(--muted); font-family: var(--font-mono);
    background: var(--sidebar);
  }
  .code-wrap pre {
    margin: 0; padding: 12px 14px; overflow-x: auto;
    font-family: var(--font-mono); font-size: 12.5px; line-height: 1.55; tab-size: 2;
  }
  .code-wrap pre code { background: none; border: none; padding: 0; color: var(--text-secondary); }

  /* npm Logs view */
  .logs-panel { display: none; flex-direction: column; gap: 12px; flex: 1; min-height: 0; }
  .logs-panel.active { display: flex; }
  .log-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .log-pre {
    margin: 0; padding: 16px 18px; flex: 1; min-height: 160px;
    background: var(--code-bg); border: 1px solid var(--border); border-radius: var(--radius-xl);
    overflow: auto; font-family: var(--font-mono);
    font-size: 12.5px; line-height: 1.55; tab-size: 2; white-space: pre-wrap; color: var(--text-secondary);
  }

  .spinner {
    width: 12px; height: 12px; border-radius: 50%;
    border: 2px solid var(--border-strong); border-top-color: var(--text);
    animation: spin 0.75s linear infinite;
  }
  @keyframes spin { to { transform: rotate(360deg); } }

  @media (max-width: 900px) {
    /* The sidebar slides over the page; the menu button opens it. */
    .sidebar, .sidebar.collapsed {
      position: fixed; inset: 0 auto 0 0; z-index: 60; width: min(300px, 86vw) !important; max-width: none;
      opacity: 1; pointer-events: auto; border-right: 1px solid var(--border);
      transform: translateX(-100%); visibility: hidden; transition: transform 0.18s ease, visibility 0s 0.18s;
    }
    .shell.nav-open .sidebar { transform: none; visibility: visible; transition: transform 0.18s ease; box-shadow: 0 0 40px rgba(0, 0, 0, 0.45); }
    .shell.nav-open .nav-backdrop { display: block; position: fixed; inset: 0; z-index: 55; background: rgba(0, 0, 0, 0.45); }
    .resizer { display: none; }
    .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .search { width: 150px; }
    .card, .card.msg-caller, .card.msg-agy, .card.msg-bridge, .card.msg-user, .card.pending,
    .room-feed .card.msg-agy, .room-feed .card.msg-caller { max-width: 100%; min-width: 0; width: 100%; }
    .room-form { grid-template-columns: minmax(0, 1fr); }
    .room-form .field.folder, .room-form .field.agents { grid-column: auto; }
  }
  @media (max-width: 600px) {
    .topbar { padding: 0 10px; gap: 6px; }
    .topbar .btn span:not(.pill-count), .topbar .kbd { display: none; }
    .search { width: 100%; padding-right: 8px; }
    .input-wrap { flex: 1 1 110px; min-width: 0; }
    .topbar .spacer { display: none; }
    .crumb { flex: 1 1 0; }
    .content { padding: 14px 12px 32px; }
    .content.fill { padding: 10px 12px 12px; }
    .kpi-grid { gap: 8px; }
    .kpi { padding: 12px; }
    .room-bar #roomSelect, .log-bar .select { min-width: 0 !important; max-width: none; flex: 1 1 100%; }
    .room-settings .rs-agent { display: flex; width: 100%; flex-wrap: nowrap; }
    .room-settings .rs-name { flex: 0 0 96px; }
    .room-settings .select { min-width: 0; flex: 1 1 0; padding: 0 4px; }
    .composer-top { flex-wrap: wrap; }
    .room-settings .rs-hint { margin-left: 0; }
  }
</style>
</head>
<body>
<div class="shell" id="shell">
  <aside class="sidebar" translate="no" id="sidebar">
    <div class="sidebar-head">
      <div class="brand">
        <span class="brand-mark"><svg viewBox="0 0 24 24" width="17" height="17" aria-hidden="true"><path fill="none" stroke="currentColor" stroke-width="2.3" stroke-linejoin="round" d="M12 3.4a7.9 7.9 0 1 1-3.5 15l-4.7 1.8 1.7-4.6A7.9 7.9 0 0 1 12 3.4z"/><circle cx="12" cy="11.3" r="2.8" fill="currentColor"/></svg></span>
        <span>Parlens</span>
      </div>
      <div id="statusPill" class="live-chip offline" role="status">
        <span class="live-dot"></span><span id="statusText">...</span>
      </div>
    </div>

    <nav class="sidebar-nav">
      <button id="tabStream" class="nav-btn active" data-tab="stream">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>
        <span id="tabStreamLbl">Live Stream</span>
      </button>
      <button id="tabRoom" class="nav-btn" data-tab="room">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M23 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>
        <span id="tabRoomLbl">Group Room</span>
      </button>
      <button id="tabLogs" class="nav-btn" data-tab="logs">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polyline points="4 17 10 11 4 5"/><line x1="12" y1="19" x2="20" y2="19"/></svg>
        <span id="tabLogsLbl">npm Logs</span>
      </button>
    </nav>

    <div class="sidebar-label">
      <span id="sidebarTitle">Conversations</span>
      <span id="sessionCount" style="font-variant-numeric:tabular-nums">0</span>
    </div>
    <div id="convList" class="conv-list"></div>

    <div class="sidebar-foot">
      <button id="autoScrollBtn" class="btn sm active" title="Auto-scroll"></button>
      <div style="display:inline-flex;gap:4px">
        <button id="langBtn" class="btn sm" title="Language">EN</button>
        <button id="themeBtn" class="btn icon" title="Toggle theme">
          <svg id="themeIcon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/></svg>
        </button>
      </div>
    </div>
  </aside>
  <div id="navBackdrop" class="nav-backdrop"></div>
  <div id="sidebarResizer" class="resizer" role="separator" aria-orientation="vertical" aria-controls="sidebar" tabindex="0"></div>

  <main class="main">
    <header class="topbar" translate="no">
      <button id="toggleSidebarBtn" class="btn icon ghost" aria-controls="sidebar">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="18" height="18" rx="2"/><line x1="9" y1="3" x2="9" y2="21"/></svg>
      </button>
      <div class="crumb">
        <span id="crumbText" class="crumb-text">All Sessions</span>
      </div>
      <div class="spacer"></div>
      <div class="input-wrap">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>
        <input id="searchInput" class="search" type="search" placeholder="Search...">
        <span class="kbd">/</span>
      </div>
      <div class="popover-wrap" id="filterWrap">
        <button id="filterBtn" class="btn" aria-expanded="false" aria-controls="filterPopover">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/></svg>
          <span id="filterBtnLbl">Filter</span>
          <span id="filterCount" class="pill-count" style="display:none">0</span>
        </button>
        <div id="filterPopover" class="popover">
          <div class="field">
            <label id="folderLbl" for="folderFilter">Folder</label>
            <select id="folderFilter" class="select"></select>
          </div>
          <div class="field">
            <label id="kindLbl" for="kindFilter">Event type</label>
            <select id="kindFilter" class="select"></select>
          </div>
          <div style="display:flex;justify-content:flex-end">
            <button id="resetFiltersBtn" class="btn sm ghost">Reset</button>
          </div>
        </div>
      </div>
      <button id="exportBtn" class="btn">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
        <span id="exportBtnLbl">Export</span>
      </button>
    </header>

    <div id="offlineBar" class="offline-bar" translate="no" role="status"></div>
    <div id="permissionBar" class="perm-bar" translate="no" role="alert"></div>
    <div class="content" id="contentScroll">
      <div class="container">
        <div id="streamSection">
          <div id="kpiGrid" class="kpi-grid" translate="no" style="margin-bottom:16px"></div>
          <div id="stream" class="stream"></div>
        </div>

        <div id="roomSection" class="room-panel">
          <div class="room-bar" translate="no">
            <select id="roomSelect" class="select"></select>
            <button id="roomRenameBtn" class="btn sm ghost" style="display:none">Rename</button>
            <button id="roomDeleteBtn" class="btn sm ghost" style="display:none">Delete</button>
            <button id="newRoomToggleBtn" class="btn sm" aria-expanded="false" aria-controls="newRoomForm">+ New Room</button>
            <span id="roomMembers" class="members"></span>
            <div class="spacer"></div>
            <button id="roomStopBtn" class="btn sm destructive" style="display:none">Stop</button>
            <div id="roomFolder" class="room-folder"></div>
          </div>

          <div id="newRoomForm" class="room-form">
            <div class="field">
              <label id="roomNameLbl" for="roomNameInput">Room name</label>
              <input id="roomNameInput" class="room-input" placeholder="e.g. PR Review">
            </div>
            <div class="field folder">
              <label id="roomFolderLbl" for="roomFolderInput">Project folder</label>
              <input id="roomFolderInput" class="room-input">
            </div>
            <div class="field agents">
              <label id="roomAgentsLbl">Agents</label>
              <span class="members" id="roomAgentPicks" role="group" aria-labelledby="roomAgentsLbl"></span>
            </div>
            <button id="createRoomBtn" class="btn primary sm">Create</button>
          </div>

          <div id="roomFeed" class="room-feed" role="log" tabindex="0"></div>

          <div class="composer" translate="no">
            <div id="roomSettings" class="room-settings"></div>
            <div class="composer-top">
              <div class="seg" id="roomTargetSeg" role="group"></div>
              <span id="roomHint" role="status" style="font-size:11.5px;color:var(--muted)"></span>
            </div>
            <div class="composer-row">
              <textarea id="roomInput" placeholder="Write a message to the room... (Enter to send, Shift+Enter for newline)"></textarea>
              <button id="roomSendBtn" class="btn primary">Send</button>
            </div>
          </div>
        </div>

        <div id="logsSection" class="logs-panel">
          <div class="log-bar" translate="no">
            <select id="npmLogSelect" class="select" style="min-width:260px"></select>
            <div class="spacer"></div>
            <button id="refreshLogBtn" class="btn sm">Refresh</button>
            <button id="copyLogBtn" class="btn sm">Copy</button>
          </div>
          <pre id="npmLogContent" class="log-pre" translate="no" tabindex="0"></pre>
        </div>
      </div>
    </div>
  </main>
</div>

<dialog id="askDialog" class="ask" translate="no" aria-labelledby="askText">
  <form method="dialog">
    <p id="askText"></p>
    <input id="askInput" class="room-input" aria-labelledby="askText" maxlength="80">
    <div class="ask-buttons">
      <button id="askCancel" class="btn sm ghost" value="" formnovalidate></button>
      <button id="askOk" class="btn sm primary" value="ok"></button>
    </div>
  </form>
</dialog>

<script nonce="__PARLENS_NONCE__">
// Write requests carry the token the server embedded in this page (X-Parlens-Token);
// a page from another site can't read it, so it can't make them.
const PARLENS_TOKEN = (document.querySelector('meta[name="parlens-token"]') || {}).content || "";
(() => {
  const nativeFetch = window.fetch.bind(window);
  window.fetch = (url, opts = {}) => {
    const method = String(opts.method || "GET").toUpperCase();
    if (PARLENS_TOKEN && method !== "GET" && method !== "HEAD") {
      opts = Object.assign({}, opts, { headers: Object.assign({}, opts.headers || {}, { "X-Parlens-Token": PARLENS_TOKEN }) });
    }
    return nativeFetch(url, opts);
  };
})();

const I18N = {
  en: {
    live: "Live",
    connecting: "Connecting",
    reconnecting: "Reconnecting",
    serviceOff: "Service off",
    serviceOffHint: "The Parlens service is not running. This page comes from your MCP client and shows only the live stream, without rooms. Start the service with `parlens service start --open` or the Parlens shortcut.",
    tabStream: "Live Stream",
    tabRoom: "Group Room",
    tabLogs: "npm Logs",
    newRoom: "+ New Room",
    roomName: "Room name",
    roomNamePh: "e.g. PR Review",
    roomFolder: "Project folder",
    roomFolderPh: "Full path of the folder",
    roomModelBlocked: "blocked",
    roomSettingsHint: "Changes apply from the agent's next turn",
    roomQueued: "queued for",
    roomPartial: "partial",
    noReplyTitle: "{a} stopped without writing a reply.",
    noReplyCommand: "It wanted to run a terminal command, which `{m}` mode does not allow.",
    noReplyDenied: "It wanted to do something that `{m}` mode does not allow.",
    noReplyAgain: "Send the message again.",
    noReplyAuto: "Send the message again, or use `auto` mode to allow commands. In `auto` mode it can change files too.",
    noReplyCommandLabel: "Command",
    noReplyDetailLabel: "Last error",
    refused: "1 action refused",
    filesOne: "1 file changed",
    filesMany: "{n} files changed",
    filesMore: "and {n} more",
    filesTip: "Files that changed while this agent worked. Files that git ignores are not listed.",
    refusedTip: "Its mode did not allow this, so it answered without it:",
    roomPartialTip: "The turn was stopped (watchdog or Stop); this is what was written until then.",
    roomQueuedTip: "The agent is still working; it gets this message in its next turn.",
    roomSettingsLoading: "Loading models...",
    roomSettingsDesktop: "Claude runs through Claude Desktop here; Desktop decides its model.",
    roomRefreshModels: "Reload model lists",
    roomModeLabels: { "plan": "plan (read-only)", "accept-edits": "accept-edits", "auto": "auto" },
    create: "Create",
    send: "Send",
    stop: "Stop",
    stopAll: "Stop all",
    stopAgent: "Stop {a}",
    you: "You",
    roomEmpty: "Create or select a room to chat with your agents: they are on the left, you are on the right.",
    roomAgents: "Agents",
    roomAgentsMin: "Choose at least two.",
    roomNotInstalled: "not installed",
    roomJoin: "Add {a} to the room",
    roomLeave: "Take {a} out of the room. Its conversation is kept for when it comes back.",
    roomJoined: "{a} joined the room.",
    roomLeft: "{a} left the room.",
    roomAbsent: "{a} is not in this room.",
    roomNoCli: "{a} can't answer here: its command-line program is not installed.",
    roomClaudeDesktop: "Claude can't answer by itself here, because the `claude` program is not installed. Ask Claude Desktop to read the room.",
    roomModelDefault: "default",
    roomNote: "Note",
    roomTyped: "Goes to the names in your message: {a}",
    roomTypedNote: "\"Note\" is selected: nobody gets this message.",
    roomReady: "The room is ready. Write the first message below.",
    roomRename: "Rename",
    roomRenameAsk: "New name of the room:",
    roomDelete: "Delete",
    roomDeleteAsk: "Delete the room \"{a}\"? Its messages are moved to the folder rooms/deleted next to the logs.",
    ok: "OK",
    cancel: "Cancel",
    roomGuest: "guest",
    roomGuestTip: "Not a member of the room: an app that wrote here through MCP.",
    roomServiceDown: "The Parlens room service is not running. Start it with `parlens service start --open` or the Parlens shortcut; rooms open here once it runs. (The live stream keeps working.)",
    roomHint: "Left: {a} · Right: You",
    roomInputPh: "Write a message... (Enter sends, Shift+Enter newline)",
    searchPh: "Search messages...",
    filter: "Filter",
    folder: "Folder",
    eventType: "Event type",
    reset: "Reset",
    exportMd: "Export",
    autoScrollOn: "Auto-scroll",
    autoScrollOff: "Scroll paused",
    conversations: "Conversations",
    allSessions: "All Sessions",
    allFolders: "All folders",
    allKinds: "All events",
    errorsOnly: "Errors & Cancelled",
    fallbacksOnly: "Model Fallbacks",
    sessions: "sessions",
    messages: "msgs",
    emptyTitle: "No conversation events yet",
    emptyBody: "When your MCP client (Claude, Codex, ...) calls <code>ask_agy</code>, <code>analyze_files</code>, or <code>adversarial_review</code>, turns stream here live.",
    working: "{a} is working...",
    waiting: "Waiting for response...",
    cancelJob: "Cancel",
    cancelling: "Cancelling...",
    copy: "Copy",
    copied: "Copied",
    expand: "Expand",
    collapse: "Collapse",
    refresh: "Refresh",
    noLogs: "No npm log files yet.",
    kpiTokens: "Total Tokens",
    kpiCache: "cache hit",
    kpiMsgs: "Messages",
    kpiLatency: "Avg Latency",
    kpiRunning: "running",
    kpiErrors: "Errors",
    kpiCancelled: "cancelled",
    newSession: "new session",
    showMore: "Show more",
    loadingConv: "Loading conversation…",
    lastSignal: "last signal",
    ago: "ago",
    stepsDone: "steps",
    watchdogNote: "watchdog stops it after {m} min of silence",
    noReply: "No response recorded — the process may have ended (e.g. bridge restarted).",
    totalAll: "all time",
    mcpClient: "MCP client",
    permAsk: "wants to work in this folder:",
    permNote: "This includes everything inside it, and changing files or running commands there if a tool does that. After you allow it, tell the agent to try again.",
    permSession: "Allow for this session",
    permAlways: "Always allow",
    menuTip: "Show or hide the menu",
    langTip: "Language: English / Turkish",
    themeTip: "Light or dark theme",
    autoScrollTip: "Follow new messages",
    roomNotSent: "The message was not sent; it is back in the text box.",
    permDeny: "Deny",
    target: "Target",
    targetTip: "The agent and model asked to do this",
    agentError: "{a} · Error",
    agentCancelled: "{a} · Cancelled",
    bridgeFallback: "Bridge · Model Fallback",
    pageTitle: "Live Viewer",
    notReached: "Parlens did not answer. Is it still running?",
    offline: "No connection to Parlens. This page shows what it had; it goes on by itself when Parlens is back.",
    notLoaded: "This could not be loaded.",
    noMatches: "Nothing matches the search or the filter.",
    nothingToExport: "There is nothing to export here.",
    copyFailed: "The browser did not allow copying.",
    copyIdTip: "Copy the conversation id",
    effortTip: "Reasoning effort",
    settingNames: { model: "model", effort: "effort", mode: "mode" },
    resizerTip: "Width of the menu: drag, or use the arrow keys. Double-click or Home resets it.",
    searchRoomPh: "Search this room...",
    searchLogPh: "Search this log...",
    roomTargets: "Who gets the message",
    roomOptionsFailed: "The model lists could not be loaded.",
    roomSettingsNote: "{a}: {s}. Applies from its next turn.",
    roomWaitingDesktop: "Waiting for Claude: ask Claude Desktop to read this room and answer in it.",
    roomFailed: "{a}, error: {r}",
    roomPartialAbove: "Its partial reply is above.",
    errors: {
      room_not_found: "This room is gone. It may have been deleted.",
      rooms_unreadable: "The list of rooms could not be read. Nothing was changed. {detail}",
      rooms_unavailable: "Rooms need the Parlens service, and it is not running.",
      room_name_empty: "Give the room a name.",
      room_busy: "An agent is still working in this room, or messages are waiting for it. Wait until it is done, or press Stop.",
      member_busy: "{agent} is still working, or messages are waiting for it. Wait until it is done, or press Stop.",
      too_few_members: "A room needs at least two agents.",
      agent_unknown: "Parlens does not know the agent {agent}.",
      agent_missing: "The command-line program of {agent} was not found. Install it and restart Parlens.",
      agent_not_in_room: "{agent} is not in this room.",
      claude_desktop_model: "Claude runs through Claude Desktop here; Desktop decides its model.",
      model_invalid: "This is not a valid model name: {model}",
      model_blocked: "The model {model} is blocked in the Parlens config.",
      model_unknown: "agy does not know the model {model}. Reload the model lists.",
      mode_invalid: "Unknown mode: {mode}",
      effort_invalid: "This model has no effort level {effort}.",
      message_empty: "Write a message first.",
      message_too_long: "The message is too long: {size}, the limit is {limit}. Put the long part in a file in the room's folder and mention the file.",
      folder_missing: "This folder does not exist: {folder}",
      folder_not_allowed: "Parlens may not work in this folder yet: {folder}. Allow it above if you are asked, or with `parlens allow`, and try again.",
      permission_gone: "This question is gone: it was answered, withdrawn, or it expired.",
      permission_env: "The setting PARLENS_ALLOWED_ROOTS decides about the folders here; change it there.",
      permission_folder_changed: "This folder has changed or is gone since the question was asked.",
      job_gone: "This job is not running any more.",
    },
  },
  tr: {
    live: "Canlı",
    connecting: "Bağlanıyor",
    reconnecting: "Yeniden bağlanıyor",
    serviceOff: "Servis kapalı",
    serviceOffHint: "Parlens servisi çalışmıyor. Bu sayfayı MCP istemcin açık tutuyor; yalnızca canlı akış görünür, odalar yoktur. Servisi `parlens service start --open` (veya Parlens kısayolu) ile başlat.",
    tabStream: "Canlı Akış",
    tabRoom: "Ortak Sohbet",
    tabLogs: "npm Logları",
    newRoom: "+ Yeni Oda",
    roomName: "Oda adı",
    roomNamePh: "örn. PR incelemesi",
    roomFolder: "Proje klasörü",
    roomFolderPh: "Klasörün tam yolu",
    roomModelBlocked: "engelli",
    roomSettingsHint: "Değişiklik ajanın bir sonraki turundan itibaren geçerli",
    roomQueued: "sırada:",
    roomPartial: "yarım",
    noReplyTitle: "{a} cevap yazmadan durdu.",
    noReplyCommand: "Bir terminal komutu çalıştırmak istedi, ama `{m}` modu buna izin vermiyor.",
    noReplyDenied: "`{m}` modunun izin vermediği bir şey yapmak istedi.",
    noReplyAgain: "Mesajı yeniden gönder.",
    noReplyAuto: "Mesajı yeniden gönder ya da komutlara izin vermek için `auto` modunu kullan. `auto` modunda dosyaları da değiştirebilir.",
    noReplyCommandLabel: "Komut",
    noReplyDetailLabel: "Son hata",
    refused: "1 işlem reddedildi",
    filesOne: "1 dosya değişti",
    filesMany: "{n} dosya değişti",
    filesMore: "ve {n} dosya daha",
    filesTip: "Bu ajan çalışırken değişen dosyalar. Git'in yok saydığı dosyalar listelenmez.",
    refusedTip: "Modu buna izin vermedi, bunu yapmadan cevap verdi:",
    roomPartialTip: "Tur durduruldu (sessizlik bekçisi ya da Durdur); bu, o ana kadar yazılan kısım.",
    roomQueuedTip: "Ajan hâlâ çalışıyor; bu mesajı bir sonraki turunda alacak.",
    roomSettingsLoading: "Modeller yükleniyor...",
    roomSettingsDesktop: "Claude burada Claude Desktop üzerinden çalışıyor; modelini Desktop belirler.",
    roomRefreshModels: "Model listelerini yenile",
    roomModeLabels: { "plan": "plan (salt okunur)", "accept-edits": "accept-edits", "auto": "auto" },
    create: "Oluştur",
    send: "Gönder",
    stop: "Durdur",
    stopAll: "Hepsini durdur",
    stopAgent: "Durdur: {a}",
    you: "Sen",
    roomEmpty: "Ajanlarınla konuşmak için bir oda oluştur veya seç: solda onlar, sağda sen.",
    roomAgents: "Ajanlar",
    roomAgentsMin: "En az iki ajan seç.",
    roomNotInstalled: "kurulu değil",
    roomJoin: "{a} odaya eklensin",
    roomLeave: "{a} odadan çıkarılsın. Sohbeti saklanır, geri gelirse kaldığı yerden devam eder.",
    roomJoined: "{a} odaya katıldı.",
    roomLeft: "{a} odadan ayrıldı.",
    roomAbsent: "{a} bu odada değil.",
    roomNoCli: "{a} burada cevap veremez: komut satırı programı kurulu değil.",
    roomClaudeDesktop: "Claude burada kendiliğinden cevap veremez, çünkü `claude` programı kurulu değil. Claude Desktop'tan odayı okumasını iste.",
    roomModelDefault: "varsayılan",
    roomNote: "Not",
    roomTyped: "Mesajda yazdığın adlara gider: {a}",
    roomTypedNote: "\"Not\" seçili: bu mesaj kimseye gitmez.",
    roomReady: "Oda hazır. İlk mesajı aşağıya yaz.",
    roomRename: "Yeniden adlandır",
    roomRenameAsk: "Odanın yeni adı:",
    roomDelete: "Sil",
    roomDeleteAsk: "\"{a}\" odası silinsin mi? Mesajları, kayıtların yanındaki rooms/deleted klasörüne taşınır.",
    ok: "Tamam",
    cancel: "Vazgeç",
    roomGuest: "konuk",
    roomGuestTip: "Odanın üyesi değil: buraya MCP üzerinden yazan bir uygulama.",
    roomServiceDown: "Parlens oda servisi çalışmıyor. `parlens service start --open` (veya Parlens kısayolu) ile başlat; servis açılınca odalar burada açılır. (Canlı akış çalışmaya devam eder.)",
    roomHint: "Sol: {a} · Sağ: Sen",
    roomInputPh: "Mesaj yaz... (Enter gönderir, Shift+Enter yeni satır)",
    searchPh: "Mesajlarda ara...",
    filter: "Filtre",
    folder: "Klasör",
    eventType: "Olay türü",
    reset: "Sıfırla",
    exportMd: "İndir",
    autoScrollOn: "Oto-kaydır",
    autoScrollOff: "Kaydırma durdu",
    conversations: "Konuşmalar",
    allSessions: "Tüm Oturumlar",
    allFolders: "Tüm klasörler",
    allKinds: "Tüm olaylar",
    errorsOnly: "Hata & İptal",
    fallbacksOnly: "Model Fallback",
    sessions: "oturum",
    messages: "mesaj",
    emptyTitle: "Henüz konuşma kaydı yok",
    emptyBody: "MCP istemcin (Claude, Codex, ...) <code>ask_agy</code>, <code>analyze_files</code> veya <code>adversarial_review</code> çağırdığında akış burada canlı görünür.",
    working: "{a} çalışıyor...",
    waiting: "Yanıt bekleniyor...",
    cancelJob: "İptal Et",
    cancelling: "İptal ediliyor...",
    copy: "Kopyala",
    copied: "Kopyalandı",
    expand: "Genişlet",
    collapse: "Daralt",
    refresh: "Yenile",
    noLogs: "Henüz npm log dosyası yok.",
    kpiTokens: "Toplam Token",
    kpiCache: "cache oranı",
    kpiMsgs: "Mesaj",
    kpiLatency: "Ort. Süre",
    kpiRunning: "aktif iş",
    kpiErrors: "Hata",
    kpiCancelled: "iptal",
    newSession: "yeni oturum",
    showMore: "Daha fazla göster",
    loadingConv: "Konuşma yükleniyor…",
    lastSignal: "son sinyal",
    ago: "önce",
    stepsDone: "adım",
    watchdogNote: "{m} dk sessizlikte watchdog durdurur",
    noReply: "Yanıt kaydı yok — süreç sonlanmış olabilir (örn. köprü yeniden başlatıldı).",
    totalAll: "tüm zamanlar",
    mcpClient: "MCP istemcisi",
    permAsk: "bu klasörde çalışmak istiyor:",
    permNote: "İçindeki her şey, araca göre dosya değiştirme ve komut çalıştırma da dahildir. İzin verdikten sonra ajana tekrar denemesini söyle.",
    permSession: "Bu oturumda izin ver",
    permAlways: "Her zaman izin ver",
    menuTip: "Menüyü göster veya gizle",
    langTip: "Dil: Türkçe / İngilizce",
    themeTip: "Açık veya koyu tema",
    autoScrollTip: "Yeni mesajları takip et",
    roomNotSent: "Mesaj gönderilemedi, yazdığın metin kutuya geri kondu.",
    permDeny: "Reddet",
    target: "Hedef",
    targetTip: "Bu işi yapması istenen ajan ve model",
    agentError: "{a} · Hata",
    agentCancelled: "{a} · İptal",
    bridgeFallback: "Köprü · Model Fallback",
    pageTitle: "Canlı İzleyici",
    notReached: "Parlens cevap vermedi. Hâlâ çalışıyor mu?",
    offline: "Parlens ile bağlantı yok. Sayfada en son gelenler duruyor; Parlens açılınca kendiliğinden devam eder.",
    notLoaded: "Bu yüklenemedi.",
    noMatches: "Aramaya veya filtreye uyan bir şey yok.",
    nothingToExport: "Burada indirilecek bir şey yok.",
    copyFailed: "Tarayıcı kopyalamaya izin vermedi.",
    copyIdTip: "Konuşma kimliğini kopyala",
    effortTip: "Düşünme düzeyi",
    settingNames: { model: "model", effort: "düzey", mode: "mod" },
    resizerTip: "Menünün genişliği: sürükle ya da ok tuşlarını kullan. Çift tıklama veya Home ilk hâline döndürür.",
    searchRoomPh: "Bu odada ara...",
    searchLogPh: "Bu logda ara...",
    roomTargets: "Mesaj kime gidiyor",
    roomOptionsFailed: "Model listeleri yüklenemedi.",
    roomSettingsNote: "{a}: {s}. Bir sonraki turundan itibaren geçerli.",
    roomWaitingDesktop: "Claude bekleniyor: Claude Desktop'tan bu odayı okuyup burada cevap vermesini iste.",
    roomFailed: "{a}, hata: {r}",
    roomPartialAbove: "Yarım kalan cevabı yukarıda.",
    errors: {
      room_not_found: "Bu oda artık yok. Silinmiş olabilir.",
      rooms_unreadable: "Oda listesi okunamadı. Hiçbir şey değiştirilmedi. {detail}",
      rooms_unavailable: "Odalar için Parlens servisi gerekiyor, o da çalışmıyor.",
      room_name_empty: "Odaya bir ad ver.",
      room_busy: "Bu odada bir ajan hâlâ çalışıyor ya da bekleyen mesajı var. Bitmesini bekle veya Durdur'a bas.",
      member_busy: "{agent} hâlâ çalışıyor ya da bekleyen mesajı var. Bitmesini bekle veya Durdur'a bas.",
      too_few_members: "Bir odada en az iki ajan olmalı.",
      agent_unknown: "Parlens {agent} adında bir ajan tanımıyor.",
      agent_missing: "{agent} için komut satırı programı bulunamadı. Kurup Parlens'i yeniden başlat.",
      agent_not_in_room: "{agent} bu odada değil.",
      claude_desktop_model: "Claude burada Claude Desktop üzerinden çalışıyor; modelini Desktop belirler.",
      model_invalid: "Bu geçerli bir model adı değil: {model}",
      model_blocked: "{model} modeli Parlens ayarlarında engelli.",
      model_unknown: "agy {model} modelini tanımıyor. Model listelerini yenile.",
      mode_invalid: "Bilinmeyen mod: {mode}",
      effort_invalid: "Bu modelin {effort} düzeyi yok.",
      message_empty: "Önce bir mesaj yaz.",
      message_too_long: "Mesaj çok uzun: {size}, sınır {limit}. Uzun kısmı odanın klasöründe bir dosyaya koy ve mesajda o dosyayı söyle.",
      folder_missing: "Böyle bir klasör yok: {folder}",
      folder_not_allowed: "Parlens'in bu klasörde çalışma izni henüz yok: {folder}. Yukarıda sorulursa oradan ya da `parlens allow` ile izin ver, sonra yeniden dene.",
      permission_gone: "Bu soru artık yok: cevaplandı, geri çekildi ya da süresi doldu.",
      permission_env: "Buradaki klasörleri PARLENS_ALLOWED_ROOTS ayarı belirliyor; orada değiştir.",
      permission_folder_changed: "Bu klasör, soru sorulduğundan beri değişmiş ya da silinmiş.",
      job_gone: "Bu iş artık çalışmıyor.",
    },
  },
};

const state = {
  lang: localStorage.getItem("agy_viewer_lang") || (navigator.language.startsWith("tr") ? "tr" : "en"),
  theme: localStorage.getItem("agy_viewer_theme") || "dark",
  tab: "stream",
  events: [],          // events of the selected conversation only
  seenSeq: new Set(),
  selectedConv: null,  // conversation key; content is loaded on demand
  followLatest: true,  // auto-switch to a newer conversation while viewing the newest one
  convs: [],           // lightweight summaries from /api/conversations
  convTotal: 0,
  convLimit: 10,
  convFolders: [],
  lastSeq: 0,
  loadingConv: false,
  globalStats: null,
  folderFilter: "ALL",
  kindFilter: "ALL",
  search: "",          // of the live stream; the other tabs have their own
  find: { room: "", logs: "" },
  online: null,        // null until the first connection
  loadError: false,    // the selected conversation could not be loaded
  autoScroll: true,
  collapsedCards: new Set(),
  runningJobsCount: 0,
  live: { available: false, byTurn: new Map(), fetchedAt: 0 },  // /api/live snapshot
  service: null,  // does the Parlens service answer, or an MCP server's viewer?
  liveSeen: new Map(),  // turn_id -> last time /api/live reported it running
  npmLogs: [],
  selectedLog: null,
  logText: "",
  rooms: [],
  roomCaps: { claude_mode: "mcp", allowed_roots: [] },
  selectedRoom: null,
  roomMessages: [],
  roomTarget: "",         // an agent, "all" or "none"
  roomPicks: null,        // agents chosen for a new room
  roomBusy: {},           // agent -> whether it is working
  roomMeta: null,         // selected room, incl. per-agent settings
  roomOptions: null,      // /api/room-options
  roomOptionsLoading: false,
};

function t(k) { return (I18N[state.lang] || I18N.en)[k] || k; }
const locale = () => state.lang === "tr" ? "tr-TR" : "en-US";

// An error the server gave, in the viewer's language if it has a code we know.
function errorText(data, status) {
  const text = Object.hasOwn(t("errors"), data.code || "") && t("errors")[data.code];
  if (!text) return data.error || `HTTP ${status}`;
  return text.replace(/\{(\w+)\}/g, (_, k) => {
    const v = (data.values || {})[k];
    if (k === "agent") return agentName(v);
    return typeof v === "number" ? `${Math.ceil(v / 1000).toLocaleString(locale())} KB` : String(v ?? "");
  });
}

// Every change the user makes goes through here. Never throws: { data } or { error, code }.
async function post(path, body = {}) {
  try {
    const r = await fetch(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
    const data = await r.json().catch(() => ({}));
    return r.ok ? { data } : { error: errorText(data, r.status), code: data.code };
  } catch (_) { return { error: t("notReached") }; }
}
const roomPath = (room, what) => `/api/rooms/${encodeURIComponent(room)}/${what}`;

// Redraws part of the page and gives the keyboard focus back to the control that had it.
function keepFocus(box, draw) {
  const had = box.contains(document.activeElement) && document.activeElement;
  draw();
  if (!had || had.isConnected) return;
  const same = (el) => el.id === had.id && ["conv", "act", "seq", "id", "agent", "field", "target"].every(k => el.dataset[k] === had.dataset[k]);
  [...box.querySelectorAll(had.tagName)].find(same)?.focus({ preventScroll: true });
}
function setHtml(box, html) {
  if (box._html === html) return;
  keepFocus(box, () => { box.innerHTML = html; });
  box._html = html;
}

// Why an agent wrote no reply, in the viewer's language (the same as no_reply_text in backends.py).
function noReplyText(info) {
  const name = (AGENTS[info.agent] || AGENTS.agy).name;
  const say = (k) => t(k).replace("{a}", name).replace("{m}", String(info.mode));
  const lines = [`**${say("noReplyTitle")}** ` + (info.denied ? say(info.command ? "noReplyCommand" : "noReplyDenied") : "")];
  lines.push(say(info.denied && info.mode !== "auto" ? "noReplyAuto" : "noReplyAgain"));
  const detail = info.command || info.detail;
  if (detail) lines.push(`${say(info.command ? "noReplyCommandLabel" : "noReplyDetailLabel")}: \`${String(detail).replace(/[\`\n]/g, " ")}\``);
  return lines.join("\n\n");
}

const els = {
  statusPill: document.getElementById("statusPill"),
  statusText: document.getElementById("statusText"),
  tabStream: document.getElementById("tabStream"),
  tabRoom: document.getElementById("tabRoom"),
  tabLogs: document.getElementById("tabLogs"),
  tabStreamLbl: document.getElementById("tabStreamLbl"),
  tabRoomLbl: document.getElementById("tabRoomLbl"),
  tabLogsLbl: document.getElementById("tabLogsLbl"),
  sidebarTitle: document.getElementById("sidebarTitle"),
  sessionCount: document.getElementById("sessionCount"),
  convList: document.getElementById("convList"),
  crumbText: document.getElementById("crumbText"),
  searchInput: document.getElementById("searchInput"),
  filterBtn: document.getElementById("filterBtn"),
  filterBtnLbl: document.getElementById("filterBtnLbl"),
  filterCount: document.getElementById("filterCount"),
  filterPopover: document.getElementById("filterPopover"),
  folderLbl: document.getElementById("folderLbl"),
  kindLbl: document.getElementById("kindLbl"),
  folderFilter: document.getElementById("folderFilter"),
  kindFilter: document.getElementById("kindFilter"),
  resetFiltersBtn: document.getElementById("resetFiltersBtn"),
  exportBtn: document.getElementById("exportBtn"),
  exportBtnLbl: document.getElementById("exportBtnLbl"),
  autoScrollBtn: document.getElementById("autoScrollBtn"),
  langBtn: document.getElementById("langBtn"),
  themeBtn: document.getElementById("themeBtn"),
  sidebar: document.querySelector(".sidebar"),
  sidebarResizer: document.getElementById("sidebarResizer"),
  toggleSidebarBtn: document.getElementById("toggleSidebarBtn"),
  shell: document.getElementById("shell"),
  offlineBar: document.getElementById("offlineBar"),
  filterWrap: document.getElementById("filterWrap"),
  navBackdrop: document.getElementById("navBackdrop"),
  kpiGrid: document.getElementById("kpiGrid"),
  stream: document.getElementById("stream"),
  contentScroll: document.getElementById("contentScroll"),
  streamSection: document.getElementById("streamSection"),
  roomSection: document.getElementById("roomSection"),
  logsSection: document.getElementById("logsSection"),
  permissionBar: document.getElementById("permissionBar"),
  roomSelect: document.getElementById("roomSelect"),
  newRoomToggleBtn: document.getElementById("newRoomToggleBtn"),
  roomRenameBtn: document.getElementById("roomRenameBtn"),
  roomDeleteBtn: document.getElementById("roomDeleteBtn"),
  roomFolder: document.getElementById("roomFolder"),
  askDialog: document.getElementById("askDialog"),
  askText: document.getElementById("askText"),
  askInput: document.getElementById("askInput"),
  askCancel: document.getElementById("askCancel"),
  askOk: document.getElementById("askOk"),
  newRoomForm: document.getElementById("newRoomForm"),
  roomNameLbl: document.getElementById("roomNameLbl"),
  roomFolderLbl: document.getElementById("roomFolderLbl"),
  roomNameInput: document.getElementById("roomNameInput"),
  roomFolderInput: document.getElementById("roomFolderInput"),
  roomSettings: document.getElementById("roomSettings"),
  createRoomBtn: document.getElementById("createRoomBtn"),
  roomMembers: document.getElementById("roomMembers"),
  roomAgentsLbl: document.getElementById("roomAgentsLbl"),
  roomAgentPicks: document.getElementById("roomAgentPicks"),
  roomStopBtn: document.getElementById("roomStopBtn"),
  roomFeed: document.getElementById("roomFeed"),
  roomTargetSeg: document.getElementById("roomTargetSeg"),
  roomHint: document.getElementById("roomHint"),
  roomInput: document.getElementById("roomInput"),
  roomSendBtn: document.getElementById("roomSendBtn"),
  npmLogSelect: document.getElementById("npmLogSelect"),
  npmLogContent: document.getElementById("npmLogContent"),
  refreshLogBtn: document.getElementById("refreshLogBtn"),
  copyLogBtn: document.getElementById("copyLogBtn"),
};

function applyTheme() {
  document.documentElement.setAttribute("data-theme", state.theme);
}
applyTheme();

// Sidebar collapse & drag-resize (200px - 440px)
const SIDEBAR_MIN = 200, SIDEBAR_MAX = 440, SIDEBAR_DEFAULT = 268;
const NARROW = window.matchMedia("(max-width: 900px)");
function setNavOpen(open) {  // the sidebar as a drawer, on narrow screens only
  if (els.shell.classList.contains("nav-open") === open) return;
  els.shell.classList.toggle("nav-open", open);
  document.querySelector(".main").inert = open;  // it lies behind the menu
  syncMenuButton();
  (open ? els.tabStream : els.toggleSidebarBtn).focus();
}
function syncMenuButton() {
  const open = NARROW.matches ? els.shell.classList.contains("nav-open") : !els.sidebar.classList.contains("collapsed");
  els.toggleSidebarBtn.setAttribute("aria-expanded", String(open));
}
function setSidebarWidth(w, save) {
  w = Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, w));
  document.documentElement.style.setProperty("--sidebar-w", `${w}px`);
  els.sidebarResizer.setAttribute("aria-valuenow", String(w));
  if (save) localStorage.setItem("agy_sidebar_w", String(w));
}
function initSidebarControls() {
  const savedW = Number(localStorage.getItem("agy_sidebar_w"));
  els.sidebarResizer.setAttribute("aria-valuemin", String(SIDEBAR_MIN));
  els.sidebarResizer.setAttribute("aria-valuemax", String(SIDEBAR_MAX));
  setSidebarWidth(savedW >= SIDEBAR_MIN && savedW <= SIDEBAR_MAX ? savedW : SIDEBAR_DEFAULT);
  if (localStorage.getItem("agy_sidebar_collapsed") === "1") {
    els.sidebar.classList.add("collapsed");
  }
  syncMenuButton();
  els.toggleSidebarBtn.onclick = () => {
    if (NARROW.matches) { setNavOpen(!els.shell.classList.contains("nav-open")); return; }
    const collapsed = els.sidebar.classList.toggle("collapsed");
    localStorage.setItem("agy_sidebar_collapsed", collapsed ? "1" : "0");
    syncMenuButton();
  };
  els.navBackdrop.onclick = () => setNavOpen(false);
  NARROW.addEventListener("change", () => { setNavOpen(false); syncMenuButton(); });
  let dragging = false;
  els.sidebarResizer.addEventListener("mousedown", (e) => {
    e.preventDefault();
    dragging = true;
    els.sidebar.classList.add("resizing");
    els.sidebarResizer.classList.add("active");
    document.body.style.cursor = "col-resize";
  });
  window.addEventListener("mousemove", (e) => {
    if (!dragging) return;
    setSidebarWidth(e.clientX);
  });
  window.addEventListener("mouseup", () => {
    if (!dragging) return;
    dragging = false;
    els.sidebar.classList.remove("resizing");
    els.sidebarResizer.classList.remove("active");
    document.body.style.cursor = "";
    const cur = parseInt(getComputedStyle(els.sidebar).width, 10);
    if (!isNaN(cur)) setSidebarWidth(cur, true);
  });
  els.sidebarResizer.addEventListener("keydown", (e) => {
    const step = { ArrowLeft: -16, ArrowRight: 16 }[e.key];
    if (!step && e.key !== "Home") return;
    e.preventDefault();
    setSidebarWidth(step ? Number(els.sidebarResizer.getAttribute("aria-valuenow")) + step : SIDEBAR_DEFAULT, true);
  });
  els.sidebarResizer.addEventListener("dblclick", () => {
    setSidebarWidth(SIDEBAR_DEFAULT, true);
  });
}
initSidebarControls();

function escHtml(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;").replace(/</g, "&lt;")
    .replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function renderMarkdown(md) {
  const src = String(md ?? "");
  const codeBlocks = [], inline = [];
  const aside = (info, code) =>
    `\u0000CODE${codeBlocks.push({ lang: info.trim().split(/\s/)[0] || "code", code: code.replace(/\n$/, "") }) - 1}\u0000`;
  // A block ends at a line with at least as many backticks as it began with, so one may contain another.
  let text = src.replace(/[\u0000\u0001]/g, "")
    .replace(/(^|\n)[ \t]*(`{3,})([^\n`]*)\n((?:[^\n]*\n)*?)[ \t]*\2`*[ \t]*(?=\n|$)/g, (_, before, _f, info, code) => before + aside(info, code))
    .replace(/```(?:([^\s`]*)\n)?([\s\S]*?)```/g, (_, info, code) => aside(info || "", code));

  text = escHtml(text);
  // Set inline code aside too, or * inside it would turn into bold or italics.
  text = text.replace(/`([^`\n]+)`/g, (_, code) => `\u0001${inline.push(code) - 1}\u0001`);
  text = text.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  text = text.replace(/(^|[^*\w])\*(?!\s)([^*\n]*[^*\s])\*(?![*\w])/g, "$1<em>$2</em>");
  text = text.replace(/\u0001(\d+)\u0001/g, (_, i) => `<code translate="no">${inline[Number(i)]}</code>`);

  const lines = text.split("\n");
  const out = [];
  let inUl = false, inOl = false;
  const closeLists = () => {
    if (inUl) { out.push("</ul>"); inUl = false; }
    if (inOl) { out.push("</ol>"); inOl = false; }
  };

  const renderCode = (blk) =>
    `<div class="code-wrap" translate="no"><div class="code-bar"><span>${escHtml(blk.lang)}</span><button class="btn sm ghost" style="height:22px;padding:0 6px" data-act="copy-code">${t("copy")}</button></div><pre><code>${escHtml(blk.code)}</code></pre></div>`;

  for (const line of lines) {
    const m = line.match(/^\u0000CODE(\d+)\u0000$/);
    if (m) {
      closeLists();
      out.push(renderCode(codeBlocks[Number(m[1])]));
      continue;
    }
    if (/^#{1,4}\s+/.test(line)) {
      closeLists();
      const lvl = line.match(/^(#+)/)[1].length;
      out.push(`<h${lvl}>${line.replace(/^#+\s+/, "")}</h${lvl}>`);
    } else if (/^&gt;\s?/.test(line)) {
      closeLists();
      out.push(`<blockquote>${line.replace(/^&gt;\s?/, "")}</blockquote>`);
    } else if (/^\s*[-*]\s+/.test(line)) {
      if (inOl) { out.push("</ol>"); inOl = false; }
      if (!inUl) { out.push("<ul>"); inUl = true; }
      out.push(`<li>${line.replace(/^\s*[-*]\s+/, "")}</li>`);
    } else if (/^\s*\d+\.\s+/.test(line)) {
      if (inUl) { out.push("</ul>"); inUl = false; }
      if (!inOl) { out.push("<ol>"); inOl = true; }
      out.push(`<li>${line.replace(/^\s*\d+\.\s+/, "")}</li>`);
    } else if (line.trim() === "") {
      closeLists();
    } else {
      closeLists();
      out.push(`<p>${line}</p>`);
    }
  }
  closeLists();

  return out.join("\n").replace(/\u0000CODE(\d+)\u0000/g, (_, idx) => renderCode(codeBlocks[Number(idx)]));
}

// Show `parts` (one HTML string per element) in `box`, touching only the elements that
// changed. Rebuilding everything would drop the user's text selection, focus and scroll.
function patchList(box, parts) {
  let changed;
  keepFocus(box, () => { changed = patchParts(box, parts); });
  return changed;
}
function patchParts(box, parts) {
  parts = parts.map(p => p.trim());
  const old = box._parts && box.children.length === box._parts.length ? box._parts : null;
  if (!old) {
    box.innerHTML = parts.join("");
    box._parts = parts;
    return true;
  }
  let start = 0, oldEnd = old.length, newEnd = parts.length;
  while (start < oldEnd && start < newEnd && old[start] === parts[start]) start++;
  while (oldEnd > start && newEnd > start && old[oldEnd - 1] === parts[newEnd - 1]) { oldEnd--; newEnd--; }
  if (start === oldEnd && start === newEnd) return false;
  const next = box.children[oldEnd] || null;
  for (const el of [...box.children].slice(start, oldEnd)) el.remove();
  const tpl = document.createElement("template");
  tpl.innerHTML = parts.slice(start, newEnd).join("");
  box.insertBefore(tpl.content, next);
  box._parts = parts;
  return true;
}

// Cache rendered Markdown per message object so re-renders (filters, live polls, collapse)
// don't re-parse every message; WeakMap drops entries as soon as another conversation loads.
const mdCache = new WeakMap();
function cachedMarkdown(item, rawText) {
  const text = String(rawText ?? "");
  const hit = mdCache.get(item);
  if (hit && hit.text === text && hit.lang === state.lang) return hit.html;
  const html = renderMarkdown(text);
  mdCache.set(item, { text, lang: state.lang, html });
  return html;
}

// A question or message in the page. `value` given: asks for a text and returns it. Otherwise
// true for OK; with `notice` there is nothing to cancel. null: cancelled.
function ask(text, { value, ok, notice } = {}) {
  const dlg = els.askDialog;
  els.askText.textContent = text;
  els.askInput.style.display = value === undefined ? "none" : "";
  els.askInput.disabled = value === undefined;
  els.askInput.value = value || "";
  els.askCancel.style.display = notice ? "none" : "";
  els.askCancel.textContent = t("cancel");
  els.askOk.textContent = ok || t("ok");
  dlg.returnValue = "";
  if (!dlg.open) dlg.showModal();
  if (value !== undefined) els.askInput.select(); else els.askOk.focus();
  return new Promise(resolve => {
    dlg.onclose = () => resolve(dlg.returnValue !== "ok" ? null : value === undefined ? true : els.askInput.value);
  });
}
els.askInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); els.askDialog.close("ok"); }  // the first button is Cancel
});
const notify = (text) => ask(text, { notice: true });

function hasSelectionIn(box) {
  const s = window.getSelection();
  return Boolean(s && !s.isCollapsed && box.contains(s.anchorNode));
}

function copyToClipboard(btn, text) {
  const copying = navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject();
  copying.then(() => {
    // Remember the label once, so a second click can't restore "Copied" as the label.
    if (btn.dataset.label === undefined) btn.dataset.label = btn.textContent;
    btn.textContent = t("copied");
    clearTimeout(btn._copyTimer);
    btn._copyTimer = setTimeout(() => {
      btn.textContent = btn.dataset.label;
      delete btn.dataset.label;
    }, 1400);
  }, () => notify(t("copyFailed")));
}

function toggleCollapse(seq) {
  if (state.collapsedCards.has(seq)) state.collapsedCards.delete(seq);
  else state.collapsedCards.add(seq);
  render();
}

async function cancelJob(btn, jobId) {
  btn.disabled = true;
  btn.textContent = t("cancelling");
  const { error } = await post(`/api/jobs/${encodeURIComponent(jobId)}/cancel`);
  if (!error) return;
  btn.disabled = false;
  btn.textContent = t("cancelJob");
  notify(error);
}

// Buttons inside rendered messages say what they do in data-act and which message they
// belong to in data-seq; the text itself is read from state. Never put message text into an
// inline handler (onclick="..."): it would run as code. The page's CSP blocks those as well.
const CARD_ACTIONS = {
  "copy-event": btn => copyMessage(btn, state.events),
  "copy-room": btn => copyMessage(btn, state.roomMessages),
  "copy-code": btn => copyToClipboard(btn, btn.closest(".code-wrap")?.querySelector("code")?.textContent || ""),
  "copy-id": btn => copyToClipboard(btn, btn.dataset.id),
  "collapse": btn => toggleCollapse(Number(btn.dataset.seq)),
  "cancel-job": btn => cancelJob(btn, btn.dataset.job),
  "permission": btn => answerPermission(btn),
  "stop-agent": btn => stopRoom(btn, { agent: btn.dataset.agent }),
};

function copyMessage(btn, messages) {
  const msg = messages.find(m => String(m._seq) === btn.dataset.seq);
  if (msg) copyToClipboard(btn, String(msg.text || ""));
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest?.("[data-act]");
  if (btn && Object.hasOwn(CARD_ACTIONS, btn.dataset.act)) CARD_ACTIONS[btn.dataset.act](btn);
});

// Who sent a request: the MCP client's own name (see caller.py). Lines logged before callers
// were recorded have no `caller` at all and were always shown as Claude.
function callerName(ev) {
  if (!("caller" in ev)) return "Claude";
  return ev.caller?.name || t("mcpClient");
}

function callerKind(ev) {
  if (!("caller" in ev)) return "claude";
  return ["claude", "codex", "cursor", "antigravity"].includes(ev.caller?.kind) ? ev.caller.kind : "other";
}

// The mark next to a name: the app's logo, or a dot where there is none (the user, unknown
// clients) or where the colour says something else (errors, fallbacks).
function roleMark(cls, kind) {
  const logo = cls === "antigravity" ? "antigravity" : ((cls === "caller" || cls === "agent") && kind !== "other" ? kind : "");
  return logo ? `<span class="role-icon ${logo}" aria-hidden="true"></span>` : `<span class="role-dot ${cls}"></span>`;
}

// The agent an event was sent to or came from. Older events have no `agent`: all agy's.
const AGENTS = {
  agy: { name: "Antigravity", logo: "antigravity" },
  claude: { name: "Claude", logo: "claude" },
  codex: { name: "Codex", logo: "codex" },
};
function agentOf(ev) {
  const id = ev.agent || "agy";
  return AGENTS[id] || { name: String(id), logo: "other" };
}
function ta(key, name) { return t(key).replace("{a}", () => name); }  // text with an agent's name

function callerTip(ev) {
  const c = ev.caller;
  return c?.client ? `${c.client} ${c.version || ""}`.trim() : "";
}

function folderName(p) {
  if (!p) return "-";
  const parts = String(p).replace(/\\/g, "/").split("/").filter(Boolean);
  return parts[parts.length - 1] || p;
}

function fmtTime(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleTimeString(state.lang === "tr" ? "tr-TR" : "en-US", {
    hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false,
  });
}

function isErrorEvent(ev) {
  return ev.event === "error" || (ev.event === "response" && Boolean(ev.status) && ev.status !== "SUCCESS");
}

function countKPIs(eventsForStats) {
  let tokens = 0, cache = 0, errs = 0, cancelled = 0, elapsedSum = 0, elapsedN = 0;
  for (const ev of eventsForStats) {
    if (ev.event === "response") {
      if (typeof ev.tokens === "number") tokens += ev.tokens;
      if (typeof ev.cache_tokens === "number") cache += ev.cache_tokens;
      if (typeof ev.elapsed_s === "number") { elapsedSum += ev.elapsed_s; elapsedN += 1; }
    }
    if (isErrorEvent(ev)) errs += 1;
    else if (ev.event === "cancelled") cancelled += 1;
  }
  return { tokens, cache, errs, cancelled, elapsedSum, elapsedN };
}

// state.events holds only the selected conversation (loaded on demand), so the folder
// filter is applied server-side to the conversation list, not here.
function getFilteredEvents() {
  const q = state.search.trim().toLowerCase();
  return state.events.filter(ev => {
    if (state.kindFilter === "ERRORS" && !(isErrorEvent(ev) || ev.event === "cancelled")) return false;
    if (state.kindFilter === "FALLBACKS" && ev.event !== "fallback") return false;
    if (q) {
      const hay = `${ev.text || ""} ${ev.no_reply ? noReplyText(ev.no_reply) : ""} ${ev.folder || ""} ${ev.model || ""} ${ev.tool || ""} ${ev.conversation_id || ""}`.toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  });
}

// An MCP server also answers while the service is off (`service` is null until known).
function connectionState(online, service) {
  if (online === false) return "reconnecting";
  if (!online || service === null) return "connecting";
  return service ? "live" : "serviceOff";
}

function updateLabels() {
  // Browsers offer to translate by this; it must match the language actually shown.
  document.documentElement.lang = state.lang;
  updateTitle();
  const connection = connectionState(state.online, state.service);
  els.statusText.textContent = t(connection);
  els.statusPill.classList.toggle("offline", connection !== "live");
  els.statusPill.title = connection === "serviceOff" ? t("serviceOffHint") : "";
  if (els.offlineBar.textContent) els.offlineBar.textContent = t("offline");
  if (state.tab !== "stream") els.crumbText.textContent = t(state.tab === "room" ? "tabRoom" : "tabLogs");
  els.tabStreamLbl.textContent = t("tabStream");
  els.tabRoomLbl.textContent = t("tabRoom");
  els.tabLogsLbl.textContent = t("tabLogs");
  els.newRoomToggleBtn.textContent = t("newRoom");
  els.roomRenameBtn.textContent = t("roomRename");
  els.roomDeleteBtn.textContent = t("roomDelete");
  els.roomNameLbl.textContent = t("roomName");
  els.roomNameInput.placeholder = t("roomNamePh");
  els.roomFolderInput.placeholder = t("roomFolderPh");
  els.roomFolderLbl.textContent = t("roomFolder");
  roomSettingsSig = "";
  renderRoomSettings();
  els.createRoomBtn.textContent = t("create");
  els.roomSendBtn.textContent = t("send");
  els.roomStopBtn.textContent = t("stop");
  els.roomAgentsLbl.textContent = t("roomAgents");
  renderRoomMembers();
  renderRoomPicks();
  els.roomInput.placeholder = t("roomInputPh");
  els.sidebarTitle.textContent = t("conversations");
  const searchPh = t({ stream: "searchPh", room: "searchRoomPh", logs: "searchLogPh" }[state.tab]);
  els.searchInput.placeholder = searchPh;
  els.filterBtnLbl.textContent = t("filter");
  els.folderLbl.textContent = t("folder");
  els.kindLbl.textContent = t("eventType");
  els.resetFiltersBtn.textContent = t("reset");
  els.exportBtnLbl.textContent = t("exportMd");
  els.autoScrollBtn.textContent = state.autoScroll ? t("autoScrollOn") : t("autoScrollOff");
  els.langBtn.textContent = state.lang.toUpperCase();
  for (const [el, key] of [
    [els.toggleSidebarBtn, "menuTip"], [els.langBtn, "langTip"], [els.themeBtn, "themeTip"], [els.autoScrollBtn, "autoScrollTip"],
    [els.sidebarResizer, "resizerTip"],
  ]) { el.title = t(key); if (el !== els.autoScrollBtn) el.setAttribute("aria-label", t(key)); }
  els.autoScrollBtn.setAttribute("aria-pressed", String(state.autoScroll));
  els.searchInput.setAttribute("aria-label", searchPh);
  els.roomFeed.setAttribute("aria-label", t("tabRoom"));
  els.npmLogContent.setAttribute("aria-label", t("tabLogs"));
  els.roomTargetSeg.setAttribute("aria-label", t("roomTargets"));
  els.roomInput.setAttribute("aria-label", t("roomInputPh"));
  els.roomSelect.setAttribute("aria-label", t("tabRoom"));
  els.npmLogSelect.setAttribute("aria-label", t("tabLogs"));
  els.filterBtn.setAttribute("aria-label", t("filter"));
  els.exportBtn.setAttribute("aria-label", t("exportMd"));
  els.refreshLogBtn.textContent = t("refresh");
  if (els.copyLogBtn.dataset.label === undefined) els.copyLogBtn.textContent = t("copy");

  const curKind = state.kindFilter;
  setHtml(els.kindFilter, `
    <option value="ALL">${t("allKinds")}</option>
    <option value="ERRORS">${t("errorsOnly")}</option>
    <option value="FALLBACKS">${t("fallbacksOnly")}</option>
  `);
  els.kindFilter.value = curKind;

  const activeFilters = (state.folderFilter !== "ALL" ? 1 : 0) + (state.kindFilter !== "ALL" ? 1 : 0);
  els.filterCount.style.display = activeFilters ? "inline-flex" : "none";
  els.filterCount.textContent = String(activeFilters);
}

function renderFolderFilter() {
  const folders = state.convFolders;
  let html = `<option value="ALL">${t("allFolders")}</option>`;
  for (const f of folders) html += `<option value="${escHtml(f)}">${escHtml(f)}</option>`;
  setHtml(els.folderFilter, html);
  els.folderFilter.value = folders.includes(state.folderFilter) ? state.folderFilter : "ALL";
}

function renderKPIs(eventsForStats) {
  const sessionsCount = state.convTotal;
  const { tokens, cache, errs, cancelled, elapsedSum, elapsedN } = countKPIs(eventsForStats);
  const denom = tokens + cache;
  const cachePct = denom > 0 ? ((cache / denom) * 100).toFixed(1) : "0.0";
  const avgS = elapsedN > 0 ? (elapsedSum / elapsedN).toFixed(1) : "0.0";
  const msgSub = `${sessionsCount} ${t("sessions")}`;
  const gs = state.globalStats;
  const allTimeTok = gs ? ` · ${(gs.total_tokens || 0).toLocaleString(locale())} ${t("totalAll")}` : "";

  els.kpiGrid.innerHTML = `
    <div class="kpi">
      <div class="kpi-label">${t("kpiTokens")}</div>
      <div class="kpi-val">${tokens.toLocaleString(locale())}</div>
      <div class="kpi-sub">${cachePct}% ${t("kpiCache")}${escHtml(allTimeTok)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">${t("kpiMsgs")}</div>
      <div class="kpi-val">${eventsForStats.length}</div>
      <div class="kpi-sub">${escHtml(msgSub)}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">${t("kpiLatency")}</div>
      <div class="kpi-val">${avgS}s</div>
      <div class="kpi-sub">${state.runningJobsCount} ${t("kpiRunning")}</div>
    </div>
    <div class="kpi">
      <div class="kpi-label">${t("kpiErrors")}</div>
      <div class="kpi-val ${errs ? "err" : ""}">${errs}</div>
      <div class="kpi-sub">${cancelled} ${t("kpiCancelled")}</div>
    </div>
  `;
}

function fmtConvDate(iso) {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const sameDay = d.toDateString() === new Date().toDateString();
  return sameDay ? fmtTime(iso) : d.toLocaleDateString(locale(), {
    day: "2-digit", month: "short",
  });
}

function shortConvId(key) {
  return (key.startsWith("turn:") || key.startsWith("seq:")) ? t("newSession") : key.slice(0, 8);
}

// Sidebar: lightweight summaries only (title, folder, message count, date).
function renderSidebar() {
  els.sessionCount.textContent = String(state.convTotal);
  const parts = [];
  let selectedLabel = "";
  for (const g of state.convs) {
    const sel = state.selectedConv === g.key ? "selected" : "";
    const folder = folderName(g.folder);
    const shortId = shortConvId(g.key);
    if (sel) selectedLabel = `${folder} · ${shortId}`;
    const errBadge = g.errors ? ` <span class="badge err" style="height:16px;padding:0 5px">${g.errors}</span>` : "";
    parts.push(`
      <div class="conv-item ${sel}" data-conv="${escHtml(g.key)}" role="button" tabindex="0"${sel ? ' aria-current="true"' : ""}>
        <div class="conv-row">
          <span class="conv-name">${escHtml(folder)} · ${escHtml(shortId)}</span>
          <span class="conv-time">${g.count} · ${escHtml(fmtConvDate(g.last_ts))}${errBadge}</span>
        </div>
        <div class="conv-sub">${escHtml(g.preview || "-")}</div>
      </div>
    `);
  }
  if (state.convs.length < state.convTotal) {
    parts.push(`<div style="padding:8px"><button class="btn sm ghost" id="showMoreConvBtn" style="width:100%">${t("showMore")} (${state.convTotal - state.convs.length})</button></div>`);
  }
  if (!selectedLabel && state.selectedConv) selectedLabel = shortConvId(state.selectedConv);
  if (state.tab === "stream") els.crumbText.textContent = selectedLabel || t("conversations");
  patchList(els.convList, parts);
  els.convList.querySelectorAll(".conv-item").forEach(el => {
    el.onclick = () => {
      const isTop = !state.search.trim() && state.convs.length && state.convs[0].key === el.dataset.conv;
      selectConversation(el.dataset.conv, Boolean(isTop));
      if (state.tab !== "stream") switchTab("stream");
      setNavOpen(false);
    };
  });
  const moreBtn = document.getElementById("showMoreConvBtn");
  if (moreBtn) moreBtn.onclick = () => { state.convLimit += 10; refreshConversations(); };
}

function render() {
  updateLabels();
  renderFolderFilter();
  renderSidebar();

  if (state.loadingConv && !state.events.length) {
    renderKPIs([]);
    patchList(els.stream, [`<div class="empty"><p>${t("loadingConv")}</p></div>`]);
    return;
  }

  const completedTurns = new Set(
    state.events
      .filter(e => e.event === "response" || e.event === "error" || e.event === "cancelled")
      .map(e => e.turn_id).filter(Boolean)
  );

  const filtered = getFilteredEvents();
  renderKPIs(filtered);

  if (filtered.length === 0) {
    const why = state.loadError ? "notLoaded" : state.search.trim() || state.kindFilter !== "ALL" || state.folderFilter !== "ALL" ? "noMatches" : "";
    patchList(els.stream, [`<div class="empty">${why ? `<p>${t(why)}</p>` : `<h3>${t("emptyTitle")}</h3><p>${t("emptyBody")}</p>`}</div>`]);
    return;
  }

  const parts = [];
  for (const ev of filtered) {
    const isReq = ev.event === "request";
    const isFallback = ev.event === "fallback";
    const isCancel = ev.event === "cancelled";
    const isErr = isErrorEvent(ev);
    const agent = agentOf(ev);
    const cls = isReq ? "caller" : (isFallback ? "fallback" : ((isErr || isCancel) ? "error" : "agent"));
    const senderLabel = isReq ? escHtml(callerName(ev))
      : isFallback ? t("bridgeFallback")
      : escHtml(isCancel ? ta("agentCancelled", agent.name) : isErr ? ta("agentError", agent.name) : agent.name);

    const badges = [];
    if (ev.tool) badges.push(`<span class="badge">${escHtml(ev.tool)}</span>`);
    if (isReq) {
      if (ev.caller_model) badges.push(`<span class="badge">${escHtml(ev.caller_model)}</span>`);
      const model = ev.model && ev.model !== "default" && ev.model !== "varsayılan" ? ev.model : "";
      const target = ev.agent && ev.agent !== "agy" ? [agent.name, model].filter(Boolean).join(" · ") : model;
      if (target) badges.push(`<span class="badge" title="${escHtml(t("targetTip"))}">${t("target")}: ${escHtml(target)}</span>`);
      if (ev.effort) badges.push(`<span class="badge" title="${escHtml(t("effortTip"))}">${escHtml(t("settingNames").effort)}: ${escHtml(ev.effort)}</span>`);
    } else if (ev.model) {
      badges.push(`<span class="badge">${escHtml(ev.model)}</span>`);
    }
    if (ev.status) badges.push(`<span class="badge ${ev.status === "SUCCESS" ? "ok" : "err"}">${escHtml(ev.status)}</span>`);
    if (typeof ev.elapsed_s === "number") badges.push(`<span class="badge">${ev.elapsed_s.toFixed(1)}s</span>`);
    if (typeof ev.tokens === "number") badges.push(`<span class="badge">${ev.tokens.toLocaleString(locale())} tok</span>`);
    if (typeof ev.steps === "number" && ev.steps > 0) badges.push(`<span class="badge">${ev.steps} ${t("stepsDone")}</span>`);
    if (ev.conversation_id) {
      badges.push(`<span class="badge clickable" title="${escHtml(t("copyIdTip"))}" data-act="copy-id" role="button" tabindex="0" data-id="${escHtml(ev.conversation_id)}">${escHtml(ev.conversation_id.slice(0, 8))}</span>`);
    }

    if (ev.refused) badges.push(`<span class="badge" title="${escHtml(`${t("refusedTip")} ${ev.refused}`)}">${escHtml(t("refused"))}</span>`);

    const rawText = ev.no_reply ? noReplyText(ev.no_reply) : String(ev.text || "");
    const isLong = rawText.length > 1400;
    const isCollapsed = isLong && state.collapsedCards.has(ev._seq);
    const collapseCls = isCollapsed ? "collapsed" : "";
    const collapseBtn = isLong
      ? `<button class="btn sm ghost" style="height:24px;padding:0 7px" data-act="collapse" data-seq="${escHtml(ev._seq)}">${isCollapsed ? t("expand") : t("collapse")}</button>`
      : "";

    const alignCls = isReq ? `msg-caller from-${callerKind(ev)}` : (isFallback ? "msg-bridge" : "msg-agy");
    parts.push(`
      <article class="card ${alignCls}">
        <div class="card-head" translate="no">
          <span class="role"${isReq ? ` title="${escHtml(callerTip(ev))}"` : ""}>${roleMark(cls, isReq ? callerKind(ev) : agent.logo)}${senderLabel}</span>
          ${badges.join("")}
          <span class="card-actions">
            ${collapseBtn}
            <button class="btn sm ghost" style="height:24px;padding:0 7px" data-act="copy-event" data-seq="${escHtml(ev._seq)}">${t("copy")}</button>
            <span class="time">${escHtml(fmtTime(ev.ts))}</span>
          </span>
        </div>
        <div class="card-body ${collapseCls}">${cachedMarkdown(ev, rawText)}</div>${filesHtml(ev.files)}
      </article>
    `);

    if (isReq && ev.turn_id && !completedTurns.has(ev.turn_id)) {
      if (isNoReply(ev)) {
        // No bridge process is running this call any more, yet no reply was recorded.
        parts.push(`
          <article class="card">
            <div class="card-body" style="color:var(--muted)">${t("noReply")}</div>
          </article>
        `);
        continue;
      }
      const cancelBtn = ev.job_id
        ? `<button class="btn sm destructive" data-act="cancel-job" data-job="${escHtml(ev.job_id)}">${t("cancelJob")}</button>`
        : "";
      parts.push(`
        <article class="card pending" data-pending-ts="${escHtml(ev.ts)}" data-turn="${escHtml(ev.turn_id)}">
          <div class="card-head" translate="no">
            <span class="spinner"></span>
            <span class="role">${escHtml(ta("working", agent.name))}</span>
            <span class="badge pending-elapsed">0s</span>
            <span class="badge pending-signal" style="display:none"></span>
            <span class="card-actions">${cancelBtn}</span>
          </div>
          <div class="card-body pending-step" translate="no" style="color:var(--muted)">${t("waiting")}</div>
        </article>
      `);
    }
  }

  const changed = patchList(els.stream, parts);
  updatePendingTimers();
  if (changed && state.autoScroll && !hasSelectionIn(els.stream)) els.contentScroll.scrollTop = els.contentScroll.scrollHeight;
}

function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60), s = sec % 60;
  return m < 60 ? `${m}m ${s}s` : `${Math.floor(m / 60)}h ${m % 60}m`;
}

// A pending request counts as "no reply" only when no bridge process reports it running:
// never seen running and older than 15s, or gone from the live list for 6s (grace period
// for the reply line to reach the viewer after the run ends).
function isNoReply(ev) {
  if (!state.live.available || !state.live.fetchedAt || state.live.byTurn.has(ev.turn_id)) return false;
  const seenAt = state.liveSeen.get(ev.turn_id);
  if (seenAt !== undefined) return Date.now() - seenAt > 6000;
  return (Date.now() - new Date(ev.ts).getTime()) / 1000 > 15;
}

function updatePendingTimers() {
  // A pending card whose run has ended without a reply: switch it to the "no reply" card.
  for (const card of document.querySelectorAll(".card.pending")) {
    if (isNoReply({ turn_id: card.dataset.turn, ts: card.dataset.pendingTs })) { render(); return; }
  }
  const sinceFetch = state.live.fetchedAt ? (Date.now() - state.live.fetchedAt) / 1000 : 0;
  document.querySelectorAll(".card.pending").forEach(card => {
    const t0 = new Date(card.dataset.pendingTs).getTime();
    if (!isNaN(t0)) {
      const el = card.querySelector(".pending-elapsed");
      if (el) el.textContent = fmtDur((Date.now() - t0) / 1000);
    }
    const run = state.live.byTurn.get(card.dataset.turn);
    const sig = card.querySelector(".pending-signal");
    const stepEl = card.querySelector(".pending-step");
    if (!run || !sig || !stepEl) return;
    const idle = run.idle_s + sinceFetch;
    const limit = run.watchdog_idle_s || 0;
    sig.style.display = "";
    sig.textContent = `${t("lastSignal")}: ${fmtDur(idle)} ${t("ago")}`;
    // Amber once half of the watchdog window has passed in silence (e.g. long thinking).
    sig.classList.toggle("err", Boolean(limit) && idle > limit / 2);
    const note = limit ? ` · ${t("watchdogNote").replace("{m}", Math.round(limit / 60))}` : "";
    stepEl.textContent = `${run.current || t("waiting")} · ${run.steps} ${t("stepsDone")}${note}`;
  });
}
setInterval(updatePendingTimers, 1000);

async function pollLive() {
  try {
    const r = await fetch("/api/live");
    if (!r.ok) return;
    const data = await r.json();
    const before = [...state.live.byTurn.keys()].sort().join(",");
    state.live = {
      available: Boolean(data.available),
      byTurn: new Map((data.runs || []).map(x => [x.turn_id, x])),
      fetchedAt: Date.now(),
    };
    if (state.service !== data.service) {
      state.service = data.service;
      updateLabels();
    }
    for (const id of state.live.byTurn.keys()) state.liveSeen.set(id, state.live.fetchedAt);
    if (state.liveSeen.size > 500) state.liveSeen = new Map([...state.liveSeen].slice(-200));
    // The set of running calls changed (compare ids, not counts: one may end as another starts).
    if ([...state.live.byTurn.keys()].sort().join(",") !== before) render();
    else updatePendingTimers();
  } catch (_) {}
}
setInterval(pollLive, 3000);

// Folder permission requests from any bridge. Drawn only when the set changes, so a click
// never lands on a button that was just replaced.
let permissionSig = "";
let permissionCount = 0;
function updateTitle() {
  document.title = (permissionCount ? `(${permissionCount}) ` : "") + `Parlens · ${t("pageTitle")}`;
}
let permissionDrawnAt = 0;
async function pollPermissions() {
  let requests;
  try {
    const r = await fetch("/api/permissions");
    if (!r.ok) return;
    requests = (await r.json()).requests || [];
  } catch (_) { return; }
  const sig = state.lang + requests.map(q => q.id).join(",");
  if (sig === permissionSig) return;
  permissionSig = sig;
  permissionDrawnAt = Date.now();
  permissionCount = requests.length;
  updateTitle();
  const html = requests.map(q => `
    <div class="perm">
      <div class="perm-text">
        <span class="role from-${callerKind(q)}">${roleMark("caller", callerKind(q))}${escHtml(callerName(q))}</span>
        ${escHtml(t("permAsk"))}
        <code>${escHtml(q.folder)}</code>
        <div class="perm-note">${escHtml(t("permNote"))}</div>
      </div>
      <div class="perm-actions">
        <button class="btn sm primary" data-act="permission" data-id="${escHtml(q.id)}" data-decision="session">${escHtml(t("permSession"))}</button>
        ${q.can_save ? `<button class="btn sm" data-act="permission" data-id="${escHtml(q.id)}" data-decision="always">${escHtml(t("permAlways"))}</button>` : ""}
        <button class="btn sm destructive" data-act="permission" data-id="${escHtml(q.id)}" data-decision="deny">${escHtml(t("permDeny"))}</button>
      </div>
    </div>`).join("");
  els.permissionBar.innerHTML = html;
}
setInterval(pollPermissions, 2000);
pollPermissions();

async function answerPermission(btn) {
  // A card just moved into this place: this click was meant for the one before it.
  if (Date.now() - permissionDrawnAt < 500) return;
  const box = btn.closest(".perm");
  box.querySelectorAll("button").forEach(b => { b.disabled = true; });
  const { error, code } = await post(`/api/permissions/${encodeURIComponent(btn.dataset.id)}`, { decision: btn.dataset.decision });
  if (error && code !== "permission_gone") {
    box.querySelector(".perm-note").textContent = error;
    box.querySelectorAll("button").forEach(b => { b.disabled = false; });
    return;
  }
  permissionSig = "";
  pollPermissions();
}

async function pollJobs() {
  try {
    const r = await fetch("/api/jobs");
    if (!r.ok) return;
    const jobs = await r.json();
    const running = jobs.filter(j => j.status === "RUNNING").length;
    if (running !== state.runningJobsCount) {
      state.runningJobsCount = running;
      render();
    }
  } catch (_) {}
}
setInterval(pollJobs, 3000);

function visibleLogText() {
  const q = state.find.logs.trim().toLowerCase();
  return q ? state.logText.split("\n").filter(l => l.toLowerCase().includes(q)).join("\n") : state.logText;
}
function renderNpmLog() {
  els.npmLogContent.textContent = !state.npmLogs.length ? t("noLogs") : visibleLogText() || (state.logText ? t("noMatches") : "");
}

async function loadNpmLogs() {
  try {
    const r = await fetch("/api/npm-logs");
    if (!r.ok) throw new Error();
    state.npmLogs = await r.json();
    if (!state.npmLogs.length) {
      state.logText = "";
      els.npmLogSelect.innerHTML = `<option value="">${t("noLogs")}</option>`;
      renderNpmLog();
      return;
    }
    if (!state.selectedLog || !state.npmLogs.some(l => l.name === state.selectedLog)) {
      state.selectedLog = state.npmLogs[0].name;
    }
    els.npmLogSelect.innerHTML = state.npmLogs.map(l =>
      `<option value="${escHtml(l.name)}">${escHtml(l.name)} (${(l.size / 1024).toFixed(1)} KB)</option>`
    ).join("");
    els.npmLogSelect.value = state.selectedLog;
    await fetchSelectedNpmLog();
  } catch (_) { if (!state.logText) els.npmLogContent.textContent = t("notLoaded"); }
}

async function fetchSelectedNpmLog() {
  const name = state.selectedLog;
  if (!name) return;
  try {
    const r = await fetch(`/api/npm-logs/${encodeURIComponent(name)}`);
    if (!r.ok) throw new Error();
    const text = await r.text();
    if (state.selectedLog !== name) return;  // another one was chosen meanwhile
    state.logText = text;
    renderNpmLog();
    els.npmLogContent.scrollTop = els.npmLogContent.scrollHeight;
  } catch (_) {
    state.logText = "";
    els.npmLogContent.textContent = t("notLoaded");
  }
}

function switchTab(tab) {
  state.tab = tab;
  for (const [btn, name] of [[els.tabStream, "stream"], [els.tabRoom, "room"], [els.tabLogs, "logs"]]) {
    if (tab === name) btn.setAttribute("aria-current", "page"); else btn.removeAttribute("aria-current");
  }
  els.tabStream.classList.toggle("active", tab === "stream");
  els.tabRoom.classList.toggle("active", tab === "room");
  els.tabLogs.classList.toggle("active", tab === "logs");
  els.streamSection.style.display = tab === "stream" ? "block" : "none";
  els.roomSection.classList.toggle("active", tab === "room");
  els.contentScroll.classList.toggle("fill", tab !== "stream");
  els.logsSection.classList.toggle("active", tab === "logs");
  els.filterWrap.style.display = tab === "stream" ? "" : "none";
  setFilterOpen(false);
  els.searchInput.value = tab === "stream" ? state.search : state.find[tab];
  updateLabels();
  if (tab === "logs") {
    loadNpmLogs();
  } else if (tab === "room") {
    loadRooms();
  } else {
    render();
  }
}

// --- Room settings bar (per-agent model, effort, mode) ------------------------

const AGY_LEVEL_RE = /^(.+)-(none|low|medium|high|xhigh|max)$/;
const LEVEL_ORDER = ["none", "low", "medium", "high", "xhigh", "max"];

function agyBase(model) {
  const m = AGY_LEVEL_RE.exec(String(model || ""));
  return m ? m[1] : String(model || "");
}

function pickLevel(levels, wanted) {
  if (!levels.length) return null;
  if (levels.includes(wanted)) return wanted;
  if (levels.includes("medium")) return "medium";
  return levels[Math.floor(levels.length / 2)];
}

function optionTags(items, current) {
  // items: [{value, label, disabled}]; the current value is kept even if the list lost it.
  const list = items.slice();
  if (current && !list.some(i => i.value === current)) list.unshift({ value: current, label: current });
  return list.map(i =>
    `<option value="${escHtml(i.value)}"${i.value === current ? " selected" : ""}${i.disabled ? " disabled" : ""}>${escHtml(i.label)}</option>`
  ).join("");
}

async function loadRoomOptions(refresh = false) {
  if (state.roomOptionsLoading) return;
  if (state.roomOptions && !refresh) return;
  state.roomOptionsLoading = true;
  roomSettingsSig = "";
  renderRoomSettings();
  try {
    const r = await fetch(refresh ? "/api/room-options?refresh=1" : "/api/room-options");
    if (r.ok) state.roomOptions = await r.json();
  } catch (_) {
  } finally {
    state.roomOptionsLoading = false;
    roomSettingsSig = "";
    renderRoomSettings();
  }
}

// The members of the open room, and what the server says about every agent it knows.
function roomMembers() { return (state.roomMeta && state.roomMeta.members) || []; }
function agentName(id) { return (AGENTS[id] || { name: String(id) }).name; }
function agentMark(id) { return roleMark("agent", (AGENTS[id] || { logo: "other" }).logo); }
function agentCard(id) { return id === "agy" ? "msg-agy" : `msg-caller from-${id}`; }
function agentInstalled(id) { return ((state.roomCaps.agents || []).find(a => a.id === id) || {}).installed !== false; }
function agentWarning(id) {
  if (agentInstalled(id)) return "";
  return id === "claude" ? t("roomClaudeDesktop") : ta("roomNoCli", agentName(id));
}

// Who is in the room (with ways to change that), and the buttons that choose who a message is for.
let roomMembersSig = "";
function renderRoomMembers() {
  const members = roomMembers();
  const others = (state.roomCaps.agents || []).filter(a => !members.includes(a.id) && (a.installed || a.id === "claude"));
  if (state.roomTarget !== "all" && state.roomTarget !== "none" && !members.includes(state.roomTarget)) {
    state.roomTarget = members[0] || "";
  }
  const typed = typedTargets(els.roomInput.value);
  const goesTo = typed && state.roomTarget !== "none" ? typed : null;
  const active = (id) => goesTo ? goesTo.includes(id) : id === state.roomTarget;
  const sig = JSON.stringify([state.lang, state.selectedRoom, members, state.roomCaps.agents, state.roomTarget, typed]);
  if (sig === roomMembersSig) return;
  roomMembersSig = sig;
  if (!members.length) {
    setHtml(els.roomMembers, "");
    setHtml(els.roomTargetSeg, "");
    els.roomHint.textContent = "";
    return;
  }
  setHtml(els.roomMembers, members.map(id => {
    const warning = agentWarning(id);
    return `<span class="member">${agentMark(id)}${escHtml(agentName(id))}` +
      (warning ? `<span class="warn" role="img" title="${escHtml(warning)}" aria-label="${escHtml(warning)}">⚠</span>` : "") +
      (members.length > 2 ? `<button class="leave" data-agent="${escHtml(id)}" title="${escHtml(ta("roomLeave", agentName(id)))}" aria-label="${escHtml(ta("roomLeave", agentName(id)))}">×</button>` : "") +
      `</span>`;
  }).join("") + others.map(a =>
    `<button class="member join" data-agent="${escHtml(a.id)}" title="${escHtml(ta("roomJoin", agentName(a.id)))}">+ ${escHtml(agentName(a.id))}</button>`
  ).join(""));
  els.roomMembers.querySelectorAll("button").forEach(b => {
    b.onclick = () => changeRoomMember(b.dataset.agent, b.classList.contains("join"));
  });
  const targets = [...members.map(id => [id, `@${id}`]), ["all", "@all"], ["none", t("roomNote")]];
  setHtml(els.roomTargetSeg, targets.map(([id, label]) =>
    `<button data-target="${escHtml(id)}" aria-pressed="${active(id)}" class="${active(id) ? "active" : ""}">${escHtml(label)}</button>`
  ).join(""));
  els.roomTargetSeg.querySelectorAll("button").forEach(b => {
    b.onclick = () => { state.roomTarget = b.dataset.target; renderRoomMembers(); };
  });
  const absent = (goesTo || []).filter(id => id !== "all" && !members.includes(id));
  els.roomHint.textContent = absent.length ? ta("roomAbsent", absent.map(agentName).join(", "))
    : goesTo ? ta("roomTyped", goesTo.map(id => id === "all" ? "@all" : agentName(id)).join(", "))
    : typed ? t("roomTypedNote")
    : ta("roomHint", members.map(agentName).join(", "));
}

// The agents (or ["all"]) named with @ in a message; null if there are none. The same rules as
// resolve_targets in room.py, which decides: this only shows it while the user types.
const MENTION_RE = /(?<![\p{L}\p{N}_])@(all|herkes|both|ikisi|agy|antigravity|gemini|claude|codex)(?![\p{L}\p{N}_'’]|[.-][\p{L}\p{N}_])/giu;
function typedTargets(text) {
  const names = [...text.matchAll(MENTION_RE)].map(m => m[1].toLowerCase());
  if (!names.length) return null;
  if (names.some(n => ["all", "herkes", "both", "ikisi"].includes(n))) return ["all"];
  return [...new Set(names.map(n => n === "antigravity" || n === "gemini" ? "agy" : n))];
}
els.roomInput.addEventListener("input", () => renderRoomMembers());

async function changeRoomMember(agent, member) {
  const room = state.selectedRoom;
  if (!room) return;
  const { error } = await post(roomPath(room, "members"), { agent, member });
  if (error) notify(error);
  await loadRoomMessages();
  renderRoomFeed(true);
}

// The agents for a new room: the installed ones of the usual two, unless the user chooses others.
function renderRoomPicks() {
  const agents = state.roomCaps.agents || [];
  if (!state.roomPicks && agents.length) {
    const usable = agents.filter(a => a.installed).map(a => a.id);
    const usual = usable.filter(id => id === "agy" || id === "claude");
    state.roomPicks = new Set(usual.length >= 2 ? usual : usable.slice(0, 2));
  }
  const picks = state.roomPicks || new Set();
  setHtml(els.roomAgentPicks, agents.map(a => {
    const can = a.installed || a.id === "claude";
    const note = a.installed ? "" : ` (${t("roomNotInstalled")})`;
    return `<button type="button" class="member pick" data-agent="${escHtml(a.id)}" aria-pressed="${picks.has(a.id)}"` +
      `${can ? "" : " disabled"} title="${escHtml(agentWarning(a.id))}">${agentMark(a.id)}${escHtml(agentName(a.id) + note)}</button>`;
  }).join("") + (picks.size < 2 ? `<span class="note">${escHtml(t("roomAgentsMin"))}</span>` : ""));
  els.createRoomBtn.disabled = picks.size < 2;
  els.roomAgentPicks.querySelectorAll("button").forEach(b => {
    b.onclick = () => {
      if (!picks.delete(b.dataset.agent)) picks.add(b.dataset.agent);
      renderRoomPicks();
    };
  });
}

let roomSettingsSig = "";
function renderRoomSettings() {
  const box = els.roomSettings;
  if (!box) return;
  const meta = state.roomMeta;
  const opts = state.roomOptions;
  const sig = JSON.stringify([state.lang, meta && meta.room_id, meta && meta.agents, !!opts, state.roomOptionsLoading]);
  if (sig === roomSettingsSig) return;
  // Don't rebuild while the user has a menu open.
  if (box.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
  roomSettingsSig = sig;
  if (!meta || !meta.agents) { box.style.display = "none"; box.innerHTML = ""; return; }
  box.style.display = "flex";
  const reload = `<button class="btn sm ghost" id="roomOptsRefresh" title="${escHtml(t("roomRefreshModels"))}" aria-label="${escHtml(t("roomRefreshModels"))}" style="height:26px;padding:0 7px">↻</button>`;
  if (!opts) {
    const loading = state.roomOptionsLoading;
    box.innerHTML = `<span class="rs-hint" style="margin-left:0">${escHtml(t(loading ? "roomSettingsLoading" : "roomOptionsFailed"))}</span>${loading ? "" : reload}`;
    if (!loading) document.getElementById("roomOptsRefresh").onclick = () => loadRoomOptions(true);
    return;
  }
  const modeLabels = t("roomModeLabels");
  const modeItems = (opts.modes || []).map(m => ({ value: m, label: (modeLabels && modeLabels[m]) || m }));

  const agySelects = (cur) => {
    const fams = (opts.agy && opts.agy.families) || [];
    const base = agyBase(cur.model);
    const fam = fams.find(f => f.base === base);
    const levels = fam ? fam.levels : [];
    const level = levels.length ? (cur.effort || pickLevel(levels, null)) : "";
    return {
      model: optionTags(fams.map(f => ({
        value: f.base, label: f.blocked ? `${f.label} (${t("roomModelBlocked")})` : f.label, disabled: f.blocked,
      })), base),
      effort: levels.length ? optionTags(levels.map(l => ({ value: l, label: l })), level) : `<option>—</option>`,
      noModel: !(opts.agy && opts.agy.available), noEffort: !levels.length, noMode: false,
    };
  };
  const otherSelects = (id, cur) => {
    const o = opts[id] || {};
    const models = (o.models || []).map(m => ({ value: m, label: m }));
    // Claude always has a model here; another agent may run its own default one.
    if (id !== "claude") models.unshift({ value: "", label: t("roomModelDefault") });
    return {
      model: optionTags(models, cur.model || ""),
      effort: optionTags((o.efforts || []).map(e => ({ value: e, label: e })), cur.effort || ""),
      noModel: !o.available, noEffort: !o.available, noMode: !o.available,
    };
  };
  const rows = roomMembers().map(id => {
    const cur = meta.agents[id] || {};
    const sel = id === "agy" ? agySelects(cur) : otherSelects(id, cur);
    const tip = sel.noModel ? ` title="${escHtml(id === "claude" ? t("roomSettingsDesktop") : agentWarning(id))}"` : "";
    const box = (field, items, off) => `<select class="select" data-agent="${escHtml(id)}" data-field="${field}"` +
      ` aria-label="${escHtml(agentName(id))}: ${field}"${off ? ` disabled${tip}` : ""}>${items}</select>`;
    return `<span class="rs-agent">
      <span class="rs-name">${agentMark(id)}${escHtml(agentName(id))}</span>
      ${box("model", sel.model, sel.noModel)}${box("effort", sel.effort, sel.noEffort)}${box("mode", optionTags(modeItems, cur.mode), sel.noMode)}
    </span>`;
  });

  keepFocus(box, () => {
    box.innerHTML = `${rows.join("")}${reload}<span class="rs-hint">${escHtml(t("roomSettingsHint"))}</span>`;
  });
  box.querySelectorAll("select[data-agent]").forEach(sel => { sel.onchange = () => onRoomSettingChange(sel); });
  const rb = document.getElementById("roomOptsRefresh");
  if (rb) rb.onclick = () => loadRoomOptions(true);
}

async function onRoomSettingChange(sel) {
  const meta = state.roomMeta;
  if (!meta) return;
  const agent = sel.dataset.agent;
  const field = sel.dataset.field;
  const body = { agent };
  if (agent === "agy" && (field === "model" || field === "effort")) {
    const fams = (state.roomOptions && state.roomOptions.agy && state.roomOptions.agy.families) || [];
    const cur = meta.agents.agy || {};
    const base = field === "model" ? sel.value : agyBase(cur.model);
    const fam = fams.find(f => f.base === base);
    const levels = fam ? fam.levels : [];
    const level = field === "effort" ? sel.value : pickLevel(levels, cur.effort);
    body.model = level ? `${base}-${level}` : base;
  } else {
    body[field] = sel.value;
  }
  sel.blur();  // the bar is not redrawn while one of its menus has the focus
  const { error } = await post(roomPath(meta.room_id, "settings"), body);
  roomSettingsSig = "";
  await loadRoomMessages();
  renderRoomFeed(true);
  if (error) notify(error);
  else if (document.activeElement === document.body) {
    els.roomSettings.querySelector(`select[data-agent="${agent}"][data-field="${field}"]`)?.focus();
  }
}

// A bridge's fallback viewer has no rooms (they run in the Parlens service).
function setRoomsAvailable(on) {
  state.roomsAvailable = on;
  const composer = document.querySelector("#roomSection .composer");
  if (composer) composer.style.display = on ? "" : "none";
  els.newRoomToggleBtn.disabled = !on;
  els.roomMembers.style.display = on ? "" : "none";
  if (!on) openRoomForm(false);
}
function openRoomForm(open) {
  els.newRoomForm.classList.toggle("open", open);
  els.newRoomToggleBtn.setAttribute("aria-expanded", String(open));
}

// Instead of the messages, when the rooms can't be shown.
function roomFeedError(error) {
  roomFeedSig = "";
  patchList(els.roomFeed, [`<div class="empty"><h3>${t("tabRoom")}</h3><p style="overflow-wrap:anywhere">${escHtml(error)}</p></div>`]);
}

async function loadRooms() {
  loadRoomOptions();
  try {
    const r = await fetch("/api/rooms");
    if (!r.ok) {
      roomFeedError(errorText(await r.json(), r.status));
      return;
    }
    const data = await r.json();
    state.roomCaps = data.capabilities || state.roomCaps;
    state.rooms = data.rooms || [];
    setRoomsAvailable(data.rooms_available !== false);
    renderRoomPicks();
    if (!els.roomFolderInput.value && state.roomCaps.allowed_roots?.length) {
      els.roomFolderInput.value = state.roomCaps.allowed_roots[0];
    }
    if (!state.rooms.length) {
      els.roomSelect.innerHTML = `<option value="">—</option>`;
      state.selectedRoom = null;
      state.roomMessages = [];
      state.roomMeta = null;
      renderRoomMembers();
      renderRoomSettings();
      renderRoomFeed();
      return;
    }
    if (!state.selectedRoom || !state.rooms.some(rm => rm.room_id === state.selectedRoom)) {
      state.selectedRoom = state.rooms[0].room_id;
    }
    els.roomSelect.innerHTML = state.rooms.map(rm =>
      `<option value="${escHtml(rm.room_id)}">${escHtml(rm.name)} (${escHtml(folderName(rm.folder))})</option>`
    ).join("");
    els.roomSelect.value = state.selectedRoom;
    await loadRoomMessages();
  } catch (_) { if (!state.roomMessages.length) roomFeedError(t("notReached")); }
}

async function loadRoomMessages() {
  const room = state.selectedRoom;
  if (!room) return;
  try {
    // Only what is new since the last poll; everything when another room was opened.
    const known = state.roomMeta && state.roomMeta.room_id === room ? state.roomMessages : [];
    const since = known.length ? known[known.length - 1]._seq : 0;
    const r = await fetch(`/api/rooms/${encodeURIComponent(room)}/messages?since_seq=${since}`);
    if (r.status === 404 && state.selectedRoom === room) {  // deleted, maybe in another window
      state.selectedRoom = null;
      loadRooms();
      return;
    }
    if (!r.ok) {
      if (state.selectedRoom === room) roomFeedError(errorText(await r.json(), r.status));
      return;
    }
    const data = await r.json();
    if (state.selectedRoom !== room) return;  // another room was opened meanwhile
    const have = state.roomMeta && state.roomMeta.room_id === room ? state.roomMessages : [];
    const last = have.length ? have[have.length - 1]._seq : 0;  // a parallel poll may have been faster
    if (since > last) return;
    state.roomMessages = have.concat((data.messages || []).filter(m => m._seq > last));
    state.roomBusy = (data.room && data.room.busy) || {};
    state.roomMeta = data.room || null;
    renderRoomMembers();
    renderRoomSettings();
    renderRoomFeed();
    updateRoomLive();
  } catch (_) {}
}

let roomFeedSig = "";
function roomFeedSignature() {
  const last = state.roomMessages[state.roomMessages.length - 1];
  return [
    state.selectedRoom, state.lang, state.roomMessages.length, state.roomsAvailable ? 1 : 0,
    last ? last._seq : 0, JSON.stringify(state.roomBusy),
    JSON.stringify((state.roomMeta && state.roomMeta.queued) || {}), state.find.room,
  ].join("|");
}

function renderRoomFeed(forceScroll = false) {
  // Polling runs every 1.5s: only touch the DOM when something actually changed,
  // otherwise text selection and the user's scroll position would be destroyed.
  const sig = roomFeedSignature();
  if (!forceScroll && sig === roomFeedSig) return;
  roomFeedSig = sig;
  const feed = els.roomFeed;
  const wasNearBottom = feed.scrollHeight - feed.scrollTop - feed.clientHeight < 80;
  const prevScrollTop = feed.scrollTop;
  renderRoomFeedDom();
  if (forceScroll || (wasNearBottom && !hasSelectionIn(feed))) feed.scrollTop = feed.scrollHeight;
  else feed.scrollTop = prevScrollTop;
}

// A note of the room itself, in the viewer's language where it has one for it.
function roomNoteText(m) {
  if (m.no_reply) return noReplyText(m.no_reply);
  if (m.agent && typeof m.member === "boolean") return ta(m.member ? "roomJoined" : "roomLeft", agentName(m.agent));
  if (m.agent && m.absent) return ta("roomAbsent", agentName(m.agent));
  if (m.agent && m.settings) {
    return ta("roomSettingsNote", agentName(m.agent)).replace("{s}", () => Object.entries(m.settings).map(([k, v]) => `${t("settingNames")[k] || k} ${(k === "mode" && t("roomModeLabels")[v]) || v || t("roomModelDefault")}`).join(", "));
  }
  if (m.waiting_desktop) return t("roomWaitingDesktop");
  if (m.agent && m.failed) {
    return ta("roomFailed", agentName(m.agent)).replace("{r}", () => m.reason) + (m.partial_above ? ` ${t("roomPartialAbove")}` : "");
  }
  return m.text;
}

function roomSender(m) {
  if (m.sender === "system") return "Parlens";
  if (m.sender === "guest") return callerName({ caller: m });
  return !m.sender || m.sender === "user" ? t("you") : agentName(m.sender === "antigravity" ? "agy" : m.sender);
}
function visibleRoomMessages() {
  const q = state.find.room.trim().toLowerCase();
  if (!q) return state.roomMessages;
  return state.roomMessages.filter(m => `${roomSender(m)} ${m.sender === "system" ? roomNoteText(m) : m.text || ""} ${m.model || ""}`.toLowerCase().includes(q));
}

function renderRoomFeedDom() {
  const working = Object.keys(state.roomBusy).filter(id => state.roomBusy[id]);
  const anyBusy = working.length > 0;
  els.roomStopBtn.style.display = anyBusy ? "inline-flex" : "none";
  els.roomStopBtn.textContent = t(working.length > 1 ? "stopAll" : "stop");
  for (const btn of [els.roomRenameBtn, els.roomDeleteBtn]) btn.style.display = state.selectedRoom ? "" : "none";
  els.roomFolder.textContent = (state.selectedRoom && state.roomMeta && state.roomMeta.folder) || "";
  if (!state.selectedRoom || (!state.roomMessages.length && !anyBusy)) {
    const msg = state.roomsAvailable === false ? t("roomServiceDown") : t(state.selectedRoom ? "roomReady" : "roomEmpty");
    patchList(els.roomFeed, [`<div class="empty"><h3>${t("tabRoom")}</h3><p>${escHtml(msg)}</p></div>`]);
    return;
  }
  const parts = [];
  const messages = visibleRoomMessages();
  if (!messages.length && state.roomMessages.length) parts.push(`<div class="empty"><p>${t("noMatches")}</p></div>`);
  for (const m of messages) {
    const sender = m.sender || "user";
    if (sender === "system") {
      parts.push(`
        <article class="card msg-bridge">
          <div class="card-body" style="padding:8px 12px;font-size:12px;color:var(--muted)">${cachedMarkdown(m, roomNoteText(m))}</div>${filesHtml(m.files)}
        </article>
      `);
      continue;
    }
    const guest = sender === "guest";  // an MCP client other than Claude, e.g. Codex
    const agent = sender === "antigravity" ? "agy" : sender;  // unless it is the user or a guest
    const kind = guest ? callerKind({ caller: m }) : "";
    const alignCls = sender === "user" ? "msg-user" : (guest ? `msg-caller from-${kind}` : agentCard(agent));
    const mark = sender === "user" ? roleMark("user") : (guest ? roleMark("caller", kind) : agentMark(agent));
    const label = escHtml(roomSender(m));
    const badges = [];
    if (guest) badges.push(`<span class="badge" title="${escHtml(t("roomGuestTip"))}">${escHtml(t("roomGuest"))}</span>`);
    if (sender === "user" && state.roomMeta && state.roomMeta.queued) {
      const q = state.roomMeta.queued;
      const who = Object.keys(q).filter(a => (q[a] || []).includes(m.id)).map(agentName);
      const to = Array.isArray(m.targets) ? m.targets.map(agentName).join(", ") || t("roomNote") : "";
      if (to) badges.push(`<span class="badge">${m.targets.length ? "→ " : ""}${escHtml(to)}</span>`);
      if (who.length) badges.push(`<span class="badge wait" title="${escHtml(t("roomQueuedTip"))}">⏳ ${escHtml(t("roomQueued"))} ${escHtml(who.join(", "))}</span>`);
    }
    if (m.model) badges.push(`<span class="badge">${escHtml(m.model)}</span>`);
    if (m.partial) badges.push(`<span class="badge err" title="${escHtml(t("roomPartialTip"))}">${escHtml(t("roomPartial"))}</span>`);
    if (typeof m.elapsed_s === "number") badges.push(`<span class="badge">${m.elapsed_s.toFixed(1)}s</span>`);
    parts.push(`
      <article class="card ${alignCls}">
        <div class="card-head" translate="no">
          <span class="role">${mark}${label}</span>
          ${badges.join("")}
          <span class="card-actions">
            <button class="btn sm ghost" style="height:24px;padding:0 7px" data-act="copy-room" data-seq="${escHtml(m._seq)}">${t("copy")}</button>
            <span class="time">${escHtml(fmtTime(m.ts))}</span>
          </span>
        </div>
        <div class="card-body">${cachedMarkdown(m, m.text)}</div>${filesHtml(m.files)}
      </article>
    `);
  }
  const liveLine = (agent) =>
    `<div class="card-body room-live" translate="no" aria-live="off" data-agent="${agent}" style="padding:6px 12px;font-size:12px;color:var(--muted)"></div>`;
  for (const id of working) {
    parts.push(`<article class="card pending ${agentCard(id)}"><div class="card-head" translate="no"><span class="spinner"></span><span class="role">${escHtml(ta("working", agentName(id)))}</span>${working.length > 1 ? `<span class="card-actions"><button class="btn sm destructive" data-act="stop-agent" data-agent="${escHtml(id)}" aria-label="${escHtml(ta("stopAgent", agentName(id)))}">${t("stop")}</button></span>` : ""}</div>${liveLine(id)}</article>`);
  }
  patchList(els.roomFeed, parts);
  updateRoomLive();
}

// Live step of a running room turn, updated in place on every poll (no re-render, so
// text selection and scrolling are left alone).
function updateRoomLive() {
  const live = (state.roomMeta && state.roomMeta.live) || {};
  els.roomFeed.querySelectorAll(".room-live").forEach(el => {
    const run = live[el.dataset.agent];
    if (!run) { el.textContent = ""; el.style.display = "none"; return; }
    el.style.display = "";
    const limit = run.watchdog_idle_s || 0;
    const idle = run.idle_s || 0;
    const parts = [run.current || t("waiting"), `${run.steps || 0} ${t("stepsDone")}`, fmtDur(run.elapsed_s || 0)];
    if (idle >= 10) parts.push(`${t("lastSignal")}: ${fmtDur(idle)} ${t("ago")}`);
    el.textContent = parts.join(" · ");
    // Amber once half of the watchdog window has passed in silence (e.g. long thinking).
    el.style.color = limit && idle > limit / 2 ? "var(--warn-text)" : "var(--muted)";
  });
}

setInterval(() => {
  if (state.tab === "room" && state.selectedRoom) loadRoomMessages();
}, 1500);

// --- Lazy conversation loading ---------------------------------------------

// Which conversation to open by itself, if any. Not while searching: the results change with every
// letter, and the open one is being read. A filter is chosen once; the newest one in it is followed.
function nextAutoConversation(convs, selectedConv, followLatest, searching) {
  const top = convs[0];
  if (!top) return null;
  if (!selectedConv) return top.key;
  if (!searching && followLatest && top.key !== selectedConv) return top.key;
  return null;
}

let convRefreshSeq = 0;
async function refreshConversations() {
  const reqId = ++convRefreshSeq;
  const params = new URLSearchParams({ limit: String(state.convLimit), offset: "0" });
  if (state.folderFilter !== "ALL") params.set("folder", state.folderFilter);
  if (state.kindFilter !== "ALL") params.set("kind", state.kindFilter);
  if (state.search.trim()) params.set("q", state.search.trim());
  try {
    const r = await fetch(`/api/conversations?${params}`);
    if (!r.ok || reqId !== convRefreshSeq) return;
    const data = await r.json();
    if (reqId !== convRefreshSeq) return;
    state.convs = data.items || [];
    state.convTotal = data.total || 0;
    state.convFolders = data.folders || [];
    state.lastSeq = Math.max(state.lastSeq, data.last_seq || 0);
  } catch (_) { return; }

  const nextKey = nextAutoConversation(state.convs, state.selectedConv, state.followLatest, Boolean(state.search.trim()));
  if (nextKey) {
    await selectConversation(nextKey, state.followLatest);
    return;
  }
  render();
}

let convRefreshTimer = null;
function scheduleConvRefresh(delay = 400) {
  clearTimeout(convRefreshTimer);
  convRefreshTimer = setTimeout(refreshConversations, delay);
}

async function refreshGlobalStats() {
  try {
    const r = await fetch("/api/stats");
    if (r.ok) state.globalStats = await r.json();
  } catch (_) {}
}

async function selectConversation(key, followLatest = false) {
  state.selectedConv = key;
  state.followLatest = followLatest;
  state.events = [];
  state.seenSeq = new Set();
  state.loadingConv = true;
  state.loadError = false;
  render();
  try {
    const r = await fetch(`/api/conversations/${encodeURIComponent(key)}/events`);
    if (!r.ok) throw new Error();
    const evs = await r.json();
    if (state.selectedConv !== key) return;  // user clicked elsewhere meanwhile
    // Merge with anything SSE already delivered for this conversation while loading.
    for (const ev of evs) {
      if (ev._seq && state.seenSeq.has(ev._seq)) continue;
      if (ev._seq) state.seenSeq.add(ev._seq);
      state.events.push(ev);
    }
    state.events.sort((a, b) => (a._seq || 0) - (b._seq || 0));
  } catch (_) { if (state.selectedConv === key) state.loadError = true; }
  if (state.selectedConv === key) {
    state.loadingConv = false;
    render();
  }
}

function ingestEvent(ev) {
  if (!ev || typeof ev !== "object") return;
  if (ev._seq) state.lastSeq = Math.max(state.lastSeq, ev._seq);
  // A brand-new conversation is keyed "turn:<id>" until agy assigns its id; follow the rename.
  if (ev.turn_id && state.selectedConv === `turn:${ev.turn_id}` && ev._conv && ev._conv !== state.selectedConv) {
    state.selectedConv = ev._conv;
  }
  if (ev._conv && ev._conv === state.selectedConv) {
    if (!(ev._seq && state.seenSeq.has(ev._seq))) {
      if (ev._seq) state.seenSeq.add(ev._seq);
      state.events.push(ev);
      render();
    }
  }
  scheduleConvRefresh();
  if (ev.event === "response") refreshGlobalStats();
}

function connectSSE() {
  // Only stream events newer than what the conversation list already accounts for.
  const es = new EventSource(`/events?since=${state.lastSeq}`);
  es.onopen = () => {
    const back = state.online === false;
    setOnline(true);
    pollLive();
    if (!back) return;
    // Fetch what came meanwhile. The open conversation too: the list may already have moved
    // state.lastSeq past events that this stream then leaves out.
    refreshConversations();
    if (state.selectedConv) selectConversation(state.selectedConv, state.followLatest);
    if (state.tab === "room") loadRooms();
    if (state.tab === "logs") loadNpmLogs();
  };
  es.onmessage = (msg) => {
    try { ingestEvent(JSON.parse(msg.data)); } catch (_) {}
  };
  es.onerror = () => {
    setOnline(false);
    // After an answer that isn't a stream the browser gives up; only a lost connection is retried.
    if (es.readyState === EventSource.CLOSED) setTimeout(connectSSE, 3000);
  };
}

let offlineTimer = null;
function setOnline(on) {
  if (state.online === on) return;
  state.online = on;
  if (!on) state.service = null;  // something else may answer next
  clearTimeout(offlineTimer);
  // Not at once: a restart of the service takes a moment.
  if (on) els.offlineBar.textContent = "";
  else offlineTimer = setTimeout(() => { els.offlineBar.textContent = t("offline"); }, 4000);
  updateLabels();
}

// Listeners
for (const [btn, name] of [[els.tabStream, "stream"], [els.tabRoom, "room"], [els.tabLogs, "logs"]]) {
  btn.onclick = () => { switchTab(name); setNavOpen(false); };
}

els.newRoomToggleBtn.onclick = () => {
  openRoomForm(!els.newRoomForm.classList.contains("open"));
  if (els.newRoomForm.classList.contains("open")) els.roomNameInput.focus();
};
els.roomSelect.onchange = async (e) => {
  state.selectedRoom = e.target.value;
  await loadRoomMessages();
  renderRoomFeed(true);
};
async function createRoom() {
  const folder = els.roomFolderInput.value.trim();
  if (!folder) { els.roomFolderInput.focus(); return; }
  if (els.createRoomBtn.disabled) return;
  els.createRoomBtn.disabled = true;  // one room for a double click
  const { data, error } = await post("/api/rooms", {
    name: els.roomNameInput.value.trim(), folder, members: [...(state.roomPicks || [])],
  });
  els.createRoomBtn.disabled = false;
  if (error) { notify(error); return; }
  openRoomForm(false);
  els.roomNameInput.value = "";
  state.selectedRoom = data.room_id;
  await loadRooms();
  els.roomInput.focus();
}
els.createRoomBtn.onclick = createRoom;
for (const input of [els.roomNameInput, els.roomFolderInput]) {
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); createRoom(); } });
}

async function sendRoomMessage() {
  const text = els.roomInput.value.trim();
  if (!text || !state.selectedRoom) return;
  els.roomInput.value = "";
  renderRoomMembers();
  // Names typed with @ decide, unless the message is a note.
  const target = typedTargets(text) && state.roomTarget !== "none" ? null : state.roomTarget || "none";
  const { error } = await post(roomPath(state.selectedRoom, "messages"), { text, target });
  if (error) {  // not sent: give the text back instead of losing it
    els.roomInput.value = els.roomInput.value ? `${text}\n${els.roomInput.value}` : text;
    renderRoomMembers();
    notify(`${t("roomNotSent")} ${error}`);
    return;
  }
  await loadRoomMessages();
  renderRoomFeed(true);
}
els.roomSendBtn.onclick = sendRoomMessage;

async function changeRoom(action, body) {
  const { error } = await post(roomPath(state.selectedRoom, action), body);
  if (error) { notify(error); return; }
  await loadRooms();
  renderRoomFeed(true);
}
const roomName = () => (state.rooms.find(rm => rm.room_id === state.selectedRoom) || {}).name || "";
els.roomRenameBtn.onclick = async () => {
  const name = await ask(t("roomRenameAsk"), { value: roomName(), ok: t("roomRename") });
  if (name && name.trim()) changeRoom("rename", { name: name.trim() });
};
els.roomDeleteBtn.onclick = async () => {
  if (await ask(ta("roomDeleteAsk", roomName()), { ok: t("roomDelete") })) changeRoom("delete", {});
};
els.roomInput.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendRoomMessage();
  }
});
async function stopRoom(btn, who = {}) {
  if (!state.selectedRoom) return;
  btn.disabled = true;
  const { error } = await post(roomPath(state.selectedRoom, "cancel"), who);
  btn.disabled = false;
  if (error) notify(error);
  await loadRoomMessages();
}
els.roomStopBtn.onclick = () => stopRoom(els.roomStopBtn);

function setFilterOpen(open) {
  els.filterPopover.classList.toggle("open", open);
  els.filterBtn.setAttribute("aria-expanded", String(open));
}
els.filterBtn.onclick = () => setFilterOpen(!els.filterPopover.classList.contains("open"));
document.addEventListener("click", (e) => { if (!els.filterWrap.contains(e.target)) setFilterOpen(false); });

els.folderFilter.onchange = (e) => { state.folderFilter = e.target.value; refreshConversations(); };
els.kindFilter.onchange = (e) => { state.kindFilter = e.target.value; render(); refreshConversations(); };
els.resetFiltersBtn.onclick = () => {
  state.folderFilter = "ALL";
  state.kindFilter = "ALL";
  render();
  refreshConversations();
};
let searchTimer = null;
function search(text, delay = 250) {
  clearTimeout(searchTimer);
  if (state.tab === "stream") {
    state.search = text;
    clearTimeout(convRefreshTimer);
    const run = () => { if (state.tab === "stream") render(); refreshConversations(); };
    if (delay <= 0) run();
    else searchTimer = setTimeout(run, delay);
    return;
  }
  const tab = state.tab;
  state.find[tab] = text;
  const run = () => {
    if (state.tab !== tab) return;
    if (tab === "room") renderRoomFeed(); else renderNpmLog();
  };
  if (delay <= 0) run();
  else searchTimer = setTimeout(run, delay);
}
els.searchInput.oninput = (e) => search(e.target.value, e.target.value ? 250 : 0);

els.autoScrollBtn.onclick = () => {
  state.autoScroll = !state.autoScroll;
  els.autoScrollBtn.classList.toggle("active", state.autoScroll);
  updateLabels();
};

els.langBtn.onclick = () => {
  state.lang = state.lang === "tr" ? "en" : "tr";
  localStorage.setItem("agy_viewer_lang", state.lang);
  render();
  // Drawn from what is here, so that it also works while Parlens doesn't answer.
  if (state.tab === "room") renderRoomFeed(true);
  if (state.tab === "logs" && state.logText) renderNpmLog();
  pollPermissions();
};

els.themeBtn.onclick = () => {
  state.theme = state.theme === "dark" ? "light" : "dark";
  localStorage.setItem("agy_viewer_theme", state.theme);
  applyTheme();
};

// What the open tab shows, with its search and filter.
// The files that changed while an agent worked (see changes.py).
const FILE_SIGNS = [["added", "+"], ["changed", "~"], ["deleted", "\u2212"]];
function fileList(files) {
  return FILE_SIGNS.flatMap(([kind, sign]) => (files?.[kind] || []).map(name => `${sign} ${name}`))
    .concat(files?.more ? [t("filesMore").replace("{n}", files.more)] : []);
}
function filesHtml(files) {
  const list = fileList(files);
  if (!list.length) return "";
  const n = list.length + (files.more ? files.more - 1 : 0);
  return `<details class="files"><summary title="${escHtml(t("filesTip"))}">${escHtml(t(n === 1 ? "filesOne" : "filesMany").replace("{n}", n))}</summary>` +
    `<ul translate="no">${list.map(line => `<li${line[0] === "+" ? ' class="new"' : line[0] === "\u2212" ? ' class="gone"' : ""}>${escHtml(line)}</li>`).join("")}</ul></details>`;
}
function filesText(files) {
  const list = fileList(files);
  return list.length ? `\n${list.map(line => `- ${line}`).join("\n")}\n` : "";
}
// end of the file list

function exportStream() {
  return getFilteredEvents().map(ev => {
    const who = ev.event === "request" ? `${callerName(ev)} -> ${agentOf(ev).name}` : `${agentOf(ev).name} -> ${callerName(ev)} (${ev.event})`;
    return `### [${ev.ts || ""}] ${who} (${ev.tool || "ask_agy"} | ${ev.mode || ""} | ${ev.model || "default"})\n\n${ev.text || ""}\n${filesText(ev.files)}`;
  }).join("\n---\n\n");
}
function exportRoom() {
  const parts = visibleRoomMessages().map(m => {
    const to = Array.isArray(m.targets) && m.targets.length ? ` -> ${m.targets.map(agentName).join(", ")}` : "";
    return `### [${m.ts || ""}] ${roomSender(m)}${to}${m.model ? ` (${m.model})` : ""}\n\n${m.sender === "system" ? roomNoteText(m) : m.text || ""}\n${filesText(m.files)}`;
  });
  return parts.length ? [`# ${roomName()}\n\n${(state.roomMeta && state.roomMeta.folder) || ""}\n`, ...parts].join("\n---\n\n") : "";
}
els.exportBtn.onclick = () => {
  const text = { stream: exportStream, room: exportRoom, logs: visibleLogText }[state.tab]();
  if (!text) { notify(t("nothingToExport")); return; }
  const day = new Date().toLocaleDateString("sv-SE");  // the local day as 2026-12-31
  const name = { stream: `parlens-${day}.md`, room: `parlens-room-${day}.md`, logs: state.selectedLog }[state.tab];
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: `text/${state.tab === "logs" ? "plain" : "markdown"};charset=utf-8` }));
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 10000);
};

els.npmLogSelect.onchange = (e) => { state.selectedLog = e.target.value; fetchSelectedNpmLog(); };
els.refreshLogBtn.onclick = loadNpmLogs;
els.copyLogBtn.onclick = () => copyToClipboard(els.copyLogBtn, visibleLogText());

document.addEventListener("keydown", (e) => {
  if (els.askDialog.open) return;  // the browser handles its keys
  const tag = (document.activeElement?.tagName || "").toLowerCase();
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !["input", "textarea", "select"].includes(tag)) {
    e.preventDefault();
    els.searchInput.focus();
  } else if ((e.key === "Enter" || e.key === " ") && document.activeElement?.getAttribute("role") === "button") {
    e.preventDefault();  // conversations and badges act like buttons
    document.activeElement.click();
  } else if (e.key === "Escape") {
    setNavOpen(false);
    if (els.filterPopover.classList.contains("open")) {
      setFilterOpen(false);
      els.filterBtn.focus();
    } else if (document.activeElement === els.searchInput) {
      els.searchInput.value = "";
      els.searchInput.blur();
      search("", 0);
    }
  }
});

render();
(async () => {
  // Load the conversation list (and the newest conversation) first, then stream only
  // events newer than that snapshot — the full history is never downloaded.
  await Promise.all([refreshConversations(), refreshGlobalStats(), pollLive()]);
  render();
  connectSSE();
})();
pollJobs();
</script>
</body>
</html>
"""


# Bundled files the page loads, by URL path (a fixed list, so no path tricks).
_ASSETS = {
    "/fonts/Geist-Variable.woff2": "font/woff2",
    "/fonts/GeistMono-Variable.woff2": "font/woff2",
    "/icons/claude.svg": "image/svg+xml",
    "/icons/codex.svg": "image/svg+xml",
    "/icons/antigravity.svg": "image/svg+xml",
    "/icons/cursor.svg": "image/svg+xml",
    "/icons/parlens.svg": "image/svg+xml",
}
_asset_cache: dict[str, bytes] = {}


def _asset_bytes(path: str) -> bytes | None:
    """A bundled font or logo, cached; None if it is not on the list."""
    if path not in _ASSETS:
        return None
    if path not in _asset_cache:
        try:
            _asset_cache[path] = (Path(__file__).resolve().parent / path.lstrip("/")).read_bytes()
        except OSError:
            return None
    return _asset_cache[path]


class _BridgeHTTPServer(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second process bind the same port as well, and requests
    # are then split between them at random. There the port is bound exclusively instead.
    allow_reuse_address = not IS_WINDOWS
    daemon_threads = True

    def server_bind(self) -> None:
        if IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Not HTTPServer.server_bind: it also looks up the host's full name (socket.getfqdn),
        # which we don't use and which can block for half a minute on macOS.
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        store: ViewerStore,
        runner: Any = None,
        npm_mgr: Any = None,
        room_mgr: Any = None,
        token: str | None = None,
        is_service: bool = False,
    ) -> None:
        self.store = store
        self.runner = runner
        self.npm_mgr = npm_mgr
        self.room_mgr = room_mgr
        # Write requests must carry this token (X-Parlens-Token) when it is set; the page gets
        # it embedded, so the browser UI keeps working. None (tests, old setups) = not checked.
        self.token = token
        # The Parlens service owns rooms; a bridge's viewer is only a live-stream fallback.
        self.is_service = is_service
        self.on_yield: Callable[[], None] | None = None  # bridge viewer: give the port to the service
        self.on_shutdown: Callable[[], None] | None = None  # service: stop the process
        self._closing = threading.Event()
        self.live_board = LiveBoard(store.log_dir / "live")
        super().__init__(server_address, handler_cls)
        # Host names a browser may legitimately use to reach this viewer (DNS-rebinding guard).
        bound = str(server_address[0]).strip().lower()
        self.allowed_hosts = set(_LOOPBACK_HOSTS)
        if bound not in _WILDCARD_HOSTS:
            self.allowed_hosts.add(bound.strip("[]"))

    def begin_close(self) -> None:
        """Signal open SSE streams to end so browsers reconnect to the new server."""
        self._closing.set()
        self.store.wake()

    def shutdown(self) -> None:
        self.begin_close()
        super().shutdown()

    def server_close(self) -> None:
        self.begin_close()
        super().server_close()

    # --- Live state merged across bridge processes ------------------------------

    def _other_snapshots(self) -> list[dict[str, Any]]:
        own = getattr(self.runner, "live_instance", None)
        return self.live_board.snapshots(exclude=own)

    def merged_live(self) -> list[dict[str, Any]]:
        runner = self.runner
        runs = list(runner.live_status()) if runner and hasattr(runner, "live_status") else []
        for snap in self._other_snapshots():
            runs.extend(r for r in snap.get("runs", []) if isinstance(r, dict))
        return runs

    def merged_jobs(self) -> list[dict[str, Any]]:
        jobs = list(self.runner.list_jobs()) if self.runner else []
        for snap in self._other_snapshots():
            jobs.extend(j for j in snap.get("jobs", []) if isinstance(j, dict))
        return jobs

    def cancel_any_job(self, job_id: str) -> bool:
        """Cancel a job here, or ask the bridge process that runs it to cancel it."""
        if self.runner and self.runner.cancel_job(job_id):
            return True
        running_elsewhere = any(
            j.get("job_id") == job_id and j.get("status") == "RUNNING"
            for snap in self._other_snapshots()
            for j in snap.get("jobs", [])
            if isinstance(j, dict)
        )
        return running_elsewhere and self.live_board.request_cancel(job_id)

    def handle_error(self, request: Any, client_address: Any) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _BENIGN_NET_ERRORS):
            return
        log.warning("viewer request error (%s): %s", client_address, exc)


class _ViewerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _BridgeHTTPServer  # type: ignore[assignment]

    def handle(self) -> None:
        try:
            super().handle()
        except _BENIGN_NET_ERRORS:
            return

    def log_message(self, format: str, *args: Any) -> None:
        # Never write HTTP access logs to stdout (reserved for MCP stdio).
        log.debug("viewer " + format, *args)

    def _send_bytes(
        self, body: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None
    ) -> None:
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_asset(self, body: bytes, content_type: str) -> None:
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=604800, immutable")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, data: Any, status: int = 200) -> None:
        payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self._send_bytes(payload, "application/json; charset=utf-8", status=status)

    def _send_error(
        self,
        error: str | BaseException,
        status: int,
        code: str | None = None,
        extra: dict[str, Any] | None = None,
        **values: Any,
    ) -> None:
        if isinstance(error, BaseException) and code is None:
            code = getattr(error, "code", None)
            if not values:
                values = dict(getattr(error, "values", None) or {})
        body: dict[str, Any] = {**(extra or {}), "error": str(error)}
        if code:
            body["code"] = code
            body["values"] = values
        self._send_json(body, status=status)

    _MAX_BODY = 2_000_000

    def _drain_body(self) -> bytes:
        """Read the request body once, up front.

        Replying and closing while body bytes are still unread makes Windows send a TCP RST,
        which the client sees as an aborted connection instead of our status code.
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            length = 0
        if length <= 0:
            return b""
        raw = self.rfile.read(min(length, self._MAX_BODY))
        return b"" if length > self._MAX_BODY else raw

    def _read_json_body(self) -> dict[str, Any]:
        raw = getattr(self, "_body", b"")
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
            return data if isinstance(data, dict) else {}
        except ValueError:
            return {}

    # --- Request guards (DNS rebinding + cross-site request forgery) --------

    def _host_ok(self) -> bool:
        host = _hostname_of(self.headers.get("Host", ""))
        return host is not None and host in self.server.allowed_hosts

    def _origin_ok(self) -> bool:
        if self.headers.get("Sec-Fetch-Site", "").strip().lower() == "cross-site":
            return False
        origin = self.headers.get("Origin")
        if origin is None:
            # Non-browser clients (curl, tests) send no Origin; Content-Type check still applies.
            return True
        try:
            parts = urllib.parse.urlsplit(origin.strip())
            port = parts.port or (443 if parts.scheme == "https" else 80)
        except ValueError:
            return False
        return (
            parts.scheme in ("http", "https")
            and parts.hostname in self.server.allowed_hosts
            and port == self.server.server_address[1]
        )

    def _json_content_type(self) -> bool:
        ctype = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        return ctype == "application/json"

    def _reject(self, reason: str) -> None:
        log.warning("viewer rejected %s %s from %s: %s", self.command, self.path, self.client_address[0], reason)
        self._send_error(f"Forbidden: {reason}", 403)

    def do_GET(self) -> None:
        if not self._host_ok():
            self._reject("invalid Host header")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        store = self.server.store

        if path in ("/", "/index.html"):
            nonce = secrets.token_urlsafe(16)
            page = HTML_PAGE.replace("__PARLENS_TOKEN__", html.escape(self.server.token or "", quote=True), 1)
            page = page.replace("__PARLENS_NONCE__", nonce, 1)
            self._send_bytes(
                page.encode("utf-8"), "text/html; charset=utf-8",
                headers={"Content-Security-Policy": PAGE_CSP.format(nonce=nonce), "X-Frame-Options": "DENY"},
            )
            return
        if path.startswith(("/fonts/", "/icons/")):
            data = _asset_bytes(path)
            if data is None:
                self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)
            else:
                self._send_asset(data, _ASSETS[path])
            return
        if path == "/api/health":
            self._send_json({
                "ok": True,
                "version": __version__,
                "log": str(store.chat_jsonl),
                "log_dir": str(store.log_dir),
                "service": bool(self.server.is_service),
                "rooms": self.server.room_mgr is not None,
                "permissions": self.server.runner is not None,
                "pid": os.getpid(),
            })
            return
        if path == "/api/events":
            # Legacy: full history. The UI no longer uses this (see /api/conversations).
            self._send_json([ev for ev in store.read_all_events() if not _is_room_item(ev)])
            return
        if path == "/api/conversations":
            qs = urllib.parse.parse_qs(parsed.query)

            def _q(name: str, default: str = "") -> str:
                return (qs.get(name) or [default])[0]

            try:
                limit = int(_q("limit", "10"))
                offset = int(_q("offset", "0"))
            except ValueError:
                limit, offset = 10, 0
            self._send_json(store.conversation_page(
                limit=limit,
                offset=offset,
                folder=_q("folder") or None,
                kind=_q("kind") or None,
                query=_q("q") or None,
            ))
            return
        if path.startswith("/api/conversations/") and path.endswith("/events"):
            key = urllib.parse.unquote(path[len("/api/conversations/") : -len("/events")])
            self._send_json(store.conversation_events(key))
            return
        if path == "/api/stats":
            self._send_json(store.compute_stats())
            return
        if path == "/api/jobs":
            self._send_json([j for j in self.server.merged_jobs() if not _is_room_item(j)])
            return
        if path == "/api/live":
            # Running agy calls of every bridge process (current step, seconds since last signal).
            self.server.live_board.prune_cancel_markers()
            runs = [r for r in self.server.merged_live() if not _is_room_item(r)]
            self._send_json({
                "available": bool(self.server.runner), "runs": runs, "service": bool(self.server.is_service),
            })
            return
        if path == "/api/models":
            runner = self.server.runner
            if not runner:
                self._send_json({"available": False, "models": [], "default_model": None})
                return
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            try:
                models = runner.list_model_entries(refresh=refresh)
                self._send_json({
                    "available": True,
                    "models": models,
                    "default_model": runner.config.default_model,
                })
            except Exception as e:
                self._send_json({
                    "available": False,
                    "models": [],
                    "default_model": runner.config.default_model,
                    "error": str(e),
                })
            return
        if path == "/api/room-options":
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            qs = urllib.parse.parse_qs(parsed.query)
            refresh = (qs.get("refresh") or ["0"])[0] in ("1", "true", "yes")
            self._send_json(rm.room_options(refresh=refresh))
            return
        if path == "/api/rooms":
            rm = self.server.room_mgr
            if not rm:
                # A bridge's fallback viewer: rooms live in the Parlens service, which is not running.
                self._send_json({
                    "capabilities": {"claude_mode": "mcp", "allowed_roots": []},
                    "rooms": [], "rooms_available": False, "service": False,
                })
                return
            try:
                payload = {
                    "capabilities": rm.capabilities(), "rooms": rm.list_rooms(),
                    "rooms_available": True, "service": bool(self.server.is_service),
                }
            except Exception as e:
                self._send_error(e, 500)
                return
            self._send_json(payload)
            return
        if path.startswith("/api/rooms/") and path.endswith("/messages"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/messages")])
            since_raw = (urllib.parse.parse_qs(parsed.query).get("since_seq") or ["0"])[0]
            try:
                room = rm.get_room(room_id)
                msgs = rm.get_messages(room_id, since_seq=int(since_raw) if since_raw.isdigit() else 0)
            except Exception as e:
                status = 404 if getattr(e, "code", None) == "room_not_found" else 500
                self._send_error(e, status)
                return
            self._send_json({"room": room, "messages": msgs})
            return
        if path == "/api/permissions":
            self._send_json({"requests": open_requests(store.log_dir)})
            return
        if path == "/api/npm-logs":
            self._send_json(store.list_npm_logs())
            return
        if path.startswith("/api/npm-logs/"):
            name = urllib.parse.unquote(path[len("/api/npm-logs/") :])
            text = store.read_npm_log(name)
            self._send_bytes(text.encode("utf-8"), "text/plain; charset=utf-8")
            return
        if path == "/events":
            self._handle_sse(parsed.query)
            return

        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)

    def do_POST(self) -> None:
        self._body = self._drain_body()
        if not self._host_ok():
            self._reject("invalid Host header")
            return
        if not self._origin_ok():
            self._reject("cross-origin request")
            return
        if not self._json_content_type():
            # Forces a CORS preflight for cross-origin browsers, which this server never approves.
            self._reject("Content-Type must be application/json")
            return
        if self.server.token and not hmac.compare_digest(
            self.headers.get("X-Parlens-Token", "").encode("utf-8"), self.server.token.encode("utf-8")
        ):
            self._reject("missing or wrong X-Parlens-Token")
            return
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        if path == "/api/yield":
            # The Parlens service is starting and wants the port this bridge's viewer holds.
            if self.server.is_service or not self.server.token or self.server.on_yield is None:
                self._send_error("not a fallback viewer", 409)
                return
            self._send_json({"ok": True, "pid": os.getpid()})
            self.server.on_yield()
            return
        if path == "/api/shutdown":
            if not self.server.is_service or not self.server.token or self.server.on_shutdown is None:
                self._send_error("not the Parlens service", 409)
                return
            self._send_json({"ok": True, "pid": os.getpid()})
            self.server.on_shutdown()
            return
        if path.startswith("/api/rooms/") and path.endswith("/agent-messages"):
            # Room tools of a bridge post their client's message through here.
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/agent-messages")])
            body = self._read_json_body()
            try:
                rec = rm.post_agent_message_from_mcp(
                    room_id=room_id,
                    text=str(body.get("text") or ""),
                    sender=str(body.get("sender") or "claude"),
                    model=body.get("model") if isinstance(body.get("model"), str) else None,
                    trigger_agy=bool(body.get("trigger_agy")),
                    name=body.get("name") if isinstance(body.get("name"), str) else None,
                    kind=body.get("kind") if isinstance(body.get("kind"), str) else None,
                )
                self._send_json(rec, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/permissions/"):
            self._answer_permission(urllib.parse.unquote(path[len("/api/permissions/"):]))
            return
        if path.startswith("/api/jobs/") and path.endswith("/cancel"):
            job_id = urllib.parse.unquote(path[len("/api/jobs/") : -len("/cancel")])
            if self.server.cancel_any_job(job_id):
                self._send_json({"ok": True, "job_id": job_id})
            else:
                self._send_error(
                    "This job is not running any more.", 404, code="job_gone", extra={"ok": False, "job_id": job_id}
                )
            return
        if path == "/api/rooms":
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            body = self._read_json_body()
            try:
                room = rm.create_room(
                    name=str(body.get("name") or ""),
                    folder=str(body.get("folder") or ""),
                    mode=body.get("mode") or None,
                    agy_model=body.get("agy_model") or None,
                    claude_model=body.get("claude_model") or None,
                    members=_member_list(body["members"]) if body.get("members") is not None else None,
                )
                self._send_json(room, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/messages"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/messages")])
            body = self._read_json_body()
            try:
                rec = rm.post_user_message(
                    room_id=room_id,
                    text=str(body.get("text") or ""),
                    target=body.get("target"),
                )
                self._send_json(rec, status=201)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/members"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/members")])
            body = self._read_json_body()
            try:
                if not isinstance(body.get("member"), bool):
                    raise ValueError("`member` must be true (join) or false (leave).")
                self._send_json(rm.set_member(room_id, str(body.get("agent") or ""), body["member"]))
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/settings"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/settings")])
            body = self._read_json_body()
            try:
                res = rm.update_agent_settings(
                    room_id,
                    agent=str(body.get("agent") or ""),
                    model=body.get("model") if isinstance(body.get("model"), str) else None,
                    effort=body.get("effort") if isinstance(body.get("effort"), str) else None,
                    mode=body.get("mode") if isinstance(body.get("mode"), str) else None,
                )
                self._send_json(res)
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/cancel"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/cancel")])
            agent = self._read_json_body().get("agent")
            try:
                rm.cancel_room(room_id, None if agent is None else str(agent))
            except Exception as e:
                self._send_error(e, 400)
                return
            self._send_json({"ok": True, "room_id": room_id})
            return
        if path.startswith("/api/rooms/") and path.endswith("/rename"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/rename")])
            body = self._read_json_body()
            try:
                self._send_json(rm.rename_room(room_id, body.get("name") if isinstance(body.get("name"), str) else ""))
            except Exception as e:
                self._send_error(e, 400)
            return
        if path.startswith("/api/rooms/") and path.endswith("/delete"):
            rm = self.server.room_mgr
            if not rm:
                self._send_error("Room manager unavailable", 503, code="rooms_unavailable")
                return
            room_id = urllib.parse.unquote(path[len("/api/rooms/") : -len("/delete")])
            try:
                self._send_json(rm.delete_room(room_id))
            except Exception as e:
                self._send_error(e, 400)
            return
        self._send_bytes(b"Not Found", "text/plain; charset=utf-8", status=404)

    def _answer_permission(self, request_id: str) -> None:
        """The user's answer to a bridge that wants to work in a new folder."""
        log_dir = self.server.store.log_dir
        request = find_request(log_dir, request_id)
        if request is None:
            self._send_error("This request is gone (answered, expired or withdrawn).", 404, code="permission_gone")
            return
        decision = self._read_json_body().get("decision")
        if decision not in DECISIONS:
            self._send_error(f"decision must be one of {', '.join(DECISIONS)}", 400)
            return
        if decision == "always" and not request.get("can_save"):
            self._send_error("PARLENS_ALLOWED_ROOTS sets the folders here; change it there.", 400, code="permission_env")
            return
        if decision != "deny" and not still_the_same(request["folder"]):
            self._send_error(
                "This folder has changed or is gone since the question was asked.", 409, code="permission_folder_changed"
            )
            return
        try:
            if decision == "always":
                own = self.server.runner.config.config_file if self.server.runner else None
                target = request.get("config_file")  # the asking bridge's config
                add_allowed_root(Path(target) if target else own, Path(request["folder"]))
            answer_request(log_dir, request, decision)
        except (ConfigError, OSError) as e:
            self._send_error(e, 500)
            return
        log.info("folder permission %s: %s", decision, request["folder"])
        self._send_json({"ok": True})

    def _handle_sse(self, query: str = "") -> None:
        # An SSE stream ends by closing the connection; without this HTTP/1.1 waits for another request.
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

        store = self.server.store
        # Start point: ?since=<seq> from the UI (it already loaded everything up to there),
        # or Last-Event-ID on automatic reconnects; whichever is later. Without either the
        # stream replays the full history (legacy behaviour).
        since_raw = (urllib.parse.parse_qs(query).get("since") or ["0"])[0]
        last_id_hdr = self.headers.get("Last-Event-ID", "").strip()
        sent_seq = max(
            int(since_raw) if since_raw.isdigit() else 0,
            int(last_id_hdr) if last_id_hdr.isdigit() else 0,
        )
        start_offset = store.offset_after_seq(sent_seq)
        if start_offset is None:  # log rotated since the client last saw it
            sent_seq, start_offset = 0, 0
        offset = start_offset
        file_seq = sent_seq
        last_ping = time.monotonic()
        last_version = -1

        try:
            while not self.server._closing.is_set():
                new_events, offset, file_seq = store.read_events_from_offset(offset, file_seq)
                if file_seq < sent_seq:
                    sent_seq = 0
                fresh = [ev for ev in new_events if ev.get("_seq", 0) > sent_seq]
                # Room turns belong to the Room tab only: skip them, but move past them.
                to_send = [ev for ev in fresh if not _is_room_item(ev)]
                if fresh and not to_send:
                    sent_seq = max(int(ev.get("_seq", 0)) for ev in fresh)
                if to_send:
                    store.refresh_index()
                    for ev in to_send:
                        ev["_conv"] = store.conv_key_of(ev)
                        seq = ev.get("_seq", sent_seq + 1)
                        chunk = f"id: {seq}\ndata: {json.dumps(ev, ensure_ascii=False)}\n\n"
                        self.wfile.write(chunk.encode("utf-8"))
                        sent_seq = seq
                    self.wfile.flush()
                    last_ping = time.monotonic()
                elif time.monotonic() - last_ping >= 15.0:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_ping = time.monotonic()

                if self.server._closing.is_set():
                    break
                # Instant wakeup for in-process appends; 0.35s ceiling for cross-process writes
                last_version = store.wait_for_update(last_version, timeout=0.35)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            return


# After handing the port to the service, a bridge waits this long before trying to take it back.
YIELD_HOLD_S = 15.0


def start_viewer_in_background(
    store: ViewerStore,
    host: str = "127.0.0.1",
    port: int = 8765,
    runner: Any = None,
    npm_mgr: Any = None,
    room_mgr: Any = None,
    retry_s: float = 0,
    token: str | None = None,
) -> _BridgeHTTPServer | None:
    """Start the live viewer in a daemon thread.

    With `retry_s`, a bridge keeps watching the port: it takes the viewer over whenever the
    port is free (the previous owner exited), and gives it up when the Parlens service asks
    for it (POST /api/yield), then keeps watching so it can come back if the service stops.
    """
    current: dict[str, Any] = {"server": None, "hold_until": 0.0}

    def _yield(server: _BridgeHTTPServer) -> None:
        def _stop() -> None:
            server.shutdown()
            server.server_close()
            log.info("live viewer handed over to the Parlens service")
        if current["server"] is server:
            current["server"] = None
        # Leave the freed port to the service that asked for it; come back only if it's gone.
        current["hold_until"] = time.monotonic() + YIELD_HOLD_S
        server.begin_close()
        threading.Thread(target=_stop, name="parlens-viewer-yield", daemon=True).start()

    def _try_start() -> _BridgeHTTPServer | None:
        try:
            server = _BridgeHTTPServer(
                (host, port),
                _ViewerHandler,
                store=store,
                runner=runner,
                npm_mgr=npm_mgr,
                room_mgr=room_mgr,
                token=token,
            )
        except OSError:
            return None
        server.on_yield = lambda: _yield(server)
        current["server"] = server
        threading.Thread(target=server.serve_forever, name="parlens-viewer", daemon=True).start()
        log.info("live viewer started: http://%s:%s", host, port)
        return server

    server = _try_start()
    if retry_s > 0:
        if server is None:
            log.info("viewer port %s:%s is in use; will take over when it frees up", host, port)

        def _watch() -> None:
            while True:
                time.sleep(retry_s)
                if current["server"] is None and time.monotonic() >= current["hold_until"]:
                    _try_start()

        threading.Thread(target=_watch, name="parlens-viewer-watch", daemon=True).start()
    return server


def run_standalone_viewer(
    open_browser: bool = False,
    host: str | None = None,
    port: int | None = None,
) -> None:
    """`parlens viewer` / parlens-viewer: the Parlens service, in this console."""
    from .service import run_service

    run_service(open_browser=open_browser, host=host, port=port, console=True)


def main() -> None:
    try:
        run_standalone_viewer(open_browser="--open" in sys.argv)
    except ConfigError as e:
        raise SystemExit(str(e)) from None


if __name__ == "__main__":
    main()
