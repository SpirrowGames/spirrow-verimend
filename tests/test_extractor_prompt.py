"""The extractor prompt's subject-naming rules (thread T-verimend-extractor-path-env-typing msg-774/776/781/783/796).

These pin the structural parts of the rules: the shapes, the order the shape rules are
applied in, and which names the copy-exactly rule covers. They do not pin prose; whether
the model follows the rules is measured on the dev set and asserted on the saved run
(tests/test_eval_dev01_subjects.py).
"""

from __future__ import annotations

import pytest

from verimend.extractor.extract import load_prompt

PROMPT = load_prompt()


import re


def _naming_section() -> str:
    return PROMPT[PROMPT.index("Naming the subject of a `parameter`") : PROMPT.index("Do NOT extract:")]


@pytest.mark.parametrize(
    "rule",
    [
        # the setting shape, and the path rule kept for env and extended to setting
        '`parameter` that is a setting, configuration key or settings field: `{"polarity": ..., "setting": <name>}`',
        "An environment variable assigned a file or directory path stays `parameter`",
        'A setting assigned a file or directory path likewise stays `parameter` with `{"polarity": ..., "setting": <name>}`',
        # a written name comes first, and is never replaced by rule 4
        "A written name comes first.",
        "rule 4 never overrides a written name",
        # no invention
        "never invent one",
        "`path` with `subject: null`",
    ],
)
def test_the_prompt_carries_the_rule(rule: str) -> None:
    assert rule in PROMPT


def test_the_copy_exactly_rule_covers_setting_and_tool_names_only() -> None:
    """The cut (msg-796/798): exact env naming waits for the value-aware env check
    (T-verimend-env-checker-value-blind). One sentence asks for an exact copy, and its
    object is a setting's or a tool's name, never an environment variable's."""
    sentences = [x for x in re.split(r"(?<=[.:])\s+", _naming_section()) if "character for character" in x]
    assert len(sentences) == 1
    (copy,) = sentences
    assert copy.startswith("Copy a setting's name, or a tool's name and its parameter, character for character")
    assert not re.search(r"\benv\b|environment", copy, re.IGNORECASE)


def test_the_shape_rules_come_in_order() -> None:
    a = PROMPT.index("A flag or parameter of a named tool or command")
    b = PROMPT.index("The source says what the name is.")
    c = PROMPT.index("an all-uppercase name gives")
    assert a < b < c


def test_what_the_source_calls_a_name_wins_over_its_shell_syntax() -> None:
    """Rule 3b: a configuration key written as ``export NAME=...`` is a setting (PR #47 gate round 2, obj 2).
    Within 3b the setting description comes before the env description, and both before shell syntax."""
    b = _naming_section()
    b = b[b.index("The source says what the name is.") : b.index("Otherwise, for a name explicitly tied")]
    assert "What the source calls the name wins over how it is written" in b
    setting = b.index("Called a setting, configuration key or settings field")
    env = b.index("Called an environment variable")
    shell = b.index("Called neither, but written in a shell environment form")
    assert setting < env < shell
    assert '`export SPOOL_ROOT=var/pine/spool` gives `"setting": "SPOOL_ROOT"`' in b


def test_a_named_tool_parameter_is_a_tool_subject_not_a_setting() -> None:
    """Rule 3a covers a named tool's non-flag parameter (an MCP tool's included), before the
    naming-style fallback of rule 3c can make it a setting (PR #47 gate round 3, obj 1)."""
    a = _naming_section()
    a = a[a.index("A flag or parameter of a named tool or command") : a.index("The source says what the name is.")]
    assert "an MCP tool included" in a
    assert '`"tool": "research", "param": "output_dir"`' in a
    assert "Rules b and c never apply to such a pair." in a
