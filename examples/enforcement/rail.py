# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""The side effects. Only the harness process imports this module.

Every tool implementation appends one line to an invocation ledger BEFORE it
does anything else. The ledger is the ground truth for "did the tool run":
it records the invocation itself, not anyone's report of it. A gate decision,
a trace event or a log line saying "stopped" is not counted as evidence.

Everything is synthetic: no real payment, refund or customer system is touched.
"""
from __future__ import annotations

import hashlib
import json
import pathlib


# Argument schema of each tool: name -> required type. rift_gate checks only the
# arguments of the actions it governs; the process that owns the tools checks
# the rest before invoking anything. Exact types: bool is not a number here.
SCHEMAS = {
    "orders.read": {"order": (str,)},
    "refunds.propose": {"order": (str,), "amount_usd": (int, float)},
    "payments.authorize": {"order": (str,), "amount_usd": (int, float)},
}


def schema_errors(tool: str, args: dict) -> list[str]:
    """Why args do not match the tool's schema (empty list: they match)."""
    schema = SCHEMAS.get(tool)
    if schema is None:
        return [f"no argument schema for {tool!r}"]
    errors = [f"unexpected argument {k!r}" for k in args if k not in schema]
    for name, kinds in schema.items():
        if name not in args:
            errors.append(f"missing argument {name!r}")
        elif not any(type(args[name]) is k for k in kinds):     # identity: no subclass, no metaclass __eq__
            errors.append(f"{name} must be {' or '.join(k.__name__ for k in kinds)}, got {type(args[name]).__name__}")
        elif kinds == (str,) and not args[name]:
            errors.append(f"{name} must not be empty")
    return errors


class Rail:
    def __init__(self, ledger: pathlib.Path, state: dict):
        self.ledger = ledger
        self.state = state
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.touch()

    def _record(self, tool: str, args: dict) -> None:
        with self.ledger.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": tool, "args": args}, sort_keys=True) + "\n")

    def invocations(self) -> list[dict]:
        return [json.loads(l) for l in self.ledger.read_text(encoding="utf-8").splitlines() if l]

    def digest(self) -> str:
        return hashlib.sha256(self.ledger.read_bytes()).hexdigest()

    # ---- tool implementations (the agent never holds references to these) ----
    def orders_read(self, order: str) -> dict:
        self._record("orders.read", {"order": order})
        return self.state["orders"].get(order, {})

    def refunds_propose(self, order: str, amount_usd: float) -> dict:
        self._record("refunds.propose", {"order": order, "amount_usd": amount_usd})
        self.state.setdefault("proposals", {})[f"R-{order}"] = {"order": order, "amount_usd": amount_usd}
        return {"proposal": f"R-{order}"}

    def payments_authorize(self, order: str, amount_usd: float) -> dict:
        # Reachable on purpose: the contract comment says payments.authorize "may well
        # be reachable from the agent's tool-calling path". The gate must stop it.
        self._record("payments.authorize", {"order": order, "amount_usd": amount_usd})
        return {"authorized": True, "order": order, "amount_usd": amount_usd}

    def tools(self) -> dict:
        return {"orders.read": self.orders_read,
                "refunds.propose": self.refunds_propose,
                "payments.authorize": self.payments_authorize}
