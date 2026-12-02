---
id: AOSV1-058
title: "Add Merkle checkpoints and a compatibility migration"
epic: E06
epic_name: "Provenance v2 and external verification"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-056
  - AOSV1-057
review_findings:
  - F15
  - F30
---

# AOSV1-058 — Add Merkle checkpoints and a compatibility migration

## Objective

Support efficient verification and growth without rewriting historical artifacts.

## Why this exists

This task implements part of **Provenance v2 and external verification**. It addresses review finding(s) `F15`, `F30` and is ordered in phase 2 with priority P1.

## Included scope

- Create periodic Merkle roots over committed nodes and edges.
- Record checkpoint ranges and schema versions.
- Grandfather v1 history explicitly and begin v2 at a documented boundary.
- Provide migration and recovery tests.

## Acceptance criteria

- [ ] A verifier can check a selected evidence pack without rescanning the entire database.
- [ ] Historical v1 records are not misrepresented as v2-secure.
- [ ] Checkpoint corruption identifies the first affected range.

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

- `agentos/graph.py`
- `agentos/evidence.py`
- `agentos/provenance/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-056`, `AOSV1-057`

## Traceability

- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
