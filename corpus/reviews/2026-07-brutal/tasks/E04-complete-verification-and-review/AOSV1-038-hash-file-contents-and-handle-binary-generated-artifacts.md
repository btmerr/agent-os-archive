---
id: AOSV1-038
title: "Hash file contents and handle binary/generated artifacts"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-037
review_findings:
  - F13
  - F28
  - F30
---

# AOSV1-038 — Hash file contents and handle binary/generated artifacts

## Objective

Commit before/after content identity for every changed artifact, including files that cannot be represented by textual diff.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F13`, `F28`, `F30` and is ordered in phase 1 with priority P0.

## Included scope

- Record cryptographic hashes, sizes, modes, and binary classification.
- Detect large generated assets and apply explicit policy.
- Provide safe metadata or approved renderers for binary review.
- Prevent omitted binary content from being treated as reviewed.

## Acceptance criteria

- [ ] Every manifest entry has sufficient identity to prove what was reviewed and delivered.
- [ ] Binary or generated changes require explicit coverage or block.
- [ ] Hash mismatches invalidate prior verification and review.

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

`AOSV1-037`

## Traceability

- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
