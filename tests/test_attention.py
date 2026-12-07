"""M4 (c2): GET /attention and the per-run ``attention`` (verimend.ops.attention).

Spec: T-verimend-m4-nightly-operation msg-500 / 502 / 504 / 506.
"""

from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from extractor_fakes import FakeClient, session
from fastapi.testclient import TestClient

from verimend import pipeline as pipeline_module
from verimend.app import create_app
from verimend.collector.run import Checkout
from verimend.db import connection, migrate
from verimend.ops.attention import (
    NEGATIVE,
    POSITIVE,
    UNDETERMINED,
    Run,
    attention,
    judge_run,
    read_runs,
    run_attention,
)
from verimend.ops.liveness import ALIVE, DEAD, NOT_APPLICABLE, UNKNOWN
from verimend.ops.status import open_readonly
from verimend.pipeline import run_pipeline
from verimend.settings import Settings
from verimend.targets import parse_targets

NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
FILE = {"escalation_mode": "file", "escalation_max_prs": 3}
OFF = {"escalation_mode": "off", "escalation_max_prs": 3}
CLEAN_MEND = {"drafted": 0, "failed": [], "prs": {}}
OK_RECORD = {"needed": False, "reasons": [], "path": None, "error": None}


def _at(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def _run(run_id=1, status="succeeded", stats=None, live=NOT_APPLICABLE, started=10.0, finished=9.0) -> Run:
    return Run(run_id, status, live, _at(started), None if finished is None else _at(finished), stats)


def _prs(n: int) -> dict:
    return {f"o/r{i}": {"applied": [i], "skipped": []} for i in range(n)}


def _quiet(**extra) -> dict:
    return {**FILE, "mend": dict(CLEAN_MEND), "escalation": dict(OK_RECORD), **extra}


def _attention(runs, *, stuck=6.0, stale=None, since=None) -> dict:
    return attention(runs, now=NOW, stuck_after_h=stuck, stale_after_h=stale, closed_since=since)


# --- one run, one reason: every cell of msg-500's table ----------------------------------------------------


@pytest.mark.parametrize(
    "run, expected",
    [
        (_run(status="failed", stats=_quiet()), POSITIVE),
        (_run(status="partial", stats=_quiet()), POSITIVE),
        (_run(status="succeeded", stats=_quiet()), NEGATIVE),
        (_run(status="running", live=DEAD, stats=_quiet(), finished=None), UNDETERMINED),
    ],
)
def test_run_status_cells(run: Run, expected: str) -> None:
    assert judge_run(run)["run_status"] == expected


@pytest.mark.parametrize(
    "run, expected",
    [
        (_run(status="running", live=DEAD, stats=None, finished=None), POSITIVE),
        (_run(status="succeeded", stats=None), NEGATIVE),
        (_run(status="failed", stats=None), NEGATIVE),
    ],
)
def test_abandoned_cells(run: Run, expected: str) -> None:
    assert judge_run(run)["abandoned"] == expected


@pytest.mark.parametrize(
    "mend, expected",
    [
        ({**CLEAN_MEND, "findings_only": {"o/a": [1, 2]}}, POSITIVE),
        ({**CLEAN_MEND, "aborted": {"x": 1}, "findings_only": {"o/a": [1]}}, POSITIVE),  # found is found
        (CLEAN_MEND, NEGATIVE),
        ({**CLEAN_MEND, "findings_only": {"o/a": []}}, NEGATIVE),
        (None, UNDETERMINED),
        ({**CLEAN_MEND, "config_error": {"status": 401}}, UNDETERMINED),
        ({**CLEAN_MEND, "aborted": {"x": 1}}, UNDETERMINED),
        ({**CLEAN_MEND, "failed": [{"verdict": 1}]}, UNDETERMINED),
    ],
)
def test_findings_only_cells(mend, expected: str) -> None:
    stats = {**OFF, **({} if mend is None else {"mend": mend})}  # judged from stats.mend, even with mode off
    assert judge_run(_run(stats=stats))["findings_only"] == expected


@pytest.mark.parametrize(
    "meta, mend, expected",
    [
        (OFF, {**CLEAN_MEND, "prs": _prs(4)}, POSITIVE),
        (OFF, {**CLEAN_MEND, "aborted": {"x": 1}, "prs": _prs(4)}, POSITIVE),
        (OFF, {**CLEAN_MEND, "prs": _prs(3)}, NEGATIVE),
        ({}, CLEAN_MEND, NEGATIVE),  # no draft: negative even without a recorded threshold
        ({}, {**CLEAN_MEND, "prs": _prs(1)}, UNDETERMINED),  # drafts, no threshold recorded
        (OFF, None, UNDETERMINED),
        (OFF, {**CLEAN_MEND, "aborted": {"x": 1}, "prs": _prs(1)}, UNDETERMINED),
    ],
)
def test_too_many_prs_cells(meta, mend, expected: str) -> None:
    stats = {**meta, **({} if mend is None else {"mend": mend})}
    assert judge_run(_run(stats=stats))["too_many_prs"] == expected


@pytest.mark.parametrize(
    "stats, error, missing",
    [
        ({**FILE, "escalation": {**OK_RECORD, "error": "OSError"}}, POSITIVE, NEGATIVE),
        ({**FILE, "escalation": {"needed": True, "reasons": ["escalation_error"], "path": None,
                                 "error": "RuntimeError"}}, POSITIVE, NEGATIVE),
        ({**FILE}, UNDETERMINED, POSITIVE),
        ({**FILE, "escalation": OK_RECORD}, NEGATIVE, NEGATIVE),
        ({**OFF}, UNDETERMINED, UNDETERMINED),
        ({}, UNDETERMINED, UNDETERMINED),  # unrecorded
    ],
)
def test_escalation_cells(stats, error: str, missing: str) -> None:
    verdicts = judge_run(_run(stats=stats))
    assert (verdicts["escalation_error"], verdicts["escalation_missing"]) == (error, missing)


def test_an_abandoned_run_is_not_judged_for_its_escalation_record() -> None:
    verdicts = judge_run(_run(status="running", live=DEAD, stats=dict(FILE), finished=None))
    assert verdicts["escalation_missing"] == verdicts["escalation_error"] == UNDETERMINED


def test_mend_negatives_need_a_complete_mend_record() -> None:
    unpublished = {**CLEAN_MEND, "prs": {"o/a": {"applied": [], "publish_error": {"stage": "push"}}}}
    for run in (
        _run(status="failed", stats={**FILE, "mend": CLEAN_MEND}),
        _run(status="running", live=DEAD, stats={**FILE, "mend": CLEAN_MEND}, finished=None),
        _run(status="partial", stats={**FILE, "mend": unpublished}),
    ):
        verdicts = judge_run(run)
        assert verdicts["findings_only"] == verdicts["too_many_prs"] == UNDETERMINED


def test_unrecorded_runs_are_not_judged_by_the_current_setting(tmp_path: Path) -> None:
    """A run from before ``escalation_mode`` was recorded stays unknown, even with VERIMEND_ESCALATE=file now."""
    db = tmp_path / "v.sqlite3"
    migrate(db)
    _insert(db, "succeeded", stats={"targets": {}})
    with TestClient(create_app(Settings(db_path=db, escalate="file"))) as client:
        body = client.get("/attention").json()
    assert body["reasons"]["escalation_missing"]["state"] == UNDETERMINED
    assert body["episodes"]["open"] == []


# --- episodes ----------------------------------------------------------------------------------------------


def _finding(n=1) -> dict:
    return _quiet(mend={**CLEAN_MEND, "findings_only": {"o/a": list(range(n))}})


def test_an_unknown_run_never_closes_an_episode() -> None:
    runs = [
        _run(1, stats=_finding(2), started=50, finished=49),
        _run(2, stats={**FILE, "escalation": OK_RECORD}, started=40, finished=39),  # no mend: unknown
        _run(3, stats={**FILE, "escalation": OK_RECORD}, started=30, finished=29),
    ]
    (episode,) = [e for e in _attention(runs)["episodes"]["open"] if e["reason"] == "findings_only"]
    assert episode["episode_id"] == "findings_only:1" and episode["start_run_id"] == 1
    assert episode["last_positive_run_id"] == 1 and episode["unknown_after"] == 2
    assert episode["closed_by_run_id"] is None
    assert episode["last_positive"] == {"run_id": 1, "status": "succeeded", "findings_only": 2, "pr_drafts": 0,
                                        "escalation_file": None}


def test_the_streak_start_survives_unknown_runs_and_only_a_negative_starts_a_new_episode() -> None:
    runs = [
        _run(1, stats=_finding(), started=60, finished=59),
        _run(2, stats=dict(FILE), started=50, finished=49),  # unknown
        _run(3, stats=_finding(), started=40, finished=39),
        _run(4, stats=_quiet(), started=30, finished=29),  # negative: closes
        _run(5, stats=_finding(), started=20, finished=19),
    ]
    body = _attention(runs)
    (open_,) = [e for e in body["episodes"]["open"] if e["reason"] == "findings_only"]
    (closed,) = [e for e in body["episodes"]["closed"] if e["reason"] == "findings_only"]
    assert (closed["start_run_id"], closed["last_positive_run_id"], closed["closed_by_run_id"]) == (1, 3, 4)
    assert closed["closed_at"] == _at(29)
    assert open_["episode_id"] == "findings_only:5"
    assert body["reasons"]["findings_only"]["state"] == POSITIVE


def test_an_episode_that_opened_and_closed_between_two_renders_is_returned_closed() -> None:
    """run 10 negative, run 11 positive, run 12 negative (Obj-17-3)."""
    runs = [
        _run(10, stats=_quiet(), started=30, finished=29),
        _run(11, status="partial", stats=_quiet(), started=20, finished=19),
        _run(12, stats=_quiet(), started=10, finished=9),
    ]
    body = _attention(runs, since=NOW - timedelta(days=7))
    assert [e["episode_id"] for e in body["episodes"]["closed"]] == ["run_status:11"]
    assert body["episodes"]["open"] == []
    assert body["reasons"]["run_status"] == {"state": NEGATIVE, "confirmed_negative_run_id": 12,
                                             "open_episode_id": None}


def test_closed_since_is_inclusive() -> None:
    runs = [
        _run(1, status="partial", stats=_quiet(), started=30, finished=29),
        _run(2, stats=_quiet(), started=25, finished=24),
    ]
    at_boundary = NOW - timedelta(hours=24)
    assert len(_attention(runs, since=at_boundary)["episodes"]["closed"]) == 1
    assert _attention(runs, since=at_boundary + timedelta(seconds=1))["episodes"]["closed"] == []


def test_an_open_episode_is_returned_however_old_and_whatever_closed_since() -> None:
    runs = [_run(1, status="failed", stats=_quiet(), started=24 * 400, finished=24 * 400 - 1)]
    body = _attention(runs, since=NOW - timedelta(days=1))
    assert [e["episode_id"] for e in body["episodes"]["open"]] == ["run_status:1"]


def test_a_run_in_progress_takes_part_in_no_judgement() -> None:
    runs = [
        _run(1, status="partial", stats=_quiet(), started=30, finished=29),
        _run(2, status="running", live=ALIVE, stats=_quiet(), started=1, finished=None),
        _run(3, status="running", live=UNKNOWN, stats=_quiet(), started=1, finished=None),
    ]
    body = _attention(runs)
    assert [e["episode_id"] for e in body["episodes"]["open"]] == ["run_status:1"]
    assert body["finished_runs"] == 1 and body["in_progress_runs"] == 2


def test_a_row_with_an_unknown_status_is_skipped() -> None:
    runs = [
        _run(1, status="partial", stats=_quiet(), started=30, finished=29),
        _run(2, status="mystery", stats=_quiet(), started=20, finished=19),
    ]
    body = _attention(runs)
    assert [e["episode_id"] for e in body["episodes"]["open"]] == ["run_status:1"]
    assert body["finished_runs"] == 1


def test_per_run_attention() -> None:
    assert run_attention(_run(status="running", live=ALIVE, stats=_finding(), finished=None)) == {
        "needed": False, "reasons": []}
    assert run_attention(_run(status="running", live=DEAD, stats=dict(FILE), finished=None)) == {
        "needed": True, "reasons": ["abandoned"]}
    assert run_attention(_run(status="partial", stats=_finding())) == {
        "needed": True, "reasons": ["run_status", "findings_only"]}
    assert run_attention(_run(stats=_quiet())) == {"needed": False, "reasons": []}


# --- stuck and stale: notices ------------------------------------------------------------------------------


def test_stuck_lists_only_unknown_running_runs_past_the_threshold() -> None:
    runs = [
        _run(1, status="running", live=UNKNOWN, stats=dict(FILE), started=7, finished=None),
        _run(2, status="running", live=UNKNOWN, stats=dict(FILE), started=5, finished=None),
        _run(3, status="running", live=ALIVE, stats=dict(FILE), started=9, finished=None),
    ]
    stuck = _attention(runs, stuck=6.0)["stuck"]
    assert stuck == {"threshold_h": 6.0, "runs": [{"run_id": 1, "started_at": _at(7), "hours_since_start": 7.0}]}


def test_stuck_shows_hours_since_start_never_how_long_it_was_unknown() -> None:
    """Alive for 7 hours, unknown only just now: 7 hours since start, and no unknown-duration field (msg-506)."""
    (entry,) = _attention([_run(1, status="running", live=UNKNOWN, started=7, finished=None)])["stuck"]["runs"]
    assert set(entry) == {"run_id", "started_at", "hours_since_start"} and entry["hours_since_start"] == 7.0


def test_raising_the_stuck_threshold_drops_the_run_without_an_episode_or_a_closure() -> None:
    runs = [_run(1, status="running", live=UNKNOWN, stats=dict(FILE), started=7, finished=None)]
    before, after = _attention(runs, stuck=6.0), _attention(runs, stuck=8.0)
    assert len(before["stuck"]["runs"]) == 1 and after["stuck"]["runs"] == []
    for body in (before, after):
        assert body["episodes"] == {"open": [], "closed": []}


def test_an_unknown_run_that_turns_dead_is_an_abandoned_episode() -> None:
    unknown = _attention([_run(1, status="running", live=UNKNOWN, stats=dict(FILE), started=7, finished=None)])
    dead = _attention([_run(1, status="running", live=DEAD, stats=dict(FILE), started=7, finished=None)])
    assert unknown["episodes"]["open"] == []
    assert [e["episode_id"] for e in dead["episodes"]["open"]] == ["abandoned:1"]
    assert dead["stuck"]["runs"] == []


def test_stale_is_disabled_by_default() -> None:
    stale = _attention([_run(1, stats=_quiet(), started=100)])["stale"]
    assert stale == {"enabled": False, "threshold_h": None, "last_started_at": _at(100), "hours_since": 100.0,
                     "exceeded": False}


def test_stale_with_no_run_at_all() -> None:
    stale = _attention([], stale=30.0)["stale"]
    assert stale == {"enabled": True, "threshold_h": 30.0, "last_started_at": None, "hours_since": None,
                     "exceeded": True}


def test_stale_uses_the_newest_start_so_an_abandoned_only_history_still_counts() -> None:
    runs = [_run(1, status="running", live=DEAD, stats=None, started=20, finished=None)]
    assert _attention(runs, stale=30.0)["stale"]["exceeded"] is False
    assert _attention(runs, stale=10.0)["stale"]["exceeded"] is True


ONE_SECOND_H = 1 / 3600


def test_stuck_threshold_compares_unrounded_duration() -> None:
    """6 h 1 s rounds to 6.0 for display, yet it is past a 6 h threshold; exactly 6 h is not."""
    over = [_run(1, status="running", live=UNKNOWN, started=6 + ONE_SECOND_H, finished=None)]
    (entry,) = _attention(over, stuck=6.0)["stuck"]["runs"]
    assert entry["hours_since_start"] == 6.0
    exact = [_run(1, status="running", live=UNKNOWN, started=6, finished=None)]
    assert _attention(exact, stuck=6.0)["stuck"]["runs"] == []


def test_stale_threshold_compares_unrounded_duration() -> None:
    """30 h 1 s rounds to 30.0 for display, yet it exceeds a 30 h threshold; exactly 30 h does not."""
    over = _attention([_run(1, stats=_quiet(), started=30 + ONE_SECOND_H)], stale=30.0)["stale"]
    assert over["hours_since"] == 30.0 and over["exceeded"] is True
    exact = _attention([_run(1, stats=_quiet(), started=30)], stale=30.0)["stale"]
    assert exact["exceeded"] is False


@pytest.mark.parametrize("field", ["status_stuck_after_h", "status_stale_after_h"])
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan"), 0.0, -1.0])
def test_notice_hours_reject_non_finite(field: str, value: float) -> None:
    with pytest.raises(ValueError):
        Settings(**{field: value})


@pytest.mark.parametrize("field", ["STUCK", "STALE"])
def test_notice_hours_reject_infinity_from_the_environment(field: str, monkeypatch) -> None:
    monkeypatch.setenv(f"VERIMEND_STATUS_{field}_AFTER_H", "inf")
    with pytest.raises(ValueError):
        Settings()


# --- HTTP and the pipeline ---------------------------------------------------------------------------------


def _insert(db: Path, status: str, *, stats=None, identity=("boot", 1, 2), started="2026-12-05T00:00:00+00:00",
            finished=None) -> int:
    with connection(db) as conn:
        run_id = conn.execute(
            "INSERT INTO crawl_run (started_at, finished_at, status, stats_json) VALUES (?, ?, ?, ?)",
            (started, finished, status, json.dumps(stats) if stats is not None else None),
        ).lastrowid
        if identity is not None:
            conn.execute(
                "INSERT INTO crawl_run_process (run_id, boot_id, pid, pid_starttime) VALUES (?, ?, ?, ?)",
                (run_id, *identity),
            )
    return run_id


def test_attention_on_a_missing_database_is_404_and_creates_nothing(tmp_path: Path) -> None:
    db = tmp_path / "absent" / "v.sqlite3"
    with TestClient(create_app(Settings(db_path=db))) as client:
        assert client.get("/attention").status_code == 404
    assert not db.parent.exists()


def test_attention_on_an_empty_database(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    with TestClient(create_app(Settings(db_path=db, status_stale_after_h=30.0))) as client:
        body = client.get("/attention").json()
    assert body["runs"] == 0 and body["episodes"] == {"open": [], "closed": []}
    assert body["stale"]["exceeded"] is True and body["stale"]["last_started_at"] is None


@pytest.mark.parametrize("value", ["yesterday", "2026-12-01T00:00:00"])
def test_closed_since_must_be_an_aware_time(tmp_path: Path, value: str) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    with TestClient(create_app(Settings(db_path=db))) as client:
        assert client.get("/attention", params={"closed_since": value}).status_code == 422
        assert client.get("/attention", params={"closed_since": "2026-12-01T00:00:00+00:00"}).status_code == 200


def test_a_killed_run_reads_as_abandoned(tmp_path: Path) -> None:
    """G1: SIGKILL / OOM leave the row ``running`` with no escalation; a dead process makes it abandoned."""
    db = tmp_path / "v.sqlite3"
    migrate(db)
    _insert(db, "running", stats={"targets": {}, **FILE})
    conn = open_readonly(db)
    try:
        runs = read_runs(conn, judge=lambda status, identity: DEAD if status == "running" else NOT_APPLICABLE)
    finally:
        conn.close()
    body = _attention(runs)
    assert [e["episode_id"] for e in body["episodes"]["open"]] == ["abandoned:1"]


def test_ten_thousand_runs_answer_within_the_bound(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    stats = json.dumps({"targets": {"o/a": {}}, **FILE, "mend": {**CLEAN_MEND, "findings_only": {"o/a": [1, 2]}},
                        "escalation": OK_RECORD})
    with connection(db) as conn:
        conn.executemany(
            "INSERT INTO crawl_run (started_at, finished_at, status, stats_json) VALUES (?, ?, ?, ?)",
            [("2026-01-01T00:00:00+00:00", "2026-01-01T01:00:00+00:00", "partial" if i % 7 else "succeeded", stats)
             for i in range(10_000)],
        )
    with TestClient(create_app(Settings(db_path=db))) as client:
        start = time.perf_counter()
        response = client.get("/attention", params={"closed_since": "2025-01-01T00:00:00+00:00"})
        elapsed = time.perf_counter() - start
    assert response.status_code == 200 and response.json()["runs"] == 10_000
    assert elapsed < 10.0


# pipeline: the settings recorded at start, and the escalation record when escalate itself fails


@pytest.fixture
def source(tmp_path: Path, write_repo) -> tuple[Path, str]:
    root = tmp_path / "source"
    return root, write_repo(root, {"README.md": "Listens on port 8118." + chr(10)})


def _checkout(source) -> Checkout:
    root, commit = source

    def checkout(repo: str, dest: Path) -> str:
        shutil.copytree(root, dest)
        return commit

    return checkout


def _pipeline(tmp_path, source, escalate, run_meta=FILE):
    migrate(tmp_path / "p.sqlite3")
    targets = parse_targets(
        {"version": 1, "targets": [{"repo": "o/demo", "doc_globs": ["README.md"], "extractors": {"ports": True}}]}
    ).targets
    with connection(tmp_path / "p.sqlite3") as c:
        run_pipeline(c, targets, _checkout(source), lambda: session(FakeClient(by_chunk=lambda s: "[]"))[0],
                     escalate=escalate, run_meta=run_meta)
    conn = open_readonly(tmp_path / "p.sqlite3")
    try:
        return read_runs(conn)
    finally:
        conn.close()


def test_the_pipeline_records_the_escalation_settings_at_start(tmp_path: Path, source, monkeypatch) -> None:
    seen = {}

    def spy(conn, run_id, *a, **k):
        seen["stats"] = json.loads(conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?",
                                                (run_id,)).fetchone()[0])
        return original(conn, run_id, *a, **k)

    original = pipeline_module.collect_targets
    monkeypatch.setattr(pipeline_module, "collect_targets", spy)
    (run,) = _pipeline(tmp_path, source, None)
    assert seen["stats"]["escalation_mode"] == "file" and seen["stats"]["escalation_max_prs"] == 3
    assert run.stats["escalation_mode"] == "file"


def test_an_escalation_that_raises_leaves_a_minimal_record(tmp_path: Path, source) -> None:
    def broken(conn, run_id, status):
        raise RuntimeError("escalation bug")

    (run,) = _pipeline(tmp_path, source, broken)
    assert run.stats["escalation"] == {"needed": True, "reasons": ["escalation_error"], "path": None,
                                       "error": "RuntimeError"}
    assert judge_run(run)["escalation_error"] == POSITIVE


def test_when_the_minimal_record_fails_too_the_run_is_escalation_missing(tmp_path, source, monkeypatch) -> None:
    def broken(conn, run_id, status):
        raise RuntimeError("escalation bug")

    def also_broken(*a):
        raise OSError("disk full")

    monkeypatch.setattr(pipeline_module, "_store_escalation", also_broken)
    (run,) = _pipeline(tmp_path, source, broken)
    assert "escalation" not in run.stats
    body = _attention([run])
    assert [e["episode_id"] for e in body["episodes"]["open"]] == [f"escalation_missing:{run.id}"]


def test_mode_off_never_gives_escalation_missing(tmp_path: Path, source) -> None:
    (run,) = _pipeline(tmp_path, source, None, run_meta=OFF)
    assert "escalation" not in run.stats
    assert judge_run(run)["escalation_missing"] == UNDETERMINED
