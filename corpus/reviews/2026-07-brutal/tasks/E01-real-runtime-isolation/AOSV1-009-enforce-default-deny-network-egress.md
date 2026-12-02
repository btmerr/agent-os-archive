---
id: AOSV1-009
title: "Enforce default-deny network egress"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-006
  - AOSV1-007
review_findings:
  - F06
  - F26
  - F39
---

# AOSV1-009 — Enforce default-deny network egress

## Objective

Make mission network policy enforceable below the model and provider CLI.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F06`, `F26`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Deny all outbound sockets by default.
- Support explicit domain and service allowlists with DNS rebinding defenses.
- Separate provider-control traffic from agent tool egress.
- Record every allowed and blocked egress attempt.

## Acceptance criteria

- [ ] network=false prevents unauthorized DNS, TCP, UDP, and Unix-socket escape paths.
- [ ] network=true does not mean unrestricted internet; it applies the approved allowlist.
- [ ] The mission evidence pack includes the exact egress policy and observations.

## Verification

- [ ] Run the repository canonical suite: `python3 -m unittest discover -s tests`.
- [ ] Add targeted positive, negative, and fail-closed tests for this task.
- [ ] Where the task changes a user surface, verify both desktop and mobile behavior against the same graph truth.
- [ ] Attach observed evidence; model narration alone is not completion proof.

## Guardrails and explicit non-goals

- Do not weaken the one-digest authority model, exact-base binding, observed-facts rule, independent review, or exact-head delivery.
- Do not add unrelated frameworks, abstractions, tests, roles, adapters, or UI surfaces outside this packet.
- Any consequential expansion discovered during implementation must be proposed as a separate task.

## Suggested implementation areas

- `agentos/runtime/`
- `agentos/runner/`
- `agentos/service.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-006`, `AOSV1-007`

## Traceability

- **F06:** Mission network=false currently disables selected agent web tools but does not enforce OS-level network denial.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
