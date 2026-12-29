"""The selection answer check (T-verimend-simple-llm-patrol msg-1134 step 4, msg-1133 condition 3)."""

from __future__ import annotations

import json

import pytest

from verimend.selection.verdicts import check_verdicts

IDS = ["c1", "c2", "c3"]


def _answer(verdicts, batch_id="b1", **extra) -> str:
    return json.dumps({"batch_id": batch_id, "verdicts": verdicts, **extra}, ensure_ascii=False)


def _v(cid, verdict="正"):
    return {"id": cid, "verdict": verdict}


def test_a_full_answer_is_accepted_in_sent_order() -> None:
    got = check_verdicts(
        _answer([_v("c3", "非採用"), _v("c1"), _v("c2", "非採用")]),
        batch_id="b1", candidate_ids=IDS, backend_type="codex",
    )
    assert got.ok and list(got.verdicts) == IDS and got.accepted == ["c1"] and got.backend_checked


def test_an_answer_without_a_backend_is_judged_but_marked_unchecked() -> None:
    ok = check_verdicts(_answer([_v(c) for c in IDS]), batch_id="b1", candidate_ids=IDS, backend_type=None)
    assert ok.ok and not ok.backend_checked
    bad = check_verdicts(_answer([_v("c1")]), batch_id="b1", candidate_ids=IDS, backend_type=None)
    assert (bad.ok, bad.reason) == (False, "missing_id")


def test_all_rejected_is_still_a_valid_round() -> None:
    got = check_verdicts(_answer([_v(c, "非採用") for c in IDS]), batch_id="b1", candidate_ids=IDS, backend_type="codex")
    assert got.ok and got.accepted == []


@pytest.mark.parametrize(
    ("content", "backend", "reason"),
    [
        (_answer([_v(c) for c in IDS]), "openai", "backend_not_codex"),
        (_answer([_v(c) for c in IDS]), "", "backend_not_codex"),
        (_answer([_v(c) for c in IDS]), 1, "backend_not_codex"),
        ("not json", "codex", "not_json"),
        ("[]", "codex", "shape"),
        (_answer([_v(c) for c in IDS], note="x"), "codex", "shape"),
        (json.dumps({"batch_id": "b1", "verdicts": {}}), "codex", "shape"),
        (_answer([_v(c) for c in IDS], batch_id="b2"), "codex", "batch_id"),
        (_answer([_v("c1"), _v("c2")]), "codex", "missing_id"),
        (_answer([_v("c1"), _v("c1"), _v("c2"), _v("c3")]), "codex", "duplicate_id"),
        (_answer([_v("c1"), _v("c2"), _v("c3"), _v("c9")]), "codex", "unknown_id"),
        (_answer([_v("c1"), _v("c2"), _v("c3", "判定不能")]), "codex", "verdict_value"),
        (_answer([_v("c1"), _v("c2"), {"id": "c3", "verdict": "正", "why": "x"}]), "codex", "shape"),
        (_answer([_v("c1"), _v("c2"), {"id": 3, "verdict": "正"}]), "codex", "shape"),
        # a key repeated at any level: Python's decoder would keep the last one (PR #59 Obj-1-2)
        pytest.param(
            '{"batch_id":"b1","verdicts":[{"id":"c1","verdict":"非採用","verdict":"正"},'
            '{"id":"c2","verdict":"正"},{"id":"c3","verdict":"正"}]}',
            "codex",
            "not_json",
            id="dup_verdict",
        ),
        pytest.param(
            '{"batch_id":"b2","batch_id":"b1","verdicts":[{"id":"c1","verdict":"正"},'
            '{"id":"c2","verdict":"正"},{"id":"c3","verdict":"正"}]}',
            "codex",
            "not_json",
            id="dup_batch_id",
        ),
        pytest.param(
            '{"batch_id":"b1","verdicts":[{"id":"c1","verdict":"正"},{"id":"c9","id":"c2","verdict":"正"},'
            '{"id":"c3","verdict":"正"}]}',
            "codex",
            "not_json",
            id="dup_id",
        ),
        pytest.param(
            '{"batch_id":"b1","verdicts":[],"verdicts":[{"id":"c1","verdict":"正"},'
            '{"id":"c2","verdict":"正"},{"id":"c3","verdict":"正"}]}',
            "codex",
            "not_json",
            id="dup_verdicts",
        ),
        # nesting too deep for the decoder is not JSON, not a RecursionError (PR #59 Obj-1-3)
        pytest.param("[" * 100_000 + "]" * 100_000, "codex", "not_json", id="deep_array"),
        pytest.param('{"a":' * 100_000 + "1" + "}" * 100_000, None, "not_json", id="deep_object"),
    ],
)
def test_invalid_answers(content, backend, reason) -> None:
    got = check_verdicts(content, batch_id="b1", candidate_ids=IDS, backend_type=backend)
    assert (got.ok, got.reason, got.verdicts) == (False, reason, {})
