"""Patrol PR G2b: the resident loop and ``verimend patrol`` (rev 31-33, Einstein rounds 55-57)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

import verimend.patrol as patrol
import verimend.patrol.loop as loop
import verimend.selection.run as selection_run
from verimend.db import connection, migrate
from verimend.patrol.checkout import Checkout
from verimend.patrol.deliver import Delivery
from verimend.targets import Target

IDLE = "\n".join(f'vllm:{c}{{model_name="{m}"}} 0' for m in ("light", "heavy")
                 for c in ("num_requests_running", "num_requests_waiting"))
BUSY = IDLE.replace(" 0", " 1")
LOOKUP = json.dumps({"paths": ["src/app.py"], "identifiers": [], "terms": ["main"]})
NO_DIFF = json.dumps({"kind": "no_difference"})


def _target(repo: str) -> Target:
    return Target(repo=repo, doc_globs=["**/*.md"], extractors={"config_keys": True}, pr_base="develop")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Checkout:
    d = tmp_path / "src-repo"
    (d / "src").mkdir(parents=True)
    (d / "README.md").write_text("# Title\n\nRun main.\n\n## Usage\n\nCall main().\n", encoding="utf-8")
    (d / "src" / "app.py").write_text("def main():\n    return 0\n", encoding="utf-8")
    _git(d, "init", "-q")
    _git(d, "add", "-A")
    _git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    return Checkout(str(d), _git(d, "rev-parse", "HEAD"))


@pytest.fixture
def db(tmp_path: Path) -> Path:
    p = tmp_path / "v.sqlite3"
    migrate(p)
    return p


class FakeGh:
    def __init__(self, heads: list[str] | None = None, error: bool = False) -> None:
        self.heads, self.error, self.calls = heads or [], error, 0

    def list_open(self, repo, limit):
        self.calls += 1
        if self.error:
            raise RuntimeError("gh")
        return [{"headRefName": h} for h in self.heads]


class FakeLexora:
    def __init__(self, answers: dict[str, str]) -> None:
        self.answers, self.calls, self.closed = answers, [], False

    def complete(self, model, messages):
        self.calls.append(model)
        return self.answers[model]

    def close(self):
        self.closed = True


def _collab(co: Checkout | None, *, gh=None, lexora=None, read_metrics=lambda: IDLE, sleep=lambda s: None,
            checkouts: list | None = None, **kw) -> loop.Collaborators:
    def fake_checkout(target, *, workdir, timeout_s):
        if checkouts is not None:
            checkouts.append(target.repo)
        return co

    return loop.Collaborators(lexora=lexora or FakeLexora({"light": LOOKUP, "heavy": NO_DIFF}),
                              read_metrics=read_metrics, caller=None, git="GIT", gh=gh or FakeGh(),
                              sleep=sleep, workdir="unused", checkout=fake_checkout, **kw)


# --- one turn ---------------------------------------------------------------------------------------------

def test_an_open_patrol_pr_skips_before_checkout(db):
    checkouts: list = []
    with connection(db) as conn:
        got = loop.run_turn(conn, _target("o/r"), _collab(None, gh=FakeGh(["verimend/patrol-x"]), checkouts=checkouts))
    assert got == loop.SKIPPED_OPEN_PR and checkouts == []


def test_an_unreadable_pr_list_skips_before_checkout(db):
    checkouts: list = []
    with connection(db) as conn:
        got = loop.run_turn(conn, _target("o/r"), _collab(None, gh=FakeGh(error=True), checkouts=checkouts))
    assert got == loop.SKIPPED_UNKNOWN and checkouts == []


def test_a_repository_with_no_sections_is_empty(db, tmp_path):
    d = tmp_path / "nodocs"
    d.mkdir()
    (d / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(d, "init", "-q")
    _git(d, "add", "-A")
    _git(d, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "c")
    co = Checkout(str(d), _git(d, "rev-parse", "HEAD"))
    lexora = FakeLexora({})
    with connection(db) as conn:
        assert loop.run_turn(conn, _target("o/r"), _collab(co, lexora=lexora)) == loop.EMPTY
    assert lexora.calls == []


def test_no_transaction_is_open_during_either_idle_wait(db, repo):
    seen: list[bool] = []
    lexora = FakeLexora({"light": LOOKUP, "heavy": NO_DIFF})
    with connection(db) as conn:
        def read_metrics():
            seen.append(conn.in_transaction)  # recorded, asserted after the turn (round 57 advisory 1)
            return IDLE

        got = loop.run_turn(conn, _target("o/r"), _collab(repo, lexora=lexora, read_metrics=read_metrics))
        recorded = conn.execute("SELECT doc_path, ordinal FROM patrol_section").fetchall()
    assert got == loop.COMPLETED
    assert lexora.calls == ["light", "heavy"]
    assert seen == [False, False]
    assert [tuple(r) for r in recorded] == [("README.md", 0)]


def test_a_check_for_another_section_raises_mismatch(db, repo, monkeypatch):
    real = loop.deliver_sections

    def swapped(conn, *, sections, check, **kw):
        check(sections[0].key.doc_path, "other text")

    monkeypatch.setattr(loop, "deliver_sections", swapped)
    with connection(db) as conn:
        with pytest.raises(loop.PatrolCheckMismatch):
            loop.run_turn(conn, _target("o/r"), _collab(repo))
        assert conn.execute("SELECT COUNT(*) FROM patrol_section").fetchone()[0] == 0
    assert real is not swapped


def test_a_second_check_of_the_same_section_raises_mismatch():
    from verimend.patrol.progress import SectionKey
    from verimend.patrol.step import Section
    s = Section(SectionKey("d.md", 0), "h", "t")
    check = loop._single_check(s, "RESULT")
    assert check("d.md", "t") == "RESULT"
    with pytest.raises(loop.PatrolCheckMismatch):
        check("d.md", "t")


def test_accepted_corrections_are_published_with_the_built_ports(db, repo, monkeypatch):
    published: list = []
    monkeypatch.setattr(loop, "deliver_sections",
                        lambda conn, **kw: Delivery("o/r", repo.commit, ("ITEM",), None, 1))
    monkeypatch.setattr(loop, "publish_corrections",
                        lambda conn, d, t, *, git, gh, now: published.append((conn.in_transaction, git, gh)))
    gh = FakeGh()
    with connection(db) as conn:
        assert loop.run_turn(conn, _target("o/r"), _collab(repo, gh=gh)) == loop.COMPLETED
    assert published == [(False, "GIT", gh)]


def test_a_connection_passes_both_no_open_transaction_checks(db, repo):
    """A real ``connection()`` conn after a real delivery: publish_corrections' own check passes."""
    from verimend.patrol.publish import SKIPPED_NOTHING, publish_corrections
    with connection(db) as conn:
        loop.run_turn(conn, _target("o/r"), _collab(repo))
        assert conn.in_transaction is False
        d = Delivery("o/r", repo.commit, (), None, 0)
        t = Target(repo="o/r", doc_globs=["**/*.md"], extractors={"config_keys": True}, pr_base="develop",
                   gate_thread="T-x")
        assert publish_corrections(conn, d, t, git=None, gh=FakeGh(), now=None).status == SKIPPED_NOTHING


