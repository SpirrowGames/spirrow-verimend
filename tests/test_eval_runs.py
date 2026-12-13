"""Repeated runs, saved predictions, rescoring and the report (verimend/eval/runs.py and the CLI flags)."""

from __future__ import annotations

import json
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from verimend.eval import __main__ as eval_cli
from verimend.eval import runs
from verimend.eval.e2e import E2EResult
from verimend.eval.golden import GoldenCase, Prediction, load_case, load_cases, score
from verimend.extractor import Completion

REPO = "SpirrowGames/spirrow-magickit"
DOC = "# T\n\nIt listens on port 8080.\nThe admin port is 9000.\n"
FACTS = [
    {"key": "port:8113", "source_kind": "file", "source_ref": f"{REPO}@abc:start.sh:3",
     "content": {"extractor": "ports", "port": 8113}},
]


def _gold(split: str) -> dict:
    return {
        "split": split,
        "claims": [
            {"id": "c1", "anchor": [3, 3], "claim_type": "port", "subject": {"polarity": "current", "port": 8080},
             "final": "stale", "deterministic": "deferred", "evidence_keys": ["port:8113"]},
            {"id": "c2", "anchor": [4, 4], "claim_type": "port", "subject": {"polarity": "current", "port": 9000},
             "final": "verified", "deterministic": "deferred"},
        ],
    }


def _write(root: Path, name: str, split: str) -> Path:
    d = root / name
    d.mkdir(parents=True)
    (d / "doc.md").write_text(DOC, encoding="utf-8")
    (d / "facts.json").write_text(json.dumps(FACTS), encoding="utf-8")
    (d / "gold.json").write_text(json.dumps(_gold(split)), encoding="utf-8")
    return d


@pytest.fixture
def root(tmp_path: Path) -> Path:
    r = tmp_path / "golden"
    _write(r, "a-dev", "dev")
    _write(r, "b-holdout", "holdout")
    return r


def _p(anchor: int, result: str | None, keys: list[str] | None = None, method: str | None = "llm") -> Prediction:
    return Prediction(
        anchor=(anchor, anchor), claim_type="port", result=result, evidence_fact_keys=keys or [],
        claim_id=anchor, method=None if result is None else method,
    )


GOOD = (_p(3, "stale", ["port:8113"]), _p(4, "verified"))  # tp on c1
BAD = (_p(3, "stale", ["port:8113"]), _p(4, "stale", ["port:8113"]))  # tp on c1, wrong_label fp on c2


def _case_run(case: GoldenCase, final: tuple[Prediction, ...]) -> runs.CaseRun:
    return runs.CaseRun(case.id, case.split, {"deterministic": (_p(3, None), _p(4, None)), "final": final})


# ------------------------------------------------------------ the file


def test_to_json_and_from_json_round_trip(root: Path) -> None:
    cases = load_cases(root)
    saved = [[_case_run(c, GOOD) for c in cases], [_case_run(c, BAD) for c in cases]]
    back = runs.from_json(json.loads(json.dumps(runs.to_json(saved))))
    assert back == saved


@pytest.mark.parametrize(
    "data",
    [{"schema": 2, "runs": []}, {"schema": 1}, {"schema": 1, "runs": []}, [], {"schema": 1, "runs": [{"cases": [{}]}]}],
)
def test_from_json_refuses_a_malformed_file(data: Any) -> None:
    with pytest.raises(runs.RunsFileError):
        runs.from_json(data)


@pytest.mark.parametrize(
    ("result", "method"), [("stale", None), ("verified", None), (None, "llm"), (None, "deterministic")]
)
def test_from_json_refuses_a_prediction_with_inconsistent_provenance(root: Path, result, method) -> None:
    cases = load_cases(root)
    document = runs.to_json([[_case_run(c, GOOD) for c in cases]])
    saved = document["runs"][0]["cases"][0]["predictions"]["final"][0]
    saved.update(result=result, method=method)
    if method is None:
        del saved["method"]  # an omitted method is the same as null
    with pytest.raises(runs.RunsFileError, match="method"):
        runs.from_json(document)


