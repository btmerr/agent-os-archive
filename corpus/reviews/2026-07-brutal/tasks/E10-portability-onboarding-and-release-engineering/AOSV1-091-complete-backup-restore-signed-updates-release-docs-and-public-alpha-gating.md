---
id: AOSV1-091
title: "Complete backup, restore, signed updates, release docs, and public-alpha gating"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-055
  - AOSV1-063
  - AOSV1-070
  - AOSV1-085
  - AOSV1-086
  - AOSV1-087
  - AOSV1-088
  - AOSV1-089
  - AOSV1-090
review_findings:
  - F30
  - F34
  - F38
  - F39
---

# AOSV1-091 — Complete backup, restore, signed updates, release docs, and public-alpha gating

## Objective

Make installation recoverable and releases trustworthy before inviting outside users.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F30`, `F34`, `F38`, `F39` and is ordered in phase 3 with priority P1.

## Included scope

- Provide tested state backup and restore across versions.
- Sign release artifacts and publish checksums.
- Add update notification without silent auto-update.
- Create a concise README demo, architecture and threat-model links, support policy, and public-alpha checklist.
- Require the release dashboard and continuous evaluations to pass.

## Acceptance criteria

- [ ] A failed upgrade can restore the prior state and binary.
- [ ] Users can verify release artifacts independently.
- [ ] Public alpha cannot ship while any P0 release gate is red or unknown.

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

- `pyproject.toml`
- `agentos/cli.py`
- `agentos/doctor.py`
- `agentos/config.py`
- `tools/`
- `docs/`
- `tests/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-055`, `AOSV1-063`, `AOSV1-070`, `AOSV1-085`, `AOSV1-086`, `AOSV1-087`, `AOSV1-088`, `AOSV1-089`, `AOSV1-090`

## Traceability

- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.
- **F38:** Nonessential expansion should be frozen until the stop-ship safety, correctness, completeness, and evaluation gates are satisfied.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
