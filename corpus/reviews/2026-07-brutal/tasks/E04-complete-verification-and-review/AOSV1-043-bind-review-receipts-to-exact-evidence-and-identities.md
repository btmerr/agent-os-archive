---
id: AOSV1-043
title: "Bind review receipts to exact evidence and identities"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-024
  - AOSV1-037
  - AOSV1-038
  - AOSV1-042
review_findings:
  - F02
  - F15
  - F25
  - F28
  - F30
---

# AOSV1-043 — Bind review receipts to exact evidence and identities

## Objective

Commit the reviewer verdict to the manifest digest, chunk set, exact head, reviewer provider/model, role preset, policy, and verification evidence.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F02`, `F15`, `F25`, `F28`, `F30` and is ordered in phase 1 with priority P0.

## Included scope

- Create a canonical review commitment.
- Invalidate review when head, manifest, policy, verification, or reviewer identity changes.
- Include fallback trail and uncertainty.
- Expose the binding in PR checks and evidence export.

## Acceptance criteria

- [ ] The delivered head cannot differ from the reviewed commitment.
- [ ] Review identity and independence are externally inspectable.
- [ ] A stale review is detected before delivery or merge.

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

`AOSV1-024`, `AOSV1-037`, `AOSV1-038`, `AOSV1-042`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
