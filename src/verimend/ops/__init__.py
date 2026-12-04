"""Operation support for the nightly service (docs/design.md section 7, M4).

- ``runlock``: the one lock every DB-writing CLI entry takes, so a timer run,
  a ``systemctl start`` and a manual ``publish`` never overlap.
- ``liveness``: whether the process that registered a ``running`` crawl_run is
  still alive, derived at read time and never written back.
"""

from verimend.ops.liveness import (
    ALIVE,
    DEAD,
    NOT_APPLICABLE,
    UNKNOWN,
    ProcessIdentity,
    current_identity,
    liveness,
)
from verimend.ops.runlock import LockBusy, lock_path, run_lock

__all__ = [
    "ALIVE",
    "DEAD",
    "NOT_APPLICABLE",
    "UNKNOWN",
    "LockBusy",
    "ProcessIdentity",
    "current_identity",
    "liveness",
    "lock_path",
    "run_lock",
]
