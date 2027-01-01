"""Messages on the desktop: an error at a start that nobody watches in a terminal, and a word about
long runs that have ended (notify.py)."""

from __future__ import annotations

import html
import os
import shutil
import subprocess
import sys

from .shortcut import ICON

NAME = "Parlens"
# The names are in the environment: this text never changes, so nothing in them can run. Windows shows a
# message only for a program it knows, by the id in the registry; the second one is PowerShell's own. Who
# has turned off the messages of Parlens gets none from PowerShell either.
_TOAST = """
$m = [Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime]
$k = [Windows.UI.Notifications.ToastNotifier, Windows.UI.Notifications, ContentType = WindowsRuntime]
$x = $m::GetTemplateContent(5)
$t = $x.GetElementsByTagName('text')
[void]$t.Item(0).AppendChild($x.CreateTextNode($env:PARLENS_TITLE))
[void]$t.Item(1).AppendChild($x.CreateTextNode($env:PARLENS_TEXT))
foreach ($id in 'Parlens', '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe') {
    $n = $m::CreateToastNotifier($id)
    try { [void]$k.GetProperty('Setting').GetValue($n, $null) } catch { continue }  # an id that Windows doesn't know
    $n.Show([Windows.UI.Notifications.ToastNotification, Windows.UI.Notifications, ContentType = WindowsRuntime]::new($x))
    break
}
"""


def _register_name() -> None:
    """Name and picture for the messages on Windows."""
    import winreg

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, rf"Software\Classes\AppUserModelId\{NAME}") as key:
        for name, value in (("DisplayName", NAME), ("IconUri", str(ICON.with_suffix(".png")))):
            winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)


def show_toast(title: str, text: str) -> None:
    """A short message that goes away by itself. Waits until it is shown; raises if that isn't possible."""
    title, text = (" ".join("".join(c if c.isprintable() else " " for c in part).split())[:150] for part in (title, text))
    options = {"stdin": subprocess.DEVNULL, "capture_output": True, "timeout": 20, "check": True}
    if sys.platform == "win32":
        try:
            _register_name()
        except OSError:  # not allowed on this computer: PowerShell's own name is left
            pass
        windows = os.environ.get("SystemRoot") or r"C:\Windows"
        program = os.path.join(windows, "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        subprocess.run(
            [program, "-NoProfile", "-NonInteractive", "-Command", _TOAST], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            env={**os.environ, "PARLENS_TITLE": title, "PARLENS_TEXT": text}, cwd=windows, **options,
        )
    elif sys.platform == "darwin":
        script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        subprocess.run(["/usr/bin/osascript", "-e", script, "--", title, text], **options)
    elif sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        if program := shutil.which("notify-send"):
            subprocess.run([program, "--app-name=Parlens", f"--icon={ICON}", "--", title, html.escape(text, quote=False)], **options)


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
