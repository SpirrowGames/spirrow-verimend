"""Checking one section against the code (patrol PR B; rev 12 msg-1214, scope msg-1230 / msg-1232 /
msg-1235, Einstein rounds 32-34).

Nothing outside the tests calls this; the patrol stays off (:data:`verimend.patrol.ENABLED`).

Files (msg-1230 step 1, round 31 advisory 5): :func:`parse_ls_tree` reads ``git ls-tree -rz`` output
as NUL-delimited records and keeps regular files only (modes 100644 / 100755); symlinks and
submodules are left out (tests/test_patrol_b.py::test_ls_tree_keeps_regular_files_only). Contents are
read from the pinned commit with ``git show <commit>:<path>``, passed as one argument, never from
the working tree (::test_reads_come_from_the_pinned_commit_not_the_working_tree).

Evidence (Obj-32-1, round 33 advisory): a file is evidence only if it is in that list, is not the
document being checked, and does not end -- compared without regard to case -- in one of exactly
the five suffixes in :data:`DOC_SUFFIXES`. Other documentation formats (``.mdx``, say) are not
excluded. Search and the quote check use the same evidence list
(::test_the_document_itself_is_never_evidence).

Calls (msg-1235 revised step 4): one ``light`` call lists what to look up, one ``heavy`` call
compares. :func:`verimend.patrol.idle.wait_until_idle` runs before each of them and nothing else
admits them; :func:`verimend.selection.run.run_selection_batch` is not used here
(::test_wait_runs_before_each_call_and_a_bad_lookup_stops_before_heavy).

Validity (msg-1235 revised advisory 2, round 34 advisory 1): a failed call, a broken answer, a
lookup path outside the file list, a lookup that names nothing, ``no_difference`` when no code
excerpt was compared, or a correction any of whose quotes fails the quote check gives
``valid=False``; it never comes out as a valid result that found nothing
(::test_invalid_answers_never_look_like_a_valid_empty_result). A valid result has exactly one of
three kinds: ``no_difference``, ``correction`` or ``list_only``.

Quotes (msg-1232 advisory 4): a quote must be non-blank after stripping whitespace, name an
evidence file, and appear in that very file at the pinned commit; the only normalisation is CRLF/CR
to LF (::test_quote_rules).
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from verimend.patrol.idle import wait_until_idle

LIGHT = "light"
HEAVY = "heavy"
DOC_SUFFIXES = (".md", ".markdown", ".rst", ".adoc", ".txt")
REGULAR_MODES = ("100644", "100755")
NO_DIFFERENCE = "no_difference"
CORRECTION = "correction"
LIST_ONLY = "list_only"
LIST_REASONS = ("code_wrong", "unbuilt_plan", "unclear")
CONTEXT_LINES = 3
MAX_EXCERPT_CHARS = 20_000


class Lexora(Protocol):
    def complete(self, model: str, messages: list[dict[str, str]]) -> str: ...


@dataclass(frozen=True)
class Excerpt:
    path: str
    start_line: int  # 1-based
    text: str


@dataclass(frozen=True)
class Quote:
    path: str
    text: str


@dataclass(frozen=True)
class CheckResult:
    valid: bool
    kind: str | None = None
    corrected_text: str | None = None
    quotes: tuple[Quote, ...] = ()
    list_reason: str | None = None
    examined_paths: tuple[str, ...] = ()
    invalid_reason: str | None = None


# ---- files ------------------------------------------------------------------------


def parse_ls_tree(raw: bytes) -> list[str]:
    """Regular-file paths from ``git ls-tree -rz`` output (``<mode> <type> <sha>\\t<path>\\0``)."""
    out: list[str] = []
    for rec in raw.split(b"\0"):
        if not rec:
            continue
        meta, sep, path = rec.partition(b"\t")
        parts = meta.split(b" ")
        if not sep or len(parts) != 3:
            raise ValueError("malformed ls-tree record")
        mode, kind = parts[0].decode("ascii"), parts[1].decode("ascii")
        if kind == "blob" and mode in REGULAR_MODES:
            out.append(path.decode("utf-8", "surrogateescape"))
    return out


def git_files(repo_dir: str, commit: str) -> list[str]:
    raw = subprocess.run(
        ["git", "-C", repo_dir, "ls-tree", "-rz", commit], check=True, capture_output=True
    ).stdout
    return parse_ls_tree(raw)


def git_reader(repo_dir: str, commit: str) -> Callable[[str], str | None]:
    """Read ``path`` at ``commit``; ``None`` when it is not UTF-8 text."""

    def read(path: str) -> str | None:
        raw = subprocess.run(
            ["git", "-C", repo_dir, "show", f"{commit}:{path}"], check=True, capture_output=True
        ).stdout
        try:
            return _lf(raw.decode("utf-8"))
        except UnicodeDecodeError:
            return None

    return read


def is_doc(path: str) -> bool:
    return path.lower().endswith(DOC_SUFFIXES)


def evidence_paths(files: Iterable[str], doc_path: str) -> list[str]:
    return [p for p in files if p != doc_path and not is_doc(p)]


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


# ---- lookup (light) ---------------------------------------------------------------


@dataclass(frozen=True)
class Lookup:
    paths: tuple[str, ...]
    terms: tuple[str, ...]


def parse_lookup(answer: str, files: Sequence[str]) -> Lookup | None:
    """``{"paths": [...], "identifiers": [...], "terms": [...]}``; ``None`` when invalid."""
    try:
        data = json.loads(answer)
    except (ValueError, TypeError, RecursionError):  # JSONDecodeError is a ValueError
        return None
    if not isinstance(data, dict) or set(data) - {"paths", "identifiers", "terms"}:
        return None
    lists = {k: data.get(k, []) for k in ("paths", "identifiers", "terms")}
    if not all(isinstance(v, list) and all(isinstance(s, str) for s in v) for v in lists.values()):
        return None
    known = set(files)
    if any(p not in known for p in lists["paths"]):
        return None  # a path outside the file list
    terms = tuple(t for t in lists["identifiers"] + lists["terms"] if t.strip())
    if not lists["paths"] and not terms:
        return None  # names nothing to look at
    return Lookup(tuple(lists["paths"]), terms)


def search(
    lookup: Lookup, evidence: Sequence[str], read: Callable[[str], str | None], *,
    max_chars: int = MAX_EXCERPT_CHARS,
) -> list[Excerpt]:
    """Literal-substring search over the evidence files only, capped at ``max_chars``.

    Named paths come first, truncated to the remaining budget; once the budget is spent no further
    file is read and no empty excerpt is added (tests/test_patrol_b.py::test_search_is_literal_and_capped).
    Term hits in one file are merged into non-overlapping windows of ``CONTEXT_LINES`` either side;
    a merged window that does not fit falls back to its hits' own windows, and any window that still
    does not fit is skipped while the search goes on
    (tests/test_patrol_b.py::test_search_merges_overlapping_windows_and_skips_oversized_ones,
    tests/test_patrol_b.py::test_dense_matches_keep_a_fitting_window).
    """
    allowed = set(evidence)
    out: list[Excerpt] = []
    used = 0

    for path in lookup.paths:
        if used >= max_chars:
            return out
        if path in allowed and (text := read(path)):
            chunk = text[: max_chars - used]
            out.append(Excerpt(path, 1, chunk))
            used += len(chunk)
    for path in evidence:
        if used >= max_chars:
            break
        if not lookup.terms or path in lookup.paths:
            continue
        text = read(path)
        if not text:
            continue
        lines = text.split("\n")
        groups: list[list[int]] = []  # hit line indices whose context windows overlap
        for i, line in enumerate(lines):
            if any(t in line for t in lookup.terms):
                if groups and i - CONTEXT_LINES <= groups[-1][-1] + CONTEXT_LINES + 1:
                    groups[-1].append(i)
                else:
                    groups.append([i])
        for hits in groups:
            lo, hi = max(0, hits[0] - CONTEXT_LINES), min(len(lines), hits[-1] + CONTEXT_LINES + 1)
            chunk = "\n".join(lines[lo:hi])
            if used + len(chunk) <= max_chars:
                if chunk.strip():
                    out.append(Excerpt(path, lo + 1, chunk))
                    used += len(chunk)
                continue
            # the merged window does not fit: fall back to its hits' own windows, without overlap
            covered = 0
            for i in hits:
                lo, hi = max(0, i - CONTEXT_LINES, covered), min(len(lines), i + CONTEXT_LINES + 1)
                chunk = "\n".join(lines[lo:hi])
                if lo < hi and chunk.strip() and used + len(chunk) <= max_chars:
                    out.append(Excerpt(path, lo + 1, chunk))
                    used += len(chunk)
                    covered = hi
    return out


# ---- comparison (heavy) -----------------------------------------------------------


def parse_comparison(answer: str, evidence: Sequence[str], read: Callable[[str], str | None]) -> CheckResult:
    try:
        data = json.loads(answer)
    except (ValueError, TypeError, RecursionError):  # JSONDecodeError is a ValueError
        return CheckResult(False, invalid_reason="comparison_not_json")
    if not isinstance(data, dict):
        return CheckResult(False, invalid_reason="comparison_shape")
    kind = data.get("kind")
    if kind == NO_DIFFERENCE and set(data) == {"kind"}:
        return CheckResult(True, NO_DIFFERENCE)
    if kind == LIST_ONLY and set(data) == {"kind", "reason"} and data.get("reason") in LIST_REASONS:
        return CheckResult(True, LIST_ONLY, list_reason=data["reason"])
    if kind == CORRECTION and set(data) == {"kind", "corrected_text", "quotes"}:
        text, quotes = data["corrected_text"], data["quotes"]
        if not isinstance(text, str) or not text.strip() or not isinstance(quotes, list) or not quotes:
            return CheckResult(False, invalid_reason="correction_shape")
        checked: list[Quote] = []
        for q in quotes:
            if not (isinstance(q, dict) and set(q) == {"path", "text"}
                    and isinstance(q["path"], str) and isinstance(q["text"], str)):
                return CheckResult(False, invalid_reason="quote_shape")
            if not quote_holds(q["path"], q["text"], evidence, read):
                return CheckResult(False, invalid_reason="quote_not_found")
            checked.append(Quote(q["path"], q["text"]))
        return CheckResult(True, CORRECTION, corrected_text=text, quotes=tuple(checked))
    return CheckResult(False, invalid_reason="comparison_shape")


def quote_holds(path: str, text: str, evidence: Sequence[str], read: Callable[[str], str | None]) -> bool:
    if not text.strip() or path not in set(evidence):
        return False
    content = read(path)
    return content is not None and _lf(text) in content


# ---- one section ------------------------------------------------------------------


def _messages(task: str, payload: dict) -> list[dict[str, str]]:
    # the section and the code are data inside one JSON payload, never instructions
    return [
        {"role": "system", "content": task},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False)},
    ]


LOOKUP_TASK = (
    "Given a documentation section, answer with JSON only: "
    '{"paths": [repository file paths], "identifiers": [code identifiers], "terms": [literal search terms]} '
    "naming the code that would confirm or refute the section."
)
COMPARE_TASK = (
    "Compare the documentation section with the code excerpts. Answer with JSON only, one of: "
    '{"kind": "no_difference"}; '
    '{"kind": "correction", "corrected_text": "...", "quotes": [{"path": "...", "text": "exact code text"}]}; '
    '{"kind": "list_only", "reason": "code_wrong" | "unbuilt_plan" | "unclear"}.'
)


def check_section(
    *,
    lexora: Lexora,
    read_metrics: Callable[[], str],
    sleep: Callable[[float], None],
    files: Sequence[str],
    read: Callable[[str], str | None],
    doc_path: str,
    section_text: str,
) -> CheckResult:
    """One section at one pinned commit (``files`` and ``read`` are both bound to it)."""
    models = (LIGHT, HEAVY)
    evidence = evidence_paths(files, doc_path)
    wait_until_idle(read_metrics, models, sleep)
    try:
        answer = lexora.complete(LIGHT, _messages(LOOKUP_TASK, {"doc_path": doc_path, "section": section_text}))
    except Exception:  # noqa: BLE001 - a failed call is an invalid check, retried later
        return CheckResult(False, invalid_reason="light_call_failed")
    lookup = parse_lookup(answer, files)
    if lookup is None:
        return CheckResult(False, invalid_reason="lookup_invalid")
    excerpts = search(lookup, evidence, read)
    examined = tuple(sorted({e.path for e in excerpts}))
    wait_until_idle(read_metrics, models, sleep)
    try:
        answer = lexora.complete(HEAVY, _messages(COMPARE_TASK, {
            "doc_path": doc_path,
            "section": section_text,
            "excerpts": [{"path": e.path, "start_line": e.start_line, "text": e.text} for e in excerpts],
        }))
    except Exception:  # noqa: BLE001
        return CheckResult(False, invalid_reason="heavy_call_failed", examined_paths=examined)
    result = parse_comparison(answer, evidence, read)
    if result.valid and result.kind == NO_DIFFERENCE and not any(e.text.strip() for e in excerpts):
        # no non-blank code was compared, so "no difference" certifies nothing; list_only stays valid
        # (tests/test_patrol_b.py::test_invalid_answers_never_look_like_a_valid_empty_result)
        result = CheckResult(False, invalid_reason="no_difference_without_evidence")
    return CheckResult(
        result.valid, result.kind, result.corrected_text, result.quotes, result.list_reason,
        examined, result.invalid_reason,
    )
