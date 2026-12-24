"""Deterministic checkers (docs/design.md 5.3). No LLM, no reading of claim text.

Each checker is a pure function ``(subject, facts) -> Decision | None``:

- it sees only the structured subject (``verimend.claims``) of a claim whose
  polarity is ``current`` -- the caller holds back every other claim;
- ``facts`` are the facts of the claim's own repository in the claim's own run;
- ``None`` means "cannot be decided deterministically": no verdict is written
  and the claim is left for the LLM stage.

**A checker returns ``stale`` only when a fact that contradicts the claim
exists** (the hallucination guard of 5.3, applied from the deterministic stage
on). "No fact mentions it" is never stale: an extractor that failed stores no
facts at all (``collector/run.py``), so absence proves nothing. Whenever the
facts are incomplete about the subject, the answer is ``None``.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from verimend.claims import (
    CommandSubject,
    EnvParameterSubject,
    ParameterSubject,
    PortSubject,
    SettingParameterSubject,
    Subject,
    ToolParameterSubject,
)


@dataclass(frozen=True)
class FactRow:
    id: int
    content: dict[str, Any]

    @property
    def extractor(self) -> str | None:
        return self.content.get("extractor")


@dataclass(frozen=True)
class Decision:
    result: Literal["verified", "stale"]
    fact_ids: tuple[int, ...]
    reason: str
    match: str | None = field(default=None)

    def evidence(self, checker: str) -> dict[str, Any]:
        evidence: dict[str, Any] = {"checker": checker, "fact_ids": list(self.fact_ids), "reason": self.reason}
        if self.match is not None:
            evidence["match"] = self.match
        return evidence


Checker = Callable[[Any, Sequence[FactRow]], "Decision | None"]


def check_port(subject: PortSubject, facts: Sequence[FactRow]) -> Decision | None:
    """verified when the port is declared for the claimed service; else undecided.

    - ``subject.service is None``: any ``ports`` fact with the number verifies,
      ``match="port_literal"`` (a weak match: the number appears somewhere)
      (tests/test_reconciler_checkers.py::test_port_without_service_is_verified_by_literal).
    - ``subject.service`` set: only a fact whose ``context`` is one of the two
      anchored declaration forms below, naming the whole service identifier and
      this port, verifies, ``match="port_service"``, citing only those facts
      (tests/test_reconciler_checkers.py::test_port_cites_only_bound_facts).
      Any other context -- a comment, a consumer, a line with other arguments
      or ports -- leaves the claim undecided
      (tests/test_reconciler_checkers.py::test_port_unbound_contexts_are_undecided).
      So does a service the forms cannot read
      (tests/test_reconciler_checkers.py::test_port_unreadable_service_is_undecided).

    Never ``stale``: a fact for another port attributes that port to nobody, so it
    contradicts nothing. A missing port is not stale either -- ports read from the
    environment or another repository leave no literal here.
    """
    hits = [f for f in facts if f.extractor == "ports" and f.content.get("port") == subject.port]
    if not hits:
        return None
    if subject.service is None:
        return Decision(
            "verified",
            _ids(hits),
            f"port {subject.port} appears as a literal in {len(hits)} place(s)",
            match="port_literal",
        )
    if not _SERVICE_RE.fullmatch(subject.service):
        return None
    bound = [f for f in hits if _declares_port_for(f.content.get("context"), subject.service, subject.port)]
    if not bound:
        return None
    return Decision(
        "verified",
        _ids(bound),
        f"port {subject.port} is declared for {subject.service} in {len(bound)} place(s)",
        match="port_service",
    )


# A service name the declaration forms can compare. Anything else (non-ASCII,
# punctuation only) is undecided, never treated as "no service".
_SERVICE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
# Form K: a standalone key/value assignment whose complete key is ``<service>_port``,
# e.g. ``MAGICKIT_MCP_PORT=8114``, ``magickit_mcp_port: 8114``, ``"x_port": 8114,``.
_FORM_K = re.compile(
    r"""(?:export\s+)?(?P<q>['"]?)(?P<key>[A-Za-z0-9_.-]+)(?P=q)\s*[=:]\s*(?P<v>['"]?)(?P<port>[0-9]+)(?P=v)\s*,?""",
)
# Form F: ``exec <service> --port <port>`` with nothing else on the line.
_FORM_F = re.compile(r"""exec\s+(?P<exe>[A-Za-z0-9._-]+)\s+--port(?:=|\s+)(?P<v>['"]?)(?P<port>[0-9]+)(?P=v)""")


def _port_keys(service: str) -> frozenset[str]:
    """The complete keys that declare ``service``'s port: the name as written, its
    snake_case spelling (``-`` -> ``_``, the configuration-key convention) and that
    spelling upper-cased (the environment-variable convention). Nothing else -- no
    case folding of the name, and ``.`` is not an alias of ``-``
    (tests/test_reconciler_checkers.py::test_port_name_collisions_are_undecided)."""
    snake = service.replace("-", "_")
    return frozenset({f"{service}_port", f"{snake}_port", f"{snake.upper()}_PORT"})


def _code_part(context: str, comment: str) -> str | None:
    """``context`` with a trailing comment (``comment`` after whitespace) removed;
    None for a comment line."""
    code = context.strip()
    if code.startswith(("#", "//", ";")):
        return None
    return re.split(comment, code, maxsplit=1)[0].strip() or None


def _declares_port_for(context: object, service: str, port: int) -> bool:
    if not isinstance(context, str):
        return False
    # Configuration lines: ``#`` and ``//`` both start a trailing comment.
    code = _code_part(context, r"\s(?:#|//)")
    k = _FORM_K.fullmatch(code) if code else None
    if k is not None and int(k.group("port")) == port:
        return k.group("key") in _port_keys(service)
    # Shell lines: only ``#`` does; ``//`` is an ordinary argument, so the line keeps it
    # and no longer matches Form F
    # (tests/test_reconciler_checkers.py::test_port_unbound_contexts_are_undecided).
    code = _code_part(context, r"\s#")
    f = _FORM_F.fullmatch(code) if code else None
    if f is not None and int(f.group("port")) == port:
        return f.group("exe") == service
    return False


def check_parameter(subject: ParameterSubject, facts: Sequence[FactRow]) -> Decision | None:
    """A ``setting`` subject is never decided here and goes to the LLM
    (tests/test_reconciler_checkers.py::test_a_setting_subject_is_left_to_the_llm)."""
    if isinstance(subject, SettingParameterSubject):
        return None
    if isinstance(subject, EnvParameterSubject):
        return _check_env(subject, facts)
    return _check_tool_parameter(subject, facts)


def _check_tool_parameter(subject: ToolParameterSubject, facts: Sequence[FactRow]) -> Decision | None:
    """verified when a definition of the tool has the parameter.

    stale only when every one of these holds -- otherwise the tool's parameter
    list is not known to be complete, and the answer is undecided:

    - exactly one ``tool_schema`` fact defines the tool (two definitions of the
      same name: which one runs is not a static fact);
    - its ``parameters`` is not None (the registered function was resolved);
    - its ``open_parameters`` is exactly False (no ``*args`` / ``**kwargs``; a
      fact without the key predates it and counts as unknown);
    - it has no ``tool_expr`` (the name is a literal, not computed);
    - and the parameter is not among ``parameters``.
    """
    tools = [f for f in facts if f.extractor == "mcp_schema" and f.content.get("tool") == subject.tool]
    if not tools:
        return None

    having = [f for f in tools if subject.param in _parameter_names(f)]
    if having:
        return Decision("verified", _ids(having), f"tool {subject.tool!r} has parameter {subject.param!r}")

    if len(tools) != 1:
        return None
    tool = tools[0].content
    if tool.get("parameters") is None or tool.get("open_parameters") is not False or tool.get("tool_expr") is not None:
        return None
    return Decision(
        "stale",
        _ids(tools),
        f"tool {subject.tool!r} has a closed signature without parameter {subject.param!r}",
    )


def _check_env(subject: EnvParameterSubject, facts: Sequence[FactRow]) -> Decision | None:
    """Never stale. What can verify depends on ``subject.value_stated``
    (thread T-verimend-env-checker-value-blind msg-858/860).

    The hits are the ``config_keys`` facts whose ``env`` is the subject's:
    ``env_read`` and ``settings_field`` alike. No hit gives None: ``config_keys``
    cannot see keys built at runtime, so an unread variable is not proof the
    documentation is wrong.

    - ``none`` (the claim only names the variable): verified because it is read.
    - ``other`` (alternatives, a range, a format): None, for the judge.
    - ``single``: verified with ``match="value"`` only when every hit has a
      literal default equal to ``subject.value`` -- see ``_default_equals``.
      Anything else is None, a mismatch included: the subject cannot tell "defaults
      to Y" from "set it to Y", so a differing default does not contradict it here.
    """
    hits = [f for f in facts if f.extractor == "config_keys" and f.content.get("env") == subject.env]
    if not hits:
        return None
    if subject.value_stated == "none":
        return Decision("verified", _ids(hits), f"environment variable {subject.env!r} is read")
    if subject.value_stated != "single" or subject.value is None:
        return None
    if not all(_default_equals(f.content, subject.value) for f in hits):
        return None
    return Decision(
        "verified",
        _ids(hits),
        f"environment variable {subject.env!r} is read with default {subject.value!r}",
        match="value",
    )


def _default_equals(content: dict[str, Any], value: str) -> bool:
    """Whether a fact's ``default`` (the source text of a Python literal) is ``value``.

    Exact comparison, nothing stripped or trimmed on either side. A ``str`` literal
    must equal ``value``; an ``int`` / ``float`` literal (not a bool) must have
    ``str(literal) == value``. An int too long to convert to decimal, a missing key, a ``None`` default (a required read, a
    ``Field(...)`` without one), a source that is not a literal, or a literal of any
    other type is not equal: the default is unknown.
    """
    source = content.get("default")
    if not isinstance(source, str):
        return False
    try:
        literal = ast.literal_eval(source)
    except (ValueError, SyntaxError, TypeError, MemoryError, RecursionError):
        return False
    if isinstance(literal, str):
        return literal == value
    if isinstance(literal, (int, float)) and not isinstance(literal, bool):
        try:
            # An int past sys.get_int_max_str_digits() raises ValueError here
            # (tests/test_reconciler_checkers.py::test_env_single_goes_to_the_judge_when_an_int_default_is_too_long_to_print).
            return str(literal) == value
        except ValueError:
            return False
    return False


def check_command(subject: CommandSubject, facts: Sequence[FactRow]) -> Decision | None:
    """verified when the command is one the ``entrypoints`` facts declare; never stale.

    A command matches a fact when, whitespace normalised, it *is* the fact's
    command (``match="exact"``) or begins with it followed by arguments
    (``match="prefix"``: ``verimend collect --repo x`` against the console
    script ``verimend``). A prefix match proves the program exists, not that it
    accepts those arguments, and is marked so.
    """
    tokens = subject.command.split()
    exact, prefix = [], []
    for fact in facts:
        if fact.extractor != "entrypoints":
            continue
        for declared in _declared_commands(fact.content):
            declared_tokens = declared.split()
            if not declared_tokens:
                continue
            if tokens == declared_tokens:
                exact.append(fact)
                break
            if tokens[: len(declared_tokens)] == declared_tokens:
                prefix.append(fact)
                break
    if exact:
        return Decision("verified", _ids(exact), f"{subject.command!r} is a declared entry point", match="exact")
    if prefix:
        return Decision(
            "verified", _ids(prefix), f"{subject.command!r} starts with a declared entry point", match="prefix"
        )
    return None


CHECKERS: dict[str, Checker] = {
    "port": check_port,
    "parameter": check_parameter,
    "command": check_command,
}


def check(claim_type: str, subject: Subject, facts: Sequence[FactRow]) -> Decision | None:
    checker = CHECKERS.get(claim_type)
    return checker(subject, facts) if checker is not None else None


def _declared_commands(content: dict[str, Any]) -> list[str]:
    kind = content.get("kind")
    if kind in ("console_script", "gui_script"):
        return [content["name"]] if content.get("name") else []
    if kind in ("python_module", "systemd_exec"):
        return [content["command"]] if content.get("command") else []
    return []


def _parameter_names(fact: FactRow) -> set[str]:
    return {p.get("name") for p in fact.content.get("parameters") or []}


def _ids(facts: Sequence[FactRow]) -> tuple[int, ...]:
    return tuple(sorted(f.id for f in facts))


def load_fact(row_id: int, content: str) -> FactRow:
    return FactRow(id=row_id, content=json.loads(content))