# --- the loop ---------------------------------------------------------------------------------------------

class Script:
    """A fake turn that returns or raises per repository, and stops the loop after ``limit`` turns."""

    def __init__(self, stopper: loop.Stopper, outcomes: dict, limit: int) -> None:
        self.stopper, self.outcomes, self.limit, self.seen = stopper, outcomes, limit, []

    def __call__(self, target):
        self.seen.append(target.repo)
        if len(self.seen) >= self.limit:
            self.stopper.request()
        got = self.outcomes[target.repo]
        if isinstance(got, Exception):
            raise got
        return got


class RecordingStopper(loop.Stopper):
    def __init__(self) -> None:
        super().__init__()
        self.sleeps: list[tuple[int, float]] = []
        self.script: Script | None = None

    def sleep(self, seconds):
        self.sleeps.append((len(self.script.seen) if self.script else 0, seconds))  # records, never waits


def _run(db, outcomes: dict, limit: int):
    stopper = RecordingStopper()
    script = Script(stopper, outcomes, limit)
    stopper.script = script
    targets = [_target(r) for r in outcomes]
    with connection(db) as conn:
        loop.run_loop(conn, targets, script, stopper, poll_s=7.0)
    return script, stopper


@pytest.mark.parametrize("outcome", [loop.COMPLETED, loop.SKIPPED_OPEN_PR, loop.EMPTY, RuntimeError("x")])
def test_the_rotation_moves_on_after_every_outcome(db, outcome):
    script, _ = _run(db, {"o/a": outcome, "o/b": loop.COMPLETED}, limit=4)
    assert script.seen == ["o/a", "o/b", "o/a", "o/b"]


