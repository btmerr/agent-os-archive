---
id: AOSV1-045
title: "Attest the verification environment and command execution"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-013
  - AOSV1-037
  - AOSV1-038
review_findings:
  - F09
  - F28
  - F30
---

# AOSV1-045 — Attest the verification environment and command execution

## Objective

Make verification reproducible by recording the exact runtime image, dependency inputs, command, environment policy, resource policy, outputs, and resulting head.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F09`, `F28`, `F30` and is ordered in phase 1 with priority P0.

## Included scope

- Record image digest, lockfile hashes, mounts, network policy, secrets policy, command argv, exit, duration, resource use, and bounded output references.
- Distinguish test failure from infrastructure failure.
- Allow an external verifier to replay the command where inputs are available.

## Acceptance criteria

- [ ] Evidence proves what environment produced the pass or failure.
- [ ] Verification evidence is bound into the review commitment.
- [ ] A changed image or lockfile invalidates reuse of prior verification.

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

- `agentos/overseer.py`
- `agentos/runner/verify.py`
- `agentos/review/`
- `agentos/evidence.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-013`, `AOSV1-037`, `AOSV1-038`

## Traceability

- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
