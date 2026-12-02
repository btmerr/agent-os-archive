---
id: AOSV1-006
title: "Define the RuntimeProvider interface"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-002
  - AOSV1-004
review_findings:
  - F05
  - F17
  - F26
---

# AOSV1-006 — Define the RuntimeProvider interface

## Objective

Introduce a runtime abstraction separate from agent protocols so every mission executes and verifies inside a declared security environment.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F05`, `F17`, `F26` and is ordered in phase 1 with priority P0.

## Included scope

- Define lifecycle methods for prepare, launch, observe, cancel, verify, collect evidence, and destroy.
- Represent mount, read/write, network, secret, resource, and process policies as typed inputs.
- Make trusted-host process execution an explicit provider rather than the implicit default.

## Acceptance criteria

- [ ] A mission names the selected runtime provider and policy digest.
- [ ] Adapters never directly decide the host security boundary.
- [ ] The interface can support local OCI containers, remote sandboxes, and future microVMs.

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

`AOSV1-002`, `AOSV1-004`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
