"""The extractor prompt's subject-naming rules (thread T-verimend-extractor-path-env-typing msg-774/776/781/783).

These pin that the rules are in the text the extractor sends. Whether the model follows
them is measured on the dev set, not here.
"""

from __future__ import annotations

import pytest

from verimend.extractor.extract import load_prompt

PROMPT = load_prompt()


@pytest.mark.parametrize(
    "rule",
    [
        # the setting shape, and the path rule kept for env and extended to setting
        '`parameter` that is a setting, configuration key or settings field: `{"polarity": ..., "setting": <name>}`',
        "An environment variable assigned a file or directory path stays `parameter`",
        'A setting assigned a file or directory path likewise stays `parameter` with `{"polarity": ..., "setting": <name>}`',
        # written name first; the name tied to this value, copied exactly
        "A written name comes first.",
        "rule 4 never overrides a written name",
        "The name is the one the source explicitly ties to this claim's value.",
        "though there can be others",
        "a heading that names the setting and governs the paragraph giving its value",
        "Copy the name character for character",
        "never shorten, lowercase, expand or derive it",
        "Never use one setting's name for another setting's value",
        "`PINE_INDEX_DIR=var/pine/idx`",
        # shape order: CLI flag, then what the source says, then naming style
        "the first rule that applies wins",
        "A flag of a named tool or command (`frob --output-dir=var/archive`)",
        "The source says what the name is.",
        "whatever its syntax",
        '`SPOOL_ROOT=var/pine/spool` gives `"setting": "SPOOL_ROOT"`',
        "an all-uppercase name gives",
        "any other identifier gives",
        # no invention
        "never invent one",
        "`path` with `subject: null`",
    ],
)
def test_the_prompt_carries_the_subject_naming_rule(rule: str) -> None:
    assert rule in PROMPT


def test_the_shape_rules_come_in_order() -> None:
    a = PROMPT.index("A flag of a named tool or command")
    b = PROMPT.index("The source says what the name is.")
    c = PROMPT.index("an all-uppercase name gives")
    assert a < b < c
