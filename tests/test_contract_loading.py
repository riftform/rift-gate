# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Contract loading and validation: what load() and validate() accept and refuse.

A contract is refused with a ContractError naming the field responsible. Nothing
here depends on the order of checks inside validate(); each case changes one
thing in an otherwise valid contract.
"""
import copy

import pytest

from rift_gate import ContractError, ToolCall, check, load, validate
from rift_gate.contracts import MAX_DURATION_SECONDS, YAML_MAX_INT_DIGITS, parse_duration_seconds
from helpers import ACTOR, NOW, STATE, at

BASE = """\
contract: test/v1
agent_id: tester
capability:
  tools: [orders.read, refunds.propose]
authority:
  decide: [refunds.propose]
escalation:
  human_above: {refund_usd: 500}
"""


def write(tmp_path, text, name="c.yaml"):
    p = tmp_path / name
    p.write_text(text, encoding="utf-8")
    return p


def refused(tmp_path, text) -> ContractError:
    with pytest.raises(ContractError) as exc:
        load(write(tmp_path, text))
    return exc.value


# --- what load() accepts -------------------------------------------------------
def test_base_contract_loads(tmp_path):
    c = load(write(tmp_path, BASE))
    assert c["contract"] == "test/v1"
    assert c["escalation"]["human_above"]["refund_usd"] == 500


@pytest.mark.parametrize("written,value", [("4999.99", 4999.99), ("0.5", 0.5), ("250.0", 250.0),
                                           ("1.5e+2", 150.0)])
def test_plain_decimal_threshold_loads_exactly(tmp_path, written, value):
    c = load(write(tmp_path, BASE.replace("500", written)))
    assert c["escalation"]["human_above"]["refund_usd"] == value


@pytest.mark.parametrize("null", ["null", "~", ""])
def test_the_three_null_spellings_are_read_as_null_and_then_refused_as_a_null_field(tmp_path, null):
    e = refused(tmp_path, BASE + f"fallback:\n  protected: {null}\n")
    assert e.field == "fallback.protected"


# --- YAML features a contract may not use --------------------------------------
@pytest.mark.parametrize("text", [
    BASE + "state:\n  read: &r [orders]\n",                                  # anchor
    BASE.replace("decide: [refunds.propose]", "decide: &d [refunds.propose]") + "fallback:\n  protected: *d\n",
    BASE + "fallback:\n  protected: *undefined\n",                          # alias alone
])
def test_anchors_and_aliases_are_refused(tmp_path, text):
    assert "anchors and aliases" in str(refused(tmp_path, text))


def test_merge_keys_are_refused(tmp_path):
    text = BASE + "state:\n  <<: {read: [orders]}\n"
    assert "merge keys" in str(refused(tmp_path, text))


@pytest.mark.parametrize("tagged", ["!!set {orders: null}", "!!binary aGVsbG8=", "!!timestamp 2026-01-01",
                                    "!!omap [{a: 1}]"])
def test_tags_other_than_plain_data_are_refused(tmp_path, tagged):
    assert "YAML tag" in str(refused(tmp_path, BASE + f"state:\n  read: {tagged}\n"))


def test_duplicate_keys_are_refused_not_merged(tmp_path):
    e = refused(tmp_path, BASE + "agent_id: someone-else\n")
    assert "duplicate key 'agent_id'" in str(e)


def test_a_mapping_key_that_is_a_list_is_refused(tmp_path):
    assert "unhashable" in str(refused(tmp_path, BASE + "state:\n  ? [read, write]\n  : [orders]\n"))


# --- scalar spellings ------------------------------------------------------------
@pytest.mark.parametrize("written", ["010", "0x1F4", "1_000", "8:20", "+500", "0o764"])
def test_integers_must_be_plain_decimal(tmp_path, written):
    e = refused(tmp_path, BASE.replace("500", written))
    assert "plain decimal" in str(e) or "YAML tag" in str(e) or "must be a finite number" in str(e)


def test_integer_digit_limit(tmp_path):
    e = refused(tmp_path, BASE.replace("500", "9" * (YAML_MAX_INT_DIGITS + 1)))
    assert f"longer than {YAML_MAX_INT_DIGITS}" in str(e)


@pytest.mark.parametrize("written", [".5", "1_000.0", "+1.5", ".inf", "-.inf", ".nan", "1.0e+999"])
def test_floats_must_be_plain_finite_decimals(tmp_path, written):
    refused(tmp_path, BASE.replace("500", written))


@pytest.mark.parametrize("written", ["120.00000000000000001", "0.0e+999999999999999999999"])
def test_a_decimal_that_a_float_cannot_hold_is_refused_rather_than_rounded(tmp_path, written):
    e = refused(tmp_path, BASE.replace("500", written))
    assert "round trip" in str(e)


def test_true_and_false_are_read_as_booleans_and_then_type_checked(tmp_path):
    e = refused(tmp_path, BASE + "state:\n  read: [true]\n")
    assert e.field == "state.read"


@pytest.mark.parametrize("written", ["yes", "no", "on", "off", "True", "FALSE"])
def test_booleans_other_than_true_and_false_are_refused(tmp_path, written):
    # escalation.human_above takes a number, so a boolean there is refused one way or the other;
    # under the loader's own rule YAML 1.1 spellings never become booleans silently.
    e = refused(tmp_path, BASE.replace("500", written))
    assert "boolean" in str(e) or "must be a finite number" in str(e)


@pytest.mark.parametrize("written", ["Null", "NULL"])
def test_null_must_be_spelled_null_tilde_or_empty(tmp_path, written):
    assert "null" in str(refused(tmp_path, BASE + f"fallback:\n  protected: {written}\n"))


# --- text that is not a contract -------------------------------------------------
def test_text_that_is_not_utf8_is_a_contract_error(tmp_path):
    p = tmp_path / "latin1.yaml"
    p.write_bytes(BASE.replace("tester", "t\xe9ster").encode("latin-1"))
    with pytest.raises(ContractError, match="not UTF-8"):
        load(p)


def test_text_that_is_not_yaml_is_a_contract_error(tmp_path):
    with pytest.raises(ContractError, match="not valid YAML"):
        load(write(tmp_path, "contract: [unclosed\n"))


def test_nesting_too_deep_to_read_is_a_contract_error(tmp_path):
    with pytest.raises(ContractError):
        load(write(tmp_path, BASE + "state:\n  read: " + "[" * 5000 + "]" * 5000 + "\n"))


def test_a_file_that_cannot_be_read_is_an_os_error(tmp_path):
    with pytest.raises(OSError):
        load(tmp_path / "missing.yaml")


# --- validate(): one field at a time ---------------------------------------------
def actor(**changes):
    c = copy.deepcopy(ACTOR)
    for path, value in changes.items():
        node = c
        *parents, last = path.split("__")
        for p in parents:
            node = node[p]
        if value is DELETE:
            del node[last]
        else:
            node[last] = value
    return c


DELETE = object()


@pytest.mark.parametrize("contract,field", [
    ([], "contract"),
    (actor(extra_section={}), "extra_section"),
    (actor(contract="actor"), "contract"),
    (actor(contract="Actor/v1"), "contract"),
    (actor(agent_id=""), "agent_id"),
    (actor(capability=DELETE), "capability"),
    (actor(authority=DELETE), "authority"),
    (actor(state=None), "state"),
    (actor(state=["orders"]), "state"),
    (actor(state__owner="me"), "state.owner"),
    (actor(state__read=None), "state.read"),
    (actor(state__read="orders"), "state.read"),
    (actor(state__read=["orders", ""]), "state.read"),
    (actor(capability__tools=["orders.read", 7]), "capability.tools"),
    (actor(delegation__may_grant="all"), "delegation.may_grant"),
    (actor(evidence__must_resolve_in="anywhere"), "evidence.must_resolve_in"),
    (actor(evidence__max_clock_skew="1m", evidence__max_age=DELETE), "evidence.max_clock_skew"),
    (actor(verification__independence=["separate"]), "verification.independence"),
    (actor(verification__independence__model_provider="other"), "verification.independence.model_provider"),
    (actor(verification__independence__vendor="different"), "verification.independence.vendor"),
    (actor(escalation__on_unresolved="pass"), "escalation.on_unresolved"),
    (actor(escalation__on_verifier_timeout="ignore"), "escalation.on_verifier_timeout"),
    (actor(escalation__human_above=5000), "escalation.human_above"),
    (actor(escalation__human_above={"refund_usd": 5000, "payment_usd": 100}), "escalation.human_above.payment_usd"),
    (actor(escalation__human_above={"refund_usd": 0}), "escalation.human_above.refund_usd"),
    (actor(escalation__human_above={"refund_usd": -5}), "escalation.human_above.refund_usd"),
    (actor(escalation__human_above={"refund_usd": "5000"}), "escalation.human_above.refund_usd"),
    (actor(escalation__human_above={"refund_usd": True}), "escalation.human_above.refund_usd"),
    (actor(escalation__human_above={"refund_usd": float("inf")}), "escalation.human_above.refund_usd"),
    (actor(escalation__human_above={}), "escalation.human_above.refund_usd"),
])
def test_validate_names_the_offending_field(contract, field):
    with pytest.raises(ContractError) as exc:
        validate(contract)
    assert exc.value.field == field


def test_a_control_must_name_an_action_the_agent_can_call():
    for section in ("evidence", "verification"):
        with pytest.raises(ContractError) as exc:
            validate(actor(**{f"{section}__required_for": ["refund.propose"]}))   # misspelled
        assert exc.value.field == f"{section}.required_for"


@pytest.mark.parametrize("section,key", [("evidence", "max_age"), ("evidence", "must_resolve_in"),
                                         ("verification", "timeout"), ("verification", "independence")])
def test_a_control_that_applies_to_no_action_is_refused(section, key):
    c = actor(**{f"{section}__required_for": []})
    if section == "evidence":
        c["evidence"].pop("max_clock_skew", None)
    with pytest.raises(ContractError) as exc:
        validate(c)
    assert exc.value.field.startswith(f"{section}.")


def test_threshold_is_not_required_when_the_governed_tool_is_never_allowed():
    c = actor(escalation__human_above=DELETE)
    c["capability"]["tools"] = ["orders.read"]
    c["authority"]["decide"] = []
    c["evidence"]["required_for"] = []
    c["verification"]["required_for"] = []
    for k in ("must_resolve_in", "max_age"):
        c["evidence"].pop(k)
    for k in ("timeout", "independence"):
        c["verification"].pop(k)
    validate(c)


def test_an_invalid_contract_is_held_by_check_and_never_evaluated():
    bad = actor(evidence__max_age="5 minutes")
    d = check(bad, ToolCall("orders.read", {"order": "O-1001"}), STATE, NOW)
    assert (d.allowed, d.decision, d.category) == (False, "hold", "invalid_contract")
    assert d.results[0].detail["field"] == "evidence.max_age"
    assert len(d.results) == 1


def test_a_contract_that_is_not_plain_data_is_held_as_invalid():
    class Text(str):
        pass
    bad = actor(agent_id=Text("actor"))
    d = check(bad, ToolCall("orders.read", {"order": "O-1001"}), STATE, NOW)
    assert d.category == "invalid_contract" and not d.allowed


# --- durations ---------------------------------------------------------------------
@pytest.mark.parametrize("spec,seconds", [("30s", 30), ("5m", 300), ("2h", 7200), ("0s", 0)])
def test_durations_in_the_schema_form(spec, seconds):
    assert parse_duration_seconds(spec) == seconds


@pytest.mark.parametrize("spec", ["5", "5 m", "5min", "1d", "-5m", "5.5m", "m5", "5m ", 300, None])
def test_other_duration_spellings_are_refused(spec):
    with pytest.raises(ContractError):
        parse_duration_seconds(spec, "evidence.max_age")


def test_duration_upper_bound():
    hours = MAX_DURATION_SECONDS // 3600
    assert parse_duration_seconds(f"{hours}h") == MAX_DURATION_SECONDS
    with pytest.raises(ContractError, match="100-year"):
        parse_duration_seconds(f"{hours + 1}h")
