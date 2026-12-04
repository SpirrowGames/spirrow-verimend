"""Liveness of a ``running`` crawl_run: the decision table in verimend.ops.liveness, one test per row."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from verimend.collector.run import start_run
from verimend.db import connection, migrate
from verimend.ops.liveness import (
    ALIVE,
    DEAD,
    NOT_APPLICABLE,
    UNKNOWN,
    ProcessIdentity,
    _StatUnparsable,
    current_identity,
    liveness,
    parse_stat,
)

BOOT = "0b0e1d2c-aaaa-bbbb-cccc-000000000001"
PID = 4242
START = 987654


def _stat(pid: int = PID, state: str = "S", starttime: int = START, comm: str = "python3") -> str:
    # Fields 3..22: state, then 18 filler fields (4..21), then starttime (22), then a few more.
    middle = " ".join(["0"] * 18)
    return f"{pid} ({comm}) {state} {middle} {starttime} 0 0 0\n"


def _proc(tmp_path: Path, *, boot: str | None = BOOT, stat: str | None = None) -> Path:
    root = tmp_path / "proc"
    (root / "sys" / "kernel" / "random").mkdir(parents=True)
    if boot is not None:
        (root / "sys" / "kernel" / "random" / "boot_id").write_text(boot + "\n", encoding="ascii")
    if stat is not None:
        (root / str(PID)).mkdir()
        (root / str(PID) / "stat").write_text(stat, encoding="utf-8")
    return root


IDENT = ProcessIdentity(BOOT, PID, START)


def _live(root: Path, identity=IDENT, status: str = "running", platform: str = "linux") -> str:
    return liveness(status, identity, proc_root=root, platform=platform)


def test_parse_stat_reads_state_and_starttime() -> None:
    assert parse_stat(_stat(state="R", starttime=12)) == ("R", 12)


def test_parse_stat_survives_parentheses_and_spaces_in_comm() -> None:
    assert parse_stat(_stat(comm="a) b ) Z 9", state="S", starttime=77)) == ("S", 77)


def test_parse_stat_rejects_truncated_text() -> None:
    with pytest.raises(_StatUnparsable):
        parse_stat("4242 (python3) S 1 2")


# Row 1
@pytest.mark.parametrize("status", ["succeeded", "partial", "failed"])
def test_row1_not_running_is_not_applicable(tmp_path: Path, status: str) -> None:
    assert _live(_proc(tmp_path), status=status) == NOT_APPLICABLE


# Row 2
@pytest.mark.parametrize(
    "identity",
    [None, ProcessIdentity(None, PID, START), ProcessIdentity(BOOT, None, START), ProcessIdentity(BOOT, PID, None)],
)
def test_row2_missing_identity_is_unknown(tmp_path: Path, identity) -> None:
    assert _live(_proc(tmp_path, stat=_stat()), identity=identity) == UNKNOWN


# Row 3
def test_row3_not_linux_is_unknown_before_any_proc_read(tmp_path: Path) -> None:
    # The /proc tree says "alive"; a non-Linux platform must not read it.
    assert _live(_proc(tmp_path, stat=_stat()), platform="win32") == UNKNOWN


# Row 4
def test_row4_unreadable_boot_id_is_unknown(tmp_path: Path) -> None:
    assert _live(_proc(tmp_path, boot=None, stat=_stat())) == UNKNOWN


# Row 5
def test_row5_other_boot_is_dead(tmp_path: Path) -> None:
    assert _live(_proc(tmp_path, boot="another-boot", stat=_stat())) == DEAD


# Row 6
def test_row6_no_such_process_is_dead(tmp_path: Path) -> None:
    assert _live(_proc(tmp_path)) == DEAD


# Row 7
def test_row7_stat_read_error_other_than_enoent_is_unknown(tmp_path: Path) -> None:
    root = _proc(tmp_path)
    (root / str(PID) / "stat").mkdir(parents=True)  # reading a directory: an OSError that is not ENOENT
    assert _live(root) == UNKNOWN


def test_row7_unparsable_stat_is_unknown(tmp_path: Path) -> None:
    assert _live(_proc(tmp_path, stat="garbage without the closing paren")) == UNKNOWN


# Row 8
def test_row8_other_starttime_is_dead(tmp_path: Path) -> None:
    """The PID was reused by a later process."""
    assert _live(_proc(tmp_path, stat=_stat(starttime=START + 1))) == DEAD


# Row 9
@pytest.mark.parametrize("state", ["Z", "X"])
def test_row9_zombie_or_dead_state_is_dead(tmp_path: Path, state: str) -> None:
    assert _live(_proc(tmp_path, stat=_stat(state=state))) == DEAD


# Row 10
@pytest.mark.parametrize("state", ["R", "S", "D", "T", "I"])
def test_row10_otherwise_alive(tmp_path: Path, state: str) -> None:
    assert _live(_proc(tmp_path, stat=_stat(state=state))) == ALIVE


def test_current_identity_off_linux_has_only_the_pid(tmp_path: Path) -> None:
    assert current_identity(proc_root=tmp_path, platform="win32") == ProcessIdentity(None, os.getpid(), None)


def test_current_identity_with_unreadable_proc_is_incomplete(tmp_path: Path) -> None:
    identity = current_identity(proc_root=tmp_path, platform="linux")
    assert identity == ProcessIdentity(None, os.getpid(), None)
    assert not identity.complete


def test_start_run_records_the_identity_in_the_same_commit(tmp_path: Path) -> None:
    db = tmp_path / "v.sqlite3"
    migrate(db)
    with connection(db) as conn:
        run_id = start_run(conn)
    with connection(db) as conn:
        row = conn.execute(
            "SELECT boot_id, pid, pid_starttime FROM crawl_run_process WHERE run_id = ?", (run_id,)
        ).fetchone()
    assert row is not None
    assert row["pid"] == os.getpid()
    identity = ProcessIdentity(row["boot_id"], row["pid"], row["pid_starttime"])
    if sys.platform == "linux":
        assert identity.complete
        assert liveness("running", identity) == ALIVE
    else:
        assert liveness("running", identity) == UNKNOWN


@pytest.mark.skipif(sys.platform != "linux", reason="needs /proc (runs on the Linux CI)")
def test_real_zombie_is_dead_and_real_live_child_is_alive() -> None:
    """A child that exited but was not reaped still has a /proc entry with matching identity."""
    child = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        _, starttime = parse_stat(Path(f"/proc/{child.pid}/stat").read_text())
        identity = ProcessIdentity(boot, child.pid, starttime)
        assert liveness("running", identity) == ALIVE

        child.stdin.close()  # the child exits; we do not wait(), so it stays a zombie
        deadline = time.monotonic() + 30
        while parse_stat(Path(f"/proc/{child.pid}/stat").read_text())[0] != "Z":
            assert time.monotonic() < deadline, "child never became a zombie"
            time.sleep(0.05)
        assert Path(f"/proc/{child.pid}/stat").exists()
        assert liveness("running", identity) == DEAD
    finally:
        child.wait(timeout=30)
    assert liveness("running", identity) == DEAD  # reaped: ENOENT (row 6)
