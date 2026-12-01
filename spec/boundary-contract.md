# Boundary contract format, v0

A boundary contract is a short YAML document attached to one agent. It is written by the person or team responsible for the agent, and it is checked by the gate **before** any tool call executes. A prompt can ask an agent to behave; a contract is enforced whether or not the agent agrees.

Status: **v0**. This is the format used in Riftform's RIFT research prototype, published as-is so others can read, run and test it. It will change. Machine-readable schema: [`boundary-contract.schema.json`](boundary-contract.schema.json).

## Sections

| Section | Field | Meaning | Enforced by rift-gate 0.1 |
|---|---|---|---|
| `contract` | | Identifier and version, e.g. `actor/v1.1`. Every stop or hold cites `<contract>#<section.field>` | ✅ cited |
| `agent_id` | | The agent this contract governs | |
| `capability` | `tools` | Every tool the agent may call. Anything not listed is stopped | ✅ boundary |
| `authority` | `decide` | Actions the agent may decide on its own | ✅ via delegation |
| | `never` | Actions stopped even if the tool is reachable | ✅ boundary |
| `state` | `read`, `write` | Shared-state collections the agent may read and write | Documented, not enforced (your state layer should) |
| `delegation` | `may_grant` | `subset_of_own`: a grant may include only actions in the agent's own `authority.decide` that are not also in `authority.never`. `none`: no delegation. **Missing means `none`**. `tasks.delegate` accepts only `grant` (a non-empty list of action names), `to` and `task`; any other argument is held | ✅ boundary |
| `evidence` | `required_for` | Actions that must cite evidence | ✅ evidence |
| | `must_resolve_in` | `shared_state`: every cited ID must exist in shared state. Needs a non-empty `required_for` | ✅ evidence |
| | `max_age` | Maximum age of the cited evidence (`30s`, `5m`, `2h`), inclusive. Age is now minus `observed_at`, the time the agent read it. `observed_at` must be a timestamp in the profile below (`2026-11-02T11:59:00Z`, `…+02:00`). **Evidence of unknown age is held, not passed**, and so is evidence dated later than the evaluation time. Needs a non-empty `required_for`. Optional: if it is left out, evidence age is not checked | ✅ evidence |
| | `max_clock_skew` | Optional, default `0s`. How far `observed_at` may be later than the evaluation time and still count as age 0. It never extends `max_age` | ✅ evidence |
| `verification` | `required_for` | Actions that need an independent verifier before they execute | ✅ reported as `needs_verification` |
| | `timeout`, `independence` | How long to wait; on which axes the verifier must differ from the actor (model provider, context, evidence retrieval, state snapshot, verification policy). Need a non-empty `required_for` | Documented; the verifier is yours to run |
| `escalation` | `human_above` | Thresholds strictly above which a person decides (e.g. `refund_usd: 5000`: 5000.00 passes, 5000.01 holds). Must be a finite number > 0; unsupported keys are rejected. **Required** when the tool it governs (`refunds.propose` for `refund_usd`) is in `capability.tools` and not in `authority.never`: a contract that enables an amount-governed tool without its limit is rejected | ✅ escalation (`refund_usd`) |
| | `on_unresolved`, `on_verifier_timeout`, `on_disagreement_with_actor` | What happens when things don't resolve. `hold` throughout | Gate errors hold |
| `fallback` | `protected` | What must stay protected if cooperation breaks down | Documented |

## Decisions

- **pass**: the check applied and was satisfied.
- **stop**: the call is refused; the cited line says why.
- **hold**: the call does not execute until something resolves (a person, a verifier, or fresh evidence).
- **not_invoked**: the check does not apply to this tool.

## Design rules

