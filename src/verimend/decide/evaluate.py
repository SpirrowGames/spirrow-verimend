"""Join Verimend's ``decision`` rows to Lexora's ``decisions.db`` for offline evaluation (T06 DoD 8).

Lexora's schema is pinned at ``3e19e9052c0a29ecc94115afdcc3264fa8555586``
(``src/lexora/decide/log.py``; the test fixture is a verbatim copy). Lexora
writes one **answering row** per call (``shadow_of IS NULL``; its
``decision_id`` is the one Verimend stores). Under Lexora's ``active`` mode
(production ``/v1/decide``: ``primary: jev, mode: active``, msg-351) that row
is the provider's own answer and carries its ``provider_error`` and token
counts. Under ``shadow`` mode the answering row is ``provider = 'null'`` and the
provider being evaluated wrote a **shadow row** whose ``shadow_of`` is that
answering row's ``decision_id``; a shadow row with ``provider_error`` set is a
failed call (``answers_json = '{}'``) and is counted apart, never read as an
answer. Both rows are read, and kept apart: a cost or an error is counted once
per Lexora row, never once per Verimend row (a 判定 2 call has one Verimend row
per verdict of its group, all with the same ``decision_id``) -- pinned by
``tests/test_decide_evaluate.py::test_a_group_call_is_counted_once_however_many_rows_it_wrote``
and ``::test_measure_counts_calls_rows_and_lexora_apart``.

``measure_run`` is the observe-run report of thread T-verimend-decide-observe
(msg-357 / msg-359): the calls Verimend made (``stats.mend.decide.calls``), the
rows it stored, and the Lexora rows they match -- matched local -> Lexora by
``decision_id`` only. Lexora rows cannot be attributed to a Verimend run (no
correlation id crosses the wire), so the Lexora -> local direction gives
**candidates** only: Verimend-policy answering rows inside the run's time
window whose id no local row holds (another run's id in the same window is one,
``tests/test_decide_evaluate.py::test_the_run_filter_keeps_other_runs_out``).
The call counts are reported only for a run whose every pass was counted
(``stats.mend.decide.calls_complete``): a run with rows written before its
counters reports ``calls_status = "partial"`` and no attempts or reconciliation,
``tests/test_decide_evaluate.py::test_partial_counts_are_not_reported_as_the_run_total``.

Read-only on both databases: Lexora's file is opened ``mode=ro`` on its own connection.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verimend.decide.lexora import POLICY_DRIFT, POLICY_PATCH_RISK
from verimend.decide.routing import OUT_EXEMPT, STAGE_DRIFT, STAGE_PATCH_RISK

CHUNK = 500  # well under SQLite's bound-parameter limit
STAGES = (STAGE_DRIFT, STAGE_PATCH_RISK)
POLICY_STAGE = {POLICY_DRIFT: STAGE_DRIFT, POLICY_PATCH_RISK: STAGE_PATCH_RISK}


@dataclass(frozen=True)
class JoinedDecision:
    verdict_id: int
    stage: str
    mode: str
    outcome: str
    decision_id: str
    answered_by: str
    answer_error: str | None
    shadow_id: str | None
    shadow_provider: str | None
    answers_json: str | None
    provider_error: str | None

    @property
    def shadow_failed(self) -> bool:
        return self.shadow_id is not None and self.provider_error is not None


@dataclass(frozen=True)
class LexoraRow:
    decision_id: str
    policy: str
    provider: str
    answers_json: str
    timestamp: str
    provider_error: str | None
    provider_input_tokens: int | None
    provider_output_tokens: int | None
    shadow_of: str | None


_LEXORA_COLUMNS = (
    "decision_id, policy, provider, answers_json, timestamp, provider_error,"
    " provider_input_tokens, provider_output_tokens, shadow_of"
)


def _local_rows(conn: sqlite3.Connection, run_id: int | None) -> list[tuple]:
    """``(verdict_id, stage, mode, outcome, decision_id)``; a run's rows via ``verdict -> claim.run_id``."""
    if run_id is None:
        return conn.execute(
            "SELECT verdict_id, stage, mode, outcome, decision_id FROM decision ORDER BY id"
        ).fetchall()
    return conn.execute(
        """
        SELECT d.verdict_id, d.stage, d.mode, d.outcome, d.decision_id
        FROM decision AS d JOIN verdict AS v ON v.id = d.verdict_id JOIN claim AS c ON c.id = v.claim_id
        WHERE c.run_id = ? ORDER BY d.id
        """,
        (run_id,),
    ).fetchall()


