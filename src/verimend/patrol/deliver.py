"""Deliver checked corrections to selection (patrol PR D; rev 17 in T-verimend-simple-llm-patrol,
endorsed by Einstein after msg-1276).

Nothing outside the tests calls this; both switches stay off (:data:`verimend.patrol.ENABLED`,
:data:`verimend.selection.run.ENABLED`). This is the patrol module that uses selection, and imports
:mod:`verimend.selection` for it; :mod:`verimend.patrol.wiring` imports only :mod:`verimend.selection.run`,
to read the second switch (tests/test_patrol_g.py::test_wiring_imports_only_selection_run_from_selection).
:mod:`verimend.patrol.step` and :mod:`verimend.patrol.check` stay apart.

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

Clearing (PR #64 gate rounds 1-2, rev 20 in msg-1291): a 非採用 verdict clears only a candidate of
the group it was sent with (::test_a_rejection_for_another_group_clears_nothing), and only while the
section's ``patrol_section_generation`` counter still equals the value phase 1 read back. The writer
rule in :func:`verimend.patrol.progress.request_recheck` -- every request to check a section again,
phase 1's flag and :func:`~verimend.patrol.progress.invalidate_document` alike, advances that counter
in the same transaction -- is what the guarantee rests on, so a newer delivery's flag
(::test_an_older_rejection_keeps_a_newer_deliverys_flag, ::test_a_reused_clock_reading_cannot_reuse_ownership)
or an invalidation during selection (::test_an_invalidation_during_selection_keeps_the_flag) survives an
older rejection. The counter only goes up and is never reset or reused: deleting or recreating a
counter row or a section row while a selection is outstanding would break this protection.

What is guaranteed (item 7, Einstein advisory after rev 17): a correction whose phase 1 committed
and that is not judged 非採用 leaves its section flagged, so a later pass checks it again
(::test_partial_success_keeps_the_accepted_candidates, ::test_the_real_entry_point_is_disabled_and_keeps_the_flags).
A phase 1 that rolled back schedules nothing by itself; its sections are simply not completed.

What is not guaranteed: the proposal itself (corrected text and quotes) is not persisted. On an
``ok`` round selection stores ``naysayer_verdict`` rows with the ref and verdict, but the proposal
cannot be rebuilt from them. A later check is a new LLM call and may give another answer, including
``no_difference``.

Repeat selection is allowed: a section judged 正 stays flagged, so a later pass may check it and send
it again; no per-candidate submission guard exists. :mod:`verimend.patrol.publish` (PR E) clears that
flag once a PR holding the correction is confirmed, with the counter value phase 1 read back, which
:attr:`Delivery.accepted_items` carries out of this module (::test_accepted_items_carry_the_phase_1_generation).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime

from verimend.patrol.check import CORRECTION, CheckResult
from verimend.patrol.progress import SectionKey, generation_of, request_recheck
from verimend.patrol.step import Section, check_sections
from verimend.selection.batch import MAX_CANDIDATES, Candidate, Evidence
from verimend.selection.guard import OK
from verimend.selection.run import Caller, SelectionResult
from verimend.selection.verdicts import ACCEPT, REJECT

Selector = Callable[
    [sqlite3.Connection, Caller, str, Sequence[Candidate], Callable[[], datetime]], SelectionResult
]


@dataclass(frozen=True)
class AcceptedItem:
    """A correction judged 正, with the counter value phase 1 read back for its section (never re-read)."""

    candidate: Candidate
    key: SectionKey
    generation: int


@dataclass(frozen=True)
class Delivery:
    #: the repository and pinned commit the sections were checked at
    repo: str
    commit: str
    #: corrections judged 正, across every group sent before the delivery stopped
    accepted_items: tuple[AcceptedItem, ...]
    #: the non-``ok`` result the delivery stopped on, or ``None``
    stopped: SelectionResult | None
    #: how many times ``select`` was called, the stopping call included
    groups_attempted: int

    @property
    def accepted(self) -> tuple[Candidate, ...]:
        """The candidates of :attr:`accepted_items`, in the same order."""
        return tuple(i.candidate for i in self.accepted_items)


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


def _clear_if_same(conn: sqlite3.Connection, repo: str, key: SectionKey, generation: int) -> None:
    """Clear the flag only while the section's counter still equals the one phase 1 read back."""
    conn.execute(
        "UPDATE patrol_section SET needs_recheck = 0 WHERE repo = ? AND doc_path = ? AND ordinal = ? "
        "AND COALESCE((SELECT generation FROM patrol_section_generation g WHERE g.repo = ? "
        "AND g.doc_path = ? AND g.ordinal = ?), 0) = ?",
        (repo, key.doc_path, key.ordinal, repo, key.doc_path, key.ordinal, generation),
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
        results = check_sections(conn, repo=repo, commit=commit, sections=sections, check=check, now=now)
        corrections: list[tuple[Candidate, SectionKey, int]] = []
        for s, r in zip(sections, results, strict=True):
            if r.valid and r.kind == CORRECTION:
                request_recheck(conn, repo, s.key.doc_path, s.key.ordinal)
                corrections.append((to_candidate(s, r), s.key, generation_of(conn, repo, s.key)))

    # phase 2: groups of up to 3, in input order; each verdict applies only to its own group
    accepted: list[AcceptedItem] = []
    attempted = 0
    for start in range(0, len(corrections), MAX_CANDIDATES):
        group = corrections[start:start + MAX_CANDIDATES]
        attempted += 1
        got = select(conn, caller, repo, [c for c, _, _ in group], now)
        if got.kind != OK:
            return Delivery(repo, commit, tuple(accepted), got, attempted)
        with _phase(conn):
            for c, key, gen in group:
                if got.verdicts.get(c.ref) == REJECT:
                    _clear_if_same(conn, repo, key, gen)
        accepted.extend(AcceptedItem(c, key, gen) for c, key, gen in group if got.verdicts.get(c.ref) == ACCEPT)
    return Delivery(repo, commit, tuple(accepted), None, attempted)
