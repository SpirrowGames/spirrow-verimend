"""The extractor prompt's subject-naming rules (thread T-verimend-extractor-path-env-typing msg-774/776/781/783/796;
the env value and exact env naming: T-verimend-env-checker-value-blind msg-856/858).

These pin the structural parts of the rules: the subject shapes, the numbered rules and
the order the shape rules are applied in, and which names the copy-exactly rule covers.
They key mostly on rule numbers and JSON subject shapes rather than sentences (PR #47
gate round 4, obj 3), but not entirely: a few worked examples are pinned verbatim
(rule 3a's MCP example, rule 3b's ``export SPOOL_ROOT`` example) and a few words
("never invent"), so rewording those fails
here on purpose and the test is updated with the prompt (PR #47 gate round 6). Whether the model follows the
rules is measured on the dev set and asserted on the saved run
(tests/test_eval_dev01_subjects.py).
"""

from __future__ import annotations

import re

from verimend.extractor.extract import load_prompt

PROMPT = load_prompt()

TOOL = '"tool":'
ENV = '"env":'
SETTING = '"setting":'


def _subject_rules() -> str:
    return PROMPT[PROMPT.index("Subject rules:") : PROMPT.index("Naming the subject of a `parameter`")]


def _naming_section() -> str:
    return PROMPT[PROMPT.index("Naming the subject of a `parameter`") : PROMPT.index("Do NOT extract:")]


def _numbered(text: str, pattern: str) -> dict[str, str]:
    """Split ``text`` at line-leading markers matching ``pattern`` (group 1 is the label)."""
    marks = list(re.finditer(pattern, text, re.MULTILINE))
    return {m.group(1): text[m.end() : (marks[i + 1].start() if i + 1 < len(marks) else len(text))] for i, m in enumerate(marks)}


def _rules() -> dict[str, str]:
    return _numbered(_naming_section(), r"^(\d)\. ")


def _shape_rules() -> dict[str, str]:
    return _numbered(_rules()["3"], r"^\s+([a-z])\. ")


def test_the_parameter_subject_has_three_shapes() -> None:
    rules = _subject_rules()
    for shape in ('{"polarity": ..., "tool": <tool name>, "param": <parameter name>}',
                  '{"polarity": ..., "env": <VARIABLE_NAME>, "value_stated": "none"|"single"|"other", "value": <string or null>}',
                  '{"polarity": ..., "setting": <name>}'):
        assert shape in rules


def test_a_path_value_keeps_a_named_parameter_subject() -> None:
    # The env path rule as on main, extended to settings.
    line = next(x for x in _subject_rules().splitlines() if "assigned a file or directory path" in x)
    assert ENV in line and SETTING in line and "`path`" in line


def test_the_naming_rules_are_numbered_one_to_four_with_two_shape_rules() -> None:
    assert sorted(_rules()) == ["1", "2", "3", "4"]
    assert list(_shape_rules()) == ["a", "b"]


def test_rule_one_puts_a_written_name_before_rule_four() -> None:
    assert "rule 4" in _rules()["1"]


def test_rule_four_never_invents_a_name_and_falls_back_to_a_null_path() -> None:
    four = _rules()["4"]
    assert "never invent" in four
    assert "`path` with `subject: null`" in four


def test_the_copy_exactly_rule_covers_env_names_too() -> None:
    """Exact naming (msg-763 requirement 2) lands with the value-aware env check
    (T-verimend-env-checker-value-blind msg-856/858): one sentence asks for an exact
    copy, and its object is a setting's, an environment variable's or a tool's name."""
    sentences = [x for x in re.split(r"(?<=[.:])\s+", _naming_section()) if "character for character" in x]
    assert len(sentences) == 1
    (copy,) = sentences
    assert "setting" in copy and "tool" in copy and "environment variable's name" in copy
    for word in ("never shorten", "lowercase", "uppercase", "add or drop a prefix", "derive"):
        assert word in _rules()["2"]


def test_the_env_subject_states_its_value_in_three_kinds() -> None:
    rules = _subject_rules()
    for kind in ('`"single"`', '`"other"`', '`"none"`'):
        assert kind in rules
    # The extractor alone removes the outer delimiters; nothing inside them changes.
    assert "nothing inside them changed" in rules
    assert 'An empty value is `""`' in rules
    path = next(x for x in rules.splitlines() if "assigned a file or directory path" in x)
    assert '"value_stated": "single"' in path


def test_the_shape_rules_give_tool_then_called_setting_only() -> None:
    """Rule 3 has two shape rules. PR #47 gate round 6, obj 1 (cut): the naming-style
    fallback (a tied name not all in uppercase -> setting) was measured on a bare lowercase
    assignment and the model did not follow it, so it was removed; only a name the source
    calls a setting becomes ``{setting}``."""
    a, b = (_shape_rules()[k] for k in "ab")
    assert TOOL in a and ENV not in a and SETTING not in a
    assert SETTING in b and ENV not in b
    assert "uppercase" not in _rules()["3"]


def test_an_env_value_is_a_json_string_even_when_it_is_a_number() -> None:
    """PR #49 gate round 1, obj 1: the integer rule would make ``"value": 4``, which the
    strict subject rejects; an env ``value`` is exempt and the example shows ``"4"``."""
    line = next(x for x in _subject_rules().splitlines() if "Integers are JSON numbers" in x)
    assert "except an environment variable's `value`" in line
    assert '"value": "4"' in line


def test_the_naming_rules_prescribe_no_env_subject() -> None:
    """When a name is an environment variable stays as the subject rules say: the naming
    rules copy an env name exactly but never classify a name as ``env`` (shell form,
    all-uppercase, heading inheritance and rule 3c stay out; thread
    T-verimend-env-checker-value-blind msg-853 out of scope, msg-856 §3)."""
    assert ENV not in _naming_section()
    assert "uppercase" not in _rules()["3"]
    assert "heading" not in _naming_section()


def test_rule_3a_covers_a_named_mcp_tool_parameter() -> None:
    """A named tool's non-flag parameter (an MCP tool's included) is a tool subject, before
    any setting rule (PR #47 gate round 3, obj 1)."""
    a = _shape_rules()["a"]
    assert "MCP" in a
    assert '`"tool": "research", "param": "output_dir"`' in a


def test_rule_3b_makes_a_configuration_key_in_shell_form_a_setting() -> None:
    """What the source calls a name wins over how it is written: a configuration key
    written as ``export NAME=...`` is a setting (PR #47 gate round 2, obj 2)."""
    assert '`export SPOOL_ROOT=var/pine/spool` gives `"setting": "SPOOL_ROOT"`' in _shape_rules()["b"]
