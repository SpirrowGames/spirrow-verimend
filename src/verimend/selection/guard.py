"""Guard around the one naysayer call per batch: preflight, end-state, halt record.

Spec: thread T-verimend-simple-llm-patrol, Takahito's rulings msg-1133 / msg-1138 and
Bohr's §2 rev 9 (msg-1151; earlier revisions msg-1139 / 1141 / 1144 / 1146 / 1149),
endorsed by Einstein in msg-1152. This module decides; it sends nothing. The HTTP
call itself and the wiring into the patrol are not here, so nothing calls the
naysayer tier yet (enabling it has four preconditions, msg-1149).

Preflight (msg-1138 condition 1, rev 8): read ``GET /v1/naysayer/status`` right before
the call and send only when all seven fields hold. A missing field or a value whose
type cannot be judged is ``status_unreadable``; a judgeable value that does not hold
is ``skipped_busy``. Neither sends
(tests/test_naysayer_guard.py::test_preflight_sends_only_when_all_seven_hold,
::test_preflight_missing_or_mistyped_field_is_unreadable,
::test_preflight_value_that_does_not_hold_is_busy).

End state (rev 9): first match wins, in this order -- ``client_timeout`` (900 s),
``response_lost``, ``lexora_codex_timeout``, ``over_budget`` (270 s), ok, the one
status re-read (``post_status_unreadable`` / ``lexora_disabled_after_call`` /
``call_failed``), and ``unclassified`` for everything else. Among failures, only
``call_failed`` lets the next round go on (tests/test_naysayer_guard.py::test_end_state_table).
A 502 counts as Lexora's only when its ``detail`` starts with Lexora's
``naysayer codex unavailable (reason=<r>);`` envelope; any other 502 is ``unclassified``
(tests/test_naysayer_guard.py::test_end_state_table, the "unrelated detail" rows).

Halt record: ``naysayer_halt`` is the single source. ``sent_pending`` is committed
before the request goes out and resolved in the same transaction as the outcome; a
``sent_pending`` left at start-up becomes ``response_lost``. A halt is never lifted
automatically, only by :func:`clear_halt`
(tests/test_naysayer_guard.py::test_restart_with_sent_pending_halts,
::test_call_failed_then_restart_does_not_halt, ::test_begin_refuses_while_halted).
Every write takes SQLite's write lock (``BEGIN IMMEDIATE``) before it reads what it
decides on, so admission, recovery and finishing cannot interleave
(tests/test_naysayer_guard.py::test_admission_takes_the_write_lock_before_its_checks,
::test_recover_takes_the_write_lock_before_it_reads); recovery and finishing change a
batch only while it is still ``sent_pending``
(tests/test_naysayer_guard.py::test_recover_does_not_overwrite_a_finished_batch).

Reader and surface of the halt (OBL-CHATROOM-PRODUCER-READER-SURFACE does not apply:
nothing here posts to a chatroom). The reader is a person. This module does not
publish the halt yet: Magickit's board reader (``board_verimend.py`` at ``fbc1c7f``)
takes an episode only with an integer ``start_run_id`` and a closed one only with a
``closed_by_run_id``, and treats the whole ``/attention`` body as unreadable otherwise,
so a halt cannot go out as an episode without either claiming a crawl run it does not
have or blanking the board. The surface is added together with the board change that
reads a halt shape; until then nothing calls the guard, so no halt can occur.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from verimend.selection import jsonread

#: Lexora's ``caller_budget_s``: slot_wait_s 600 + codex_timeout_s 270 + 30 s margin
#: (Lexora 57727e2 config/lexora_config.yaml, read in msg-1148). It lowers the risk of
#: cutting the connection first; it does not guarantee Verimend never does.
CLIENT_DEADLINE_S = 900.0
#: Lexora's ``codex_timeout_s``. A run this long leaves no room for mindwire's reviews.
OVER_BUDGET_S = 270.0

HALT_CLIENT_TIMEOUT = "client_timeout"
HALT_RESPONSE_LOST = "response_lost"
HALT_LEXORA_CODEX_TIMEOUT = "lexora_codex_timeout"
HALT_OVER_BUDGET = "over_budget"
HALT_POST_STATUS_UNREADABLE = "post_status_unreadable"
HALT_LEXORA_DISABLED_AFTER_CALL = "lexora_disabled_after_call"
HALT_UNCLASSIFIED = "unclassified"
HALT_REASONS = (
    HALT_CLIENT_TIMEOUT,
    HALT_RESPONSE_LOST,
    HALT_LEXORA_CODEX_TIMEOUT,
    HALT_OVER_BUDGET,
    HALT_POST_STATUS_UNREADABLE,
    HALT_LEXORA_DISABLED_AFTER_CALL,
    HALT_UNCLASSIFIED,
)

OK = "ok"
CALL_FAILED = "call_failed"
HALTED = "halted"

PREFLIGHT_OK = "ok"
STATUS_UNREADABLE = "status_unreadable"
SKIPPED_BUSY = "skipped_busy"

#: 502 reasons that may go to the status re-read (msg-1148: Lexora's ``fallback_reason``).
RETRYABLE_502_REASONS = frozenset({"slot_wait_timeout", "quota", "failure_hold"})

_MISSING = object()
#: Lexora 57727e2 ``fallback.py:215`` / ``routes.py:1075`` (read in msg-1148), anchored at the start.
_LEXORA_DETAIL_RE = re.compile(r"naysayer codex unavailable \(reason=([A-Za-z0-9_:.-]+)\); ")


def _get(body: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(body, dict) or key not in body:
            return _MISSING
        body = body[key]
    return body


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _nullable_str(value: Any) -> bool:
    return value is None or isinstance(value, str)


def _read_status(body: Any) -> dict[str, Any] | None:
    """The seven fields, or ``None`` when one is missing or its type cannot be judged."""
    fields = {
        "inflight_runs": _get(body, "codex", "inflight_runs"),
        "codex_disabled_reason": _get(body, "codex", "codex_disabled_reason"),
        "quota_hold_until": _get(body, "codex", "quota_hold_until"),
        "primary": _get(body, "primary"),
        "mode": _get(body, "mode"),
        "configured_mode": _get(body, "configured_mode"),
        "fallback_since": _get(body, "fallback_since"),
    }
    if any(value is _MISSING for value in fields.values()):
        return None
    if not _is_int(fields["inflight_runs"]):
        return None
    for key in ("codex_disabled_reason", "quota_hold_until", "fallback_since"):
        if not _nullable_str(fields[key]):
            return None
    for key in ("primary", "mode", "configured_mode"):
        if not isinstance(fields[key], str):
            return None
    return fields


def preflight(body: Any) -> str:
    """``ok`` only when all seven fields hold; ``status_unreadable`` / ``skipped_busy`` otherwise."""
    fields = _read_status(body)
    if fields is None:
        return STATUS_UNREADABLE
    holds = (
        fields["inflight_runs"] == 0
        and fields["codex_disabled_reason"] is None
        and fields["quota_hold_until"] is None
        and fields["primary"] == "codex"
        and fields["mode"] == "codex"
        and fields["configured_mode"] == "codex_only"
        and fields["fallback_since"] is None
    )
    return PREFLIGHT_OK if holds else SKIPPED_BUSY


@dataclass(frozen=True)
class CallOutcome:
    """What the transport saw. ``complete`` is True only when the whole body arrived."""

    elapsed_s: float
    complete: bool
    http_status: int | None = None
    body: str = ""


@dataclass(frozen=True)
class EndState:
    kind: str  # OK / CALL_FAILED / HALTED
    halt_reason: str | None = None
    lexora_reason: str | None = None
    status: Any = None  # the re-read status body, when one was read


def lexora_reason(body: str) -> str | None:
    """``<r>`` of Lexora's ``{"detail": "naysayer codex unavailable (reason=<r>); ..."}``."""
    try:
        parsed = jsonread.loads(body)  # repeated keys / deep nesting -> None, never raises
    except (ValueError, TypeError):
        return None
    detail = parsed.get("detail") if isinstance(parsed, dict) else None
    if not isinstance(detail, str):
        return None
    match = _LEXORA_DETAIL_RE.match(detail)
    return match.group(1) if match else None


