"""`parlens autostart`: starts the Parlens service when the user logs in."""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path

from .config import env, find_config_file
from .service import _pythonw
from .shortcut import _in_store_app, desktop_entry, user_folder

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = "Parlens"
RUN_MAX = 260  # Windows doesn't run a longer command from there
MAC_LABEL = "io.parlens.service"


def _file() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{MAC_LABEL}.plist"
    return user_folder("XDG_CONFIG_HOME", ".config") / "autostart" / "parlens.desktop"


def is_on() -> bool:
    if sys.platform != "win32":
        return _file().is_file()
    import winreg

    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.QueryValueEx(key, RUN_NAME)
        return True
    except FileNotFoundError:
        return False


def _turn_off() -> None:
    if sys.platform != "win32":
        _file().unlink()
        return
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
        winreg.DeleteValue(key, RUN_NAME)


def _turn_on(config: Path | None) -> str | None:
    """Returns what is in the way, if anything."""
    if sys.platform == "win32":
        import winreg

        if _in_store_app():
            return (
                "This runs inside a Microsoft Store app (such as the Store's Python), and Windows hides what those add "
                "there, so nothing would start. Use a Python from python.org or uv."
            )
        command = subprocess.list2cmdline([
            _pythonw(), "-m", "parlens", "service", "start", "--notify", *(["--config", str(config)] if config else []),
        ])
        if len(command) > RUN_MAX:
            return f"Windows allows {RUN_MAX} characters here, and this command has {len(command)}:\n{command}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as key:
            winreg.SetValueEx(key, RUN_NAME, 0, winreg.REG_SZ, command)
        return None
    path = _file()
    path.parent.mkdir(parents=True, exist_ok=True)
    if sys.platform == "darwin":
        # macOS runs the service itself. No KeepAlive: it would start it again after a stop.
        path.write_bytes(plistlib.dumps({
            "Label": MAC_LABEL,
            "ProgramArguments": [sys.executable, "-m", "parlens", "service", "run", "--quiet", "--notify"],
            "EnvironmentVariables": {
                "PATH": os.environ.get("PATH") or os.defpath, **({"PARLENS_CONFIG": str(config)} if config else {}),
            },
            "RunAtLoad": True,
        }))
    else:
        text = desktop_entry("Start the Parlens service at login", "start", "--notify")
        path.write_text(text, encoding="utf-8", newline="\n")
    return None


def autostart_command(remove: bool = False) -> int:
    if remove:
        if is_on():
            _turn_off()
            print("The Parlens service no longer starts at login. If it is running now, it goes on.")
        else:
            print("Autostart was not on.")
        return 0
    found = find_config_file()
    problem = _turn_on(found.resolve() if found and env("CONFIG") else None)
    if problem:
        print(f"Autostart was not turned on. {problem}")
        return 1
    print("The Parlens service now starts when you log in (without opening the viewer).")
    print(f"Config: {found or 'none found, so the defaults'}")
    if not env("CONFIG"):
        print("If your MCP client uses another one, set PARLENS_CONFIG to it and run this again.")
    print("Run this again if you move Parlens. To turn it off: parlens autostart --remove")
    print("To start the service now: parlens service start --open")
    return 0
