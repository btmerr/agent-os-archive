---
id: AOSV1-090
title: "Make operating mode, telemetry, support, and doctor behavior explicit"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-003
  - AOSV1-016
  - AOSV1-017
  - AOSV1-025
  - AOSV1-085
  - AOSV1-088
review_findings:
  - F03
  - F05
  - F34
  - F39
---

# AOSV1-090 — Make operating mode, telemetry, support, and doctor behavior explicit

## Objective

Establish trustworthy product defaults and diagnostics for public use.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F03`, `F05`, `F34`, `F39` and is ordered in phase 3 with priority P1.

## Included scope

- Default to zero telemetry and document all local data.
- Show isolated versus trusted-host mode during onboarding and every run.
- Generate engine/runtime capability support tables.
- Expand doctor to verify graph, workflow, runtime, policy, adapter, GitHub, backups, and release gates.

## Acceptance criteria

- [ ] No data leaves the machine without an explicit opt-in or mission policy.
- [ ] Doctor never reports healthy when a required guarantee is unknown.
- [ ] Support claims come from live probes and CI evidence.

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

`AOSV1-003`, `AOSV1-016`, `AOSV1-017`, `AOSV1-025`, `AOSV1-085`, `AOSV1-088`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
