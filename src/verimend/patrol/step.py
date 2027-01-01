"""One patrol step: check sections in order and record each valid completion (patrol PR C; rev 14
in T-verimend-simple-llm-patrol, endorsed by Einstein after msg-1258).

Nothing outside the tests calls this; the patrol stays off (:data:`verimend.patrol.ENABLED`).

Input: the caller passes the sections, already bound to one repository and one pinned commit. This
step does not choose them, and does not use selection: :mod:`verimend.selection` is neither imported
nor called (tests/test_patrol_c.py::test_the_step_imports_no_selection_at_any_scope,
::test_the_step_does_not_touch_selection). Connecting completed
sections to :func:`verimend.selection.run.run_selection_batch` is PR D.

Order and recording (rev 14 item 2): ``check`` runs on each section in the order given. A valid
result -- whatever its kind, a ``list_only`` with no examined files included -- is recorded with
:func:`verimend.patrol.progress.record_completion` and that result's ``examined_paths``
(::test_valid_results_are_recorded_with_their_examined_paths,
::test_a_list_only_with_no_excerpts_is_complete). An invalid result records nothing, so the
section stays eligible, and the step moves on to the next section
(::test_an_invalid_result_records_nothing_and_the_rest_still_run).

Exceptions are not caught (rev 14 item 2): an exception raised by ``check`` or by
``record_completion`` reaches the caller and no later section is processed, so a failed write never
looks like a skipped section (::test_a_failed_write_reaches_the_caller_and_stops_the_step,
::test_a_raised_check_reaches_the_caller_and_stops_the_step).

Transactions: like ``record_completion``, this step does not commit; the caller owns the
transaction (::test_the_caller_owns_the_transaction). Sections are recorded by their own key, so two
sections of one document are two completions (::test_two_sections_of_one_document_are_recorded_separately).
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

from verimend.patrol.check import CheckResult
from verimend.patrol import sections as _sections
from verimend.patrol.progress import SectionKey, record_completion


@dataclass(frozen=True)
class Section:
    key: SectionKey
    heading_path: str
    text: str


def to_step_sections(doc_path: str, sections: Sequence[_sections.Section]) -> list[Section]:
    """``sections`` of ``doc_path`` as this module's sections, in input order: the key is
    ``SectionKey(doc_path, s.ordinal)``, ``heading_path`` and ``text`` unchanged
    (tests/test_patrol_g2a.py::test_to_step_sections_keeps_order_headings_and_text)."""
    return [Section(SectionKey(doc_path, s.ordinal), s.heading_path, s.text) for s in sections]


def check_sections(
    conn: sqlite3.Connection,
    *,
    repo: str,
    commit: str,
    sections: Sequence[Section],
    check: Callable[[str, str], CheckResult],
    now: Callable[[], datetime],
) -> list[CheckResult]:
    """Check ``sections`` in order at ``commit``; ``check(doc_path, section_text)`` is bound to it."""
    results: list[CheckResult] = []
    for section in sections:
        result = check(section.key.doc_path, section.text)
        if result.valid:
            record_completion(
                conn, repo, section.key, section.heading_path, commit, now(), result.examined_paths,
            )
        results.append(result)
    return results
