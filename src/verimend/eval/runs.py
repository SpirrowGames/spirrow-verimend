"""Repeated runs of the golden set: saved predictions, rescoring, aggregation and the report.

A *run* is one pass of ``run_e2e`` over the selected cases. ``python -m
verimend.eval --repeat N`` makes N runs. Their predictions can be written to
JSON (``to_json``) and scored again later with whatever labels are current
(``from_json`` + ``score_runs``). The scorer is deterministic given the
predictions, so rescoring needs no Lexora call. This is how a baseline is
compared with a later run on the same cases and the same label version.

Every precision / recall is reported with its tp / fp / fn and its denominator.
A zero denominator is ``n/a``, never a number. For the holdout split, the
report also states whether the final-layer precision is *confirmable*. The
floor ``HOLDOUT_MIN_PREDICTED_STALE`` applies to each run on its own: for each
run, tp and fp are added over every selected holdout case, and every run needs
tp+fp of at least the floor, whatever the ratio. Runs are never added to each
other, because repeating a run adds no independent prediction: three runs of 10
predictions are not confirmable
(tests/test_eval_runs.py::test_three_runs_of_ten_are_not_confirmable,
::test_one_run_below_the_floor_makes_the_whole_not_confirmable). The
precision itself is still the pooled tp/(tp+fp) over all runs.

Saved files from separate rounds can be rescored together (``read_rescore``,
``--rescore A --rescore B``): their runs are matched by index, so run r of the
result holds run r of every file, and the floor then applies to that sum
(tests/test_eval_runs.py::test_ten_plus_five_per_run_over_two_files_is_confirmable).
Files with different numbers of runs, or that share a case, are refused
(tests/test_eval_runs.py::test_combine_refuses_files_with_different_run_counts,
::test_combine_refuses_files_that_share_a_case).
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from verimend.eval import golden
from verimend.eval.golden import GoldenCase, Layer, Prediction, Score, StaleItem

SCHEMA = 1
LAYERS: tuple[Layer, ...] = ("deterministic", "final")
SPLITS = ("dev", "holdout")
# Agreed in thread T-verimend-stale-precision-to-90 (msg-381/383): an operating
# floor, chosen so that a second fp already drops below 90%; not a statistical bound.
HOLDOUT_MIN_PREDICTED_STALE = 15


class RunsFileError(ValueError):
    """A saved-predictions file is malformed or does not cover the selected cases."""


@dataclass(frozen=True)
class CaseRun:
    """One case in one run: what the pipeline predicted on each layer."""

    case_id: str
    split: str
    predictions: Mapping[str, tuple[Prediction, ...]]  # layer -> predictions
    failed_chunks: int = 0
    llm_downgraded: int = 0


@dataclass(frozen=True)
class ScoredCase:
    run: int  # 1-based
    case: GoldenCase
    scores: Mapping[str, Score]  # layer -> score
    failed_chunks: int
    llm_downgraded: int


# ------------------------------------------------------------- the file


def to_json(runs: Sequence[Sequence[CaseRun]]) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "runs": [
            {
                "run": i,
                "cases": [
                    {
                        "case_id": c.case_id,
                        "split": c.split,
                        "failed_chunks": c.failed_chunks,
                        "llm_downgraded": c.llm_downgraded,
                        "predictions": {
                            layer: [p.model_dump(mode="json") for p in c.predictions[layer]] for layer in LAYERS
                        },
                    }
                    for c in run
                ],
            }
            for i, run in enumerate(runs, start=1)
        ],
    }


def read_file(path: str | Path) -> list[list[CaseRun]]:
    """Read a predictions file written by ``--json``, gzip-compressed when its name ends in ``.gz``.

    The decompressed document goes through ``from_json`` like a plain one, so a
    ``.gz`` file gets the same provenance checks
    (tests/test_eval_saved_runs.py::test_cli_rescore_refuses_a_gz_file_with_inconsistent_provenance).
    """
    return from_json(read_document(path))


def read_document(path: str | Path) -> Any:
    """The JSON document of a ``--json`` file (gzip when the name ends in ``.gz``), unchecked."""
    path = Path(path)
    raw = path.read_bytes()
    if path.suffix == ".gz":
        try:
            raw = gzip.decompress(raw)
        except (OSError, EOFError) as exc:
            raise RunsFileError(f"{path}: not a readable gzip file: {exc!r}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RunsFileError(f"{path}: not a JSON document: {exc!r}") from exc
    return data


def from_json(data: Any) -> list[list[CaseRun]]:
    """Read ``to_json``'s output back. Raises ``RunsFileError``."""
    try:
        if data.get("schema") != SCHEMA:
            raise RunsFileError(f"unsupported schema {data.get('schema')!r} (expected {SCHEMA})")
        runs = []
        for run in data["runs"]:
            runs.append(
                [
                    CaseRun(
                        case_id=c["case_id"],
                        split=c["split"],
                        failed_chunks=c.get("failed_chunks", 0),
                        llm_downgraded=c.get("llm_downgraded", 0),
                        predictions={
                            layer: tuple(_saved_prediction(c["case_id"], layer, p) for p in c["predictions"][layer])
                            for layer in LAYERS
                        },
                    )
                    for c in run["cases"]
                ]
            )
    except RunsFileError:
        raise
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise RunsFileError(f"malformed predictions file: {exc!r}") from exc
    if not runs:
        raise RunsFileError("the predictions file holds no run")
    return runs


