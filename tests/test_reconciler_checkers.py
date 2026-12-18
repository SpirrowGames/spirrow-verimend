"""Checker-level tests for subject binding (thread T-verimend-checker-subject-binding, D1).

``check_port`` matches a claimed port against any ``ports`` fact carrying the
same number, so a claim that port 8000 belongs to ``magickit-mcp`` is verified
by a literal 8000 that belongs to the GPU metrics exporter (the pattern of dev
``stale-01-api-ports`` c2). The reproduction below records that defect under a
strict ``xfail``. The fix PR, which lands only after the round-2 holdout run of
T-verimend-stale-precision-to-90, removes the ``xfail``, and the test then
becomes an ordinary regression test.

The controls are ordinary tests. They pass now and must still pass after the
fix: a matching subject is still ``verified``.

The wrong-subject *command* case is not here. ``CommandSubject`` has no field
that names a unit or package, so no command claim can name the wrong subject
yet. That work is D2/D3 of the same thread. The command tests below are
controls only.

Facts are built as ``FactRow`` directly. Nothing here reads ``eval/golden/``.
"""

from __future__ import annotations

import pytest

from verimend.claims import CommandSubject, EnvParameterSubject, PortSubject, SettingParameterSubject
from verimend.reconciler.checkers import FactRow, check_command, check_parameter, check_port

# Port facts copied from dev stale-01-api-ports (magickit @ 2ad86bf).
GPU_METRICS_8000 = FactRow(
    id=1,
    content={
        "extractor": "ports",
        "port": 8000,
        "via": "url",
        "context": 'gpu_metrics_url: "http://localhost:8000/metrics"',
    },
)
MCP_8114 = FactRow(
    id=2,
    content={
        "extractor": "ports",
        "port": 8114,
        "via": "assign",
        "context": "mcp_port: int = Field(default=8114)",
    },
)
PORT_FACTS = (GPU_METRICS_8000, MCP_8114)


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="T-verimend-checker-subject-binding: port_literal ignores subject.service",
)
def test_port_wrong_subject_is_not_verified():
    """P-wrong: 8000 is declared, but for the GPU exporter, not for magickit-mcp.

    The fix may answer ``None`` (deferred) or ``stale``. ``stale`` is not
    required, because port facts carry no service attribution today.
    """
    subject = PortSubject(polarity="current", port=8000, service="magickit-mcp")

    d = check_port(subject, PORT_FACTS)

    assert d is None or d.result == "stale"


def test_port_without_service_is_verified_by_literal():
    """P-nosvc: no service is claimed, so the literal match is all there is to check."""
    subject = PortSubject(polarity="current", port=8000, service=None)

    d = check_port(subject, PORT_FACTS)

    assert d is not None
    assert d.result == "verified"
    assert d.match == "port_literal"
    assert d.fact_ids == (1,)


def test_port_matching_subject_is_verified():
    """P-match: the only 8114 fact names the MCP server in its context."""
    subject = PortSubject(polarity="current", port=8114, service="magickit-mcp")
    mcp = FactRow(
        id=3,
        content={
            "extractor": "ports",
            "port": 8114,
            "via": "flag",
            "context": "exec magickit-mcp --port 8114",
        },
    )

    d = check_port(subject, (GPU_METRICS_8000, mcp))

    assert d is not None
    assert d.result == "verified"
    assert d.fact_ids == (3,)


def test_command_exact_systemd_exec_is_verified():
    """C-exact: the claim is the unit's ExecStart command."""
    command = "/opt/magickit/.venv/bin/magickit-mcp --host 0.0.0.0"
    fact = FactRow(
        id=10,
        content={"extractor": "entrypoints", "kind": "systemd_exec", "unit": "magickit-mcp.service", "command": command},
    )

    d = check_command(CommandSubject(polarity="current", command=command), (fact,))

    assert d is not None
    assert d.result == "verified"
    assert d.match == "exact"
    assert d.fact_ids == (10,)


def test_command_prefix_console_script_is_verified():
    """C-prefix: arguments after a declared console script."""
    fact = FactRow(
        id=11,
        content={"extractor": "entrypoints", "kind": "console_script", "name": "verimend", "target": "verimend.__main__:main"},
    )

    d = check_command(CommandSubject(polarity="current", command="verimend collect --repo x"), (fact,))

    assert d is not None
    assert d.result == "verified"
    assert d.match == "prefix"
    assert d.fact_ids == (11,)


def test_command_without_matching_entry_point_is_undecided():
    """C-none: no declared entry point matches, so the checker gives no verdict."""
    fact = FactRow(
        id=12,
        content={"extractor": "entrypoints", "kind": "console_script", "name": "magickit", "target": "magickit.main:main"},
    )

    d = check_command(CommandSubject(polarity="current", command="verimend collect --repo x"), (fact,))

    assert d is None


