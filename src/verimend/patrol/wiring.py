"""Where the patrol builds its real git and GitHub adapters (patrol PR G; rev 28 in
T-verimend-simple-llm-patrol, endorsed by Einstein in round 52).

Nothing outside the tests calls this module yet; both switches stay off
(:data:`verimend.patrol.ENABLED`, :data:`verimend.selection.run.ENABLED`). Writing the startup line
when the patrol starts, and handing the ports from :func:`build_ports` to
:func:`verimend.patrol.publish.publish_corrections`, are the resident loop's work (PR G2).

- :func:`build_ports` is the one place that constructs :class:`GitWorkspace` / :class:`GhCli`. It reads
  both switches when it is called and builds neither adapter unless both are on
  (tests/test_patrol_g.py::test_build_ports_builds_nothing_unless_both_switches_are_on).
- :func:`startup_line` reports the two switch states and, per target, only whether ``gate_thread`` is set,
  never its value (::test_the_startup_line_reports_each_target_and_never_the_value).

Imports: from :mod:`verimend.selection` this module imports only :mod:`verimend.selection.run`, the single
source of the second switch, and nothing from ``mender``, ``decide`` or ``collector``
(::test_wiring_imports_only_selection_run_from_selection).
"""

from __future__ import annotations

from collections.abc import Sequence

import verimend.patrol as patrol
import verimend.selection.run as selection_run
from verimend.patrol.adapters import GhCli, GitWorkspace
from verimend.targets import Target


def build_ports() -> tuple[GitWorkspace, GhCli] | None:
    if not (patrol.ENABLED and selection_run.ENABLED):
        return None
    return GitWorkspace(), GhCli()


def _state(on: bool) -> str:
    return "on" if on else "off"


def startup_line(targets: Sequence[Target]) -> str:
    gates = " ".join(f"{t.repo}={'set' if t.gate_thread else 'unset'}" for t in targets)
    return (f"patrol startup: patrol={_state(bool(patrol.ENABLED))} "
            f"selection={_state(bool(selection_run.ENABLED))} gate_thread:[{gates}]")