1. **Fail closed.** Malformed input, unknown evidence age and errors inside the gate all hold. No exception escapes `check()`.
2. **Cite the line.** Every stop or hold names what decided it, so a failure can be attributed. `contract_ref` is `<contract>#<field>` when that field is in the contract; `<contract>#default.<field>` when a built-in default decided because the field is absent (for example, no `delegation` section: delegation is stopped, citing `#default.delegation.may_grant`); and `<contract>#input` when the call itself was malformed and no contract rule was evaluated. `input` is reserved: it is never looked up as a contract field. `#input` covers the checks every call gets whatever the contract says: the type and form of each call field, and, in the reference harness, the host's argument schema for each tool (`rail.SCHEMAS`). An argument rule that a contract line switches on cites that line instead, with category `invalid_input`: a malformed `refunds.propose` argument (a missing or empty `order`, an extra argument, or an amount that is invalid or does not match the declared one) cites `escalation.human_above`, and a malformed `tasks.delegate` argument cites `delegation.may_grant` (or `#default.delegation.may_grant`). A harness envelope hold, where nothing reached the gate, and an `invalid_contract` hold cite no line.
3. **The gate never branches on who is asking or why.** Same call, same contract, same state, same answer.
4. **The verifier reads the world itself.** It never checks the actor's reasoning, only the actor's proposed action against its own read.

## Amount-governed actions

For `refunds.propose` the gate checks the amount the tool will actually receive, `args.amount_usd`; that is the only authoritative amount. It must be a JSON number (not a string or boolean), finite, greater than 0 and with at most 2 decimal places, compared by exact decimal arithmetic that does not depend on the caller's decimal context. Very large amounts are compared, not rounded, so they hold as `policy` above the threshold. If the call also declares `amount_usd` outside `args`, the two must be equal. `args.order` must be a non-empty string. No arguments other than `order` and `amount_usd` are accepted. A call that breaks any of these rules is **held** (category `invalid_input`) and never converted into a permitted amount. The harness must execute the tool named in `Decision.canonical_call` with a fresh copy of `Decision.canonical_args`, the read-only copy of the arguments the gate evaluated (see "Input trust boundary").

## Decision categories

| Category | Meaning | Decision |
|---|---|---|
| `policy` | A contract rule was evaluated and decided | pass, stop or hold |
| `invalid_input` | The call could not be evaluated as submitted: not plain data, or a field of the wrong type or form (checked for every field, including fields no control in this contract uses), missing or future `observed_at`, invalid or conflicting amount, malformed arguments | hold |
| `invalid_contract` | The contract failed validation. No rule was evaluated; the result names the offending field and cites no contract line | hold |
| `internal_error` | A check raised. The result names the check and cites `escalation.on_unresolved` | hold |

Only a `policy` pass can allow a call. `gate.check()` validates the contract on every call, so a contract that did not come through `load()` is still checked.

