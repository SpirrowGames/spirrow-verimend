"""The reconciler's LLM stage (verimend/reconciler/llm.py, design 5.3, M2c). The LLM is a fake."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from extractor_fakes import FakeClient, http, transport

from verimend.collector.facts import canonical_json
from verimend.db import connection, migrate
from verimend.reconciler import JudgeAborted, JudgeConfigError, JudgeSession, judge_deferred, reconcile
from verimend.reconciler.llm import ClaimToJudge, validate_judgment
from verimend.reconciler.retrieval import FactDoc
from verimend.settings import Settings

REPO = "SpirrowGames/spirrow-magickit"


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    db = tmp_path / "verimend.sqlite3"
    migrate(db)
    with connection(db) as c:
        yield c


def _run(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "INSERT INTO crawl_run (started_at, status, stats_json) VALUES ('2026-10-23T00:00:00Z', 'running', '{}')"
    ).lastrowid


def _fact(conn: sqlite3.Connection, run_id: int, content: dict[str, Any], repo: str = REPO) -> int:
    return conn.execute(
        "INSERT INTO fact (run_id, source_kind, source_ref, content, content_hash) VALUES (?, 'file', ?, ?, 'h')",
        (run_id, f"{repo}@abc:src/x.py:1", canonical_json(content)),
    ).lastrowid


def _claim(
    conn: sqlite3.Connection, run_id: int, text: str, claim_type: str = "behavior", subject: Any = None
) -> int:
    subject_json = subject if subject is None or isinstance(subject, str) else json.dumps(subject)
    return conn.execute(
        "INSERT INTO claim (run_id, doc_repo, doc_path, anchor_start, anchor_end, text, claim_type, subject_json)"
        " VALUES (?, ?, 'README.md', 3, 3, ?, ?, ?)",
        (run_id, REPO, text, claim_type, subject_json),
    ).lastrowid


def _verdict(conn: sqlite3.Connection, claim_id: int) -> tuple[str, str, dict] | None:
    row = conn.execute(
        "SELECT result, method, evidence_json FROM verdict WHERE claim_id = ?", (claim_id,)
    ).fetchone()
    return None if row is None else (row[0], row[1], json.loads(row[2]))


def _stats(conn: sqlite3.Connection, run_id: int) -> dict[str, Any]:
    (stats_json,) = conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (run_id,)).fetchone()
    return json.loads(stats_json)["reconcile"]


def _judge(client: Any, **kwargs: Any) -> JudgeSession:
    kwargs.setdefault("prompt", "judge prompt")
    return JudgeSession(client, sleep=lambda s: None, **kwargs)


def answer(result: str, fact_ids: list[int], reason: str = "because") -> str:
    return json.dumps({"result": result, "fact_ids": fact_ids, "reason": reason})


def _setup(conn, n_claims: int = 1) -> tuple[int, int, list[int]]:
    """A run with one fact about the health check and ``n_claims`` claims that match it."""
    run = _run(conn)
    fact = _fact(conn, run, {"extractor": "entrypoints", "kind": "console_script", "name": "magickit-health"})
    claims = [_claim(conn, run, f"magickit-health reports status {i}") for i in range(n_claims)]
    conn.commit()
    return run, fact, claims


def _both_stages(conn, run, judge) -> dict:
    reconcile(conn, run)
    return judge_deferred(conn, run, judge)


# ------------------------------------------------------------- retrieval


def test_japanese_claim_reaches_the_llm_instead_of_no_candidates(conn) -> None:
    run = _run(conn)
    fact = _fact(conn, run, {"extractor": "config_keys", "description": "設定ファイルの場所"})
    claim = _claim(conn, run, "設定ファイルは var に置く")
    conn.commit()
    client = FakeClient(answer("verified", [fact]))
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 1
    assert _verdict(conn, claim)[0] == "verified"


def test_no_candidate_facts_settles_unverifiable_without_calling_the_llm(conn) -> None:
    run = _run(conn)
    _fact(conn, run, {"extractor": "ports", "port": 8113})
    claim = _claim(conn, run, "deployments are approved by a human")
    conn.commit()
    client = FakeClient()
    passed = _both_stages(conn, run, _judge(client))
    assert client.calls == []
    assert _verdict(conn, claim) == ("unverifiable", "llm", {"judge": "llm", "reason": "no_candidate_facts"})
    assert passed["no_candidates"] == 1


def test_facts_of_another_repository_are_not_candidates(conn) -> None:
    run = _run(conn)
    _fact(conn, run, {"name": "magickit-health"}, repo="SpirrowGames/spirrow-voxelworld")
    claim = _claim(conn, run, "magickit-health exists")
    conn.commit()
    client = FakeClient()
    _both_stages(conn, run, _judge(client))
    assert client.calls == [] and _verdict(conn, claim)[2]["reason"] == "no_candidate_facts"


# ------------------------------------------------------------- judgement


def test_a_verdict_is_written_with_method_llm_and_its_evidence(conn) -> None:
    run, fact, (claim,) = _setup(conn)
    client = FakeClient(answer("stale", [fact], "the command is named differently"))
    _both_stages(conn, run, _judge(client, tier="light"))
    assert _verdict(conn, claim) == (
        "stale",
        "llm",
        {"judge": "llm", "tier": "light", "fact_ids": [fact], "reason": "the command is named differently"},
    )
    prompt = client.calls[0][1]["content"]
    assert "magickit-health reports status 0" in prompt and f'"fact_id": {fact}' in prompt
    assert "README.md, lines 3-3" in prompt
    stats = _stats(conn, run)
    assert stats["llm_stale"] == 1 and stats["stale"] == 1 and stats["deferred"] == 0
    assert stats["llm_failed"] == [] and "llm_aborted" not in stats


def test_a_long_fact_is_cut_to_1500_characters_in_the_prompt(conn) -> None:
    run = _run(conn)
    _fact(conn, run, {"name": "magickit-health", "blob": "x" * 5000})
    _claim(conn, run, "magickit-health exists")
    conn.commit()
    client = FakeClient(answer("unverifiable", []))
    _both_stages(conn, run, _judge(client))
    assert "...(truncated)" in client.calls[0][1]["content"]
    assert "x" * 1600 not in client.calls[0][1]["content"]


def test_reason_is_cut_to_300_characters(conn) -> None:
    run, fact, (claim,) = _setup(conn)
    _both_stages(conn, run, _judge(FakeClient(answer("verified", [fact], "r" * 1000))))
    assert len(_verdict(conn, claim)[2]["reason"]) == 300


@pytest.mark.parametrize(
    "bad",
    ["not json", "[]", '{"result": "verified", "fact_ids": []}', '{"result": "maybe", "fact_ids": [], "reason": ""}',
     '{"result": "stale", "fact_ids": ["1"], "reason": ""}', '{"result": "stale", "fact_ids": [1], "reason": 3}'],
    ids=["not-json", "array", "missing-key", "unknown-result", "string-id", "reason-type"],
)
def test_a_frame_violation_is_retried_once_with_the_violations(conn, bad: str) -> None:
    run, fact, (claim,) = _setup(conn)
    client = FakeClient(bad, answer("verified", [fact]))
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 2
    assert "rejected" in client.calls[1][-1]["content"]
    assert _verdict(conn, claim)[0] == "verified"


def test_a_frame_violation_twice_leaves_the_claim_deferred_and_records_it(conn) -> None:
    run, fact, (claim,) = _setup(conn)
    _both_stages(conn, run, _judge(FakeClient("x", "y")))
    assert _verdict(conn, claim) is None
    stats = _stats(conn, run)
    assert stats["llm_failed"] == [{"claim_id": claim, "error": "schema"}]
    assert stats["deferred"] == 1


def test_a_code_fence_around_the_object_is_tolerated() -> None:
    parsed, errors = validate_judgment('```json\n{"result": "verified", "fact_ids": [1], "reason": "x"}\n```')
    assert errors == [] and parsed["result"] == "verified"


# ------------------------------------------------------ hallucination guard


def test_fact_ids_that_were_not_offered_are_dropped(conn) -> None:
    run, fact, (claim,) = _setup(conn)
    _both_stages(conn, run, _judge(FakeClient(answer("stale", [fact, 9999]))))
    assert _verdict(conn, claim)[2]["fact_ids"] == [fact]


@pytest.mark.parametrize("result", ["stale", "verified"])
def test_a_verdict_without_evidence_is_downgraded_to_unverifiable(conn, result: str) -> None:
    run, fact, (claim,) = _setup(conn)
    _both_stages(conn, run, _judge(FakeClient(answer(result, [9999]))))
    got, method, evidence = _verdict(conn, claim)
    assert (got, method) == ("unverifiable", "llm")
    assert evidence["downgraded"] is True and evidence["fact_ids"] == []
    assert evidence["downgrade_reason"] == "no_evidence"
    stats = _stats(conn, run)
    assert stats["llm_downgraded"] == 1 and stats["llm_unverifiable"] == 1


def test_unverifiable_without_evidence_is_not_a_downgrade(conn) -> None:
    run, fact, (claim,) = _setup(conn)
    _both_stages(conn, run, _judge(FakeClient(answer("unverifiable", []))))
    assert "downgraded" not in _verdict(conn, claim)[2]


# ------------------------------------------------ what reaches the judge


def test_an_invalid_subject_never_reaches_the_llm(conn) -> None:
    run = _run(conn)
    _fact(conn, run, {"extractor": "ports", "port": 8113})
    claim = _claim(conn, run, "listens on 8113", "port", '{"polarity": "current", "port": "8113"}')
    conn.commit()
    client = FakeClient()
    _both_stages(conn, run, _judge(client))
    assert client.calls == []
    assert _verdict(conn, claim)[:2] == ("unverifiable", "deterministic")


def test_a_deterministically_decided_claim_is_not_judged_again(conn) -> None:
    run = _run(conn)
    _fact(conn, run, {"extractor": "ports", "port": 8113})
    decided = _claim(conn, run, "listens on 8113", "port", {"polarity": "current", "port": 8113, "service": None})
    deferred = _claim(conn, run, "port 8113 used to be 8000", "port",
                      {"polarity": "historical", "port": 8000, "service": None})
    conn.commit()
    client = FakeClient(answer("unverifiable", []))
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 1 and "used to be" in client.calls[0][1]["content"]
    assert _verdict(conn, decided)[:2] == ("verified", "deterministic")
    assert _verdict(conn, deferred)[:2] == ("unverifiable", "llm")


# --------------------------------------------------------- failure classes


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_configuration_error_stops_the_stage_and_keeps_earlier_verdicts(conn, status: int) -> None:
    run, fact, claims = _setup(conn, 3)
    client = FakeClient(answer("verified", [fact]), http(status))
    passed = _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 2  # the third claim is never sent
    assert _verdict(conn, claims[0])[0] == "verified"
    assert _verdict(conn, claims[1]) is None and _verdict(conn, claims[2]) is None
    stats = _stats(conn, run)
    assert stats["llm_config_error"] == {"status": status, "at_claim": claims[1]}
    assert stats["deferred"] == 2 and passed["skipped"] == 2


def test_a_transient_failure_is_retried_once_then_fails_the_claim(conn) -> None:
    run, fact, claims = _setup(conn, 2)
    client = FakeClient(http(503), transport(), answer("verified", [fact]))
    _both_stages(conn, run, _judge(client))
    assert _verdict(conn, claims[0]) is None and _verdict(conn, claims[1])[0] == "verified"
    assert _stats(conn, run)["llm_failed"] == [{"claim_id": claims[0], "error": "transport"}]


def test_three_transient_claim_failures_in_a_row_abort(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(*[http(503)] * 6)
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 6  # claim 4 is never sent
    stats = _stats(conn, run)
    assert stats["llm_aborted"] == {"reason": "consecutive_transient_failures", "at_claim": claims[2]}
    assert stats["deferred"] == 4 and len(stats["llm_failed"]) == 3


def test_an_unwaitable_retry_after_aborts_at_once(conn) -> None:
    run, fact, claims = _setup(conn, 2)
    client = FakeClient(http(429, "3600"))
    _both_stages(conn, run, _judge(client, retry_after_max_s=120))
    assert len(client.calls) == 1
    assert _stats(conn, run)["llm_aborted"] == {
        "reason": "retry_after_exceeds_max", "at_claim": claims[0], "retry_after_s": 3600,
    }


def test_three_permanent_4xx_in_a_row_abort_and_stop_calling(conn) -> None:
    run, fact, claims = _setup(conn, 5)
    client = FakeClient(http(400), http(400), http(400))
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 3  # claims 4 and 5 are never sent
    stats = _stats(conn, run)
    assert stats["llm_aborted"] == {"reason": "permanent_http_streak", "at_claim": claims[2], "status": 400}
    assert [f["error"] for f in stats["llm_failed"]] == ["http_400"] * 3


def test_a_success_resets_the_permanent_streak(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(http(400), answer("verified", [fact]), http(400), http(400))
    _both_stages(conn, run, _judge(client))
    assert "llm_aborted" not in _stats(conn, run) and len(client.calls) == 4


def test_schema_failures_are_not_in_the_permanent_streak(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(http(400), "x", "y", "x", "y", http(400))
    _both_stages(conn, run, _judge(client))
    stats = _stats(conn, run)
    assert "llm_aborted" not in stats
    assert [f["error"] for f in stats["llm_failed"]] == ["http_400", "schema", "schema", "http_400"]


# ------------------------------------------- permanent schema streak (msg-203)

BAD = ("x", "y")  # one claim whose judgement stays malformed after the correction request


def test_three_schema_failures_in_a_row_abort_with_their_own_reason(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(*BAD, *BAD, *BAD, answer("verified", [fact]))
    _both_stages(conn, run, _judge(client))
    assert len(client.calls) == 6  # claim 4 is never sent
    stats = _stats(conn, run)
    assert stats["llm_aborted"] == {"reason": "permanent_schema_streak", "at_claim": claims[2]}  # no status
    assert [f["error"] for f in stats["llm_failed"]] == ["schema"] * 3


def test_strict_schema_streak_chains_the_third_failure(conn) -> None:
    from verimend.llm_policy import Permanent

    run, fact, claims = _setup(conn, 3)
    with pytest.raises(JudgeAborted) as info:
        _both_stages(conn, run, _judge(FakeClient(*BAD, *BAD, *BAD), strict=True))
    assert info.value.reason == "permanent_schema_streak"
    assert set(info.value.detail) == {"reason", "at_claim"}
    assert isinstance(info.value.__cause__, Permanent) and info.value.__cause__.error == "schema"


def test_a_well_formed_judgement_resets_the_schema_streak(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(*BAD, answer("verified", [fact]), *BAD, *BAD)
    _both_stages(conn, run, _judge(client))
    stats = _stats(conn, run)
    assert "llm_aborted" not in stats and len(client.calls) == 7


def test_an_http_4xx_does_not_reset_the_schema_streak(conn) -> None:
    run, fact, claims = _setup(conn, 5)
    client = FakeClient(*BAD, http(400), *BAD, *BAD)
    _both_stages(conn, run, _judge(client))
    stats = _stats(conn, run)
    assert stats["llm_aborted"] == {"reason": "permanent_schema_streak", "at_claim": claims[3]}
    assert [f["error"] for f in stats["llm_failed"]] == ["schema", "http_400", "schema", "schema"]
    assert len(client.calls) == 7  # claim 5 is never sent


def test_a_schema_failure_resets_the_http_streak_and_does_not_abort_it(conn) -> None:
    run, fact, claims = _setup(conn, 4)
    client = FakeClient(http(400), *BAD, http(400), http(400))
    _both_stages(conn, run, _judge(client))
    stats = _stats(conn, run)
    assert "llm_aborted" not in stats
    assert [f["error"] for f in stats["llm_failed"]] == ["http_400", "schema", "http_400", "http_400"]


# ------------------------------------------------------------- strict (eval)


def test_strict_raises_a_config_error(conn) -> None:
    run, fact, _ = _setup(conn)
    with pytest.raises(JudgeConfigError) as info:
        _both_stages(conn, run, _judge(FakeClient(http(404)), strict=True))
    assert info.value.reason == "http_404"


def test_strict_raises_on_a_single_transient_claim_failure(conn) -> None:
    run, fact, _ = _setup(conn, 2)
    with pytest.raises(JudgeAborted):
        _both_stages(conn, run, _judge(FakeClient(http(503), http(503)), strict=True))


def test_strict_raises_on_a_permanent_streak(conn) -> None:
    run, fact, _ = _setup(conn, 3)
    with pytest.raises(JudgeAborted) as info:
        _both_stages(conn, run, _judge(FakeClient(http(400), http(400), http(400)), strict=True))
    assert info.value.reason == "permanent_http_streak"


def test_strict_keeps_a_single_permanent_failure_as_a_deferred_claim(conn) -> None:
    run, fact, claims = _setup(conn, 2)
    _both_stages(conn, run, _judge(FakeClient(http(422), answer("verified", [fact])), strict=True))
    assert _verdict(conn, claims[0]) is None and _verdict(conn, claims[1])[0] == "verified"


# ---------------------------------------------------------------- settings


def test_reconciler_tier_defaults_to_light_and_rejects_empty(monkeypatch) -> None:
    monkeypatch.delenv("VERIMEND_RECONCILER_TIER", raising=False)
    assert Settings().reconciler_tier == "light"
    monkeypatch.setenv("VERIMEND_RECONCILER_TIER", "")
    with pytest.raises(ValueError):
        Settings()


def test_the_judge_prompt_ships_with_the_package() -> None:
    from verimend.reconciler.llm import load_prompt

    prompt = load_prompt()
    assert "fact_ids" in prompt and "unverifiable" in prompt


# ----------------------------------- abort detail shape and cause (msg-176 / msg-178)


def test_strict_transient_abort_detail_has_the_abort_shape_and_chains_the_cause(conn) -> None:
    run, fact, claims = _setup(conn, 2)
    second = http(503)
    with pytest.raises(JudgeAborted) as info:
        _both_stages(conn, run, _judge(FakeClient(http(503), second), strict=True))
    detail = info.value.detail
    assert set(detail) == {"reason", "at_claim"} and detail["reason"] == "http_503"
    assert detail["at_claim"] in claims
    assert info.value.__cause__ is not None and info.value.__cause__.__cause__ is second
    assert "cause" not in detail
    json.dumps(detail)


def test_strict_permanent_streak_abort_has_the_same_keys_and_chains_the_third_failure(conn) -> None:
    run, fact, claims = _setup(conn, 3)
    third = http(400)
    with pytest.raises(JudgeAborted) as info:
        _both_stages(conn, run, _judge(FakeClient(http(400), http(400), third), strict=True))
    detail = info.value.detail
    assert set(detail) == {"reason", "at_claim", "status"} and detail["at_claim"] in claims
    assert info.value.__cause__.__cause__ is third
    assert "cause" not in detail
    json.dumps(detail)


def test_a_non_strict_abort_record_carries_no_cause(conn) -> None:
    run, fact, _ = _setup(conn, 3)
    _both_stages(conn, run, _judge(FakeClient(http(400), http(400), http(400))))
    assert set(_stats(conn, run)["llm_aborted"]) == {"reason", "at_claim", "status"}


def test_a_non_strict_abort_logs_the_cause_traceback(conn, caplog) -> None:
    run, fact, _ = _setup(conn, 3)
    third = http(400)
    with caplog.at_level("ERROR"):
        _both_stages(conn, run, _judge(FakeClient(http(400), http(400), third)))
    (record,) = [r for r in caplog.records if r.getMessage().startswith("LLM judge aborted")]
    assert record.exc_info is not None and record.exc_info[1].__cause__ is third


# ---------------------------------------------------- open-signature guard

TOOL_SUBJECT = {"polarity": "current", "tool": "run_workflow", "param": "timeout"}


def _schema(fact_id: int, tool: str = "run_workflow", params=("workflow",), open_parameters: Any = True) -> FactDoc:
    content: dict[str, Any] = {
        "extractor": "mcp_schema",
        "tool": tool,
        "parameters": None if params is None else [{"name": p} for p in params],
    }
    if open_parameters is not ...:
        content["open_parameters"] = open_parameters
    return FactDoc(fact_id, "tool_schema", content)


def _param_claim(subject: Any = TOOL_SUBJECT) -> ClaimToJudge:
    return ClaimToJudge(
        1, REPO, "README.md", (4, 4), "run_workflow takes timeout", "parameter", json.dumps(subject)
    )


def _judged(candidates: list[FactDoc], fact_ids: list[int], result: str = "stale", subject: Any = TOOL_SUBJECT):
    return _judge(FakeClient(answer(result, fact_ids))).judge(_param_claim(subject), candidates)


@pytest.mark.parametrize(
    "schema",
    [
        _schema(10),  # **kwargs / *args
        _schema(10, open_parameters=None),  # the function could not be resolved
        _schema(10, params=None, open_parameters=None),
        _schema(10, open_parameters=...),  # a fact older than the key: unknown
    ],
    ids=["open", "null", "unresolved", "key-missing"],
)
def test_open_signature_guard_downgrades_a_stale_resting_only_on_an_open_list(schema: FactDoc) -> None:
    judged = _judged([schema], [10])
    assert judged.result == "unverifiable"
    assert judged.evidence["downgraded"] is True
    assert judged.evidence["downgrade_reason"] == "open_parameters"
    assert judged.evidence["fact_ids"] == [10]


def test_open_signature_guard_downgrades_when_every_cited_fact_is_an_open_list() -> None:
    judged = _judged([_schema(10), _schema(11, params=("workflow", "name"))], [10, 11])
    assert judged.result == "unverifiable" and judged.evidence["downgrade_reason"] == "open_parameters"


def test_open_signature_guard_keeps_a_stale_with_other_evidence() -> None:
    removed = FactDoc(11, "file", {"extractor": "changelog", "text": "run_workflow: the timeout parameter was removed"})
    judged = _judged([_schema(10), removed], [10, 11])
    assert judged.result == "stale"
    assert "downgraded" not in judged.evidence and "downgrade_reason" not in judged.evidence


@pytest.mark.parametrize(
    "other",
    [
        _schema(11, tool="notify"),  # another tool's schema
        _schema(11, params=("workflow", "timeout")),  # a definition that lists the param
        _schema(11, open_parameters=False),  # a closed definition
    ],
    ids=["other-tool", "lists-param", "closed"],
)
def test_open_signature_guard_keeps_a_stale_when_one_cited_fact_is_outside_the_condition(other: FactDoc) -> None:
    judged = _judged([_schema(10), other], [10, 11])
    assert judged.result == "stale" and "downgrade_reason" not in judged.evidence


def test_open_signature_guard_keeps_a_stale_on_a_closed_signature() -> None:
    judged = _judged([_schema(10, open_parameters=False)], [10])
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_open_signature_guard_keeps_a_stale_when_the_list_has_the_param() -> None:
    judged = _judged([_schema(10, params=("workflow", "timeout"))], [10])
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_open_signature_guard_ignores_an_env_subject() -> None:
    # The env fact keeps the subject-tie guard (below) out of the way: this
    # test is about the open-signature guard only.
    env = FactDoc(11, "config", {"extractor": "config_keys", "env": "MAGICKIT_TIMEOUT", "default": "30"})
    judged = _judged([_schema(10), env], [10, 11], subject={"polarity": "current", "env": "MAGICKIT_TIMEOUT"})
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_open_signature_guard_ignores_another_claim_type() -> None:
    claim = ClaimToJudge(1, REPO, "README.md", (4, 4), "run_workflow times out", "behavior", None)
    judged = _judge(FakeClient(answer("stale", [10]))).judge(claim, [_schema(10)])
    assert judged.result == "stale" and "downgraded" not in judged.evidence


@pytest.mark.parametrize("result", ["verified", "unverifiable"])
def test_open_signature_guard_touches_only_a_stale(result: str) -> None:
    judged = _judged([_schema(10)], [10], result=result)
    assert judged.result == result and "downgrade_reason" not in judged.evidence


def test_open_signature_guard_leaves_an_evidence_less_stale_to_the_hallucination_guard() -> None:
    judged = _judged([_schema(10)], [9999])
    assert judged.result == "unverifiable" and judged.evidence["fact_ids"] == []
    # The hallucination guard's reason, not the open-signature guard's.
    assert judged.evidence["downgraded"] is True and judged.evidence["downgrade_reason"] == "no_evidence"


def test_open_signature_guard_is_written_and_counted_through_the_stage(conn) -> None:
    run = _run(conn)
    fact = conn.execute(
        "INSERT INTO fact (run_id, source_kind, source_ref, content, content_hash) VALUES (?, 'tool_schema', ?, ?, 'h')",
        (
            run,
            f"{REPO}@abc:src/magickit/mcp/tools/workflow.py:40",
            canonical_json(_schema(0).content),
        ),
    ).lastrowid
    claim = _claim(conn, run, "run_workflow takes a timeout", "parameter", TOOL_SUBJECT)
    conn.commit()
    _both_stages(conn, run, _judge(FakeClient(answer("stale", [fact]))))
    got, method, evidence = _verdict(conn, claim)
    assert (got, method) == ("unverifiable", "llm")
    assert evidence["downgrade_reason"] == "open_parameters" and evidence["fact_ids"] == [fact]
    stats = _stats(conn, run)
    assert stats["llm_downgraded"] == 1 and stats["llm_stale"] == 0


# ---------------------------------------------------- subject-tie guard
#
# Thread T-verimend-stale-precision-to-90 msg-713 (F1): the three fp shapes of
# holdout rounds 3 and 4 -- a plural, the same words in the other order, a word
# inserted into a setting -- were LLM stales citing only another subject's fact.


def _env_fact(fact_id: int, env: str) -> FactDoc:
    return FactDoc(fact_id, "config", {"extractor": "config_keys", "kind": "settings_field", "class": "Settings", "env": env})


@pytest.mark.parametrize(
    ("subject", "cited"),
    [
        (
            {"polarity": "current", "tool": "tag_snapshot", "param": "label"},
            _schema(10, tool="tag_snapshots", params=("snapshot_ids", "tag"), open_parameters=False),
        ),
        (
            {"polarity": "current", "tool": "export_notes", "param": "format"},
            _schema(10, tool="notes_export", params=("target_format",), open_parameters=False),
        ),
        ({"polarity": "current", "env": "ASHGROVE_SYNC_INTERVAL"}, _env_fact(10, "ASHGROVE_NOTE_SYNC_INTERVAL")),
    ],
    ids=["plural", "word-order", "inserted-word"],
)
def test_subject_tie_guard_downgrades_a_stale_citing_only_another_subject(subject: Any, cited: FactDoc) -> None:
    judged = _judged([cited], [10], subject=subject)
    assert judged.result == "unverifiable"
    assert judged.evidence["downgraded"] is True
    assert judged.evidence["downgrade_reason"] == "subject_untied"
    assert judged.evidence["fact_ids"] == [10]


def test_subject_tie_guard_keeps_a_param_rename_of_the_same_tool() -> None:
    subject = {"polarity": "current", "tool": "find_listings", "param": "max_results"}
    schema = _schema(10, tool="find_listings", params=("query", "top_n"), open_parameters=False)
    judged = _judged([schema], [10], subject=subject)
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_subject_tie_guard_keeps_a_stale_with_one_tied_fact() -> None:
    subject = {"polarity": "current", "tool": "tag_snapshot", "param": "label"}
    tied = _schema(10, tool="tag_snapshot", params=("snapshot_id", "tag"), open_parameters=False)
    untied = _schema(11, tool="tag_snapshots", params=("snapshot_ids", "tag"), open_parameters=False)
    judged = _judged([tied, untied], [10, 11], subject=subject)
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_subject_tie_guard_keeps_an_exact_env_match() -> None:
    subject = {"polarity": "current", "env": "ASHGROVE_SYNC_INTERVAL"}
    judged = _judged([_env_fact(10, "ASHGROVE_SYNC_INTERVAL")], [10], subject=subject)
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_subject_tie_guard_downgrades_a_shortened_env_name() -> None:
    # The document's name shortened by the extractor matches no fact's env.
    subject = {"polarity": "current", "env": "EXPORT_DIR"}
    judged = _judged([_env_fact(10, "HARTMOSS_EXPORT_DIR")], [10], subject=subject)
    assert judged.evidence["downgrade_reason"] == "subject_untied"


def test_subject_tie_guard_does_not_normalise() -> None:
    subject = {"polarity": "current", "env": "ASHGROVE_SYNC_INTERVAL"}
    judged = _judged([_env_fact(10, "ashgrove_sync_interval")], [10], subject=subject)
    assert judged.evidence["downgrade_reason"] == "subject_untied"


def test_subject_tie_guard_counts_only_cited_facts() -> None:
    # The tied fact was offered but not cited: the stale rests on the untied one.
    subject = {"polarity": "current", "tool": "tag_snapshot", "param": "label"}
    tied = _schema(10, tool="tag_snapshot", params=("snapshot_id", "tag"), open_parameters=False)
    untied = _schema(11, tool="tag_snapshots", params=("snapshot_ids", "tag"), open_parameters=False)
    judged = _judged([tied, untied], [11], subject=subject)
    assert judged.evidence["downgrade_reason"] == "subject_untied"


def test_subject_tie_guard_ignores_another_claim_type() -> None:
    claim = ClaimToJudge(1, REPO, "README.md", (4, 4), "notes_export runs nightly", "command",
                         json.dumps({"polarity": "current", "command": "export_notes"}))
    judged = _judge(FakeClient(answer("stale", [10]))).judge(claim, [_schema(10, tool="notes_export")])
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_subject_tie_guard_ignores_a_parameter_claim_without_subject() -> None:
    claim = ClaimToJudge(1, REPO, "README.md", (4, 4), "notes take a format", "parameter", None)
    judged = _judge(FakeClient(answer("stale", [10]))).judge(claim, [_schema(10, tool="notes_export")])
    assert judged.result == "stale" and "downgraded" not in judged.evidence


@pytest.mark.parametrize("result", ["verified", "unverifiable"])
def test_subject_tie_guard_touches_only_a_stale(result: str) -> None:
    subject = {"polarity": "current", "tool": "tag_snapshot", "param": "label"}
    judged = _judged([_schema(10, tool="tag_snapshots", open_parameters=False)], [10], result=result, subject=subject)
    assert judged.result == result and "downgrade_reason" not in judged.evidence


def test_subject_tie_guard_is_written_and_counted_through_the_stage(conn) -> None:
    run = _run(conn)
    fact = conn.execute(
        "INSERT INTO fact (run_id, source_kind, source_ref, content, content_hash) VALUES (?, 'config', ?, ?, 'h')",
        (run, f"{REPO}@abc:src/ashgrove/settings.py:12", canonical_json(_env_fact(0, "ASHGROVE_NOTE_SYNC_INTERVAL").content)),
    ).lastrowid
    claim = _claim(
        conn, run, "Settings reads ASHGROVE_SYNC_INTERVAL", "parameter",
        {"polarity": "current", "env": "ASHGROVE_SYNC_INTERVAL"},
    )
    conn.commit()
    _both_stages(conn, run, _judge(FakeClient(answer("stale", [fact]))))
    got, method, evidence = _verdict(conn, claim)
    assert (got, method) == ("unverifiable", "llm")
    assert evidence["downgrade_reason"] == "subject_untied" and evidence["fact_ids"] == [fact]
    stats = _stats(conn, run)
    assert stats["llm_downgraded"] == 1 and stats["llm_stale"] == 0


def test_the_judge_prompt_requires_a_stale_fact_to_be_about_the_claims_subject() -> None:
    # Thread T-verimend-stale-precision-to-90 msg-643 (Proposal C): an evidence
    # requirement for `stale` only. It orders no `unverifiable`, and keeps a
    # different value for the same subject as a contradiction.
    from verimend.reconciler.llm import load_prompt

    prompt = load_prompt()
    assert "Before answering `stale`, check what the contradicting fact is about." in prompt
    assert "another command for the same job" in prompt
    assert "Such a fact alone is not grounds for `stale`." in prompt


def test_the_judge_prompt_treats_a_default_as_no_evidence_about_accepted_values_or_a_contested_default() -> None:
    # Thread T-verimend-env-checker-value-blind msg-955 step 4: judge misses in
    # dev-ecvb1-15b294a (dev-03 v4 and v6, trap-03 c1). Gold is not relabelled;
    # the dev cases measure the behaviour, this pins the wording.
    from verimend.reconciler.llm import load_prompt

    prompt = load_prompt()
    # The operative verdict clauses only (PR #55 gate round 1, advisory 3). The
    # behaviour at each boundary is measured live in eval/runs/judge-boundary-*.json
    # (PR #55 gate round 2); this test pins only that the clauses are present.
    assert "With only a default, the claim is `unverifiable`." in prompt
    assert "is rejected contradicts such a claim, even if it does not list the others" in prompt
    assert "A fact that shows only some of the listed values are accepted does not confirm it." in prompt
    assert "judge the claim against the facts about that place only" in prompt
    assert "If more than one of the differing defaults could be the one the claim means" in prompt
    assert "a claim about that setting's default is then `unverifiable`" in prompt


# A `setting` subject (a settings field name as the document writes it) is tied only
# through a settings_field fact whose `field` is exactly that name
# (thread T-verimend-extractor-path-env-typing msg-779/781).


def _field_fact(
    fact_id: int, field: str, env: str, cls: str = "Settings", kind: str = "settings_field", default: str | None = None
) -> FactDoc:
    content = {"extractor": "config_keys", "kind": kind, "class": cls, "field": field, "env": env}
    if default is not None:
        content["default"] = default
    return FactDoc(fact_id, "config", content)


def test_subject_tie_guard_keeps_an_exact_setting_match() -> None:
    subject = {"polarity": "current", "setting": "export_dir"}
    judged = _judged([_field_fact(10, "export_dir", "HARTMOSS_EXPORT_DIR")], [10], subject=subject)
    assert judged.result == "stale" and "downgraded" not in judged.evidence


@pytest.mark.parametrize(
    "cited",
    [
        _field_fact(10, "export_path", "HARTMOSS_EXPORT_PATH"),  # another field
        _field_fact(10, "Export_Dir", "HARTMOSS_EXPORT_DIR"),  # a case variant: no normalising
        _field_fact(10, "export_dir", "export_dir", kind="env_read"),  # not a settings_field
        _env_fact(10, "export_dir"),  # an env equal to the name does not tie a setting
    ],
    ids=["other-field", "case-variant", "env-read", "env-equal"],
)
def test_subject_tie_guard_downgrades_a_setting_stale_citing_no_field_of_that_name(cited: FactDoc) -> None:
    judged = _judged([cited], [10], subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "unverifiable"
    assert judged.evidence["downgrade_reason"] == "subject_untied"


@pytest.mark.parametrize("cited_ids", [[11], [10], [10, 11]], ids=["other-class", "own-class", "both"])
def test_subject_tie_guard_downgrades_a_setting_stale_whose_field_has_two_owners(cited_ids: list[int]) -> None:
    """ArchiveSettings.export_dir and BackupSettings.export_dir are both candidates: the field alone
    names neither, so a stale on it is unverifiable, whichever of them it cites (PR #47 gate round 1, obj 2)."""
    backup = _field_fact(11, "export_dir", "BACKUP_EXPORT_DIR", cls="BackupSettings")
    archive = _field_fact(10, "export_dir", "ARCHIVE_EXPORT_DIR", cls="ArchiveSettings")
    judged = _judged([archive, backup], cited_ids, subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "unverifiable"
    assert judged.evidence["downgrade_reason"] == "subject_ambiguous"


@pytest.mark.parametrize("cited_ids", [[11], [10], [10, 11]], ids=["other-module", "own-module", "both"])
def test_subject_tie_guard_downgrades_a_setting_stale_whose_owners_share_a_class_name(cited_ids: list[int]) -> None:
    """archive/settings.py Settings.export_dir and backup/settings.py Settings.export_dir: one class
    name, two env prefixes. The field still names neither (PR #47 gate round 2, obj 1)."""
    archive = _field_fact(10, "export_dir", "ARCHIVE_EXPORT_DIR", cls="Settings")
    backup = _field_fact(11, "export_dir", "BACKUP_EXPORT_DIR", cls="Settings")
    judged = _judged([archive, backup], cited_ids, subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "unverifiable"
    assert judged.evidence["downgrade_reason"] == "subject_ambiguous"


@pytest.mark.parametrize("cited_ids", [[11], [10], [10, 11]], ids=["other-default", "own-default", "both"])
def test_subject_tie_guard_downgrades_a_setting_stale_whose_owners_differ_only_in_default(cited_ids: list[int]) -> None:
    """Two modules define Settings.export_dir with the same env and different defaults: a claim
    about the default cannot tell which one it contradicts, so owner identity is the whole fact,
    not (class, field, env) (PR #47 gate round 6, obj 2)."""
    a = _field_fact(10, "export_dir", "PINE_EXPORT_DIR", cls="Settings", default="'var/pine/out'")
    b = _field_fact(11, "export_dir", "PINE_EXPORT_DIR", cls="Settings", default="'var/pine/old'")
    judged = _judged([a, b], cited_ids, subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "unverifiable"
    assert judged.evidence["downgrade_reason"] == "subject_ambiguous"


def test_subject_tie_guard_keeps_a_setting_stale_when_the_same_fact_appears_twice() -> None:
    """Two candidates with identical content are one owner: nothing about them can mislead."""
    a = _field_fact(10, "export_dir", "ARCHIVE_EXPORT_DIR", cls="Settings")
    b = _field_fact(11, "export_dir", "ARCHIVE_EXPORT_DIR", cls="Settings")
    judged = _judged([a, b], [11], subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "stale" and "downgraded" not in judged.evidence


def test_subject_tie_guard_keeps_a_setting_stale_when_other_classes_have_other_fields() -> None:
    own = _field_fact(10, "export_dir", "ARCHIVE_EXPORT_DIR", cls="ArchiveSettings")
    other = _field_fact(11, "backup_dir", "BACKUP_BACKUP_DIR", cls="BackupSettings")
    judged = _judged([own, other], [10], subject={"polarity": "current", "setting": "export_dir"})
    assert judged.result == "stale" and "downgraded" not in judged.evidence
