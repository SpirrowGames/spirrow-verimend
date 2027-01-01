"""M4 (g): the precision gate (verimend.ops.precision_gate), standalone of the pipeline G3 removed.

Spec: T-verimend-m4-nightly-operation msg-767, revised by msg-769 and msg-800.
CI never reaches Lexora: the sessions and ``run_case`` are fakes.
"""

from __future__ import annotations

import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from extractor_fakes import session

from verimend.eval.e2e import E2EResult
from verimend.eval.golden import Counts, Score
from verimend.extractor import Completion, ExtractorConfigError
from verimend.ops import precision_gate as gate
from verimend.settings import Settings

MODEL = "Qwen3.8-27B"
ROOT = Path(__file__).resolve().parents[1]


# --- step 2: the integer threshold, on a valid measurement --------------------------------------------------


def _valid(tp: int, fp: int, **extra) -> dict:
    record = gate.empty_record("light", MODEL) | {
        "tp": tp, "fp": fp, "fn": 0, "cases_expected": 3, "cases_scored": 3, "failed_chunks": 0,
        "models": {"light": [MODEL]},
    }
    return record | extra


@pytest.mark.parametrize(
    "tp, fp, outcome",
    [
        (9, 1, gate.PASS),  # exactly 90%: 90 >= 90
        (8, 1, gate.BELOW),  # 88.9%: valid, so below and not inconclusive
        (17, 1, gate.PASS),
        (1, 0, gate.PASS),
        (0, 1, gate.BELOW),
    ],
)
def test_a_valid_measurement_is_compared_in_integers(tp: int, fp: int, outcome: str) -> None:
    out = gate.decide(_valid(tp, fp))
    assert out["outcome"] == outcome
    assert out["reasons"] == []
    assert out["precision"] == pytest.approx(tp / (tp + fp))


@pytest.mark.parametrize(
    "extra, reason",
    [
        ({"tp": 0, "fp": 0}, "tp+fp = 0"),
        ({"cases_scored": 2}, "cases: 2 of 3"),
        ({"cases_expected": 0, "cases_scored": 0}, "no case"),
        ({"failed_chunks": 1}, "failed_chunks: 1"),
        ({"tp": None, "fp": None}, "tp/fp: not counted"),
        ({"error": "ExtractorAborted"}, "error: ExtractorAborted"),
        ({"reasons": ["model_mismatch: x"]}, "model_mismatch"),
    ],
)
def test_an_invalid_measurement_is_inconclusive_even_above_the_threshold(extra: dict, reason: str) -> None:
    out = gate.decide(_valid(10, 0) | extra)
    assert out["outcome"] == gate.INCONCLUSIVE
    assert any(reason in r for r in out["reasons"])


# --- step 1: run_gate on fake sessions ------------------------------------------------------------------------


@pytest.fixture
def root(tmp_path: Path) -> Path:
    """Three golden cases copied from the repository's own set (the content is never scored here)."""
    src = sorted(p for p in (ROOT / "eval" / "golden").iterdir() if p.is_dir())[:3]
    r = tmp_path / "golden"
    for case in src:
        shutil.copytree(case, r / case.name)
    return r


class Models:
    def __init__(self, model) -> None:
        self.model = model
        self.calls = 0

    def complete(self, messages, tier):
        self.calls += 1
        return Completion(text="[]", model=self.model(self.calls) if callable(self.model) else self.model)


def _settings(**kw) -> Settings:
    return Settings(**{"gate_expected_model": MODEL, "lexora_url": "http://lexora.invalid"} | kw)


def _score(tp=0, fp=0, fn=0) -> Score:
    return Score(layer="final", total=Counts(stale_tp=tp, stale_fp=fp, stale_fn=fn))


