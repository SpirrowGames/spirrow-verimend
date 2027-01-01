"""The resident patrol loop and the ``verimend patrol`` command (patrol PR G2b; rev 31-33 in
T-verimend-simple-llm-patrol, msg-1372 / msg-1374 / msg-1377, Einstein rounds 55-57).

Nothing turns this on: both switches stay off (:data:`verimend.patrol.ENABLED`,
:data:`verimend.selection.run.ENABLED`), so :func:`patrol_main` returns 0 right after the startup line,
having made no network, LLM, git or ``gh`` call
(tests/test_patrol_g2b.py::test_switches_off_exits_0_before_any_patrol_work).

One turn (:func:`run_turn`) is one section of one repository:

1. The open-PR check runs before checkout, with only ``gh`` and the repository name, so a skipped
   repository is not fetched (::test_an_open_patrol_pr_skips_before_checkout). The publication-time
   check inside :func:`~verimend.patrol.publish.publish_corrections` stays as well.
2. :func:`~verimend.patrol.checkout.checkout` at the target's ``pr_base`` tip.
3. The ``.md`` documents are split into sections and the first one :func:`order_sections` gives is taken;
   none at all is ``empty`` (::test_a_repository_with_no_sections_is_empty).
4. a. :func:`~verimend.patrol.check.check_section` runs with no transaction open, so both idle waits
      happen with nothing locked (::test_no_transaction_is_open_during_either_idle_wait).
   b. :func:`~verimend.patrol.deliver.deliver_sections` gets that one section and a ``check`` that
      returns 4a's result once, for that section only; any other call raises
      :class:`PatrolCheckMismatch` (::test_a_check_for_another_section_raises_mismatch). G2b passes the
      same section and the same checkout through 4a and 4b and does no other checkout between them;
      the key guard protects against the delivery adapter substituting another section.
   c. If anything was accepted, :func:`publish_corrections` with the ports from ``build_ports()``.

Every turn runs on the one connection :func:`patrol_main` opens for the whole loop; a turn that fails
inside a delivery transaction leaves it rolled back and closed, so the next turn's idle waits again run with
no transaction open (::test_a_failed_delivery_leaves_the_shared_connection_usable).

Rotation (:func:`run_loop`): after every turn, whatever its outcome or exception, the loop moves to
:func:`~verimend.patrol.progress.repo_after` (::test_the_rotation_moves_on_after_every_outcome). An
exception logs its class name only and has no sleep of its own. One in-memory flag records whether any
turn of the current rotation *completed* step 4 (4a-4c, publish included, with no exception escaping);
when the rotation returns to its first repository without one, the loop sleeps ``poll_s`` once
(::test_a_rotation_without_completed_work_sleeps_once, ::test_failures_in_step_4_still_sleep_once_per_rotation).

Shutdown: SIGTERM only assigns a flag (no lock is taken in the handler). The loop checks it before each
turn, and every sleep goes through :meth:`Stopper.sleep`, which polls the flag in bounded slices and raises
:class:`PatrolShutdown` (a ``BaseException``, so the ``except Exception`` blocks of ``wait_until_idle`` and
``check_section`` let it through) once it is set.
SIGTERM never interrupts a publication in progress; idle waits stay interruptible
(::test_sigterm_during_a_turn_lets_it_finish_and_starts_no_other,
::test_sigterm_during_a_busy_wait_exits_0_and_writes_nothing).
"""

from __future__ import annotations

import logging
import signal
import sqlite3
import time
from collections.abc import Callable, Sequence
from contextlib import ExitStack, closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from verimend.db import connection
from verimend.db import migrate as run_migrations
from verimend.ops import LockBusy, run_lock
from verimend.patrol.check import CheckResult, check_section, git_files, git_reader
from verimend.patrol.checkout import Checkout, changed_since, checkout, doc_paths
from verimend.patrol.deliver import deliver_sections
from verimend.patrol.idle import POLL_S
from verimend.patrol.lexora import PatrolLexora
from verimend.patrol.metrics import HttpMetricsReader
from verimend.patrol.progress import initial_repo, order_sections, repo_after
from verimend.patrol.publish import BRANCH_PREFIX, _list_complete, publish_corrections
from verimend.patrol.sections import split_sections
from verimend.patrol.step import Section, to_step_sections
from verimend.patrol.wiring import build_ports, startup_line
from verimend.selection.caller import NaysayerCaller
from verimend.selection.run import run_selection_batch
from verimend.targets import Target, load_targets

