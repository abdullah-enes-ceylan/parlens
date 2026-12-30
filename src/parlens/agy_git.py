"""Git for read-only agy, which may run no command at all.

agy asks the hooks before it checks its permissions. Parlens adds a folder of its own to a run
(--add-dir) whose hook reads the command agy is about to run. A plain git command that only
reads is run here, by Parlens, and its output goes back as the reason of a refusal. So agy's ban
on commands stays as it is, and if anything here breaks, nothing runs.

What may run is a list: every command and every option that isn't on it is refused.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

from .backends import GIT_ANSWER as DONE
from .backends import BridgeError
from .changes import SKIPPED, _all_files
from .diff import Git
from .live import _replace_with_retry
from .terminal import _console_python

MAX_OUTPUT = 60_000
MAX_S = 20.0  # agy waits 30 s for a hook
RULES = """---
trigger: always_on
---
This run is read-only. With run_command you can use plain git commands that only read: git log, show,
diff, blame, grep, ls-files, status, shortlog, branch, tag. One command at a time, without pipes,
redirections or other programs. Parlens runs them for you: the output comes back in the text of a refusal,
which is not an error. To search the project use `git grep -n`, to list its files `git ls-files`; both work
without a git repository too. Read files with your file tools. Every other command is refused.
"""


class Refused(Exception):
    pass


def _words(text: str) -> frozenset[str]:
    return frozenset(text.split())


# Options without a value, options that take one, and options with one only after "=".
_DIFF = _words(
    "--patch --no-patch --stat --numstat --shortstat --name-only --name-status --summary --raw --minimal --patience "
    "--histogram --ignore-all-space --ignore-space-change --ignore-blank-lines --function-context --pickaxe-regex "
    "--pickaxe-all --no-renames --full-index --compact-summary --no-color --check --dirstat"
)
_DIFF_VALUE = _words("--diff-filter --unified --stat-width --inter-hunk-context")
_DIFF_MAYBE = _words("--stat --word-diff --find-renames --find-copies --abbrev --color-words --dirstat --submodule")
_LOG = _words(
    "--oneline --all --graph --follow --first-parent --merges --no-merges --reverse --regexp-ignore-case --fixed-strings "
    "--extended-regexp --perl-regexp --invert-grep --all-match --topo-order --date-order --author-date-order "
    "--abbrev-commit --no-abbrev-commit --left-right --left-only --right-only --cherry-pick --cherry-mark --cherry "
    "--ancestry-path --simplify-by-decoration --full-history --no-decorate --branches --tags --remotes --parents "
    "--children --boundary --relative-date --name-only --cc --no-notes"
)
_LOG_VALUE = _words("--max-count --skip --since --after --until --before --author --committer --grep --date --format --pretty")
_LOG_MAYBE = _words("--decorate --branches --tags --remotes --pretty")

# command: (long, long with a value, long with "=" only, short, short with a value)
READS: dict[str, tuple[frozenset[str], frozenset[str], frozenset[str], str, str]] = {
    "log": (_LOG | _DIFF, _LOG_VALUE | _DIFF_VALUE, _LOG_MAYBE | _DIFF_MAYBE, "pusizwbWEFPgmcRMC", "nSGLU"),
    "show": (_LOG | _DIFF, _LOG_VALUE | _DIFF_VALUE, _LOG_MAYBE | _DIFF_MAYBE, "puswbWmcRMC", "nSGU"),
    "diff": (_DIFF | {"--cached", "--staged", "--merge-base", "--quiet"}, _DIFF_VALUE, _DIFF_MAYBE, "puswbWRMC", "SGU"),
    "blame": (_words("--root --show-stats --show-name --show-number --show-email --porcelain --line-porcelain"),
              _words("--since --date"), _words("--abbrev"), "wsefnltpMCb", "L"),
    "grep": (_words(
        "--line-number --ignore-case --word-regexp --files-with-matches --name-only --files-without-match --count "
        "--extended-regexp --basic-regexp --fixed-strings --perl-regexp --invert-match --show-function --function-context "
        "--heading --break --cached --untracked --all-match --and --or --not --text --full-name --recursive --only-matching --column"
    ), _words("--context --after-context --before-context --max-depth --max-count --threads"), frozenset(), "niwlLcEGFPvphHaIWor", "ABCem"),
    "ls-files": (_words("--cached --others --modified --deleted --stage --exclude-standard --full-name --ignored --directory --unmerged"),
                 frozenset(), frozenset(), "comdstiu", ""),
    "status": (_words("--short --branch --long --porcelain --ignored"), frozenset(), _words("--porcelain --untracked-files"), "sbu", ""),
    "shortlog": (_words("--summary --numbered --email --no-merges --all --merges"), _words("--since --after --until --before --author --group --format"),
                 frozenset(), "sne", "n"),
    "branch": (_words("--list --all --remotes --verbose --show-current --ignore-case"), _words("--contains --merged --no-merged --points-at --sort"),
               frozenset(), "arvil", ""),
    "tag": (_words("--list --ignore-case"), _words("--contains --merged --no-merged --points-at --sort"), frozenset(), "li", ""),
}
# Names of formats: another one could come from the project's settings.
FORMATS = _words("oneline short medium full fuller reference email raw")
NOTHING_SPECIAL = ("--no-ext-diff", "--no-textconv", "--no-color", "--ignore-submodules=dirty", "--submodule=short")


def _split(command: str) -> list[str]:
    if "\n" in command.strip() or "\r" in command.strip():
        raise Refused("only one command, on one line")
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|<>")
    lexer.whitespace_split = True
    lexer.commenters = ""
    if sys.platform == "win32":
        lexer.escape = ""  # it separates folders there
    try:
        words = list(lexer)
    except ValueError:
        raise Refused("a quote is not closed") from None
    if words[-3:] == ["2", ">&", "1"]:  # out of habit; both arrive anyway
        words = words[:-3]
    if any(set(w) <= set(";&|<>") for w in words if w):
        raise Refused("no pipes, redirections or several commands (limit the output with git's own options, such as -n)")
    return words


class _Command:
    """One git command, checked word by word and put together again."""

    def __init__(self, words: list[str], folder: Path) -> None:
        self.folder = folder
        if not words or words[0].lower() not in ("git", "git.exe"):
            raise Refused("only plain git commands")
        words = words[1:]
        while words and words[0] in ("--no-pager", "-C"):
            if words[0] == "-C":
                if len(words) < 2 or self._place(words[1]) != ".":
                    raise Refused("-C only with the project's own folder")
                words = words[1:]
            words = words[1:]
        if not words or words[0] not in READS:
            raise Refused(f"only these git commands: {', '.join(READS)}")
        self.name = words[0]
        self.options: list[str] = []
        self.words: list[str] = []  # revisions and paths that came without "--"
        self.paths: list[str] | None = None  # after "--"
        self.pattern = False
        self._read(words[1:])

    def _read(self, words: list[str]) -> None:
        long, valued, maybe, short, short_valued = READS[self.name]
        rest = iter(words)
        for word in rest:
            if word == "--":
                self.paths = [self._place(w) for w in rest]
            elif word.startswith("--"):
                name, eq, value = word.partition("=")
                if name in valued and (eq or name not in maybe):
                    self._option(name, value if eq else self._value(name, rest), long_form=True)
                elif (name in maybe) if eq else (name in long or name in maybe):
                    self.options.append(word)
                else:
                    raise Refused(f"not with {name}")
            elif re.fullmatch(r"-\d+", word):
                self.options.append(word)
            elif word.startswith("-") and len(word) > 1:
                for i, letter in enumerate(word[1:], 2):
                    if letter in short_valued and not (letter in short and i == len(word)):
                        self._option(f"-{letter}", word[i:] or self._value(f"-{letter}", rest))
                        break
                    if letter in short and letter in "MC" and word[i:].rstrip("%").isdigit():  # -M90%
                        self.options.append(f"-{letter}{word[i:]}")
                        break
                    if letter not in short:
                        raise Refused(f"not with -{letter}")
                    self.options.append(f"-{letter}")
            elif self.name == "grep" and not self.pattern:
                self._option("-e", word)
            else:
                self.words.append(self._place(word))

    @staticmethod
    def _value(name: str, rest: object) -> str:
        value = next(rest, None)  # type: ignore[call-overload]
        if value is None:
            raise Refused(f"{name} needs a value")
        return str(value)

    def _option(self, name: str, value: str, long_form: bool = False) -> None:
        if name in ("--format", "--pretty"):
            if "%G" in value:  # checks signatures, with a program
                raise Refused("no signatures (%G)")
            if "%" not in value and value not in FORMATS:
                raise Refused(f"no format of the name {value}")
        elif name == "-L" and ":" in value and self.name == "log":
            start, _, path = value.rpartition(":")
            value = f"{start}:{self._place(path)}"
        elif name == "-e":
            self.pattern = True
            self.options += ["-e", value]
            return
        self.options.append(f"{name}={value}" if long_form else f"{name}{value}")

    def _place(self, word: str) -> str:
        """A revision or a path, which must not lead out of the folder.

        By its spelling alone: to look at a path like //server/share would already contact that computer.
        """
        plain = os.path.normcase(os.path.normpath(word))
        if os.path.isabs(word) or word.startswith(("/", "\\")) or (sys.platform == "win32" and re.match(r"[A-Za-z]:", word)):
            home = os.path.normcase(os.path.normpath(self.folder))
            if plain != home and not plain.startswith(home.rstrip(os.sep) + os.sep):
                raise Refused("only paths inside the project's folder")
            return os.path.relpath(os.path.normpath(word), self.folder).replace(os.sep, "/")
        if ".." in re.split(r"[\\/:]", word):
            raise Refused("only paths inside the project's folder")
        return word

    def arguments(self, whole: bool) -> list[str]:
        """`whole`: the folder is the whole repository."""
        options, words, paths = list(self.options), list(self.words), self.paths
        if self.name in ("branch", "tag"):
            if (words or paths) and not {"--list", "-l"} & set(options):
                raise Refused(f"git {self.name} only to list them; for some of them: git {self.name} --list <pattern>")
            options.insert(0, "--list")  # else a name would make a new one
        if self.name == "shortlog" and not words and "--all" not in options:
            words = ["HEAD"]  # it would read its input
        if self.name in ("log", "show", "diff"):
            options += NOTHING_SPECIAL
        elif self.name == "blame":
            options.append("--no-textconv")
        elif self.name == "status":
            options.append("--ignore-submodules=dirty")
        if self.name in ("log", "show"):
            options.append("--no-show-signature")
        if not whole:
            words, paths = self._inside_only(words, paths)
            if self.name in ("log", "diff"):
                options.append("--relative")
        return [self.name, *options, *words, *(["--", *paths] if paths is not None else [])]

    def _inside_only(self, words: list[str], paths: list[str] | None) -> tuple[list[str], list[str] | None]:
        """In a part of a repository: nothing of the rest, not even the subject of a commit."""
        if self.name in ("show", "branch", "tag"):
            raise Refused(f"git {self.name} is not possible here, because the folder is only a part of its repository. Use git log -p")
        if paths is None and self.name != "blame":
            paths = [w for w in words if (self.folder / w).exists()]
            words = [w for w in words if w not in paths]
        if any(":" in w for w in words) or any(p.startswith(":") for p in paths or []):
            raise Refused('no names with ":" here, because the folder is only a part of its repository')
        if self.name == "blame" or any(o.startswith("-L") for o in self.options):
            return words, paths or None  # they name their file
        return words, paths or ["."]


def _check_ignored_revisions(git: Git, command: _Command) -> None:
    """git shows a line of blame.ignoreRevsFile if it can't read it: no file outside, please.
    An empty value doesn't help, the file is read before."""
    for line in (git.text("config", "--show-scope", "--get-all", "blame.ignoreRevsFile") or "").splitlines():
        scope, _, name = line.partition("\t")
        if scope not in ("system", "global") and name.strip():
            if name.startswith("~"):
                raise Refused("the project's blame.ignoreRevsFile lies outside of its folder")
            command._place(name)  # by its name first, see there
            if git.top is None or not (git.top / name).resolve().is_relative_to(git.top):
                raise Refused("the project's blame.ignoreRevsFile lies outside of its folder")


