"""Patrol PR B: file list, evidence, lookup, search, comparison and quote check (msg-1230/1232/1235)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

from verimend.patrol import check as ck

FILES = ["README.md", "docs/Guide.MD", "notes.txt", "src/cli.py", "config/app.yaml", "guide.mdx", "other.mdx"]
CONTENT = {
    "README.md": "# Tool\nRun `tool --legacy` to start.\n",
    "docs/Guide.MD": "uses --legacy too\n",
    "notes.txt": "--legacy\n",
    "src/cli.py": "def main():\r\n    parser.add_argument('--modern')\r\n",
    "config/app.yaml": "port: 8080\n",
    "guide.mdx": "self claim\n",
    "other.mdx": "other claim\n",
}


def read(path: str) -> str | None:
    text = CONTENT.get(path)
    return None if text is None else text.replace("\r\n", "\n")


def _metrics(busy: bool = False) -> str:
    v = "1" if busy else "0"
    return "".join(
        f'vllm:num_requests_{c}{{model_name="{m}"}} {v if c == "running" else "0"}\n'
        for m in ("light", "heavy") for c in ("running", "waiting")
    )


class FakeLexora:
    def __init__(self, log: list[str], answers: dict[str, str]) -> None:
        self.log, self.answers = log, answers

    def complete(self, model: str, messages: list[dict[str, str]]) -> str:
        self.log.append(model)
        answer = self.answers[model]
        if answer == "RAISE":
            raise RuntimeError("down")
        return answer


def run(answers: dict[str, str], log: list[str] | None = None, metrics: list[str] | None = None) -> ck.CheckResult:
    log = [] if log is None else log
    feed = iter(metrics or [])

    def read_metrics() -> str:
        item = next(feed, _metrics())
        log.append("busy" if "} 1" in item else "idle")
        return item

    return ck.check_section(
        lexora=FakeLexora(log, answers), read_metrics=read_metrics, sleep=lambda s: log.append("sleep"),
        files=FILES, read=read, doc_path="README.md", section_text=CONTENT["README.md"],
    )


@pytest.fixture
def _default_int_digit_limit() -> object:
    # pin the integer-string limit so the oversized-integer cases decode-fail regardless of
    # PYTHONINTMAXSTRDIGITS in the environment
    old = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    yield
    sys.set_int_max_str_digits(old)


LOOKUP = json.dumps({"paths": ["src/cli.py"], "identifiers": [], "terms": ["--legacy"]})


# ---- files ------------------------------------------------------------------------


def test_ls_tree_keeps_regular_files_only() -> None:
    raw = (
        b"100644 blob aaa\tsrc/a.py\0"
        b"100755 blob bbb\tbin/run\0"
        b"120000 blob ccc\tlink\0"
        b"160000 commit ddd\tvendor/sub\0"
        b"100644 blob eee\tweird\tname\nwith newline.py\0"
    )
    assert ck.parse_ls_tree(raw) == ["src/a.py", "bin/run", "weird\tname\nwith newline.py"]
    with pytest.raises(ValueError):
        ck.parse_ls_tree(b"garbage\0")


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def test_reads_come_from_the_pinned_commit_not_the_working_tree(tmp_path: Path) -> None:
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "a.py").write_text("old = 1\n", encoding="utf-8")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "c1")
    commit = _git(tmp_path, "rev-parse", "HEAD").strip()
    (tmp_path / "a.py").write_text("new = 2\n", encoding="utf-8")
    (tmp_path / "untracked.py").write_text("x\n", encoding="utf-8")
    assert ck.git_files(str(tmp_path), commit) == ["a.py"]
    assert ck.git_reader(str(tmp_path), commit)("a.py") == "old = 1\n"


# ---- evidence ---------------------------------------------------------------------


def test_the_document_itself_is_never_evidence() -> None:
    assert ck.evidence_paths(FILES, "README.md") == ["src/cli.py", "config/app.yaml", "guide.mdx", "other.mdx"]
    # self-exclusion on its own, for a document outside the five suffixes
    ev = ck.evidence_paths(FILES, "guide.mdx")
    assert "guide.mdx" not in ev and "other.mdx" in ev
    assert not ck.quote_holds("guide.mdx", "self claim", ev, read)
    assert ck.quote_holds("other.mdx", "other claim", ev, read)
    assert ck.is_doc("README.MD") and ck.is_doc("a.Rst") and not ck.is_doc("guide.mdx")
    # a term found only in documentation gives no excerpts
    lookup = ck.parse_lookup(json.dumps({"terms": ["--legacy"]}), FILES)
    assert lookup is not None
    assert ck.search(lookup, ck.evidence_paths(FILES, "README.md"), read) == []
    # and a correction quoting it from the document is refused
    answer = json.dumps({"kind": "correction", "corrected_text": "x",
                         "quotes": [{"path": "README.md", "text": "--legacy"}]})
    got = run({"light": LOOKUP, "heavy": answer})
    assert (got.valid, got.invalid_reason) == (False, "quote_not_found")


def test_search_is_literal_and_capped() -> None:
    lookup = ck.Lookup((), ("add_argument(",))  # a regex metacharacter, matched literally
    got = ck.search(lookup, ["src/cli.py", "config/app.yaml"], read)
    assert [(e.path, e.start_line) for e in got] == [("src/cli.py", 1)]
    # an exhausted budget adds no empty excerpt and reads no further file
    reads: list[str] = []

    def counting(path: str) -> str | None:
        reads.append(path)
        return read(path)

    got = ck.search(ck.Lookup(("src/cli.py", "config/app.yaml"), ()), ["src/cli.py", "config/app.yaml"],
                    counting, max_chars=5)
    assert [(e.path, e.text) for e in got] == [("src/cli.py", "def m")]
    assert reads == ["src/cli.py"]


def test_search_merges_overlapping_windows_and_skips_oversized_ones() -> None:
    files = {"a.py": "\n".join(f"hit {i}" for i in range(7)), "b.py": "x" * 500 + " hit", "c.py": "hit"}
    got = ck.search(ck.Lookup((), ("hit",)), ["a.py", "b.py", "c.py"], files.get, max_chars=200)
    assert [(e.path, e.start_line) for e in got] == [("a.py", 1), ("c.py", 1)]
    assert got[0].text == files["a.py"]  # one merged window, not seven overlapping ones


def test_dense_matches_keep_a_fitting_window() -> None:
    files = {"a.py": "\n".join(["hit"] * 10)}
    got = ck.search(ck.Lookup((), ("hit",)), ["a.py"], files.get, max_chars=20)
    assert got and got[0] == ck.Excerpt("a.py", 1, "hit\nhit\nhit\nhit")  # the first hit's own window
    assert sum(len(e.text) for e in got) <= 20


@pytest.mark.parametrize("blank", [" \n\t", " " * (ck.MAX_EXCERPT_CHARS + 10) + "def main(): pass"],
                         ids=["whitespace_file", "whitespace_prefix_fills_budget"])
def test_no_difference_over_blank_excerpts_is_invalid(blank: str) -> None:
    files = {"README.md": "# x\n", "src/blank.py": blank}
    got = ck.check_section(
        lexora=FakeLexora([], {"light": json.dumps({"paths": ["src/blank.py"]}),
                               "heavy": json.dumps({"kind": "no_difference"})}),
        read_metrics=_metrics, sleep=lambda s: None, files=list(files), read=files.get,
        doc_path="README.md", section_text="# x\n",
    )
    assert (got.valid, got.invalid_reason) == (False, "no_difference_without_evidence")


# ---- calls and admission ----------------------------------------------------------


def test_wait_runs_before_each_call_and_a_bad_lookup_stops_before_heavy() -> None:
    log: list[str] = []
    got = run({"light": LOOKUP, "heavy": json.dumps({"kind": "no_difference"})}, log,
              metrics=[_metrics(), _metrics(busy=True), _metrics()])
    assert got.valid and got.kind == ck.NO_DIFFERENCE
    assert log == ["idle", "light", "busy", "sleep", "idle", "heavy"]
    assert got.examined_paths == ("src/cli.py",)

    log = []
    got = run({"light": "not json", "heavy": json.dumps({"kind": "no_difference"})}, log)
    assert (got.valid, got.invalid_reason) == (False, "lookup_invalid")
    assert log == ["idle", "light"]


# ---- validity ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        pytest.param({"light": "RAISE", "heavy": ""}, "light_call_failed", id="light_fails"),
        pytest.param({"light": "[]", "heavy": ""}, "lookup_invalid", id="lookup_not_object"),
        pytest.param({"light": json.dumps({"paths": ["/etc/passwd"]}), "heavy": ""}, "lookup_invalid",
                     id="path_outside_file_list"),
        pytest.param({"light": json.dumps({"terms": [1]}), "heavy": ""}, "lookup_invalid", id="term_not_string"),
        pytest.param({"light": json.dumps({"extra": []}), "heavy": ""}, "lookup_invalid", id="unknown_key"),
        pytest.param({"light": LOOKUP, "heavy": "RAISE"}, "heavy_call_failed", id="heavy_fails"),
        pytest.param({"light": LOOKUP, "heavy": "{"}, "comparison_not_json", id="comparison_broken"),
        pytest.param({"light": LOOKUP, "heavy": json.dumps({"kind": "maybe"})}, "comparison_shape",
                     id="unknown_kind"),
        pytest.param({"light": LOOKUP, "heavy": json.dumps({"kind": "list_only", "reason": "other"})},
                     "comparison_shape", id="unknown_list_reason"),
        pytest.param({"light": LOOKUP, "heavy": json.dumps({"kind": "list_only", "reason": "unclear",
                                                             "note": {"x": True}})},
                     "comparison_shape", id="list_only_with_note"),
        pytest.param({"light": "{}", "heavy": json.dumps({"kind": "no_difference"})}, "lookup_invalid",
                     id="empty_lookup"),
        pytest.param({"light": json.dumps({"terms": ["   "], "identifiers": [""]}),
                      "heavy": json.dumps({"kind": "no_difference"})}, "lookup_invalid", id="blank_terms"),
        pytest.param({"light": json.dumps({"terms": ["--legacy"]}), "heavy": json.dumps({"kind": "no_difference"})},
                     "no_difference_without_evidence", id="no_difference_with_no_excerpts"),
        pytest.param({"light": "[" * 100_000 + "]" * 100_000, "heavy": ""}, "lookup_invalid",
                     id="deeply_nested_lookup"),
        pytest.param({"light": LOOKUP, "heavy": "[" * 100_000 + "]" * 100_000}, "comparison_not_json",
                     id="deeply_nested_comparison"),
        pytest.param({"light": '{"terms": ' + "9" * 5000 + "}", "heavy": ""}, "lookup_invalid",
                     id="oversized_integer_lookup"),
        pytest.param({"light": LOOKUP, "heavy": '{"kind": ' + "9" * 5000 + "}"}, "comparison_not_json",
                     id="oversized_integer_comparison"),
        pytest.param({"light": LOOKUP, "heavy": json.dumps({"kind": "correction", "corrected_text": "x",
                                                             "quotes": []})},
                     "correction_shape", id="no_quotes"),
        pytest.param({"light": LOOKUP, "heavy": json.dumps({"kind": "correction", "corrected_text": "x",
                                                             "quotes": [{"path": "src/cli.py",
                                                                         "text": "def legacy():"}]})},
                     "quote_not_found", id="fabricated_quote_in_a_real_file"),
    ],
)
@pytest.mark.usefixtures("_default_int_digit_limit")
def test_invalid_answers_never_look_like_a_valid_empty_result(answers: dict[str, str], reason: str) -> None:
    log: list[str] = []
    got = run(answers, log)
    assert (got.valid, got.kind, got.invalid_reason) == (False, None, reason)
    if reason.startswith("light") or reason == "lookup_invalid":
        assert "heavy" not in log


def test_list_only_stays_valid_without_evidence() -> None:
    got = run({"light": json.dumps({"terms": ["--legacy"]}),
               "heavy": json.dumps({"kind": "list_only", "reason": "unbuilt_plan"})})
    assert (got.valid, got.kind, got.examined_paths) == (True, ck.LIST_ONLY, ())


def test_valid_kinds() -> None:
    got = run({"light": LOOKUP, "heavy": json.dumps({"kind": "list_only", "reason": "unbuilt_plan"})})
    assert (got.valid, got.kind, got.list_reason) == (True, ck.LIST_ONLY, "unbuilt_plan")
    answer = {"kind": "correction", "corrected_text": "Run `tool --modern` to start.",
              "quotes": [{"path": "src/cli.py", "text": "def main():\r\n    parser.add_argument('--modern')"},
                         {"path": "config/app.yaml", "text": "port: 8080"}]}
    got = run({"light": LOOKUP, "heavy": json.dumps(answer)})
    assert (got.valid, got.kind, got.corrected_text) == (True, ck.CORRECTION, answer["corrected_text"])
    assert [q.path for q in got.quotes] == ["src/cli.py", "config/app.yaml"]


# ---- quotes -----------------------------------------------------------------------


def test_quote_rules() -> None:
    ev = ["src/cli.py", "config/app.yaml"]
    assert ck.quote_holds("src/cli.py", "--modern", ev, read)
    assert ck.quote_holds("src/cli.py", "main():\r\n", ev, read)  # CRLF normalised
    assert not ck.quote_holds("src/cli.py", "", ev, read)
    assert not ck.quote_holds("src/cli.py", " \n\t", ev, read)
    assert not ck.quote_holds("config/app.yaml", "--modern", ev, read)  # found only in another file
    assert not ck.quote_holds("missing.py", "x", ev, read)
    assert not ck.quote_holds("README.md", "--legacy", ev, read)


def test_selection_is_not_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    import sqlite3

    import verimend.selection.run as sel

    def forbidden(*a: object, **k: object) -> None:
        raise AssertionError("selection was called")

    monkeypatch.setattr(sel, "run_selection_batch", forbidden)
    monkeypatch.setattr(sel, "select", forbidden)
    monkeypatch.setattr(sqlite3, "connect", forbidden)  # no SQLite connection is opened
    # a fresh copy of patrol, bound after the patches, so a module-level import is caught too
    spec = importlib.util.find_spec("verimend.patrol.check")
    assert spec is not None and spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    monkeypatch.setattr(ck, "check_section", fresh.check_section)
    answer = {"kind": "correction", "corrected_text": "x", "quotes": [{"path": "src/cli.py", "text": "--modern"}]}
    assert run({"light": LOOKUP, "heavy": json.dumps(answer)}).valid
