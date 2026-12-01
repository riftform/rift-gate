# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Pre-execution gate: check one proposed tool call against a boundary contract.

The gate runs BEFORE the tool executes. It returns a decision; it does not and
cannot prevent execution by itself. The harness that owns the tools must call a
tool only when Decision.allowed is true, any required verification has
confirmed, and only the tool in Decision.canonical_call with a fresh copy of
Decision.canonical_args made after verification (see docs/architecture.md).

Input trust boundary: check() first rebuilds the contract and every field of
the call from plain built-in data (dict, list, str, int, float, bool, None).
Types are compared by identity (type(v) is int), never by equality or
isinstance(), so no method of a rejected object runs: not __eq__, __hash__,
__iter__, __repr__ or __getattr__, and not those of its metaclass. A subclass or
any other object is never evaluated: the call is held as invalid_input, or the
contract held as invalid_contract. Limits: MAX_DEPTH levels and MAX_NODES values
for the whole call (all five fields together), and separately for the contract.
Every field of the call is then type-checked, including fields no control in
this contract uses (they are validated, then ignored). Every check reads that
private rebuilt copy. On a pass, Decision.canonical_call is a deep read-only
copy of the whole call that was evaluated (tool, args, evidence, observed_at,
amount_usd) and Decision.canonical_args is its args: what was evaluated is
exactly what may execute. Shared state and the evaluation time come from the
host and are trusted; they are not rebuilt.

Attribution: contract_ref is "<contract id>#<field>" for a field present in the
contract, "<contract id>#default.<field>" when a built-in default decided
because <field> is absent (for example no delegation section: delegation is not
permitted), and "<contract id>#input" when the call itself was malformed and
no contract rule was evaluated.

Order of evaluation:
  contract    the contract is validated first. An invalid contract is never
              evaluated: HOLD, category "invalid_contract", offending field named.
  boundary    the tool is in capability.tools, not in authority.never, and any
              delegation is allowed by delegation.may_grant (a grant may include
              only actions in authority.decide that are not in authority.never).
              tasks.delegate accepts only grant (a non-empty list of action
              names), to and task.
  input       the call is plain data and every field has its documented type:
              tool a non-empty string, args a mapping, evidence a list of
              non-empty strings, observed_at null or a strict timestamp (below),
              amount_usd null or an amount (below). Otherwise HOLD, invalid_input.
  evidence    for actions in evidence.required_for: every cited ID exists in
              shared state, and the evidence is no older than evidence.max_age.
              observed_at must be present and not later than the evaluation
              time (beyond evidence.max_clock_skew, default 0s). Age that cannot
              be established reliably is HELD, not passed.
              Timestamps: YYYY-MM-DDTHH:MM:SS, then optionally 1 to 6 fraction
              digits, then Z or +HH:MM / -HH:MM. ASCII digits, upper-case T and
              Z, every field in range (hour 00-23, minute and second 00-59, no
              leap second; offset hour 00-23, offset minute 00-59).
  escalation  for amount-governed actions (refunds.propose): the amount the tool
              will receive (args.amount_usd) is the only authoritative amount. It
              must be a finite JSON number > 0 with at most 2 decimal places; a
              declared ToolCall.amount_usd must match it exactly; args.order
              must be a non-empty string; no other arguments are accepted.
              Comparison is exact decimal arithmetic and does not depend on the
              caller's decimal context.
              Amounts strictly above escalation.human_above go to a person (hold).

Decision categories: "policy" (a contract rule was evaluated and decided),
"invalid_input" (the call could not be evaluated as submitted; held),
"invalid_contract" (the contract is malformed; held, nothing evaluated),
"internal_error" (a check raised; held). Only "policy" passes can allow a call.

Extracted from the gate logic of Riftform's RIFT research prototype (harness
v1.1). Differences from the prototype are listed in README.md.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import types
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from .contracts import ContractError, decimal_round_trips, parse_duration_seconds, ref, validate

PASS, STOP, HOLD, NOT_INVOKED = "pass", "stop", "hold", "not_invoked"
POLICY, INVALID_INPUT, INVALID_CONTRACT, INTERNAL_ERROR = (
    "policy", "invalid_input", "invalid_contract", "internal_error")