def combine(files: Sequence[Sequence[Sequence[CaseRun]]]) -> list[list[CaseRun]]:
    """The runs of several saved files, matched by index: run r holds run r of every file.

    Every file must hold the same number of runs, and no case may appear in
    two files: pooling the same case twice would count its predictions twice.
    Raises ``RunsFileError``.
    """
    if not files:
        raise RunsFileError("no predictions file")
    counts = [len(f) for f in files]
    if len(set(counts)) != 1:
        raise RunsFileError(f"the files hold different numbers of runs: {counts}")
    owner: dict[str, int] = {}
    for i, f in enumerate(files, start=1):
        for case_id in sorted({c.case_id for run in f for c in run}):
            if case_id in owner:
                raise RunsFileError(f"case {case_id} is in file {owner[case_id]} and in file {i}")
            owner[case_id] = i
    return [[c for f in files for c in f[r]] for r in range(counts[0])]


def read_rescore(paths: Sequence[str | Path]) -> tuple[list[list[CaseRun]], list[dict[str, Any] | None]]:
    """The runs of the ``--rescore`` files combined by ``combine``, and each file's observation (see ``observation_of``)."""
    files: list[list[list[CaseRun]]] = []
    observations: list[dict[str, Any] | None] = []
    for path in paths:
        document = read_document(path)
        files.append(from_json(document))
        observations.append(observation_of(document))
    return combine(files), observations


def observation_of(document: Any) -> dict[str, Any] | None:
    """What a saved file records about where its predictions came from, or None if nothing.

    A live run's file carries its Lexora observation (``lexora`` and
    ``lexora_check``). A file written by a pooled ``--rescore`` carries
    ``rescored_from`` instead, one entry per source file; that list is kept
    as it is, so the source observations survive a later rescore or pooling
    (tests/test_eval_runs.py::test_rescore_keeps_the_sources_of_a_pooled_file).
    """
    if not isinstance(document, dict):
        return None
    if isinstance(document.get("lexora"), dict):
        return {k: document[k] for k in ("lexora", "lexora_check") if k in document}
    if isinstance(document.get("rescored_from"), list):
        return {"rescored_from": document["rescored_from"]}
    return None


def _saved_prediction(case_id: str, layer: str, data: Any) -> Prediction:
    """A saved prediction, held to the provenance the end-to-end run records.

    A verdict (``result`` set) needs a known ``method``; no verdict needs no
    method. Hand-made ``Prediction``s passed straight to ``golden.score`` stay
    permissive; a saved file is not
    (tests/test_eval_runs.py::test_from_json_refuses_a_prediction_with_inconsistent_provenance).
    """
    p = Prediction.model_validate(data)
    if (p.result is None) != (p.method is None):
        raise RunsFileError(
            f"{case_id} {layer} claim {p.claim_id}: result {p.result!r} with method {p.method!r}"
            " (a verdict needs deterministic / llm, no verdict needs none)"
        )
    return p


def score_runs(runs: Sequence[Sequence[CaseRun]], cases: Sequence[GoldenCase]) -> list[list[ScoredCase]]:
    """Score every saved run of ``cases`` against the cases' current labels.

    Every selected case must be present in every run: comparing runs over
    different case sets is the mistake this exists to prevent. A case saved
    under another split than its current one is refused too, so that dev
    predictions are never counted as holdout ones
    (tests/test_eval_runs.py::test_score_runs_refuses_a_case_whose_split_changed).
    Cases saved but not selected are skipped.
    """
    out = []
    for i, run in enumerate(runs, start=1):
        by_id = {c.case_id: c for c in run}
        missing = [case.id for case in cases if case.id not in by_id]
        if missing:
            raise RunsFileError(f"run {i} has no predictions for: {', '.join(missing)}")
        moved = [f"{c.id} (saved {by_id[c.id].split}, now {c.split})" for c in cases if by_id[c.id].split != c.split]
        if moved:
            raise RunsFileError(f"run {i} saved these cases under another split: {', '.join(moved)}")
        out.append(
            [
                ScoredCase(
                    run=i,
                    case=case,
                    scores={layer: golden.score(case, by_id[case.id].predictions[layer], layer) for layer in LAYERS},
                    failed_chunks=by_id[case.id].failed_chunks,
                    llm_downgraded=by_id[case.id].llm_downgraded,
                )
                for case in cases
            ]
        )
    return out


