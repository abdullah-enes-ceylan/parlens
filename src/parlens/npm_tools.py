"""Optional cross-platform allowlisted npm task runner."""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .config import BridgeConfig
from .runner import BridgeError, kill_process_tree, popen_platform_kwargs

log = logging.getLogger("parlens.npm")

# task -> (npm arguments, run in background)
NPM_TASKS: dict[str, tuple[list[str], bool]] = {
    "install": (["install"], False),
    "ci": (["ci"], False),
    "build": (["run", "build"], False),
    "test": (["test"], False),
    "lint": (["run", "lint"], False),
    "dev": (["run", "dev"], True),
    "preview": (["run", "preview"], True),
}

NPM_SYNC_TIMEOUT_S = 600
NPM_LOG_TAIL_DEFAULT = 60
NPM_LOG_TAIL_MAX = 400

LOCAL_URL_RE = re.compile(r"https?://(?:localhost|127\.0\.0\.1|\[::1\]):\d+(?:/[^\s]*)?", re.I)


def extract_local_urls(text: str) -> list[str]:
    """Extract unique local dev/preview URLs from command output."""
    seen: list[str] = []
    for match in LOCAL_URL_RE.findall(text or ""):
        cleaned = match.rstrip(".,);'\"")
        if cleaned not in seen:
            seen.append(cleaned)
    return seen


