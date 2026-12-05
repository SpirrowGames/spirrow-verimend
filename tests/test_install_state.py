"""M4 (b2-v): the state directory the deploy runner may lock (deploy/install_state.py, units)."""

from __future__ import annotations

import importlib.util
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from verimend.ops import run_lock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
SCRIPT = ROOT / "deploy" / "install_state.py"
UNITS = [ROOT / "deploy" / "systemd" / n for n in ("spirrow-verimend.service", "spirrow-verimend-api.service")]

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX ownership, flock and O_NOFOLLOW")


@pytest.mark.parametrize("unit", UNITS, ids=lambda p: p.name)
def test_units_leave_the_state_directory_alone_and_set_umask_0077(unit: Path) -> None:
    directives = [line.strip() for line in unit.read_text(encoding="utf-8").splitlines()
                  if line.strip() and not line.lstrip().startswith("#")]
    assert not [d for d in directives if d.startswith("StateDirectory")]
    assert "UMask=0077" in directives


# --- helpers ---------------------------------------------------------------


def _load():
    spec = importlib.util.spec_from_file_location("install_state", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _me() -> tuple[str, str]:
    import grp
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name, grp.getgrgid(os.getgid()).gr_name


def _run_script(state: Path) -> subprocess.CompletedProcess:
    user, group = _me()
    return subprocess.run([sys.executable, "-I", str(SCRIPT), str(state), user, group],
                          capture_output=True, text=True, timeout=60)


def _attrs(path: Path) -> tuple[int, int, int, int]:
    st = os.lstat(path)
    return st.st_ino, stat.S_IMODE(st.st_mode), st.st_uid, st.st_gid


def _hold_lock(db: Path) -> subprocess.Popen:
    holder = subprocess.Popen(
        [sys.executable, "-c",
         "import sys; from verimend.ops import run_lock\n"
         "with run_lock(sys.argv[1]):\n"
         "    print('held', flush=True); sys.stdin.read()\n",
         str(db)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        env={**os.environ, "PYTHONPATH": str(SRC)},
    )
    assert holder.stdout.readline().strip() == "held"
    return holder


def _lock_nb_in_another_process(lock: Path) -> bool:
    """True if a separate process can take LOCK_EX|LOCK_NB on ``lock`` (read-only open, as the runner does)."""
    code = ("import fcntl, os, sys\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "try:\n    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "except BlockingIOError:\n    sys.exit(1)\n")
    return subprocess.run([sys.executable, "-I", "-c", code, str(lock)], timeout=30).returncode == 0


@pytest.fixture
def state(tmp_path: Path) -> Path:
    os.chmod(tmp_path, 0o700)
    return tmp_path / "spirrow-verimend"


# --- run_lock and pre-made / missing lock files (msg-433) --------------------


@posix
def test_run_lock_keeps_the_mode_and_gid_of_an_installed_lock(state: Path) -> None:
    assert _run_script(state).returncode == 0
    before = _attrs(state / "verimend.lock")
    assert before[1] == 0o640
    with run_lock(state / "verimend.sqlite3"):
        pass
    assert _attrs(state / "verimend.lock") == before


@posix
def test_a_lock_created_by_a_run_under_umask_0077_is_0600(tmp_path: Path) -> None:
    old = os.umask(0o077)
    try:
        with run_lock(tmp_path / "verimend.sqlite3"):
            pass
    finally:
        os.umask(old)
    assert stat.S_IMODE(os.stat(tmp_path / "verimend.lock").st_mode) == 0o600


# --- install_state.py: the happy paths (msg-435) ----------------------------


@posix
def test_a_missing_state_dir_and_lock_are_created_with_their_modes(state: Path) -> None:
    result = _run_script(state)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(os.stat(state).st_mode) == 0o710
    first = _attrs(state / "verimend.lock")
    assert first[1] == 0o640
    assert _run_script(state).returncode == 0
    assert _attrs(state / "verimend.lock") == first  # same inode on the second run


@posix
def test_rerun_while_a_run_holds_the_lock_keeps_inode_and_exclusion(state: Path) -> None:
    db = state / "verimend.sqlite3"
    state.mkdir()
    holder = _hold_lock(db)
    try:
        inode = os.stat(state / "verimend.lock").st_ino
        for _ in range(2):
            result = _run_script(state)
            assert result.returncode == 0, result.stderr
        ino, mode, _, _ = _attrs(state / "verimend.lock")
        assert (ino, mode) == (inode, 0o640)
        assert not _lock_nb_in_another_process(state / "verimend.lock")
    finally:
        holder.stdin.close()
        holder.wait(timeout=30)
    assert _lock_nb_in_another_process(state / "verimend.lock")


@posix
def test_existing_db_files_become_0600(state: Path) -> None:
    state.mkdir()
    for name in ("verimend.sqlite3", "verimend.sqlite3-wal"):
        (state / name).write_bytes(b"x")
        os.chmod(state / name, 0o644)
    assert _run_script(state).returncode == 0
    for name in ("verimend.sqlite3", "verimend.sqlite3-wal"):
        assert stat.S_IMODE(os.stat(state / name).st_mode) == 0o600
    assert not (state / "verimend.sqlite3-shm").exists()  # missing ones are skipped, not created


# --- install_state.py: refusals (msg-435 / msg-437 / msg-439) ----------------


@posix
@pytest.mark.parametrize("kind", ["symlink", "directory", "fifo", "hardlink"])
def test_a_bad_lock_changes_no_existing_inode(state: Path, tmp_path: Path, kind: str) -> None:
    state.mkdir(mode=0o750)
    outside = tmp_path / "outside"
    outside.write_bytes(b"x")
    os.chmod(outside, 0o604)
    lock = state / "verimend.lock"
    if kind == "symlink":
        lock.symlink_to(outside)
    elif kind == "directory":
        lock.mkdir(mode=0o755)
    elif kind == "fifo":
        os.mkfifo(lock, 0o644)
    else:
        os.link(outside, lock)
    before = {p: _attrs(p) for p in (state, lock, outside)}

    result = _run_script(state)

    assert result.returncode == 1
    assert {p: _attrs(p) for p in before} == before  # the directory included (Obj-7-2)


@posix
def test_a_symlinked_state_dir_is_refused_and_its_target_unchanged(state: Path, tmp_path: Path) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o755)
    state.symlink_to(target)
    before = _attrs(target)
    assert _run_script(state).returncode == 1
    assert _attrs(target) == before
    assert not (target / "verimend.lock").exists()


@posix
def test_a_hardlinked_db_is_refused(state: Path, tmp_path: Path) -> None:
    state.mkdir(mode=0o750)
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"x")
    os.chmod(outside, 0o644)
    os.link(outside, state / "verimend.sqlite3")
    before = _attrs(outside)
    assert _run_script(state).returncode == 1
    assert _attrs(outside) == before


