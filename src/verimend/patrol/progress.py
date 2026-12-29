"""Patrol progress: repository rotation and section order (rev 12, msg-1214; Einstein round 31).

Rotation (Obj-30-1 cut): no stored cursor. :func:`initial_repo` derives the starting repository
from the most recent completed section -- the repository after it in ``targets.yaml`` order, or the
first one when nothing is completed yet (tests/test_patrol_a.py::test_rotation_resumes_after_the_last_completed_repo).
Within a running process the caller moves on with :func:`repo_after` after every turn, whether it
completed, failed or was skipped, so one failing repository cannot hold the patrol
(round 31 advisory 2). :func:`repo_after` only computes the cyclic successor
(::test_repo_after_wraps_around); that the loop calls it after a failed turn is the loop's duty and
is pinned by the orchestration test of a later PR, not here.

Invalidation keeps history (round 31 advisory 1): :func:`invalidate_document` only marks a
document's sections ``needs_recheck`` and keeps ``last_checked_at``, so the derived rotation
position does not move backwards (::test_invalidating_a_document_keeps_the_rotation_position).

Section order (Obj-30-2, advisories 9, 10, 14): a section is *changed* when it has no completed
visit, is marked ``needs_recheck``, its document or one of the files its last completed check
examined changed between its recorded commit and the pinned commit, or that comparison is
unavailable (``changed_since`` returns ``None``). Changed sections come first; inside each group
the one checked longest ago goes first, never-checked ones before all, ties by
``(doc_path, ordinal)`` (::test_changed_sections_come_first_then_oldest).

Completion (advisory 12): only :func:`record_completion` advances ``last_checked_at``; a failed,
refused or halted check writes nothing, so the section stays eligible. Completing a section again
clears ``needs_recheck`` and replaces its commit, examined files and timestamp
(::test_completing_an_invalidated_section_again_resets_it).

Timestamps (PR #61 gate round 1, obj 4): ``record_completion`` refuses a naive ``datetime`` and
stores every aware one converted to UTC in one fixed-width form, so the text comparison in SQL and
in :func:`order_sections` is chronological (::test_timestamps_are_stored_in_utc_and_compare_in_time_order,
::test_a_naive_timestamp_is_refused).

Rotation ties (gate round 1 advisory 6): when two completions have the same timestamp,
:func:`initial_repo` takes the one with the higher ``rowid``, the row's first insertion, which an
upsert keeps (a VACUUM could renumber it; the patrol runs none) -- so on a tie the section first
recorded earlier counts as older, not the one completed later
(::test_equal_timestamps_fall_back_to_first_insertion). The patrol's clock is expected to advance
between completions; no separate cursor is kept for ties. This rule is for rotation only: section
order keeps its own lexical ``(doc_path, ordinal)`` ties above, for never-checked sections and for
checked sections with equal timestamps alike (::test_equal_section_timestamps_tie_by_doc_path_and_ordinal).
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone


@dataclass(frozen=True)
class SectionKey:
    doc_path: str
    ordinal: int


def initial_repo(conn: sqlite3.Connection, repos: Sequence[str]) -> str:
    """The repository after the one of the latest completed section (``targets.yaml`` order)."""
    if not repos:
        raise ValueError("no repositories configured")
    row = conn.execute(
        "SELECT repo FROM patrol_section ORDER BY last_checked_at DESC, rowid DESC LIMIT 1"
    ).fetchone()
    if row is None or row["repo"] not in repos:
        return repos[0]
    return repo_after(repos, row["repo"])


def repo_after(repos: Sequence[str], repo: str) -> str:
    return repos[(list(repos).index(repo) + 1) % len(repos)]


def record_completion(
    conn: sqlite3.Connection,
    repo: str,
    key: SectionKey,
    heading_path: str,
    commit: str,
    now: datetime,
    examined_paths: Sequence[str],
) -> None:
    """A completed check of one section at the pinned ``commit``; the caller owns the transaction."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("record_completion needs a timezone-aware datetime")
    stamp = now.astimezone(timezone.utc).isoformat(timespec="microseconds")
    conn.execute(
        "INSERT INTO patrol_section (repo, doc_path, ordinal, heading_path, last_commit, last_checked_at, "
        "examined_paths, needs_recheck) VALUES (?, ?, ?, ?, ?, ?, ?, 0) "
        "ON CONFLICT (repo, doc_path, ordinal) DO UPDATE SET heading_path = excluded.heading_path, "
        "last_commit = excluded.last_commit, last_checked_at = excluded.last_checked_at, "
        "examined_paths = excluded.examined_paths, needs_recheck = 0",
        (repo, key.doc_path, key.ordinal, heading_path, commit, stamp,
         json.dumps(sorted(set(examined_paths)))),
    )


def invalidate_document(conn: sqlite3.Connection, repo: str, doc_path: str) -> int:
    """Mark every section of a changed document for reconsideration; history is kept."""
    return conn.execute(
        "UPDATE patrol_section SET needs_recheck = 1 WHERE repo = ? AND doc_path = ?", (repo, doc_path)
    ).rowcount


def order_sections(
    conn: sqlite3.Connection,
    repo: str,
    sections: Sequence[SectionKey],
    changed_since: Callable[[str], set[str] | None],
) -> list[SectionKey]:
    """``sections`` of ``repo`` at the pinned commit, in the order the patrol should check them.

    ``changed_since(commit)`` gives the paths changed between ``commit`` and the pinned commit, or
    ``None`` when that cannot be compared (an unknown commit, say).
    """
    rows = {
        (r["doc_path"], r["ordinal"]): r
        for r in conn.execute("SELECT * FROM patrol_section WHERE repo = ?", (repo,))
    }
    cache: dict[str, set[str] | None] = {}

    def changed(key: SectionKey) -> bool:
        row = rows.get((key.doc_path, key.ordinal))
        if row is None or row["needs_recheck"]:
            return True
        commit = row["last_commit"]
        if commit not in cache:
            cache[commit] = changed_since(commit)
        paths = cache[commit]
        if paths is None:
            return True
        return key.doc_path in paths or any(p in paths for p in json.loads(row["examined_paths"]))

    def sort_key(key: SectionKey) -> tuple:
        row = rows.get((key.doc_path, key.ordinal))
        checked = "" if row is None else row["last_checked_at"]
        return (0 if changed(key) else 1, checked, key.doc_path, key.ordinal)

    return sorted(sections, key=sort_key)
