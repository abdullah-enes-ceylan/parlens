"""`parlens shortcut`: puts Parlens in the application menu on Linux."""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

from .config import env, find_config_file

ICON = Path(__file__).resolve().parent / "icons" / "parlens.svg"


def _entry_path() -> Path:
    data = os.environ.get("XDG_DATA_HOME") or ""
    # A terminal inside a snap (VS Code) has its own data folder there, where no menu looks.
    if not os.path.isabs(data) or "/snap/" in data:
        data = str(Path.home() / ".local" / "share")
    return Path(data) / "applications" / "parlens.desktop"


def _value(text: str) -> str:
    """A string value in a .desktop file."""
    return text.replace("\\", "\\\\")


def _argument(text: str) -> str:
    """One argument of Exec: quoted, and with % doubled because %f and the like are placeholders."""
    return '"' + re.sub(r'(["`$\\])', r"\\\1", text).replace("%", "%%") + '"'


def _entry() -> str:
    # The menu doesn't read .bashrc, where tools like nvm add the folder of `codex` or `claude`,
    # so the shortcut keeps the PATH of the terminal it was made in.
    command = ["env", f"PATH={os.environ.get('PATH') or os.defpath}"]
    config = find_config_file() if env("CONFIG") else None
    if config:
        command.append(f"PARLENS_CONFIG={config.resolve()}")
    command += [sys.executable, "-m", "parlens", "service", "start", "--open"]
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=Parlens",
        "Comment=Start the Parlens service and open the viewer",
        "Exec=" + _value(" ".join(_argument(a) for a in command)),
        "Icon=" + _value(str(ICON)),
        "Terminal=false",
        "Categories=Development;",
        "",
    ])


def shortcut_command(remove: bool = False) -> int:
    if not sys.platform.startswith("linux"):
        print("`parlens shortcut` works only on Linux. Here, use: parlens service start --open")
        return 1
    path = _entry_path()
    if remove:
        if path.is_file():
            path.unlink()
            print(f"Removed {path}")
        else:
            print(f"There is no Parlens shortcut at {path}")
        return 0
    text = _entry()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    print("Parlens is now in your application menu: it starts the service and opens the viewer.")
    print(f"File: {path}")
    print("Run this again if you move Parlens, or if it no longer finds codex or claude. To remove it: parlens shortcut --remove")
    return 0