@posix
def test_a_failed_run_leaves_the_new_lock_and_a_rerun_reuses_it(state: Path, tmp_path: Path) -> None:
    """Existing inodes are untouched; what stage 1 created stays; the rerun keeps its inode."""
    state.mkdir(mode=0o750)
    outside = tmp_path / "outside.db"
    outside.write_bytes(b"x")
    os.chmod(outside, 0o644)
    db = state / "verimend.sqlite3"
    os.link(outside, db)
    dir_before = _attrs(state)
    db_before = _attrs(db)

    assert _run_script(state).returncode == 1

    assert _attrs(state) == dir_before
    assert _attrs(db) == db_before
    lock = state / "verimend.lock"
    created = _attrs(lock)
    assert created[1] == 0o600  # left in place, not removed

    db.unlink()
    db.write_bytes(b"x")
    assert _run_script(state).returncode == 0
    ino, mode, _, _ = _attrs(lock)
    assert (ino, mode) == (created[0], 0o640)


@posix
def test_swapping_paths_between_stages_changes_no_outside_file(state: Path, tmp_path: Path) -> None:
    module = _load()
    state.mkdir(mode=0o750)
    lock, db = state / "verimend.lock", state / "verimend.sqlite3"
    lock.write_bytes(b"")
    db.write_bytes(b"x")
    os.chmod(lock, 0o600)
    os.chmod(db, 0o644)
    outside_lock, outside_db = tmp_path / "outside-lock", tmp_path / "outside-db"
    for p in (outside_lock, outside_db):
        p.write_bytes(b"x")
        os.chmod(p, 0o604)
    outside_before = {p: _attrs(p) for p in (outside_lock, outside_db)}
    moved_lock, moved_db = tmp_path / "moved-lock", tmp_path / "moved-db"
    lock_ino, db_ino = os.stat(lock).st_ino, os.stat(db).st_ino

    def swap() -> None:
        os.rename(lock, moved_lock)
        os.rename(db, moved_db)
        lock.symlink_to(outside_lock)
        db.symlink_to(outside_db)

    module.prepare(state, os.getuid(), os.getgid(), between_stages=swap)

    assert {p: _attrs(p) for p in outside_before} == outside_before
    assert _attrs(moved_lock)[:2] == (lock_ino, 0o640)  # the checked inodes got the change
    assert _attrs(moved_db)[:2] == (db_ino, 0o600)