def test_from_json_refuses_an_unknown_method(root: Path) -> None:
    document = runs.to_json([[_case_run(c, GOOD) for c in load_cases(root)]])
    document["runs"][0]["cases"][0]["predictions"]["final"][0]["method"] = "heavy"
    with pytest.raises(runs.RunsFileError):
        runs.from_json(document)


def test_score_runs_refuses_a_case_whose_split_changed(root: Path) -> None:
    cases = load_cases(root)
    saved = [[_case_run(c, BAD) for c in cases]]
    gold = _gold("holdout")  # a-dev moves to holdout after its predictions were saved
    (root / "a-dev" / "gold.json").write_text(json.dumps(gold), encoding="utf-8")
    with pytest.raises(runs.RunsFileError, match=r"a-dev \(saved dev, now holdout\)"):
        runs.score_runs(saved, load_cases(root))


def test_score_runs_refuses_a_run_without_a_selected_case(root: Path) -> None:
    cases = load_cases(root)
    saved = [[_case_run(cases[0], GOOD)]]
    with pytest.raises(runs.RunsFileError, match="b-holdout"):
        runs.score_runs(saved, cases)
    assert len(runs.score_runs(saved, cases[:1])) == 1  # a saved but unselected case is just skipped


def test_rescoring_uses_the_current_labels(root: Path) -> None:
    cases = load_cases(root)
    saved = [[_case_run(c, BAD) for c in cases]]
    before = runs.total(runs.score_runs(saved, cases)[0], "final")
    assert (before.total.stale_tp, before.total.stale_fp) == (2, 2)
    # Relabel c2 as stale (e.g. a label fix): the same predictions now score as tp.
    gold = _gold("dev")
    gold["claims"][1].update(final="stale", evidence_keys=["port:8113"])
    (root / "a-dev" / "gold.json").write_text(json.dumps(gold), encoding="utf-8")
    after = runs.total(runs.score_runs(saved, load_cases(root))[0], "final")
    assert (after.total.stale_tp, after.total.stale_fp) == (3, 1)


def test_rescore_scores_the_same_with_or_without_the_attribution_keys(root: Path, tmp_path: Path, capsys) -> None:
    # A file saved before subject_json / downgrade_reason existed (keys absent) and one carrying
    # them go through --rescore's own loading path and print the same scores; the new file keeps them.
    cases = load_cases(root)
    attributed = (
        _p(3, "stale", ["port:8113"]),
        Prediction(
            anchor=(4, 4), claim_type="port", result="unverifiable", claim_id=4, method="llm",
            subject_json='{"polarity": "current", "port": 9000}', downgrade_reason="subject_untied",
        ),
    )
    new_doc = runs.to_json([[_case_run(c, attributed) for c in cases]])
    old_doc = json.loads(json.dumps(new_doc))
    for c in old_doc["runs"][0]["cases"]:
        for layer in runs.LAYERS:
            for pred in c["predictions"][layer]:
                pred.pop("subject_json")
                pred.pop("downgrade_reason")
    final = new_doc["runs"][0]["cases"][0]["predictions"]["final"]
    assert final[1]["downgrade_reason"] == "subject_untied"
    assert final[1]["subject_json"] == '{"polarity": "current", "port": 9000}'
    assert "downgrade_reason" not in old_doc["runs"][0]["cases"][0]["predictions"]["final"][1]

    new, old = tmp_path / "new.json", tmp_path / "old.json"
    new.write_text(json.dumps(new_doc), encoding="utf-8")
    old.write_text(json.dumps(old_doc), encoding="utf-8")
    back_new, back_old = runs.read_file(new), runs.read_file(old)
    assert back_new[0][0].predictions["final"][1].downgrade_reason == "subject_untied"
    assert back_old[0][0].predictions["final"][1].downgrade_reason is None
    assert back_old[0][0].predictions["final"][1].subject_json is None

    outs = []
    for path in (new, old):
        capsys.readouterr()
        assert eval_cli.main(["--root", str(root), "--rescore", str(path)]) == 0
        outs.append([line for line in capsys.readouterr().out.splitlines() if " stale P=" in line])
    assert outs[0] and outs[0] == outs[1]