def _without_repository(command: _Command, folder: Path) -> list[str] | str:
    """Search and list files where there is no repository. The arguments, or the finished answer."""
    paths = [*command.words, *(command.paths or [])]
    if command.name == "grep":
        left_out = [f":(exclude,glob)**/{name}/**" for name in sorted(SKIPPED)]
        options = [o for o in command.options if o not in ("--cached", "--untracked")]
        return ["grep", "--no-index", "--exclude-standard", *options, "--", *(paths or ["."]), *left_out]
    if command.name == "ls-files":
        names = sorted(_all_files(folder))
        if paths and "." not in paths:
            names = [n for n in names if any(fnmatch.fnmatch(n, p) or n.startswith(p.rstrip("/") + "/") for p in paths)]
        return "\n".join(names)
    raise Refused("this is not a git repository; only git grep and git ls-files work here")


def _run(git: Git, arguments: list[str]) -> str:
    try:
        proc = subprocess.Popen([git.program, *arguments], stdout=subprocess.PIPE, stderr=subprocess.PIPE, **git.options())  # type: ignore[call-overload]
    except OSError as e:
        raise BridgeError(f"git could not be started: {e}") from None
    errors: list[bytes] = []
    reader = threading.Thread(target=lambda: errors.append(proc.stderr.read(4000)), daemon=True)
    reader.start()
    late = threading.Timer(MAX_S, proc.kill)
    late.start()
    try:
        out = proc.stdout.read(MAX_OUTPUT + 1)
        on_time = late.is_alive()
        if len(out) > MAX_OUTPUT:
            proc.kill()
        code = proc.wait(timeout=10)
    finally:
        late.cancel()
        if proc.poll() is None:
            proc.kill()
    reader.join(2)
    return _shown(out, "" if on_time else f"[stopped after {MAX_S:.0f} s]", b"".join(errors) if code and len(out) <= MAX_OUTPUT else b"")


