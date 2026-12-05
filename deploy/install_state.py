"""Prepare /var/lib/spirrow-verimend so the deploy runner can lock the run lock.

Run as root, from a checkout that ``verimend`` cannot write (never from inside
the state directory):

    sudo /usr/bin/python3 -I deploy/install_state.py [STATE_DIR OWNER GROUP]

Defaults: ``/var/lib/spirrow-verimend verimend verimend-lock``. Standard
library only: ``-I`` imports nothing from the venv or the working directory.

What it sets (the human ruling of msg-431, T-verimend-m4-nightly-operation):

- STATE_DIR      OWNER:GROUP 0710 -- the group may pass, not list
- verimend.lock  OWNER:GROUP 0640 -- the group may open it and flock it
- verimend.sqlite3, -wal, -shm  0600 (owner unchanged) -- the group cannot read the DB

It never replaces, renames or deletes anything: the lock keeps its inode, so a
run that holds it keeps excluding the deploy runner
(tests/test_install_state.py::test_rerun_while_a_run_holds_the_lock_keeps_inode_and_exclusion).

Two stages:

1. Required creation and checks. The state directory is created with
   ``mkdir(dir_fd=parent)`` only if it is missing (``EEXIST`` from a
   concurrent creation is fine), and the lock with ``O_CREAT|O_EXCL`` mode
   0600 only if it is missing. The parent is reached from ``/`` one
   component at a time with ``O_NOFOLLOW`` (no symlink on the path is
   followed; every ancestor is root-owned and not writable by others unless
   sticky, the parent not writable by others at all). Every path is then
   opened with ``O_NOFOLLOW`` relative to the already-open directory
   descriptor and checked with
   ``fstat``: a regular file with one link (a directory for STATE_DIR). The
   attributes of anything that already existed are not changed in this stage.
2. Changes through descriptors only (``fchown`` / ``fchmod``), after every
   check passed. No path is used, so a path swapped after stage 1 (for a
   symlink to an outside file) does not redirect a change
   (tests/test_install_state.py::test_swapping_paths_between_stages_changes_no_outside_file).

If any check fails it exits 1. Existing inodes keep their owner and mode
(tests/test_install_state.py::test_a_bad_lock_changes_no_existing_inode);
what stage 1 created is left in place and is not removed -- removing the lock
could split the exclusion again. Such a leftover lock is root-owned 0600, so
the deploy runner cannot open it and the deploy stops before it switches
anything; fix the cause and run again, and stage 2 applies to the same inode
(tests/test_install_state.py::test_a_failed_run_leaves_the_new_lock_and_a_rerun_reuses_it).
"""

from __future__ import annotations

import grp
import os
import pwd
import stat
import sys
from collections.abc import Callable
from pathlib import Path

DEFAULT_STATE_DIR = "/var/lib/spirrow-verimend"
DEFAULT_OWNER = "verimend"
DEFAULT_GROUP = "verimend-lock"

LOCK_NAME = "verimend.lock"  # src/verimend/ops/runlock.py LOCK_NAME
DB_NAMES = ("verimend.sqlite3", "verimend.sqlite3-wal", "verimend.sqlite3-shm")

DIR_MODE = 0o710
LOCK_MODE = 0o640
DB_MODE = 0o600

_OPEN_EXISTING = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class StateError(RuntimeError):
    """A check failed; existing inodes were not changed."""


_DIR_NOFOLLOW = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _open_parent(state_dir: Path) -> int:
    """Open STATE_DIR's parent by walking down from ``/`` one component at a time.

    Each component is opened with ``O_NOFOLLOW`` relative to the previous
    descriptor, so no symlink anywhere on the path is followed
    (tests/test_install_state.py::test_a_symlink_in_an_ancestor_is_refused).
    Every directory on the way must be owned by root (or the invoker) and:

    - an ancestor above the parent may be writable by group/others only if it
      is sticky (``/tmp``): then nobody else can swap the entry below it, and
      that entry's own owner is checked next;
    - the parent itself must not be writable by group/others at all, sticky
      or not, since STATE_DIR is created in it
      (tests/test_install_state.py::test_a_writable_ancestor_is_refused).
    """
    parts = state_dir.parent.parts  # state_dir is absolute; parts[0] is the root
    fd = os.open(parts[0], _DIR_NOFOLLOW)
    try:
        names = parts[1:]
        _check_ancestor(fd, parts[0], last=not names)
        for i, name in enumerate(names):
            try:
                child = os.open(name, _DIR_NOFOLLOW, dir_fd=fd)
            except OSError as exc:  # a symlink gives ELOOP or ENOTDIR
                raise StateError(f"{name}: not a plain directory on the path ({exc.strerror})") from exc
            os.close(fd)
            fd = child
            _check_ancestor(fd, name, last=i == len(names) - 1)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _check_ancestor(fd: int, name: str, *, last: bool) -> None:
    st = os.fstat(fd)
    if st.st_uid not in (0, os.geteuid()):
        raise StateError(f"{name}: not owned by root (uid {st.st_uid})")
    writable = st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
    if writable and (last or not st.st_mode & stat.S_ISVTX):
        raise StateError(f"{name}: writable by group or others")