def classify(outcome: CallOutcome, reread_status: Callable[[], Any]) -> EndState:
    """Rev 9's order; ``reread_status`` is called at most once, only in step 6.

    ``reread_status`` returns the parsed status body, or raises when it cannot be read.
    """
    status = outcome.http_status
    reason = lexora_reason(outcome.body) if outcome.complete and status == 502 else None
    # 1. the client deadline
    if outcome.elapsed_s >= CLIENT_DEADLINE_S:
        return EndState(HALTED, HALT_CLIENT_TIMEOUT, reason)
    # 2. the answer did not arrive in full: no reason read from a partial body counts
    if not outcome.complete or status is None:
        return EndState(HALTED, HALT_RESPONSE_LOST)
    # 3. a codex timeout Lexora reported, before the elapsed-time check
    if status == 502 and reason == "timeout":
        return EndState(HALTED, HALT_LEXORA_CODEX_TIMEOUT, reason)
    # 4. too long for the shared slot, whatever the answer
    if outcome.elapsed_s >= OVER_BUDGET_S:
        return EndState(HALTED, HALT_OVER_BUDGET, reason)
    # 5. transport-level success; the answer checks come after this
    if status == 200:
        return EndState(OK)
    # 6. one status re-read decides a known failure
    known_502 = status == 502 and reason in RETRYABLE_502_REASONS
    other_error = 400 <= status <= 599 and status != 502
    if known_502 or other_error:
        try:
            body = reread_status()
        except Exception:  # noqa: BLE001 - any failure to read is "cannot see the slot"
            return EndState(HALTED, HALT_POST_STATUS_UNREADABLE, reason)
        fields = _read_status(body)
        if fields is None:
            return EndState(HALTED, HALT_POST_STATUS_UNREADABLE, reason, body)
        if fields["codex_disabled_reason"] is not None:
            return EndState(HALTED, HALT_LEXORA_DISABLED_AFTER_CALL, reason, body)
        return EndState(CALL_FAILED, None, reason, body)
    # 7. everything else
    return EndState(HALTED, HALT_UNCLASSIFIED, reason)


