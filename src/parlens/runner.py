"""Cross-platform Antigravity CLI (agy) runner with async jobs, cancellation, and quota-aware fallback."""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .config import IS_WINDOWS, BridgeConfig, env
from .live import HEARTBEAT_S, LiveBoard
from .permissions import FolderPermissions
from .processes import NESTED_TEXT, agent_env, ancestors, marked_nested

log = logging.getLogger("parlens.runner")

ALLOWED_MODES = {"plan", "accept-edits", "auto"}
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONVERSATION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
QUOTA_ERROR_RE = re.compile(
    r"(quota|rate[\s_-]*limit|resource[\s_-]*exhausted|too many requests|\b429\b|capacity|overloaded)",
    re.I,
)

MAX_RESULT_WAIT_S = 45

# agy reasoning effort levels (`agy --effort`). Many agy model ids already end in a level
# (gemini-4-carbon-high, claude-opus-5-5-low), so effort is applied by swapping that suffix.
EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>none|low|medium|high|xhigh|max)$")
# agy cuts a message at 200,000 bytes, its own plan-mode text (~12 KB) included, and drops the
# end without an error. That is usually where the request is, so longer prompts are refused.
MAX_PROMPT_BYTES = 180_000
# `--mode plan` only tells the model to plan first, and agy drops it when it continues a
# conversation. This rule is enforced by agy itself, for every file-writing tool.
PLAN_MODE_SETTINGS = json.dumps({"permissions": {"deny": ["write_file(*)"]}})
# A finished job's result can be fetched for this long, counted from its end.
JOB_RETENTION_S = 3600


class BridgeError(Exception):
    """Domain error mapped to MCP ToolError by the server layer."""


class FolderNotAllowed(BridgeError):
    """A folder outside allowed_roots that the user hasn't allowed for this session either."""

    def __init__(self, path: Path, message: str) -> None:
        super().__init__(message)
        self.path = path


class QuotaError(BridgeError):
    """agy failed because of a quota / rate-limit condition (eligible for model fallback).

    Classified from agy's own output only, never from the prompt, so a prompt that merely
    mentions "rate limit" or "429" cannot trigger a spurious fallback + cooldown.
    """


class WatchdogError(BridgeError):
    """agy produced no output (no "life signal") for watchdog_idle_s and was stopped."""