# ----------------------------------------------------------- aggregation


def test_totals_split_by_dev_and_holdout(root: Path) -> None:
    cases = load_cases(root)
    scored = runs.score_runs([[_case_run(cases[0], GOOD), _case_run(cases[1], BAD)]], cases)[0]
    dev, holdout = runs.total(scored, "final", "dev"), runs.total(scored, "final", "holdout")
    assert (dev.total.stale_tp, dev.total.stale_fp) == (1, 0)
    assert (holdout.total.stale_tp, holdout.total.stale_fp) == (1, 1)
    assert runs.total([s for s in scored if s.case.split == "dev"], "final", "holdout") is None


def test_holdout_below_the_floor_is_not_confirmable(root: Path) -> None:
    holdout = load_case(root / "b-holdout")
    # 14 predicted stale in the run, all tp: 100% precision, still not confirmable.
    s = runs.Score.combine([score(holdout, GOOD, "final")] * 14)
    assert s.stale_precision == 1.0
    assert runs.holdout_confirmable([s]) == (False, "tp+fp per run=14; a run below 15")
    s15 = runs.Score.combine([score(holdout, GOOD, "final")] * 15)
    assert runs.holdout_confirmable([s15]) == (True, "tp+fp per run=15; every run >= 15")
    # The floor is on tp+fp, not on the ratio: 15 with fps is confirmable (and then read as a ratio).
    mixed = runs.Score.combine([score(holdout, BAD, "final")] * 8)
    assert runs.holdout_confirmable([mixed])[0] is True and mixed.stale_precision == 0.5


def test_three_runs_of_ten_are_not_confirmable(root: Path) -> None:
    # msg-675/677: repeating a run adds no independent prediction, so 3 x 10 is not 30.
    holdout = load_case(root / "b-holdout")
    ten = runs.Score.combine([score(holdout, GOOD, "final")] * 10)
    assert runs.holdout_confirmable([ten, ten, ten]) == (False, "tp+fp per run=10, 10, 10; a run below 15")


def test_one_run_below_the_floor_makes_the_whole_not_confirmable(root: Path) -> None:
    holdout = load_case(root / "b-holdout")
    fifteen = runs.Score.combine([score(holdout, GOOD, "final")] * 15)
    fourteen = runs.Score.combine([score(holdout, GOOD, "final")] * 14)
    assert runs.holdout_confirmable([fifteen, fourteen]) == (False, "tp+fp per run=15, 14; a run below 15")
    assert runs.holdout_confirmable([fifteen, fifteen]) == (True, "tp+fp per run=15, 15; every run >= 15")


def test_a_zero_denominator_is_n_a_and_not_confirmable(root: Path) -> None:
    holdout = load_case(root / "b-holdout")
    s = score(holdout, (_p(3, "verified"), _p(4, "verified")), "final")
    assert s.stale_precision is None
    assert "P=n/a (0/0)" in runs.summary(s)
    assert runs.holdout_confirmable([s]) == (False, "tp+fp per run=0; a run below 15")
    assert runs.holdout_confirmable([None]) == (False, "no holdout case")
    assert runs.holdout_confirmable([]) == (False, "no holdout case")


def _holdout_root(tmp_path: Path, names: list[str]) -> Path:
    r = tmp_path / "golden"
    for n in names:
        _write(r, n, "holdout")
    return r


def _saved(cases: list[GoldenCase], n_runs: int) -> list[list[runs.CaseRun]]:
    # GOOD: one stale tp per case per run.
    return [[_case_run(c, GOOD) for c in cases] for _ in range(n_runs)]


