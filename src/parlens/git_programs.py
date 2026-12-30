"""Settings in a project's own .git folder that start programs, or lead elsewhere, when somebody only looks.

`git clone` never brings such settings along, but a project that is passed on as an archive can have
its .git folder in it. Then a plain `git status` or `git diff` starts the programs named there. Codex
runs git by itself as soon as it starts, and Claude does when it looks into the history, both also
read-only. So where a project has such settings, they aren't started until the user trusts it.

Only what acts while looking counts. What needs a commit, a merge or the network (an alias, an editor,
a key for ssh, most hooks) is common in honest projects, and none of it runs here.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

from .config import find_program

MAX_S = 10.0  # for one git command
MAX_SUBMODULES = 50

_LOOKING = re.compile(
    r"filter\..*\.(clean|smudge|process)|diff\.external|diff\..*\.(textconv|command)|core\.fsmonitor"
    r"|gpg\.(.*\.)?program|gpg\.ssh\.defaultkeycommand", re.I,
)
# A repository can leave objects out and name where they are. git fetches them when it needs them.
_FETCHING = re.compile(
    r"core\.(sshcommand|gitproxy|askpass|alternaterefscommand)|credential\.(.*\.)?helper"
    r"|remote\..*\.(uploadpack|vcs|proxy)|protocol\.(.*\.)?allow", re.I,
)
_LEFT_OUT = re.compile(r"remote\..*\.promisor|extensions\.partialclone", re.I)
_READ = re.compile(r"blame\.ignorerevsfile|mailmap\.file", re.I)  # git shows lines of these files
_YES_NO = {"", "true", "false", "yes", "no", "on", "off", "0", "1"}  # core.fsmonitor: git's own monitor
_ELSEWHERE = {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_NAMESPACE"}


class _NoAnswer(Exception):
    pass


class _Git:
    def __init__(self, program: str) -> None:
        self.program = program
        self.env = {k: v for k, v in os.environ.items() if k not in _ELSEWHERE} | {"LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0"}

    def run(self, folder: Path, *args: str) -> bytes | None:
        """What git prints, None if it fails. These commands start none of the project's programs."""
        try:
            done = subprocess.run(
                [self.program, "-c", "core.fsmonitor=false", *args], cwd=folder, env=self.env, capture_output=True,
                stdin=subprocess.DEVNULL, timeout=MAX_S, creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
            )
        except (OSError, subprocess.SubprocessError) as e:
            raise _NoAnswer from e
        return done.stdout if done.returncode == 0 else None

    def line(self, folder: Path, *args: str) -> str:
        return os.fsdecode(self.run(folder, *args) or b"").rstrip("\r\n")


def git_programs(folder: Path) -> tuple[Path, list[str]]:
    """Where the repository of `folder` begins, and what in its settings makes it unsafe to look at, for people."""
    root = next((p for p in (folder, *folder.parents) if (p / ".git").exists() or (p / ".git").is_symlink()), None)
    program = find_program("git")
    if root is None or root == Path.home() or not program:  # without git the agents can't run it either
        return root or folder, []
    git = _Git(program)
    try:
        return root, _look(git, root)
    except _NoAnswer:
        return root, ["(git did not answer, so the settings of this project are unknown)"]


def _look(git: _Git, root: Path) -> list[str]:
    found: list[str] = []
    waiting, seen = [root], 0
    while waiting:
        place = waiting.pop()
        seen += 1
        if seen > MAX_SUBMODULES:
            return [*found, f"(more than {MAX_SUBMODULES} submodules)"]
        where = "" if place == root else f" (in {place.relative_to(root).as_posix()})"
        found += [what + where for what in _settings(git, place)]
        # `git status` looks into the submodules, with their own settings.
        for entry in (git.run(place, "ls-files", "--stage", "-z") or b"").split(b"\0"):
            if entry.startswith(b"160000 "):
                below = place / os.fsdecode(entry.partition(b"\t")[2])
                if (below / ".git").exists() and below.is_relative_to(root):
                    waiting.append(below)
    return found


def _settings(git: _Git, root: Path) -> list[str]:
    listed = git.run(root, "config", "--list", "--includes", "--show-scope", "-z")
    if listed is not None:
        parts = listed.split(b"\0")
        pairs = [os.fsdecode(p).partition("\n") for scope, p in zip(parts[::2], parts[1::2]) if scope in (b"local", b"worktree")]
    else:  # git before 2.26 has no scopes
        pairs = [os.fsdecode(p).partition("\n") for p in (git.run(root, "config", "--local", "--includes", "--list", "-z") or b"").split(b"\0") if p]
    if not pairs:
        return []  # git doesn't take it for a repository, or refuses it (somebody else's folder)

    fetches = any(_LEFT_OUT.fullmatch(key) for key, _, _ in pairs)
    found = []
    for key, _, value in pairs:
        if _LOOKING.fullmatch(key):
            bad = bool(value.strip()) and not (key.lower() == "core.fsmonitor" and value.strip().lower() in _YES_NO)
        elif _READ.fullmatch(key):
            bad = value.startswith("~") or not _inside(root / value, root)
        else:
            bad = fetches and bool(value.strip()) and bool(_FETCHING.fullmatch(key))
        if bad:
            shown = "".join(c if c.isprintable() else "?" for c in f"{key} = {value}")
            found.append(shown if len(shown) <= 120 else shown[:119] + "…")

    hooks = root / git.line(root, "rev-parse", "--git-path", "hooks")
    if any(key.lower() == "core.hookspath" for key, _, _ in pairs) or not git.line(root, "config", "core.hooksPath"):
        # The one hook that runs when git only refreshes what it knows of the files.
        found += [f"hook: {name}" for name in ("post-index-change", "post-index-change.exe") if (hooks / name).exists()]
    return [*dict.fromkeys(found), *_place(git, root)]


def _place(git: _Git, root: Path) -> list[str]:
    """The files and the history must be the project's own, not somewhere else on this computer."""
    top = git.line(root, "rev-parse", "--show-toplevel")
    if top and os.path.normcase(Path(top).resolve()) != os.path.normcase(root.resolve()):
        return [f"core.worktree = {top}"]
    from .diff import OUTSIDE, Git  # it needs the runner, which needs this module
    from .runner import BridgeError

    try:
        Git(root, need_repository=False)
    except BridgeError as e:
        begin = OUTSIDE.partition("{}")[0]
        return [str(e)] if str(e).startswith(begin) else []
    return []


def _inside(path: Path, folder: Path) -> bool:
    # By its name first: only looking at a path like //server/share would already contact that computer.
    return Path(os.path.normpath(path)).is_relative_to(folder) and path.resolve().is_relative_to(folder.resolve())
