"""`parlens shortcut`: puts Parlens in the application menu (Windows, macOS and Linux)."""

from __future__ import annotations

import os
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from . import __version__
from .config import env, find_config_file

ICON = Path(__file__).resolve().parent / "icons" / "parlens.svg"
COMMENT = "Start the Parlens service and open the viewer"
MAC_APP_ID = "io.parlens.shortcut"


def user_folder(variable: str, default: str) -> Path:
    """One of the user's XDG folders; `default` is inside the home folder."""
    folder = os.environ.get(variable) or ""
    # A terminal inside a snap (VS Code) has its own folders there, where the desktop doesn't look.
    if not os.path.isabs(folder) or "/snap/" in folder:
        return Path.home() / default
    return Path(folder)


def _entry_path() -> Path:
    if sys.platform == "win32":
        roaming = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
        return roaming / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Parlens.lnk"
    if sys.platform == "darwin":
        return Path.home() / "Applications" / "Parlens.app"
    return user_folder("XDG_DATA_HOME", ".local/share") / "applications" / "parlens.desktop"


def _value(text: str) -> str:
    """A string value in a .desktop file."""
    return text.replace("\\", "\\\\")


def _argument(text: str) -> str:
    """One argument of Exec: quoted, and with % doubled because %f and the like are placeholders."""
    return '"' + re.sub(r'(["`$\\])', r"\\\1", text).replace("%", "%%") + '"'


def _chosen_config() -> Path | None:
    """The config of PARLENS_CONFIG, which a menu doesn't know."""
    found = find_config_file() if env("CONFIG") else None
    return found.resolve() if found else None


def _service_command(*service_args: str) -> list[str]:
    # The desktop doesn't read .bashrc, where tools like nvm add the folder of `codex` or `claude`,
    # so the shortcut keeps the PATH of the terminal it was made in.
    command = ["env", f"PATH={os.environ.get('PATH') or os.defpath}"]
    if config := _chosen_config():
        command.append(f"PARLENS_CONFIG={config}")
    return [*command, sys.executable, "-m", "parlens", "service", *service_args]


def desktop_entry(comment: str, *service_args: str) -> str:
    command = _service_command(*service_args)
    return "\n".join([
        "[Desktop Entry]",
        "Type=Application",
        "Name=Parlens",
        f"Comment={comment}",
        "Exec=" + _value(" ".join(_argument(a) for a in command)),
        "Icon=" + _value(str(ICON)),
        "Terminal=false",
        "Categories=Development;",
        "",
    ])


def _in_store_app() -> bool:
    from .winlink import in_store_app

    return in_store_app()


def _menu_name() -> str:
    return {"win32": "Start menu", "darwin": "Applications folder"}.get(sys.platform, "application menu")


def menu_to_offer() -> str | None:
    """The menu `parlens init` offers to add Parlens to; None where a shortcut can't work or has no use."""
    if sys.platform == "win32":
        return None if _in_store_app() else _menu_name()
    if sys.platform.startswith("linux"):
        has_desktop = os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        return _menu_name() if has_desktop else None
    return _menu_name() if sys.platform == "darwin" else None


def _write_windows(path: Path) -> None:
    from .service import _pythonw
    from .winlink import write_link

    config = _chosen_config()
    arguments = ["-m", "parlens", "service", "start", "--open", "--notify", *(["--config", str(config)] if config else [])]
    write_link(path, _pythonw(), subprocess.list2cmdline(arguments), ICON.with_suffix(".ico"), COMMENT)


def _is_our_app(path: Path) -> bool:
    try:
        return plistlib.loads((path / "Contents" / "Info.plist").read_bytes()).get("CFBundleIdentifier") == MAC_APP_ID
    except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
        return False


def _write_macos(path: Path) -> None:
    """An app of our own around the command: it is made on this computer, so macOS runs it unsigned."""
    contents = path / "Contents"
    for folder in ("MacOS", "Resources"):
        (contents / folder).mkdir(parents=True, exist_ok=True)
    (contents / "Info.plist").write_bytes(plistlib.dumps({
        "CFBundleIdentifier": MAC_APP_ID,
        "CFBundleName": "Parlens",
        "CFBundlePackageType": "APPL",
        "CFBundleExecutable": "Parlens",
        "CFBundleIconFile": "parlens.icns",
        "CFBundleShortVersionString": __version__,
        "LSUIElement": True,  # not in the Dock: it only starts the service and ends
        # Without this an Apple silicon Mac may ask to install Rosetta to run a script.
        "LSArchitecturePriority": ["arm64", "x86_64"],
    }))
    shutil.copyfile(ICON.with_suffix(".icns"), contents / "Resources" / "parlens.icns")
    program = contents / "MacOS" / "Parlens"
    command = shlex.join(_service_command("start", "--open", "--notify"))
    program.write_text(f"#!/bin/sh\nexec {command}\n", encoding="utf-8", newline="\n")
    program.chmod(0o755)


def _write_linux(path: Path) -> None:
    path.write_text(desktop_entry(COMMENT, "start", "--open", "--notify"), encoding="utf-8", newline="\n")


def shortcut_command(remove: bool = False) -> int:
    write = {"win32": _write_windows, "darwin": _write_macos}.get(sys.platform)
    if write is None and sys.platform.startswith("linux"):
        write = _write_linux
    if write is None:
        print("`parlens shortcut` doesn't know this system. Here, use: parlens service start --open")
        return 1
    path = _entry_path()
    if sys.platform == "darwin" and path.exists() and not _is_our_app(path):
        print(f"{path} is another app, so it stays as it is.")
        return 1
    if remove:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        else:
            print(f"There is no Parlens shortcut at {path}")
            return 0
        print(f"Removed {path}")
        return 0
    if sys.platform == "win32" and _in_store_app():
        print(
            "This runs inside a Microsoft Store app (such as the Store's Python), and Windows hides what those add to "
            "the Start menu. Use a Python from python.org or uv, or start Parlens with: parlens service start --open"
        )
        return 1
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        write(path)
    except OSError as e:
        print(f"The shortcut could not be written: {path} ({e})")
        return 1
    print(f"Parlens is now in your {_menu_name()}: it starts the service and opens the viewer.")
    print(f"File: {path}")
    finds = "" if sys.platform == "win32" else ", or if it no longer finds codex or claude"
    print(f"Run `parlens shortcut` again if you move Parlens{finds}. To remove it: parlens shortcut --remove")
    return 0
