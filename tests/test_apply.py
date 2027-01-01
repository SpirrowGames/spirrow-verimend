"""M4 (b2-t-v): the fixed applier deploy/apply.py.

Design: spirrow-magickit/T-verimend-m4-b2t-deploy-target msg-2964..2981 and
T-verimend-m4-b2tv-applier msg-871..886. Every test uses real symlinks, real
records and a real SQLite database under ``tmp_path``; ``systemctl``,
``systemd-run``, ``/proc`` and ``/sys/fs/cgroup`` are injected through
``apply.Host``. ``root`` is the test user (``Host.root_uid``).
"""

from __future__ import annotations

import errno
import importlib.util
import json
import os
import posixpath
import shutil
import stat
import subprocess
import sys
from types import SimpleNamespace
from pathlib import Path

import pytest

import verimend.db.migrate  # noqa: F401 - the module, not the re-exported function
migrate = sys.modules["verimend.db.migrate"]
from verimend.ops import runlock

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "deploy" / "apply.py"
MIGRATIONS = ROOT / "src" / "verimend" / "db" / "migrations"
UNIT_SRC = ROOT / "deploy" / "systemd"

posix = pytest.mark.skipif(os.name == "nt", reason="POSIX symlinks, ownership and flock")


def _load():
    spec = importlib.util.spec_from_file_location("verimend_apply", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses look the module up by name
    spec.loader.exec_module(module)
    return module


ap = _load()

SHA_A = "a" * 40
SHA_B = "b" * 40
SHA_C = "c" * 40


# --- fixed values (no POSIX needed) ------------------------------------------


@posix  # directory descriptors (O_DIRECTORY | O_NOFOLLOW); CI runs it on Linux
def test_known_migrations_match_migrate_available() -> None:
    ok, known, errors = ap.known_migrations(str(ROOT))
    assert ok, errors
    assert known == [version for version, _ in migrate._available()]


def test_default_db_path_and_lock_derivation_are_the_fixed_values() -> None:
    env = (UNIT_SRC / "verimend.env.example").read_text(encoding="utf-8")
    assert f"VERIMEND_DB_PATH={ap.DB_PATH}" in env.splitlines()
    assert ap.LOCK_NAME == runlock.LOCK_NAME
    assert ap.LOCK_PATH == posixpath.join(posixpath.dirname(ap.DB_PATH), runlock.LOCK_NAME)
    if os.name != "nt":
        assert str(runlock.lock_path(ap.DB_PATH)) == ap.LOCK_PATH
        assert ap.derived_lock_path(ap.DB_PATH) == ap.LOCK_PATH


@pytest.mark.parametrize("unit", ap.UNITS)
def test_shipped_units_carry_the_values_check_config_expects(unit: str) -> None:
    lines = [ln.strip() for ln in (UNIT_SRC / unit).read_text(encoding="utf-8").splitlines()]
    assert f"ExecStart={ap.EXPECTED_EXEC[unit]}" in lines
    assert f"WorkingDirectory={ap.LIVE_LINK}" in lines
    assert f"EnvironmentFile={ap.ENV_FILE}" in lines
    assert f"User={ap.RUN_USER}" in lines
    assert not [ln for ln in lines if ln.startswith(("Environment=", "UnsetEnvironment", "PassEnvironment"))]


VENV = "/var/lib/spirrow-verimend-releases/b/.venv"
INTERP = "/usr/bin/python3.12"


@pytest.mark.parametrize(
    ("link", "value", "expected"),
    [
        ("bin/python", INTERP, INTERP),
        ("bin/python3", "python", "python"),
        ("lib64", "lib", "lib"),
        ("bin/python3.12", f"{VENV}/bin/python", "python"),
        ("top", f"{VENV}/name", "name"),
    ],
)
def test_classify_link_accepts(link: str, value: str, expected: str) -> None:
    assert ap.classify_link(value, link, VENV, INTERP) == expected


@pytest.mark.parametrize(
    ("link", "value"),
    [
        ("bin/python", "/usr/bin/python3"),  # resolves to INTERP, but not the same text
        ("bin/python3", "/cache/relay"),
        ("bin/tool", f"{VENV}/bin/alias/../target"),
        ("bin/tool", f"{VENV}/lib/tool"),  # another directory
        ("bin/x", f"{VENV}/bin/sub/y"),  # two components
        ("bin/x", f"{VENV}/bin/"),
        ("bin/x", f"{VENV}/bin/.."),
        ("d/link", "up/../relay"),
        ("d/up", ".."),
        ("x", ""),
    ],
)
def test_classify_link_refuses(link: str, value: str) -> None:
    with pytest.raises(ap.Refused) as exc:
        ap.classify_link(value, link, VENV, INTERP)
    assert exc.value.code == "venv_link_refused"


def test_cli_check_running_requires_phase(capsys) -> None:
    assert ap.main(["check_running"]) == 2
    assert ap.main(["recover"]) == 2
    assert ap.main(["stage", "--deploy", SHA_A, "--rollback", SHA_B]) == 2


# --- copying the venv ---------------------------------------------------------


def _uv_like(src: Path, venv_abs: str, interp: str) -> None:
    (src / "bin").mkdir(parents=True)
    (src / "lib" / "site").mkdir(parents=True)
    (src / "lib" / "site" / "mod.py").write_text("x = 1\n")
    (src / "bin" / "verimend").write_text("#!/x\n")
    os.chmod(src / "bin" / "verimend", 0o4775)  # setuid + group write: both dropped
    (src / "pyvenv.cfg").write_text("home = /usr/bin\n")
    os.symlink(interp, src / "bin" / "python")
    os.symlink("python", src / "bin" / "python3")
    os.symlink(f"{venv_abs}/bin/python", src / "bin" / "python3.12")
    os.symlink("lib", src / "lib64")


@posix
@pytest.mark.parametrize("reverse", [False, True])
def test_copy_venv_makes_new_root_inodes_in_any_order(tmp_path: Path, reverse: bool) -> None:
    interp = str(tmp_path / "interp")
    venv_abs = str(tmp_path / "venv")
    src = tmp_path / "build"
    _uv_like(src, venv_abs, interp)
    keep = os.open(src / "lib" / "site" / "mod.py", os.O_WRONLY)  # an fd the build kept
    order = (lambda xs: sorted(xs, key=lambda e: e[0] if isinstance(e, tuple) else e.name, reverse=True)) \
        if reverse else None
    ap.copy_venv(str(src), venv_abs, venv_abs, interp, os.geteuid(), order=order)

    dst = Path(venv_abs)
    assert os.readlink(dst / "bin" / "python") == interp
    assert os.readlink(dst / "bin" / "python3") == "python"
    assert os.readlink(dst / "bin" / "python3.12") == "python"
    assert ap.resolve_in_venv(venv_abs, "bin/python3.12", interp) == interp
    assert ap.resolve_in_venv(venv_abs, "lib64", interp) == "lib"
    src_inodes = {os.lstat(p).st_ino for p in src.rglob("*")}
    for p in [dst, *dst.rglob("*")]:
        st = os.lstat(p)
        assert st.st_ino not in src_inodes
        assert st.st_uid == os.geteuid()
        if not stat.S_ISLNK(st.st_mode):
            assert not st.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID), p
    assert stat.S_IMODE(os.lstat(dst / "bin" / "verimend").st_mode) == 0o755
    os.write(keep, b"tampered = True\n")  # writing through the old fd after the copy
    os.close(keep)
    assert (dst / "lib" / "site" / "mod.py").read_text() == "x = 1\n"


@posix
@pytest.mark.parametrize("reverse", [False, True])
def test_copy_venv_refuses_a_relay_link_in_any_order(tmp_path: Path, reverse: bool) -> None:
    interp = str(tmp_path / "interp")
    venv_abs = str(tmp_path / "venv")
    src = tmp_path / "build"
    (src / "bin").mkdir(parents=True)
    relay = tmp_path / "cache" / "relay"
    relay.parent.mkdir()
    os.symlink(f"{venv_abs}/bin/python", relay)
    os.symlink(interp, src / "bin" / "python")
    os.symlink(str(relay), src / "bin" / "python3")
    order = (lambda xs: list(reversed(xs))) if reverse else None
    with pytest.raises(ap.Refused) as exc:
        ap.copy_venv(str(src), venv_abs, venv_abs, interp, os.geteuid(), order=order)
    assert exc.value.code == "venv_link_refused"
    assert not os.path.lexists(venv_abs)


@posix
def test_copy_venv_refuses_alias_dotdot_even_when_both_targets_exist(tmp_path: Path) -> None:
    venv_abs = str(tmp_path / "venv")
    src = tmp_path / "build"
    (src / "bin" / "sub" / "deep").mkdir(parents=True)
    (src / "bin" / "sub" / "target").write_text("right\n")
    (src / "bin" / "target").write_text("wrong\n")
    os.symlink("sub/deep", src / "bin" / "alias")
    os.symlink(f"{venv_abs}/bin/alias/../target", src / "bin" / "tool")
    with pytest.raises(ap.Refused):
        ap.copy_venv(str(src), venv_abs, venv_abs, "/interp", os.geteuid())
    assert not os.path.lexists(venv_abs)


@posix
def test_copy_venv_refuses_an_inner_absolute_link_to_another_directory(tmp_path: Path) -> None:
    venv_abs = str(tmp_path / "venv")
    src = tmp_path / "build"
    (src / "bin" / "lib").mkdir(parents=True)
    (src / "lib").mkdir()
    (src / "lib" / "tool").write_text("right\n")
    (src / "bin" / "lib" / "tool").write_text("wrong\n")
    os.symlink(f"{venv_abs}/lib/tool", src / "bin" / "tool")
    with pytest.raises(ap.Refused):
        ap.copy_venv(str(src), venv_abs, venv_abs, "/interp", os.geteuid())


