"""One full run: collect -> extract -> reconcile (deterministic, then LLM), on one ``crawl_run`` (design 2).

The documents are read from the same checkout the facts are collected from
(``collect_targets``' ``doc_sink``), so a claim and the facts it is compared to
always describe the same commit.

How the run ends (design 5.2):

- the collector's own failures are contained as before (``partial``);
- a chunk failure or an abort of the extraction stage makes the run
  ``partial``; the claims that were extracted are reconciled;
- an ``ExtractorConfigError`` (no ``lexora_url``, HTTP 401 / 403 / 404) makes
  it ``failed``, with ``stats.extract.config_error``. The reconciler does not
  run and the facts already stored stay. A failed run is never an extraction
  cache source.
- every failure of the reconciler's LLM stage -- a claim failure, an abort,
  even a configuration error (401 / 403 / 404) -- makes the run ``partial``,
  never ``failed``: extraction succeeded before it, and failing the run would
  stop it being a cache source (``verimend.reconciler.llm``). The claims it
  could not judge stay ``deferred``; the verdicts written stay.
- the mender (M3a, ``verimend.mender``) runs last, on the same documents; any
  Lexora failure of it -- a verdict failure, an abort, a configuration error
  -- makes the run ``partial`` the same way. Drafts already written stay.
- ``publish`` (M3b, ``verimend.mender.publish``) runs after the mender. A
  repository it could not publish makes the run ``partial``; what it has
  recorded survives even an unexpected error.
- any other error marks the run ``failed`` and propagates.
- ``escalate`` (M4 (c1), ``verimend.mender.escalation``) runs once after the
  run is finished, on every one of the paths above. A summary it could not
  save makes a ``succeeded`` run ``partial``; it never turns ``failed`` into
  anything else, and never stops a propagating error from propagating.
- ``run_meta`` (M4 (c2)) is written into the run's ``stats_json`` together
  with the INSERT of the row, so a run killed at any point still says which
  escalation settings it ran under (``escalation_mode`` / ``escalation_max_prs``,
  tests/test_attention.py::test_the_pipeline_records_the_escalation_settings_at_start).
- When ``escalate`` itself raises, the run keeps its status and the minimal
  record ``{needed: true, reasons: ["escalation_error"], path: null, error:
  <class name>}`` is written, once. When that write fails too, the run has no
  record and ``GET /attention`` reports ``escalation_missing`` for it
  (tests/test_attention.py::test_an_escalation_that_raises_leaves_a_minimal_record
  and ::test_when_the_minimal_record_fails_too_the_run_is_escalation_missing).
- ``precision_gate`` (M4 (g), ``verimend.ops.precision_gate``), when given, runs
  first: after the run's row exists and before collect. Its record is written
  to ``stats.precision_gate`` and committed; any outcome but ``pass`` -- and a
  gate that raises, recorded as ``inconclusive`` -- finishes the run
  ``failed`` there, so nothing is collected, mended or published
  (tests/test_precision_gate.py::test_a_below_gate_fails_the_run_before_collect_mend_and_publish
  and ::test_a_gate_that_raises_is_recorded_inconclusive_and_fails_the_run). Without it
  the run has no ``precision_gate`` key at all.
"""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from verimend.collector.facts import canonical_json
from verimend.collector.health import HealthSource
from verimend.collector.run import (
    STATUS_FAILED,
    STATUS_PARTIAL,
    STATUS_SUCCEEDED,
    Checkout,
    collect_targets,
    finish_run,
    has_errors,
    start_run,
)
from verimend.collector.tree import RepoTree
from verimend.extractor import Document, ExtractionSession, ExtractorConfigError, extract_documents
from verimend.mender import MenderConfigError, MenderSession, mend_stage_failed, mend_stale
from verimend.ops.precision_gate import OUTCOMES as GATE_OUTCOMES
from verimend.ops.precision_gate import PASS as GATE_PASS
from verimend.ops.precision_gate import decide as gate_decide
from verimend.ops.precision_gate import empty_record as gate_empty_record
from verimend.reconciler import JudgeConfigError, JudgeSession, judge_deferred, llm_stage_failed, reconcile
from verimend.targets import Target

