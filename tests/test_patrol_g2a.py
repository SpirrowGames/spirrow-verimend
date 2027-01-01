"""Patrol PR G2a: the uncalled collaborators (rev 30 in T-verimend-simple-llm-patrol, Einstein round 54)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import httpx
import pytest
from import_names import imported_names

import verimend.patrol.checkout as co
import verimend.patrol.lexora as lx
import verimend.patrol.metrics as mt
from verimend.patrol import sections as sec
from verimend.patrol.idle import wait_until_idle
from verimend.patrol.progress import SectionKey
from verimend.patrol.step import Section, to_step_sections
from verimend.settings import Settings
from verimend.targets import Target

REPO = "SpirrowGames/example"


# ---- 1. Lexora -------------------------------------------------------------------------------


def _answer(content: object) -> dict:
    return {"choices": [{"message": {"content": content}}]}


def test_lexora_posts_the_extractor_request_and_returns_the_content():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=_answer("ok text"))

    client = lx.PatrolLexora("http://lexora.test/", 5.0, transport=httpx.MockTransport(handler))
    msgs = [{"role": "user", "content": "hi"}]
    assert client.complete("heavy", msgs) == "ok text"
    assert str(seen[0].url) == "http://lexora.test/v1/chat/completions"
    assert seen[0].method == "POST"
    assert json.loads(seen[0].content) == {"model": "heavy", "messages": msgs, "temperature": 0}


def _raise_connect(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize("handler", [
    _raise_connect,
    lambda r: httpx.Response(500, json=_answer("looks fine")),
    lambda r: httpx.Response(429, json=_answer("looks fine")),
    lambda r: httpx.Response(200, content=b"not json"),
    lambda r: httpx.Response(200, json={"choices": []}),
    lambda r: httpx.Response(200, json={"nope": 1}),
    lambda r: httpx.Response(200, json=_answer(None)),
    lambda r: httpx.Response(200, json=_answer(3)),
], ids=["transport", "500", "429", "not-json", "no-choice", "no-choices", "null-content", "int-content"])
def test_lexora_raises_on_every_failure(handler):
    client = lx.PatrolLexora("http://lexora.test", 5.0, transport=httpx.MockTransport(handler))
    with pytest.raises(lx.PatrolLexoraError):
        client.complete("light", [])


# ---- 2. metrics ------------------------------------------------------------------------------

_IDLE = "".join(
    f'vllm:num_requests_{c}{{model_name="{m}"}} 0\n' for m in ("light", "heavy") for c in ("running", "waiting")
)


def test_the_metrics_reader_returns_the_body():
    read = mt.http_metrics_reader("http://vllm.test/metrics", 5.0,
                                  transport=httpx.MockTransport(lambda r: httpx.Response(200, text=_IDLE)))
    assert read() == _IDLE


@pytest.mark.parametrize("status", [301, 404, 503])
def test_the_metrics_reader_raises_on_non_2xx(status):
    read = mt.http_metrics_reader("http://vllm.test/metrics", 5.0,
                                  transport=httpx.MockTransport(lambda r: httpx.Response(status, text=_IDLE)))
    with pytest.raises(mt.MetricsReadError):
        read()


def test_the_metrics_reader_raises_on_a_transport_failure():
    read = mt.http_metrics_reader("http://vllm.test/metrics", 5.0, transport=httpx.MockTransport(_raise_connect))
    with pytest.raises(httpx.HTTPError):
        read()


def test_a_503_with_an_idle_looking_body_is_busy():
    statuses = iter([503, 503, 200])
    read = mt.http_metrics_reader(
        "http://vllm.test/metrics", 5.0,
        transport=httpx.MockTransport(lambda r: httpx.Response(next(statuses), text=_IDLE)))
    sleeps: list[float] = []
    assert wait_until_idle(read, ("light", "heavy"), sleeps.append) == 2
    assert len(sleeps) == 2


def test_the_metrics_reader_closes_its_client():
    read = mt.http_metrics_reader("http://vllm.test/metrics", 5.0,
                                  transport=httpx.MockTransport(lambda r: httpx.Response(200, text=_IDLE)))
    assert read() == _IDLE
    read.close()
    with pytest.raises(RuntimeError):
        read()


def test_the_new_settings_have_no_production_default(monkeypatch):
    for name in ("VERIMEND_PATROL_METRICS_URL", "VERIMEND_PATROL_WORKDIR"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert s.patrol_metrics_url is None
    assert s.patrol_workdir == Path("var/patrol")


# ---- 4-5. checkout, documents, changed_since -------------------------------------------------


def _run(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                          env={"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
                               "GIT_COMMITTER_EMAIL": "t@x", "PATH": __import__("os").environ["PATH"],
                               "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", ""),
                               "HOME": str(cwd)}).stdout.decode()


def _commit(remote: Path, files: dict[str, str | None], message: str = "c") -> str:
    for path, text in files.items():
        p = remote / path
        if text is None:
            _run(remote, "rm", "-q", "--", path)
            continue
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(text.encode("utf-8"))
        _run(remote, "add", "--", path)
    _run(remote, "-c", "core.quotepath=true", "commit", "-q", "-m", message)
    return _run(remote, "rev-parse", "HEAD").strip()


@pytest.fixture
def remote(tmp_path: Path) -> Path:
    r = tmp_path / "remote"
    r.mkdir()
    _run(r, "init", "-q", "-b", "develop")
    return r


def _target(**kw) -> Target:
    return Target(**{"repo": REPO, "doc_globs": ["**/*.md"], "extractors": {"config_keys": True},
                     "pr_base": "develop", **kw})


def _checkout(tmp_path: Path, remote: Path, **kw) -> co.Checkout:
    return co.checkout(_target(**kw), workdir=tmp_path / "work", timeout_s=60, remote_url=lambda repo: str(remote))


def test_the_mirror_follows_the_branch_and_a_failed_refresh_raises(tmp_path, remote):
    a = _commit(remote, {"README.md": "# A\n"})
    first = _checkout(tmp_path, remote)
    assert first.commit == a
    b = _commit(remote, {"README.md": "# B\n"})
    second = _checkout(tmp_path, remote)
    assert second == co.Checkout(first.repo_dir, b)  # the same mirror, refreshed
    with pytest.raises(co.CheckoutError):
        co.checkout(_target(), workdir=tmp_path / "work", timeout_s=60,
                    remote_url=lambda repo: str(tmp_path / "gone"))


def test_checkout_checks_the_tip_of_pr_base_not_another_branch(tmp_path, remote):
    d = _commit(remote, {"README.md": "# develop\n"})
    _run(remote, "switch", "-q", "-c", "main")
    _commit(remote, {"README.md": "# main\n"})
    assert _checkout(tmp_path, remote).commit == d


@pytest.mark.parametrize("pr_base", [None, "feature/..x"])
def test_an_unset_or_refused_pr_base_raises(tmp_path, remote, pr_base):
    _commit(remote, {"README.md": "# A\n"})
    with pytest.raises(co.CheckoutError):
        _checkout(tmp_path, remote, pr_base=pr_base)


@pytest.mark.parametrize("first, second", [("release", "release/2027"), ("release/2027", "release")])
def test_pr_base_can_move_between_a_branch_and_one_under_it(tmp_path, remote, first, second):
    _commit(remote, {"base.md": "# develop\n"})
    _run(remote, "switch", "-q", "-c", first)
    a = _commit(remote, {"README.md": "# first\n"})
    assert _checkout(tmp_path, remote, pr_base=first).commit == a
    _run(remote, "switch", "-q", "develop")
    _run(remote, "branch", "-q", "-D", first)
    _run(remote, "switch", "-q", "-c", second)
    b = _commit(remote, {"README.md": "# second\n"})
    assert _checkout(tmp_path, remote, pr_base=second).commit == b


def _timing_out(real, *subcommands):
    """Raise ``TimeoutExpired`` only for git invocations whose subcommand is in ``subcommands``."""
    def run(argv, **kw):
        if any(sub in argv for sub in subcommands):
            raise subprocess.TimeoutExpired(argv, kw.get("timeout"))
        return real(argv, **kw)
    return run


@pytest.mark.parametrize(("fresh", "subcommand"), [(True, "init"), (False, "fetch"), (True, "rev-parse"),
                                                   (False, "rev-parse")],
                         ids=["init", "fetch", "rev-parse-fresh", "rev-parse-reused"])
def test_a_git_timeout_in_checkout_raises_checkout_error(tmp_path, remote, monkeypatch, fresh, subcommand):
    _commit(remote, {"README.md": "# A\n"})
    if not fresh:
        _checkout(tmp_path, remote)  # the mirror exists, so init does not run
    calls = []
    timing_out = _timing_out(subprocess.run, subcommand)

    def run(argv, **kw):
        calls.append(next(a for a in ("init", "fetch", "rev-parse") if a in argv))
        return timing_out(argv, **kw)
    monkeypatch.setattr(co.subprocess, "run", run)
    with pytest.raises(co.CheckoutError, match=f"{subcommand} timed out"):
        _checkout(tmp_path, remote)
    assert calls[-1] == subcommand
    if subcommand == "rev-parse":
        assert "fetch" in calls  # the fetch succeeded before revision resolution timed out


def test_changed_since_is_none_on_a_git_timeout(tmp_path, remote, monkeypatch):
    old = _commit(remote, {"README.md": "# A\n"})
    _commit(remote, {"README.md": "# B\n"})
    got = _checkout(tmp_path, remote)
    monkeypatch.setattr(co.subprocess, "run", _timing_out(subprocess.run, "diff"))
    assert co.changed_since(got.repo_dir, got.commit)(old) is None


def test_changed_since_is_none_for_a_tree_object(tmp_path, remote):
    _commit(remote, {"README.md": "# A\n"})
    got = _checkout(tmp_path, remote)
    tree = subprocess.run(["git", "--git-dir", got.repo_dir, "rev-parse", f"{got.commit}^{{tree}}"],
                          capture_output=True, check=True).stdout.decode().strip()
    assert co.changed_since(got.repo_dir, got.commit)(tree) is None


def test_the_mirror_config_holds_no_remote_url(tmp_path, remote):
    _commit(remote, {"README.md": "# A\n"})
    got = _checkout(tmp_path, remote)
    config = subprocess.run(["git", "--git-dir", got.repo_dir, "config", "--list", "--local"],
                            capture_output=True, check=True).stdout.decode()
    assert "remote." not in config and "url" not in config.lower()
    assert str(remote) not in config


def test_doc_paths_keeps_only_markdown(tmp_path, remote):
    c = _commit(remote, {"README.md": "# r\n", "docs/Guide.MD": "# g\n", "docs/notes.txt": "n\n",
                         "docs/x.rst": "x\n", "src/app.py": "x = 1\n"})
    got = _checkout(tmp_path, remote)
    assert got.commit == c
    assert sorted(co.doc_paths(got.repo_dir, got.commit)) == ["README.md", "docs/Guide.MD"]


def test_changed_since_lists_both_rename_sides_deletions_and_non_ascii_paths(tmp_path, remote):
    old = _commit(remote, {"docs/old.md": "# same content\n" * 20, "gone.py": "x = 1\n", "keep.md": "# k\n"})
    _run(remote, "mv", "docs/old.md", "docs/new.md")
    new = _commit(remote, {"gone.py": None, "docs/設計.md": "# 設計\n"})
    got = _checkout(tmp_path, remote)
    assert got.commit == new
    changed = co.changed_since(got.repo_dir, got.commit)(old)
    assert changed == {"docs/old.md", "docs/new.md", "gone.py", "docs/設計.md"}
    # the same representation git_files gives
    assert "docs/設計.md" in co.doc_paths(got.repo_dir, got.commit)
    assert co.changed_since(got.repo_dir, got.commit)(new) == set()


@pytest.mark.parametrize("commit", ["0" * 40, "not-a-sha", "--output=x", ""])
def test_changed_since_is_none_for_an_unknown_commit(tmp_path, remote, commit):
    _commit(remote, {"README.md": "# A\n"})
    got = _checkout(tmp_path, remote)
    assert co.changed_since(got.repo_dir, got.commit)(commit) is None


# ---- 6. section conversion -------------------------------------------------------------------


def test_to_step_sections_keeps_order_headings_and_text():
    parsed = sec.split_sections("intro\n# One\nfirst body\n## Two\nsecond body\n")
    got = to_step_sections("docs/a.md", parsed)
    assert got == [Section(SectionKey("docs/a.md", s.ordinal), s.heading_path, s.text) for s in parsed]
    assert [g.key.ordinal for g in got] == [s.ordinal for s in parsed]
    assert len({g.heading_path for g in got}) == len(got) and len({g.text for g in got}) == len(got)
    assert to_step_sections("docs/a.md", []) == []


# ---- imports ---------------------------------------------------------------------------------

_FORBIDDEN = ("verimend.extractor", "verimend.mender", "verimend.decide", "verimend.collector")


@pytest.mark.parametrize("module", [lx, mt, co])
def test_new_modules_import_no_old_pipeline(module):
    names = imported_names(Path(module.__file__).read_text(encoding="utf-8"), module.__package__,
                           include_from_module=True)
    bad = {n for n in names for f in _FORBIDDEN if n == f or n.startswith(f + ".")}
    assert bad == set()