def test_a_rotation_without_completed_work_sleeps_once(db):
    script, stopper = _run(db, {"o/a": loop.SKIPPED_OPEN_PR, "o/b": loop.SKIPPED_OPEN_PR}, limit=4)
    assert script.seen == ["o/a", "o/b", "o/a", "o/b"]
    assert stopper.sleeps == [(2, 7.0), (4, 7.0)]  # once per rotation, none between its turns


def test_a_rotation_with_completed_work_does_not_sleep(db):
    _, stopper = _run(db, {"o/a": loop.SKIPPED_OPEN_PR, "o/b": loop.COMPLETED}, limit=4)
    assert stopper.sleeps == []


@pytest.mark.parametrize("where", ["deliver", "publish", "before_step_4"])
def test_failures_in_step_4_still_sleep_once_per_rotation(db, repo, monkeypatch, where):
    def boom(*a, **kw):
        raise RuntimeError(where)

    if where == "deliver":
        monkeypatch.setattr(loop, "deliver_sections", boom)
    elif where == "publish":
        monkeypatch.setattr(loop, "deliver_sections",
                            lambda conn, **kw: Delivery(kw["repo"], repo.commit, ("ITEM",), None, 1))
        monkeypatch.setattr(loop, "publish_corrections", boom)
    stopper = RecordingStopper()
    seen: list[str] = []

    def turn(target):
        seen.append(target.repo)
        stopper.script = SimpleNamespace(seen=seen)
        if len(seen) >= 4:
            stopper.request()
        if where == "before_step_4":
            raise RuntimeError("checkout")
        with connection(db) as c2:
            return loop.run_turn(c2, target, _collab(repo))

    with connection(db) as conn:
        loop.run_loop(conn, [_target("o/a"), _target("o/b")], turn, stopper, poll_s=7.0)
    assert seen == ["o/a", "o/b", "o/a", "o/b"]
    assert stopper.sleeps == [(2, 7.0), (4, 7.0)]


def test_a_restart_continues_after_the_last_completed_repository(db):
    from datetime import datetime, timezone
    from verimend.patrol.progress import SectionKey, record_completion
    with connection(db) as conn:
        record_completion(conn, "o/a", SectionKey("d.md", 0), "h", "c" * 40, datetime.now(timezone.utc), [])
    script, _ = _run(db, {"o/a": loop.COMPLETED, "o/b": loop.COMPLETED}, limit=1)
    assert script.seen == ["o/b"]


def test_sigterm_during_a_turn_lets_it_finish_and_starts_no_other(db):
    stopper = loop.Stopper()
    seen: list[str] = []

    def turn(target):
        seen.append(target.repo)
        stopper.request()  # SIGTERM arrives mid-turn
        seen.append("finished")
        return loop.COMPLETED

    with connection(db) as conn:
        loop.run_loop(conn, [_target("o/a"), _target("o/b")], turn, stopper)
    assert seen == ["o/a", "finished"]


def test_the_sleep_raises_shutdown_once_requested():
    s = loop.Stopper()
    s.sleep(0)
    s.request()
    with pytest.raises(loop.PatrolShutdown):
        s.sleep(60)
    assert not issubclass(loop.PatrolShutdown, Exception)


# --- the command ------------------------------------------------------------------------------------------

def _settings(tmp_path: Path, **kw):
    targets = tmp_path / "targets.yaml"
    targets.write_text("version: 1\ntargets:\n  - repo: o/a\n    doc_globs: ['**/*.md']\n"
                       "    extractors: {config_keys: true}\n    pr_base: develop\n", encoding="utf-8")
    base = dict(db_path=tmp_path / "v.sqlite3", targets_path=targets, lexora_url="http://lexora.test",
                lexora_timeout_s=5.0, patrol_metrics_url="http://metrics.test/metrics",
                patrol_workdir=tmp_path / "patrol")
    base.update(kw)
    return SimpleNamespace(**base)