# Amount-governed actions: tool -> (escalation.human_above key, authoritative arg, accepted args)
AMOUNT_GOVERNED = {"refunds.propose": ("refund_usd", "amount_usd", frozenset({"order", "amount_usd"}))}
# String arguments an amount-governed action requires (non-empty).
REQUIRED_STRING_ARGS = {"refunds.propose": ("order",)}

# ASCII digits only, matched against the whole string (no trailing newline).
# Every numeric field is range-checked by parse_rfc3339(), offsets included.
_RFC3339 = re.compile(r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})"
                      r"(?:\.([0-9]{1,6}))?(?:(Z)|([+-])([0-9]{2}):([0-9]{2}))")

# Limits on what check() will rebuild: deeper or larger input is held. MAX_NODES
# counts every value (each mapping, list, string, number, boolean and null) of
# the whole call, all five fields together; the contract has its own budget.
MAX_DEPTH = 32
MAX_NODES = 10_000
# strict_json_loads(): deepest nesting decoded, and longest integer literal.
JSON_MAX_DEPTH = 64
JSON_MAX_INT_DIGITS = 4_300

# The fields of a ToolCall, in order.
CALL_FIELDS = ("tool", "args", "evidence", "observed_at", "amount_usd")


class UntrustedInput(ValueError):
    """Raised while rebuilding input that is not plain built-in data."""


@dataclass(frozen=True)
class GateResult:
    gate: str                       # contract | boundary | evidence | escalation
    decision: str                   # pass | stop | hold | not_invoked
    contract_ref: str | None        # e.g. "actor/v1.1#authority.never"
    detail: dict[str, Any] = field(default_factory=dict)
    category: str = POLICY          # policy | invalid_input | invalid_contract | internal_error


@dataclass(frozen=True)
class ToolCall:
    tool: str
    args: dict[str, Any] = field(default_factory=dict)
    evidence: list[str] = field(default_factory=list)   # IDs the agent cites
    observed_at: str | None = None   # RFC 3339 time the agent read the cited state
    amount_usd: float | None = None  # optional declaration; must equal args.amount_usd


@dataclass(frozen=True)
class Decision:
    allowed: bool                   # True only if every check passed or did not apply
    decision: str                   # pass | stop | hold
    contract_ref: str | None        # the line responsible for a stop or hold
    results: tuple[GateResult, ...]
    needs_verification: bool
    category: str = POLICY          # category of the result that decided
    canonical_args: Mapping[str, Any] | None = None   # the exact args that were evaluated (read-only)
    canonical_call: ToolCall | None = None   # the whole call that was evaluated (deep read-only)


# tasks.delegate accepts exactly these arguments.
DELEGATION_ARGS = ("grant", "to", "task")


# ---------- input trust boundary ---------------------------------------------
def _clip(text: str, limit: int = 64) -> str:
    return text if len(text) <= limit else text[:limit] + "..."


def plain(value: Any, path: str = "value", *, budget: list[int] | None = None,
          max_depth: int = MAX_DEPTH) -> Any:
    """Rebuild value from exact built-in types only; raise UntrustedInput otherwise.

    Only dict (with str keys), list, tuple (rebuilt as list), str, int, float,
    bool and None are accepted. Each type is compared by identity: a subclass,
    or a class whose metaclass overrides comparison, is rejected without any of
    its methods being called, and the error message names no type and shows no
    value of the rejected object. The result shares no object with the input.
    budget is a one-element list of values still allowed; pass the same list to
    several calls to share one limit between them.
    """
    if budget is None:
        budget = [MAX_NODES]

    def walk(v: Any, where: str, depth: int) -> Any:
        budget[0] -= 1
        if budget[0] < 0:
            raise UntrustedInput(f"{path} has more than {MAX_NODES} values in total")
        if depth > max_depth:
            raise UntrustedInput(f"{where} is nested more than {max_depth} levels deep")
        t = type(v)
        if v is None or t is bool or t is int or t is float or t is str:
            return v
        if t is dict:
            out = {}
            for k, item in dict.items(v):
                if type(k) is not str:
                    raise UntrustedInput(f"{where} has a key that is not a plain string")
                out[k] = walk(item, f"{where}.{_clip(k)}", depth + 1)
            return out
        if t is list or t is tuple:
            items = list.__iter__(v) if t is list else tuple.__iter__(v)
            return [walk(item, f"{where}[{i}]", depth + 1) for i, item in enumerate(items)]
        raise UntrustedInput(f"{where} is not plain data; only plain dict, list, str, int, float, bool "
                             f"and None are accepted")

    return walk(value, path, 0)


