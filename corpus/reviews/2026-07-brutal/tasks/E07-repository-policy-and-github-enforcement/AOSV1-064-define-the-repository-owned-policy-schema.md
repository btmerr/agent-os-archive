---
id: AOSV1-064
title: "Define the repository-owned policy schema"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-002
  - AOSV1-004
review_findings:
  - F17
  - F31
---

# AOSV1-064 — Define the repository-owned policy schema

## Objective

Create .agentos/policy.yaml for security, verification, review, delivery, budgets, and protected areas.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F17`, `F31` and is ordered in phase 2 with priority P1.

## Included scope

- Cover readable/writable paths, protected paths, network egress, secrets, runtimes, required verification, reviewer tier/independence, human approval, auto-merge, budgets, and exceptions.
- Version the schema and define inheritance.
- Keep defaults safe and concise.

## Acceptance criteria

- [ ] A repository can express the full trust policy without editing prompts.
- [ ] Unknown fields and unsupported requirements fail clearly.
- [ ] Policy examples cover low- and high-risk repositories.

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

`AOSV1-002`, `AOSV1-004`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
