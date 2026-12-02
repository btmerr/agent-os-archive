---
id: AOSV1-013
title: "Move verification into the isolated runtime"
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
review_findings:
  - F09
  - F26
  - F39
---

# AOSV1-013 — Move verification into the isolated runtime

## Objective

Execute every verification command inside the same disposable boundary, or a stricter fresh boundary, after the worker finishes.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F09`, `F26`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Remove direct host subprocess execution from the verification path.
- Run verification against the exact committed head with the approved read, write, network, secret, and resource policy.
- Support a clean verification image or snapshot so worker processes cannot remain resident.
- Collect complete command evidence without granting host access.

## Acceptance criteria

- [ ] Agent-modified code never executes directly as the Agent OS host user.
- [ ] Verification cannot read host secrets, open unauthorized sockets, or leave descendants.
- [ ] The reviewed head, verified head, and delivered head are identical.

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

`AOSV1-007`, `AOSV1-008`, `AOSV1-009`, `AOSV1-010`, `AOSV1-011`, `AOSV1-012`

## Traceability

- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
