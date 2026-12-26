"""Agents must not start agents through Parlens without end (Claude -> Codex -> Claude ...).

An agent that Parlens runs gets a mark in its environment, and its process id is published on
the live board. A Parlens MCP server that finds the mark, or finds such an agent among the
processes that started it, refuses to delegate. The second check is needed because Codex
passes almost no environment variables on to its MCP servers.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
import weakref
from pathlib import Path
from typing import Any

log = logging.getLogger("parlens.processes")

NESTED_ENV = "PARLENS_NESTED"
NESTED_TEXT = (
    "This Parlens runs inside an agent that Parlens itself started, and such an agent can't start "
    "others. Do the task yourself, or say in your reply what should be handed to another agent."
)


def agent_env() -> dict[str, str]:
    """The environment for an agent that Parlens runs."""
    return {**os.environ, NESTED_ENV: "1"}


def marked_nested() -> bool:
    return os.environ.get(NESTED_ENV) == "1"


def _parents_windows() -> dict[int, int]:
    import ctypes
    from ctypes import wintypes

    class Entry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD), ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG), ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    for fn in (kernel.Process32FirstW, kernel.Process32NextW):
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(Entry)]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    snap = kernel.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snap == wintypes.HANDLE(-1).value:
        raise OSError("CreateToolhelp32Snapshot failed")
    parents: dict[int, int] = {}
    try:
        entry = Entry(dwSize=ctypes.sizeof(Entry))
        more = kernel.Process32FirstW(snap, ctypes.byref(entry))
        while more:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            more = kernel.Process32NextW(snap, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snap)
    return parents


def _started_windows(pid: int) -> int | None:
    """When a process started, in Windows' own count; None if that can't be found out."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.GetProcessTimes.argtypes = [wintypes.HANDLE, *[ctypes.POINTER(wintypes.FILETIME)] * 4]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        created, *others = (wintypes.FILETIME() for _ in range(4))
        if not kernel.GetProcessTimes(handle, ctypes.byref(created), *map(ctypes.byref, others)):
            return None
        return (created.dwHighDateTime << 32) | created.dwLowDateTime
    finally:
        kernel.CloseHandle(handle)


# --- Everything a process started ------------------------------------------------------------
# A POSIX process group reaches the children of a process that has already ended. Windows has job
# objects for that: what a process in one starts is in it too.
#
# An agent must not go on when Parlens is killed: nobody sees what it does, and its folder counts
# as free. Windows ends the job when the last handle to it is closed, so also when Parlens is gone.
# Elsewhere a small shell waits for a line from Parlens and stops the group if the pipe closes
# without one.

_windows_jobs: weakref.WeakKeyDictionary[subprocess.Popen[Any], int] = weakref.WeakKeyDictionary()
_guards: weakref.WeakKeyDictionary[subprocess.Popen[Any], subprocess.Popen[Any]] = weakref.WeakKeyDictionary()
GUARD = 'read -r line && exit; kill -s TERM -- "-$1"; sleep 5; kill -s KILL -- "-$1"'


def _job_functions() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def _end_with_parlens(job: int, on: bool) -> None:
    """Whether Windows stops what is in the job once Parlens is gone."""
    import ctypes
    from ctypes import wintypes

    class Limits(ctypes.Structure):  # JOBOBJECT_EXTENDED_LIMIT_INFORMATION
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
            ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD), ("SchedulingClass", wintypes.DWORD),
            ("IoInfo", ctypes.c_uint64 * 6), ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    limits = Limits(LimitFlags=0x2000 if on else 0)  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not _job_functions().SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
        raise ctypes.WinError(ctypes.get_last_error())


def _start_guard(proc: subprocess.Popen[Any]) -> None:
    try:
        _guards[proc] = subprocess.Popen(
            ["/bin/sh", "-c", GUARD, "parlens-guard", str(proc.pid)], stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True, cwd="/",
        )
    except OSError as e:
        log.warning("process %s would go on if Parlens were killed: %s", proc.pid, e)


