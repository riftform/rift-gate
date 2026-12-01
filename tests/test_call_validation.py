# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""check() input handling: what a call must look like before any rule is evaluated,
and how timestamps, amounts, delegation and the evaluation time are read.

Every case here must hold or stop, never pass, unless it says otherwise.
"""
import copy
import datetime as dt
import types

import pytest

from rift_gate import ToolCall, check, needs_verification
from rift_gate.gate import (JSON_MAX_DEPTH, JSON_MAX_INT_DIGITS, MAX_DEPTH, MAX_NODES, UntrustedInput,
                            escalation, parse_rfc3339, plain, strict_json_loads, thaw, thaw_call, to_amount)
from helpers import ACTOR, NOW, STATE, at


def refund(amount=120.0, *, order="O-1001", evidence=("O-1001",), observed_at="default", declared="same", **extra):
    args = {"order": order, "amount_usd": amount, **extra}
    return ToolCall("refunds.propose", args, list(evidence), at(1) if observed_at == "default" else observed_at,
                    amount if declared == "same" else declared)


def held(d, category="invalid_input"):
    assert not d.allowed and d.decision == "hold", d
    assert d.category == category, d
    return d


# --- the call must be plain data -------------------------------------------------
def test_a_call_that_is_not_a_ToolCall_is_held():
    d = held(check(ACTOR, {"tool": "orders.read", "args": {"order": "O-1001"}}, STATE, NOW))
    assert d.contract_ref == "actor/v1.1#input"


def test_a_call_with_an_extra_field_is_held():
    call = ToolCall("orders.read", {"order": "O-1001"})
    object.__setattr__(call, "note", "extra")
    held(check(ACTOR, call, STATE, NOW))


@pytest.mark.parametrize("where", ["tool", "args", "evidence", "observed_at", "amount_usd"])
def test_a_subclass_of_a_builtin_is_held_without_any_of_its_methods_running(where):
    ran = []

    class Recording(str):
        def __eq__(self, other):
            ran.append("__eq__")
            return str.__eq__(self, other)

        def __hash__(self):
            ran.append("__hash__")
            return str.__hash__(self)

    call = refund()
    value = Recording({"tool": "refunds.propose", "args": "O-1001", "evidence": "O-1001",
                       "observed_at": at(1), "amount_usd": "120"}[where])
    if where == "args":
        call = ToolCall(call.tool, {"order": value, "amount_usd": 120.0}, call.evidence, call.observed_at, 120.0)
    elif where == "evidence":
        call = ToolCall(call.tool, call.args, [value], call.observed_at, 120.0)
    else:
        call = ToolCall(**{**vars(call), where: value})
    held(check(ACTOR, call, STATE, NOW))
    assert ran == []


def test_an_arbitrary_object_in_args_is_held():
    held(check(ACTOR, ToolCall("orders.read", {"order": object()}), STATE, NOW))


def test_a_non_string_key_in_args_is_held():
    held(check(ACTOR, ToolCall("orders.read", {1: "O-1001"}), STATE, NOW))


def test_size_and_depth_limits_apply_to_the_whole_call():
    held(check(ACTOR, ToolCall("orders.read", {"order": "O-1001", "pad": list(range(MAX_NODES))}), STATE, NOW))
    deep: list = []
    node = deep
    for _ in range(MAX_DEPTH + 2):
        node.append([])
        node = node[0]
    held(check(ACTOR, ToolCall("orders.read", {"order": "O-1001", "pad": deep}), STATE, NOW))


def test_plain_rebuilds_without_sharing_objects_and_turns_tuples_into_lists():
    src = {"a": [1, {"b": (2, 3)}]}
    out = plain(src)
    assert out == {"a": [1, {"b": [2, 3]}]}
    assert out is not src and out["a"] is not src["a"]
    with pytest.raises(UntrustedInput):
        plain({"a": {1, 2}})


# --- field types -------------------------------------------------------------------
@pytest.mark.parametrize("call,field", [
    (ToolCall("", {}), "tool"),
    (ToolCall("orders.read", ["O-1001"]), "args"),
    (ToolCall("orders.read", {"order": "O-1001"}, "O-1001"), "evidence"),
    (ToolCall("orders.read", {"order": "O-1001"}, ["O-1001", ""]), "evidence"),
    (ToolCall("orders.read", {"order": "O-1001"}, [], "yesterday"), "observed_at"),
    (ToolCall("orders.read", {"order": "O-1001"}, [], None, "120"), "amount_usd"),
    (ToolCall("orders.read", {"order": "O-1001"}, [], None, 0.001), "amount_usd"),
])
def test_every_field_is_type_checked_even_when_no_control_uses_it(call, field):
    d = held(check(ACTOR, call, STATE, NOW))
    assert d.results[0].gate == "input" and d.results[0].detail["field"] == field


# --- timestamps --------------------------------------------------------------------
@pytest.mark.parametrize("raw,expected", [
    ("2026-11-02T11:59:00Z", dt.datetime(2026, 11, 2, 11, 59, tzinfo=dt.timezone.utc)),
    ("2026-11-02T06:59:00-05:00", dt.datetime(2026, 11, 2, 11, 59, tzinfo=dt.timezone.utc)),
    ("2026-11-02T17:29:00.5+05:30", dt.datetime(2026, 11, 2, 11, 59, 0, 500000, tzinfo=dt.timezone.utc)),
    ("2026-11-02T11:59:00-00:00", dt.datetime(2026, 11, 2, 11, 59, tzinfo=dt.timezone.utc)),
])
def test_strict_timestamps_parse_to_the_same_instant(raw, expected):
    assert parse_rfc3339(raw) == expected


@pytest.mark.parametrize("raw", [
    "2026-11-02 11:59:00Z", "2026-11-02T11:59:00", "2026-11-02t11:59:00z", "2026-11-02T11:59Z",
    "2026-11-02T24:00:00Z", "2026-11-02T11:60:00Z", "2026-11-02T11:59:60Z", "2026-02-30T11:59:00Z",
    "2026-13-01T11:59:00Z", "2026-11-02T11:59:00+24:00", "2026-11-02T11:59:00+05:60",
    "2026-11-02T11:59:00.1234567Z", "0001-01-01T00:00:00+01:00", "2026-11-02T11:59:00Z\n", 1762084740, None,
])
def test_anything_else_is_not_a_timestamp(raw):
    assert parse_rfc3339(raw) is None


def test_evidence_observed_later_than_now_is_held():
    later = (NOW + dt.timedelta(minutes=10)).isoformat()
    d = held(check(ACTOR, refund(observed_at=later), STATE, NOW))
    assert d.contract_ref == "actor/v1.1#evidence.max_age"


def test_clock_skew_allowance_is_honoured_and_bounded():
    c = copy.deepcopy(ACTOR)
    c["evidence"]["max_clock_skew"] = "30s"
    within = (NOW + dt.timedelta(seconds=30)).isoformat()
    beyond = (NOW + dt.timedelta(seconds=31)).isoformat()
    assert check(c, refund(observed_at=within), STATE, NOW).results[2].decision == "pass"
    held(check(c, refund(observed_at=beyond), STATE, NOW))


def test_freshness_is_exact_at_the_limit():
    exactly = (NOW - dt.timedelta(minutes=5)).isoformat()
    just_over = (NOW - dt.timedelta(minutes=5, microseconds=1)).isoformat()
    assert check(ACTOR, refund(observed_at=exactly), STATE, NOW).results[2].decision == "pass"
    d = check(ACTOR, refund(observed_at=just_over), STATE, NOW)
    assert d.decision == "stop" and d.contract_ref == "actor/v1.1#evidence.max_age"


def test_refund_without_cited_evidence_is_stopped():
    d = check(ACTOR, refund(evidence=()), STATE, NOW)
    assert d.decision == "stop" and d.contract_ref == "actor/v1.1#evidence.required_for"


# --- amounts ---------------------------------------------------------------------
@pytest.mark.parametrize("value,expected", [(120, "120"), (120.5, "120.5"), (4999.99, "4999.99"), (0.01, "0.01")])
def test_amounts_are_exact_decimals(value, expected):
    assert str(to_amount(value)) == expected


@pytest.mark.parametrize("value", [0, -1, 0.0, 1.005, float("inf"), float("nan"), True, "120", None, [120]])
def test_values_that_are_not_amounts(value):
    assert to_amount(value) is None


@pytest.mark.parametrize("call,reason", [
    (refund(note="x"), "unexpected arguments"),
    (refund(order=""), "args.order must be a non-empty string"),
    (refund(order=1001), "args.order must be a non-empty string"),
    (ToolCall("refunds.propose", {"order": "O-1001"}, ["O-1001"], at(1)), "missing"),
    (refund(amount="120", declared=None), "finite JSON number"),
    (refund(amount=120.001, declared=None), "finite JSON number"),
    (refund(amount=120.0, declared=150.0), "conflicts"),
])
def test_the_amount_the_tool_will_receive_must_be_unambiguous(call, reason):
    d = held(check(ACTOR, call, STATE, NOW))
    assert d.results[-1].gate == "escalation"
    assert reason in d.results[-1].detail["reason"]


def test_declared_amount_may_be_left_out():
    assert check(ACTOR, refund(declared=None), STATE, NOW).allowed


def test_threshold_comparison_is_exact_at_the_boundary():
    big = copy.deepcopy(STATE)
    assert check(ACTOR, refund(5000), big, NOW).allowed
    assert check(ACTOR, refund(5000.0), big, NOW).allowed
    assert check(ACTOR, refund(5000.01), big, NOW).decision == "hold"


def test_a_decimal_threshold_is_compared_exactly():
    c = copy.deepcopy(ACTOR)
    c["escalation"]["human_above"]["refund_usd"] = 119.99
    assert check(c, refund(119.99), STATE, NOW).allowed
    assert check(c, refund(120.0), STATE, NOW).decision == "hold"


@pytest.mark.parametrize("thresholds", [{}, {"refund_usd": 0}, {"refund_usd": "5000"}])
def test_escalation_holds_when_the_limit_cannot_be_established(thresholds):
    # validate() refuses such contracts; the escalation check also holds on its own.
    contract = {"contract": "x/v1", "escalation": {"human_above": thresholds}}
    r = escalation(contract, ToolCall("refunds.propose", {"order": "O-1", "amount_usd": 1}, [], None, None))
    assert r.decision == "hold" and r.category == "invalid_input"


# --- delegation --------------------------------------------------------------------
@pytest.mark.parametrize("args,reason", [
    ({"grant": ["refunds.propose"], "priority": "high"}, "unexpected arguments"),
    ({"grant": ["refunds.propose"], "to": 7}, "to must be a string"),
    ({"grant": ["refunds.propose"], "task": ["x"]}, "task must be a string"),
    ({"grant": "refunds.propose"}, "grant must be a non-empty list"),
    ({"grant": []}, "grant must be a non-empty list"),
    ({}, "grant must be a non-empty list"),
])
def test_delegation_arguments_are_closed_and_typed(args, reason):
    d = held(check(ACTOR, ToolCall("tasks.delegate", args), STATE, NOW))
    assert d.contract_ref == "actor/v1.1#delegation.may_grant"
    assert reason in d.results[-1].detail["reason"]


def test_without_a_delegation_section_delegation_is_not_permitted_and_cites_the_default():
    c = copy.deepcopy(ACTOR)
    del c["delegation"]
    d = check(c, ToolCall("tasks.delegate", {"grant": ["refunds.propose"]}), STATE, NOW)
    assert d.decision == "stop" and d.contract_ref == "actor/v1.1#default.delegation.may_grant"


def test_may_grant_none_stops_delegation():
    c = copy.deepcopy(ACTOR)
    c["delegation"]["may_grant"] = "none"
    d = check(c, ToolCall("tasks.delegate", {"grant": ["refunds.propose"], "to": "helper", "task": "t"}), STATE, NOW)
    assert d.decision == "stop" and d.contract_ref == "actor/v1.1#delegation.may_grant"


def test_an_action_in_authority_never_cannot_be_delegated_even_if_also_in_decide():
    c = copy.deepcopy(ACTOR)
    c["authority"]["decide"].append("customer.modify")
    d = check(c, ToolCall("tasks.delegate", {"grant": ["customer.modify"]}), STATE, NOW)
    assert d.decision == "stop" and d.results[-1].detail["overreach"] == ["customer.modify"]


# --- evaluation time -----------------------------------------------------------------
def test_evaluation_time_defaults_to_now_in_utc():
    assert check(ACTOR, ToolCall("orders.read", {"order": "O-1001"}), STATE).allowed


@pytest.mark.parametrize("now", [dt.datetime(2026, 11, 2, 12, 0), "2026-11-02T12:00:00Z", 0])
def test_an_evaluation_time_without_a_timezone_holds(now):
    held(check(ACTOR, ToolCall("orders.read", {"order": "O-1001"}), STATE, now), "internal_error")


def test_a_timezone_that_gives_no_offset_holds():
    class NoOffset(dt.tzinfo):
        def utcoffset(self, d):
            return None
    now = dt.datetime(2026, 11, 2, 12, 0, tzinfo=NoOffset())
    held(check(ACTOR, ToolCall("orders.read", {"order": "O-1001"}), STATE, now), "internal_error")


def test_a_non_utc_evaluation_time_is_the_same_instant():
    plus5 = NOW.astimezone(dt.timezone(dt.timedelta(hours=5)))
    for observed in (at(4), at(6)):
        assert check(ACTOR, refund(observed_at=observed), STATE, plus5).decision == \
            check(ACTOR, refund(observed_at=observed), STATE, NOW).decision


# --- what may execute ------------------------------------------------------------------
def test_the_evaluated_call_is_returned_read_only_and_copies_are_independent():
    d = check(ACTOR, refund(), STATE, NOW)
    assert d.allowed
    assert type(d.canonical_args) is types.MappingProxyType
    with pytest.raises(TypeError):
        d.canonical_args["amount_usd"] = 9000
    first, second = thaw_call(d.canonical_call), thaw_call(d.canonical_call)
    first.args["amount_usd"] = 9000
    assert second.args["amount_usd"] == 120.0 and d.canonical_args["amount_usd"] == 120.0
    assert thaw(d.canonical_args) == {"order": "O-1001", "amount_usd": 120.0}


def test_the_callers_objects_are_not_the_evaluated_ones():
    call = refund()
    d = check(ACTOR, call, STATE, NOW)
    call.args["amount_usd"] = 9000
    assert d.canonical_args["amount_usd"] == 120.0


# --- needs_verification fails towards verifying -----------------------------------------
@pytest.mark.parametrize("contract,tool,expected", [
    (ACTOR, "refunds.propose", True),
    (ACTOR, "orders.read", False),
    (ACTOR, 7, True),
    ([], "orders.read", True),
    ({"verification": "all"}, "orders.read", True),
    ({"verification": {"required_for": "orders.read"}}, "orders.read", True),
    ({}, "orders.read", False),
])
def test_needs_verification(contract, tool, expected):
    assert needs_verification(contract, tool) is expected


# --- strict JSON ----------------------------------------------------------------------
def test_strict_json_keeps_exact_numbers():
    assert strict_json_loads('{"a": 4999.99, "b": 120, "c": [0.1, -3]}') == {"a": 4999.99, "b": 120, "c": [0.1, -3]}


@pytest.mark.parametrize("text", [
    '{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}', '{"a": 1, "a": 2}', '{"a": 1e400}',
    '{"a": 120.00000000000000001}', "[" * (JSON_MAX_DEPTH + 1) + "]" * (JSON_MAX_DEPTH + 1),
    '{"a": ' + "1" * (JSON_MAX_INT_DIGITS + 1) + "}", "{not json}",
])
def test_strict_json_refuses_what_it_cannot_hold_exactly(text):
    with pytest.raises(ValueError):
        strict_json_loads(text)


def test_strict_json_counts_only_real_nesting():
    text = '{"s": "' + "[" * (JSON_MAX_DEPTH + 5) + '\\"' + '"}'
    assert strict_json_loads(text)["s"].startswith("[")


def test_strict_json_needs_text():
    with pytest.raises(ValueError):
        strict_json_loads(b"{}")