def _gate(settings, root, *, counts, extract_model=MODEL, judge_model=MODEL, raise_at=None, failed_chunks=0,
          sent_tier="light"):
    """``run_gate`` on fake sessions; ``counts[i]`` = (tp, fp, fn) of case i, or None for a case returned
    without a final-layer score. Returns (record, clients, opened)."""
    clients = [Models(extract_model), Models(judge_model)]
    opened = []

    def factory(i):
        @contextmanager
        def make(settings, strict):
            assert strict is True
            opened.append(i)
            yield SimpleNamespace(client=clients[i])
        return make

    seen = [0]

    def run_case(case, s, j):
        seen[0] += 1
        if raise_at == seen[0]:
            raise ExtractorConfigError("lexora_http_404")
        s.client.complete([], sent_tier)
        j.client.complete([], sent_tier)
        c = counts[seen[0] - 1]
        return E2EResult(case_id=case.id, score=_score(), predictions=(),
                         extract={"failed_chunks": [{}] * (failed_chunks if seen[0] == 1 else 0)},
                         final_score=None if c is None else _score(*c))

    record = gate.run_gate(settings, root=root, make_session=factory(0), make_judge=factory(1), run_case=run_case)
    return record, clients, opened


def test_a_valid_measurement_passes_and_records_every_count(root) -> None:
    record, clients, _ = _gate(_settings(), root, counts=[(9, 1, 2), (0, 0, 1), (0, 0, 0)])
    assert record["outcome"] == gate.PASS
    assert {k: record[k] for k in ("tp", "fp", "fn", "cases_expected", "cases_scored", "failed_chunks")} == {
        "tp": 9, "fp": 1, "fn": 3, "cases_expected": 3, "cases_scored": 3, "failed_chunks": 0
    }
    assert record["tier"] == "light" and record["models"] == {"light": [MODEL]} and record["expected_model"] == MODEL
    assert [c.calls for c in clients] == [3, 3]


def test_a_valid_eight_of_nine_is_below(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(8, 1, 0), (0, 0, 0), (0, 0, 0)])
    assert record["outcome"] == gate.BELOW
    assert record["reasons"] == []


@pytest.mark.parametrize("value", [None, "", "  "])
def test_an_unset_expected_model_is_inconclusive_before_any_lexora_call(root, value) -> None:
    record, clients, opened = _gate(_settings(gate_expected_model=value), root, counts=[(9, 0, 0)] * 3)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["reasons"][0].startswith("expected_model_unset")
    assert opened == [] and [c.calls for c in clients] == [0, 0]
    assert record["tp"] is None and record["cases_expected"] is None


def test_tiers_that_differ_are_inconclusive_before_any_lexora_call(root) -> None:
    record, clients, opened = _gate(_settings(reconciler_tier="heavy"), root, counts=[(9, 0, 0)] * 3)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert any("tier_mismatch" in r for r in record["reasons"])
    assert opened == [] and [c.calls for c in clients] == [0, 0]


def test_another_model_is_inconclusive(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0)] * 3, judge_model="claude-x")
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["models"] == {"light": ["Qwen3.8-27B", "claude-x"]}
    assert any("model_mismatch" in r for r in record["reasons"])


def test_a_failed_lexora_check_is_inconclusive(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0)] * 3, judge_model=lambda n: None if n == 2 else MODEL)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert any("without a model name" in r for r in record["reasons"])


def test_a_call_on_another_tier_is_inconclusive(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0)] * 3, sent_tier="heavy")
    assert record["outcome"] == gate.INCONCLUSIVE
    assert any("tier_mismatch" in r for r in record["reasons"])


def test_a_failed_chunk_is_inconclusive(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0)] * 3, failed_chunks=1)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["failed_chunks"] == 1


def test_no_stale_prediction_is_inconclusive(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(0, 0, 4)] * 3)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert any("tp+fp = 0" in r for r in record["reasons"])


def test_an_exception_mid_measurement_is_inconclusive_with_null_counts(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0)] * 3, raise_at=2)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["error"] == "ExtractorConfigError"
    assert record["cases_expected"] == 3 and record["cases_scored"] == 1
    assert record["tp"] is None and record["fp"] is None and record["failed_chunks"] is None


def test_a_missing_final_score_is_inconclusive_and_not_counted_as_scored(root) -> None:
    """Two cases pass well above the threshold, one comes back without a final-layer score: no pass."""
    record, _, _ = _gate(_settings(), root, counts=[(9, 0, 0), None, (9, 0, 0)])
    assert record["outcome"] == gate.INCONCLUSIVE
    assert "final layer: not scored" in record["reasons"]
    assert "cases: 2 of 3 scored" in record["reasons"]
    assert record["cases_expected"] == 3 and record["cases_scored"] == 2
    assert record["tp"] is None and record["fp"] is None and record["fn"] is None and record["precision"] is None


