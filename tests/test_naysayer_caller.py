"""The naysayer HTTP caller (T-verimend-simple-llm-patrol rev 9, msg-1151 / msg-1152 Adv-1)."""

from __future__ import annotations

import json

import httpx
import pytest

from verimend.selection.caller import NaysayerCaller, answer_content
from verimend.selection.guard import CLIENT_DEADLINE_S, HALT_CLIENT_TIMEOUT, classify


class Clock:
    """A clock that moves only when told to (each chunk the server yields advances it)."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _caller(handler, clock=None) -> NaysayerCaller:
    return NaysayerCaller("http://lexora.test", transport=httpx.MockTransport(handler), clock=clock or Clock())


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
    ],
)
def test_answer_content(body, expected) -> None:
    assert answer_content(body) == expected
