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
from .web_page import HTML_PAGE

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
