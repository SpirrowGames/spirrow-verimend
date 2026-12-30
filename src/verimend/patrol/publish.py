"""Open one patrol PR per repository from corrections selection accepted (patrol PR E; rev 22 as
amended by rev 23 in T-verimend-simple-llm-patrol, endorsed by Einstein).

Nothing outside the tests calls :func:`publish_corrections`; both switches stay off
(:data:`verimend.patrol.ENABLED`, :data:`verimend.selection.run.ENABLED`). git and GitHub are ports
(:class:`Workspace`, :class:`GitHub`) the caller supplies; the real adapters are written when the
patrol is wired in, so this module imports nothing from the claim pipeline (``verimend.mender``).

Refusals, each before anything is pushed or any flag changes:

- ``skipped_repo_mismatch``: ``delivery.repo`` is not ``target.repo``; nothing is touched
  (tests/test_patrol_e.py::test_a_repo_mismatch_touches_nothing).
- ``skipped_bad_base``: ``target.pr_base`` is not exactly ``develop`` (msg-1038), unset included
  (::test_a_base_other_than_develop_is_refused).
- ``skipped_no_gate``: ``target.gate_thread`` is unset (::test_an_unset_gate_thread_is_refused).
  Whether the gate actually reviews a PR this account opens is unverified; that is a prerequisite of
  the design that turns the patrol on, not of this module.
- ``skipped_unknown``: the open-PR list failed, or returned :data:`LIST_LIMIT` entries and so may be
  incomplete (::test_an_unreadable_or_full_open_pr_list_opens_nothing).
- ``skipped_open_pr``: an open PR's head starts with :data:`BRANCH_PREFIX`, wherever it is in the list
  (::test_an_open_patrol_pr_beyond_the_first_30_is_found).
- ``skipped_not_on_base``: ``delivery.commit`` is not an ancestor of ``origin/develop``
  (::test_a_commit_not_on_develop_is_refused). Ancestry is not freshness: an older ancestor passes.

One open PR per repository assumes a single publisher. Two publishers that both read an empty list
can both open a PR; the always-on loop has to supply that exclusion.

Edits (rev 23 Obj-5-1/5-2): every correction's ``current_text`` is located in the document as it is
at ``delivery.commit``, before anything is edited. A text found other than exactly once (overlapping occurrences included,
::test_an_overlapping_second_occurrence_is_ambiguous), or a span
overlapping another correction's span, is ``unapplied``; the rest are replaced from the end of the
file backwards, so no correction matches text another one inserted
(::test_interacting_replacements_resolve_against_the_original). Nothing applied opens nothing.

Creation and flags (rev 23 Adv-8): the branch is pushed without force. A push that fails keeps every
flag. ``create`` is called once; when it fails, a complete re-read of the open PRs decides: an open PR
in this repository whose base is ``develop`` and whose head branch and head commit are exactly the ones
pushed counts as created,
anything else (including a failed or incomplete re-read) keeps every flag
(::test_a_failed_create_is_reconciled_only_by_an_exact_head). Only after creation is confirmed are
the applied corrections' flags cleared, each only while its section's counter still equals the value
phase 1 read back (::test_an_invalidation_before_publishing_keeps_the_flag), in one transaction this
module commits; if it rolls back, the PR stands and the sections are rechecked
(::test_a_rolled_back_clear_keeps_every_flag). ``unapplied`` corrections keep their flag.

The branch name carries a one-second timestamp, so two attempts in one second can share it. The push
is never forced; a push that git refuses is a publication failure and keeps every flag.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from verimend.patrol.deliver import AcceptedItem, Delivery, _clear_if_same
from verimend.targets import Target

_log = logging.getLogger(__name__)

BASE = "develop"
BRANCH_PREFIX = "verimend/patrol-"
#: ``gh pr list --limit``; a list this long counts as incomplete
LIST_LIMIT = 1000

PUBLISHED = "published"
PUBLISHED_CLEAR_FAILED = "published_clear_failed"
SKIPPED_REPO_MISMATCH = "skipped_repo_mismatch"
SKIPPED_BAD_BASE = "skipped_bad_base"
SKIPPED_NO_GATE = "skipped_no_gate"
SKIPPED_NOTHING = "skipped_nothing"
SKIPPED_UNKNOWN = "skipped_unknown"
SKIPPED_OPEN_PR = "skipped_open_pr"
SKIPPED_NOT_ON_BASE = "skipped_not_on_base"
SKIPPED_NONE_APPLIED = "skipped_none_applied"
FAILED_WORKTREE = "failed_worktree"
FAILED_PUSH = "failed_push"
FAILED_CREATE = "failed_create"

NOT_FOUND = "not_found"
AMBIGUOUS = "ambiguous"
OVERLAP = "overlap"


class Workspace(Protocol):
    """A throwaway checkout of one repository. Every method raises on failure."""

    def prepare(self, repo: str, commit: str) -> None: ...
    def is_ancestor(self, commit: str, ref: str) -> bool: ...
    def read(self, path: str) -> str: ...
    def write(self, path: str, text: str) -> None: ...
    def commit_and_push(self, branch: str, message: str) -> str:
        """Commit everything on ``branch``, push it without force, return the pushed commit."""
        ...
    def cleanup(self) -> None: ...


class GitHub(Protocol):
    def list_open(self, repo: str, limit: int) -> Sequence[Mapping[str, Any]]:
        """``gh pr list --state open --limit <limit> --json
        baseRefName,headRefName,headRefOid,headRepository,headRepositoryOwner,url``."""
        ...
    def create(self, repo: str, base: str, head: str, title: str, body: str) -> str: ...


@dataclass(frozen=True)
class Unapplied:
    ref: str
    reason: str


@dataclass(frozen=True)
class PublishResult:
    status: str
    url: str | None = None
    branch: str | None = None
    applied: tuple[str, ...] = ()
    unapplied: tuple[Unapplied, ...] = ()


def publish_corrections(
    conn: sqlite3.Connection,
    delivery: Delivery,
    target: Target,
    *,
    git: Workspace,
    gh: GitHub,
    now: Callable[[], datetime],
) -> PublishResult:
    if delivery.repo != target.repo:
        return PublishResult(SKIPPED_REPO_MISMATCH)
    if target.pr_base != BASE:
        return PublishResult(SKIPPED_BAD_BASE)
    if not target.gate_thread:
        return PublishResult(SKIPPED_NO_GATE)
    if not delivery.accepted_items:
        return PublishResult(SKIPPED_NOTHING)
    if conn.in_transaction:
        raise RuntimeError("publish_corrections owns its transaction; the connection has one open")
    repo = delivery.repo
    open_prs = _list_complete(gh, repo)
    if open_prs is None:
        return PublishResult(SKIPPED_UNKNOWN)
    if any(str(p.get("headRefName", "")).startswith(BRANCH_PREFIX) for p in open_prs):
        return PublishResult(SKIPPED_OPEN_PR)
    try:
        return _publish(conn, delivery, target, git, gh, now)
    finally:
        try:
            git.cleanup()
        except Exception:
            # Logged, never raised: a cleanup failure must not replace the result of a publication that
            # has already happened (tests/test_patrol_e.py::test_a_cleanup_failure_keeps_the_result).
            _log.exception("patrol publish: workspace cleanup failed for %s", repo)


def _publish(
    conn: sqlite3.Connection, delivery: Delivery, target: Target, git: Workspace, gh: GitHub,
    now: Callable[[], datetime],
) -> PublishResult:
    repo = delivery.repo
    try:
        git.prepare(repo, delivery.commit)
        if not git.is_ancestor(delivery.commit, f"origin/{BASE}"):
            return PublishResult(SKIPPED_NOT_ON_BASE)
        applied, unapplied = _edit(git, delivery.accepted_items)
    except Exception:
        return PublishResult(FAILED_WORKTREE)
    refs = tuple(i.candidate.ref for i in applied)
    if not applied:
        return PublishResult(SKIPPED_NONE_APPLIED, unapplied=unapplied)
    branch = f"{BRANCH_PREFIX}{delivery.commit[:12]}-{now():%Y%m%d%H%M%S}"
    title = f"docs: Verimend patrol corrections ({len(applied)})"
    try:
        head = git.commit_and_push(branch, f"{title}\n\nChecked at {delivery.commit}.")
    except Exception:
        return PublishResult(FAILED_PUSH, branch=branch, applied=refs, unapplied=unapplied)
    body = build_body(target.gate_thread or "", delivery.commit, applied, unapplied)
    try:
        url: str | None = gh.create(repo, BASE, branch, title, body)
    except Exception:
        url = _reconcile(gh, repo, branch, head)
    if url is None:
        return PublishResult(FAILED_CREATE, branch=branch, applied=refs, unapplied=unapplied)
    conn.execute("BEGIN")
    try:
        for item in applied:
            _clear_if_same(conn, repo, item.key, item.generation)
        conn.commit()
    except Exception:
        conn.rollback()
        return PublishResult(PUBLISHED_CLEAR_FAILED, url, branch, refs, unapplied)
    return PublishResult(PUBLISHED, url, branch, refs, unapplied)


def _list_complete(gh: GitHub, repo: str) -> list[Mapping[str, Any]] | None:
    """The open PRs, or ``None`` when the list failed or may be truncated."""
    try:
        prs = list(gh.list_open(repo, LIST_LIMIT))
    except Exception:
        return None
    return None if len(prs) >= LIST_LIMIT else prs


def _reconcile(gh: GitHub, repo: str, branch: str, head: str) -> str | None:
    prs = _list_complete(gh, repo)
    for p in prs or ():
        owner = (p.get("headRepositoryOwner") or {}).get("login")
        name = (p.get("headRepository") or {}).get("name")
        if (p.get("baseRefName") == BASE and p.get("headRefName") == branch and p.get("headRefOid") == head
                and f"{owner}/{name}" == repo):
            return p.get("url")
    return None


def _edit(git: Workspace, items: Sequence[AcceptedItem]) -> tuple[list[AcceptedItem], tuple[Unapplied, ...]]:
    by_doc: dict[str, list[AcceptedItem]] = {}
    for item in items:
        by_doc.setdefault(item.candidate.doc_path, []).append(item)
    applied: list[AcceptedItem] = []
    unapplied: list[Unapplied] = []
    for doc, group in by_doc.items():
        original = git.read(doc)
        spans: list[tuple[int, int, AcceptedItem]] = []
        for item in group:
            text = item.candidate.current_text
            # find, not str.count: count skips overlapping occurrences ("aba" in "ababa" counts 1)
            start = original.find(text) if text else -1
            if start < 0:
                unapplied.append(Unapplied(item.candidate.ref, NOT_FOUND))
                continue
            if original.find(text, start + 1) >= 0:
                unapplied.append(Unapplied(item.candidate.ref, AMBIGUOUS))
                continue
            spans.append((start, start + len(text), item))
        clashing = {
            id(a[2]) for a in spans for b in spans if a is not b and a[0] < b[1] and b[0] < a[1]
        }
        unapplied.extend(Unapplied(s[2].candidate.ref, OVERLAP) for s in spans if id(s[2]) in clashing)
        kept = sorted((s for s in spans if id(s[2]) not in clashing), key=lambda s: s[0], reverse=True)
        if not kept:
            continue
        edited = original
        for start, end, item in kept:
            edited = edited[:start] + item.candidate.proposed_text + edited[end:]
        git.write(doc, edited)
        applied.extend(s[2] for s in reversed(kept))
    return applied, tuple(unapplied)


def _indent(text: str) -> str:
    """An indented block: no line of quoted document or code starts at column 0, so none of it can
    read as a ``Thread:`` or ``Gate:`` control line (::test_the_body_carries_thread_and_evidence)."""
    return "\n".join("    " + line for line in (text.splitlines() or [""]))


def _breaks_line(ch: str) -> bool:
    """Whether ``str.splitlines`` breaks a line at ``ch``. Asking splitlines itself keeps one source
    for the separator set (``\\n``, ``\\r``, ``\\x85``, ``\\u2028``, ...) instead of a copied list. ``ch``
    sits between two ordinary characters because splitlines drops a trailing separator: ``"a\\n"``
    gives one line, ``"a\\nb"`` gives two."""
    return len(f"a{ch}b".splitlines()) > 1


def _one_line(text: str) -> str:
    """Metadata (refs, headings, paths) on one line: every character ``str.splitlines`` breaks on is
    written as its escape, so a file name holding a newline cannot start a ``Thread:`` or ``Gate:``
    line (tests/test_patrol_e.py::test_metadata_cannot_start_a_control_line)."""
    return "".join(ch.encode("unicode_escape").decode("ascii") if _breaks_line(ch) else ch for ch in text)


def build_body(gate_thread: str, commit: str, applied: Sequence[AcceptedItem], unapplied: Sequence[Unapplied]) -> str:
    out = [f"Verimend patrol corrections, checked at `{_one_line(commit)}`.", ""]
    for item in applied:
        c = item.candidate
        out += [f"## `{_one_line(c.ref)}` {_one_line(c.section_heading)}", "", "Current:", "",
                _indent(c.current_text), "", "Proposed:", "", _indent(c.proposed_text), "", "Evidence:", ""]
        for e in c.evidence:
            out += [f"- `{_one_line(e.path)}`", "", _indent(e.quote), ""]
    if unapplied:
        out += ["## Not applied", ""] + [f"- `{_one_line(u.ref)}`: {_one_line(u.reason)}" for u in unapplied] + [""]
    out += [f"Thread: {_one_line(gate_thread)}", ""]
    return "\n".join(out)