def test_ten_plus_five_per_run_over_two_files_is_confirmable(tmp_path: Path) -> None:
    # Round 3 gives 10 predicted stale per run, round 4 gives 5: added per run, 15 each, confirmable.
    r3 = [f"r3-{i:02d}" for i in range(10)]
    r4 = [f"r4-{i:02d}" for i in range(5)]
    cases = load_cases(_holdout_root(tmp_path, r3 + r4))
    by_id = {c.id: c for c in cases}
    file3 = _saved([by_id[n] for n in r3], 3)
    file4 = _saved([by_id[n] for n in r4], 3)
    assert runs.holdout_confirmable(_per_run(file3, [by_id[n] for n in r3]))[0] is False  # round 3 alone
    combined = runs.combine([file3, file4])
    assert [len(run) for run in combined] == [15, 15, 15]
    scored = runs.score_runs(combined, cases)
    assert runs.scores_json(scored)["holdout_final_confirmable"] == {
        "confirmable": True, "reason": "tp+fp per run=15, 15, 15; every run >= 15"
    }


def _per_run(saved: list[list[runs.CaseRun]], cases: list[GoldenCase]) -> list:
    return [runs.total(run, "final", "holdout") for run in runs.score_runs(saved, cases)]


def test_combine_refuses_files_with_different_run_counts(tmp_path: Path) -> None:
    cases = load_cases(_holdout_root(tmp_path, ["x", "y"]))
    with pytest.raises(runs.RunsFileError, match="different numbers of runs"):
        runs.combine([_saved(cases[:1], 3), _saved(cases[1:], 2)])


def test_combine_refuses_files_that_share_a_case(tmp_path: Path) -> None:
    cases = load_cases(_holdout_root(tmp_path, ["x", "y"]))
    with pytest.raises(runs.RunsFileError, match="case x is in file 1 and in file 2"):
        runs.combine([_saved(cases, 3), _saved(cases[:1], 3)])


def test_cli_rescore_of_two_files_pools_them_by_run(tmp_path: Path, capsys) -> None:
    root = _holdout_root(tmp_path, ["x", "y"])
    cases = load_cases(root)
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    a.write_text(json.dumps(runs.to_json(_saved(cases[:1], 2))), encoding="utf-8")
    b.write_text(json.dumps(runs.to_json(_saved(cases[1:], 2))), encoding="utf-8")
    out_json = tmp_path / "out.json"
    assert eval_cli.main(["--root", str(root), "--rescore", str(a), "--rescore", str(b), "--json", str(out_json)]) == 0
    out = capsys.readouterr().out
    assert "RUN 1 final holdout: stale P=100.0% (2/2)" in out and "RUN 2 final holdout: stale P=100.0% (2/2)" in out
    assert "HOLDOUT final precision: NOT confirmable (tp+fp per run=2, 2; a run below 15)" in out
    assert f"== rescored file {a}" in out and f"== rescored file {b}" in out
    document = json.loads(out_json.read_text(encoding="utf-8"))
    assert [d["path"] for d in document["rescored_from"]] == [str(a), str(b)]
    assert [len(r["cases"]) for r in document["runs"]] == [2, 2]
    c = tmp_path / "c.json"
    c.write_text(json.dumps(runs.to_json(_saved(cases[1:], 3))), encoding="utf-8")
    with pytest.raises(runs.RunsFileError):
        eval_cli.main(["--root", str(root), "--rescore", str(a), "--rescore", str(c)])


_OBS = {
    "lexora": {"temperature_sent": 0, "unknown": [], "tiers": {"light": {"models": {"m": {"answers": 1, "runs": [1]}}, "answers_without_model": 0}}},
    "lexora_check": {"ok": True, "reasons": []},
}


