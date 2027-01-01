"""A word on the desktop when a long run has ended, or an agent asks the user something.

It names the agent and the room or the folder, and never says what the agent wrote: others may look at the
screen, and the text could come from a project. `notify_after_s` in the config: how long is long, 0 for never.
Only a server that somebody uses has it (run_mcp_server, run_service); nothing ever depends on it.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable

from .config import BridgeConfig

log = logging.getLogger("parlens.notify")
_one_at_a_time = threading.Lock()


def duration(seconds: float) -> str:
    whole = round(seconds)
    return f"{whole} s" if whole < 60 else f"{whole // 60} min"


def done_text(names: list[str], where: str, seconds: float, failed: bool) -> tuple[str, str]:
    who = " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))
    return f"{who} {'has' if len(names) == 1 else 'have'} {'failed' if failed else 'finished'}", f"{where}, {duration(seconds)}"


def question_text(name: str, where: str) -> tuple[str, str]:
    return f"{name} asks you something", where


def _show(title: str, text: str) -> None:
    from .notice import show_toast

    def run() -> None:
        try:
            with _one_at_a_time:
                show_toast(title, text)
        except Exception as e:  # no desktop, an old system, a program that hangs
            log.info("no message on the desktop: %s", e)

    threading.Thread(target=run, name="parlens-notice", daemon=True).start()


def done_notice(config: BridgeConfig, show: Callable[[str, str], None] = _show) -> Callable[..., None]:
    """For AgyRunner.on_done and RoomManager.on_done. `seconds` None: say it however long it took."""
    def tell(title: str, text: str, seconds: float | None = None) -> None:
        if config.notify_after_s > 0 and (seconds is None or seconds >= config.notify_after_s):
            show(title, text)

    return tell
