"""Patrol PR A: rotation, section identity and order, progress, idle wait (rev 12, msg-1214)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import verimend.patrol as patrol
from verimend.db import connection, migrate
from verimend.patrol.idle import is_idle, wait_until_idle
from verimend.patrol.progress import (
    SectionKey,
    initial_repo,
    invalidate_document,
    order_sections,
    record_completion,
    repo_after,
)
from verimend.patrol.sections import split_sections

REPOS = ["o/magickit", "o/voxelworld"]
T0 = datetime(2026, 12, 30, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def test_the_patrol_is_off() -> None:
    assert patrol.ENABLED is False


# ---- sections -------------------------------------------------------------------


def test_repeated_headings_are_distinct_sections() -> None:
    doc = "intro\n# A\n## Example\none\n# B\n## Example\ntwo\n"
    got = split_sections(doc)
    assert [(s.ordinal, s.heading_path) for s in got] == [
        (0, ""), (1, "A"), (2, "A > Example"), (3, "B"), (4, "B > Example"),
    ]
    assert got[2].text == "## Example\none\n" and got[4].text == "## Example\ntwo\n"


def test_headings_inside_code_fences_are_text() -> None:
    doc = "# A\n```sh\n# not a heading\n```\n# B\n"
    assert [s.heading_path for s in split_sections(doc)] == ["A", "B"]


# ---- rotation -------------------------------------------------------------------


def test_rotation_resumes_after_the_last_completed_repo(db: Path) -> None:
    with connection(db) as conn:
        assert initial_repo(conn, REPOS) == "o/magickit"
        record_completion(conn, "o/magickit", SectionKey("README.md", 0), "", "c1", T0, [])
        assert initial_repo(conn, REPOS) == "o/voxelworld"  # a restart here does not repeat magickit
        record_completion(conn, "o/voxelworld", SectionKey("README.md", 0), "", "c1", T0 + timedelta(1), [])
        assert initial_repo(conn, REPOS) == "o/magickit"


def test_a_failed_turn_still_moves_to_the_next_repo() -> None:
    assert repo_after(REPOS, "o/magickit") == "o/voxelworld"
    assert repo_after(REPOS, "o/voxelworld") == "o/magickit"


def test_invalidating_a_document_keeps_the_rotation_position(db: Path) -> None:
    with connection(db) as conn:
        record_completion(conn, "o/magickit", SectionKey("README.md", 0), "", "c1", T0, [])
        assert invalidate_document(conn, "o/magickit", "README.md") == 1
        assert initial_repo(conn, REPOS) == "o/voxelworld"
        row = conn.execute("SELECT needs_recheck, last_checked_at FROM patrol_section").fetchone()
        assert (row["needs_recheck"], row["last_checked_at"]) == (1, T0.isoformat())


# ---- section order ----------------------------------------------------------------


def test_changed_sections_come_first_then_oldest(db: Path) -> None:
    keys = [SectionKey("a.md", 0), SectionKey("a.md", 1), SectionKey("b.md", 0), SectionKey("c.md", 0),
            SectionKey("d.md", 0)]
    with connection(db) as conn:
        record_completion(conn, "r", keys[0], "", "old", T0 + timedelta(3), ["src/x.py"])  # evidence changed
        record_completion(conn, "r", keys[1], "", "old", T0 + timedelta(1), ["src/y.py"])  # unchanged, older
        record_completion(conn, "r", keys[2], "", "old", T0 + timedelta(2), [])  # unchanged, newer
        record_completion(conn, "r", keys[3], "", "gone", T0, [])  # commit not comparable
        # keys[4] never checked
        got = order_sections(conn, "r", keys, lambda c: None if c == "gone" else {"src/x.py"})
    assert got == [keys[4], keys[3], keys[0], keys[1], keys[2]]


def test_a_changed_document_or_recheck_mark_counts_as_changed(db: Path) -> None:
    keys = [SectionKey("a.md", 0), SectionKey("b.md", 0), SectionKey("c.md", 0)]
    with connection(db) as conn:
        for i, k in enumerate(keys):
            record_completion(conn, "r", k, "", "old", T0 + timedelta(i), [])
        invalidate_document(conn, "r", "c.md")
        got = order_sections(conn, "r", keys, lambda c: {"b.md"})
    assert got == [keys[1], keys[2], keys[0]]


def test_completion_records_examined_files_even_without_a_correction(db: Path) -> None:
    with connection(db) as conn:
        record_completion(conn, "r", SectionKey("a.md", 0), "A", "c", T0, ["src/b.py", "src/a.py", "src/a.py"])
        assert conn.execute("SELECT examined_paths FROM patrol_section").fetchone()[0] == '["src/a.py", "src/b.py"]'


# ---- idle -----------------------------------------------------------------------

M = ["light", "heavy"]


def _metrics(**over: str) -> str:
    vals = {"light_r": "0", "light_w": "0", "heavy_r": "0", "heavy_w": "0", **over}
    return (
        "# HELP vllm:num_requests_running x\n"
        f'vllm:num_requests_running{{model_name="light"}} {vals["light_r"]}\n'
        f'vllm:num_requests_waiting{{model_name="light"}} {vals["light_w"]}\n'
        f'vllm:num_requests_running{{model_name="heavy"}} {vals["heavy_r"]}\n'
        f'vllm:num_requests_waiting{{model_name="heavy"}} {vals["heavy_w"]}\n'
    )


@pytest.mark.parametrize(
    ("text", "idle"),
    [
        pytest.param(_metrics(), True, id="all_zero"),
        pytest.param(_metrics(heavy_w="1.0"), False, id="one_waiting"),
        pytest.param(_metrics(light_r="1"), False, id="one_running"),
        pytest.param(_metrics(heavy_r="NaN"), False, id="nan"),
        pytest.param(_metrics(heavy_r="x"), False, id="malformed_value"),
        pytest.param(_metrics().replace('{model_name="heavy"}', "", 1), False, id="malformed_sample"),
        pytest.param("\n".join(_metrics().splitlines()[:3]), False, id="heavy_not_visible"),
        pytest.param(_metrics() + 'vllm:num_requests_running{model_name="light"} 0\n', False, id="repeated"),
        pytest.param("", False, id="empty"),
    ],
)
def test_idle_only_when_every_counter_of_every_model_is_zero(text: str, idle: bool) -> None:
    assert is_idle(text, M) is idle


def test_wait_until_idle_polls_every_60s_and_treats_read_errors_as_busy() -> None:
    reads = iter([RuntimeError("down"), _metrics(light_r="2"), _metrics()])
    slept: list[float] = []

    def read() -> str:
        item = next(reads)
        if isinstance(item, Exception):
            raise item
        return item

    assert wait_until_idle(read, M, slept.append) == 2
    assert slept == [60.0, 60.0]
