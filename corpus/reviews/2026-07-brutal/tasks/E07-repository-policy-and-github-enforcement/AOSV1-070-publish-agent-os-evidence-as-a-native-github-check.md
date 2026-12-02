---
id: AOSV1-070
title: "Publish Agent OS evidence as a native GitHub check"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-031
  - AOSV1-032
  - AOSV1-043
  - AOSV1-060
  - AOSV1-061
  - AOSV1-068
review_findings:
  - F25
  - F30
  - F31
---

# AOSV1-070 — Publish Agent OS evidence as a native GitHub check

## Objective

Create a head-SHA-bound check that reports mission authority, runtime assurance, verification, review coverage, policy, and evidence-pack identity.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F25`, `F30`, `F31` and is ordered in phase 2 with priority P1.

## Included scope

- Create or update a Check Run through durable outbox effects.
- Fail or remain pending when evidence is incomplete or stale.
- Link to the pack and standalone verification instructions.
- Handle PR head changes and force-pushes.

## Acceptance criteria

- [ ] The check always refers to the exact current PR head.
- [ ] A stale or failed check cannot be green.
- [ ] Check delivery is idempotent and restart-safe.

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

- `agentos/policy.py`
- `.agentos/`
- `.github/`
- `agentos/server.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-031`, `AOSV1-032`, `AOSV1-043`, `AOSV1-060`, `AOSV1-061`, `AOSV1-068`

## Traceability

- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
