"""What needs a person's attention, judged over the whole run history (M4 (c2), ``GET /attention``).

Spec: thread T-verimend-m4-nightly-operation, msg-500 (the judgement table),
msg-502 (episodes, ``closed_since``), msg-504 / msg-506 (``stuck`` and ``stale``
are notices, not episodes). The reader is Magickit's やること board: it reads
this once per render and copies it into cards; every judgement is made here,
over every row of ``crawl_run``, with no window and no paging
(tests/test_attention.py::test_ten_thousand_runs_answer_within_the_bound).

Which runs are judged
---------------------

A run is *finished* when its status is ``succeeded`` / ``failed`` / ``partial``,
or when it is ``abandoned`` (``running`` and liveness ``dead``). A ``running``
run that is ``alive`` or ``unknown`` is in progress and takes part in no
judgement (tests/test_attention.py::test_a_run_in_progress_takes_part_in_no_judgement).
A row with any other status is skipped the same way
(tests/test_attention.py::test_a_row_with_an_unknown_status_is_skipped).

One run, one reason: ``positive`` / ``negative`` / ``unknown``
---------------------------------------------------------------

``judge_run`` applies the table of msg-500. Where this code is stricter than
the table it only ever turns a ``negative`` into ``unknown``, never the other
way, so an unknown is never read as "did not happen":

- ``findings_only`` / ``too_many_prs`` are judged from ``stats.mend`` (the base
  data), so a run with ``escalation_mode=off`` can still confirm a negative.
  A negative needs a mend record that is complete: no ``config_error`` /
  ``aborted`` / ``failed`` (msg-500), and also no unpublished repository and a
  run that neither ``failed`` nor was abandoned, since publish writes
  ``findings_only`` and may not have run
  (tests/test_attention.py::test_mend_negatives_need_a_complete_mend_record).
- ``escalation_error`` / ``escalation_missing`` are judged only on a run whose
  recorded ``escalation_mode`` is ``file``; ``off`` and a run from before the
  mode was recorded (``unrecorded``) are ``unknown``, and the current setting
  is never applied to the past
  (tests/test_attention.py::test_unrecorded_runs_are_not_judged_by_the_current_setting).
  An abandoned run is ``unknown`` for both: escalation runs only after a run
  finishes, so its missing record is the ``abandoned`` reason itself
  (tests/test_attention.py::test_an_abandoned_run_is_not_judged_for_its_escalation_record).

- ``precision_gate`` (M4 (g), msg-800 Obj-27-2) is judged only from the run's
  own ``stats.precision_gate``: ``below`` / ``inconclusive`` are positive,
  ``pass`` negative. A run without the key -- a manual ``verimend run`` without
  ``--precision-gate``, any run from before the gate, and every run after G3
  removed ``verimend run`` -- is ``unknown``: it neither opens nor closes an
  episode (tests/test_attention.py::test_an_ungated_run_opens_no_episode and
  ::test_an_ungated_run_does_not_close_an_open_episode). A record whose
  ``outcome`` is anything else is ``unknown`` too. Nothing writes the key any
  more (T-verimend-simple-llm-patrol G3); the reason stays so the records already
  in a database keep their episodes until its retirement is decided.

Episodes
--------

Per reason, the finished runs are walked oldest first. A ``positive`` opens an
episode (or extends the open one); ``unknown`` never closes it, only counts
into ``unknown_after``; a ``negative`` closes it
(tests/test_attention.py::test_an_unknown_run_never_closes_an_episode).
``episode_id`` is ``<reason>:<start_run_id>``. Every open episode is returned,
however old; a closed one only when ``closed_at >= closed_since``
(tests/test_attention.py::test_closed_since_is_inclusive).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verimend.ops.liveness import ALIVE, DEAD, STATUS_RUNNING, UNKNOWN, ProcessIdentity, liveness

Liveness = Callable[[str, "ProcessIdentity | None"], str]

POSITIVE = "positive"
NEGATIVE = "negative"
UNDETERMINED = "unknown"

REASON_RUN_STATUS = "run_status"
REASON_ABANDONED = "abandoned"
REASON_FINDINGS_ONLY = "findings_only"
REASON_TOO_MANY_PRS = "too_many_prs"
REASON_ESCALATION_ERROR = "escalation_error"
REASON_ESCALATION_MISSING = "escalation_missing"
REASON_PRECISION_GATE = "precision_gate"
REASONS = (
    REASON_RUN_STATUS,
    REASON_ABANDONED,
    REASON_FINDINGS_ONLY,
    REASON_TOO_MANY_PRS,
    REASON_ESCALATION_ERROR,
    REASON_ESCALATION_MISSING,
    REASON_PRECISION_GATE,
)

FINISHED_STATUSES = ("succeeded", "failed", "partial")
MODE_UNRECORDED = "unrecorded"


@dataclass(frozen=True)
class Run:
    id: int
    status: str
    liveness: str
    started_at: str
    finished_at: str | None
    stats: dict[str, Any] | None

    @property
    def abandoned(self) -> bool:
        return self.status == STATUS_RUNNING and self.liveness == DEAD

    @property
    def finished(self) -> bool:
        return self.status in FINISHED_STATUSES or self.abandoned

    @property
    def escalation_mode(self) -> str:
        mode = (self.stats or {}).get("escalation_mode")
        return mode if mode in ("off", "file") else MODE_UNRECORDED


def parse_stats(text: str | None) -> dict[str, Any] | None:
    try:
        stats = json.loads(text) if text else None
    except ValueError:
        return None
    return stats if isinstance(stats, dict) else None


def _mend(run: Run) -> dict[str, Any] | None:
    mend = (run.stats or {}).get("mend")
    return mend if isinstance(mend, dict) else None


def _findings(mend: dict[str, Any]) -> int:
    found = mend.get("findings_only")
    return sum(len(ids) for ids in found.values() if isinstance(ids, list)) if isinstance(found, dict) else 0


def _drafts(mend: dict[str, Any] | None) -> int:
    """Repositories with a PR draft, as ``mender.escalation.pr_drafts`` counts them; a malformed record counts 0."""
    prs = (mend or {}).get("prs")
    if not isinstance(prs, dict):
        return 0
    return sum(1 for record in prs.values() if isinstance(record, dict) and record.get("applied"))


def _mend_complete(run: Run, mend: dict[str, Any] | None) -> bool:
    """A mend record a negative may rest on (module docstring)."""
    if mend is None or run.abandoned or run.status == "failed":
        return False
    if mend.get("config_error") or mend.get("aborted") or mend.get("failed"):
        return False
    prs = mend.get("prs", {})
    if not isinstance(prs, dict) or not isinstance(mend.get("findings_only", {}), dict):
        return False  # a malformed record proves no negative
    return not any(
        "publish_error" in pr or "label_error" in pr or pr.get("reason") == "no_base_commit"
        for pr in prs.values()
        if isinstance(pr, dict)
    )


def _max_prs(run: Run) -> int | None:
    value = (run.stats or {}).get("escalation_max_prs")
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _escalation_record(run: Run) -> dict[str, Any] | None:
    record = (run.stats or {}).get("escalation")
    return record if isinstance(record, dict) else None


def judge_run(run: Run) -> dict[str, str]:
    """One finished run against every reason (the table of msg-500; see the module docstring)."""
    out: dict[str, str] = {}

    if run.abandoned:
        out[REASON_RUN_STATUS] = UNDETERMINED
    elif run.status in ("failed", "partial"):
        out[REASON_RUN_STATUS] = POSITIVE
    else:
        out[REASON_RUN_STATUS] = NEGATIVE

    out[REASON_ABANDONED] = POSITIVE if run.abandoned else NEGATIVE

    mend = _mend(run)
    complete = _mend_complete(run, mend)
    if mend is not None and _findings(mend) > 0:
        out[REASON_FINDINGS_ONLY] = POSITIVE
    else:
        out[REASON_FINDINGS_ONLY] = NEGATIVE if complete else UNDETERMINED

    threshold = _max_prs(run)
    drafts = _drafts(mend)
    if threshold is not None and drafts > threshold:
        out[REASON_TOO_MANY_PRS] = POSITIVE
    elif not complete:
        out[REASON_TOO_MANY_PRS] = UNDETERMINED
    elif drafts == 0 or threshold is not None:
        out[REASON_TOO_MANY_PRS] = NEGATIVE
    else:
        out[REASON_TOO_MANY_PRS] = UNDETERMINED

    if run.escalation_mode != "file" or run.abandoned:
        out[REASON_ESCALATION_ERROR] = out[REASON_ESCALATION_MISSING] = UNDETERMINED
    else:
        record = _escalation_record(run)
        out[REASON_ESCALATION_MISSING] = NEGATIVE if record is not None else POSITIVE
        if record is None:
            out[REASON_ESCALATION_ERROR] = UNDETERMINED
        else:
            out[REASON_ESCALATION_ERROR] = POSITIVE if record.get("error") else NEGATIVE

    gate = (run.stats or {}).get("precision_gate")
    outcome = gate.get("outcome") if isinstance(gate, dict) else None
    if outcome in ("below", "inconclusive"):
        out[REASON_PRECISION_GATE] = POSITIVE
    elif outcome == "pass":
        out[REASON_PRECISION_GATE] = NEGATIVE
    else:
        out[REASON_PRECISION_GATE] = UNDETERMINED
    return out


def run_attention(run: Run) -> dict[str, Any]:
    """The per-run ``attention`` of ``GET /runs/...``: the reasons this run is positive for.

    A run in progress is not judged yet: ``needed`` is false and ``reasons`` empty
    (tests/test_attention.py::test_per_run_attention).
    """
    if not run.finished:
        return {"needed": False, "reasons": []}
    reasons = [reason for reason, verdict in judge_run(run).items() if verdict == POSITIVE]
    return {"needed": bool(reasons), "reasons": reasons}


def _card_counts(run: Run) -> dict[str, Any]:
    """What a card shows of its last positive run. File names only, never a host path."""
    mend = _mend(run) or {}
    record = _escalation_record(run) or {}
    path = record.get("path")
    return {
        "run_id": run.id,
        "status": REASON_ABANDONED if run.abandoned else run.status,
        "findings_only": _findings(mend),
        "pr_drafts": _drafts(mend),
        "escalation_file": Path(path).name if isinstance(path, str) and path else None,
    }


def parse_time(text: str | None) -> datetime | None:
    """An ISO 8601 time; a stored time without an offset is UTC (``collector.run._now`` writes UTC)."""
    if not text:
        return None
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def episodes(runs: Iterable[Run]) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Every episode of every reason over ``runs`` (finished runs, oldest first), and each reason's state.

    The state is msg-500's: the newest determinable judgement, ``unknown`` when none.
    """
    finished = [run for run in runs if run.finished]
    out: list[dict[str, Any]] = []
    state: dict[str, dict[str, Any]] = {}
    judged = [(run, judge_run(run)) for run in finished]
    for reason in REASONS:
        current: dict[str, Any] | None = None
        last: tuple[str, int] | None = None
        for run, verdicts in judged:
            verdict = verdicts[reason]
            if verdict == POSITIVE:
                if current is None:
                    current = {
                        "reason": reason,
                        "episode_id": f"{reason}:{run.id}",
                        "start_run_id": run.id,
                        "closed_by_run_id": None,
                        "closed_at": None,
                    }
                current["last_positive_run_id"] = run.id
                current["unknown_after"] = 0
                current["last_positive"] = _card_counts(run)
                last = (POSITIVE, run.id)
            elif verdict == NEGATIVE:
                if current is not None:
                    current["closed_by_run_id"] = run.id
                    current["closed_at"] = run.finished_at or run.started_at
                    out.append(current)
                    current = None
                last = (NEGATIVE, run.id)
            elif current is not None:
                current["unknown_after"] += 1
        if current is not None:
            out.append(current)
        state[reason] = {
            "state": last[0] if last else UNDETERMINED,
            "confirmed_negative_run_id": last[1] if last and last[0] == NEGATIVE else None,
            "open_episode_id": current["episode_id"] if current is not None else None,
        }
    return out, state


