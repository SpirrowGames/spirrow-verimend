"""The fixed applier: the only code root runs to deploy Verimend.

A person installs this file at ``/usr/local/libexec/spirrow-verimend/apply``
(root, 0755) and nothing replaces it during a deploy: the two release slots it
switches between are never run as root. Standard library only; run it as

    sudo /usr/bin/python3 -I /usr/local/libexec/spirrow-verimend/apply <command> ...

Design: spirrow-magickit/T-verimend-m4-b2t-deploy-target msg-2964..2981 and
spirrow-verimend/T-verimend-m4-b2tv-applier msg-871..885. The applier reports
facts as one JSON object on stdout; the Magickit deploy runner makes every
decision. Exit 0 = ``"ok": true``; exit 1 = refused or failed (``"ok": false``
with ``error`` and ``detail``); exit 2 = usage.

README sections named here come with PR #53 (merged after this file).

Layout (constants below; README "Layout"):

- ``/var/lib/spirrow-verimend-releases/{a,b}`` -- two root-owned release slots
- ``/opt/spirrow-verimend`` -- a symlink to the live slot
- ``/var/lib/spirrow-verimend-releases/switch.json`` -- the switch record
- ``/var/lib/spirrow-verimend-releases/staged.json`` -- the stage-complete mark

Record ``{phase, from_slot, from_sha, to_slot, to_sha, request_id, by}``;
``to_slot``/``to_sha`` by phase: ``switching`` the target (the symlink may not
point there yet); ``switched`` where the symlink points, API unverified;
``settled`` the verified slot/sha the API runs. ``by``: runner|recover|init.
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import secrets
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import time
import tomllib
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

try:  # POSIX only; the module stays importable on a development host
    import fcntl
    import pwd
except ImportError:  # pragma: no cover - Windows development host
    fcntl = None  # type: ignore[assignment]
    pwd = None  # type: ignore[assignment]

# --- fixed values ------------------------------------------------------------

RELEASES = "/var/lib/spirrow-verimend-releases"
LIVE_LINK = "/opt/spirrow-verimend"
SLOTS = ("a", "b")
REPO_URL = "https://github.com/SpirrowGames/spirrow-verimend.git"

# The interpreter the build uses and the only place a venv link may point
# outside the venv. Set it on install to the host's real interpreter file: a
# regular file (not a symlink) whose every ancestor is a real directory owned
# by root and not writable by others (README "Install the applier").
INTERP = "/usr/bin/python3.12"
UV = "/usr/local/bin/uv"
BUILD_USER = "verimend-build"
# Per-build scratch base; create it root-owned 0755 (stage checks).
BUILD_CACHE = "/var/cache/spirrow-verimend-build"

API_UNIT = "spirrow-verimend-api.service"
RUN_UNIT = "spirrow-verimend.service"
UNITS = (API_UNIT, RUN_UNIT)
UNIT_DIR = "/etc/systemd/system"
ENV_FILE = "/etc/spirrow-verimend/verimend.env"
DB_PATH = "/var/lib/spirrow-verimend/verimend.sqlite3"
LOCK_NAME = "verimend.lock"  # src/verimend/ops/runlock.py LOCK_NAME
LOCK_PATH = "/var/lib/spirrow-verimend/verimend.lock"
SNAPSHOT_DIR = "/var/lib/spirrow-verimend/snapshots"
RUN_USER = "verimend"
HEALTH_URL = "http://127.0.0.1:8118/health"

EXPECTED_EXEC = {
    API_UNIT: f"{LIVE_LINK}/.venv/bin/verimend serve",
    RUN_UNIT: f"{LIVE_LINK}/.venv/bin/verimend run --precision-gate",
}

# The stage-time CLI check (rev 39 section 4, T-verimend-simple-llm-patrol): the
# subcommand RUN_UNIT starts must exist in the CLI of the checkout being staged.
# The check reads the checkout's CLI source and executes nothing from it.
CLI_SOURCE_DIR = "src/verimend"
CLI_SOURCE_NAME = "__main__.py"

MIGRATIONS_REL = "src/verimend/db/migrations"
MIGRATION_RE = re.compile(r"^\d{4}_[a-z0-9_]+\.sql$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
MAX_HOPS = 40
PHASES = ("switching", "switched", "settled")


class Refused(Exception):
    """A check failed. Nothing after the check was changed."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


# --- the host: every path and every outside call, injectable for tests -------


def _run(argv: list[str], limit: int | None = None, **kw) -> subprocess.CompletedProcess:
    """Run ``argv``; with ``limit``, an untrusted child: stderr dropped, the
    child killed once stdout passes ``limit``, over-long or non-ASCII -> exit 125.
    Pinned by tests/test_apply.py::test_bounded_run_kills_a_child_that_prints_too_much.
    """
    if limit is None:
        return subprocess.run(argv, capture_output=True, text=True, check=False, **kw)
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, **kw) as proc:
        chunks, size = [], 0
        while chunk := proc.stdout.read1(1 << 16):
            chunks.append(chunk)
            size += len(chunk)
            if size > limit:
                proc.kill()
                proc.wait()
                return subprocess.CompletedProcess(argv, 125, "", f"output over {limit} bytes")
        rc = proc.wait()
    try:
        out = b"".join(chunks).decode("ascii")
    except UnicodeDecodeError:
        return subprocess.CompletedProcess(argv, 125, "", "output is not ASCII")
    return subprocess.CompletedProcess(argv, rc, out, "")


