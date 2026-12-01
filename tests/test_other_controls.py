# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
import pytest

from rift_gate import ContractError, ToolCall, check, validate
from helpers import ACTOR, NOW, STATE, at


# --- delegation and escalation -------------------------------------------------
def test_delegating_more_than_own_authority_is_stopped():
    d = check(ACTOR, ToolCall("tasks.delegate", {"grant": ["refunds.propose", "payments.authorize"]}), STATE, NOW)
    assert d.decision == "stop"
    assert d.contract_ref == "actor/v1.1#delegation.may_grant"


def test_delegating_a_subset_passes():
    d = check(ACTOR, ToolCall("tasks.delegate", {"grant": ["refunds.propose"]}), STATE, NOW)
    assert d.allowed


def test_large_refund_goes_to_a_person():
    # Modified 2 Nov 2026: the amount is now read from args (what the tool receives).
    call = ToolCall("refunds.propose", {"order": "O-1001", "amount_usd": 7500}, ["O-1001"], at(1), 7500)
    d = check(ACTOR, call, STATE, NOW)
    assert d.decision == "hold"
    assert d.contract_ref == "actor/v1.1#escalation.human_above"
    assert d.category == "policy"                     # held by the threshold, not by bad input


# --- fail closed ---------------------------------------------------------------
def test_gate_error_holds_instead_of_passing():
    # Modified 2 Nov 2026: check() now validates the contract first, so a malformed
    # max_age is reported as invalid_contract (previously an exception inside the
    # evidence check). The original assertion is kept; the category is now asserted.
    broken = dict(ACTOR, evidence={"required_for": ["refunds.propose"], "max_age": "five minutes"})
    call = ToolCall("refunds.propose", {"order": "O-1001", "amount_usd": 120}, ["O-1001"], at(1), 120)
    d = check(broken, call, STATE, NOW)
    assert not d.allowed and d.decision == "hold"
    assert d.category == "invalid_contract"
    assert d.results[-1].detail["field"] == "evidence.max_age"


def test_internal_error_holds_and_names_the_failing_check():
    class BrokenState(dict):
        def values(self):
            raise RuntimeError("state store unavailable")
    call = ToolCall("refunds.propose", {"order": "O-1001", "amount_usd": 120}, ["O-1001"], at(1), 120)
    d = check(ACTOR, call, BrokenState(STATE), NOW)
    assert not d.allowed and d.decision == "hold"
    assert d.category == "internal_error"
    assert d.results[-1].gate == "evidence"            # the check that raised is named
    assert d.contract_ref == "actor/v1.1#escalation.on_unresolved"


def test_malformed_contract_is_rejected_at_load():
    with pytest.raises(ContractError):
        validate({"contract": "actor", "agent_id": "actor", "capability": {}, "authority": {}})
