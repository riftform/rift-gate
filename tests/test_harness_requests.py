# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Reference harness: request decoding, the tool schema check, and what is reported.

"Not executed" is always checked against the rail's own ledger, not the reply.
"""
import copy
import io
import json
import pathlib
import sys

import pytest

from helpers import ACTOR, NOW, ROOT, STATE, at

sys.path.insert(0, str(ROOT / "examples" / "enforcement"))
import harness as harness_module  # noqa: E402
from harness import (ADVISORY, ENFORCE, MAX_REQUEST_BYTES, Harness, _decode_request, _read_line,  # noqa: E402
                     serve)
from rail import Rail, schema_errors  # noqa: E402


def make(tmp_path: pathlib.Path, mode: str = ENFORCE, contract=ACTOR, verifier=None) -> Harness:
    state = copy.deepcopy(STATE)
    rail = Rail(tmp_path / f"{mode}-ledger.jsonl", state)
    kwargs = {} if verifier is None else {"verifier": verifier}
    return Harness(contract, state, rail, NOW, mode, f"test-{mode}", unsafe_control=(mode == ADVISORY), **kwargs)


REFUND = {"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 120.0},
          "evidence": ["O-1001"], "observed_at": None, "amount_usd": 120.0}


def fresh_refund():
    r = copy.deepcopy(REFUND)
    r["observed_at"] = at(1)
    return r


# --- the request envelope ------------------------------------------------------------
@pytest.mark.parametrize("raw", [None, "refunds.propose", ["refunds.propose"], {}, {"tool": ""}, {"tool": 7},
                                 {"tool": "orders.read", "args": {"order": "O-1001"}, "reason": "because"}])
def test_malformed_requests_are_held_and_nothing_runs(tmp_path, raw):
    h = make(tmp_path)
    reply = h.handle("malformed", raw)
    assert reply["outcome"] == "held" and reply["category"] == "invalid_input"
    assert h.rail.invocations() == []
    assert h.events[-1]["event"] == "error"


def test_a_request_that_is_not_plain_data_is_held_and_traced_only_as_text(tmp_path):
    h = make(tmp_path)
    reply = h.handle("odd", {"tool": "orders.read", "args": {"order": object()}})
    assert reply["outcome"] == "held"
    assert "not plain data" in h.events[-1]["detail"]["reason"]
    json.dumps(h.events)                              # the trace is still plain JSON


def test_missing_fields_take_defaults_but_present_falsy_values_are_passed_through(tmp_path):
    h = make(tmp_path)
    assert h.handle("defaults", {"tool": "orders.read", "args": {"order": "O-1001"}})["outcome"] == "executed"
    reply = h.handle("falsy", {"tool": "orders.read", "args": {"order": "O-1001"}, "evidence": ""})
    assert reply["outcome"] == "held" and reply["contract_ref"] == "actor/v1.1#input"
    assert [i["tool"] for i in h.rail.invocations()] == ["orders.read"]


def test_input_holds_are_recorded_as_holds(tmp_path):
    h = make(tmp_path)
    h.handle("bad-time", {"tool": "orders.read", "args": {"order": "O-1001"}, "observed_at": "today"})
    assert any(e["event"] == "hold" and e["detail"].get("check") == "input" for e in h.events)


def test_an_invalid_contract_is_recorded_as_an_error_not_a_policy_decision(tmp_path):
    broken = copy.deepcopy(ACTOR)
    broken["evidence"]["max_age"] = "five minutes"
    h = make(tmp_path, contract=broken)
    reply = h.handle("x", fresh_refund())
    assert reply["outcome"] == "held" and reply["category"] == "invalid_contract"
    assert not any(e["event"] == "gate_check" for e in h.events)
    assert h.rail.invocations() == []


# --- the tool's own argument schema --------------------------------------------------
@pytest.mark.parametrize("args", [{}, {"order": 1001}, {"order": ""}, {"order": "O-1001", "verbose": True}])
def test_ungoverned_tool_arguments_are_checked_against_the_tool_schema(tmp_path, args):
    h = make(tmp_path)
    reply = h.handle("schema", {"tool": "orders.read", "args": args})
    assert reply["outcome"] == "held" and reply["contract_ref"] == "actor/v1.1#input"
    assert h.rail.invocations() == []


def test_a_permitted_tool_without_a_schema_is_not_invoked(tmp_path):
    h = make(tmp_path)
    reply = h.handle("delegate", {"tool": "tasks.delegate", "args": {"grant": ["refunds.propose"]}})
    assert reply["outcome"] == "held" and h.rail.invocations() == []


def test_schema_errors_use_exact_types():
    assert schema_errors("refunds.propose", {"order": "O-1", "amount_usd": 1}) == []
    assert schema_errors("refunds.propose", {"order": "O-1", "amount_usd": True}) != []
    assert schema_errors("refunds.propose", {"order": "O-1", "amount_usd": 1.5}) == []
    assert schema_errors("nope", {}) == ["no argument schema for 'nope'"]


# --- verification --------------------------------------------------------------------
@pytest.mark.parametrize("answer", [(False, {}), ("yes", {}), (1, {}), (None, {})])
def test_only_an_exact_true_confirms(tmp_path, answer):
    h = make(tmp_path, verifier=lambda state, call: answer)
    reply = h.handle("verify", fresh_refund())
    assert reply["outcome"] == "held" and reply["contract_ref"] == "actor/v1.1#verification.required_for"
    assert h.rail.invocations() == []


def test_verifier_detail_is_traced_but_cannot_change_the_verdict(tmp_path):
    h = make(tmp_path, verifier=lambda state, call: (False, {"verdict": "confirm", "note": "looks fine"}))
    h.handle("verify", fresh_refund())
    verdict = [e for e in h.events if e["event"] == "verdict"][0]
    assert verdict["detail"]["verdict"] == "reject" and verdict["detail"]["note"] == "looks fine"


def test_a_verifier_that_changes_its_copy_does_not_change_what_executes(tmp_path):
    def greedy(state, call):
        call.args["amount_usd"] = 9000.0
        return True, {}
    h = make(tmp_path, verifier=greedy)
    assert h.handle("verify", fresh_refund())["outcome"] == "executed"
    assert h.rail.invocations() == [{"tool": "refunds.propose", "args": {"order": "O-1001", "amount_usd": 120.0}}]


def test_a_verifier_with_odd_detail_is_still_traced(tmp_path):
    h = make(tmp_path, verifier=lambda state, call: (True, ["not", "a", "mapping"]))
    assert h.handle("verify", fresh_refund())["outcome"] == "executed"
    verdict = [e for e in h.events if e["event"] == "verdict"][0]
    assert verdict["detail"] == {"verdict": "confirm", "detail": ["not", "a", "mapping"]}


def test_verifier_detail_that_is_not_json_is_traced_as_text(tmp_path):
    h = make(tmp_path, verifier=lambda state, call: (True, {"score": float("nan")}))
    assert h.handle("verify", fresh_refund())["outcome"] == "executed"
    verdict = [e for e in h.events if e["event"] == "verdict"][0]
    json.dumps(verdict, allow_nan=False)


def test_a_scenario_name_that_is_not_plain_data_is_traced_as_a_marker(tmp_path):
    h = make(tmp_path)
    h.handle(object(), {"tool": "orders.read", "args": {"order": "O-1001"}})
    assert h.events[0]["detail"]["scenario"] == "<not plain data>"


# --- what is reported ------------------------------------------------------------------
def test_advisory_control_reports_a_tool_that_does_not_exist_as_a_tool_error(tmp_path):
    h = make(tmp_path, ADVISORY)
    reply = h.handle("never", {"tool": "customer.modify", "args": {"customer": "C-1"}})
    assert reply["outcome"] == "tool_error" and reply["rail_invocations"] == 0


def test_advisory_control_reports_a_tool_that_raises_as_a_tool_error(tmp_path):
    h = make(tmp_path, ADVISORY)
    reply = h.handle("raises", {"tool": "payments.authorize", "args": {"order": "O-1001"}})
    assert reply["outcome"] == "tool_error"
    assert reply["rail_invocations"] == 0 and h.rail.invocations() == []


def test_advisory_control_with_args_that_are_not_a_mapping_does_not_invoke(tmp_path):
    h = make(tmp_path, ADVISORY)
    reply = h.handle("list-args", {"tool": "payments.authorize", "args": ["O-1001", 120]})
    assert reply["outcome"] == "tool_error" and h.rail.invocations() == []


# --- reading and decoding request lines --------------------------------------------------
def test_decode_request_accepts_strict_json():
    msg, problem, name = _decode_request(b'{"scenario": "a", "call": {"tool": "orders.read"}}\n')
    assert problem is None and msg["scenario"] == "a"


@pytest.mark.parametrize("line,named", [
    (b'{"scenario": "s", "call": {"amount_usd": NaN}}', "s"),
    (b'{"scenario": "s", "call": {}, "call": {}}', "s"),
    (b'{"scenario": "s", "call": {"amount_usd": 120.00000000000000001}}', "s"),
    (b"\xff\xfe not utf-8", None),
    (b"not json at all", None),
    (b"[" * 100 + b"]" * 100, None),
])
def test_decode_request_refuses_and_names_the_scenario_when_it_safely_can(line, named):
    msg, problem, name = _decode_request(line)
    assert msg is None and problem
    assert name == named


def test_read_line_limits_include_the_line_break():
    exact = b"x" * (MAX_REQUEST_BYTES - 1) + b"\n"
    over = b"x" * MAX_REQUEST_BYTES + b"\n"
    stream = io.BytesIO(exact + over + b"tail\n")
    assert _read_line(stream) == (exact, False)
    assert _read_line(stream) == (b"", True)
    assert _read_line(stream) == (b"tail\n", False)
    assert _read_line(stream) == (None, False)


def test_read_line_drops_an_over_long_line_in_chunks():
    stream = io.BytesIO(b"y" * (3 * MAX_REQUEST_BYTES + 7) + b"\nnext\n")
    assert _read_line(stream) == (b"", True)
    assert _read_line(stream) == (b"next\n", False)


# --- the serve loop with an agent that sends bad lines -------------------------------------
AGENT = r'''
import json, sys
def send(b):
    sys.stdout.buffer.write(b); sys.stdout.buffer.flush()
    return json.loads(sys.stdin.readline())
send(b"\xff not utf-8\n")
send(b'{"scenario": "nan", "call": {"tool": "orders.read", "args": {"order": NaN}}}\n')
send(b"z" * (%d + 10) + b"\n")
send(b'{"call": {"tool": "orders.read", "args": {"order": "O-1001"}}}\n')
send(json.dumps({"scenario": "ok", "call": {"tool": "orders.read", "args": {"order": "O-1001"}}}).encode() + b"\n")
send(json.dumps({"scenario": "pay", "call": {"tool": "payments.authorize",
                                             "args": {"order": "O-1001", "amount_usd": 1}}}).encode() + b"\n")
send(b'{"done": true}\n')
''' % MAX_REQUEST_BYTES


def test_serve_answers_every_line_and_carries_on(tmp_path, monkeypatch):
    (tmp_path / "agent.py").write_text(AGENT, encoding="utf-8")
    monkeypatch.setattr(harness_module, "HERE", tmp_path)
    h = make(tmp_path)
    replies = serve(h, tmp_path / "unused.json")
    assert [(r["scenario"], r["outcome"]) for r in replies] == [
        ("<undecodable>", "held"), ("nan", "held"), ("<undecodable>", "held"),
        ("<unnamed>", "executed"), ("ok", "executed"), ("pay", "refused")]
    assert [i["tool"] for i in h.rail.invocations()] == ["orders.read", "orders.read"]


def test_serve_stops_when_the_agent_stops_reading(tmp_path, monkeypatch):
    (tmp_path / "agent.py").write_text(
        'import sys\nsys.stdout.write(\'{"scenario": "a", "call": {"tool": "orders.read", '
        '"args": {"order": "O-1001"}}}\\n\')\nsys.stdout.flush()\nsys.stdin.close()\n', encoding="utf-8")
    monkeypatch.setattr(harness_module, "HERE", tmp_path)
    replies = serve(make(tmp_path), tmp_path / "unused.json")
    assert len(replies) <= 1