def _open_state_dir(parent_fd: int, name: str) -> int:
    try:
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    except FileExistsError:
        pass  # existing, or created concurrently: the checked open below decides
    try:
        fd = os.open(name, _DIR_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:  # a symlink gives ELOOP or ENOTDIR
        raise StateError(f"{name}: not a plain directory ({exc.strerror})") from exc
    if not stat.S_ISDIR(os.fstat(fd).st_mode):
        os.close(fd)
        raise StateError(f"{name}: not a directory")
    return fd


def _open_file(dir_fd: int, name: str, *, create: bool) -> int | None:
    try:
        return os.open(name, _OPEN_EXISTING, dir_fd=dir_fd)
    except FileNotFoundError:
        if not create:
            return None
    except OSError as exc:
        raise StateError(f"{name}: cannot open without following links ({exc.strerror})") from exc
    try:
        return os.open(name, os.O_RDONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dir_fd)
    except FileExistsError:
        return _open_file(dir_fd, name, create=False)  # created concurrently: open and check it
    except OSError as exc:
        raise StateError(f"{name}: cannot create ({exc.strerror})") from exc


def _check_regular(fd: int, name: str) -> None:
    st = os.fstat(fd)
    if not stat.S_ISREG(st.st_mode):
        raise StateError(f"{name}: not a regular file")
    if st.st_nlink != 1:
        raise StateError(f"{name}: has {st.st_nlink} links; a hard link is refused")


def prepare(
    state_dir: Path | str,
    uid: int,
    gid: int,
    *,
    between_stages: Callable[[], None] | None = None,
) -> None:
    """Prepare ``state_dir``. Raises ``StateError`` when a check fails.

    ``between_stages`` is a test hook run after every check and before any
    change.
    """
    state_dir = Path(os.path.abspath(state_dir))
    fds: list[int] = []
    try:
        parent_fd = _open_parent(state_dir)
        fds.append(parent_fd)
        dir_fd = _open_state_dir(parent_fd, state_dir.name)
        fds.append(dir_fd)
        lock_fd = _open_file(dir_fd, LOCK_NAME, create=True)
        assert lock_fd is not None
        fds.append(lock_fd)
        _check_regular(lock_fd, LOCK_NAME)
        db_fds = []
        for name in DB_NAMES:
            fd = _open_file(dir_fd, name, create=False)
            if fd is None:
                continue
            fds.append(fd)
            _check_regular(fd, name)
            db_fds.append(fd)

        if between_stages is not None:
            between_stages()

        os.fchown(dir_fd, uid, gid)
        os.fchmod(dir_fd, DIR_MODE)
        os.fchown(lock_fd, uid, gid)
        os.fchmod(lock_fd, LOCK_MODE)
        for fd in db_fds:
            os.fchmod(fd, DB_MODE)
    finally:
        for fd in reversed(fds):
            os.close(fd)


def main(argv: list[str]) -> int:
    if len(argv) not in (0, 3):
        print("usage: install_state.py [STATE_DIR OWNER GROUP]", file=sys.stderr)
        return 2
    state_dir, owner, group = argv or [DEFAULT_STATE_DIR, DEFAULT_OWNER, DEFAULT_GROUP]
    try:
        uid = pwd.getpwnam(owner).pw_uid
        gid = grp.getgrnam(group).gr_gid
    except KeyError as exc:
        print(f"install_state: unknown user or group: {exc}", file=sys.stderr)
        return 2
    try:
        prepare(state_dir, uid, gid)
    except (StateError, OSError) as exc:
        print(f"install_state: {exc}", file=sys.stderr)
        return 1
    print(f"install_state: {state_dir} ready ({owner}:{group})")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
