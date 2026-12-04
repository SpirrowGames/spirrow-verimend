"""Is the process that registered a ``running`` crawl_run still alive?

Derived when the run is read, never written back: ``crawl_run.status`` keeps
what the run itself last wrote. ``start_run`` records the registering
process's identity ``(boot_id, pid, pid_starttime)`` in ``crawl_run_process``
in the same transaction as the crawl_run INSERT; ``liveness`` compares it with
the host as it is now.

The decision table, first matching row wins (msg-396, with the non-Linux row
moved ahead of the ``/proc`` reads, as the naysayer's advisory on it asked). Each row is pinned
by one test in tests/test_liveness.py:

====  ==========================================================  ===========
 #    condition                                                   liveness
====  ==========================================================  ===========
 1    ``status`` is not ``running``                               ``n/a``
 2    any identity value is missing (a run registered before      ``unknown``
      migration 0005, or a value unreadable at registration)
 3    the platform is not Linux                                   ``unknown``
 4    ``boot_id`` cannot be read (any ``OSError``)                ``unknown``
 5    ``boot_id`` differs from the current one                    ``dead``
 6    ``/proc/<pid>/stat`` is ``ENOENT``                          ``dead``
 7    ``/proc/<pid>/stat`` fails otherwise, or does not parse     ``unknown``
 8    ``starttime`` differs                                       ``dead``
 9    the state is ``Z`` (zombie) or ``X`` (dead)                 ``dead``
 10   otherwise                                                   ``alive``
====  ==========================================================  ===========

``unknown`` is never treated as ``dead``: only ``dead`` makes the status API
call a ``running`` run ``abandoned``.

Row 6 relies on the API and the run sharing one user (``verimend``,
deploy/README.md): ``/proc`` mounted with ``hidepid`` hides only other users'
processes, so the run's own ``stat`` cannot vanish for that reason.

``/proc/<pid>/stat`` is read once and both the state (field 3) and the start
time (field 22) come from that one read. The fields are split after the
*last* ``)``, so a command name containing spaces or ``)`` cannot shift them
(tests/test_liveness.py::test_parse_stat_survives_parentheses_and_spaces_in_comm).
"""

from __future__ import annotations

import errno
import os
import sys
from dataclasses import dataclass
from pathlib import Path

ALIVE = "alive"
DEAD = "dead"
UNKNOWN = "unknown"
NOT_APPLICABLE = "n/a"

STATUS_RUNNING = "running"
PROC = Path("/proc")
_DEAD_STATES = frozenset({"Z", "X"})


@dataclass(frozen=True)
class ProcessIdentity:
    """What identifies one process across PID reuse and reboots. ``None`` = not known."""

    boot_id: str | None
    pid: int | None
    pid_starttime: int | None

    @property
    def complete(self) -> bool:
        return None not in (self.boot_id, self.pid, self.pid_starttime)


class _StatUnparsable(ValueError):
    pass


def parse_stat(text: str) -> tuple[str, int]:
    """``(state, starttime)`` from the text of ``/proc/<pid>/stat``.

    Field 2 (``comm``) is parenthesised and may itself contain spaces and
    ``)``; everything after the last ``)`` is fields 3 onwards.
    """
    end = text.rfind(")")
    if end < 0:
        raise _StatUnparsable("no ')' in stat")
    rest = text[end + 1 :].split()
    # rest[0] is field 3 (state); field 22 (starttime) is rest[19].
    if len(rest) < 20:
        raise _StatUnparsable(f"stat has {len(rest) + 2} fields, need 22")
    try:
        return rest[0], int(rest[19])
    except ValueError as exc:
        raise _StatUnparsable(str(exc)) from exc


def _read_boot_id(proc_root: Path) -> str:
    return (proc_root / "sys" / "kernel" / "random" / "boot_id").read_text(encoding="ascii").strip()


def current_identity(*, proc_root: Path = PROC, platform: str | None = None) -> ProcessIdentity:
    """The identity of this process. A value that cannot be read is ``None`` (never an error)."""
    pid = os.getpid()
    if (platform or sys.platform) != "linux":
        return ProcessIdentity(None, pid, None)
    try:
        boot_id: str | None = _read_boot_id(proc_root) or None
    except OSError:
        boot_id = None
    try:
        _, starttime = parse_stat((proc_root / str(pid) / "stat").read_text(encoding="utf-8", errors="replace"))
        pid_starttime: int | None = starttime
    except (OSError, ValueError):
        pid_starttime = None
    return ProcessIdentity(boot_id, pid, pid_starttime)


def liveness(
    status: str,
    identity: ProcessIdentity | None,
    *,
    proc_root: Path = PROC,
    platform: str | None = None,
) -> str:
    """Apply the decision table in the module docstring. ``identity`` ``None`` = no row recorded."""
    if status != STATUS_RUNNING:
        return NOT_APPLICABLE
    if identity is None or not identity.complete:
        return UNKNOWN
    if (platform or sys.platform) != "linux":
        return UNKNOWN
    try:
        boot_id = _read_boot_id(proc_root)
    except OSError:
        return UNKNOWN
    if boot_id != identity.boot_id:
        return DEAD
    try:
        text = (proc_root / str(identity.pid) / "stat").read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return DEAD
    except OSError as exc:
        return DEAD if exc.errno == errno.ENOENT else UNKNOWN
    try:
        state, starttime = parse_stat(text)
    except _StatUnparsable:
        return UNKNOWN
    if starttime != identity.pid_starttime:
        return DEAD
    if state in _DEAD_STATES:
        return DEAD
    return ALIVE
