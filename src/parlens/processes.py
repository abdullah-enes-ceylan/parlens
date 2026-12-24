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
from pathlib import Path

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
    current = parents.get(pid or os.getpid(), 0)
    while current > 0 and current not in chain:  # Windows reuses pids, so a loop is possible
        chain.append(current)
        current = parents.get(current, 0)
    return chain
