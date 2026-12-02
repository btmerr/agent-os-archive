---
id: AOSV1-007
title: "Implement the first OCI sandbox runtime"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-006
review_findings:
  - F05
  - F09
  - F26
  - F34
---

# AOSV1-007 — Implement the first OCI sandbox runtime

## Objective

Provide a disposable Docker or OCI runtime that can execute a real coding-agent mission with reproducible isolation.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F05`, `F09`, `F26`, `F34` and is ordered in phase 1 with priority P0.

## Included scope

- Build or select a minimal runner image.
- Mount the worktree and run directory through RuntimeProvider.
- Inject the agent executable or connect through a host broker without mounting the entire home directory.
- Collect stdout, stderr, exit, resource use, and filesystem results.

## Acceptance criteria

- [ ] A supported engine completes an end-to-end mission entirely inside the OCI runtime.
- [ ] The runtime is destroyed after success, failure, cancellation, and service restart.
- [ ] The host base repository and home directory are not writable from the container.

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

`AOSV1-006`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
