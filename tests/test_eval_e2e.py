"""run_e2e and ``python -m verimend.eval`` (design 8): extractor + reconciler on the golden set."""

from __future__ import annotations

import json
import shutil
from collections import deque
from pathlib import Path

import pytest
from extractor_fakes import FakeClient, chunk_start, http, session

from verimend.eval import __main__ as eval_cli
from verimend.eval import golden
from verimend.eval.e2e import run_e2e
from verimend.eval.golden import GOLDEN_DIR, load_case
from verimend.extractor import Completion, ExtractorAborted, ExtractorConfigError
from verimend.reconciler import JudgeAborted, JudgeConfigError, JudgeSession

RECORDED = Path(__file__).parent / "data" / "extractor" / "ctl-01-ports.recorded.json"


class Replay(FakeClient):
    """Answers each chunk with the response recorded from Lexora for it."""

    def __init__(self, recording: dict) -> None:
        super().__init__()
        self.by_start = {r["lines"][0]: r for r in recording["responses"] if r["attempt"] == 0}

    def complete(self, messages, tier):
        self.calls.append(messages)
        r = self.by_start[chunk_start(messages)]
        return Completion(text=r["content"], model=r["model"])


def test_a_golden_case_through_run_e2e_with_recorded_lexora_responses() -> None:
    recording = json.loads(RECORDED.read_text(encoding="utf-8"))
    case = load_case(GOLDEN_DIR / recording["case"])
    s, _ = session(Replay(recording), strict=True)
    result = run_e2e(case, s)
    assert result.extract["failed_chunks"] == []
    assert result.score.layer == "deterministic"
    assert result.score.extraction_recall == 1.0
    assert result.score.total.agree == len(case.claims)
    assert result.score.mismatches == [] and result.score.extra == 0
    # D1 (T-verimend-checker-subject-binding): no ctl-01 port fact names its service, so all defer.
    assert all((p.result, p.source) == (None, "none") for p in result.predictions)


def test_run_e2e_refuses_a_non_strict_session() -> None:
    s, _ = session(FakeClient(), strict=False)
    with pytest.raises(ValueError):
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)


@pytest.fixture
def no_score(monkeypatch):
    called = []
    monkeypatch.setattr(golden, "score", lambda *a, **k: called.append(a))
    return called


def test_a_configuration_error_propagates_and_nothing_is_scored(no_score) -> None:
    s, _ = session(FakeClient(http(401)), strict=True)
    with pytest.raises(ExtractorConfigError):
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert no_score == []


def test_one_transient_chunk_failure_aborts_and_nothing_is_scored(no_score) -> None:
    s, _ = session(FakeClient(by_chunk=lambda start: http(429) if start > 1 else "[]"), strict=True)
    with pytest.raises(ExtractorAborted):
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert no_score == []


def test_three_transient_failures_abort_and_nothing_is_scored(no_score) -> None:
    s, _ = session(FakeClient(by_chunk=lambda start: http(503)), strict=True)
    with pytest.raises(ExtractorAborted):
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert no_score == []


def test_an_unwaitable_retry_after_aborts_and_nothing_is_scored(no_score) -> None:
    s, _ = session(FakeClient(http(429, "9999")), strict=True)
    with pytest.raises(ExtractorAborted):
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert no_score == []


def test_permanent_failures_are_scored_as_lost_recall() -> None:
    s, _ = session(FakeClient(by_chunk=lambda start: http(422)), strict=True)
    result = run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert {f["error"] for f in result.extract["failed_chunks"]} == {"http_422"}
    assert result.score.extraction_recall == 0.0


def test_eval_cli_without_lexora_url_raises_before_scoring(monkeypatch, no_score) -> None:
    monkeypatch.delenv("VERIMEND_LEXORA_URL", raising=False)
    with pytest.raises(ExtractorConfigError) as info:
        eval_cli.main(["--case", "ctl-01-ports"])
    assert info.value.reason == "lexora_url_unset"
    assert no_score == []


# ------------------------------------------------------- the final layer (M2c)

RECORDED_FINAL = Path(__file__).parent / "data" / "reconciler" / "trap-04-negated-historical.recorded.json"


class JudgeReplay(FakeClient):
    """Answers each claim with the judgements recorded from Lexora for it (keyed by the claim text),
    one per call in ``attempt`` order, so a recorded retry is replayed as a retry."""

    def __init__(self, recording: dict) -> None:
        super().__init__()
        self.by_claim: dict[str, deque[dict]] = {}
        for r in sorted(recording["judge_responses"], key=lambda r: r["attempt"]):
            self.by_claim.setdefault(r["claim"], deque()).append(r)

    def complete(self, messages, tier):
        self.calls.append(messages)
        r = self.by_claim[messages[1]["content"].splitlines()[1]].popleft()
        return Completion(text=r["content"], model=r["model"])


