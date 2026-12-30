"""Git for OpenCode where it may run no command (`plan` and `accept-edits`).

A small MCP server that OpenCode starts along with a run, with one tool. OpenCode's own ban on
commands stays as it is. The rules in opencode_backend.py let through this tool and no other of any
MCP server, and without the server there is no git, nothing worse.

Written out here instead of taken from the mcp package: OpenCode 2.7.0 waits about two seconds for
a server and then begins without its tools, and that package alone can take one to load.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

SERVER, TOOL = "parlens-git", "git"
TOOL_ID = f"{SERVER}_{TOOL}"  # as OpenCode calls it
FOLDER_ENV = "PARLENS_GIT_FOLDER"  # not in OpenCode's settings: there it fills in {file:...} and {env:...}
PROTOCOL = "2025-11-25"
DESCRIPTION = """Read the project's git history. This is the only way to use git here: shell commands are off, and a note \
that the folder is no git repository only means those. Takes one plain git command that only reads: git log, show, \
diff, blame, grep, ls-files, status, shortlog, branch, tag, with their usual options; no pipes, redirections or other \
programs. Examples: git log --oneline -20 -- src/app.py | git log -L 10,30:src/app.py | git blame -L 10,30 src/app.py | \
git show HEAD~1:src/app.py. Limit long output with -n, --stat or a path. .env files are left out."""


def server() -> dict[str, Any]:
    """The entry in OpenCode's settings."""
    from .terminal import _console_python

    python = _console_python()
    return {
        "type": "local", "command": [python, "-P", "-m", "parlens.opencode_git"],
        "cwd": str(Path(python).parent),  # not in the project, whose files could be taken for programs
        "codemode": False,  # a tool of its own, with a rule of its own
    }


def _call(given: Any) -> dict[str, Any]:
    from .backends import BridgeError
    from .git_reads import Refused, look

    try:
        command = given.get("command") if isinstance(given, dict) else None
        if not isinstance(command, str):
            raise Refused("`command` has to be a text, such as: git log -5")
        # The folder comes from Parlens, not from what the model says.
        text, failed = look(command, Path(os.environ[FOLDER_ENV]), env_files=False), False
    except (Refused, BridgeError) as e:
        text, failed = f"Parlens refused this: {e}. Do not look for a way around it.", True
    except Exception as e:  # the next call may work again
        text, failed = f"The command could not be run ({type(e).__name__}).", True
    return {"content": [{"type": "text", "text": text}], "isError": failed}


def _reply(method: Any, params: Any) -> dict[str, Any] | None:
    """The result, or None for a request that isn't known here."""
    params = params if isinstance(params, dict) else {}
    if method == "initialize":
        return {
            "protocolVersion": str(params.get("protocolVersion") or PROTOCOL), "capabilities": {"tools": {}},
            "serverInfo": {"name": SERVER, "version": "1"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        schema = {"type": "object", "properties": {"command": {"type": "string", "description": "e.g. git log --oneline -20"}}, "required": ["command"]}
        hints = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True, "openWorldHint": False}
        return {"tools": [{"name": TOOL, "description": DESCRIPTION, "inputSchema": schema, "annotations": hints}]}
    if method == "tools/call" and params.get("name") == TOOL:
        return _call(params.get("arguments"))
    return None


def main() -> None:
    for line in sys.stdin.buffer:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or message.get("id") is None:
            continue  # a notification; none of them needs anything
        result = _reply(message.get("method"), message.get("params"))
        answer = {"result": result} if result is not None else {"error": {"code": -32601, "message": "not known here"}}
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": message["id"], **answer}) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
