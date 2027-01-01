"""Escalation (M4 (c1)): one summary per run, for a person to read, written next to the run's artefacts.

``escalate_run(conn, run_id, status, config)`` runs once, after the run has
finished (``finish_run``), and only when ``VERIMEND_ESCALATE=file``. The default
``off`` writes nothing at all: no file and no ``stats.escalation``
(tests/test_escalation.py::test_off_writes_no_file_and_no_record).

This stage never posts anywhere. It renders the summary and stores it locally;
delivering it to a chatroom is (c2), tracked on thread
T-verimend-m4-nightly-operation; the human decided (msg-491) that nothing is
posted: Magickit reads ``GET /attention`` (verimend.ops.attention) instead. Its
reader is a person on the host or, through the status API, Magickit.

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
The whole text, headings and the cut notice included, is at most
``BODY_MAX_CHARS`` (20,000) characters; what does not fit is cut in reading
order and counted (tests/test_escalation.py::test_the_summary_never_exceeds_the_limit).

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


def run_meta(config: EscalationConfig) -> dict[str, Any]:
    """What a run records at start about its escalation settings (M4 (c2)).

    ``GET /attention`` judges every run under these recorded values, never the
    current settings (verimend.ops.attention).
    """
    return {"escalation_mode": config.mode, "escalation_max_prs": config.max_prs}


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
    """The summary text, at most ``BODY_MAX_CHARS`` characters in total, headings and the cut notice included.

    (tests/test_escalation.py::test_the_summary_never_exceeds_the_limit)
    """
    mend = stats.get("mend", {})
    prs = mend.get("prs", {})
    findings = mend.get("findings_only", {})
    head = [
        f"# Verimend escalation: run {run_id}",
        "",
        f"- status: `{status}`",
        f"- reasons: {', '.join(f'`{r}`' for r in reasons)}",
        f"- PR drafts: {len(pr_drafts(stats))}",
    ]
    sections: list[tuple[str, list[str]]] = [
        ("## 失敗の箇所\n", [f"- `{f}`" for f in failure_locations(stats)]),
    ]
    repos = sorted(set(stats.get("targets", {})) | set(prs))
    sections.append((
        "## リポジトリ\n\n| repo | applied | skipped | findings_only | PR |\n|---|---|---|---|---|",
        [
            f"| {_code(repo)} | {len(prs.get(repo, {}).get('applied', []))} "
            f"| {len(prs.get(repo, {}).get('skipped', []))} | {len(findings.get(repo, []))} "
            f"| {_pr_cell(run_id, repo, prs.get(repo, {}))} |"
            for repo in repos
        ],
    ))
    first = True
    for repo in sorted(findings):
        ids = findings[repo]
        if not ids:
            continue
        heading = f"### {_code(repo)}: {len(ids)} 件（`{repo.replace('/', '__')}__findings.md`）\n"
        if first:
            heading = "## findings_only\n\n" + heading
            first = False
        sections.append((heading, [_finding_line(*row) for row in _claims(conn, run_id, ids)]))
    return _assemble(head, sections, BODY_MAX_CHARS)


def _finding_line(verdict_id: int, doc_path: str, start: int | None, end: int | None, text: str) -> str:
    flat = text if len(text) <= CLAIM_MAX_CHARS else text[:CLAIM_MAX_CHARS] + "..."
    where = doc_path if start is None or end is None else _where(doc_path, (start, end))
    return f"- {_code(where)} (verdict {verdict_id}): {_code(flat)}"


def _cut_notice(count: int) -> str:
    return f"\nほか {count} 件（切り詰め）\n"


def _assemble(head: list[str], sections: list[tuple[str, list[str]]], limit: int) -> str:
    """``head``, then each section's heading and lines in order, never longer than ``limit``.

    Room for the cut notice is kept back from the start (sized for every line
    being cut), so the notice always fits. Once one line is cut, every later
    line is cut too, so what is shown is a prefix in reading order. A heading
    appears only with at least one of its lines.
    """
    total = sum(len(lines) for _, lines in sections)
    budget = limit - len(_cut_notice(total))
    out = "\n".join(head) + "\n"
    if len(out) > budget:  # keeps the bound whatever the head holds
        out = out[:budget]
    cut = 0
    for heading, lines in sections:
        shown = False
        for line in lines:
            add = ("\n" + heading + "\n" if not shown else "") + line + "\n"
            if cut or len(out) + len(add) > budget:
                cut += 1
                continue
            out += add
            shown = True
    if cut:
        out += _cut_notice(cut)
    return out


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
