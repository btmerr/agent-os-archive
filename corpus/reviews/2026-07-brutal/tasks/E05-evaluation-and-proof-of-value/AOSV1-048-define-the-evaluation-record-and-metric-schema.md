---
id: AOSV1-048
title: "Define the evaluation record and metric schema"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-004
review_findings:
  - F23
  - F29
  - F35
---

# AOSV1-048 — Define the evaluation record and metric schema

## Objective

Create a stable data model for tasks, trials, configurations, ground truth, outcomes, human interventions, defects, cost, latency, and policy events.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F23`, `F29`, `F35` and is ordered in phase 2 with priority P1.

## Included scope

- Separate operational mission artifacts from evaluation labels.
- Support repeated trials and configuration ablations.
- Record evaluator identity and confidence.
- Define leakage controls for held-out tasks.

## Acceptance criteria

- [ ] Every evaluation result can be traced to exact code, model, adapter, runtime, policy, and evidence.
- [ ] Metrics distinguish unknown from zero.
- [ ] The schema supports both offline corpus runs and production follow-up.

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

- `evals/`
- `agentos/scoreboard.py`
- `agentos/usage.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-004`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