_log = logging.getLogger(__name__)

COMPLETED = "completed"
SKIPPED_OPEN_PR = "skipped_open_pr"
SKIPPED_UNKNOWN = "skipped_unknown"
EMPTY = "empty"
FAILED = "failed"

EXIT_LOCKED = 3
EXIT_MISSING_SETTINGS = 2
CHECKOUT_TIMEOUT_S = 600.0
TICK_S = 0.5


class PatrolShutdown(BaseException):
    """Raised from a sleep once shutdown was requested; not an ``Exception`` on purpose."""


class PatrolCheckMismatch(RuntimeError):
    """``deliver_sections`` asked for a check other than the one section 4a checked."""


class Stopper:
    """Shutdown request plus the one sleep every wait of the loop goes through.

    The signal handler (:meth:`request`) only assigns a plain ``bool``. It takes no lock: a
    ``threading.Event`` would, and a handler that runs while the main thread holds that same lock inside
    ``Event.wait()`` would never get it (PR-gate round 1, finding 1). :meth:`sleep` therefore polls the
    flag in slices of at most ``tick_s`` instead of waiting on an event, so a request made during a sleep
    is seen within one slice (tests/test_patrol_g2b.py::test_a_request_during_a_sleep_slice_raises_after_it,
    ::test_a_real_signal_during_a_sleep_raises_shutdown, ::test_the_stopper_holds_no_lock).
    """

    def __init__(self, *, tick_s: float = TICK_S, clock: Callable[[], float] = time.monotonic,
                 nap: Callable[[float], None] = time.sleep) -> None:
        self._requested = False
        self._tick_s, self._clock, self._nap = tick_s, clock, nap

    def request(self, *_: Any) -> None:
        """The signal handler: it only assigns the flag, and raises nothing."""
        self._requested = True

    @property
    def requested(self) -> bool:
        return self._requested

    def sleep(self, seconds: float) -> None:
        """Sleep ``seconds``, or raise :class:`PatrolShutdown` at the first slice boundary after a request."""
        deadline = self._clock() + seconds
        while True:
            if self._requested:
                raise PatrolShutdown()
            remaining = deadline - self._clock()
            if remaining <= 0:
                return
            self._nap(min(self._tick_s, remaining))


@dataclass
class Collaborators:
    lexora: Any
    read_metrics: Callable[[], str]
    caller: Any
    git: Any
    gh: Any
    sleep: Callable[[float], None]
    workdir: Path | str
    timeout_s: float = CHECKOUT_TIMEOUT_S
    now: Callable[[], datetime] = field(default=lambda: datetime.now(timezone.utc))
    checkout: Callable[..., Checkout] = checkout
    select: Callable[..., Any] = run_selection_batch


def open_patrol_pr(gh: Any, repo: str) -> bool | None:
    """Whether ``repo`` has an open patrol PR -- the check ``publish_corrections`` makes; ``None`` when unknown."""
    prs = _list_complete(gh, repo)
    if prs is None:
        return None
    return any(str(p.get("headRefName", "")).startswith(BRANCH_PREFIX) for p in prs)


def _sections(co: Checkout) -> list[Section]:
    read = git_reader(co.repo_dir, co.commit)
    out: list[Section] = []
    for doc in doc_paths(co.repo_dir, co.commit):
        text = read(doc)
        if text is not None:
            out.extend(to_step_sections(doc, split_sections(text)))
    return out


def _single_check(section: Section, result: CheckResult) -> Callable[[str, str], CheckResult]:
    used: list[bool] = []

    def check(doc_path: str, text: str) -> CheckResult:
        if used or doc_path != section.key.doc_path or text != section.text:
            raise PatrolCheckMismatch("deliver_sections asked for a check 4a did not make")
        used.append(True)
        return result

    return check


