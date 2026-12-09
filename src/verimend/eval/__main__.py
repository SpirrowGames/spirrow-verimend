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

``--expect-tier NAME`` (thread msg-561) adds two checks. Before any
Lexora call, the settings' ``extractor_tier`` and ``reconciler_tier`` must both
be NAME, or the CLI exits ``EXIT_LEXORA_CHECK_FAILED`` having called nothing
(tests/test_eval_cli_lexora_check.py::test_expect_tier_refuses_settings_on_another_tier_before_any_call).
After every run, inside the same check as the models, every call must have
been sent with NAME; a call sent with another tier fails the check and takes
the same no-output path, even when each tier answered with one model
(tests/test_eval_cli_lexora_check.py::test_a_sent_tier_other_than_the_expected_one_outputs_no_prediction_anywhere).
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

    The replacement is process-wide, not per thread: while the evaluation runs,
    records logged by any other thread of the process are held too, and if the
    check fails they are dropped with the rest (accepted in thread msg-546: a
    narrower barrier could let a case line out through a thread a library starts).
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
        "--rescore",
        action="append",
        metavar="PATH",
        help=(
            "score the predictions saved in PATH (by --json; .gz is read as gzip) with the current labels; no Lexora."
            " Repeatable: the files' runs are matched by index (same run count, no shared case)"
        ),
    )
    parser.add_argument(
        "--expect-tier", metavar="NAME", help="require the settings and every call sent to Lexora to use this tier (e.g. light)"
    )
    args = parser.parse_args(argv)
    if args.rescore and args.expect_tier is not None:
        parser.error("--rescore makes no Lexora call; it takes no --expect-tier")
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
    rescored: list[dict[str, Any] | None] = []
    if args.rescore:
        saved, rescored = runs_mod.read_rescore(args.rescore)
        if len(rescored) == 1:
            observation = rescored[0]
    else:
        saved = []
        settings = get_settings()
        log = lexora_config.ModelLog()
        if args.expect_tier is not None:
            reasons = lexora_config.settings_reasons(settings, args.expect_tier)
            if reasons:  # no session is opened and no call is made
                return _check_failed(
                    lexora_config.observation_json(log, lexora_config.CheckResult(False, reasons), args.expect_tier), args.json
                )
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
        result = lexora_config.check(log, args.expect_tier)
        observation = lexora_config.observation_json(log, result, args.expect_tier)
        if not result.ok:
            saved.clear()  # the predictions are never output, saved or scored
            print(f"{len(held.records)} held log record(s) dropped", file=sys.stderr)
            return _check_failed(observation, args.json)
        held.replay()
    scored = runs_mod.score_runs(saved, cases)
    for line in runs_mod.report(scored):
        print(line)
    if observation is not None:
        for line in _observation_lines(observation):
            print(line)
    elif len(rescored) > 1:
        for path, obs in zip(args.rescore, rescored):
            print(f"== rescored file {path}")
            for line in _observation_lines(obs):
                print(line)
    if args.json:
        provenance = {"rescored_from": [{"path": str(p), **(o or {})} for p, o in zip(args.rescore, rescored)]} if len(rescored) > 1 else {}
        document = runs_mod.to_json(saved) | (observation or {}) | provenance | {"scores": runs_mod.scores_json(scored)}
        Path(args.json).write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return 0


def _observation_lines(observation: dict[str, Any] | None) -> list[str]:
    """Report lines for a saved observation: a Lexora one, or the sources of a pooled file, nested as saved."""
    if observation is None:
        return ["(no Lexora observation saved)"]
    if "lexora" in observation:
        return lexora_config.report_lines(observation)
    lines: list[str] = []
    for source in observation.get("rescored_from", []):
        lines.append(f"== rescored file {source.get('path', '?')} (source of a pooled file)")
        rest = {k: v for k, v in source.items() if k != "path"}
        lines.extend(_observation_lines(rest or None))
    return lines


def _check_failed(observation: dict[str, Any], json_path: str | None) -> int:
    """Output only the model observation and the reasons, and return ``EXIT_LEXORA_CHECK_FAILED``."""
    for line in lexora_config.report_lines(observation):
        print(line)
    if json_path:
        Path(json_path).write_text(json.dumps(observation, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return EXIT_LEXORA_CHECK_FAILED


if __name__ == "__main__":
    raise SystemExit(main())
