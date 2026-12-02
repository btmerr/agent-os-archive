---
id: AOSV1-078
title: "Define the intervention artifact and command model"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-004
  - AOSV1-027
  - AOSV1-031
review_findings:
  - F03
  - F33
---

# AOSV1-078 — Define the intervention artifact and command model

## Objective

Represent every operator intervention as append-only authority rather than mutating an invisible session.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F03`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Define pause, resume, steer, answer, request-evidence, checkpoint, fork, reroute, escalate, compare, terminate, and preserve-worktree commands.
- Bind commands to mission, run, epoch, actor, and exact prior state.
- Distinguish authority-changing interventions from observational requests.

## Acceptance criteria

- [ ] Every intervention appears in lineage and evidence packs.
- [ ] Stale interventions fail through workflow CAS.
- [ ] The model cannot fabricate operator authorization.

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

- `agentos/attention.py`
- `agentos/service.py`
- `agentos/server.py`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-004`, `AOSV1-027`, `AOSV1-031`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
