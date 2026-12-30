"""Patrol PR C: check sections in order and record each valid completion (rev 14, msg-1258)."""

from __future__ import annotations

import importlib.util
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import partial
from pathlib import Path

import pytest

from verimend.db import connection, migrate
from verimend.patrol import check as ck
from verimend.patrol import step as st
from verimend.patrol.progress import SectionKey

T0 = datetime(2026, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def _clock() -> object:
    ticks = iter(range(1000))
    return lambda: T0 + timedelta(seconds=next(ticks))


def _sec(doc: str, ordinal: int = 0) -> st.Section:
    return st.Section(SectionKey(doc, ordinal), doc.upper(), f"text of {doc}")


def _rows(conn: sqlite3.Connection) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT doc_path, examined_paths FROM patrol_section")}


VALID = {
    "a.md": ck.CheckResult(True, ck.NO_DIFFERENCE, examined_paths=("src/a.py",)),
    "b.md": ck.CheckResult(True, ck.CORRECTION, corrected_text="x",
                           quotes=(ck.Quote("src/b.py", "y"),), examined_paths=("src/b.py", "src/c.py")),
    "c.md": ck.CheckResult(True, ck.LIST_ONLY, list_reason="unclear", examined_paths=("src/c.py",)),
    "bad.md": ck.CheckResult(False, invalid_reason="lookup_invalid"),
}


def _fake(log: list[str]) -> object:
    def check(doc_path: str, text: str) -> ck.CheckResult:
        log.append(doc_path)
        if doc_path == "boom.md":
            raise RuntimeError("check failed")
        return VALID[doc_path]
    return check


def test_valid_results_are_recorded_with_their_examined_paths(db: Path) -> None:
    log: list[str] = []
    with connection(db) as conn:
        got = st.check_sections(conn, repo="r", commit="c1", sections=[_sec("a.md"), _sec("b.md"), _sec("c.md")],
                                check=_fake(log), now=_clock())
        assert log == ["a.md", "b.md", "c.md"]  # in the order given
        assert got == [VALID["a.md"], VALID["b.md"], VALID["c.md"]]
        assert {k: json.loads(v) for k, v in _rows(conn).items()} == {
            d: list(VALID[d].examined_paths) for d in ("a.md", "b.md", "c.md")}
        assert [r[0] for r in conn.execute("SELECT DISTINCT last_commit FROM patrol_section")] == ["c1"]


def test_a_list_only_with_no_excerpts_is_complete(db: Path) -> None:
    files = ["README.md", "src/cli.py"]
    content = {"README.md": "# Usage\nRun it.\n", "src/cli.py": "def main(): pass\n"}

    class Lexora:
        def complete(self, model: str, messages: list[dict[str, str]]) -> str:
            if model == ck.LIGHT:
                return json.dumps({"terms": ["nowhere-to-be-found"]})
            return json.dumps({"kind": "list_only", "reason": "unbuilt_plan"})

    idle = "".join(f'vllm:num_requests_{c}{{model_name="{m}"}} 0\n'
                   for m in (ck.LIGHT, ck.HEAVY) for c in ("running", "waiting"))

    def sleep(seconds: float) -> None:
        raise AssertionError("the fake LLM is idle; nothing should wait")

    check = partial(ck.check_section, lexora=Lexora(), read_metrics=lambda: idle, sleep=sleep,
                    files=files, read=content.get)
    with connection(db) as conn:
        (got,) = st.check_sections(conn, repo="r", commit="c1", sections=[_sec("README.md")],
                                   check=lambda d, t: check(doc_path=d, section_text=t), now=_clock())
        assert (got.valid, got.kind, got.examined_paths) == (True, ck.LIST_ONLY, ())
        assert _rows(conn) == {"README.md": "[]"}


def test_an_invalid_result_records_nothing_and_the_rest_still_run(db: Path) -> None:
    log: list[str] = []
    with connection(db) as conn:
        got = st.check_sections(conn, repo="r", commit="c1", sections=[_sec("a.md"), _sec("bad.md"), _sec("c.md")],
                                check=_fake(log), now=_clock())
        assert log == ["a.md", "bad.md", "c.md"]
        assert [r.valid for r in got] == [True, False, True]
        assert set(_rows(conn)) == {"a.md", "c.md"}


def test_a_failed_write_reaches_the_caller_and_stops_the_step(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    log: list[str] = []
    real = st.record_completion

    def record(conn: sqlite3.Connection, repo: str, key: SectionKey, *a: object) -> None:
        if key.doc_path == "b.md":
            raise sqlite3.OperationalError("disk I/O error")
        real(conn, repo, key, *a)

    monkeypatch.setattr(st, "record_completion", record)
    with connection(db) as conn:
        with pytest.raises(sqlite3.OperationalError):
            st.check_sections(conn, repo="r", commit="c1", sections=[_sec("a.md"), _sec("b.md"), _sec("c.md")],
                              check=_fake(log), now=_clock())
        assert log == ["a.md", "b.md"]  # c.md is never checked
        assert set(_rows(conn)) == {"a.md"}


def test_a_raised_check_reaches_the_caller_and_stops_the_step(db: Path) -> None:
    log: list[str] = []
    with connection(db) as conn:
        with pytest.raises(RuntimeError, match="check failed"):
            st.check_sections(conn, repo="r", commit="c1",
                              sections=[_sec("a.md"), _sec("boom.md"), _sec("c.md")], check=_fake(log), now=_clock())
        assert log == ["a.md", "boom.md"]
        assert set(_rows(conn)) == {"a.md"}  # nothing recorded for boom.md


def test_the_step_does_not_touch_selection(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import verimend.selection.run as sel

    def forbidden(*a: object, **k: object) -> None:
        raise AssertionError("selection was called")

    monkeypatch.setattr(sel, "run_selection_batch", forbidden)
    monkeypatch.setattr(sel, "select", forbidden)
    # a fresh copy of the step, bound after the patches, so a module-level import is caught too
    spec = importlib.util.find_spec("verimend.patrol.step")
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    assert not any(getattr(v, "__module__", "").startswith("verimend.selection") or
                   getattr(v, "__name__", "").startswith("verimend.selection") for v in vars(fresh).values())
    log: list[str] = []
    with connection(db) as conn:
        got = fresh.check_sections(conn, repo="r", commit="c1", sections=[fresh.Section(SectionKey("a.md", 0), "A", "t")],
                                   check=_fake(log), now=_clock())
        assert [r.valid for r in got] == [True]