def test_rescore_keeps_the_sources_of_a_pooled_file(tmp_path: Path, capsys) -> None:
    root = _holdout_root(tmp_path, ["x", "y", "z"])
    cases = load_cases(root)
    a, b, c = tmp_path / "a.json", tmp_path / "b.json", tmp_path / "c.json"
    a.write_text(json.dumps(runs.to_json(_saved(cases[:1], 2)) | _OBS), encoding="utf-8")
    b.write_text(json.dumps(runs.to_json(_saved(cases[1:2], 2)) | _OBS), encoding="utf-8")
    c.write_text(json.dumps(runs.to_json(_saved(cases[2:], 2))), encoding="utf-8")
    pooled, again, nested = tmp_path / "pooled.json", tmp_path / "again.json", tmp_path / "nested.json"
    assert eval_cli.main(["--root", str(root), "--case", "x", "--case", "y", "--rescore", str(a), "--rescore", str(b), "--json", str(pooled)]) == 0
    sources = json.loads(pooled.read_text(encoding="utf-8"))["rescored_from"]
    assert [s["lexora_check"] for s in sources] == [_OBS["lexora_check"]] * 2
    # Rescoring the pooled file alone keeps its sources.
    assert eval_cli.main(["--root", str(root), "--case", "x", "--case", "y", "--rescore", str(pooled), "--json", str(again)]) == 0
    assert json.loads(again.read_text(encoding="utf-8"))["rescored_from"] == sources
    # Pooling it with another file nests them under its entry.
    capsys.readouterr()
    assert eval_cli.main(["--root", str(root), "--rescore", str(pooled), "--rescore", str(c), "--json", str(nested)]) == 0
    out = capsys.readouterr().out
    document = json.loads(nested.read_text(encoding="utf-8"))
    assert document["rescored_from"][0]["rescored_from"] == sources
    assert "rescored_from" not in document["rescored_from"][1] and "lexora" not in document["rescored_from"][1]
    assert f"== rescored file {a} (source of a pooled file)" in out
    assert out.count("LEXORA check: passed") == 2
    assert "(no Lexora observation saved)" in out  # file c only


def test_per_claim_counts_over_the_runs(root: Path) -> None:
    cases = load_cases(root)[:1]
    extra = GOOD + (Prediction(anchor=(1, 1), claim_type="path", result="stale", method="llm"),)
    scored = runs.score_runs([[_case_run(cases[0], GOOD)], [_case_run(cases[0], BAD)], [_case_run(cases[0], extra)]], cases)
    rows = {r["claim"]: (r["runs"], r["stale"], r["tp"], r["fp"]) for r in runs.per_claim(scored, "final")}
    assert rows == {"c1": (3, 3, 3, 0), "c2": (3, 1, 0, 1), "extra:path@1-1": (3, 1, 0, 1)}


def test_scores_json_lists_every_item_and_the_pooled_numbers(root: Path) -> None:
    cases = load_cases(root)
    scored = runs.score_runs([[_case_run(c, BAD) for c in cases]] * 2, cases)
    out = runs.scores_json(scored)
    final = out["final"]
    assert final["pooled"]["all"]["stale_tp"] == 4 and final["pooled"]["all"]["stale_fp"] == 4
    assert final["pooled"]["all"]["precision_denominator"] == 8
    assert final["pooled"]["holdout"]["stale_fp"] == 2
    assert [r["run"] for r in final["per_run"]] == [1, 2]
    assert [(i["run"], i["case_id"], i["kind"], i["source"]) for i in final["stale_fp_items"]] == [
        (1, "a-dev", "wrong_label", "llm"), (1, "b-holdout", "wrong_label", "llm"),
        (2, "a-dev", "wrong_label", "llm"), (2, "b-holdout", "wrong_label", "llm"),
    ]
    assert out["holdout_final_confirmable"] == {"confirmable": False, "reason": "tp+fp per run=2, 2; a run below 15"}
    json.dumps(out)  # serialisable


# ------------------------------------------------------------------- CLI


class _OneModel:
    def complete(self, messages, tier):
        return Completion(text="[]", model="fake-model")


