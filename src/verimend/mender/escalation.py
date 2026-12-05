"""Escalation (M4 (c1)): one summary per run, for a person to read, written next to the run's artefacts.

``escalate_run(conn, run_id, status, config)`` runs once, after the run has
finished (``finish_run``), and only when ``VERIMEND_ESCALATE=file``. The default
``off`` writes nothing at all: no file and no ``stats.escalation``
(tests/test_escalation.py::test_off_writes_no_file_and_no_record).

This stage never posts anywhere. It renders the summary and stores it locally;
delivering it to a chatroom is (c2), tracked on thread
T-verimend-m4-nightly-operation and waiting for a human decision on the posting
permission. Its reader is a person on the host or, through the status API
(``escalation`` of ``GET /runs/latest``), Magickit's ``get_reconciliation_status``.

When a run needs one (``reasons``):

- ``run_status``: the run ended ``failed`` or ``partial``;
- ``findings_only``: ``stats.mend.findings_only`` is not empty (T06);
- ``too_many_prs``: more repositories got a PR draft (``stats.mend.prs[*].applied``
  not empty) than ``VERIMEND_ESCALATE_MAX_PRS`` (default 3).

The file is ``<artefact_dir>/run-<id>/run-<id>__escalation.md``, written to a
temporary file in the same directory and renamed over the target. Its text is
a function of the run's database rows and ``status`` alone, so saving it again
gives the same bytes (tests/test_escalation.py::test_saving_again_gives_the_same_bytes).
It carries counts, failure locations (the keys, never their detail strings),
PR URLs, artefact file names relative to its own directory, and the claim text
of findings_only verdicts in code spans. It carries no setting value, no
error detail and no patch
(tests/test_escalation.py::test_the_summary_carries_no_setting_value_error_detail_or_patch).

``stats.escalation`` = ``{needed, reasons, path, error}``. A summary that could
not be saved is ``error``; it makes a ``succeeded`` run ``partial`` and leaves a
``failed`` or ``partial`` run as it was
(tests/test_escalation.py::test_a_save_failure_never_overwrites_failed and
::test_a_save_failure_makes_a_succeeded_run_partial). Nothing the run already
produced (PRs, findings files) is touched.
"""

from __future__ import annotations

import json
import logging
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from verimend.collector.facts import canonical_json
from verimend.collector.run import STATUS_FAILED, STATUS_PARTIAL, STATUS_SUCCEEDED
from verimend.mender.publish import _code, _where

log = logging.getLogger(__name__)

MODE_OFF = "off"
MODE_FILE = "file"

REASON_RUN_STATUS = "run_status"
REASON_FINDINGS_ONLY = "findings_only"
REASON_TOO_MANY_PRS = "too_many_prs"

BODY_MAX_CHARS = 20_000
CLAIM_MAX_CHARS = 200


@dataclass(frozen=True)
class EscalationConfig:
    mode: str
    artefact_dir: Path
    max_prs: int

    @classmethod
    def from_settings(cls, settings: Any) -> "EscalationConfig":
        return cls(mode=settings.escalate, artefact_dir=settings.mend_artefact_dir, max_prs=settings.escalate_max_prs)


def escalation_path(artefact_dir: Path, run_id: int) -> Path:
    return Path(artefact_dir) / f"run-{run_id}" / f"run-{run_id}__escalation.md"


def pr_drafts(stats: dict[str, Any]) -> list[str]:
    """The repositories of the run that got a PR draft (a branch with applied drafts), sorted."""
    prs = stats.get("mend", {}).get("prs", {})
    return sorted(repo for repo, record in prs.items() if record.get("applied"))


def escalation_reasons(status: str, stats: dict[str, Any], max_prs: int) -> list[str]:
    reasons = []
    if status in (STATUS_FAILED, STATUS_PARTIAL):
        reasons.append(REASON_RUN_STATUS)
    if any(stats.get("mend", {}).get("findings_only", {}).values()):
        reasons.append(REASON_FINDINGS_ONLY)
    if len(pr_drafts(stats)) > max_prs:
        reasons.append(REASON_TOO_MANY_PRS)
    return reasons


