---
id: AOSV1-016
title: "Implement explicit trusted-host and isolated operating modes"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-002
  - AOSV1-003
  - AOSV1-006
  - AOSV1-007
review_findings:
  - F03
  - F05
  - F08
  - F39
---

# AOSV1-016 — Implement explicit trusted-host and isolated operating modes

## Objective

Make residual risk visible and impossible to confuse across local experimentation and public-safe operation.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F03`, `F05`, `F08`, `F39` and is ordered in phase 1 with priority P0.

## Included scope

- Define trusted-host, write-contained legacy, and isolated modes.
- Require a conspicuous approval or persistent setting to use a weaker mode.
- Disable claims, features, and auto-merge paths that require stronger containment.
- Expose the mode in approval cards, mission details, receipts, and exports.

## Acceptance criteria

- [ ] Every run records its actual mode and achieved guarantees.
- [ ] Weak modes cannot silently satisfy policies requiring isolation.
- [ ] The public default is isolated mode once available.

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

`AOSV1-002`, `AOSV1-003`, `AOSV1-006`, `AOSV1-007`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F08:** Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