def _shown(out: bytes, note: str = "", errors: bytes = b"") -> str:
    text = out[:MAX_OUTPUT].decode("utf-8", "replace").rstrip()
    if len(out) > MAX_OUTPUT:
        note = f"[cut off after {MAX_OUTPUT:,} bytes; ask for less, e.g. with -n, --stat or a path]"
    parts = [text, errors.decode("utf-8", "replace").strip(), note]
    return "\n".join(p for p in parts if p) or "(no output)"


def answer(command: str, folder: Path) -> str:
    """What agy gets to read instead of running the command."""
    try:
        wanted = _Command(_split(command), folder)
        git = Git(folder, need_repository=False)
        if git.top is None:
            arguments = _without_repository(wanted, folder)
        else:
            arguments = wanted.arguments(whole=git.top == folder)
            if wanted.name == "blame":
                _check_ignored_revisions(git, wanted)
        output = arguments if isinstance(arguments, str) else _run(git, arguments)
        if isinstance(arguments, str):
            output = _shown(arguments.encode("utf-8", "replace"))
        return f"{DONE}; this is its output, not an error:\n{output}"
    except (Refused, BridgeError) as e:
        # "denied permission": as agy words its own refusals, see _DENIED_RE in runner.py.
        return f"Parlens denied permission to run this: {e}. Do not look for a way around it."