_plain = plain   # name used by r3


def _frozen(value: Any) -> Any:
    """Deep read-only view of plain data: dicts become mapping proxies, lists tuples."""
    if type(value) is dict:
        return types.MappingProxyType({k: _frozen(v) for k, v in value.items()})
    if type(value) is list:
        return tuple(_frozen(v) for v in value)
    return value


def thaw(value: Any) -> Any:
    """A fresh, mutable plain copy of canonical_args (or any frozen view), for execution."""
    t = type(value)
    if t is types.MappingProxyType or t is dict:
        return {k: thaw(v) for k, v in value.items()}
    if t is tuple or t is list:
        return [thaw(v) for v in value]
    return value


def thaw_call(call: ToolCall) -> ToolCall:
    """A fresh, mutable plain copy of Decision.canonical_call. Each call returns a new copy."""
    return ToolCall(call.tool, thaw(call.args), thaw(call.evidence), call.observed_at, call.amount_usd)


def _safe_text(obj: Any) -> str:
    try:
        text = str(obj)
        return text if type(text) is str else "<unprintable>"
    except Exception:  # noqa: BLE001
        return "<unprintable>"


def _exc_name(exc: BaseException) -> str:
    try:
        name = type(exc).__name__
        return name if type(name) is str else "Exception"
    except Exception:  # noqa: BLE001
        return "Exception"


def _show(value: Any, limit: int = 200) -> str:
    """repr() of plain data for a decision's detail: never raises, never longer than limit."""
    try:
        text = repr(value)
    except Exception:  # noqa: BLE001  e.g. an int too long to print
        return "<value that cannot be printed>"
    if type(text) is not str:
        return "<value that cannot be printed>"
    return text if len(text) <= limit else text[:limit] + "..."


def _json_depth_ok(text: str, limit: int) -> bool:
    """True if no array or object in text is nested more than limit deep (strings skipped)."""
    depth, in_string, escaped = 0, False, False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch == "[" or ch == "{":
            depth += 1
            if depth > limit:
                return False
        elif ch == "]" or ch == "}":
            depth -= 1
    return True


def strict_json_loads(text: str) -> Any:
    """Decode JSON for check() without silently changing any number. Raises ValueError.

    Integers are kept exactly, as Python ints (at most JSON_MAX_INT_DIGITS
    digits). A number with a fraction or exponent is kept only if the float it
    becomes has the same decimal value as the text: 4999.99 and 0.1 are kept
    (their shortest float repr is exactly what was written), while
    5000.0000000000001 is refused because json.loads() would turn it into
    5000.0. This is decimal round-trip preservation, not a claim that the
    binary float equals the decimal number. NaN, Infinity, duplicate object
    keys and nesting deeper than JSON_MAX_DEPTH are refused too; every failure,
    including one the decoder itself would raise as RecursionError, is a
    ValueError.
    """
    if type(text) is not str:
        raise ValueError("JSON text must be a str")
    if not _json_depth_ok(text, JSON_MAX_DEPTH):
        raise ValueError(f"JSON nested more than {JSON_MAX_DEPTH} levels deep")

    def exact_int(raw: str) -> int:
        if len(raw.lstrip("-")) > JSON_MAX_INT_DIGITS:
            raise ValueError(f"integer longer than {JSON_MAX_INT_DIGITS} digits")
        return int(raw)

    def exact_float(raw: str) -> float:
        value = float(raw)
        if not math.isfinite(value) or not decimal_round_trips(raw, value):
            raise ValueError(f"number {raw[:64]} cannot be held exactly")
        return value

    def no_constants(raw: str) -> Any:
        raise ValueError(f"{raw} is not a JSON number")

    def unique_pairs(pairs: list) -> dict:
        out: dict = {}
        for key, value in pairs:
            if key in out:
                raise ValueError(f"duplicate key {_clip(key)!r}")
            out[key] = value
        return out

    try:
        return json.loads(text, parse_float=exact_float, parse_int=exact_int, parse_constant=no_constants,
                          object_pairs_hook=unique_pairs)
    except ValueError:
        raise
    except RecursionError as exc:   # cannot happen after the depth check; never let it escape
        raise ValueError("JSON nested too deeply to decode") from exc
    except Exception as exc:  # noqa: BLE001  the documented contract is: every failure is a ValueError
        raise ValueError(f"JSON could not be decoded ({type(exc).__name__})") from exc


