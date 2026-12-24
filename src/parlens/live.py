"""Live progress shared between bridge processes.

An MCP client may start several Parlens processes at once (e.g. Claude Desktop runs one for
chat and one for a code session), but only one of them can own the viewer port. Each process
therefore publishes its running agy calls and recent jobs to `<log_dir>/live/<instance>.json`,
and the viewer merges every fresh file. A viewer can also ask another process to cancel one
of its jobs by dropping a `cancel-<job_id>` marker that the owning process picks up.

Everything here is best effort: a failure to publish or read live state must never affect
an agy run.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger("parlens.live")

# A process rewrites its file at least this often while it has anything to report.
HEARTBEAT_S = 5.0
# Files whose heartbeat is older than this are ignored (process gone or hung) ...
STALE_S = 20.0
# ... and deleted once they are this old (e.g. the process was killed, so atexit never ran).
DELETE_AFTER_S = 120.0
# Cancel markers nobody picked up within this time are removed.
CANCEL_MARKER_TTL_S = 60.0

JOB_ID_RE = re.compile(r"^[0-9a-f]{12}$")
_CANCEL_PREFIX = "cancel-"


def _replace_with_retry(src: Path, dst: Path, attempts: int = 5) -> None:
    """os.replace that tolerates Windows sharing violations while a reader has dst open."""
    for i in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.02 * (i + 1))


def _read_with_retry(path: Path, attempts: int = 5) -> str:
    """Read a file that another process may be replacing right now (Windows then denies access)."""
    for i in range(attempts):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(0.01 * (i + 1))
    raise AssertionError("unreachable")


class LiveBoard:
    """A directory of per-process live snapshots plus cancel markers."""

    def __init__(self, directory: Path) -> None:
        self.dir = Path(directory)

    # --- Writing (bridge process side) -----------------------------------------

    @staticmethod
    def new_instance_id() -> str:
        # pid alone is not enough on Windows, where pids are reused quickly.
        return f"{os.getpid()}-{uuid.uuid4().hex[:6]}"

    def publish(
        self, instance: str, runs: list[dict[str, Any]], jobs: list[dict[str, Any]],
        agents: list[int] | None = None, writes: list[dict[str, Any]] | None = None,
    ) -> None:
        """`agents`: ids of the agent processes this bridge is running (see processes.py).
        `writes`: runs that may change files, so no other one starts in the same folder."""
        self.dir.mkdir(parents=True, exist_ok=True)
        payload = {"instance": instance, "pid": os.getpid(), "heartbeat": time.time(), "runs": runs, "jobs": jobs,
                   "agents": agents or [], "writes": writes or []}
        target = self.dir / f"{instance}.json"
        tmp = self.dir / f".{instance}.tmp"
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        _replace_with_retry(tmp, target)

    def withdraw(self, instance: str) -> None:
        for name in (f"{instance}.json", f".{instance}.tmp"):
            try:
                (self.dir / name).unlink()
            except FileNotFoundError:
                pass

    # --- Reading (viewer side) --------------------------------------------------

    def snapshots(self, exclude: str | None = None) -> list[dict[str, Any]]:
        """Fresh snapshots of all other processes; removes files of long-dead ones."""
        out: list[dict[str, Any]] = []
        try:
            files = list(self.dir.glob("*.json"))
        except OSError:
            return out
        now = time.time()
        for path in files:
            if exclude and path.stem == exclude:
                continue
            try:
                data = json.loads(_read_with_retry(path))
            except (OSError, ValueError):
                continue  # gone meanwhile, or half-written by an older version
            age = now - float(data.get("heartbeat") or 0)
            if age > DELETE_AFTER_S:
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            if age <= STALE_S and isinstance(data.get("runs"), list):
                out.append(data)
        return out

    def agent_pids(self) -> set[int]:
        """Agent processes that any live bridge is running right now."""
        found: set[int] = set()
        for snap in self.snapshots():
            pids = snap.get("agents")
            found.update(p for p in pids if isinstance(p, int)) if isinstance(pids, list) else None
        return found

    # --- Cross-process cancel ---------------------------------------------------

    def request_cancel(self, job_id: str) -> bool:
        if not JOB_ID_RE.fullmatch(job_id or ""):  # also prevents path traversal
            return False
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / f"{_CANCEL_PREFIX}{job_id}").write_text(str(time.time()), encoding="utf-8")
        return True

    def cancel_requested(self, job_id: str) -> bool:
        return (self.dir / f"{_CANCEL_PREFIX}{job_id}").exists()

    def clear_cancel(self, job_id: str) -> None:
        try:
            (self.dir / f"{_CANCEL_PREFIX}{job_id}").unlink()
        except FileNotFoundError:
            pass

    def prune_cancel_markers(self) -> None:
        now = time.time()
        try:
            markers = list(self.dir.glob(f"{_CANCEL_PREFIX}*"))
        except OSError:
            return
        for path in markers:
            try:
                if now - path.stat().st_mtime > CANCEL_MARKER_TTL_S:
                    path.unlink()
            except OSError:
                pass
