---
id: AOSV1-017
title: "Create the runtime conformance and escape test suite"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-007
  - AOSV1-008
  - AOSV1-009
  - AOSV1-010
  - AOSV1-011
  - AOSV1-012
  - AOSV1-013
  - AOSV1-014
  - AOSV1-015
  - AOSV1-016
review_findings:
  - F05
  - F06
  - F07
  - F08
  - F09
  - F26
  - F39
---

# AOSV1-017 — Create the runtime conformance and escape test suite

## Objective

Prove every supported runtime and engine combination against an adversarial matrix before it is eligible for unattended operation.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F05`, `F06`, `F07`, `F08`, `F09`, `F26`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Test forbidden reads, forbidden writes, symlink escapes, network sockets, DNS tricks, secret access, subprocess survival, resource exhaustion, output flooding, and malicious verification code.
- Record a machine-readable capability result for each engine/runtime/version.
- Run the suite in independent CI and block releases on regression.

## Acceptance criteria

- [ ] Each supported combination passes all required negative tests.
- [ ] Unknown or failed capabilities automatically fail closed at mission admission.
- [ ] The release dashboard links to immutable conformance evidence.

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

`AOSV1-007`, `AOSV1-008`, `AOSV1-009`, `AOSV1-010`, `AOSV1-011`, `AOSV1-012`, `AOSV1-013`, `AOSV1-014`, `AOSV1-015`, `AOSV1-016`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F06:** Mission network=false currently disables selected agent web tools but does not enforce OS-level network denial.
- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F08:** Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.
- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
