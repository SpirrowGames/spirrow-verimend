"""``python -m verimend.eval``: score the pipeline end to end on the golden set, through Lexora.

Scores the ``deterministic`` layer (extractor + checkers) and the ``final``
layer (+ the LLM judge). Needs ``VERIMEND_LEXORA_URL``. A configuration error
or any transient failure raises (no score is printed): see
``verimend.eval.e2e``. An empty golden set is an error, not an empty score.

``--repeat N`` makes N runs and reports each and their pool. ``--split`` picks
the dev or the holdout cases (``gold.json`` ``split``). ``--json PATH`` writes
the predictions and every stale fp / fn item. ``--rescore PATH`` scores the
predictions saved by ``--json`` against the current labels, without Lexora;
a PATH ending in ``.gz`` is read as gzip.
See ``verimend.eval.runs``.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from verimend.eval import runs as runs_mod
from verimend.eval.e2e import run_e2e
from verimend.eval.golden import GOLDEN_DIR, load_cases
from verimend.extractor import session_from_settings
from verimend.reconciler import judge_from_settings
from verimend.settings import get_settings


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m verimend.eval", description=__doc__.splitlines()[0])
    parser.add_argument("--case", action="append", metavar="ID", help="only this case (repeatable)")
    parser.add_argument("--root", default=str(GOLDEN_DIR), help="golden set directory")
    parser.add_argument("--split", choices=("dev", "holdout", "all"), default="all", help="which cases (default: all)")
    parser.add_argument("--repeat", type=int, default=1, metavar="N", help="run the selected cases N times (default 1)")
    parser.add_argument("--json", metavar="PATH", help="write predictions and scores as JSON")
    parser.add_argument(
        "--rescore", metavar="PATH", help="score the predictions saved in PATH (by --json; .gz is read as gzip) with the current labels; no Lexora"
    )
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.rescore and args.repeat != 1:
        parser.error("--rescore scores the saved runs; it takes no --repeat")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    cases = load_cases(args.root)
    if not cases:
        print(f"no golden cases under {args.root}", file=sys.stderr)
        return 1
    if args.case:
        unknown = set(args.case) - {c.id for c in cases}
        if unknown:
            parser.error(f"unknown case(s): {', '.join(sorted(unknown))}")
        cases = [c for c in cases if c.id in args.case]
    if args.split != "all":
        cases = [c for c in cases if c.split == args.split]
        if not cases:
            print(f"no {args.split} cases selected under {args.root}", file=sys.stderr)
            return 1

    if args.rescore:
        saved = runs_mod.read_file(args.rescore)
    else:
        saved = []
        settings = get_settings()
        with session_from_settings(settings, strict=True) as session, judge_from_settings(settings, strict=True) as judge:
            for _ in range(args.repeat):
                results = [run_e2e(case, session, judge) for case in cases]
                saved.append(
                    [
                        runs_mod.CaseRun(
                            case_id=case.id,
                            split=case.split,
                            predictions={"deterministic": r.predictions, "final": r.final_predictions},
                            failed_chunks=len(r.extract["failed_chunks"]),
                            llm_downgraded=(r.reconcile or {}).get("llm_downgraded", 0),
                        )
                        for case, r in zip(cases, results)
                    ]
                )
    scored = runs_mod.score_runs(saved, cases)
    for line in runs_mod.report(scored):
        print(line)
    if args.json:
        document = runs_mod.to_json(saved) | {"scores": runs_mod.scores_json(scored)}
        Path(args.json).write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
