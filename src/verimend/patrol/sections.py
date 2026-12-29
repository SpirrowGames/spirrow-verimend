"""Splitting a Markdown document into sections (rev 12 Obj-30-2).

A section starts at an ATX heading (``#`` .. ``######``) outside a fenced code block and runs to
the next one; text before the first heading is section 0 with an empty heading path. A section's
identity is its ``ordinal`` -- its position in this list -- so two headings with the same text are
two sections (tests/test_patrol_a.py::test_repeated_headings_are_distinct_sections). The heading
path (parents joined by `` > ``) is for display only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# An ATX heading: 1-6 ``#`` followed by whitespace or the end of the line (so ``##`` alone is an
# empty heading); a closing ``#`` run is syntax only when whitespace separates it from the title,
# so ``# C#`` keeps its hash (tests/test_patrol_a.py::test_atx_headings_follow_commonmark).
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?=[ \t]|$)(.*)$")
_CLOSING_HASHES = re.compile(r"(?:^|[ \t]+)#+$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
# A closing fence carries nothing but whitespace after its delimiter, so a ```python line inside a
# fence is code (tests/test_patrol_a.py::test_a_fence_closes_only_on_a_bare_delimiter).
_CLOSING_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")


@dataclass(frozen=True)
class Section:
    ordinal: int
    heading_path: str
    text: str


def split_sections(markdown: str) -> list[Section]:
    out: list[Section] = []
    stack: list[tuple[int, str]] = []
    path = ""
    lines: list[str] = []
    fence: str | None = None

    def flush() -> None:
        if lines or out or path:
            out.append(Section(len(out), path, "".join(lines)))

    for line in markdown.splitlines(keepends=True):
        bare = line.rstrip("\r\n")
        if fence is not None:
            cm = _CLOSING_FENCE.match(bare)
            if cm and cm.group(1)[0] == fence[0] and len(cm.group(1)) >= len(fence):
                fence = None
            lines.append(line)
            continue
        fm = _FENCE.match(bare)
        if fm:
            fence = fm.group(1)
            lines.append(line)
            continue
        hm = _HEADING.match(bare)
        if hm is None:
            lines.append(line)
            continue
        flush()
        level = len(hm.group(1))
        title = _CLOSING_HASHES.sub("", hm.group(2).strip(" \t")).strip(" \t")
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        path = " > ".join(t for _, t in stack)
        lines = [line]
    flush()
    return out
