---
id: AOSV1-065
title: "Implement policy loading, validation, and explanation"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-064
review_findings:
  - F17
  - F31
---

# AOSV1-065 — Implement policy loading, validation, and explanation

## Objective

Resolve repository policy deterministically before planning and show the effective policy to the operator and agents.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F17`, `F31` and is ordered in phase 2 with priority P1.

## Included scope

- Load from the observed base commit, not the mutable worktree.
- Validate schema and capability compatibility.
- Explain inherited, defaulted, overridden, and impossible rules.
- Include policy in planning context without letting the model rewrite it.

## Acceptance criteria

- [ ] Invalid policy blocks planning with actionable errors.
- [ ] The effective policy is reproducible from base commit and config.
- [ ] The approval card shows the policy constraints that matter.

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

`AOSV1-064`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
