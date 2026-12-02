---
id: AOSV1-068
title: "Bind effective policy and exceptions into mission authority"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-064
  - AOSV1-065
  - AOSV1-066
  - AOSV1-067
review_findings:
  - F02
  - F25
  - F31
---

# AOSV1-068 — Bind effective policy and exceptions into mission authority

## Objective

Ensure approval covers the exact policy snapshot under which planning, execution, verification, review, and delivery will occur.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F02`, `F25`, `F31` and is ordered in phase 2 with priority P1.

## Included scope

- Add policy digest, schema version, source commit, effective rules, and exception IDs to the canonical mission.
- Invalidate approval when policy changes.
- Pass the same snapshot to runtime admission, verification, review, and delivery.

## Acceptance criteria

- [ ] No stage can use a different policy from the approved mission.
- [ ] Policy changes after approval require revision and reapproval.
- [ ] Evidence packs prove the applied policy.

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

`AOSV1-064`, `AOSV1-065`, `AOSV1-066`, `AOSV1-067`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