class Closable:
    def __init__(self, log, name, *a, **kw):
        self.log, self.name = log, name
        log.append(f"build {name}")

    def __call__(self):
        return BUSY

    def close(self):
        self.log.append(f"close {self.name}")


def _on(monkeypatch):
    monkeypatch.setattr(patrol, "ENABLED", True)
    monkeypatch.setattr(selection_run, "ENABLED", True)
    monkeypatch.setattr(loop, "build_ports", lambda: ("GIT", FakeGh()))


def _never(*a, **kw):
    raise AssertionError("must not be called")


def test_switches_off_exits_0_before_any_patrol_work(tmp_path, monkeypatch):
    lines: list[str] = []
    monkeypatch.setattr(loop, "run_turn", _never)
    got = loop.patrol_main(_settings(tmp_path), out=lines.append, install_signal=_never, make_lexora=_never,
                           make_metrics=_never, make_caller=_never, loop=_never)
    assert got == 0
    assert len(lines) == 1 and lines[0].startswith("patrol startup: patrol=off selection=off")


def test_missing_settings_print_names_only(tmp_path, monkeypatch):
    _on(monkeypatch)
    lines: list[str] = []
    got = loop.patrol_main(_settings(tmp_path, lexora_url=None, patrol_metrics_url=""), out=lines.append,
                           install_signal=_never, make_lexora=_never, make_metrics=_never, make_caller=_never)
    assert got == loop.EXIT_MISSING_SETTINGS
    assert lines[-1] == "patrol: missing settings: lexora_url, patrol_metrics_url"


def test_a_partial_startup_closes_what_was_built(tmp_path, monkeypatch):
    _on(monkeypatch)
    log: list[str] = []

    def broken_metrics(*a, **kw):
        raise RuntimeError("metrics")

    with pytest.raises(RuntimeError):
        loop.patrol_main(_settings(tmp_path), out=lambda s: None, install_signal=lambda s: None,
                         make_lexora=lambda *a: Closable(log, "lexora"), make_metrics=broken_metrics,
                         make_caller=_never)
    assert log == ["build lexora", "close lexora"]


def test_sigterm_during_a_busy_wait_exits_0_and_writes_nothing(tmp_path, monkeypatch, repo):
    _on(monkeypatch)
    log: list[str] = []
    stopper = loop.Stopper()
    lexora = FakeLexora({})
    monkeypatch.setattr(loop, "checkout", lambda target, **kw: repo)
    monkeypatch.setattr(loop.Collaborators, "__init__", _collab_init_with_checkout(repo, lexora))

    class BusyThenSigterm(Closable):
        def __call__(self):
            log.append("poll")
            stopper.request()  # SIGTERM after the first poll
            return BUSY

    settings = _settings(tmp_path)
    got = loop.patrol_main(settings, out=lambda s: None, stopper=stopper, install_signal=lambda s: None,
                           make_lexora=lambda *a: Closable(log, "lexora"),
                           make_metrics=lambda *a: BusyThenSigterm(log, "metrics"),
                           make_caller=lambda *a: Closable(log, "caller"))
    assert got == 0
    assert lexora.calls == []
    assert log.count("poll") == 1
    assert {"close lexora", "close metrics", "close caller"} <= set(log)
    with connection(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM patrol_section").fetchone()[0] == 0


def _collab_init_with_checkout(co, lexora):
    """Keep patrol_main's wiring but use the local repository and a recording LLM."""
    real = loop.Collaborators.__init__

    def init(self, **kw):
        kw["checkout"] = lambda target, **_: co
        kw["lexora"] = lexora
        real(self, **kw)

    return init


def test_the_cli_has_a_patrol_command(monkeypatch):
    import verimend.__main__ as cli
    called: list = []
    monkeypatch.setattr("verimend.patrol.loop.patrol_main", lambda s: called.append(s) or 0)
    assert cli.main(["patrol"]) == 0 and len(called) == 1
