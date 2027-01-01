"""Patrol PR G: the uncalled wiring helpers (rev 28 in T-verimend-simple-llm-patrol, Einstein round 52)."""

from __future__ import annotations

import ast
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import pytest

import verimend.patrol as patrol
import verimend.selection.run as selection_run
from verimend.patrol import publish as pb
from verimend.patrol import wiring
from verimend.patrol.deliver import Delivery
from verimend.targets import Target

REPO = "o/r"
MARKER = "T-zz-marker-7f3q"


class _Recorder:
    """Stands in for an adapter class: records construction, and any method call fails the test."""

    def __init__(self, log: list[str], name: str) -> None:
        log.append(name)
        self._name = name

    def __getattr__(self, attr):
        raise AssertionError(f"{self._name}.{attr} was used")


@pytest.fixture
def built(monkeypatch) -> list[str]:
    log: list[str] = []
    monkeypatch.setattr(wiring, "GitWorkspace", lambda: _Recorder(log, "git"))
    monkeypatch.setattr(wiring, "GhCli", lambda: _Recorder(log, "gh"))
    return log


def _switches(monkeypatch, patrol_on: bool, selection_on: bool) -> None:
    monkeypatch.setattr(patrol, "ENABLED", patrol_on)
    monkeypatch.setattr(selection_run, "ENABLED", selection_on)


def _target(repo: str = REPO, **kw) -> Target:
    return Target(**{"repo": repo, "doc_globs": ["**/*.md"], "extractors": {"config_keys": True}, "pr_base": "develop", **kw})


def test_both_switches_are_off_by_default():
    assert patrol.ENABLED is False and selection_run.ENABLED is False


@pytest.mark.parametrize("patrol_on,selection_on", [(False, False), (True, False), (False, True)])
def test_build_ports_builds_nothing_unless_both_switches_are_on(monkeypatch, built, patrol_on, selection_on):
    _switches(monkeypatch, patrol_on, selection_on)
    assert wiring.build_ports() is None
    assert built == []


def test_build_ports_builds_both_when_both_switches_are_on(monkeypatch, built):
    _switches(monkeypatch, True, True)
    ports = wiring.build_ports()
    assert ports is not None and len(ports) == 2
    assert built == ["git", "gh"]


def test_build_ports_reads_the_switches_at_call_time(monkeypatch, built):
    _switches(monkeypatch, True, True)
    assert wiring.build_ports() is not None
    monkeypatch.setattr(selection_run, "ENABLED", False)
    assert wiring.build_ports() is None


def test_the_real_adapters_are_built_when_both_are_on(monkeypatch):
    _switches(monkeypatch, True, True)
    git, gh = wiring.build_ports()
    from verimend.patrol.adapters import GhCli, GitWorkspace
    assert isinstance(git, GitWorkspace) and isinstance(gh, GhCli)


def test_an_unset_gate_thread_still_refuses_with_the_built_ports(monkeypatch, built):
    _switches(monkeypatch, True, True)
    git, gh = wiring.build_ports()
    conn = sqlite3.connect(":memory:")
    got = pb.publish_corrections(conn, Delivery(REPO, "a" * 40, (), None, 1), _target(gate_thread=None),
                                 git=git, gh=gh, now=lambda: datetime(2027, 1, 1, tzinfo=timezone.utc))
    assert got.status == pb.SKIPPED_NO_GATE  # and _Recorder fails the test if either port was touched


@pytest.mark.parametrize("patrol_on,selection_on", [(False, False), (True, False), (False, True), (True, True)])
def test_the_startup_line_reports_each_target_and_never_the_value(monkeypatch, patrol_on, selection_on):
    _switches(monkeypatch, patrol_on, selection_on)
    line = wiring.startup_line([_target("o/with", gate_thread=MARKER), _target("o/without")])
    assert "\n" not in line and "\r" not in line
    assert MARKER not in line
    states = dict(re.findall(r"(o/\w+)=(\w+)", line))
    assert states == {"o/with": "set", "o/without": "unset"}
    fields = dict(re.findall(r"\b(patrol|selection)=(\w+)", line))
    assert fields == {"patrol": "on" if patrol_on else "off", "selection": "on" if selection_on else "off"}


# --- wiring.py's import rule (rev 28 item 1, Einstein round 52 Adv-2) ---

_NEVER = ("verimend.mender", "verimend.decide", "verimend.collector")
_SELECTION = "verimend.selection"
_ALLOWED = "verimend.selection.run"


def _within(name: str, mod: str) -> bool:
    return name == mod or name.startswith(mod + ".")


def _imported(source: str, package: str) -> set[str]:
    """Each imported name, fully qualified: ``import a.b`` gives ``a.b``; ``from a import b, c`` gives
    ``a.b`` and ``a.c`` (every alias, so importing run and batch together is two names). A relative import
    is resolved against ``package``."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = package.split(".")
                keep = len(parts) - (node.level - 1)
                base = ".".join(parts[:keep]) if keep > 0 else ""
                module = ".".join(x for x in (base, node.module) if x)
            else:
                module = node.module or ""
            names.update(f"{module}.{a.name}" if module else a.name for a in node.names)
    return names


def _violations(source: str, package: str) -> set[str]:
    bad = set()
    for n in _imported(source, package):
        if any(_within(n, m) for m in _NEVER):
            bad.add(n)
        elif _within(n, _SELECTION) and not _within(n, _ALLOWED) and n != _SELECTION:
            bad.add(n)
        elif n == _SELECTION:  # ``import verimend.selection`` alone would reach every submodule's name
            bad.add(n)
    return bad


@pytest.mark.parametrize("src", [
    "import verimend.selection.run as selection_run\n",
    "from verimend.selection import run\n",
    "from ..selection import run\n",
    "from ..selection.run import ENABLED\n",
    "from . import adapters\n",
    "import json\n",
])
def test_the_wiring_guard_passes_allowed_imports(src):
    assert _violations(src, wiring.__package__) == set()


@pytest.mark.parametrize("src", [
    "from verimend.selection import run, batch\n",
    "from ..selection import guard\n",
    "import verimend.selection.runner\n",
    "from verimend.selection import runner\n",
    "import verimend.selection\n",
    "from verimend import selection\n",
    "from verimend import mender\n",
    "def f():\n    import verimend.decide.stage\n",
    "from ..collector.facts import x\n",
])
def test_the_wiring_guard_catches_every_forbidden_form(src):
    assert _violations(src, wiring.__package__)


def test_wiring_imports_only_selection_run_from_selection():
    assert _violations(Path(wiring.__file__).read_text(encoding="utf-8"), wiring.__package__) == set()
