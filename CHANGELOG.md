# Changelog

## 0.2.0 (unreleased)

rift-gate 0.2.0 is a research prototype. It is not a production-grade security boundary, an independently audited security product, or a certification of agent safety. Users of 0.1.0 should upgrade: 0.1.0 has known weaknesses that this release fixes. This release has breaking changes (below).

Development involved AI coding tools. The release candidate went through successive AI reviews by two models, OpenAI GPT and Google Gemini. No human reviewer took part in those security reviews, and no independent human security review or external security audit has been completed. Tests show behaviour within their tested scope; they do not establish the absence of vulnerabilities.

### Fixed

- **Evidence freshness.** Timestamps that do not establish a reliable age, including times later than the evaluation time, are held instead of accepted as fresh. `observed_at` must be a strict RFC 3339 timestamp with a timezone, every field range-checked, offsets included. Freshness is compared exactly, in whole microseconds.
- **Human escalation.** The amount the tool will receive (`args.amount_usd`) is the only authoritative amount. Missing, malformed or inconsistent amounts are held, so an action above `escalation.human_above` cannot proceed without a person. Comparison is exact decimal arithmetic and does not depend on the caller's decimal context. `args.order` must be a non-empty string.
- **Contract validation.** `check()` validates the contract on every call. A malformed contract is held as `invalid_contract` and names the offending field; no rule is evaluated.
- **Closed contracts.** An unknown or misspelled section or field is rejected instead of ignored, so a typo cannot switch a control off. An explicit `null` is rejected instead of being read as "no rules". Every field is type-checked against the schema. `evidence.required_for` and `verification.required_for` may name only tools in `capability.tools`, and a control that would apply to no action is rejected.
- **Plain YAML only.** `load()` rejects duplicate keys, tags other than plain data, anchors, aliases and merge keys. Numbers must be written as in JSON (no `010`, `0x1388`, `1_000`, `1:30` or `+5000`), and a decimal that would not survive a float round trip unchanged is rejected rather than rounded. Booleans are `true` or `false`; null is `null`, `~` or nothing. Every reason a contract's content is refused is a `ContractError`; only a file that cannot be read raises `OSError`.
- **Delegation.** A missing `delegation.may_grant` means `none`, and `none` stops delegation. A grant may include only actions in `authority.decide` that are not also in `authority.never`. `tasks.delegate` accepts only `grant` (a non-empty list of action names), `to` and `task`.
- **Amount-governed tools need a limit.** A contract that enables `refunds.propose` (listed in `capability.tools`, not in `authority.never`) must give `escalation.human_above.refund_usd`, or it is rejected.
- **Input trust boundary.** `check()` rebuilds the contract and the whole call from exact built-in types, compared by identity, before evaluating anything. A subclass or any other object is held without any of its methods running. Size and depth are bounded: 10,000 values for the whole call and 32 levels of nesting. Every field of the call is type-checked, including fields no control in the contract uses.
- **Attribution.** A decision made by a built-in default cites `#default.<field>`, and a malformed call cites `#input`, instead of a contract line that is not there.
- **Fail closed.** An invalid evaluation time, or any exception inside a check, is held as `internal_error`, never passed.

### Added

- A reference harness and an end-to-end enforcement demonstration (`examples/enforcement/`): the agent runs as a separate process, the tools record their own invocations in a ledger, and the same scenarios are run with enforcement and with an intentionally unsafe advisory control. The harness executes only the tool in `Decision.canonical_call`, with a fresh copy of the evaluated arguments made after verification; the verifier gets its own copy and confirms only on an exact `True`; every other tool's arguments are checked against its own schema before invocation; malformed requests are held and answered, never evaluated. The harness reads at most 1 MiB (1,048,576 bytes) per request line, including its line break; a longer line is held without being decoded.
- `Decision.category`, `Decision.canonical_args`, `Decision.canonical_call` and `GateResult.category`, all with defaults; the category constants `POLICY`, `INVALID_INPUT`, `INVALID_CONTRACT` and `INTERNAL_ERROR`.
- `rift_gate.gate.plain()`, `thaw()`, `thaw_call()` and `strict_json_loads()` for harnesses. `strict_json_loads()` keeps integers exactly and refuses decimals that would not survive a float round trip, `NaN`, `Infinity`, duplicate keys, nesting deeper than 64 levels and integers longer than 4,300 digits; every failure is a `ValueError`.
- `evidence.max_clock_skew` (default `0s`).

### Breaking changes and migration from 0.1.0

Every incompatibility fails closed: the call or contract is held or rejected, never converted into an allowed call.