def escalate_run(
    conn: sqlite3.Connection, run_id: int, status: str, config: EscalationConfig
) -> tuple[str, dict[str, Any] | None]:
    """Write the run's summary if it needs one; return ``(status, stats.escalation)``.

    ``status`` is how the run finished. The returned status differs from it only
    when the summary could not be saved and the run had ``succeeded``. With mode
    ``off`` nothing is read or written and the record is ``None``.
    """
    if config.mode != MODE_FILE:
        return status, None
    (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
    stats = json.loads(stats_json or "{}")
    stats.pop("escalation", None)
    reasons = escalation_reasons(status, stats, config.max_prs)
    record: dict[str, Any] = {"needed": bool(reasons), "reasons": reasons, "path": None, "error": None}
    if reasons:
        try:
            text = render_escalation(conn, run_id, status, stats, reasons)
            record["path"] = str(_write_atomic(escalation_path(config.artefact_dir, run_id), text))
        except Exception as exc:  # the summary is a by-product: its failure must not lose the run's record
            log.error("run %d: escalation summary not saved: %s", run_id, exc.__class__.__name__)
            record["error"] = exc.__class__.__name__
    if record["error"] is not None and status == STATUS_SUCCEEDED:
        status = STATUS_PARTIAL
    stats["escalation"] = record
    conn.execute(
        "UPDATE crawl_run SET status = ?, stats_json = ? WHERE id = ?", (status, canonical_json(stats), run_id)
    )
    conn.commit()
    return status, record


def render_escalation(
    conn: sqlite3.Connection, run_id: int, status: str, stats: dict[str, Any], reasons: list[str]
) -> str:
    mend = stats.get("mend", {})
    prs = mend.get("prs", {})
    findings = mend.get("findings_only", {})
    parts = [
        f"# Verimend escalation: run {run_id}\n",
        f"- status: `{status}`",
        f"- reasons: {', '.join(f'`{r}`' for r in reasons)}",
        f"- PR drafts: {len(pr_drafts(stats))}\n",
    ]
    failures = failure_locations(stats)
    if failures:
        parts.append("## 失敗の箇所\n")
        parts.extend(f"- `{f}`" for f in failures)
        parts.append("")
    repos = sorted(set(stats.get("targets", {})) | set(prs))
    if repos:
        parts.append("## リポジトリ\n")
        parts.append("| repo | applied | skipped | findings_only | PR |")
        parts.append("|---|---|---|---|---|")
        for repo in repos:
            record = prs.get(repo, {})
            parts.append(
                f"| {_code(repo)} | {len(record.get('applied', []))} | {len(record.get('skipped', []))} "
                f"| {len(findings.get(repo, []))} | {_pr_cell(run_id, repo, record)} |"
            )
        parts.append("")
    body = "\n".join(parts)
    if any(findings.values()):
        body += _render_findings(conn, run_id, findings, BODY_MAX_CHARS - len(body))
    return body


def failure_locations(stats: dict[str, Any]) -> list[str]:
    """Where the run failed, as stats keys. Never the detail strings: they may carry URLs or host names."""
    out = []
    for repo, target in sorted(stats.get("targets", {}).items()):
        if "error" in target:
            out.append(f"targets.{repo}.error")
        out.extend(
            f"targets.{repo}.extractors.{name}.error"
            for name, extractor in sorted(target.get("extractors", {}).items())
            if isinstance(extractor, dict) and "error" in extractor
        )
    for section, keys in (
        ("extract", ("config_error", "failed_chunks", "aborted")),
        ("reconcile", ("llm_config_error", "llm_aborted", "llm_failed")),
        ("mend", ("config_error", "aborted", "failed")),
    ):
        out.extend(f"{section}.{key}" for key in keys if stats.get(section, {}).get(key))
    for repo, record in sorted(stats.get("mend", {}).get("prs", {}).items()):
        if "publish_error" in record:
            out.append(f"mend.prs.{repo}.publish_error.{record['publish_error'].get('stage', '?')}")
        if "label_error" in record:
            out.append(f"mend.prs.{repo}.label_error")
        if record.get("reason") == "no_base_commit":
            out.append(f"mend.prs.{repo}.no_base_commit")
    return out


def _pr_cell(run_id: int, repo: str, record: dict[str, Any]) -> str:
    if record.get("url"):
        return str(record["url"])
    if record.get("body_path"):
        return f"`{Path(record['body_path']).name}` (dry_run)"
    return f"`{record['reason']}`" if record.get("reason") else "-"


def _render_findings(conn: sqlite3.Connection, run_id: int, findings: dict[str, list[int]], room: int) -> str:
    """The findings_only claims, per repository, with the findings file each came from. Bounded by ``room``."""
    lines = ["## findings_only\n"]
    used = len(lines[0]) + 1
    omitted = 0
    for repo in sorted(findings):
        ids = findings[repo]
        if not ids:
            continue
        head = [f"### {_code(repo)}: {len(ids)} 件（`{repo.replace('/', '__')}__findings.md`）\n"]
        for verdict_id, doc_path, start, end, text in _claims(conn, run_id, ids):
            flat = text if len(text) <= CLAIM_MAX_CHARS else text[:CLAIM_MAX_CHARS] + "..."
            where = doc_path if start is None or end is None else _where(doc_path, (start, end))
            line = f"- {_code(where)} (verdict {verdict_id}): {_code(flat)}"
            cost = len(line) + 1 + sum(len(h) + 1 for h in head)
            if used + cost > room:
                omitted += 1
                continue
            lines.extend(head)
            head = []
            lines.append(line)
            used += cost
        if not head:
            lines.append("")
    if omitted:
        lines.append(f"ほか {omitted} 件（切り詰め）")
    return "\n".join(lines) + "\n"


def _claims(conn: sqlite3.Connection, run_id: int, ids: list[int]) -> list[tuple[int, str, int, int, str]]:
    marks = ",".join("?" * len(ids))
    return conn.execute(
        f"""
        SELECT v.id, c.doc_path, c.anchor_start, c.anchor_end, c.text
        FROM verdict AS v JOIN claim AS c ON c.id = v.claim_id
        WHERE c.run_id = ? AND v.id IN ({marks})
        ORDER BY v.id
        """,
        (run_id, *ids),
    ).fetchall()


def _write_atomic(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return path