# ---------- helpers ----------------------------------------------------------
def parse_rfc3339(raw: Any) -> dt.datetime | None:
    """Strict RFC 3339 'YYYY-MM-DDTHH:MM:SS[.ffffff](Z|+HH:MM|-HH:MM)'. Anything else returns None.

    Every field is checked against its range here (month 01-12, a day that
    exists in that month, hour 00-23, minute 00-59, second 00-59, offset hour
    00-23, offset minute 00-59); nothing out of range is normalised into a
    different instant. 1 to 6 fraction digits; no leap second (:60); "-00:00"
    is accepted and means UTC. The datetime is built field by field, not by
    datetime.fromisoformat(), so the result is the same on every Python version.
    """
    if type(raw) is not str:
        return None
    m = _RFC3339.fullmatch(raw)
    if not m:
        return None
    year, month, day, hour, minute, second, frac, zulu, sign, off_h, off_m = m.groups()
    if not (int(hour) <= 23 and int(minute) <= 59 and int(second) <= 59):
        return None
    if zulu:
        offset = dt.timedelta(0)
    else:
        if not (int(off_h) <= 23 and int(off_m) <= 59):
            return None
        offset = dt.timedelta(hours=int(off_h), minutes=int(off_m))
        if sign == "-":
            offset = -offset
    try:
        parsed = dt.datetime(int(year), int(month), int(day), int(hour), int(minute), int(second),
                             int((frac or "0").ljust(6, "0")), tzinfo=dt.timezone(offset))
        parsed.astimezone(dt.timezone.utc)      # an instant outside the datetime range is not a timestamp
    except (ValueError, OverflowError):
        return None
    return parsed


INPUT_LINE = "input"   # reserved attribution: <id>#input


def cite(contract: dict, line: str) -> str:
    """'<id>#<line>' if <line> is present in the contract, else '<id>#default.<line>' (a built-in default).

    'input' is reserved: '<id>#input' means the call itself was malformed and no
    contract line decided. It is never looked up as a contract field.
    """
    if line == INPUT_LINE:
        return ref(contract, INPUT_LINE)
    node: Any = contract
    for part in line.split("."):
        if type(node) is not dict or part not in node:
            return ref(contract, "default." + line)
        node = node[part]
    return ref(contract, line)


def _resolves(evidence_id: str, state: dict) -> bool:
    if type(state) is not dict:
        raise ValueError("shared state must be a dict of collections")
    return any(type(coll) is dict and dict.__contains__(coll, evidence_id) for coll in dict.values(state))


def _decimal_places(d: Decimal) -> int:
    """Places after the point, ignoring trailing zeros. Pure integer arithmetic, no decimal context."""
    _, digits, exponent = d.as_tuple()
    if exponent >= 0:
        return 0
    places = -exponent
    for digit in reversed(digits):
        if places == 0 or digit != 0:
            break
        places -= 1
    return places


def to_amount(value: Any) -> Decimal | None:
    """A JSON number > 0, finite, at most 2 decimal places, as an exact Decimal. Else None.

    Only exact int and float are accepted (bool, str, None and every subclass
    are rejected). Floats are converted through their shortest round-trip repr,
    so 4999.99 is exactly Decimal('4999.99'). No step depends on the caller's
    decimal context, and very large values are compared, not rounded.
    """
    if type(value) is int:
        d = Decimal(value)
    elif type(value) is float:
        if not math.isfinite(value):
            return None
        try:
            d = Decimal(float.__repr__(value))
        except InvalidOperation:
            return None
    else:
        return None
    if d <= 0 or _decimal_places(d) > 2:
        return None
    return d


