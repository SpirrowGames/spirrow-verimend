"""``python -m verimend.eval`` and the Lexora configuration check (thread msg-524 / msg-526).

A failed check must leave no prediction, no per-run total and no case-identifying
line anywhere: stdout, stderr, the log, or the ``--json`` file. A passing check
must not change what the evaluation predicts: the recorded-response test runs
through the same wrapped path as production and is compared with ``run_e2e``
on unwrapped clients.
"""

from __future__ import annotations

import json
import logging
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest
from extractor_fakes import session
from test_eval_e2e import RECORDED_FINAL, JudgeReplay, Replay

from verimend.eval import __main__ as eval_cli
from verimend.eval import runs
from verimend.eval.e2e import E2EResult, run_e2e
from verimend.eval.golden import GOLDEN_DIR, Prediction, load_case, score
from verimend.extractor import Completion
from verimend.reconciler import JudgeSession

CASE_A, CASE_B = "zq7-secret-case-dev", "zq8-secret-case-holdout"
DOC = "# T\n\nIt listens on port 8080.\n"
FACTS = [{"key": "port:8113", "source_kind": "file", "source_ref": "o/r@abc:start.sh:3",
          "content": {"extractor": "ports", "port": 8113}}]
GOLD = {"claims": [{"id": "c1", "anchor": [3, 3], "claim_type": "port", "subject": {"polarity": "current", "port": 8080},
                    "final": "stale", "deterministic": "deferred", "evidence_keys": ["port:8113"]}]}
LEAKS = (CASE_A, CASE_B, "claim_id", "stale", "verified", "unverifiable", "port:8113", "c1")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "golden"
    for name, split in ((CASE_A, "dev"), (CASE_B, "holdout")):
        d = r / name
        d.mkdir(parents=True)
        (d / "doc.md").write_text(DOC, encoding="utf-8")
        (d / "facts.json").write_text(json.dumps(FACTS), encoding="utf-8")
        (d / "gold.json").write_text(json.dumps(GOLD | {"split": split}), encoding="utf-8")
    return r


class Models:
    """A client that answers with the model ``by_call(n)`` for its n-th call (1-based)."""

    def __init__(self, by_call) -> None:
        self.by_call = by_call
        self.n = 0

    def complete(self, messages, tier):
        self.n += 1
        return Completion(text="[]", model=self.by_call(self.n))


def _cli(monkeypatch, extract_models, judge_models) -> None:
    """The CLI on fake sessions; each case makes one extraction and one judge call and logs its own id."""
    monkeypatch.setattr(eval_cli, "get_settings", lambda: None)
    monkeypatch.setattr(eval_cli, "session_from_settings", lambda *a, **k: nullcontext(SimpleNamespace(client=Models(extract_models))))
    monkeypatch.setattr(eval_cli, "judge_from_settings", lambda *a, **k: nullcontext(SimpleNamespace(client=Models(judge_models))))

    def fake_run_e2e(case, s, judge):
        s.client.complete([], "light")
        judge.client.complete([], "light")
        logging.getLogger("verimend.reconciler.llm").warning("claim c1 of %s: judged stale on port:8113", case.id)
        final = (Prediction(anchor=(3, 3), claim_type="port", result="stale", evidence_fact_keys=["port:8113"],
                            claim_id=1, method="llm"),)
        det = (Prediction(anchor=(3, 3), claim_type="port", result=None, claim_id=1),)
        return E2EResult(case_id=case.id, score=score(case, det, "deterministic"), predictions=det,
                         extract={"failed_chunks": []}, final_score=score(case, final, "final"),
                         final_predictions=final, reconcile={"llm_downgraded": 0})

    monkeypatch.setattr(eval_cli, "run_e2e", fake_run_e2e)


# 2 cases x 3 runs = 6 calls per client.
FAILING = {
    "inside_a_run": (lambda n: "A", lambda n: "B" if n == 2 else "A"),
    "across_runs": (lambda n: "A" if n <= 2 else "B", lambda n: "A"),
    "missing_model": (lambda n: None if n == 5 else "A", lambda n: "A"),
    "empty_model": (lambda n: "A", lambda n: "" if n == 1 else "A"),
}


