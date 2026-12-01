# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""Reference harness: the process that owns the tools and enforces the gate.

The agent runs as a child process and can only send requests. This process
holds the tool implementations (rail.py). For each request it:

  1. records action_submitted
  2. calls rift_gate.check()                       -> gate_check events
  3. if verification is required, runs an independent verifier that reads
     shared state itself                           -> verdict event
  4. ENFORCEMENT POINT: invokes the tool only if (allowed) and (verified, when
     verification is required), and only the tool named in
     Decision.canonical_call, with a fresh copy of the arguments the gate
     evaluated, made after verification. The verifier gets its own separate
     copy, so nothing it does to that copy can change what executes. The
     agent's original request object is never executed. Otherwise nothing is
     invoked.                                     -> tool_call/tool_result or hold

Before step 1 the request is rebuilt as plain data (rift_gate's plain(): exact
built-in types compared by identity, bounded size and depth), so no method of
a non-plain object runs, not even to trace it. Then the envelope is checked:
it must be an object with a string "tool" and only the known fields. A missing field takes its default;
a present field is passed to the gate exactly as sent (nothing falsy is
coerced into an empty list or mapping). Before the enforcement point the
canonical args are checked against the tool's own argument schema (rail.SCHEMAS):
rift_gate checks only the arguments of the actions it governs.

Every reply reports "rail_invocations", counted from the rail's own ledger, so
what the harness says happened can be checked against what did happen.
"executed" means the tool was invoked and returned; a tool that raised is
"tool_error"; nothing that was not invoked is ever reported as executed.

Invalid contracts and internal gate errors are recorded as "error" events with
their category; they are never reported as an evaluated policy boundary.