def _elapsed_h(since: datetime | None, now: datetime) -> float | None:
    """Unrounded hours since ``since``; thresholds compare against this, never the rounded display value
    (pinned by tests/test_attention.py::test_stuck_threshold_compares_unrounded_duration and
    ::test_stale_threshold_compares_unrounded_duration)."""
    return None if since is None else (now - since).total_seconds() / 3600


def _display_h(hours: float | None) -> float | None:
    return None if hours is None else round(hours, 2)


def read_runs(conn: sqlite3.Connection, judge: Liveness = liveness) -> list[Run]:
    """Every crawl_run, oldest first, with its liveness derived now."""
    has_process = (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'crawl_run_process'").fetchone()
        is not None
    )
    if has_process:
        rows = conn.execute(
            """
            SELECT r.id, r.status, r.started_at, r.finished_at, r.stats_json,
                   p.run_id AS p_run, p.boot_id, p.pid, p.pid_starttime
            FROM crawl_run AS r LEFT JOIN crawl_run_process AS p ON p.run_id = r.id
            ORDER BY r.id
            """
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, status, started_at, finished_at, stats_json, NULL AS p_run, NULL AS boot_id, NULL AS pid, "
            "NULL AS pid_starttime FROM crawl_run ORDER BY id"
        ).fetchall()
    runs = []
    for row in rows:
        identity = None if row["p_run"] is None else ProcessIdentity(row["boot_id"], row["pid"], row["pid_starttime"])
        runs.append(
            Run(
                id=row["id"],
                status=row["status"],
                liveness=judge(row["status"], identity),
                started_at=row["started_at"],
                finished_at=row["finished_at"],
                stats=parse_stats(row["stats_json"]),
            )
        )
    return runs


