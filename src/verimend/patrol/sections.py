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

_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)[ \t#]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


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
        fm = _FENCE.match(bare)
        if fence is not None:
            if fm and fm.group(1)[0] == fence[0] and len(fm.group(1)) >= len(fence):
                fence = None
            lines.append(line)
            continue
        if fm:
            fence = fm.group(1)
            lines.append(line)
            continue
        hm = _HEADING.match(bare)
        if hm is None:
            lines.append(line)
            continue
        flush()
        level, title = len(hm.group(1)), hm.group(2)
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        path = " > ".join(t for _, t in stack)
        lines = [line]
    flush()
    return out