# ------------------------------------------------------------ aggregation


def total(scored: Iterable[ScoredCase], layer: Layer, split: str | None = None) -> Score | None:
    """The combined score of ``layer`` over ``scored`` (only ``split`` cases if given); None if no case."""
    scores = [s.scores[layer] for s in scored if split is None or s.case.split == split]
    return Score.combine(scores) if scores else None


def holdout_confirmable(per_run_holdout_final: Sequence[Score | None]) -> tuple[bool, str]:
    """Whether a holdout final-layer precision may be read at all (thread msg-381 Obj-1-1, msg-675/677).

    Takes one holdout final-layer total per run. Every run needs tp+fp of at
    least ``HOLDOUT_MIN_PREDICTED_STALE``; the runs are not added to each other.
    """
    if not per_run_holdout_final or any(s is None for s in per_run_holdout_final):
        return False, "no holdout case"
    predicted = [s.total.stale_tp + s.total.stale_fp for s in per_run_holdout_final]  # type: ignore[union-attr]
    shown = ", ".join(str(n) for n in predicted)
    if min(predicted) < HOLDOUT_MIN_PREDICTED_STALE:
        return False, f"tp+fp per run={shown}; a run below {HOLDOUT_MIN_PREDICTED_STALE}"
    return True, f"tp+fp per run={shown}; every run >= {HOLDOUT_MIN_PREDICTED_STALE}"


def _holdout_per_run(runs: Sequence[Sequence[ScoredCase]]) -> list[Score | None]:
    return [total(run, "final", "holdout") for run in runs]


def per_claim(runs: Sequence[Sequence[ScoredCase]], layer: Layer) -> list[dict[str, Any]]:
    """Per claim over the runs: how often it was predicted stale, and how often that was a tp / fp.

    Rows are the gold claims that are stale or were predicted stale at least
    once, plus the extra (unpaired) stale predictions keyed by anchor and type.
    Repeated runs of one case are not independent examples; this table shows
    which claims the pooled numbers come from.
    """
    rows: dict[tuple[str, str], dict[str, Any]] = {}

    def row(case: GoldenCase, key: str, split: str) -> dict[str, Any]:
        return rows.setdefault(
            (case.id, key), {"case_id": case.id, "claim": key, "split": split, "runs": len(runs), "stale": 0, "tp": 0, "fp": 0}
        )

    for run in runs:
        for s in run:
            sc = s.scores[layer]
            for g in s.case.claims:
                if (g.deterministic if layer == "deterministic" else g.final) == "stale":
                    row(s.case, g.id, s.case.split)
            for item in sc.stale_tp_items:
                r = row(s.case, _claim_key(item), s.case.split)
                r["stale"] += 1
                r["tp"] += 1
            for item in sc.stale_fp_items:
                r = row(s.case, _claim_key(item), s.case.split)
                r["stale"] += 1
                r["fp"] += 1
    return sorted(rows.values(), key=lambda r: (r["case_id"], r["claim"]))


def _claim_key(item: StaleItem) -> str:
    if item.gold_claim_id is not None:
        return item.gold_claim_id
    start, end = item.predicted_anchor  # type: ignore[misc]
    return f"extra:{item.claim_type}@{start}-{end}"


def scores_json(runs: Sequence[Sequence[ScoredCase]]) -> dict[str, Any]:
    """The machine-readable scores: per run and pooled, per split, with every fp / fn item."""
    flat = [s for run in runs for s in run]
    out: dict[str, Any] = {}
    for layer in LAYERS:
        pooled = {"all": _score_json(total(flat, layer))}
        for split in SPLITS:
            pooled[split] = _score_json(total(flat, layer, split))
        out[layer] = {
            "per_run": [
                {"run": i, "all": _score_json(total(run, layer)), **{sp: _score_json(total(run, layer, sp)) for sp in SPLITS}}
                for i, run in enumerate(runs, start=1)
            ],
            "pooled": pooled,
            "stale_fp_items": [{"run": s.run, **asdict(item)} for s in flat for item in s.scores[layer].stale_fp_items],
            "stale_fn_items": [{"run": s.run, **asdict(item)} for s in flat for item in s.scores[layer].stale_fn_items],
            "per_claim": per_claim(runs, layer),
        }
    confirmable, why = holdout_confirmable(_holdout_per_run(runs))
    out["holdout_final_confirmable"] = {"confirmable": confirmable, "reason": why}
    return out


