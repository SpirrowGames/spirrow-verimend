"""Claims and the structured subject the extractor attaches to them (docs/design.md 4, 5.3).

A claim's ``text`` is prose. Prose says "do not use port 8080" and "changed
from 8080 to 9000", and a pattern run over it cannot tell either of those from
"the service listens on 8080". So the deterministic checkers never read
``text``. They read ``subject_json``: what the extractor (LLM), having read the
sentence in context, states the claim is *about*.

``polarity`` carries the part of that context a checker needs:

``current``     the document asserts this is true now -- the only polarity a
                checker compares against the facts
``negated``     the document says this is *not* so ("do not use port 8080")
``historical``  the document describes a past state ("changed from 8080 ...")

The models here are the single definition of that vocabulary. The extractor's
output schema and the golden set's labels (T05) are written against them.

Only the three claim types that have a deterministic checker in M2a have a
subject model. A subject on any other type is not validated here.
"""

from __future__ import annotations

import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, model_validator

# Mirrors the CHECK constraint on claim.claim_type (migration 0002).
ClaimType = Literal["link", "version", "command", "parameter", "port", "path", "behavior", "architecture"]
CLAIM_TYPES: tuple[str, ...] = ClaimType.__args__  # type: ignore[attr-defined]

Polarity = Literal["current", "negated", "historical"]

NonEmpty = Annotated[str, Field(min_length=1)]


class _Subject(BaseModel):
    # strict: "8080" is not a port, it is an extractor that emitted the wrong type.
    # forbid: an unknown key is a schema the checker does not understand.
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    polarity: Polarity


class PortSubject(_Subject):
    port: Annotated[int, Field(ge=1, le=65535)]
    service: NonEmpty | None = None


class ToolParameterSubject(_Subject):
    tool: NonEmpty
    param: NonEmpty


ValueStated = Literal["none", "single", "other"]


class EnvParameterSubject(_Subject):
    """An environment variable, and what the claim says about its value
    (thread T-verimend-env-checker-value-blind msg-858/860).

    ``value_stated``:

    ``none``    the claim only names the variable or describes its role; ``value`` is None
    ``single``  the claim states exactly one value the variable has or defaults to;
                ``value`` is that value as the document writes it, with only the outer
                Markdown or prose delimiters removed (by the extractor, never here or in
                the checker). It is a ``str`` and may be ``""``.
    ``other``   the claim says something about the values that is not one value
                (alternatives, a range, a format, a unit); ``value`` is None

    Both keys are optional so that rows stored before they existed, which carry
    neither, still validate and read as ``none``. A missing ``value`` and an explicit
    ``null`` are the same; ``""`` is a value.
    """

    env: NonEmpty
    value_stated: ValueStated = "none"
    value: str | None = None

    @model_validator(mode="after")
    def _value_matches_value_stated(self) -> "EnvParameterSubject":
        if self.value_stated == "single" and self.value is None:
            raise ValueError("value_stated 'single' needs a string value")
        if self.value_stated != "single" and self.value is not None:
            raise ValueError(f"value_stated {self.value_stated!r} needs value null")
        return self


class SettingParameterSubject(_Subject):
    """A setting named the way the document writes it: a settings field or config key (``export_dir``).

    Kept apart from ``EnvParameterSubject`` because the facts keep the two apart:
    a ``settings_field`` fact carries ``field`` (``export_dir``) and ``env``
    (``HARTMOSS_EXPORT_DIR``), and a name the document writes as a field is not
    the environment variable (thread T-verimend-extractor-path-env-typing msg-779).
    """

    setting: NonEmpty


class CommandSubject(_Subject):
    command: NonEmpty


ParameterSubject = ToolParameterSubject | EnvParameterSubject | SettingParameterSubject
Subject = PortSubject | ToolParameterSubject | EnvParameterSubject | SettingParameterSubject | CommandSubject

SUBJECT_ADAPTERS: dict[str, TypeAdapter] = {
    "port": TypeAdapter(PortSubject),
    "parameter": TypeAdapter(ParameterSubject),
    "command": TypeAdapter(CommandSubject),
}


class SubjectError(ValueError):
    """``subject_json`` is present but is not valid JSON or violates its schema.

    That is an extractor fault, not an undecidable claim, and is never folded
    into "deferred" (see ``verimend.reconciler``).
    """


def parse_subject(claim_type: str, subject_json: str | None) -> Subject | None:
    """The subject of a claim, or None when the claim has none to check.

    None means: ``subject_json`` is NULL, or ``claim_type`` has no subject
    model. Malformed JSON -- for any claim type -- and a schema violation for a
    modelled type raise ``SubjectError``.
    """
    if subject_json is None:
        return None
    try:
        raw = json.loads(subject_json)
    except (json.JSONDecodeError, TypeError) as exc:
        raise SubjectError(f"not JSON: {exc}") from exc
    adapter = SUBJECT_ADAPTERS.get(claim_type)
    if adapter is None:
        return None
    try:
        return adapter.validate_python(raw)
    except ValidationError as exc:
        raise SubjectError(_summarise(exc)) from exc


def _summarise(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors(include_url=False)[:5]:
        location = ".".join(str(p) for p in error["loc"]) or "<root>"
        parts.append(f"{location}: {error['msg']}")
    more = exc.error_count() - len(parts)
    return "; ".join(parts) + (f" (+{more} more)" if more > 0 else "")
