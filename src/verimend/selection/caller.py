"""The one HTTP call to Lexora's naysayer tier, and the status read before it (rev 9, msg-1151).

Nothing here decides: :func:`verimend.selection.guard.classify` turns the
:class:`~verimend.selection.guard.CallOutcome` this returns into an end state. Nothing here
retries either (Takahito msg-1138 condition 3): :meth:`NaysayerCaller.call` posts once and
reports what happened, and does not go through ``llm_policy.py``
(tests/test_naysayer_caller.py::test_call_posts_once_even_when_it_fails).

Deadline (rev 9 Adv-1): every httpx phase timeout is :data:`~verimend.selection.guard.CLIENT_DEADLINE_S`
(900 s), so httpx never drops the connection before the whole-request deadline
(tests/test_naysayer_caller.py::test_every_httpx_phase_timeout_is_at_least_the_deadline). On top
of those per-read timeouts there is one absolute bound (PR #59 Obj-1-4): the request runs in a
worker thread and :meth:`NaysayerCaller.call` waits for it at most 900 s of wall-clock time,
however the time is spent -- header bytes trickling in, transport bytes that decode to no body,
or a body still arriving. At that bound the call returns ``client_timeout`` and abandons the
worker (tests/test_naysayer_caller.py::test_a_call_that_never_finishes_its_headers_is_cut_at_the_bound,
::test_bytes_that_decode_to_no_body_are_cut_at_the_bound). The body loop also stops at the first
chunk that arrives at or after 900 s on the injected clock
(::test_a_body_still_arriving_at_the_deadline_is_cut_as_incomplete), and an answer that arrives
before 900 s is kept (::test_the_client_does_not_cut_before_the_deadline). An abandoned worker is a
daemon thread whose late result is discarded; it ends when its own read ends. While it lingers,
the ``client_timeout`` end state is a stored halt, and a halt blocks the next batch
(tests/test_naysayer_guard.py::test_a_halt_is_stored_with_the_outcome_and_blocks_the_next_batch).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

import httpx

from verimend.selection import jsonread
from verimend.selection.guard import CLIENT_DEADLINE_S, CallOutcome

NAYSAYER_TIER = "naysayer"
#: The status read is a small GET; it is not the selection call and has its own short timeout.
STATUS_TIMEOUT_S = 10.0
#: the backend :func:`answer_content` reports when ``lexora`` is there but is not an object
MALFORMED_LEXORA = "malformed_lexora"


class NaysayerCaller:
    """``POST /v1/chat/completions`` with ``model="naysayer"`` once; ``GET /v1/naysayer/status``."""

    def __init__(
        self,
        url: str,
        *,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.monotonic,
        bound_s: float = CLIENT_DEADLINE_S,
    ) -> None:
        base = url.rstrip("/")
        self.endpoint = base + "/v1/chat/completions"
        self.status_endpoint = base + "/v1/naysayer/status"
        self._clock = clock
        #: wall-clock bound on one call; only tests shrink it
        self._bound_s = bound_s
        # one client, one connection pool; the status read narrows its own timeout per request
        self._http = httpx.Client(timeout=httpx.Timeout(CLIENT_DEADLINE_S), transport=transport)

    def read_status(self) -> Any:
        """The parsed status body. Raises on any failure to read it (the caller decides what that means).

        Decoded with :func:`verimend.selection.jsonread.loads`, so a repeated key or too-deep
        nesting raises ``ValueError`` (PR #59 round 2 Obj-2-2,
        tests/test_naysayer_caller.py::test_read_status_refuses_an_ambiguous_body).
        """
        response = self._http.get(self.status_endpoint, timeout=STATUS_TIMEOUT_S)
        response.raise_for_status()
        return jsonread.loads(response.content)

    def call(self, messages: list[dict[str, str]]) -> CallOutcome:
        """Post once and wait at most the bound.

        Failures split two ways (PR #59 round 2 Obj-2-1, round 3 Obj-3-1):

        - returned as an outcome: an :class:`httpx.HTTPError` (timeouts, refused or reset
          connections, a body cut short) is caught in the worker and comes back as an incomplete
          :class:`CallOutcome` with no HTTP status
          (tests/test_naysayer_caller.py::test_a_transport_failure_is_an_incomplete_outcome);
          a worker still running at the bound, or a body chunk arriving at or after 900 s,
          comes back as an incomplete outcome at 900 s or later, which the guard classifies
          ``client_timeout`` (::test_a_call_that_never_finishes_its_headers_is_cut_at_the_bound,
          ::test_a_body_still_arriving_at_the_deadline_is_cut_as_incomplete);
        - raised: the request body is encoded here, before the worker starts, so a message that
          cannot be encoded raises from this call and nothing is sent
          (::test_an_unencodable_message_raises_and_sends_nothing); any exception that is not an
          :class:`httpx.HTTPError` and escapes the worker is re-raised here
          (::test_a_worker_exception_is_raised_not_turned_into_a_timeout).
        """
        content = json.dumps(
            {"model": NAYSAYER_TIER, "messages": messages, "temperature": 0}, ensure_ascii=False
        ).encode("utf-8")
        start = self._clock()
        abandoned = threading.Event()
        result: list[CallOutcome] = []
        errors: list[BaseException] = []

        def run() -> None:
            try:
                outcome = self._post(content, start, abandoned)
            except BaseException as exc:  # handed to the calling thread below
                errors.append(exc)
                return
            if not abandoned.is_set():
                result.append(outcome)

        worker = threading.Thread(target=run, name="naysayer-call", daemon=True)
        wall_start = time.monotonic()
        worker.start()
        # join() may not wake early, but loop on the remaining time so the bound is never short
        while worker.is_alive():
            remaining = self._bound_s - (time.monotonic() - wall_start)
            if remaining <= 0:
                break
            worker.join(remaining)
        if worker.is_alive():
            abandoned.set()
            return CallOutcome(max(self._clock() - start, CLIENT_DEADLINE_S), False)
        if errors:
            raise errors[0]
        return result[0]

    def _post(self, content: bytes, start: float, abandoned: threading.Event) -> CallOutcome:
        chunks: list[bytes] = []
        try:
            with self._http.stream(
                "POST", self.endpoint, content=content, headers={"Content-Type": "application/json"}
            ) as response:
                for chunk in response.iter_bytes():
                    if abandoned.is_set():
                        return CallOutcome(self._clock() - start, False)
                    chunks.append(chunk)
                    if self._clock() - start >= CLIENT_DEADLINE_S:
                        return CallOutcome(self._clock() - start, False, response.status_code)
                status = response.status_code
        except httpx.HTTPError:  # timeouts, refused / reset connections, a body cut short
            return CallOutcome(self._clock() - start, False)
        return CallOutcome(self._clock() - start, True, status, b"".join(chunks).decode("utf-8", "replace"))

    def close(self) -> None:
        self._http.close()


def answer_content(body: str) -> tuple[str | None, object]:
    """``(content, backend_type)`` of a chat-completion body; never raises on the body.

    ``content`` is ``None`` when the body has no string content. ``backend_type`` is
    ``lexora.backend_type`` (msg-1139; Lexora reports it only from PR #149 on) passed through
    unchanged whatever its type, so :func:`verimend.selection.verdicts.check_verdicts` rejects a
    malformed one instead of reading it as unreported (PR #59 Obj-1-1). It is ``None`` only when
    Lexora reported no backend: no ``lexora`` object, or one without ``backend_type``. A
    ``lexora`` value that is not an object is passed through as the backend, so it is rejected
    too. Pinned by tests/test_naysayer_caller.py::test_answer_content and
    ::test_a_malformed_backend_is_rejected_end_to_end.
    """
    try:
        parsed = jsonread.loads(body)  # repeated keys / deep nesting are ValueError
        content = parsed["choices"][0]["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        return None, None
    lexora = parsed.get("lexora")  # parsed is a dict: the subscripts above succeeded with a str key
    if lexora is None:
        backend: object = None
    elif isinstance(lexora, dict):
        backend = lexora.get("backend_type")
    else:
        backend = MALFORMED_LEXORA
    return (content if isinstance(content, str) else None), backend