def _judge(client, **kwargs):
    return JudgeSession(client, prompt="judge prompt", sleep=lambda s: None, strict=True, **kwargs)


def test_the_final_layer_through_run_e2e_with_recorded_lexora_responses() -> None:
    recording = json.loads(RECORDED_FINAL.read_text(encoding="utf-8"))
    case = load_case(GOLDEN_DIR / recording["case"])
    s, _ = session(Replay(recording), strict=True)
    judge_client = JudgeReplay(recording)
    result = run_e2e(case, s, _judge(judge_client))
    assert result.score.layer == "deterministic" and result.score.total.agree == len(case.claims)
    assert result.final_score.layer == "final"
    assert result.final_score.extraction_recall == 1.0
    # As recorded: c3 (negated 8000) and c5 (removed command, no candidate facts) end unverifiable.
    assert result.final_score.total.agree == 3
    assert sorted(m.claim_id for m in result.final_score.mismatches) == ["c3", "c5"]
    # c5 had no candidate facts: no call. Since D1 (T-verimend-checker-subject-binding) c2 and the
    # extra line-5 claim ("Port 8000 is the GPU metrics exporter.") defer to the judge too; the latter's
    # first answer is invalid (``fact_id``) and is retried once, as recorded.
    assert len(judge_client.calls) == 6
    assert result.reconcile["llm_verified"] == 4 and result.reconcile["llm_unverifiable"] == 2
    assert result.reconcile["deferred"] == 0


def _trap04_extraction():
    """trap-04 (four claims the checkers defer) and a strict session replaying its recorded extraction."""
    recording = json.loads(RECORDED_FINAL.read_text(encoding="utf-8"))
    return load_case(GOLDEN_DIR / recording["case"]), session(Replay(recording), strict=True)[0]


@pytest.mark.parametrize("status", [401, 404])
def test_a_judge_configuration_error_propagates_and_nothing_is_scored(no_score, status) -> None:
    case, s = _trap04_extraction()
    with pytest.raises(JudgeConfigError):
        run_e2e(case, s, _judge(FakeClient(http(status))))
    assert no_score == []


def test_a_judge_transient_failure_aborts_and_nothing_is_scored(no_score) -> None:
    case, s = _trap04_extraction()
    with pytest.raises(JudgeAborted):
        run_e2e(case, s, _judge(FakeClient(http(503), http(503))))
    assert no_score == []


def test_three_400s_from_the_judge_abort_and_nothing_is_scored(no_score) -> None:
    case, s = _trap04_extraction()
    with pytest.raises(JudgeAborted) as info:
        run_e2e(case, s, _judge(FakeClient(http(400), http(400), http(400))))
    assert info.value.reason == "permanent_http_streak"
    assert no_score == []


def test_an_extraction_404_is_a_configuration_error_and_nothing_is_scored(no_score) -> None:
    s, _ = session(FakeClient(http(404)), strict=True)
    with pytest.raises(ExtractorConfigError) as info:
        run_e2e(load_case(GOLDEN_DIR / "ctl-01-ports"), s)
    assert info.value.reason == "http_404"
    assert no_score == []


def test_three_400s_in_extraction_abort_and_nothing_is_scored(no_score, tmp_path) -> None:
    # The golden cases are one or two chunks; give a copy of ctl-01 two more sections.
    case_dir = tmp_path / "ctl-01-ports"
    shutil.copytree(GOLDEN_DIR / "ctl-01-ports", case_dir)
    with (case_dir / "doc.md").open("a", encoding="utf-8") as doc:
        doc.write("\n# Extra one\n\nx\n\n# Extra two\n\ny\n")
    s, _ = session(FakeClient(by_chunk=lambda start: http(400)), strict=True)
    with pytest.raises(ExtractorAborted) as info:
        run_e2e(load_case(case_dir), s)
    assert info.value.reason == "permanent_http_streak"
    assert no_score == []


def test_run_e2e_refuses_a_non_strict_judge() -> None:
    case, s = _trap04_extraction()
    with pytest.raises(ValueError):
        run_e2e(case, s, JudgeSession(FakeClient(), prompt="p", strict=False))


def test_eval_cli_on_an_empty_golden_set_says_so_and_exits_non_zero(tmp_path, capsys, no_score) -> None:
    assert eval_cli.main(["--root", str(tmp_path)]) != 0
    assert f"no golden cases under {tmp_path}" in capsys.readouterr().err
    assert no_score == []


# ------------------------------------------- claim id and verdict method


