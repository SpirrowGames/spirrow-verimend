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


def _utc(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat(timespec="microseconds")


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


def test_a_fence_closes_only_on_a_bare_delimiter() -> None:
    doc = "# A\n```text\n```python\n# example inside code\n```\n# B\n"
    got = split_sections(doc)
    assert [s.heading_path for s in got] == ["A", "B"]
    assert got[0].text == "# A\n```text\n```python\n# example inside code\n```\n"
    assert [s.heading_path for s in split_sections("# A\n~~~\n~~~ \t\n# B\n")] == ["A", "B"]
    # a shorter or different-character run does not close
    assert [s.heading_path for s in split_sections("# A\n````\n```\n# x\n~~~~\n````\n# B\n")] == ["A", "B"]


def test_atx_headings_follow_commonmark() -> None:
    assert [s.heading_path for s in split_sections("# C#\n")] == ["C#"]
    got = split_sections("# A\n##\nbody\n# B\n")
    assert [(s.ordinal, s.heading_path, s.text) for s in got] == [
        (0, "A", "# A\n"), (1, "A > ", "##\nbody\n"), (2, "B", "# B\n"),
    ]
    assert [s.heading_path for s in split_sections("## foo ##\n### ###\n#5 no\n#\tTab #\n")] == [
        "foo", "foo > ", "Tab",
    ]


# ---- rotation -------------------------------------------------------------------


def test_rotation_resumes_after_the_last_completed_repo(db: Path) -> None:
    with connection(db) as conn:
        assert initial_repo(conn, REPOS) == "o/magickit"
        record_completion(conn, "o/magickit", SectionKey("README.md", 0), "", "c1", T0, [])
        assert initial_repo(conn, REPOS) == "o/voxelworld"  # a restart here does not repeat magickit
        record_completion(conn, "o/voxelworld", SectionKey("README.md", 0), "", "c1", T0 + timedelta(1), [])
        assert initial_repo(conn, REPOS) == "o/magickit"


def test_repo_after_wraps_around() -> None:
    assert repo_after(REPOS, "o/magickit") == "o/voxelworld"
    assert repo_after(REPOS, "o/voxelworld") == "o/magickit"


def test_invalidating_a_document_keeps_the_rotation_position(db: Path) -> None:
    with connection(db) as conn:
        record_completion(conn, "o/magickit", SectionKey("README.md", 0), "", "c1", T0, [])
        assert invalidate_document(conn, "o/magickit", "README.md") == 1
        assert initial_repo(conn, REPOS) == "o/voxelworld"
        row = conn.execute("SELECT needs_recheck, last_checked_at FROM patrol_section").fetchone()
        assert (row["needs_recheck"], row["last_checked_at"]) == (1, _utc(T0))


def test_completing_an_invalidated_section_again_resets_it(db: Path) -> None:
    keys = [SectionKey("README.md", 0), SectionKey("other.md", 0)]
    with connection(db) as conn:
        record_completion(conn, "o/magickit", keys[0], "Old", "c1", T0, ["src/old.py"])
        record_completion(conn, "o/magickit", keys[1], "", "c1", T0 + timedelta(1), [])
        invalidate_document(conn, "o/magickit", "README.md")
        assert order_sections(conn, "o/magickit", keys, lambda c: set())[0] == keys[0]
        record_completion(conn, "o/magickit", keys[0], "New", "c2", T0 + timedelta(2), ["src/new.py"])
        rows = conn.execute("SELECT * FROM patrol_section WHERE doc_path = 'README.md'").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert (row["needs_recheck"], row["heading_path"], row["last_commit"], row["last_checked_at"],
                row["examined_paths"]) == (0, "New", "c2", _utc(T0 + timedelta(2)), '["src/new.py"]')
        # no longer prioritised: unchanged, and now newer than other.md
        assert order_sections(conn, "o/magickit", keys, lambda c: set()) == [keys[1], keys[0]]
        # its new evidence, not the old one, drives reconsideration
        assert order_sections(conn, "o/magickit", keys, lambda c: {"src/old.py"}) == [keys[1], keys[0]]
        assert order_sections(conn, "o/magickit", keys, lambda c: {"src/new.py"}) == [keys[0], keys[1]]


def test_timestamps_are_stored_in_utc_and_compare_in_time_order(db: Path) -> None:
    jst = timezone(timedelta(hours=9))
    with connection(db) as conn:
        record_completion(conn, "o/magickit", SectionKey("a.md", 0), "", "c", datetime(2026, 12, 30, 10, tzinfo=jst), [])
        record_completion(conn, "o/voxelworld", SectionKey("a.md", 0), "", "c", datetime(2026, 12, 30, 2, tzinfo=timezone.utc), [])
        # voxelworld completed an hour later (02:00Z vs 01:00Z), so magickit is next
        assert initial_repo(conn, REPOS) == "o/magickit"
        stamps = [r[0] for r in conn.execute("SELECT last_checked_at FROM patrol_section ORDER BY repo")]
        assert stamps == ["2026-12-30T01:00:00.000000+00:00", "2026-12-30T02:00:00.000000+00:00"]
        # within one repo, oldest-first ordering also follows real time across offsets
        keys = [SectionKey("x.md", 0), SectionKey("y.md", 0)]
        record_completion(conn, "r", keys[0], "", "c", datetime(2026, 12, 30, 10, 30, tzinfo=jst), [])
        record_completion(conn, "r", keys[1], "", "c", datetime(2026, 12, 30, 1, 15, 0, 500, tzinfo=timezone.utc), [])
        assert order_sections(conn, "r", keys, lambda c: set()) == [keys[1], keys[0]]
        # the same instant written with two offsets stores the same text
        record_completion(conn, "r", keys[0], "", "c", datetime(2026, 12, 30, 9, tzinfo=jst), [])
        record_completion(conn, "r", keys[1], "", "c", datetime(2026, 12, 30, 0, tzinfo=timezone.utc), [])
        got = {r[0] for r in conn.execute("SELECT last_checked_at FROM patrol_section WHERE repo = 'r'")}
        assert got == {"2026-12-30T00:00:00.000000+00:00"}


def test_a_naive_timestamp_is_refused(db: Path) -> None:
    with connection(db) as conn:
        with pytest.raises(ValueError):
            record_completion(conn, "r", SectionKey("a.md", 0), "", "c", datetime(2026, 12, 30), [])
        assert conn.execute("SELECT COUNT(*) FROM patrol_section").fetchone()[0] == 0


def test_equal_timestamps_fall_back_to_first_insertion(db: Path) -> None:
    with connection(db) as conn:
        record_completion(conn, "o/magickit", SectionKey("a.md", 0), "", "c", T0, [])
        record_completion(conn, "o/voxelworld", SectionKey("a.md", 0), "", "c", T0 + timedelta(1), [])
        # magickit is rechecked at the same instant as voxelworld: the tie goes to rowid order,
        # so voxelworld (inserted later) still counts as the latest and magickit is next
        record_completion(conn, "o/magickit", SectionKey("a.md", 0), "", "c", T0 + timedelta(1), [])
        assert initial_repo(conn, REPOS) == "o/magickit"


def test_equal_section_timestamps_tie_by_doc_path_and_ordinal(db: Path) -> None:
    keys = [SectionKey("p.md", 0), SectionKey("p.md", 1), SectionKey("q.md", 0)]
    unseen = [SectionKey("s.md", 1), SectionKey("s.md", 0), SectionKey("n.md", 0)]
    with connection(db) as conn:
        # inserted in reverse of lexical order, all at the same instant
        for k in reversed(keys):
            record_completion(conn, "r", k, "", "c", T0, [])
        assert order_sections(conn, "r", list(reversed(keys)), lambda c: set()) == keys
        # never-checked sections tie lexically too, and come before checked ones
        got = order_sections(conn, "r", list(reversed(keys)) + unseen, lambda c: set())
    assert got == [unseen[2], unseen[1], unseen[0], *keys]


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
        pytest.param(_metrics().replace('{model_name="light"}', '{model_name="light",broken}', 1), False,
                     id="malformed_label"),
        pytest.param(_metrics().replace('{model_name="light"}', '{model_name="light",model_name="x"}', 1),
                     False, id="duplicate_label"),
        pytest.param(_metrics().replace('{model_name="heavy"}', '{model_name="x",model_name="heavy"}', 1),
                     False, id="duplicate_label_last_wins"),
        pytest.param(_metrics(light_r="0 garbage"), False, id="bad_timestamp"),
        pytest.param(_metrics(light_r="0 1 2"), False, id="extra_token"),
        pytest.param(_metrics(light_r="0_0"), False, id="python_only_float"),
        pytest.param(_metrics(light_r="0 1767052800000"), True, id="integer_timestamp"),
        pytest.param(_metrics(light_r="\u0660"), False, id="non_ascii_digit"),
        pytest.param(_metrics(light_r="0 \u0661\u0662"), False, id="non_ascii_timestamp"),
        pytest.param(_metrics(light_r="0 9223372036854775808"), False, id="timestamp_above_int64"),
        pytest.param(_metrics(light_r="0 -9223372036854775809"), False, id="timestamp_below_int64"),
        pytest.param(_metrics(light_r="0 9223372036854775807"), True, id="timestamp_int64_max"),
        pytest.param(_metrics(light_r="0 -9223372036854775808"), True, id="timestamp_int64_min"),
        pytest.param(_metrics(light_r="0 " + "9" * 4301), False, id="timestamp_over_python_digit_limit"),
        pytest.param(_metrics(light_r="0 -" + "9" * 4301), False, id="negative_timestamp_over_python_digit_limit"),
        pytest.param(_metrics(light_r="0 " + "0" * 4301 + "1"), True, id="timestamp_with_many_leading_zeros"),
        pytest.param(_metrics(light_r="1e-999"), False, id="underflows_to_zero"),
        pytest.param(_metrics(light_r="0.0000001"), False, id="small_nonzero"),
        pytest.param(_metrics(light_r="+Inf"), False, id="inf"),
        pytest.param(_metrics(light_r="-0.0e5", heavy_w=".0"), True, id="zero_spellings"),
        pytest.param(_metrics().replace('{model_name="light"}', '{engine="0",model_name="light",}', 1), True,
                     id="extra_labels_and_trailing_comma"),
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
