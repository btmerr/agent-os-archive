---
id: AOSV1-004
title: "Codify non-regression invariants"
epic: E00
epic_name: "Product contract and governance"
priority: P0
phase: 0
status: proposed
dependencies:
  - AOSV1-002
review_findings:
  - F02
  - F03
  - F04
  - F25
---

# AOSV1-004 — Codify non-regression invariants

## Objective

Turn Agent OS’s strongest current properties into executable invariants that every future task must preserve.

## Why this exists

This task implements part of **Product contract and governance**. It addresses review finding(s) `F02`, `F03`, `F04`, `F25` and is ordered in phase 0 with priority P0.

## Included scope

- Cover one complete mission digest, exact base commit, observed facts over model narration, external bounds, independent review, exact reviewed head, idempotent receipts, append-only authoritative artifacts, and hard-capped taxonomy.
- Add invariant tests at service, graph, review, and delivery boundaries.
- Document the invariants in one canonical file referenced by task templates.

## Acceptance criteria

- [ ] Each invariant has at least one positive and one negative test.
- [ ] A mission cannot deliver or merge when an invariant is violated.
- [ ] The canonical suite reports invariant failures with stable error codes.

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

- `README.md`
- `AGENTS.md`
- `docs/`
- `agentos/web/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-002`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
