"""Patrol PR D: deliver checked corrections to selection (rev 17, msg-1276)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from verimend.db import connection, migrate
from verimend.patrol import check as ck
from verimend.patrol import deliver as dv
from verimend.patrol import progress as pr
from verimend.patrol import step as st
from verimend.patrol.progress import SectionKey
from verimend.selection import guard, run
from verimend.selection.batch import Candidate, Evidence
from verimend.selection.guard import CallOutcome
from verimend.selection.run import SelectionResult

T0 = datetime(2026, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def _clock() -> Callable[[], datetime]:
    ticks = iter(range(1000))
    return lambda: T0 + timedelta(seconds=next(ticks))


def _sec(doc: str, ordinal: int = 0) -> st.Section:
    return st.Section(SectionKey(doc, ordinal), f"H {doc}", f"text of {doc}")


def _fix(doc: str) -> ck.CheckResult:
    return ck.CheckResult(True, ck.CORRECTION, corrected_text=f"fixed {doc}",
                          quotes=(ck.Quote(f"src/{doc}.py", f"code {doc}"),), examined_paths=(f"src/{doc}.py",))


OTHER = {
    "same.md": ck.CheckResult(True, ck.NO_DIFFERENCE, examined_paths=("src/s.py",)),
    "list.md": ck.CheckResult(True, ck.LIST_ONLY, list_reason="unclear"),
    "bad.md": ck.CheckResult(False, invalid_reason="lookup_invalid"),
}


def _check(log: list[str] | None = None) -> Callable[[str, str], ck.CheckResult]:
    def check(doc_path: str, text: str) -> ck.CheckResult:
        if log is not None:
            log.append(doc_path)
        if doc_path == "boom.md":
            raise RuntimeError("check failed")
        return OTHER.get(doc_path) or _fix(doc_path)
    return check


class Selector:
    """A fake ``select``: answers from ``results`` in turn; ``verdict(ref)`` decides an ok round."""

    def __init__(self, results: Sequence[str | Exception] = (), verdict: Callable[[str], str | None] = lambda r: "正"):
        self.results = list(results)
        self.verdict = verdict
        self.groups: list[list[Candidate]] = []

    def __call__(self, conn, caller, repo, candidates, now) -> SelectionResult:
        assert not conn.in_transaction  # selection needs a connection with no open transaction
        self.groups.append(list(candidates))
        kind = self.results.pop(0) if self.results else guard.OK
        if isinstance(kind, Exception):
            raise kind
        if kind != guard.OK:
            return SelectionResult(kind, "b")
        verdicts = {c.ref: v for c in candidates if (v := self.verdict(c.ref)) is not None}
        return SelectionResult(guard.OK, "b", verdicts=verdicts)


def _deliver(conn, sections, select, check=None, caller=None, clock=None) -> dv.Delivery:
    return dv.deliver_sections(conn, repo="r", commit="c1", sections=sections, check=check or _check(),
                               select=select, caller=caller, now=clock or _clock())


def _flags(db: Path) -> dict[str, int]:
    with connection(db) as conn:  # a fresh connection: only committed state
        return {f"{r[0]}#{r[1]}": r[2] for r in conn.execute(
            "SELECT doc_path, ordinal, needs_recheck FROM patrol_section")}


def _gens(db: Path) -> dict[str, int]:
    with connection(db) as conn:
        return {f"{r[0]}#{r[1]}": r[2] for r in conn.execute(
            "SELECT doc_path, ordinal, generation FROM patrol_section_generation")}


def test_only_valid_corrections_are_sent_and_mapped(db: Path) -> None:
    sel = Selector()
    with connection(db) as conn:
        got = _deliver(conn, [_sec("same.md"), _sec("a.md"), _sec("list.md"), _sec("bad.md")], sel)
    assert sel.groups == [[Candidate("a.md#0", "a.md", "H a.md", "text of a.md", "fixed a.md",
                                     (Evidence("src/a.md.py", "code a.md"),))]]
    assert isinstance(sel.groups[0][0].evidence, tuple)
    assert all(type(e) is Evidence for e in sel.groups[0][0].evidence)
    assert got.accepted == tuple(sel.groups[0]) and got.stopped is None and got.groups_attempted == 1
    # list_only and no_difference are completed and not flagged; the correction is flagged
    assert _flags(db) == {"same.md#0": 0, "a.md#0": 1, "list.md#0": 0}


def test_four_corrections_go_as_three_then_one(db: Path) -> None:
    sel = Selector()
    with connection(db) as conn:
        got = _deliver(conn, [_sec(d) for d in ("d.md", "a.md", "c.md", "b.md")], sel)
    assert [[c.ref for c in g] for g in sel.groups] == [["d.md#0", "a.md#0", "c.md#0"], ["b.md#0"]]
    assert got.groups_attempted == 2 and len(got.accepted) == 4 and got.stopped is None


@pytest.mark.parametrize("docs", [["a.md", "a.md"], ["a.md", "b.md", "c.md", "a.md"]], ids=["same-group", "cross-group"])
def test_duplicate_sections_are_refused_before_any_check(db: Path, docs: list[str]) -> None:
    log: list[str] = []
    sel = Selector()
    with connection(db) as conn:
        with pytest.raises(ValueError):
            _deliver(conn, [_sec(d) for d in docs], sel, check=_check(log))
        assert not conn.in_transaction
    assert log == [] and sel.groups == [] and _flags(db) == {}


def test_ok_clears_rejected_keeps_accepted_and_missing(db: Path) -> None:
    verdict = {"a.md#0": "正", "b.md#0": "非採用", "c.md#0": None}
    sel = Selector(verdict=verdict.__getitem__)
    with connection(db) as conn:
        got = _deliver(conn, [_sec("a.md"), _sec("b.md"), _sec("c.md")], sel)
    assert [c.ref for c in got.accepted] == ["a.md#0"]
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 0, "c.md#0": 1}


def test_a_rejection_for_another_group_clears_nothing(db: Path) -> None:
    calls: list[int] = []

    def select(conn, caller, repo, candidates, now) -> SelectionResult:
        calls.append(len(candidates))
        if len(calls) == 1:  # an ok round that also names d.md, which is in the next group
            return SelectionResult(guard.OK, "b", verdicts={"a.md#0": "正", "d.md#0": "非採用"})
        return SelectionResult(guard.SKIPPED_BUSY, "b")

    with connection(db) as conn:
        got = _deliver(conn, [_sec(d) for d in ("a.md", "b.md", "c.md", "d.md")], select)
    assert calls == [3, 1] and got.stopped is not None and got.stopped.kind == guard.SKIPPED_BUSY
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 1, "c.md#0": 1, "d.md#0": 1}


def test_an_older_rejection_keeps_a_newer_deliverys_flag(db: Path) -> None:
    later = lambda: T0 + timedelta(days=1)  # noqa: E731 - delivery B checks after A committed

    def select_a(conn, caller, repo, candidates, now) -> SelectionResult:
        with connection(db) as conn_b:  # while A is selecting, B checks the same section and stops busy
            got_b = _deliver(conn_b, [_sec("a.md")], Selector([guard.SKIPPED_BUSY]), clock=later)
            assert got_b.stopped is not None and got_b.stopped.kind == guard.SKIPPED_BUSY
        return SelectionResult(guard.OK, "b", verdicts={c.ref: "非採用" for c in candidates})

    with connection(db) as conn:
        got = _deliver(conn, [_sec("a.md")], select_a)
    assert got.stopped is None and got.accepted == ()
    assert _flags(db) == {"a.md#0": 1}  # B's correction keeps its retry
    with connection(db) as conn:
        assert conn.execute("SELECT last_checked_at FROM patrol_section").fetchone()[0].startswith("2026-12-31")


def test_a_reused_clock_reading_cannot_reuse_ownership(db: Path) -> None:
    later = lambda: T0 + timedelta(days=1)  # noqa: E731

    def select_a(conn, caller, repo, candidates, now) -> SelectionResult:
        with connection(db) as conn_b:  # B: a later clock; C: A's clock again (the A/B/C sequence)
            _deliver(conn_b, [_sec("a.md")], Selector([guard.SKIPPED_BUSY]), clock=later)
            _deliver(conn_b, [_sec("a.md")], Selector([guard.SKIPPED_BUSY]))
        return SelectionResult(guard.OK, "b", verdicts={c.ref: "非採用" for c in candidates})

    with connection(db) as conn:
        _deliver(conn, [_sec("a.md")], select_a)
    assert _flags(db) == {"a.md#0": 1}  # C's correction keeps its retry
    assert _gens(db) == {"a.md#0": 3}


def test_an_invalidation_during_selection_keeps_the_flag(db: Path) -> None:
    def select_a(conn, caller, repo, candidates, now) -> SelectionResult:
        with connection(db) as conn_b:
            assert pr.invalidate_document(conn_b, "r", "a.md") == 1
            conn_b.commit()
        return SelectionResult(guard.OK, "b", verdicts={c.ref: "非採用" for c in candidates})

    with connection(db) as conn:
        _deliver(conn, [_sec("a.md")], select_a)
    assert _flags(db) == {"a.md#0": 1} and _gens(db) == {"a.md#0": 2}


def test_invalidate_advances_the_counter_on_a_flagged_row(db: Path) -> None:
    with connection(db) as conn:
        for o in (0, 1):
            pr.record_completion(conn, "r", SectionKey("m.md", o), "H", "c1", T0, [])
        assert pr.invalidate_document(conn, "r", "m.md") == 2  # no counter row yet: raised to 1
        assert pr.invalidate_document(conn, "r", "m.md") == 2  # already flagged: raised again
        conn.commit()
    assert _flags(db) == {"m.md#0": 1, "m.md#1": 1} and _gens(db) == {"m.md#0": 2, "m.md#1": 2}


def test_a_section_without_a_counter_row_reads_as_zero(db: Path) -> None:
    with connection(db) as conn:
        pr.record_completion(conn, "r", SectionKey("m.md", 0), "H", "c1", T0, [])
        assert pr.generation_of(conn, "r", SectionKey("m.md", 0)) == 0


def _fail_on(conn: sqlite3.Connection, table: str, event: str) -> None:
    conn.execute(f"CREATE TRIGGER fail_{table}_{event} BEFORE {event} ON {table} "
                 f"WHEN NEW.ordinal = 1 BEGIN SELECT RAISE(ABORT, 'write failed'); END")


def _two_sections(conn: sqlite3.Connection) -> None:
    for o in (0, 1):
        pr.record_completion(conn, "r", SectionKey("m.md", o), "H", "c1", T0, [])
    conn.commit()


def test_a_failed_counter_write_changes_nothing(db: Path) -> None:
    with connection(db) as conn:
        _two_sections(conn)
        _fail_on(conn, "patrol_section_generation", "INSERT")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="write failed"):
            pr.invalidate_document(conn, "r", "m.md")
        conn.commit()  # even a caller that commits after the failure persists nothing
    assert _flags(db) == {"m.md#0": 0, "m.md#1": 0} and _gens(db) == {}


def test_a_failed_flag_write_leaves_only_raised_counters(db: Path) -> None:
    with connection(db) as conn:
        _two_sections(conn)
        _fail_on(conn, "patrol_section", "UPDATE")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="write failed"):
            pr.invalidate_document(conn, "r", "m.md")
        conn.commit()  # the conservative partial state: counters up, no flag without its counter
    assert _flags(db) == {"m.md#0": 0, "m.md#1": 0} and _gens(db) == {"m.md#0": 1, "m.md#1": 1}


def test_partial_success_keeps_the_accepted_candidates(db: Path) -> None:
    sel = Selector([guard.OK, guard.SKIPPED_BUSY])
    with connection(db) as conn:
        got = _deliver(conn, [_sec(d) for d in ("a.md", "b.md", "c.md", "d.md")], sel)
    assert [c.ref for c in got.accepted] == ["a.md#0", "b.md#0", "c.md#0"]
    assert got.stopped is not None and got.stopped.kind == guard.SKIPPED_BUSY
    assert got.groups_attempted == 2
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 1, "c.md#0": 1, "d.md#0": 1}


def test_a_failed_first_group_sends_no_more(db: Path) -> None:
    sel = Selector([guard.SKIPPED_BUSY])
    with connection(db) as conn:
        got = _deliver(conn, [_sec(d) for d in ("a.md", "b.md", "c.md", "d.md")], sel)
    assert len(sel.groups) == 1 and got.groups_attempted == 1
    assert got.accepted == () and got.stopped is not None and got.stopped.kind == guard.SKIPPED_BUSY
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 1, "c.md#0": 1, "d.md#0": 1}


def test_a_failed_check_rolls_back_phase_1(db: Path) -> None:
    sel = Selector()
    with connection(db) as conn:
        with pytest.raises(RuntimeError, match="check failed"):
            _deliver(conn, [_sec("a.md"), _sec("boom.md"), _sec("c.md")], sel)
        assert not conn.in_transaction
    assert sel.groups == [] and _flags(db) == {}


def test_a_failed_clear_rolls_back_and_keeps_the_flags(db: Path) -> None:
    sel = Selector(verdict=lambda ref: "非採用")
    with connection(db) as conn:
        conn.execute(  # the clear of b.md fails after a.md's clear ran in the same phase
            "CREATE TRIGGER no_clear_b BEFORE UPDATE OF needs_recheck ON patrol_section "
            "WHEN NEW.needs_recheck = 0 AND NEW.doc_path = 'b.md' BEGIN SELECT RAISE(ABORT, 'clear failed'); END")
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError, match="clear failed"):
            _deliver(conn, [_sec("a.md"), _sec("b.md")], sel)
        assert not conn.in_transaction
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 1}


def test_an_exception_from_select_keeps_phase_1(db: Path) -> None:
    sel = Selector([RuntimeError("selection broke")])
    with connection(db) as conn:
        with pytest.raises(RuntimeError, match="selection broke"):
            _deliver(conn, [_sec("a.md"), _sec("same.md")], sel)
    assert _flags(db) == {"a.md#0": 1, "same.md#0": 0}


def test_an_open_transaction_on_entry_is_refused(db: Path) -> None:
    log: list[str] = []
    sel = Selector()
    with connection(db) as conn:
        conn.execute("BEGIN")
        with pytest.raises(RuntimeError):
            _deliver(conn, [_sec("a.md")], sel, check=_check(log))
        conn.rollback()
    assert log == [] and sel.groups == [] and _flags(db) == {}


@pytest.mark.parametrize("docs", [[], ["same.md", "list.md", "bad.md"]], ids=["empty", "no-correction"])
def test_nothing_to_send_calls_no_select(db: Path, docs: list[str]) -> None:
    sel = Selector()
    with connection(db) as conn:
        assert _deliver(conn, [_sec(d) for d in docs], sel) == dv.Delivery("r", "c1", (), None, 0)
    assert sel.groups == []


class FakeCaller:
    """Lexora's naysayer tier, faked: a status that passes preflight and an answer per ``verdict``."""

    STATUS = {"primary": "codex", "mode": "codex", "configured_mode": "codex_only", "fallback_since": None,
              "codex": {"codex_disabled_reason": None, "quota_hold_until": None, "inflight_runs": 0}}

    def __init__(self, verdict: Callable[[dict], str]):
        self.verdict = verdict
        self.calls = 0

    def read_status(self) -> dict:
        return self.STATUS

    def call(self, messages: list[dict[str, str]]) -> CallOutcome:
        self.calls += 1
        data = json.loads(messages[1]["content"])
        answer = {"batch_id": data["batch_id"],
                  "verdicts": [{"id": c["id"], "verdict": self.verdict(c)} for c in data["candidates"]]}
        body = {"choices": [{"message": {"content": json.dumps(answer, ensure_ascii=False)}}],
                "lexora": {"backend_type": "codex"}}
        return CallOutcome(1.0, True, 200, json.dumps(body, ensure_ascii=False))