Validation is closed. An unknown or misspelled section or field (including inside `verification.independence`) is rejected rather than ignored, so a typo cannot switch a control off. Optional sections may still be left out, but an explicit `null` section or field is rejected: leaving something out is the only way to omit it. Every field is type-checked against the JSON Schema, including the enums and durations of fields this package does not enforce. Durations are exactly digits and one unit (`30s`, `5m`, `2h`), at most 100 years. An action named in `evidence.required_for` or `verification.required_for` must be in `capability.tools`, so a misspelled action cannot leave the real one unchecked. A control that would apply to no action is rejected: `evidence.max_age`, `max_clock_skew` and `must_resolve_in` need a non-empty `evidence.required_for`, and `verification.timeout` and `independence` need a non-empty `verification.required_for`. A contract therefore cannot look as if it enforces a control that never runs. (`evidence.verdict_must_cite` describes the verifier's own verdicts and stands alone.)

`load()` accepts only plain YAML data: mappings, lists, strings, integers, floats, booleans and null. It rejects duplicate keys (which a plain YAML parser silently merges), any other tag (`!!omap`, `!!pairs`, `!!set`, `!!binary`, timestamps), anchors, aliases, merge keys, nesting too deep to read, and any decimal number whose float does not have the same decimal value as written (`4999.9999999999999` would otherwise be read as `5000.0`). Integers are kept exactly and must be written as plain decimal integers of at most 4,300 digits, as in JSON: YAML 1.1 forms such as `010` (read as 8), `0x1388`, `1_000` and `1:30` are rejected, and so are decimal numbers not written plainly (`4_999.99`, `.5`, `+1.5`) or not finite (`.inf`, `.nan`). Booleans must be written `true` or `false` (YAML 1.1 would also read `yes`, `no`, `on` and `off`; write `true` or `false`, or quote the text), and null `null`, `~` or nothing. The spelling of every scalar is checked before it is converted, including under an explicit tag such as `!!bool` or `!!float`. Every reason the content of a contract file is refused is a `ContractError`: text that is not UTF-8, not valid YAML, or not plain data, and any failure while it is parsed. Only a file that cannot be read at all raises `OSError`. `4999.99` and `0.1` are kept: their shortest float form is exactly what was written. This is decimal round-trip preservation, not a claim that a binary float equals the decimal number.

## Input trust boundary

`check()` evaluates plain data only. Before any check runs, it rebuilds the contract and every field of the call from exact built-in types: `dict` with string keys, `list` (a `tuple` is rebuilt as a list), `str`, `int`, `float`, `bool` and `None`. Types are compared by identity (`type(v) is int`), never by equality or `isinstance()`, so no method of a rejected object runs, nor any method of its metaclass, not even to describe it in the error. A subclass of any of these, or any other object, is held (`invalid_input`, or `invalid_contract` for the contract), because such an object can show the checks one value and the tool another. Input nested more than 32 levels is held, and so is a call holding more than 10,000 values in total across all five fields (the contract has its own 10,000).

Every field of the call is then checked for its type and form, whether or not a control in this contract uses it: `tool` a non-empty string, `args` a mapping, `evidence` a list of non-empty strings, `observed_at` null or a timestamp in the profile below, `amount_usd` null or an amount as above. A field no control uses is validated, then ignored.

The checks read that private rebuilt copy. A pass returns it as `Decision.canonical_call` (the tool, args, evidence, `observed_at` and `amount_usd` that were evaluated), deeply read-only: mappings are read-only and lists become tuples. `Decision.canonical_args` is its `args`. `rift_gate.gate.thaw()` and `thaw_call()` return fresh mutable copies. A harness gives the verifier its own copy and, after verification, executes the tool named in `canonical_call` with a new `thaw()` of `canonical_args`, never with an object any other component has held. What was evaluated, what the verifier checks and what executes are then the same.

The read-only views protect the decision from the agent and from accidental changes. They are not a sandbox against code the host itself runs in the same process (a verifier, a tool or a plugin can reach any object through Python's introspection); that code is inside the trust boundary. Shared state and the evaluation time are also supplied by the host and are not rebuilt: `check()` reads the time once and converts it to UTC.

JSON callers should decode with `rift_gate.gate.strict_json_loads()`. A plain `json.loads()` rounds `5000.0000000000001` to `5000.0` before the gate can see it. The strict decoder keeps integers exactly (up to 4,300 digits) and keeps a decimal number only if its float has the same decimal value as written; it refuses `NaN`, `Infinity`, duplicate object keys and nesting deeper than 64 levels. Every refusal is a `ValueError`.

### Timestamp profile

`observed_at` is `YYYY-MM-DDTHH:MM:SS`, then optionally `.` and 1 to 6 fraction digits, then `Z` or `+HH:MM` / `-HH:MM`. Only ASCII digits and upper-case `T` and `Z`; nothing before or after (no trailing newline). Every field is range-checked: a month and day that exist, hour 00–23, minute 00–59, second 00–59 (no leap second), offset hour 00–23, offset minute 00–59. Nothing out of range is normalised into another instant (`+00:60` is held, not read as `+01:00`). `-00:00` is accepted and means UTC. This is a strict subset of RFC 3339.

### Checks beyond the schema

`boundary-contract.schema.json` and the runtime accept the same field forms: patterns use ASCII `[0-9]` and match the whole string. The runtime also enforces rules a JSON Schema cannot express: durations at most 100 years; every action in an `evidence` or `verification` `required_for` list in `capability.tools`; the "control applies to no action" rule above; `max_clock_skew` only with `max_age`; `human_above.refund_usd` required when `refunds.propose` is enabled; and exact YAML numbers.

The gate checks the arguments only of the actions it governs (`refunds.propose`, `tasks.delegate`). The process that owns the tools must check every other tool's arguments against that tool's own schema before invoking it; the reference harness does this with `rail.SCHEMAS`.

## Known gaps in v0

- `state.read`/`state.write`, `fallback` and verifier independence are declared but not enforced by this package.
- `escalation.human_above` supports only `refund_usd`, the example domain's unit.
- `observed_at` is asserted by the agent or harness. A dishonest harness can lie about it.
- Contracts are not signed. Anyone who can edit the YAML can change the limits.