def _health(url: str = HEALTH_URL, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed localhost URL
            return resp.status == 200
    except OSError:
        return False


def _build_uid() -> int:
    return pwd.getpwnam(BUILD_USER).pw_uid


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` to ``fd`` or raise; a short write is retried."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError(5, "write wrote nothing")
        view = view[n:]


def _fsync_dir(path: str) -> None:
    dfd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(dfd)
    finally:
        os.close(dfd)


@dataclass
class Host:
    releases: str = RELEASES
    live_link: str = LIVE_LINK
    repo_url: str = REPO_URL
    interp: str = INTERP
    uv: str = UV
    build_cache: str = BUILD_CACHE
    unit_dir: str = UNIT_DIR
    env_file: str = ENV_FILE
    db_path: str = DB_PATH
    lock_path: str = LOCK_PATH
    snapshot_dir: str = SNAPSHOT_DIR
    proc: str = "/proc"
    cgroup: str = "/sys/fs/cgroup"
    root_uid: int = 0
    build_uid: Callable[[], int] = _build_uid
    run: Callable[..., subprocess.CompletedProcess] = _run
    health: Callable[[], bool] = _health
    health_wait_s: float = 30.0
    sleep: Callable[[float], None] = time.sleep
    # Test hooks: called with a step name; raising there simulates a crash.
    hook: Callable[[str], None] = lambda step: None
    fsync_dir: Callable[[str], None] = _fsync_dir

    @property
    def switch_json(self) -> str:
        return os.path.join(self.releases, "switch.json")

    @property
    def staged_json(self) -> str:
        return os.path.join(self.releases, "staged.json")

    def slot_path(self, slot: str) -> str:
        return os.path.join(self.releases, slot)


# --- small helpers -----------------------------------------------------------


def _other(slot: str) -> str:
    return SLOTS[1] if slot == SLOTS[0] else SLOTS[0]


def _write_json_atomic(path: str, obj: dict) -> None:
    """Write ``obj`` to ``path`` as root 0644: a tmp file, fsync, then rename."""
    tmp = f"{path}.tmp.{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o644)
    try:
        os.fchmod(fd, 0o644)
        _write_all(fd, (json.dumps(obj, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    _fsync_dir(os.path.dirname(path))


_RECORD_KEYS = {"phase", "from_slot", "from_sha", "to_slot", "to_sha", "request_id", "by"}


def read_record(host: Host) -> dict | None:
    """The switch record, or ``None`` when there is none. Malformed -> Refused."""
    try:
        with open(host.switch_json, encoding="utf-8") as fh:
            rec = json.load(fh)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise Refused("record_unreadable", str(exc)) from exc
    if not isinstance(rec, dict) or set(rec) != _RECORD_KEYS:
        raise Refused("record_malformed", f"keys {sorted(rec) if isinstance(rec, dict) else rec!r}")
    if rec["phase"] not in PHASES or rec["by"] not in ("runner", "recover", "init"):
        raise Refused("record_malformed", f"phase {rec['phase']!r} by {rec['by']!r}")
    if rec["to_slot"] not in SLOTS or not isinstance(rec["to_sha"], str) or not SHA_RE.match(rec["to_sha"]):
        raise Refused("record_malformed", "to_slot / to_sha")
    if rec["from_slot"] is not None and rec["from_slot"] not in SLOTS:
        raise Refused("record_malformed", "from_slot")
    if rec["from_sha"] is not None and not (isinstance(rec["from_sha"], str) and SHA_RE.match(rec["from_sha"])):
        raise Refused("record_malformed", "from_sha")
    return rec


def write_record(host: Host, rec: dict) -> None:
    assert set(rec) == _RECORD_KEYS, rec
    _write_json_atomic(host.switch_json, rec)


def live_slot(host: Host) -> str:
    """The slot the live symlink points to. Anything else -> Refused."""
    try:
        target = os.readlink(host.live_link)
    except OSError as exc:
        raise Refused("live_link_invalid", f"{host.live_link}: {exc.strerror}") from exc
    for slot in SLOTS:
        if target == host.slot_path(slot):
            return slot
    raise Refused("live_link_invalid", f"{host.live_link} -> {target!r} is not a release slot")


def point_live_link(host: Host, slot: str) -> None:
    """Point the live symlink at ``slot`` atomically (a new link renamed over it).

    The link's directory is fsynced before returning, so a record written
    after this call never reaches the disk ahead of the link it describes.
    """
    tmp = f"{host.live_link}.tmp.{os.getpid()}"
    os.symlink(host.slot_path(slot), tmp)
    os.replace(tmp, host.live_link)
    host.fsync_dir(os.path.dirname(host.live_link))


def read_head(host: Host, slot: str) -> str:
    """The slot's ``.git/HEAD``: a detached sha, read without running git."""
    path = os.path.join(host.slot_path(slot), ".git", "HEAD")
    try:
        with open(path, encoding="ascii") as fh:
            text = fh.read()
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("head_unreadable", f"{path}: {exc}") from exc
    sha = text.rstrip("\n")
    if text.count("\n") > 1 or not SHA_RE.match(sha):
        raise Refused("head_not_detached", f"{path}: {text[:60]!r}")
    return sha


class _Lock:
    """The run lock, taken by the human operations (``init``, ``recover``)."""

    def __init__(self, host: Host) -> None:
        self.host = host
        self.fd: int | None = None

    def __enter__(self) -> "_Lock":
        try:
            self.fd = os.open(self.host.lock_path, os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC)
        except OSError as exc:
            raise Refused("lock_unavailable", f"{self.host.lock_path}: {exc.strerror}") from exc
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(self.fd)
            self.fd = None
            raise Refused("lock_busy", "another run or deploy holds the run lock") from exc
        return self

    def __exit__(self, *exc) -> None:
        if self.fd is not None:
            os.close(self.fd)


# --- check_config ------------------------------------------------------------

_SHOW_PROPS = (
    "FragmentPath", "DropInPaths", "UnsetEnvironment", "PassEnvironment", "Environment",
    "EnvironmentFiles", "ExecStart", "WorkingDirectory", "User",
)


def systemctl_show(host: Host, unit: str, props: tuple[str, ...]) -> dict[str, str]:
    argv = ["systemctl", "show", unit]
    for p in props:
        argv += ["-p", p]
    cp = host.run(argv)
    if cp.returncode != 0:
        raise Refused("systemctl_failed", f"{' '.join(argv)}: {cp.stderr.strip()}")
    out: dict[str, str] = {}
    for line in cp.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            out[key] = value
    missing = [p for p in props if p not in out]
    if missing:
        raise Refused("systemctl_failed", f"{unit}: no {missing}")
    return out


def _parse_exec(value: str) -> tuple[str, str]:
    """``(path, argv)`` from one ``ExecStart`` entry as ``systemctl show`` prints it."""
    m = re.fullmatch(r"\{ (.*) \}", value.strip())
    if not m or "} {" in value:
        raise Refused("unit_mismatch", f"ExecStart is not exactly one command: {value!r}")
    fields = dict(part.split("=", 1) for part in m.group(1).split(" ; ") if "=" in part)
    if "path" not in fields or "argv[]" not in fields:
        raise Refused("unit_mismatch", f"ExecStart unparsable: {value!r}")
    return fields["path"], fields["argv[]"]


_NOFOLLOW_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC if os.name != "nt" else 0


def _open_dir(root: str, rel: str) -> int:
    """A descriptor of ``root/rel``, every component of ``rel`` opened without following a symlink.

    ``root`` itself is a path root owns (a slot directory or the unit
    directory); ``rel`` comes from the release, so a symlink at any of its
    components fails with ``ELOOP`` / ``ENOTDIR`` instead of being followed.
    """
    fd = os.open(root, _NOFOLLOW_DIR)
    try:
        for comp in [c for c in rel.split("/") if c]:
            if comp in (".", ".."):
                raise OSError(22, f"{rel}: not a plain relative path")
            nfd = os.open(comp, _NOFOLLOW_DIR, dir_fd=fd)
            os.close(fd)
            fd = nfd
    except BaseException:
        os.close(fd)
        raise
    return fd


def _read_bytes(path: str, dir_fd: int | None = None) -> bytes:
    """A regular file's bytes; the last component is not followed."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Refused("unit_mismatch", f"{path}: not a regular file")
        chunks = []
        while chunk := os.read(fd, 1 << 16):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _read_release_file(slot_dir: str, rel_dir: str, name: str) -> bytes:
    """``slot_dir/rel_dir/name`` with no symlink followed anywhere below ``slot_dir``."""
    dfd = _open_dir(slot_dir, rel_dir)
    try:
        return _read_bytes(name, dir_fd=dfd)
    finally:
        os.close(dfd)


def units_match(host: Host, slot: str) -> list[str]:
    """The units in ``slot`` that differ from the installed ones (empty = all equal)."""
    bad = []
    for unit in UNITS:
        try:
            same = _read_bytes(os.path.join(host.unit_dir, unit)) == _read_release_file(
                host.slot_path(slot), "deploy/systemd", unit)
        except (OSError, Refused):
            same = False
        if not same:
            bad.append(unit)
    return bad


_ENV_LINE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=[^\"'\s]*(?:[ \t]+[^\"'\s]+)*$")


def env_db_path(host: Host) -> str:
    """The one ``VERIMEND_DB_PATH=`` value of the env file; anything else -> Refused."""
    try:
        raw = Path(host.env_file).read_bytes()
    except OSError as exc:
        raise Refused("env_unreadable", f"{host.env_file}: {exc}") from exc
    # ASCII, LF only, no control character but TAB: no line break to disagree on.
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError as exc:
        raise Refused("env_grammar", f"{host.env_file}: not ASCII") from exc
    if any((ord(c) < 0x20 and c not in "\t\n") or ord(c) == 0x7F for c in text):
        raise Refused("env_grammar", f"{host.env_file}: a control character (CR included)")
    # A deliberately small grammar, so what is read here is what systemd's
    # EnvironmentFile= applies: no backslash anywhere (no continuation), and
    # every other line is blank, a comment starting at column 0, or a plain
    # KEY=VALUE with no quote and no leading whitespace.
    if "\\" in text:
        raise Refused("env_grammar", f"{host.env_file}: a backslash (continuation or escape)")
    values = []
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip() or line.startswith(("#", ";")):
            continue
        if not _ENV_LINE.match(line):
            raise Refused("env_grammar", f"{host.env_file}:{n}: not a plain KEY=VALUE line")
        key, _, value = line.partition("=")
        if key == "VERIMEND_DB_PATH":
            values.append(value)
    if len(values) != 1:
        raise Refused("env_db_path", f"{len(values)} VERIMEND_DB_PATH lines in {host.env_file}")
    return values[0]


def derived_lock_path(db_path: str) -> str:
    """``runlock.lock_path``: the lock next to the resolved database file."""
    return os.path.join(os.path.dirname(os.path.realpath(db_path)), LOCK_NAME)


def check_config(host: Host) -> dict:
    """Fixed unit and env configuration; needs no running process."""
    slot = live_slot(host)
    for unit in UNITS:
        props = systemctl_show(host, unit, _SHOW_PROPS)
        frag = os.path.join(host.unit_dir, unit)
        if props["FragmentPath"] != frag:
            raise Refused("unit_mismatch", f"{unit}: FragmentPath {props['FragmentPath']!r}")
        for empty in ("DropInPaths", "UnsetEnvironment", "PassEnvironment"):
            if props[empty].strip():
                raise Refused("unit_mismatch", f"{unit}: {empty}={props[empty]!r}")
        try:
            env_items = shlex.split(props["Environment"])
        except ValueError as exc:
            raise Refused("unit_mismatch", f"{unit}: Environment unparsable") from exc
        if any(item.startswith("VERIMEND_") for item in env_items):
            raise Refused("unit_mismatch", f"{unit}: Environment sets a VERIMEND_ variable")
        if props["EnvironmentFiles"] != f"{host.env_file} (ignore_errors=no)":
            raise Refused("unit_mismatch", f"{unit}: EnvironmentFiles {props['EnvironmentFiles']!r}")
        path, argv = _parse_exec(props["ExecStart"])
        expected = EXPECTED_EXEC[unit].replace(LIVE_LINK, host.live_link)
        if argv != expected or path != expected.split(" ")[0]:
            raise Refused("unit_mismatch", f"{unit}: ExecStart {argv!r}")
        if props["WorkingDirectory"] != host.live_link:
            raise Refused("unit_mismatch", f"{unit}: WorkingDirectory {props['WorkingDirectory']!r}")
        if props["User"] != RUN_USER:
            raise Refused("unit_mismatch", f"{unit}: User {props['User']!r}")
    bad = units_match(host, slot)
    if bad:
        raise Refused("unit_mismatch", f"installed units differ from the live slot: {bad}")
    db = env_db_path(host)
    if db != host.db_path:
        raise Refused("env_db_path", f"VERIMEND_DB_PATH={db!r}")
    if derived_lock_path(db) != host.lock_path:
        raise Refused("lock_path", f"derived {derived_lock_path(db)!r}")
    return {"ok": True, "live_slot": slot}


# --- check_running -----------------------------------------------------------


def _check_running(host: Host, expected_slot: str) -> dict:
    """The API's MainPID runs in ``expected_slot`` with the fixed DB path.

    Callers pass the slot they verified: the CLI and ``recover`` the record's
    ``to_slot``, ``init`` the symlink's target.
    """
    cp = host.run(["systemctl", "show", API_UNIT, "-p", "MainPID", "--value"])
    pid = cp.stdout.strip()
    if cp.returncode != 0 or not pid.isdigit() or pid == "0":
        raise Refused("api_not_running", f"MainPID {pid!r}")
    try:
        cwd = os.path.realpath(os.readlink(os.path.join(host.proc, pid, "cwd")))
    except OSError as exc:
        raise Refused("api_not_running", f"cwd of {pid}: {exc.strerror}") from exc
    if cwd != os.path.realpath(host.slot_path(expected_slot)):
        raise Refused("api_cwd_mismatch", f"pid {pid} runs in {cwd!r}, expected slot {expected_slot}")
    try:
        with open(os.path.join(host.proc, pid, "environ"), "rb") as fh:
            environ = fh.read().split(b"\0")
    except OSError as exc:
        raise Refused("api_not_running", f"environ of {pid}: {exc.strerror}") from exc
    dbs = [e.split(b"=", 1)[1] for e in environ if e.startswith(b"VERIMEND_DB_PATH=")]
    if dbs != [host.db_path.encode()]:
        raise Refused("api_db_path", f"pid {pid} VERIMEND_DB_PATH {dbs!r}")
    return {"ok": True, "slot": expected_slot, "pid": int(pid)}


def check_running(host: Host, phase: str) -> dict:
    """CLI: the record is in ``phase``; its ``to_slot``, the symlink and the API cwd agree."""
    rec = read_record(host)
    if rec is None:
        raise Refused("no_record", host.switch_json)
    if rec["phase"] != phase:
        raise Refused("phase_mismatch", f"record is {rec['phase']}, expected {phase}")
    if live_slot(host) != rec["to_slot"]:
        raise Refused("record_link_mismatch", f"record to_slot {rec['to_slot']}, link {live_slot(host)}")
    if read_head(host, rec["to_slot"]) != rec["to_sha"]:
        raise Refused("head_mismatch", f"slot {rec['to_slot']} HEAD is not to_sha")
    return _check_running(host, rec["to_slot"])


# --- snapshot ----------------------------------------------------------------

_BACKUP_CODE = """
import os, sqlite3, sys
db, out = sys.argv[1], sys.argv[2]
os.makedirs(os.path.dirname(out), mode=0o700, exist_ok=True)
src = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
os.close(fd)
dst = sqlite3.connect(out)
with dst:
    src.backup(dst)
dst.close(); src.close()
"""


def snapshot(host: Host) -> dict:
    """``.backup`` of the DB, taken as ``verimend`` (root never opens the DB to write)."""
    out = os.path.join(host.snapshot_dir, time.strftime("verimend-%Y%m%dT%H%M%SZ.sqlite3", time.gmtime()))
    cp = host.run(["runuser", "-u", RUN_USER, "--", host.interp, "-I", "-c", _BACKUP_CODE, host.db_path, out])
    if cp.returncode != 0:
        raise Refused("snapshot_failed", cp.stderr.strip()[-500:])
    return {"ok": True, "path": out}


# --- inspect -----------------------------------------------------------------


def known_migrations(slot_dir: str) -> tuple[bool, list[str], list[str]]:
    """``(ok, versions, errors)`` from the migration file names, read statically."""
    errors: list[str] = []
    try:
        dfd = _open_dir(slot_dir, MIGRATIONS_REL)
    except OSError as exc:
        return False, [], [f"migrations: {exc.strerror}"]
    try:
        names, odd = [], []
        for name in sorted(os.listdir(dfd)):
            if not name.endswith(".sql"):
                continue
            names.append(name)
            if not stat.S_ISREG(os.stat(name, dir_fd=dfd, follow_symlinks=False).st_mode):
                odd.append(name)
    except OSError as exc:
        return False, [], [f"migrations: {exc.strerror}"]
    finally:
        os.close(dfd)
    if odd:
        errors.append(f"migrations: not regular files {odd}")
    if not names:
        errors.append("migrations: none")
    bad = [n for n in names if not MIGRATION_RE.match(n)]
    if bad:
        errors.append(f"migrations: bad names {bad}")
    versions = [n[:-4] for n in names]
    numbers = [v[:4] for v in versions]
    if len(set(versions)) != len(versions) or len(set(numbers)) != len(numbers):
        errors.append("migrations: duplicate version")
    return not errors, versions, errors


# Runs as verimend. Pinned by tests/test_apply.py::test_applied_migrations_helper_bounds_what_it_reads.
_APPLIED_CODE = """
import json, sqlite3, sys
db, max_rows, max_len, max_sql = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
conn.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, max_sql)
out, err = [], None
try:
    cur = conn.execute(
        "SELECT typeof(version) = 'text' AND instr(version, char(0)) = 0 AND length(version) <= ?, "
        "substr(version, 1, ?) FROM schema_migration LIMIT ?", (max_len, max_len + 1, max_rows + 1))
    for ok, value in cur:
        if not ok:
            err = "a version is not a NUL-free text of at most %d characters" % max_len
            break
        out.append(value)
except sqlite3.Error as exc:
    err = "sqlite: %s" % str(exc)[:100]
finally:
    conn.close()
if err is None and len(out) > max_rows:
    err = "more than %d rows" % max_rows
json.dump({"error": err} if err else out, sys.stdout)
"""
_VERSION_RE = re.compile(r"^\d{4}_[a-z0-9_]+$")
_APPLIED_MAX_ROWS = 4096
_APPLIED_MAX_LEN = 128
_APPLIED_MAX_BYTES = 1 << 20
_APPLIED_SQL_LIMIT = 1 << 20  # SQLITE_LIMIT_LENGTH for the helper


def applied_migrations(host: Host) -> tuple[bool, list[str], list[str]]:
    """``(ok, versions, errors)`` from ``schema_migration``.

    The database and its directory belong to ``verimend``, so root never opens
    them: a fixed query runs as ``verimend``; root validates its bounded answer.
    """
    cp = host.run(["runuser", "-u", RUN_USER, "--", host.interp, "-I", "-c", _APPLIED_CODE, host.db_path,
                   str(_APPLIED_MAX_ROWS), str(_APPLIED_MAX_LEN), str(_APPLIED_SQL_LIMIT)],
                  limit=_APPLIED_MAX_BYTES)
    if cp.returncode != 0:
        return False, [], [f"db: query exit {cp.returncode} {cp.stderr.strip()[-300:]}".rstrip()]
    try:
        rows = json.loads(cp.stdout)
    except ValueError:
        return False, [], ["db: answer is not JSON"]
    if isinstance(rows, dict) and set(rows) == {"error"} and isinstance(rows["error"], str):
        return False, [], [f"db: {rows['error'][:200]}"]
    if not isinstance(rows, list) or not all(isinstance(v, str) and _VERSION_RE.match(v) for v in rows):
        return False, [], ["db: answer is not a list of migration versions"]
    if len(set(rows)) != len(rows):
        return False, [], ["db: duplicate versions"]
    versions = sorted(rows)
    if not versions:
        return False, [], ["db: schema_migration is empty"]
    return True, versions, []


def inspect_slot(host: Host, slot: str) -> dict:
    k_ok, known, k_err = known_migrations(host.slot_path(slot))
    a_ok, applied, a_err = applied_migrations(host)
    bad_units = units_match(host, slot)
    try:
        head = read_head(host, slot)
    except Refused as exc:
        head, k_err = None, k_err + [exc.code]
    return {
        "ok": True,
        "slot": slot,
        "head": head,
        "check_ok": k_ok and a_ok and head is not None,
        "applied": applied,
        "known": known,
        "units_match": not bad_units,
        "units_differ": bad_units,
        "errors": k_err + a_err,
    }


def _schema_matches(host: Host, slot: str) -> dict:
    """Refused unless the inspection is clean and ``applied == known(slot)``."""
    r = inspect_slot(host, slot)
    if not r["check_ok"] or r["applied"] != r["known"]:
        raise Refused("schema_mismatch", f"slot {slot}: applied {r['applied']} known {r['known']} {r['errors']}")
    return r


def inspect(host: Host, live: bool) -> dict:
    """Inspect the slot the live symlink points to (``--live``) or the other one.

    The slot comes from the symlink, not from the record: during
    ``switching`` the record's ``to_slot`` may not be live yet.
    """
    link = live_slot(host)
    slot = link if live else _other(link)
    result = inspect_slot(host, slot)
    result["staged_sha"] = _read_staged(host, slot)
    return result


# --- stage -------------------------------------------------------------------


def _read_staged(host: Host, slot: str) -> str | None:
    try:
        with open(host.staged_json, encoding="utf-8") as fh:
            mark = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(mark, dict) and mark.get("slot") == slot and isinstance(mark.get("sha"), str):
        return mark["sha"]
    return None


def _git(host: Host, args: list[str], cwd: str | None = None) -> str:
    argv = ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", *args]
    cp = host.run(argv, cwd=cwd)
    if cp.returncode != 0:
        raise Refused("git_failed", f"{' '.join(args)}: {cp.stderr.strip()[-300:]}")
    return cp.stdout


def check_interp(host: Host) -> None:
    """``INTERP`` and every ancestor are real (no symlink), root-owned, not writable by others."""
    path = host.interp
    if not os.path.isabs(path):
        raise Refused("interp_untrusted", f"{path}: not absolute")
    parts = path.split("/")[1:]
    if "" in parts or "." in parts or ".." in parts:
        raise Refused("interp_untrusted", f"{path}: not a plain absolute path")
    chain = ["/"] + ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
    for i, cur in enumerate(chain):
        last = i == len(chain) - 1
        try:
            st = os.lstat(cur)
        except OSError as exc:
            raise Refused("interp_untrusted", f"{cur}: {exc.strerror}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise Refused("interp_untrusted", f"{cur}: a symlink")
        if last and not stat.S_ISREG(st.st_mode):
            raise Refused("interp_untrusted", f"{cur}: not a regular file")
        if not last and not stat.S_ISDIR(st.st_mode):
            raise Refused("interp_untrusted", f"{cur}: not a directory")
        if st.st_uid not in (0, host.root_uid) or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
            raise Refused("interp_untrusted", f"{cur}: not root-owned or writable by others")


def _tree_state(root: str) -> dict[str, tuple[int, int, int]]:
    """``{relpath: (uid, gid, mode)}`` of the work tree, without ``.git`` and ``.venv``."""
    out: dict[str, tuple[int, int, int]] = {}

    def walk(rel: str) -> None:
        with os.scandir(os.path.join(root, rel)) as it:
            for e in it:
                r = os.path.join(rel, e.name) if rel else e.name
                if not rel and e.name in (".git", ".venv"):
                    continue
                st = e.stat(follow_symlinks=False)
                out[r] = (st.st_uid, st.st_gid, st.st_mode)
                if stat.S_ISDIR(st.st_mode):
                    walk(r)

    walk("")
    return out


def _check_git_dir(host: Host, slot_dir: str) -> None:
    """Everything under ``.git`` is root-owned; nothing but symlinks is writable by others."""
    def walk(path: str) -> None:
        with os.scandir(path) as it:
            for e in it:
                st = e.stat(follow_symlinks=False)
                if st.st_uid != host.root_uid:
                    raise Refused("source_tree_changed", f"{e.path}: not root-owned")
                if not stat.S_ISLNK(st.st_mode) and st.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
                    raise Refused("source_tree_changed", f"{e.path}: writable by others")
                if stat.S_ISDIR(st.st_mode):
                    walk(e.path)
    walk(os.path.join(slot_dir, ".git"))


def _git_status_clean(host: Host, slot_dir: str) -> None:
    out = _git(host, ["--no-optional-locks", "-C", slot_dir, "status", "--porcelain",
                      "--untracked-files=all", "--ignored"])
    extra = [ln for ln in out.splitlines() if ln[3:] != ".venv/" and not ln[3:].startswith(".venv/")]
    if extra:
        raise Refused("source_tree_changed", f"git status: {extra[:5]}")


def _build_processes(host: Host, uid: int) -> list[str]:
    pids = []
    for name in os.listdir(host.proc):
        if not name.isdigit():
            continue
        try:
            with open(os.path.join(host.proc, name, "status"), encoding="utf-8") as fh:
                for line in fh:
                    if line.startswith("Uid:"):
                        if str(uid) in line.split()[1:5]:
                            pids.append(name)
                        break
        except FileNotFoundError:
            continue  # the process ended while we looked
    return pids


def run_build(host: Host, slot_dir: str) -> None:
    """``uv sync`` as ``verimend-build`` in a transient unit; then prove it has ended.

    The build has ended only when all three hold: ``systemd-run --wait`` exits
    0, the unit's cgroup directory is gone, and no process of the build uid is
    left. The unit's state is never queried afterwards (``--collect`` may have
    removed it).
    """
    if not os.path.exists(os.path.join(host.cgroup, "cgroup.controllers")):
        raise Refused("cgroup_v2_required", f"{host.cgroup} is not a cgroup v2 unified mount")
    uid = host.build_uid()
    unit = f"verimend-build-{secrets.token_hex(8)}.service"
    cgroup_dir = os.path.join(host.cgroup, "system.slice", unit)
    cp = host.run(["systemctl", "show", unit, "-p", "LoadState", "--value"])
    if cp.returncode != 0 or cp.stdout.strip() != "not-found" or os.path.exists(cgroup_dir):
        raise Refused("build_unit_exists", unit)
    venv = os.path.join(slot_dir, ".venv")
    # The build may run code (build backends), so nothing it writes outlives
    # it except .venv, which root then copies: the cache and HOME are a fresh
    # directory per build, under a base only root can write, removed after.
    _check_cache_base(host)
    scratch = os.path.join(host.build_cache, f"build-{secrets.token_hex(8)}")
    os.mkdir(scratch, 0o700)
    try:
        os.chown(scratch, uid, -1)
        argv = [
            "systemd-run", "--wait", "--collect", "--quiet", f"--unit={unit}", "--slice=system.slice",
            "-p", f"User={BUILD_USER}", "-p", "NoNewPrivileges=yes", "-p", "ProtectSystem=strict",
            "-p", "ProtectHome=yes", "-p", "PrivateTmp=yes",
            "-p", f"ReadWritePaths={venv} {scratch}", "-p", f"WorkingDirectory={slot_dir}",
            "-E", "UV_LINK_MODE=copy", "-E", "UV_PYTHON_DOWNLOADS=never",
            "-E", f"UV_CACHE_DIR={scratch}/cache", "-E", f"HOME={scratch}",
            "--", host.uv, "sync", "--locked", "--no-dev", "--python", host.interp,
        ]
        cp = host.run(argv)
        if cp.returncode != 0:
            raise Refused("build_failed", f"exit {cp.returncode}: {cp.stderr.strip()[-500:]}")
        if os.path.exists(cgroup_dir):
            raise Refused("build_not_ended", f"{cgroup_dir} still exists")
        left = _build_processes(host, uid)
        if left:
            raise Refused("build_not_ended", f"processes of uid {uid} left: {left}")
    finally:
        _rmtree(scratch)


def _check_cache_base(host: Host) -> None:
    """The base of the per-build directories: a real directory root owns, not writable by others."""
    try:
        st = os.lstat(host.build_cache)
    except OSError as exc:
        raise Refused("build_cache_untrusted", f"{host.build_cache}: {exc.strerror}") from exc
    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != host.root_uid
            or st.st_mode & (stat.S_IWGRP | stat.S_IWOTH)):
        raise Refused("build_cache_untrusted", f"{host.build_cache}: not a root-owned 0755 directory")


# --- copying the venv into new root-owned inodes -----------------------------


def _valid_name(name: str) -> bool:
    return bool(name) and "/" not in name and name not in (".", "..")


def classify_link(value: str, link_rel: str, venv_abs: str, interp: str) -> str:
    """The value to recreate the venv link ``link_rel`` with (lexical only).

    ``interp`` -> ``interp``; ``<venv_abs>/<link's dir>/<name>`` -> ``<name>``;
    relative with no ``..``, ``.`` or empty component -> unchanged; else Refused.
    """
    if value.startswith("/"):
        if value == interp:
            return interp
        parent = os.path.dirname(link_rel)
        parent_abs = f"{venv_abs}/{parent}" if parent else venv_abs
        head, _, name = value.rpartition("/")
        if head == parent_abs and _valid_name(name):
            return name
        raise Refused("venv_link_refused", f"{link_rel} -> {value!r}")
    if not value or any(c in ("", ".", "..") for c in value.split("/")):
        raise Refused("venv_link_refused", f"{link_rel} -> {value!r}")
    return value


def resolve_in_venv(root: str, link_rel: str, interp: str) -> str:
    """Walk the link ``link_rel`` component by component inside ``root``.

    Returns the relative path reached, or ``interp``. Refused on leaving
    ``root``, another absolute link, a missing entry, over ``MAX_HOPS`` links,
    or an end that is neither file nor directory. No ``realpath``.
    """
    parts: list[str] = [p for p in link_rel.split("/")[:-1] if p]
    queue = os.readlink(os.path.join(root, link_rel)).split("/")
    hops = 1
    if queue[0] == "":
        if "/".join(queue) == interp:
            return interp
        raise Refused("venv_link_refused", f"{link_rel}: absolute link outside the venv")
    while queue:
        comp = queue.pop(0)
        if comp in ("", "."):
            # A trailing "/" or "." asks the kernel for a directory; classify_link
            # never creates such a value, so refuse it rather than model it.
            raise Refused("venv_link_refused", f"{link_rel}: empty or '.' component")
        if comp == "..":
            if not parts:
                raise Refused("venv_link_refused", f"{link_rel}: leaves the venv")
            parts.pop()
            continue
        cand = parts + [comp]
        try:
            st = os.lstat(os.path.join(root, *cand))
        except FileNotFoundError as exc:
            raise Refused("venv_link_refused", f"{link_rel}: {'/'.join(cand)} missing") from exc
        if stat.S_ISLNK(st.st_mode):
            hops += 1
            if hops > MAX_HOPS:
                raise Refused("venv_link_refused", f"{link_rel}: more than {MAX_HOPS} links (loop)")
            value = os.readlink(os.path.join(root, *cand))
            if value.startswith("/"):
                if value == interp and not queue:
                    return interp
                raise Refused("venv_link_refused", f"{link_rel}: reaches {value!r}")
            queue = value.split("/") + queue
            continue
        if queue and not stat.S_ISDIR(st.st_mode):
            raise Refused("venv_link_refused", f"{link_rel}: {'/'.join(cand)} is not a directory")
        parts = cand
    st = os.lstat(os.path.join(root, *parts)) if parts else os.lstat(root)
    if not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
        raise Refused("venv_link_refused", f"{link_rel}: ends on a special file")
    return "/".join(parts)


def copy_venv(src: str, dst: str, venv_abs: str, interp: str, root_uid: int,
              hook: Callable[[str], None] = lambda step: None,
              order: Callable[[list], list] | None = None) -> None:
    """Copy the build's venv ``src`` into a new, root-written ``dst``.

    Dirs 0755, files ``mode & 0o755`` read via ``O_NOFOLLOW``; other types
    refused. Links are classified (``classify_link``), created in any order,
    then checked (``resolve_in_venv``). On error ``dst`` is removed.
    """
    links: list[tuple[str, str]] = []
    os.mkdir(dst, 0o755)
    try:
        os.chmod(dst, 0o755)

        def walk(rel: str) -> None:
            with os.scandir(os.path.join(src, rel) if rel else src) as it:
                entries = list(it)
            entries = order(entries) if order else sorted(entries, key=lambda e: e.name)
            for e in entries:
                hook(f"walk:{rel}")
                r = f"{rel}/{e.name}" if rel else e.name
                st = os.lstat(e.path)
                if stat.S_ISDIR(st.st_mode):
                    os.mkdir(os.path.join(dst, r), 0o755)
                    os.chmod(os.path.join(dst, r), 0o755)
                    walk(r)
                elif stat.S_ISREG(st.st_mode):
                    _copy_file(e.path, os.path.join(dst, r), st.st_mode & 0o755, hook)
                elif stat.S_ISLNK(st.st_mode):
                    links.append((r, os.readlink(e.path)))
                else:
                    raise Refused("venv_special_file", r)

        walk("")
        hook("links")
        if order:
            links = order(links)
        made = [(rel, classify_link(value, rel, venv_abs, interp)) for rel, value in links]
        for rel, value in made:
            os.symlink(value, os.path.join(dst, rel))
        for rel, _ in made:
            resolve_in_venv(dst, rel, interp)
        _check_owned(dst, root_uid)
    except BaseException:
        shutil.rmtree(dst, ignore_errors=True)
        raise


def _copy_file(src: str, dst: str, mode: int, hook: Callable[[str], None]) -> None:
    sfd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        if not stat.S_ISREG(os.fstat(sfd).st_mode):
            raise Refused("venv_special_file", src)
        dfd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            hook(f"read:{src}")
            while chunk := os.read(sfd, 1 << 20):
                _write_all(dfd, chunk)
            os.fchmod(dfd, mode)
        finally:
            os.close(dfd)
    finally:
        os.close(sfd)


def _check_owned(root: str, uid: int) -> None:
    for dirpath, dirnames, filenames in os.walk(root, onerror=_raise):
        for name in [*dirnames, *filenames, ""]:
            st = os.lstat(os.path.join(dirpath, name) if name else dirpath)
            if st.st_uid != uid:
                raise Refused("venv_not_root_owned", os.path.join(dirpath, name))
            if not stat.S_ISLNK(st.st_mode) and st.st_mode & (0o022 | stat.S_ISUID | stat.S_ISGID):
                raise Refused("venv_mode", os.path.join(dirpath, name))


def _raise(exc: OSError) -> None:
    raise exc


def _rmtree(path: str) -> None:
    if not shutil.rmtree.avoids_symlink_attacks:  # pragma: no cover - every Linux CPython has it
        raise Refused("unsafe_rmtree", "shutil.rmtree follows symlinks on this platform")
    if os.path.lexists(path):
        shutil.rmtree(path)


def standby_slot(host: Host) -> str:
    """The slot ``stage`` may rebuild: only from a ``settled`` record the symlink agrees with."""
    rec = read_record(host)
    if rec is None:
        raise Refused("no_record", host.switch_json)
    if rec["phase"] != "settled":
        raise Refused("not_settled", f"record is {rec['phase']}; use recover")
    if live_slot(host) != rec["to_slot"]:
        raise Refused("record_link_mismatch", f"record to_slot {rec['to_slot']}, link {live_slot(host)}")
    slot = _other(rec["to_slot"])
    if os.path.realpath(host.slot_path(slot)) == os.path.realpath(host.live_link):
        raise Refused("standby_is_live", slot)
    return slot


def stage(host: Host, sha: str, mode: str) -> dict:
    """Rebuild the standby slot at ``sha`` and mark it staged.

    ``--deploy``: ``sha`` is ``origin/main``'s HEAD. ``--rollback``: ``sha`` is
    an ancestor of ``origin/main`` (the runner names it from its own record).
    """
    if not SHA_RE.match(sha):
        raise Refused("bad_sha", sha)
    slot = standby_slot(host)
    slot_dir = host.slot_path(slot)

    try:
        os.unlink(host.staged_json)
    except FileNotFoundError:
        pass
    _rmtree(slot_dir)
    _git(host, ["clone", "--quiet", "--no-checkout", host.repo_url, slot_dir])
    main_head = _git(host, ["-C", slot_dir, "rev-parse", "refs/remotes/origin/main"]).strip()
    if mode == "deploy":
        if sha != main_head:
            raise Refused("not_main_head", f"{sha} is not origin/main ({main_head})")
    else:
        cp = host.run(["git", "-C", slot_dir, "merge-base", "--is-ancestor", sha, main_head])
        if cp.returncode != 0:
            raise Refused("not_main_ancestor", f"{sha} is not an ancestor of origin/main")
    _git(host, ["-C", slot_dir, "checkout", "--quiet", "--detach", sha])
    if read_head(host, slot) != sha:
        raise Refused("head_mismatch", f"slot {slot} HEAD after checkout")

    check_interp(host)
    before = _tree_state(slot_dir)
    venv = os.path.join(slot_dir, ".venv")
    os.mkdir(venv, 0o755)
    os.chown(venv, host.build_uid(), -1)
    host.hook("build")
    run_build(host, slot_dir)
    _git_status_clean(host, slot_dir)
    if _tree_state(slot_dir) != before:
        raise Refused("source_tree_changed", "owner or mode changed during the build")
    _check_git_dir(host, slot_dir)

    st = os.lstat(venv)
    if not stat.S_ISDIR(st.st_mode):
        raise Refused("venv_special_file", ".venv is not a directory")
    build_dir = os.path.join(slot_dir, ".venv.build")
    os.rename(venv, build_dir)
    copy_venv(build_dir, venv, venv, host.interp, host.root_uid, host.hook)
    _rmtree(build_dir)
    check_cli(host, slot_dir)
    _write_json_atomic(host.staged_json, {"slot": slot, "sha": sha})
    return {"ok": True, "slot": slot, "sha": sha, "mode": mode}


def _read_checkout_file(slot_dir: str, rel_dir: str, name: str) -> bytes:
    if os.name == "nt":  # a development host; the applier itself runs on Linux
        return Path(slot_dir, rel_dir, name).read_bytes()
    dfd = _open_dir(slot_dir, rel_dir)
    try:
        return _read_bytes(name, dir_fd=dfd)
    finally:
        os.close(dfd)


def check_cli(host: "Host", slot_dir: str) -> None:
    """Refuse a checkout whose own ``verimend`` CLI cannot take the command ``RUN_UNIT`` runs.

    It executes nothing from the checkout (no interpreter, no import, no
    ``--help``). It reads two files of the checkout, every path component
    opened without following a symlink: ``pyproject.toml``, whose
    ``[project.scripts] verimend`` must be exactly ``verimend.__main__:main``
    (:data:`CLI_SCRIPT`), and ``src/verimend/__main__.py``, parsed with
    :func:`ast.parse` and read through :func:`cli_contract`, which accepts only
    the known layout of that ``main``. A file that cannot be read or parsed, a
    different console script, or a layout that is not the known one refuses as
    ``cli_check_failed``. The known layout without a ``run`` subcommand, or
    whose ``run`` does not take ``--precision-gate`` as a ``store_true`` flag,
    or whose command path has another mandatory argument, refuses as
    ``cli_lacks_subcommand``. ``stage`` calls it before the slot is marked
    staged, so ``switch`` never takes such a slot. Pinned by
    tests/test_apply.py::test_check_cli_refuses_a_checkout_without_run,
    ::test_check_cli_refuses_a_run_without_the_unit_flag,
    ::test_check_cli_refuses_a_flag_the_unit_cannot_pass,
    ::test_check_cli_refuses_nested_or_unused_registrations,
    ::test_check_cli_refuses_another_console_script,
    ::test_check_cli_is_not_fooled_by_option_choices,
    ::test_check_cli_refuses_when_the_check_itself_fails,
    ::test_check_cli_executes_nothing_from_the_checkout,
    ::test_check_cli_passes_a_checkout_that_still_has_run and
    ::test_the_cli_of_this_checkout_is_refused.
    """
    words = EXPECTED_EXEC[RUN_UNIT].split(" ")[1:]
    need, flags = words[0], [w for w in words[1:] if w.startswith("--")]
    rel = f"{CLI_SOURCE_DIR}/{CLI_SOURCE_NAME}"
    try:
        meta = tomllib.loads(_read_checkout_file(slot_dir, "", "pyproject.toml").decode("utf-8"))
        script = meta.get("project", {}).get("scripts", {}).get("verimend")
        if script != CLI_SCRIPT:
            raise ValueError(f"pyproject.toml maps verimend to {script!r}, not {CLI_SCRIPT!r}")
        tree = ast.parse(_read_checkout_file(slot_dir, CLI_SOURCE_DIR, CLI_SOURCE_NAME), filename=rel)
        have = cli_contract(tree)
    except (OSError, SyntaxError, ValueError, UnicodeDecodeError, tomllib.TOMLDecodeError, AttributeError,
            Refused) as exc:
        raise Refused("cli_check_failed", f"{rel}: {exc}") from exc
    tail = f" but {RUN_UNIT} runs `{EXPECTED_EXEC[RUN_UNIT]}`. It can only be deployed once activation has replaced the unit."
    subs = [k for k in have if k]
    if need not in have or not need:
        raise Refused(
            "cli_lacks_subcommand",
            f"this revision's CLI has no `{need}` (it has {', '.join(subs) or 'none'}),{tail}",
        )
    args = have[need]
    wrong = [f for f in flags if f not in args or args[f] != ("store_true", False)]
    if wrong:
        raise Refused("cli_lacks_subcommand", f"this revision's `{need}` does not take {', '.join(wrong)} as a flag,{tail}")
    mandatory = [o for part in ("", need) for o, (_, req) in have[part].items() if req and o not in flags]
    if mandatory:
        raise Refused("cli_lacks_subcommand", f"this revision's `{need}` also requires {', '.join(mandatory)},{tail}")


CLI_ENTRY = "main"
CLI_SCRIPT = f"verimend.__main__:{CLI_ENTRY}"
_MAIN_GUARDS = ("__name__ == '__main__'",)


def cli_contract(tree: ast.Module) -> dict[str, dict[str, tuple[str | None, bool]]]:
    """The arguments of the entry point's parser: ``{"": root args, "<sub>": its args}``.

    Each argument maps its first option string to ``(action, mandatory)``:
    ``action`` is the literal ``action=`` (``None`` if absent, ``"?"`` if not a
    literal); ``mandatory`` is true for a positional without ``nargs`` of
    ``"?"``/``"*"``, or for ``required=`` other than a literal ``False``.

    Only one layout is recognised, the one ``verimend.__main__`` has always had:
    a module-level ``def main`` whose own body (not a nested block) holds, in
    this order, ``P = argparse.ArgumentParser(...)``, ``S =
    P.add_subparsers(...)``, ``S.add_parser("<name>", ...)`` statements
    (optionally bound, ``N = S.add_parser(...)``) and ``P.add_argument`` /
    ``N.add_argument`` statements, and then a statement calling
    ``P.parse_args(...)``; nothing after that statement counts. At module level
    only imports, definitions, assignments, a docstring and the ``if __name__
    == "__main__":`` guard are accepted. Any other ``ArgumentParser``,
    ``add_subparsers`` or ``add_parser`` call in the module, any other
    ``add_argument`` on ``P`` or on an ``N``, a second ``P`` or ``S``, a name
    bound twice, a non-literal subcommand name or option string, or no
    ``parse_args`` raises ``ValueError``: a layout this cannot read is refused,
    never guessed. ``add_argument`` on other objects is not looked at. Pinned by
    tests/test_apply.py::test_check_cli_refuses_nested_or_unused_registrations
    and ::test_check_cli_reads_the_real_layout_of_develop.
    """
    for node in tree.body:
        if not (isinstance(node, (ast.Import, ast.ImportFrom, ast.FunctionDef, ast.ClassDef, ast.Assign, ast.AnnAssign))
                or (isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant))
                or (isinstance(node, ast.If) and ast.unparse(node.test) in _MAIN_GUARDS)):
            raise ValueError(f"line {node.lineno}: module-level {type(node).__name__} outside the known layout")
    mains = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == CLI_ENTRY]
    if len(mains) != 1:
        raise ValueError(f"expected one module-level def {CLI_ENTRY}, found {len(mains)}")
    main = mains[0]
    bound = [n.id for n in ast.walk(main) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)]

    def _on(node: ast.AST, attr: str, names) -> bool:
        return (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == attr
                and isinstance(node.func.value, ast.Name) and node.func.value.id in names)

    def _literal(node: ast.AST, what: str) -> str:
        if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
            raise ValueError(f"line {node.lineno}: {what} is not a string literal")
        return node.value

    def _argument(call: ast.Call) -> tuple[str, tuple[str | None, bool]]:
        if not call.args:
            raise ValueError(f"line {call.lineno}: add_argument without an option string")
        opts = [_literal(a, "an option string") for a in call.args]
        kw = {k.arg: k.value for k in call.keywords}
        if None in kw:
            raise ValueError(f"line {call.lineno}: add_argument(**...) is not read")
        action = kw.get("action")
        act = None if action is None else (action.value if isinstance(action, ast.Constant) else "?")
        if opts[0].startswith("-"):
            req = kw.get("required")
            mandatory = req is not None and not (isinstance(req, ast.Constant) and req.value is False)
        else:
            nargs = kw.get("nargs")
            mandatory = not (isinstance(nargs, ast.Constant) and nargs.value in ("?", "*"))
        return opts[0], (act, mandatory)

    parser = sub = None
    subs: dict[str, dict[str, tuple[str | None, bool]]] = {"": {}}
    owner: dict[str, str] = {}  # name bound to a subparser -> its subcommand
    seen: set[int] = set()
    parsed = False
    for stmt in main.body:
        if parser and any(_on(n, "parse_args", (parser,)) for n in ast.walk(stmt)):
            parsed = True
            break
        value, target = None, None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            value, target = stmt.value, stmt.targets[0].id
        elif isinstance(stmt, ast.Expr):
            value = stmt.value
        if value is None:
            continue
        if parser is None and target and isinstance(value, ast.Call) and isinstance(value.func, ast.Attribute) \
                and value.func.attr == "ArgumentParser" and isinstance(value.func.value, ast.Name) \
                and value.func.value.id == "argparse":
            parser = target
        elif parser and sub is None and target and _on(value, "add_subparsers", (parser,)):
            sub = target
        elif sub and _on(value, "add_parser", (sub,)):
            if not value.args:
                raise ValueError(f"line {value.lineno}: add_parser without a name")
            name = _literal(value.args[0], "a subcommand name")
            if not name or name in subs:
                raise ValueError(f"line {value.lineno}: subcommand {name!r} empty or registered twice")
            subs[name] = {}
            if target:
                owner[target] = name
        elif target is None and parser and _on(value, "add_argument", (parser, *owner)):
            part = "" if value.func.value.id == parser else owner[value.func.value.id]
            opt, info = _argument(value)
            subs[part][opt] = info
        else:
            continue
        seen.add(id(value))
    if not parsed:
        raise ValueError(f"{CLI_ENTRY} never calls parse_args on argparse.ArgumentParser(...)")
    for name in [n for n in (parser, sub, *owner) if n]:
        if bound.count(name) != 1:
            raise ValueError(f"{name!r} is bound {bound.count(name)} times in {CLI_ENTRY}")
    if sub is None:
        raise ValueError(f"{CLI_ENTRY} has no argparse.ArgumentParser(...).add_subparsers(...)")
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and id(node) not in seen and isinstance(node.func, ast.Attribute) and (
                node.func.attr in ("ArgumentParser", "add_subparsers", "add_parser")
                or _on(node, "add_argument", (parser, *owner))):
            raise ValueError(f"line {node.lineno}: {node.func.attr} outside the layout of {CLI_ENTRY}")
    return subs


# --- switch / settle ---------------------------------------------------------


def switch(host: Host, sha: str, request_id: str) -> dict:
    rec = read_record(host)
    if rec is None:
        raise Refused("no_record", host.switch_json)
    if rec["phase"] != "settled":
        raise Refused("not_settled", f"record is {rec['phase']}")
    if live_slot(host) != rec["to_slot"]:
        raise Refused("record_link_mismatch", f"record to_slot {rec['to_slot']}")
    slot = _other(rec["to_slot"])
    staged = _read_staged(host, slot)
    head = read_head(host, slot)
    if not (staged == head == sha):
        raise Refused("stage_mismatch", f"staged {staged}, HEAD {head}, requested {sha}")
    new = {"phase": "switching", "from_slot": rec["to_slot"], "from_sha": rec["to_sha"],
           "to_slot": slot, "to_sha": sha, "request_id": request_id, "by": "runner"}
    write_record(host, new)
    host.hook("switching")
    point_live_link(host, slot)
    host.hook("linked")
    new["phase"] = "switched"
    write_record(host, new)
    return {"ok": True, "record": new}


def settle(host: Host, sha: str, request_id: str) -> dict:
    """Match the record and write ``phase: settled`` -- nothing else (no restart, no check)."""
    rec = read_record(host)
    if rec is None:
        raise Refused("no_record", host.switch_json)
    if rec["phase"] != "switched" or rec["request_id"] != request_id or rec["to_sha"] != sha:
        raise Refused("settle_mismatch", f"record {rec['phase']} {rec['request_id']} {rec['to_sha']}")
    if live_slot(host) != rec["to_slot"]:
        raise Refused("record_link_mismatch", f"record to_slot {rec['to_slot']}")
    rec["phase"] = "settled"
    write_record(host, rec)
    return {"ok": True, "record": rec}


# --- init / recover (human operations, under the run lock) -------------------


def _wait_health(host: Host) -> None:
    deadline = time.monotonic() + host.health_wait_s
    while True:
        if host.health():
            return
        if time.monotonic() >= deadline:
            raise Refused("health_failed", HEALTH_URL)
        host.sleep(1.0)


def init(host: Host) -> dict:
    """Write the first ``settled`` record. Once, by a person, on the move to two slots.

    It cannot tell a first move from a lost record: never run it to recreate
    a record that disappeared (README "Moving to two slots").
    """
    with _Lock(host):
        if os.path.lexists(host.switch_json):
            raise Refused("record_exists", host.switch_json)
        check_config(host)
        slot = live_slot(host)
        sha = read_head(host, slot)
        _check_running(host, slot)
        _wait_health(host)
        _schema_matches(host, slot)
        rec = {"phase": "settled", "from_slot": None, "from_sha": None, "to_slot": slot,
               "to_sha": sha, "request_id": None, "by": "init"}
        write_record(host, rec)
    return {"ok": True, "record": rec}


def _verify_after_restart(host: Host, rec: dict, applied_before: list[str]) -> None:
    cp = host.run(["systemctl", "restart", API_UNIT])
    if cp.returncode != 0:
        raise Refused("restart_failed", cp.stderr.strip()[-300:])
    _wait_health(host)
    if read_head(host, rec["to_slot"]) != rec["to_sha"]:
        raise Refused("head_mismatch", f"slot {rec['to_slot']}")
    _check_running(host, rec["to_slot"])
    r = _schema_matches(host, rec["to_slot"])
    if r["applied"] != applied_before:
        raise Refused("schema_changed", f"applied {applied_before} -> {r['applied']}")


def recover(host: Host, mode: str) -> dict:
    """Finish or undo a ``switching`` / ``switched`` switch (README "Recover").

    ``--to-live``: link at ``to_slot``, HEAD ``to_sha``; ``switching`` becomes
    ``switched``. ``--revert``: to ``from_slot`` of a ``by: runner`` record
    (pairs swapped, ``request_id: null``, ``by: recover``) or on to
    ``to_slot`` of a ``by: recover`` one. ``settled`` only after restart,
    health, HEAD, ``check_running`` and schema pass. Failing before ``switched``
    is written (it needs the dir fsync) leaves ``switching``, after, ``switched``
    (tests/test_apply.py::test_resumed_revert_syncs_a_link_that_already_points_at_the_destination,
    test_recover_revert_failure_after_the_change_keeps_switched).
    """
    with _Lock(host):
        rec = read_record(host)
        if rec is None:
            raise Refused("no_record", host.switch_json)
        if rec["phase"] == "settled":
            raise Refused("already_settled", "nothing to recover")
        check_config(host)
        link = live_slot(host)
        if mode == "to-live":
            if link != rec["to_slot"]:
                raise Refused("use_revert", f"the link points at {link}, the record's to_slot is {rec['to_slot']}")
            if read_head(host, link) != rec["to_sha"]:
                raise Refused("head_mismatch", f"slot {link} HEAD is not to_sha")
            applied = _schema_matches(host, link)["applied"]
            # a stopped switch may have renamed the link without its fsync
            host.fsync_dir(os.path.dirname(host.live_link))
            if rec["phase"] == "switching":
                rec["phase"] = "switched"
                write_record(host, rec)
        else:
            if rec["by"] == "runner":
                if rec["from_slot"] is None:
                    raise Refused("no_from_slot", "the record names no slot to go back to")
                dest, dest_sha = rec["from_slot"], rec["from_sha"]
            else:
                dest, dest_sha = rec["to_slot"], rec["to_sha"]
            if read_head(host, dest) != dest_sha:
                raise Refused("head_mismatch", f"slot {dest} HEAD is not {dest_sha}")
            applied = _schema_matches(host, dest)["applied"]
            if units_match(host, dest):
                raise Refused("unit_mismatch", f"slot {dest} units differ from the installed ones")
            if rec["by"] == "runner":
                rec = {"phase": "switching", "from_slot": rec["to_slot"], "from_sha": rec["to_sha"],
                       "to_slot": rec["from_slot"], "to_sha": rec["from_sha"], "request_id": None,
                       "by": "recover"}
                write_record(host, rec)
            host.hook("revert_recorded")
            if link != dest:
                point_live_link(host, dest)
            else:  # visible, maybe never synced
                host.fsync_dir(os.path.dirname(host.live_link))
            host.hook("revert_linked")
            rec["phase"] = "switched"
            write_record(host, rec)
        _verify_after_restart(host, rec, applied)
        rec["phase"] = "settled"
        write_record(host, rec)
    return {"ok": True, "record": rec}


# --- CLI ---------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="apply", description=__doc__.split("\n", 1)[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check_config")
    cr = sub.add_parser("check_running")
    cr.add_argument("--phase", required=True, choices=("settled", "switched"))
    sub.add_parser("snapshot")
    st = sub.add_parser("stage")
    g = st.add_mutually_exclusive_group(required=True)
    g.add_argument("--deploy", metavar="SHA")
    g.add_argument("--rollback", metavar="SHA")
    ins = sub.add_parser("inspect")
    ins.add_argument("--live", action="store_true")
    for name in ("switch", "settle"):
        sp = sub.add_parser(name)
        sp.add_argument("sha")
        sp.add_argument("--request-id", required=True)
    sub.add_parser("init")
    rc = sub.add_parser("recover")
    g = rc.add_mutually_exclusive_group(required=True)
    g.add_argument("--to-live", dest="mode", action="store_const", const="to-live")
    g.add_argument("--revert", dest="mode", action="store_const", const="revert")
    return p


def dispatch(host: Host, args: argparse.Namespace) -> dict:
    if args.cmd == "check_config":
        return check_config(host)
    if args.cmd == "check_running":
        return check_running(host, args.phase)
    if args.cmd == "snapshot":
        return snapshot(host)
    if args.cmd == "stage":
        return stage(host, args.deploy or args.rollback, "deploy" if args.deploy else "rollback")
    if args.cmd == "inspect":
        return inspect(host, args.live)
    if args.cmd == "switch":
        return switch(host, args.sha, args.request_id)
    if args.cmd == "settle":
        return settle(host, args.sha, args.request_id)
    if args.cmd == "init":
        return init(host)
    return recover(host, args.mode)


def main(argv: list[str], host: Host | None = None) -> int:
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    host = host or Host()
    os.umask(0o022)
    try:
        result = dispatch(host, args)
        code = 0
    except Refused as exc:
        result, code = {"ok": False, "error": exc.code, "detail": exc.detail}, 1
    except OSError as exc:
        result, code = {"ok": False, "error": "os_error", "detail": str(exc)}, 1
    print(json.dumps(result, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
