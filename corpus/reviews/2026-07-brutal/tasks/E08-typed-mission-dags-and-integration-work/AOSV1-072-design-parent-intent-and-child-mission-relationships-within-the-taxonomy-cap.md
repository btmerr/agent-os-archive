---
id: AOSV1-072
title: "Design parent intent and child-mission relationships within the taxonomy cap"
epic: E08
epic_name: "Typed mission DAGs and integration work"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-004
  - AOSV1-026
review_findings:
  - F02
  - F03
  - F32
---

# AOSV1-072 — Design parent intent and child-mission relationships within the taxonomy cap

## Objective

Represent decomposition without casually adding new artifact types or weakening one-digest authority.

## Why this exists

This task implements part of **Typed mission DAGs and integration work**. It addresses review finding(s) `F02`, `F03`, `F32` and is ordered in phase 3 with priority P2.

## Included scope

- Evaluate whether existing Idea, Mission, derived_from, proposes, and supersedes relationships suffice.
- Define parent outcome, child scope, dependency, and integration semantics.
- Record a demonstrated need before adding any taxonomy item.

## Acceptance criteria

- [ ] The design preserves immutable child authority and parent traceability.
- [ ] A parent cannot be considered complete solely because children ran.
- [ ] The taxonomy decision is documented and tested.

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

- `agentos/mission.py`
- `agentos/workflow/`
- `agentos/oracle/`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-004`, `AOSV1-026`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F32:** Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