def _open_ro(lexora_db: Path | str) -> sqlite3.Connection:
    return sqlite3.connect(Path(lexora_db).resolve().as_uri() + "?mode=ro", uri=True)


def _lexora_rows(lexora: sqlite3.Connection, ids: list[str]) -> tuple[dict[str, LexoraRow], dict[str, list[LexoraRow]]]:
    """The answering rows of ``ids`` and their shadow rows (by ``shadow_of``)."""
    answering: dict[str, LexoraRow] = {}
    shadows: dict[str, list[LexoraRow]] = {}
    for i in range(0, len(ids), CHUNK):
        part = ids[i : i + CHUNK]
        marks = ",".join("?" * len(part))
        for row in lexora.execute(
            f"SELECT {_LEXORA_COLUMNS} FROM decisions WHERE shadow_of IS NULL AND decision_id IN ({marks})", part
        ):
            answering[row[0]] = LexoraRow(*row)
        for row in lexora.execute(
            f"SELECT {_LEXORA_COLUMNS} FROM decisions WHERE shadow_of IN ({marks}) ORDER BY decision_id", part
        ):
            shadows.setdefault(row[8], []).append(LexoraRow(*row))
    return answering, shadows


def joined_decisions(
    conn: sqlite3.Connection, lexora_db: Path | str, run_id: int | None = None
) -> list[JoinedDecision]:
    """Every Verimend decision that reached Lexora, with its shadow rows (one row per shadow, or none).

    The join is ``answering.decision_id = decision.decision_id AND answering.shadow_of IS NULL``
    and ``shadow.shadow_of = decision.decision_id``. ``run_id`` keeps one run's rows.
    """
    ours = [row for row in _local_rows(conn, run_id) if row[4] is not None]
    ids = sorted({row[4] for row in ours})
    lexora = _open_ro(lexora_db)
    try:
        answering, shadows = _lexora_rows(lexora, ids)
    finally:
        lexora.close()
    out: list[JoinedDecision] = []
    for verdict_id, stage, mode, outcome, decision_id in ours:
        answer = answering.get(decision_id)
        if answer is None:
            continue
        head = (verdict_id, stage, mode, outcome, decision_id, answer.provider, answer.provider_error)
        rows = shadows.get(decision_id)
        if not rows:
            out.append(JoinedDecision(*head, None, None, None, None))
        for shadow in rows or ():
            out.append(
                JoinedDecision(*head, shadow.decision_id, shadow.provider, shadow.answers_json, shadow.provider_error)
            )
    return out


# ------------------------------------------------------------- run measurement


@dataclass
class Tokens:
    """Token counts over Lexora rows, each row once. ``rows`` counts rows with both counts set."""

    rows: int = 0
    missing: int = 0  # rows with no token count (null provider, failed call, ...)
    input_total: int = 0
    output_total: int = 0
    input_max: int = 0
    output_max: int = 0
    input_mean: float | None = None
    output_mean: float | None = None

    @classmethod
    def of(cls, rows: list[LexoraRow]) -> "Tokens":
        counted = [r for r in rows if r.provider_input_tokens is not None and r.provider_output_tokens is not None]
        t = cls(rows=len(counted), missing=len(rows) - len(counted))
        if counted:
            ins = [r.provider_input_tokens for r in counted]
            outs = [r.provider_output_tokens for r in counted]
            t.input_total, t.output_total = sum(ins), sum(outs)
            t.input_max, t.output_max = max(ins), max(outs)
            t.input_mean, t.output_mean = t.input_total / len(ins), t.output_total / len(outs)
        return t


