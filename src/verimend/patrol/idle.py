"""Wait until the LLM is idle before a ``light`` / ``heavy`` call (rev 12 §3 and advisories 8, 13).

The metrics are read through an injected ``read_metrics`` callable; this module adds no network
access, and the real endpoint, counter names and model coverage are confirmed when activation is
designed (advisory 13). Idle means: for every expected model, exactly one well-formed sample of each
of ``num_requests_running`` and ``num_requests_waiting`` (with or without the ``vllm:`` prefix),
and every one of them is 0. Anything else -- a read that raises, a missing counter, a malformed or
repeated sample, a model not visible -- is busy
(tests/test_patrol_a.py::test_idle_only_when_every_counter_of_every_model_is_zero).
:func:`wait_until_idle` polls every 60 s and is never called inside a transaction; selection
does not wait here, since :func:`verimend.selection.run.run_selection_batch` owns its own
admission (round 31 advisory 4).
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Iterable

POLL_S = 60.0
COUNTERS = ("num_requests_running", "num_requests_waiting")

# A strictly validated subset of the Prometheus text exposition format (PR #61 gate round 1, obj 1):
# the whole label list must parse, label names may not repeat, the value must be a Prometheus float
# and the optional timestamp an integer. A counter line outside this subset is busy
# (tests/test_patrol_a.py::test_idle_only_when_every_counter_of_every_model_is_zero).
_LABEL_SRC = r'[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\\n]|\\[\\"n])*"'
_LABELS_SRC = rf"(?:{_LABEL_SRC}(?:,{_LABEL_SRC})*,?)?"
_VALUE_SRC = r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?|[+-]?Inf|NaN"
_SAMPLE = re.compile(
    rf"^(?:vllm:)?(num_requests_running|num_requests_waiting)\{{({_LABELS_SRC})\}}[ \t]+({_VALUE_SRC})(?:[ \t]+-?\d+)?$"
)
_LABEL = re.compile(r'([a-zA-Z_][a-zA-Z0-9_]*)="((?:[^"\\\n]|\\[\\"n])*)"')


def is_idle(text: str, expected_models: Iterable[str]) -> bool:
    expected = set(expected_models)
    if not expected:
        return False
    seen: dict[tuple[str, str], float] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        m = _SAMPLE.match(line)
        if m is None:
            if re.match(r"^(?:vllm:)?num_requests_(running|waiting)\b", line):
                return False  # the counter is there but its sample is malformed
            continue
        pairs = _LABEL.findall(m.group(2))
        labels = dict(pairs)
        if len(labels) != len(pairs):
            return False  # a repeated label name
        model = labels.get("model_name")
        if model not in expected:
            continue
        try:
            value = float(m.group(3))
        except ValueError:
            return False
        key = (model, m.group(1))
        if key in seen or math.isnan(value):
            return False
        seen[key] = value
    return all(seen.get((model, c)) == 0 for model in expected for c in COUNTERS)


def wait_until_idle(
    read_metrics: Callable[[], str],
    expected_models: Iterable[str],
    sleep: Callable[[float], None],
    *,
    poll_s: float = POLL_S,
) -> int:
    """Return once idle; the number of waits it took. A failed read counts as busy."""
    models = tuple(expected_models)
    waits = 0
    while True:
        try:
            idle = is_idle(read_metrics(), models)
        except Exception:  # noqa: BLE001 - an unreadable /metrics is busy (rev 12 §3)
            idle = False
        if idle:
            return waits
        sleep(poll_s)
        waits += 1
