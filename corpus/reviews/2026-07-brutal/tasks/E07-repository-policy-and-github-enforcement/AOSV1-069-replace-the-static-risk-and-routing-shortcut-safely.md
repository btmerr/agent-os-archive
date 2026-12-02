---
id: AOSV1-069
title: "Replace the static risk and routing shortcut safely"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-067
review_findings:
  - F19
  - F35
---

# AOSV1-069 — Replace the static risk and routing shortcut safely

## Objective

Remove the btmerr/agent-os-v1 low-risk special case and relabel current routing as a static advisory policy until evaluation-backed routing exists.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F19`, `F35` and is ordered in phase 2 with priority P1.

## Included scope

- Delete repository-identity risk shortcuts.
- Rename UI and docs to static policy recommendation.
- Add explicit override reasons and warning copy.
- Keep selection digest-bound.

## Acceptance criteria

- [ ] The home repository receives risk based on paths and policy.
- [ ] No UI implies learned or optimal routing.
- [ ] Existing missions remain readable through compatibility code.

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

`AOSV1-067`

## Traceability

- **F19:** Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