def _trap04_with_a_declared_mcp_port(tmp_path: Path) -> Path:
    """trap-04 with the 8114 fact rewritten as ``MAGICKIT_MCP_PORT=8114``. With
    :func:`_c2_names_magickit_mcp`, c2 is decided by ``check_port`` (Form K) while the other
    claims still go to the judge: both verdict paths."""
    case_dir = tmp_path / "trap-04-negated-historical"
    shutil.copytree(GOLDEN_DIR / "trap-04-negated-historical", case_dir)
    facts = json.loads((case_dir / "facts.json").read_text(encoding="utf-8"))
    (fact,) = [f for f in facts if f["key"] == "port:8114@config/magickit_config.yaml"]
    fact["content"]["context"] = "MAGICKIT_MCP_PORT=8114"
    (case_dir / "facts.json").write_text(json.dumps(facts), encoding="utf-8")
    gold = json.loads((case_dir / "gold.json").read_text(encoding="utf-8"))
    (c2,) = [c for c in gold["claims"] if c["id"] == "c2"]
    c2["deterministic"] = "verified"
    (case_dir / "gold.json").write_text(json.dumps(gold), encoding="utf-8")
    return case_dir


def _c2_names_magickit_mcp(recording: dict) -> dict:
    """The recorded extraction with c2's service ("MCP server", which no declaration form can
    read) replaced by ``magickit-mcp``."""
    for r in recording["responses"]:
        claims = json.loads(r["content"])
        for c in claims:
            if c["text"] == "The MCP server now listens on port 8114.":
                c["subject"]["service"] = "magickit-mcp"
        r["content"] = json.dumps(claims)
    return recording


def test_final_predictions_carry_the_claim_id_and_the_verdict_method(tmp_path) -> None:
    recording = _c2_names_magickit_mcp(json.loads(RECORDED_FINAL.read_text(encoding="utf-8")))
    case = load_case(_trap04_with_a_declared_mcp_port(tmp_path))
    s, _ = session(Replay(recording), strict=True)
    result = run_e2e(case, s, _judge(JudgeReplay(recording)))
    assert [p.claim_id for p in result.final_predictions] == [p.claim_id for p in result.predictions]
    # The judge only answers claims the checkers left without a verdict; a checker's verdict keeps its method.
    for before, after in zip(result.predictions, result.final_predictions):
        if before.source == "none":
            assert after.source == "llm"
        else:
            assert (after.claim_id, after.source, after.result) == (before.claim_id, "deterministic", before.result)
    assert {p.source for p in result.predictions} == {"deterministic", "none"}
    assert [p.result for p in result.final_predictions if p.source == "deterministic"] == ["verified"]
    assert all(isinstance(p.claim_id, int) for p in result.final_predictions)


def _bare_db(method: str | None, evidence_json: str = "{}", subject_json: str | None = None):
    """claim / verdict tables without migration 0002's CHECK, so that an unexpected method can be stored."""
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute(
        "CREATE TABLE claim (id INTEGER PRIMARY KEY, run_id INTEGER, anchor_start INTEGER, anchor_end INTEGER,"
        " claim_type TEXT, subject_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE verdict (id INTEGER PRIMARY KEY, claim_id INTEGER, result TEXT, method TEXT, evidence_json TEXT)"
    )
    conn.execute("INSERT INTO claim VALUES (1, 1, 3, 3, 'port', ?)", (subject_json,))
    conn.execute("INSERT INTO verdict VALUES (1, 1, 'stale', ?, ?)", (method, evidence_json))
    return conn


@pytest.mark.parametrize("method", ["heavy", "", None, "LLM"])
def test_predictions_refuses_an_unexpected_verdict_method(method) -> None:
    from verimend.eval.e2e import _predictions

    with pytest.raises(ValueError, match="verdict.method"):
        _predictions(_bare_db(method), 1, {})


@pytest.mark.parametrize("method", ["deterministic", "llm"])
def test_predictions_reads_the_two_known_methods(method) -> None:
    from verimend.eval.e2e import _predictions

    (p,) = _predictions(_bare_db(method), 1, {})
    assert (p.claim_id, p.method, p.source, p.result) == (1, method, method, "stale")


def test_predictions_carry_the_subject_and_the_downgrade_reason() -> None:
    from verimend.eval.e2e import _predictions

    subject = '{"polarity": "current", "env": "PINE_EXPORT_DIR"}'
    evidence = json.dumps({"judge": "llm", "fact_ids": [], "downgraded": True, "downgrade_reason": "subject_untied"})
    (p,) = _predictions(_bare_db("llm", evidence, subject), 1, {})
    assert (p.subject_json, p.downgrade_reason) == (subject, "subject_untied")
    assert p.model_dump(mode="json")["downgrade_reason"] == "subject_untied"
    (q,) = _predictions(_bare_db("llm", json.dumps({"judge": "llm", "fact_ids": []})), 1, {})
    assert (q.subject_json, q.downgrade_reason) == (None, None)
