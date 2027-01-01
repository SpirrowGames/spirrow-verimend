"""The claim subject vocabulary (verimend/claims.py)."""

import pytest

from verimend.claims import (
    CLAIM_TYPES,
    CommandSubject,
    EnvParameterSubject,
    PortSubject,
    SettingParameterSubject,
    SubjectError,
    ToolParameterSubject,
    parse_subject,
)


def test_claim_types_are_the_eight_of_the_design() -> None:
    assert set(CLAIM_TYPES) == {"link", "version", "command", "parameter", "port", "path", "behavior", "architecture"}


@pytest.mark.parametrize(
    ("claim_type", "raw", "expected"),
    [
        ("port", '{"polarity": "current", "port": 8118}', PortSubject(polarity="current", port=8118)),
        (
            "port",
            '{"polarity": "negated", "port": 8080, "service": "verimend"}',
            PortSubject(polarity="negated", port=8080, service="verimend"),
        ),
        (
            "parameter",
            '{"polarity": "current", "tool": "research", "param": "query"}',
            ToolParameterSubject(polarity="current", tool="research", param="query"),
        ),
        (
            "parameter",
            '{"polarity": "historical", "env": "VERIMEND_DB_PATH"}',
            EnvParameterSubject(polarity="historical", env="VERIMEND_DB_PATH"),
        ),
        ("command", '{"polarity": "current", "command": "verimend migrate"}', CommandSubject(polarity="current", command="verimend migrate")),
    ],
)
def test_valid_subjects(claim_type, raw, expected) -> None:
    assert parse_subject(claim_type, raw) == expected


def test_null_subject_is_none() -> None:
    assert parse_subject("port", None) is None


def test_types_without_a_model_are_not_validated() -> None:
    assert parse_subject("behavior", '{"anything": 1}') is None


@pytest.mark.parametrize(
    ("claim_type", "raw"),
    [
        ("port", "{not json"),
        ("behavior", "{not json"),  # malformed JSON is a fault for every type
        ("port", '{"polarity": "current", "port": "8080"}'),  # strict: a string is not a port
        ("port", '{"polarity": "current", "port": 70000}'),
        ("port", '{"polarity": "current"}'),
        ("port", '{"polarity": "now", "port": 8080}'),
        ("port", '{"polarity": "current", "port": 8080, "host": "x"}'),  # unknown key
        ("port", '[8080]'),
        ("parameter", '{"polarity": "current", "tool": "t"}'),
        ("parameter", '{"polarity": "current", "tool": "t", "param": "p", "env": "E"}'),
        ("parameter", '{"polarity": "current", "env": ""}'),
        ("parameter", '{"polarity": "current", "setting": "export_dir", "env": "HARTMOSS_EXPORT_DIR"}'),
        ("parameter", '{"polarity": "current", "setting": "export_dir", "tool": "t", "param": "p"}'),
        ("parameter", '{"polarity": "current", "setting": ""}'),
        ("parameter", '{"polarity": "now", "setting": "export_dir"}'),
        ("command", '{"polarity": "current", "command": ""}'),
        ("command", '{"command": "x"}'),
    ],
)
def test_invalid_subjects_raise(claim_type, raw) -> None:
    with pytest.raises(SubjectError):
        parse_subject(claim_type, raw)


@pytest.mark.parametrize(
    ("raw", "cls"),
    [
        ('{"polarity": "current", "tool": "research", "param": "query"}', ToolParameterSubject),
        ('{"polarity": "current", "env": "HARTMOSS_EXPORT_DIR"}', EnvParameterSubject),
        ('{"polarity": "current", "setting": "export_dir"}', SettingParameterSubject),
        ('{"polarity": "current", "setting": "ARCHIVE_ROOT"}', SettingParameterSubject),
    ],
)
def test_the_parameter_adapter_takes_three_shapes(raw: str, cls: type) -> None:
    subject = parse_subject("parameter", raw)
    assert type(subject) is cls
    # The name survives serialisation exactly, case included.
    assert parse_subject("parameter", subject.model_dump_json()) == subject


# --- env value (thread T-verimend-env-checker-value-blind msg-858/860, gate msg-861) -------


def _env(raw: str) -> EnvParameterSubject:
    subject = parse_subject("parameter", raw)
    assert type(subject) is EnvParameterSubject
    return subject


def test_a_legacy_env_subject_without_either_key_reads_as_none() -> None:
    subject = _env('{"polarity": "current", "env": "X"}')
    assert (subject.value_stated, subject.value) == ("none", None)


def test_an_explicit_null_value_without_value_stated_reads_as_none() -> None:
    # A missing key and an explicit null are the same (gate msg-861).
    subject = _env('{"polarity": "current", "env": "X", "value": null}')
    assert (subject.value_stated, subject.value) == ("none", None)


@pytest.mark.parametrize("value_stated", ["none", "other"])
def test_none_and_other_carry_an_explicit_null_value(value_stated: str) -> None:
    subject = _env(f'{{"polarity": "current", "env": "X", "value_stated": "{value_stated}", "value": null}}')
    assert (subject.value_stated, subject.value) == (value_stated, None)


@pytest.mark.parametrize("value", ["var/pine/out", "", " abc ", '"abc"', "`abc`"])
def test_single_keeps_its_string_value_exactly(value: str) -> None:
    import json

    raw = json.dumps({"polarity": "current", "env": "X", "value_stated": "single", "value": value})
    assert _env(raw).value == value


@pytest.mark.parametrize(
    "raw",
    [
        # A string value (the empty string included) without value_stated is rejected.
        '{"polarity": "current", "env": "X", "value": "var/pine/out"}',
        '{"polarity": "current", "env": "X", "value": ""}',
        '{"polarity": "current", "env": "X", "value_stated": "none", "value": "x"}',
        '{"polarity": "current", "env": "X", "value_stated": "other", "value": ""}',
        # single needs a string.
        '{"polarity": "current", "env": "X", "value_stated": "single"}',
        '{"polarity": "current", "env": "X", "value_stated": "single", "value": null}',
        '{"polarity": "current", "env": "X", "value_stated": "single", "value": 8080}',  # strict
        '{"polarity": "current", "env": "X", "value_stated": "many", "value": null}',
    ],
)
def test_value_and_value_stated_must_agree(raw: str) -> None:
    with pytest.raises(SubjectError):
        parse_subject("parameter", raw)
