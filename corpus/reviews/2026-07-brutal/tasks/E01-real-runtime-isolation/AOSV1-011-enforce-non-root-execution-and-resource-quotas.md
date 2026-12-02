---
id: AOSV1-011
title: "Enforce non-root execution and resource quotas"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-007
  - AOSV1-008
  - AOSV1-009
review_findings:
  - F09
  - F26
---

# AOSV1-011 — Enforce non-root execution and resource quotas

## Objective

Bound CPU, memory, disk, process count, wall clock, and privilege inside every isolated mission.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F09`, `F26` and is ordered in phase 1 with priority P0.

## Included scope

- Run as a non-root UID with no privilege escalation.
- Apply CPU, memory, disk, PID, and file-descriptor ceilings.
- Use seccomp or equivalent syscall restrictions where available.
- Make limits mission-bound and visible before approval.

## Acceptance criteria

- [ ] Exceeding any limit produces a stable observed outcome and clean termination.
- [ ] A fork bomb, disk fill, memory bomb, and CPU spin cannot destabilize the host.
- [ ] Limit evidence is included in the Run and Evidence artifacts.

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

`AOSV1-007`, `AOSV1-008`, `AOSV1-009`

## Traceability

- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