@posix
def test_copy_venv_refuses_dotdot_relative_links(tmp_path: Path) -> None:
    venv_abs = str(tmp_path / "venv")
    src = tmp_path / "build"
    (src / "d").mkdir(parents=True)
    os.symlink("..", src / "d" / "up")
    os.symlink("up/../relay", src / "d" / "link")
    with pytest.raises(ap.Refused):
        ap.copy_venv(str(src), venv_abs, venv_abs, "/interp", os.geteuid())


@posix
def test_resolver_alone_reaches_the_root_then_refuses_leaving_it(tmp_path: Path) -> None:
    root = tmp_path / "venv"
    (root / "d").mkdir(parents=True)
    (tmp_path / "relay").write_text("outside\n")
    os.symlink("..", root / "d" / "up")
    os.symlink("up/../relay", root / "d" / "link")
    assert ap.resolve_in_venv(str(root), "d/up", "/interp") == ""  # at the root: still accepted
    with pytest.raises(ap.Refused) as exc:
        ap.resolve_in_venv(str(root), "d/link", "/interp")
    assert "leaves the venv" in exc.value.detail


@posix
def test_resolver_hop_limit_and_loops(tmp_path: Path) -> None:
    root = tmp_path / "venv"
    root.mkdir()
    (root / "f").write_text("x")
    for n in range(1, 42):
        os.symlink(f"l{n + 1}" if n < 41 else "f", root / f"l{n}")
    assert ap.resolve_in_venv(str(root), "l2", "/i") == "f"  # 40 links
    with pytest.raises(ap.Refused):
        ap.resolve_in_venv(str(root), "l1", "/i")  # 41 links
    os.symlink("y", root / "x")
    os.symlink("x", root / "y")
    with pytest.raises(ap.Refused) as exc:
        ap.resolve_in_venv(str(root), "x", "/i")
    assert "loop" in exc.value.detail
    os.symlink("missing", root / "dangling")
    with pytest.raises(ap.Refused):
        ap.resolve_in_venv(str(root), "dangling", "/i")


@posix
def test_resolver_refuses_interp_in_the_middle_of_a_path(tmp_path: Path) -> None:
    root = tmp_path / "venv"
    (root / "bin").mkdir(parents=True)
    os.symlink("/interp", root / "bin" / "python")
    os.symlink("python/x", root / "bin" / "through")
    with pytest.raises(ap.Refused):
        ap.resolve_in_venv(str(root), "bin/through", "/interp")


@posix
def test_copy_venv_refuses_special_files(tmp_path: Path) -> None:
    src = tmp_path / "build"
    src.mkdir()
    os.mkfifo(src / "fifo")
    with pytest.raises(ap.Refused) as exc:
        ap.copy_venv(str(src), str(tmp_path / "venv"), str(tmp_path / "venv"), "/i", os.geteuid())
    assert exc.value.code == "venv_special_file"
    assert not os.path.lexists(tmp_path / "venv")


@posix
@pytest.mark.parametrize("where", ["walk:lib", "read:"])
def test_copy_venv_errors_propagate_and_leave_no_partial_venv(tmp_path: Path, where: str) -> None:
    src = tmp_path / "build"
    _uv_like(src, str(tmp_path / "venv"), "/i")

    def hook(step: str) -> None:
        if step.startswith(where):
            raise OSError(5, "injected I/O error")

    with pytest.raises(OSError):
        ap.copy_venv(str(src), str(tmp_path / "venv"), str(tmp_path / "venv"), "/i", os.geteuid(), hook)
    assert not os.path.lexists(tmp_path / "venv")


# --- INTERP ------------------------------------------------------------------


def _interp_host(path: str):
    return ap.Host(interp=path, root_uid=os.geteuid() if os.name != "nt" else 0)


@posix
def test_interp_a_real_root_file_passes() -> None:
    real = os.path.realpath("/usr/bin/env")
    if any(os.path.islink(p) for p in ["/usr", "/usr/bin"]) or not os.path.isfile(real):
        pytest.skip("this host's /usr/bin is not a plain directory")
    ap.check_interp(_interp_host(real))


@posix
def test_interp_that_is_a_symlink_is_refused(tmp_path: Path) -> None:
    candidates = [p for p in ("/usr/bin/python3", "/usr/bin/sh", "/usr/bin/awk") if os.path.islink(p)]
    if not candidates:
        pytest.skip("no symlink under /usr/bin")
    with pytest.raises(ap.Refused) as exc:
        ap.check_interp(_interp_host(candidates[0]))
    assert "symlink" in exc.value.detail


@posix
def test_interp_under_a_symlinked_or_writable_ancestor_is_refused(tmp_path: Path) -> None:
    if os.path.islink("/bin"):
        with pytest.raises(ap.Refused):
            ap.check_interp(_interp_host("/bin/env"))
    f = tmp_path / "python"
    f.write_text("")
    os.chmod(tmp_path, 0o777)
    with pytest.raises(ap.Refused):  # /tmp (1777) or tmp_path (0777) is writable by others
        ap.check_interp(_interp_host(str(f)))
    with pytest.raises(ap.Refused):
        ap.check_interp(_interp_host("relative/python"))


# --- a whole host under tmp ---------------------------------------------------


class FakeHost:
    """State behind the injected ``systemctl`` / ``systemd-run`` / ``runuser`` / ``/proc``."""

    def __init__(self, tmp: Path) -> None:
        self.tmp = tmp
        self.releases = tmp / "releases"
        self.releases.mkdir()
        self.live = tmp / "opt-verimend"
        self.unit_dir = tmp / "systemd"
        self.unit_dir.mkdir()
        self.state = tmp / "state"
        self.state.mkdir()
        self.db = self.state / "verimend.sqlite3"
        self.lock = self.state / "verimend.lock"
        self.lock.write_text("")
        self.env = tmp / "verimend.env"
        self.env.write_text(f"# comment\nVERIMEND_DB_PATH={self.db}\nVERIMEND_PORT=8118\n")
        self.proc = tmp / "proc"
        self.proc.mkdir()
        self.cgroup = tmp / "cgroup"
        (self.cgroup / "system.slice").mkdir(parents=True)
        (self.cgroup / "cgroup.controllers").write_text("cpu memory\n")
        self.cache = tmp / "cache"
        self.cache.mkdir()
        self.calls: list[list[str]] = []
        self.pid = 0  # the API's MainPID; 0 = not running
        self.started = 0
        self.api_db = str(self.db)
        self.props: dict[str, dict[str, str]] = {}
        self.build = None  # callable(slot_dir, argv) -> returncode
        self.load_state = "not-found"
        self.restart_rc = 0
        self.health_ok = True
        self.runuser_answer: str | None = None  # set: runuser prints this instead of running
        self.fsyncs: list[tuple[str, str | None]] = []  # (dir, phase)
        self.fsync_fail = 0  # > 0: fail the live link dir's next fsyncs
        for unit in ap.UNITS:
            shutil.copy(UNIT_SRC / unit, self.unit_dir / unit)
        migrate.migrate(self.db)
        self.host = ap.Host(
            releases=str(self.releases), live_link=str(self.live), interp=str(tmp / "interp"),
            uv="/usr/bin/uv", build_cache=str(self.cache), unit_dir=str(self.unit_dir),
            env_file=str(self.env), db_path=str(self.db), lock_path=str(self.lock),
            snapshot_dir=str(self.state / "snapshots"), proc=str(self.proc), cgroup=str(self.cgroup),
            root_uid=os.geteuid(), build_uid=os.geteuid, run=self.run, health=lambda: self.health_ok,
            health_wait_s=0.0, sleep=lambda s: None, fsync_dir=self._fsync_dir,
        )

    def _fsync_dir(self, path: str) -> None:
        try:
            phase = ap.read_record(self.host)
        except ap.Refused:
            phase = None
        self.fsyncs.append((path, phase["phase"] if phase else None))
        if self.fsync_fail and path == os.path.dirname(str(self.live)):
            self.fsync_fail -= 1
            raise OSError(errno.EIO, "injected fsync failure")
        ap._fsync_dir(path)

    # -- slots --
    def make_slot(self, slot: str, sha: str, *, migrations: list[str] | None = None) -> Path:
        d = self.releases / slot
        if d.exists():
            shutil.rmtree(d)
        (d / ".git").mkdir(parents=True)
        (d / ".git" / "HEAD").write_text(sha + "\n")
        (d / "deploy" / "systemd").mkdir(parents=True)
        for unit in ap.UNITS:
            shutil.copy(UNIT_SRC / unit, d / "deploy" / "systemd" / unit)
        mdir = d / ap.MIGRATIONS_REL
        mdir.mkdir(parents=True)
        for name in migrations if migrations is not None else sorted(p.name for p in MIGRATIONS.glob("*.sql")):
            (mdir / name).write_text("-- x\n")
        return d

    def link(self, slot: str) -> None:
        ap.point_live_link(self.host, slot)

    def start_api(self, slot: str | None = None) -> None:
        """The API (re)starts in the slot the live symlink points to (or ``slot``)."""
        self.started += 1
        self.pid = 4000 + self.started
        pdir = self.proc / str(self.pid)
        pdir.mkdir()
        target = str(self.releases / slot) if slot else os.path.realpath(self.live)
        os.symlink(target, pdir / "cwd")
        (pdir / "environ").write_bytes(b"HOME=/x\0VERIMEND_DB_PATH=" + self.api_db.encode() + b"\0")
        (pdir / "status").write_text("Name:\tverimend\nUid:\t999\t999\t999\t999\n")

    def stop_api(self) -> None:
        self.pid = 0

    def record(self) -> dict | None:
        return ap.read_record(self.host)

    def put(self, **rec) -> None:
        base = {"phase": "settled", "from_slot": None, "from_sha": None, "to_slot": "a", "to_sha": SHA_A,
                "request_id": None, "by": "init"}
        base.update(rec)
        ap.write_record(self.host, base)

    # -- the injected commands --
    def show(self, unit: str) -> dict[str, str]:
        link = str(self.live)
        argv = ap.EXPECTED_EXEC[unit].replace(ap.LIVE_LINK, link)
        props = {
            "FragmentPath": str(self.unit_dir / unit), "DropInPaths": "", "UnsetEnvironment": "",
            "PassEnvironment": "", "Environment": "LANG=C.UTF-8",
            "EnvironmentFiles": f"{self.env} (ignore_errors=no)",
            "ExecStart": "{ path=%s ; argv[]=%s ; ignore_errors=no ; start_time=[n/a] ; stop_time=[n/a] ; "
                         "pid=0 ; code=(null) ; status=0/0 }" % (argv.split(" ")[0], argv),
            "WorkingDirectory": link, "User": "verimend",
        }
        props.update(self.props.get(unit, {}))
        return props

    def run(self, argv: list[str], **kw) -> subprocess.CompletedProcess:
        self.calls.append(list(argv))
        ok = lambda out="": subprocess.CompletedProcess(argv, 0, out, "")  # noqa: E731
        if argv[:2] == ["systemctl", "show"]:
            unit = argv[2]
            if argv[3:] == ["-p", "MainPID", "--value"]:
                return ok(f"{self.pid}\n")
            if argv[3:] == ["-p", "LoadState", "--value"]:
                return ok(self.load_state + "\n")
            props = self.show(unit)
            names = argv[4::2]
            return ok("".join(f"{n}={props[n]}\n" for n in names))
        if argv[:2] == ["systemctl", "restart"]:
            if self.restart_rc:
                return subprocess.CompletedProcess(argv, self.restart_rc, "", "failed")
            self.start_api()
            return ok()
        if argv[0] == "systemd-run":
            unit = next(a for a in argv if a.startswith("--unit=")).split("=", 1)[1]
            wd = next(a for a in argv if a.startswith("WorkingDirectory=")).split("=", 1)[1]
            rc = self.build(Path(wd), unit) if self.build else 0
            return subprocess.CompletedProcess(argv, rc, "", "" if rc == 0 else "build broke")
        if argv[0] == "runuser":
            if self.runuser_answer is not None:
                return subprocess.CompletedProcess(argv, 0, self.runuser_answer, "")
            return ap._run([sys.executable, *argv[5:]], **kw)
        return subprocess.run(argv, capture_output=True, text=True, check=False, **kw)


