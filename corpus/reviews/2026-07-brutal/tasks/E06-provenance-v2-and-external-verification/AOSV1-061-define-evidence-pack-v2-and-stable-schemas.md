---
id: AOSV1-061
title: "Define evidence-pack v2 and stable schemas"
epic: E06
epic_name: "Provenance v2 and external verification"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-056
  - AOSV1-057
  - AOSV1-060
review_findings:
  - F02
  - F15
  - F25
  - F30
---

# AOSV1-061 — Define evidence-pack v2 and stable schemas

## Objective

Create a portable, versioned evidence format that includes mission authority, policy, runtime, verification, review coverage, interventions, delivery, cost, and integrity proofs.

## Why this exists

This task implements part of **Provenance v2 and external verification**. It addresses review finding(s) `F02`, `F15`, `F25`, `F30` and is ordered in phase 2 with priority P1.

## Included scope

- Publish JSON Schema files and compatibility rules.
- Separate canonical data from Markdown or UI rendering.
- Include explicit completeness and unknown fields.
- Bind the pack digest to all committed facts except generation metadata.

## Acceptance criteria

- [ ] Packs validate independently of the Agent OS codebase.
- [ ] Old readers fail safely on unsupported versions.
- [ ] The pack can prove the exact reviewed and delivered head.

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

`AOSV1-056`, `AOSV1-057`, `AOSV1-060`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
