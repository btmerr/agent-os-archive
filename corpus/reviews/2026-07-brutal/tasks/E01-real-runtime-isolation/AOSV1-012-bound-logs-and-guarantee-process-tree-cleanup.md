---
id: AOSV1-012
title: "Bound logs and guarantee process-tree cleanup"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-007
  - AOSV1-011
review_findings:
  - F09
  - F26
  - F27
---

# AOSV1-012 — Bound logs and guarantee process-tree cleanup

## Objective

Prevent unbounded output, orphan descendants, and incomplete cancellation from escaping the mission lifecycle.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F09`, `F26`, `F27` and is ordered in phase 1 with priority P0.

## Included scope

- Stream logs to bounded files with rotation and total-byte caps.
- Track the entire process tree or runtime namespace.
- Kill all descendants on timeout, cancellation, runtime failure, and cleanup.
- Make outcome publication atomic and independent of model narration.

## Acceptance criteria

- [ ] A child process cannot survive mission termination.
- [ ] Gigabytes of stdout cannot exhaust host memory or disk.
- [ ] Cancellation and timeout tests verify process-tree death before final state.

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

`AOSV1-007`, `AOSV1-011`

## Traceability

- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F27:** The workflow needs transactional transitions, durable ownership, leases, outbox effects, restart recovery, and race testing.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
