---
id: AOSV1-014
title: "Define and enforce the Grok containment policy"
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

# AOSV1-014 — Define and enforce the Grok containment policy

## Objective

Stop treating Grok as equivalent to fully contained engines until it passes the runtime conformance suite.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F08`, `F17`, `F26` and is ordered in phase 1 with priority P0.

## Included scope

- Run Grok through the new RuntimeProvider rather than relying on provider permission mode.
- Remove or clearly gate the current unsandboxed path.
- Document provider-specific limitations and supported versions.
- Disable unattended or auto-merge use when required capabilities are absent.

## Acceptance criteria

- [ ] Grok is either runtime-contained or shown as trusted-host/unbounded with unattended execution disabled.
- [ ] The support matrix is generated from capability tests, not hand-maintained optimism.
- [ ] A version regression automatically marks the engine unsupported.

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
