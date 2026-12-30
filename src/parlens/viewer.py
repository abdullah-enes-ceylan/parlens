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
from .quota import QuotaBoard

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
    if kind == "error":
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
            "first_seq": 0, "last_seq": 0, "count": 0, "preview": "", "errors": 0, "cancelled": 0,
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
        for k in ("count", "errors", "cancelled", "fallbacks", "tokens", "cache_tokens"):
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
        if kind == "cancelled":
            g["cancelled"] += 1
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
                groups = [g for g in groups if g["errors"] or g["cancelled"]]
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
<html lang="en" data-theme="plain">
<head>
<meta charset="utf-8">
<meta name="parlens-token" content="__PARLENS_TOKEN__">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Parlens · Live Viewer</title>
<link rel="icon" type="image/svg+xml" href="/icons/parlens.svg">
<link rel="preload" href="/fonts/Geist-Variable.woff2" as="font" type="font/woff2" crossorigin>
<style>
  /* The fonts ship with Parlens and are served by this viewer: no request leaves the machine. */
  @font-face {
    font-family: "Geist"; src: url("/fonts/Geist-Variable.woff2") format("woff2");
    font-weight: 100 900; font-style: normal; font-display: swap;
  }
  @font-face {
    font-family: "Geist Mono"; src: url("/fonts/GeistMono-Variable.woff2") format("woff2");
    font-weight: 100 900; font-style: normal; font-display: swap;
  }
  /* The fonts of the themes Soft and Chat, in two parts each; other scripts are shown in Geist. */
  @font-face {
    font-family: "Figtree"; src: url("/fonts/Figtree-Latin.woff2") format("woff2");
    font-weight: 300 900; font-style: normal; font-display: swap;
    unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD;
  }
  @font-face {
    font-family: "Figtree"; src: url("/fonts/Figtree-LatinExt.woff2") format("woff2");
    font-weight: 300 900; font-style: normal; font-display: swap;
    unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
  }
  @font-face {
    font-family: "Rubik"; src: url("/fonts/Rubik-Latin.woff2") format("woff2");
    font-weight: 300 900; font-style: normal; font-display: swap;
    unicode-range: U+0000-00FF, U+0131, U+0152-0153, U+02BB-02BC, U+02C6, U+02DA, U+02DC, U+0304, U+0308, U+0329, U+2000-206F, U+20AC, U+2122, U+2191, U+2193, U+2212, U+2215, U+FEFF, U+FFFD;
  }
  @font-face {
    font-family: "Rubik"; src: url("/fonts/Rubik-LatinExt.woff2") format("woff2");
    font-weight: 300 900; font-style: normal; font-display: swap;
    unicode-range: U+0100-02BA, U+02BD-02C5, U+02C7-02CC, U+02CE-02D7, U+02DD-02FF, U+0304, U+0308, U+0329, U+1D00-1DBF, U+1E00-1E9F, U+1EF2-1EFF, U+2020, U+20A0-20AB, U+20AD-20C4, U+2113, U+2C60-2C7F, U+A720-A7FF;
  }
  :root {
    --font-mono: "Geist Mono", ui-monospace, SFMono-Regular, Consolas, monospace;
    --pad: 28px;  /* left and right of everything in the main area */
  }
  /* A theme is a set of colours here and its own layout further down. Every theme sets the same names. */
  :root, [data-theme="plain"] {
    color-scheme: dark;
    --font-sans: "Geist", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --bg: #0c0d0f;
    --main: #0c0d0f;
    --sidebar: #0c0d0f;
    --card: #17191d;
    --popover: #131518;
    --muted-bg: #1a1c20;
    --hover: rgba(255, 255, 255, 0.05);
    --input: #131518;
    --btn: #0c0d0f;
    --btn-border: #2a2d33;
    --border: #1d1f23;
    --border-strong: #2a2d33;
    --scrim: rgba(0, 0, 0, 0.62);
    --text: #f0f1f2;
    --text-secondary: #c9ccd1;
    --muted: #9a9da3;
    --primary: #8fb8ff;
    --primary-fg: #0b1526;
    --nav-bg: #1a1c20;
    --nav-fg: #ffffff;
    --seg-bg: #23262b;
    --seg-fg: #ffffff;
    --mine: #16233a;
    --mine-meta: #a9b8d0;
    --stop-bg: #0c0d0f;
    --stop-fg: #ff9592;
    --stop-border: #5a2b2e;
    --code-bg: #0c0d0f;
    --ok-text: #6fd3a1;
    --err-text: #ff9592;
    --warn-text: #f0c26b;
    --dot-ok: #4cc38a;
    --focus: #8fb8ff;
    --name-claude: #f0a35e;
    --name-codex: #5fd0a5;
    --name-cursor: #b9a5f5;
    --name-antigravity: #6cb8f0;
    --name-other: #c9ccd1;
    --shadow-lg: 0 20px 50px rgba(0, 0, 0, 0.65);
    --radius: 6px;
    --radius-box: 10px;
    --side: 232px;
    --sep: " · ";
  }
  [data-theme="soft"] {
    color-scheme: light;
    --font-sans: "Figtree", "Geist", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --bg: #ececea;
    --main: #ffffff;
    --sidebar: #ececea;
    --card: #f4f4f2;
    --popover: #ffffff;
    --muted-bg: #e0e0dd;
    --hover: rgba(28, 29, 31, 0.06);
    --input: #f1f1ef;
    --btn: #f1f1ef;
    --btn-border: transparent;
    --border: #e3e3df;
    --border-strong: #c9c9c4;
    --scrim: rgba(28, 29, 31, 0.42);
    --text: #1c1d1f;
    --text-secondary: #2b2c2f;
    --muted: #55575c;
    --primary: #2f55e0;
    --primary-fg: #ffffff;
    --nav-bg: #2f55e0;
    --nav-fg: #ffffff;
    --seg-bg: #1c1d1f;
    --seg-fg: #ffffff;
    --mine: #dfe6fd;
    --mine-meta: #55575c;
    --stop-bg: #fdeae8;
    --stop-fg: #a8241a;
    --stop-border: transparent;
    --code-bg: #ffffff;
    --ok-text: #1b6b45;
    --err-text: #a8241a;
    --warn-text: #7d4a00;
    --dot-ok: #1b8a55;
    --focus: #2446c8;
    --name-claude: #2446c8;
    --name-codex: #2446c8;
    --name-cursor: #2446c8;
    --name-antigravity: #2446c8;
    --name-other: #2446c8;
    --shadow-lg: 0 16px 40px rgba(28, 29, 31, 0.18);
    --radius: 14px;
    --radius-box: 24px;
    --side: 244px;
    --sep: ", ";
  }
  [data-theme="chat"] {
    color-scheme: dark;
    --font-sans: "Rubik", "Geist", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
    --bg: #0e1517;
    --main: #0e1517;
    --sidebar: #142023;
    --card: #1b292d;
    --popover: #1b292d;
    --muted-bg: #203035;
    --hover: rgba(255, 255, 255, 0.05);
    --input: #203035;
    --btn: #203035;
    --btn-border: transparent;
    --border: #24363a;
    --border-strong: #3d5358;
    --scrim: rgba(5, 10, 11, 0.66);
    --text: #e6eeec;
    --text-secondary: #e6eeec;
    --muted: #9fb1ae;
    --primary: #1f7a6b;
    --primary-fg: #ffffff;
    --nav-bg: #24363a;
    --nav-fg: #ffffff;
    --seg-bg: #1f7a6b;
    --seg-fg: #ffffff;
    --mine: #17594f;
    --mine-meta: #b9ddd5;
    --stop-bg: #4a2428;
    --stop-fg: #ffc2bd;
    --stop-border: transparent;
    --code-bg: #14211f;
    --ok-text: #7fdcca;
    --err-text: #ffb0a9;
    --warn-text: #f2c572;
    --dot-ok: #7fdcca;
    --focus: #7fdcca;
    --name-claude: #f7bd8f;
    --name-codex: #8fdc9f;
    --name-cursor: #cdbcf8;
    --name-antigravity: #a5d1f8;
    --name-other: #e6eeec;
    --shadow-lg: 0 20px 50px rgba(0, 0, 0, 0.55);
    --radius: 14px;
    --radius-box: 20px;
    --side: 308px;
    --sep: ", ";
  }

  * { box-sizing: border-box; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
  ::-webkit-scrollbar { width: 6px; height: 6px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 99px; }
  html, body {
    margin: 0; padding: 0; height: 100%;
    background: var(--bg); color: var(--text);
    font-family: var(--font-sans);
    font-size: 14px; line-height: 1.5;
    text-rendering: optimizeLegibility;
    -webkit-text-size-adjust: 100%;
    -webkit-font-smoothing: antialiased;
    -moz-osx-font-smoothing: grayscale;
  }
  [data-theme="soft"], [data-theme="soft"] body, [data-theme="chat"], [data-theme="chat"] body { font-size: 15px; }
  button, input, select, textarea { font: inherit; color: inherit; }
  button { cursor: pointer; }
  button:disabled { cursor: not-allowed; opacity: 0.5; }
  [hidden] { display: none !important; }
  :focus-visible { outline: 2px solid var(--focus); outline-offset: 1px; }
  .conv-item:focus-visible, .content:focus-visible, .log-pre:focus-visible, .room-feed:focus-visible { outline-offset: -2px; }  /* these boxes cut off what is outside */
  @media (prefers-reduced-motion: reduce) {
    *, *::before, *::after { transition-duration: 0.01ms !important; animation-duration: 0.01ms !important; animation-iteration-count: 1 !important; }
  }

  .shell { display: flex; height: 100vh; height: 100dvh; overflow: hidden; }

  /* Sidebar */
  .sidebar {
    width: var(--sidebar-w, var(--side)); min-width: 200px; max-width: 440px; flex-shrink: 0;
    background: var(--sidebar);
    display: flex; flex-direction: column;
    transition: width 0.16s ease, min-width 0.16s ease, opacity 0.16s ease;
    overflow: hidden;
  }
  .sidebar.resizing { transition: none; user-select: none; }
  @media (min-width: 901px) {
    .shell .sidebar.collapsed { width: 0; min-width: 0; margin: 0; padding: 0; border: 0; opacity: 0; pointer-events: none; visibility: hidden; }
  }
  .resizer {
    width: 5px; flex-shrink: 0; cursor: col-resize; background: transparent;
    margin-left: -2px; margin-right: -3px; z-index: 20; position: relative;
    transition: background 0.12s;
  }
  .resizer:hover, .resizer.active, .resizer:focus-visible { background: var(--border-strong); }
  .sidebar.collapsed + .resizer { display: none; }
  .sidebar-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-shrink: 0; }
  .brand { font-weight: 600; font-size: 15px; }
  .live-chip { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--muted); }
  .live-dot { width: 6px; height: 6px; border-radius: 50%; background: var(--dot-ok); flex-shrink: 0; }
  .live-chip.offline .live-dot { background: var(--warn-text); }
  .live-chip.offline { color: var(--warn-text); }
  .sidebar-nav { display: flex; flex-shrink: 0; }
  .nav-btn { border: 0; background: transparent; color: var(--muted); text-align: left; border-radius: var(--radius); }
  .nav-btn:hover { background: var(--hover); color: var(--text); }
  .nav-btn.active { background: var(--nav-bg); color: var(--nav-fg); font-weight: 500; }
  .nav-backdrop { display: none; }
  .sidebar-label { display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--muted); flex-shrink: 0; }
  .conv-list { flex: 1; min-height: 0; overflow-y: auto; display: flex; flex-direction: column; }
  .conv-item {
    display: flex; align-items: center; justify-content: space-between; gap: 10px; flex-shrink: 0;
    border-radius: var(--radius); cursor: pointer; color: var(--muted);
  }
  .conv-item:hover { background: var(--hover); }
  .conv-item.selected { background: var(--nav-bg); color: var(--nav-fg); }
  .conv-name { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; }
  .conv-time { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; white-space: nowrap; flex-shrink: 0; }
  .conv-err { color: var(--err-text); }
  .conv-letter, .conv-sub { display: none; }
  .conv-more { padding: 8px; }
  .conv-more .btn { width: 100%; }
  .sidebar-foot { display: flex; flex-wrap: wrap; align-items: center; gap: 4px; flex-shrink: 0; }
  .side-stats { display: none; flex: 1 1 100%; font-size: 13.5px; color: var(--muted); }
  .quota {
    flex: 1 1 100%; min-width: 0; display: flex; flex-direction: column; gap: 3px; padding: 8px; text-align: left;
    border: 0; border-radius: var(--radius); background: transparent; font-size: 13px;
  }
  .quota:hover { background-image: linear-gradient(var(--hover), var(--hover)); }
  .quota-title { font-size: 12px; color: var(--muted); }
  .quota-line { display: grid; grid-template-columns: 17px minmax(0, 1fr) auto minmax(48px, auto); align-items: center; column-gap: 8px; font-variant-numeric: tabular-nums; }
  .quota-name { display: flex; gap: 6px; min-width: 0; }
  .quota-name > span:first-child { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .quota-when, .quota-asof { color: var(--muted); font-size: 12px; white-space: nowrap; }
  .quota-when { text-align: right; }
  .quota-asof { grid-column: 2 / -1; }
  .quota-unknown { color: var(--muted); }
  .quota .low, .quota-box .low, .quota-mark { color: var(--warn-text); font-weight: 600; }

  /* Main area */
  .main { flex: 1; display: flex; flex-direction: column; min-width: 0; min-height: 0; background: var(--main); }
  .topbar { padding: 10px var(--pad); flex-shrink: 0; display: flex; align-items: center; gap: 8px 10px; min-height: 56px; }
  .crumb { flex: 1 1 0; min-width: 0; }
  .crumb-text { margin: 0; font-size: 15px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .crumb-sub { color: var(--muted); font-size: 13px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .crumb-sub.on { color: var(--ok-text); }

  /* Controls */
  .search {
    height: 32px; width: 210px; min-width: 0; padding: 0 12px; background: var(--input);
    border: 1px solid var(--btn-border); border-radius: var(--radius);
  }
  .search::placeholder, .room-input::placeholder, .composer textarea::placeholder { color: var(--muted); opacity: 1; }
  .btn {
    min-height: 32px; padding: 0 12px; border-radius: var(--radius); flex-shrink: 0;
    background: var(--btn); border: 1px solid var(--btn-border); color: var(--text);
    display: inline-flex; align-items: center; justify-content: center; gap: 6px; white-space: nowrap;
  }
  .btn:hover:not(:disabled) { background-image: linear-gradient(var(--hover), var(--hover)); }
  .btn.ghost { border-color: transparent; background-color: transparent; color: var(--muted); }
  .btn.ghost:hover { color: var(--text); }
  .btn.sm { min-height: 28px; padding: 0 10px; font-size: 13px; }
  .btn.icon { width: 32px; padding: 0; }
  /* The menu's button: an arrow to where the menu goes, and its name while the menu is hidden */
  .menu-btn svg { width: 19px; height: 19px; }
  .menu-btn[aria-expanded="true"] .to-show, .menu-btn[aria-expanded="false"] .to-hide, .menu-btn[aria-expanded="true"] span { display: none; }
  .shell .topbar .btn.menu-btn[aria-expanded="false"] { width: auto; padding: 0 12px; }
  .btn.primary { background: var(--primary); color: var(--primary-fg); border-color: transparent; font-weight: 600; }
  .btn.destructive { background: var(--stop-bg); color: var(--stop-fg); border-color: var(--stop-border); }
  .btn svg { width: 16px; height: 16px; flex-shrink: 0; }
  .topbar .btn:not(.icon) svg, .btn.primary svg { display: none; }
  .pill-count {
    min-width: 18px; height: 18px; padding: 0 5px; border-radius: 99px;
    background: var(--primary); color: var(--primary-fg); font-size: 11px; font-weight: 600;
    display: inline-flex; align-items: center; justify-content: center;
  }
  .popover-wrap { position: relative; }
  .popover {
    position: absolute; top: calc(100% + 8px); right: 0; z-index: 50;
    width: 268px; max-width: calc(100vw - 24px); padding: 16px; border-radius: var(--radius-box);
    background: var(--popover); border: 1px solid var(--border-strong);
    box-shadow: var(--shadow-lg); display: none; flex-direction: column; gap: 14px;
  }
  .popover.open { display: flex; }
  .popover.menu { width: auto; min-width: 170px; padding: 8px; gap: 2px; }
  .popover.menu .btn { justify-content: flex-start; border-color: transparent; background-color: transparent; }
  .popover.menu .btn.destructive { color: var(--err-text); }
  .popover-end { display: flex; justify-content: flex-end; }
  .field { display: flex; flex-direction: column; gap: 6px; min-width: 0; }
  .field label { font-size: 13px; color: var(--muted); }
  .select, .room-input {
    min-height: 34px; padding: 0 10px; border-radius: var(--radius); width: 100%; min-width: 0;
    background-color: var(--input); border: 1px solid var(--border-strong);
  }
  select option, select optgroup { background-color: var(--popover); color: var(--text); }

  /* Content scroll */
  .content { flex: 1; min-height: 0; overflow-y: auto; }
  .content.fill { display: flex; flex-direction: column; overflow: hidden; }
  .container { width: 100%; }
  .content.fill .container { flex: 1; min-height: 0; display: flex; flex-direction: column; }

  .kpi-grid { display: flex; flex-wrap: wrap; }
  .kpi-val { font-variant-numeric: tabular-nums; }

  .offline-bar { padding: 8px var(--pad); font-size: 13px; color: var(--warn-text); flex-shrink: 0; }
  .offline-bar:empty { display: none; }

  /* Folder permission requests: above every tab, until answered */
  .perm-bar { display: flex; flex-direction: column; gap: 8px; max-height: 45vh; max-height: 45dvh; overflow-y: auto; flex-shrink: 0; }
  .perm-bar:not(:empty) { padding: 12px var(--pad); }
  .perm {
    flex-shrink: 0; display: flex; align-items: center; gap: 10px 16px; flex-wrap: wrap; padding: 12px 16px;
    background: var(--card); border: 1px solid var(--warn-text); border-radius: var(--radius);
  }
  .perm-text { flex: 1 1 320px; min-width: 0; }
  .perm-text .role { vertical-align: middle; margin-right: 4px; }
  .perm-text code { display: block; margin-top: 4px; overflow-wrap: anywhere; font-family: var(--font-mono); font-size: 13px; }
  .perm-note { margin-top: 4px; font-size: 13px; color: var(--muted); }
  .perm-actions { display: flex; gap: 8px; flex-wrap: wrap; }

  /* Messages. The parts are the same in every theme; each theme arranges them. */
  .stream, .room-feed { display: flex; flex-direction: column; }
  .empty { margin: 64px auto; text-align: center; max-width: 440px; padding: 0 28px; color: var(--muted); }
  .empty h3 { margin: 0 0 6px; font-size: 17px; font-weight: 600; color: var(--text); }
  .empty p { margin: 0; }
  .empty code { font-family: var(--font-mono); font-size: 13px; }

  .card { position: relative; flex-shrink: 0; min-width: 0; --surface: var(--main); }
  .from-claude { --caller: var(--name-claude); }
  .from-codex { --caller: var(--name-codex); }
  .from-cursor { --caller: var(--name-cursor); }
  .from-antigravity { --caller: var(--name-antigravity); }
  .from-other { --caller: var(--name-other); }
  .avatar { display: none; }
  .role { display: inline-flex; align-items: center; gap: 9px; font-weight: 500; min-width: 0; }
  .role.err { color: var(--err-text); }
  .role-dot { width: 7px; height: 7px; margin: 0 5px; border-radius: 50%; flex-shrink: 0; background: var(--caller, var(--name-other)); }
  .role-dot.error { background: var(--err-text); }
  .role-dot.fallback { background: var(--warn-text); }
  /* Agent logos ship with Parlens (icons/), served by this viewer like the fonts. */
  .role-icon { width: 17px; height: 17px; flex-shrink: 0; background: center / contain no-repeat; }
  .role-icon.claude { background-image: url("/icons/claude.svg"); }
  .role-icon.codex { background-image: url("/icons/codex.svg"); }
  .role-icon.antigravity { background-image: url("/icons/antigravity.svg"); }
  .role-icon.parlens { background-image: url("/icons/parlens.svg"); }
  .role-icon.cursor {  /* one-colour logo: takes the text colour, so it shows in every theme */
    background: currentColor;
    -webkit-mask: url("/icons/cursor.svg") center / contain no-repeat;
    mask: url("/icons/cursor.svg") center / contain no-repeat;
  }
  .meta { font-size: 12px; color: var(--muted); font-variant-numeric: tabular-nums; }
  .meta > span + span::before { content: var(--sep); white-space: pre; }

  /* Details and Copy: shown at the message the pointer or the focus is on */
  .acts {
    position: absolute; top: -14px; right: 12px; z-index: 5; display: flex; padding: 2px; border-radius: var(--radius);
    background: var(--popover); border: 1px solid var(--border-strong); opacity: 0; pointer-events: none;
  }
  .acts .btn { min-height: 26px; padding: 0 9px; font-size: 13px; }
  .card:hover > .acts, .card:focus-within > .acts { opacity: 1; pointer-events: auto; }
  .card:first-child > .acts { top: 4px; }
  @media (hover: none) {
    .acts { position: static; opacity: 1; pointer-events: auto; border: 0; background: transparent; padding: 0; margin: 4px 0 -6px -9px; }
  }

  .flags, .info { display: flex; flex-wrap: wrap; gap: 4px 6px; margin-top: 8px; }
  .badge {
    display: inline-flex; align-items: center; min-height: 23px; padding: 1px 9px; border-radius: 99px;
    font-size: 12.5px; background: var(--muted-bg); color: var(--text-secondary); border: 0; overflow-wrap: anywhere;
  }
  .badge.clickable { cursor: pointer; font-family: var(--font-mono); }
  .badge.ok { color: var(--ok-text); }
  .badge.err { color: var(--err-text); }
  .badge.wait { color: var(--warn-text); }

  .card-body { color: var(--text-secondary); overflow-wrap: anywhere; min-width: 0; }
  .side-r .card-body { color: var(--text); }
  .more-btn { margin-top: 6px; width: fit-content; padding: 0; border: 0; background: transparent; color: var(--focus); font-size: 13px; }
  .files { margin-top: 8px; font-family: var(--font-mono); font-size: 12.5px; min-width: 0; }
  .files ul { margin: 0; padding: 0; list-style: none; display: flex; flex-wrap: wrap; gap: 4px 18px; word-break: break-all; color: var(--muted); }
  .files summary { cursor: pointer; width: fit-content; color: var(--muted); }
  .files summary + ul { margin-top: 6px; }
  .files .new { color: var(--ok-text); }
  .files .gone { color: var(--err-text); }
  .card-body.collapsed { max-height: 220px; overflow: hidden; position: relative; }
  .card-body.collapsed::after {
    content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 64px;
    background: linear-gradient(transparent, var(--surface)); pointer-events: none;
  }
  .card-body p { margin: 0 0 9px; }
  .card-body > :last-child { margin-bottom: 0; }
  .card-body > :first-child { margin-top: 0; }
  .card-body h1, .card-body h2, .card-body h3, .card-body h4 { margin: 14px 0 6px; color: var(--text); font-weight: 600; }
  .card-body h1 { font-size: 18px; } .card-body h2 { font-size: 16px; } .card-body h3, .card-body h4 { font-size: 15px; }
  .card-body ul, .card-body ol { margin: 4px 0 10px; padding-left: 20px; }
  .card-body blockquote { margin: 8px 0; padding: 0 0 0 14px; color: var(--muted); font-style: italic; }
  .card-body code {
    background: var(--muted-bg); color: var(--text); padding: 1.5px 5px; border-radius: 5px;
    font-family: var(--font-mono); font-size: 0.9em;
  }
  .side-r .card-body code { background: var(--code-bg); }
  .code-wrap { margin: 10px 0; border-radius: min(var(--radius), 12px); overflow: hidden; background: var(--code-bg); }
  .code-bar { display: flex; align-items: center; justify-content: space-between; padding: 4px 6px 0 14px; font-size: 12px; color: var(--muted); font-family: var(--font-mono); }
  .code-wrap pre { margin: 0; padding: 4px 14px 12px; overflow-x: auto; font-family: var(--font-mono); font-size: 13px; line-height: 1.6; tab-size: 2; }
  .code-wrap pre code, .side-r .code-wrap pre code { background: none; padding: 0; color: var(--text-secondary); font-size: inherit; }

  /* A run that has not answered yet, and notes of the room or the bridge */
  .card.pending { display: flex; align-items: center; flex-wrap: wrap; gap: 2px 20px; }
  .card.pending .card-body { flex: 1 1 200px; color: var(--muted); }
  .card.pending .card-body.late { color: var(--warn-text); }
  .role .run { width: 7px; height: 7px; border-radius: 50%; background: var(--dot-ok); animation: pulse 1.4s ease-in-out infinite; }
  @keyframes pulse { 50% { opacity: 0.25; } }

  .card.msg-note.failed .card-body { color: var(--err-text); }

  /* Rooms */
  .room-panel { display: none; flex-direction: column; flex: 1; min-height: 0; }
  .room-panel.active { display: flex; }
  .agent-bar { flex-shrink: 0; }
  .agent-bar:not(:has(.room-settings:not([hidden]))) { display: none; }
  .room-form {
    display: none; grid-template-columns: minmax(0, 1fr) minmax(0, 1.4fr) auto; gap: 12px; align-items: end;
    margin: 12px var(--pad); padding: 16px; border-radius: var(--radius-box); background: var(--card); flex-shrink: 0;
  }
  .room-form.open { display: grid; }
  .room-form .field.folder, .room-form .field.agents { grid-column: span 2; }
  .room-form .note { color: var(--muted); font-size: 13px; }
  .members { display: inline-flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  button.member {
    display: inline-flex; align-items: center; gap: 7px; min-height: 32px; padding: 0 12px; border-radius: 99px;
    border: 1px solid var(--border-strong); background: transparent; color: var(--muted);
  }
  button.member[aria-pressed="true"] { color: var(--text); border-color: var(--focus); }
  .room-feed { flex: 1; overflow-y: auto; min-height: 0; }
  .composer { flex-shrink: 0; display: flex; flex-direction: column; gap: 10px; }
  .composer-top { display: flex; align-items: center; gap: 6px 10px; flex-wrap: wrap; }
  .seg-label { display: none; }
  .seg { display: inline-flex; flex-wrap: wrap; gap: 4px; }
  .seg button { border: 0; background: transparent; color: var(--muted); min-height: 28px; padding: 0 10px; border-radius: 5px; font-size: 13px; }
  .seg button:hover { color: var(--text); }
  .seg button.active { background: var(--seg-bg); color: var(--seg-fg); }
  .room-hint { font-size: 13px; color: var(--muted); }
  .composer-row { display: flex; gap: 10px; align-items: flex-end; }
  .composer textarea {
    flex: 1; min-width: 0; min-height: 44px; max-height: 180px; resize: none; field-sizing: content;
    padding: 9px 14px; border-radius: var(--radius); background: var(--input); border: 1px solid var(--btn-border); font-size: 15px; line-height: 1.5;
  }
  .composer .btn.primary { min-height: 44px; padding: 0 20px; }

  /* The agents of a room and their settings: a list in the side column, chips above the messages
     where there is no side column */
  .room-side { display: none; width: 276px; flex-shrink: 0; overflow-y: auto; flex-direction: column; }
  .shell.room-side-on .room-side { display: flex; }
  .room-side h2 { margin: 0; font-size: 13px; font-weight: 500; color: var(--muted); }
  .rs-agent { position: relative; }
  .rs-btn { width: 100%; display: flex; align-items: center; gap: 9px; border: 0; background: transparent; text-align: left; min-width: 0; }
  .rs-mark { display: flex; flex-shrink: 0; }
  .rs-now { color: var(--muted); font-size: 12.5px; min-width: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  .rs-warn { color: var(--warn-text); }
  .rs-panel { display: flex; flex-direction: column; gap: 10px; }
  .rs-panel .note { font-size: 13px; color: var(--muted); }
  .rs-end { display: flex; flex-wrap: wrap; gap: 6px; }
  .rs-join { display: flex; flex-wrap: wrap; gap: 6px; }
  .side-files ul { margin: 0; padding: 0; list-style: none; font-family: var(--font-mono); font-size: 12.5px; line-height: 1.9; word-break: break-all; color: var(--text-secondary); }
  .side-files .new { color: var(--ok-text); }
  .side-files .gone { color: var(--err-text); }
  .agent-bar .room-settings { display: flex; flex-wrap: wrap; gap: 8px; }
  .agent-bar .rs-btn { min-height: 38px; padding: 0 14px 0 12px; border-radius: 99px; background: var(--btn); border: 1px solid var(--btn-border); }
  .agent-bar .rs-name { display: none; }
  .agent-bar .rs-now { font-size: 13.5px; color: var(--text); }
  .agent-bar .rs-panel {
    position: absolute; top: calc(100% + 6px); left: 0; z-index: 40; width: 260px; max-width: calc(100vw - 32px); padding: 16px;
    border-radius: var(--radius-box); background: var(--popover); border: 1px solid var(--border-strong); box-shadow: var(--shadow-lg);
  }

  /* npm logs */
  .logs-panel { display: none; flex-direction: column; flex: 1; min-height: 0; }
  .logs-panel.active { display: flex; }
  .log-bar { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; flex-shrink: 0; }
  .log-bar .select { width: auto; min-width: 260px; }
  .log-buttons { display: flex; gap: 8px; margin-left: auto; }
  .log-pre {
    margin: 0; flex: 1; min-height: 160px; overflow: auto; font-family: var(--font-mono);
    font-size: 13px; line-height: 1.75; tab-size: 2; white-space: pre-wrap; overflow-wrap: anywhere; color: var(--text-secondary);
  }
  .log-time { color: var(--muted); }
  .log-warn { color: var(--warn-text); }
  .log-err { color: var(--err-text); }

  /* Dialogs */
  .ask {
    width: min(420px, calc(100vw - 32px)); padding: 22px; border: 1px solid var(--border-strong); border-radius: var(--radius-box);
    background: var(--popover); color: var(--text); box-shadow: var(--shadow-lg);
  }
  .ask::backdrop { background: var(--scrim); }
  .ask p { margin: 0 0 14px; overflow-wrap: anywhere; }
  .ask .room-input { margin-bottom: 14px; }
  .ask-buttons { display: flex; justify-content: flex-end; gap: 8px; }
  .ask.themes { width: min(800px, calc(100vw - 32px)); }
  .themes h2 { margin: 0 0 16px; font-size: 20px; line-height: 1.25; font-weight: 600; }
  .themes .quota-hint { margin: -10px 0 18px; color: var(--muted); }
  .ask.themes.quota-dialog { width: min(440px, calc(100vw - 32px)); }
  .quota-list { display: flex; flex-direction: column; gap: 20px; }
  .quota-box { display: grid; grid-template-columns: minmax(0, 1fr) minmax(72px, auto) minmax(92px, auto); gap: 4px 16px; align-items: baseline; font-variant-numeric: tabular-nums; }
  .quota-box .quota-head { grid-column: 1 / -1; display: flex; align-items: center; justify-content: space-between; gap: 10px; }
  .quota-box .quota-left { text-align: right; }
  .quota-box .quota-group, .quota-box .quota-note { grid-column: 1 / -1; color: var(--muted); font-size: 13px; }
  .theme-list { display: grid; grid-template-columns: repeat(auto-fit, minmax(210px, 1fr)); gap: 14px; }
  .theme-card {
    padding: 10px 10px 13px; display: flex; flex-direction: column; gap: 11px; text-align: left;
    border: 2px solid transparent; border-radius: min(var(--radius-box), 16px); background: var(--input);
  }
  .theme-card:hover { border-color: var(--border-strong); }
  .theme-card[aria-pressed="true"] { border-color: var(--focus); }
  .theme-text { display: flex; align-items: center; justify-content: space-between; gap: 8px; padding: 0 4px; }
  .theme-text b { display: block; font-weight: 600; }
  .theme-text small { font-size: 13.5px; color: var(--muted); }
  .theme-on { padding: 3px 11px; border-radius: 99px; background: var(--primary); color: var(--primary-fg); font-size: 13px; font-weight: 600; }
  .theme-foot { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px; margin-top: 18px; font-size: 13.5px; color: var(--muted); }
  /* Small pictures of the themes: the same in every theme, so their colours are fixed. */
  .thumb { height: 112px; display: flex; overflow: hidden; border-radius: 9px; box-shadow: 0 0 0 1px rgba(128, 128, 128, 0.35); }
  .thumb i { display: block; height: 7px; border-radius: 3px; flex-shrink: 0; }
  .thumb-side { flex: 0 0 26%; padding: 12px 8px; display: flex; flex-direction: column; gap: 8px; }
  .thumb-main { flex: 1; padding: 10px 12px; display: flex; flex-direction: column; justify-content: center; gap: 8px; }
  .thumb-side i:nth-child(1) { width: 80%; } .thumb-side i:nth-child(2) { width: 60%; } .thumb-side i:nth-child(3) { width: 70%; }
  .thumb-main i { height: 18px; border-radius: 7px; width: 50%; align-self: flex-end; }
  .thumb-main i:nth-child(2) { height: 26px; width: 74%; align-self: flex-start; }
  .thumb-main i:nth-child(3) { width: 38%; }
  .thumb.plain { background: #0c0d0f; } .thumb.plain .thumb-side { border-right: 1px solid #2a2d33; } .thumb.plain .thumb-side i { background: #3a3d43; }
  .thumb.plain .thumb-main { gap: 14px; }
  .thumb.plain .thumb-main i { height: 7px; border-radius: 3px; align-self: flex-start; width: 62%; background: #7d8087; box-shadow: 0 10px 0 -3px #24272c; }
  .thumb.plain .thumb-main i:nth-child(2) { width: 86%; } .thumb.plain .thumb-main i:nth-child(3) { width: 48%; }
  .thumb.soft { background: #ececea; } .thumb.soft .thumb-side i { background: #c4c4c0; }
  .thumb.soft .thumb-main { margin: 7px 7px 7px 0; border-radius: 9px; background: #ffffff; }
  .thumb.soft .thumb-main i { background: #c3d0fb; } .thumb.soft .thumb-main i:nth-child(2) { background: #e7e7e4; }
  .thumb.chat { background: #0e1517; } .thumb.chat .thumb-side { background: #1a2a2e; } .thumb.chat .thumb-side i { background: #3d5358; }
  .thumb.chat .thumb-main i { background: #1f7a6b; border-radius: 9px 9px 2px 9px; } .thumb.chat .thumb-main i:nth-child(2) { background: #2b3e43; border-radius: 9px 9px 9px 2px; }

  /* --- Theme "plain": thin lines, no boxes, one dense row per message --- */
  [data-theme="plain"] .sidebar { border-right: 1px solid var(--border); padding: 0 12px 12px; }
  [data-theme="plain"] .sidebar-head { height: 56px; padding: 0 8px; }
  [data-theme="plain"] .sidebar-nav { flex-direction: column; margin: 4px 0 22px; }
  [data-theme="plain"] .nav-btn { padding: 7px 8px; }
  [data-theme="plain"] .sidebar-label { padding: 0 0 6px 8px; min-height: 30px; font-size: 12px; }
  [data-theme="plain"] #sessionCount { padding-right: 8px; }
  [data-theme="plain"] .conv-item { padding: 6px 8px; }
  [data-theme="plain"] .sidebar-foot { padding-top: 10px; font-size: 13px; }
  [data-theme="plain"] .sidebar-foot .btn { background-color: var(--card); color: var(--text-secondary); }
  [data-theme="plain"] .sidebar-foot .btn:hover { color: var(--text); }
  [data-theme="plain"] #themeBtn { flex: 1 1 100%; }
  [data-theme="plain"] #autoScrollBtn { flex: 1 1 auto; }
  [data-theme="plain"] .topbar { border-bottom: 1px solid var(--border); }
  [data-theme="plain"] .crumb { display: flex; align-items: baseline; gap: 12px; }
  [data-theme="plain"] .crumb-text { flex: 0 0 auto; max-width: 75%; }
  [data-theme="plain"] .crumb-sub { flex: 0 1 auto; min-width: 0; }
  [data-theme="plain"] .kpi-grid { gap: 4px 32px; padding: 11px var(--pad); border-bottom: 1px solid var(--border); font-size: 13px; }
  [data-theme="plain"] .kpi { display: flex; gap: 8px; }
  [data-theme="plain"] .kpi-label { color: var(--muted); order: -1; }
  [data-theme="plain"] .kpi-val { font-weight: 500; }
  [data-theme="plain"] .offline-bar, [data-theme="plain"] .perm-bar:not(:empty) { border-bottom: 1px solid var(--border); }
  [data-theme="plain"] .stream, [data-theme="plain"] .room-feed { gap: 14px; padding: 20px var(--pad); }
  [data-theme="plain"] .card {
    --surface: var(--card); align-self: flex-start; max-width: min(820px, 88%); padding: 11px 16px 13px;
    border: 1px solid var(--border-strong); border-radius: 10px; background: var(--surface);
    display: grid; grid-template-columns: auto minmax(0, 1fr); column-gap: 20px; row-gap: 5px;
  }
  [data-theme="plain"] .card > * { grid-column: 1 / -1; }
  [data-theme="plain"] .card > .role { grid-column: 1; }
  [data-theme="plain"] .card > .meta { grid-column: 2; justify-self: end; line-height: 21px; }
  [data-theme="plain"] .card.side-r { align-self: flex-end; --surface: var(--mine); border-color: rgba(143, 184, 255, 0.3); }
  [data-theme="plain"] .card.side-r > .meta { color: var(--mine-meta); }
  [data-theme="plain"] .card-body :not(pre) > code, [data-theme="plain"] .card .badge { background: var(--code-bg); }
  [data-theme="plain"] .card.msg-note { --surface: var(--main); border-style: dashed; }
  [data-theme="plain"] .card.msg-note:not(.failed) .card-body { color: var(--muted); }
  [data-theme="plain"] .card.pending { display: flex; padding: 7px 8px 7px 16px; }
  [data-theme="plain"] .card.pending .btn.destructive { border-color: transparent; background: transparent; }
  [data-theme="plain"] .role .suffix { display: none; }
  [data-theme="plain"] .agent-bar { padding: 10px var(--pad); border-bottom: 1px solid var(--border); }
  [data-theme="plain"] .agent-bar .rs-btn { min-height: 32px; border-radius: var(--radius); }
  [data-theme="plain"] .composer { padding: 14px var(--pad) 20px; border-top: 1px solid var(--border); }
  [data-theme="plain"] .room-side { padding: 18px 20px; gap: 26px; border-left: 1px solid var(--border); }
  [data-theme="plain"] .room-side section { display: flex; flex-direction: column; gap: 6px; }
  [data-theme="plain"] .room-side .rs-agent { border-bottom: 1px solid var(--border); }
  [data-theme="plain"] .room-side .rs-btn { padding: 8px 0; }
  [data-theme="plain"] .room-side .rs-now { margin-left: auto; }
  [data-theme="plain"] .room-side .rs-panel { padding: 4px 0 14px; }
  [data-theme="plain"] .room-side .rs-join { padding-top: 10px; }
  [data-theme="plain"] .side-stat { display: flex; justify-content: space-between; gap: 12px; font-size: 13px; color: var(--muted); }
  [data-theme="plain"] .side-stat b { order: 1; font-weight: 400; color: var(--text); font-variant-numeric: tabular-nums; }
  [data-theme="plain"] .log-bar { padding: 10px var(--pad); border-bottom: 1px solid var(--border); }
  [data-theme="plain"] .log-pre { padding: 18px var(--pad); }

  /* --- Theme "soft": light, rounded cards on a grey ground --- */
  [data-theme="soft"] .shell { padding: 20px; gap: 0; }
  [data-theme="soft"] .sidebar { margin-right: 18px; }
  [data-theme="soft"] .resizer { margin-left: -14px; margin-right: 9px; }
  [data-theme="soft"] .sidebar-head { padding: 8px 12px 26px; }
  [data-theme="soft"] .brand { font-size: 20px; font-weight: 700; }
  [data-theme="soft"] .live-chip { padding: 3px 11px; border-radius: 99px; background: var(--popover); font-size: 13px; font-weight: 500; }
  [data-theme="soft"] .live-chip:not(.offline) { color: var(--ok-text); }
  [data-theme="soft"] .live-chip:not(.offline) .live-dot { display: none; }
  [data-theme="soft"] .sidebar-nav { flex-direction: column; gap: 4px; margin-bottom: 24px; }
  [data-theme="soft"] .nav-btn { padding: 10px 14px; }
  [data-theme="soft"] .nav-btn.active { font-weight: 600; }
  [data-theme="soft"] .sidebar-label { padding: 0 0 6px 14px; min-height: 32px; font-size: 13px; font-weight: 600; }
  [data-theme="soft"] #sessionCount { padding-right: 14px; }
  [data-theme="soft"] #newRoomToggleBtn { background-color: var(--popover); }
  [data-theme="soft"] .conv-list { gap: 4px; }
  [data-theme="soft"] .conv-item { padding: 9px 14px; color: var(--text); font-weight: 500; }
  [data-theme="soft"] .conv-item.selected { background: var(--popover); color: var(--text); font-weight: 600; }
  [data-theme="soft"] .conv-time { font-size: 13px; font-weight: 400; }
  [data-theme="soft"] .conv-count { display: none; }
  [data-theme="soft"] .sidebar-foot { gap: 8px; padding-top: 12px; font-size: 14px; }
  [data-theme="soft"] .sidebar-foot .btn { min-height: 40px; background-color: var(--muted-bg); font-size: 14px; }
  [data-theme="soft"] #themeBtn { flex: 1 1 100%; justify-content: flex-start; padding: 0 14px; background-color: var(--popover); font-weight: 600; }
  [data-theme="soft"] #autoScrollBtn { flex: 1; }
  [data-theme="soft"] .quota { padding: 11px 14px; gap: 4px; background-color: var(--popover); font-size: 14px; }
  [data-theme="soft"] .quota-title { font-size: 13px; font-weight: 600; }
  [data-theme="soft"] .main { border-radius: var(--radius-box); overflow: hidden; }
  [data-theme="soft"] .topbar { padding: 20px var(--pad) 12px; }
  [data-theme="soft"] .crumb-text { font-size: 24px; line-height: 1.2; font-weight: 700; }
  [data-theme="soft"] .crumb-sub { font-size: 14px; }
  [data-theme="soft"] .topbar .btn, [data-theme="soft"] .search { min-height: 40px; border-radius: 99px; padding: 0 18px; font-weight: 500; }
  [data-theme="soft"] .search { font-weight: 400; }
  [data-theme="soft"] .topbar .btn.icon { width: 40px; padding: 0; }
  [data-theme="soft"] .kpi-grid { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; padding: 4px var(--pad) 16px; }
  [data-theme="soft"] .kpi { padding: 13px 18px; border-radius: 18px; background: var(--input); display: flex; flex-direction: column; }
  [data-theme="soft"] .kpi-val { font-size: 23px; line-height: 1.2; font-weight: 700; }
  [data-theme="soft"] .kpi-label { font-size: 13.5px; color: var(--muted); }
  [data-theme="soft"] .kpi.err { background: var(--stop-bg); }
  [data-theme="soft"] .kpi.err .kpi-label { color: var(--err-text); }
  [data-theme="soft"] .stream, [data-theme="soft"] .room-feed { gap: 12px; padding: 4px var(--pad) 24px; }
  [data-theme="soft"] .card {
    --surface: var(--card); align-self: flex-start; max-width: min(680px, 100%); padding: 13px 18px 14px; border-radius: 18px; background: var(--surface);
    display: grid; grid-template-columns: auto minmax(0, 1fr); column-gap: 10px;
  }
  [data-theme="soft"] .card > * { grid-column: 1 / -1; }
  [data-theme="soft"] .card > .role { grid-column: 1; font-weight: 600; }
  [data-theme="soft"] .card > .meta { grid-column: 2; font-size: 13px; line-height: 22px; }
  [data-theme="soft"] .card > .role > .role-icon, [data-theme="soft"] .card > .role > .role-dot { display: none; }
  [data-theme="soft"] .card.side-r { align-self: flex-end; --surface: var(--mine); }
  [data-theme="soft"] .card.side-r > .role { color: var(--name-other); }
  [data-theme="soft"] .card.msg-note { align-self: center; font-size: 14px; }
  [data-theme="soft"] .card.pending { --surface: var(--mine); display: grid; grid-template-columns: minmax(0, 1fr) auto; min-width: min(330px, 100%); column-gap: 16px; }
  [data-theme="soft"] .card.pending > .role, [data-theme="soft"] .card.pending > .card-body { grid-column: 1; }
  [data-theme="soft"] .card.pending > .card-body { font-size: 13.5px; }
  [data-theme="soft"] .card.pending > .btn { grid-column: 2; grid-row: 1 / span 2; align-self: center; min-height: 40px; border-radius: 99px; background: var(--popover); font-weight: 600; }
  [data-theme="soft"] .files ul { width: fit-content; padding: 6px 13px; border-radius: 12px; background: var(--code-bg); }
  [data-theme="soft"] .files { font-size: 13px; }
  [data-theme="soft"] .badge { background: var(--popover); }
  [data-theme="soft"] .agent-bar { padding: 0 var(--pad) 12px; }
  [data-theme="soft"] .composer { margin: 0 20px 20px; padding: 12px; border-radius: 20px; background: var(--input); }
  [data-theme="soft"] .seg { gap: 6px; }
  [data-theme="soft"] .seg button { min-height: 34px; padding: 0 14px; border-radius: 99px; background: var(--popover); color: var(--text); font-size: 14px; font-weight: 500; }
  [data-theme="soft"] .seg button.active { background: var(--seg-bg); color: var(--seg-fg); }
  [data-theme="soft"] .composer textarea { min-height: 48px; padding: 11px 18px; background: var(--popover); font-size: 16px; }
  [data-theme="soft"] .composer .btn.primary { min-height: 48px; padding: 0 24px; }
  [data-theme="soft"] .room-side { gap: 16px; margin-left: 20px; }
  [data-theme="soft"] .room-side section { padding: 18px 20px; border-radius: var(--radius-box); background: var(--main); display: flex; flex-direction: column; gap: 10px; flex-shrink: 0; }
  [data-theme="soft"] .room-side h2 { font-size: 17px; font-weight: 700; color: var(--text); }
  [data-theme="soft"] .room-side .rs-btn { display: grid; grid-template-columns: 38px minmax(0, 1fr); column-gap: 12px; padding: 5px 0; }
  [data-theme="soft"] .room-side .rs-mark {
    grid-row: 1 / span 2; width: 38px; height: 38px; border-radius: 13px; border: 1px solid var(--border-strong); background: var(--popover);
    display: flex; align-items: center; justify-content: center;
  }
  [data-theme="soft"] .room-side .rs-name { font-weight: 600; line-height: 1.3; }
  [data-theme="soft"] .room-side .rs-now { font-size: 13.5px; }
  [data-theme="soft"] .room-side .rs-panel { padding: 6px 0 10px; }
  [data-theme="soft"] .room-side .role-icon { width: 21px; height: 21px; }
  [data-theme="soft"] .room-side .role-icon.codex { width: 31px; height: 31px; }  /* it has a wide margin of its own */
  [data-theme="soft"] .side-stats-list { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
  [data-theme="soft"] .side-stat { display: flex; flex-direction: column; font-size: 13.5px; color: var(--muted); }
  [data-theme="soft"] .side-stat b { font-size: 22px; line-height: 1.2; font-weight: 700; color: var(--text); }
  [data-theme="soft"] .log-bar { padding: 4px var(--pad) 14px; }
  [data-theme="soft"] .log-pre { margin: 0 var(--pad) var(--pad); padding: 18px 22px; border-radius: 18px; background: var(--card); }

  /* --- Theme "chat": bubbles, like a messenger --- */
  [data-theme="chat"] .sidebar-head { min-height: 38px; padding: 20px 20px 14px; }
  [data-theme="chat"] .brand { font-size: 19px; }
  [data-theme="chat"] .live-chip { font-size: 13.5px; }
  [data-theme="chat"] .live-chip:not(.offline) { color: var(--ok-text); }
  [data-theme="chat"] .live-chip:not(.offline) .live-dot { display: none; }
  [data-theme="chat"] #newRoomToggleBtn { min-height: 38px; padding: 0 16px; border-radius: 99px; background: var(--primary); color: var(--primary-fg); font-size: 15px; font-weight: 500; }
  [data-theme="chat"] .shell.on-room .live-chip:not(.offline) { display: none; }
  [data-theme="chat"] .sidebar-nav { gap: 4px; margin: 0 16px 14px; padding: 4px; border-radius: 12px; background: var(--bg); font-size: 14px; }
  [data-theme="chat"] .nav-btn { flex: 1; padding: 7px 4px; text-align: center; border-radius: 9px; }
  [data-theme="chat"] .sidebar-label { display: none; }
  [data-theme="chat"] .conv-item { display: grid; grid-template-columns: 44px minmax(0, 1fr) auto; column-gap: 13px; row-gap: 0; padding: 10px 20px; border-radius: 0; color: var(--text); }
  [data-theme="chat"] .conv-item.selected { background: var(--muted-bg); color: var(--text); }
  [data-theme="chat"] .conv-letter {
    grid-row: 1 / span 2; width: 44px; height: 44px; border-radius: 50%; color: var(--primary-fg);
    display: flex; align-items: center; justify-content: center; font-weight: 600;
  }
  .tone-0 { background: #b4543a; } .tone-1 { background: #3f6fb5; } .tone-2 { background: #7a5bb0; }
  .tone-3 { background: #8a6a1f; } .tone-4 { background: #2f7d57; } .tone-5 { background: #5a6b70; }
  [data-theme="chat"] .conv-name { font-weight: 500; }
  [data-theme="chat"] .conv-time { font-size: 13px; }
  [data-theme="chat"] .conv-time .conv-count, [data-theme="chat"] .conv-time .conv-err { display: none; }
  [data-theme="chat"] .conv-sub { display: block; grid-column: 2 / -1; font-size: 13.5px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  [data-theme="chat"] .sidebar-foot { gap: 8px; padding: 14px 20px 18px; }
  [data-theme="chat"] .sidebar-foot .btn { min-height: 37px; border-radius: 99px; font-size: 14px; }
  [data-theme="chat"] #themeBtn { flex: 1; }
  [data-theme="chat"] .side-stats { display: block; }
  [data-theme="chat"] .quota { padding: 11px 15px; gap: 5px; border-radius: 16px; background-color: var(--card); font-size: 14px; }
  [data-theme="chat"] .quota-title, [data-theme="chat"] .quota-when, [data-theme="chat"] .quota-asof { font-size: 13px; }
  [data-theme="chat"] .topbar { padding: 12px var(--pad); background: var(--sidebar); min-height: 70px; }
  [data-theme="chat"] .crumb-text { font-size: 18px; line-height: 1.3; }
  [data-theme="chat"] .crumb-sub { font-size: 13.5px; }
  [data-theme="chat"] .topbar .btn, [data-theme="chat"] .search { min-height: 40px; border-radius: 99px; padding: 0 16px; }
  [data-theme="chat"] .topbar .btn.icon { width: 40px; padding: 0; }
  [data-theme="chat"] .topbar .btn.destructive { font-weight: 500; }
  [data-theme="chat"] .kpi-grid { display: none; }
  [data-theme="chat"] .offline-bar, [data-theme="chat"] .perm-bar { background: var(--sidebar); }
  [data-theme="chat"] .stream, [data-theme="chat"] .room-feed { gap: 10px; padding: 22px var(--pad); }
  [data-theme="chat"] .card {
    --surface: var(--card); align-self: flex-start; max-width: min(640px, calc(100% - 44px)); margin-left: 44px;
    padding: 9px 15px 10px; border-radius: 5px 18px 18px 18px; background: var(--surface); display: flex; flex-direction: column;
  }
  [data-theme="chat"] .card > .role { font-size: 13.5px; font-weight: 600; color: var(--caller, var(--name-antigravity)); }
  [data-theme="chat"] .card > .role > .role-icon, [data-theme="chat"] .card > .role > .role-dot { display: none; }
  [data-theme="chat"] .card > .role.err { color: var(--err-text); }
  [data-theme="chat"] .card > .meta { order: 9; margin-top: 2px; font-size: 12.5px; text-align: right; }
  [data-theme="chat"] .avatar {
    position: absolute; left: -44px; top: 0; width: 34px; height: 34px; border-radius: 50%; background: #ffffff;
    display: flex; align-items: center; justify-content: center;
  }
  [data-theme="chat"] .avatar .role-icon { width: 19px; height: 19px; }
  [data-theme="chat"] .avatar .role-icon.codex, [data-theme="chat"] .agent-bar .rs-mark .role-icon.codex { width: 28px; height: 28px; }  /* it has a wide margin of its own */
  [data-theme="chat"] .avatar .role-icon.cursor { background: #142023; }
  [data-theme="chat"] .avatar .role-dot { background: #5a6b70; }
  [data-theme="chat"] .card.side-r { align-self: flex-end; margin-left: 0; margin-right: 44px; border-radius: 18px 5px 18px 18px; --surface: var(--mine); }
  [data-theme="chat"] .card.side-r > .avatar { left: auto; right: -44px; }
  [data-theme="chat"] .card.side-r > .meta { color: var(--mine-meta); }
  [data-theme="chat"] .card.msg-me { margin-right: 0; }
  [data-theme="chat"] .card.msg-me > .role, [data-theme="chat"] .card.msg-me > .avatar { display: none; }
  [data-theme="chat"] .card.msg-note { align-self: center; margin: 0; max-width: min(640px, 100%); border-radius: 14px; font-size: 14px; }
  [data-theme="chat"] .card.msg-note > .avatar, [data-theme="chat"] .card.msg-note > .role:not(.err) { display: none; }
  [data-theme="chat"] .card.pending { flex-direction: row; gap: 4px 14px; padding: 6px 6px 6px 15px; border-radius: 18px; min-height: 40px; }
  [data-theme="chat"] .card.pending > .role { position: absolute; width: 1px; height: 1px; overflow: hidden; clip-path: inset(50%); }
  [data-theme="chat"] .card.pending > .card-body { flex: 1 1 auto; }
  [data-theme="chat"] .card.pending > .btn { min-height: 34px; border-radius: 99px; font-size: 14px; font-weight: 500; }
  [data-theme="chat"] .files { padding: 9px 13px; border-radius: 10px; background: var(--code-bg); font-size: 13px; }
  [data-theme="chat"] .files ul { flex-direction: column; gap: 3px; color: var(--text); }
  [data-theme="chat"] .side-r .badge { background: var(--code-bg); }
  [data-theme="chat"] .agent-bar { padding: 0 var(--pad) 12px; background: var(--sidebar); }
  [data-theme="chat"] .agent-bar .rs-btn { padding: 4px 15px 4px 5px; min-height: 40px; }
  [data-theme="chat"] .agent-bar .rs-mark { width: 31px; height: 31px; border-radius: 50%; background: #ffffff; display: flex; align-items: center; justify-content: center; flex-shrink: 0; }
  [data-theme="chat"] .composer { padding: 12px var(--pad) 20px; background: var(--sidebar); }
  [data-theme="chat"] .seg-label { display: inline; font-size: 14px; color: var(--muted); }
  [data-theme="chat"] .seg { gap: 6px; }
  [data-theme="chat"] .seg button { min-height: 34px; padding: 0 14px; border-radius: 99px; background: var(--btn); color: var(--text); font-size: 14px; }
  [data-theme="chat"] .seg button.active { background: var(--seg-bg); color: var(--seg-fg); font-weight: 500; }
  [data-theme="chat"] .composer textarea { min-height: 48px; padding: 11px 20px; border-radius: 24px; font-size: 16px; }
  [data-theme="chat"] .composer .btn.primary { width: 48px; min-height: 48px; padding: 0; border-radius: 50%; }
  [data-theme="chat"] .composer .btn.primary svg { display: block; width: 20px; height: 20px; }
  [data-theme="chat"] .composer .btn.primary span { display: none; }
  [data-theme="chat"] .log-bar { padding: 18px var(--pad) 12px; }
  [data-theme="chat"] .log-pre { margin: 0 var(--pad) var(--pad); padding: 18px 20px; border-radius: 18px; background: var(--card); }

  @media (max-width: 900px) {
    :root { --pad: 18px; }
    /* The sidebar slides over the page; the menu button opens it. */
    .shell .sidebar, .shell .sidebar.collapsed {
      position: fixed; inset: 0 auto 0 0; z-index: 60; width: min(310px, 86vw) !important; max-width: none; margin: 0;
      opacity: 1; pointer-events: auto; transform: translateX(-100%); visibility: hidden; transition: transform 0.18s ease, visibility 0s 0.18s;
    }
    .shell.nav-open .sidebar { transform: none; visibility: visible; transition: transform 0.18s ease; box-shadow: var(--shadow-lg); }
    .shell.nav-open .nav-backdrop { display: block; position: fixed; inset: 0; z-index: 55; background: var(--scrim); }
    .resizer { display: none; }
    .search { width: 150px; }
    [data-theme="soft"] .shell { padding: 10px; }
    [data-theme="soft"] .shell .sidebar { padding: 12px; }
    [data-theme="soft"] .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
    .room-form { grid-template-columns: minmax(0, 1fr); }
    .room-form .field.folder, .room-form .field.agents { grid-column: auto; }
  }
  @media (max-width: 600px) {
    :root { --pad: 14px; }
    .shell .topbar { flex-wrap: wrap; padding: 10px var(--pad); gap: 8px; }
    .topbar .crumb { flex: 1 1 calc(100% - 120px); }
    .search { flex: 1 1 90px; }
    .topbar .btn:not(.icon):not(.destructive) span:not(.pill-count) { display: none; }
    .topbar .btn:not(.icon):not(.destructive) svg { display: block; }
    [data-theme="plain"] .card { max-width: 95%; column-gap: 12px; padding: 10px 12px 11px; }
    .agent-bar .rs-agent { position: static; }  /* its panel starts at the left edge, not at the agent */
    .agent-bar .room-settings { position: relative; }
    [data-theme="soft"] .crumb-text { font-size: 20px; }
    [data-theme="soft"] .composer { margin: 0 10px 10px; }
    .log-bar .select { min-width: 0; flex: 1 1 100%; }
  }
</style>
</head>
<body>
<div class="shell" id="shell">
  <aside class="sidebar" translate="no" id="sidebar">
    <div class="sidebar-head" id="sidebarHead">
      <div class="brand">Parlens</div>
      <div id="statusPill" class="live-chip offline" role="status">
        <span class="live-dot"></span><span id="statusText">...</span>
      </div>
    </div>

    <nav class="sidebar-nav">
      <button id="tabStream" class="nav-btn active" data-tab="stream"></button>
      <button id="tabRoom" class="nav-btn" data-tab="room"></button>
      <button id="tabLogs" class="nav-btn" data-tab="logs"></button>
    </nav>

    <div class="sidebar-label" id="sidebarLabel">
      <span id="sidebarTitle">Conversations</span>
      <span id="sessionCount" style="font-variant-numeric:tabular-nums">0</span>
      <button id="newRoomToggleBtn" class="btn sm" aria-expanded="false" aria-controls="newRoomForm" hidden></button>
    </div>
    <div id="convList" class="conv-list"></div>

    <div class="sidebar-foot">
      <button id="quotaBtn" class="quota" aria-haspopup="dialog" hidden></button>
      <div id="sideStats" class="side-stats"></div>
      <button id="themeBtn" class="btn sm" aria-haspopup="dialog"></button>
      <button id="autoScrollBtn" class="btn sm"></button>
      <button id="langBtn" class="btn sm">EN</button>
    </div>
  </aside>
  <div id="navBackdrop" class="nav-backdrop"></div>
  <div id="sidebarResizer" class="resizer" role="separator" aria-orientation="vertical" aria-controls="sidebar" tabindex="0"></div>

  <main class="main">
    <header class="topbar" translate="no">
      <button id="toggleSidebarBtn" class="btn icon menu-btn" aria-controls="sidebar">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="18" height="18" rx="2"/><path d="M9 3v18"/><path class="to-hide" d="M16.5 9l-3 3 3 3"/><path class="to-show" d="M13.5 9l3 3-3 3"/></svg>
        <span id="menuLbl"></span>
      </button>
      <div class="crumb">
        <h1 id="crumbText" class="crumb-text"></h1>
        <div id="crumbSub" class="crumb-sub"></div>
      </div>
      <input id="searchInput" class="search" type="search">
      <div class="popover-wrap" id="filterWrap">
        <button id="filterBtn" class="btn" aria-expanded="false" aria-controls="filterPopover">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><polygon points="22 3 2 3 10 12.46 10 19 14 21 14 12.46 22 3"/></svg>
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
          <div class="popover-end"><button id="resetFiltersBtn" class="btn sm ghost">Reset</button></div>
        </div>
      </div>
      <button id="exportBtn" class="btn">
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
        <span id="exportBtnLbl">Export</span>
      </button>
      <div class="popover-wrap" id="roomMenuWrap" hidden>
        <button id="roomMenuBtn" class="btn icon" aria-expanded="false" aria-controls="roomMenu">
          <svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="5" cy="12" r="1.8"/><circle cx="12" cy="12" r="1.8"/><circle cx="19" cy="12" r="1.8"/></svg>
        </button>
        <div id="roomMenu" class="popover menu">
          <button id="roomRenameBtn" class="btn">Rename</button>
          <button id="roomDeleteBtn" class="btn destructive">Delete</button>
        </div>
      </div>
      <button id="roomStopBtn" class="btn destructive" hidden>Stop</button>
    </header>

    <div id="offlineBar" class="offline-bar" translate="no" role="status"></div>
    <div id="permissionBar" class="perm-bar" translate="no" role="alert"></div>
    <div class="content" id="contentScroll">
      <div class="container">
        <div id="streamSection">
          <div id="kpiGrid" class="kpi-grid" translate="no"></div>
          <div id="stream" class="stream"></div>
        </div>

        <div id="roomSection" class="room-panel">
          <div id="agentBar" class="agent-bar" translate="no"></div>
          <div id="newRoomForm" class="room-form" translate="no">
            <div class="field">
              <label id="roomNameLbl" for="roomNameInput">Room name</label>
              <input id="roomNameInput" class="room-input">
            </div>
            <div class="field folder">
              <label id="roomFolderLbl" for="roomFolderInput">Project folder</label>
              <input id="roomFolderInput" class="room-input">
            </div>
            <div class="field agents">
              <label id="roomAgentsLbl">Agents</label>
              <span class="members" id="roomAgentPicks" role="group" aria-labelledby="roomAgentsLbl"></span>
            </div>
            <button id="createRoomBtn" class="btn primary">Create</button>
          </div>

          <div id="roomFeed" class="room-feed" role="log" tabindex="0"></div>

          <div class="composer" translate="no">
            <div class="composer-top">
              <span class="seg-label" id="segLabel" aria-hidden="true"></span>
              <div class="seg" id="roomTargetSeg" role="group"></div>
              <span id="roomHint" class="room-hint" role="status"></span>
            </div>
            <div class="composer-row">
              <textarea id="roomInput" rows="1"></textarea>
              <button id="roomSendBtn" class="btn primary">
                <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M10 16V4M5 9l5-5 5 5"/></svg>
                <span id="roomSendLbl">Send</span>
              </button>
            </div>
          </div>
        </div>

        <div id="logsSection" class="logs-panel">
          <div class="log-bar" translate="no">
            <div id="npmLogTabs" class="seg" role="group"></div>
            <select id="npmLogSelect" class="select" hidden></select>
            <div class="log-buttons">
              <button id="refreshLogBtn" class="btn sm">Refresh</button>
              <button id="copyLogBtn" class="btn sm">Copy</button>
            </div>
          </div>
          <pre id="npmLogContent" class="log-pre" translate="no" tabindex="0"></pre>
        </div>
      </div>
    </div>
  </main>

  <aside id="roomSide" class="room-side" translate="no">
    <section id="sideAgents">
      <h2 id="sideAgentsLbl">Agents</h2>
      <div id="roomSettings" class="room-settings"></div>
    </section>
    <section id="sideFiles" class="side-files" hidden></section>
    <section id="sideRoom"></section>
  </aside>
</div>

<dialog id="themeDialog" class="ask themes" translate="no" aria-labelledby="themeTitle">
  <h2 id="themeTitle"></h2>
  <div id="themeList" class="theme-list" role="group" aria-labelledby="themeTitle"></div>
  <div class="theme-foot"><span id="themeNote"></span><button id="themeClose" class="btn"></button></div>
</dialog>

<dialog id="quotaDialog" class="ask themes quota-dialog" translate="no" aria-labelledby="quotaTitle">
  <h2 id="quotaTitle"></h2>
  <p id="quotaHint" class="quota-hint"></p>
  <div id="quotaList" class="quota-list"></div>
  <div class="theme-foot"><span></span><button id="quotaClose" class="btn"></button></div>
</dialog>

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
    tabStream: "Live stream",
    tabRoom: "Rooms",
    tabLogs: "npm logs",
    tabStreamShort: "Stream",
    tabLogsShort: "npm",
    themes: "Themes",
    themeNames: { plain: "Plain", soft: "Soft", chat: "Chat" },
    themeTexts: { plain: "Dark, plain boxes", soft: "Light, wide cards", chat: "Dark green, bubbles" },
    themeOn: "Selected",
    themeNote: "Your choice is kept in this browser.",
    close: "Close",
    details: "Details",
    sec: "s",
    tokens: "tokens",
    msgCount: "{n} messages",
    msgCountOne: "{n} message",
    errCount: "{n} failed",
    quota: "Quota left",
    quotaHint: "How much is left of each limit, and when it is renewed.",
    quotaAsOf: "as of {t}",
    quotaUnknown: "unknown",
    quotaRenewed: "renewed",
    quotaWeek: "Weekly",
    quotaDays: "{n} days",
    quotaDaysOne: "{n} day",
    quotaHours: "{n} hours",
    quotaHoursOne: "{n} hour",
    quotaMinutes: "{n} minutes",
    quotaOtherLow: "Another limit is almost used up",
    quotaGroups: { "Gemini Models": "Gemini models" },
    quotaClaude: "What you use in the Claude app is not seen here, so less may be left.",
    sideStream: "{t} tokens, {s} s on average, {n} failed",
    sideRoom: "This room: {t} tokens, {s} s on average",
    thisRoom: "This room",
    writing: "Writing: {a}",
    roomTo: "To",
    roomMenu: "Rename or delete the room",
    roomModeShort: { "plan": "read-only", "accept-edits": "can edit", "auto": "auto" },
    roomLeaveBtn: "Take out of the room",
    watchdogTip: "Parlens stops it after {m} minutes without a sign of life.",
    newRoom: "New room",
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
    roomEmpty: "Create a room to talk with your agents in one place.",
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
    everyone: "Everyone",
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
    roomInputPh: "Write a message",
    searchPh: "Search messages",
    filter: "Filter",
    folder: "Folder",
    eventType: "Event type",
    reset: "Reset",
    exportMd: "Export",
    autoScrollOn: "Auto-scroll on",
    autoScrollOff: "Auto-scroll off",
    conversations: "Conversations",
    allFolders: "All folders",
    allKinds: "All events",
    errorsOnly: "Errors & Cancelled",
    fallbacksOnly: "Model Fallbacks",
    sessions: "{n} sessions",
    sessionsOne: "{n} session",
    emptyTitle: "No conversation events yet",
    emptyBody: "When your MCP client (Claude, Codex, ...) calls <code>ask_agy</code>, <code>analyze_files</code>, or <code>adversarial_review</code>, turns stream here live.",
    working: "{a} is working",
    waiting: "Waiting for response...",
    cancelJob: "Cancel",
    cancelling: "Cancelling...",
    copy: "Copy",
    copied: "Copied",
    expand: "Expand",
    collapse: "Collapse",
    refresh: "Refresh",
    noLogs: "No npm log files yet.",
    kpiTokens: "Tokens",
    kpiCache: "cache hit",
    kpiMsgs: "Messages",
    kpiLatency: "Average time",
    kpiRunning: "running",
    kpiErrors: "Errors",
    kpiCancelled: "cancelled",
    newSession: "new session",
    showMore: "Show more",
    loadingConv: "Loading conversation…",
    lastSignal: "last sign of life {t} ago",
    stepsDone: "{n} steps",
    stepsDoneOne: "{n} step",
    noReply: "No response recorded — the process may have ended (e.g. bridge restarted).",
    totalAll: "all time",
    mcpClient: "MCP client",
    permAsk: "wants to work in this folder:",
    permNote: "This includes everything inside it, and changing files or running commands there if a tool does that. After you allow it, tell the agent to try again.",
    permSession: "Allow for this session",
    permAlways: "Always allow",
    menu: "Menu",
    menuShow: "Show the menu",
    menuHide: "Hide the menu",
    langTip: "Language: English / Turkish",
    themeTip: "Choose how Parlens looks",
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
    searchRoomPh: "Search this room",
    searchLogPh: "Search this log",
    roomTargets: "Who gets the message",
    roomOptionsFailed: "The model lists could not be loaded.",
    roomSettingsNote: "{a}: {s}. Applies from its next turn.",
    roomWaitingDesktop: "Waiting for Claude: ask Claude Desktop to read this room and answer in it.",
    roomFailed: "{a}, error: {r}",
    roomInterrupted: "Parlens was closed before {a} had answered. Send the message again.",
    roomInterruptedFiles: "It may already have changed files.",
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
    tabStream: "Canlı akış",
    tabRoom: "Odalar",
    tabLogs: "npm logları",
    tabStreamShort: "Akış",
    tabLogsShort: "npm",
    themes: "Temalar",
    themeNames: { plain: "Sade", soft: "Yumuşak", chat: "Sohbet" },
    themeTexts: { plain: "Koyu, sade kutular", soft: "Açık, geniş kartlar", chat: "Koyu yeşil, baloncuklu" },
    themeOn: "Seçili",
    themeNote: "Seçimin bu tarayıcıda saklanır.",
    close: "Kapat",
    details: "Ayrıntı",
    sec: "sn",
    tokens: "token",
    msgCount: "{n} mesaj",
    msgCountOne: "{n} mesaj",
    errCount: "{n} hata",
    quota: "Kalan kota",
    quotaHint: "Her sınırdan ne kadar kaldığı ve ne zaman yenileneceği.",
    quotaAsOf: "{t} itibarıyla",
    quotaUnknown: "bilinmiyor",
    quotaRenewed: "yenilendi",
    quotaWeek: "Haftalık",
    quotaDays: "{n} günlük",
    quotaDaysOne: "{n} günlük",
    quotaHours: "{n} saatlik",
    quotaHoursOne: "{n} saatlik",
    quotaMinutes: "{n} dakikalık",
    quotaOtherLow: "Başka bir sınır bitmek üzere",
    quotaGroups: { "Gemini Models": "Gemini modelleri", "Claude and GPT models": "Claude ve GPT modelleri" },
    quotaClaude: "Claude uygulamasında harcadığın burada görünmez, yani daha az kalmış olabilir.",
    sideStream: "{t} token, ortalama {s} sn, {n} hata",
    sideRoom: "Bu odada {t} token, ortalama {s} sn",
    thisRoom: "Bu oda",
    writing: "Yazıyor: {a}",
    roomTo: "Kime",
    roomMenu: "Odayı yeniden adlandır veya sil",
    roomModeShort: { "plan": "salt okunur", "accept-edits": "yazabilir", "auto": "auto" },
    roomLeaveBtn: "Odadan çıkar",
    watchdogTip: "{m} dakika hareket olmazsa Parlens onu durdurur.",
    newRoom: "Yeni oda",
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
    roomEmpty: "Ajanlarınla tek yerde konuşmak için bir oda oluştur.",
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
    everyone: "Herkes",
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
    roomInputPh: "Mesaj yaz",
    searchPh: "Mesajlarda ara",
    filter: "Filtre",
    folder: "Klasör",
    eventType: "Olay türü",
    reset: "Sıfırla",
    exportMd: "İndir",
    autoScrollOn: "Oto-kaydır açık",
    autoScrollOff: "Oto-kaydır kapalı",
    conversations: "Konuşmalar",
    allFolders: "Tüm klasörler",
    allKinds: "Tüm olaylar",
    errorsOnly: "Hata & İptal",
    fallbacksOnly: "Model Fallback",
    sessions: "{n} oturum",
    sessionsOne: "{n} oturum",
    emptyTitle: "Henüz konuşma kaydı yok",
    emptyBody: "MCP istemcin (Claude, Codex, ...) <code>ask_agy</code>, <code>analyze_files</code> veya <code>adversarial_review</code> çağırdığında akış burada canlı görünür.",
    working: "{a} çalışıyor",
    waiting: "Yanıt bekleniyor...",
    cancelJob: "İptal Et",
    cancelling: "İptal ediliyor...",
    copy: "Kopyala",
    copied: "Kopyalandı",
    expand: "Genişlet",
    collapse: "Daralt",
    refresh: "Yenile",
    noLogs: "Henüz npm log dosyası yok.",
    kpiTokens: "Token",
    kpiCache: "cache oranı",
    kpiMsgs: "Mesaj",
    kpiLatency: "Ortalama süre",
    kpiRunning: "aktif iş",
    kpiErrors: "Hata",
    kpiCancelled: "iptal",
    newSession: "yeni oturum",
    showMore: "Daha fazla göster",
    loadingConv: "Konuşma yükleniyor…",
    lastSignal: "son hareket {t} önce",
    stepsDone: "{n} adım",
    stepsDoneOne: "{n} adım",
    noReply: "Yanıt kaydı yok — süreç sonlanmış olabilir (örn. köprü yeniden başlatıldı).",
    totalAll: "tüm zamanlar",
    mcpClient: "MCP istemcisi",
    permAsk: "bu klasörde çalışmak istiyor:",
    permNote: "İçindeki her şey, araca göre dosya değiştirme ve komut çalıştırma da dahildir. İzin verdikten sonra ajana tekrar denemesini söyle.",
    permSession: "Bu oturumda izin ver",
    permAlways: "Her zaman izin ver",
    menu: "Menü",
    menuShow: "Menüyü göster",
    menuHide: "Menüyü gizle",
    langTip: "Dil: Türkçe / İngilizce",
    themeTip: "Parlens'in görünümünü seç",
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
    searchRoomPh: "Bu odada ara",
    searchLogPh: "Bu logda ara",
    roomTargets: "Mesaj kime gidiyor",
    roomOptionsFailed: "Model listeleri yüklenemedi.",
    roomSettingsNote: "{a}: {s}. Bir sonraki turundan itibaren geçerli.",
    roomWaitingDesktop: "Claude bekleniyor: Claude Desktop'tan bu odayı okuyup burada cevap vermesini iste.",
    roomFailed: "{a}, hata: {r}",
    roomInterrupted: "{a} cevap veremeden Parlens kapandı. Mesajı yeniden gönder.",
    roomInterruptedFiles: "Dosyalarda değişiklik yapmış olabilir.",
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

// The looks to choose from. Before 3.0.0 there were only "dark" and "light".
const THEMES = ["plain", "soft", "chat"];
const OLD_THEMES = new Map([["dark", "plain"], ["light", "soft"]]);
function themeFrom(saved) {
  return THEMES.includes(saved) ? saved : OLD_THEMES.get(saved) || "plain";
}

const state = {
  lang: localStorage.getItem("agy_viewer_lang") || (navigator.language.startsWith("tr") ? "tr" : "en"),
  theme: themeFrom(localStorage.getItem("agy_viewer_theme")),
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
  openInfo: new Set(),    // messages whose details are open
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
  quota: [],              // /api/quota: what is left, per agent
  roomOptions: null,      // /api/room-options
  roomOptionsLoading: false,
  roomOpenAgent: "",      // whose settings are open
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
  const same = (el) => el.id === had.id && ["conv", "room", "act", "seq", "id", "agent", "field", "target", "log", "look"].every(k => el.dataset[k] === had.dataset[k]);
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
  newRoomToggleBtn: document.getElementById("newRoomToggleBtn"),
  sidebarHead: document.getElementById("sidebarHead"),
  sidebarLabel: document.getElementById("sidebarLabel"),
  sideStats: document.getElementById("sideStats"),
  crumbSub: document.getElementById("crumbSub"),
  roomMenuWrap: document.getElementById("roomMenuWrap"),
  roomMenuBtn: document.getElementById("roomMenuBtn"),
  roomMenu: document.getElementById("roomMenu"),
  agentBar: document.getElementById("agentBar"),
  roomSide: document.getElementById("roomSide"),
  sideAgents: document.getElementById("sideAgents"),
  sideAgentsLbl: document.getElementById("sideAgentsLbl"),
  sideFiles: document.getElementById("sideFiles"),
  sideRoom: document.getElementById("sideRoom"),
  segLabel: document.getElementById("segLabel"),
  roomSendLbl: document.getElementById("roomSendLbl"),
  npmLogTabs: document.getElementById("npmLogTabs"),
  themeDialog: document.getElementById("themeDialog"),
  quotaBtn: document.getElementById("quotaBtn"),
  quotaDialog: document.getElementById("quotaDialog"),
  quotaTitle: document.getElementById("quotaTitle"),
  quotaHint: document.getElementById("quotaHint"),
  quotaList: document.getElementById("quotaList"),
  quotaClose: document.getElementById("quotaClose"),
  themeTitle: document.getElementById("themeTitle"),
  themeList: document.getElementById("themeList"),
  themeNote: document.getElementById("themeNote"),
  themeClose: document.getElementById("themeClose"),
  roomRenameBtn: document.getElementById("roomRenameBtn"),
  roomDeleteBtn: document.getElementById("roomDeleteBtn"),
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

const NARROW = window.matchMedia("(max-width: 900px)");
const WIDE = window.matchMedia("(min-width: 1180px)");  // room for a third column
function applyTheme() {
  document.documentElement.setAttribute("data-theme", state.theme);
  placeParts();
}
// Two parts have another place in some themes.
function placeParts() {
  const inRoom = state.tab === "room";
  const side = inRoom && state.theme !== "chat" && WIDE.matches && Boolean(state.roomMeta);
  els.shell.classList.toggle("on-room", inRoom);
  els.shell.classList.toggle("room-side-on", side);
  const agentsIn = side ? els.sideAgents : els.agentBar;
  if (els.roomSettings.parentElement !== agentsIn) agentsIn.append(els.roomSettings);
  const newRoomIn = state.theme === "chat" ? els.sidebarHead : els.sidebarLabel;
  if (els.newRoomToggleBtn.parentElement !== newRoomIn) newRoomIn.append(els.newRoomToggleBtn);
  els.newRoomToggleBtn.hidden = !inRoom;
  els.sessionCount.hidden = inRoom;
}
WIDE.addEventListener("change", placeParts);
applyTheme();

// Sidebar collapse & drag-resize (200px - 440px)
const SIDEBAR_MIN = 200, SIDEBAR_MAX = 440;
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
  els.toggleSidebarBtn.title = t(open ? "menuHide" : "menuShow");
  els.toggleSidebarBtn.setAttribute("aria-label", els.toggleSidebarBtn.title);
  document.getElementById("menuLbl").textContent = t("menu");
}
function setSidebarWidth(w, save) {
  w = Math.max(SIDEBAR_MIN, Math.min(SIDEBAR_MAX, w));
  document.documentElement.style.setProperty("--sidebar-w", `${w}px`);
  els.sidebarResizer.setAttribute("aria-valuenow", String(w));
  if (save) localStorage.setItem("agy_sidebar_w", String(w));
}
function resetSidebarWidth() {  // to the width the theme has
  document.documentElement.style.removeProperty("--sidebar-w");
  localStorage.removeItem("agy_sidebar_w");
  els.sidebarResizer.setAttribute("aria-valuenow", String(els.sidebar.offsetWidth));
}
function initSidebarControls() {
  const savedW = Number(localStorage.getItem("agy_sidebar_w"));
  els.sidebarResizer.setAttribute("aria-valuemin", String(SIDEBAR_MIN));
  els.sidebarResizer.setAttribute("aria-valuemax", String(SIDEBAR_MAX));
  if (savedW >= SIDEBAR_MIN && savedW <= SIDEBAR_MAX) setSidebarWidth(savedW);
  else els.sidebarResizer.setAttribute("aria-valuenow", String(els.sidebar.offsetWidth));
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
    setSidebarWidth(e.clientX - els.sidebar.getBoundingClientRect().left);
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
    if (step) setSidebarWidth(els.sidebar.offsetWidth + step, true); else resetSidebarWidth();
  });
  els.sidebarResizer.addEventListener("dblclick", resetSidebarWidth);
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
    `<div class="code-wrap" translate="no"><div class="code-bar"><span>${escHtml(blk.lang)}</span><button class="btn sm ghost" data-act="copy-code">${t("copy")}</button></div><pre><code>${escHtml(blk.code)}</code></pre></div>`;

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

// Do something that changes the height of messages, and show the same ones as before.
function keepPlace(box, list, change) {
  const atEnd = box.scrollHeight - box.scrollTop - box.clientHeight < 80;
  const offset = (el) => el.getBoundingClientRect().top - box.getBoundingClientRect().top;
  const i = [...list.children].findIndex(el => offset(el) + el.getBoundingClientRect().bottom - el.getBoundingClientRect().top > 0);
  const from = i < 0 ? 0 : offset(list.children[i]);
  change();
  if (atEnd) box.scrollTop = box.scrollHeight;
  else if (list.children[i]) box.scrollTop += offset(list.children[i]) - from;
}
// The messages of the open page and what scrolls them.
function keepMessagesPlace(change) {
  if (state.tab === "room") keepPlace(els.roomFeed, els.roomFeed, change);
  else keepPlace(els.contentScroll, els.stream, change);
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

function toggleInfo(key) {
  if (!state.openInfo.delete(key)) state.openInfo.add(key);
  if (state.tab === "room") renderRoomFeedDom(); else render();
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
  "info": btn => toggleInfo(btn.dataset.id),
  "cancel-job": btn => cancelJob(btn, btn.dataset.job),
  "permission": btn => answerPermission(btn),
  "stop-agent": btn => stopRoom(btn, { agent: btn.dataset.agent }),
};

function copyMessage(btn, messages) {
  const msg = messages.find(m => String(m._seq) === btn.dataset.seq);
  if (msg) copyToClipboard(btn, String(msg.text || ""));
}

// One message, in every theme: the parts are the same, the theme arranges them. `name` is only
// who wrote it; everything else that is known about it is in `info` and shown on demand.
function messageHtml({ cls, mark, name, nameTip, ts, facts = [], flags = [], info = [], infoKey, copy, seq, body, bodyCls = "", more = "", files = "" }) {
  const open = info.length > 0 && state.openInfo.has(infoKey);
  const meta = [`<span class="time" title="${escHtml(fmtFull(ts))}">${escHtml(fmtTime(ts))}</span>`, ...facts.map(f => `<span>${escHtml(f)}</span>`)];
  return `
    <article class="card ${cls}">
      <span class="avatar" aria-hidden="true">${mark}</span>
      <span class="role" translate="no"${nameTip ? ` title="${escHtml(nameTip)}"` : ""}>${mark}${name}</span>
      <span class="meta" translate="no">${meta.join("")}</span>
      <div class="card-body ${bodyCls}">${body}</div>
      ${more}${files}
      ${flags.length ? `<div class="flags" translate="no">${flags.join("")}</div>` : ""}
      ${open ? `<div class="info" translate="no">${info.join("")}</div>` : ""}
      <div class="acts" translate="no">
        ${info.length ? `<button class="btn sm ghost" data-act="info" data-id="${escHtml(infoKey)}" aria-expanded="${open}">${t("details")}</button>` : ""}
        <button class="btn sm ghost" data-act="${copy}" data-seq="${escHtml(seq)}">${t("copy")}</button>
      </div>
    </article>
  `;
}
const badge = (text, cls = "", tip = "") => `<span class="badge ${cls}"${tip ? ` title="${escHtml(tip)}"` : ""}>${escHtml(text)}</span>`;
const seconds = (n) => `${n.toLocaleString(locale(), { minimumFractionDigits: 1, maximumFractionDigits: 1 })} ${t("sec")}`;
const count = (n) => n.toLocaleString(locale());

// What a running agent does, as one line; amber once half of the watchdog window passed in silence.
function showLive(el, run, elapsed, idle) {
  const parts = [run?.current || t("waiting")];
  if (run) parts.push(counted("stepsDone", run.steps || 0));
  if (!isNaN(elapsed)) parts.push(fmtDur(elapsed));
  if (idle >= 10) parts.push(t("lastSignal").replace("{t}", fmtDur(idle)));
  el.textContent = parts.join(" · ");
  const limit = run?.watchdog_idle_s || 0;
  el.title = limit ? t("watchdogTip").replace("{m}", Math.round(limit / 60)) : "";
  el.classList.toggle("late", Boolean(limit) && idle > limit / 2);
}

document.addEventListener("click", (e) => {
  const btn = e.target.closest?.("[data-act]");
  if (btn && Object.hasOwn(CARD_ACTIONS, btn.dataset.act)) CARD_ACTIONS[btn.dataset.act](btn);
});

// Who sent a request: the MCP client's own name (see caller.py). Lines logged before callers
// were recorded have no `caller` at all and were always shown as Claude.
const isClaudeApp = ev => /^local-agent-mode-/i.test(ev.caller?.client || "");  // logged as unknown before 3.0.1
function callerName(ev) {
  if (!("caller" in ev) || isClaudeApp(ev)) return "Claude";
  return ev.caller?.name || t("mcpClient");
}

function callerKind(ev) {
  if (!("caller" in ev) || isClaudeApp(ev)) return "claude";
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
    hour: "2-digit", minute: "2-digit", hour12: false,
  });
}
function fmtFull(iso) {
  const d = new Date(iso || NaN);
  return isNaN(d.getTime()) ? "" : d.toLocaleString(locale());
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
  const short = state.theme === "chat";
  els.tabStream.textContent = t(short ? "tabStreamShort" : "tabStream");
  els.tabRoom.textContent = t("tabRoom");
  els.tabLogs.textContent = t(short ? "tabLogsShort" : "tabLogs");
  updateHeading();
  renderThemes();
  renderQuota();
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
  els.roomSendLbl.textContent = t("send");
  els.roomSendBtn.setAttribute("aria-label", t("send"));
  els.segLabel.textContent = t("roomTo");
  els.roomAgentsLbl.textContent = t("roomAgents");
  els.sideAgentsLbl.textContent = t("roomAgents");
  renderRoomSide();
  renderRoomMembers();
  renderRoomPicks();
  els.roomInput.placeholder = t("roomInputPh");
  els.sidebarTitle.textContent = t(state.tab === "room" ? "tabRoom" : "conversations");
  els.themeBtn.textContent = t("themes");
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
    [els.langBtn, "langTip"], [els.sidebarResizer, "resizerTip"], [els.roomMenuBtn, "roomMenu"],
  ]) { el.title = t(key); el.setAttribute("aria-label", t(key)); }
  syncMenuButton();
  els.themeBtn.title = t("themeTip");
  els.autoScrollBtn.title = t("autoScrollTip");
  els.autoScrollBtn.setAttribute("aria-pressed", String(state.autoScroll));
  els.searchInput.setAttribute("aria-label", searchPh);
  els.roomFeed.setAttribute("aria-label", t("tabRoom"));
  els.npmLogContent.setAttribute("aria-label", t("tabLogs"));
  els.roomTargetSeg.setAttribute("aria-label", t("roomTargets"));
  els.roomInput.setAttribute("aria-label", t("roomInputPh"));
  els.npmLogTabs.setAttribute("aria-label", t("tabLogs"));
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
  const { tokens, cache, errs, cancelled, elapsedSum, elapsedN } = countKPIs(eventsForStats);
  const denom = tokens + cache;
  const cachePct = denom > 0 ? ((cache / denom) * 100).toFixed(1) : "0.0";
  const average = elapsedN > 0 ? elapsedSum / elapsedN : 0;
  const allTime = state.globalStats ? ` · ${count(state.globalStats.total_tokens || 0)} ${t("totalAll")}` : "";
  const kpi = (value, label, tip, cls = "") =>
    `<div class="kpi ${cls}" title="${escHtml(tip)}"><span class="kpi-val">${escHtml(value)}</span><span class="kpi-label">${escHtml(t(label))}</span></div>`;
  setHtml(els.kpiGrid, kpi(count(tokens), "kpiTokens", `${cachePct}% ${t("kpiCache")}${allTime}`)
    + kpi(count(eventsForStats.length), "kpiMsgs", counted("sessions", state.convTotal))
    + kpi(seconds(average), "kpiLatency", `${state.runningJobsCount} ${t("kpiRunning")}`)
    + kpi(count(errs), "kpiErrors", `${cancelled} ${t("kpiCancelled")}`, errs ? "err" : ""));
  if (state.tab === "stream") els.sideStats.textContent = fill("sideStream", { t: count(tokens), s: seconds(average).split(" ")[0], n: count(errs) });
}

function fill(key, values) { return t(key).replace(/\{(\w+)\}/g, (_, k) => values[k]); }
function counted(key, n) { return fill(n === 1 ? `${key}One` : key, { n }); }  // "1 step", "2 steps"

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
  return (key.startsWith("turn:") || key.startsWith("seq:")) ? t("newSession") : key.slice(0, 4);
}

const TONES = 6;
function letterHtml(name) {
  const tone = [...String(name)].reduce((n, c) => (n * 31 + c.codePointAt(0)) >>> 0, 7) % TONES;
  return `<span class="conv-letter tone-${tone}" aria-hidden="true">${escHtml((String(name).trim()[0] || "?").toLocaleUpperCase(locale()))}</span>`;
}
function sideItem({ attr, id, selected, tip, name, letter, time, sub }) {
  return `
    <div class="conv-item ${selected ? "selected" : ""}" data-${attr}="${escHtml(id)}" title="${escHtml(tip || "")}" role="button" tabindex="0"${selected ? ' aria-current="true"' : ""}>
      ${letterHtml(letter)}<span class="conv-name">${escHtml(name)}</span><span class="conv-time">${time}</span><span class="conv-sub">${sub}</span>
    </div>
  `;
}

// Sidebar: the rooms in the room tab, else the conversations (lightweight summaries only).
function renderSidebar() {
  els.sessionCount.textContent = String(state.convTotal);
  if (state.tab === "room") { renderRoomList(); return; }
  const parts = state.convs.map(g => {
    const failed = g.errors ? `<span class="conv-err">${escHtml(fill("errCount", { n: g.errors }))}</span>` : "";
    return sideItem({
      attr: "conv", id: g.key, selected: state.selectedConv === g.key, tip: g.preview, letter: folderName(g.folder),
      name: `${folderName(g.folder)} · ${shortConvId(g.key)}`,
      time: `${failed ? `<span class="conv-err">${escHtml(fill("errCount", { n: g.errors }))} · </span>` : `<span class="conv-count">${g.count} · </span>`}${escHtml(fmtConvDate(g.last_ts))}`,
      sub: `${failed ? `${failed}, ` : ""}${escHtml(counted("msgCount", g.count))}`,
    });
  });
  if (state.convs.length < state.convTotal) {
    parts.push(`<div class="conv-more"><button class="btn sm ghost" id="showMoreConvBtn">${t("showMore")} (${state.convTotal - state.convs.length})</button></div>`);
  }
  updateHeading();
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
function renderRoomList() {
  patchList(els.convList, state.rooms.map(rm => sideItem({
    attr: "room", id: rm.room_id, selected: rm.room_id === state.selectedRoom, tip: rm.folder, name: rm.name, letter: rm.name,
    time: escHtml(fmtConvDate(rm.updated_at || rm.created_at)), sub: escHtml(folderName(rm.folder)),
  })));
  els.convList.querySelectorAll(".conv-item").forEach(el => { el.onclick = () => openRoom(el.dataset.room); });
}

// The title above the messages, and a line about it: the folder, or who is writing in the room.
function updateHeading() {
  let title = t("tabLogs"), sub = state.npmLogs.length && state.selectedLog ? state.selectedLog : "", on = false;
  if (state.tab === "stream") {
    const conv = state.convs.find(g => g.key === state.selectedConv);
    title = conv ? `${folderName(conv.folder)} · ${shortConvId(conv.key)}` : state.selectedConv ? shortConvId(state.selectedConv) : t("conversations");
    sub = conv?.folder || "";
  } else if (state.tab === "room") {
    const busy = Object.keys(state.roomBusy).filter(id => state.roomBusy[id]);
    title = (state.selectedRoom && roomName()) || t("tabRoom");
    on = state.theme === "chat" && busy.length > 0;
    sub = on ? ta("writing", busy.map(agentName).join(", ")) : (state.selectedRoom && state.roomMeta?.folder) || "";
  }
  els.crumbText.textContent = title;
  els.crumbSub.textContent = sub;
  els.crumbSub.title = sub;
  els.crumbSub.classList.toggle("on", on);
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
    const name = isReq ? escHtml(callerName(ev))
      : isFallback ? t("bridgeFallback")
      : escHtml(isCancel ? ta("agentCancelled", agent.name) : isErr ? ta("agentError", agent.name) : agent.name);

    const info = [];
    if (ev.tool) info.push(badge(ev.tool));
    if (isReq) {
      if (ev.caller_model) info.push(badge(ev.caller_model));
      const model = ev.model && ev.model !== "default" && ev.model !== "varsayılan" ? ev.model : "";
      info.push(badge(`${t("target")}: ${[agent.name, model].filter(Boolean).join(" · ")}`, "", t("targetTip")));
      if (ev.effort) info.push(badge(`${t("settingNames").effort}: ${ev.effort}`, "", t("effortTip")));
    } else if (ev.model) {
      info.push(badge(ev.model));
    }
    if (typeof ev.steps === "number" && ev.steps > 0) info.push(badge(counted("stepsDone", ev.steps)));
    if (ev.conversation_id) {
      info.push(`<span class="badge clickable" title="${escHtml(t("copyIdTip"))}" data-act="copy-id" role="button" tabindex="0" data-id="${escHtml(ev.conversation_id)}">${escHtml(ev.conversation_id.slice(0, 8))}</span>`);
    }
    const flags = [];
    if (ev.status && ev.status !== "SUCCESS") flags.push(badge(ev.status, "err"));
    if (ev.refused) flags.push(badge(t("refused"), "wait", `${t("refusedTip")} ${ev.refused}`));
    const facts = [];
    if (typeof ev.elapsed_s === "number") facts.push(seconds(ev.elapsed_s));
    if (typeof ev.tokens === "number") facts.push(`${count(ev.tokens)} ${t("tokens")}`);

    const rawText = ev.no_reply ? noReplyText(ev.no_reply) : String(ev.text || "");
    const isLong = rawText.length > 1400;
    const isCollapsed = isLong && state.collapsedCards.has(ev._seq);
    const kind = isReq ? callerKind(ev) : agent.logo;
    parts.push(messageHtml({
      cls: `${isFallback ? "msg-note" : `${isReq ? "side-r" : "side-l"} from-${kind}`}${isErr || isCancel ? " failed" : ""}`,
      mark: roleMark(cls, kind), name, nameTip: isReq ? callerTip(ev) : "", ts: ev.ts,
      facts, flags, info, infoKey: `e${ev._seq}`, copy: "copy-event", seq: ev._seq,
      body: cachedMarkdown(ev, rawText), bodyCls: isCollapsed ? "collapsed" : "",
      more: isLong ? `<button class="more-btn" data-act="collapse" data-seq="${escHtml(ev._seq)}">${isCollapsed ? t("expand") : t("collapse")}</button>` : "",
      files: filesHtml(ev.files),
    }));

    if (isReq && ev.turn_id && !completedTurns.has(ev.turn_id)) {
      if (isNoReply(ev)) {
        // No bridge process is running this call any more, yet no reply was recorded.
        parts.push(`<article class="card msg-note"><div class="card-body">${t("noReply")}</div></article>`);
        continue;
      }
      parts.push(pendingHtml({
        agent: agent.name, logo: agent.logo, attrs: ` data-pending-ts="${escHtml(ev.ts)}" data-turn="${escHtml(ev.turn_id)}"`,
        button: ev.job_id ? `<button class="btn sm destructive" data-act="cancel-job" data-job="${escHtml(ev.job_id)}">${t("cancelJob")}</button>` : "",
      }));
    }
  }

  const changed = patchList(els.stream, parts);
  updatePendingTimers();
  if (changed) followStream();
}
function followStream() {
  if (state.tab === "stream" && state.autoScroll && !hasSelectionIn(els.stream)) els.contentScroll.scrollTop = els.contentScroll.scrollHeight;
}

// An agent that is still working on its answer.
function pendingHtml({ agent, logo, attrs, button }) {
  const mark = roleMark("agent", logo);
  const [before, after] = t("working").split("{a}");
  return `
    <article class="card pending side-l from-${logo}"${attrs}>
      <span class="avatar" aria-hidden="true">${mark}</span>
      <span class="role" translate="no">${mark}<span><span class="suffix">${escHtml(before)}</span>${escHtml(agent)}<span class="suffix">${escHtml(after)}</span></span><span class="run" aria-hidden="true"></span></span>
      <div class="card-body live" translate="no" aria-live="off">${t("waiting")}</div>
      ${button}
    </article>
  `;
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
  const cards = [...els.stream.querySelectorAll(".card.pending")];
  // A pending card whose run has ended without a reply: switch it to the "no reply" card.
  if (cards.some(card => isNoReply({ turn_id: card.dataset.turn, ts: card.dataset.pendingTs }))) { render(); return; }
  const sinceFetch = state.live.fetchedAt ? (Date.now() - state.live.fetchedAt) / 1000 : 0;
  for (const card of cards) {
    const run = state.live.byTurn.get(card.dataset.turn);
    showLive(card.querySelector(".live"), run, (Date.now() - new Date(card.dataset.pendingTs).getTime()) / 1000, run ? run.idle_s + sinceFetch : 0);
  }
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
function logHtml(text) {
  return text.split("\n").map(l => {
    const [, time, rest] = /^(\[?\d{1,2}:\d{2}(?::\d{2})?(?:[.,]\d+)?\]?)?(.*)$/.exec(l) || [null, "", l];
    const kind = /\b(error|err!|failed|fatal)\b/i.test(rest) ? "err" : /\bwarn(ing)?\b/i.test(rest) ? "warn" : "";
    return (time ? `<span class="log-time">${escHtml(time)}</span>` : "") + (kind ? `<span class="log-${kind}">${escHtml(rest)}</span>` : escHtml(rest));
  }).join("\n");
}
function renderNpmLog() {
  const text = state.npmLogs.length ? visibleLogText() : "";
  if (text) els.npmLogContent.innerHTML = logHtml(text);
  else els.npmLogContent.textContent = !state.npmLogs.length ? t("noLogs") : state.logText ? t("noMatches") : "";
}
// A few logs are buttons, many of them a menu.
const LOG_TABS = 5;
function renderLogPicker() {
  const many = state.npmLogs.length > LOG_TABS;
  els.npmLogSelect.hidden = !many;
  const size = (l) => `${(l.size / 1024).toLocaleString(locale(), { maximumFractionDigits: 1 })} KB`;
  setHtml(els.npmLogTabs, many ? "" : state.npmLogs.map(l =>
    `<button data-log="${escHtml(l.name)}" title="${escHtml(size(l))}" aria-pressed="${l.name === state.selectedLog}" class="${l.name === state.selectedLog ? "active" : ""}">${escHtml(l.name.replace(/\.log$/, ""))}</button>`).join(""));
  els.npmLogTabs.querySelectorAll("button").forEach(b => { b.onclick = () => chooseLog(b.dataset.log); });
  setHtml(els.npmLogSelect, many ? state.npmLogs.map(l => `<option value="${escHtml(l.name)}">${escHtml(l.name)} (${size(l)})</option>`).join("") : "");
  if (many) els.npmLogSelect.value = state.selectedLog;
  updateHeading();
}
function chooseLog(name) {
  state.selectedLog = name;
  renderLogPicker();
  fetchSelectedNpmLog();
}

async function loadNpmLogs() {
  try {
    const r = await fetch("/api/npm-logs");
    if (!r.ok) throw new Error();
    state.npmLogs = await r.json();
    if (!state.npmLogs.length) {
      state.logText = "";
      renderLogPicker();
      renderNpmLog();
      return;
    }
    if (!state.selectedLog || !state.npmLogs.some(l => l.name === state.selectedLog)) {
      state.selectedLog = state.npmLogs[0].name;
    }
    renderLogPicker();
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
  setRoomMenuOpen(false);
  els.searchInput.value = tab === "stream" ? state.search : state.find[tab];
  placeParts();
  syncRoomButtons();
  updateLabels();
  renderSidebar();
  if (tab === "logs") {
    els.sideStats.textContent = "";
    loadNpmLogs();
  } else if (tab === "room") {
    loadRooms();
  } else {
    render();
    followStream();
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
  const codex = state.roomOptions?.codex;  // its list can fail once; the server asks again after a while
  if (state.roomOptions && !refresh && !(codex?.available && !codex.models.length)) return;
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
function agentInstalled(id) { return ((state.roomCaps.agents || []).find(a => a.id === id) || {}).installed !== false; }
function agentWarning(id) {
  if (agentInstalled(id)) return "";
  return id === "claude" ? t("roomClaudeDesktop") : ta("roomNoCli", agentName(id));
}

// The buttons that choose who a message is for.
let roomMembersSig = "";
// The message box is as high as its text, up to its max-height; most browsers do that by themselves.
function sizeRoomInput() {
  if (CSS.supports("field-sizing", "content")) return;
  els.roomInput.style.height = "auto";
  els.roomInput.style.height = `${els.roomInput.scrollHeight + 2}px`;  // with its border
}
function renderRoomMembers() {
  sizeRoomInput();  // called whenever the text changes
  const members = roomMembers();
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
    setHtml(els.roomTargetSeg, "");
    els.roomHint.textContent = "";
    return;
  }
  const targets = [["all", t("everyone")], ...members.map(id => [id, agentName(id)]), ["none", t("roomNote")]];
  setHtml(els.roomTargetSeg, targets.map(([id, label]) =>
    `<button data-target="${escHtml(id)}" aria-pressed="${active(id)}" class="${active(id) ? "active" : ""}">${escHtml(label)}</button>`
  ).join(""));
  els.roomTargetSeg.querySelectorAll("button").forEach(b => {
    b.onclick = () => { state.roomTarget = b.dataset.target; renderRoomMembers(); };
  });
  const absent = (goesTo || []).filter(id => id !== "all" && !members.includes(id));
  els.roomHint.textContent = absent.length ? ta("roomAbsent", absent.map(agentName).join(", "))
    : goesTo ? ta("roomTyped", goesTo.map(id => id === "all" ? "@all" : agentName(id)).join(", "))
    : typed ? t("roomTypedNote") : "";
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
  const sig = JSON.stringify([state.lang, meta && meta.room_id, meta && meta.agents, roomMembers(), state.roomCaps.agents, !!opts, state.roomOptionsLoading, state.roomOpenAgent]);
  if (sig === roomSettingsSig) return;
  // Don't rebuild while the user has a menu open.
  if (box.contains(document.activeElement) && document.activeElement.tagName === "SELECT") return;
  roomSettingsSig = sig;
  if (!meta || !meta.agents) { box.hidden = true; box.innerHTML = ""; return; }
  box.hidden = false;
  const reload = `<button class="btn sm ghost" data-reload="1">${escHtml(t("roomRefreshModels"))}</button>`;
  const modeLabels = t("roomModeLabels");
  const modeItems = (opts?.modes || []).map(m => ({ value: m, label: (modeLabels && modeLabels[m]) || m }));

  const agySelects = (cur) => {
    const fams = opts?.agy?.families || [];
    const base = agyBase(cur.model);
    const fam = fams.find(f => f.base === base);
    const levels = fam ? fam.levels : [];
    const level = levels.length ? (cur.effort || pickLevel(levels, null)) : "";
    return {
      model: optionTags(fams.map(f => ({
        value: f.base, label: f.blocked ? `${f.label} (${t("roomModelBlocked")})` : f.label, disabled: f.blocked,
      })), base),
      effort: levels.length ? optionTags(levels.map(l => ({ value: l, label: l })), level) : `<option>—</option>`,
      noModel: !opts?.agy?.available, noEffort: !levels.length, noMode: false,
    };
  };
  const otherSelects = (id, cur) => {
    const o = opts?.[id] || {};
    const models = (o.models || []).map(m => ({ value: m, label: m }));
    // Claude always has a model here; another agent may run its own default one.
    if (id !== "claude") models.unshift({ value: "", label: t("roomModelDefault") });
    return {
      model: optionTags(models, cur.model || ""),
      effort: optionTags((o.efforts || []).map(e => ({ value: e, label: e })), cur.effort || ""),
      noModel: !o.available, noEffort: !o.available, noMode: !o.available,
    };
  };
  const members = roomMembers();
  const names = t("settingNames");
  const rows = members.map(id => {
    const cur = meta.agents[id] || {};
    const open = state.roomOpenAgent === id;
    const warning = agentWarning(id);
    const model = (id === "agy" ? agyBase(cur.model) : cur.model) || t("roomModelDefault");
    // "gemini-4-neon" and "claude-sonnet-5-6" are too long for a line with the name; the menu has them in full.
    const now = [model.replace(/^(gemini-(\d[\d.]*-)?|claude-)(?=[a-z])/, ""), t("roomModeShort")[cur.mode] || cur.mode].filter(Boolean).join(state.theme === "plain" ? " · " : ", ");
    const head = `<button class="rs-btn" data-agent="${escHtml(id)}" data-id="open" aria-expanded="${open}" aria-label="${escHtml(`${agentName(id)}: ${now}`)}"${warning ? ` title="${escHtml(warning)}"` : ""}>` +
      `<span class="rs-mark">${agentMark(id)}</span><span class="rs-name">${escHtml(agentName(id))}</span><span class="rs-now">${warning ? '<span class="rs-warn">⚠ </span>' : ""}${escHtml(now)}</span></button>`;
    if (!open) return `<div class="rs-agent">${head}</div>`;
    let fields = `<span class="note">${escHtml(t(state.roomOptionsLoading ? "roomSettingsLoading" : "roomOptionsFailed"))}</span>`;
    if (opts) {
      const sel = id === "agy" ? agySelects(cur) : otherSelects(id, cur);
      const field = (name, items, off) => `<label class="field"><span class="note">${escHtml(names[name])}</span>` +
        `<select class="select" data-agent="${escHtml(id)}" data-field="${name}"${off ? " disabled" : ""}>${items}</select></label>`;
      fields = field("model", sel.model, sel.noModel) + field("effort", sel.effort, sel.noEffort) + field("mode", optionTags(modeItems, cur.mode), sel.noMode) +
        `<span class="note">${escHtml(sel.noModel && id === "claude" ? t("roomSettingsDesktop") : warning || t("roomSettingsHint"))}</span>`;
    }
    const leave = members.length > 2
      ? `<button class="btn sm" data-agent="${escHtml(id)}" data-id="leave" title="${escHtml(ta("roomLeave", agentName(id)))}">${escHtml(t("roomLeaveBtn"))}</button>` : "";
    return `<div class="rs-agent">${head}<div class="rs-panel">${fields}<div class="rs-end">${leave}${reload}</div></div></div>`;
  });
  const others = (state.roomCaps.agents || []).filter(a => !members.includes(a.id) && (a.installed || a.id === "claude"));
  if (others.length) rows.push(`<div class="rs-join">${others.map(a =>
    `<button class="btn sm" data-agent="${escHtml(a.id)}" data-id="join" title="${escHtml(ta("roomJoin", agentName(a.id)))}">+ ${escHtml(agentName(a.id))}</button>`).join("")}</div>`);

  keepFocus(box, () => { box.innerHTML = rows.join(""); });
  box.querySelectorAll("select[data-agent]").forEach(sel => { sel.onchange = () => onRoomSettingChange(sel); });
  box.querySelectorAll("button[data-id]").forEach(b => {
    b.onclick = () => b.dataset.id === "open" ? openAgent(state.roomOpenAgent === b.dataset.agent ? "" : b.dataset.agent)
      : changeRoomMember(b.dataset.agent, b.dataset.id === "join");
  });
  box.querySelectorAll("button[data-reload]").forEach(b => { b.onclick = () => loadRoomOptions(true); });
}
function openAgent(id) {
  if (state.roomOpenAgent === id) return;
  state.roomOpenAgent = id;
  renderRoomSettings();
}
// As chips above the messages, the settings lie over the page: a click elsewhere closes them.
document.addEventListener("click", (e) => {
  if (state.roomOpenAgent && els.agentBar.contains(els.roomSettings) && !e.composedPath().includes(els.roomSettings)) openAgent("");
});

// The column beside a room: what its agents changed, and its numbers.
const SIDE_FILES = 12;
function renderRoomSide() {
  const msgs = state.roomMessages;
  const files = new Map();
  for (const m of msgs) for (const [kind, sign] of FILE_SIGNS) for (const name of m.files?.[kind] || []) {
    files.delete(name);  // the last change counts, and comes last
    files.set(name, sign);
  }
  const list = [...files].reverse();
  els.sideFiles.hidden = !list.length;
  setHtml(els.sideFiles, `<h2>${escHtml(fill(list.length === 1 ? "filesOne" : "filesMany", { n: list.length }))}</h2><ul title="${escHtml(t("filesTip"))}">` +
    list.slice(0, SIDE_FILES).map(([name, sign]) => fileItem(`${sign} ${name}`)).join("") +
    (list.length > SIDE_FILES ? `<li>${escHtml(fill("filesMore", { n: list.length - SIDE_FILES }))}</li>` : "") + "</ul>");
  const timed = msgs.filter(m => typeof m.elapsed_s === "number" && m.sender !== "system");
  const average = timed.length ? timed.reduce((n, m) => n + m.elapsed_s, 0) / timed.length : 0;
  const tokens = msgs.reduce((n, m) => n + (typeof m.tokens === "number" ? m.tokens : 0), 0);
  const stat = (value, key) => `<div class="side-stat"><b>${escHtml(value)}</b><span>${escHtml(t(key))}</span></div>`;
  setHtml(els.sideRoom, `<h2>${escHtml(t("thisRoom"))}</h2><div class="side-stats-list">${stat(count(msgs.length), "kpiMsgs")}${stat(count(tokens), "kpiTokens")}${stat(seconds(average), "kpiLatency")}</div>`);
  if (state.tab === "room") els.sideStats.textContent = state.roomMeta ? fill("sideRoom", { t: count(tokens), s: seconds(average).split(" ")[0] }) : "";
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
      showRoom(null);
      state.roomMessages = [];
      state.roomMeta = null;
      roomChanged();
      return;
    }
    if (!state.selectedRoom || !state.rooms.some(rm => rm.room_id === state.selectedRoom)) {
      showRoom(state.rooms[0].room_id);
    }
    renderSidebar();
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
      showRoom(null);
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
    const listed = state.rooms.findIndex(rm => rm.room_id === room);
    if (listed >= 0 && data.room) state.rooms[listed] = { ...state.rooms[listed], ...data.room };
    roomChanged();
    updateRoomLive();
  } catch (_) {}
}
// The text that was typed but not sent stays with its room.
const roomDrafts = new Map();
function showRoom(id) {
  if (id === state.selectedRoom) return;
  if (state.selectedRoom) roomDrafts.set(state.selectedRoom, els.roomInput.value);
  state.selectedRoom = id;
  els.roomInput.value = roomDrafts.get(id) || "";
  renderRoomMembers();
}
// Draws everything about the open room; each part only if it changed.
function roomChanged() {
  if (state.tab !== "room") return;
  placeParts();
  renderSidebar();
  updateHeading();
  renderRoomMembers();
  renderRoomSettings();
  renderRoomSide();
  renderRoomFeed();
}
async function openRoom(id) {
  setNavOpen(false);
  if (id === state.selectedRoom) return;
  showRoom(id);
  state.roomOpenAgent = "";
  renderSidebar();
  await loadRoomMessages();
  renderRoomFeed(true);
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
  if (m.agent && m.interrupted) return ta("roomInterrupted", agentName(m.agent)) + (m.may_have_changed ? ` ${t("roomInterruptedFiles")}` : "");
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

function busyAgents() { return Object.keys(state.roomBusy).filter(id => state.roomBusy[id]); }
function syncRoomButtons() {
  const open = state.tab === "room" && Boolean(state.selectedRoom);
  const working = busyAgents();
  els.roomMenuWrap.hidden = !open;
  els.roomStopBtn.hidden = !open || !working.length;
  els.roomStopBtn.textContent = t(working.length > 1 ? "stopAll" : "stop");
}
function renderRoomFeedDom() {
  const working = busyAgents();
  const anyBusy = working.length > 0;
  syncRoomButtons();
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
    const key = `r${m._seq}`;
    if (sender === "system") {
      const failed = m.status === "ERROR";
      parts.push(messageHtml({
        cls: failed ? "msg-note failed" : "msg-note", mark: roleMark(failed ? "error" : "agent", "parlens"), name: "Parlens", ts: m.ts, infoKey: key,
        copy: "copy-room", seq: m._seq, body: cachedMarkdown(m, roomNoteText(m)), files: filesHtml(m.files),
      }));
      continue;
    }
    const mine = sender === "user";
    const guest = sender === "guest";  // an MCP client other than Claude, e.g. Codex
    const agent = sender === "antigravity" ? "agy" : sender;  // unless it is the user or a guest
    const kind = mine ? "parlens" : guest ? callerKind({ caller: m }) : (AGENTS[agent] || { logo: "other" }).logo;
    const flags = [], info = [], facts = [];
    if (guest) flags.push(badge(t("roomGuest"), "", t("roomGuestTip")));
    if (mine) {
      const queued = (state.roomMeta && state.roomMeta.queued) || {};
      const who = Object.keys(queued).filter(a => (queued[a] || []).includes(m.id)).map(agentName);
      if (who.length) flags.push(badge(`${t("roomQueued")} ${who.join(", ")}`, "wait", t("roomQueuedTip")));
      if (Array.isArray(m.targets)) info.push(badge(`${t("roomTo")}: ${m.targets.map(agentName).join(", ") || t("roomNote")}`));
    }
    if (m.partial) flags.push(badge(t("roomPartial"), "err", t("roomPartialTip")));
    if (m.model) info.push(badge(m.model));
    if (typeof m.elapsed_s === "number") facts.push(seconds(m.elapsed_s));
    if (typeof m.tokens === "number") facts.push(`${count(m.tokens)} ${t("tokens")}`);
    parts.push(messageHtml({
      cls: mine ? "side-r msg-me from-other" : `side-l from-${kind}`, mark: roleMark(guest ? "caller" : "agent", kind),
      name: escHtml(roomSender(m)), ts: m.ts, facts, flags, info, infoKey: key,
      copy: "copy-room", seq: m._seq, body: cachedMarkdown(m, m.text), files: filesHtml(m.files),
    }));
  }
  for (const id of working) {
    parts.push(pendingHtml({
      agent: agentName(id), logo: (AGENTS[id] || { logo: "other" }).logo, attrs: ` data-agent="${escHtml(id)}"`,
      button: `<button class="btn sm destructive" data-act="stop-agent" data-agent="${escHtml(id)}" aria-label="${escHtml(ta("stopAgent", agentName(id)))}">${t("stop")}</button>`,
    }));
  }
  patchList(els.roomFeed, parts);
  updateRoomLive();
}

// Live step of a running room turn, updated in place on every poll (no re-render, so
// text selection and scrolling are left alone).
function updateRoomLive() {
  const live = (state.roomMeta && state.roomMeta.live) || {};
  els.roomFeed.querySelectorAll(".card.pending").forEach(card => {
    const run = live[card.dataset.agent];
    showLive(card.querySelector(".live"), run, run ? run.elapsed_s || 0 : NaN, run ? run.idle_s || 0 : 0);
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
  setNavOpen(false);
  openRoomForm(!els.newRoomForm.classList.contains("open"));
  if (els.newRoomForm.classList.contains("open")) els.roomNameInput.focus();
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
  showRoom(data.room_id);
  await loadRooms();
  els.roomInput.focus();
}
els.createRoomBtn.onclick = createRoom;
for (const input of [els.roomNameInput, els.roomFolderInput]) {
  input.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); createRoom(); } });
}

async function sendRoomMessage() {
  const text = els.roomInput.value.trim(), room = state.selectedRoom;
  if (!text || !room) return;
  els.roomInput.value = "";
  renderRoomMembers();
  // Names typed with @ decide, unless the message is a note.
  const target = typedTargets(text) && state.roomTarget !== "none" ? null : state.roomTarget || "none";
  const { error } = await post(roomPath(room, "messages"), { text, target });
  if (error) {  // not sent: give the text back instead of losing it
    const back = (now) => now ? `${text}\n${now}` : text;
    if (room === state.selectedRoom) els.roomInput.value = back(els.roomInput.value);
    else roomDrafts.set(room, back(roomDrafts.get(room)));  // another room was opened meanwhile
    renderRoomMembers();
    notify(`${t("roomNotSent")} ${error}`);
    return;
  }
  await loadRoomMessages();
  renderRoomFeed(true);
}
els.roomSendBtn.onclick = sendRoomMessage;

// `room`: the one the question was about. While it is open, another room may take its place.
async function changeRoom(room, action, body) {
  const { error } = await post(roomPath(room, action), body);
  if (error) { notify(error); return; }
  await loadRooms();
  renderRoomFeed(true);
}
const roomName = () => (state.rooms.find(rm => rm.room_id === state.selectedRoom) || {}).name || "";
els.roomRenameBtn.onclick = async () => {
  setRoomMenuOpen(false);
  const room = state.selectedRoom;
  const name = await ask(t("roomRenameAsk"), { value: roomName(), ok: t("roomRename") });
  if (name && name.trim()) await changeRoom(room, "rename", { name: name.trim() });
};
els.roomDeleteBtn.onclick = async () => {
  setRoomMenuOpen(false);
  const room = state.selectedRoom;
  if (await ask(ta("roomDeleteAsk", roomName()), { ok: t("roomDelete") })) await changeRoom(room, "delete", {});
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
function setRoomMenuOpen(open) {
  els.roomMenu.classList.toggle("open", open);
  els.roomMenuBtn.setAttribute("aria-expanded", String(open));
}
els.roomMenuBtn.onclick = () => setRoomMenuOpen(!els.roomMenu.classList.contains("open"));
document.addEventListener("click", (e) => {
  if (!els.filterWrap.contains(e.target)) setFilterOpen(false);
  if (!els.roomMenuWrap.contains(e.target)) setRoomMenuOpen(false);
});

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
  updateLabels();
};

els.langBtn.onclick = () => {
  state.lang = state.lang === "tr" ? "en" : "tr";
  localStorage.setItem("agy_viewer_lang", state.lang);
  // Drawn from what is here, so that it also works while Parlens doesn't answer.
  keepMessagesPlace(() => {
    render();
    if (state.tab === "room") renderRoomFeed();
  });
  if (state.tab === "logs") {
    renderLogPicker();
    if (state.logText) renderNpmLog(); else loadNpmLogs();
  }
  pollPermissions();
};

// The panel where the look is chosen; it changes at once.
const THUMB = '<span class="thumb-side"><i></i><i></i><i></i></span><span class="thumb-main"><i></i><i></i><i></i></span>';
function renderThemes() {
  els.themeTitle.textContent = t("themes");
  els.themeNote.textContent = t("themeNote");
  els.themeClose.textContent = t("close");
  setHtml(els.themeList, THEMES.map(id => `
    <button class="theme-card" data-look="${id}" aria-pressed="${id === state.theme}">
      <span class="thumb ${id}" aria-hidden="true">${THUMB}</span>
      <span class="theme-text"><span><b>${escHtml(t("themeNames")[id])}</b><small>${escHtml(t("themeTexts")[id])}</small></span>${id === state.theme ? `<span class="theme-on">${escHtml(t("themeOn"))}</span>` : ""}</span>
    </button>`).join(""));
  els.themeList.querySelectorAll("button").forEach(b => { b.onclick = () => setTheme(b.dataset.look); });
}
function setTheme(theme) {
  state.theme = themeFrom(theme);
  localStorage.setItem("agy_viewer_theme", state.theme);
  keepMessagesPlace(() => { applyTheme(); updateLabels(); });
}
els.themeBtn.onclick = () => {
  setNavOpen(false);
  els.themeDialog.showModal();
  els.themeList.querySelector('[aria-pressed="true"]').focus();
};
els.themeClose.onclick = () => els.themeDialog.close();
els.themeDialog.onclick = (e) => { if (e.target === els.themeDialog) els.themeDialog.close(); };  // beside it

// --- What is left of each agent's quota (quota.py) --------------------------
const QUOTA_LOW = 10;  // percent
const isLow = (q) => q.left !== null && q.left < QUOTA_LOW;
const percent = (n) => (n / 100).toLocaleString(locale(), { style: "percent" });
const isoOf = (sec) => new Date(sec * 1000).toISOString();
function quotaMoment(sec) {  // always with the time of day
  const day = fmtConvDate(isoOf(sec)), time = fmtTime(isoOf(sec));
  return day === time ? time : `${day} ${time}`;
}
function quotaWindow(minutes) {
  if (minutes === 10080) return t("quotaWeek");
  if (minutes % 1440 === 0) return counted("quotaDays", minutes / 1440);
  return minutes % 60 === 0 ? counted("quotaHours", minutes / 60) : fill("quotaMinutes", { n: minutes });
}
function leftHtml(q) {  // `left` is null if the limit was renewed since: nobody said how much is left now
  return q ? `<span class="quota-left${isLow(q) ? " low" : ""}">${escHtml(percent(q.left))}</span>` : `<span class="quota-left quota-unknown">${escHtml(t("quotaUnknown"))}</span>`;
}
// One line per agent: the limit that ends first; of two that are equal, the one that is renewed later.
function quotaLine(a) {
  const { name, logo } = agentOf(a);
  const known = a.limits.filter(q => q.main && q.left !== null).sort((x, y) => x.left - y.left || (y.resets_at || 0) - (x.resets_at || 0));
  const mark = a.limits.some(q => !q.main && isLow(q)) ? `<span class="quota-mark" title="${escHtml(t("quotaOtherLow"))}">!</span>` : "";
  // Claude's number is as old as its last run here; agy is asked every few minutes, unless it fails.
  const old = a.agent === "claude" || (a.agent === "agy" && Date.now() / 1000 - a.observed_at > 900);
  return `<span class="quota-line">${roleMark("agent", logo)}<span class="quota-name"><span>${escHtml(name)}</span> ${mark}</span>
    ${leftHtml(known[0])}<span class="quota-when">${known[0]?.resets_at ? escHtml(fmtConvDate(isoOf(known[0].resets_at))) : ""}</span>
    ${old ? `<span class="quota-asof">${escHtml(fill("quotaAsOf", { t: quotaMoment(a.observed_at) }))}</span>` : ""}</span>`;
}
function quotaDetails(a) {
  const { name, logo } = agentOf(a);
  let group = "";
  const rows = a.limits.map(q => {
    const head = q.group && q.group !== group ? `<span class="quota-group">${escHtml(Object.hasOwn(t("quotaGroups"), q.group) ? t("quotaGroups")[q.group] : q.group)}</span>` : "";
    group = q.group;
    const when = q.left === null ? t("quotaRenewed") : q.resets_at ? quotaMoment(q.resets_at) : "";
    return `${head}<span>${escHtml(quotaWindow(q.minutes))}</span> ${leftHtml(q.left === null ? null : q)}<span class="quota-when">${escHtml(when)}</span>`;
  });
  return `<section class="quota-box"><div class="quota-head"><span class="role" translate="no">${roleMark("agent", logo)}${escHtml(name)}</span>
    <span class="quota-asof">${escHtml(fill("quotaAsOf", { t: quotaMoment(a.observed_at) }))}</span></div>
    ${rows.join("")}${a.agent === "claude" ? `<span class="quota-note">${escHtml(t("quotaClaude"))}</span>` : ""}</section>`;
}
// --- (end of quota) ---
function renderQuota() {
  els.quotaBtn.hidden = !state.quota.length;
  setHtml(els.quotaBtn, `<span class="quota-title">${escHtml(t("quota"))}</span>${state.quota.map(quotaLine).join("")}`);
  els.quotaTitle.textContent = t("quota");
  els.quotaHint.textContent = t("quotaHint");
  els.quotaClose.textContent = t("close");
  setHtml(els.quotaList, state.quota.map(quotaDetails).join(""));
}
els.quotaBtn.onclick = () => { setNavOpen(false); els.quotaDialog.showModal(); els.quotaClose.focus(); };
els.quotaClose.onclick = () => els.quotaDialog.close();
els.quotaDialog.onclick = (e) => { if (e.target === els.quotaDialog) els.quotaDialog.close(); };  // beside it

// Asked every minute, and only while somebody can see it: the server asks agy because of it.
let quotaTimer = null;
async function pollQuota() {
  let next = 60000;
  if (!document.hidden) {
    try {
      const r = await fetch("/api/quota");
      if (r.ok) {
        const data = await r.json();
        state.quota = data.agents;
        if (data.refreshing) next = 2000;  // agy is still answering
        renderQuota();
      }
    } catch (_) {}
  }
  clearTimeout(quotaTimer);
  quotaTimer = setTimeout(pollQuota, next);
}
document.addEventListener("visibilitychange", () => { if (!document.hidden) pollQuota(); });

// What the open tab shows, with its search and filter.
// The files that changed while an agent worked (see changes.py).
const FILE_SIGNS = [["added", "+"], ["changed", "~"], ["deleted", "\u2212"]];
function fileList(files) {
  return FILE_SIGNS.flatMap(([kind, sign]) => (files?.[kind] || []).map(name => `${sign} ${name}`))
    .concat(files?.more ? [t("filesMore").replace("{n}", files.more)] : []);
}
function fileItem(line) {
  return `<li${line[0] === "+" ? ' class="new"' : line[0] === "\u2212" ? ' class="gone"' : ""}>${escHtml(line)}</li>`;
}
function filesHtml(files) {
  const list = fileList(files);
  if (!list.length) return "";
  const n = list.length + (files.more ? files.more - 1 : 0);
  const items = `<ul>${list.map(fileItem).join("")}</ul>`;
  return `<div class="files" translate="no" title="${escHtml(t("filesTip"))}">` +  // a long list is opened by the user
    `${n > 6 ? `<details><summary>${escHtml(t("filesMany").replace("{n}", n))}</summary>${items}</details>` : items}</div>`;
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

els.npmLogSelect.onchange = (e) => chooseLog(e.target.value);
els.refreshLogBtn.onclick = loadNpmLogs;
els.copyLogBtn.onclick = () => copyToClipboard(els.copyLogBtn, visibleLogText());

document.addEventListener("keydown", (e) => {
  if (els.askDialog.open || els.themeDialog.open || els.quotaDialog.open) return;  // the browser handles their keys
  const tag = (document.activeElement?.tagName || "").toLowerCase();
  if (e.key === "/" && !e.ctrlKey && !e.metaKey && !e.altKey && !["input", "textarea", "select"].includes(tag)) {
    e.preventDefault();
    els.searchInput.focus();
  } else if ((e.key === "Enter" || e.key === " ") && document.activeElement?.getAttribute("role") === "button") {
    e.preventDefault();  // conversations and badges act like buttons
    document.activeElement.click();
  } else if (e.key === "Escape") {
    setNavOpen(false);
    const agent = state.roomOpenAgent;
    if (agent && els.roomSettings.contains(document.activeElement)) {
      document.activeElement.blur();  // the settings are not redrawn while a menu of theirs has the focus
      openAgent("");
      els.roomSettings.querySelector(`.rs-btn[data-agent="${agent}"]`)?.focus();
    } else openAgent("");
    if (els.roomMenu.classList.contains("open")) { setRoomMenuOpen(false); els.roomMenuBtn.focus(); }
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
pollQuota();
</script>
</body>
</html>
"""


# Bundled files the page loads, by URL path (a fixed list, so no path tricks).
_ASSETS = {
    "/fonts/Geist-Variable.woff2": "font/woff2",
    "/fonts/GeistMono-Variable.woff2": "font/woff2",
    "/fonts/Figtree-Latin.woff2": "font/woff2",
    "/fonts/Figtree-LatinExt.woff2": "font/woff2",
    "/fonts/Rubik-Latin.woff2": "font/woff2",
    "/fonts/Rubik-LatinExt.woff2": "font/woff2",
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
        self.quota = QuotaBoard(runner) if runner else None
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
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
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
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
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

        # A page from elsewhere can't read the answers, but asking for them starts programs, such as an agent
        # that lists its models. (Browsers say where a request comes from; other programs don't.)
        if path.startswith(("/api/", "/events")) and self.headers.get("Sec-Fetch-Site", "").strip().lower() not in (
            "", "same-origin", "none"
        ):
            self._reject("request from another site")
            return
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
        if path == "/api/quota":
            self._send_json(self.server.quota.snapshot() if self.server.quota else {"refreshing": False, "agents": []})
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
