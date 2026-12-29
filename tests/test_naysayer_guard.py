"""The naysayer-selection guard (T-verimend-simple-llm-patrol §2 rev 9, msg-1151 / msg-1152)."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verimend.db import connection, migrate
from verimend.selection import guard
from verimend.selection.guard import (
    CALL_FAILED,
    HALTED,
    OK,
    CallOutcome,
    Halted,
    begin_batch,
    classify,
    clear_halt,
    finish_batch,
    open_halt,
    preflight,
    recover,
)

NOW = datetime(2026, 12, 30, 0, 0, tzinfo=timezone.utc)


def _status(**over) -> dict:
    """The production shape read in msg-1143 (Lexora 57727e2), all seven fields holding."""
    body = {
        "tier": "naysayer",
        "backend": "naysayer-codex",
        "primary": "codex",
        "codex": {"codex_disabled_reason": None, "quota_hold_until": None, "inflight_runs": 0},
        "mode": "codex",
        "fallback_since": None,
        "configured_mode": "codex_only",
        "refused_since": 0,
    }
    for key, value in over.items():
        if key in body["codex"]:
            body["codex"][key] = value
        else:
            body[key] = value
    return body


def _drop(body: dict, key: str) -> dict:
    body["codex"].pop(key, None)
    body.pop(key, None)
    return body


def _err(reason: str | None) -> str:
    if reason is None:
        return json.dumps({"detail": "bad gateway"})
    return json.dumps(
        {"detail": f"naysayer codex unavailable (reason={reason}); this tier has no fallback (codex_only)"}
    )


# --- preflight ---------------------------------------------------------------------------------------


def test_preflight_sends_only_when_all_seven_hold() -> None:
    assert preflight(_status()) == "ok"


@pytest.mark.parametrize(
    "body",
    [
        _drop(_status(), "inflight_runs"),
        _drop(_status(), "codex_disabled_reason"),
        _drop(_status(), "quota_hold_until"),
        _drop(_status(), "primary"),
        _drop(_status(), "mode"),
        _drop(_status(), "configured_mode"),
        _drop(_status(), "fallback_since"),
        _status(inflight_runs="0"),
        _status(inflight_runs=False),
        _status(codex_disabled_reason=0),
        {"codex": None},
        "not json",
        None,
    ],
)
def test_preflight_missing_or_mistyped_field_is_unreadable(body) -> None:
    assert preflight(body) == "status_unreadable"


@pytest.mark.parametrize(
    "over",
    [
        {"inflight_runs": 1},
        {"codex_disabled_reason": "aborted:timeout"},
        {"quota_hold_until": "2026-12-30T01:00:00+00:00"},
        {"primary": "gemini"},
        {"mode": "unavailable"},
        {"configured_mode": "fallback"},
        {"fallback_since": "2026-12-29T00:00:00+00:00"},
    ],
)
def test_preflight_value_that_does_not_hold_is_busy(over) -> None:
    assert preflight(_status(**over)) == "skipped_busy"


# --- end state ---------------------------------------------------------------------------------------


def _fail():
    raise ConnectionError("status unreachable")


OK_STATUS = lambda: _status()  # noqa: E731
DISABLED_STATUS = lambda: _status(codex_disabled_reason="failure_hold")  # noqa: E731
NO_HOLD_FIELD = lambda: _drop(_status(), "quota_hold_until")  # noqa: E731
HOLD_SET = lambda: _status(quota_hold_until="2026-12-30T01:00:00+00:00")  # noqa: E731


@pytest.mark.parametrize(
    ("outcome", "reread", "kind", "reason"),
    [
        # msg-1147 / msg-1150 / msg-1152 inputs
        (CallOutcome(30, False), OK_STATUS, HALTED, "response_lost"),
        (CallOutcome(5, False, 502, _err("quota")[:40]), OK_STATUS, HALTED, "response_lost"),
        (CallOutcome(5, True, 502, _err("failure_hold")), DISABLED_STATUS, HALTED, "lexora_disabled_after_call"),
        (CallOutcome(5, True, 502, _err(None)), OK_STATUS, HALTED, "unclassified"),
        (CallOutcome(5, True, 502, _err("auth")), OK_STATUS, HALTED, "unclassified"),
        # unrelated detail: a recognised token outside Lexora's envelope does not count (PR #58 r1 Obj 3)
        (CallOutcome(5, True, 502, json.dumps({"detail": "unexpected upstream failure (reason=quota)"})),
         OK_STATUS, HALTED, "unclassified"),
        (CallOutcome(5, True, 502, json.dumps({"detail": "proxy: " + json.loads(_err("quota"))["detail"]})),
         OK_STATUS, HALTED, "unclassified"),
        (CallOutcome(5, True, 502, json.dumps({"detail": "naysayer codex unavailable (reason=quota)"})),
         OK_STATUS, HALTED, "unclassified"),
        (CallOutcome(5, True, 429, "{}"), _fail, HALTED, "post_status_unreadable"),
        (CallOutcome(5, True, 429, "{}"), NO_HOLD_FIELD, HALTED, "post_status_unreadable"),
        (CallOutcome(5, True, 502, _err("quota")), OK_STATUS, CALL_FAILED, None),
        (CallOutcome(5, True, 502, _err("quota")), HOLD_SET, CALL_FAILED, None),
        (CallOutcome(5, True, 500, "{}"), OK_STATUS, CALL_FAILED, None),
        (CallOutcome(269, True, 200, "{}"), OK_STATUS, OK, None),
        (CallOutcome(270, True, 200, "{}"), OK_STATUS, HALTED, "over_budget"),
        (CallOutcome(271, True, 502, _err("timeout")), OK_STATUS, HALTED, "lexora_codex_timeout"),
        (CallOutcome(275, True, 200, "{}"), OK_STATUS, HALTED, "over_budget"),
        (CallOutcome(600, True, 502, _err("slot_wait_timeout")), OK_STATUS, HALTED, "over_budget"),
        (CallOutcome(900, False), OK_STATUS, HALTED, "client_timeout"),
        # the old 300 s deadline is gone (msg-1152 Adv-1)
        (CallOutcome(300, True, 200, "{}"), OK_STATUS, HALTED, "over_budget"),
        (CallOutcome(899, True, 502, _err("timeout")), OK_STATUS, HALTED, "lexora_codex_timeout"),
        (CallOutcome(900, True, 200, "{}"), OK_STATUS, HALTED, "client_timeout"),
        # a 3xx or another 2xx is not a known failure
        (CallOutcome(5, True, 204, ""), OK_STATUS, HALTED, "unclassified"),
    ],
)
def test_end_state_table(outcome, reread, kind, reason) -> None:
    end = classify(outcome, reread)
    assert (end.kind, end.halt_reason) == (kind, reason)
    assert end.halt_reason is None or end.halt_reason in guard.HALT_REASONS


def test_status_is_reread_only_for_a_known_failure() -> None:
    calls = []

    def reread():
        calls.append(1)
        return _status()

    for outcome in (CallOutcome(5, True, 200, "{}"), CallOutcome(5, True, 502, _err("auth")), CallOutcome(5, False)):
        classify(outcome, reread)
    assert calls == []
    classify(CallOutcome(5, True, 429, "{}"), reread)
    assert calls == [1]


# --- the halt record ---------------------------------------------------------------------------------


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def _pending(db: Path, batch_id: str = "b1") -> None:
    with connection(db) as conn:
        begin_batch(conn, batch_id, "o/r", ["c1", "c2", "c3"], NOW)


def test_sent_pending_is_committed_before_the_call(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        row = conn.execute("SELECT state, candidate_ids FROM naysayer_batch").fetchone()
    assert row["state"] == "sent_pending" and json.loads(row["candidate_ids"]) == ["c1", "c2", "c3"]


def test_restart_with_sent_pending_halts(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        assert recover(conn, NOW) == 1
        halt = open_halt(conn)
        batch = conn.execute("SELECT state, halt_reason FROM naysayer_batch").fetchone()
    assert halt["reason"] == "response_lost" and halt["batch_id"] == "b1"
    assert (batch["state"], batch["halt_reason"]) == ("done", "response_lost")


def test_call_failed_then_restart_does_not_halt(db: Path) -> None:
    _pending(db)
    outcome = CallOutcome(5, True, 502, _err("quota"))
    with connection(db) as conn:
        finish_batch(conn, "b1", outcome, classify(outcome, OK_STATUS), NOW)
    with connection(db) as conn:
        assert recover(conn, NOW) == 0
        assert open_halt(conn) is None
        row = conn.execute("SELECT state, outcome, elapsed_s FROM naysayer_batch").fetchone()
    assert (row["state"], row["outcome"], row["elapsed_s"]) == ("done", "call_failed", 5)


def test_a_halt_is_stored_with_the_outcome_and_blocks_the_next_batch(db: Path) -> None:
    _pending(db)
    outcome = CallOutcome(271, True, 502, _err("timeout"))
    with connection(db) as conn:
        finish_batch(conn, "b1", outcome, classify(outcome, OK_STATUS), NOW)
    with connection(db) as conn:
        assert open_halt(conn)["reason"] == "lexora_codex_timeout"


def test_begin_refuses_while_halted(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        recover(conn, NOW)
    with pytest.raises(Halted), connection(db) as conn:
        begin_batch(conn, "b2", "o/r", ["c4"], NOW)


def test_begin_refuses_with_an_unrecovered_pending_batch(db: Path) -> None:
    _pending(db)
    with pytest.raises(Halted), connection(db) as conn:
        begin_batch(conn, "b2", "o/r", ["c4"], NOW)


def test_only_a_person_lifts_a_halt(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        recover(conn, NOW)
    # a healthy status does not lift it: nothing reads the status to clear the halt
    assert preflight(_status()) == "ok"
    with connection(db) as conn:
        assert open_halt(conn) is not None
        assert clear_halt(conn, "takahito", NOW + timedelta(hours=1)) is True
        assert open_halt(conn) is None
    with connection(db) as conn:
        begin_batch(conn, "b2", "o/r", ["c4"], NOW)


# --- concurrency (PR #58 round 1, Obj 1 / Obj 2) ------------------------------------------------------


def _locker(db: Path) -> sqlite3.Connection:
    """A second connection holding SQLite's write lock, as another worker would."""
    other = sqlite3.connect(db, timeout=0, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    return other


def _no_wait(db: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db, timeout=0)
    conn.row_factory = sqlite3.Row
    return conn


def test_admission_takes_the_write_lock_before_its_checks(db: Path) -> None:
    with closing(_locker(db)) as other, closing(_no_wait(db)) as conn:
        # another worker is mid-admission: this one must not even read its checks yet
        other.execute(
            "INSERT INTO naysayer_batch (batch_id, repo, candidate_ids, state, sent_at) "
            "VALUES ('b1', 'o/r', '[]', 'sent_pending', ?)",
            (NOW.isoformat(),),
        )
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            begin_batch(conn, "b2", "o/r", ["c4"], NOW)
        assert not conn.in_transaction
        other.execute("COMMIT")
        # once the first commits, the second sees its pending batch and refuses
        with pytest.raises(Halted):
            begin_batch(conn, "b2", "o/r", ["c4"], NOW)
    with connection(db) as conn:
        assert [r["batch_id"] for r in conn.execute("SELECT batch_id FROM naysayer_batch")] == ["b1"]


def test_recover_takes_the_write_lock_before_it_reads(db: Path) -> None:
    _pending(db)
    with closing(_locker(db)) as other, closing(_no_wait(db)) as conn:
        # a finish committing in another connection: recovery waits for it instead of reading stale rows
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            recover(conn, NOW)
        other.execute(
            "UPDATE naysayer_batch SET state = 'done', outcome = 'ok', finished_at = ? WHERE batch_id = 'b1'",
            (NOW.isoformat(),),
        )
        other.execute("COMMIT")
        assert recover(conn, NOW) == 0
        assert open_halt(conn) is None


def test_recover_does_not_overwrite_a_finished_batch(db: Path) -> None:
    _pending(db)
    outcome = CallOutcome(5, True, 200, "{}")
    with connection(db) as conn:
        finish_batch(conn, "b1", outcome, classify(outcome, OK_STATUS), NOW)
        assert recover(conn, NOW) == 0
        assert recover(conn, NOW) == 0
        row = conn.execute("SELECT outcome FROM naysayer_batch").fetchone()
        halts = conn.execute("SELECT COUNT(*) FROM naysayer_halt").fetchone()[0]
    assert (row["outcome"], halts) == ("ok", 0)


def test_a_pending_batch_is_halted_once_however_often_recover_runs(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        assert recover(conn, NOW) == 1
        assert recover(conn, NOW) == 0
        assert conn.execute("SELECT COUNT(*) FROM naysayer_halt").fetchone()[0] == 1


def test_attention_does_not_carry_halts_yet(db: Path) -> None:
    """The board reader needs run-shaped episodes; a halt is not published until it reads a halt shape."""
    from fastapi.testclient import TestClient

    from verimend.app import create_app
    from verimend.settings import Settings

    _pending(db)
    with connection(db) as conn:
        recover(conn, NOW)
    with TestClient(create_app(Settings(db_path=db))) as client:
        response = client.get("/attention")
    assert response.status_code == 200
    assert response.json()["episodes"] == {"open": [], "closed": []}
    assert "naysayer_halted" not in response.text


def test_a_failed_commit_rolls_back_and_leaves_the_connection_usable(db: Path) -> None:
    _pending(db)
    with connection(db) as conn:
        recover(conn, NOW)
    with closing(sqlite3.connect(db, isolation_level=None)) as reader, closing(_no_wait(db)) as conn:
        # rollback-journal mode: a reader's shared lock lets BEGIN IMMEDIATE and the UPDATE
        # through, but makes COMMIT fail with SQLITE_BUSY
        assert reader.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal"
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM naysayer_halt").fetchone()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            clear_halt(conn, "takahito", NOW)
        assert not conn.in_transaction
        reader.execute("COMMIT")
        assert open_halt(conn) is not None  # the failed clear left nothing behind
        assert clear_halt(conn, "takahito", NOW) is True  # and the connection is still usable
    with connection(db) as conn:
        assert open_halt(conn) is None


def test_lexora_reason_never_raises_on_deep_nesting() -> None:
    # PR #59 Obj-1-3: classify reads a 502 body; a too-deep body is no reason, not an exception
    assert guard.lexora_reason("[" * 100_000 + "]" * 100_000) is None
    # a repeated "detail" is not read either (PR #59 Obj-1-2)
    repeated = '{"detail": "x", "detail": "naysayer codex unavailable (reason=quota); y"}'
    assert guard.lexora_reason(repeated) is None
