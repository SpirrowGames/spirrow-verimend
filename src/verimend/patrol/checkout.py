"""The patrol's checkout for checking: a persistent bare mirror per repository, the commit to
check, its Markdown documents and ``changed_since`` (patrol PR G2a; rev 30 items 4-5 in
T-verimend-simple-llm-patrol, Einstein round 54 advisories 1-3).

Nothing outside the tests calls this; both switches stay off.

Mirror (items 4, advisories 1-2): :func:`checkout` keeps one bare repository per target under
``workdir`` and fetches only ``refs/heads/<target.pr_base>`` into ``refs/remotes/origin/<pr_base>``, so
the patrol checks the branch it sends PRs to. The remote is
:func:`verimend.patrol.adapters.github_remote_url`, the one the publication workspace uses, named on
the command line and never written into the mirror's configuration
(tests/test_patrol_g2a.py::test_the_mirror_config_holds_no_remote_url). The two lifecycles stay
apart: :class:`~verimend.patrol.adapters.GitWorkspace` is a throwaway clone for one publication, this
mirror persists between turns. A fetch that fails raises :class:`CheckoutError`; the ref fetched
earlier is never returned as a successful refresh
(::test_the_mirror_follows_the_branch_and_a_failed_refresh_raises). An unset ``pr_base`` raises too.

Documents (item 4): :func:`doc_paths` is every regular file :func:`verimend.patrol.check.git_files`
lists that :func:`~verimend.patrol.check.is_doc` accepts and that ends in ``.md``, because
:func:`verimend.patrol.sections.split_sections` reads Markdown only (::test_doc_paths_keeps_only_markdown).
The target's ``doc_globs`` / ``exclude_globs`` are not applied here.

``changed_since`` (item 5, advisory 3): as :func:`verimend.patrol.progress.order_sections` documents
it, ``changed_since(commit)`` gives the paths changed between ``commit`` and the checked commit, or
``None`` when they cannot be compared. Here that is ``git diff --name-only -z --no-renames``, so a
rename lists both its old and new path, no path is quoted, and paths decode as ``git_files`` decodes
them (::test_changed_since_lists_both_rename_sides_deletions_and_non_ascii_paths). A commit the
mirror does not hold, or one that is not a hex object name, gives ``None``
(::test_changed_since_is_none_for_an_unknown_commit).
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from verimend.patrol.adapters import github_remote_url
from verimend.patrol.check import git_files, is_doc
from verimend.targets import Target

_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_BRANCH = re.compile(r"\A[A-Za-z0-9_][A-Za-z0-9_./-]*\Z")
_HEX = re.compile(r"\A[0-9a-f]{4,64}\Z")


class CheckoutError(RuntimeError):
    pass


@dataclass(frozen=True)
class Checkout:
    repo_dir: str
    commit: str


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _git(git_dir: str, *args: str, timeout_s: float) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", "--git-dir", git_dir, *args], capture_output=True, env=_env(),
                          timeout=timeout_s, check=False)


def checkout(target: Target, *, workdir: Path | str, timeout_s: float,
             remote_url: Callable[[str], str] = github_remote_url) -> Checkout:
    repo, base = target.repo, target.pr_base
    if not _REPO.match(repo) or ".." in repo:
        raise CheckoutError("refused repo")
    if base is None or not _BRANCH.match(base) or ".." in base or base.endswith((".", "/", ".lock")):
        raise CheckoutError("refused or unset pr_base")
    mirror = str(Path(workdir) / (repo.replace("/", "__") + ".git"))
    if not os.path.isdir(mirror):
        os.makedirs(os.path.dirname(mirror), exist_ok=True)
        cp = subprocess.run(["git", "init", "--bare", "-q", mirror], capture_output=True, env=_env(),
                            timeout=timeout_s, check=False)
        if cp.returncode != 0:
            raise CheckoutError("git init failed")
    ref = f"refs/remotes/origin/{base}"
    cp = _git(mirror, "fetch", "-q", "--no-tags", "--", remote_url(repo), f"+refs/heads/{base}:{ref}",
              timeout_s=timeout_s)
    if cp.returncode != 0:
        raise CheckoutError(f"fetch failed ({cp.returncode})")
    cp = _git(mirror, "rev-parse", "--verify", "-q", f"{ref}^{{commit}}", timeout_s=timeout_s)
    if cp.returncode != 0:
        raise CheckoutError("no commit at the fetched branch")
    return Checkout(mirror, cp.stdout.decode("ascii").strip())


def doc_paths(repo_dir: str, commit: str) -> list[str]:
    return [p for p in git_files(repo_dir, commit) if is_doc(p) and p.lower().endswith(".md")]


def changed_since(repo_dir: str, new_commit: str, *, timeout_s: float = 120.0) -> Callable[[str], set[str] | None]:
    def changed(commit: str) -> set[str] | None:
        if not _HEX.match(commit):
            return None
        cp = _git(repo_dir, "diff", "--name-only", "-z", "--no-renames", commit, new_commit, "--",
                  timeout_s=timeout_s)
        if cp.returncode != 0:
            return None
        return {p.decode("utf-8", "surrogateescape") for p in cp.stdout.split(b"\0") if p}

    return changed