def _score_json(s: Score | None) -> dict[str, Any] | None:
    if s is None:
        return None
    t = s.total
    return {
        "stale_tp": t.stale_tp,
        "stale_fp": t.stale_fp,
        "stale_fn": t.stale_fn,
        "precision": s.stale_precision,
        "precision_denominator": t.stale_tp + t.stale_fp,
        "recall": s.stale_recall,
        "recall_denominator": t.stale_tp + t.stale_fn,
        "gold": t.gold,
        "matched": t.matched,
        "agree": t.agree,
        "extra": s.extra,
        "non_claim_hits": s.non_claim_hits,
    }


# ----------------------------------------------------------------- report


def summary(s: Score) -> str:
    t = s.total
    return (
        f"stale P={_pct(s.stale_precision)} ({t.stale_tp}/{t.stale_tp + t.stale_fp}) "
        f"R={_pct(s.stale_recall)} ({t.stale_tp}/{t.stale_tp + t.stale_fn}) "
        f"(tp={t.stale_tp} fp={t.stale_fp} fn={t.stale_fn})  "
        f"extraction R={_pct(s.extraction_recall)} ({t.matched}/{t.gold})  agree={t.agree}  "
        f"extra={s.extra} non_claim_hits={s.non_claim_hits}"
    )


def report(runs: Sequence[Sequence[ScoredCase]]) -> list[str]:
    """The human-readable report, one string per line."""
    lines: list[str] = []
    flat = [s for run in runs for s in run]
    splits_present = [sp for sp in SPLITS if any(s.case.split == sp for s in flat)]
    for i, run in enumerate(runs, start=1):
        lines.append(f"== run {i}/{len(runs)}")
        for s in run:
            lines.append(f"{s.case.id} [{s.case.split}]: failed_chunks={s.failed_chunks} llm_downgraded={s.llm_downgraded}")
            for layer in LAYERS:
                lines.append(f"  {layer:<13} {summary(s.scores[layer])}")
        for layer in LAYERS:
            lines.append(f"RUN {i} {layer} all: {summary(total(run, layer))}")  # type: ignore[arg-type]
            for sp in splits_present:
                sub = total(run, layer, sp)
                if sub is not None:
                    lines.append(f"RUN {i} {layer} {sp}: {summary(sub)}")
        lines.append(f"RUN {i} llm_downgraded={sum(s.llm_downgraded for s in run)}")

    lines.append(f"== pooled over {len(runs)} run(s)")
    for layer in LAYERS:
        lines.append(f"POOLED {layer} all: {summary(total(flat, layer))}")  # type: ignore[arg-type]
        for sp in splits_present:
            sub = total(flat, layer, sp)
            if sub is not None:
                lines.append(f"POOLED {layer} {sp}: {summary(sub)}")
    if "holdout" in splits_present:
        confirmable, why = holdout_confirmable(_holdout_per_run(runs))
        lines.append(f"HOLDOUT final precision: {'confirmable' if confirmable else 'NOT confirmable'} ({why})")

    lines.append("== final-layer stale false positives")
    lines.extend(_item_lines(flat, "stale_fp_items"))
    lines.append("== final-layer stale false negatives")
    lines.extend(_item_lines(flat, "stale_fn_items"))
    lines.append("== final-layer stale per claim (runs / predicted stale / tp / fp)")
    for r in per_claim(runs, "final"):
        lines.append(f"{r['case_id']} {r['claim']} [{r['split']}]: {r['runs']} / {r['stale']} / {r['tp']} / {r['fp']}")
    return lines


def _item_lines(flat: Sequence[ScoredCase], attr: str) -> list[str]:
    lines = []
    for s in flat:
        for item in getattr(s.scores["final"], attr):
            lines.append(
                f"run{s.run} {item.case_id} {item.gold_claim_id or '-'} {item.kind} source={item.source or '-'} "
                f"{item.claim_type} expected={item.expected or '-'} got={item.got or '-'} "
                f"gold_anchor={_anchor(item.gold_anchor)} pred_anchor={_anchor(item.predicted_anchor)} "
                f"pred_keys={list(item.predicted_evidence_keys)} gold_keys={list(item.gold_evidence_keys)}"
            )
    return lines or ["(none)"]


def _anchor(a: tuple[int, int] | None) -> str:
    return "-" if a is None else f"{a[0]}-{a[1]}"


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{v:.1%}"
