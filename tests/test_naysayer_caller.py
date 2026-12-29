"""The naysayer HTTP caller (T-verimend-simple-llm-patrol rev 9, msg-1151 / msg-1152 Adv-1)."""

from __future__ import annotations

import json
import threading
import time

import httpx
import pytest

from verimend.selection.caller import MALFORMED_LEXORA, STATUS_TIMEOUT_S, NaysayerCaller, answer_content
from verimend.selection.guard import CLIENT_DEADLINE_S, HALT_CLIENT_TIMEOUT, classify
from verimend.selection.verdicts import check_verdicts


class Clock:
    """A clock that moves only when told to (each chunk the server yields advances it)."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _caller(handler, clock=None, bound_s=CLIENT_DEADLINE_S) -> NaysayerCaller:
    return NaysayerCaller(
        "http://lexora.test", transport=httpx.MockTransport(handler), clock=clock or Clock(), bound_s=bound_s
    )


def test_every_httpx_phase_timeout_is_at_least_the_deadline() -> None:
    caller = _caller(lambda request: httpx.Response(200))
    timeout = caller._http.timeout
    for phase in (timeout.connect, timeout.read, timeout.write, timeout.pool):
        assert phase is not None and phase >= CLIENT_DEADLINE_S == 900


def test_call_posts_once_even_when_it_fails() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(502, json={"detail": "naysayer codex unavailable (reason=quota); x"})

    outcome = _caller(handler).call([{"role": "user", "content": "c"}])
    assert len(seen) == 1 and seen[0]["model"] == "naysayer" and seen[0]["temperature"] == 0
    assert (outcome.complete, outcome.http_status) == (True, 502)
    assert json.loads(outcome.body)["detail"].startswith("naysayer codex unavailable")


def test_a_transport_failure_is_an_incomplete_outcome() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("stalled", request=request)

    outcome = _caller(handler).call([])
    assert (outcome.complete, outcome.http_status) == (False, None)


@pytest.mark.parametrize("arrives_at", [300.0, 899.0])
def test_the_client_does_not_cut_before_the_deadline(arrives_at: float) -> None:
    clock = Clock()

    def body():
        clock.now = arrives_at - 1
        yield b'{"choices": [{"message": '
        clock.now = arrives_at
        yield b'{"content": "x"}}]}'

    outcome = _caller(lambda request: httpx.Response(200, content=body()), clock).call([])
    assert (outcome.complete, outcome.http_status, outcome.elapsed_s) == (True, 200, arrives_at)
    assert answer_content(outcome.body) == ("x", None)


def test_a_body_still_arriving_at_the_deadline_is_cut_as_incomplete() -> None:
    clock = Clock()

    def body():
        clock.now = 900.0
        yield b'{"choices": '
        clock.now = 950.0
        yield b"never read"

    outcome = _caller(lambda request: httpx.Response(200, content=body()), clock).call([])
    assert (outcome.complete, outcome.elapsed_s) == (False, 900.0)
    assert classify(outcome, lambda: None).halt_reason == HALT_CLIENT_TIMEOUT


def test_read_status_returns_the_body_and_raises_when_unreadable() -> None:
    caller = _caller(lambda request: httpx.Response(200, json={"mode": "codex"}))
    assert caller.read_status() == {"mode": "codex"}
    with pytest.raises(httpx.HTTPStatusError):
        _caller(lambda request: httpx.Response(503)).read_status()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (json.dumps({"choices": [{"message": {"content": "a"}}], "lexora": {"backend_type": "codex"}}), ("a", "codex")),
        (json.dumps({"choices": [{"message": {"content": "a"}}]}), ("a", None)),
        (json.dumps({"choices": []}), (None, None)),
        ("not json", (None, None)),
        # a reported backend of the wrong type is passed through, not read as unreported (Obj-1-1)
        (json.dumps({"choices": [{"message": {"content": "a"}}], "lexora": {"backend_type": 1}}), ("a", 1)),
        (json.dumps({"choices": [{"message": {"content": "a"}}], "lexora": {"backend_type": None}}), ("a", None)),
        (json.dumps({"choices": [{"message": {"content": "a"}}], "lexora": "codex"}), ("a", MALFORMED_LEXORA)),
        (json.dumps({"choices": [{"message": {"content": "a"}}], "lexora": 1}), ("a", MALFORMED_LEXORA)),
        # a repeated key or too-deep nesting is unreadable, never an exception (Obj-1-2, Obj-1-3)
        ('{"choices": [{"message": {"content": "a", "content": "b"}}]}', (None, None)),
        pytest.param("[" * 100_000 + "]" * 100_000, (None, None), id="deep_array"),
    ],
)
def test_answer_content(body, expected) -> None:
    assert answer_content(body) == expected


def _answer(batch_id: str = "b1") -> str:
    return json.dumps({"batch_id": batch_id, "verdicts": [{"id": "c1", "verdict": "正"}]}, ensure_ascii=False)


@pytest.mark.parametrize(
    ("lexora", "ok", "reason"),
    [
        ({"backend_type": 1}, False, "backend_not_codex"),
        ({"backend_type": ["codex"]}, False, "backend_not_codex"),
        ("codex", False, "backend_not_codex"),
        ({"backend_type": "codex"}, True, None),
    ],
)
def test_a_malformed_backend_is_rejected_end_to_end(lexora, ok, reason) -> None:
    # PR #59 Obj-1-1: extraction followed by validation, not the validator alone
    body = json.dumps({"choices": [{"message": {"content": _answer()}}], "lexora": lexora})
    content, backend = answer_content(body)
    got = check_verdicts(content, batch_id="b1", candidate_ids=["c1"], backend_type=backend)
    assert (got.ok, got.reason) == (ok, reason)


def test_read_status_uses_its_own_short_timeout_on_the_one_client() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions["timeout"])
        return httpx.Response(200, json={})

    caller = _caller(handler)
    caller.read_status()
    caller.call([])
    assert set(seen[0].values()) == {STATUS_TIMEOUT_S}
    assert set(seen[1].values()) == {CLIENT_DEADLINE_S}


def test_a_call_that_never_finishes_its_headers_is_cut_at_the_bound() -> None:
    # PR #59 Obj-1-4: no body chunk ever arrives, so only the absolute bound can end the call
    release = threading.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        release.wait(10)  # stands in for header bytes trickling in under the read timeout
        return httpx.Response(200, json={})

    caller = _caller(handler, bound_s=0.2)
    try:
        began = time.monotonic()
        outcome = caller.call([])
        waited = time.monotonic() - began
    finally:
        release.set()
    assert 0.2 <= waited < 5
    assert (outcome.complete, outcome.http_status, outcome.elapsed_s) == (False, None, CLIENT_DEADLINE_S)
    assert classify(outcome, lambda: None).halt_reason == HALT_CLIENT_TIMEOUT


def test_bytes_that_decode_to_no_body_are_cut_at_the_bound() -> None:
    # transport progress that yields no decoded body bytes never reaches the chunk check
    release = threading.Event()

    def body():
        while not release.is_set():
            time.sleep(0.01)
            yield b""

    caller = _caller(lambda request: httpx.Response(200, content=body()), bound_s=0.2)
    try:
        began = time.monotonic()
        outcome = caller.call([])
        waited = time.monotonic() - began
    finally:
        release.set()
    assert 0.2 <= waited < 5
    assert (outcome.complete, outcome.elapsed_s) == (False, CLIENT_DEADLINE_S)
    assert classify(outcome, lambda: None).halt_reason == HALT_CLIENT_TIMEOUT


def test_the_default_bound_is_the_deadline() -> None:
    assert NaysayerCaller("http://lexora.test")._bound_s == CLIENT_DEADLINE_S == 900


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b'{"mode":"openai","mode":"codex"}', id="dup_mode"),
        pytest.param(b"[" * 100_000 + b"]" * 100_000, id="deep"),
    ],
)
def test_read_status_refuses_an_ambiguous_body(raw) -> None:
    # PR #59 round 2 Obj-2-2: the status body is the backend evidence for legacy answers
    caller = _caller(lambda request: httpx.Response(200, content=raw))
    with pytest.raises(ValueError):
        caller.read_status()


def test_an_unencodable_message_raises_and_sends_nothing() -> None:
    # PR #59 round 2 Obj-2-1: an unpaired surrogate is not a 900 s client_timeout
    seen = []
    caller = _caller(lambda request: seen.append(request) or httpx.Response(200))
    began = time.monotonic()
    with pytest.raises(UnicodeEncodeError):
        caller.call([{"role": "user", "content": "\ud800"}])
    assert seen == [] and time.monotonic() - began < 5


def test_a_worker_exception_is_raised_not_turned_into_a_timeout() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("boom")  # not an httpx.HTTPError, so _post does not catch it

    caller = _caller(handler)
    began = time.monotonic()
    with pytest.raises(RuntimeError, match="boom"):
        caller.call([])
    assert time.monotonic() - began < 5


def test_the_request_body_is_the_json_it_was() -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.headers["content-type"], json.loads(request.content)))
        return httpx.Response(200)

    _caller(handler).call([{"role": "user", "content": "正"}])
    assert seen == [
        ("application/json", {"model": "naysayer", "messages": [{"role": "user", "content": "正"}], "temperature": 0})
    ]
