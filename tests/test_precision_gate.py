"""M4 (g): the precision gate of ``verimend run --precision-gate`` (verimend.ops.precision_gate).

Spec: T-verimend-m4-nightly-operation msg-767, revised by msg-769 and msg-800.
CI never reaches Lexora: the sessions and ``run_case`` are fakes.
"""

from __future__ import annotations

import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from extractor_fakes import FakeClient, session

from verimend import __main__ as cli
from verimend.db import connection, migrate
from verimend.eval.e2e import E2EResult
from verimend.eval.golden import Counts, Score
from verimend.extractor import Completion, ExtractorConfigError
from verimend.ops import precision_gate as gate
from verimend.ops.attention import NEGATIVE, POSITIVE, UNDETERMINED, judge_run
from verimend.pipeline import run_pipeline
from verimend.settings import Settings
from verimend.targets import parse_targets
from test_attention import _attention, _quiet, _run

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


# --- the pipeline: the gate runs first and stops the run --------------------------------------------------------


def _targets():
    return parse_targets(
        {"version": 1, "targets": [{"repo": "o/demo", "doc_globs": ["README.md"], "extractors": {"ports": True}}]}
    ).targets


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def _never(name):
    def fail(*a, **k):
        raise AssertionError(f"{name} must not be reached")
    return fail


def _gated(db, record_or_raise):
    def precision_gate():
        if isinstance(record_or_raise, Exception):
            raise record_or_raise
        return record_or_raise

    with connection(db) as conn:
        result = run_pipeline(
            conn, _targets(), _never("checkout"), _never("make_session"),
            make_judge=_never("make_judge"), make_mender=_never("make_mender"), publish=_never("publish"),
            precision_gate=precision_gate,
        )
        row = conn.execute("SELECT status, stats_json FROM crawl_run WHERE id = ?", (result.run_id,)).fetchone()
        facts = conn.execute("SELECT count(*) FROM fact").fetchone()[0]
    return result, row["status"], json.loads(row["stats_json"]), facts


def test_a_below_gate_fails_the_run_before_collect_mend_and_publish(db) -> None:
    record = gate.decide(_valid(8, 1))
    result, status, stats, facts = _gated(db, record)
    assert record["outcome"] == gate.BELOW
    assert result.status == status == "failed"
    assert stats["precision_gate"]["outcome"] == "below" and stats["precision_gate"]["tp"] == 8
    assert "extract" not in stats and "mend" not in stats and facts == 0


def test_an_inconclusive_gate_fails_the_run_before_collect(db) -> None:
    record = gate.decide(_valid(10, 0, failed_chunks=2))
    _, status, stats, facts = _gated(db, record)
    assert status == "failed" and stats["precision_gate"]["outcome"] == "inconclusive" and facts == 0


def test_a_gate_that_raises_is_recorded_inconclusive_and_fails_the_run(db) -> None:
    _, status, stats, _ = _gated(db, RuntimeError("boom"))
    assert status == "failed"
    assert stats["precision_gate"]["outcome"] == "inconclusive"
    assert stats["precision_gate"]["error"] == "RuntimeError"


def test_a_malformed_gate_record_is_inconclusive(db) -> None:
    _, status, stats, _ = _gated(db, {"outcome": "great"})
    assert status == "failed" and stats["precision_gate"]["outcome"] == "inconclusive"


def test_a_passing_gate_lets_the_run_go_on(db, tmp_path, write_repo) -> None:
    src = tmp_path / "src"
    commit = write_repo(src, {"README.md": "# Demo\n\nNothing.\n"})

    def checkout(repo, dest):
        shutil.copytree(src, dest)
        return commit

    with connection(db) as conn:
        result = run_pipeline(
            conn, _targets(), checkout, lambda: session(FakeClient(by_chunk=lambda start: "[]"))[0],
            precision_gate=lambda: gate.decide(_valid(9, 1)),
        )
        stats = json.loads(conn.execute("SELECT stats_json FROM crawl_run WHERE id = ?", (result.run_id,)).fetchone()[0])
    assert result.status != "failed"
    assert stats["precision_gate"]["outcome"] == "pass" and "extract" in stats