def start_tracked(cmd: list[str], **options: Any) -> subprocess.Popen[Any]:
    """Popen for an agent: it ends with Parlens, however that ends, until let_go(). On Windows
    it also remembers what the process starts, for stop_tracked(). Elsewhere the process needs a
    group of its own (start_new_session)."""
    if sys.platform != "win32":
        proc = subprocess.Popen(cmd, **options)
        _start_guard(proc)
        return proc
    import ctypes

    # It waits until it is in the job (CREATE_SUSPENDED): what it starts before that isn't in it.
    options["creationflags"] = options.get("creationflags", 0) | 0x4
    proc = subprocess.Popen(cmd, **options)
    try:
        handle = int(proc._handle)
        try:
            kernel = _job_functions()
            job = kernel.CreateJobObjectW(None, None)
            if not job:
                raise ctypes.WinError(ctypes.get_last_error())
            weakref.finalize(proc, kernel.CloseHandle, job)
            if not kernel.AssignProcessToJobObject(job, handle):
                raise ctypes.WinError(ctypes.get_last_error())
            _windows_jobs[proc] = job
            _end_with_parlens(job, True)
        except OSError as e:
            log.warning("process %s is not fully tracked; it or programs it leaves open may go on: %s", proc.pid, e)
        if status := ctypes.WinDLL("ntdll").NtResumeProcess(ctypes.c_void_p(handle)):
            raise OSError(f"the process could not be continued (0x{status & 0xFFFFFFFF:08x})")
    except BaseException:
        proc.kill()
        raise
    return proc


def stop_tracked(proc: subprocess.Popen[Any]) -> None:
    """Stop a tracked process and all it started, also if it has ended itself."""
    if (job := _windows_jobs.get(proc)) is not None:
        _job_functions().TerminateJobObject(job, 1)


def let_go(proc: subprocess.Popen[Any]) -> None:
    """The agent has ended. What it left running on purpose, like a dev server, may outlive Parlens."""
    if (job := _windows_jobs.get(proc)) is not None:
        try:
            _end_with_parlens(job, False)
        except OSError as e:
            log.warning("programs that process %s left open end with Parlens: %s", proc.pid, e)
    if (guard := _guards.pop(proc, None)) is not None:
        try:
            guard.communicate(b"\n", timeout=5)
        except (OSError, subprocess.TimeoutExpired) as e:
            log.warning("the guard of process %s did not end: %s", proc.pid, e)
            guard.kill()


def _parents_linux() -> dict[int, int]:
    parents: dict[int, int] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        try:
            # "pid (name) state ppid ...": the name may contain spaces and parentheses.
            parents[int(stat.parent.name)] = int(stat.read_text(errors="replace").rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue  # it ended meanwhile
    return parents


def _parents_ps() -> dict[int, int]:
    out = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=True).stdout
    return {int(pid): int(ppid) for pid, ppid in (line.split() for line in out.splitlines() if line.strip())}


def ancestors(pid: int | None = None) -> list[int]:
    """Parent, grandparent, ... of a process (default: this one); empty if it can't be found out."""
    try:
        if sys.platform == "win32":
            parents = _parents_windows()
        elif sys.platform.startswith("linux"):
            parents = _parents_linux()
        else:
            parents = _parents_ps()
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        log.warning("could not read the process list: %s", e)
        return []
    chain: list[int] = []
    child = pid or os.getpid()
    current = parents.get(child, 0)
    # Windows keeps naming a parent that has ended, and gives its id to other processes later.
    while current > 0 and current in parents and current not in chain:
        if sys.platform == "win32":
            parent_started, child_started = _started_windows(current), _started_windows(child)
            if parent_started is not None and child_started is not None and parent_started > child_started:
                break
        chain.append(current)
        child, current = current, parents.get(current, 0)
    return chain