def exec_stream(
    cmd: list[str],
    cwd: Path | str,
    *,
    label: str,
    idle_s: int | None = None,
    timeout_s: int | None = None,
    on_line: Callable[[str], None] | None = None,
    stdin_text: str | None = None,
    env: dict[str, str] | None = None,
    cancel: threading.Event | None = None,
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess, reading stdout/stderr line by line, guarded by an inactivity watchdog.

    Shared by agy calls and room Claude turns. Every output line is a life signal. The
    process is stopped only when it stays silent for `idle_s` seconds (WatchdogError), when
    an explicit hard `timeout_s` is exceeded, or when `cancel` is set ("status=CANCELLED").
    `stdin_text` is written unchanged (UTF-8) while the output is read, then stdin is closed.
    Returns (returncode, stdout, stderr).
    """
    import queue

    try:
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
            env=env,
            **popen_platform_kwargs(),
        )
    except OSError as e:
        raise BridgeError(f"Failed to launch {label} ({cmd[0] if cmd else '?'}): {e}") from None

    if on_start is not None:
        on_start(proc)  # may raise (e.g. cancelled before start); it kills proc itself

    lines: queue.Queue[tuple[str, str | None]] = queue.Queue()

    def _pump(stream: Any, tag: str) -> None:
        try:
            for raw in iter(stream.readline, ""):
                lines.put((tag, raw))
        except (OSError, ValueError):
            pass
        finally:
            lines.put((tag, None))

    for stream, tag in ((proc.stdout, "out"), (proc.stderr, "err")):
        threading.Thread(target=_pump, args=(stream, tag), daemon=True, name=f"{label}-{tag}").start()

    def _feed(stdin: Any, data: bytes) -> None:
        try:
            stdin.buffer.write(data)  # bytes: text mode would turn \n into \r\n on Windows
            stdin.close()
        except (OSError, ValueError):
            pass  # the process exited early; its output says why

    if stdin_text is not None:
        # In a thread, so a process that never reads can't block the watchdog or Stop.
        threading.Thread(
            target=_feed, args=(proc.stdin, stdin_text.encode("utf-8", "replace")), daemon=True, name=f"{label}-in"
        ).start()

    out_parts: list[str] = []
    err_parts: list[str] = []
    started = last_signal = time.monotonic()
    open_streams = 2
    try:
        while open_streams:
            if cancel is not None and cancel.is_set():
                kill_process_tree(proc)
                raise BridgeError(f"status=CANCELLED: {label} was cancelled by user.")
            try:
                tag, raw = lines.get(timeout=1.0)
            except queue.Empty:
                tag, raw = "", None
            now = time.monotonic()
            # The hard cap must be checked on every iteration: a process that keeps
            # printing would otherwise never reach the "no output" branch below.
            if timeout_s and now - started > timeout_s:
                kill_process_tree(proc)
                raise BridgeError(f"Timeout: {label} did not finish within {timeout_s}s.")
            if not tag:  # no output during this second
                if idle_s and now - last_signal > idle_s:
                    kill_process_tree(proc)
                    raise WatchdogError(
                        f"Watchdog: {label} produced no output for {idle_s}s (last life signal "
                        f"{now - last_signal:.0f}s ago, {now - started:.0f}s total) and was stopped."
                    )
                continue
            if raw is None:
                open_streams -= 1
                continue
            last_signal = time.monotonic()
            if tag == "out":
                out_parts.append(raw)
                if on_line is not None:
                    try:
                        on_line(raw)
                    except Exception as e:  # a display callback must never break the run
                        log.debug("on_line callback failed: %s", e)
            else:
                err_parts.append(raw)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
    except BaseException:
        kill_process_tree(proc)
        raise
    return proc.returncode if proc.returncode is not None else -1, "".join(out_parts), "".join(err_parts)


def _short(value: Any, limit: int = 120) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def describe_step(step: dict[str, Any]) -> str:
    """Human-readable one-liner for an agy step_update (used by the live viewer)."""
    stype = str(step.get("step_type") or "step")
    if stype == "tool":
        info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        name = step.get("tool_name") or info.get("name") or "tool"
        params = info.get("parameters") if isinstance(info.get("parameters"), dict) else {}
        target = next(
            (params[k] for k in ("Path", "path", "AbsolutePath", "CommandLine", "command", "Query", "query", "Url", "url")
             if params.get(k)),
            None,
        )
        if isinstance(target, str) and ("\\" in target or "/" in target) and len(target) > 60:
            target = re.split(r"[\\/]", target.rstrip("\\/"))[-1] or target  # file paths: show just the file name
        return f"{name}: {_short(target, 80)}" if target else str(name)
    if stype == "agent_response":
        return "writing response"
    if stype == "user_input":
        return "reading request"
    if stype == "checkpoint":
        return "compacting context"
    return stype


def allow_command(folder: Path, config: BridgeConfig) -> str:
    """The terminal command that adds `folder` to the config this process uses."""
    args = [_console_python(), "-m", "parlens", "allow", str(folder)]
    # A terminal doesn't have the PARLENS_CONFIG the MCP client passes, so name the file.
    if env("CONFIG") and config.config_file:
        args += ["--config", str(config.config_file)]
    if not IS_WINDOWS:
        return shlex.join(args)
    # PowerShell: single quotes are literal; "&" runs a quoted program.
    quoted = [a if re.fullmatch(r"[\w:.\\/-]+", a) else "'" + a.replace("'", "''") + "'" for a in args]
    return ("& " if quoted[0].startswith("'") else "") + " ".join(quoted)


def _console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)


def popen_platform_kwargs() -> dict[str, Any]:
    """Return OS-appropriate subprocess.Popen flags for clean process-tree management."""
    if IS_WINDOWS:
        return {
            "creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
        }
    return {"start_new_session": True}


KILL_GRACE_S = 5.0  # time to exit after SIGTERM, before SIGKILL


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except (ProcessLookupError, PermissionError):  # macOS: EPERM when only zombies are left
        return False


def _kill_group(proc: subprocess.Popen[Any]) -> None:
    """POSIX: stop the whole process group of a process started with popen_platform_kwargs().

    Its id is the pid of the process that started it and stays valid while any member lives,
    so this also reaches children whose parent has already exited.
    """
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        return
    deadline = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < deadline:
        proc.poll()  # reap it, or the group never looks empty
        if not _group_alive(pgid):
            return
        time.sleep(0.05)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def kill_process_tree(proc: subprocess.Popen[Any]) -> None:
    """Terminate a process started with popen_platform_kwargs() and all of its children.

    Call it while the process runs or right after it exited (later, its id may belong to
    another one). On Windows the children of a process that already exited can't be found.
    """
    if IS_WINDOWS and proc.poll() is not None:
        return
    try:
        if IS_WINDOWS:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                shell=False,
                timeout=10,
            )
        else:
            _kill_group(proc)
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("process tree did not exit cleanly pid=%s: %s", proc.pid, e)


def truncate(text: str, limit: int, tail: bool = False) -> str:
    if len(text) <= limit:
        return text
    return ("...[truncated]\n" + text[-limit:]) if tail else (text[:limit] + "\n...[truncated]")


def is_quota_error(text: str) -> bool:
    return bool(QUOTA_ERROR_RE.search(text or ""))


@dataclass
class JobRecord:
    job_id: str
    turn_id: str
    folder: str
    model: str | None
    mode: str
    prompt_preview: str
    started_monotonic: float
    started_wall: float
    finished_monotonic: float | None = None
    future: Future[str] | None = None
    proc: subprocess.Popen[str] | None = None
    cancelled: bool = False
    status: str = "RUNNING"  # RUNNING | DONE | ERROR | CANCELLED
    tool: str = "ask_agy_start"  # tool_name of the call; "room_*" = a room turn
    lock: threading.Lock = field(default_factory=threading.Lock)


EventCallback = Callable[[dict[str, Any]], None]


class _StreamState:
    """Incremental parser for `agy --output-format stream-json` (one JSON event per line)."""

    def __init__(self) -> None:
        self.result: dict[str, Any] | None = None
        self.steps = 0
        self.step_types: set[str] = set()
        self.last_error: str | None = None  # error text of the most recent failed step
        self._text: list[str] = []

    def feed(self, raw: str) -> tuple[str | None, bool]:
        """Consume one line; return (label for the live view or None, whether a step finished)."""
        line = raw.strip()
        if not line:
            return None, False
        try:
            obj = json.loads(line)
        except ValueError:
            return None, False
        if not isinstance(obj, dict):
            return None, False
        kind = obj.get("event")
        if kind == "result" and isinstance(obj.get("result"), dict):
            self.result = obj["result"]
            return "finishing", False
        if kind is None and "status" in obj:  # plain json mode: the whole result on one line
            self.result = obj
            return "finishing", False
        if kind == "step_update" and isinstance(obj.get("step_update"), dict):
            step = obj["step_update"]
            self.step_types.add(str(step.get("step_type") or ""))
            if isinstance(step.get("error"), str) and step["error"].strip():
                self.last_error = step["error"].strip()
            elif str(step.get("state") or "").upper() in ("ERROR", "FAILED"):
                self.last_error = f"{describe_step(step)} failed"
            if step.get("step_type") == "agent_response" and isinstance(step.get("text_delta"), str):
                self._text.append(step["text_delta"])
            done = step.get("state") == "DONE"
            if done:
                self.steps += 1
            return describe_step(step), done
        if kind == "init":
            return "agy started", False
        return None, False

    def partial_text(self) -> str:
        return "".join(self._text).strip()


class AgyRunner:
    """Executes `agy` commands safely with validation, job tracking, cancellation, and fallback."""

    def __init__(self, config: BridgeConfig, on_event: EventCallback | None = None) -> None:
        self.config = config
        self._on_event = on_event
        self._blocked_patterns = config.compiled_blocked_patterns()
        self._executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="agy-job")
        self._jobs: dict[str, JobRecord] = {}
        self._jobs_lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}
        self._cooldowns_lock = threading.Lock()
        self._models_cache: tuple[float, str] | None = None
        self._models_cache_ttl_s = 300.0
        self._agy_help: str | None = None  # `agy --help`, read once
        # turn_id -> live progress of a running agy call (for the viewer)
        self._live: dict[str, dict[str, Any]] = {}
        # turn_id -> the MCP client behind a running call (see caller.py)
        self._callers: dict[str, dict[str, str] | None] = {}
        self._live_lock = threading.Lock()
        # Shared with other bridge processes: only one of them owns the viewer port.
        self.live_board = LiveBoard(config.log_dir / "live")
        self.live_instance = LiveBoard.new_instance_id()
        self.permissions = FolderPermissions(config.log_dir, self.live_instance)
        self._live_dirty = False
        self._agent_pids: set[int] = set()  # agents this process is running
        self._publish_lock = threading.Lock()
        # Set in an MCP server: refuse to delegate when an agent of ours started that server.
        self.guard_nesting = False
        self._ancestors: list[int] | None = None
        # Where agy keeps per-conversation transcripts (used to explain an empty reply).
        self.agy_brain_dir = Path.home() / ".gemini" / "antigravity-cli" / "brain"
        self._publisher: threading.Thread | None = None
        self._publisher_stop = threading.Event()

    # --- Live progress (watchdog life signals) --------------------------------

    def _live_start(self, turn_id: str, job: JobRecord | None, folder: str, tool: str = "") -> None:
        self._ensure_publisher()
        now = time.time()
        with self._live_lock:
            self._live_dirty = True
            self._live[turn_id] = {
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "folder": folder,
                "tool": tool,
                "started": now,
                "last_signal": now,
                "steps": 0,
                "current": "starting agy",
                "watchdog_idle_s": self.config.watchdog_idle_s,
            }

    def _live_signal(self, turn_id: str, current: str | None = None, step_done: bool = False) -> None:
        with self._live_lock:
            entry = self._live.get(turn_id)
            if entry is None:
                return
            entry["last_signal"] = time.time()
            self._live_dirty = True
            if current:
                entry["current"] = current
            if step_done:
                entry["steps"] += 1

    def _live_end(self, turn_id: str) -> None:
        with self._live_lock:
            self._live.pop(turn_id, None)
            self._live_dirty = True

    def agent_started(self, pid: int) -> None:
        """Publish an agent process at once, so that a Parlens it starts can recognise it."""
        self._ensure_publisher()
        with self._live_lock:
            self._agent_pids.add(pid)
        try:
            self._publish()
        except OSError as e:
            log.warning("could not publish the agent process: %s", e)

    def agent_ended(self, pid: int) -> None:
        with self._live_lock:
            self._agent_pids.discard(pid)
            self._live_dirty = True

    def nested(self) -> bool:
        """Whether an agent started by Parlens (this process or another one) started this process."""
        if marked_nested():
            return True
        agents = self.live_board.agent_pids()
        if not agents:
            return False
        if self._ancestors is None:
            self._ancestors = ancestors()
        return not agents.isdisjoint(self._ancestors)

    def _publish(self) -> bool:
        """Write this process's live file, or remove it when there is nothing to report."""
        with self._publish_lock:
            runs, jobs = self.live_status(), self.list_jobs()
            with self._live_lock:
                agents = sorted(self._agent_pids)
            if runs or jobs or agents:
                self.live_board.publish(self.live_instance, runs, jobs, agents)
                return True
            self.live_board.withdraw(self.live_instance)
            return False

    def _ensure_publisher(self) -> None:
        if self._publisher is not None or self._publisher_stop.is_set():
            return
        with self._live_lock:
            if self._publisher is None:
                self._publisher = threading.Thread(target=self._publish_loop, name="parlens-live", daemon=True)
                self._publisher.start()

    def _publish_loop(self) -> None:
        """Once a second: honour cross-process cancel requests, then publish live state.

        Writes happen at most once a second (agy emits many lines per second while it
        streams text) and at least every HEARTBEAT_S while there is anything to report,
        so other processes can tell a live bridge from a dead one even while agy is
        silently thinking.
        """
        last_write = 0.0
        while not self._publisher_stop.wait(1.0):
            try:
                self._apply_cancel_requests()
                with self._live_lock:
                    dirty, self._live_dirty = self._live_dirty, False
                now = time.monotonic()
                if dirty or now - last_write >= HEARTBEAT_S:
                    self._publish()
                    last_write = now
            except Exception as e:  # live state is best effort; never disturb agy runs
                log.debug("live publish failed: %s", e)

    def _apply_cancel_requests(self) -> None:
        with self._jobs_lock:
            running = [j for j in self._jobs.values() if not (j.future and j.future.done()) and not j.cancelled]
        for job in running:
            if self.live_board.cancel_requested(job.job_id):
                log.info("cancel requested by another bridge process for job=%s", job.job_id)
                self.cancel_job(job.job_id)
                self.live_board.clear_cancel(job.job_id)

    def live_status(self) -> list[dict[str, Any]]:
        """Snapshot of running agy calls: current step and seconds since the last life signal."""
        now = time.time()
        with self._live_lock:
            items = [dict(e) for e in self._live.values()]
        for e in items:
            e["idle_s"] = round(now - e["last_signal"], 1)
            e["elapsed_s"] = round(now - e["started"], 1)
        return items

    # --- Validation ---------------------------------------------------------

    def check_folder(self, folder: str) -> Path:
        """Resolve folder and verify it resides under one of allowed_roots."""
        try:
            path = Path(folder).expanduser().resolve(strict=True)
        except (OSError, RuntimeError) as e:
            raise BridgeError(f"Folder not found: {folder} ({e})") from None
        if not path.is_dir():
            raise BridgeError(f"Not a directory: {path}")
        roots = self.config.refresh_allowed_roots()
        if any(path.is_relative_to(root) for root in roots):
            self.permissions.withdraw(path)  # allowed another way while the question was open
        elif not self.permissions.is_allowed(path):
            raise FolderNotAllowed(path, self._not_allowed_text(path, roots))
        return path

    def _not_allowed_text(self, path: Path, roots: list[Path]) -> str:
        allowed = ", ".join(str(r) for r in roots) or "none"
        command = f"in a terminal (it applies at once, no restart):\n{allow_command(path, self.config)}"
        if self.permissions.is_denied(path):
            return (
                f"The user declined access to {path}. Do not ask again and do not work around it; "
                f"continue without this folder. If they change their mind, they can run this {command}"
            )
        head = f"Folder outside allowed_roots: {path}. Allowed: {allowed}\nOnly the user can decide to allow it. "
        if url := self.permissions.waiting_at(path):
            return head + (
                f"They are being asked in the Parlens viewer: {url} - tell them to answer there, "
                f"then call this tool again. Or they run this {command}"
            )
        return head + f"Ask them; if they agree, they run this {command}"

    def is_model_blocked(self, model: str | None) -> bool:
        if not model:
            return False
        return any(p.search(model) for p in self._blocked_patterns)

    def validate_request(
        self,
        prompt: str,
        folder: str,
        model: str | None,
        mode: str,
        conversation_id: str | None,
    ) -> Path:
        if self.guard_nesting and self.nested():
            raise BridgeError(NESTED_TEXT)
        if not prompt or not prompt.strip():
            raise BridgeError("Prompt cannot be empty.")
        size = len(prompt.encode("utf-8", "replace"))
        if size > MAX_PROMPT_BYTES:
            raise BridgeError(
                f"Prompt too long: {size:,} bytes, the limit is {MAX_PROMPT_BYTES:,}. agy would silently cut off "
                "its end. Put the long part in a file inside the folder and ask agy to read that file."
            )
        cwd = self.check_folder(folder)
        if mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {sorted(ALLOWED_MODES)}")
        if model is not None:
            if not MODEL_RE.fullmatch(model):
                raise BridgeError(f"Invalid model name: {model!r}")
            if self.is_model_blocked(model):
                raise BridgeError(
                    f"Model is blocked by bridge policy (quota protection): {model}. "
                    "Update blocked_model_patterns in config.json to allow it."
                )
        if conversation_id is not None and not CONVERSATION_RE.fullmatch(conversation_id):
            raise BridgeError(f"Invalid conversation_id (must be UUID): {conversation_id!r}")
        if not self.config.agy_path or not Path(self.config.agy_path).is_file():
            raise BridgeError(
                f"Antigravity CLI (agy) not found ({self.config.agy_path!r}). "
                "Ensure `agy` is installed and on PATH or set agy_path in config.json."
            )
        return cwd

    # --- Event emission -----------------------------------------------------

    def _emit(self, event: dict[str, Any]) -> None:
        if not self._on_event:
            return
        # Always present, None = the client gave no name (its absence marks older log lines).
        event["caller"] = self._callers.get(str(event.get("turn_id")))
        try:
            self._on_event(event)
        except Exception as e:
            log.warning("failed to emit event: %s", e)

    # --- Reasoning effort -----------------------------------------------------

    def normalize_effort(self, effort: str | None) -> str | None:
        """Validate an effort level (falls back to config.default_effort); None = agy's default."""
        raw = (effort if effort is not None else self.config.default_effort) or ""
        level = raw.strip().lower()
        if not level:
            return None
        if level not in EFFORT_LEVELS:
            raise BridgeError(f"Invalid effort: {raw!r}. Allowed: {', '.join(EFFORT_LEVELS)}")
        return level

    def _available_model_ids(self) -> set[str] | None:
        try:
            text = self.list_models()
        except BridgeError:
            return None
        ids = {line.split("\t", 1)[0].strip() for line in text.splitlines() if "\t" in line}
        return ids or None

    def _apply_effort(
        self, model: str | None, effort: str | None, strict: bool
    ) -> tuple[str | None, str | None]:
        """Return (model id to run, value for --effort or None).

        - no effort requested: unchanged
        - no model (agy default): pass --effort
        - model id ending in a level (gemini-4-carbon-high): swap the suffix
          (-> gemini-4-carbon-low) so the id and the flag can't contradict each other
        - other model ids (e.g. orchestrators): pass --effort
        A level the model family doesn't offer is an error for the requested model
        (strict) and leaves fallback models on their own level.
        """
        if not effort:
            return model, None
        if model is None:
            return None, effort
        m = EFFORT_SUFFIX_RE.match(model)
        if not m:
            return model, effort
        if m["level"] == effort:
            return model, None
        target = f"{m['base']}-{effort}"
        ids = self._available_model_ids()
        if ids is None or target in ids:
            return target, None
        if strict:
            offered = sorted(
                {mm["level"] for i in ids if (mm := EFFORT_SUFFIX_RE.match(i)) and mm["base"] == m["base"]},
                key=EFFORT_LEVELS.index,
            )
            raise BridgeError(
                f"{m['base']} has no '{effort}' effort level. Available: {', '.join(offered) or 'unknown'} "
                "(see agy_models)."
            )
        return model, None

    # --- Quota-aware model fallback -----------------------------------------

    def _is_cooling_down(self, model: str) -> bool:
        now = time.monotonic()
        with self._cooldowns_lock:
            until = self._cooldowns.get(model)
            if until is None:
                return False
            if now >= until:
                self._cooldowns.pop(model, None)
                return False
            return True

    def _mark_cooldown(self, model: str) -> None:
        until = time.monotonic() + self.config.quota_cooldown_s
        with self._cooldowns_lock:
            self._cooldowns[model] = until
        log.warning("model %s placed on quota cooldown for %ss", model, self.config.quota_cooldown_s)

    def _build_model_chain(self, requested_model: str | None) -> list[str | None]:
        """Build ordered list of candidate models respecting cooldowns and blocklist."""
        primary = requested_model or self.config.default_model
        chain: list[str | None] = []

        if primary is not None:
            if not self._is_cooling_down(primary):
                chain.append(primary)
        else:
            chain.append(None)

        for fb in self.config.fallback_models:
            if fb == primary or self.is_model_blocked(fb) or self._is_cooling_down(fb):
                continue
            if MODEL_RE.fullmatch(fb):
                chain.append(fb)

        # If every model is on cooldown, still try primary so the user gets a clear error
        if not chain:
            chain.append(primary)
        return chain

    # --- Subprocess execution -----------------------------------------------

    def _exec_process(
        self,
        cmd: list[str],
        cwd: Path,
        timeout_s: int,
        job: JobRecord | None = None,
    ) -> tuple[int, str, str]:
        """Run subprocess via Popen so it can be cancelled cleanly from another thread."""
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
                shell=False,
                **popen_platform_kwargs(),
            )
        except OSError as e:
            raise BridgeError(f"Failed to launch agy ({self.config.agy_path}): {e}") from None

        if job is not None:
            with job.lock:
                if job.cancelled:
                    kill_process_tree(proc)
                    raise BridgeError("Job was cancelled before start.")
                job.proc = proc

        try:
            stdout, stderr = proc.communicate(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            try:
                proc.communicate(timeout=3)
            except Exception:
                pass
            raise BridgeError(f"Timeout: agy did not finish within {timeout_s}s.") from None
        finally:
            if job is not None:
                with job.lock:
                    job.proc = None

        if job is not None and job.cancelled:
            raise BridgeError("Job was cancelled by user.")

        return proc.returncode, stdout or "", stderr or ""

    def _exec_stream(
        self,
        cmd: list[str],
        cwd: Path,
        timeout_s: int | None,
        job: JobRecord | None = None,
        idle_s: int | None = None,
        on_line: Callable[[str], None] | None = None,
        stdin_text: str | None = None,
    ) -> tuple[int, str, str]:
        """Run agy through exec_stream(); a job's cancel kills the process it registered."""

        started: list[int] = []

        def _register(proc: subprocess.Popen[str]) -> None:
            started.append(proc.pid)
            self.agent_started(proc.pid)
            if job is None:
                return
            with job.lock:
                if job.cancelled:
                    kill_process_tree(proc)
                    raise BridgeError("Job was cancelled before start.")
                job.proc = proc

        try:
            result = exec_stream(
                cmd, cwd, label="agy", idle_s=idle_s, timeout_s=timeout_s,
                on_line=on_line, on_start=_register, stdin_text=stdin_text, env=agent_env(),
            )
        finally:
            for pid in started:
                self.agent_ended(pid)
            if job is not None:
                with job.lock:
                    job.proc = None
        if job is not None and job.cancelled:
            raise BridgeError("Job was cancelled by user.")
        return result

    # --- Core ask implementation --------------------------------------------

    def ask_sync(
        self,
        prompt: str,
        folder: str,
        model: str | None = None,
        mode: str | None = None,
        timeout_s: int | None = None,
        conversation_id: str | None = None,
        caller_model: str | None = None,
        caller: dict[str, str] | None = None,
        tool_name: str = "ask_agy",
        job: JobRecord | None = None,
        effort: str | None = None,
        raw_command: bool = False,
    ) -> str:
        """Run one agy turn. raw_command=True sends the prompt as an agy slash command
        (internal use only, e.g. "/compact"); user prompts always go through the slash guard."""
        eff_mode = mode or self.config.default_mode
        cwd = self.validate_request(prompt, folder, model, eff_mode, conversation_id)
        eff_effort = self.normalize_effort(effort)
        # No total time limit by default: the inactivity watchdog (watchdog_idle_s) decides
        # when a silent agy is stuck. An explicit timeout_s > 0 still acts as a hard cap.
        raw_timeout = int(timeout_s if timeout_s is not None else self.config.default_timeout_s)
        eff_timeout = (
            max(self.config.min_timeout_s, min(raw_timeout, self.config.max_timeout_s)) if raw_timeout > 0 else 0
        )
        raw_caller = (caller_model or self.config.caller_model or "").strip()
        eff_caller = raw_caller[:64] if raw_caller else None

        turn_id = job.turn_id if job else uuid.uuid4().hex[:12]
        # Effort is applied to the requested model first (so cooldowns see the real id),
        # then best-effort to fallback models (each keeps its own level if unavailable).
        primary, primary_flag = self._apply_effort(model or self.config.default_model, eff_effort, strict=True)
        if primary and self.is_model_blocked(primary):
            raise BridgeError(f"Model is blocked by bridge policy (quota protection): {primary}.")
        candidates: list[tuple[str | None, str | None]] = []
        for idx, cand in enumerate(self._build_model_chain(primary)):
            candidates.append(
                (cand, primary_flag) if idx == 0 and cand == primary
                else self._apply_effort(cand, eff_effort, strict=False)
            )
        display_model = candidates[0][0] or "default"

        # Register live progress before the request event, so the viewer never sees a
        # request whose run is not yet known.
        self._callers[turn_id] = caller
        self._live_start(turn_id, job, str(cwd), tool_name)
        try:
            return self._ask_candidates(
                prompt, cwd, candidates, display_model, eff_mode, eff_timeout,
                conversation_id, eff_caller, turn_id, tool_name, job, eff_effort, raw_command,
            )
        finally:
            self._callers.pop(turn_id, None)
            self._live_end(turn_id)

    def _ask_candidates(
        self,
        prompt: str,
        cwd: Path,
        candidates: list[tuple[str | None, str | None]],
        display_model: str,
        eff_mode: str,
        eff_timeout: int,
        conversation_id: str | None,
        eff_caller: str | None,
        turn_id: str,
        tool_name: str,
        job: JobRecord | None,
        effort: str | None = None,
        raw_command: bool = False,
    ) -> str:
        self._emit({
            "event": "request",
            "turn_id": turn_id,
            "job_id": job.job_id if job else None,
            "tool": tool_name,
            "sender": "caller",
            "caller_model": eff_caller,
            "folder": str(cwd),
            "model": display_model,
            "mode": eff_mode,
            "effort": effort,
            "conversation_id": conversation_id,
            "text": prompt,
        })

        last_error: BridgeError | None = None
        for idx, (candidate, effort_flag) in enumerate(candidates):
            if idx > 0:
                self._emit({
                    "event": "fallback",
                    "turn_id": turn_id,
                    "job_id": job.job_id if job else None,
                    "sender": "bridge",
                    "folder": str(cwd),
                    "model": candidate or "default",
                    "mode": eff_mode,
                    "conversation_id": conversation_id,
                    "text": f"Quota/rate-limit detected; falling back to model `{candidate or 'default'}`.",
                })

            try:
                return self._run_single_attempt(
                    prompt=prompt,
                    cwd=cwd,
                    model=candidate,
                    mode=eff_mode,
                    timeout_s=eff_timeout,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    job=job,
                    tool_name=tool_name,
                    effort_flag=effort_flag,
                    raw_command=raw_command,
                )
            except BridgeError as err:
                last_error = err
                if job is not None and job.cancelled:
                    raise
                if isinstance(err, QuotaError) and idx + 1 < len(candidates):
                    if candidate:
                        self._mark_cooldown(candidate)
                    continue
                raise

        assert last_error is not None
        raise last_error

    def _run_single_attempt(
        self,
        *,
        prompt: str,
        cwd: Path,
        model: str | None,
        mode: str,
        timeout_s: int,
        conversation_id: str | None,
        turn_id: str,
        job: JobRecord | None,
        tool_name: str,
        effort_flag: str | None = None,
        raw_command: bool = False,
    ) -> str:
        assert self.config.agy_path is not None
        cmd = [
            self.config.agy_path,
            "--mode",
            mode,
            "--print-timeout",
            f"{timeout_s}s",  # 0s = no limit (agy waits until the turn completes)
            "--output-format",
            "stream-json",  # one JSON event per line: life signals for the watchdog
        ]
        if model:
            cmd += ["--model", model]
        if effort_flag:
            cmd += ["--effort", effort_flag]
        if conversation_id:
            cmd += ["--conversation", conversation_id]
        sent = prompt if raw_command else self._literal_prompt(prompt)
        stdin_text: str | None = None
        if self._agy_is_current():
            if mode == "plan":
                cmd += ["--settings", PLAN_MODE_SETTINGS]
            # Through stdin: a command line is limited to ~32K characters on Windows and
            # visible to every user in the process list on Linux and macOS.
            stdin_text = sent
        elif mode == "plan" and conversation_id and not raw_command:
            raise BridgeError(
                "This version of agy can edit files when it continues a conversation, even in plan mode. "
                "Update it with `agy update`, or start a new conversation."
            )
        else:
            cmd += ["--print", sent]

        log.info(
            "%s folder=%s mode=%s model=%s conv=%s timeout=%s watchdog=%ss",
            tool_name, cwd, mode, model, conversation_id, timeout_s or "none", self.config.watchdog_idle_s,
        )

        stream = _StreamState()

        def _on_line(raw: str) -> None:
            label, step_done = stream.feed(raw)
            self._live_signal(turn_id, label, step_done)

        started = time.monotonic()
        try:
            returncode, stdout, stderr = self._exec_stream(
                cmd,
                cwd,
                timeout_s + 30 if timeout_s else None,
                job=job,
                idle_s=self.config.watchdog_idle_s or None,
                on_line=_on_line,
                stdin_text=stdin_text,
            )
        except BridgeError as e:
            elapsed = time.monotonic() - started
            if stream.partial_text():
                e = type(e)(
                    f"{e}\n--- partial response before stop ---\n"
                    f"{truncate(stream.partial_text(), self.config.max_err_chars, tail=True)}"
                )
            status = (
                "CANCELLED" if (job and job.cancelled)
                else "WATCHDOG" if isinstance(e, WatchdogError)
                else "TIMEOUT" if "Timeout" in str(e)
                else "ERROR"
            )
            self._emit({
                "event": "cancelled" if status == "CANCELLED" else "error",
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "tool": tool_name,
                "sender": "antigravity",
                "folder": str(cwd),
                "model": model or "default",
                "mode": mode,
                "conversation_id": conversation_id,
                "status": status,
                "elapsed_s": round(elapsed, 2),
                "text": str(e),
            })
            raise e from None

        elapsed = time.monotonic() - started
        shown_stdout = stream.partial_text() or stdout
        if returncode != 0:
            err_text = (
                f"agy exited with code {returncode} ({elapsed:.0f}s)\n"
                f"--- stderr ---\n{truncate(stderr.strip(), self.config.max_err_chars, tail=True)}\n"
                f"--- stdout ---\n{truncate(shown_stdout.strip(), self.config.max_err_chars, tail=True)}"
            )
            self._emit({
                "event": "error",
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "tool": tool_name,
                "sender": "antigravity",
                "folder": str(cwd),
                "model": model or "default",
                "mode": mode,
                "conversation_id": conversation_id,
                "status": f"EXIT_{returncode}",
                "elapsed_s": round(elapsed, 2),
                "text": err_text,
            })
            exc_cls = QuotaError if is_quota_error(f"{stderr}\n{stdout}") else BridgeError
            raise exc_cls(err_text)

        data = stream.result
        if data is None:
            try:  # plain `--output-format json` output (also used by test doubles)
                legacy = json.loads(stdout)
                data = legacy if isinstance(legacy, dict) else None
            except ValueError:
                data = None
        if data is None:
            err_text = (
                "agy finished without a result event.\n"
                f"--- stdout ---\n{truncate(shown_stdout.strip(), self.config.max_err_chars, tail=True)}\n"
                f"--- stderr ---\n{truncate(stderr.strip(), self.config.max_err_chars, tail=True)}"
            )
            self._emit({
                "event": "error",
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "tool": tool_name,
                "sender": "antigravity",
                "folder": str(cwd),
                "model": model or "default",
                "mode": mode,
                "conversation_id": conversation_id,
                "status": "INVALID_JSON",
                "elapsed_s": round(elapsed, 2),
                "text": err_text,
            })
            exc_cls = QuotaError if is_quota_error(f"{stderr}\n{stdout}") else BridgeError
            raise exc_cls(err_text)

        status = str(data.get("status") or "UNKNOWN")
        conv = data.get("conversation_id")
        response = str(data.get("response") or "").strip()
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        if not response:
            # agy ended its turn without writing a reply, typically because a step failed
            # (e.g. a shell command was denied in plan mode). Say why instead of "(empty output)".
            reason = stream.last_error or self._transcript_last_error(conv or conversation_id)
            response = (
                "[bridge] agy ended its turn without a reply."
                + (f" Last step error: {truncate(reason, 600)}" if reason else "")
            )

        self._emit({
            "event": "response",
            "turn_id": turn_id,
            "job_id": job.job_id if job else None,
            "tool": tool_name,
            "sender": "antigravity",
            "folder": str(cwd),
            "model": model or "default",
            "mode": mode,
            "conversation_id": conv or conversation_id,
            "status": status,
            "elapsed_s": round(elapsed, 2),
            "tokens": usage.get("total_tokens"),
            "cache_tokens": usage.get("cache_read_tokens"),
            "steps": stream.steps or None,
            "text": response or "(empty output)",
        })

        header = (
            f"[conversation_id={conv} | status={status} | model={model or 'default'} | "
            f"mode={mode} | folder={cwd} | {elapsed:.0f}s | "
            f"tokens={usage.get('total_tokens', '?')} (cache={usage.get('cache_read_tokens', '?')})]"
        )
        # The prompt is deliberately NOT echoed back: the caller already has it in its own
        # context, and echoing it cost ~750 tokens per call that stayed in context for good.
        # (The full prompt is still recorded in the viewer log.)
        body = (
            f"<<< Antigravity response:\n{truncate(response, self.config.max_output_chars) or '(empty output)'}"
        )

        if raw_command and prompt == "/compact" and status == "SUCCESS" and "checkpoint" not in stream.step_types:
            body += "\n\n[bridge] Warning: agy did not report a context checkpoint; the conversation may not be compacted."

        if status != "SUCCESS":
            # Classify on agy's status/error/response only; `body` also contains the prompt.
            agy_side = f"{status}\n{data.get('error') or ''}\n{response}"
            exc_cls = QuotaError if is_quota_error(agy_side) else BridgeError
            raise exc_cls(f"{header}\n{body}")

        return f"{header}\n{body}"

    def _transcript_last_error(self, conversation_id: str | None) -> str | None:
        """Error of the conversation's last step, read from agy's own transcript log (best effort)."""
        if not conversation_id or not CONVERSATION_RE.fullmatch(conversation_id):
            return None
        path = self.agy_brain_dir / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            with path.open("rb") as f:
                f.seek(0, os.SEEK_END)
                f.seek(max(0, f.tell() - 65536))
                tail = f.read().decode("utf-8", errors="replace")
        except OSError:
            return None
        for line in reversed(tail.splitlines()):
            try:
                rec = json.loads(line)
            except ValueError:
                continue  # first line of the tail may be cut
            if not isinstance(rec, dict):
                return None
            # Only the very last step counts: an older error belongs to an earlier turn.
            if str(rec.get("status") or "").upper() == "ERROR" and isinstance(rec.get("error"), str):
                return rec["error"].strip()
            return None
        return None

    # Prepended to prompts that start with "/" so agy treats them as text for the model.
    SLASH_GUARD_PREFIX = "Request (literal text, not a command):\n"

    def _agy_is_current(self) -> bool:
        """Whether agy has `--settings` (plan mode's write ban); such versions also read stdin."""
        if self._agy_help is None:
            try:
                rc, out, err = self._exec_process([str(self.config.agy_path), "--help"], Path.home(), 15)
            except BridgeError:
                return True  # can't tell: use the safe way; if agy is broken, the call itself says so
            if rc != 0 and not (out or err):
                return True
            self._agy_help = out + err
        return "--settings" in self._agy_help

    def _literal_prompt(self, prompt: str) -> str:
        """Stop a prompt that starts with "/" from running as an agy slash command.

        In print mode agy executes a leading "/command" itself (e.g. /model, /config)
        instead of sending it to the model. agy's --disable-slash-commands would prevent
        that, but it also silently disables --mode plan (agy warns: "--mode plan has no
        effect while slash command expansion is disabled"), which would drop the bridge's
        read-only default. A short text prefix keeps plan mode intact.
        """
        if self.config.allow_agy_slash_commands or not prompt.lstrip().startswith("/"):
            return prompt
        return self.SLASH_GUARD_PREFIX + prompt

    def start_compact(
        self,
        conversation_id: str,
        folder: str,
        caller_model: str | None = None,
        caller: dict[str, str] | None = None,
    ) -> str:
        """Start agy's own `/compact` on a saved conversation as a background job.

        The history is replaced by a summary checkpoint, so later turns that continue the
        conversation send far fewer input tokens. Costs one summarization call; the
        conversation id stays the same. Returns the job id.
        """
        if not conversation_id:
            raise BridgeError("conversation_id is required.")
        return self.start_job(
            "/compact",
            folder,
            mode="plan",
            conversation_id=conversation_id,
            caller_model=caller_model,
            caller=caller,
            tool_name="agy_compact",
            raw_command=True,
        )

    # --- Async job management -----------------------------------------------

    def _prune_jobs(self) -> None:
        now = time.monotonic()
        with self._jobs_lock:
            expired = [
                jid
                for jid, job in self._jobs.items()
                if job.future and job.finished_monotonic is not None
                and (now - job.finished_monotonic) > JOB_RETENTION_S
            ]
            for jid in expired:
                self._jobs.pop(jid, None)

    def start_job(
        self,
        prompt: str,
        folder: str,
        model: str | None = None,
        mode: str | None = None,
        timeout_s: int | None = None,
        conversation_id: str | None = None,
        caller_model: str | None = None,
        caller: dict[str, str] | None = None,
        tool_name: str = "ask_agy_start",
        effort: str | None = None,
        raw_command: bool = False,
    ) -> str:
        eff_mode = mode or self.config.default_mode
        cwd = self.validate_request(prompt, folder, model, eff_mode, conversation_id)
        self.normalize_effort(effort)  # fail fast on an invalid level
        self._prune_jobs()
        self._ensure_publisher()

        job_id = uuid.uuid4().hex[:12]
        turn_id = uuid.uuid4().hex[:12]
        job = JobRecord(
            job_id=job_id,
            turn_id=turn_id,
            folder=str(cwd),
            model=model or self.config.default_model,
            mode=eff_mode,
            prompt_preview=prompt.strip().replace("\n", " ")[:100],
            started_monotonic=time.monotonic(),
            started_wall=time.time(),
            tool=tool_name,
        )

        def _worker() -> str:
            try:
                res = self.ask_sync(
                    prompt=prompt,
                    folder=str(cwd),
                    model=model,
                    mode=eff_mode,
                    timeout_s=timeout_s,
                    conversation_id=conversation_id,
                    caller_model=caller_model,
                    caller=caller,
                    tool_name=tool_name,
                    job=job,
                    effort=effort,
                    raw_command=raw_command,
                )
                job.status = "DONE"
                return res
            except Exception:
                job.status = "CANCELLED" if job.cancelled else "ERROR"
                raise

        def _finished(_future: Future[str]) -> None:
            job.finished_monotonic = time.monotonic()

        job.future = self._executor.submit(_worker)
        job.future.add_done_callback(_finished)  # also runs for a job cancelled before it started
        with self._jobs_lock:
            self._jobs[job_id] = job
        with self._live_lock:
            self._live_dirty = True
        log.info("started async job=%s folder=%s mode=%s", job_id, cwd, eff_mode)
        return job_id

    def get_job_result(self, job_id: str, wait_s: int = 40) -> tuple[str, str]:
        """Return (state, message). Raises BridgeError for unknown job or failed job."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None or job.future is None:
            raise BridgeError(f"Unknown job_id: {job_id!r}")
        eff_wait = max(1, min(int(wait_s), MAX_RESULT_WAIT_S))
        try:
            output = job.future.result(timeout=eff_wait)
            return "DONE", output
        except FutureTimeout:
            elapsed = time.monotonic() - job.started_monotonic
            return "RUNNING", f"job_id={job_id} | status=RUNNING | {elapsed:.0f}s elapsed | call ask_agy_result again"
        except BridgeError as e:
            state = "CANCELLED" if job.cancelled else "ERROR"
            raise BridgeError(f"job_id={job_id} | status={state}\n{e}") from None
        except Exception as e:
            log.exception("unexpected error in job %s", job_id)
            raise BridgeError(f"job_id={job_id} | status=ERROR | unexpected: {e}") from None

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a running async job and terminate its subprocess tree."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            return False
        with job.lock:
            if job.future and job.future.done():
                return False
            job.cancelled = True
            job.status = "CANCELLED"
            proc = job.proc
        if proc is not None:
            kill_process_tree(proc)
        if job.future:
            job.future.cancel()
        log.info("cancelled job=%s", job_id)
        return True

    def list_jobs(self) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._jobs_lock:
            items = list(self._jobs.values())
        result: list[dict[str, Any]] = []
        for job in reversed(items):
            done = bool(job.future and job.future.done())
            result.append({
                "job_id": job.job_id,
                "turn_id": job.turn_id,
                "status": job.status if done or job.cancelled else "RUNNING",
                "folder": job.folder,
                "model": job.model or "default",
                "mode": job.mode,
                "elapsed_s": round((job.finished_monotonic or now) - job.started_monotonic, 1),
                "preview": job.prompt_preview,
                "tool": job.tool,
            })
        return result

    def list_models(self, refresh: bool = False) -> str:
        now = time.monotonic()
        if not refresh and self._models_cache and (now - self._models_cache[0]) < self._models_cache_ttl_s:
            return self._models_cache[1]
        if not self.config.agy_path or not Path(self.config.agy_path).is_file():
            raise BridgeError(f"Antigravity CLI (agy) not found: {self.config.agy_path!r}")
        cwd = self.config.allowed_roots[0] if self.config.allowed_roots else Path.cwd()
        rc, out, err = self._exec_process([self.config.agy_path, "models"], cwd, 60)
        if rc != 0:
            raise BridgeError(
                f"agy models failed (exit {rc})\n"
                f"--- stderr ---\n{truncate(err.strip(), self.config.max_err_chars, tail=True)}"
            )
        text = out.strip() or "(empty output)"
        self._models_cache = (now, text)
        return text

    def list_model_entries(self, refresh: bool = False) -> list[dict[str, Any]]:
        """Parse `agy models` output into structured entries for UI dropdowns."""
        text = self.list_models(refresh=refresh)
        entries: list[dict[str, Any]] = []
        seen: set[str] = set()
        for line in text.splitlines():
            if "\t" not in line:
                continue
            model_id, label = line.split("\t", 1)
            model_id = model_id.strip()
            label = label.strip() or model_id
            if not model_id or model_id in seen:
                continue
            seen.add(model_id)
            entries.append({
                "id": model_id,
                "label": label,
                "blocked": self.is_model_blocked(model_id),
            })
        return entries

    def cleanup_all(self) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
        for job in jobs:
            with job.lock:
                proc = job.proc
                job.cancelled = True
            if proc is not None:
                kill_process_tree(proc)
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._publisher_stop.set()
        self.permissions.close()
        try:
            self.live_board.withdraw(self.live_instance)
        except OSError:
            pass
