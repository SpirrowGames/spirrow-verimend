"""Mechanical check of the naysayer's selection answer (T-verimend-simple-llm-patrol msg-1134 step 4).

The only accepted answer is ``{"batch_id": "...", "verdicts": [{"id": "...", "verdict": "正"|"非採用"}]}``.
Anything else makes the round ``invalid_verdict`` and no PR is made (Takahito's condition 3,
msg-1133): unreadable JSON or a different shape, another ``batch_id``, an id missing,
repeated or unknown, a value other than ``正`` / ``非採用``, or an answer whose reported
backend is not codex (msg-1134 step 4 last bullet, checked on ``lexora.backend_type`` per
msg-1139), and a key repeated in any object -- which Python's decoder would quietly
resolve to the last one -- or nesting too deep to decode (both read as ``not_json``,
via :mod:`verimend.selection.jsonread`). Each case is pinned by tests/test_naysayer_verdicts.py::test_invalid_answers.

Lexora reports ``lexora.backend_type`` only from its PR #149 on; the production commit read
in msg-1148 (``57727e2``) predates it. When the answer carries no backend (``None``), msg-1139
says to rely on the pre-send status check alone and record that: the answer is judged on
its content and ``backend_checked`` is False
(tests/test_naysayer_verdicts.py::test_an_answer_without_a_backend_is_judged_but_marked_unchecked).

Only the ids' verdicts are taken from the answer; its text is never copied anywhere
(msg-1134 step 6).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field

from verimend.selection import jsonread

ACCEPT = "正"
REJECT = "非採用"
INVALID_VERDICT = "invalid_verdict"
EXPECTED_BACKEND = "codex"


@dataclass(frozen=True)
class VerdictCheck:
    """``ok`` with one verdict per sent id, or not ``ok`` with the first reason found."""

    ok: bool
    verdicts: dict[str, str] = field(default_factory=dict)
    reason: str | None = None  # why the round is invalid_verdict
    backend_checked: bool = False  # True only when the answer reported backend_type == codex

    @property
    def accepted(self) -> list[str]:
        return [cid for cid, v in self.verdicts.items() if v == ACCEPT]


def _bad(reason: str) -> VerdictCheck:
    return VerdictCheck(False, reason=reason)


def check_verdicts(
    content: str, *, batch_id: str, candidate_ids: Sequence[str], backend_type: object
) -> VerdictCheck:
    """Check the answer text against the batch that was sent; never raises on the answer.

    ``backend_type`` is the answer's ``lexora.backend_type``, or ``None`` when it reported none.
    """
    if backend_type is not None and backend_type != EXPECTED_BACKEND:
        return _bad("backend_not_codex")
    try:
        body = jsonread.loads(content)  # repeated keys and deep nesting are ValueError
    except (TypeError, ValueError):
        return _bad("not_json")
    if not isinstance(body, dict) or set(body) != {"batch_id", "verdicts"}:
        return _bad("shape")
    if not isinstance(body["batch_id"], str) or body["batch_id"] != batch_id:
        return _bad("batch_id")
    items = body["verdicts"]
    if not isinstance(items, list):
        return _bad("shape")
    sent = list(candidate_ids)
    out: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"id", "verdict"} or not isinstance(item["id"], str):
            return _bad("shape")
        cid, verdict = item["id"], item["verdict"]
        if cid not in sent:
            return _bad("unknown_id")
        if cid in out:
            return _bad("duplicate_id")
        if verdict not in (ACCEPT, REJECT):
            return _bad("verdict_value")
        out[cid] = verdict
    if len(out) != len(sent):
        return _bad("missing_id")
    return VerdictCheck(True, {cid: out[cid] for cid in sent}, backend_checked=backend_type is not None)