@pytest.mark.parametrize("way", sorted(FAILING))
def test_a_failed_check_outputs_no_prediction_anywhere(way, root, tmp_path, monkeypatch, capsys, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    out_json = tmp_path / "out.json"
    _cli(monkeypatch, *FAILING[way])

    code = eval_cli.main(["--root", str(root), "--repeat", "3", "--json", str(out_json)])

    assert code == eval_cli.EXIT_LEXORA_CHECK_FAILED != 0
    captured = capsys.readouterr()
    document = json.loads(out_json.read_text(encoding="utf-8"))
    everything = captured.out + captured.err + caplog.text + out_json.read_text(encoding="utf-8")
    for leak in LEAKS:
        assert leak not in everything, leak
    assert set(document) == {"lexora", "lexora_check"}  # no runs, no scores
    assert document["lexora_check"]["ok"] is False and document["lexora_check"]["reasons"]
    assert "LEXORA check: FAILED" in captured.out
    assert [line for line in captured.err.splitlines() if line.startswith("run ")] == ["run 1/3 done", "run 2/3 done", "run 3/3 done"]
    assert "POOLED" not in captured.out and "== run" not in captured.out


def test_the_fake_would_leak_without_the_check(root, monkeypatch, capsys, caplog) -> None:
    """Control for the test above: on a passing check the case ids and predictions do reach the output."""
    caplog.set_level(logging.DEBUG)
    _cli(monkeypatch, lambda n: "A", lambda n: "A")
    assert eval_cli.main(["--root", str(root), "--repeat", "3"]) == 0
    captured = capsys.readouterr()
    assert CASE_A in captured.out and "stale" in captured.out
    assert "LEXORA tier=light: A x12 (runs 1, 2, 3); answers without a model: 0" in captured.out
    assert "LEXORA check: passed" in captured.out
    # The held log records are replayed once the check has passed, in order.
    held = [r.getMessage() for r in caplog.records if r.name == "verimend.reconciler.llm"]
    assert held == [f"claim c1 of {c}: judged stale on port:8113" for c in (CASE_A, CASE_B) * 3]


def test_a_passing_check_writes_runs_scores_and_the_observation(root, tmp_path, monkeypatch, capsys) -> None:
    out_json = tmp_path / "out.json"
    _cli(monkeypatch, lambda n: "A", lambda n: "A")
    assert eval_cli.main(["--root", str(root), "--repeat", "2", "--json", str(out_json)]) == 0
    document = json.loads(out_json.read_text(encoding="utf-8"))
    assert set(document) == {"schema", "runs", "lexora", "lexora_check", "scores"}
    assert document["lexora"]["lexora_models"] == {"light": ["A"]}
    assert document["lexora"]["temperature_sent"] == 0
    assert document["lexora_check"] == {"ok": True, "reasons": []}

    # --rescore carries the observation over, so the document is reproduced as it was.
    first = capsys.readouterr().out
    again = tmp_path / "again.json"
    assert eval_cli.main(["--root", str(root), "--rescore", str(out_json), "--json", str(again)]) == 0
    assert json.loads(again.read_text(encoding="utf-8")) == document
    assert capsys.readouterr().out == first  # the progress lines went to stderr


def test_the_recorded_responses_give_the_same_predictions_through_the_wrapped_cli(tmp_path, monkeypatch) -> None:
    recording = json.loads(RECORDED_FINAL.read_text(encoding="utf-8"))
    case = load_case(GOLDEN_DIR / recording["case"])

    def judge(client):
        return JudgeSession(client, prompt="judge prompt", sleep=lambda s: None, strict=True)

    # Unwrapped: run_e2e on the replaying clients themselves.
    direct = run_e2e(case, session(Replay(recording), strict=True)[0], judge(JudgeReplay(recording)))
    expected = runs.to_json([[runs.CaseRun(case.id, case.split,
                                           {"deterministic": direct.predictions, "final": direct.final_predictions},
                                           0, direct.reconcile["llm_downgraded"])]])

    # Wrapped: the production CLI path, which puts a RecordingClient in front of each session's client.
    extract_client, judge_client = Replay(recording), JudgeReplay(recording)
    monkeypatch.setattr(eval_cli, "get_settings", lambda: None)
    monkeypatch.setattr(eval_cli, "session_from_settings", lambda *a, **k: session(extract_client, strict=True)[0])
    monkeypatch.setattr(eval_cli, "judge_from_settings", lambda *a, **k: judge(judge_client))
    out_json = tmp_path / "out.json"
    assert eval_cli.main(["--case", case.id, "--json", str(out_json)]) == 0
    document = json.loads(out_json.read_text(encoding="utf-8"))

    assert document["runs"] == expected["runs"]
    assert document["scores"] == runs.scores_json(runs.score_runs(runs.from_json(expected), [case]))
    assert document["lexora"]["lexora_models"] == {"light": ["Qwen3.8-27B"]}
    assert document["lexora"]["tiers"]["light"]["models"]["Qwen3.8-27B"]["answers"] == len(extract_client.calls) + len(judge_client.calls)
    assert document["lexora_check"]["ok"] is True


@pytest.fixture(params=[True, False], ids=["propagate", "no_propagate"])
def named_handler(request):
    """A handler of the case-reporting logger's own, with ``propagate`` both ways (PR #31 review round 1)."""
    import io

    logger = logging.getLogger("verimend.reconciler.llm")
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    saved = logger.propagate
    logger.addHandler(handler)
    logger.propagate = request.param
    try:
        yield stream
    finally:
        logger.removeHandler(handler)
        logger.propagate = saved


@pytest.mark.parametrize("way", sorted(FAILING))
def test_a_failed_check_reaches_no_named_handler(way, named_handler, root, tmp_path, monkeypatch, capsys, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    _cli(monkeypatch, *FAILING[way])

    assert eval_cli.main(["--root", str(root), "--repeat", "3"]) == eval_cli.EXIT_LEXORA_CHECK_FAILED
    captured = capsys.readouterr()
    everything = named_handler.getvalue() + captured.out + captured.err + caplog.text
    for leak in LEAKS:
        assert leak not in everything, leak
    assert named_handler.getvalue() == ""
    # The barrier is down again after the evaluation: the logger dispatches normally.
    logging.getLogger("verimend.reconciler.llm").warning("after")
    assert named_handler.getvalue() == "after\n"


def test_a_passing_check_replays_to_the_named_handler(named_handler, root, monkeypatch, capsys, caplog) -> None:
    """Control: the same handler does receive the held records, in order, once the check has passed."""
    caplog.set_level(logging.DEBUG)
    _cli(monkeypatch, lambda n: "A", lambda n: "A")
    assert eval_cli.main(["--root", str(root), "--repeat", "3"]) == 0
    assert named_handler.getvalue().splitlines() == [f"claim c1 of {c}: judged stale on port:8113" for c in (CASE_A, CASE_B) * 3]
