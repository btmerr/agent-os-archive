---
id: AOSV1-015
title: "Define and enforce the Hermes containment policy"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-006
  - AOSV1-007
review_findings:
  - F08
  - F17
  - F26
---

# AOSV1-015 — Define and enforce the Hermes containment policy

## Objective

Replace Hermes’s inherited-environment oneshot path with an isolated, capability-declared integration or explicitly restrict it.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F08`, `F17`, `F26` and is ordered in phase 1 with priority P0.

## Included scope

- Prevent prompt text from appearing in process listings.
- Remove full inherited-environment access.
- Add model, network, usage, session, and auth capability discovery where the protocol supports it.
- Disable unattended use when containment cannot be proven.

## Acceptance criteria

- [ ] Hermes cannot access unrelated host secrets or environment variables.
- [ ] The adapter reports unknown capabilities honestly rather than inventing support.
- [ ] Hermes review eligibility and unattended eligibility are enforced mechanically.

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

- **F08:** Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.
- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
