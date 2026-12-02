---
id: AOSV1-067
title: "Implement protected-path and evidence-based risk rules"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-064
  - AOSV1-065
review_findings:
  - F19
  - F31
  - F35
---

# AOSV1-067 — Implement protected-path and evidence-based risk rules

## Objective

Replace the current home-repository shortcut with a transparent blast-radius model.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F19`, `F31`, `F35` and is ordered in phase 2 with priority P1.

## Included scope

- Mark auth, payments, migrations, deployment, CI, policy, Agent OS runtime, and security controls as high-impact by default.
- Use repository policy, path sensitivity, change type, runtime mode, network, and mission size.
- Expose the evidence and uncertainty behind the tier.
- Allow stricter repository overrides.

## Acceptance criteria

- [ ] Changes to Agent OS authority and sandbox code are never automatically low risk because of repository identity.
- [ ] Risk tier is deterministic and testable.
- [ ] Routing and approval surfaces show why the tier was assigned.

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

`AOSV1-064`, `AOSV1-065`

## Traceability

- **F19:** Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