def test_a_setting_subject_is_left_to_the_llm() -> None:
    # A field name has no deterministic check: even an exact settings_field match is not decided here.
    fact = FactRow(1, {"extractor": "config_keys", "kind": "settings_field", "field": "export_dir", "env": "HARTMOSS_EXPORT_DIR"})
    assert check_parameter(SettingParameterSubject(polarity="current", setting="export_dir"), [fact]) is None


# --- env value (thread T-verimend-env-checker-value-blind msg-858/860) -------------------


def _env_fact(fact_id: int, default: object = "missing", kind: str = "env_read", env: str = "X") -> FactRow:
    content = {"extractor": "config_keys", "kind": kind, "env": env}
    if default != "missing":
        content["default"] = default
    return FactRow(fact_id, content)


def _single(value: str) -> EnvParameterSubject:
    return EnvParameterSubject(polarity="current", env="X", value_stated="single", value=value)


def test_env_none_is_verified_on_the_read_alone() -> None:
    decision = check_parameter(EnvParameterSubject(polarity="current", env="X"), [_env_fact(1, "'other'")])
    assert decision is not None and decision.result == "verified" and decision.match is None
    assert decision.reason == "environment variable 'X' is read"


def test_env_other_goes_to_the_judge() -> None:
    subject = EnvParameterSubject(polarity="current", env="X", value_stated="other")
    assert check_parameter(subject, [_env_fact(1, "'json'")]) is None


@pytest.mark.parametrize(
    ("value", "default"),
    [("var/pine/out", "'var/pine/out'"), ("8080", "8080"), ("0.5", "0.5"), ("", "''"), ("", '""')],
)
def test_env_single_is_verified_when_the_literal_default_equals_it(value: str, default: str) -> None:
    decision = check_parameter(_single(value), [_env_fact(1, default)])
    assert decision is not None and decision.result == "verified" and decision.match == "value"


@pytest.mark.parametrize(
    ("value", "default"),
    [
        ("var/pine/old", "'var/pine/out'"),  # mismatch: never stale, the judge decides
        ("", "'x'"),  # an empty documented value against a non-empty default
        ('"abc"', "'abc'"),  # quotes the extractor kept are part of the value; nothing is stripped
        ("`abc`", "'abc'"),  # nor are backticks
        (" abc ", "'abc'"),  # nor is whitespace trimmed
        ("abc", "' abc '"),
        ("True", "True"),  # a bool is not compared
        ("1", "True"),
        ("x", "os.environ['Y']"),  # not a literal
        ("8080", "'8081'"),
    ],
)
def test_env_single_goes_to_the_judge_when_the_default_is_not_that_value(value: str, default: str) -> None:
    assert check_parameter(_single(value), [_env_fact(1, default)]) is None


def test_env_single_goes_to_the_judge_on_a_required_read() -> None:
    # os.environ["X"]: config_keys writes default None.
    assert check_parameter(_single("a"), [_env_fact(1, None)]) is None


def test_env_single_goes_to_the_judge_when_a_hit_has_no_default_key() -> None:
    assert check_parameter(_single("a"), [_env_fact(1)]) is None


def test_env_single_goes_to_the_judge_when_two_reads_have_different_defaults() -> None:
    assert check_parameter(_single("a"), [_env_fact(1, "'a'"), _env_fact(2, "'b'")]) is None


def test_env_single_goes_to_the_judge_when_a_settings_field_of_the_variable_differs() -> None:
    facts = [_env_fact(1, "'a'"), _env_fact(2, "'b'", kind="settings_field")]
    assert check_parameter(_single("a"), facts) is None


def test_env_single_is_verified_on_every_agreeing_hit_and_ignores_other_variables() -> None:
    facts = [_env_fact(1, "'a'"), _env_fact(2, "'a'", kind="settings_field"), _env_fact(3, "'b'", env="Y")]
    decision = check_parameter(_single("a"), facts)
    assert decision is not None and decision.fact_ids == (1, 2)


def test_env_single_with_no_hit_is_undecided() -> None:
    assert check_parameter(_single("a"), [_env_fact(1, "'a'", env="Y")]) is None


def test_env_single_goes_to_the_judge_when_an_int_default_is_too_long_to_print() -> None:
    # PR #49 gate round 1, obj 2: literal_eval accepts the hex literal, str() of the int
    # raises ValueError under the decimal conversion limit; that defers, it does not abort.
    import sys

    limit = sys.get_int_max_str_digits()
    sys.set_int_max_str_digits(4300)
    try:
        assert check_parameter(_single("1"), [_env_fact(1, "0x" + "f" * 4000)]) is None
    finally:
        sys.set_int_max_str_digits(limit)