# ---- the halt record (SQLite) -------------------------------------------------


class Halted(RuntimeError):
    """Calls are off until a person clears the open halt."""


@contextmanager
def _write(conn: sqlite3.Connection) -> Iterator[None]:
    """One transaction that holds the write lock from its first read to its commit.

    A failed commit rolls back too, so the connection is never left mid-transaction
    (tests/test_naysayer_guard.py::test_a_failed_commit_rolls_back_and_leaves_the_connection_usable).
    """
    if conn.in_transaction:
        raise RuntimeError("the guard needs a connection with no open transaction")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def open_halt(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM naysayer_halt WHERE cleared_at IS NULL ORDER BY id DESC LIMIT 1"
    ).fetchone()


def recover(conn: sqlite3.Connection, now: datetime) -> int:
    """At start-up, before any batch: every ``sent_pending`` becomes a ``response_lost`` halt.

    Whether the request went out, or its answer was stored, cannot be known, so it is
    never sent again. Returns how many batches this call moved out of ``sent_pending``.
    """
    resolved = 0
    with _write(conn):
        rows = conn.execute("SELECT batch_id FROM naysayer_batch WHERE state = 'sent_pending'").fetchall()
        for row in rows:
            moved = conn.execute(
                "UPDATE naysayer_batch SET state = 'done', outcome = ?, halt_reason = ?, finished_at = ? "
                "WHERE batch_id = ? AND state = 'sent_pending'",
                (HALTED, HALT_RESPONSE_LOST, now.isoformat(), row["batch_id"]),
            ).rowcount
            if moved == 1:
                _halt(conn, row["batch_id"], HALT_RESPONSE_LOST, now, detail="sent_pending at start-up")
                resolved += 1
    return resolved