def attention(
    runs: list[Run],
    *,
    now: datetime,
    stuck_after_h: float,
    stale_after_h: float | None,
    closed_since: datetime | None,
) -> dict[str, Any]:
    """The body of ``GET /attention`` (msg-500 / 502 / 504 / 506)."""
    found, state = episodes(runs)
    open_ = [e for e in found if e["closed_by_run_id"] is None]
    closed = [
        e
        for e in found
        if e["closed_by_run_id"] is not None
        and (closed_since is None or (parse_time(e["closed_at"]) or now) >= closed_since)
    ]
    # stuck: running, liveness unknown *now*, started more than the threshold ago. How long it has been
    # unknown is not recorded, so it is neither a condition nor shown (msg-506).
    stuck = []
    for run in runs:
        if run.status != STATUS_RUNNING or run.liveness != UNKNOWN:
            continue
        hours = _elapsed_h(parse_time(run.started_at), now)
        if hours is not None and hours > stuck_after_h:
            stuck.append({"run_id": run.id, "started_at": run.started_at, "hours_since_start": _display_h(hours)})
    # stale: the newest start of any run (msg-502, Obj-17-4); an abandoned run has no finished_at.
    starts = [(parse_time(run.started_at), run.started_at) for run in runs]
    starts = [s for s in starts if s[0] is not None]
    newest = max(starts, default=None, key=lambda s: s[0])
    hours_since = _elapsed_h(newest[0], now) if newest else None
    stale = {
        "enabled": stale_after_h is not None,
        "threshold_h": stale_after_h,
        "last_started_at": newest[1] if newest else None,
        "hours_since": _display_h(hours_since),
        "exceeded": stale_after_h is not None and (hours_since is None or hours_since > stale_after_h),
    }
    return {
        "generated_at": now.isoformat(),
        "runs": len(runs),
        "finished_runs": sum(1 for run in runs if run.finished),
        "in_progress_runs": sum(1 for run in runs if not run.finished and run.liveness in (ALIVE, UNKNOWN)),
        "reasons": state,
        "episodes": {"open": open_, "closed": closed},
        "stuck": {"threshold_h": stuck_after_h, "runs": stuck},
        "stale": stale,
    }