class NpmManager:
    """Runs allowlisted npm tasks safely inside allowed project folders."""

    def __init__(self, config: BridgeConfig, check_folder_fn: Any) -> None:
        self.config = config
        self._check_folder = check_folder_fn
        self._npm = shutil.which("npm")
        self._procs: dict[tuple[str, str], subprocess.Popen[Any]] = {}  # background tasks
        self._running: dict[tuple[str, str], subprocess.Popen[Any] | None] = {}  # calls in progress
        self._lock = threading.Lock()

    def _env(self) -> dict[str, str]:
        env = os.environ.copy()
        env.update({"NO_COLOR": "1", "FORCE_COLOR": "0", "CI": "1"})
        return env

    def _project(self, folder: str) -> Path:
        cwd: Path = self._check_folder(folder)
        if not (cwd / "package.json").is_file():
            raise BridgeError(f"package.json not found in: {cwd}")
        if not self._npm:
            raise BridgeError("npm executable not found on PATH.")
        return cwd

    def _log_path(self, cwd: Path, task: str) -> Path:
        safe = re.sub(r"[^A-Za-z0-9._-]", "_", cwd.name)[:60]
        # The path's hash keeps two projects with the same folder name apart.
        digest = hashlib.sha256(os.path.normcase(str(cwd)).encode("utf-8", "replace")).hexdigest()[:6]
        return self.config.log_dir / f"{safe}-{digest}-{task}.log"

    def _tail(self, path: Path, lines: int) -> str:
        if not path.is_file():
            return "(no log)"
        text = path.read_text(encoding="utf-8", errors="replace")
        return "\n".join(text.splitlines()[-lines:]) or "(empty)"

    def run(self, folder: str, task: str) -> str:
        if task not in NPM_TASKS:
            raise BridgeError(f"Invalid npm task: {task}. Allowed: {sorted(NPM_TASKS)}")
        cwd = self._project(folder)
        # install and ci both rewrite node_modules, so they exclude each other too.
        slot = (str(cwd), "install" if task == "ci" else task)
        with self._lock:
            if slot in self._running:
                raise BridgeError(f"npm {task} is already running in {cwd}. Wait for it to finish.")
            self._running[slot] = None
        try:
            return self._run(cwd, task, slot)
        finally:
            with self._lock:
                self._running.pop(slot, None)

    def _run(self, cwd: Path, task: str, slot: tuple[str, str]) -> str:
        args, background = NPM_TASKS[task]
        key = (str(cwd), task)
        log_path = self._log_path(cwd, task)
        assert self._npm is not None
        cmd = [self._npm, *args]

        if background:
            old = self._procs.get(key)
            if old and old.poll() is None:
                tail = self._tail(log_path, 25)
                urls = extract_local_urls(tail)
                url_note = f" | urls={', '.join(urls)}" if urls else ""
                return f"Already running (pid={old.pid}{url_note}). Log:\n{tail}"

            log_file = log_path.open("w", encoding="utf-8", errors="replace")
            try:
                proc = subprocess.Popen(
                    cmd,
                    cwd=cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_file,
                    stderr=subprocess.STDOUT,
                    env=self._env(),
                    shell=False,
                    **popen_platform_kwargs(),
                )
            finally:
                log_file.close()

            self._procs[key] = proc
            log.info("npm %s started pid=%s folder=%s", task, proc.pid, cwd)
            time.sleep(3)
            state = "running" if proc.poll() is None else f"EXITED (code {proc.returncode})"
            tail = self._tail(log_path, 30)
            urls = extract_local_urls(tail)
            url_line = f"URL: {', '.join(urls)}\n" if urls else ""
            return f"npm {' '.join(args)} — pid={proc.pid}, status={state}\n{url_line}{tail}"

        log.info("npm %s folder=%s", task, cwd)
        started = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=self._env(),
                shell=False,
                **popen_platform_kwargs(),
            )
        except OSError as e:
            raise BridgeError(f"Could not start npm: {e}") from None
        with self._lock:
            self._running[slot] = proc
        try:
            stdout, stderr = proc.communicate(timeout=NPM_SYNC_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass  # something still holds its output open
            raise BridgeError(f"npm {task} timed out after {NPM_SYNC_TIMEOUT_S}s.") from None

        output = (stdout + "\n" + stderr).strip()
        log_path.write_text(output, encoding="utf-8")
        elapsed = time.monotonic() - started
        tail = "\n".join(output.splitlines()[-NPM_LOG_TAIL_DEFAULT:])
        if proc.returncode != 0:
            raise BridgeError(f"npm {task} failed with code {proc.returncode} ({elapsed:.0f}s)\n{tail}")
        return f"npm {task} succeeded ({elapsed:.0f}s)\n{tail}"

    def log(self, folder: str, task: str, lines: int = NPM_LOG_TAIL_DEFAULT) -> str:
        if task not in NPM_TASKS:
            raise BridgeError(f"Invalid npm task: {task}")
        cwd = self._check_folder(folder)
        eff_lines = max(1, min(int(lines), NPM_LOG_TAIL_MAX))
        proc = self._procs.get((str(cwd), task))
        state = (
            "stopped"
            if not proc
            else ("running" if proc.poll() is None else f"exited ({proc.returncode})")
        )
        tail = self._tail(self._log_path(cwd, task), eff_lines)
        return f"[{task} | {state}]\n{tail}"

    def stop(self, folder: str, task: str) -> str:
        cwd = self._check_folder(folder)
        proc = self._procs.pop((str(cwd), task), None)
        if not proc or proc.poll() is not None:
            return "No running process."
        kill_process_tree(proc)
        log.info("npm %s stopped pid=%s", task, proc.pid)
        return f"Stopped (pid={proc.pid})."

    def status(self) -> str:
        rows = [
            f"{task} | {folder} | pid={p.pid} | {'running' if p.poll() is None else f'exited ({p.returncode})'}"
            for (folder, task), p in self._procs.items()
        ]
        return "\n".join(rows) or "No running processes."

    def list_logs(self) -> list[dict[str, Any]]:
        """Return metadata for *.log files in log_dir for the web viewer."""
        items: list[dict[str, Any]] = []
        if not self.config.log_dir.is_dir():
            return items
        logs = (p for p in self.config.log_dir.glob("*.log") if p.name != "service.log")  # Parlens' own
        for p in sorted(logs, key=lambda f: f.stat().st_mtime, reverse=True):
            try:
                st = p.stat()
                items.append({
                    "name": p.name,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                })
            except OSError:
                continue
        return items

    def read_log_by_name(self, name: str, lines: int = 200) -> str:
        """Safely read a single .log file by basename (no path traversal)."""
        if "/" in name or "\\" in name or ".." in name or not name.endswith(".log"):
            return "(invalid log name)"
        target = (self.config.log_dir / name).resolve()
        if target.parent != self.config.log_dir.resolve() or not target.is_file():
            return "(log not found)"
        return self._tail(target, max(1, min(lines, 1000)))

    def cleanup_all(self) -> None:
        with self._lock:
            procs = [*self._procs.values(), *(p for p in self._running.values() if p is not None)]
        for proc in procs:
            if proc.poll() is None:  # the id of one that ended long ago may be another process now
                kill_process_tree(proc)
        self._procs.clear()
