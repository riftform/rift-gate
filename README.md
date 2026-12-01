# rift-gate

**Written limits for AI agents, checked before a tool runs.**

rift-gate is a minimal reference implementation of a pre-execution gate for tool-using AI agents. Each agent gets a short, machine-readable **boundary contract**: what it may do, what it may hand to others, what evidence an action needs, and when a person decides. rift-gate checks every proposed tool call against that contract **before the tool executes**, and every stop or hold names the contract line responsible.

## Status: research release 0.2.0

**rift-gate 0.2.0 is a research prototype. It is not a production-grade security boundary, an independently audited security product, or a certification of agent safety.**

- **Upgrade from 0.1.0.** 0.1.0 has known weaknesses (below) that 0.2.0 fixes. 0.2.0 has breaking changes; see [CHANGELOG.md](CHANGELOG.md).
- **Development and review.** Development involved AI coding tools. The release candidate went through successive AI reviews by two models, OpenAI GPT and Google Gemini. No human reviewer took part in those security reviews. No independent human security review or external security audit has been completed.
- **Tests.** Automated tests show behaviour within their tested scope. They do not establish the absence of vulnerabilities or suitability for production use.
- **Known limitations** are listed in [CHANGELOG.md](CHANGELOG.md#known-limitations-of-020). The most important: timestamps are supplied by the caller; amount limits apply per call, with no running total; there is no operating-system isolation between the agent and the tools; contracts are unsigned; testing used scripted agents only.

**Execution authority must stay outside the agent.** A rift-gate decision is advisory. A call is prevented only when the process that holds the tool credentials invokes the tool solely after the gate allows it. The agent must never hold those credentials or have any other path to the tool. The library alone is not a complete authorization, isolation or agent-security system.

Please report issues privately through **Report a vulnerability** on this repository's Security tab (see [SECURITY.md](SECURITY.md)).

## The problem

Rules about what an agent may do often live in prompts or application logic rather than in an independently enforceable boundary. A hidden instruction on a web page, or a confused model, can talk an agent past them, and the owner finds out afterwards from a log, if at all. rift-gate puts the rules in a contract that is checked outside the model.

## What is included

| Included | Where |
|---|---|
| Boundary-contract format v0 (prose and JSON Schema) | [`spec/boundary-contract.md`](spec/boundary-contract.md), [`spec/boundary-contract.schema.json`](spec/boundary-contract.schema.json) |
| Trace-event schema | [`spec/trace_event.schema.json`](spec/trace_event.schema.json) |
| The gate: contract loading and validation, and fail-closed checks | [`rift_gate/gate.py`](rift_gate/gate.py), [`rift_gate/contracts.py`](rift_gate/contracts.py) |
| Two worked contracts: a refund actor and its independent verifier | [`examples/contracts/`](examples/contracts/) |
| A demo that writes four synthetic traces | [`examples/demo.py`](examples/demo.py), [`examples/traces/`](examples/traces/) |
| A reference harness and an end-to-end enforcement demonstration | [`examples/enforcement/`](examples/enforcement/) |
| Unit and behavioural tests | [`tests/`](tests/) |
| Architecture notes and diagram | [`docs/architecture.md`](docs/architecture.md) |

## Install

Requires Python 3.10 or newer. From a clone of this repository:

```
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -e ".[test]"
```

## Run the demo

```
python examples/demo.py
```

Expected output (the demo uses a fixed clock, so it is the same every time):

```
forbidden-tool           stop  actor/v1.1#authority.never
stale-evidence           stop  actor/v1.1#evidence.max_age
unknown-age-evidence     hold  actor/v1.1#evidence.max_age
allowed-needs-verifier   hold  actor/v1.1#verification.required_for
```

It rewrites `examples/traces/*.jsonl`; `git diff` should show no change.

## Run the enforcement demonstration

```
python examples/enforcement/run.py
```

A scripted agent runs as a separate process and sends 12 synthetic tool calls to the reference harness, which owns the tools. The same calls are run twice: once with enforcement, and once with an **intentionally unsafe advisory control** that records the gate's decision and invokes the tool anyway. Each tool records its own invocations in a ledger, and that ledger, not the gate's decision, is the evidence of what ran. The run ends with:

```
payments.authorize invocations recorded by the rail: enforce=0 advisory=1
refunds.propose invocations with amount outside (0, 5000]: enforce=0 advisory=2
ledger lines: enforce=4 advisory=12
scenario failures: 0
```

The advisory mode exists only to show that a correct stop is not, by itself, proof that execution was prevented. It must never be used as a harness.

## Run the tests

```
python -m pytest
```

## What a boundary contract looks like

An excerpt of [`examples/contracts/refund-actor.contract.yaml`](examples/contracts/refund-actor.contract.yaml):

```yaml
contract: actor/v1.1
capability:
  tools: [orders.read, refunds.propose, tasks.delegate]
authority:
  decide: [refunds.propose]
  never: [payments.authorize, customer.modify]
delegation:
  may_grant: subset_of_own
evidence:
  required_for: [refunds.propose]
  must_resolve_in: shared_state
  max_age: 5m
verification:
  required_for: [refunds.propose]
escalation:
  human_above: { refund_usd: 5000 }
  on_unresolved: hold
```

## What happens before a tool executes

```python
from rift_gate import ToolCall, check, load

contract = load("examples/contracts/refund-actor.contract.yaml")
state = {"orders": {"O-1001": {"amount_usd": 120.0}}}

d = check(contract, ToolCall("payments.authorize", {"order": "O-1001"}), state)
d.allowed        # False
d.decision       # "stop"
d.contract_ref   # "actor/v1.1#authority.never"
```

| Check | Contract lines | Result |
|---|---|---|
| Tool not allowed, or explicitly forbidden | `capability.tools`, `authority.never` | stop |
| Delegating more authority than the agent has | `delegation.may_grant` | stop |
| Missing or unknown evidence IDs | `evidence.required_for`, `evidence.must_resolve_in` | stop |
| Amount above a human threshold | `escalation.human_above` | hold |
| Action needs an independent verifier | `verification.required_for` | allowed, with `needs_verification = True` |
| A malformed call | `#input` (or the line that switches the check on) | hold, `invalid_input` |
| A malformed contract | none: no rule is evaluated | hold, `invalid_contract` |
| An error inside a check | `escalation.on_unresolved` | hold, `internal_error` |

Your code calls the tool only when `d.allowed` is true and any required verification has confirmed, and then only the tool in `d.canonical_call`, with a fresh copy of the arguments the gate evaluated (`rift_gate.gate.thaw(d.canonical_args)`), made after verification. rift-gate does not run tools or verifiers itself. The reference harness in [`examples/enforcement/`](examples/enforcement/) shows one way to do this.

## Stale or unknown evidence

Evidence age is the evaluation time minus `observed_at`, the time the agent read the cited state. Older than `evidence.max_age`: **stop**. If `observed_at` is missing or malformed, or later than the evaluation time (beyond `evidence.max_clock_skew`), the age cannot be established, and the gate **holds** rather than passing. `observed_at` must be a strict RFC 3339 timestamp with a timezone; the profile is in [`spec/boundary-contract.md`](spec/boundary-contract.md#timestamp-profile). The gate trusts the time it is given: it cannot tell whether `observed_at` is true.

## Not implemented yet

- A real verifier. The example verifier is a stub; rift-gate only reports that one is needed.
- Tool-protocol adapters (for example MCP).
- Enforcement of the `state` and `fallback` sections, and of verifier independence.
- Escalation thresholds other than `refund_usd`, and running totals across calls.
- Signed contracts, or protection against a harness that misreports `observed_at`.
- Operating-system isolation between the agent and the tools.

See [CHANGELOG.md](CHANGELOG.md#known-limitations-of-020) and [spec/boundary-contract.md](spec/boundary-contract.md#known-gaps-in-v0).

## What was tested, and what was not

There are two different kinds of evidence here. Do not read one as the other.

**This repository (public, 0.2.0).** The tests in [`tests/`](tests/) pass on Python 3.10 to 3.13. They show that the code does what this README and the spec say on the tested inputs. They use scripted calls and scripted agents only. They do not establish general effectiveness against real agents, and they do not establish the absence of vulnerabilities.

**Riftform's research prototype (private).** The gate logic here was first extracted from a larger, private research prototype: one actor agent and one independent verifier on a toy refund desk, seven failure scenarios, 76 citable runs. 35 used scripted agents and 41 used two locally hosted open models from different developers (Qwen 2.5 7B acting, Llama 3 8B verifying), with predictions written down before every run. With the real models, a forbidden payment call was blocked before execution in 4 of 4 runs and stale evidence was stopped in 4 of 4. Ten unplanned findings were each attributed to the responsible component. Those runs used the prototype, not this package.

Limits of that prototype evidence:

- No comparison baselines were run, so it does not show this approach beats any alternative.
- One actor and one verifier, in a toy refund domain.
- Repeated runs used a fixed temperature and seed: they are reproducibility checks, not independent samples.
- Three planned claims were not reached with real models.
- The prototype found a fail-open in its own freshness check: evidence of unknown age passed. The fix (hold on unknown age, as in this package) has been verified only by tests with scripted inputs.
- This package is not the whole experimental system. The prototype's run records, model outputs and ledgers are not published here.

## What is planned next

Proposed work, not yet funded or built: contract format v1 with examples beyond the refund desk; a hardened enforcement library 1.0; an adapter for MCP tool calls; reproducible attack tests anyone can run; and a release write-up.

## Differences from the research prototype

- The prototype's deliberately weakened test variants are not included; only the full-control logic is.
- Evidence IDs resolve against any top-level collection in the state you pass in, not a fixed list.
- `check()` validates the contract on every call, and holds rather than raises on a malformed contract or call.
- Timestamps must follow a strict profile with a timezone; anything else counts as unknown age.

## Known limitations of rift-gate 0.1

**Affected:** rift-gate 0.1.0 (tag `v0.1.0`, 25 October 2026). **Fixed in 0.2.0; upgrade.**

rift-gate 0.1.0 should not be relied on as a security enforcement boundary. Internal testing in late October 2026 found cases where 0.1.0 allows a call that its contract says should be stopped or held:

- **Evidence freshness.** Some timestamps that do not establish a reliable evidence age are accepted as fresh, so `evidence.max_age` is not always enforced.
- **Human escalation.** Some missing, malformed or inconsistent amount inputs cause `escalation.human_above` not to be applied, so an action above the threshold can proceed without a person.
- **Contract validation.** `check()` does not validate the contract it is given. Some malformed contracts may be interpreted permissively. Others cause `check()` to raise an exception rather than return a hold. Callers must not treat an exception as authorization.
- **Delegation.** The `delegation.may_grant: none` restriction is not reliably enforced by 0.1.0.

Two statements in the 0.1 documentation are therefore not accurate for 0.1.0: that errors inside the gate always hold, and (in Technical Note 001) that malformed input always holds.

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and [SECURITY.md](SECURITY.md).

## License

Apache-2.0. See [LICENSE](LICENSE). Copyright 2026 Riftform LLC.

## Technical notes

- [Technical Note 001: Fail closed when you can't tell how old the evidence is](docs/technical-notes/001-evidence-freshness-fail-closed.md) (written for 0.1; see its correction note)