log = logging.getLogger(__name__)


# ``(conn, run_id, status) -> (status, stats.escalation or None)``: verimend.mender.escalation.escalate_run.
Escalate = Callable[[sqlite3.Connection, int, str], tuple[str, "dict[str, Any] | None"]]


@dataclass(frozen=True)
class PipelineResult:
    run_id: int
    status: str
    stats: dict[str, Any]


def run_pipeline(
    conn: sqlite3.Connection,
    targets: Sequence[Target],
    checkout: Checkout,
    make_session: Callable[[], ExtractionSession],
    health_source: HealthSource | None = None,
    make_judge: Callable[[], JudgeSession] | None = None,
    make_mender: Callable[[], MenderSession] | None = None,
    publish: Callable[[sqlite3.Connection, int], Any] | None = None,
    escalate: Escalate | None = None,
    run_meta: dict[str, Any] | None = None,
    precision_gate: Callable[[], dict[str, Any]] | None = None,
) -> PipelineResult:
    """Run every stage into one new crawl_run and return how it ended.

    ``make_session`` is called once, after collection and before any chunk is
    built; it raises ``ExtractorConfigError`` when Lexora is not configured.
    ``make_judge`` is called once, after the deterministic stage; without it
    the LLM stage does not run and undecided claims stay ``deferred``.
    ``make_mender`` is called once, after the reconciler; without it no patch
    draft is written. ``publish`` is called once, after the mender, and only
    when there is one. ``escalate`` is called once, after the run is finished.
    """
    stats: dict[str, Any] = {"targets": {}, **(run_meta or {})}
    run_id = start_run(conn, stats)
    documents: list[Document] = []

    def read_documents(target: Target, tree: RepoTree, commit: str) -> None:
        for path in doc_paths(tree, target.doc_globs, target.exclude_globs):
            text = tree.text(path)
            if text is not None:  # an unreadable file is in the tree's skipped_files
                documents.append(Document(target.repo, path, text))

    try:
        if precision_gate is not None:
            record = _gate(precision_gate)
            stats["precision_gate"] = record
            conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
            conn.commit()
            if record.get("outcome") != GATE_PASS:
                log.error(
                    "run %d: precision gate %s (%s); the run stops before collect, mend and publish",
                    run_id,
                    record.get("outcome"),
                    "; ".join(record.get("reasons") or []) or f"precision {record.get('precision')}",
                )
                finish_run(conn, run_id, STATUS_FAILED, stats)
                status = _escalate(conn, run_id, STATUS_FAILED, stats, escalate)
                return PipelineResult(run_id, status, stats)
        collect_targets(conn, run_id, targets, checkout, health_source, read_documents, stats=stats)
        extract: dict[str, Any] = {}
        stats["extract"] = extract
        try:
            with make_session() as session:
                extract_documents(conn, run_id, documents, session, stats=extract)
        except ExtractorConfigError as exc:
            conn.rollback()
            log.error("extraction stage: configuration error %s; the run fails and is not reconciled", exc.reason)
            extract["config_error"] = exc.reason
            finish_run(conn, run_id, STATUS_FAILED, stats)
            status = _escalate(conn, run_id, STATUS_FAILED, stats, escalate)
            return PipelineResult(run_id, status, stats)

        failed = bool(extract.get("failed_chunks")) or "aborted" in extract
        status = STATUS_PARTIAL if failed or has_errors(stats) else STATUS_SUCCEEDED
        conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
        reconcile(conn, run_id)
        if make_judge is not None:
            _judge(conn, run_id, make_judge)
        if make_mender is not None:
            _mend(conn, run_id, documents, make_mender)
            if publish is not None:
                publish(conn, run_id)
        (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
        stats = json.loads(stats_json)
        if llm_stage_failed(stats.get("reconcile", {})) or mend_stage_failed(stats.get("mend", {})):
            status = STATUS_PARTIAL
    except BaseException:
        conn.rollback()
        # ``stats`` predates the mender. Its stored record says what is already published, and must survive.
        (stored,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
        if "mend" in json.loads(stored or "{}"):
            stats["mend"] = json.loads(stored)["mend"]
        finish_run(conn, run_id, STATUS_FAILED, stats)
        _escalate(conn, run_id, STATUS_FAILED, stats, escalate)
        raise
    finish_run(conn, run_id, status, stats)
    status = _escalate(conn, run_id, status, stats, escalate)
    return PipelineResult(run_id, status, stats)


def _escalate(
    conn: sqlite3.Connection, run_id: int, status: str, stats: dict[str, Any], escalate: Escalate | None
) -> str:
    """Run ``escalate`` on the finished run; return the run's status. Its own errors are logged, never raised."""
    if escalate is None:
        return status
    try:
        status, record = escalate(conn, run_id, status)
    except Exception as exc:
        log.exception("run %d: escalation failed; the run keeps status %s", run_id, status)
        conn.rollback()
        minimal = {"needed": True, "reasons": ["escalation_error"], "path": None, "error": exc.__class__.__name__}
        try:
            _store_escalation(conn, run_id, minimal)
        except Exception:
            log.exception("run %d: the minimal escalation record was not saved either", run_id)
            conn.rollback()
            return status
        stats["escalation"] = minimal
        return status
    if record is not None:
        stats["escalation"] = record
    return status


def _gate(precision_gate: Callable[[], dict[str, Any]]) -> dict[str, Any]:
    """Run the gate; an exception from it is an ``inconclusive`` record, never a pass."""
    try:
        record = precision_gate()
    except Exception as exc:
        log.exception("precision gate raised; recorded as inconclusive")
        record = gate_empty_record(None, None) | {"error": exc.__class__.__name__}
        return gate_decide(record)
    if not isinstance(record, dict) or record.get("outcome") not in GATE_OUTCOMES:
        return gate_decide(gate_empty_record(None, None) | {"reasons": ["malformed gate record"]})
    return record


def _store_escalation(conn: sqlite3.Connection, run_id: int, record: dict[str, Any]) -> None:
    (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
    stored = json.loads(stats_json or "{}")
    stored["escalation"] = record
    conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stored), run_id))
    conn.commit()


