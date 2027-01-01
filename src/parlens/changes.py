"""Which files of a folder changed while an agent worked in it.

The folder is looked at before and after, by time and size. What the agent itself reports is not
enough: a shell command changes files too, and without git there is nothing else to ask.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

from .config import find_program

MAX_FILES = 20_000  # in larger folders nothing is listed, rather than making every task wait
MAX_S = 2.0
MAX_LISTED = 50
# Without git's ignore rules: folders that programs fill.
SKIPPED = {".git", ".hg", ".svn", "node_modules", "__pycache__", ".venv", "venv", ".mypy_cache", ".pytest_cache", ".ruff_cache"}


class Snapshot(dict[str, tuple[int, int]]):
    """File -> its time and size."""

    from_git = False  # git said which files there are, so the ignored ones are missing


SIGNS = (("added", "+"), ("changed", "~"), ("deleted", "-"))


class _TooMuch(Exception):
    pass


def _git_files(folder: Path) -> list[str] | None:
    """The files git knows or would add; None if git can't say."""  # none at all is an answer too
    git = find_program("git")
    if not git:
        return None
    try:
        done = subprocess.run(
            # fsmonitor: a program that the project's own git settings could name
            [git, "-c", "core.fsmonitor=false", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
            cwd=folder, capture_output=True, stdin=subprocess.DEVNULL, timeout=MAX_S,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return [os.fsdecode(n) for n in done.stdout.split(b"\0") if n] if done.returncode == 0 else None


def _all_files(folder: Path) -> Iterator[str]:
    for base, folders, names in os.walk(folder):
        folders[:] = [f for f in folders if f not in SKIPPED]
        rel = os.path.relpath(base, folder)
        yield from (n if rel == "." else os.path.join(rel, n).replace(os.sep, "/") for n in names)


def snapshot(folder: Path, before: Snapshot | None = None) -> Snapshot | None:
    """Time and size of every file; None if the folder is too large to look through.

    To compare it with `before`, the files are found in the same way as then: what git ignores
    would look new otherwise."""
    end = time.monotonic() + MAX_S
    found = Snapshot()
    names: Iterable[str]
    if before is None:
        # Nothing at all: maybe the whole folder is ignored by a project above it.
        listed = _git_files(folder) or None
        found.from_git = listed is not None
        names = _all_files(folder) if listed is None else listed
    elif before.from_git:
        listed = _git_files(folder)
        names = list(before) if listed is None else listed  # git is gone: at least the known files
    else:
        names = _all_files(folder)
    try:
        for i, name in enumerate(names):
            if i >= MAX_FILES or (i % 200 == 0 and time.monotonic() > end):
                raise _TooMuch
            try:
                info = os.lstat(folder / name)
            except OSError:  # git still lists a deleted file
                continue
            if not stat.S_ISDIR(info.st_mode):  # a repository inside this one
                found[name] = (info.st_mtime_ns, info.st_size)
    except (_TooMuch, OSError):
        return None
    return found


def changes_since(before: Snapshot | None, folder: Path) -> dict[str, Any] | None:
    """{"added": [...], "changed": [...], "deleted": [...], "more": how many are not listed}, or
    None if nothing changed or nobody can tell."""
    after = snapshot(folder, before) if before is not None else None
    if before is None or after is None:
        return None
    # git may list a file only in one of the two, e.g. when .gitignore changed meanwhile.
    found = {
        "added": sorted(n for n in after if n not in before),
        "changed": sorted(n for n, was in before.items() if n in after and after[n] != was),
        "deleted": sorted(n for n in before if n not in after and not os.path.lexists(folder / n)),
    }
    left = MAX_LISTED
    listed: dict[str, Any] = {}
    for kind, names in found.items():
        if names[:left]:
            listed[kind] = names[:left]
        left -= len(names[:left])
    if more := sum(map(len, found.values())) - MAX_LISTED + left:
        listed["more"] = more
    return listed or None


def changes_text(files: Any) -> str:
    """One line for agents, e.g. "[files changed meanwhile: +new.py ~old.py]"; "" for none."""
    if not isinstance(files, dict):
        return ""
    names = [sign + "".join(c if c.isprintable() else "?" for c in str(n)) 
             for kind, sign in SIGNS if isinstance(files.get(kind), list) for n in files[kind]]
    if isinstance(files.get("more"), int) and files["more"]:
        names.append(f"and {files['more']} more")
    return f"[files changed meanwhile (+ new, ~ changed, - deleted): {', '.join(names)}]" if names else ""
