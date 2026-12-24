"""Asking the user to allow a folder that isn't in allowed_roots.

An agent never decides this. The user is asked, in this order:

1. in the MCP client's own dialog (elicitation), if the client has one: this session only,
   because the MCP spec lets a client answer such a dialog without showing it to anyone;
2. in the viewer, if one is open for this log_dir: this session, always, or deny;
3. otherwise the tool's error names the `parlens allow` command.

A viewer request is a small file in <log_dir>/permissions, because the viewer usually runs in
another process than the bridge that asks (see live.py for the same pattern).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from .live import _replace_with_retry

log = logging.getLogger("parlens.permissions")

REQUEST_ID_RE = re.compile(r"^[0-9a-f]{16}$")
DECISIONS = ("session", "always", "deny")
# An unanswered request disappears from the viewer after this long.
REQUEST_TTL_S = 900.0
# After a "no" the same folder isn't asked about again for this long, whatever the agent does.
DENY_HOLD_S = 600.0
# Open questions per bridge; more would bury the viewer.
MAX_OPEN = 5


def can_ask(path: Path) -> bool:
    """Whether a click may allow this folder. Not the home folder, anything above it or a whole
    drive (only `parlens allow` does that), and no name with line breaks or invisible
    characters, which could make the question read like another one."""
    broad = path == path.parent or Path.home().resolve().is_relative_to(path)
    return not broad and str(path).isprintable()


def _related(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


class FolderPermissions:
    """This bridge's session permissions and its open requests in the viewer.

    The bridge writes `<id>.json`, the viewer answers in `<id>.answer`: one writer per file,
    so an answer can't be overwritten. The id contains this process's instance id.
    """

    def __init__(self, log_dir: Path, instance: str) -> None:
        self.dir = Path(log_dir) / "permissions"
        self.instance = instance
        self._lock = threading.RLock()
        self._allowed: list[Path] = []
        self._denied: dict[Path, float] = {}
        self._open: dict[Path, tuple[str, str, float]] = {}  # folder -> (id, viewer url, asked at)

    # --- State ------------------------------------------------------------------

    def allow(self, path: Path) -> None:
        with self._lock:
            self.withdraw(path)
            self._denied = {p: t for p, t in self._denied.items() if not _related(p, path)}
            if path not in self._allowed:
                self._allowed.append(path)

    def deny(self, path: Path) -> None:
        with self._lock:
            self.withdraw(path)
            self._allowed = [p for p in self._allowed if not _related(p, path)]
            self._denied[path] = time.monotonic()

    def is_allowed(self, path: Path) -> bool:
        with self._lock:
            self._collect_answers()
            return any(path.is_relative_to(p) for p in self._allowed)

    def is_denied(self, path: Path) -> bool:
        """Refused recently: this folder, one around it, or one inside it (allowing the
        outer folder would open the refused one as well)."""
        now = time.monotonic()
        with self._lock:
            return any(_related(path, p) for p, since in self._denied.items() if now - since < DENY_HOLD_S)

    def waiting_at(self, path: Path) -> str | None:
        """The viewer address where the user can answer the open request for `path`."""
        with self._lock:
            return self._open[path][1] if path in self._open else None

    # --- Requests in the viewer ---------------------------------------------------

    def request_in_viewer(
        self, path: Path, caller: dict[str, str] | None, url: str,
        config_file: Path | None = None, can_save: bool = True,
    ) -> None:
        """Show the question in the viewer. `config_file` / `can_save`: where "always" is saved,
        and whether that has any effect (not when the environment sets the folders)."""
        with self._lock:
            self._collect_answers()
            if path in self._open or len(self._open) >= MAX_OPEN:
                return
            rid = hashlib.sha256(f"{self.instance}|{path}|{time.time()}".encode()).hexdigest()[:16]
            try:
                _write(self.dir / f"{rid}.json", {
                    "id": rid, "folder": str(path), "caller": caller, "ts": time.time(),
                    "config_file": str(config_file) if config_file else None, "can_save": can_save,
                })
            except OSError as e:
                log.warning("could not ask in the viewer: %s", e)
                return
            self._open[path] = (rid, url, time.monotonic())

    def withdraw(self, path: Path) -> None:
        """Take back the open request for this folder (settled another way, or no viewer)."""
        with self._lock:
            entry = self._open.pop(path, None)
        if entry:
            _delete(self.dir / f"{entry[0]}.json")
            _delete(self.dir / f"{entry[0]}.answer")

    def _collect_answers(self) -> None:
        for path, (rid, _url, asked) in list(self._open.items()):
            decision = (_read(self.dir / f"{rid}.answer") or {}).get("decision")
            if decision == "deny":
                self.deny(path)
            elif decision in DECISIONS:
                self.allow(path)
            elif time.monotonic() - asked > REQUEST_TTL_S:
                self.withdraw(path)

    def close(self) -> None:
        for path in list(self._open):
            self.withdraw(path)


# --- Viewer side ------------------------------------------------------------------

def open_requests(log_dir: Path) -> list[dict[str, Any]]:
    """Unanswered requests of every bridge, oldest first; removes expired ones."""
    out: list[dict[str, Any]] = []
    try:
        files = list((Path(log_dir) / "permissions").glob("*.json"))
    except OSError:
        return out
    now = time.time()
    for file in files:
        data = _read(file)
        if data is None or not isinstance(data.get("folder"), str) or not data["folder"]:
            continue
        ts = data.get("ts")
        if isinstance(ts, bool) or not isinstance(ts, (int, float)) or not math.isfinite(ts):
            continue
        answer = file.with_suffix(".answer")
        if now - float(ts) > REQUEST_TTL_S:
            _delete(file)
            _delete(answer)
        elif not answer.exists():
            out.append(data)
    return sorted(out, key=lambda d: float(d["ts"]))


def find_request(log_dir: Path, request_id: str) -> dict[str, Any] | None:
    if not REQUEST_ID_RE.fullmatch(request_id or ""):  # also prevents path traversal
        return None
    return next((r for r in open_requests(log_dir) if r.get("id") == request_id), None)


def still_the_same(folder: str) -> bool:
    """The folder shown to the user still exists and hasn't become a link to somewhere else."""
    try:
        path = Path(folder).resolve(strict=True)
    except (OSError, RuntimeError):
        return False
    return str(path) == folder and path.is_dir() and can_ask(path)


def answer_request(log_dir: Path, request: dict[str, Any], decision: str) -> None:
    _write(Path(log_dir) / "permissions" / f"{request['id']}.answer", {"decision": decision})


def _write(file: Path, data: dict[str, Any]) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(f"{file.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    _replace_with_retry(tmp, file)


def _read(file: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None  # not there (yet), or being replaced right now: read again next time
    return data if isinstance(data, dict) else None


def _delete(file: Path) -> None:
    try:
        file.unlink()
    except OSError:
        pass
