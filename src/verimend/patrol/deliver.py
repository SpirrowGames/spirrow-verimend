"""Deliver checked corrections to selection (patrol PR D; rev 17 in T-verimend-simple-llm-patrol,
endorsed by Einstein after msg-1276).

Nothing outside the tests calls this; both switches stay off (:data:`verimend.patrol.ENABLED`,
:data:`verimend.selection.run.ENABLED`). This is the only patrol module that imports
:mod:`verimend.selection`; :mod:`verimend.patrol.step` and :mod:`verimend.patrol.check` stay apart.

Entry (rev 17 item 2): an open transaction on ``conn`` is ``RuntimeError`` and a repeated
``SectionKey`` anywhere in ``sections`` is ``ValueError``, both before anything is checked or written
(tests/test_patrol_d.py::test_an_open_transaction_on_entry_is_refused,
::test_duplicate_sections_are_refused_before_any_check). So ``doc_path#ordinal`` is unique for the
whole call, not just within one group.

Phase 1 (item 3), one transaction: :func:`verimend.patrol.step.check_sections` records the
completions, then every valid ``correction`` gets ``needs_recheck = 1``, then commit. On any
exception the phase rolls back and re-raises, so no completion of this call remains
(::test_a_failed_check_rolls_back_phase_1).

Phase 2 (item 5): the corrections go to ``select`` in input order, in groups of up to 3
(::test_four_corrections_go_as_three_then_one). On ``ok``, refs judged 非採用 have their flag
cleared in one transaction that rolls back on error (::test_a_failed_clear_rolls_back_and_keeps_the_flags);
refs judged 正, and refs missing from ``verdicts``, stay flagged (::test_ok_clears_rejected_keeps_accepted_and_missing).
Any other result stops the delivery: no later group is sent (::test_a_failed_first_group_sends_no_more,
::test_partial_success_keeps_the_accepted_candidates). An exception from ``select`` propagates;
what was committed before it stays (::test_an_exception_from_select_keeps_phase_1).

Clearing (PR #64 gate round 1): a 非採用 verdict clears only a candidate of the group it was sent
with (::test_a_rejection_for_another_group_clears_nothing), and only while the row still holds the
completion this delivery committed in phase 1, ``(last_commit, last_checked_at)``, so a newer
delivery's flag on the same section survives an older rejection
(::test_an_older_rejection_keeps_a_newer_deliverys_flag). A correction whose completion equals the
one it replaced cannot be told apart, so phase 1 refuses with ``RuntimeError`` and rolls back
(::test_an_indistinguishable_completion_is_refused).

What is guaranteed (item 7, Einstein advisory after rev 17): a correction whose phase 1 committed
and that is not judged 非採用 leaves its section flagged, so a later pass checks it again
(::test_partial_success_keeps_the_accepted_candidates, ::test_the_real_entry_point_is_disabled_and_keeps_the_flags).
A phase 1 that rolled back schedules nothing by itself; its sections are simply not completed.

What is not guaranteed: the proposal itself (corrected text and quotes) is not persisted. On an
``ok`` round selection stores ``naysayer_verdict`` rows with the ref and verdict, but the proposal
cannot be rebuilt from them. A later check is a new LLM call and may give another answer, including
``no_difference``.

Repeat selection is allowed: a section judged 正 stays flagged, so a later pass may check it and send
it again; no per-candidate submission guard exists. The PR-opening step (not this PR) clears that flag
and has to handle repeats together with msg-1038's one open PR per repository.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from verimend.patrol.check import CORRECTION, CheckResult
from verimend.patrol.progress import SectionKey
from verimend.patrol.step import Section, check_sections
from verimend.selection.batch import MAX_CANDIDATES, Candidate, Evidence
from verimend.selection.guard import OK
from verimend.selection.run import Caller, SelectionResult
from verimend.selection.verdicts import ACCEPT, REJECT

Selector = Callable[
    [sqlite3.Connection, Caller, str, Sequence[Candidate], Callable[[], datetime]], SelectionResult
]


@dataclass(frozen=True)
class Delivery:
    #: candidates judged 正, across every group sent before the delivery stopped
    accepted: tuple[Candidate, ...]
    #: the non-``ok`` result the delivery stopped on, or ``None``
    stopped: SelectionResult | None
    #: how many times ``select`` was called, the stopping call included
    groups_attempted: int


def ref_of(key: SectionKey) -> str:
    return f"{key.doc_path}#{key.ordinal}"


def to_candidate(section: Section, result: CheckResult) -> Candidate:
    return Candidate(
        ref=ref_of(section.key),
        doc_path=section.key.doc_path,
        section_heading=section.heading_path,
        current_text=section.text,
        proposed_text=result.corrected_text or "",
        evidence=tuple(Evidence(q.path, q.text) for q in result.quotes),
    )


@contextmanager
def _phase(conn: sqlite3.Connection) -> Iterator[None]:
    """One delivery-owned transaction: commit on success, roll back and re-raise on error."""
    conn.execute("BEGIN")
    try:
        yield
        conn.commit()
    except BaseException:
        conn.rollback()
        raise


def _set_recheck(conn: sqlite3.Connection, repo: str, key: SectionKey, value: int) -> None:
    conn.execute(
        "UPDATE patrol_section SET needs_recheck = ? WHERE repo = ? AND doc_path = ? AND ordinal = ?",
        (value, repo, key.doc_path, key.ordinal),
    )


#: which completion a row holds: ``(last_commit, last_checked_at)``
Generation = tuple[str, str]


def _generation(conn: sqlite3.Connection, repo: str, key: SectionKey) -> Generation | None:
    row = conn.execute(
        "SELECT last_commit, last_checked_at FROM patrol_section WHERE repo = ? AND doc_path = ? AND ordinal = ?",
        (repo, key.doc_path, key.ordinal),
    ).fetchone()
    return None if row is None else (row[0], row[1])


def _clear_if_same(conn: sqlite3.Connection, repo: str, key: SectionKey, gen: Generation) -> None:
    """Clear the flag only while the row still holds the completion this delivery committed."""
    conn.execute(
        "UPDATE patrol_section SET needs_recheck = 0 WHERE repo = ? AND doc_path = ? AND ordinal = ? "
        "AND last_commit = ? AND last_checked_at = ?",
        (repo, key.doc_path, key.ordinal, gen[0], gen[1]),
    )


def deliver_sections(
    conn: sqlite3.Connection,
    *,
    repo: str,
    commit: str,
    sections: Sequence[Section],
    check: Callable[[str, str], CheckResult],
    select: Selector,
    caller: Caller,
    now: Callable[[], datetime],
) -> Delivery:
    if conn.in_transaction:
        raise RuntimeError("deliver_sections owns its transactions; the connection has one open")
    keys = [s.key for s in sections]
    if len(set(keys)) != len(keys):
        raise ValueError("a section may appear only once in one delivery")

    # phase 1: completions and retry flags commit together
    with _phase(conn):
        before = {s.key: _generation(conn, repo, s.key) for s in sections}
        results = check_sections(conn, repo=repo, commit=commit, sections=sections, check=check, now=now)
        corrections: list[tuple[Candidate, SectionKey, Generation]] = []
        for s, r in zip(sections, results, strict=True):
            if not (r.valid and r.kind == CORRECTION):
                continue
            gen = _generation(conn, repo, s.key)
            if gen is None or gen == before[s.key]:
                # the new completion could not be told apart from the one it replaced, so a
                # rejection meant for the older one could clear this one's flag: refuse it all
                raise RuntimeError(f"{ref_of(s.key)}: completion not distinguishable from the previous one")
            _set_recheck(conn, repo, s.key, 1)
            corrections.append((to_candidate(s, r), s.key, gen))

    # phase 2: groups of up to 3, in input order; each verdict applies only to its own group
    accepted: list[Candidate] = []
    attempted = 0
    for start in range(0, len(corrections), MAX_CANDIDATES):
        group = corrections[start:start + MAX_CANDIDATES]
        attempted += 1
        got = select(conn, caller, repo, [c for c, _, _ in group], now)
        if got.kind != OK:
            return Delivery(tuple(accepted), got, attempted)
        with _phase(conn):
            for c, key, gen in group:
                if got.verdicts.get(c.ref) == REJECT:
                    _clear_if_same(conn, repo, key, gen)
        accepted.extend(c for c, _, _ in group if got.verdicts.get(c.ref) == ACCEPT)
    return Delivery(tuple(accepted), None, attempted)
