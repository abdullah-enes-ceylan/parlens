"""Cross-platform Antigravity CLI (agy) runner with async jobs, cancellation, and quota-aware fallback."""

from __future__ import annotations

import json
import logging
import math
import os
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import CancelledError, Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable

from .backends import (
    GIT_ANSWER,
    AGENT_NAMES,
    WRITE_MODES,
    AgentCommand,
    AgentOutcome,
    AgentRequest,
    AgyStream,
    Backend,
    BridgeError,
    ClaudeBackend,
    CodexBackend,
    FolderNotAllowed,
    NoReplyError,
    QuotaError,
    WatchdogError,
    discover_claude_path,
    discover_codex_path,
    is_quota_error,
    no_reply_text,
    truncate,
)
from .changes import Snapshot, changes_since, changes_text, snapshot
from .config import IS_WINDOWS, BridgeConfig, env, find_program
from .filelock import file_lock
from .live import HEARTBEAT_S, LiveBoard
from .permissions import FolderPermissions
from .processes import NESTED_TEXT, agent_env, ancestors, let_go, marked_nested, start_tracked, stop_tracked
from .project_trust import unknown_agy_programs, unknown_claude_settings, unknown_git_programs
from .quota import remember

log = logging.getLogger("parlens.runner")

ALLOWED_MODES = {"plan", "accept-edits", "auto"}
MODEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
CONVERSATION_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
MAX_RESULT_WAIT_S = 45
CANCELLED_TEXT = "status=CANCELLED: stopped by the user."

# agy reasoning effort levels (`agy --effort`). Many agy model ids already end in a level
# (gemini-4-carbon-high, claude-opus-5-5-low), so effort is applied by swapping that suffix.
EFFORT_LEVELS = ("none", "low", "medium", "high", "xhigh", "max")
EFFORT_SUFFIX_RE = re.compile(r"^(?P<base>.+)-(?P<level>none|low|medium|high|xhigh|max)$")
# agy cuts a message at 200,000 bytes, its own plan-mode text (~12 KB) included, and drops the
# end without an error. That is usually where the request is, so longer prompts are refused.
MAX_PROMPT_BYTES = 180_000
# agy can't ask for approval when it runs without a screen: it refuses the command and often ends
# its turn there, without a word. It then gets one more turn, with the same permissions.
GO_ON_PROMPT = (
    "Your last action was not run: nobody can approve it here. Do not repeat it and do not look for a way "
    "around it. {mode} Now write your reply to the request above. If you can't answer without that action, "
    "say what you wanted to do and why{auto}."
)
_GO_ON_MODES = {
    "plan": "This is a read-only run: you may read files with your file tools and use what you were told you can, but "
    "not run other commands or change files.",
    "accept-edits": "In this run you may read and change files with your file tools; only commands need an approval.",
    "auto": "Go on with the tools you may use.",
}


def go_on_prompt(mode: str) -> str:
    return GO_ON_PROMPT.format(
        mode=_GO_ON_MODES[mode], auto="" if mode == "auto" else ", and that `auto` mode would allow it"
    )


_DENIED_RE = re.compile(r"denied permission|permission check failed", re.I)
_DENIED_COMMAND_RE = re.compile(r"denied permission to run command:\s*(.+?)\s*(?:\n\s*Do not attempt|\Z)", re.I | re.S)
# `--mode plan` only tells the model to plan first, and agy drops it when it continues a
# conversation. These rules are enforced by agy itself and win over the user's own allow rules,
# with which a shell command or an MCP tool wrote files in plan mode. Being told of the rule,
# agy also goes on without the command instead of ending its turn there.
PLAN_MODE_DENY = ("write_file(*)", "command(*)", "mcp(*)")
# How long to wait for the rest of the output once an agent has ended. A program it left running
# (a dev server) keeps the output open for as long as it runs.
OUTPUT_GRACE_S = 2.0
# How long an agent that has closed its output may take to end.
EXIT_GRACE_S = 30.0
# How long to wait before asking Codex for its models again after it gave none.
CODEX_MODELS_RETRY_S = 60.0
# A finished job's result can be fetched for this long, counted from its end.
JOB_RETENTION_S = 3600


def temp_folders() -> list[Path]:
    """The system's temp folders, which agy counts as part of every workspace."""
    names = [tempfile.gettempdir(), *(os.environ.get(name) for name in ("TMPDIR", "TEMP", "TMP"))]
    if not IS_WINDOWS:
        names.append("/tmp")
    found: list[Path] = []
    for name in filter(None, names):
        try:
            path = Path(name).resolve()
        except (OSError, RuntimeError):
            continue
        if path not in found:
            found.append(path)
    return found


