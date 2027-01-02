"""Runs a program, reads what it writes, and stops it together with everything it started.

For the agents and for npm; knows nothing of either. How the programs of a crashed Parlens end is
in processes.py.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .backends import BridgeError, WatchdogError
from .config import IS_WINDOWS
from .processes import let_go, start_tracked, stop_tracked

log = logging.getLogger("parlens.runner")

# How long to wait for the rest of the output once an agent has ended. A program it left running
# (a dev server) keeps the output open for as long as it runs.
OUTPUT_GRACE_S = 2.0
# How long an agent that has closed its output may take to end.
EXIT_GRACE_S = 30.0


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
    on_silence: Callable[[], None] | None = None,
) -> tuple[int, str, str]:
    """Run a subprocess, reading stdout/stderr line by line, guarded by an inactivity watchdog.

    Every output line is a life signal. The process is stopped only when it stays silent for
    `idle_s` seconds (WatchdogError) or when an explicit hard `timeout_s` is exceeded.
    `stdin_text` is written unchanged (UTF-8) while the output is read, then stdin is closed.
    `answered`: whether the output already has the final answer. It is never thrown away because
    something doesn't end. `cancelled`: whether the user stopped the run (and its process).
    `on_silence` is called about every second without output. It is no life signal.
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
                if on_silence is not None:
                    try:
                        on_silence()
                    except Exception as e:  # as below
                        log.debug("on_silence callback failed: %s", e)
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
