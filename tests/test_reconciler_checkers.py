"""Checker-level tests for subject binding (thread T-verimend-checker-subject-binding, D1).

Before D1, ``check_port`` matched a claimed port against any ``ports`` fact
carrying the same number, so a claim that port 8000 belonged to ``magickit-mcp``
was verified by a literal 8000 that belonged to the GPU metrics exporter (the
pattern of dev ``stale-01-api-ports`` c2). #36 recorded that defect under a
strict ``xfail``; D1 removed the ``xfail``, and the reproduction is now an
ordinary regression test.

The contract: a claim naming a service is verified only by an anchored
declaration form (``<service>_port=<port>`` with a complete key, or
``exec <service> --port <port>`` with the exact executable name) on the whole
line; every other context is ``None``. The controls show that a matching
subject is still ``verified``.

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


def test_port_wrong_subject_is_not_verified():
    """P-wrong: 8000 is declared, but for the GPU exporter, not for magickit-mcp.

    The fix answers ``None`` (deferred): port facts carry no service
    attribution, so nothing contradicts the claim and ``stale`` is not allowed.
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
    assert d.match == "port_service"
    assert d.fact_ids == (3,)


def _pfact(fact_id: int, port: int, context: str) -> FactRow:
    return FactRow(id=fact_id, content={"extractor": "ports", "port": port, "via": "assign", "context": context})


@pytest.mark.parametrize(
    "context",
    [
        "MAGICKIT_MCP_PORT=8114",
        "export MAGICKIT_MCP_PORT=8114",
        "magickit_mcp_port: 8114",
        '"magickit-mcp_port": "8114",',
        "MAGICKIT_MCP_PORT=8114  # the MCP server",
        "exec magickit-mcp --port=8114",
    ],
)
def test_port_declared_for_the_service_is_verified(context: str):
    """P-key and Form F variants: the whole key prefix / executable is the service."""
    subject = PortSubject(polarity="current", port=8114, service="magickit-mcp")

    d = check_port(subject, (_pfact(5, 8114, context),))

    assert d is not None
    assert (d.result, d.match, d.fact_ids) == ("verified", "port_service", (5,))


@pytest.mark.parametrize(
    ("service", "port", "context"),
    [
        # P-svc-unnamed / P-consumer-comment: the name is only in a comment, or absent.
        ("magickit-mcp", 8000, 'gpu_metrics_url = "http://localhost:8000/metrics"  # used by magickit-mcp'),
        ("magickit-mcp", 8114, "mcp_port: int = Field(default=8114)"),
        # P-multi-port: another flag and port on the same line.
        ("magickit-mcp", 8114, "exec magickit-mcp --port 8114 --metrics-port 8000"),
        # Form F with the service as an argument of another executable (upstream).
        ("magickit-mcp", 8114, "exec metrics-proxy --upstream magickit-mcp --port 8114"),
        ("magickit-mcp", 8114, "magickit-mcp --port 8114 and more"),
        # P-reverse-partial / P-forward-partial: a part of the identifier is not the identifier.
        ("mcp", 8114, "MAGICKIT_MCP_PORT=8114"),
        ("magickit-mcp", 8114, "MCP_PORT=8114"),
        # Hyphenated and dotted prefixes: the complete key is another identifier.
        ("magickit-mcp", 8114, "other-magickit_mcp_port: 8114"),
        ("magickit-mcp", 8114, "other.magickit_mcp_port: 8114"),
        # Commented-out declarations, leading or trailing.
        ("magickit-mcp", 8114, "# MAGICKIT_MCP_PORT=8114"),
        ("magickit-mcp", 8114, "// MAGICKIT_MCP_PORT=8114"),
        ("magickit-mcp", 8114, "OTHER_PORT=9000  # MAGICKIT_MCP_PORT=8114"),
        # A declaration of the service, but of another value.
        ("magickit-mcp", 8114, "MAGICKIT_MCP_PORT=81140"),
        # ``//`` is an ordinary shell argument, not a comment: the line has more arguments.
        ("magickit-mcp", 8114, "exec magickit-mcp --port 8114 // --port 8000"),
        ("magickit-mcp", 8114, "exec magickit-mcp --port 8114 //server/share"),
        # ``//`` after a key value is not a comment either: in Python it is floor division.
        ("relay-admin", 7462, "relay_admin_port = 7462 // 2"),
        ("magickit-mcp", 8114, "MAGICKIT_MCP_PORT=8114  // the MCP server"),
    ],
)
def test_port_unbound_contexts_are_undecided(service: str, port: int, context: str):
    subject = PortSubject(polarity="current", port=port, service=service)

    assert check_port(subject, (_pfact(5, port, context),)) is None


@pytest.mark.parametrize(
    ("service", "context"),
    [
        # An executable name is compared exactly: no case folding, no ``.``/``-`` aliasing.
        ("relay-admin", "exec relay.admin --port 7462"),
        ("relay-admin", "exec Relay-Admin --port 7462"),
        ("relay-admin", "exec relay_admin --port 7462"),
        # A key is the name, its snake_case spelling, or that spelling upper-cased -- nothing else.
        ("relay-admin", "relay.admin_port: 7462"),
        ("relay-admin", "Relay_Admin_PORT=7462"),
        ("relay-admin", "RELAY_ADMIN_port=7462"),
        ("relay.admin", "relay_admin_port: 7462"),
        ("relay.admin", "RELAY_ADMIN_PORT=7462"),
    ],
)
def test_port_name_collisions_are_undecided(service: str, context: str):
    subject = PortSubject(polarity="current", port=7462, service=service)

    assert check_port(subject, (_pfact(5, 7462, context),)) is None


@pytest.mark.parametrize(
    ("service", "context"),
    [
        ("relay-admin", "exec relay-admin --port 7462"),
        ("relay-admin", "relay_admin_port: 7462"),
        ("relay-admin", "RELAY_ADMIN_PORT=7462"),
        ("relay-admin", "relay-admin_port: 7462"),
        ("relay.admin", "exec relay.admin --port 7462"),
        ("relay.admin", "relay.admin_port: 7462"),
    ],
)
def test_port_supported_name_spellings_are_verified(service: str, context: str):
    subject = PortSubject(polarity="current", port=7462, service=service)

    d = check_port(subject, (_pfact(5, 7462, context),))

    assert d is not None and (d.result, d.match) == ("verified", "port_service")


@pytest.mark.parametrize("service", ["監視", "--", "..."])
def test_port_unreadable_service_is_undecided(service: str):
    """P-nonascii: a service the forms cannot read is not treated as no service."""
    subject = PortSubject(polarity="current", port=8000, service=service)

    assert check_port(subject, PORT_FACTS) is None


def test_port_with_short_port_number_is_verified():
    """An anchored declaration needs no 4-5 digit heuristic."""
    subject = PortSubject(polarity="current", port=808, service="http")

    d = check_port(subject, (_pfact(5, 808, "HTTP_PORT=808"),))

    assert d is not None and d.match == "port_service"


def test_port_cites_only_bound_facts():
    """P-cite: two 8114 facts, one declared for the service and one not."""
    subject = PortSubject(polarity="current", port=8114, service="magickit-mcp")
    facts = (_pfact(5, 8114, "MAGICKIT_MCP_PORT=8114"), MCP_8114)

    d = check_port(subject, facts)

    assert d is not None
    assert (d.result, d.match, d.fact_ids) == ("verified", "port_service", (5,))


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
