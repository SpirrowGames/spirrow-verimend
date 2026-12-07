"""Read a crawl_run for the status API (``GET /runs/latest``, ``GET /runs/{id}``).

Read-only by construction: the database is opened with SQLite's
``mode=ro`` URI, so the API can neither create the file nor write to it
(tests/test_status_api.py::test_status_api_does_not_create_a_missing_database).

``status`` is ``crawl_run.status`` exactly as stored. ``liveness`` is derived
(``verimend.ops.liveness``), and ``abandoned`` is true only when
``status == "running"`` and ``liveness == "dead"`` -- ``unknown`` never makes a
run abandoned (tests/test_status_api.py::test_abandoned_only_when_running_and_dead).
``escalation`` is ``stats_json.escalation`` (M4 (c1)) or ``None``
(tests/test_status_api.py::test_escalation_is_returned_whole_or_none).
``attention`` (M4 (c2)) is derived when read: the reasons this one run is
positive for under ``verimend.ops.attention.judge_run``; a run in progress is
not judged yet (tests/test_attention.py::test_per_run_attention). The judgement
over the whole history is ``GET /attention``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

from verimend.ops.attention import Liveness, Run, run_attention
from verimend.ops.liveness import DEAD, STATUS_RUNNING, ProcessIdentity, liveness


class NoDatabase(LookupError):
    """The database file does not exist yet: no run was ever recorded."""


def open_readonly(db_path: Path | str) -> sqlite3.Connection:
    path = Path(db_path).resolve()
    if not path.is_file():
        raise NoDatabase(str(path))
    conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def summarize(stats: Any) -> Any:
    """A bounded summary of ``stats_json``: scalars kept, containers below the second level counted.

    Top-level sections stay dicts; inside them a scalar is kept and a list or
    dict is replaced by its length. The full stats stay in the database.
    """
    if not isinstance(stats, dict):
        return None

    def shallow(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: (len(v) if isinstance(v, (dict, list)) else v) for k, v in value.items()}
        if isinstance(value, list):
            return len(value)
        return value

    return {key: shallow(value) for key, value in stats.items()}


def _has_process_table(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'crawl_run_process'").fetchone()
    return row is not None


# SQLite INTEGER is signed 64-bit; binding a Python int outside it raises OverflowError.
SQLITE_INT_MIN = -(2**63)
SQLITE_INT_MAX = 2**63 - 1


def read_run(conn: sqlite3.Connection, run_id: int | None, judge: Liveness = liveness) -> dict[str, Any] | None:
    """The run ``run_id`` (``None`` = the latest), or ``None`` when there is no such run.

    An id outside SQLite's signed 64-bit range cannot name a row, so it is ``None``
    (HTTP 404) without being bound to the query
    (tests/test_status_api.py::test_an_id_outside_sqlite_integer_range_is_404).
    """
    if run_id is not None and not SQLITE_INT_MIN <= run_id <= SQLITE_INT_MAX:
        return None
    if run_id is None:
        row = conn.execute("SELECT * FROM crawl_run ORDER BY id DESC LIMIT 1").fetchone()
    else:
        row = conn.execute("SELECT * FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
    if row is None:
        return None
    identity: ProcessIdentity | None = None
    if _has_process_table(conn):  # a database not yet migrated to 0005 has no identities at all
        proc = conn.execute(
            "SELECT boot_id, pid, pid_starttime FROM crawl_run_process WHERE run_id = ?", (row["id"],)
        ).fetchone()
        if proc is not None:
            identity = ProcessIdentity(proc["boot_id"], proc["pid"], proc["pid_starttime"])
    alive = judge(row["status"], identity)
    try:
        stats = json.loads(row["stats_json"]) if row["stats_json"] else None
    except ValueError:
        stats = None
    return {
        "id": row["id"],
        "status": row["status"],
        "liveness": alive,
        "abandoned": row["status"] == STATUS_RUNNING and alive == DEAD,
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "process": None
        if identity is None
        else {"boot_id": identity.boot_id, "pid": identity.pid, "pid_starttime": identity.pid_starttime},
        "stats_summary": summarize(stats),
        "escalation": escalation(stats),
        "attention": run_attention(
            Run(row["id"], row["status"], alive, row["started_at"], row["finished_at"],
                stats if isinstance(stats, dict) else None)
        ),
    }


def escalation(stats: Any) -> dict[str, Any] | None:
    """``stats.escalation`` as recorded (M4 (c1)), or ``None`` when the run has none (``VERIMEND_ESCALATE=off``).

    Returned whole, unlike ``stats_summary``: it is four small fields, and the
    reasons are what a caller such as ``get_reconciliation_status`` needs to read.
    """
    if not isinstance(stats, dict) or not isinstance(stats.get("escalation"), dict):
        return None
    record = stats["escalation"]
    return {key: record.get(key) for key in ("needed", "reasons", "path", "error")}
