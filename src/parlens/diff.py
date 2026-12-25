"""The changes of a git project, for a review by an agent.

Collected here because read-only agy can't run git, and so that the agent that asks doesn't have
to read the changes only to pass them on. The project may be somebody else's: its own git settings
must not start programs, and nothing from outside the folder may get into the text.
"""

from __future__ import annotations

import os
import re
import secrets
import stat
import subprocess
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

from .config import find_program
from .runner import BridgeError

MAX_S = 60.0  # for one git command
MAX_COMMITS = 30
MAX_NAMED = 40  # files named in a list
BINARY_LOOK = 8000
LINE_CHUNK = 65_536

# Never sent: what usually holds keys and passwords.
SECRET_RE = re.compile(
    r"^(\.env(\..+)?|\.netrc|\.pypirc|\.npmrc|\.git-credentials|credentials(\.json)?|id_(rsa|dsa|ecdsa|ed25519)"
    r"|.+\.(pem|key|p12|pfx|jks|keystore|kdbx))$", re.I,
)
NOT_SECRET_RE = re.compile(r"\.(example|sample|template|dist)$", re.I)
# Written by programs: the first to stay out when there is no room for all.
GENERATED_RE = re.compile(
    r"(^|/)(package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|go\.sum|[^/]+\.lock|[^/]+\.min\.(js|css)|[^/]+\.(map|snap))$", re.I,
)
# Next to last: they matter less than the code itself.
TESTS_AND_DOCS_RE = re.compile(
    r"(^|/)(tests?|__tests__|spec|docs?)/|(^|/)test_[^/]+$|[._](test|spec)\.[^/.]+$|\.(md|rst|txt|log|csv)$", re.I,
)
CODE, TESTS_AND_DOCS, GENERATED = 0, 1, 2  # who gets the room first

DIFF = (
    "diff", "--no-ext-diff", "--no-textconv", "--no-color", "--relative", "--find-renames", "--unified=3",
    "--src-prefix=a/", "--dst-prefix=b/",
    # Looking into a submodule would start a git there, with that one's own settings.
    "--submodule=short", "--ignore-submodules=dirty",
)


@dataclass
class _File:
    name: str
    rank: int = CODE
    names: set[str] = field(default_factory=set)  # with the old one after a rename
    parts: list[bytes] = field(default_factory=list)
    size: int = 0
    added: int = 0
    removed: int = 0
    problem: str = ""  # why it is left out


@dataclass
class Changes:
    """What is given to the reviewer, and what isn't."""

    scope: str
    text: str
    files: list[str]
    left_out: list[tuple[str, str]]  # (file, why)
    conflicts: list[str]
    added: int
    removed: int
    base: str | None  # the commit it is compared with; None: there is no commit yet

    def lead(self) -> str:
        """The first lines of the answer, so that a review of a part never looks like one of everything."""
        count = f"{len(self.files)} file{'' if len(self.files) == 1 else 's'}"
        lines = [f"Sent for review: {count} (+{self.added} -{self.removed}), {self.scope}."]
        if self.left_out:
            lines.append(f"NOT reviewed: {_named([f'{name} ({why})' for name, why in self.left_out])}")
        if self.conflicts:
            lines.append(f"Files with unresolved merge conflicts: {_named(self.conflicts)}")
        return "\n".join(lines)


def _named(items: list[str]) -> str:
    items = [" ".join(i.split()) for i in items]
    more = len(items) - MAX_NAMED
    return ", ".join(items[:MAX_NAMED]) + (f" and {more} more" if more > 0 else "")


