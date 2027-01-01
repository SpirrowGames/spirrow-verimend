"""T06 DoD 8: the join from Verimend's decision rows into Lexora's decisions.db (schema pinned at 3e19e90)."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from verimend.db import connection, migrate
from verimend.decide.evaluate import candidate_rows, joined_decisions, main, measure_run

SCHEMA = Path(__file__).parent / "data" / "lexora_decisions_schema.sql"


def lexora_db(path: Path, rows: list[tuple]) -> Path:
    db = sqlite3.connect(path)
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    db.executemany(
        "INSERT INTO decisions (decision_id, policy, state_hash, questions_hash, provider, answers_json,"
        " latency_ms, timestamp, provider_error, shadow_of) VALUES (?, 'verimend.drift', ?, ?, ?, ?, 1, 't', ?, ?)",
        [(i, "0" * 16, "1" * 16, p, a, e, s) for i, p, a, e, s in rows],
    )
    db.commit()
    db.close()
    return path


def test_fixture_schema_names_the_pinned_lexora_commit() -> None:
    assert "3e19e9052c0a29ecc94115afdcc3264fa8555586" in SCHEMA.read_text(encoding="utf-8")


def test_shadow_rows_join_on_shadow_of_and_failures_are_apart(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    lexora = lexora_db(
        tmp_path / "decisions.db",
        [
            ("ans-1", "null", '{"drift": {"score": 0.0}}', None, None),  # the answering row Verimend saw
            ("sh-1", "jev", '{"drift": {"score": 2.0}}', None, "ans-1"),  # the evaluated answer
            ("ans-2", "null", "{}", None, None),
            ("sh-2", "jev", "{}", "jev:timeout", "ans-2"),  # a failed shadow call
            ("ans-3", "jev", '{"x": 1}', None, None),  # no shadow mode: no shadow row
        ],
    )
    with connection(db) as conn:
        run = conn.execute(
            "INSERT INTO crawl_run (started_at, status, stats_json) VALUES ('t', 'running', '{}')"
        ).lastrowid
        claim = conn.execute(
            "INSERT INTO claim (run_id, doc_repo, doc_path, anchor_start, anchor_end, text, claim_type)"
            " VALUES (?, 'o/r', 'README.md', 1, 1, 'c', 'port')",
            (run,),
        ).lastrowid
        verdict = conn.execute(
            "INSERT INTO verdict (claim_id, result, method, evidence_json) VALUES (?, 'stale', 'llm', '{}')", (claim,)
        ).lastrowid
        for decision_id, outcome in (("ans-1", "no_signal"), ("ans-2", "no_signal"), ("ans-3", "generated"), (None, "exempt")):
            conn.execute(
                "INSERT INTO decision (verdict_id, stage, mode, decision_id, outcome, created_at)"
                " VALUES (?, 'drift', 'observe', ?, ?, 't')",
                (verdict, decision_id, outcome),
            )
        conn.commit()
        joined = joined_decisions(conn, lexora)
    by_id = {j.decision_id: j for j in joined}
    assert set(by_id) == {"ans-1", "ans-2", "ans-3"}  # a row that never reached Lexora is not joined
    assert by_id["ans-1"].answered_by == "null" and by_id["ans-1"].answers_json == '{"drift": {"score": 2.0}}'
    assert not by_id["ans-1"].shadow_failed
    assert by_id["ans-2"].shadow_failed and by_id["ans-2"].provider_error == "jev:timeout"
    assert by_id["ans-3"].shadow_id is None


# ------------------------------------------- measure_run (T-verimend-decide-observe)


def full_lexora_db(path: Path, rows: list[tuple]) -> Path:
    """Rows ``(decision_id, policy, provider, timestamp, provider_error, in_tokens, out_tokens, shadow_of)``."""
    db = sqlite3.connect(path)
    db.executescript(SCHEMA.read_text(encoding="utf-8"))
    db.executemany(
        "INSERT INTO decisions (decision_id, policy, state_hash, questions_hash, provider, answers_json, latency_ms,"
        " timestamp, provider_error, provider_input_tokens, provider_output_tokens, shadow_of)"
        " VALUES (?, ?, 's', 'q', ?, '{}', 1, ?, ?, ?, ?, ?)",
        rows,
    )
    db.commit()
    db.close()
    return path


def add_run(conn, started: str, finished: str | None, calls: dict | None) -> int:
    decide = {"mode": "observe", "skipped": {}, "calls": calls, "calls_complete": True}
    stats = {"mend": {"decide": decide}} if calls is not None else {}
    return conn.execute(
        "INSERT INTO crawl_run (started_at, finished_at, status, stats_json) VALUES (?, ?, 'ok', ?)",
        (started, finished, json.dumps(stats)),
    ).lastrowid


def add_verdict(conn, run: int) -> int:
    claim = conn.execute(
        "INSERT INTO claim (run_id, doc_repo, doc_path, anchor_start, anchor_end, text, claim_type)"
        " VALUES (?, 'o/r', 'README.md', 1, 1, 'c', 'port')",
        (run,),
    ).lastrowid
    return conn.execute(
        "INSERT INTO verdict (claim_id, result, method, evidence_json) VALUES (?, 'stale', 'llm', '{}')", (claim,)
    ).lastrowid


def add_decision(conn, verdict: int, stage: str, decision_id: str | None, outcome: str) -> None:
    conn.execute(
        "INSERT INTO decision (verdict_id, stage, mode, decision_id, outcome, created_at)"
        " VALUES (?, ?, 'observe', ?, ?, 't')",
        (verdict, stage, decision_id, outcome),
    )


D, P = "verimend.drift", "verimend.patch_risk"
T0, T1 = "2026-12-05T00:00:00+00:00", "2026-12-05T01:00:00+00:00"


@pytest.fixture
def measured(tmp_path: Path):
    db = tmp_path / "v.sqlite3"
    migrate(db)
    lexora = full_lexora_db(
        tmp_path / "decisions.db",
        [
            # active mode: the answering row is Jev's and carries tokens / errors
            ("d-1", D, "jev", "2026-12-05T00:10:00+00:00", None, 100, 10, None),
            ("d-2", D, "null", "2026-12-05T00:11:00+00:00", "jev:timeout", None, None, None),
            # one 判定 2 call for a group of two verdicts
            ("p-1", P, "jev", "2026-12-05T00:20:00+00:00", None, 300, 30, None),
            # shadow mode: the answering row is null, the shadow carries the cost
            ("d-3", D, "null", "2026-12-05T00:12:00+00:00", None, None, None, None),
            ("sh-3", D, "jev", "2026-12-05T00:12:00+00:00", None, 50, 5, "d-3"),
            # Lexora -> local candidates: in the window with no local row ...
            ("lost-1", D, "jev", "2026-12-05T00:30:00Z", None, 1, 1, None),
            # ... and rows that are not: outside the window, another policy, another run's id
            ("late", D, "jev", "2026-12-05T02:00:00+00:00", None, 1, 1, None),
            ("other", "someone.else", "jev", "2026-12-05T00:30:00+00:00", None, 1, 1, None),
            ("r2-1", D, "jev", "2026-12-05T00:40:00+00:00", None, 7, 7, None),
        ],
    )
    with connection(db) as conn:
        run = add_run(
            conn, T0, T1, {"drift": {"attempts": 5, "no_id": 1}, "patch_risk": {"attempts": 1, "no_id": 0}}
        )
        v1, v2, v3, v4, v5 = (add_verdict(conn, run) for _ in range(5))
        add_decision(conn, v1, "drift", "d-1", "generated")
        add_decision(conn, v2, "drift", "d-2", "no_signal")
        add_decision(conn, v3, "drift", "d-3", "no_signal")
        add_decision(conn, v4, "drift", None, "no_signal")  # a transport failure: no id
        add_decision(conn, v5, "drift", "d-missing", "generated")  # Lexora has no row for it
        add_decision(conn, v1, "patch_risk", "p-1", "auto")
        add_decision(conn, v2, "patch_risk", "p-1", "auto")
        add_decision(conn, add_verdict(conn, run), "drift", None, "exempt")
        other = add_run(conn, T0, T1, None)
        add_decision(conn, add_verdict(conn, other), "drift", "r2-1", "generated")
        conn.commit()
        yield conn, lexora, run, other


def test_measure_counts_calls_rows_and_lexora_apart(measured) -> None:
    conn, lexora, run, _ = measured
    m = measure_run(conn, lexora, run)
    drift = m.stages["drift"]
    assert m.calls_recorded
    assert (drift.rows, drift.exempt_rows, drift.null_id_rows, drift.distinct_ids) == (6, 1, 2, 4)
    assert drift.outcomes == {"exempt": 1, "generated": 2, "no_signal": 3}
    assert (drift.attempts, drift.no_id, drift.calls_reconcile) == (5, 1, True)  # 5 == 4 ids + 1 no id
    assert drift.lexora_matched == 3 and drift.lexora_missing == ["d-missing"]
    assert drift.answered_by == {"jev": 1, "null": 2}
    assert drift.answer_errors == {"jev": 1}
    assert (drift.answer_tokens.rows, drift.answer_tokens.missing, drift.answer_tokens.input_total) == (1, 2, 100)
    assert (drift.shadow_rows, drift.shadow_tokens.input_total, drift.shadow_tokens.output_max) == (1, 50, 5)
    # Lexora -> local: candidates only, inside the window and the Verimend policies
    assert "lost-1" in drift.unmatched_candidates
    assert "late" not in drift.unmatched_candidates and "other" not in drift.unmatched_candidates


def test_a_group_call_is_counted_once_however_many_rows_it_wrote(measured) -> None:
    conn, lexora, run, _ = measured
    patch = measure_run(conn, lexora, run).stages["patch_risk"]
    assert (patch.rows, patch.distinct_ids, patch.lexora_matched) == (2, 1, 1)
    assert (patch.answer_tokens.rows, patch.answer_tokens.input_total, patch.answer_tokens.output_total) == (1, 300, 30)
    assert patch.answer_tokens.input_mean == 300.0
    assert patch.calls_reconcile is True


def test_the_run_filter_keeps_other_runs_out(measured) -> None:
    conn, lexora, run, other = measured
    assert {j.decision_id for j in joined_decisions(conn, lexora, run)} == {"d-1", "d-2", "d-3", "p-1"}
    assert {j.decision_id for j in joined_decisions(conn, lexora, other)} == {"r2-1"}
    m = measure_run(conn, lexora, other)
    assert not m.calls_recorded and m.calls_status == "absent" and m.stages["drift"].calls_reconcile is None
    assert m.stages["drift"].answer_tokens.input_total == 7
    # the same window: an id of another run is a candidate for this one, which is why it is only a candidate
    assert "r2-1" in measure_run(conn, lexora, run).stages["drift"].unmatched_candidates


def test_active_answering_row_error_is_read(measured) -> None:
    conn, lexora, run, _ = measured
    by_id = {j.decision_id: j for j in joined_decisions(conn, lexora, run)}
    assert by_id["d-2"].answer_error == "jev:timeout" and not by_id["d-2"].shadow_failed
    assert by_id["d-3"].shadow_id == "sh-3"


def test_reconcile_fails_when_the_counts_disagree(measured) -> None:
    conn, lexora, run, _ = measured
    conn.execute(
        "UPDATE crawl_run SET stats_json = ? WHERE id = ?",
        (json.dumps({"mend": {"decide": {"calls": {"drift": {"attempts": 9, "no_id": 1}}, "calls_complete": True}}}), run),
    )
    m = measure_run(conn, lexora, run)
    assert m.stages["drift"].calls_reconcile is False
    assert (m.stages["patch_risk"].attempts, m.stages["patch_risk"].calls_reconcile) == (0, False)


def test_an_unfinished_run_closes_its_window_at_now(measured) -> None:
    from datetime import datetime, timezone

    conn, lexora, run, _ = measured
    conn.execute("UPDATE crawl_run SET finished_at = NULL WHERE id = ?", (run,))
    m = measure_run(conn, lexora, run, now=datetime(2026, 12, 5, 0, 35, tzinfo=timezone.utc))
    assert m.finished_at is None and m.window_end == "2026-12-05T00:35:00+00:00"
    assert "lost-1" in m.stages["drift"].unmatched_candidates
    assert "r2-1" not in m.stages["drift"].unmatched_candidates  # 00:40, after the window


def test_main_prints_one_report_per_run(measured, capsys) -> None:
    conn, lexora, run, other = measured
    (db,) = [row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"]
    assert main([db, str(lexora), str(run), str(other)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert [r["run_id"] for r in report] == [run, other]
    assert report[0]["stages"]["drift"]["lexora_missing"] == ["d-missing"]


@pytest.mark.parametrize("flag", [{"calls_complete": False}, {}])
def test_partial_counts_are_not_reported_as_the_run_total(measured, flag) -> None:
    """PR #20 gate: counters that began after the run's first rows are a partial count, not the run's."""
    conn, lexora, run, _ = measured
    decide = {"calls": {"drift": {"attempts": 0, "no_id": 0}, "patch_risk": {"attempts": 0, "no_id": 0}}, **flag}
    conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (json.dumps({"mend": {"decide": decide}}), run))
    m = measure_run(conn, lexora, run)
    assert m.calls_status == "partial" and not m.calls_recorded
    for stage in m.stages.values():
        assert (stage.attempts, stage.no_id, stage.calls_reconcile) == (None, None, None)
    assert m.stages["drift"].distinct_ids == 4  # the rows are still reported


def test_a_shared_candidate_scan_gives_the_same_report(measured) -> None:
    conn, lexora, run, other = measured
    scan = candidate_rows(lexora)
    for r in (run, other):
        assert measure_run(conn, lexora, r, candidates=scan) == measure_run(conn, lexora, r)