| Change | 0.1.0 behaviour | 0.2.0 behaviour | Migration |
|---|---|---|---|
| Authoritative refund amount | Amount read only from `ToolCall.amount_usd`; a refund without it was not checked against the limit | Amount read from `args["amount_usd"]`; held (`invalid_input`) if missing | Put the amount in `args["amount_usd"]`. If you also declare `ToolCall.amount_usd`, it must be equal |
| Strict amounts | NaN, infinities and other values compared as given | Held unless a JSON number > 0 with at most 2 decimals | Send a JSON number > 0 with at most 2 decimals |
| Refund arguments | Not checked | Only `order` (non-empty string) and `amount_usd` | Send only those two |
| Timestamps | Whatever `datetime.fromisoformat()` accepted on the running Python; times later than now passed as fresh | Strict RFC 3339 with a timezone; later than now (beyond `evidence.max_clock_skew`) is held | Send RFC 3339 timestamps. Use `evidence.max_clock_skew` for clock tolerance |
| Contract validation in `check()` | Not run; malformed contracts read leniently, or raised inside a check | Held (`invalid_contract`, field named) | Fix the named field. `on_unresolved` must be `hold`; thresholds must be finite and > 0; only `refund_usd` is supported |
| Unknown, misspelled or `null` contract fields | Ignored, or treated as absent | Rejected | Correct or remove the field the error names |
| Field types and enums | Mostly unchecked | Checked against the schema | Use the schema's types and values |
| Control names a tool not in `capability.tools` | Control silently never applied | Rejected | Correct the action name, or add the tool |
| Control that applies to no action | Accepted and inert | Rejected | List the actions in `required_for`, or remove the control |
| Refunds enabled without `human_above.refund_usd` | No amount limit | Contract rejected | Add `escalation.human_above.refund_usd`, or list `refunds.propose` under `authority.never` |
| Durations | Spaces, upper-case units and a trailing newline accepted; no maximum | Only `30s`, `5m`, `2h` forms, at most 100 years | Write durations as in the schema |
| YAML features | Duplicate keys (last value won), tags, anchors, aliases and merge keys accepted | Rejected | Write plain YAML, one value per key |
| YAML numbers, booleans and nulls | YAML 1.1 rules: `010` read as 8, `0x1388` as 5000, `yes`/`no`/`on`/`off` as booleans; inexact decimals rounded | Rejected | Write numbers as in JSON (`5000`, `4999.99`), `true`/`false`, `null`; quote text |
| Contract files that are not UTF-8 or not YAML | `UnicodeDecodeError` or `yaml.YAMLError` from `load()` | `ContractError` | Catch `ContractError`; `OSError` still means the file could not be read |
| Delegation default | `may_grant` was not read; any grant within `authority.decide` passed | Missing `may_grant` means `none`, so delegation stops | Declare `delegation.may_grant: subset_of_own` explicitly |
| Delegating an action in both `decide` and `never` | Allowed | Stopped | Remove the contradiction from the contract |
| `tasks.delegate` arguments | Only `grant` read; other arguments ignored | Anything but `grant`, `to`, `task` is held; `grant` must be a non-empty list | Pass only those three |
| Non-plain Python values in a call or contract | Evaluated through their own methods | Held (`invalid_input` or `invalid_contract`) | Pass plain `dict`, `list`, `str`, `int`, `float`, `bool`, `None`, in a `ToolCall` |
| Very large calls | No limit | 10,000 values and 32 levels for the whole call | Split very large calls |
| `contract_ref` for defaults and malformed calls | Cited a field that might be absent | `#default.<field>` or `#input` | Match on these forms in trace consumers |
| Execution arguments | The harness passed the agent's arguments | The harness must execute the tool in `Decision.canonical_call` with `Decision.canonical_args` | Execute `thaw(d.canonical_args)`, made after verification; give the verifier `thaw_call(d.canonical_call)` |

### Known limitations of 0.2.0

These define the current research boundary. They are not capabilities of 0.2.0.

1. **Contract semantics.** The gate enforces the contract as written. It does not establish that the contract is safe, appropriate or complete: a control the contract leaves out, such as `evidence.max_age`, is not applied, and a limit set very high is applied as written.
2. **Timestamp trust.** `observed_at` is supplied by the agent or the harness and is not authenticated. Shared state and the evaluation clock are supplied by the caller and trusted.
3. **Cumulative limits.** Amount limits apply to each call only. There is no running total across calls, orders or agent IDs.
4. **Process isolation.** There is no operating-system isolation between the agent and the harness that holds the tools. In the reference harness the agent is a separate process of the same user; any program with the same permissions can call the tools directly, without going through the gate.
5. **Evidence verification.** Evidence is checked for existence in shared state, not for relevance to the action, and is not attested.
6. **Evidence-to-action binding.** A refund's `order` is not bound to the evidence cited for it; a nonexistent order is caught only by the verifier.
7. **State enforcement.** `state.read` and `state.write` are declared but not enforced.
8. **Decision lifecycle.** A decision has no lifetime and is not bound to the contract it was made under.
9. **Example verifier.** The verifier in the examples is a stub, not an independent verification mechanism, so `allowed` means "proceed to verification".
10. **Argument-validation scope.** `rift_gate` checks the arguments only of `refunds.propose` and `tasks.delegate`; the harness must check every other tool's arguments.
11. **Amount-limit scope.** Amount governance covers `refunds.propose` only.
12. **Argument protection.** `Decision.canonical_args` and `Decision.canonical_call` are deeply read-only, but that protects them from the agent, not from code the host runs in the same process (a verifier, tool or plugin can reach any object by introspection).
13. **Evaluation scope.** Testing used scripted agents only. Effectiveness against live model-driven agents has not been established.
14. **Contract integrity.** Contracts are unsigned, and a contract's id does not identify or authenticate its content.