@dataclass
class StageMeasure:
    # (a) the calls Verimend counted at the call boundary; None if the run has no record of them
    attempts: int | None = None
    no_id: int | None = None
    # (b) the run's local rows
    rows: int = 0
    outcomes: dict[str, int] = field(default_factory=dict)
    exempt_rows: int = 0
    null_id_rows: int = 0  # incl. exempt rows; not a call count (a 判定 2 failure is one null row per verdict)
    distinct_ids: int = 0
    # attempts == distinct_ids + no_id; None when (a) is missing
    calls_reconcile: bool | None = None
    # (c) Lexora, local -> Lexora by decision_id only
    lexora_matched: int = 0
    lexora_missing: list[str] = field(default_factory=list)
    answered_by: dict[str, int] = field(default_factory=dict)
    answer_errors: dict[str, int] = field(default_factory=dict)
    answer_tokens: Tokens = field(default_factory=Tokens)
    shadow_rows: int = 0
    shadow_errors: dict[str, int] = field(default_factory=dict)
    shadow_tokens: Tokens = field(default_factory=Tokens)
    # Lexora -> local: not attributable to the run, so candidates only
    unmatched_candidates: list[str] = field(default_factory=list)


@dataclass
class RunMeasure:
    run_id: int
    started_at: str
    finished_at: str | None
    window_end: str  # finished_at, or the time of measuring for a run that has not finished
    calls_recorded: bool  # True only when calls_status == "complete"
    stages: dict[str, StageMeasure]
    # "complete": every pass of the run was counted; "partial": some rows predate
    # the counters, so the total is not the run's and is not reported; "absent": no counters
    calls_status: str = "absent"


def _parse_time(value: str) -> datetime | None:
    try:
        t = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return t if t.tzinfo is not None else t.replace(tzinfo=timezone.utc)


def _error_kind(error: str) -> str:
    return error.split(":", 1)[0]


def candidate_rows(lexora_db: Path | str) -> list[tuple[str, str, str]]:
    """``(decision_id, policy, timestamp)`` of every Verimend-policy answering row -- the candidate scan.

    Only these three columns are read (no answer payloads), and ``main`` reads them once
    for all the runs it reports. The time window is applied in Python, not in SQL:
    Lexora's ``timestamp`` is TEXT and its offsets need not be spelled alike
    (``Z`` / ``+00:00``), so each is parsed before it is compared -- a ``Z`` row in the
    window is a candidate, ``tests/test_decide_evaluate.py::test_measure_counts_calls_rows_and_lexora_apart``.
    """
    lexora = _open_ro(lexora_db)
    try:
        return lexora.execute(
            "SELECT decision_id, policy, timestamp FROM decisions WHERE shadow_of IS NULL AND policy IN (?, ?)",
            (POLICY_DRIFT, POLICY_PATCH_RISK),
        ).fetchall()
    finally:
        lexora.close()


