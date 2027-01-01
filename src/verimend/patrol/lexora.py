"""The patrol's Lexora adapter: :class:`verimend.patrol.check.Lexora` over httpx (patrol PR G2a;
rev 30 item 1 in T-verimend-simple-llm-patrol, endorsed by Einstein in round 54).

Nothing outside the tests constructs it; both switches stay off. The request is the one
``extractor/client.py`` sends -- ``POST <url>/v1/chat/completions`` with
``{"model": <model>, "messages": <messages>, "temperature": 0}`` -- and the answer is
``choices[0].message.content``. Every failure raises :class:`PatrolLexoraError`: a transport error,
a non-2xx status, a body that is not JSON of that shape, or a content that is not a string
(tests/test_patrol_g2a.py::test_lexora_raises_on_every_failure). :func:`verimend.patrol.check.check_section`
turns any exception from ``complete`` into an invalid check, so the section is retried later.

This module imports nothing from ``extractor``, ``mender``, ``decide`` or ``collector``
(tests/test_patrol_g2a.py::test_new_modules_import_no_old_pipeline).
"""

from __future__ import annotations

from typing import Any

import httpx


class PatrolLexoraError(RuntimeError):
    pass


class PatrolLexora:
    """``complete(model, messages) -> str``; ``timeout_s`` is the httpx timeout and nothing else."""

    def __init__(self, url: str, timeout_s: float, *, transport: httpx.BaseTransport | None = None) -> None:
        self.endpoint = url.rstrip("/") + "/v1/chat/completions"
        self._http = httpx.Client(timeout=timeout_s, transport=transport)

    def complete(self, model: str, messages: list[dict[str, str]]) -> str:
        try:
            response = self._http.post(self.endpoint, json={"model": model, "messages": messages, "temperature": 0})
        except httpx.HTTPError as exc:
            raise PatrolLexoraError(f"transport: {exc.__class__.__name__}") from exc
        if not response.is_success:
            raise PatrolLexoraError(f"http {response.status_code}")
        try:
            body: Any = response.json()
            text = body["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise PatrolLexoraError("unreadable body") from exc
        if not isinstance(text, str):
            raise PatrolLexoraError("content is not a string")
        return text

    def close(self) -> None:
        self._http.close()