@pytest.fixture
def fake_lexora(monkeypatch):
    """The CLI with run_e2e answered from a script, and sessions whose fake client names one model."""
    monkeypatch.setattr(eval_cli, "get_settings", lambda: None)
    monkeypatch.setattr(eval_cli, "session_from_settings", lambda *a, **k: nullcontext(SimpleNamespace(client=_OneModel())))
    monkeypatch.setattr(eval_cli, "judge_from_settings", lambda *a, **k: nullcontext(SimpleNamespace(client=_OneModel())))
    calls: list[str] = []

    def fake_run_e2e(case, session, judge):
        session.client.complete([], "light")
        judge.client.complete([], "light")
        calls.append(case.id)
        final = BAD if len(calls) % 2 == 0 else GOOD
        det = (_p(3, None), _p(4, None))
        return E2EResult(
            case_id=case.id, score=score(case, det, "deterministic"), predictions=det, extract={"failed_chunks": []},
            final_score=score(case, final, "final"), final_predictions=final, reconcile={"llm_downgraded": 0},
        )

    monkeypatch.setattr(eval_cli, "run_e2e", fake_run_e2e)
    return calls


def test_cli_repeat_runs_every_selected_case_n_times(root: Path, fake_lexora, capsys) -> None:
    assert eval_cli.main(["--root", str(root), "--repeat", "3"]) == 0
    assert fake_lexora == ["a-dev", "b-holdout"] * 3
    out = capsys.readouterr().out
    assert "== run 3/3" in out and "== pooled over 3 run(s)" in out
    assert "POOLED final all: stale P=66.7% (6/9) R=100.0% (6/6) (tp=6 fp=3 fn=0)" in out
    assert "POOLED final holdout:" in out and "POOLED final dev:" in out
    assert "HOLDOUT final precision: NOT confirmable (tp+fp per run=" in out
    assert "wrong_label source=llm port expected=verified got=stale" in out


def test_cli_split_selects_the_cases(root: Path, fake_lexora, capsys) -> None:
    assert eval_cli.main(["--root", str(root), "--split", "dev"]) == 0
    assert fake_lexora == ["a-dev"]
    out = capsys.readouterr().out
    assert "holdout" not in out.replace("[dev]", "")  # neither a holdout total nor the confirmability line


def test_cli_split_with_no_case_says_so(tmp_path: Path, fake_lexora, capsys) -> None:
    root = tmp_path / "golden"
    _write(root, "a-dev", "dev")
    assert eval_cli.main(["--root", str(root), "--split", "holdout"]) != 0
    assert "no holdout cases selected" in capsys.readouterr().err
    assert fake_lexora == []


def test_cli_json_then_rescore_reproduces_the_scores_without_lexora(root: Path, fake_lexora, tmp_path, monkeypatch, capsys) -> None:
    saved = tmp_path / "baseline.json"
    assert eval_cli.main(["--root", str(root), "--repeat", "2", "--json", str(saved)]) == 0
    first = capsys.readouterr().out
    document = json.loads(saved.read_text(encoding="utf-8"))
    assert [len(r["cases"]) for r in document["runs"]] == [2, 2]
    assert document["scores"]["final"]["stale_fp_items"]

    def no_lexora(*a, **k):
        raise AssertionError("rescore must not open Lexora")

    monkeypatch.setattr(eval_cli, "session_from_settings", no_lexora)
    monkeypatch.setattr(eval_cli, "run_e2e", no_lexora)
    again = tmp_path / "again.json"
    assert eval_cli.main(["--root", str(root), "--rescore", str(saved), "--json", str(again)]) == 0
    assert capsys.readouterr().out == first
    assert json.loads(again.read_text(encoding="utf-8")) == document

    assert eval_cli.main(["--root", str(root), "--rescore", str(saved), "--split", "dev"]) == 0
    assert "POOLED final all: stale P=" in capsys.readouterr().out


def test_cli_rescore_refuses_repeat(root: Path, tmp_path) -> None:
    with pytest.raises(SystemExit):
        eval_cli.main(["--root", str(root), "--rescore", str(tmp_path / "x.json"), "--repeat", "2"])


def test_cli_repeat_must_be_positive(root: Path) -> None:
    with pytest.raises(SystemExit):
        eval_cli.main(["--root", str(root), "--repeat", "0"])
