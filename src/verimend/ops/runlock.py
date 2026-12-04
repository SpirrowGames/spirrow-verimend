"""The run lock: one DB-writing run at a time, whichever way it was started.

The lock file is derived from the database, never configured on its own:
``lock_path(db) == db.resolve().parent / "verimend.lock"``. Two processes
that write the same database therefore contend for the same lock even when
their working directories differ or one names the database by a relative
path (tests/test_runlock.py::test_lock_path_is_the_same_for_relative_and_absolute_db_paths).

The lock is advisory and non-blocking: ``fcntl.flock(LOCK_EX | LOCK_NB)`` on
POSIX, ``msvcrt.locking(LK_NBLCK)`` on Windows (development only). It is held
for the life of the open file descriptor, so a process that dies -- including
one killed by systemd's ``TimeoutStartSec`` -- releases it when the kernel
closes its descriptors. A second taker gets ``LockBusy`` at once
(tests/test_runlock.py::test_a_second_taker_gets_lockbusy).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

LOCK_NAME = "verimend.lock"


class LockBusy(RuntimeError):
    """Another process holds the run lock."""

    def __init__(self, path: Path) -> None:
        super().__init__(f"the run lock {path} is held by another process")
        self.path = path


def lock_path(db_path: Path | str) -> Path:
    """The lock file for ``db_path``: next to the resolved database file."""
    return Path(db_path).resolve().parent / LOCK_NAME


if os.name == "nt":  # pragma: no cover - exercised on the Windows development host
    import msvcrt

    def _acquire(fd: int) -> bool:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _release(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _acquire(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def _release(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


@contextmanager
def run_lock(db_path: Path | str) -> Iterator[Path]:
    """Hold the run lock of ``db_path`` for the block. Raises ``LockBusy`` if it is taken.

    The database's directory is created if needed, so the lock can be taken
    before the first migration runs.
    """
    path = lock_path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o640)
    try:
        if not _acquire(fd):
            raise LockBusy(path)
        try:
            yield path
        finally:
            _release(fd)
    finally:
        os.close(fd)
