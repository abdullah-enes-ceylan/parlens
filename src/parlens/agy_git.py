"""Git for read-only agy, which may run no command at all.

agy asks the hooks before it checks its permissions. Parlens adds a folder of its own to a run
(--add-dir) whose hook reads the command agy is about to run. A plain git command that only
reads is run here, by Parlens, and its output goes back as the reason of a refusal. So agy's ban
on commands stays as it is, and if anything here breaks, nothing runs.

Which commands may run is in git_reads.py.
"""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import sys
import threading
from pathlib import Path

from .agy_home import restore_home
from .backends import GIT_ANSWER as DONE
from .backends import BridgeError
from .git_reads import Refused, look
from .live import _replace_with_retry
from .terminal import _console_python

RULES = """---
trigger: always_on
---
This run is read-only. With run_command you can use plain git commands that only read: git log, show,
diff, blame, grep, ls-files, status, shortlog, branch, tag. One command at a time, without pipes,
redirections or other programs. Parlens runs them for you: the output comes back in the text of a refusal,
which is not an error. To search the project use `git grep -n`, to list its files `git ls-files`; both work
without a git repository too. Read files with your file tools. Every other command is refused.
"""


def answer(command: str, folder: Path) -> str:
    """What agy gets to read instead of running the command."""
    try:
        return f"{DONE}; this is its output, not an error:\n{look(command, folder)}"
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
    restore_home()  # git's settings are there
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
