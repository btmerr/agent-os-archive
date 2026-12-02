---
id: AOSV1-098
title: "Add multi-user identity, RBAC, approval groups, and separation of duties"
epic: E12
epic_name: "Team and enterprise controls"
priority: P3
phase: 5
status: proposed
dependencies:
  - AOSV1-059
  - AOSV1-061
  - AOSV1-064
  - AOSV1-066
  - AOSV1-070
  - AOSV1-071
review_findings:
  - F30
  - F31
  - F37
---

# AOSV1-098 — Add multi-user identity, RBAC, approval groups, and separation of duties

## Objective

Extend the proven single-user authority model to teams without weakening exact identity or approval provenance.

## Why this exists

This task implements part of **Team and enterprise controls**. It addresses review finding(s) `F30`, `F31`, `F37` and is ordered in phase 5 with priority P3.

## Included scope

- Model human, service, and agent identities.
- Define repository and organization roles.
- Support approval groups, quorum, path-sensitive approvers, and separation between requester, approver, executor, and merger.
- Bind identity provider evidence into packs.

## Acceptance criteria

- [ ] Every consequential action has an authenticated actor and authorization basis.
- [ ] Policy can require independent human roles.
- [ ] Single-user local mode remains simple and secure.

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

- `agentos/auth/`
- `agentos/enterprise/`
- `agentos/runtime/`
- `agentos/policy.py`
- `docs/`
- `tests/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-059`, `AOSV1-061`, `AOSV1-064`, `AOSV1-066`, `AOSV1-070`, `AOSV1-071`

## Traceability

- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.
- **F37:** Team and enterprise controls should come after the single-user trust model is real.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
