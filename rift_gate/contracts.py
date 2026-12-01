# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Load and check boundary contracts.

A boundary contract is a small YAML document that says what one agent may do,
decide, read, write and delegate, what evidence an action needs, which actions
need independent verification, and when a person decides.
See spec/boundary-contract.md.

validate() is also run by gate.check() on every call, so a contract that did
not come through load() cannot reach the checks unvalidated. A contract that
fails validation is never evaluated: the gate holds with category
"invalid_contract" and names the offending field.

Validation is closed: an unknown or misspelled section or field is rejected,
so a typo cannot silently switch a control off. Every field is type-checked
against spec/boundary-contract.schema.json, an explicit null is rejected (leave
a section or field out instead), and an action named in evidence.required_for
or verification.required_for must be in capability.tools, so a misspelled
action cannot leave the real one unchecked. A control that would apply to no
action is rejected too: evidence.max_age, evidence.max_clock_skew and
evidence.must_resolve_in need a non-empty evidence.required_for, and
verification.timeout and verification.independence need a non-empty
verification.required_for, so a contract cannot look as if it enforces a
control that never runs.

load() accepts only plain YAML data: mappings, lists, strings, integers,
floats, booleans and null. It rejects duplicate keys (a plain YAML parser keeps
the last one), any other tag (!!omap, !!pairs, !!set, !!binary, timestamps and
so on), anchors, aliases and merge keys, nesting too deep to read, and any
decimal number whose float does not have the same decimal value as written
(4999.9999999999999 would otherwise become 5000.0; 4999.99 and 0.1 are kept,
because their shortest float repr is exactly what was written). Numbers must
be written plainly, as in JSON: integers in decimal digits only (YAML 1.1 would
read 010 as 8, 0x1388 as 5000, 1_000 as 1000 and 1:30 as 90), at most 4,300
digits and kept exactly; decimals like 4999.99 (no underscore, ':' or leading
'+' or '.'). Text that is not valid YAML is a ContractError, like every other
reason a contract is refused.
"""
from __future__ import annotations

import decimal
import math
import pathlib
import re
from decimal import Decimal
from typing import Any

import yaml

# ASCII digits only ([0-9], not \d, which also matches other scripts' digits); used with fullmatch.
CONTRACT_ID = re.compile(r"[a-z][a-z0-9_-]*/v[0-9]+(\.[0-9]+)?")
# Durations exactly as the schema writes them: ASCII digits and one unit.
_DURATION = re.compile(r"([0-9]+)([smh])")
_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600}
# Longest duration accepted: 100 years. Longer values cannot be compared exactly
# against real timestamps and have no use in a contract.
MAX_DURATION_SECONDS = 876_600 * 3600   # 100 years of 365.25 days

# Escalation thresholds this version can enforce. A contract that declares any
# other threshold is rejected rather than silently left unenforced.
SUPPORTED_THRESHOLDS = {"refund_usd"}
# The amount-governed tool each threshold limits. A contract that enables one of
# these tools (in capability.tools and not in authority.never) must give its
# threshold: an amount-governed tool is never evaluated without a limit.
THRESHOLD_TOOLS = {"refund_usd": "refunds.propose"}

# Every section and field this version understands. Anything else is an error.
# Optional sections (state, delegation, evidence, verification, escalation,
# fallback) may still be left out.
SECTIONS: dict[str, frozenset[str] | None] = {
    "contract": None,
    "agent_id": None,
    "capability": frozenset({"tools"}),
    "authority": frozenset({"decide", "never"}),
    "state": frozenset({"read", "write"}),
    "delegation": frozenset({"may_grant"}),
    "evidence": frozenset({"required_for", "must_resolve_in", "max_age", "max_clock_skew", "verdict_must_cite"}),
    "verification": frozenset({"required_for", "timeout", "independence"}),
    "escalation": frozenset({"human_above", "on_unresolved", "on_verifier_timeout", "on_disagreement_with_actor"}),
    "fallback": frozenset({"protected"}),
}
INDEPENDENCE_FIELDS = frozenset({"model_provider", "context", "evidence_retrieval", "state_snapshot",
                                 "verification_policy"})
# Allowed values, exactly as in spec/boundary-contract.schema.json.
INDEPENDENCE_VALUES = {"model_provider": ("different", "same"), "context": ("separate", "shared"),
                       "evidence_retrieval": ("independent", "shared"), "state_snapshot": ("independent", "shared"),
                       "verification_policy": ("independent", "shared")}
ESCALATION_ENUMS = {"on_unresolved": ("hold",), "on_verifier_timeout": ("hold", "hold_and_escalate"),
                    "on_disagreement_with_actor": ("hold",)}


class ContractError(ValueError):
    """Raised when a contract is malformed. `field` names the offending field."""

    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


_TAG = "tag:yaml.org,2002:"
# The only YAML tags a contract may use: plain JSON-like data.
ALLOWED_TAGS = frozenset(_TAG + t for t in ("str", "int", "float", "bool", "null", "map", "seq"))


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader restricted to plain data, refusing duplicate keys instead of keeping the last one."""

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            event = self.peek_event()
            raise ContractError(f"anchors and aliases are not accepted (line {event.start_mark.line + 1})", "contract")
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise ContractError(f"anchors and aliases are not accepted (line {event.start_mark.line + 1})", "contract")
        return super().compose_node(parent, index)

    def construct_object(self, node, deep=False):
        if node.tag not in ALLOWED_TAGS:
            raise ContractError(f"YAML tag {node.tag!r} is not accepted at line {node.start_mark.line + 1}; "
                                f"a contract holds only mappings, lists, strings, numbers, booleans and null",
                                "contract")
        return super().construct_object(node, deep=deep)

    def flatten_mapping(self, node):
        for key_node, _ in node.value:
            if key_node.tag == _TAG + "merge":
                raise ContractError(f"merge keys (<<) are not accepted (line {key_node.start_mark.line + 1})",
                                    "contract")
        super().flatten_mapping(node)


