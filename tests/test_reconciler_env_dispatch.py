"""How an env claim's subject decides its route through ``reconcile`` + ``judge_deferred``.

The facts, the claim text and the judge's answer are the same in every case; only the
subject differs.

- Path A, a mis-shortened name (``export_dir`` for ``PINE_EXPORT_DIR``): the subject
  matches no fact, stays ``deferred``, goes to the judge, and F1 downgrades a stale
  citing another env to ``unverifiable``.
- Path B, the exact name with the documented value (thread
  T-verimend-env-checker-value-blind msg-858/860): ``_check_env`` compares the value
  with the literal default. A differing value is no longer verified deterministically
  (design.md §8 限界 4 before this change): it goes to the judge, whose stale F1 keeps
  because the env matches exactly. An equal value is verified deterministically with
  ``match="value"``.
- The existence-only subject (no value, the legacy shape or an explicit ``"none"``)
  is still verified deterministically on the read alone, and ``"other"`` goes to the
  judge.

What this test does not show: the subject here is written by hand. That the live
extractor turns ``PINE_EXPORT_DIR defaults to var/pine/old.`` into
``value_stated: "single"`` with ``value: "var/pine/old"`` is measured on the dev set,
not here; a legacy subject without a value still gets the old deterministic verdict
(the existence-only control below).
"""

from __future__ import annotations

from extractor_fakes import FakeClient
from test_reconciler_llm import _both_stages, _claim, _fact, _judge, _run, _verdict, answer, conn  # noqa: F401

TEXT = "PINE_EXPORT_DIR defaults to var/pine/old."  # the repository's default is var/pine/out: stale
FACT = {"extractor": "config_keys", "kind": "env_read", "env": "PINE_EXPORT_DIR", "default": "'var/pine/out'"}


def _route(conn, subject: dict) -> tuple[tuple[str, str, dict], FakeClient]:
    run = _run(conn)
    fact = _fact(conn, run, FACT)
    claim = _claim(conn, run, TEXT, "parameter", subject)
    conn.commit()
    client = FakeClient(answer("stale", [fact]))
    _both_stages(conn, run, _judge(client))
    return _verdict(conn, claim), client


def test_path_a_an_unmatched_env_subject_goes_to_the_judge_and_f1_downgrades_it(conn) -> None:
    (result, method, evidence), client = _route(conn, {"polarity": "current", "env": "export_dir"})
    assert len(client.calls) == 1
    assert (result, method) == ("unverifiable", "llm")
    assert evidence["downgrade_reason"] == "subject_untied"


ENV = {"polarity": "current", "env": "PINE_EXPORT_DIR"}


def test_path_b_a_differing_documented_value_goes_to_the_judge_and_f1_keeps_its_stale(conn) -> None:
    subject = {**ENV, "value_stated": "single", "value": "var/pine/old"}
    (result, method, evidence), client = _route(conn, subject)
    assert len(client.calls) == 1
    assert (result, method) == ("stale", "llm")
    assert "downgrade_reason" not in evidence


def test_path_b_the_default_value_is_verified_deterministically_without_the_judge(conn) -> None:
    subject = {**ENV, "value_stated": "single", "value": "var/pine/out"}
    (result, method, evidence), client = _route(conn, subject)
    assert client.calls == []
    assert (result, method) == ("verified", "deterministic")
    assert evidence["match"] == "value"


def test_an_existence_only_legacy_subject_is_still_verified_on_the_read(conn) -> None:
    (result, method, evidence), client = _route(conn, ENV)
    assert client.calls == []
    assert (result, method) == ("verified", "deterministic")
    assert evidence["reason"] == "environment variable 'PINE_EXPORT_DIR' is read"


def test_an_explicit_none_subject_is_still_verified_on_the_read(conn) -> None:
    (result, method, evidence), client = _route(conn, {**ENV, "value_stated": "none", "value": None})
    assert client.calls == []
    assert (result, method) == ("verified", "deterministic")
    assert evidence["reason"] == "environment variable 'PINE_EXPORT_DIR' is read"


def test_an_other_subject_goes_to_the_judge(conn) -> None:
    (result, method, _), client = _route(conn, {**ENV, "value_stated": "other", "value": None})
    assert len(client.calls) == 1
    assert (result, method) == ("stale", "llm")
