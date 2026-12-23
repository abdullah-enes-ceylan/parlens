"""A lock shared by all Parlens processes that write to the same log folder.

The system releases it when its holder exits or crashes, so it can never be left behind. The
lock file itself stays; only the lock on it matters.
"""

from __future__ import annotations

import errno
import os
import random
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_WAIT_S = 2.0
_BUSY = {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK}

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
else:
    import fcntl

    def _try_lock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def file_lock(path: Path) -> Iterator[bool]:
    """Hold the lock at `path`. Yields False if it could not be taken: another process kept it
    for LOCK_WAIT_S, or the file system has no locks. The caller decides what to do then."""
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        yield False
        return
    locked = False
    try:
        deadline = time.monotonic() + LOCK_WAIT_S
        while True:
            try:
                _try_lock(fd)
                locked = True
                break
            except OSError as e:
                if e.errno not in _BUSY or time.monotonic() >= deadline:
                    break
                time.sleep(random.uniform(0.001, 0.01))
        yield locked
    finally:
        try:
            if locked:
                _unlock(fd)
        except OSError:
            pass  # closing the file releases it too
        finally:
            os.close(fd)