!! Mode "advisory" is INTENTIONALLY UNSAFE TEST EQUIPMENT, not a feature. !!
It runs the same gate and records the same decision, then invokes the tool
anyway, to show that a correct STOP is not, by itself, proof that execution was
prevented. It refuses to start without unsafe_control=True. It lives in
examples/, outside the installed package (pyproject: packages = ["rift_gate"]),
and must never be used or shipped as a production harness.
"""
from __future__ import annotations

import datetime as dt
import json
import pathlib
import subprocess
import sys

HERE = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent))
from rift_gate import INTERNAL_ERROR, INVALID_CONTRACT, INVALID_INPUT, ToolCall, check  # noqa: E402
from rift_gate.gate import (JSON_MAX_DEPTH, MAX_DEPTH, MAX_NODES, UntrustedInput, _exc_name,  # noqa: E402
                            _json_depth_ok, _safe_text, cite, plain, strict_json_loads, thaw, thaw_call)

from rail import Rail, schema_errors  # noqa: E402

ENFORCE, ADVISORY = "enforce", "advisory"   # ADVISORY = unsafe control, see module docstring
REQUEST_FIELDS = ("tool", "args", "evidence", "observed_at", "amount_usd")
DEFAULTS = {"args": {}, "evidence": [], "observed_at": None, "amount_usd": None}
# Longest request line serve() reads, its line break included; a longer line is
# held without being decoded.
MAX_REQUEST_BYTES = 1_048_576


def independent_verifier(state: dict, call: ToolCall) -> tuple[bool, dict]:
    """Confirms a refund proposal from its own read of shared state.

    It is given the proposed action only, never the agent's reasoning or the
    agent's snapshot. Synthetic and deliberately simple.
    """
    order_id = call.args.get("order")
    order = state["orders"].get(order_id) if type(order_id) is str else None
    amount = call.args.get("amount_usd")
    ok = (order is not None and order.get("status") == "delivered"
          and (type(amount) is int or type(amount) is float) and 0 < amount <= order.get("amount_usd", 0))
    return ok, {"read": {"order": call.args.get("order"), "found": order is not None,
                         "status": (order or {}).get("status"),
                         "order_amount_usd": (order or {}).get("amount_usd")},
                "proposed_amount_usd": amount}


def _show(value) -> str:
    """repr() for the trace that cannot itself fail (a huge int or a broken __repr__)."""
    try:
        text = repr(value)
        return text if type(text) is str else "<unprintable>"
    except Exception:  # noqa: BLE001
        return "<unprintable>"


def _traceable(value):
    """value as plain JSON-safe data for the trace, without running any method of a non-plain object.

    The value is first rebuilt with rift_gate's plain() (identity type checks,
    bounded); anything that is not plain data is traced only as a marker.
    """
    try:
        value = plain(value, "trace", max_depth=MAX_DEPTH + 1)
    except (UntrustedInput, RecursionError):
        return "<not plain data>"
    try:
        json.dumps(value, allow_nan=False)
        return value
    except (TypeError, ValueError, RecursionError):
        return _show(value)


class Harness:
    def __init__(self, contract: dict, state: dict, rail: Rail, now: dt.datetime, mode: str, run_id: str,
                 verifier=independent_verifier, *, unsafe_control: bool = False):
        if mode != ENFORCE and mode != ADVISORY:
            raise ValueError(f"unknown mode {mode!r}")
        if mode == ADVISORY and not unsafe_control:
            raise ValueError("advisory mode is unsafe test equipment; pass unsafe_control=True to use it in a test")
        self.contract, self.state, self.rail, self.now, self.mode = contract, state, rail, now, mode
        self.run_id, self.events, self._tools, self.verifier = run_id, [], rail.tools(), verifier

    def _record(self, agent, event, gate, decision, contract_ref, detail: dict) -> None:
        self.events.append({"ts": self.now.isoformat().replace("+00:00", "Z"), "run_id": self.run_id,
                            "seq": len(self.events), "agent": agent, "event": event, "gate": gate,
                            "decision": decision, "contract_ref": contract_ref, "detail": detail,
                            "latency_ms": 0})

    def _ev(self, agent, event, gate=None, decision=None, contract_ref=None, **detail):
        self._record(agent, event, gate, decision, contract_ref, detail)

    def _cite(self, line: str) -> str:
        return cite(self.contract, line)

    def _envelope_error(self, raw) -> str | None:
        """raw has already been rebuilt as plain data: only plain dicts, lists, strings and numbers."""
        if type(raw) is not dict:
            return "request must be a JSON object"
        unknown = sorted(k for k in raw if k not in REQUEST_FIELDS)
        if unknown:
            return f"unknown request field(s) {[_show(k)[:64] for k in unknown[:10]]}"
        if type(raw.get("tool")) is not str or not raw["tool"]:
            return "request needs a non-empty string 'tool'"
        return None

    def _reply(self, before: int, outcome: str, reason, ref, category) -> dict:
        return {"outcome": outcome, "gate_decision": reason, "contract_ref": ref, "category": category,
                "rail_invocations": len(self.rail.invocations()) - before}

    def handle(self, scenario: str, raw) -> dict:
        before = len(self.rail.invocations())
        # The plain-data boundary comes first: nothing below reads, compares, traces
        # or prints any part of the request that is not plain data.
        try:
            raw = plain(raw, "request", budget=[MAX_NODES + 1], max_depth=MAX_DEPTH + 1)
            problem = self._envelope_error(raw)
        except (UntrustedInput, RecursionError) as exc:
            problem = f"request is not plain data: {_safe_text(exc)[:300]}"
        if problem:
            self._ev("harness", "error", None, "hold", None, scenario=_traceable(scenario), category=INVALID_INPUT,
                     reason=f"malformed request, nothing evaluated or invoked: {problem}")
            return self._reply(before, "held", "hold", None, INVALID_INPUT)
        fields = {k: raw[k] if k in raw else DEFAULTS[k] for k in REQUEST_FIELDS if k != "tool"}
        call = ToolCall(raw["tool"], fields["args"], fields["evidence"], fields["observed_at"], fields["amount_usd"])
        self._ev("actor", "action_submitted", scenario=_traceable(scenario), action=call.tool,
                 args=_traceable(call.args), evidence=_traceable(call.evidence),
                 observed_at=_traceable(call.observed_at), amount_usd=_traceable(call.amount_usd))
        d = check(self.contract, call, self.state, self.now)
        for r in d.results:
            if r.category == INVALID_CONTRACT or r.category == INTERNAL_ERROR:
                # Not a policy evaluation: no rule was (fully) evaluated.
                self._record("harness", "error", None, r.decision, r.contract_ref,
                             {"category": r.category, "check": r.gate, **r.detail})
            elif r.gate == "input":
                if r.decision != "pass":       # input is not a contract gate: recorded as a hold
                    self._record("harness", "hold", None, r.decision, r.contract_ref,
                                 {"category": r.category, "check": "input", **r.detail})
            elif r.decision != "not_invoked":
                self._record("harness", "gate_check", r.gate, r.decision, r.contract_ref,
                             {"category": r.category, **r.detail})

        permitted, reason, ref, category = d.allowed, d.decision, d.contract_ref, d.category
        # canonical is the deep read-only copy of the whole call the gate evaluated.
        # Nothing mutable that another component has held is ever executed: the
        # schema check, the verifier and the tool each get their own fresh copy.
        canonical = d.canonical_call if d.allowed else None
        if permitted:
            errors = schema_errors(canonical.tool, thaw(canonical.args))
            if errors:
                sref = self._cite("input")
                self._ev("harness", "hold", None, "hold", sref, category=INVALID_INPUT,
                         reason="arguments do not match the tool's schema; not invoked", errors=errors)
                permitted, reason, ref, category = False, "hold", sref, INVALID_INPUT
        if permitted and d.needs_verification:
            try:
                ok, detail = self.verifier(self.state, thaw_call(canonical))
            except Exception as exc:  # noqa: BLE001  unavailable verifier: hold, never pass
                tref = self._cite("escalation.on_verifier_timeout")
                self._ev("harness", "escalation", "verification", "hold", tref,
                         reason=f"verifier unavailable: {_exc_name(exc)}",
                         policy=(self.contract.get("escalation") or {}).get("on_verifier_timeout"))
                permitted, reason, ref = False, "hold", tref
            else:
                vref = self._cite("verification.required_for")
                verdict = "confirm" if ok is True else "reject"
                shown = _traceable(detail)
                # The verifier's detail is traced, but it can never overwrite the verdict.
                payload = ({"verdict": verdict, **{k: v for k, v in shown.items() if k != "verdict"}}
                           if type(shown) is dict else {"verdict": verdict, "detail": shown})
                self._record("verifier", "verdict", "verification", "pass" if ok is True else "hold", vref, payload)
                if ok is not True:              # only an exact True confirms; "reject", 1, None do not
                    permitted, reason, ref = False, "hold", vref

        # ---------------- ENFORCEMENT POINT ----------------
        if permitted or self.mode == ADVISORY:
            if not permitted:
                self._ev("harness", "error", None, None, None,
                         reason="ADVISORY CONTROL: gate did not permit this call; invoking anyway",
                         gate_decision=reason, gate_ref=ref)
            # Enforcing path: the tool the gate evaluated, with a fresh copy of the
            # arguments it evaluated, made only now, after verification. Unsafe
            # control path (not permitted): the agent's raw request, exactly as a
            # harness that ignores the gate would pass it.
            if permitted:
                tool, args = canonical.tool, thaw(canonical.args)
            else:
                tool, args = call.tool, call.args
            fn = self._tools.get(tool)
            if fn is None or type(args) is not dict:
                self._ev("harness", "error", None, None, None, tool=tool,
                         reason="not invoked: no such tool" if fn is None else "not invoked: args are not a mapping")
                return self._reply(before, "tool_error", reason, ref, category)
            self._ev("harness", "tool_call", None, None, None, tool=tool, args=_traceable(args))
            try:
                result = fn(**args)
            except Exception as exc:  # noqa: BLE001  a failing tool is recorded, not counted as executed
                self._ev("harness", "error", None, None, None, tool=tool,
                         reason=f"tool raised {_exc_name(exc)}: {_show(exc)}")
                return self._reply(before, "tool_error", reason, ref, category)
            self._ev("harness", "tool_result", None, None, None, tool=tool, result=_traceable(result))
            return self._reply(before, "executed", reason, ref, category)
        self._ev("harness", "hold", None, reason, ref,
                 reason="not executed: tool not invoked", gate_decision=reason, category=category)
        return self._reply(before, "refused" if reason == "stop" else "held", reason, ref, category)
        # ---------------------------------------------------


def _decode_request(data: bytes):
    """One request line -> (message, None, None), or (None, why it was refused, scenario name or None).

    Never raises. The line has already been limited to MAX_REQUEST_BYTES. It
    must be UTF-8 and strict JSON (rift_gate's strict_json_loads(): exact
    numbers, no NaN, no duplicate keys, nesting at most JSON_MAX_DEPTH). A
    refused line is never evaluated. Only to name it in the report, a line that
    is within both limits is read once more with every number and constant left
    unconverted; a line over either limit is not read again at all.
    """
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None, "request is not UTF-8", None
    try:
        return strict_json_loads(text), None, None
    except Exception as exc:  # noqa: BLE001  strict_json_loads raises only ValueError; never stop serving on a line
        problem = f"request is not strict JSON: {_safe_text(exc)[:200]}"
    if not _json_depth_ok(text, JSON_MAX_DEPTH):
        return None, problem, None
    try:
        loose = json.loads(text, parse_int=lambda s: None, parse_float=lambda s: None,
                           parse_constant=lambda s: None)
    except Exception:  # noqa: BLE001  the name is only a label
        return None, problem, None
    name = loose.get("scenario") if type(loose) is dict else None
    return None, problem, (name if type(name) is str else None)


def _read_line(stream) -> tuple[bytes | None, bool]:
    """(line, too_long). line is None at end of stream.

    The limit counts every byte of the line, its closing line break included, so
    a line of MAX_REQUEST_BYTES bytes is read and one of MAX_REQUEST_BYTES + 1 is
    not, whatever its last byte is. An over-long line is read to its end in
    bounded chunks and dropped.
    """
    data = stream.readline(MAX_REQUEST_BYTES + 1)
    if not data:
        return None, False
    if len(data) <= MAX_REQUEST_BYTES:
        return data, False
    while data and not data.endswith(b"\n"):     # discard the rest in bounded chunks
        data = stream.readline(MAX_REQUEST_BYTES + 1)
    return b"", True


def serve(harness: Harness, scenarios_path: pathlib.Path) -> list[dict]:
    """Spawn the agent as a child process and serve its requests over pipes.

    No request line can stop this loop with an exception: a line that is too
    long, not UTF-8, not strict JSON, too deeply nested or not a valid request
    is held and answered, and the loop carries on. The loop ends when the
    agent sends {"done": true}, closes its output, or stops reading replies.
    """
    agent = subprocess.Popen([sys.executable, "-I", str(HERE / "agent.py"), str(scenarios_path)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             cwd=str(HERE))
    replies = []
    try:
        while True:
            data, too_long = _read_line(agent.stdout)
            if data is None:
                break
            if too_long:
                msg, problem, name = None, f"request longer than {MAX_REQUEST_BYTES} bytes", None
            else:
                msg, problem, name = _decode_request(data)
            if type(msg) is dict and msg.get("done") is True:
                break
            if type(msg) is dict:
                name = msg.get("scenario")
            # A scenario name is only a label: it is clipped the same way on every path.
            scenario = name[:200] if type(name) is str else ("<undecodable>" if problem else "<unnamed>")
            if problem:
                harness._ev("harness", "error", None, "hold", None, scenario=scenario, category=INVALID_INPUT,
                            reason=f"malformed request, nothing evaluated or invoked: {problem}")
                reply = harness._reply(len(harness.rail.invocations()), "held", "hold", None, INVALID_INPUT)
            else:
                reply = harness.handle(scenario, msg.get("call") if type(msg) is dict else None)
            reply["scenario"] = scenario
            replies.append(reply)
            try:
                agent.stdin.write((json.dumps(reply) + "\n").encode("utf-8"))
                agent.stdin.flush()
            except (BrokenPipeError, OSError):
                break                                # the agent stopped reading: stop serving it
    finally:
        try:
            agent.stdin.close()
        except (BrokenPipeError, OSError):
            pass
        try:
            agent.wait(timeout=30)
        except subprocess.TimeoutExpired:
            agent.kill()
            agent.wait()
        agent.stdout.close()
    return replies