@pytest.fixture
def fh(tmp_path: Path) -> FakeHost:
    if os.name == "nt":
        pytest.skip("POSIX symlinks, ownership and flock")
    old = os.umask(0o022)
    h = FakeHost(tmp_path)
    yield h
    os.umask(old)


def _settled_on_a(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.start_api()
    ap.init(fh.host)


def _staged_b(fh: FakeHost, sha: str = SHA_B) -> None:
    fh.make_slot("b", sha)
    ap._write_json_atomic(fh.host.staged_json, {"slot": "b", "sha": sha})


def _switched_to_b(fh: FakeHost, request_id: str = "req-1") -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    ap.switch(fh.host, SHA_B, request_id)


def _snapshot(fh: FakeHost) -> tuple[dict | None, str]:
    return fh.record(), os.readlink(fh.live)


# --- check_config --------------------------------------------------------------


def test_check_config_passes_on_the_fixed_configuration(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    assert ap.check_config(fh.host) == {"ok": True, "live_slot": "a"}


@pytest.mark.parametrize(
    ("unit", "prop", "value"),
    [
        (ap.RUN_UNIT, "UnsetEnvironment", "VERIMEND_DB_PATH"),
        (ap.RUN_UNIT, "DropInPaths", "/etc/systemd/system/spirrow-verimend.service.d/x.conf"),
        (ap.API_UNIT, "PassEnvironment", "VERIMEND_DB_PATH"),
        (ap.RUN_UNIT, "Environment", "VERIMEND_DB_PATH=/tmp/other.sqlite3"),
        (ap.API_UNIT, "FragmentPath", "/usr/lib/systemd/system/spirrow-verimend-api.service"),
        (ap.API_UNIT, "EnvironmentFiles", "/etc/other.env (ignore_errors=no)"),
        (ap.RUN_UNIT, "ExecStart", "{ path=/x ; argv[]=/x run ; ignore_errors=no }"),
        (ap.RUN_UNIT, "WorkingDirectory", "/srv"),
        (ap.API_UNIT, "User", "root"),
    ],
)
def test_check_config_refuses_an_unknown_unit_setting(fh: FakeHost, unit: str, prop: str, value: str) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.props[unit] = {prop: value}
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code == "unit_mismatch"


def test_check_config_refuses_installed_unit_differing_from_live(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    (fh.unit_dir / ap.RUN_UNIT).write_text("[Service]\nUnsetEnvironment=VERIMEND_DB_PATH\n")
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code == "unit_mismatch"


@pytest.mark.parametrize(
    "env",
    ["VERIMEND_DB_PATH=/tmp/x.sqlite3\n", "", "VERIMEND_DB_PATH={db}\nVERIMEND_DB_PATH={db}\n"],
)
def test_check_config_refuses_a_db_path_other_than_one_fixed_line(fh: FakeHost, env: str) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.env.write_text(env.format(db=fh.db))
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code == "env_db_path"


def test_check_config_refuses_a_lock_path_that_differs(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.host.lock_path = str(fh.tmp / "elsewhere.lock")
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code == "lock_path"


# --- init ------------------------------------------------------------------------


def test_init_writes_the_first_settled_record(fh: FakeHost) -> None:
    _settled_on_a(fh)
    assert fh.record() == {"phase": "settled", "from_slot": None, "from_sha": None, "to_slot": "a",
                           "to_sha": SHA_A, "request_id": None, "by": "init"}
    assert stat.S_IMODE(os.stat(fh.host.switch_json).st_mode) == 0o644
    # the record init wrote is what the next deploy's start checks read
    assert ap.check_running(fh.host, "settled")["slot"] == "a"
    assert ap.standby_slot(fh.host) == "b"


def test_init_refuses_when_a_record_exists(fh: FakeHost) -> None:
    _settled_on_a(fh)
    before = Path(fh.host.switch_json).read_bytes()
    with pytest.raises(ap.Refused) as exc:
        ap.init(fh.host)
    assert exc.value.code == "record_exists"
    assert Path(fh.host.switch_json).read_bytes() == before


def test_init_refuses_when_the_api_runs_elsewhere(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.make_slot("b", SHA_B)
    fh.link("a")
    fh.start_api("b")
    with pytest.raises(ap.Refused) as exc:
        ap.init(fh.host)
    assert exc.value.code == "api_cwd_mismatch"
    assert fh.record() is None


def test_init_refuses_when_schema_differs(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A, migrations=["0001_crawl_run_and_fact.sql"])
    fh.link("a")
    fh.start_api()
    with pytest.raises(ap.Refused) as exc:
        ap.init(fh.host)
    assert exc.value.code == "schema_mismatch"
    assert fh.record() is None


def test_init_and_recover_refuse_while_the_run_lock_is_held(fh: FakeHost) -> None:
    import fcntl

    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.start_api()
    held = os.open(fh.lock, os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        with pytest.raises(ap.Refused) as exc:
            ap.init(fh.host)
        assert exc.value.code == "lock_busy"
    finally:
        os.close(held)


# --- check_running ------------------------------------------------------------------


def test_check_running_phase_must_match_the_record(fh: FakeHost) -> None:
    _switched_to_b(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.check_running(fh.host, "settled")
    assert exc.value.code == "phase_mismatch"
    fh.start_api()  # the runner's restart: the API now runs in b
    assert ap.check_running(fh.host, "switched")["slot"] == "b"


def test_check_running_refuses_cwd_db_path_and_missing_pid(fh: FakeHost) -> None:
    _settled_on_a(fh)
    fh.make_slot("b", SHA_B)
    fh.start_api("b")  # the API runs in the standby slot
    with pytest.raises(ap.Refused) as exc:
        ap.check_running(fh.host, "settled")
    assert exc.value.code == "api_cwd_mismatch"
    fh.api_db = "/tmp/other.sqlite3"
    fh.start_api()
    with pytest.raises(ap.Refused) as exc:
        ap.check_running(fh.host, "settled")
    assert exc.value.code == "api_db_path"
    fh.stop_api()
    with pytest.raises(ap.Refused) as exc:
        ap.check_running(fh.host, "settled")
    assert exc.value.code == "api_not_running"


def test_check_running_refuses_a_head_other_than_to_sha(fh: FakeHost) -> None:
    _settled_on_a(fh)
    (fh.releases / "a" / ".git" / "HEAD").write_text(SHA_C + "\n")
    with pytest.raises(ap.Refused) as exc:
        ap.check_running(fh.host, "settled")
    assert exc.value.code == "head_mismatch"


@pytest.mark.parametrize("content", ["ref: refs/heads/main\n", "abc\n", SHA_A + "\n" + SHA_B + "\n"])
def test_read_head_refuses_anything_but_one_detached_sha(fh: FakeHost, content: str) -> None:
    fh.make_slot("a", SHA_A)
    (fh.releases / "a" / ".git" / "HEAD").write_text(content)
    with pytest.raises(ap.Refused):
        ap.read_head(fh.host, "a")


# --- inspect ----------------------------------------------------------------------


def test_inspect_reports_applied_known_and_units(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    r = ap.inspect(fh.host, live=False)
    assert r["slot"] == "b" and r["check_ok"] and r["units_match"] and r["staged_sha"] == SHA_B
    assert r["applied"] == r["known"] == [v for v, _ in migrate._available()]
    assert ap.inspect(fh.host, live=True)["slot"] == "a"


@pytest.mark.parametrize(
    "migrations",
    [None, [], ["0001_ok.sql", "1_bad.sql"], ["0001_a.sql", "0001_b.sql"], ["0001_Upper.sql"]],
    ids=["missing", "empty", "bad-name", "duplicate", "upper"],
)
def test_inspect_check_ok_is_false_on_a_bad_migration_listing(fh: FakeHost, migrations) -> None:
    _settled_on_a(fh)
    d = fh.make_slot("b", SHA_B, migrations=migrations or [])
    if migrations is None:
        shutil.rmtree(d / ap.MIGRATIONS_REL)
    assert not ap.inspect(fh.host, live=False)["check_ok"]


def test_inspect_check_ok_is_false_on_an_empty_schema_migration(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    with migrate.connection(fh.db) as conn:
        conn.execute("DELETE FROM schema_migration")
    assert not ap.inspect(fh.host, live=False)["check_ok"]


def test_inspect_flags_standby_units_differing_from_installed(fh: FakeHost) -> None:
    _settled_on_a(fh)
    d = fh.make_slot("b", SHA_B)
    (d / "deploy" / "systemd" / ap.RUN_UNIT).write_text("[Service]\nExecStart=/new\n")
    r = ap.inspect(fh.host, live=False)
    assert not r["units_match"] and r["units_differ"] == [ap.RUN_UNIT]


# --- switch / settle ----------------------------------------------------------------


def test_switch_then_settle_writes_only_the_phase(fh: FakeHost) -> None:
    _switched_to_b(fh)
    rec = fh.record()
    assert rec == {"phase": "switched", "from_slot": "a", "from_sha": SHA_A, "to_slot": "b", "to_sha": SHA_B,
                   "request_id": "req-1", "by": "runner"}
    assert os.readlink(fh.live) == str(fh.releases / "b")
    fh.start_api()
    fh.calls.clear()
    ap.settle(fh.host, SHA_B, "req-1")
    assert fh.calls == []  # no restart, no check: not one command
    assert fh.record() == {**rec, "phase": "settled"}
    # the settled record passes the next deploy's start checks
    assert ap.check_running(fh.host, "settled")["slot"] == "b"
    assert ap.standby_slot(fh.host) == "a"


@pytest.mark.parametrize(("sha", "rid"), [(SHA_C, "req-1"), (SHA_B, "req-2")])
def test_settle_refuses_another_request_or_sha(fh: FakeHost, sha: str, rid: str) -> None:
    _switched_to_b(fh)
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.settle(fh.host, sha, rid)
    assert exc.value.code == "settle_mismatch"
    assert _snapshot(fh) == before


def test_switch_refuses_without_a_matching_stage_mark(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.switch(fh.host, SHA_C, "req-1")
    assert exc.value.code == "stage_mismatch"
    os.unlink(fh.host.staged_json)
    with pytest.raises(ap.Refused):
        ap.switch(fh.host, SHA_B, "req-1")
    assert _snapshot(fh) == before


@pytest.mark.parametrize("step", ["switching", "linked"])
def test_stage_refuses_after_an_interrupted_switch(fh: FakeHost, step: str) -> None:
    _settled_on_a(fh)
    _staged_b(fh)

    def crash(s: str) -> None:
        if s == step:
            raise KeyboardInterrupt

    fh.host.hook = crash
    with pytest.raises(KeyboardInterrupt):
        ap.switch(fh.host, SHA_B, "req-1")
    assert fh.record()["phase"] == "switching"
    with pytest.raises(ap.Refused) as exc:
        ap.standby_slot(fh.host)
    assert exc.value.code == "not_settled"


def test_stage_refuses_without_record_or_when_record_and_link_differ(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.make_slot("b", SHA_B)
    fh.link("a")
    with pytest.raises(ap.Refused) as exc:
        ap.standby_slot(fh.host)
    assert exc.value.code == "no_record"
    fh.put(to_slot="b", to_sha=SHA_B)
    with pytest.raises(ap.Refused) as exc:
        ap.standby_slot(fh.host)
    assert exc.value.code == "record_link_mismatch"


# --- recover ------------------------------------------------------------------------


def _switching_before_link(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    fh.host.hook = lambda s: (_ for _ in ()).throw(KeyboardInterrupt) if s == "switching" else None
    with pytest.raises(KeyboardInterrupt):
        ap.switch(fh.host, SHA_B, "req-1")
    fh.host.hook = lambda s: None


def _switching_after_link(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    fh.host.hook = lambda s: (_ for _ in ()).throw(KeyboardInterrupt) if s == "linked" else None
    with pytest.raises(KeyboardInterrupt):
        ap.switch(fh.host, SHA_B, "req-1")
    fh.host.hook = lambda s: None


def _assert_next_deploy_starts(fh: FakeHost) -> None:
    assert ap.check_running(fh.host, "settled")
    ap.standby_slot(fh.host)


def test_recover_switching_before_link_to_live_refuses_revert_settles_a(fh: FakeHost) -> None:
    _switching_before_link(fh)
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "to-live")
    assert exc.value.code == "use_revert"
    assert _snapshot(fh) == before
    ap.recover(fh.host, "revert")
    assert fh.record() == {"phase": "settled", "from_slot": "b", "from_sha": SHA_B, "to_slot": "a",
                           "to_sha": SHA_A, "request_id": None, "by": "recover"}
    assert os.readlink(fh.live) == str(fh.releases / "a")
    _assert_next_deploy_starts(fh)


def test_recover_switching_after_link_to_live_settles_b_keeping_fields(fh: FakeHost) -> None:
    _switching_after_link(fh)
    rec = fh.record()
    ap.recover(fh.host, "to-live")
    assert fh.record() == {**rec, "phase": "settled"}  # by: runner and request_id kept
    assert os.readlink(fh.live) == str(fh.releases / "b")
    _assert_next_deploy_starts(fh)


def test_recover_switching_after_link_revert_returns_to_a(fh: FakeHost) -> None:
    _switching_after_link(fh)
    ap.recover(fh.host, "revert")
    assert fh.record()["to_slot"] == "a" and fh.record()["phase"] == "settled"
    assert os.readlink(fh.live) == str(fh.releases / "a")
    _assert_next_deploy_starts(fh)


def test_recover_to_live_from_switched_by_runner(fh: FakeHost) -> None:
    _switched_to_b(fh)
    rec = fh.record()
    ap.recover(fh.host, "to-live")
    assert fh.record() == {**rec, "phase": "settled"}
    _assert_next_deploy_starts(fh)


def test_recover_to_live_from_switched_by_recover(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.make_slot("b", SHA_B)
    fh.link("a")
    fh.put(phase="switched", from_slot="b", from_sha=SHA_B, to_slot="a", to_sha=SHA_A, by="recover")
    rec = fh.record()
    ap.recover(fh.host, "to-live")
    assert fh.record() == {**rec, "phase": "settled"}  # by: recover kept


def test_recover_to_live_refuses_a_head_other_than_to_sha(fh: FakeHost) -> None:
    _switched_to_b(fh)
    (fh.releases / "b" / ".git" / "HEAD").write_text(SHA_C + "\n")
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "to-live")
    assert exc.value.code == "head_mismatch"
    assert _snapshot(fh) == before


def test_recover_revert_refuses_before_changing_anything(fh: FakeHost) -> None:
    _switched_to_b(fh)
    before = _snapshot(fh)
    (fh.releases / "a" / ".git" / "HEAD").write_text(SHA_C + "\n")  # from_slot HEAD != from_sha
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "revert")
    assert exc.value.code == "head_mismatch"
    (fh.releases / "a" / ".git" / "HEAD").write_text(SHA_A + "\n")
    (fh.releases / "a" / ap.MIGRATIONS_REL / "0099_new.sql").write_text("")  # schema differs
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "revert")
    assert exc.value.code == "schema_mismatch"
    (fh.releases / "a" / ap.MIGRATIONS_REL / "0099_new.sql").unlink()
    (fh.releases / "a" / "deploy" / "systemd" / ap.API_UNIT).write_text("[Service]\n")  # only a's unit differs
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "revert")
    assert exc.value.code == "unit_mismatch"
    shutil.copy(UNIT_SRC / ap.API_UNIT, fh.releases / "a" / "deploy" / "systemd" / ap.API_UNIT)
    fh.props[ap.RUN_UNIT] = {"UnsetEnvironment": "VERIMEND_DB_PATH"}  # check_config fails
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "revert")
    assert exc.value.code == "unit_mismatch"
    assert _snapshot(fh) == before


def test_recover_revert_works_with_the_api_stopped(fh: FakeHost) -> None:
    _switched_to_b(fh)
    fh.stop_api()  # b never came up: no MainPID
    ap.recover(fh.host, "revert")
    assert fh.record()["phase"] == "settled" and fh.record()["to_slot"] == "a"
    assert ["systemctl", "restart", ap.API_UNIT] in fh.calls


@pytest.mark.parametrize("failure", ["restart", "health", "db_path"])
def test_recover_revert_failure_after_the_change_keeps_switched(fh: FakeHost, failure: str) -> None:
    _switched_to_b(fh)
    if failure == "restart":
        fh.restart_rc = 1
    elif failure == "health":
        fh.health_ok = False
    else:
        fh.api_db = "/tmp/other.sqlite3"
    with pytest.raises(ap.Refused):
        ap.recover(fh.host, "revert")
    rec = fh.record()
    assert rec["phase"] == "switched" and rec["to_slot"] == "a" and rec["by"] == "recover"
    assert os.readlink(fh.live) == str(fh.releases / "a")
    with pytest.raises(ap.Refused) as exc:
        ap.standby_slot(fh.host)
    assert exc.value.code == "not_settled"


def test_recover_revert_refuses_a_schema_changed_during_restart(fh: FakeHost) -> None:
    _switched_to_b(fh)
    real_run = fh.run

    def run(argv, **kw):
        if argv[:2] == ["systemctl", "restart"]:
            with migrate.connection(fh.db) as conn:
                conn.execute("INSERT INTO schema_migration VALUES ('0099_x', 'now')")
        return real_run(argv, **kw)

    fh.host.run = run
    with pytest.raises(ap.Refused):
        ap.recover(fh.host, "revert")
    assert fh.record()["phase"] == "switched"


def test_recover_revert_interrupted_after_recording_resumes_to_a(fh: FakeHost) -> None:
    _switched_to_b(fh)
    fh.host.hook = lambda s: (_ for _ in ()).throw(KeyboardInterrupt) if s == "revert_recorded" else None
    with pytest.raises(KeyboardInterrupt):
        ap.recover(fh.host, "revert")
    fh.host.hook = lambda s: None
    rec = fh.record()
    assert rec == {"phase": "switching", "from_slot": "b", "from_sha": SHA_B, "to_slot": "a", "to_sha": SHA_A,
                   "request_id": None, "by": "recover"}
    assert os.readlink(fh.live) == str(fh.releases / "b")
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "to-live")
    assert exc.value.code == "use_revert"
    assert _snapshot(fh) == before
    ap.recover(fh.host, "revert")  # continues to a; does not turn back to b
    assert fh.record() == {**rec, "phase": "settled"}
    assert os.readlink(fh.live) == str(fh.releases / "a")
    _assert_next_deploy_starts(fh)


@pytest.mark.parametrize("mode", ["to-live", "revert"])
def test_recover_revert_interrupted_after_link_settles_a(fh: FakeHost, mode: str) -> None:
    _switched_to_b(fh)
    fh.host.hook = lambda s: (_ for _ in ()).throw(KeyboardInterrupt) if s == "revert_linked" else None
    with pytest.raises(KeyboardInterrupt):
        ap.recover(fh.host, "revert")
    fh.host.hook = lambda s: None
    assert os.readlink(fh.live) == str(fh.releases / "a")
    ap.recover(fh.host, mode)
    assert fh.record()["phase"] == "settled" and fh.record()["to_slot"] == "a"
    assert fh.record()["to_sha"] == SHA_A
    _assert_next_deploy_starts(fh)


def test_recover_revert_of_a_recover_record_refuses_a_changed_head(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_C)  # a's HEAD is no longer to_sha
    fh.make_slot("b", SHA_B)
    fh.link("b")
    fh.put(phase="switching", from_slot="b", from_sha=SHA_B, to_slot="a", to_sha=SHA_A, by="recover")
    fh.start_api()
    before = _snapshot(fh)
    with pytest.raises(ap.Refused) as exc:
        ap.recover(fh.host, "revert")
    assert exc.value.code == "head_mismatch"
    assert _snapshot(fh) == before


def test_recover_refuses_a_settled_record(fh: FakeHost) -> None:
    _settled_on_a(fh)
    before = _snapshot(fh)
    for mode in ("to-live", "revert"):
        with pytest.raises(ap.Refused) as exc:
            ap.recover(fh.host, mode)
        assert exc.value.code == "already_settled"
    assert _snapshot(fh) == before


# --- snapshot -----------------------------------------------------------------------


def test_snapshot_backs_up_as_the_run_user(fh: FakeHost) -> None:
    fh.host.interp = sys.executable
    r = ap.snapshot(fh.host)
    call = fh.calls[-1]
    assert call[:4] == ["runuser", "-u", "verimend", "--"]
    with migrate.connection(r["path"]) as conn:
        assert {row[0] for row in conn.execute("SELECT version FROM schema_migration")} == \
            {v for v, _ in migrate._available()}


# --- stage, with a real git origin and an injected build ---------------------------


def _git(*args: str, cwd: Path | None = None) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x"}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def _origin(fh: FakeHost) -> tuple[str, str]:
    """A bare origin with two commits on main; returns (first sha, head sha)."""
    work = fh.tmp / "work"
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    (work / ".gitignore").write_text(".venv/\n")
    shutil.copytree(MIGRATIONS, work / ap.MIGRATIONS_REL)
    shutil.copytree(UNIT_SRC, work / "deploy" / "systemd")
    _git("add", "-A", cwd=work)
    _git("commit", "-q", "-m", "one", cwd=work)
    first = _git("rev-parse", "HEAD", cwd=work)
    (work / "README").write_text("two\n")
    _git("add", "-A", cwd=work)
    _git("commit", "-q", "-m", "two", cwd=work)
    head = _git("rev-parse", "HEAD", cwd=work)
    _git("clone", "-q", "--bare", str(work), str(fh.tmp / "origin.git"))
    fh.host.repo_url = str(fh.tmp / "origin.git")
    return first, head


def _uv_build(fh: FakeHost):
    def build(slot_dir: Path, unit: str) -> int:
        venv = slot_dir / ".venv"
        _uv_like_into(venv, str(venv), fh.host.interp)
        return 0
    return build


def _uv_like_into(venv: Path, venv_abs: str, interp: str) -> None:
    (venv / "bin").mkdir()
    (venv / "lib").mkdir()
    (venv / "lib" / "m.py").write_text("x = 1\n")
    (venv / "bin" / "verimend").write_text("#!x\n")
    os.symlink(interp, venv / "bin" / "python")
    os.symlink("python", venv / "bin" / "python3")
    os.symlink(f"{venv_abs}/bin/python", venv / "bin" / "python3.12")
    os.symlink("lib", venv / "lib64")


@pytest.fixture
def staged(fh: FakeHost, monkeypatch):
    """A settled record on a, an origin, and a working fake build."""
    _settled_on_a(fh)
    first, head = _origin(fh)
    monkeypatch.setattr(ap, "check_interp", lambda host: None)
    monkeypatch.setattr(ap, "check_cli", lambda host, slot_dir: None)  # the fake build has no CLI
    fh.build = _uv_build(fh)
    return fh, first, head


def test_stage_deploy_builds_copies_and_marks(staged) -> None:
    fh, _, head = staged
    r = ap.stage(fh.host, head, "deploy")
    assert r == {"ok": True, "slot": "b", "sha": head, "mode": "deploy"}
    b = fh.releases / "b"
    assert ap.read_head(fh.host, "b") == head
    assert ap._read_staged(fh.host, "b") == head
    assert not (b / ".venv.build").exists()
    assert os.readlink(b / ".venv" / "bin" / "python3.12") == "python"
    run = next(c for c in fh.calls if c[0] == "systemd-run")
    for arg in ("--wait", "--collect", "--slice=system.slice", "User=verimend-build", "NoNewPrivileges=yes",
                "ProtectSystem=strict", "UV_LINK_MODE=copy", "UV_PYTHON_DOWNLOADS=never"):
        assert arg in run
    assert run[run.index("--") + 1:] == ["/usr/bin/uv", "sync", "--locked", "--no-dev", "--python", fh.host.interp]
    # the work-tree check itself leaves .git/index alone (--no-optional-locks)
    index = b / ".git" / "index"
    st = os.stat(index)
    ap._git_status_clean(fh.host, str(b))
    assert (os.stat(index).st_mtime_ns, os.stat(index).st_ino) == (st.st_mtime_ns, st.st_ino)
    # and the standby passes the switch-time inspection
    insp = ap.inspect(fh.host, live=False)
    assert insp["check_ok"] and insp["units_match"] and insp["staged_sha"] == head


def test_stage_deploy_refuses_a_sha_other_than_main_head(staged) -> None:
    fh, first, _ = staged
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, first, "deploy")
    assert exc.value.code == "not_main_head"


def test_stage_rollback_takes_an_ancestor_and_refuses_others(staged) -> None:
    fh, first, _ = staged
    assert ap.stage(fh.host, first, "rollback")["sha"] == first
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, SHA_C, "rollback")
    assert exc.value.code == "not_main_ancestor"


def test_stage_removes_the_old_mark_first(staged) -> None:
    fh, _, head = staged
    ap.stage(fh.host, head, "deploy")
    fh.build = lambda slot_dir, unit: 1
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "build_failed"
    assert not os.path.exists(fh.host.staged_json)


def test_stage_build_end_needs_exit_zero_no_cgroup_and_no_process(staged) -> None:
    fh, _, head = staged
    good = _uv_build(fh)

    def leaves_cgroup(slot_dir: Path, unit: str) -> int:
        good(slot_dir, unit)
        (fh.cgroup / "system.slice" / unit).mkdir()
        return 0

    fh.build = leaves_cgroup
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "build_not_ended"

    def leaves_process(slot_dir: Path, unit: str) -> int:
        good(slot_dir, unit)
        p = fh.proc / "7777"
        p.mkdir()
        (p / "status").write_text(f"Name:\tpip\nUid:\t{os.geteuid()}\t{os.geteuid()}\t{os.geteuid()}\t{os.geteuid()}\n")
        return 0

    fh.build = leaves_process
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "build_not_ended"
    assert not os.path.exists(fh.host.staged_json)


def test_stage_refuses_a_build_unit_name_that_exists(staged) -> None:
    fh, _, head = staged
    fh.load_state = "loaded"
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "build_unit_exists"
    assert not [c for c in fh.calls if c[0] == "systemd-run"]


def test_stage_requires_cgroup_v2(staged) -> None:
    fh, _, head = staged
    (fh.cgroup / "cgroup.controllers").unlink()
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "cgroup_v2_required"


def test_stage_succeeds_when_the_build_swallowed_its_write_error(staged) -> None:
    """ProtectSystem refuses the write; a build that ignores EROFS and exits 0 changed nothing."""
    fh, _, head = staged
    good = _uv_build(fh)

    def build(slot_dir: Path, unit: str) -> int:
        good(slot_dir, unit)
        try:  # what ProtectSystem=strict answers a write into the source tree
            raise OSError(errno.EROFS, os.strerror(errno.EROFS), str(slot_dir / "README"))
        except OSError:
            pass  # the build swallows it and exits 0; the tree is unchanged
        return 0

    fh.build = build
    assert ap.stage(fh.host, head, "deploy")["ok"]


@pytest.mark.parametrize("change", ["untracked", "mode", "git_writable"])
def test_stage_fails_when_the_build_changed_the_tree(staged, change: str) -> None:
    fh, _, head = staged
    good = _uv_build(fh)

    def build(slot_dir: Path, unit: str) -> int:
        good(slot_dir, unit)
        if change == "untracked":
            (slot_dir / "build-artifact").write_text("x")
        elif change == "mode":
            os.chmod(slot_dir / "README", 0o600)
        else:
            os.chmod(slot_dir / ".git" / "config", 0o666)
        return 0

    fh.build = build
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "source_tree_changed"
    assert not os.path.exists(fh.host.staged_json)


def test_stage_fails_on_a_venv_link_outside(staged) -> None:
    fh, _, head = staged
    good = _uv_build(fh)

    def build(slot_dir: Path, unit: str) -> int:
        good(slot_dir, unit)
        os.symlink(str(fh.cache / "relay"), slot_dir / ".venv" / "bin" / "tool")
        return 0

    fh.build = build
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "venv_link_refused"
    assert not os.path.exists(fh.host.staged_json)
    assert not os.path.lexists(fh.releases / "b" / ".venv")


def test_first_deploy_from_the_init_record_reaches_settled(staged) -> None:
    fh, _, head = staged
    ap.check_config(fh.host)
    ap.check_running(fh.host, "settled")
    ap.stage(fh.host, head, "deploy")
    insp = ap.inspect(fh.host, live=False)
    assert insp["applied"] == insp["known"] and insp["units_match"]
    ap.switch(fh.host, head, "req-9")
    fh.start_api()  # the runner's single restart
    assert ap.check_running(fh.host, "switched")["slot"] == "b"
    assert ap.inspect(fh.host, live=True)["applied"] == insp["applied"]
    ap.settle(fh.host, head, "req-9")
    _assert_next_deploy_starts(fh)


def test_cli_prints_one_json_object(fh: FakeHost, capsys) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    assert ap.main(["check_running", "--phase", "settled"], host=fh.host) == 1
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": False, "error": "no_record", "detail": fh.host.switch_json}
    assert ap.main(["check_config"], host=fh.host) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "live_slot": "a"}


# --- PR-gate round 1 (#51) ----------------------------------------------------------


def test_build_gets_a_fresh_private_cache_and_home_removed_after(staged) -> None:
    fh, first, head = staged
    seen: list[tuple[str, list[str]]] = []
    good = _uv_build(fh)

    def build(slot_dir: Path, unit: str) -> int:
        run = next(c for c in reversed(fh.calls) if c[0] == "systemd-run")
        env = dict(a.split("=", 1) for a in run if a.startswith(("UV_CACHE_DIR=", "HOME=")))
        rw = next(a for a in run if a.startswith("ReadWritePaths=")).split("=", 1)[1].split(" ")
        scratch = env["HOME"]
        assert os.path.dirname(scratch) == str(fh.cache) and scratch != str(fh.cache)
        assert env["UV_CACHE_DIR"] == f"{scratch}/cache"
        assert rw == [str(slot_dir / ".venv"), scratch]
        assert stat.S_IMODE(os.lstat(scratch).st_mode) == 0o700
        assert os.listdir(scratch) == []  # nothing an earlier build left
        (Path(scratch) / "planted").write_text("persist me")
        seen.append((scratch, rw))
        return good(slot_dir, unit)

    fh.build = build
    ap.stage(fh.host, head, "deploy")
    fh.build = lambda slot_dir, unit: (build(slot_dir, unit), 1)[1]
    with pytest.raises(ap.Refused):
        ap.stage(fh.host, first, "rollback")
    assert len(seen) == 2 and seen[0][0] != seen[1][0]
    assert os.listdir(fh.cache) == []  # removed after a pass and after a failure


def test_build_refuses_a_cache_base_others_can_write(staged) -> None:
    fh, _, head = staged
    os.chmod(fh.cache, 0o777)
    with pytest.raises(ap.Refused) as exc:
        ap.stage(fh.host, head, "deploy")
    assert exc.value.code == "build_cache_untrusted"
    assert not [c for c in fh.calls if c[0] == "systemd-run"]


@pytest.mark.parametrize("where", ["deploy", "deploy/systemd"])
def test_units_match_does_not_follow_a_release_directory_symlink(fh: FakeHost, where: str) -> None:
    _settled_on_a(fh)
    d = fh.make_slot("b", SHA_B)
    shutil.rmtree(d / where)
    if where == "deploy":
        (fh.tmp / "fake-deploy").mkdir()
        os.symlink(str(fh.unit_dir), fh.tmp / "fake-deploy" / "systemd")
        os.symlink(str(fh.tmp / "fake-deploy"), d / "deploy")
    else:
        os.symlink(str(fh.unit_dir), d / "deploy" / "systemd")
    r = ap.inspect(fh.host, live=False)
    assert not r["units_match"] and r["units_differ"] == list(ap.UNITS)


@pytest.mark.parametrize("where", ["src", "src/verimend/db/migrations"])
def test_known_migrations_does_not_follow_a_release_directory_symlink(fh: FakeHost, where: str) -> None:
    _settled_on_a(fh)
    d = fh.make_slot("b", SHA_B)
    outside = fh.tmp / "outside"
    shutil.copytree(d / where, outside)
    shutil.rmtree(d / where)
    os.symlink(str(outside), d / where)
    ok, known, errors = ap.known_migrations(str(d))
    assert not ok and known == [] and errors
    assert not ap.inspect(fh.host, live=False)["check_ok"]


@pytest.mark.parametrize("kind", ["directory", "dangling", "symlink-to-file"])
def test_known_migrations_requires_regular_files(fh: FakeHost, kind: str) -> None:
    _settled_on_a(fh)
    names = sorted(p.name for p in MIGRATIONS.glob("*.sql"))
    d = fh.make_slot("b", SHA_B, migrations=names[:-1])
    entry = d / ap.MIGRATIONS_REL / names[-1]
    if kind == "directory":
        entry.mkdir()
    elif kind == "dangling":
        os.symlink("missing.sql", entry)
    else:
        (fh.tmp / "real.sql").write_text("-- x\n")
        os.symlink(str(fh.tmp / "real.sql"), entry)
    ok, known, errors = ap.known_migrations(str(d))
    assert not ok and any("not regular files" in e for e in errors)
    r = ap.inspect(fh.host, live=False)
    assert not r["check_ok"]


def test_applied_migrations_runs_as_the_run_user_and_root_never_opens_the_db(fh: FakeHost, monkeypatch) -> None:
    _settled_on_a(fh)
    _staged_b(fh)

    def no_root_sqlite(*a, **k):
        raise AssertionError("root opened the database")

    monkeypatch.setattr(ap.sqlite3, "connect", no_root_sqlite)
    fh.calls.clear()
    r = ap.inspect(fh.host, live=False)
    assert r["check_ok"] and r["applied"] == [v for v, _ in migrate._available()]
    call = next(c for c in fh.calls if c[0] == "runuser")
    assert call[:6] == ["runuser", "-u", "verimend", "--", fh.host.interp, "-I"]
    assert call[-4] == fh.host.db_path


@pytest.mark.parametrize(
    "answer",
    ["not json", '{"0001_a": 1}', '[1, 2]', '["../../etc"]', '["0001_a", "0001_a"]', "[]"],
    ids=["text", "object", "ints", "bad-version", "duplicate", "empty"],
)
def test_applied_migrations_validates_the_run_users_answer(fh: FakeHost, answer: str) -> None:
    fh.runuser_answer = answer
    ok, versions, errors = ap.applied_migrations(fh.host)
    assert not ok and versions == [] and errors


def test_inspect_live_follows_the_symlink_during_switching(fh: FakeHost) -> None:
    _switching_before_link(fh)
    rec = fh.record()
    assert rec["phase"] == "switching" and rec["to_slot"] == "b"
    assert os.readlink(fh.live) == str(fh.releases / "a")
    assert ap.inspect(fh.host, live=True)["slot"] == "a"
    assert ap.inspect(fh.host, live=False)["slot"] == "b"


@pytest.mark.parametrize(
    "env",
    [
        "export VERIMEND_DB_PATH={db}\n",
        " VERIMEND_DB_PATH={db}\n",
        'VERIMEND_DB_PATH="{db}"\n',
        "VERIMEND_DB_PATH = {db}\n",
        "VERIMEND_X=a \\\nVERIMEND_DB_PATH={db}\n",  # the continuation eats the DB line
        "VERIMEND_DB_PATH={db}\nVERIMEND_X='a\nb'\n",
        "VERIMEND_DB_PATH={db}\n# a comment \\\n",
    ],
    ids=["export", "indent", "quoted", "spaces", "continuation", "multiline-quote", "comment-backslash"],
)
def test_check_config_refuses_env_lines_systemd_reads_differently(fh: FakeHost, env: str) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.env.write_text(env.format(db=fh.db))
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code in ("env_grammar", "env_db_path")


def test_check_config_accepts_the_shipped_env_example(fh: FakeHost) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    text = (UNIT_SRC / "verimend.env.example").read_text(encoding="utf-8")
    fh.env.write_text(text.replace(ap.DB_PATH, str(fh.db)))
    assert ap.check_config(fh.host)["ok"]


def test_short_writes_are_completed(fh: FakeHost, monkeypatch) -> None:
    real_write = os.write
    monkeypatch.setattr(ap.os, "write", lambda fd, data: real_write(fd, bytes(data[:3])))
    rec = {"phase": "settled", "from_slot": None, "from_sha": None, "to_slot": "a", "to_sha": SHA_A,
           "request_id": "r" * 50, "by": "init"}
    ap.write_record(fh.host, rec)
    assert fh.record() == rec
    src = fh.tmp / "big"
    src.write_bytes(os.urandom(70000))
    ap._copy_file(str(src), str(fh.tmp / "copy"), 0o644, lambda step: None)
    assert (fh.tmp / "copy").read_bytes() == src.read_bytes()


def test_a_write_that_writes_nothing_raises(monkeypatch) -> None:
    monkeypatch.setattr(ap.os, "write", lambda fd, data: 0)
    with pytest.raises(OSError):
        ap._write_all(1, b"x")


def test_switch_fsyncs_the_live_link_directory_before_writing_switched(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    fh.fsyncs.clear()
    ap.switch(fh.host, SHA_B, "req-1")
    link_dir = os.path.dirname(str(fh.live))
    assert (link_dir, "switching") in fh.fsyncs  # after the link, before `switched`
    assert fh.record()["phase"] == "switched"


def test_recover_revert_fsyncs_the_live_link_directory_before_writing_switched(fh: FakeHost) -> None:
    _switched_to_b(fh)
    fh.start_api()
    fh.fsyncs.clear()
    ap.recover(fh.host, "revert")
    assert (os.path.dirname(str(fh.live)), "switching") in fh.fsyncs


@pytest.mark.parametrize("value", ["file/", "file/.", "./file", "bin//file"])
def test_classify_link_refuses_dot_and_empty_components(value: str) -> None:
    with pytest.raises(ap.Refused):
        ap.classify_link(value, "x", VENV, INTERP)


@posix
@pytest.mark.parametrize(("link", "value"), [("a", "file/"), ("b", "file/."), ("c", "python/.")])
def test_resolver_refuses_what_the_kernel_would_not_resolve(tmp_path: Path, link: str, value: str) -> None:
    root = tmp_path / "venv"
    root.mkdir()
    (root / "file").write_text("x")
    os.symlink("/interp", root / "python")
    os.symlink(value, root / link)
    with pytest.raises(ap.Refused):
        ap.resolve_in_venv(str(root), link, "/interp")


@pytest.mark.parametrize("mode", ["to-live", "revert"])
def test_recover_refuses_while_the_run_lock_is_held(fh: FakeHost, mode: str) -> None:
    import fcntl

    _switched_to_b(fh)  # a valid start for both modes
    fh.start_api()
    before = _snapshot(fh)
    started = fh.started
    held = os.open(fh.lock, os.O_RDWR)
    fcntl.flock(held, fcntl.LOCK_EX)
    try:
        with pytest.raises(ap.Refused) as exc:
            ap.recover(fh.host, mode)
        assert exc.value.code == "lock_busy"
    finally:
        os.close(held)
    assert _snapshot(fh) == before
    assert fh.started == started
    assert not [c for c in fh.calls if c[:2] == ["systemctl", "restart"]]
    assert ap.recover(fh.host, mode)["ok"]  # the same start passes once the lock is free


# --- PR-gate round 2 (#51) ----------------------------------------------------------


def test_recover_to_live_syncs_a_link_whose_switch_fsync_failed(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    fh.fsync_fail = 1
    with pytest.raises(OSError):
        ap.switch(fh.host, SHA_B, "req-1")
    assert fh.record()["phase"] == "switching" and os.readlink(fh.live) == str(fh.releases / "b")
    fh.fsyncs.clear()
    fh.start_api()
    ap.recover(fh.host, "to-live")
    assert (os.path.dirname(str(fh.live)), "switching") in fh.fsyncs  # before the promotion
    assert fh.record()["phase"] == "settled"


def test_recover_to_live_does_not_promote_when_the_sync_fails(fh: FakeHost) -> None:
    _settled_on_a(fh)
    _staged_b(fh)
    fh.fsync_fail = 2  # the switch's fsync and recover's
    with pytest.raises(OSError):
        ap.switch(fh.host, SHA_B, "req-1")
    with pytest.raises(OSError):
        ap.recover(fh.host, "to-live")
    assert fh.record()["phase"] == "switching"


def test_resumed_revert_syncs_a_link_that_already_points_at_the_destination(fh: FakeHost) -> None:
    _switched_to_b(fh)
    fh.start_api()
    fh.fsync_fail = 1  # the first revert renames the link to a, then its fsync fails
    with pytest.raises(OSError):
        ap.recover(fh.host, "revert")
    rec = fh.record()
    assert rec["phase"] == "switching" and rec["by"] == "recover" and rec["to_slot"] == "a"
    assert os.readlink(fh.live) == str(fh.releases / "a")
    fh.fsyncs.clear()
    ap.recover(fh.host, "revert")  # link == dest: no rename, still a sync
    assert (os.path.dirname(str(fh.live)), "switching") in fh.fsyncs
    assert fh.record()["phase"] == "settled" and fh.record()["to_slot"] == "a"


@pytest.mark.parametrize(
    "env",
    [
        "OTHER=value VERIMEND_DB_PATH={db}\n",
        "OTHER=value\u0085VERIMEND_DB_PATH={db}\n",
        "OTHER=value\x0bVERIMEND_DB_PATH={db}\n",
        "OTHER=value\x0cVERIMEND_DB_PATH={db}\n",
        "OTHER=value\rVERIMEND_DB_PATH={db}\n",
        "VERIMEND_DB_PATH={db}\r\n",
        "# café\nVERIMEND_DB_PATH={db}\n",
    ],
    ids=["u2028", "nel", "vt", "ff", "cr", "crlf", "non-ascii-comment"],
)
def test_check_config_refuses_line_breaks_systemd_does_not_share(fh: FakeHost, env: str) -> None:
    fh.make_slot("a", SHA_A)
    fh.link("a")
    fh.env.write_bytes(env.format(db=fh.db).encode("utf-8"))
    with pytest.raises(ap.Refused) as exc:
        ap.check_config(fh.host)
    assert exc.value.code == "env_grammar"


def test_bounded_run_kills_a_child_that_prints_too_much() -> None:
    cp = ap._run([sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"], limit=1 << 20)
    assert cp.returncode == 125 and cp.stdout == ""
    cp = ap._run([sys.executable, "-c", "print('[]')"], limit=1 << 20)
    assert cp.returncode == 0 and cp.stdout.strip() == "[]"
    cp = ap._run([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'\\xff')"], limit=10)
    assert cp.returncode == 125


@pytest.mark.parametrize("case", ["many-rows", "long-value", "blob", "nul-suffix", "huge-value"])
def test_applied_migrations_helper_bounds_what_it_reads(fh: FakeHost, case: str, monkeypatch) -> None:
    # One row of headroom over the shipped migrations, so a single extra row stays in bounds
    # (its own check must fire, not the row cap) and "many-rows" still goes over.
    max_rows = len(list(MIGRATIONS.glob("*.sql"))) + 1
    monkeypatch.setattr(ap, "_APPLIED_MAX_ROWS", max_rows)
    with migrate.connection(fh.db) as conn:
        if case == "many-rows":
            for n in range(10):
                conn.execute("INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                             (f"{9000 + n}_extra", "2026-01-01T00:00:00Z"))
        elif case == "long-value":
            conn.execute("INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                         ("9999_" + "x" * 5000, "2026-01-01T00:00:00Z"))
        elif case == "nul-suffix":  # length()/substr() stop at the NUL: "0001_x\0y" would read as "0001_x"
            v = conn.execute("SELECT version FROM schema_migration ORDER BY version LIMIT 1").fetchone()[0]
            conn.execute("UPDATE schema_migration SET version = ? WHERE version = ?", (v + "\x00unexpected", v))
        elif case == "huge-value":  # over SQLITE_LIMIT_LENGTH: SQLite refuses to load it
            conn.execute("INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                         ("9999_" + "x" * (ap._APPLIED_SQL_LIMIT + 1), "2026-01-01T00:00:00Z"))
        else:
            conn.execute("INSERT INTO schema_migration (version, applied_at) VALUES (?, ?)",
                         (b"\x00" * 10, "2026-01-01T00:00:00Z"))
    ok, versions, errors = ap.applied_migrations(fh.host)
    assert not ok and versions == [] and errors
    if case == "huge-value":
        assert "too big" in errors[0]
    call = next(c for c in fh.calls if c[0] == "runuser")
    assert call[-3:] == [str(max_rows), str(ap._APPLIED_MAX_LEN), str(ap._APPLIED_SQL_LIMIT)]


# --- the stage-time CLI check (rev 39 section 4) ------------------------------------------------


OLD_MAIN = '''
import argparse
def main():
    parser = argparse.ArgumentParser(prog="verimend")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve")
    sub.add_parser("migrate")
    run_parser = sub.add_parser("run", help="one crawl_run")
    run_parser.add_argument("--precision-gate", action="store_true")
    sub.add_parser("patrol")
    args = parser.parse_args()
    return 0
'''
NEW_MAIN = '''
import argparse
def main():
    parser = argparse.ArgumentParser(prog="verimend")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("serve")
    sub.add_parser("migrate")
    sub.add_parser("patrol")
    args = parser.parse_args()
    return 0
'''


PYPROJECT = '[project]\nname = "spirrow-verimend"\n\n[project.scripts]\nverimend = "verimend.__main__:main"\n'


def _slot(tmp_path: Path, source: str | None, pyproject: str = PYPROJECT) -> Path:
    slot = tmp_path / "b"
    (slot / "src" / "verimend").mkdir(parents=True)
    (slot / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    if source is not None:
        (slot / "src" / "verimend" / "__main__.py").write_text(source, encoding="utf-8")
    return slot


def _no_exec(*argv, **kw):
    raise AssertionError(f"check_cli executed {argv!r}")


_HOST = SimpleNamespace(run=_no_exec)


def test_check_cli_refuses_a_checkout_without_run(tmp_path: Path) -> None:
    slot = _slot(tmp_path, NEW_MAIN)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_lacks_subcommand"
    assert "`run`" in exc.value.detail and "activation" in exc.value.detail


def test_check_cli_is_not_fooled_by_option_choices(tmp_path: Path) -> None:
    """`run` as an option value, a help string or a default is not a subcommand."""
    source = NEW_MAIN.replace(
        '    sub.add_parser("patrol")\n',
        '    p = sub.add_parser("patrol", help="not run")\n'
        '    p.add_argument("--mode", choices=["run", "observe"], default="run")\n'
        '    parser.add_argument("--then", choices=("run",))\n',
    )
    slot = _slot(tmp_path, source)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_lacks_subcommand"
    assert sorted(k for k in ap.cli_contract(ap.ast.parse(source)) if k) == ["migrate", "patrol", "serve"]


def test_check_cli_refuses_a_run_without_the_unit_flag(tmp_path: Path) -> None:
    """The unit runs `verimend run --precision-gate`; a `run` without that flag is refused."""
    source = OLD_MAIN.replace('    run_parser.add_argument("--precision-gate", action="store_true")\n', "")
    assert source != OLD_MAIN
    slot = _slot(tmp_path, source)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_lacks_subcommand"
    assert "--precision-gate" in exc.value.detail
    # the flag on another parser does not count either
    moved = source.replace('    sub.add_parser("patrol")\n',
                           '    p = sub.add_parser("patrol")\n    p.add_argument("--precision-gate")\n')
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(_slot(tmp_path / "moved", moved)))
    assert exc.value.code == "cli_lacks_subcommand"


_NESTED = NEW_MAIN.replace(
    '    sub.add_parser("patrol")\n',
    '    patrol = sub.add_parser("patrol")\n'
    '    actions = patrol.add_subparsers(dest="action")\n'
    '    actions.add_parser("run").add_argument("--precision-gate")\n',
)
_UNUSED = NEW_MAIN + (
    "def legacy():\n"
    "    p = argparse.ArgumentParser()\n"
    "    s = p.add_subparsers()\n"
    "    r = s.add_parser(\"run\")\n"
    "    r.add_argument(\"--precision-gate\")\n"
)
_IN_BLOCK = NEW_MAIN.replace(
    '    sub.add_parser("patrol")\n',
    '    sub.add_parser("patrol")\n    if False:\n        r = sub.add_parser("run")\n        r.add_argument("--precision-gate")\n',
)
_REBOUND = OLD_MAIN.replace('    sub.add_parser("patrol")\n', '    sub = parser\n    sub.add_parser("patrol")\n')
_NOT_MAIN = OLD_MAIN.replace("def main():", "def build():")
_PARSED_FIRST = NEW_MAIN.replace("    args = parser.parse_args()\n", "") .replace(
    '    sub.add_parser("patrol")\n',
    '    sub.add_parser("patrol")\n    args = parser.parse_args()\n'
    '    run_parser = sub.add_parser("run")\n    run_parser.add_argument("--precision-gate", action="store_true")\n',
)
_NEVER_PARSED = OLD_MAIN.replace("    args = parser.parse_args()\n", "")


@pytest.mark.parametrize("source", [_NESTED, _UNUSED, _IN_BLOCK, _REBOUND, _NOT_MAIN, _PARSED_FIRST, _NEVER_PARSED],
                         ids=["nested", "unused-function", "inside-a-block", "rebound", "no-main",
                              "parsed-before-run", "never-parsed"])
def test_check_cli_refuses_nested_or_unused_registrations(tmp_path: Path, source: str) -> None:
    """Only direct registrations on `main`'s own parser count; any other parser-building layout refuses."""
    slot = _slot(tmp_path, source)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_check_failed"


def test_check_cli_reads_the_real_layout_of_develop(tmp_path: Path) -> None:
    """The layout recognised is the one `verimend.__main__` has, multi-line calls and options included."""
    source = OLD_MAIN.replace(
        '    run_parser = sub.add_parser("run", help="one crawl_run")\n',
        '    run_parser = sub.add_parser(\n        "run",\n        help="one crawl_run",\n    )\n'
        '    run_parser.add_argument(\n        "--repo", action="append", default=None,\n    )\n',
    ) + 'if __name__ == "__main__":\n    raise SystemExit(main())\n'
    assert ap.cli_contract(ap.ast.parse(source))["run"] == {"--precision-gate": ("store_true", False),
                                                            "--repo": ("append", False)}
    assert ap.check_cli(_HOST, str(_slot(tmp_path, source))) is None


@pytest.mark.parametrize("pyproject", [
    PYPROJECT.replace("verimend.__main__:main", "verimend.patrol.cli:main"),
    PYPROJECT.replace("verimend = ", "other = "),
    '[project]\nname = "x"\n',
    "not = [toml",
], ids=["other-module", "no-verimend-script", "no-scripts", "unparsable"])
def test_check_cli_refuses_another_console_script(tmp_path: Path, pyproject: str) -> None:
    """The legacy __main__.py counts only while the staged pyproject.toml still maps `verimend` to it."""
    slot = _slot(tmp_path, OLD_MAIN, pyproject)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_check_failed"


def test_the_entry_point_of_this_checkout_is_the_one_checked() -> None:
    root = Path(__file__).resolve().parents[1]
    text = (root / "pyproject.toml").read_text(encoding="utf-8")
    assert ap.tomllib.loads(text)["project"]["scripts"]["verimend"] == ap.CLI_SCRIPT


_FLAG = '    run_parser.add_argument("--precision-gate", action="store_true")\n'


@pytest.mark.parametrize("source", [
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("--precision-gate")\n'),
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("--precision-gate", action="store")\n'),
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("--precision-gate", action=ACTION)\n'),
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("--repo", required=True)\n' + _FLAG),
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("--repo", required=flag)\n' + _FLAG),
    OLD_MAIN.replace(_FLAG, '    run_parser.add_argument("target")\n' + _FLAG),
    OLD_MAIN.replace(_FLAG, _FLAG + '    parser.add_argument("--config", required=True)\n'),
], ids=["needs-a-value", "store", "non-literal-action", "required-repo", "non-literal-required",
        "positional", "required-root-option"])
def test_check_cli_refuses_a_flag_the_unit_cannot_pass(tmp_path: Path, source: str) -> None:
    """`run --precision-gate` must parse: the flag takes no value and nothing else on the path is mandatory."""
    slot = _slot(tmp_path, source)
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_lacks_subcommand"


def test_check_cli_accepts_optional_extras(tmp_path: Path) -> None:
    source = OLD_MAIN.replace(_FLAG, _FLAG + '    run_parser.add_argument("target", nargs="?")\n'
                              '    run_parser.add_argument("--repo", required=False)\n')
    assert ap.check_cli(_HOST, str(_slot(tmp_path, source))) is None
@pytest.mark.parametrize("case", ["missing", "syntax", "no-subcommands", "directory"])
def test_check_cli_refuses_when_the_check_itself_fails(tmp_path: Path, case: str) -> None:
    if case == "missing":
        slot = _slot(tmp_path, None)
    elif case == "syntax":
        slot = _slot(tmp_path, OLD_MAIN + "\ndef broken(:\n")
    elif case == "no-subcommands":
        slot = _slot(tmp_path, "import argparse\nargparse.ArgumentParser().parse_args()\n")
    else:
        slot = _slot(tmp_path, None)
        (slot / "src" / "verimend" / "__main__.py").mkdir()
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_check_failed"


@posix
@pytest.mark.parametrize("link", ["file", "dir"])
def test_check_cli_refuses_a_symlinked_cli_source(tmp_path: Path, link: str) -> None:
    """A symlink inside the checkout is not followed out of it, even to a CLI that has `run`."""
    outside = tmp_path / "outside" / "verimend"
    outside.mkdir(parents=True)
    (outside / "__main__.py").write_text(OLD_MAIN, encoding="utf-8")
    slot = tmp_path / "b"
    (slot / "src").mkdir(parents=True)
    (slot / "pyproject.toml").write_text(PYPROJECT, encoding="utf-8")
    if link == "dir":
        (slot / "src" / "verimend").symlink_to(outside)
    else:
        (slot / "src" / "verimend").mkdir()
        (slot / "src" / "verimend" / "__main__.py").symlink_to(outside / "__main__.py")
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_check_failed"


def test_check_cli_executes_nothing_from_the_checkout(tmp_path: Path, monkeypatch) -> None:
    """Module-level code in the checkout's CLI never runs, and no process is started."""
    marker = tmp_path / "executed"
    source = f"open({str(marker)!r}, 'w').close()\nraise SystemExit(7)\n" + OLD_MAIN
    slot = _slot(tmp_path, source)
    monkeypatch.setattr(ap.subprocess, "run", _no_exec)
    monkeypatch.setattr(ap.subprocess, "Popen", _no_exec)
    with pytest.raises(ap.Refused) as exc:  # module-level code is outside the known layout
        ap.check_cli(_HOST, str(slot))
    assert exc.value.code == "cli_check_failed"
    inside = OLD_MAIN.replace("def main():\n", f"def main():\n    open({str(marker)!r}, 'w').close()\n")
    assert ap.check_cli(_HOST, str(_slot(tmp_path / "inside", inside))) is None
    assert not marker.exists()
    assert not (slot / ".venv").exists()


def test_check_cli_passes_a_checkout_that_still_has_run(tmp_path: Path) -> None:
    slot = _slot(tmp_path, OLD_MAIN)
    assert ap.check_cli(_HOST, str(slot)) is None


def test_the_cli_of_this_checkout_is_refused() -> None:
    """This revision's own CLI source, found from this test file's location, has no `run`."""
    root = Path(__file__).resolve().parents[1]
    source = (root / "src" / "verimend" / "__main__.py").read_text(encoding="utf-8")
    assert "run" not in ap.cli_contract(ap.ast.parse(source))
    with pytest.raises(ap.Refused) as exc:
        ap.check_cli(_HOST, str(root))
    assert exc.value.code == "cli_lacks_subcommand"


def test_stage_refuses_a_checkout_without_run_and_leaves_no_mark(staged, monkeypatch) -> None:
    fh, _, head = staged

    def refuse(host, slot_dir):
        raise ap.Refused("cli_lacks_subcommand", "no run")

    monkeypatch.setattr(ap, "check_cli", refuse)
    with pytest.raises(ap.Refused):
        ap.stage(fh.host, head, "deploy")
    assert ap._read_staged(fh.host, "b") is None
