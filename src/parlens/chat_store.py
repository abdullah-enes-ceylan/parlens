"""The log of all calls: chat.jsonl, an index over it for the viewer, and the npm logs.

Knows nothing of the web server that shows it (viewer_http.py).
"""

from __future__ import annotations

import datetime as dt
import json
import os
import threading
from collections import OrderedDict
from pathlib import Path
from typing import Any

from .backends import agent_name
from .caller import caller_name
from .filelock import file_lock
from .live import _ends_with_newline, tail_lines


def _now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def _now_hms() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _is_error_event(ev: dict[str, Any]) -> bool:
    kind = ev.get("event")
    if kind == "error":
        return True
    return kind == "response" and bool(ev.get("status")) and ev.get("status") != "SUCCESS"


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