@posix
def test_a_group_writable_parent_is_refused(tmp_path: Path) -> None:
    os.chmod(tmp_path, 0o770)
    state = tmp_path / "spirrow-verimend"
    assert _run_script(state).returncode == 1
    assert not state.exists()


@posix
def test_a_symlink_in_an_ancestor_is_refused(tmp_path: Path) -> None:
    """Gate round 1: STATE_DIR given through an intermediate symlink to another tree."""
    os.chmod(tmp_path, 0o700)
    victim = tmp_path / "victim"
    (victim / "ssh").mkdir(parents=True, mode=0o755)
    os.chmod(victim, 0o755)
    attacker = tmp_path / "attacker"
    attacker.mkdir(mode=0o700)
    (attacker / "link").symlink_to(victim)
    before = _attrs(victim / "ssh")

    assert _run_script(attacker / "link" / "ssh").returncode == 1

    assert _attrs(victim / "ssh") == before
    assert not (victim / "ssh" / "verimend.lock").exists()


@posix
@pytest.mark.parametrize("mode", [0o777, 0o1777])
def test_a_writable_ancestor_is_refused(tmp_path: Path, mode: int) -> None:
    """Non-sticky writable ancestor above the parent: refused. The parent itself: refused even if sticky."""
    os.chmod(tmp_path, 0o700)
    if mode == 0o777:
        open_dir = tmp_path / "open"
        open_dir.mkdir()
        os.chmod(open_dir, mode)
        (open_dir / "sub").mkdir(mode=0o700)
        state = open_dir / "sub" / "spirrow-verimend"
    else:
        parent = tmp_path / "sticky"
        parent.mkdir()
        os.chmod(parent, mode)
        state = parent / "spirrow-verimend"
    assert _run_script(state).returncode == 1
    assert not state.exists()


@posix
def test_a_sticky_writable_ancestor_above_the_parent_is_accepted(tmp_path: Path) -> None:
    """Gate round 2 advisory: an explicit sticky, world-writable ancestor (like /tmp), not the host's own /tmp.

    Above the parent, sticky + writable is allowed: nobody else can swap the entry
    below it, and that entry's owner is checked next.
    """
    os.chmod(tmp_path, 0o700)
    sticky = tmp_path / "sticky"
    sticky.mkdir()
    os.chmod(sticky, 0o1777)
    (sticky / "sub").mkdir(mode=0o700)
    state = sticky / "sub" / "spirrow-verimend"
    result = _run_script(state)
    assert result.returncode == 0, result.stderr
    assert stat.S_IMODE(os.stat(state).st_mode) == 0o710
    assert stat.S_IMODE(os.stat(state / "verimend.lock").st_mode) == 0o640
