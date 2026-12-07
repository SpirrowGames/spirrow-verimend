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

A Lexora run records the model of every answer and, once every run has
finished and before anything is scored or output, checks that each tier ran
on one model throughout (``verimend.eval.lexora_config``). Until that check
passes, nothing that shows a prediction or a case reaches stdout, stderr or a
log: log records are held in memory, and the only progress line is
``run k/N done``. A failed check writes the model observation and the reasons
(to stdout, and as the whole ``--json`` document, with no ``runs`` and no
``scores``), drops the held log records and the predictions, and exits
``EXIT_LEXORA_CHECK_FAILED``
(tests/test_eval_cli_lexora_check.py::test_a_failed_check_outputs_no_prediction_anywhere).
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from verimend.eval import lexora_config
from verimend.eval import runs as runs_mod
from verimend.eval.e2e import run_e2e
from verimend.eval.golden import GOLDEN_DIR, load_cases
from verimend.extractor import session_from_settings
from verimend.reconciler import judge_from_settings
from verimend.settings import get_settings

EXIT_LEXORA_CHECK_FAILED = 3


class _Held:
    """The log records captured while the barrier is up, in the order they were logged."""

    def __init__(self) -> None:
        self.records: list[logging.LogRecord] = []

    def replay(self) -> None:
        """Dispatch each held record as it would have been dispatched: to its own logger's handlers, then up the chain."""
        for record in self.records:
            _DISPATCH(logging.getLogger(record.name), record)
        self.records.clear()


_DISPATCH = logging.Logger.callHandlers


@contextmanager
def _held_logs() -> Iterator[_Held]:
    """Hold every log record in memory before any handler sees it, until the block ends.

    ``Logger.callHandlers`` is where a record that passed its logger's level and
    filters is handed to handlers: the logger's own, then its ancestors' while
    ``propagate`` is true, then ``logging.lastResort``. Replacing it captures the
    record before all of them, so a named logger with its own handler, with or
    without ``propagate=False``, emits nothing either (pinned by
    ``tests/test_eval_cli_lexora_check.py::test_a_failed_check_reaches_no_named_handler``).
    The caller calls ``held.replay()`` once the Lexora check has passed, and
    otherwise drops the records: a log line can name a case or a claim's content.
    """
    held = _Held()

    def hold(logger: logging.Logger, record: logging.LogRecord) -> None:
        held.records.append(record)

    logging.Logger.callHandlers = hold  # type: ignore[method-assign]
    try:
        yield held
    finally:
        logging.Logger.callHandlers = _DISPATCH  # type: ignore[method-assign]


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

    observation: dict[str, Any] | None = None
    if args.rescore:
        document = runs_mod.read_document(args.rescore)
        saved = runs_mod.from_json(document)
        if isinstance(document.get("lexora"), dict):
            observation = {k: document[k] for k in ("lexora", "lexora_check") if k in document}
    else:
        saved = []
        settings = get_settings()
        log = lexora_config.ModelLog()
        with session_from_settings(settings, strict=True) as session, judge_from_settings(settings, strict=True) as judge:
            lexora_config.wrap(session, log)
            lexora_config.wrap(judge, log)
            with _held_logs() as held:
                try:
                    for k in range(1, args.repeat + 1):
                        log.start_run()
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
                        del results
                        print(f"run {k}/{args.repeat} done", file=sys.stderr, flush=True)
                except BaseException:
                    print(
                        f"the evaluation stopped before the Lexora check; {len(held.records)} held log record(s) dropped",
                        file=sys.stderr,
                    )
                    raise
        result = lexora_config.check(log)
        observation = lexora_config.observation_json(log, result)
        if not result.ok:
            saved.clear()  # the predictions are never output, saved or scored
            for line in lexora_config.report_lines(observation):
                print(line)
            print(f"{len(held.records)} held log record(s) dropped", file=sys.stderr)
            if args.json:
                Path(args.json).write_text(json.dumps(observation, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
            return EXIT_LEXORA_CHECK_FAILED
        held.replay()
    scored = runs_mod.score_runs(saved, cases)
    for line in runs_mod.report(scored):
        print(line)
    if observation is not None:
        for line in lexora_config.report_lines(observation):
            print(line)
    if args.json:
        document = runs_mod.to_json(saved) | (observation or {}) | {"scores": runs_mod.scores_json(scored)}
        Path(args.json).write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
