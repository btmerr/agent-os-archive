---
id: AOSV1-071
title: "Add branch-protection, policy-lint, and approval integration"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-064
  - AOSV1-065
  - AOSV1-066
  - AOSV1-068
  - AOSV1-070
review_findings:
  - F31
  - F37
---

# AOSV1-071 — Add branch-protection, policy-lint, and approval integration

## Objective

Make Agent OS evidence enforceable in real repository workflows and usable by teams later.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F31`, `F37` and is ordered in phase 2 with priority P1.

## Included scope

- Provide policy lint and explain commands.
- Document or automate branch protection requiring the Agent OS check.
- Support repository or organization approval groups through a provider-neutral interface.
- Ship safe policy templates and migration guidance.

## Acceptance criteria

- [ ] A protected repository cannot merge without the required evidence check.
- [ ] Policy errors are caught before a mission is approved.
- [ ] Approval identities and groups are recorded in evidence.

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

`AOSV1-064`, `AOSV1-065`, `AOSV1-066`, `AOSV1-068`, `AOSV1-070`

## Traceability

- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.
- **F37:** Team and enterprise controls should come after the single-user trust model is real.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
