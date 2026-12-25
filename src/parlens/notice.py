"""A message on the desktop, for a start that nobody watches in a terminal."""

from __future__ import annotations

import html
import shutil
import subprocess
import sys

from .shortcut import ICON


def show_notice(title: str, text: str) -> None:
    """Shows an error as well as this desktop can; does nothing if it can't at all."""
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, title, 0x10 | 0x10000)  # error icon, in front
        return
    if sys.platform == "darwin":
        script = "on run argv\ndisplay alert (item 1 of argv) message (item 2 of argv) as critical\nend run"
        try:
            subprocess.run(["osascript", "-e", script, title, text], stdin=subprocess.DEVNULL, capture_output=True)
        except OSError:
            pass
        return
    if not sys.platform.startswith("linux"):
        return
    for cmd in (
        ["notify-send", "--urgency=critical", "--app-name=Parlens", f"--icon={ICON}", "--", title, html.escape(text, quote=False)],
        ["zenity", "--error", "--no-markup", f"--title={title}", f"--text={text}"],
        ["kdialog", "--title", title, "--error", text],
        ["xmessage", "-center", f"{title}\n\n{text}"],
    ):
        program = shutil.which(cmd[0])
        if not program:
            continue
        try:
            done = subprocess.run([program, *cmd[1:]], stdin=subprocess.DEVNULL, capture_output=True)
        except OSError:
            continue
        if done.returncode == 0:
            return
