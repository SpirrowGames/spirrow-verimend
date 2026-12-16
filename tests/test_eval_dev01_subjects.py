"""The saved dev run's extracted subjects match ``dev-01-env-paths``'s gold subjects exactly, in every repeat.

Scoring never reads a subject (``Prediction`` docstring), so a swapped neighbour
name (``upload_dir`` <-> ``ARCHIVE_ROOT``) would leave the type scoring unchanged
and is caught only here. The exact subject is what the case measures, so it is
asserted here, independently of scoring (PR #47 gate round 1, obj 3). The saved
run is the one measured on the prompt that ships (after the cut of msg-796/798 and
PR #47 gate rounds 2-5, on the round-4 fixture). ``SAVED`` is the one place that names
it: superseded run metas point here instead of naming a file
(tests/test_eval_saved_runs.py::test_a_superseded_run_does_not_claim_the_shipping_prompt).

Each gold claim pairs with the predictions whose anchor overlaps its own and whose
type is one of its allowed types. Exactly one must pair; its parsed
``subject_json`` must equal the gold subject: shape, spelling, case, polarity,
and null for null.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from verimend.eval import runs
from verimend.eval.golden import GOLDEN_DIR, GoldenCase, Prediction, load_case

CASE_ID = "dev-01-env-paths"
SAVED = Path(__file__).resolve().parents[1] / "eval" / "runs" / "dev-eptr5-659e146.json.gz"


def _overlaps(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return max(a[0], b[0]) <= min(a[1], b[1])


def subject_mismatches(case: GoldenCase, predicted: tuple[Prediction, ...]) -> list[str]:
    """One line per gold claim whose subject is missing, ambiguous or not exactly the gold subject."""
    problems = []
    for claim in case.claims:
        paired = [
            p for p in predicted if p.claim_type in claim.allowed_types and _overlaps(claim.anchor, p.anchor)
        ]
        if len(paired) != 1:
            problems.append(f"{claim.id}: {len(paired)} predictions pair with it")
            continue
        raw = paired[0].subject_json
        got = None if raw is None else json.loads(raw)
        if got != claim.subject:
            problems.append(f"{claim.id}: subject {got!r}, gold {claim.subject!r}")
    return problems


def _case() -> GoldenCase:
    return load_case(Path(GOLDEN_DIR) / CASE_ID)


def _saved_predictions() -> list[tuple[Prediction, ...]]:
    found = [c.predictions["final"] for run in runs.read_file(SAVED) for c in run if c.case_id == CASE_ID]
    assert len(found) == 3, "the saved dev run holds three repeats of the case"
    return found


@pytest.mark.parametrize("repeat", [0, 1, 2])
def test_every_saved_repeat_extracts_each_gold_subject_exactly(repeat: int) -> None:
    assert subject_mismatches(_case(), _saved_predictions()[repeat]) == []


def _swap(predicted: tuple[Prediction, ...], a: str, b: str) -> tuple[Prediction, ...]:
    def swapped(p: Prediction) -> Prediction:
        raw = p.subject_json
        if raw is None:
            return p
        if a in raw:
            return p.model_copy(update={"subject_json": raw.replace(a, b)})
        return p.model_copy(update={"subject_json": raw.replace(b, a)})

    return tuple(swapped(p) for p in predicted)


def test_a_swapped_neighbour_name_is_reported() -> None:
    swapped = _swap(_saved_predictions()[0], '"upload_dir"', '"ARCHIVE_ROOT"')
    problems = subject_mismatches(_case(), swapped)
    assert [p.split(":")[0] for p in problems] == ["s1", "s2"]


def test_a_missing_or_doubled_prediction_is_reported() -> None:
    predicted = _saved_predictions()[0]
    case = _case()
    s1 = case.claims[0]
    without = tuple(p for p in predicted if not _overlaps(s1.anchor, p.anchor))
    assert subject_mismatches(case, without)[0] == "s1: 0 predictions pair with it"
    doubled = predicted + tuple(p for p in predicted if _overlaps(s1.anchor, p.anchor))
    assert subject_mismatches(case, doubled)[0] == "s1: 2 predictions pair with it"
