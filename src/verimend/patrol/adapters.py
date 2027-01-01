"""Real git and ``gh`` adapters for the patrol publisher's ports (patrol PR F; rev 24 as amended by
rev 25 in T-verimend-simple-llm-patrol, endorsed by Einstein).

Nothing outside the tests constructs these; both off switches stay off and ``gate_thread`` stays
unset. This module imports nothing from ``verimend.mender``, ``decide``, ``collector`` or
``selection``.

:class:`GitWorkspace` implements :class:`verimend.patrol.publish.Workspace` without a working tree.
Documents are read and written only as git objects at the checked commit, so no path from the
repository is ever opened on the filesystem and a committed symlink cannot send a read or a write
outside the workspace (tests/test_patrol_f.py::test_symlinks_and_bad_paths_are_refused):

- every path is first refused if it is empty, absolute, holds a backslash or NUL, or has an empty,
  ``.`` or ``..`` component;
- then ``git --literal-pathspecs ls-tree -z`` at the checked commit must return exactly one entry whose
  whole path equals the requested one and whose mode is ``100644`` or ``100755``. A symlink is
  ``120000``, a directory is a tree, a path under a symlinked directory has no entry; all are refused.
  The blob is then read by the object id the adapter's private index holds at that exact path, which
  is the checked commit's entry until a write replaces it; the index is the only record of staged
  content (::test_a_pathspec_metacharacter_name_is_read_literally,
  ::test_the_same_instance_can_be_prepared_again);
- a write stores the new blob with ``hash-object -w --stdin`` and records it, with the original mode,
  in an index of the adapter's own (``GIT_INDEX_FILE``) initialised by ``read-tree <commit>``.
  ``write-tree`` and ``commit-tree -p <commit>`` build the commit, so every unchanged entry survives
  and the parent is the checked commit (::test_the_commit_keeps_every_other_entry_and_its_parent).

The push names ``<commit>:refs/heads/<branch>`` with no ``+`` and no ``--force``; git may still accept
it as a fast-forward or an up-to-date no-op, and a push git refuses raises
(::test_a_refused_push_raises_and_nothing_is_forced). Cleanup removes only the directory
:meth:`GitWorkspace.prepare` created (::test_cleanup_removes_only_its_own_directory).

:class:`GhCli` implements :class:`verimend.patrol.publish.GitHub` with ``gh pr list`` and
``gh pr create`` only. The listing is returned in the shape ``gh pr list --json`` gives, which is
what ``publish._reconcile`` reads; a listing that is not a JSON list of records of that shape raises,
and no record is dropped, so ``publish`` still counts the full list against its limit
(::test_a_malformed_listing_raises, ::test_a_null_head_repository_still_counts).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from typing import Any

TIMEOUT_S = 120
_REGULAR = ("100644", "100755")
_SHA = re.compile(r"\A(?:[0-9a-f]{40}|[0-9a-f]{64})\Z")
_REPO = re.compile(r"\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
_PR_URL = re.compile(r"\Ahttps://github\.com/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)\Z")
_LIST_FIELDS = "baseRefName,headRefName,headRefOid,headRepository,headRepositoryOwner,url"

Runner = Callable[..., "subprocess.CompletedProcess[bytes]"]


class AdapterError(RuntimeError):
    pass


def _default_runner(argv: Sequence[str], *, input: bytes | None = None, env: Mapping[str, str] | None = None,
                    timeout: float = TIMEOUT_S) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(list(argv), input=input, env=dict(env) if env is not None else None,
                          capture_output=True, timeout=timeout, check=False)


def _check_path(path: str) -> None:
    if (not path or path.startswith("/") or "\\" in path or "\0" in path
            or re.match(r"\A[A-Za-z]:", path)
            or any(part in ("", ".", "..") for part in path.split("/"))):
        raise AdapterError(f"refused path: {path!r}")


def github_remote_url(repo: str) -> str:
    """The remote both the publication workspace and the patrol's checkout mirror fetch from
    (:mod:`verimend.patrol.checkout`). It carries no credential."""
    return f"https://github.com/{repo}.git"


def _rm_readonly(func, path, _exc) -> None:  # git pack files are read-only on Windows
    os.chmod(path, stat.S_IWRITE)
    func(path)


def _rmtree(path: str) -> None:
    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=_rm_readonly)
    else:
        shutil.rmtree(path, onerror=_rm_readonly)


class GitWorkspace:
    """A bare, throwaway clone of one repository. Every method raises on failure."""

    def __init__(self, *, remote_url: Callable[[str], str] = github_remote_url, runner: Runner = _default_runner,
                 author: tuple[str, str] = ("Verimend patrol", "verimend-patrol@users.noreply.github.com"),
                 timeout: float = TIMEOUT_S) -> None:
        self._remote_url = remote_url
        self._runner = runner
        self._author = author
        self._timeout = timeout
        self._dir: str | None = None
        self._url: str | None = None
        self._commit: str | None = None

    # -- plumbing ------------------------------------------------------------------------------
    def _git(self, *args: str, input: bytes | None = None, ok: tuple[int, ...] = (0,)) -> subprocess.CompletedProcess[bytes]:
        if self._dir is None:
            raise AdapterError("workspace not prepared")
        env = dict(os.environ)
        env.update(GIT_DIR=os.path.join(self._dir, "repo.git"), GIT_INDEX_FILE=os.path.join(self._dir, "index"),
                   GIT_TERMINAL_PROMPT="0", GIT_AUTHOR_NAME=self._author[0], GIT_AUTHOR_EMAIL=self._author[1],
                   GIT_COMMITTER_NAME=self._author[0], GIT_COMMITTER_EMAIL=self._author[1])
        argv = ["git", "-c", "commit.gpgSign=false", "-c", "core.hooksPath=" + os.devnull,
                "--literal-pathspecs", *args]
        cp = self._runner(argv, input=input, env=env, timeout=self._timeout)
        if cp.returncode not in ok:
            raise AdapterError(f"git {args[0]} failed ({cp.returncode}): {cp.stderr.decode(errors='replace')[:500]}")
        return cp

    def _entry(self, path: str) -> tuple[str, str]:
        """(mode, oid) of the one regular-file entry at exactly ``path`` in the checked commit."""
        _check_path(path)
        out = self._git("ls-tree", "-z", "--full-tree", self._require_commit(), "--", path).stdout
        entries = [e for e in out.split(b"\0") if e]
        found = []
        for e in entries:
            meta, _, name = e.partition(b"\t")
            mode, kind, oid = meta.decode("ascii").split(" ")
            if name == path.encode("utf-8"):
                found.append((mode, kind, oid))
        if len(found) != 1 or found[0][0] not in _REGULAR or found[0][1] != "blob":
            raise AdapterError(f"not one regular file at {path!r}")
        return found[0][0], found[0][2]

    def _require_commit(self) -> str:
        if self._commit is None:
            raise AdapterError("workspace not prepared")
        return self._commit

    # -- Workspace -----------------------------------------------------------------------------
    def prepare(self, repo: str, commit: str) -> None:
        if not _REPO.match(repo) or not _SHA.match(commit):
            raise AdapterError("refused repo or commit")
        if self._dir is not None:
            raise AdapterError("workspace already prepared")
        self._dir = tempfile.mkdtemp(prefix="verimend-patrol-")
        self._url = self._remote_url(repo)
        self._git("init", "--bare", "-q", os.path.join(self._dir, "repo.git"))
        self._git("fetch", "-q", "--no-tags", "--", self._url, "+refs/heads/*:refs/remotes/origin/*")
        if self._git("cat-file", "-e", f"{commit}^{{commit}}", ok=(0, 1, 128)).returncode != 0:
            self._git("fetch", "-q", "--no-tags", "--", self._url, commit)
            self._git("cat-file", "-e", f"{commit}^{{commit}}")
        self._commit = commit
        self._git("read-tree", commit)

    def is_ancestor(self, commit: str, ref: str) -> bool:
        if not _SHA.match(commit) or not re.match(r"\Aorigin/[A-Za-z0-9_./-]+\Z", ref) or ".." in ref:
            raise AdapterError("refused commit or ref")
        # The fetched remote-tracking ref, never this workspace's HEAD (::test_ancestry_is_judged_against_fetched_develop)
        rc = self._git("merge-base", "--is-ancestor", commit, f"refs/remotes/{ref}", ok=(0, 1)).returncode
        return rc == 0

    def _staged(self, path: str) -> str:
        """The blob id the private index holds at exactly ``path``: the one source of staged content."""
        out = self._git("ls-files", "-z", "--stage", "--", path).stdout
        found = []
        for e in (e for e in out.split(b"\0") if e):
            meta, _, name = e.partition(b"\t")
            if name == path.encode("utf-8"):
                found.append(meta.decode("ascii").split(" ")[1])
        if len(found) != 1:
            raise AdapterError(f"not one index entry at {path!r}")
        return found[0]

    def read(self, path: str) -> str:
        self._entry(path)
        return self._git("cat-file", "blob", self._staged(path)).stdout.decode("utf-8")

    def write(self, path: str, text: str) -> None:
        mode, _oid = self._entry(path)
        oid = self._git("hash-object", "-w", "--stdin", input=text.encode("utf-8")).stdout.decode("ascii").strip()
        self._git("update-index", "--cacheinfo", f"{mode},{oid},{path}")

    def commit_and_push(self, branch: str, message: str) -> str:
        parent = self._require_commit()
        self._git("check-ref-format", f"refs/heads/{branch}")
        tree = self._git("write-tree").stdout.decode("ascii").strip()
        if tree == self._git("rev-parse", f"{parent}^{{tree}}").stdout.decode("ascii").strip():
            raise AdapterError("nothing written")
        new = self._git("commit-tree", tree, "-p", parent, "-F", "-", input=message.encode("utf-8")).stdout
        new_sha = new.decode("ascii").strip()
        self._git("push", "-q", "--", self._url or "", f"{new_sha}:refs/heads/{branch}")
        return new_sha

    def cleanup(self) -> None:
        # Everything prepare() set is dropped, so the same instance can prepare again from nothing
        # (tests/test_patrol_f.py::test_the_same_instance_can_be_prepared_again).
        if self._dir is not None:
            _rmtree(self._dir)
        self._dir = None
        self._url = None
        self._commit = None


def _check_record(p: Any) -> Mapping[str, Any]:
    if not isinstance(p, dict):
        raise AdapterError("listing record is not an object")
    for key in ("baseRefName", "headRefName", "headRefOid", "url"):
        if not isinstance(p.get(key), str):
            raise AdapterError(f"listing record lacks {key}")
    for key, inner in (("headRepository", "name"), ("headRepositoryOwner", "login")):
        if key not in p:
            raise AdapterError(f"listing record lacks {key}")
        v = p[key]
        if v is not None and not (isinstance(v, dict) and isinstance(v.get(inner), str)):
            raise AdapterError(f"listing record has a malformed {key}")
    return p


class GhCli:
    """``gh pr list`` and ``gh pr create``; nothing else is ever run. Every method raises on failure."""

    def __init__(self, *, runner: Runner = _default_runner, timeout: float = TIMEOUT_S) -> None:
        self._runner = runner
        self._timeout = timeout

    def _gh(self, *args: str, input: bytes | None = None) -> bytes:
        cp = self._runner(["gh", *args], input=input, env=None, timeout=self._timeout)
        if cp.returncode != 0:
            raise AdapterError(f"gh {args[:2]} failed ({cp.returncode})")
        return cp.stdout

    def list_open(self, repo: str, limit: int) -> Sequence[Mapping[str, Any]]:
        if not _REPO.match(repo):
            raise AdapterError("refused repo")
        out = self._gh("pr", "list", "-R", f"github.com/{repo}", "--state", "open", "--limit", str(int(limit)),
                       "--json", _LIST_FIELDS)
        data = json.loads(out.decode("utf-8"))
        if not isinstance(data, list):
            raise AdapterError("listing is not a JSON list")
        return [_check_record(p) for p in data]

    def create(self, repo: str, base: str, head: str, title: str, body: str) -> str:
        if not _REPO.match(repo) or base != "develop" or head.startswith("-") or title.startswith("-"):
            raise AdapterError("refused create arguments")
        out = self._gh("pr", "create", "-R", f"github.com/{repo}", "--base", base, "--head", head,
                       "--title", title, "--body-file", "-", input=body.encode("utf-8"))
        lines = out.decode("utf-8").strip().splitlines()
        url = lines[-1].strip() if lines else ""
        # Only a PR URL of the requested repository counts; anything else raises, and publish then
        # falls back to reconciliation (tests/test_patrol_f.py::test_create_refuses_a_url_that_is_not_this_repos_pr).
        m = _PR_URL.match(url)
        if m is None or m.group(1).casefold() != repo.casefold():
            raise AdapterError("gh pr create printed no PR URL of this repository")
        return url
