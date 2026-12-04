"""The run lock shared by every DB-writing entry (M4: timer, systemctl start, manual publish)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from verimend.__main__ import EXIT_LOCKED, main
from verimend.ops import LockBusy, lock_path, run_lock

SRC = Path(__file__).resolve().parents[1] / "src"


def test_lock_path_is_next_to_the_resolved_database(tmp_path: Path) -> None:
    assert lock_path(tmp_path / "db" / "v.sqlite3") == (tmp_path / "db").resolve() / "verimend.lock"


def test_lock_path_is_the_same_for_relative_and_absolute_db_paths(tmp_path: Path, monkeypatch) -> None:
    """Two working directories, one database: one lock file."""
    (tmp_path / "a").mkdir()
    (tmp_path / "var").mkdir()
    absolute = lock_path(tmp_path / "var" / "verimend.sqlite3")
    monkeypatch.chdir(tmp_path)
    from_root = lock_path(Path("var/verimend.sqlite3"))
    monkeypatch.chdir(tmp_path / "a")
    from_sub = lock_path(Path("../var/verimend.sqlite3"))
    assert absolute == from_root == from_sub


def test_a_second_taker_gets_lockbusy(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    with run_lock(db):
        with pytest.raises(LockBusy):
            with run_lock(db):
                pass  # pragma: no cover


def test_the_lock_is_free_again_after_the_block(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    with run_lock(db):
        pass
    with run_lock(db):
        pass


def test_a_lock_held_by_another_process_is_busy_until_it_exits(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import sys; from verimend.ops import run_lock\n"
            "with run_lock(sys.argv[1]):\n"
            "    print('held', flush=True); sys.stdin.read()\n",
            str(db),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )
    try:
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(LockBusy):
            with run_lock(db):
                pass  # pragma: no cover
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    with run_lock(db):  # released when the holder exited
        pass


@pytest.mark.parametrize("argv", [["run"], ["collect"], ["publish", "--run", "1"]])
def test_cli_entries_exit_3_without_a_crawl_run_while_the_lock_is_held(
    tmp_path: Path, monkeypatch, argv: list[str], capsys
) -> None:
    db = tmp_path / "state" / "verimend.sqlite3"
    monkeypatch.setenv("VERIMEND_DB_PATH", str(db))
    with run_lock(db):
        assert main(argv) == EXIT_LOCKED
    assert "held by another process" in capsys.readouterr().out
    assert not db.exists()  # not even migrated: nothing was written, so no crawl_run either