def agy_settings(mode: str, folder: Path | None) -> dict[str, Any]:
    """Settings for one run of agy; they win over the user's own.

    Except in `auto`, which may do what the user may do, agy is kept to its folder: files
    elsewhere need a permission that nobody can give in print mode. The temp folders need a rule
    of their own. A deny rule can have no exceptions, so there is none for a temp folder that
    contains the folder or lies in it.
    """
    if mode == "auto":
        return {}
    deny = list(PLAN_MODE_DENY) if mode == "plan" else []
    for temp in temp_folders() if folder is not None else ():
        if not (folder.is_relative_to(temp) or temp.is_relative_to(folder)):
            deny += [f"read_file({temp.as_posix()})", f"write_file({temp.as_posix()})"]
    return {"allowNonWorkspaceAccess": False, **({"permissions": {"deny": deny}} if deny else {})}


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
    on_start: Callable[[subprocess.Popen[str]], None] | None = None,
    answered: Callable[[], bool] = lambda: False,
    cancelled: Callable[[], bool] = lambda: False,
) -> tuple[int, str, str]:
    """Run a subprocess, reading stdout/stderr line by line, guarded by an inactivity watchdog.

    Every output line is a life signal. The process is stopped only when it stays silent for
    `idle_s` seconds (WatchdogError) or when an explicit hard `timeout_s` is exceeded.
    `stdin_text` is written unchanged (UTF-8) while the output is read, then stdin is closed.
    `answered`: whether the output already has the final answer. It is never thrown away because
    something doesn't end. `cancelled`: whether the user stopped the run (and its process).
    Returns (returncode, stdout, stderr).
    """
    import queue

    try:
        proc = start_tracked(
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
        try:
            on_start(proc)
        except BaseException:  # e.g. cancelled before start; it has killed proc itself
            let_go(proc)
            raise

    lines: queue.Queue[tuple[str, str | None]] = queue.Queue()
    done = threading.Event()

    def _pump(stream: Any, tag: str) -> None:
        # Goes on after the run for a program that was left running: it would fail on a closed output.
        try:
            for raw in iter(stream.readline, ""):
                if not done.is_set():
                    lines.put((tag, raw))
        except (OSError, ValueError):
            pass
        finally:
            lines.put((tag, None))
            stream.close()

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
    ended: float | None = None  # when the process itself was seen to have ended
    try:
        while open_streams:
            try:
                tag, raw = lines.get(timeout=1.0)
            except queue.Empty:
                tag, raw = "", None
            now = time.monotonic()
            if ended is None and proc.poll() is not None:
                ended = now
            if ended is not None:
                if cancelled():
                    break
                # One that ended well but without an answer may have handed over to another process.
                if (answered() or proc.returncode) and now - ended > OUTPUT_GRACE_S:
                    log.info("%s has ended, but a program it started keeps its output open", label)
                    break
            # The hard cap must be checked on every iteration: a process that keeps
            # printing would otherwise never reach the "no output" branch below.
            if timeout_s and now - started > timeout_s:
                kill_process_tree(proc)
                if answered():
                    return 0, "".join(out_parts), "".join(err_parts)
                raise BridgeError(f"Timeout: {label} did not finish within {timeout_s}s.")
            if not tag:  # no output during this second
                if idle_s and now - last_signal > idle_s:
                    kill_process_tree(proc)
                    if answered():
                        return 0, "".join(out_parts), "".join(err_parts)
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
            proc.wait(timeout=EXIT_GRACE_S)
        except subprocess.TimeoutExpired:
            kill_process_tree(proc)
            if answered():
                return 0, "".join(out_parts), "".join(err_parts)
    except BaseException:
        kill_process_tree(proc)
        raise
    finally:
        done.set()
        let_go(proc)
    return proc.returncode if proc.returncode is not None else -1, "".join(out_parts), "".join(err_parts)


def allow_command(folder: Path, config: BridgeConfig, command: str = "allow") -> str:
    """The terminal command that adds `folder` to the config this process uses."""
    args = [_console_python(), "-m", "parlens", command, str(folder)]
    # A terminal doesn't have the PARLENS_CONFIG the MCP client passes, so name the file.
    if env("CONFIG") and config.config_file:
        args += ["--config", str(config.config_file)]
    return terminal_line(args)


def terminal_line(args: list[str]) -> str:
    """A command to paste into a terminal: PowerShell on Windows, a POSIX shell elsewhere."""
    if not IS_WINDOWS:
        return shlex.join(args)
    if any(c in a for a in args for c in "\r\n\0"):  # no path has them there
        raise ValueError("a line break can't be pasted")
    # PowerShell: single quotes are literal; "&" runs a quoted program. The curved ones end a text as well.
    quoted = [
        a if re.fullmatch(r"[\w:.\\/=-]+", a) else "'" + re.sub("['\u2018-\u201b]", lambda m: m[0] * 2, a) + "'" for a in args
    ]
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
    another one). On Windows the children of a process that already exited are only found if
    it was started with start_tracked().
    """
    try:
        if IS_WINDOWS:
            try:
                if proc.poll() is None:
                    # With its path: Windows would look for it in the current folder first.
                    taskkill = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "taskkill.exe")
                    subprocess.run(
                        [taskkill, "/PID", str(proc.pid), "/T", "/F"],
                        capture_output=True,
                        shell=False,
                        timeout=10,
                    )
            except (OSError, subprocess.TimeoutExpired) as e:
                log.warning("taskkill failed for pid=%s: %s", proc.pid, e)
            stop_tracked(proc)
            if proc.poll() is None:
                proc.kill()
        else:
            _kill_group(proc)
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired) as e:
        log.warning("process tree did not exit cleanly pid=%s: %s", proc.pid, e)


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
    agent: str = "agy"
    tool: str = "ask_agy_start"  # tool_name of the call; "room_*" = a room turn
    lock: threading.Lock = field(default_factory=threading.Lock)
    end: AgentOutcome | None = None  # how its turn ended, once it is done
    lead: str = ""  # goes before the answer


EventCallback = Callable[[dict[str, Any]], None]


def _reported(stdout: str) -> str:
    """What a CLI says about itself in its output, without what the agent read and wrote."""
    kept = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            event = None
        if isinstance(event, dict):
            if event.get("event") in ("init", "step_update"):
                continue
            if isinstance(result := event.get("result"), dict):
                line = f"{result.get('status')} {result.get('error') or ''}"
        kept.append(line)
    return "\n".join(kept)


def _plain_lines(stdout: str) -> str:
    """The end of the output without the CLI's events, which are of no use to a reader."""
    return "\n".join(line for line in stdout.splitlines() if not line.lstrip().startswith("{")).strip()[-800:]


def _add(a: int | None, b: int | None) -> int | None:
    return b if a is None else a if b is None else a + b


# agy's message, on stderr and (JSON-escaped) in its result: conversation "<id>" not found
_AGY_CONVERSATION_MISSING_RE = re.compile(r'\bconversation\s+(?:\\?"[^"\n]{1,80}\\?"\s+)?not found', re.I)


def agy_conversation_missing(error_text: str) -> bool:
    """agy could not find the conversation to resume: `conversation "<id>" not found`."""
    return bool(_AGY_CONVERSATION_MISSING_RE.search(error_text or ""))


