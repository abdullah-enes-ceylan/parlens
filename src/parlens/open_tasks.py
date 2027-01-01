"""Background tasks whose result nobody has fetched: an agent that started one may forget to ask for it.

So a line below the next answer of any tool says once that the task has ended. Only tasks that were
given out to the app count, not its ordinary calls. One Parlens process can serve several
conversations of an app and can't tell them apart: hence "if you started it".
"""

from __future__ import annotations

import threading
from collections import Counter
from contextlib import contextmanager
from typing import Iterator

from .backends import AGENT_NAMES
from .runner import AgyRunner

ENDED = {"DONE": "has finished", "ERROR": "has failed", "CANCELLED": "was stopped"}


class OpenTasks:
    def __init__(self, runner: AgyRunner) -> None:
        self.runner = runner
        self._lock = threading.Lock()
        self._open: dict[str, None] = {}  # the ids, in the order of their start
        self._waiting: Counter[str] = Counter()  # job id -> how many calls wait for its result right now

    def started(self, job_id: str) -> None:
        with self._lock:
            self._open[job_id] = None

    def closed(self, job_id: str) -> None:
        """The app has the result, or stopped the task itself."""
        with self._lock:
            self._open.pop(job_id, None)

    @contextmanager
    def waiting(self, job_id: str) -> Iterator[None]:
        """Meanwhile nothing is said about it: the result is on its way."""
        with self._lock:
            self._waiting[job_id] += 1
        try:
            yield
        finally:
            with self._lock:
                self._waiting[job_id] -= 1
                if not self._waiting[job_id]:
                    del self._waiting[job_id]

    def note(self) -> str:
        """What to say about the tasks that have ended, each one once; empty if there is nothing."""
        with self._lock:
            ended = []
            for job_id in [j for j in self._open if j not in self._waiting]:
                agent, state = self.runner.how_it_ended(job_id) or ("", "GONE")  # results are not kept forever
                if state == "RUNNING":
                    continue
                if state in ENDED:
                    ended.append(f"{AGENT_NAMES[agent]} {ENDED[state]}, job_id={job_id}")
                del self._open[job_id]
        if not ended:
            return ""
        return f"[bridge] Background task: {'; '.join(ended)}. If you started it, get the result with ask_agy_result."
