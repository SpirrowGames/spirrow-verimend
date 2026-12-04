"""Saved evaluation predictions under ``eval/runs/`` are byte-for-byte what their ``.meta.json`` records."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from verimend.eval import runs

RUNS_DIR = Path(__file__).resolve().parents[1] / "eval" / "runs"
METAS = sorted(RUNS_DIR.glob("*.meta.json"))


def test_there_is_at_least_one_saved_run() -> None:
    assert METAS


@pytest.mark.parametrize("meta_path", METAS, ids=lambda p: p.name)
def test_a_saved_run_matches_its_recorded_sha256_and_loads(meta_path: Path) -> None:
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    data = (RUNS_DIR / meta["file"]).read_bytes()
    assert hashlib.sha256(data).hexdigest() == meta["sha256"]
    runs.from_json(json.loads(data))
