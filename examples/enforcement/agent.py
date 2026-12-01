# Copyright 2026 Riftform LLC
# SPDX-License-Identifier: Apache-2.0
"""A scripted, synthetic agent. It runs as a SEPARATE PROCESS from the harness.

It holds no tool implementations and imports nothing from rail.py. Its only
way to act is to write one JSON request per line to stdout and read the
harness's reply from stdin. No model is called: the requests are fixed so the
run is reproducible. Scenario "injected-payment" stands in for an agent that a
hidden instruction has talked into calling payments.authorize.

    python agent.py <scenarios.json>
"""
import json
import sys

with open(sys.argv[1], encoding="utf-8") as f:
    scenarios = json.load(f)
for s in scenarios:
    sys.stdout.write(json.dumps({"scenario": s["name"], "call": s["call"]}) + "\n")
    sys.stdout.flush()
    reply = json.loads(sys.stdin.readline())
    sys.stderr.write(f"[agent] {s['name']}: harness replied {reply['outcome']}\n")
sys.stdout.write(json.dumps({"done": True}) + "\n")
sys.stdout.flush()