def gate(log_dir: Path, folder: Path) -> Path:
    """The folder to add to a run of agy in `folder`. Each has its own, because the hook must
    know the folder from Parlens and not from what agy tells it."""
    place = log_dir / "agy-git" / hashlib.sha256(os.path.normcase(str(folder)).encode("utf-8", "replace")).hexdigest()[:16]
    python = _console_python()
    command = f'"{python}" -P -m parlens.agy_git' if sys.platform == "win32" else f"{shlex.quote(python)} -P -m parlens.agy_git"
    hook = {"matcher": "run_command", "hooks": [{"type": "command", "command": command, "timeout": 30}]}
    for name, text in {
        "folder.json": json.dumps(str(folder)),
        "hooks.json": json.dumps({"parlens-git": {"PreToolUse": [hook]}}),
        "rules/git.md": RULES,
    }.items():
        path = place / ".agents" / name
        try:
            if path.read_text(encoding="utf-8") == text:
                continue
        except OSError:
            path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}-{threading.get_ident()}.tmp")
        tmp.write_text(text, encoding="utf-8")
        _replace_with_retry(tmp, path)  # another run may be reading it
    return place


def main() -> None:
    """The hook. agy starts it in the folder of hooks.json, with the tool call as JSON on stdin."""
    try:
        call = json.loads(sys.stdin.buffer.read().decode("utf-8", "replace"))["toolCall"]
        command = call["args"]["CommandLine"]
        if not isinstance(command, str):
            raise TypeError("no command")
        folder = Path(json.loads(Path("folder.json").read_text(encoding="utf-8")))
        reason = answer(command, folder)
    except Exception as e:  # whatever happens: an answer that refuses
        reason = f"Parlens denied permission to run this: the command could not be read ({type(e).__name__})."
    sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}))


if __name__ == "__main__":
    main()