def run_turn(conn: sqlite3.Connection, target: Target, c: Collaborators) -> str:
    has_pr = open_patrol_pr(c.gh, target.repo)
    if has_pr is None:
        return SKIPPED_UNKNOWN
    if has_pr:
        return SKIPPED_OPEN_PR
    co = c.checkout(target, workdir=c.workdir, timeout_s=c.timeout_s)
    sections = _sections(co)
    if not sections:
        return EMPTY
    by_key = {s.key: s for s in sections}
    first = order_sections(conn, target.repo, list(by_key), changed_since(co.repo_dir, co.commit))[0]
    section = by_key[first]
    # 4a: no transaction is open here, so both idle waits hold nothing
    result = check_section(
        lexora=c.lexora, read_metrics=c.read_metrics, sleep=c.sleep,
        files=git_files(co.repo_dir, co.commit), read=git_reader(co.repo_dir, co.commit),
        doc_path=section.key.doc_path, section_text=section.text,
    )
    # 4b
    delivery = deliver_sections(
        conn, repo=target.repo, commit=co.commit, sections=[section], check=_single_check(section, result),
        select=c.select, caller=c.caller, now=c.now,
    )
    # 4c
    if delivery.accepted_items:
        publish_corrections(conn, delivery, target, git=c.git, gh=c.gh, now=c.now)
    return COMPLETED


def run_loop(
    conn: sqlite3.Connection,
    targets: Sequence[Target],
    turn: Callable[[Target], str],
    stopper: Stopper,
    *,
    poll_s: float = POLL_S,
) -> None:
    """Rotate until shutdown is requested; returns at a turn boundary, or ``PatrolShutdown`` escapes a sleep."""
    repos = [t.repo for t in targets]
    by_repo = {t.repo: t for t in targets}
    repo = initial_repo(conn, repos)
    start, worked = repo, False
    while not stopper.requested:
        try:
            outcome = turn(by_repo[repo])
        except Exception as exc:  # noqa: BLE001 - one failing repository must not hold the patrol
            outcome = FAILED
            _log.warning("patrol turn failed: %s", type(exc).__name__)
        _log.info("patrol turn: %s", outcome)
        worked = worked or outcome == COMPLETED
        repo = repo_after(repos, repo)
        if repo == start:
            if not worked:
                stopper.sleep(poll_s)
            worked = False


def _missing(settings: Any) -> list[str]:
    return [n for n in ("lexora_url", "patrol_metrics_url") if not getattr(settings, n)]


def patrol_main(
    settings: Any,
    *,
    out: Callable[[str], None] = print,
    stopper: Stopper | None = None,
    install_signal: Callable[[Stopper], None] | None = None,
    make_lexora: Callable[..., Any] = PatrolLexora,
    make_metrics: Callable[..., Any] = HttpMetricsReader,
    make_caller: Callable[..., Any] = NaysayerCaller,
    loop: Callable[..., None] = run_loop,
) -> int:
    try:
        with run_lock(settings.db_path):
            targets = load_targets(settings.targets_path).targets
            out(startup_line(targets))
            ports = build_ports()
            if ports is None:
                return 0
            missing = _missing(settings)
            if missing:
                out("patrol: missing settings: " + ", ".join(missing))
                return EXIT_MISSING_SETTINGS
            git, gh = ports
            stopper = stopper or Stopper()
            (install_signal or _install_sigterm)(stopper)
            run_migrations(settings.db_path)
            with ExitStack() as stack:
                # each HTTP object is owned by the stack from the moment it is built
                lexora = stack.enter_context(closing(make_lexora(settings.lexora_url, settings.lexora_timeout_s)))
                metrics = stack.enter_context(closing(make_metrics(settings.patrol_metrics_url,
                                                                   settings.lexora_timeout_s)))
                caller = stack.enter_context(closing(make_caller(settings.lexora_url)))
                conn = stack.enter_context(connection(settings.db_path))
                c = Collaborators(lexora=lexora, read_metrics=metrics, caller=caller, git=git, gh=gh,
                                  sleep=stopper.sleep, workdir=settings.patrol_workdir)
                try:
                    loop(conn, targets, lambda t: run_turn(conn, t, c), stopper)
                except PatrolShutdown:
                    pass
            return 0
    except LockBusy:
        out("patrol: another process holds the run lock")
        return EXIT_LOCKED


def _install_sigterm(stopper: Stopper) -> None:
    signal.signal(signal.SIGTERM, stopper.request)
