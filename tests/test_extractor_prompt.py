"""The extractor prompt's subject-naming rules (thread T-verimend-extractor-path-env-typing msg-774/776/781/783/796).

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
        # written name first; the name tied to this value, copied exactly (setting / tool only, msg-796)
        "Naming the subject of a `parameter` that is a setting or a tool parameter:",
        "A written name comes first.",
        "If the chunk writes the claim's tool and parameter, or its setting, emit that subject",
        "rule 4 never overrides a written name",
        "The name is the one the source explicitly ties to this claim's value.",
        "though there can be others",
        "a heading that names the setting and governs the paragraph giving its value",
        '`### export_dir` followed by "The default directory is `var/pine/out`." gives `"setting": "export_dir"`',
        "Copy a setting's name, or a tool's name and its parameter, character for character",
        "never shorten, lowercase, expand or derive it",
        "Never use one setting's name for another setting's value",
        "`index_dir=var/pine/idx`",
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


def test_no_exact_env_naming_rule_is_added() -> None:
    """The cut (msg-796 / 798): asking for the exact env name waits for the value-aware env check
    (``T-verimend-env-checker-value-blind``), so the naming rules name no environment variable."""
    start = PROMPT.index("Naming the subject of a `parameter`")
    end = PROMPT.index("Do NOT extract:")
    naming = PROMPT[start:end]
    assert "PINE_EXPORT_DIR" not in naming
    assert "its environment variable" not in naming
    assert '"env": "' not in naming