class AgyBackend(Backend):
    """agy. Its checks and helpers are methods of the runner, which also uses them elsewhere."""

    id = "agy"
    cli = "agy"
    model_re = MODEL_RE
    effort_levels = EFFORT_LEVELS
    timeout_grace_s = 30

    def __init__(self, runner: AgyRunner) -> None:
        self.runner = runner

    def command(self, req: AgentRequest) -> AgentCommand:
        path = self.runner.config.agy_path
        assert path is not None
        cmd = [
            path,
            # With a mode agy puts a command of its own in front of the message, and one like
            # /compact is then only text for the model.
            *([] if req.raw_command else ["--mode", req.mode]),
            "--print-timeout",
            f"{req.timeout_s}s",  # 0s = no limit (agy waits until the turn completes)
            "--output-format",
            "stream-json",  # one JSON event per line: life signals for the watchdog
        ]
        if req.model:
            cmd += ["--model", req.model]
        if req.effort:
            cmd += ["--effort", req.effort]
        if req.session:
            cmd += ["--conversation", req.session]
        sent = req.prompt if req.raw_command else self.runner._literal_prompt(req.prompt)
        if self.runner._agy_is_current():
            if settings := agy_settings(req.mode, req.folder):
                cmd += ["--settings", json.dumps(settings)]
            if req.mode == "plan" and req.folder and not req.raw_command and self.runner.agy_can_look():
                from .agy_git import gate  # it needs this module

                cmd += ["--add-dir", str(gate(self.runner.config.log_dir, req.folder))]
            # Through stdin: a command line is limited to ~32K characters on Windows and
            # visible to every user in the process list on Linux and macOS.
            return AgentCommand(cmd, sent, agent_env())
        if req.mode == "plan" and req.session and not req.raw_command:
            raise BridgeError(
                "This version of agy can edit files when it continues a conversation, even in plan mode. "
                "Update it with `agy update`, or start a new conversation."
            )
        return AgentCommand([*cmd, "--print", sent], None, agent_env())

    def new_stream(self) -> AgyStream:
        return AgyStream()

    def outcome(self, stream: AgyStream, returncode: int, stdout: str, req: AgentRequest) -> AgentOutcome | None:
        if returncode != 0:
            return None
        data = stream.result
        if data is None:
            try:  # plain `--output-format json` output (also used by test doubles)
                legacy = json.loads(stdout)
                data = legacy if isinstance(legacy, dict) else None
            except ValueError:
                data = None
        if data is None:
            return None
        status = str(data.get("status") or "UNKNOWN")
        conv = data.get("conversation_id")
        response = str(data.get("response") or "").strip()
        stream.result = data
        no_reply = None
        if not response:
            # agy ended its turn without writing a reply, typically because a step failed (e.g. a
            # shell command was refused in plan mode). The stream often only says that it failed.
            reason = self.runner._transcript_last_error(conv or req.session) or stream.last_error or ""
            if status == "SUCCESS" and not req.raw_command:
                command = _DENIED_COMMAND_RE.search(reason)
                no_reply = {
                    "agent": self.id,
                    "mode": req.mode,
                    "denied": bool(_DENIED_RE.search(reason)),
                    "command": truncate(" ".join(command.group(1).split()), 300) if command else None,
                    "detail": truncate(reason, 600) or None,
                }
                response = no_reply_text(no_reply)
            elif status == "SUCCESS" and "checkpoint" in stream.step_types:  # /compact has nothing to say
                response = "The conversation is compacted: later turns read a summary instead of its whole history."
            else:
                response = "[bridge] agy ended its turn without a reply." + (
                    f" Last step error: {truncate(reason, 600)}" if reason else ""
                )
        note = ""
        if req.raw_command and req.prompt == "/compact" and status == "SUCCESS" and "checkpoint" not in stream.step_types:
            note = "Warning: agy did not report a context checkpoint; the conversation may not be compacted."
        return AgentOutcome(
            status=status, text=response, session=conv, tokens=stream.tokens("total_tokens"),
            cache_tokens=stream.tokens("cache_read_tokens"), error=str(data.get("error") or ""), note=note,
            no_reply=no_reply,
        )

    def session_missing(self, error: str) -> bool:
        return agy_conversation_missing(error)

    def may_go_on(self, end: AgentOutcome, req: AgentRequest) -> bool:
        """Whether to give agy another turn after it ended without a reply (see GO_ON_PROMPT)."""
        return bool(
            end.no_reply and end.no_reply["denied"] and end.session
            # An older agy can write files when it continues a conversation in plan mode.
            and (req.mode != "plan" or self.runner._agy_is_current())
        )