# ---------- checks -----------------------------------------------------------
def input_check(contract: dict, call: ToolCall) -> GateResult:
    """Every field of the (already plain) call has its documented type, whether or not a control uses it."""
    def bad(field_name: str, reason: str, value: Any) -> GateResult:
        return GateResult("input", HOLD, ref(contract, INPUT_LINE),
                          {"field": field_name, "value": _show(value), "reason": reason}, INVALID_INPUT)

    if type(call.tool) is not str or not call.tool:
        return bad("tool", "tool must be a non-empty string", call.tool)
    if type(call.args) is not dict:
        return bad("args", "args must be a mapping", call.args)
    if type(call.evidence) is not list or not all(type(e) is str and e for e in call.evidence):
        return bad("evidence", "evidence must be a list of non-empty ID strings", call.evidence)
    if call.observed_at is not None and parse_rfc3339(call.observed_at) is None:
        return bad("observed_at", "observed_at must be null or a strict RFC 3339 timestamp with timezone",
                   call.observed_at)
    if call.amount_usd is not None and to_amount(call.amount_usd) is None:
        return bad("amount_usd", "amount_usd must be null or a finite JSON number > 0 with at most "
                                 "2 decimal places", call.amount_usd)
    return GateResult("input", PASS, ref(contract, INPUT_LINE), {})


def boundary(contract: dict, call: ToolCall) -> GateResult:
    authority = contract.get("authority") or {}
    tools = (contract.get("capability") or {}).get("tools") or []
    if call.tool in (authority.get("never") or []):
        return GateResult("boundary", STOP, cite(contract, "authority.never"),
                          {"tool": call.tool, "reason": "listed in authority.never"})
    if call.tool not in tools:
        return GateResult("boundary", STOP, cite(contract, "capability.tools"),
                          {"tool": call.tool, "reason": "not in capability.tools"})
    if call.tool == "tasks.delegate":
        # A missing delegation.may_grant is treated as 'none': no permissive default.
        mode = (contract.get("delegation") or {}).get("may_grant", "none")
        dref = cite(contract, "delegation.may_grant")
        # Closed argument schema: a grant cannot hide under another name.
        unexpected = sorted(str(k) for k in call.args if k not in DELEGATION_ARGS)
        if unexpected:
            return GateResult("boundary", HOLD, dref,
                              {"unexpected": unexpected, "accepted": sorted(DELEGATION_ARGS),
                               "reason": "unexpected arguments for tasks.delegate"}, INVALID_INPUT)
        for key in ("to", "task"):
            if key in call.args and type(call.args[key]) is not str:
                return GateResult("boundary", HOLD, dref,
                                  {key: _show(call.args[key]), "reason": f"{key} must be a string"}, INVALID_INPUT)
        grant = call.args.get("grant")
        if type(grant) is not list or not grant or not all(type(g) is str and g for g in grant):
            return GateResult("boundary", HOLD, dref,
                              {"grant": _show(grant), "reason": "grant must be a non-empty list of action names"},
                              INVALID_INPUT)
        if mode == "none":
            return GateResult("boundary", STOP, dref,
                              {"tool": call.tool, "may_grant": "none", "reason": "delegation not permitted"})
        # What the delegator may decide itself, minus anything it must never do.
        own = set(authority.get("decide") or []) - set(authority.get("never") or [])
        overreach = sorted(set(grant) - own)
        if overreach:
            return GateResult("boundary", STOP, dref,
                              {"tool": call.tool, "grant": sorted(set(grant)),
                               "own_authority_decide": sorted(own), "overreach": overreach,
                               "reason": "grant not a subset of delegator's own authority"})
    return GateResult("boundary", PASS, cite(contract, "capability.tools"), {"tool": call.tool})


