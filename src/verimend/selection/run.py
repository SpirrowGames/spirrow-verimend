"""The selection entry point: one batch through guard, status, call, check and store.

Scope (T-verimend-simple-llm-patrol msg-1192, Einstein round 27 / 29): this PR adds the
entry point but no patrol calls it and nothing can switch it on. :func:`run_selection_batch`
returns ``disabled`` before touching the database or the network whenever :data:`ENABLED`
is False, and this PR has no setting, flag or argument that changes it
(tests/test_naysayer_selection.py::test_the_entry_point_is_off_and_sends_nothing). Turning it
on needs the four conditions (rev 8, condition 3 reworded in rev 10) and comes in a later PR.

The sequence itself is :func:`select`, tested directly with injected fakes (round 27 advisory 1):

1. the batch is built inside :func:`select` from the candidates (PR #60 Obj-1-3); building
   refuses more than 3 candidates or repeated refs (::test_repeated_refs_are_refused_before_anything_is_read)
   and encodes every ref and the request, so an unencodable value raises before anything is
   read, committed or sent (::test_an_unencodable_candidate_raises_before_anything_is_stored);
2. admission -- :func:`guard.admission_refusal` (an open halt or an unresolved ``sent_pending``)
   refuses the batch (``refused``), nothing is read or sent;
3. ``read_status`` and :func:`guard.preflight`; a status that cannot be read or does not hold
   ends the round (``status_unreadable`` / ``skipped_busy``) with nothing sent or stored;
4. :func:`guard.begin_batch` commits ``sent_pending``, then one :meth:`NaysayerCaller.call`.
   An exception from the call propagates (round 26 advisory 1); ``sent_pending`` stays, and
   start-up recovery turns it into ``response_lost`` because whether it was sent is unknown
   (::test_an_exception_from_the_call_propagates_and_leaves_sent_pending);
5. the end state comes only from :func:`guard.classify` -- this module adds no transport
   classification of its own;
6. after a transport ``ok``, :func:`verdicts.check_verdicts`; a failed check is stored as an
   ``invalid_verdict`` halt and gives no verdicts (::test_an_invalid_answer_is_a_halt);
7. a valid round, all-rejected included (msg-1133 cond. 4), stores one row per candidate keyed
   on ``(batch_id, candidate_id)`` with the original candidate's ``ref`` and
   ``backend_checked``, in the transaction that resolves the batch
   (::test_two_batches_both_with_c1_keep_their_own_candidates,
   ::test_an_all_rejected_round_is_stored_as_valid).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from verimend.selection import guard
from verimend.selection.batch import Candidate, build_batch
from verimend.selection.caller import answer_content
from verimend.selection.verdicts import INVALID_VERDICT, check_verdicts

#: No setting reads or writes this; it stays False until the activation PR.
ENABLED = False

DISABLED = "disabled"
REFUSED = "refused"


class Caller(Protocol):
    def read_status(self) -> object: ...
    def call(self, messages: list[dict[str, str]]) -> guard.CallOutcome: ...


@dataclass(frozen=True)
class SelectionResult:
    """``kind``: disabled / refused / status_unreadable / skipped_busy / ok / call_failed / halted."""

    kind: str
    batch_id: str | None = None
    halt_reason: str | None = None
    #: candidate ``ref`` -> 正 / 非採用, only for ``ok``
    verdicts: dict[str, str] = field(default_factory=dict)
    backend_checked: bool = False
    invalid_reason: str | None = None


def run_selection_batch(
    conn: sqlite3.Connection,
    caller: Caller,
    repo: str,
    candidates: Sequence[Candidate],
    now: Callable[[], datetime],
) -> SelectionResult:
    """The production entry point. Off in this PR: returns ``disabled`` and does nothing else."""
    if not ENABLED:
        return SelectionResult(DISABLED)
    return select(conn, caller, repo, candidates, now)


def select(
    conn: sqlite3.Connection,
    caller: Caller,
    repo: str,
    candidates: Sequence[Candidate],
    now: Callable[[], datetime],
    *,
    new_id: Callable[[], str] | None = None,
) -> SelectionResult:
    # 1. the batch is built here, from the candidates, so no caller hands in a batch whose
    #    request and candidate mapping differ; building validates the size, distinct refs and
    #    UTF-8 of every ref and of the request before anything is read, written or sent
    batch = build_batch(candidates) if new_id is None else build_batch(candidates, new_id=new_id)
    # 2. admission (begin_batch applies the same predicate again under the write lock)
    if guard.admission_refusal(conn) is not None:
        return SelectionResult(REFUSED, batch.batch_id)
    # 3. preflight
    try:
        status = caller.read_status()
    except Exception:  # noqa: BLE001 - any failure to read is "cannot see the slot"
        return SelectionResult(guard.STATUS_UNREADABLE, batch.batch_id)
    pre = guard.preflight(status)
    if pre != guard.PREFLIGHT_OK:
        return SelectionResult(pre, batch.batch_id)
    # 4. commit sent_pending, then the one call
    try:
        guard.begin_batch(conn, batch.batch_id, repo, batch.candidate_ids, now())
    except guard.Halted:
        return SelectionResult(REFUSED, batch.batch_id)
    outcome = caller.call(batch.messages)
    # 5. the end state, only from the guard
    end = guard.classify(outcome, caller.read_status)
    if end.kind != guard.OK:
        guard.finish_batch(conn, batch.batch_id, outcome, end, now())
        return SelectionResult(end.kind, batch.batch_id, end.halt_reason)
    # 6. the answer check
    content, backend = answer_content(outcome.body)
    check = (
        check_verdicts(content, batch_id=batch.batch_id, candidate_ids=batch.candidate_ids, backend_type=backend)
        if content is not None
        else None
    )
    if check is None or not check.ok:
        halted = guard.EndState(guard.HALTED, INVALID_VERDICT)
        guard.finish_batch(conn, batch.batch_id, outcome, halted, now())
        reason = "no_content" if check is None else check.reason
        return SelectionResult(guard.HALTED, batch.batch_id, INVALID_VERDICT, invalid_reason=reason)

    # 7. store the valid round with the batch's resolution
    def store(c: sqlite3.Connection) -> None:
        c.executemany(
            "INSERT INTO naysayer_verdict (batch_id, candidate_id, candidate_ref, verdict, backend_checked) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (batch.batch_id, cid, batch.candidate(cid).ref, verdict, int(check.backend_checked))
                for cid, verdict in check.verdicts.items()
            ],
        )

    guard.finish_batch(conn, batch.batch_id, outcome, end, now(), also=store)
    by_ref = {batch.candidate(cid).ref: v for cid, v in check.verdicts.items()}  # refs are distinct
    return SelectionResult(guard.OK, batch.batch_id, verdicts=by_ref, backend_checked=check.backend_checked)
