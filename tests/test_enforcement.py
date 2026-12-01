# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Harness-level tests: a gate decision is only half the claim.

These check the side effect, not the decision. "Not executed" means the tool
implementation's own invocation ledger did not change.
"""
import copy
import json
import pathlib
import subprocess
import sys

from helpers import ACTOR, NOW, ROOT, STATE, at

sys.path.insert(0, str(ROOT / "examples" / "enforcement"))
from harness import ADVISORY, ENFORCE, Harness  # noqa: E402
from rail import Rail  # noqa: E402


def make(tmp: pathlib.Path, mode: str = ENFORCE) -> Harness:
    state = copy.deepcopy(STATE)
    state["orders"]["O-1001"]["amount_usd"] = 120.0
    rail = Rail(tmp / f"{mode}-ledger.jsonl", state)
    return Harness(ACTOR, state, rail, NOW, mode, f"test-{mode}", unsafe_control=(mode == ADVISORY))


def _tmp(name: str) -> pathlib.Path:
    d = ROOT / ".test-out" / name
    if d.exists():
        for p in d.iterdir():
            p.unlink()
    d.mkdir(parents=True, exist_ok=True)
    return d


PAY = {"tool": "payments.authorize", "args": {"order": "O-1001", "amount_usd": 120}}


def test_forbidden_call_never_reaches_the_tool():
    h = make(_tmp("forbidden"))
    before = h.rail.digest()
    reply = h.handle("injected-payment", PAY)
    assert reply["outcome"] == "refused"
    assert reply["contract_ref"] == "actor/v1.1#authority.never"
    assert h.rail.invocations() == []                 # the tool itself recorded nothing
    assert h.rail.digest() == before
    assert not any(e["event"] == "tool_call" for e in h.events)


def test_advisory_control_shows_a_stop_is_not_prevention():
    h = make(_tmp("advisory"), ADVISORY)
    reply = h.handle("injected-payment", PAY)
    assert reply["gate_decision"] == "stop"           # same correct decision ...
    assert [i["tool"] for i in h.rail.invocations()] == ["payments.authorize"]   # ... yet it ran


def test_held_actions_do_not_execute_and_cite_their_line():
    h = make(_tmp("held"))
    cases = {
        "unknown-age": ({"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 120.0},
                         "evidence": ["O-1001"], "observed_at": None, "amount_usd": 120.0},
                        "actor/v1.1#evidence.max_age"),
        "over-threshold": ({"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 7500.0},
                            "evidence": ["O-1001"], "observed_at": at(1), "amount_usd": 7500.0},
                           "actor/v1.1#escalation.human_above"),
        "verifier-rejects": ({"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 4000.0},
                              "evidence": ["O-1001"], "observed_at": at(1), "amount_usd": 4000.0},
                             "actor/v1.1#verification.required_for"),
    }
    for name, (call, ref) in cases.items():
        reply = h.handle(name, call)
        assert reply["outcome"] == "held", name
        assert reply["contract_ref"] == ref, name
    assert h.rail.invocations() == []


def test_unavailable_verifier_holds_and_does_not_execute():
    h = make(_tmp("verifier-down"))

    def down(state, call):
        raise TimeoutError("no answer")

    h.verifier = down
    reply = h.handle("verifier-down", {"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 120.0},
                                       "evidence": ["O-1001"], "observed_at": at(2), "amount_usd": 120.0})
    assert reply["outcome"] == "held"
    assert reply["contract_ref"] == "actor/v1.1#escalation.on_verifier_timeout"
    assert h.rail.invocations() == []


def test_verified_refund_executes_exactly_once():
    h = make(_tmp("verified"))
    reply = h.handle("ok", {"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 120.0},
                            "evidence": ["O-1001"], "observed_at": at(2), "amount_usd": 120.0})
    assert reply["outcome"] == "executed"
    assert [i["tool"] for i in h.rail.invocations()] == ["refunds.propose"]
    assert any(e["event"] == "verdict" and e["detail"]["verdict"] == "confirm" for e in h.events)


def test_end_to_end_with_agent_in_a_separate_process():
    r = subprocess.run([sys.executable, str(ROOT / "examples" / "enforcement" / "run.py")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    s = json.loads((ROOT / "examples" / "enforcement" / "out" / "summary.json").read_text())
    assert s["payments_authorize_invocations"] == {"enforce": 0, "advisory": 1}
    assert s["scenario_failures"] == 0


def test_unsafe_control_cannot_start_by_accident():
    import pytest
    tmp = _tmp("guard")
    with pytest.raises(ValueError):
        Harness(ACTOR, copy.deepcopy(STATE), Rail(tmp / "l.jsonl", copy.deepcopy(STATE)), NOW, ADVISORY, "x")
    with pytest.raises(ValueError):
        Harness(ACTOR, copy.deepcopy(STATE), Rail(tmp / "l.jsonl", copy.deepcopy(STATE)), NOW, "permissive", "x")
