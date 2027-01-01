"""Which Lexora configuration an evaluation ran on, and whether it held for the whole evaluation.

Agreed in thread T-verimend-stale-precision-to-90 (msg-522, msg-524, msg-526).
``sha_impl`` freezes the repository, not the model Lexora answers with, so
``python -m verimend.eval`` records the model of every answer and checks,
before any score or prediction is output, that the configuration held.

``RecordingClient`` wraps the ``LLMClient`` a session owns. It passes every
call through unchanged and, for each call that returns, records the tier it
sent and the ``model`` the answer named. A call that raises is not recorded
and its exception reaches the caller as it was raised
(tests/test_eval_lexora_config.py::test_recording_client_passes_exceptions_through_and_does_not_count_them).
The wrapper changes neither what is sent nor what comes back
(tests/test_eval_lexora_config.py::test_recording_client_sends_and_returns_the_same_things).

``check`` judges the evaluation as a whole: per tier, over every call of
every run, exactly one model name and no answer whose model is missing,
empty or not a string. A missing model is never evidence that the
configuration held (tests/test_eval_lexora_config.py::test_check_refuses_a_missing_or_empty_model).
A model that changes between runs fails as surely as one that changes inside
a run (tests/test_eval_lexora_config.py::test_check_refuses_a_model_change_across_runs).

``expect_tier`` (``--expect-tier``, thread msg-561) adds the tiers
themselves to the check: every call ``RecordingClient`` recorded must have been
sent with that tier, whatever model answered. One model throughout a tier
that should not have been called still fails the check
(tests/test_eval_lexora_config.py::test_check_refuses_a_sent_tier_other_than_the_expected_one).
``settings_reasons`` is the same expectation applied to the settings before
any call is made.

What a failed check means for the measurement: the CLI discards the
predictions without outputting or saving any of them, and writes only what
``observation_json`` and the reasons hold (tests/test_eval_cli_lexora_check.py).
The procedure after a failure (thread msg-524 / msg-526): read only the model
observation and the reasons, fix the Lexora configuration, and run the whole
evaluation again once; a second failure ends the evaluation as not
established.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from verimend.extractor.client import Completion, LLMClient

# What ``LexoraClient`` puts in every request body
# (tests/test_eval_lexora_config.py::test_lexora_client_sends_the_recorded_temperature).
TEMPERATURE_SENT = 0
# Not in a chat completion answer, so not observable from here.
UNKNOWN_SETTINGS = ("quantization", "server_sampling_settings", "context_length")
MISSING = None  # the key under which answers without a usable model are counted


@dataclass
class ModelLog:
    """Per run, per tier: how many answers named each model (``MISSING`` = missing / empty / not a string)."""

    runs: list[dict[str, Counter]] = field(default_factory=list)

    def start_run(self) -> None:
        self.runs.append({})

    def record(self, tier: str, model: Any) -> None:
        if not self.runs:
            self.start_run()
        name = model if isinstance(model, str) and model.strip() else MISSING
        self.runs[-1].setdefault(tier, Counter())[name] += 1

    def model_names(self) -> dict[str, list[str]]:
        """Per tier, the sorted model names that answered over every run (``MISSING`` left out)."""
        names: dict[str, set[str]] = {}
        for run in self.runs:
            for tier, counter in run.items():
                names.setdefault(tier, set()).update(n for n in counter if n is not MISSING)
        return {tier: sorted(names[tier]) for tier in sorted(names)}


class RecordingClient:
    """An ``LLMClient`` that records the model of every answer of ``inner`` into ``log``."""

    def __init__(self, inner: LLMClient, log: ModelLog) -> None:
        self.inner = inner
        self.log = log

    def complete(self, messages: list[dict[str, str]], tier: str) -> Completion:
        completion = self.inner.complete(messages, tier)  # an exception propagates unrecorded
        self.log.record(tier, completion.model)
        return completion

    def close(self) -> None:
        close = getattr(self.inner, "close", None)
        if callable(close):
            close()


def wrap(session: Any, log: ModelLog) -> None:
    """Make ``session`` (an ``ExtractionSession`` / ``JudgeSession``) talk through a ``RecordingClient``."""
    session.client = RecordingClient(session.client, log)


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reasons: tuple[str, ...]


def settings_reasons(settings: Any, expect_tier: str) -> tuple[str, ...]:
    """Why ``settings`` would not send every call with ``expect_tier``; empty when it would."""
    return tuple(
        f"tier_mismatch: settings {name}={getattr(settings, name)!r}, expected {expect_tier!r}"
        for name in ("extractor_tier", "reconciler_tier")
        if getattr(settings, name) != expect_tier
    )


def check(log: ModelLog, expect_tier: str | None = None) -> CheckResult:
    """Whether the evaluation ran on one model per tier, every answer naming it, and (given ``expect_tier``) on that tier only.

    See the module docstring.
    """
    reasons: list[str] = []
    tiers = sorted({tier for run in log.runs for tier in run})
    if not tiers:
        reasons.append("no Lexora answer was observed")
    if expect_tier is not None:
        for tier in tiers:
            if tier != expect_tier:
                calls = sum(sum(run.get(tier, Counter()).values()) for run in log.runs)
                reasons.append(f"tier_mismatch: {calls} call(s) sent with tier {tier}, expected {expect_tier}")
    for tier in tiers:
        runs_of: dict[str | None, list[int]] = {}
        missing = 0
        for i, run in enumerate(log.runs, start=1):
            for name, n in run.get(tier, Counter()).items():
                runs_of.setdefault(name, []).append(i)
                if name is MISSING:
                    missing += n
        names = sorted(n for n in runs_of if n is not MISSING)
        if missing:
            reasons.append(f"tier {tier}: {missing} answer(s) without a model name (missing, empty or not a string)")
        if len(names) > 1:
            where = ", ".join(f"{n} (runs {_runs(runs_of[n])})" for n in names)
            reasons.append(f"tier {tier}: {len(names)} model names over the evaluation: {where}")
        if not names:
            reasons.append(f"tier {tier}: no answer named a model")
    return CheckResult(ok=not reasons, reasons=tuple(reasons))


def observation_json(log: ModelLog, result: CheckResult, expect_tier: str | None = None) -> dict[str, Any]:
    """The model observation and the check: what may be output whatever the check says.

    Per tier, only model names with their answer counts over the whole
    evaluation and the runs each appeared in; nothing per case or per claim.
    ``lexora_check`` names ``expect_tier`` only when one was given.
    """
    tiers: dict[str, Any] = {}
    for tier in sorted({tier for run in log.runs for tier in run}):
        total: Counter = Counter()
        runs_of: dict[str | None, list[int]] = {}
        for i, run in enumerate(log.runs, start=1):
            for name, n in run.get(tier, Counter()).items():
                total[name] += n
                runs_of.setdefault(name, []).append(i)
        tiers[tier] = {
            "models": {name: {"answers": total[name], "runs": runs_of[name]} for name in sorted(n for n in total if n is not MISSING)},
            "answers_without_model": total[MISSING],
        }
    return {
        "lexora": {
            "temperature_sent": TEMPERATURE_SENT,
            "unknown": {name: "unknown" for name in UNKNOWN_SETTINGS},
            "runs": len(log.runs),
            "tiers": tiers,
            "lexora_models": log.model_names(),
        },
        "lexora_check": {"ok": result.ok, "reasons": list(result.reasons)}
        | ({"expect_tier": expect_tier} if expect_tier is not None else {}),
    }


def report_lines(observation: Mapping[str, Any]) -> list[str]:
    lex = observation["lexora"]
    lines = [f"== Lexora configuration (temperature sent: {lex['temperature_sent']}; not observable: {', '.join(lex['unknown'])})"]
    for tier, t in lex["tiers"].items():
        models = ", ".join(f"{n} x{m['answers']} (runs {_runs(m['runs'])})" for n, m in t["models"].items()) or "-"
        lines.append(f"LEXORA tier={tier}: {models}; answers without a model: {t['answers_without_model']}")
    check_ = observation["lexora_check"]
    lines.append("LEXORA check: " + ("passed" if check_["ok"] else "FAILED: " + "; ".join(check_["reasons"])))
    return lines


def _runs(runs: list[int]) -> str:
    return ", ".join(str(r) for r in runs)