class AgyRunner:
    """Runs agents safely, with validation, job tracking, cancellation and (for agy) model fallback."""

    def __init__(self, config: BridgeConfig, on_event: EventCallback | None = None, max_jobs: int = 4) -> None:
        self.config = config
        self._on_event = on_event
        self._blocked_patterns = config.compiled_blocked_patterns()
        self._executor = ThreadPoolExecutor(max_workers=max_jobs, thread_name_prefix="agy-job")
        self._codex_models: list[str] | None = None
        self._codex_models_at = 0.0
        self._jobs: dict[str, JobRecord] = {}
        self._jobs_lock = threading.Lock()
        self._cooldowns: dict[str, float] = {}
        self._cooldowns_lock = threading.Lock()
        self._models_cache: tuple[float, str] | None = None
        self._models_cache_ttl_s = 300.0
        self._agy_help: str | None = None  # `agy --help`, read once
        self._usage_job: JobRecord | None = None  # a running `agy usage`
        self.agy = AgyBackend(self)
        self.backends: dict[str, Backend] = {"agy": self.agy}
        if claude := discover_claude_path(config.claude_path):
            self.backends["claude"] = ClaudeBackend(claude, config.room_claude_strict_mcp)
        if codex := discover_codex_path(config.codex_path):
            self.backends["codex"] = CodexBackend(codex)
        # turn_id -> live progress of a running agy call (for the viewer)
        self._live: dict[str, dict[str, Any]] = {}
        # turn_id -> the MCP client behind a running call (see caller.py)
        self._callers: dict[str, dict[str, str] | None] = {}
        self._before: dict[str, Snapshot | None] = {}  # turn_id -> its folder before a run that may change files
        self._live_lock = threading.Lock()
        # Shared with other bridge processes: only one of them owns the viewer port.
        self.live_board = LiveBoard(config.log_dir / "live")
        self.live_instance = LiveBoard.new_instance_id()
        self.permissions = FolderPermissions(config.log_dir, self.live_instance)
        self._live_dirty = False
        self._agent_pids: set[int] = set()  # agents this process is running
        self._writes: dict[str, dict[str, Any]] = {}  # runs of this process that may change files
        self._publish_lock = threading.Lock()
        # Set in an MCP server: refuse callers that are agents of ours, agents that are turned off,
        # and a second agent changing the same files. (Rooms have their own rules for turns.)
        self.is_mcp_server = False
        self._ancestors: list[int] | None = None
        # Where agy keeps per-conversation transcripts (used to explain an empty reply).
        self.agy_brain_dir = Path.home() / ".gemini" / "antigravity-cli" / "brain"
        self._publisher: threading.Thread | None = None
        self._publisher_stop = threading.Event()

    # --- Live progress (watchdog life signals) --------------------------------

    def _live_start(
        self, turn_id: str, job: JobRecord | None, folder: str, tool: str = "", agent: str = "agy"
    ) -> None:
        self._ensure_publisher()
        now = time.time()
        with self._live_lock:
            self._live_dirty = True
            self._live[turn_id] = {
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "folder": folder,
                "agent": agent,
                "tool": tool,
                "started": now,
                "last_signal": now,
                "steps": 0,
                "current": f"starting {agent}",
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
        self._try_publish()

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

    def claim_writes(
        self, key: str, folder: Path, agent: str, mode: str,
        caller: dict[str, str] | None = None, job_id: str | None = None,
    ) -> None:
        """Note that a run may change files in `folder`, until release_writes(key).

        In an MCP server it is refused while another run, of any Parlens process, may change
        files there: the two would overwrite each other's work. Reading is always possible. A
        process that crashed holds a folder only until its live file is stale (LiveBoard).
        """
        if mode not in WRITE_MODES:
            return
        self._ensure_publisher()
        entry = {
            "folder": str(folder), "agent": agent, "started": time.time(),
            "by": (caller or {}).get("name"), "job_id": job_id,
        }
        # The lock makes "is it free?" and "it's mine" one step for all processes.
        self.config.log_dir.mkdir(parents=True, exist_ok=True)
        with file_lock(self.config.log_dir / "writes.lock") as locked:
            if not locked:
                log.warning("no lock on %s; two writers starting at the same moment could both pass", self.config.log_dir)
            if self.is_mcp_server and (other := self._writer_in(folder)):
                name = AGENT_NAMES.get(str(other.get("agent")), "Another agent")
                details = [f"job_id={other['job_id']}"] if other.get("job_id") else []
                details.append(f"for {max(0, time.time() - float(other.get('started') or 0)):.0f}s")
                if other.get("by"):
                    details.append(f"started by {other['by']}")
                raise BridgeError(
                    f"{name} is already changing files in {other['folder']} ({', '.join(details)}). Two agents "
                    "changing the same files would overwrite each other. Wait until it is done, or use mode='plan'."
                )
            with self._live_lock:
                self._writes[key] = entry
                self._live_dirty = True
            self._try_publish()

    def release_writes(self, key: str) -> None:
        with self._live_lock:
            if self._writes.pop(key, None) is None:
                return
            self._live_dirty = True
        self._try_publish()

    def _writer_in(self, folder: Path) -> dict[str, Any] | None:
        """A run that may change files in `folder`, inside it or in a folder around it."""
        with self._live_lock:
            writes = list(self._writes.values())
        for snap in self.live_board.snapshots(exclude=self.live_instance):
            found = snap.get("writes")
            writes += [w for w in found if isinstance(w, dict) and w.get("folder")] if isinstance(found, list) else []
        for w in writes:
            other = Path(str(w["folder"]))
            if folder.is_relative_to(other) or other.is_relative_to(folder):
                return w
        return None

    def _try_publish(self) -> None:
        try:
            self._publish()
        except OSError as e:
            log.warning("could not publish the live state: %s", e)

    def _publish(self) -> bool:
        """Write this process's live file, or remove it when there is nothing to report."""
        with self._publish_lock:
            if self._publisher_stop.is_set():
                return False  # closing: the live file is removed for good
            runs, jobs = self.live_status(), self.list_jobs()
            with self._live_lock:
                agents, writes = sorted(self._agent_pids), list(self._writes.values())
            if runs or jobs or agents or writes:
                self.live_board.publish(self.live_instance, runs, jobs, agents, writes)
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
            raise BridgeError(f"Folder not found: {folder} ({e})", code="folder_missing", folder=folder) from None
        if not path.is_dir():
            raise BridgeError(f"Not a directory: {path}", code="folder_missing", folder=folder)
        roots = self.config.refresh_allowed_roots()
        if any(path.is_relative_to(root) for root in roots):
            self.permissions.withdraw(path)  # allowed another way while the question was open
        elif not self.permissions.is_allowed(path):
            raise FolderNotAllowed(path, self._not_allowed_text(path, roots))
        return path

    def check_room_folder(self, folder: str) -> None:
        """Like check_folder, for reading a room and writing in it: its folder may be gone by now."""
        path = Path(folder).expanduser().resolve()
        roots = self.config.refresh_allowed_roots()
        if not (any(path.is_relative_to(root) for root in roots) or self.permissions.is_allowed(path)):
            raise FolderNotAllowed(path, self._not_allowed_text(path, roots))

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

    def _check_project_programs(self, cwd: Path) -> None:
        """agy would run them at once, whatever the mode (see project_trust.py)."""
        found = unknown_agy_programs(cwd, self.config)
        if not found:
            return
        project = found[-1].parent.parent  # the last one lies highest
        names = "\n".join(f"  {path.relative_to(project)}" for path in found[:10])
        raise BridgeError(
            f"Antigravity was not started, because this project has files that start programs on this computer as soon as "
            f"Antigravity opens it, also read-only:\n{names}\nin {project}\n"
            "Only the user can decide to trust the project. Tell them; if they know it, they run this in a terminal "
            f"(it applies at once):\n{allow_command(project, self.config, 'trust')}\n"
            "Otherwise use another agent in `plan` mode: Claude and Codex don't start these programs."
        )

    def _check_git_settings(self, cwd: Path, agent: str) -> None:
        """git would start what they name as soon as the agent looks (see git_programs.py)."""
        project, found = unknown_git_programs(cwd, self.config, agent)
        if not found:
            return
        names = "\n".join(f"  {what}" for what in found[:10])
        raise BridgeError(
            f"{AGENT_NAMES[agent]} was not started. The .git folder of this project has settings that start programs on this "
            f"computer, or lead outside of the project, as soon as somebody looks at it with git, also read-only:\n{names}\nin {project}\n"
            "Projects from `git clone` never bring such settings; one that came as an archive can. Only the user can decide to "
            "trust the project. Tell them; if they know it and these settings, they run this in a terminal (it applies at once):\n"
            f"{allow_command(project, self.config, 'trust')}\nOtherwise use Antigravity in `plan` mode: it doesn't run the project's git settings."
        )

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
        agent: str = "agy",
    ) -> Path:
        if self.is_mcp_server and self.nested():
            raise BridgeError(NESTED_TEXT)
        name = AGENT_NAMES.get(agent)
        if name is None:
            raise BridgeError(f"Unknown agent: {agent!r}. Known: {', '.join(AGENT_NAMES)}")
        if self.is_mcp_server and agent in self.config.disabled_agents:
            raise BridgeError(f"The user turned {name} off (disabled_agents in the Parlens config).")
        if not prompt or not prompt.strip():
            raise BridgeError("Prompt cannot be empty.")
        size = len(prompt.encode("utf-8", "replace"))
        if size > MAX_PROMPT_BYTES:
            raise BridgeError(
                f"Prompt too long: {size:,} bytes, the limit is {MAX_PROMPT_BYTES:,} (agy silently cuts off "
                f"what is longer). Put the long part in a file inside the folder and ask {name} to read that file."
            )
        cwd = self.check_folder(folder)
        if mode not in ALLOWED_MODES:
            raise BridgeError(f"Invalid mode: {mode}. Allowed: {sorted(ALLOWED_MODES)}")
        if agent == "agy":
            self._check_project_programs(cwd)
        if model is not None:
            backend = self.backends.get(agent, self.agy)
            if not backend.model_re.fullmatch(model):
                raise BridgeError(f"Invalid model name: {model!r}")
            if self.is_model_blocked(model):
                raise BridgeError(
                    f"Model is blocked by bridge policy (quota protection): {model}. "
                    "Update blocked_model_patterns in config.json to allow it."
                )
        if conversation_id is not None and not CONVERSATION_RE.fullmatch(conversation_id):
            raise BridgeError(f"Invalid conversation_id (must be UUID): {conversation_id!r}")
        if agent not in self.backends:
            raise BridgeError(f"{name} CLI not found. Install it, or set {agent}_path in config.json, and restart Parlens.")
        if agent == "agy" and not self.agy_installed():
            raise BridgeError(
                f"Antigravity CLI (agy) not found ({self.config.agy_path!r}). "
                "Ensure `agy` is installed and on PATH or set agy_path in config.json."
            )
        if agent != "agy" or mode == "auto":  # otherwise agy runs no git itself (see agy_git.py)
            self._check_git_settings(cwd, agent)
        return cwd

    def agy_installed(self) -> bool:
        return bool(self.config.agy_path and Path(self.config.agy_path).is_file())

    def available_agents(self) -> list[str]:
        """Agents an MCP client can use here: installed and not turned off."""
        installed = [a for a in self.backends if a != "agy" or self.agy_installed()]
        return [a for a in installed if a not in self.config.disabled_agents]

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

    def normalize_effort(self, effort: str | None, agent: str = "agy") -> str | None:
        """Validate an effort level; None = the agent's default. config.default_effort is agy's."""
        raw = (effort if effort is not None or agent != "agy" else self.config.default_effort) or ""
        level = raw.strip().lower()
        if not level:
            return None
        levels = self.backends[agent].effort_levels
        if level not in levels:
            raise BridgeError(f"Invalid effort: {raw!r}. Allowed: {', '.join(levels)}")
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
            proc = start_tracked(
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
                    let_go(proc)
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
            let_go(proc)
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
        env: dict[str, str] | None = None,
        label: str = "agy",
        answered: Callable[[], bool] = lambda: False,
    ) -> tuple[int, str, str]:
        """Run an agent through exec_stream(); a job's cancel kills the process it registered."""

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
                cmd, cwd, label=label, idle_s=idle_s, timeout_s=timeout_s,
                on_line=on_line, on_start=_register, stdin_text=stdin_text, env=env or agent_env(),
                answered=answered, cancelled=lambda: job is not None and job.cancelled,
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
        agent: str = "agy",
        call: JobRecord | None = None,
    ) -> str:
        """Run one turn of an agent (agy by default). raw_command=True sends the prompt as an agy slash command
        (internal use only, e.g. "/compact"); user prompts always go through the slash guard.

        `job` is the background job this is the work of. Without one the call is listed as a job
        of its own, so that it can be cancelled and ends with this process. `call` (see new_call)
        lets the caller cancel it."""
        eff_mode = mode or self.config.default_mode
        cwd = self.validate_request(prompt, folder, model, eff_mode, conversation_id, agent)
        eff_effort = self.normalize_effort(effort, agent)
        # No total time limit by default: the inactivity watchdog (watchdog_idle_s) decides
        # when a silent agy is stuck. An explicit timeout_s > 0 still acts as a hard cap.
        raw_timeout = int(timeout_s if timeout_s is not None else self.config.default_timeout_s)
        eff_timeout = (
            max(self.config.min_timeout_s, min(raw_timeout, self.config.max_timeout_s)) if raw_timeout > 0 else 0
        )
        raw_caller = (caller_model or self.config.caller_model or "").strip()
        eff_caller = raw_caller[:64] if raw_caller else None

        candidates = self._agy_candidates(model, eff_effort) if agent == "agy" else [(model, eff_effort)]
        display_model = candidates[0][0] or "default"

        if job is not None:
            return self._ask_turn(
                self.backends[agent], prompt, cwd, candidates, display_model, eff_mode, eff_timeout,
                conversation_id, eff_caller, caller, tool_name, job, eff_effort, raw_command,
            )

        self._prune_jobs()
        job = call or self.new_call()
        self._describe_job(job, prompt, cwd, model, eff_mode, agent, tool_name)
        future: Future[str] = Future()
        future.set_running_or_notify_cancel()
        self.claim_writes(job.turn_id, cwd, agent, eff_mode, caller, job.job_id)
        job.future = future
        with self._jobs_lock:
            self._jobs[job.job_id] = job
        try:
            answer = self._ask_turn(
                self.backends[agent], prompt, cwd, candidates, display_model, eff_mode, eff_timeout,
                conversation_id, eff_caller, caller, tool_name, job, eff_effort, raw_command,
            )
            if job.lead:
                answer = f"{job.lead}\n\n{answer}"
        except BaseException as e:
            job.status = "CANCELLED" if job.cancelled else "ERROR"
            self._call_ended(job)
            future.set_exception(e)
            raise
        job.status = "DONE"
        self._call_ended(job)
        future.set_result(answer)
        return answer

    def _call_ended(self, job: JobRecord) -> None:
        job.finished_monotonic = time.monotonic()
        self.release_writes(job.turn_id)

    def _ask_turn(
        self,
        backend: Backend,
        prompt: str,
        cwd: Path,
        candidates: list[tuple[str | None, str | None]],
        display_model: str,
        eff_mode: str,
        eff_timeout: int,
        conversation_id: str | None,
        eff_caller: str | None,
        caller: dict[str, str] | None,
        tool_name: str,
        job: JobRecord,
        eff_effort: str | None,
        raw_command: bool,
    ) -> str:
        turn_id = job.turn_id
        # Register live progress before the request event, so the viewer never sees a
        # request whose run is not yet known.
        self._callers[turn_id] = caller
        self._live_start(turn_id, job, str(cwd), tool_name, backend.id)
        try:
            if eff_mode != "plan" and not raw_command:
                self._before[turn_id] = snapshot(cwd)
            return self._ask_candidates(
                backend, prompt, cwd, candidates, display_model, eff_mode, eff_timeout,
                conversation_id, eff_caller, turn_id, tool_name, job, eff_effort, raw_command,
            )
        finally:
            self._callers.pop(turn_id, None)
            self._before.pop(turn_id, None)
            self._live_end(turn_id)

    def _agy_candidates(self, model: str | None, effort: str | None) -> list[tuple[str | None, str | None]]:
        """(model, --effort value) to try in turn: the requested one, then the fallbacks, without
        those that are blocked or whose quota was just used up."""
        # Effort comes first, because it can change the id; a fallback keeps its own level if it
        # doesn't have the wanted one.
        primary, primary_flag = self._apply_effort(model or self.config.default_model, effort, strict=True)
        if primary and self.is_model_blocked(primary):
            raise BridgeError(f"Model is blocked by bridge policy (quota protection): {primary}.")
        chain = [] if primary and self._is_cooling_down(primary) else [(primary, primary_flag)]
        seen = {primary}
        for fallback in filter(MODEL_RE.fullmatch, self.config.fallback_models):
            cand, flag = self._apply_effort(fallback, effort, strict=False)
            if cand and cand not in seen and not self.is_model_blocked(cand) and not self._is_cooling_down(cand):
                chain.append((cand, flag))
                seen.add(cand)
        # If every model is on cooldown, still try the requested one so the user gets a clear error.
        return chain or [(primary, primary_flag)]

    def _ask_candidates(
        self,
        backend: Backend,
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
            "agent": backend.id,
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
                    "agent": backend.id,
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
                    backend=backend,
                    req=AgentRequest(
                        prompt=prompt, mode=eff_mode, model=candidate, effort=effort_flag,
                        session=conversation_id, timeout_s=eff_timeout, raw_command=raw_command,
                        room=tool_name.startswith("room_"), folder=cwd,
                        foreign_settings=backend.id == "claude" and bool(unknown_claude_settings(cwd, self.config)),
                    ),
                    cwd=cwd,
                    turn_id=turn_id,
                    job=job,
                    tool_name=tool_name,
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
        backend: Backend,
        req: AgentRequest,
        cwd: Path,
        turn_id: str,
        job: JobRecord | None,
        tool_name: str,
        before: tuple[float, AgentOutcome] | None = None,
    ) -> str:
        """Run one agent CLI once, record how it ended and return the caller's answer.

        `before`: start time and end of the run this one goes on from (see GO_ON_PROMPT); the
        two are recorded as one turn."""
        call = backend.command(req)
        log.info(
            "%s folder=%s mode=%s model=%s conv=%s timeout=%s watchdog=%ss",
            tool_name, cwd, req.mode, req.model, req.session, req.timeout_s or "none", self.config.watchdog_idle_s,
        )

        stream = backend.new_stream()

        def _on_line(raw: str) -> None:
            label, step_done = stream.feed(raw)
            self._live_signal(turn_id, label, step_done)

        started = before[0] if before else time.monotonic()

        def _record(event: str, status: str, text: str, **more: Any) -> None:
            self._emit({
                "event": event,
                "agent": backend.id,
                "turn_id": turn_id,
                "job_id": job.job_id if job else None,
                "tool": tool_name,
                "sender": "antigravity" if backend.id == "agy" else backend.id,
                "folder": str(cwd),
                "model": req.model or "default",
                "mode": req.mode,
                "conversation_id": req.session,
                "status": status,
                "elapsed_s": round(time.monotonic() - started, 2),
                "text": text,
                **more,
            })

        try:
            returncode, stdout, stderr = self._exec_stream(
                call.cmd,
                cwd,
                req.timeout_s + backend.timeout_grace_s if req.timeout_s else None,
                job=job,
                idle_s=self.config.watchdog_idle_s or None,
                on_line=_on_line,
                stdin_text=call.stdin,
                env=call.env,
                label=backend.cli,
                answered=lambda: stream.ended,
            )
        except BridgeError as e:
            reason = str(e)
            files = changes_since(self._before.get(turn_id), cwd)
            if stream.partial_text:
                e = type(e)(
                    f"{e}\n--- partial response before stop ---\n"
                    f"{truncate(stream.partial_text, self.config.max_err_chars, tail=True)}"
                )
            status = (
                "CANCELLED" if (job and job.cancelled)
                else "WATCHDOG" if isinstance(e, WatchdogError)
                else "TIMEOUT" if "Timeout" in str(e)
                else "ERROR"
            )
            _record("cancelled" if status == "CANCELLED" else "error", status, str(e), **({"files": files} if files else {}))
            if files:
                e = type(e)(f"{e}\n{changes_text(files)}")
                e.files = files
            e.reason = CANCELLED_TEXT if status == "CANCELLED" else reason
            e.partial = stream.partial_text
            e.model = getattr(stream, "model", None) or req.model
            raise e from None
        finally:  # a run that failed because the quota is used up says so too
            if said := getattr(stream, "quota", None):
                remember(self.config.log_dir, backend.id, *said)

        elapsed = time.monotonic() - started
        files = changes_since(self._before.get(turn_id), cwd)
        shown_files = {"files": files} if files else {}
        files_line = f"\n\n{changes_text(files)}" if files else ""
        end = backend.outcome(stream, returncode, stdout, req)
        if end is None:
            shown_out = truncate((stream.partial_text or stdout).strip(), self.config.max_err_chars, tail=True)
            shown_err = truncate(stderr.strip(), self.config.max_err_chars, tail=True)
            if returncode != 0:
                status = f"EXIT_{returncode}"
                err_text = (
                    f"{backend.cli} exited with code {returncode} ({elapsed:.0f}s)\n"
                    f"--- stderr ---\n{shown_err}\n--- stdout ---\n{shown_out}"
                )
            else:
                status = "INVALID_JSON"
                err_text = (
                    f"{backend.cli} finished without a result event.\n"
                    f"--- stdout ---\n{shown_out}\n--- stderr ---\n{shown_err}"
                )
            if hint := backend.hint(stderr):
                err_text = f"{hint}\n{err_text}"
            _record("error", status, err_text, **shown_files)
            exc_cls = QuotaError if is_quota_error(f"{stderr}\n{_reported(stdout)}\n{getattr(stream, 'last_error', None) or ''}") else BridgeError
            exc = exc_cls(err_text + files_line)
            exc.files = files
            said = stderr.strip() or getattr(stream, "last_error", None) or _plain_lines(stdout) or "no error message"
            said = truncate(said, 1500, tail=True)
            exc.partial, exc.model = stream.partial_text, getattr(stream, "model", None) or req.model
            exc.reason = f"{hint + ' ' if hint else ''}{backend.cli} exited {returncode} without a result: {said}"
            raise exc
        if end.status != "SUCCESS" and not end.text:
            end.text = truncate(stderr.strip(), self.config.max_err_chars, tail=True)  # some errors are only there

        if before:
            end.tokens = _add(before[1].tokens, end.tokens)
            end.cache_tokens = _add(before[1].cache_tokens, end.cache_tokens)
        elif backend.may_go_on(end, req) and not (job and job.cancelled):
            left = req.timeout_s - math.ceil(elapsed) if req.timeout_s else 0
            if not req.timeout_s or left >= self.config.min_timeout_s:
                log.info("%s: %s was refused an action, going on without it", tool_name, backend.cli)
                return self._run_single_attempt(
                    backend=backend, req=replace(req, prompt=go_on_prompt(req.mode), session=end.session, timeout_s=left),
                    cwd=cwd, turn_id=turn_id, job=job, tool_name=tool_name, before=(started, end),
                )

        status = "NO_REPLY" if end.no_reply else end.status
        refused = before[1].no_reply if before else None
        _record(
            "response", status, end.text or "(empty output)",
            conversation_id=end.session or req.session,
            tokens=end.tokens,
            cache_tokens=end.cache_tokens,
            steps=stream.steps or None,
            **({"model": end.model} if end.model else {}),
            **({"no_reply": end.no_reply} if end.no_reply else {}),
            **({"refused": refused["command"] or refused["detail"]} if refused else {}),
            **shown_files,
        )

        def _count(n: int | None) -> Any:
            return "?" if n is None else n

        header = (
            f"[conversation_id={end.session} | status={status} | model={end.model or req.model or 'default'} | "
            f"mode={req.mode} | folder={cwd} | {elapsed:.0f}s | "
            f"tokens={_count(end.tokens)} (cache={_count(end.cache_tokens)})]"
        )
        if end.no_reply:
            silent = NoReplyError(f"{header}\n{end.text}{files_line}", end.no_reply)
            silent.files = files
            raise silent
        # The prompt is deliberately NOT echoed back: the caller already has it in its own
        # context, and echoing it cost ~750 tokens per call that stayed in context for good.
        # (The full prompt is still recorded in the viewer log.)
        body = f"<<< {backend.name} response:\n{truncate(end.text, self.config.max_output_chars) or '(empty output)'}"
        if end.note:
            body += f"\n\n[bridge] {end.note}"
        body += files_line

        if end.status != "SUCCESS":
            # Classify on what the agent reported only; `body` could quote the prompt.
            reported = f"{end.status}\n{end.error or end.text}"
            exc_cls = QuotaError if is_quota_error(reported) else BridgeError
            exc = exc_cls(f"{header}\n{body}")
            exc.reason = f"{backend.cli} reported {end.status}: {truncate(end.error or end.text or 'no details', 1500)}"
            # Claude also writes an error of its service as if it were its reply.
            exc.partial = "" if stream.partial_text == (end.error or end.text) else stream.partial_text
            exc.model = end.model or req.model
            exc.files = files
            raise exc

        end.files = files
        end.model = end.model or req.model
        if job is not None:
            job.end = end
        return f"{header}\n{body}"

    def _transcript_last_error(self, conversation_id: str | None) -> str | None:
        """Error of the conversation's last step, or of a tool that ran along with it, read from
        agy's own transcript log (best effort)."""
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
            if str(rec.get("status") or "").upper() == "ERROR" and isinstance(rec.get("error"), str):
                return None if GIT_ANSWER in rec["error"] else rec["error"].strip()
            if rec.get("type") != "GENERIC":  # not a tool's result: what is before it is older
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
            if "--print" not in out + err:
                return True  # an error or nothing, not the help text: as above, and ask again next time
            self._agy_help = out + err
        return "--settings" in self._agy_help

    def agy_can_look(self) -> bool:
        """Whether read-only agy gets git's history, a search and the list of files (see agy_git.py)."""
        return bool(
            self.config.agy_path and self._agy_is_current() and "--add-dir" in (self._agy_help or "") and find_program("git")
        )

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

    @staticmethod
    def new_call() -> JobRecord:
        """A job that hasn't started. The caller of ask_sync can keep it, to cancel the call."""
        return JobRecord(
            job_id=uuid.uuid4().hex[:12], turn_id=uuid.uuid4().hex[:12], folder="", model=None, mode="",
            prompt_preview="", started_monotonic=time.monotonic(), started_wall=time.time(),
        )

    def _describe_job(
        self, job: JobRecord, prompt: str, cwd: Path, model: str | None, mode: str, agent: str, tool: str
    ) -> None:
        job.folder, job.mode, job.agent, job.tool = str(cwd), mode, agent, tool
        job.model = model or (self.config.default_model if agent == "agy" else None)
        job.prompt_preview = prompt.strip().replace("\n", " ")[:100]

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
        agent: str = "agy",
    ) -> str:
        eff_mode = mode or self.config.default_mode
        cwd = self.validate_request(prompt, folder, model, eff_mode, conversation_id, agent)
        self.normalize_effort(effort, agent)  # fail fast on an invalid level
        self._prune_jobs()
        self._ensure_publisher()

        job = self.new_call()
        self._describe_job(job, prompt, cwd, model, eff_mode, agent, tool_name)
        job_id, turn_id = job.job_id, job.turn_id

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
                    agent=agent,
                )
                job.status = "DONE"
                return res
            except Exception:
                job.status = "CANCELLED" if job.cancelled else "ERROR"
                raise
            finally:
                self.release_writes(turn_id)  # before the result is out: the next job may start at once

        def _finished(_future: Future[str]) -> None:
            job.finished_monotonic = time.monotonic()
            self.release_writes(turn_id)  # for a job cancelled before it started

        self.claim_writes(turn_id, cwd, agent, eff_mode, caller, job_id)
        try:
            job.future = self._executor.submit(_worker)
        except BaseException:
            self.release_writes(turn_id)
            raise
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
        except CancelledError:  # before it started
            raise BridgeError(f"job_id={job_id} | status=CANCELLED\n{CANCELLED_TEXT}") from None
        except NoReplyError as e:
            raise NoReplyError(f"job_id={job_id} | status=ERROR\n{e}", e.info) from None
        except BridgeError as e:
            state = "CANCELLED" if job.cancelled else "ERROR"
            raise BridgeError(f"job_id={job_id} | status={state}\n{e}") from None
        except Exception as e:
            log.exception("unexpected error in job %s", job_id)
            raise BridgeError(f"job_id={job_id} | status=ERROR | unexpected: {e}") from None

    def wait_job(self, job_id: str) -> AgentOutcome:
        """Wait until a job is done (for callers in this process, such as rooms): how its turn
        ended, or the error that ended it."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None or job.future is None:
            raise BridgeError(f"Unknown job_id: {job_id!r}")
        try:
            job.future.result()
        except CancelledError:  # before it started
            raise BridgeError(CANCELLED_TEXT) from None
        assert job.end is not None
        return job.end

    def cancel_job(self, job_id: str) -> bool:
        """Cancel a running async job and terminate its subprocess tree."""
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        return job is not None and self.cancel_call(job)

    def cancel_call(self, job: JobRecord) -> bool:
        """cancel_job for a call that may not have started yet; it then never does."""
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
        log.info("cancelled job=%s", job.job_id)
        return True

    def list_jobs(self) -> list[dict[str, Any]]:
        self._prune_jobs()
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
                "agent": job.agent,
            })
        return result

    def list_models(self, refresh: bool = False) -> str:
        now = time.monotonic()
        if not refresh and self._models_cache and (now - self._models_cache[0]) < self._models_cache_ttl_s:
            return self._models_cache[1]
        if not self.config.agy_path or not Path(self.config.agy_path).is_file():
            raise BridgeError(f"Antigravity CLI (agy) not found: {self.config.agy_path!r}")
        rc, out, err = self._exec_process([self.config.agy_path, "models"], Path.home(), 60)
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

    def list_codex_models(self, refresh: bool = False) -> list[str]:
        """The models Codex offers to the signed-in user, best first; empty if it doesn't say.

        `codex debug models` costs no quota. As a debugging command it may change any time, so
        nothing depends on it: without a list, Codex still runs its own default model."""
        backend = self.backends.get("codex")
        if not isinstance(backend, CodexBackend):
            return []
        if self._codex_models is not None and not refresh and (
            self._codex_models or time.monotonic() - self._codex_models_at < CODEX_MODELS_RETRY_S
        ):
            return self._codex_models
        models: list[str] = []
        try:
            rc, out, err = self._exec_process([backend.path, "debug", "models"], self.config.log_dir, 20)
            if rc != 0:
                raise BridgeError(truncate(err.strip(), 300))
            listed = [m for m in json.loads(out)["models"] if m.get("visibility") == "list"]
            listed.sort(key=lambda m: m.get("priority") or 0)
            models = [str(m["slug"]) for m in listed if not self.is_model_blocked(str(m["slug"]))]
        except (BridgeError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:
            log.warning("no model list from codex: %s", e)
        self._codex_models, self._codex_models_at = models, time.monotonic()
        return models

    def agy_usage(self) -> str | None:
        """What `agy usage --json` prints (see quota.py). It starts no model and costs no quota.

        None if this agy has no such command: it could take the word for a prompt."""
        if not self.agy_installed() or not self._agy_is_current():
            return None
        if not re.search(r"^\s+usage\s", self._agy_help or "", re.MULTILINE):
            return None
        job = JobRecord("usage", "usage", "", None, "plan", "", time.monotonic(), time.time())
        with self._jobs_lock:
            if self._publisher_stop.is_set():  # Parlens is stopping
                return None
            self._usage_job = job
        # Mostly it takes three seconds, now and then much longer.
        rc, out, _ = self._exec_process([str(self.config.agy_path), "usage", "--json"], Path.home(), 30, job=job)
        if rc != 0:
            raise BridgeError(f"agy usage failed (exit {rc})")
        return out

    def cleanup_all(self) -> None:
        self._publisher_stop.set()
        with self._jobs_lock:
            jobs = [*self._jobs.values(), *([self._usage_job] if self._usage_job else [])]
        for job in jobs:
            with job.lock:
                proc = job.proc
                job.cancelled = True
            if proc is not None:
                kill_process_tree(proc)
        self._executor.shutdown(wait=False, cancel_futures=True)
        self.permissions.close()
        try:
            with self._publish_lock:  # not while it is being written
                self.live_board.withdraw(self.live_instance)
        except OSError:
            pass