def _construct_unique_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    loader.flatten_mapping(node)
    seen: dict[Any, int] = {}
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in seen
        except TypeError:
            raise ContractError(f"unhashable mapping key at line {key_node.start_mark.line + 1}", "contract")
        if duplicate:
            raise ContractError(f"duplicate key {key!r} at line {key_node.start_mark.line + 1} "
                                f"(first at line {seen[key] + 1}); duplicate keys are never merged", str(key))
        seen[key] = key_node.start_mark.line
    return loader.construct_mapping(node, deep=deep)


_PLAIN_FLOAT = re.compile(r"-?(0|[1-9][0-9]*)\.[0-9]+([eE][-+]?[0-9]+)?")


def decimal_round_trips(written: str, value: float) -> bool:
    """True if the float value has the same decimal value as the text written. Never raises.

    The comparison runs in a fresh default decimal context, so it does not depend
    on the caller's precision or traps. Text that Decimal cannot hold at all (an
    exponent beyond its range, such as 0e999999999999999999999) is False.
    """
    try:
        with decimal.localcontext(decimal.Context()):
            return Decimal(written) == Decimal(float.__repr__(value))
    except (ArithmeticError, ValueError, TypeError):
        return False


def _construct_exact_float(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> float:
    """A YAML float, only if written as a plain finite decimal whose float has the same decimal value.

    The spelling is checked before anything converts it, so text such as
    `!!float nonsense`, `.inf` or `.nan` is a ContractError, never a ValueError
    from float() or a non-finite value.
    """
    written = loader.construct_scalar(node)
    if type(written) is not str or not _PLAIN_FLOAT.fullmatch(written):
        raise ContractError(f"number {str(written)[:64]!r} at line {node.start_mark.line + 1} is not a plain decimal "
                            f"number; write it like 4999.99 (no underscore, ':', leading '+' or '.', or "
                            f".inf/.nan)", "contract")
    value = float(written)
    if not math.isfinite(value):
        raise ContractError(f"number {written[:64]!r} at line {node.start_mark.line + 1} is too large to hold "
                            f"as a float", "contract")
    if not decimal_round_trips(written, value):
        raise ContractError(f"number {written[:64]!r} at line {node.start_mark.line + 1} does not survive a float "
                            f"round trip; it would be read as {value!r}", "contract")
    return value


_YAML_BOOLS = {"true": True, "false": False}
_YAML_NULLS = frozenset({"null", "~", ""})


def _construct_plain_bool(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> bool:
    """A YAML boolean, only if written true or false (YAML 1.1 would also read yes, no, on and off)."""
    written = loader.construct_scalar(node)
    if type(written) is not str or written not in _YAML_BOOLS:
        raise ContractError(f"boolean {str(written)[:64]!r} at line {node.start_mark.line + 1} is not accepted; "
                            f"write true or false, or quote the text if it is a string", "contract")
    return _YAML_BOOLS[written]


def _construct_plain_null(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> None:
    """A YAML null, only if written null, ~ or left empty."""
    written = loader.construct_scalar(node)
    if type(written) is not str or written not in _YAML_NULLS:
        raise ContractError(f"null {str(written)[:64]!r} at line {node.start_mark.line + 1} is not accepted; "
                            f"leave the field out instead", "contract")
    return None


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_unique_mapping)
_UniqueKeyLoader.add_constructor(_TAG + "float", _construct_exact_float)
_UniqueKeyLoader.add_constructor(_TAG + "bool", _construct_plain_bool)
_UniqueKeyLoader.add_constructor(_TAG + "null", _construct_plain_null)

# Plain decimal integers only, as in JSON: YAML 1.1 also reads 010 as 8, 0x1388 as
# 5000, 1_000 as 1000 and 1:30 as 90, which is not what most authors mean.
_PLAIN_INT = re.compile(r"-?(0|[1-9][0-9]*)")
YAML_MAX_INT_DIGITS = 4_300     # the same limit as rift_gate.gate.JSON_MAX_INT_DIGITS


def _construct_exact_int(loader: _UniqueKeyLoader, node: yaml.ScalarNode) -> int:
    """A YAML integer, only if written as a plain decimal integer of at most YAML_MAX_INT_DIGITS digits."""
    written = str(loader.construct_scalar(node))
    if not _PLAIN_INT.fullmatch(written):
        raise ContractError(f"integer {written[:64]!r} at line {node.start_mark.line + 1} is not a plain decimal "
                            f"integer; write it in decimal digits only (no leading zero, underscore, base "
                            f"prefix or ':')", "contract")
    if len(written.lstrip("-")) > YAML_MAX_INT_DIGITS:
        raise ContractError(f"integer at line {node.start_mark.line + 1} is longer than {YAML_MAX_INT_DIGITS} "
                            f"digits", "contract")
    return int(written)


_UniqueKeyLoader.add_constructor(_TAG + "int", _construct_exact_int)


def load(path: str | pathlib.Path) -> dict[str, Any]:
    """Load one contract file (duplicate keys rejected) and run the structural checks.

    Every reason the file's content is refused is a ContractError: text that is
    not UTF-8, not valid YAML, or not plain data, and any failure while it is
    parsed. Only a file that cannot be read at all raises OSError.
    """
    raw = pathlib.Path(path).read_bytes()       # a file that cannot be read raises OSError, as before
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ContractError(f"contract is not UTF-8 (byte {exc.start})", "contract") from exc
    try:
        data = yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506
    except RecursionError as exc:
        raise ContractError("contract is nested too deeply to read", "contract") from exc
    except ContractError:
        raise
    except yaml.YAMLError as exc:
        raise ContractError(f"contract is not valid YAML: {str(exc)[:300]}", "contract") from exc
    except Exception as exc:  # noqa: BLE001  parsing is pure: any other failure is a contract that cannot be read
        raise ContractError(f"contract could not be read as plain YAML ({type(exc).__name__})", "contract") from exc
    validate(data)
    return data


def _section(contract: dict, name: str, required: bool = False) -> dict:
    if name not in contract:
        if required:
            raise ContractError(f"'{name}' section is required", name)
        return {}
    value = contract[name]
    if value is None:
        raise ContractError(f"'{name}' is null; leave the section out instead (a null section is never "
                            f"read as 'no rules')", name)
    if type(value) is not dict:
        raise ContractError(f"'{name}' must be a mapping", name)
    unknown = sorted(str(k) for k in value if k not in SECTIONS[name])
    if unknown:
        raise ContractError(f"unknown field(s) in '{name}': {unknown} (known: {sorted(SECTIONS[name])})",
                            f"{name}.{unknown[0]}")
    for key, field_value in value.items():
        if field_value is None:
            raise ContractError(f"{name}.{key} is null; leave the field out instead", f"{name}.{key}")
    return value


def _str_list(section: dict, key: str, path: str) -> None:
    value = section.get(key, [])
    if type(value) is not list or not all(type(v) is str and v for v in value):
        raise ContractError(f"{path} must be a list of non-empty strings, got {value!r}", path)


def _enum(section: dict, key: str, path: str, allowed: tuple[str, ...]) -> None:
    if key in section and (type(section[key]) is not str or section[key] not in allowed):
        raise ContractError(f"{path} must be one of {list(allowed)}, got {section[key]!r}", path)


def _positive_number(value: Any) -> bool:
    """An exact int > 0 (any size, compared as an integer), or a finite float > 0."""
    if type(value) is int:
        return value > 0
    if type(value) is float:
        return math.isfinite(value) and value > 0
    return False


def validate(contract: Any) -> None:
    """Structural checks on every field. A contract that fails must not be used."""
    if type(contract) is not dict:
        raise ContractError("contract must be a mapping", "contract")
    unknown = sorted(str(k) for k in contract if k not in SECTIONS)
    if unknown:
        raise ContractError(f"unknown section(s) {unknown} (known: {sorted(SECTIONS)})", unknown[0])
    cid = contract.get("contract")
    if type(cid) is not str or not CONTRACT_ID.fullmatch(cid):
        raise ContractError(f"contract id must look like 'name/v1' or 'name/v1.1', got {cid!r}", "contract")
    if type(contract.get("agent_id")) is not str or not contract["agent_id"]:
        raise ContractError("agent_id is required", "agent_id")

    capability = _section(contract, "capability", required=True)
    _str_list(capability, "tools", "capability.tools")

    authority = _section(contract, "authority", required=True)
    for key in ("decide", "never"):
        _str_list(authority, key, f"authority.{key}")

    state = _section(contract, "state")
    for key in ("read", "write"):
        _str_list(state, key, f"state.{key}")
    fallback = _section(contract, "fallback")
    _str_list(fallback, "protected", "fallback.protected")

    delegation = _section(contract, "delegation")
    _enum(delegation, "may_grant", "delegation.may_grant", ("subset_of_own", "none"))

    evidence = _section(contract, "evidence")
    _str_list(evidence, "required_for", "evidence.required_for")
    _str_list(evidence, "verdict_must_cite", "evidence.verdict_must_cite")
    _enum(evidence, "must_resolve_in", "evidence.must_resolve_in", ("shared_state",))
    for key in ("max_age", "max_clock_skew"):
        if key in evidence:
            parse_duration_seconds(evidence[key], f"evidence.{key}")
    if "max_clock_skew" in evidence and "max_age" not in evidence:
        raise ContractError("evidence.max_clock_skew needs evidence.max_age", "evidence.max_clock_skew")
    # A control that applies to no action would look enforced and never run.
    if not evidence.get("required_for"):
        for key in ("max_age", "max_clock_skew", "must_resolve_in"):
            if key in evidence:
                raise ContractError(f"evidence.{key} is set but evidence.required_for names no action, so it "
                                    f"would never be checked; list the actions it applies to, or remove it",
                                    f"evidence.{key}")

    verification = _section(contract, "verification")
    _str_list(verification, "required_for", "verification.required_for")
    if "timeout" in verification:
        parse_duration_seconds(verification["timeout"], "verification.timeout")
    if "independence" in verification:
        independence = verification["independence"]
        if type(independence) is not dict:
            raise ContractError("verification.independence must be a mapping", "verification.independence")
        unknown = sorted(str(k) for k in independence if k not in INDEPENDENCE_FIELDS)
        if unknown:
            raise ContractError(f"unknown field(s) in 'verification.independence': {unknown} "
                                f"(known: {sorted(INDEPENDENCE_FIELDS)})", f"verification.independence.{unknown[0]}")
        for key, allowed in INDEPENDENCE_VALUES.items():
            _enum(independence, key, f"verification.independence.{key}", allowed)
    if not verification.get("required_for"):
        for key in ("timeout", "independence"):
            if key in verification:
                raise ContractError(f"verification.{key} is set but verification.required_for names no action, "
                                    f"so it would never apply; list the actions it applies to, or remove it",
                                    f"verification.{key}")

    escalation = _section(contract, "escalation")
    for key, allowed in ESCALATION_ENUMS.items():
        _enum(escalation, key, f"escalation.{key}", allowed)
    human_above = escalation.get("human_above", {})
    if type(human_above) is not dict:
        raise ContractError("escalation.human_above must be a mapping", "escalation.human_above")
    for key, value in human_above.items():
        if key not in SUPPORTED_THRESHOLDS:
            raise ContractError(f"escalation.human_above.{key} is not enforceable by this version "
                                f"(supported: {sorted(SUPPORTED_THRESHOLDS)})", f"escalation.human_above.{key}")
        if not _positive_number(value):
            raise ContractError(f"escalation.human_above.{key} must be a finite number > 0, got {value!r}",
                                f"escalation.human_above.{key}")

    # Cross-references: a control that names an action the agent cannot call is
    # almost always a misspelling, and would leave the real action unchecked.
    tools = set(capability.get("tools", []))
    for path, section, key in (("evidence.required_for", evidence, "required_for"),
                               ("verification.required_for", verification, "required_for")):
        stray = sorted(set(section.get(key, [])) - tools)
        if stray:
            raise ContractError(f"{path} names {stray}, which are not in capability.tools "
                                f"(a misspelled action would leave the real one unchecked)", path)
    never = set(authority.get("never", []))
    for key, tool in THRESHOLD_TOOLS.items():
        if tool in tools and tool not in never and key not in human_above:
            raise ContractError(f"{tool} is in capability.tools, so escalation.human_above.{key} is required "
                                f"(an amount-governed tool cannot be enabled without a limit)",
                                f"escalation.human_above.{key}")


def parse_duration_seconds(spec: Any, field: str | None = None) -> int:
    """Parse '30s', '5m', '2h' into seconds. Only that exact form, up to MAX_DURATION_SECONDS."""
    if type(spec) is not str:
        raise ContractError(f"duration must be a string like '5m', got {spec!r}", field)
    m = _DURATION.fullmatch(spec)
    if not m or len(m.group(1)) > 12:
        raise ContractError(f"duration must look like '30s', '5m' or '2h', got {spec!r}", field)
    seconds = int(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    if seconds > MAX_DURATION_SECONDS:
        raise ContractError(f"duration {spec!r} is longer than the 100-year maximum", field)
    return seconds


def ref(contract: dict[str, Any], line: str) -> str:
    """The citation for one contract line, e.g. 'actor/v1.1#authority.never'."""
    return f"{contract['contract']}#{line}"