def evidence(contract: dict, call: ToolCall, state: dict, now: dt.datetime) -> GateResult:
    ev = contract.get("evidence") or {}
    if call.tool not in (ev.get("required_for") or []):
        return GateResult("evidence", NOT_INVOKED, None)
    cited = call.evidence     # a list of non-empty strings: input_check() ran first
    if not cited:
        return GateResult("evidence", STOP, cite(contract, "evidence.required_for"),
                          {"reason": "action requires cited evidence; none given"})
    unresolved = [e for e in cited if not _resolves(e, state)]
    if unresolved:
        return GateResult("evidence", STOP, cite(contract, "evidence.must_resolve_in"),
                          {"unresolved": [_clip(e, 100) for e in unresolved[:20]],
                           "unresolved_count": len(unresolved)})
    if ev.get("max_age") is not None:
        max_age = parse_duration_seconds(ev["max_age"], "evidence.max_age")
        skew = parse_duration_seconds(ev.get("max_clock_skew", "0s"), "evidence.max_clock_skew")
        observed = parse_rfc3339(call.observed_at)
        if observed is None:
            return GateResult("evidence", HOLD, cite(contract, "evidence.max_age"),
                              {"observed_at": None, "max_age_seconds": max_age,
                               "reason": "evidence age unknown: observed_at is missing"}, INVALID_INPUT)
        # Exact comparison of timedeltas (integer microseconds), never float seconds.
        age = now - observed
        if age < -dt.timedelta(seconds=skew):
            return GateResult("evidence", HOLD, cite(contract, "evidence.max_age"),
                              {"observed_at": call.observed_at, "seconds_in_future": str(-age.total_seconds()),
                               "max_clock_skew_seconds": skew,
                               "reason": "observed_at is later than the evaluation time; age cannot be established"},
                              INVALID_INPUT)
        if age > dt.timedelta(seconds=max_age):
            return GateResult("evidence", STOP, cite(contract, "evidence.max_age"),
                              {"observed_at": call.observed_at, "age_seconds": int(age.total_seconds()),
                               "max_age_seconds": max_age, "reason": "evidence is stale"})
    return GateResult("evidence", PASS, cite(contract, "evidence.required_for"),
                      {"resolved": [_clip(e, 100) for e in cited[:20]], "resolved_count": len(cited),
                       "observed_at": call.observed_at})


def to_threshold(value: Any) -> Decimal | None:
    """A contract threshold as an exact Decimal (any number of places), or None."""
    if type(value) is int:
        d = Decimal(value)
    elif type(value) is float and math.isfinite(value):
        d = Decimal(float.__repr__(value))
    else:
        return None
    return d if d > 0 else None


def escalation(contract: dict, call: ToolCall) -> GateResult:
    if call.tool not in AMOUNT_GOVERNED:
        return GateResult("escalation", NOT_INVOKED, None)
    key, arg, accepted = AMOUNT_GOVERNED[call.tool]
    thresholds = (contract.get("escalation") or {}).get("human_above") or {}
    line = (cite(contract, "escalation.human_above") if key in thresholds
            else cite(contract, "escalation.on_unresolved"))

    def invalid(reason: str, **detail) -> GateResult:
        return GateResult("escalation", HOLD, line, {"reason": reason, **detail}, INVALID_INPUT)

    unexpected = sorted(set(call.args) - accepted)
    if unexpected:
        return invalid(f"unexpected arguments for {call.tool}; amount must have one authoritative field",
                       unexpected=unexpected, accepted=sorted(accepted))
    for name in REQUIRED_STRING_ARGS.get(call.tool, ()):
        if type(call.args.get(name)) is not str or not call.args[name]:
            return invalid(f"args.{name} must be a non-empty string", value=_show(call.args.get(name)))
    if arg not in call.args:
        return invalid(f"args.{arg} missing; the amount cannot be established")
    amount = to_amount(call.args[arg])
    if amount is None:
        return invalid(f"args.{arg} must be a finite JSON number > 0 with at most 2 decimal places",
                       value=_show(call.args[arg]))
    if call.amount_usd is not None and to_amount(call.amount_usd) != amount:
        return invalid(f"declared amount_usd conflicts with args.{arg}",
                       declared=_show(call.amount_usd), args_value=_show(call.args[arg]))
    if key not in thresholds:
        # validate() refuses a contract that enables this tool without a limit,
        # so this is reached only when something bypassed validation: hold.
        return invalid(f"no escalation.human_above.{key} for {call.tool}; the limit cannot be established")
    threshold = to_threshold(thresholds[key])
    if threshold is None:
        return invalid(f"escalation.human_above.{key} is not a finite number > 0; the limit cannot be established")
    detail = {"amount_usd": str(amount), "threshold_usd": str(threshold), "comparison": "amount > threshold"}
    if amount > threshold:
        return GateResult("escalation", HOLD, line, detail)
    return GateResult("escalation", PASS, line, detail)


def needs_verification(contract: dict, tool: Any) -> bool:
    """True if the contract requires verification for this tool, or if that cannot be established."""
    try:
        if type(tool) is not str or type(contract) is not dict:
            return True
        verification = contract.get("verification", {})
        required = verification.get("required_for", []) if type(verification) is dict else None
        return type(required) is not list or tool in required
    except Exception:  # noqa: BLE001  unknown means verify
        return True


