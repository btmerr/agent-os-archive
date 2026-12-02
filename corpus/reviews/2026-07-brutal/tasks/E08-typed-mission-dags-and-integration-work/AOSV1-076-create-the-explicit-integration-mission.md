---
id: AOSV1-076
title: "Create the explicit integration mission"
epic: E08
epic_name: "Typed mission DAGs and integration work"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-042
  - AOSV1-043
  - AOSV1-073
  - AOSV1-074
  - AOSV1-075
review_findings:
  - F25
  - F28
  - F32
---

# AOSV1-076 — Create the explicit integration mission

## Objective

Verify the combined result of child missions rather than assuming independently green changes compose correctly.

## Why this exists

This task implements part of **Typed mission DAGs and integration work**. It addresses review finding(s) `F25`, `F28`, `F32` and is ordered in phase 3 with priority P2.

## Included scope

- Create an integration base from accepted child heads.
- Run full-system verification and independent review.
- Detect incompatible APIs, assumptions, conflicts, and missing parent outcomes.
- Bind final delivery to the integrated reviewed head.

## Acceptance criteria

- [ ] The parent cannot deliver without a successful integration mission.
- [ ] Integration uses the same runtime, evidence, policy, and exact-head guarantees.
- [ ] Child evidence remains linked in the parent pack.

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

`AOSV1-037`, `AOSV1-042`, `AOSV1-043`, `AOSV1-073`, `AOSV1-074`, `AOSV1-075`

## Traceability

- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F32:** Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
