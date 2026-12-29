"""The one HTTP call to Lexora's naysayer tier, and the status read before it (rev 9, msg-1151).

Nothing here decides: :func:`verimend.selection.guard.classify` turns the
:class:`~verimend.selection.guard.CallOutcome` this returns into an end state. Nothing here
retries either (Takahito msg-1138 condition 3): :meth:`NaysayerCaller.call` posts once and
reports what happened, and does not go through ``llm_policy.py``
(tests/test_naysayer_caller.py::test_call_posts_once_even_when_it_fails).

Deadline (rev 9 Adv-1): every httpx phase timeout is :data:`~verimend.selection.guard.CLIENT_DEADLINE_S`
(900 s), so httpx never drops the connection before the whole-request deadline
(tests/test_naysayer_caller.py::test_every_httpx_phase_timeout_is_at_least_the_deadline). The body is
read in chunks and the call stops at the first chunk that arrives at or after 900 s; a read that
stalls is cut by httpx's own read timeout, which is 900 s after the last byte. So the client never
cuts before 900 s, and may hold on up to one read timeout longer
(tests/test_naysayer_caller.py::test_the_client_does_not_cut_before_the_deadline,
::test_a_body_still_arriving_at_the_deadline_is_cut_as_incomplete).
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable
from typing import Any

import httpx

from verimend.selection.guard import CLIENT_DEADLINE_S, CallOutcome

NAYSAYER_TIER = "naysayer"
#: The status read is a small GET; it is not the selection call and has its own short timeout.
STATUS_TIMEOUT_S = 10.0


class NaysayerCaller:
    """``POST /v1/chat/completions`` with ``model="naysayer"`` once; ``GET /v1/naysayer/status``."""

    def __init__(
        self,
        url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        base = url.rstrip("/")
        self.endpoint = base + "/v1/chat/completions"
        self.status_endpoint = base + "/v1/naysayer/status"
        self._clock = clock
        self._http = httpx.Client(timeout=httpx.Timeout(CLIENT_DEADLINE_S), transport=transport)
        self._status_http = httpx.Client(timeout=httpx.Timeout(STATUS_TIMEOUT_S), transport=transport)

    def read_status(self) -> Any:
        """The parsed status body. Raises on any failure to read it (the caller decides what that means)."""
        response = self._status_http.get(self.status_endpoint)
        response.raise_for_status()
        return response.json()

    def call(self, messages: list[dict[str, str]]) -> CallOutcome:
        body = {"model": NAYSAYER_TIER, "messages": messages, "temperature": 0}
        start = self._clock()
        chunks: list[bytes] = []
        try:
            with self._http.stream("POST", self.endpoint, json=body) as response:
                for chunk in response.iter_bytes():
                    chunks.append(chunk)
                    if self._clock() - start >= CLIENT_DEADLINE_S:
                        return CallOutcome(self._clock() - start, False, response.status_code)
                status = response.status_code
        except httpx.HTTPError:  # timeouts, refused / reset connections, a body cut short
            return CallOutcome(self._clock() - start, False)
        return CallOutcome(self._clock() - start, True, status, b"".join(chunks).decode("utf-8", "replace"))

    def close(self) -> None:
        self._http.close()
        self._status_http.close()


def answer_content(body: str) -> tuple[str | None, str | None]:
    """``(content, backend_type)`` of a chat-completion body; ``None`` for what is not there.

    ``backend_type`` is ``lexora.backend_type`` (msg-1139); Lexora reports it only from PR #149 on.
    """
    try:
        parsed = json.loads(body)
        content = parsed["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None, None
    lexora = parsed.get("lexora") if isinstance(parsed, dict) else None
    backend = lexora.get("backend_type") if isinstance(lexora, dict) else None
    return (content if isinstance(content, str) else None), (backend if isinstance(backend, str) else None)
