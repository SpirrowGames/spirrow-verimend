"""M4 (c1): the run's escalation summary, saved locally (verimend.mender.escalation). Nothing is posted."""

from __future__ import annotations

import json
import shutil
import sqlite3
from pathlib import Path

import pytest
from extractor_fakes import FakeClient, http, session
from pydantic import ValidationError

from verimend import __main__ as cli
from verimend import pipeline as pipeline_module
from verimend.collector.facts import canonical_json
from verimend.db import connection, migrate
from verimend.mender.escalation import (
    BODY_MAX_CHARS,
    MODE_FILE,
    MODE_OFF,
    EscalationConfig,
    escalate_run,
    escalation_path,
)
from verimend.pipeline import run_pipeline
from verimend.settings import Settings
from verimend.targets import parse_targets

PATCH_MARK = "+PATCH-BODY-LINE-must-not-leak"


@pytest.fixture
def conn(tmp_path: Path):
    migrate(tmp_path / "v.sqlite3")
    with connection(tmp_path / "v.sqlite3") as c:
        yield c


def _run(conn: sqlite3.Connection, status: str, stats: dict) -> int:
    run_id = conn.execute(
        "INSERT INTO crawl_run (started_at, finished_at, status, stats_json) VALUES (?, ?, ?, ?)",
        ("2026-12-06T00:00:00+00:00", "2026-12-06T01:00:00+00:00", status, canonical_json(stats)),
    ).lastrowid
    conn.commit()
    return run_id


def _finding(conn: sqlite3.Connection, run_id: int, repo: str, text: str, line: int = 3) -> int:
    claim_id = conn.execute(
        "INSERT INTO claim (run_id, doc_repo, doc_path, anchor_start, anchor_end, text, claim_type)"
        " VALUES (?, ?, 'README.md', ?, ?, ?, 'port')",
        (run_id, repo, line, line, text),
    ).lastrowid
    verdict_id = conn.execute(
        "INSERT INTO verdict (claim_id, result, method, evidence_json, patch_draft) VALUES (?, 'stale', 'llm', '{}', ?)",
        (claim_id, f"--- a/README.md\n+++ b/README.md\n@@ -3 +3 @@\n-old\n{PATCH_MARK}\n"),
    ).lastrowid
    conn.commit()
    return verdict_id


def _with_findings(conn: sqlite3.Connection, status: str = "succeeded", repo: str = "o/a") -> int:
    run_id = _run(conn, status, {"targets": {repo: {}}})
    ids = [_finding(conn, run_id, repo, "The service listens on port 8120.")]
    stats = {
        "targets": {repo: {}},
        "mend": {
            "findings_only": {repo: ids},
            "prs": {repo: {"mode": "dry_run", "reason": "all_findings_only", "findings_only": ids,
                           "findings_path": f"/secret/artefacts/run-{run_id}/{repo.replace('/', '__')}__findings.md"}},
        },
    }
    conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
    conn.commit()
    return run_id


def _config(tmp_path: Path, mode: str = MODE_FILE, max_prs: int = 3) -> EscalationConfig:
    return EscalationConfig(mode=mode, artefact_dir=tmp_path / "mend", max_prs=max_prs)


