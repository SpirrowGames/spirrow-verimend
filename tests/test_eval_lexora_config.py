"""verimend/eval/lexora_config.py: the recording wrapper and the whole-evaluation model check (thread msg-524)."""

from __future__ import annotations

import json

import httpx
import pytest
from extractor_fakes import http, transport

from verimend.eval import lexora_config as lc
from verimend.extractor import Completion, LexoraClient, LLMHTTPError, LLMTransportError

MESSAGES = [{"role": "system", "content": "p"}, {"role": "user", "content": "lines 1-2:\nx"}]


class Scripted:
    """Records what it was sent; answers from ``script`` (a reply object or an exception)."""

    def __init__(self, *script) -> None:
        self.script = list(script)
        self.sent: list[tuple[list[dict[str, str]], str]] = []
        self.closed = False

    def complete(self, messages, tier):
        self.sent.append((messages, tier))
        reply = self.script.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def close(self) -> None:
        self.closed = True


# ------------------------------------------------------------------ wrapper


def test_recording_client_sends_and_returns_the_same_things() -> None:
    a, b = Completion(text="[]", model="m1"), Completion(text="[]", model="m1")
    bare, inner = Scripted(a), Scripted(b)
    log = lc.ModelLog()
    wrapped = lc.RecordingClient(inner, log)

    assert bare.complete(MESSAGES, "light") is a
    got = wrapped.complete(MESSAGES, "light")
    assert got is b  # the very object the client returned
    assert inner.sent == bare.sent
    assert inner.sent[0][0] is MESSAGES  # not copied, not rebuilt
    assert log.runs == [{"light": {"m1": 1}}]


@pytest.mark.parametrize("error", [http(429, "3"), http(401), transport()])
def test_recording_client_passes_exceptions_through_and_does_not_count_them(error) -> None:
    log = lc.ModelLog()
    log.start_run()
    wrapped = lc.RecordingClient(Scripted(error), log)
    with pytest.raises(type(error)) as info:
        wrapped.complete(MESSAGES, "light")
    assert info.value is error
    if isinstance(error, LLMHTTPError):
        assert (info.value.status, info.value.retry_after) == (error.status, error.retry_after)
    else:
        assert isinstance(info.value, LLMTransportError)
    assert log.runs == [{}]


def test_recording_client_closes_the_inner_client() -> None:
    inner = Scripted()
    lc.RecordingClient(inner, lc.ModelLog()).close()
    assert inner.closed


def test_lexora_client_sends_the_recorded_temperature() -> None:
    bodies = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"model": "Qwen-x", "choices": [{"message": {"content": "[]"}}]})

    client = LexoraClient("http://lexora", 5, transport=httpx.MockTransport(handler))
    log = lc.ModelLog()
    assert lc.RecordingClient(client, log).complete(MESSAGES, "light").model == "Qwen-x"
    assert bodies[0]["temperature"] == lc.TEMPERATURE_SENT
    assert bodies[0]["model"] == "light"
    assert log.runs == [{"light": {"Qwen-x": 1}}]


# -------------------------------------------------------------------- check


def _log(*runs: list[tuple[str, object]]) -> lc.ModelLog:
    log = lc.ModelLog()
    for run in runs:
        log.start_run()
        for tier, model in run:
            log.record(tier, model)
    return log


def test_check_passes_on_one_model_per_tier_over_every_run() -> None:
    run = [("light", "A"), ("light", "A"), ("heavy", "H")]
    result = lc.check(_log(run, run, run))
    assert result.ok and result.reasons == ()


def test_check_refuses_a_model_change_inside_a_run() -> None:
    result = lc.check(_log([("light", "A"), ("light", "B")], [("light", "A")], [("light", "A")]))
    assert not result.ok
    assert result.reasons == ("tier light: 2 model names over the evaluation: A (runs 1, 2, 3), B (runs 1)",)


def test_check_refuses_a_model_change_across_runs() -> None:
    # Every run on its own names a single model; the evaluation as a whole does not.
    result = lc.check(_log([("light", "A")], [("light", "B")], [("light", "B")]))
    assert not result.ok
    assert result.reasons == ("tier light: 2 model names over the evaluation: A (runs 1), B (runs 2, 3)",)


@pytest.mark.parametrize("model", [None, "", "  ", 7])
def test_check_refuses_a_missing_or_empty_model(model) -> None:
    result = lc.check(_log([("light", "A"), ("light", model)], [("light", "A")]))
    assert not result.ok
    assert result.reasons == ("tier light: 1 answer(s) without a model name (missing, empty or not a string)",)


def test_check_refuses_a_tier_where_no_answer_named_a_model() -> None:
    result = lc.check(_log([("light", None)]))
    assert not result.ok
    assert "tier light: no answer named a model" in result.reasons


def test_check_refuses_an_evaluation_without_any_answer() -> None:
    assert lc.check(_log([], [])).reasons == ("no Lexora answer was observed",)


def test_check_refuses_a_sent_tier_other_than_the_expected_one() -> None:
    # One model per tier throughout: the model check alone passes; the tier does not.
    run = [("light", "A"), ("heavy", "H"), ("heavy", "H")]
    log = _log(run, run)
    assert lc.check(log).ok
    result = lc.check(log, "light")
    assert not result.ok
    assert result.reasons == ("tier_mismatch: 4 call(s) sent with tier heavy, expected light",)


def test_check_passes_when_every_call_was_sent_with_the_expected_tier() -> None:
    run = [("light", "A"), ("light", "A")]
    assert lc.check(_log(run, run), "light") == lc.CheckResult(ok=True, reasons=())


def test_settings_reasons_name_each_tier_setting_off_the_expected_tier() -> None:
    from types import SimpleNamespace

    assert lc.settings_reasons(SimpleNamespace(extractor_tier="light", reconciler_tier="light"), "light") == ()
    assert lc.settings_reasons(SimpleNamespace(extractor_tier="light", reconciler_tier="heavy"), "light") == (
        "tier_mismatch: settings reconciler_tier='heavy', expected 'light'",
    )
    assert len(lc.settings_reasons(SimpleNamespace(extractor_tier="heavy", reconciler_tier="heavy"), "light")) == 2


def test_observation_json_names_the_expected_tier_only_when_given() -> None:
    log = _log([("light", "A")])
    assert "expect_tier" not in lc.observation_json(log, lc.check(log))["lexora_check"]
    assert lc.observation_json(log, lc.check(log, "light"), "light")["lexora_check"] == {
        "ok": True, "reasons": [], "expect_tier": "light"}


def test_observation_json_holds_models_counts_and_unknowns_only() -> None:
    log = _log([("light", "A"), ("light", None)], [("light", "B")])
    out = lc.observation_json(log, lc.check(log))
    assert out["lexora"]["temperature_sent"] == 0
    assert set(out["lexora"]["unknown"].values()) == {"unknown"}
    assert out["lexora"]["tiers"] == {
        "light": {"models": {"A": {"answers": 1, "runs": [1]}, "B": {"answers": 1, "runs": [2]}}, "answers_without_model": 1}
    }
    assert out["lexora"]["lexora_models"] == {"light": ["A", "B"]}
    assert out["lexora_check"]["ok"] is False
    json.dumps(out)
