"""Commands of Parlens itself, for the user to paste into a terminal or for an app to start."""

from __future__ import annotations

import re
import shlex
import sys
from pathlib import Path

from .config import IS_WINDOWS, BridgeConfig, env


def allow_command(folder: Path, config: BridgeConfig, command: str = "allow") -> str:
    """The terminal command that adds `folder` to the config this process uses."""
    args = [_console_python(), "-m", "parlens", command, str(folder)]
    # A terminal doesn't have the PARLENS_CONFIG the MCP client passes, so name the file.
    if env("CONFIG") and config.config_file:
        args += ["--config", str(config.config_file)]
    return terminal_line(args)


def terminal_line(args: list[str]) -> str:
    """A command to paste into a terminal: PowerShell on Windows, a POSIX shell elsewhere."""
    if not IS_WINDOWS:
        return shlex.join(args)
    # PowerShell: single quotes are literal; "&" runs a quoted program.
    quoted = [a if re.fullmatch(r"[\w:.\\/-]+", a) else "'" + a.replace("'", "''") + "'" for a in args]
    return ("& " if quoted[0].startswith("'") else "") + " ".join(quoted)


def _console_python() -> str:
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe" and exe.with_name("python.exe").is_file():
        return str(exe.with_name("python.exe"))
    return str(exe)
