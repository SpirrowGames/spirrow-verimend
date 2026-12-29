"""One strict JSON decoder for everything the selection step reads from Lexora.

:func:`loads` differs from :func:`json.loads` in two ways, and both make an answer
unreadable instead of quietly readable (PR #59 round 1, Obj-1-2 / Obj-1-3):

- a key repeated in any object, at any depth, is refused: Python's decoder would keep
  the last one, so ``{"verdict": "非採用", "verdict": "正"}`` would read as ``正``
  (tests/test_naysayer_verdicts.py::test_invalid_answers, ``dup_*`` rows);
- nesting too deep for Python's recursion limit raises :class:`ValueError`, not
  :class:`RecursionError` (tests/test_naysayer_verdicts.py::test_invalid_answers, deep-nesting rows,
  tests/test_naysayer_caller.py::test_answer_content_never_raises_on_deep_nesting,
  tests/test_naysayer_guard.py::test_lexora_reason_never_raises_on_deep_nesting).

So a caller that catches ``ValueError`` / ``TypeError`` catches every way the text can be bad.
"""

from __future__ import annotations

import json
from typing import Any


class DuplicateKeyError(ValueError):
    """A key appears twice in one JSON object."""


def _no_repeats(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise DuplicateKeyError(f"repeated key {key!r}")
        out[key] = value
    return out


def loads(text: str) -> Any:
    try:
        return json.loads(text, object_pairs_hook=_no_repeats)
    except RecursionError as exc:
        raise ValueError("JSON nested too deeply") from exc
