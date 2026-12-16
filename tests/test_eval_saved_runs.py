"""Saved evaluation predictions under ``eval/runs/`` are byte-for-byte what their ``.meta.json`` records.

A saved run is stored gzip-compressed (``<name>.json.gz``); the bytes that must
not change are the decompressed JSON the run wrote (``sha256_json``), and the
stored file is pinned too (``sha256_gz``). The CLI tests read the stored file
through ``python -m verimend.eval --rescore``, the path the baseline comparison
uses, so that the gzip branch is shown not to skip the split and provenance checks.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from verimend.eval import __main__ as eval_cli
from verimend.eval import runs

RUNS_DIR = Path(__file__).resolve().parents[1] / "eval" / "runs"
METAS = sorted(RUNS_DIR.glob("*.meta.json"))
# A meta whose case fixture changed after its run says so in ``rescore_at_head``; its
# sha256 is still checked, its recorded scores are history (thread
# T-verimend-extractor-path-env-typing msg-796/798 and PR #47 gate round 2: dev-01-env-paths changed).
RESCORABLE = [p for p in METAS if "rescore_at_head" not in json.loads(p.read_text(encoding="utf-8"))]
BASELINE = RUNS_DIR / "baseline-d5f6943.json.gz"


def _case_args(path: Path) -> list[str]:
    """``--case`` for every case the saved file holds: a file need not cover the whole split."""
    doc = json.loads(gzip.decompress(path.read_bytes()))
    ids = sorted({c["case_id"] for run in doc["runs"] for c in run["cases"]})
    return [arg for case_id in ids for arg in ("--case", case_id)]


def test_there_is_at_least_one_saved_run() -> None:
    assert METAS


@pytest.mark.parametrize("meta_path", METAS, ids=lambda p: p.name)
def test_a_saved_run_matches_its_recorded_sha256_and_loads(meta_path: Path) -> None:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    path = RUNS_DIR / meta["file"]
    assert path.suffix == ".gz"
    stored = path.read_bytes()
    assert hashlib.sha256(stored).hexdigest() == meta["sha256_gz"]
    data = gzip.decompress(stored)
    assert hashlib.sha256(data).hexdigest() == meta["sha256_json"]
    runs.from_json(json.loads(data))


def test_the_baseline_keeps_the_measurement_1_json_bytes() -> None:
    # msg-421 recorded this sha256 for the uncompressed baseline; compression must not change it.
    data = gzip.decompress(BASELINE.read_bytes())
    assert hashlib.sha256(data).hexdigest() == "56cadfdc35d2f2d65b2d7aa5a4a02f56f16d684efeaff872f1459faa611b81dc"


def test_cli_rescore_of_the_gz_baseline_reproduces_measurement_1(capsys) -> None:
    # The baseline's own cases: dev cases added after it (dev-01-env-paths) are not in it.
    assert eval_cli.main(["--split", "dev", *_case_args(BASELINE), "--rescore", str(BASELINE)]) == 0
    out = capsys.readouterr().out
    assert "POOLED final dev: stale P=86.4% (57/66) R=65.5% (57/87) (tp=57 fp=9 fn=30)" in out
    for i in (1, 2, 3):
        assert f"RUN {i} final dev: stale P=86.4% (19/22) R=65.5% (19/29) (tp=19 fp=3 fn=10)" in out


def test_only_the_superseded_pr47_dev_runs_are_exempt_from_rescoring() -> None:
    # The four earlier PR #47 measurements (old prompt; pre-round-2; pre-round-3 prompt; pre-round-4 fixture). Kept as the record
    # Takahito's ruling A asked for ("7b2e5a7 is the old prompt's value"); a new exemption
    # must be added here by name.
    assert sorted(p.name for p in METAS if p not in RESCORABLE) == [
        "dev-ept-7b2e5a7.meta.json",
        "dev-eptcut-d4236a2.meta.json",
        "dev-eptr2-1506a4a.meta.json",
        "dev-eptr3-033d078.meta.json",
    ]


@pytest.mark.parametrize("meta_path", RESCORABLE, ids=lambda p: p.name)
def test_cli_rescore_of_a_saved_run_reproduces_its_recorded_final_scores(meta_path: Path, capsys) -> None:
    # The pooled and per-run final-layer counts a meta records are what --rescore prints for its file.
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    split = meta.get("split", "dev")
    path = RUNS_DIR / meta["file"]
    assert eval_cli.main(["--split", split, *_case_args(path), "--rescore", str(path)]) == 0
    out = capsys.readouterr().out
    pooled = meta["final_stale_pooled"]
    assert f"({pooled['precision']}) R=" in out
    assert f"({pooled['recall']}) (tp={pooled['tp']} fp={pooled['fp']} fn={pooled['fn']})" in out
    pooled_line = next(line for line in out.splitlines() if line.startswith(f"POOLED final {split}:"))
    assert f"(tp={pooled['tp']} fp={pooled['fp']} fn={pooled['fn']})" in pooled_line
    per = meta["final_stale_per_run"]
    for i in range(1, meta["runs"] + 1):
        run_line = next(line for line in out.splitlines() if line.startswith(f"RUN {i} final {split}:"))
        assert f"(tp={per['tp']} fp={per['fp']} fn={per['fn']})" in run_line


def test_the_round_3_holdout_rescores_to_its_measurement_and_is_not_confirmable(capsys) -> None:
    # msg-672: 27/30 pooled, 9/10 in every run. msg-675: 10 per run is below the per-run floor.
    path = RUNS_DIR / "holdout3-e488fce.json.gz"
    assert sorted(_case_args(path)[1::2]) == [
        "holdout3-01-scheduled-jobs", "holdout3-02-near-names", "holdout3-03-listener-ports",
        "holdout3-04-inbox-behavior", "holdout3-05-renamed-arguments",
    ]
    assert eval_cli.main(["--split", "holdout", *_case_args(path), "--rescore", str(path)]) == 0
    out = capsys.readouterr().out
    assert "POOLED final holdout: stale P=90.0% (27/30) R=90.0% (27/30) (tp=27 fp=3 fn=3)" in out
    assert "HOLDOUT final precision: NOT confirmable (tp+fp per run=10, 10, 10; a run below 15)" in out


def test_rounds_3_and_4_pooled_reach_the_floor_and_rescore_to_their_measurement(capsys) -> None:
    # msg-701 (POOL = pass): round 3 pooled with round 4 by --rescore. 19/22 in every run, so
    # every run reaches the per-run floor of 15, and the pooled precision is 57/66.
    r3 = RUNS_DIR / "holdout3-e488fce.json.gz"
    r4 = RUNS_DIR / "holdout4-2b62882.json.gz"
    assert sorted(_case_args(r4)[1::2]) == [
        "holdout4-01-batch-commands", "holdout4-02-gateway-ports", "holdout4-03-invoice-arguments",
        "holdout4-04-kiln-behavior", "holdout4-05-swapped-names",
    ]
    argv = ["--split", "holdout", *_case_args(r3), *_case_args(r4), "--rescore", str(r3), "--rescore", str(r4)]
    assert eval_cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "POOLED final holdout: stale P=86.4% (57/66) R=90.5% (57/63) (tp=57 fp=9 fn=6)" in out
    for i in (1, 2, 3):
        assert f"RUN {i} final holdout: stale P=86.4% (19/22) R=90.5% (19/21) (tp=19 fp=3 fn=2)" in out
    assert "HOLDOUT final precision: confirmable (tp+fp per run=22, 22, 22; every run >= 15)" in out


def _tampered(tmp_path: Path, edit) -> Path:
    doc: dict[str, Any] = json.loads(gzip.decompress(BASELINE.read_bytes()))
    edit(doc)
    path = tmp_path / "tampered.json.gz"
    path.write_bytes(gzip.compress(json.dumps(doc).encode("utf-8")))
    return path


def test_cli_rescore_refuses_a_gz_file_whose_case_moved_split(tmp_path: Path) -> None:
    def move(doc: dict[str, Any]) -> None:
        doc["runs"][0]["cases"][0]["split"] = "holdout"

    path = _tampered(tmp_path, move)
    with pytest.raises(runs.RunsFileError, match=r"saved holdout, now dev"):
        eval_cli.main(["--split", "dev", *_case_args(BASELINE), "--rescore", str(path)])


def test_cli_rescore_refuses_a_gz_file_with_inconsistent_provenance(tmp_path: Path) -> None:
    def drop_method(doc: dict[str, Any]) -> None:
        for case in doc["runs"][0]["cases"]:
            for p in case["predictions"]["final"]:
                if p.get("result") is not None:
                    p["method"] = None
                    return
        raise AssertionError("the baseline has no final verdict to tamper with")

    path = _tampered(tmp_path, drop_method)
    with pytest.raises(runs.RunsFileError, match="method None"):
        eval_cli.main(["--split", "dev", *_case_args(BASELINE), "--rescore", str(path)])


def test_cli_rescore_refuses_a_gz_name_that_is_not_gzip(tmp_path: Path) -> None:
    path = tmp_path / "plain.json.gz"
    path.write_bytes(gzip.decompress(BASELINE.read_bytes()))
    with pytest.raises(runs.RunsFileError, match="not a readable gzip file"):
        eval_cli.main(["--split", "dev", *_case_args(BASELINE), "--rescore", str(path)])


SUPERSEDED = [
    p for p in METAS
    if p not in RESCORABLE or "superseded" in json.loads(p.read_text(encoding="utf-8"))
]


@pytest.mark.parametrize("meta_path", SUPERSEDED, ids=lambda p: p.name)
def test_a_superseded_run_does_not_claim_the_shipping_prompt(meta_path: Path) -> None:
    # PR #47 gate round 3, obj 2: a superseded meta names its own prompt and points at the
    # current run. Round 5 (advisory): it points through test_eval_dev01_subjects.SAVED,
    # the one place that names the current run, so a new measurement rewrites no history.
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert "not the prompt that ships" in meta["prompt"].lower()
    assert "on the prompt that ships" not in meta["use"]
    assert "tests/test_eval_dev01_subjects.py" in meta["prompt"] + meta.get("superseded", "")


def test_the_current_dev_run_is_a_rescorable_saved_run() -> None:
    from test_eval_dev01_subjects import SAVED

    meta = RUNS_DIR / SAVED.name.replace(".json.gz", ".meta.json")
    assert meta in RESCORABLE
    assert "superseded" not in json.loads(meta.read_text(encoding="utf-8"))