def admission_refusal(conn: sqlite3.Connection) -> str | None:
    """Why a new batch may not start (an open halt / an unresolved ``sent_pending``), or ``None``.

    The one admission predicate: :func:`begin_batch` applies it under the write lock, and the
    selection entry point also reads it early, so a batch refused at that early check reads no
    status (tests/test_naysayer_selection.py::test_admission_refuses_while_a_batch_is_pending).
    A ``sent_pending`` committed by another writer after the early check is caught only by the
    locked check in :func:`begin_batch`; that batch has already read status and returns
    ``refused`` without sending.
    """
    if open_halt(conn) is not None:
        return "naysayer calls are halted"
    if conn.execute("SELECT 1 FROM naysayer_batch WHERE state = 'sent_pending'").fetchone():
        return "an unresolved batch is pending; run recover() first"
    return None


def begin_batch(
    conn: sqlite3.Connection, batch_id: str, repo: str, candidate_ids: Iterable[str], now: datetime
) -> None:
    """Commit ``sent_pending`` before the request goes out; refuse while a halt is open."""
    with _write(conn):
        refusal = admission_refusal(conn)
        if refusal is not None:
            raise Halted(refusal)
        conn.execute(
            "INSERT INTO naysayer_batch (batch_id, repo, candidate_ids, state, sent_at) "
            "VALUES (?, ?, ?, 'sent_pending', ?)",
            (batch_id, repo, json.dumps(list(candidate_ids)), now.isoformat()),
        )


def finish_batch(
    conn: sqlite3.Connection,
    batch_id: str,
    outcome: CallOutcome,
    end: EndState,
    now: datetime,
    *,
    also: Callable[[sqlite3.Connection], None] | None = None,
) -> None:
    """Resolve ``sent_pending`` and store the outcome -- and the halt, if any -- in one transaction.

    ``also`` runs inside that same transaction, after the batch row is resolved. For a valid
    round the selection entry point stores its per-candidate verdicts there, so those verdicts
    and the batch's resolution commit or roll back together
    (tests/test_naysayer_selection.py::test_verdict_rows_roll_back_with_the_batch). Rounds that
    end in a halt or ``call_failed`` are resolved without verdict rows.
    """
    with _write(conn):
        updated = conn.execute(
            "UPDATE naysayer_batch SET state = 'done', outcome = ?, halt_reason = ?, http_status = ?, "
            "lexora_reason = ?, elapsed_s = ?, status_json = ?, finished_at = ? "
            "WHERE batch_id = ? AND state = 'sent_pending'",
            (
                end.kind,
                end.halt_reason,
                outcome.http_status,
                end.lexora_reason,
                outcome.elapsed_s,
                None if end.status is None else json.dumps(end.status),
                now.isoformat(),
                batch_id,
            ),
        ).rowcount
        if updated != 1:
            raise ValueError(f"batch {batch_id!r} is not sent_pending")
        if end.kind == HALTED:
            detail = json.dumps({"http_status": outcome.http_status, "lexora_reason": end.lexora_reason})
            _halt(conn, batch_id, end.halt_reason or HALT_UNCLASSIFIED, now, detail=detail)
        if also is not None:
            also(conn)


def _halt(conn: sqlite3.Connection, batch_id: str | None, reason: str, now: datetime, *, detail: str) -> None:
    conn.execute(
        "INSERT INTO naysayer_halt (reason, halted_at, batch_id, detail) VALUES (?, ?, ?, ?)",
        (reason, now.isoformat(), batch_id, detail),
    )


def clear_halt(conn: sqlite3.Connection, by: str, now: datetime) -> bool:
    """A person lifts the open halt. Returns False when none was open."""
    with _write(conn):
        return (
            conn.execute(
                "UPDATE naysayer_halt SET cleared_at = ?, cleared_by = ? WHERE cleared_at IS NULL",
                (now.isoformat(), by),
            ).rowcount
            > 0
        )