class _Git:
    def __init__(self, folder: Path) -> None:
        program = find_program("git")
        if not program:
            raise BridgeError("git was not found, so the changes can't be collected. Put them into `target` instead.")
        self.program, self.folder = program, folder
        self.env = {**os.environ, "LC_ALL": "C", "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
                    # A project can leave out files and name where to get them: a program, if it likes.
                    "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": "none"}
        inside = self.run("rev-parse", "--is-inside-work-tree")
        if inside.returncode or inside.stdout.strip() != b"true":
            error = _last_line(inside.stderr)
            if "dubious ownership" in inside.stderr.decode("utf-8", "replace"):
                raise BridgeError(f"git refuses this folder because it belongs to another user: {folder}")
            raise BridgeError(f"Can't collect the changes, this is not a git repository: {folder}" + (f" ({error})" if error else ""))
        self._start_no_programs()

    def _start_no_programs(self) -> None:
        """Empty the settings that name programs. `git diff` runs a filter's to compare a file.

        Through the environment: with -c, the name of a filter could contain the "=" that ends it.
        """
        names = self.run("config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|smudge|process|required)$").stdout
        settings = {"core.fsmonitor": "false", "core.hooksPath": os.devnull, "core.quotePath": "false"}
        settings["parlens.check"] = check = secrets.token_hex(4)
        for name in {os.fsdecode(n) for n in names.split(b"\0") if n}:
            settings[name] = "false" if name.lower().endswith(".required") else ""
        try:
            first = max(0, int(self.env.get("GIT_CONFIG_COUNT") or 0))
        except ValueError:
            first = 0
        for i, (key, value) in enumerate(settings.items(), first):
            self.env[f"GIT_CONFIG_KEY_{i}"], self.env[f"GIT_CONFIG_VALUE_{i}"] = key, value
        self.env["GIT_CONFIG_COUNT"] = str(first + len(settings))
        if self.text("config", "parlens.check") != check:  # an older git ignores all of this without a word
            raise BridgeError("Collecting the changes needs git 2.31 or newer. Update git, or put them into `target` instead.")

    def _options(self) -> dict[str, object]:
        return {
            "cwd": self.folder, "env": self.env, "stdin": subprocess.DEVNULL,
            "creationflags": subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        }

    def run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        try:
            return subprocess.run([self.program, "-c", "core.fsmonitor=false", *args], capture_output=True, timeout=MAX_S, **self._options())
        except subprocess.TimeoutExpired:
            raise BridgeError(f"git {args[0]} took more than {MAX_S:.0f} s.") from None
        except OSError as e:
            raise BridgeError(f"git could not be started: {e}") from None

    def text(self, *args: str) -> str | None:
        """The output, or None if it failed or said nothing."""
        done = self.run(*args)
        return done.stdout.decode("utf-8", "replace").strip() or None if done.returncode == 0 else None

    def commit(self, name: str) -> str | None:
        return self.text("rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")

    def names(self, *args: str) -> list[str]:
        """What `git ls-files` lists in the folder."""
        return [os.fsdecode(n) for n in self.run("ls-files", "-z", *args, "--", ".").stdout.split(b"\0") if n]

    def diff(self, base: str, keep: int) -> list[_File]:
        """The changed files. Of a file larger than `keep` only the size stays."""
        try:
            proc = subprocess.Popen([self.program, *DIFF, base, "--", "."], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **self._options())
        except OSError as e:
            raise BridgeError(f"git could not be started: {e}") from None
        errors: list[bytes] = []
        reader = threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)
        reader.start()
        late = threading.Timer(MAX_S, proc.kill)
        late.start()
        files: list[_File] = []
        head: list[bytes] = []  # the lines of a file before its first "@@", which say its name
        in_head, line_start = False, True
        try:
            while chunk := proc.stdout.readline(LINE_CHUNK):
                if line_start and chunk.startswith(b"diff --git "):
                    if files:
                        _read_head(files[-1], head)
                    files.append(_File(""))
                    head, in_head = [], True
                if files:
                    now = files[-1]
                    if line_start and chunk.startswith(b"@@"):
                        in_head = False
                    if in_head:
                        head.append(chunk)
                    elif line_start:
                        now.added += chunk.startswith(b"+")
                        now.removed += chunk.startswith(b"-")
                    now.size += len(chunk)
                    if now.size <= keep:
                        now.parts.append(chunk)
                    else:
                        now.parts.clear()
                line_start = chunk.endswith(b"\n")
            if files:
                _read_head(files[-1], head)
            code = proc.wait(timeout=MAX_S)
            reader.join(5)
        finally:
            on_time = late.is_alive()
            late.cancel()
            if proc.poll() is None:
                proc.kill()
            proc.stdout.close()
        if code:
            why = _last_line(b"".join(errors)) if on_time else f"it took more than {MAX_S:.0f} s"
            raise BridgeError(f"git diff failed: {why or f'code {code}'}")
        return files