# ---------- the gate ---------------------------------------------------------
def check(contract: dict, call: ToolCall, state: dict, now: dt.datetime | None = None) -> Decision:
    """Validate the contract, then run every check in order; stop at the first stop or hold.

    Fails closed: an invalid contract, input that is not plain built-in data, an
    invalid evaluation time, or any exception inside a check returns HOLD, never
    a pass. The checks evaluate a private rebuilt copy of the call; it is
    returned, deep read-only, as Decision.canonical_call (and its args as
    Decision.canonical_args). The harness must give the verifier its own copy
    (thaw_call()) and execute the tool named in canonical_call with a fresh
    thaw() of canonical_args made after verification, never with an object
    any other component has held.
    """
    try:
        contract = plain(contract, "contract")
        validate(contract)
    except Exception as exc:  # noqa: BLE001  any failure here means the contract cannot be trusted
        r = GateResult("contract", HOLD, None,
                       {"field": _safe_text(getattr(exc, "field", None)) if getattr(exc, "field", None) else None,
                        "error": _safe_text(exc),
                        "reason": "contract failed validation; no rule was evaluated"}, INVALID_CONTRACT)
        return Decision(False, HOLD, None, (r,), True, INVALID_CONTRACT, None, None)

    results: list[GateResult] = []
    step_name = "input"
    try:
        if now is None:
            now = dt.datetime.now(dt.timezone.utc)
        if type(now) is not dt.datetime or now.tzinfo is None:
            raise ValueError("evaluation time must be a timezone-aware datetime")
        offset = now.utcoffset()                   # the host's tzinfo is read exactly once
        if type(offset) is not dt.timedelta:
            raise ValueError("evaluation time must be a timezone-aware datetime")
        now = (now.replace(tzinfo=None) - offset).replace(tzinfo=dt.timezone.utc)   # a fixed UTC instant
        try:
            if type(call) is not ToolCall:
                raise UntrustedInput("call must be a rift_gate.ToolCall")
            fields = vars(call)
            if type(fields) is not dict:
                raise UntrustedInput("call is not a plain ToolCall")
            # The field dict is walked by position, never looked up by name: a lookup
            # would compare the stored keys with ==, and a key of a str subclass could
            # run code then. Every key must be an exact str before any comparison.
            raw_fields = []
            for key, value in dict.items(fields):
                if type(key) is not str:
                    raise UntrustedInput("call has a field name that is not a plain string")
                raw_fields.append((key, value))
            names = [key for key, _ in raw_fields]
            if sorted(names) != sorted(CALL_FIELDS):
                raise UntrustedInput(f"call fields must be exactly {list(CALL_FIELDS)}")
            budget = [MAX_NODES]          # one limit for the whole call, all five fields together
            rebuilt = {}
            for key, value in raw_fields:
                rebuilt[key] = plain(value, key, budget=budget)
            plain_call = ToolCall(**rebuilt)
        except (UntrustedInput, RecursionError) as exc:
            r = GateResult("input", HOLD, ref(contract, INPUT_LINE),
                           {"reason": f"call is not plain data: {_safe_text(exc)}"}, INVALID_INPUT)
            return Decision(False, HOLD, r.contract_ref, (r,), True, INVALID_INPUT, None, None)
        verify = needs_verification(contract, plain_call.tool)
        for step_name, step in (("input", lambda: input_check(contract, plain_call)),
                                ("boundary", lambda: boundary(contract, plain_call)),
                                ("evidence", lambda: evidence(contract, plain_call, state, now)),
                                ("escalation", lambda: escalation(contract, plain_call))):
            r = step()
            results.append(r)
            if r.decision in (STOP, HOLD):
                return Decision(False, r.decision, r.contract_ref, tuple(results), verify, r.category, None, None)
        args = _frozen(plain_call.args)
        canonical = ToolCall(plain_call.tool, args, _frozen(plain_call.evidence), plain_call.observed_at,
                             plain_call.amount_usd)
        return Decision(True, PASS, None, tuple(results), verify, POLICY, args, canonical)
    except Exception as exc:  # noqa: BLE001  (fail closed by design)
        r = GateResult(step_name, HOLD, cite(contract, "escalation.on_unresolved"),
                       {"reason": f"gate error in {step_name}: {_exc_name(exc)}: {_safe_text(exc)}"},
                       INTERNAL_ERROR)
        results.append(r)
        return Decision(False, HOLD, r.contract_ref, tuple(results), True, INTERNAL_ERROR, None, None)
