---
id: AOSV1-099
title: "Add remote runners, enterprise secrets, SSO, organization policy, and retention"
epic: E12
epic_name: "Team and enterprise controls"
priority: P3
phase: 5
status: proposed
dependencies:
  - AOSV1-010
  - AOSV1-017
  - AOSV1-059
  - AOSV1-064
  - AOSV1-071
  - AOSV1-098
review_findings:
  - F26
  - F30
  - F31
  - F37
---

# AOSV1-099 — Add remote runners, enterprise secrets, SSO, organization policy, and retention

## Objective

Support controlled organizational deployment after local isolation and policy are proven.

## Why this exists

This task implements part of **Team and enterprise controls**. It addresses review finding(s) `F26`, `F30`, `F31`, `F37` and is ordered in phase 5 with priority P3.

## Included scope

- Implement remote RuntimeProvider registration and attestation.
- Integrate enterprise secret managers.
- Add SSO and organization policy inheritance.
- Define evidence retention, deletion, legal hold, and data residency.
- Keep runner trust and network boundaries explicit.

## Acceptance criteria

- [ ] A remote runner proves its identity, version, and runtime policy.
- [ ] Secrets remain mission-scoped and non-exportable.
- [ ] Organization policy cannot be weakened by repository or mission without an authorized exception.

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

`AOSV1-010`, `AOSV1-017`, `AOSV1-059`, `AOSV1-064`, `AOSV1-071`, `AOSV1-098`

## Traceability

- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F30:** Provenance v2 should commit the full envelope and edges, support signed checkpoints, external verification, stable schemas, and redacted export.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.
- **F37:** Team and enterprise controls should come after the single-user trust model is real.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
