"""The real ``read_metrics`` for :func:`verimend.patrol.idle.wait_until_idle` (patrol PR G2a; rev 30
item 2, Einstein round 54 advisory 4).

Nothing outside the tests calls it; both switches stay off. The reader GETs the full URL in the
``patrol_metrics_url`` setting and returns the body text. A non-2xx status or a transport failure
raises before any body is returned, so an error page that happens to look idle never reaches
:func:`~verimend.patrol.idle.is_idle`; ``wait_until_idle`` counts the raise as busy
(tests/test_patrol_g2a.py::test_a_503_with_an_idle_looking_body_is_busy). Which endpoint, counters
and models are real is still an activation question (``idle.py``).

The reader owns its ``httpx.Client`` and, like :class:`verimend.patrol.lexora.PatrolLexora`, exposes
``close()`` to release it (tests/test_patrol_g2a.py::test_the_metrics_reader_closes_its_client).
"""

from __future__ import annotations

import httpx


class MetricsReadError(RuntimeError):
    pass


class HttpMetricsReader:
    """A ``read_metrics`` callable for ``wait_until_idle`` that owns its HTTP client."""

    def __init__(self, url: str, timeout_s: float, *, transport: httpx.BaseTransport | None = None) -> None:
        self._url = url
        self._http = httpx.Client(timeout=timeout_s, transport=transport)

    def __call__(self) -> str:
        response = self._http.get(self._url)
        if not response.is_success:
            raise MetricsReadError(f"http {response.status_code}")
        return response.text

    def close(self) -> None:
        self._http.close()


def http_metrics_reader(url: str, timeout_s: float, *, transport: httpx.BaseTransport | None = None
                        ) -> HttpMetricsReader:
    return HttpMetricsReader(url, timeout_s, transport=transport)
