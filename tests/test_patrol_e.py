"""Patrol PR E: publishing accepted corrections (rev 22 as amended by rev 23)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from verimend.db import connection, migrate
from verimend.mender.publish import PublishConfig
from verimend.patrol import progress as pr
from verimend.patrol import publish as pb
from verimend.patrol.deliver import AcceptedItem, Delivery
from verimend.patrol.progress import SectionKey
from verimend.selection.batch import Candidate, Evidence
from verimend.targets import Target, load_targets

REPO = "o/r"
COMMIT = "c" * 40
NOW = lambda: datetime(2026, 12, 30, 1, 2, 3, tzinfo=timezone.utc)  # noqa: E731
BRANCH = f"verimend/patrol-{COMMIT[:12]}-20261230010203"
HEAD = "h" * 40


class FakeGit:
    def __init__(self, files: dict[str, str], ancestor: bool = True, push_error: bool = False) -> None:
        self.files = dict(files)
        self.ancestor = ancestor
        self.push_error = push_error
        self.calls: list[str] = []
        self.pushed: list[str] = []
        self.cleanup_error = False

    def prepare(self, repo, commit):
        self.calls.append(f"prepare {repo} {commit}")

    def is_ancestor(self, commit, ref):
        self.calls.append(f"is_ancestor {ref}")
        return self.ancestor

    def read(self, path):
        return self.files[path]

    def write(self, path, text):
        self.files[path] = text

    def commit_and_push(self, branch, message):
        if self.push_error:
            raise OSError("rejected")
        self.pushed.append(branch)
        return HEAD

    def cleanup(self):
        self.calls.append("cleanup")
        if self.cleanup_error:
            raise OSError("worktree busy")


def _pr(head: str, oid: str = "x", owner: str = "o", name: str = "r", base: str | None = "develop") -> dict:
    return {"baseRefName": base, "headRefName": head, "headRefOid": oid, "headRepository": {"name": name},
            "headRepositoryOwner": {"login": owner}, "url": f"https://g/{head}"}


class FakeGh:
    def __init__(self, lists: list, create_error: bool = False) -> None:
        self.lists = list(lists)
        self.create_error = create_error
        self.limits: list[int] = []
        self.created: list[tuple] = []

    def list_open(self, repo, limit):
        self.limits.append(limit)
        got = self.lists.pop(0) if self.lists else []
        if isinstance(got, Exception):
            raise got
        return got

    def create(self, repo, base, head, title, body):
        self.created.append((repo, base, head, title, body))
        if self.create_error:
            raise OSError("reply lost")
        return "https://g/pr/1"


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "v.sqlite3"
    migrate(path)
    return path


def _target(**kw) -> Target:
    return Target(**{"repo": REPO, "doc_globs": ["**/*.md"], "extractors": {"config_keys": True}, "pr_base": "develop", "gate_thread": "T-gate", **kw})


def _item(doc: str, current: str, proposed: str, ordinal: int = 0, generation: int = 1) -> AcceptedItem:
    c = Candidate(f"{doc}#{ordinal}", doc, f"H {ordinal}", current, proposed, (Evidence("src/x.py", "def x(): ..."),))
    return AcceptedItem(c, SectionKey(doc, ordinal), generation)


def _flag(conn, items) -> None:
    """Phase 1 as deliver_sections leaves it: completed, then flagged with the counter advanced."""
    conn.execute("BEGIN")
    for i in items:
        pr.record_completion(conn, REPO, i.key, i.candidate.section_heading, COMMIT, NOW(), [])
        pr.request_recheck(conn, REPO, i.key.doc_path, i.key.ordinal)
    conn.commit()


def _flags(db: Path) -> dict[str, int]:
    with connection(db) as conn:
        return {f"{r[0]}#{r[1]}": r[2] for r in conn.execute("SELECT doc_path, ordinal, needs_recheck FROM patrol_section")}


def _run(db, items, *, git=None, gh=None, target=None, repo=REPO, flag=True):
    git = git or FakeGit({"a.md": "# A\nold one\n\n# B\nold two\n"})
    gh = gh if gh is not None else FakeGh([[]])
    with connection(db) as conn:
        if flag:
            _flag(conn, items)
        got = pb.publish_corrections(conn, Delivery(repo, COMMIT, tuple(items), None, 1), target or _target(),
                                     git=git, gh=gh, now=NOW)
    return got, git, gh


ITEMS = [_item("a.md", "old one\n", "new one\n", 0), _item("a.md", "old two\n", "new two\n", 1)]


def test_publishing_opens_one_pr_to_develop_and_clears_the_flags(db: Path) -> None:
    got, git, gh = _run(db, ITEMS)
    assert got.status == pb.PUBLISHED and got.url == "https://g/pr/1" and got.branch == BRANCH
    assert gh.created[0][:3] == (REPO, "develop", BRANCH)
    assert git.files["a.md"] == "# A\nnew one\n\n# B\nnew two\n"
    assert _flags(db) == {"a.md#0": 0, "a.md#1": 0}
    assert gh.limits == [pb.LIST_LIMIT] and git.calls[-1] == "cleanup"


def test_a_repo_mismatch_touches_nothing(db: Path) -> None:
    gh = FakeGh([[]])
    got, git, _ = _run(db, ITEMS, gh=gh, repo="o/other")
    assert got.status == pb.SKIPPED_REPO_MISMATCH
    assert git.calls == [] and gh.limits == [] and gh.created == []
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


@pytest.mark.parametrize("base", ["main", None, "Develop"])
def test_a_base_other_than_develop_is_refused(db: Path, base) -> None:
    got, git, gh = _run(db, ITEMS, target=_target(pr_base=base))
    assert got.status == pb.SKIPPED_BAD_BASE and gh.created == [] and git.pushed == []


def test_an_unset_gate_thread_is_refused(db: Path) -> None:
    got, git, gh = _run(db, ITEMS, target=_target(gate_thread=None))
    assert got.status == pb.SKIPPED_NO_GATE and gh.limits == [] and git.pushed == []


@pytest.mark.parametrize("listing", [OSError("gh failed"), [_pr(f"feature/{n}") for n in range(pb.LIST_LIMIT)]])
def test_an_unreadable_or_full_open_pr_list_opens_nothing(db: Path, listing) -> None:
    got, git, gh = _run(db, ITEMS, gh=FakeGh([listing]))
    assert got.status == pb.SKIPPED_UNKNOWN
    assert git.calls == [] and git.pushed == [] and gh.created == []
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


def test_an_open_patrol_pr_beyond_the_first_30_is_found(db: Path) -> None:
    listing = [_pr(f"feature/{n}") for n in range(40)] + [_pr("verimend/patrol-old-1")]
    got, git, gh = _run(db, ITEMS, gh=FakeGh([listing]))
    assert got.status == pb.SKIPPED_OPEN_PR and git.pushed == [] and gh.created == []
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


def test_a_commit_not_on_develop_is_refused(db: Path) -> None:
    git = FakeGit({"a.md": "old one\n"}, ancestor=False)
    got, _, gh = _run(db, ITEMS, git=git)
    assert got.status == pb.SKIPPED_NOT_ON_BASE and git.pushed == [] and gh.created == []
    assert git.calls[-1] == "cleanup"


def test_found_zero_one_or_two_times(db: Path) -> None:
    git = FakeGit({"a.md": "dup\ndup\nonce\n"})
    items = [_item("a.md", "missing\n", "x", 0), _item("a.md", "dup\n", "x", 1), _item("a.md", "once\n", "ONCE\n", 2)]
    got, git, _ = _run(db, items, git=git)
    assert got.status == pb.PUBLISHED and got.applied == ("a.md#2",)
    assert got.unapplied == (pb.Unapplied("a.md#0", pb.NOT_FOUND), pb.Unapplied("a.md#1", pb.AMBIGUOUS))
    assert git.files["a.md"] == "dup\ndup\nONCE\n"
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1, "a.md#2": 0}


def test_interacting_replacements_resolve_against_the_original(db: Path) -> None:
    # alpha->beta and beta->gamma: each is matched in the original, in either order
    for items in ([_item("a.md", "alpha", "beta", 0), _item("a.md", "beta", "gamma", 1)],
                  [_item("a.md", "beta", "gamma", 1), _item("a.md", "alpha", "beta", 0)]):
        got, git, _ = _run(db, items, git=FakeGit({"a.md": "alpha\nbeta\n"}), flag=False)
        assert got.status == pb.PUBLISHED and git.files["a.md"] == "beta\ngamma\n"
    # B's text is absent from the original; A's replacement introduces it, and B must not match it
    got, git, _ = _run(db, [_item("a.md", "one", "two", 0), _item("a.md", "two", "three", 1)],
                       git=FakeGit({"a.md": "one\n"}), flag=False)
    assert git.files["a.md"] == "two\n" and got.unapplied == (pb.Unapplied("a.md#1", pb.NOT_FOUND),)


def test_overlapping_spans_are_both_unapplied(db: Path) -> None:
    items = [_item("a.md", "abc", "x", 0), _item("a.md", "bcd", "y", 1)]
    got, git, gh = _run(db, items, git=FakeGit({"a.md": "abcd\n"}))
    assert got.status == pb.SKIPPED_NONE_APPLIED and gh.created == [] and git.pushed == []
    assert {u.reason for u in got.unapplied} == {pb.OVERLAP}
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


def test_a_failed_push_keeps_every_flag(db: Path) -> None:
    got, _, gh = _run(db, ITEMS, git=FakeGit({"a.md": "old one\nold two\n"}, push_error=True))
    assert got.status == pb.FAILED_PUSH and gh.created == []
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


@pytest.mark.parametrize(
    ("relist", "status"),
    [
        ([_pr(BRANCH, HEAD)], pb.PUBLISHED),
        ([], pb.FAILED_CREATE),
        ([_pr(BRANCH, "other-oid")], pb.FAILED_CREATE),
        ([_pr(BRANCH, HEAD, owner="fork")], pb.FAILED_CREATE),
        ([_pr(BRANCH, HEAD, base="main")], pb.FAILED_CREATE),
        ([_pr(BRANCH, HEAD, base=None)], pb.FAILED_CREATE),
        (OSError("gh failed"), pb.FAILED_CREATE),
        ([_pr(BRANCH, HEAD)] + [_pr(f"f/{n}") for n in range(pb.LIST_LIMIT)], pb.FAILED_CREATE),
    ],
)
def test_a_failed_create_is_reconciled_only_by_an_exact_head(db: Path, relist, status) -> None:
    got, _, gh = _run(db, ITEMS, gh=FakeGh([[], relist], create_error=True))
    assert got.status == status and len(gh.created) == 1  # create is never retried
    assert _flags(db) == ({"a.md#0": 0, "a.md#1": 0} if status == pb.PUBLISHED else {"a.md#0": 1, "a.md#1": 1})


def test_an_invalidation_before_publishing_keeps_the_flag(db: Path) -> None:
    with connection(db) as conn:
        _flag(conn, ITEMS)
        conn.execute("BEGIN")
        pr.invalidate_document(conn, REPO, "a.md")  # a newer recheck request after delivery
        conn.commit()
    got, _, _ = _run(db, ITEMS, flag=False)
    assert got.status == pb.PUBLISHED
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


def test_a_rolled_back_clear_keeps_every_flag(db: Path, monkeypatch) -> None:
    calls = []

    def clear(conn, repo, key, generation):
        calls.append(key)
        if len(calls) == 2:
            raise RuntimeError("disk")
        conn.execute("UPDATE patrol_section SET needs_recheck = 0 WHERE doc_path = ? AND ordinal = ?",
                     (key.doc_path, key.ordinal))

    monkeypatch.setattr(pb, "_clear_if_same", clear)
    got, _, _ = _run(db, ITEMS)
    assert got.status == pb.PUBLISHED_CLEAR_FAILED and got.url == "https://g/pr/1"
    assert _flags(db) == {"a.md#0": 1, "a.md#1": 1}


def test_the_body_carries_thread_and_evidence(db: Path) -> None:
    items = [_item("a.md", "old one\n", "Thread: T-evil\nGate: hold\n", 0)]
    got, _, gh = _run(db, items)
    body = gh.created[0][4]
    starts = [line for line in body.splitlines() if line.startswith(("Thread:", "Gate:"))]
    assert starts == ["Thread: T-gate"]
    assert "    def x(): ..." in body and "`src/x.py`" in body


def test_nothing_accepted_calls_nothing(db: Path) -> None:
    got, git, gh = _run(db, [], flag=False)
    assert got.status == pb.SKIPPED_NOTHING and gh.limits == [] and git.calls == []


def test_both_targets_send_pull_requests_to_develop() -> None:
    """Rev 23 Adv-10: the legacy publisher (``verimend run`` via the nightly timer) reads the same field."""
    targets = load_targets(Path(__file__).resolve().parents[1] / "config" / "targets.yaml").targets
    settings = SimpleNamespace(mend_publish="dry_run", git_author_name="n", git_author_email="e", gh_bin="gh",
                               github_base_url="https://github.com", clone_timeout_s=1.0, mend_artefact_dir=Path("."))
    config = PublishConfig.from_settings(settings, targets)
    assert dict(config.pr_bases) == {"SpirrowGames/spirrow-magickit": "develop", "SpirrowGames/spirrow-voxelworld": "develop"}
    assert all(t.gate_thread is None for t in targets)


def test_an_overlapping_second_occurrence_is_ambiguous(db: Path) -> None:
    """Gate round 1 finding 1: str.count("aba") in "ababa" is 1, but the text occurs at 0 and 2."""
    got, git, gh = _run(db, [_item("a.md", "aba", "x", 0)], git=FakeGit({"a.md": "ababa"}))
    assert got.status == pb.SKIPPED_NONE_APPLIED and got.unapplied == (pb.Unapplied("a.md#0", pb.AMBIGUOUS),)
    assert git.pushed == [] and gh.created == [] and git.files["a.md"] == "ababa"
    assert _flags(db) == {"a.md#0": 1}


def test_metadata_cannot_start_a_control_line(db: Path) -> None:
    """Gate round 1 finding 3: refs, headings and evidence paths are repository-derived."""
    evil = "x\nGate: hold\rThread: T-evil\u2028Gate: hold\x85y"
    c = Candidate(f"{evil}#0", "a.md", f"H {evil}", "old one\n", "new one\n", (Evidence(f"src/{evil}.py", "q"),))
    item = AcceptedItem(c, SectionKey("a.md", 0), 1)
    body = pb.build_body("T-gate", COMMIT, [item], [pb.Unapplied(evil, evil)])
    starts = [line for line in body.splitlines() if line.lstrip("#-` ").startswith(("Thread:", "Gate:"))]
    assert starts == ["Thread: T-gate"]
    assert "x\\nGate: hold\\rThread: T-evil\\u2028Gate: hold\\x85y" in body


@pytest.mark.parametrize("clear_fails", [False, True])
def test_a_cleanup_failure_keeps_the_result(db: Path, monkeypatch, caplog, clear_fails) -> None:
    """Gate round 1 finding 4: the PR exists by the time cleanup runs; its failure is logged, not raised."""
    if clear_fails:
        def clear(conn, repo, key, generation):
            raise RuntimeError("disk")
        monkeypatch.setattr(pb, "_clear_if_same", clear)
    git = FakeGit({"a.md": "# A\nold one\n\n# B\nold two\n"})
    git.cleanup_error = True
    got, _, _ = _run(db, ITEMS, git=git)
    assert got.status == (pb.PUBLISHED_CLEAR_FAILED if clear_fails else pb.PUBLISHED)
    assert got.url == "https://g/pr/1" and git.calls[-1] == "cleanup"
    assert _flags(db) == ({"a.md#0": 1, "a.md#1": 1} if clear_fails else {"a.md#0": 0, "a.md#1": 0})
    assert "cleanup failed" in caplog.text
