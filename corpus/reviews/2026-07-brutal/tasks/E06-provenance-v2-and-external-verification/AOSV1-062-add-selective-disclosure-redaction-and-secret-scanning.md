---
id: AOSV1-062
title: "Add selective disclosure, redaction, and secret scanning"
epic: E06
epic_name: "Provenance v2 and external verification"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-061
review_findings:
  - F07
  - F15
  - F30
---

# AOSV1-062 — Add selective disclosure, redaction, and secret scanning

## Objective

Make evidence shareable without leaking prompts, credentials, private paths, logs, or sensitive source content.

## Why this exists

This task implements part of **Provenance v2 and external verification**. It addresses review finding(s) `F07`, `F15`, `F30` and is ordered in phase 2 with priority P1.

## Included scope

- Classify fields by disclosure level.
- Support redacted packs with cryptographic commitments to omitted data.
- Scan prompts, environment, argv, logs, diffs, and exports for secrets.
- Record what was omitted and why.

## Acceptance criteria

- [ ] Redaction does not silently weaken claims; omitted evidence is explicit.
- [ ] Known secret patterns cannot enter a public pack without an override.
- [ ] A verifier can validate disclosed content against commitments.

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

`AOSV1-061`

## Traceability

- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
