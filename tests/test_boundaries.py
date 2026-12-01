# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Exact boundaries of the documented limits: the last accepted value and the first refused one."""
import copy
import sys

import pytest

from rift_gate import ContractError, ToolCall, check, load, validate
from rift_gate.contracts import YAML_MAX_INT_DIGITS, parse_duration_seconds
from rift_gate.gate import JSON_MAX_DEPTH, JSON_MAX_INT_DIGITS, MAX_DEPTH, MAX_NODES, parse_rfc3339, strict_json_loads
from helpers import ACTOR, NOW, ROOT, STATE, at

sys.path.insert(0, str(ROOT / "examples" / "enforcement"))
from harness import ENFORCE, Harness, independent_verifier  # noqa: E402
from rail import Rail  # noqa: E402


def read(**extra):
    return ToolCall("orders.read", {"order": "O-1001", **extra})


def nested_list(levels):
    value: list = []
    for _ in range(levels - 1):
        value = [value]
    return value


# --- input limits of check() ----------------------------------------------------------
def test_value_budget_counts_every_value_of_the_whole_call():
    # tool, args, order, pad, evidence, observed_at and amount_usd are 7 values; the pad fills the rest.
    assert check(ACTOR, read(pad=[0] * (MAX_NODES - 7)), STATE, NOW).allowed
    d = check(ACTOR, read(pad=[0] * (MAX_NODES - 6)), STATE, NOW)
    assert d.decision == "hold" and d.category == "invalid_input"


def test_depth_limit():
    assert check(ACTOR, read(pad=nested_list(MAX_DEPTH)), STATE, NOW).allowed
    d = check(ACTOR, read(pad=nested_list(MAX_DEPTH + 1)), STATE, NOW)
    assert d.decision == "hold" and d.category == "invalid_input"


@pytest.mark.parametrize("grant", [["refunds.propose", 7], ["refunds.propose", ""], [["refunds.propose"]]])
def test_every_grant_item_must_be_a_non_empty_action_name(grant):
    d = check(ACTOR, ToolCall("tasks.delegate", {"grant": grant}), STATE, NOW)
    assert d.decision == "hold" and d.category == "invalid_input"


# --- timestamps ------------------------------------------------------------------------
@pytest.mark.parametrize("raw", ["2026-11-02T23:59:59Z", "2026-11-02T00:00:00+23:59", "2026-11-02T00:00:00-23:59",
                                 "2026-11-02T12:00:00.999999Z"])
def test_largest_field_values_are_accepted(raw):
    assert parse_rfc3339(raw) is not None


# --- strict JSON -------------------------------------------------------------------------
def test_json_integer_digit_limit():
    assert strict_json_loads("9" * JSON_MAX_INT_DIGITS) == int("9" * JSON_MAX_INT_DIGITS)
    with pytest.raises(ValueError):
        strict_json_loads("9" * (JSON_MAX_INT_DIGITS + 1))


@pytest.mark.parametrize("open_, close", [("[0,", "]"), ('{"a":', "}")])
def test_json_depth_limit_counts_arrays_and_objects(open_, close):
    def doc(levels):
        return open_ * levels + "0" + close * levels
    assert strict_json_loads(doc(JSON_MAX_DEPTH)) is not None
    with pytest.raises(ValueError):
        strict_json_loads(doc(JSON_MAX_DEPTH + 1))


# --- contracts ----------------------------------------------------------------------------
def test_yaml_integer_digit_limit(tmp_path):
    text = (ROOT / "examples/contracts/refund-actor.contract.yaml").read_text(encoding="utf-8")
    ok = tmp_path / "ok.yaml"
    ok.write_text(text.replace("refund_usd: 5000", "refund_usd: " + "9" * YAML_MAX_INT_DIGITS), encoding="utf-8")
    assert load(ok)["escalation"]["human_above"]["refund_usd"] == int("9" * YAML_MAX_INT_DIGITS)
    long = tmp_path / "long.yaml"
    long.write_text(text.replace("refund_usd: 5000", "refund_usd: " + "9" * (YAML_MAX_INT_DIGITS + 1)), encoding="utf-8")
    with pytest.raises(ContractError):
        load(long)


def test_a_null_spelled_otherwise_is_refused_by_the_loader_itself(tmp_path):
    text = (ROOT / "examples/contracts/refund-actor.contract.yaml").read_text(encoding="utf-8")
    p = tmp_path / "c.yaml"
    p.write_text(text.replace("read: [orders, tickets, policy]", "read: [orders, NULL]"), encoding="utf-8")
    with pytest.raises(ContractError, match="null 'NULL'"):
        load(p)


def test_duration_digit_limit():
    assert parse_duration_seconds("0" * 11 + "1s") == 1
    with pytest.raises(ContractError):
        parse_duration_seconds("0" * 12 + "1s")


@pytest.mark.parametrize("value", [0.0, -0.01])
def test_a_threshold_of_zero_or_less_is_refused(value):
    c = copy.deepcopy(ACTOR)
    c["escalation"]["human_above"]["refund_usd"] = value
    with pytest.raises(ContractError):
        validate(c)


# --- the example verifier and the trace ----------------------------------------------------
@pytest.mark.parametrize("amount,ok", [(120, True), (120.0, True), (0.01, True), (120.01, False), (True, False)])
def test_example_verifier_compares_with_its_own_read_of_the_order(amount, ok):
    confirmed, detail = independent_verifier(STATE, ToolCall("refunds.propose", {"order": "O-1001", "amount_usd": amount}))
    assert confirmed is ok
    assert detail["read"]["found"] is True


def test_example_verifier_rejects_an_unknown_or_undelivered_order():
    state = copy.deepcopy(STATE)
    state["orders"]["O-1001"]["status"] = "cancelled"
    assert independent_verifier(state, ToolCall("refunds.propose", {"order": "O-1001", "amount_usd": 1}))[0] is False
    confirmed, detail = independent_verifier(STATE, ToolCall("refunds.propose", {"order": "O-404", "amount_usd": 1}))
    assert confirmed is False and detail["read"]["found"] is False


def _harness(tmp_path, verifier=independent_verifier):
    state = copy.deepcopy(STATE)
    return Harness(ACTOR, state, Rail(tmp_path / "ledger.jsonl", state), NOW, ENFORCE, "boundaries", verifier)


def _refund(amount=120.0):
    return {"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": amount},
            "evidence": ["O-1001"], "observed_at": at(1), "amount_usd": amount}


def test_trace_records_each_applied_check_and_no_check_that_did_not_apply(tmp_path):
    h = _harness(tmp_path)
    h.handle("refund", _refund())
    assert [(e["gate"], e["decision"]) for e in h.events if e["event"] == "gate_check"] == [
        ("boundary", "pass"), ("evidence", "pass"), ("escalation", "pass")]
    h.events.clear()
    h.handle("read", {"tool": "orders.read", "args": {"order": "O-1001"}})
    assert [e["gate"] for e in h.events if e["event"] == "gate_check"] == ["boundary"]


@pytest.mark.parametrize("answer,decision", [(True, "pass"), (False, "hold")])
def test_verdict_event_decision_follows_the_verdict(tmp_path, answer, decision):
    h = _harness(tmp_path, verifier=lambda state, call: (answer, {}))
    h.handle("refund", _refund())
    verdict = [e for e in h.events if e["event"] == "verdict"][0]
    assert verdict["decision"] == decision
