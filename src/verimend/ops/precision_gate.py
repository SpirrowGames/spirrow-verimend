"""The nightly precision gate (M4 (g)): measure stale precision on the golden set before a run may mend.

Spec: thread T-verimend-m4-nightly-operation, msg-767 as revised by msg-769 and
msg-800, approved by Einstein after msg-800 (no conditions).

Where it runs. ``verimend run --precision-gate`` -- the systemd oneshot's
``ExecStart`` (the timer and ``systemctl start spirrow-verimend.service``) --
calls ``run_gate`` inside the run's ``crawl_run``, holding the run lock, before
collect (``verimend.pipeline.run_pipeline``'s ``precision_gate``). A plain
``verimend run`` from the CLI does not run it, and its run has no
``stats.precision_gate`` key at all
(tests/test_precision_gate.py::test_only_run_with_the_flag_is_gated and
::test_without_a_gate_the_run_has_no_precision_gate_key). There is no cache:
every gated run measures (msg-769, Obj-26-1).

What it measures. Every case of the golden set (``--split all``) once, through
strict Lexora sessions on the run's own tier, scored on the ``final`` layer.
The golden set is a regression detector here, not an estimate of population
precision: dev was tuned on and holdout round 5 has been used (msg-767).

How it judges (msg-800, Obj-27-1), in two steps:

1. The measurement is *valid* only when all of these hold; otherwise the
   outcome is ``inconclusive`` and ``reasons`` says which failed:
   - ``VERIMEND_GATE_EXPECTED_MODEL`` is set (checked before any Lexora call);
   - the settings send the extractor and the judge on one tier (before any call);
   - every case loaded from the golden set was scored (``cases_scored ==
     cases_expected``, and at least one case);
   - no case lost a chunk (``failed_chunks == 0``);
   - the Lexora check passed on that tier (``verimend.eval.lexora_config.check``);
   - every tier observed answered with the expected model only;
   - ``tp + fp > 0``.
   An exception from the measurement is ``inconclusive`` too, with ``error``
   naming its class; the counts it never reached are ``null``
   (tests/test_precision_gate.py::test_an_exception_mid_measurement_is_inconclusive_with_null_counts).
   The expected model and the tiers are checked before any Lexora call
   (::test_an_unset_expected_model_is_inconclusive_before_any_lexora_call,
   ::test_tiers_that_differ_are_inconclusive_before_any_lexora_call).
2. Only a valid measurement is compared, in integers: ``10 * tp >= 9 * (tp + fp)``
   is ``pass``, anything else ``below``
   (tests/test_precision_gate.py::test_a_valid_measurement_is_compared_in_integers and
   ::test_an_invalid_measurement_is_inconclusive_even_above_the_threshold).

What the pipeline does with it: anything but ``pass`` stops the run before
collect, so neither the mender nor publish is reached, and the run is
``failed`` with the record in ``stats.precision_gate``
(tests/test_precision_gate.py::test_a_below_gate_fails_the_run_before_collect_mend_and_publish). ``GET /attention``
reads the record as the ``precision_gate`` reason (``verimend.ops.attention``).

Cost: the gate calls only the run's own tier. Takahito's ruling of 2026-12-14
(thread msg-794) exempts the Lexora light / heavy tiers from cost accounting as
long as they cannot fall back to a paid route; that is a deployment check of
the Lexora instance the gate connects to (deploy/README.md), not something this
module can see.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

from verimend.eval import lexora_config
from verimend.eval.e2e import E2EResult, run_e2e
from verimend.eval.golden import GOLDEN_DIR, GoldenCase, Score, load_cases

log = logging.getLogger(__name__)

PASS = "pass"
BELOW = "below"
INCONCLUSIVE = "inconclusive"
OUTCOMES = (PASS, BELOW, INCONCLUSIVE)

# The threshold of design 8 as integers: precision >= 9/10.
THRESHOLD_NUM, THRESHOLD_DEN = 9, 10

SessionFactory = Callable[..., AbstractContextManager[Any]]
RunCase = Callable[[GoldenCase, Any, Any], E2EResult]


def empty_record(tier: str | None, expected_model: str | None) -> dict[str, Any]:
    """The record before anything is known: every count ``null``."""
    return {
        "outcome": INCONCLUSIVE,
        "precision": None,
        "tp": None,
        "fp": None,
        "fn": None,
        "cases_expected": None,
        "cases_scored": None,
        "failed_chunks": None,
        "tier": tier,
        "models": None,
        "expected_model": expected_model,
        "reasons": [],
        "error": None,
    }


def decide(record: dict[str, Any]) -> dict[str, Any]:
    """Fill ``outcome`` (and ``precision``) from the counts in ``record``: the two steps of the module docstring.

    ``reasons`` already in the record (a check that failed before the counts)
    make it ``inconclusive``; so does any missing count.
    """
    reasons: list[str] = list(record["reasons"])
    expected, scored = record["cases_expected"], record["cases_scored"]
    if record["error"] is not None:
        reasons.append(f"error: {record['error']}")
    if not isinstance(expected, int) or not isinstance(scored, int):
        reasons.append("cases: not counted")
    elif expected == 0:
        reasons.append("cases: the golden set has no case")
    elif scored != expected:
        reasons.append(f"cases: {scored} of {expected} scored")
    failed = record["failed_chunks"]
    if not isinstance(failed, int):
        reasons.append("failed_chunks: not counted")
    elif failed != 0:
        reasons.append(f"failed_chunks: {failed}")
    tp, fp = record["tp"], record["fp"]
    if not isinstance(tp, int) or not isinstance(fp, int):
        reasons.append("tp/fp: not counted")
    elif tp + fp == 0:
        reasons.append("tp+fp = 0: precision undefined")
    out = dict(record)
    out["reasons"] = _unique(reasons)
    if out["reasons"]:
        out["outcome"] = INCONCLUSIVE
        out["precision"] = tp / (tp + fp) if isinstance(tp, int) and isinstance(fp, int) and tp + fp else None
        return out
    out["precision"] = tp / (tp + fp)
    out["outcome"] = PASS if THRESHOLD_DEN * tp >= THRESHOLD_NUM * (tp + fp) else BELOW
    return out


def run_gate(
    settings: Any,
    *,
    root: Path | str = GOLDEN_DIR,
    make_session: SessionFactory | None = None,
    make_judge: SessionFactory | None = None,
    run_case: RunCase = run_e2e,
) -> dict[str, Any]:
    """Measure and judge. A failure of the measurement -- a session that cannot be built, a missing golden set,
    an exception from a case -- is returned as ``inconclusive``, not raised
    (tests/test_precision_gate.py::test_an_unset_lexora_url_is_inconclusive_not_raised,
    ::test_a_missing_golden_set_is_inconclusive,
    ::test_an_exception_mid_measurement_is_inconclusive_with_null_counts).

    ``make_session`` / ``make_judge`` default to the production Lexora sessions
    and are called with ``strict=True``; they and ``run_case`` are injectable
    for tests.
    """
    if make_session is None:
        from verimend.extractor import session_from_settings as make_session
    if make_judge is None:
        from verimend.reconciler import judge_from_settings as make_judge

    tier = settings.extractor_tier
    expected_model = (settings.gate_expected_model or "").strip() or None
    record = empty_record(tier, expected_model)
    if expected_model is None:
        record["reasons"] = ["expected_model_unset: VERIMEND_GATE_EXPECTED_MODEL is not set"]
        return decide(record)
    tier_reasons = lexora_config.settings_reasons(settings, tier)
    if tier_reasons:
        record["reasons"] = list(tier_reasons)
        return decide(record)
    try:
        cases = load_cases(root)
    except Exception as exc:
        log.exception("precision gate: the golden set under %s could not be loaded", root)
        record["error"] = exc.__class__.__name__
        return decide(record)
    record["cases_expected"] = len(cases)
    if not cases:
        record["cases_scored"] = 0
        return decide(record)

    model_log = lexora_config.ModelLog()
    results: list[E2EResult] = []
    try:
        with make_session(settings, strict=True) as session, make_judge(settings, strict=True) as judge:
            lexora_config.wrap(session, model_log)
            lexora_config.wrap(judge, model_log)
            model_log.start_run()
            for case in cases:
                results.append(run_case(case, session, judge))
    except Exception as exc:
        log.error(
            "precision gate: the measurement stopped after %d of %d case(s) had completed: %s",
            len(results), len(cases), exc,
        )
        record["error"] = exc.__class__.__name__
        record["cases_scored"] = _scored(results)
        record["models"] = model_log.model_names()
        return decide(record)

    record["cases_scored"] = _scored(results)
    record["failed_chunks"] = sum(len(r.extract.get("failed_chunks", [])) for r in results)
    record["models"] = model_log.model_names()
    reasons = list(lexora_config.check(model_log, tier).reasons)
    for observed_tier, names in record["models"].items():
        if names != [expected_model]:
            reasons.append(f"model_mismatch: tier {observed_tier} answered with {names}, expected [{expected_model!r}]")
    record["reasons"] = reasons
    final = [r.final_score for r in results]
    if any(s is None for s in final):
        record["reasons"].append("final layer: not scored")
        return decide(record)
    total = Score.combine(final).total if final else None
    if total is not None:
        record["tp"], record["fp"], record["fn"] = total.stale_tp, total.stale_fp, total.stale_fn
    return decide(record)


def _scored(results: Sequence[E2EResult]) -> int:
    """How many cases were scored on the final layer -- the layer the gate judges; a result without a
    ``final_score`` is not counted (tests/test_precision_gate.py::test_a_missing_final_score_is_inconclusive_and_not_counted_as_scored).
    """
    return sum(1 for r in results if r.final_score is not None)


def _unique(items: Sequence[str]) -> list[str]:
    seen: list[str] = []
    for item in items:
        if item not in seen:
            seen.append(item)
    return seen
