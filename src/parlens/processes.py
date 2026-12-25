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


# --- Everything a process started (Windows) -------------------------------------------------
# A POSIX process group reaches the children of a process that has already ended. Windows has job
# objects for that: what a process in one starts is in it too.

_windows_jobs: weakref.WeakKeyDictionary[subprocess.Popen[Any], int] = weakref.WeakKeyDictionary()


def _job_functions() -> Any:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    return kernel


def start_tracked(cmd: list[str], **options: Any) -> subprocess.Popen[Any]:
    """Popen; on Windows it also remembers what the process starts, for stop_tracked(). Nothing
    is stopped when Parlens itself ends."""
    if sys.platform != "win32":
        return subprocess.Popen(cmd, **options)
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
        except OSError as e:
            log.warning("process %s is not tracked; Stop may miss programs it leaves open: %s", proc.pid, e)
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
