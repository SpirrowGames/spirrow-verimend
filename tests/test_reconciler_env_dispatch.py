"""How an env claim's subject decides its route: a characterization of an unfixed limit.

Known limit (design.md §8 限界 4), not a desired outcome: Path B must be flipped
deliberately when `T-verimend-env-checker-value-blind` lands.

``_check_env`` checks only that the named variable is read, never the documented
value. Two inputs reach the reconciler today, and the same stale claim ends
differently on each:

- Path A, a mis-shortened name (``export_dir`` for ``PINE_EXPORT_DIR``): the subject
  matches no fact, stays ``deferred``, goes to the judge, and F1 downgrades a stale
  citing another env to ``unverifiable``.
- Path B, any exact env name, before and after this PR: the claim is settled
  deterministically as ``verified`` without the judge.

PR #47 does not add an exact-copy requirement for env names (thread
T-verimend-extractor-path-env-typing msg-796/798); exact env naming lands with the
value-aware check. PR #47 does add rules that classify a name as ``env`` (prompt naming
rules 3b and 3c: called an environment variable; called neither but written in shell
form; an unqualified all-uppercase name), which the old prompt did not state, so more
claims may reach Path B than before (PR #47 gate round 4, obj 2). The facts, the claim text and the judge's answer are the same on
both paths; only the subject differs, and both go through ``reconcile`` +
``judge_deferred``.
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


def test_path_b_the_exact_env_subject_is_verified_deterministically_without_the_judge(conn) -> None:
    (result, method, evidence), client = _route(conn, {"polarity": "current", "env": "PINE_EXPORT_DIR"})
    assert client.calls == []
    assert (result, method) == ("verified", "deterministic")
    assert evidence["reason"] == "environment variable 'PINE_EXPORT_DIR' is read"