def test_without_a_gate_the_run_has_no_precision_gate_key(db, tmp_path, write_repo) -> None:
    src = tmp_path / "src"
    commit = write_repo(src, {"README.md": "# Demo\n"})
    with connection(db) as conn:
        result = run_pipeline(
            conn, _targets(), lambda r, d: (shutil.copytree(src, d), commit)[1],
            lambda: session(FakeClient(by_chunk=lambda start: "[]"))[0],
        )
    assert "precision_gate" not in result.stats


# --- the CLI and the unit: which entry is gated ---------------------------------------------------------------


@pytest.mark.parametrize("argv, gated", [(["run"], False), (["run", "--precision-gate"], True)])
def test_only_run_with_the_flag_is_gated(tmp_path, monkeypatch, argv, gated) -> None:
    targets = tmp_path / "targets.yaml"
    targets.write_text("version: 1\ntargets:\n  - repo: o/demo\n    doc_globs: [README.md]\n    extractors: {ports: true}\n", encoding="utf-8")
    monkeypatch.setenv("VERIMEND_DB_PATH", str(tmp_path / "cli.sqlite3"))
    monkeypatch.setenv("VERIMEND_TARGETS_PATH", str(targets))
    seen = {}
    monkeypatch.setattr(cli, "run_gate", lambda settings: {"called": True})

    def fake_pipeline(conn, *a, precision_gate=None, **k):
        seen["gate"] = precision_gate
        return SimpleNamespace(run_id=1, status="succeeded", stats={})

    monkeypatch.setattr(cli, "run_pipeline", fake_pipeline)
    assert cli.main(argv) == 0
    assert (seen["gate"] is not None) is gated
    if gated:
        assert seen["gate"]() == {"called": True}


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


# --- GET /attention: the precision_gate reason -----------------------------------------------------------------


def _g(outcome: str) -> dict:
    return {"precision_gate": {"outcome": outcome}}


@pytest.mark.parametrize(
    "stats, expected",
    [
        (_quiet(**_g("below")), POSITIVE),
        (_quiet(**_g("inconclusive")), POSITIVE),
        (_quiet(**_g("pass")), NEGATIVE),
        (_quiet(), UNDETERMINED),  # ungated, or from before the gate
        (_quiet(precision_gate="pass"), UNDETERMINED),
        (_quiet(**_g("weird")), UNDETERMINED),
        (None, UNDETERMINED),
    ],
)
def test_precision_gate_cells(stats, expected) -> None:
    assert judge_run(_run(status="failed", stats=stats))["precision_gate"] == expected


def _gate_episodes(runs) -> tuple[list, list]:
    body = _attention(runs)
    pick = lambda es: [e for e in es if e["reason"] == "precision_gate"]  # noqa: E731
    return pick(body["episodes"]["open"]), pick(body["episodes"]["closed"])


def test_below_opens_and_only_a_pass_closes() -> None:
    runs = [
        _run(1, "failed", _quiet(**_g("below"))),
        _run(2, "failed", _quiet(**_g("inconclusive"))),
        _run(3, "succeeded", _quiet(**_g("pass"))),
    ]
    open_, closed = _gate_episodes(runs)
    assert open_ == []
    assert [(e["episode_id"], e["last_positive_run_id"], e["closed_by_run_id"]) for e in closed] == [
        ("precision_gate:1", 2, 3)
    ]


def test_inconclusive_alone_opens_an_episode() -> None:
    open_, _ = _gate_episodes([_run(1, "failed", _quiet(**_g("inconclusive")))])
    assert [e["episode_id"] for e in open_] == ["precision_gate:1"]


def test_an_ungated_run_opens_no_episode() -> None:
    """A manual `verimend run` and every run from before the gate: no key, no episode (msg-800 Obj-27-2)."""
    open_, closed = _gate_episodes([_run(1, "succeeded", _quiet()), _run(2, "failed", _quiet())])
    assert open_ == [] and closed == []
    assert _attention([_run(1, "succeeded", _quiet())])["reasons"]["precision_gate"]["state"] == UNDETERMINED


def test_an_ungated_run_does_not_close_an_open_episode() -> None:
    runs = [_run(1, "failed", _quiet(**_g("below"))), _run(2, "succeeded", _quiet())]
    open_, closed = _gate_episodes(runs)
    assert closed == []
    assert [(e["episode_id"], e["unknown_after"]) for e in open_] == [("precision_gate:1", 1)]