def test_an_exception_after_a_missing_final_score_counts_only_scored_cases(root) -> None:
    record, _, _ = _gate(_settings(), root, counts=[None, (9, 0, 0), (9, 0, 0)], raise_at=3)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["error"] == "ExtractorConfigError"
    assert record["cases_expected"] == 3 and record["cases_scored"] == 1


def test_an_exception_at_teardown_after_every_case_is_inconclusive(root) -> None:
    """The ``try`` also covers context-manager teardown; a failure there after all cases is still no pass."""
    def run_case(case, s, j):
        s.client.complete([], "light")
        j.client.complete([], "light")
        return E2EResult(case_id=case.id, score=_score(), predictions=(), extract={"failed_chunks": []},
                         final_score=_score(9, 0, 0))

    @contextmanager
    def make_session(settings, strict):
        yield SimpleNamespace(client=Models(MODEL))
        raise ExtractorConfigError("teardown")

    @contextmanager
    def make_judge(settings, strict):
        yield SimpleNamespace(client=Models(MODEL))

    record = gate.run_gate(_settings(), root=root, make_session=make_session, make_judge=make_judge, run_case=run_case)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["error"] == "ExtractorConfigError"
    assert record["cases_scored"] == 3 and record["tp"] is None


def test_model_names_match_the_observation(root) -> None:
    log = gate.lexora_config.ModelLog()
    log.start_run()
    log.record("light", MODEL)
    log.record("light", None)
    log.record("heavy", "")
    log.start_run()
    log.record("heavy", "other-model")
    obs = gate.lexora_config.observation_json(log, gate.lexora_config.CheckResult(True, ()))
    expected = {"heavy": ["other-model"], "light": [MODEL]}
    assert log.model_names() == expected
    # Independent of model_names(): the per-tier model keys of the detailed observation.
    per_tier = {tier: sorted(t["models"]) for tier, t in obs["lexora"]["tiers"].items()}
    assert per_tier == expected


def test_an_empty_golden_set_is_inconclusive(tmp_path) -> None:
    (tmp_path / "empty").mkdir()
    record, _, opened = _gate(_settings(), tmp_path / "empty", counts=[])
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["cases_expected"] == 0 and opened == []


def test_a_missing_golden_set_is_inconclusive(tmp_path) -> None:
    record, _, opened = _gate(_settings(), tmp_path / "none", counts=[])
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["error"] == "GoldenCaseError" and opened == []


def test_an_unset_lexora_url_is_inconclusive_not_raised(root) -> None:
    """The production session factory raises ExtractorConfigError without a URL; run_gate records it."""
    record = gate.run_gate(_settings(lexora_url=None), root=root)
    assert record["outcome"] == gate.INCONCLUSIVE
    assert record["error"] == "ExtractorConfigError"


# --- the unit and the settings --------------------------------------------------------------------------------


def test_every_start_of_the_oneshot_unit_is_gated() -> None:
    """The timer and `systemctl start` run the unit's ExecStart; :8118 has no route that starts a run (msg-394)."""
    unit = (ROOT / "deploy" / "systemd" / "spirrow-verimend.service").read_text(encoding="utf-8")
    exec_start = [line for line in unit.splitlines() if line.startswith("ExecStart=")]
    assert exec_start == ["ExecStart=/opt/spirrow-verimend/.venv/bin/verimend run --precision-gate"]


def test_the_env_example_sets_the_expected_model() -> None:
    env = (ROOT / "deploy" / "systemd" / "verimend.env.example").read_text(encoding="utf-8")
    assert f"VERIMEND_GATE_EXPECTED_MODEL={MODEL}" in env.splitlines()


def test_the_expected_model_comes_from_the_environment(monkeypatch) -> None:
    monkeypatch.setenv("VERIMEND_GATE_EXPECTED_MODEL", MODEL)
    assert Settings().gate_expected_model == MODEL
