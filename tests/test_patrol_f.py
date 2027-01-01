"""Patrol PR F: real git and gh adapters for the publisher's ports (rev 24 as amended by rev 25).

No test reaches the network: git runs against bare repositories in a temp directory, and gh runs
only through a stand-in runner (an autouse guard fails any test that starts the real ``gh``).
"""

from __future__ import annotations

import ast
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from verimend.patrol import adapters as ad
from verimend.patrol import publish as pb

REPO = "o/r"


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch):
    real = subprocess.run

    def guarded(argv, *a, **kw):
        if argv and os.path.basename(str(argv[0])).lower() in ("gh", "gh.exe"):
            raise AssertionError("a test started the real gh")
        return real(argv, *a, **kw)

    monkeypatch.setattr(subprocess, "run", guarded)


def test_the_guard_stops_a_real_gh():
    with pytest.raises(AssertionError, match="real gh"):
        ad.GhCli().list_open(REPO, 10)


# -- git fixtures --------------------------------------------------------------------------------

def _g(git_dir: Path, *args: str, input: bytes | None = None, index: Path | None = None) -> str:
    env = dict(os.environ, GIT_DIR=str(git_dir), GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    cp = subprocess.run(["git", "--literal-pathspecs", *args], input=input, env=env, capture_output=True, check=True)
    return cp.stdout.decode("utf-8").strip()


def _commit(remote: Path, entries: dict[str, tuple[str, bytes]], parent: str | None, ref: str | None) -> str:
    index = remote.parent / f"idx-{os.urandom(4).hex()}"
    for path, (mode, data) in entries.items():
        oid = _g(remote, "hash-object", "-w", "--stdin", input=data)
        _g(remote, "update-index", "--add", "--cacheinfo", f"{mode},{oid},{path}", index=index)
    tree = _g(remote, "write-tree", index=index)
    args = ["commit-tree", tree] + (["-p", parent] if parent else []) + ["-m", "c"]
    sha = _g(remote, *args)
    if ref:
        _g(remote, "update-ref", ref, sha)
    return sha


@pytest.fixture
def world(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    sentinel = outside / "sentinel.txt"
    sentinel.write_text("keep me", encoding="utf-8")
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", "-q", str(remote)], check=True)
    # a glob pathspec "docs/[ab].md" would match docs/a.md; a literal one matches only itself
    meta = "docs/[ab].md"
    base = {
        "docs/a.md": ("100644", b"alpha line\n"),
        "docs/run.sh": ("100755", b"#!/bin/sh\n"),
        "src/keep.py": ("100644", b"x = 1\n"),
        meta: ("100644", b"literal\n"),
        "docs/link.md": ("120000", str(sentinel).encode()),
        "docs/sub": ("120000", str(outside).encode()),
    }
    a = _commit(remote, base, None, None)
    b = _commit(remote, {**base, "docs/a.md": ("100644", b"newer\n")}, a, "refs/heads/develop")
    u = _commit(remote, {"docs/a.md": ("100644", b"unrelated\n")}, None, "refs/heads/other")
    calls: list[list[str]] = []

    def runner(argv, **kw):
        calls.append(list(argv))
        return ad._default_runner(argv, **kw)

    ws = ad.GitWorkspace(remote_url=lambda repo: str(remote), runner=runner)
    yield SimpleNamespace(remote=remote, a=a, b=b, u=u, ws=ws, calls=calls, sentinel=sentinel, meta=meta,
                          tmp=tmp_path)
    ws.cleanup()


def test_the_workspace_reads_the_checked_snapshot(world):
    world.ws.prepare(REPO, world.a)
    assert world.ws.read("docs/a.md") == "alpha line\n"


def test_ancestry_is_judged_against_fetched_develop(world):
    world.ws.prepare(REPO, world.a)
    assert world.ws.is_ancestor(world.a, "origin/develop") is True
    world.ws.cleanup()
    ws = ad.GitWorkspace(remote_url=lambda repo: str(world.remote))
    try:
        ws.prepare(REPO, world.u)
        # the workspace's own commit is the unrelated one; develop does not contain it
        assert ws.is_ancestor(world.u, "origin/develop") is False
    finally:
        ws.cleanup()


@pytest.mark.parametrize("path", ["docs/link.md", "docs/sub/sentinel.txt", "docs/sub", "docs",
                                  "/etc/passwd", "../outside/sentinel.txt", "docs/../docs/a.md",
                                  "docs\\a.md", "C:/x.md", "", "docs//a.md", "./docs/a.md", "docs/nope.md"])
def test_symlinks_and_bad_paths_are_refused(world, path):
    before = (world.sentinel.read_text(encoding="utf-8"), world.sentinel.stat().st_mtime_ns)
    world.ws.prepare(REPO, world.a)
    with pytest.raises(ad.AdapterError):
        world.ws.read(path)
    with pytest.raises(ad.AdapterError):
        world.ws.write(path, "overwritten")
    assert (world.sentinel.read_text(encoding="utf-8"), world.sentinel.stat().st_mtime_ns) == before


def test_a_pathspec_metacharacter_name_is_read_literally(world):
    world.ws.prepare(REPO, world.a)
    assert world.ws.read(world.meta) == "literal\n"
    world.ws.write(world.meta, "changed\n")
    assert world.ws.read("docs/a.md") == "alpha line\n"
    with pytest.raises(ad.AdapterError):
        world.ws.read("docs/[cd].md")


def test_the_commit_keeps_every_other_entry_and_its_parent(world):
    world.ws.prepare(REPO, world.a)
    world.ws.write("docs/a.md", "beta line\n")
    world.ws.write("docs/run.sh", "#!/bin/sh\necho\n")
    assert world.ws.read("docs/a.md") == "beta line\n"
    sha = world.ws.commit_and_push("verimend/patrol-x", "msg")
    assert _g(world.remote, "rev-parse", "refs/heads/verimend/patrol-x") == sha
    assert _g(world.remote, "rev-parse", f"{sha}^") == world.a
    assert _g(world.remote, "rev-list", "--parents", "-n1", sha).split() == [sha, world.a]

    def tree(c):
        rows = _g(world.remote, "ls-tree", "-r", "-z", c).split("\0")
        return {r.split("\t", 1)[1]: r.split("\t", 1)[0] for r in rows if r}

    old, new = tree(world.a), tree(sha)
    assert set(old) == set(new)
    changed = {p for p in old if old[p] != new[p]}
    assert changed == {"docs/a.md", "docs/run.sh"}
    assert new["docs/run.sh"].startswith("100755 ")
    assert _g(world.remote, "cat-file", "blob", f"{sha}:docs/a.md") == "beta line"


def test_the_same_instance_can_be_prepared_again(world):
    ws = world.ws
    ws.prepare(REPO, world.a)
    ws.write("docs/a.md", "beta\n")
    ws.cleanup()
    ws.prepare(REPO, world.b)
    # nothing of the first workspace survives: the read is the new snapshot, and with no write here
    # the commit is refused
    assert ws.read("docs/a.md") == "newer\n"
    with pytest.raises(ad.AdapterError, match="nothing written"):
        ws.commit_and_push("verimend/patrol-reuse", "m")
    ws.write("docs/a.md", "gamma\n")
    assert ws.read("docs/a.md") == "gamma\n"
    sha = ws.commit_and_push("verimend/patrol-reuse", "m")
    assert _g(world.remote, "rev-parse", f"{sha}^") == world.b


def test_a_commit_with_nothing_written_is_refused(world):
    world.ws.prepare(REPO, world.a)
    world.ws.write("docs/a.md", "alpha line\n")  # the same content: the tree does not change
    with pytest.raises(ad.AdapterError, match="nothing written"):
        world.ws.commit_and_push("verimend/patrol-none", "m")


def test_a_refused_push_raises_and_nothing_is_forced(world):
    _g(world.remote, "update-ref", "refs/heads/verimend/patrol-taken", world.u)
    world.ws.prepare(REPO, world.a)
    world.ws.write("docs/a.md", "beta\n")
    with pytest.raises(ad.AdapterError, match="push"):
        world.ws.commit_and_push("verimend/patrol-taken", "msg")
    assert _g(world.remote, "rev-parse", "refs/heads/verimend/patrol-taken") == world.u
    pushes = [c for c in world.calls if "push" in c]
    assert pushes
    for c in pushes:
        assert not any(x in ("-f", "--force", "--force-with-lease", "--mirror") or x.startswith("+") for x in c)
        assert c[-1].endswith(":refs/heads/verimend/patrol-taken")


def test_cleanup_removes_only_its_own_directory(world):
    world.ws.prepare(REPO, world.a)
    own = Path(world.ws._dir)
    assert own.is_dir()
    world.ws.cleanup()
    assert not own.exists()
    assert world.remote.is_dir() and world.sentinel.exists()
    world.ws.cleanup()  # idempotent


# -- gh ------------------------------------------------------------------------------------------

def _rec(i, **kw):
    r = {"baseRefName": "develop", "headRefName": f"feature/x{i}", "headRefOid": "a" * 40,
         "headRepository": {"id": "R_1", "name": "r"}, "headRepositoryOwner": {"id": "U_1", "login": "o"},
         "url": f"https://github.com/o/r/pull/{i}"}
    r.update(kw)
    return r


class Runner:
    def __init__(self, stdout: bytes = b"", rc: int = 0):
        self.stdout, self.rc, self.calls = stdout, rc, []

    def __call__(self, argv, *, input=None, env=None, timeout=None):
        self.calls.append((list(argv), input, timeout))
        return subprocess.CompletedProcess(argv, self.rc, self.stdout, b"")


def test_list_open_passes_the_limit_and_fields():
    r = Runner(json.dumps([_rec(1)]).encode())
    assert ad.GhCli(runner=r).list_open(REPO, 1000) == [_rec(1)]
    argv, _inp, timeout = r.calls[0]
    assert argv == ["gh", "pr", "list", "-R", "github.com/o/r", "--state", "open", "--limit", "1000",
                    "--json", "baseRefName,headRefName,headRefOid,headRepository,headRepositoryOwner,url"]
    assert timeout == ad.TIMEOUT_S


@pytest.mark.parametrize("out", [b"not json", b"{}", b"null", b'"x"',
                                 json.dumps([_rec(1), {"url": "u"}]).encode(),
                                 json.dumps([_rec(1, headRepository="r")]).encode(),
                                 json.dumps([{k: v for k, v in _rec(1).items() if k != "headRepository"}]).encode(),
                                 json.dumps([_rec(1, headRefOid=None)]).encode()])
def test_a_malformed_listing_raises(out):
    with pytest.raises((ad.AdapterError, ValueError)):
        ad.GhCli(runner=Runner(out)).list_open(REPO, 1000)
    # and publish treats the raise as an unreadable list
    assert pb._list_complete(ad.GhCli(runner=Runner(out)), REPO) is None


def test_a_failed_command_raises():
    with pytest.raises(ad.AdapterError):
        ad.GhCli(runner=Runner(b"[]", rc=1)).list_open(REPO, 1000)


def test_exactly_1000_records_reach_publish_intact():
    recs = [_rec(i) for i in range(1000)]
    gh = ad.GhCli(runner=Runner(json.dumps(recs).encode()))
    assert len(gh.list_open(REPO, 1000)) == 1000
    assert pb._list_complete(gh, REPO) is None


def test_a_null_head_repository_still_counts():
    recs = [_rec(i) for i in range(999)] + [_rec(999, headRepository=None, headRepositoryOwner=None)]
    gh = ad.GhCli(runner=Runner(json.dumps(recs).encode()))
    assert len(gh.list_open(REPO, 1000)) == 1000
    assert pb._list_complete(gh, REPO) is None


def test_reconciliation_reads_the_real_shape():
    branch, head = "verimend/patrol-x", "b" * 40
    same = _rec(1, headRefName=branch, headRefOid=head)
    fork = _rec(2, headRefName=branch, headRefOid=head, headRepositoryOwner={"id": "U_2", "login": "forker"})
    null = _rec(3, headRefName=branch, headRefOid=head, headRepository=None)
    gh = lambda recs: ad.GhCli(runner=Runner(json.dumps(recs).encode()))  # noqa: E731
    assert pb._reconcile(gh([same]), REPO, branch, head) == same["url"]
    assert pb._reconcile(gh([fork]), REPO, branch, head) is None
    assert pb._reconcile(gh([null]), REPO, branch, head) is None


def test_create_sends_the_body_on_stdin():
    r = Runner(b"https://github.com/o/r/pull/7\n")
    body = "line\nThread: T-x\n"
    assert ad.GhCli(runner=r).create(REPO, "develop", "verimend/patrol-x", "docs: t", body) == \
        "https://github.com/o/r/pull/7"
    argv, inp, _ = r.calls[0]
    assert argv == ["gh", "pr", "create", "-R", "github.com/o/r", "--base", "develop", "--head",
                    "verimend/patrol-x", "--title", "docs: t", "--body-file", "-"]
    assert inp == body.encode()
    assert body not in " ".join(argv)


@pytest.mark.parametrize("out", [b"https://example.org/help\n", b"https://github.com/another/repo/pull/7\n",
                                 b"https://github.com/o/r/pull/0\n", b"https://github.com/o/r/pull/x\n",
                                 b"https://github.com/o/r/issues/7\n", b"https://github.com/o/r/pull/7/files\n",
                                 b"https://github.com/o/rr/pull/7\n", b"http://github.com/o/r/pull/7\n"])
def test_create_refuses_a_url_that_is_not_this_repos_pr(out):
    with pytest.raises(ad.AdapterError):
        ad.GhCli(runner=Runner(out)).create(REPO, "develop", "verimend/patrol-x", "t", "b")


def test_create_accepts_this_repos_pr_in_any_case():
    out = b"Creating pull request...\nhttps://github.com/O/R/pull/12\n"
    assert ad.GhCli(runner=Runner(out)).create(REPO, "develop", "verimend/patrol-x", "t", "b") == \
        "https://github.com/O/R/pull/12"


@pytest.mark.parametrize("base,out,rc", [("main", b"https://github.com/o/r/pull/1", 0), ("develop", b"", 0),
                                         ("develop", b"https://github.com/o/r/pull/1", 1)])
def test_create_refuses_or_raises(base, out, rc):
    with pytest.raises(ad.AdapterError):
        ad.GhCli(runner=Runner(out, rc)).create(REPO, base, "verimend/patrol-x", "t", "b")


def test_only_pr_list_and_create_are_ever_run():
    r = Runner(b"[]")
    gh = ad.GhCli(runner=r)
    gh.list_open(REPO, 5)
    r.stdout = b"https://github.com/o/r/pull/1"
    gh.create(REPO, "develop", "h", "t", "b")
    for argv, _i, _t in r.calls:
        assert argv[:3] in (["gh", "pr", "list"], ["gh", "pr", "create"])
        assert not {"--force", "merge", "api"} & set(argv)


_FORBIDDEN = ("verimend.mender", "verimend.decide", "verimend.collector", "verimend.selection")


_PACKAGE = "verimend.patrol"  # the package ``adapters`` lives in; relative imports resolve against it


def _imported(source: str) -> set[str]:
    """Every module an ``import`` / ``from ... import`` names anywhere in ``source``, nested and relative ones
    included (a relative import is resolved against ``_PACKAGE``)."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                parts = _PACKAGE.split(".")
                base = ".".join(parts[: len(parts) - (node.level - 1)]) if node.level - 1 < len(parts) else ""
                module = ".".join(x for x in (base, node.module) if x)
            else:
                module = node.module or ""
            if module:
                names.add(module)
            names.update(f"{module}.{a.name}" if module else a.name for a in node.names)
    return names


def _hits(source: str) -> set[str]:
    return {n for n in _imported(source) for mod in _FORBIDDEN if n == mod or n.startswith(mod + ".")}


@pytest.mark.parametrize("src", ["from verimend import mender\n", "def f():\n    import verimend.decide.stage\n",
                                 "from verimend.collector.facts import x\n", "from .. import mender\n",
                                 "from ..decide import stage\n", "from ..selection.x import y\n"])
def test_the_import_guard_catches_every_form(src):
    assert _hits(src)


@pytest.mark.parametrize("src", ["from . import publish\n", "from .publish import x\n", "import json\n"])
def test_the_import_guard_passes_allowed_imports(src):
    assert _hits(src) == set()


def test_the_adapters_import_nothing_from_the_claim_pipeline():
    assert _hits(Path(ad.__file__).read_text(encoding="utf-8")) == set()
