# Security

rift-gate 0.2.0 is a research prototype. It is not a production-grade security boundary, an independently audited security product, or a certification of agent safety.

## Supported versions

| Version | Status |
|---|---|
| 0.2.0 | Current research release. Reports are welcome |
| 0.1.0 | Known weaknesses, fixed in 0.2.0 (see [README.md](README.md#known-limitations-of-rift-gate-01)). Upgrade |

## Review status of 0.2.0

- Development involved AI coding tools.
- The release candidate went through successive AI reviews by two models, OpenAI GPT and Google Gemini. No human reviewer took part in those security reviews.
- No independent human security review or external security audit has been completed.
- Automated tests show behaviour within their tested scope. They do not establish the absence of vulnerabilities or suitability for production use.

## Known limitations

The known limitations of 0.2.0 are listed in [CHANGELOG.md](CHANGELOG.md#known-limitations-of-020) and in [spec/boundary-contract.md](spec/boundary-contract.md#known-gaps-in-v0). A report that only restates one of them is not treated as a new vulnerability, unless the code is worse than the stated limitation.

## Enforcement boundary

rift-gate provides authorization decision logic for an external enforcement point. A rift-gate decision is advisory: a call is prevented only when the process that holds the tool credentials invokes the tool solely after the gate allows it. The agent must never hold those credentials or have any other path to the tool. Effective enforcement depends on the surrounding system integrating the library correctly, honouring its decisions and closing every other path to the tools. The library alone is not a complete authorization, isolation or agent-security system.

## Reporting a vulnerability

If you find a way to get a forbidden, unverified, over-limit or stale-evidence action past the gate, or to make the gate or the reference harness fail open, please report it privately through GitHub's **"Report a vulnerability"** button on this repository's **Security** tab, not as a public issue.

We will acknowledge reports and publish a fix and a note once one is available. A dedicated security contact address will be added here before any general (non-research) release.