def _last_line(raw: bytes) -> str:
    lines = [line for line in raw.decode("utf-8", "replace").splitlines() if line.strip()]
    return lines[-1].strip()[:300] if lines else ""


def _name(raw: bytes) -> str:
    """A name as git writes it. One with a quote, a tab or the like is left in git's own spelling."""
    return raw.decode("utf-8", "replace").rstrip("\r\n").removesuffix("\t").strip('"')


def _read_head(file: _File, head: list[bytes]) -> None:
    for line in head:
        for start in (b"rename from ", b"rename to ", b"--- a/", b"+++ b/", b'--- "a/', b'+++ "b/'):
            if line.startswith(start):
                file.name = _name(line[len(start):])  # the last one is the new name
                file.names.add(file.name)
        if line.startswith((b"Binary files ", b"GIT binary patch")):
            file.problem = "binary"
    if not file.name and head:  # empty, binary or only its mode changed: `diff --git a/x b/x`
        both = _name(head[0][len(b"diff --git "):])
        file.name = both[2: 2 + (len(both) - 5) // 2]
        file.names.add(file.name)


def _base_name(git: _Git) -> str | None:
    """The default branch, as far as git knows it here."""
    if remote := git.text("symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD"):
        return remote.removeprefix("origin/")
    for name in ("main", "master"):
        if git.commit(f"refs/heads/{name}") or git.commit(f"refs/remotes/origin/{name}"):
            return name
    return None


def _left_at(git: _Git, *others: str) -> str | None:
    """Where HEAD left another branch. Of a local and a remote copy of it, the nearer place."""
    found = {place for other in others if git.commit(other) and (place := git.text("merge-base", "HEAD", other))}
    return min(found, key=lambda place: int(git.text("rev-list", "--count", f"{place}..HEAD") or 0), default=None)


def _compare_with(git: _Git, what: str) -> tuple[str | None, str]:
    """(the commit to compare with, what that is in words). None: there is no commit yet."""
    head = git.commit("HEAD")
    branch = git.text("symbolic-ref", "--quiet", "--short", "HEAD")
    if what == "auto" and head and branch:
        default = _base_name(git)
        if default and default != branch:
            if place := _left_at(git, f"refs/heads/{default}", f"refs/remotes/origin/{default}"):
                return place, f"everything on the branch {branch} since it left {default} ({place[:8]}), with uncommitted work"
        if not default:
            return head, (
                f"the uncommitted work on the branch {branch}. Its commits are not included, because its default branch "
                "is not known: give the branch to compare with as `changes` to review them too"
            )
    if what in ("auto", "uncommitted"):
        return head, "the uncommitted work" if head else "all files (there is no commit yet)"
    if ".." in what:
        raise BridgeError(f"`changes` takes one commit or branch to compare with, not a range: {what}")
    if not head:
        raise BridgeError(f"There is no commit yet to compare with {what}. Use \"uncommitted\".")
    # A name never starts with "-"; for git it would be an option.
    if what.startswith("-") or not git.commit(what):
        raise BridgeError(f"git doesn't know this commit or branch: {what}")
    place = git.text("merge-base", "HEAD", what)
    if not place:
        raise BridgeError(f"{what} and the current branch have no common commit.")
    return place, f"everything since {what} ({place[:8]}), with uncommitted work"


def _new_file(folder: Path, name: str, keep: int) -> _File:
    """A file git doesn't know yet, written like a change."""
    file = _File(name, names={name})
    path = folder / name
    try:
        info = path.lstat()
        if name.endswith("/"):
            file.problem = "a repository of its own"
        elif not stat.S_ISREG(info.st_mode) or not path.resolve().is_relative_to(folder):
            file.problem = "a link"
        elif info.st_size > keep:
            file.size = info.st_size
        elif not _is_secret(name):
            with path.open("rb") as f:
                same = os.path.samestat(info, os.fstat(f.fileno()))  # it may have become a link meanwhile
                data = f.read(keep) if same else b""
            if not same:
                file.problem = "changed while it was read"
            elif b"\0" in data[:BINARY_LOOK]:
                file.problem = "binary"
            else:
                lines = data.splitlines(keepends=True)
                file.added = len(lines)
                file.parts = [f"diff --git a/{name} b/{name}\nnew file, not in git yet\n@@ -0,0 +1,{len(lines)} @@\n".encode()]
                file.parts += [b"+" + line for line in lines]
                if data and not data.endswith(b"\n"):
                    file.parts.append(b"\n")
                file.size = sum(map(len, file.parts))
    except OSError:
        file.problem = "could not be read"
    return file


def _is_secret(name: str) -> bool:
    last = name.rsplit("/", 1)[-1]
    return bool(SECRET_RE.match(last)) and not NOT_SECRET_RE.search(last)


def collect(folder: Path, what: str, room: int) -> Changes:
    """The changes inside `folder`, in at most about `room` bytes.

    what: "auto" (on a branch all since it left the default one, else the uncommitted work),
    "uncommitted", or a commit or branch to compare with.
    """
    git = _Git(folder)
    base, scope = _compare_with(git, what)
    against = base or git.text("hash-object", "-t", "tree", "--stdin") or ""  # of nothing: the empty tree
    found = git.diff(against, room)
    found += [_new_file(folder, name, room) for name in git.names("--others", "--exclude-standard")]
    conflicts = {line.split("\t", 1)[-1] for line in git.names("--unmerged")}  # mode, id, stage, then the name
    if not found:
        raise BridgeError(
            f"Nothing to review: no changes in {folder} ({scope}). "
            "To review commits, give the branch or commit to compare with as `changes`."
        )

    for file in found:
        if any(map(_is_secret, file.names)):
            file.problem = "may hold secrets"
        if GENERATED_RE.search(file.name):
            file.rank = GENERATED
        elif TESTS_AND_DOCS_RE.search(file.name):
            file.rank = TESTS_AND_DOCS
    chosen: set[int] = set()
    left = room
    for file in sorted((f for f in found if not f.problem), key=lambda f: (f.rank, f.size)):
        if file.size <= left:
            left -= file.size
            chosen.add(id(file))
        else:
            file.problem = "too large" if file.size > room else "too large together with the others"
    files = [f for f in found if id(f) in chosen]
    left_out = [(f.name, f.problem) for f in found if id(f) not in chosen]
    if not files:
        raise BridgeError(f"Nothing could be sent for review: {_named([f'{name} ({why})' for name, why in left_out])}")

    commits = ""
    if base and base != git.commit("HEAD"):
        # No signature check: it would start the program that the project's settings name for it.
        log = git.text("log", "--no-show-signature", "--no-color", f"--max-count={MAX_COMMITS + 1}", "--format=%h %s", f"{base}..HEAD", "--", ".")
        if log:
            subjects = [line[:200] for line in log.splitlines()]
            more = "\n(and older ones)" if len(subjects) > MAX_COMMITS else ""
            commits = "Commits:\n" + "\n".join(subjects[:MAX_COMMITS]) + more + "\n\n"
    text = commits + b"".join(part for f in files for part in f.parts).decode("utf-8", "replace")
    return Changes(
        scope, text, [f.name for f in files], left_out, sorted(conflicts),
        sum(f.added for f in files), sum(f.removed for f in files), base,
    )