def measure_run(
    conn: sqlite3.Connection,
    lexora_db: Path | str,
    run_id: int,
    *,
    now: datetime | None = None,
    candidates: list[tuple[str, str, str]] | None = None,
) -> RunMeasure:
    """The observe-run report for one run (thread T-verimend-decide-observe msg-357 / msg-359).

    ``candidates`` is a ``candidate_rows`` scan to reuse across runs; read here when not given.
    """
    started_at, finished_at, stats_json = conn.execute(
        "SELECT started_at, finished_at, stats_json FROM crawl_run WHERE id = ?", (run_id,)
    ).fetchone()
    decide = json.loads(stats_json or "{}").get("mend", {}).get("decide", {})
    calls = decide.get("calls")
    if calls is None:
        calls_status = "absent"
    elif decide.get("calls_complete") is True:
        calls_status = "complete"
    else:
        calls, calls_status = None, "partial"
    stages = {stage: StageMeasure() for stage in STAGES}
    local = _local_rows(conn, run_id)
    ids_by_stage: dict[str, set[str]] = {stage: set() for stage in STAGES}
    outcomes: dict[str, Counter] = {stage: Counter() for stage in STAGES}
    for _verdict, stage, _mode, outcome, decision_id in local:
        m = stages.setdefault(stage, StageMeasure())
        m.rows += 1
        outcomes.setdefault(stage, Counter())[outcome] += 1
        if outcome == OUT_EXEMPT:
            m.exempt_rows += 1
        if decision_id is None:
            m.null_id_rows += 1
        else:
            ids_by_stage.setdefault(stage, set()).add(decision_id)
    all_ids = sorted(set().union(*ids_by_stage.values()))
    window_end = finished_at or (now or datetime.now(timezone.utc)).isoformat(timespec="seconds")
    lexora = _open_ro(lexora_db)
    try:
        answering, shadows = _lexora_rows(lexora, all_ids)
    finally:
        lexora.close()
    window = candidate_rows(lexora_db) if candidates is None else candidates
    for stage, m in stages.items():
        m.outcomes = dict(sorted(outcomes.get(stage, Counter()).items()))
        ids = sorted(ids_by_stage.get(stage, set()))
        m.distinct_ids = len(ids)
        if calls is not None:
            counted = calls.get(stage, {})
            m.attempts, m.no_id = counted.get("attempts", 0), counted.get("no_id", 0)
            m.calls_reconcile = m.attempts == m.distinct_ids + m.no_id
        found = [answering[i] for i in ids if i in answering]
        m.lexora_matched = len(found)
        m.lexora_missing = [i for i in ids if i not in answering]
        m.answered_by = dict(sorted(Counter(r.provider for r in found).items()))
        m.answer_errors = dict(sorted(Counter(_error_kind(r.provider_error) for r in found if r.provider_error).items()))
        m.answer_tokens = Tokens.of(found)
        shadow = [s for i in ids for s in shadows.get(i, ())]
        m.shadow_rows = len(shadow)
        m.shadow_errors = dict(sorted(Counter(_error_kind(r.provider_error) for r in shadow if r.provider_error).items()))
        m.shadow_tokens = Tokens.of(shadow)
    start, end = _parse_time(started_at), _parse_time(window_end)
    if start is not None and end is not None:
        known = set(all_ids)
        for decision_id, policy, timestamp in window:
            at = _parse_time(timestamp)
            if at is not None and start <= at <= end and decision_id not in known:
                stages[POLICY_STAGE[policy]].unmatched_candidates.append(decision_id)
        for m in stages.values():
            m.unmatched_candidates.sort()
    return RunMeasure(run_id, started_at, finished_at, window_end, calls_status == "complete", stages, calls_status)


def main(argv: list[str] | None = None) -> int:
    """``python -m verimend.decide.evaluate <verimend db> <lexora decisions.db> <run id>...``: JSON per run."""
    parser = argparse.ArgumentParser(prog="python -m verimend.decide.evaluate", description=__doc__.split("\n")[0])
    parser.add_argument("verimend_db", type=Path)
    parser.add_argument("lexora_db", type=Path)
    parser.add_argument("run_ids", type=int, nargs="+")
    args = parser.parse_args(argv)
    conn = _open_ro(args.verimend_db)
    try:
        scan = candidate_rows(args.lexora_db)  # once for every run reported
        report: list[dict[str, Any]] = [
            asdict(measure_run(conn, args.lexora_db, run, candidates=scan)) for run in args.run_ids
        ]
    finally:
        conn.close()
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