def _judge(conn: sqlite3.Connection, run_id: int, make_judge: Callable[[], JudgeSession]) -> None:
    """The LLM stage. A judge that cannot even be built is recorded like a configuration error."""
    try:
        judge = make_judge()
    except JudgeConfigError as exc:
        log.error("LLM judge: configuration error %s; deferred claims stay deferred", exc.reason)
        (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
        stats = json.loads(stats_json)  # start_run wrote '{}': never NULL here
        stats.setdefault("reconcile", {})["llm_config_error"] = {"reason": exc.reason}
        conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
        conn.commit()
        return
    with judge:
        judge_deferred(conn, run_id, judge)


def _mend(
    conn: sqlite3.Connection, run_id: int, documents: Sequence[Document], make_mender: Callable[[], MenderSession]
) -> None:
    """The mender stage. A mender that cannot even be built is recorded like a configuration error."""
    try:
        mender = make_mender()
    except MenderConfigError as exc:
        log.error("mender: configuration error %s; no patch drafts", exc.reason)
        (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
        stats = json.loads(stats_json)
        stats["mend"] = {"config_error": {"reason": exc.reason}}
        conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
        conn.commit()
        return
    with mender:
        mend_stale(conn, run_id, documents, mender)


def doc_paths(tree: RepoTree, globs: Sequence[str], exclude: Sequence[str] = ()) -> list[str]:
    """Files of ``tree`` matching any of the repository-relative ``globs`` and none of ``exclude``.

    ``*`` and ``?`` stay within one path component; ``**/`` matches zero or
    more whole directories. (``PurePath.match`` cannot do the latter before
    Python 3.13, and CI runs 3.11.)
    """
    patterns = [_glob_regex(g) for g in globs]
    excluded = [_glob_regex(g) for g in exclude]
    return [
        f for f in tree.files if any(p.fullmatch(f) for p in patterns) and not any(x.fullmatch(f) for x in excluded)
    ]


@lru_cache(maxsize=None)
def _glob_regex(glob: str) -> re.Pattern[str]:
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out))