def _row(conn: sqlite3.Connection, run_id: int) -> tuple[str, dict]:
    status, stats_json = conn.execute("SELECT status, stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
    return status, json.loads(stats_json)


def _prs(n: int) -> dict:
    return {f"o/r{i}": {"mode": "dry_run", "applied": [i], "skipped": [], "body_path": f"/x/o__r{i}.md"}
            for i in range(n)}


# --- off ---------------------------------------------------------------------


def test_off_writes_no_file_and_no_record(conn, tmp_path: Path) -> None:
    run_id = _with_findings(conn, "failed")
    before = _row(conn, run_id)
    assert escalate_run(conn, run_id, "failed", _config(tmp_path, MODE_OFF)) == ("failed", None)
    assert _row(conn, run_id) == before
    assert not (tmp_path / "mend").exists()


def test_settings_default_to_off_and_reject_unknown_values(monkeypatch) -> None:
    monkeypatch.delenv("VERIMEND_ESCALATE", raising=False)
    monkeypatch.delenv("VERIMEND_ESCALATE_MAX_PRS", raising=False)
    assert Settings().escalate == "off" and Settings().escalate_max_prs == 3
    for bad in ("chatroom", "on", ""):
        monkeypatch.setenv("VERIMEND_ESCALATE", bad)
        with pytest.raises(ValidationError):
            Settings()
    monkeypatch.setenv("VERIMEND_ESCALATE", "file")
    monkeypatch.setenv("VERIMEND_ESCALATE_MAX_PRS", "-1")
    with pytest.raises(ValidationError):
        Settings()


# --- conditions --------------------------------------------------------------


@pytest.mark.parametrize("status", ["failed", "partial"])
def test_a_failed_or_partial_run_is_escalated(conn, tmp_path: Path, status: str) -> None:
    run_id = _run(conn, status, {"targets": {"o/a": {"error": "clone: https://token@host/o/a.git"}}})
    assert escalate_run(conn, run_id, status, _config(tmp_path)) == (status, {
        "needed": True, "reasons": ["run_status"], "path": str(escalation_path(tmp_path / "mend", run_id)),
        "error": None,
    })
    text = escalation_path(tmp_path / "mend", run_id).read_text(encoding="utf-8")
    assert f"`{status}`" in text and "`targets.o/a.error`" in text
    assert _row(conn, run_id)[1]["escalation"]["reasons"] == ["run_status"]


def test_findings_only_is_escalated_with_its_claims(conn, tmp_path: Path) -> None:
    run_id = _with_findings(conn)
    status, record = escalate_run(conn, run_id, "succeeded", _config(tmp_path))
    assert status == "succeeded" and record["reasons"] == ["findings_only"]
    text = Path(record["path"]).read_text(encoding="utf-8")
    assert "`The service listens on port 8120.`" in text
    assert "`o__a__findings.md`" in text


@pytest.mark.parametrize(("drafts", "max_prs", "escalated"), [(4, 3, True), (3, 3, False), (1, 0, True)])
def test_more_pr_drafts_than_the_threshold_is_escalated(conn, tmp_path, drafts, max_prs, escalated) -> None:
    run_id = _run(conn, "succeeded", {"targets": {}, "mend": {"prs": _prs(drafts)}})
    _, record = escalate_run(conn, run_id, "succeeded", _config(tmp_path, max_prs=max_prs))
    assert record["reasons"] == (["too_many_prs"] if escalated else [])
    assert escalation_path(tmp_path / "mend", run_id).exists() is escalated


def test_a_quiet_run_records_not_needed_and_writes_no_file(conn, tmp_path: Path) -> None:
    run_id = _run(conn, "succeeded", {"targets": {"o/a": {}}, "mend": {"prs": _prs(1)}})
    assert escalate_run(conn, run_id, "succeeded", _config(tmp_path)) == (
        "succeeded", {"needed": False, "reasons": [], "path": None, "error": None}
    )
    assert not (tmp_path / "mend").exists()


def test_saving_again_gives_the_same_bytes(conn, tmp_path: Path) -> None:
    run_id = _with_findings(conn, "partial")
    first = escalate_run(conn, run_id, "partial", _config(tmp_path))
    data = escalation_path(tmp_path / "mend", run_id).read_bytes()
    assert escalate_run(conn, run_id, "partial", _config(tmp_path)) == first
    assert escalation_path(tmp_path / "mend", run_id).read_bytes() == data
    assert [p.name for p in escalation_path(tmp_path / "mend", run_id).parent.iterdir()] == [
        f"run-{run_id}__escalation.md"
    ]  # no temporary file left behind


# --- a save failure (Obj-9-2) ------------------------------------------------


def _blocked(tmp_path: Path) -> EscalationConfig:
    (tmp_path / "mend").write_text("a file where the directory should be", encoding="utf-8")
    return _config(tmp_path)


@pytest.mark.parametrize("status", ["failed", "partial"])
def test_a_save_failure_never_overwrites_failed(conn, tmp_path: Path, status: str) -> None:
    run_id = _with_findings(conn, status)
    got, record = escalate_run(conn, run_id, status, _blocked(tmp_path))
    assert got == status and record["error"] and record["path"] is None
    assert _row(conn, run_id)[0] == status
    assert _row(conn, run_id)[1]["mend"]["findings_only"]  # the run's own record stays


def test_a_save_failure_makes_a_succeeded_run_partial(conn, tmp_path: Path) -> None:
    run_id = _with_findings(conn, "succeeded")
    got, record = escalate_run(conn, run_id, "succeeded", _blocked(tmp_path))
    assert got == "partial" and record["error"] and record["path"] is None
    status, stats = _row(conn, run_id)
    assert status == "partial" and stats["escalation"]["error"] == record["error"]


# --- what the summary carries ------------------------------------------------


def test_the_summary_carries_no_setting_value_error_detail_or_patch(conn, tmp_path: Path, monkeypatch) -> None:
    secrets = {
        "VERIMEND_MAGICKIT_URL": "http://magickit-secret-host:8114/mcp",
        "VERIMEND_LEXORA_URL": "http://lexora-secret-host:8110",
        "VERIMEND_GITHUB_BASE_URL": "https://ghp_tokenvalue123@github.example",
        "VERIMEND_MEND_ARTEFACT_DIR": str(tmp_path / "artefact-secret-dir"),
        "VERIMEND_DB_PATH": str(tmp_path / "db-secret.sqlite3"),
    }
    monkeypatch.setenv("VERIMEND_ESCALATE", "file")
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    settings = Settings()
    run_id = _with_findings(conn, "partial", "o/a")
    _, stats = _row(conn, run_id)
    stats["targets"]["o/a"] = {"error": f"clone failed: {secrets['VERIMEND_GITHUB_BASE_URL']}/o/a.git",
                               "extractors": {"service_health": {"error": secrets["VERIMEND_MAGICKIT_URL"]}}}
    stats["extract"] = {"aborted": {"reason": secrets["VERIMEND_LEXORA_URL"]}}
    stats["mend"]["prs"]["o/b"] = {"mode": "github", "applied": [1], "url": None,
                                   "publish_error": {"stage": "push", "detail": secrets["VERIMEND_GITHUB_BASE_URL"]},
                                   "body_path": str(settings.mend_artefact_dir / "run-1" / "o__b.md")}
    conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
    conn.commit()
    _, record = escalate_run(conn, run_id, "partial", EscalationConfig.from_settings(settings))
    assert record["error"] is None, record
    text = Path(record["path"]).read_text(encoding="utf-8")
    for value in secrets.values():
        assert value not in text
    assert "secret" not in text and "ghp_" not in text
    assert PATCH_MARK not in text and "@@" not in text
    assert "`mend.prs.o/b.publish_error.push`" in text and "`extract.aborted`" in text


def _many(conn: sqlite3.Connection, kind: str) -> int:
    run_id = _run(conn, "partial", {"targets": {}})
    if kind == "findings":
        ids = [_finding(conn, run_id, "o/a", "x" * 500, line=i + 1) for i in range(200)]
        stats = {"targets": {"o/a": {}}, "mend": {"findings_only": {"o/a": ids}}}
    elif kind == "findings_in_many_repos":
        findings = {f"o/{'r' * 60}{i}": [_finding(conn, run_id, f"o/{'r' * 60}{i}", "y" * 300)] for i in range(150)}
        stats = {"targets": {repo: {} for repo in findings}, "mend": {"findings_only": findings}}
    elif kind == "repos":
        stats = {"targets": {f"o/{'r' * 80}{i}": {} for i in range(600)},
                 "mend": {"prs": {f"o/{'r' * 80}{i}": {"mode": "github", "applied": [1], "url": "https://x/" + "u" * 80}
                                  for i in range(600)}}}
    else:  # failures
        stats = {"targets": {f"o/{'f' * 80}{i}": {"error": "e", "extractors": {"service_health": {"error": "e"}}}
                             for i in range(600)}}
    conn.execute("UPDATE crawl_run SET stats_json = ? WHERE id = ?", (canonical_json(stats), run_id))
    conn.commit()
    return run_id


@pytest.mark.parametrize("kind", ["findings", "findings_in_many_repos", "repos", "failures"])
def test_the_summary_never_exceeds_the_limit(conn, tmp_path: Path, kind: str) -> None:
    """Gate round 1 on #27: every section, its heading and the cut notice count against BODY_MAX_CHARS."""
    run_id = _many(conn, kind)
    _, record = escalate_run(conn, run_id, "partial", _config(tmp_path))
    text = Path(record["path"]).read_text(encoding="utf-8")
    assert len(text) <= BODY_MAX_CHARS
    assert "件（切り詰め）" in text
    assert text.startswith(f"# Verimend escalation: run {run_id}\n")
    assert "x" * 201 not in text  # one claim is at most CLAIM_MAX_CHARS


def test_a_short_summary_has_no_cut_notice(conn, tmp_path: Path) -> None:
    run_id = _with_findings(conn, "partial")
    _, record = escalate_run(conn, run_id, "partial", _config(tmp_path))
    text = Path(record["path"]).read_text(encoding="utf-8")
    assert "切り詰め" not in text and "## findings_only" in text and "## リポジトリ" in text


# --- the pipeline and the CLI --------------------------------------------------

REPO = {"README.md": "# Demo\n\nThe service listens on port 8120.\n"}


@pytest.fixture
def source(tmp_path: Path, write_repo) -> tuple[Path, str]:
    root = tmp_path / "source"
    return root, write_repo(root, REPO)


def _checkout(source):
    root, commit = source

    def checkout(repo: str, dest: Path) -> str:
        shutil.copytree(root, dest)
        return commit

    return checkout


def _targets():
    return parse_targets(
        {"version": 1, "targets": [{"repo": "o/demo", "doc_globs": ["README.md"], "extractors": {"ports": True}}]}
    ).targets


def _pipeline(tmp_path, source, make_session, escalate):
    migrate(tmp_path / "p.sqlite3")
    with connection(tmp_path / "p.sqlite3") as c:
        result = run_pipeline(c, _targets(), _checkout(source), make_session, escalate=escalate)
        return result, _row(c, result.run_id)


def test_the_pipeline_escalates_a_failed_run_and_keeps_it_failed(tmp_path, source) -> None:
    config = _blocked(tmp_path)  # the save fails too: still failed
    result, (status, stats) = _pipeline(
        tmp_path, source, lambda: session(FakeClient(by_chunk=lambda s: http(401)))[0],
        lambda c, run_id, st: escalate_run(c, run_id, st, config),
    )
    assert result.status == status == "failed"
    assert stats["escalation"]["reasons"] == ["run_status"] and stats["escalation"]["error"]
    assert result.stats["escalation"] == stats["escalation"]


def test_a_propagating_error_is_escalated_and_still_propagates(tmp_path, source, monkeypatch) -> None:
    def boom(*a):
        raise RuntimeError("reconciler bug")

    monkeypatch.setattr(pipeline_module, "reconcile", boom)
    config = _config(tmp_path)
    migrate(tmp_path / "p.sqlite3")
    with connection(tmp_path / "p.sqlite3") as c:
        with pytest.raises(RuntimeError, match="reconciler bug"):
            run_pipeline(c, _targets(), _checkout(source), lambda: session(FakeClient(by_chunk=lambda s: "[]"))[0],
                         escalate=lambda conn, run_id, st: escalate_run(conn, run_id, st, config))
        status, stats = c.execute("SELECT status, stats_json FROM crawl_run").fetchone()
    assert status == "failed" and json.loads(stats)["escalation"]["reasons"] == ["run_status"]
    assert Path(json.loads(stats)["escalation"]["path"]).is_file()


def test_an_escalation_that_raises_leaves_the_run_as_it_finished(tmp_path, source) -> None:
    def broken(conn, run_id, status):
        raise RuntimeError("escalation bug")

    result, (status, stats) = _pipeline(
        tmp_path, source, lambda: session(FakeClient(by_chunk=lambda s: "[]"))[0], broken
    )
    # M4 (c2): the run keeps its status, and the failure itself is recorded (G2).
    assert result.status == status == "succeeded"
    assert stats["escalation"] == {"needed": True, "reasons": ["escalation_error"], "path": None,
                                   "error": "RuntimeError"}


@pytest.mark.parametrize("mode", [None, "off", "file"])
def test_cli_run_writes_the_summary_only_with_file(tmp_path, source, monkeypatch, capsys, mode) -> None:
    targets = tmp_path / "targets.yaml"
    targets.write_text(
        "version: 1\ntargets:\n  - repo: o/demo\n    doc_globs: [README.md]\n    extractors: {ports: true}\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("VERIMEND_DB_PATH", str(tmp_path / "cli.sqlite3"))
    monkeypatch.setenv("VERIMEND_TARGETS_PATH", str(targets))
    monkeypatch.setenv("VERIMEND_MEND_ARTEFACT_DIR", str(tmp_path / "art"))
    monkeypatch.delenv("VERIMEND_LEXORA_URL", raising=False)  # the run fails: a reason to escalate
    if mode is None:
        monkeypatch.delenv("VERIMEND_ESCALATE", raising=False)
    else:
        monkeypatch.setenv("VERIMEND_ESCALATE", mode)
    monkeypatch.setattr(cli, "github_checkout", lambda *a: _checkout(source))
    assert cli.main(["run"]) == 1
    capsys.readouterr()
    with connection(tmp_path / "cli.sqlite3") as c:
        (run_id, status, stats) = c.execute("SELECT id, status, stats_json FROM crawl_run").fetchone()
    assert status == "failed"
    written = escalation_path(tmp_path / "art", run_id).is_file()
    assert written is (mode == "file")
    assert ("escalation" in json.loads(stats)) is (mode == "file")
