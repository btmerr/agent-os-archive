---
id: AOSV1-063
title: "Create provenance tampering tests and claims guidance"
epic: E06
epic_name: "Provenance v2 and external verification"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-056
  - AOSV1-057
  - AOSV1-058
  - AOSV1-059
  - AOSV1-060
  - AOSV1-061
  - AOSV1-062
review_findings:
  - F03
  - F15
  - F30
  - F39
---

# AOSV1-063 — Create provenance tampering tests and claims guidance

## Objective

Prove the integrity model against realistic database and export manipulation and align product language with achieved assurance.

## Why this exists

This task implements part of **Provenance v2 and external verification**. It addresses review finding(s) `F03`, `F15`, `F30`, `F39` and is ordered in phase 2 with priority P1.

## Included scope

- Test payload, metadata, timestamp, type, edge, receipt, signature, checkpoint, and redaction tampering.
- Test full graph rewrite with and without external anchors.
- Document local integrity, signed integrity, externally anchored integrity, and their threat limits.
- Feed failures into the release dashboard.

## Acceptance criteria

- [ ] Every protected field has a negative test.
- [ ] Marketing and UI claims map to a passing assurance level.
- [ ] Independent CI verifies the standalone verifier against tampered fixtures.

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

`AOSV1-056`, `AOSV1-057`, `AOSV1-058`, `AOSV1-059`, `AOSV1-060`, `AOSV1-061`, `AOSV1-062`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