def test_the_real_select_sequence_runs_once(db: Path) -> None:
    caller = FakeCaller(lambda c: "正" if c["doc_path"] == "a.md" else "非採用")
    with connection(db) as conn:
        got = _deliver(conn, [_sec("a.md"), _sec("b.md")], run.select, caller=caller)
    assert caller.calls == 1 and got.stopped is None and [c.ref for c in got.accepted] == ["a.md#0"]
    assert _flags(db) == {"a.md#0": 1, "b.md#0": 0}
    with connection(db) as conn:
        assert sorted(tuple(r) for r in conn.execute("SELECT candidate_ref, verdict FROM naysayer_verdict")) == [
            ("a.md#0", "正"), ("b.md#0", "非採用")]
        assert [tuple(r) for r in conn.execute("SELECT state, outcome FROM naysayer_batch")] == [("done", "ok")]


def test_the_real_entry_point_is_disabled_and_keeps_the_flags(db: Path) -> None:
    caller = FakeCaller(lambda c: "非採用")
    with connection(db) as conn:
        got = _deliver(conn, [_sec("a.md"), _sec("b.md")], run.run_selection_batch, caller=caller)
    assert got.stopped is not None and got.stopped.kind == run.DISABLED and got.accepted == ()
    assert caller.calls == 0 and _flags(db) == {"a.md#0": 1, "b.md#0": 1}


def test_accepted_items_carry_the_phase_1_generation(db: Path) -> None:
    """PR E item 1: each accepted correction keeps the counter phase 1 read back, not a later one."""
    def select(conn, caller, repo, candidates, now) -> SelectionResult:
        with connection(db) as other:
            pr.invalidate_document(other, "r", "a.md")  # a newer recheck request during selection
            other.commit()
        return SelectionResult(guard.OK, "b", verdicts={c.ref: "正" for c in candidates})

    with connection(db) as conn:
        got = _deliver(conn, [_sec("a.md"), _sec("b.md")], select)
    assert (got.repo, got.commit) == ("r", "c1")
    assert [(i.key, i.generation) for i in got.accepted_items] == [(SectionKey("a.md", 0), 1), (SectionKey("b.md", 0), 1)]
    assert got.accepted == tuple(i.candidate for i in got.accepted_items)
    assert _gens(db)["a.md#0"] == 2
