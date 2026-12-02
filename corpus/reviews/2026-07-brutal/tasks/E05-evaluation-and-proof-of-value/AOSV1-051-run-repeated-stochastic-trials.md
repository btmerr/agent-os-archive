---
id: AOSV1-051
title: "Run repeated stochastic trials"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-049
  - AOSV1-050
review_findings:
  - F23
  - F29
  - F35
---

# AOSV1-051 — Run repeated stochastic trials

## Objective

Measure variance rather than treating one successful mission as proof.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F23`, `F29`, `F35` and is ordered in phase 2 with priority P1.

## Included scope

- Run multiple seeds or independent sessions per task/configuration.
- Control model, prompt, runtime, policy, and repository inputs.
- Report distributions, confidence intervals, and tail failures.
- Retain failed worktrees and evidence for diagnosis.

## Acceptance criteria

- [ ] Reported success rates include sample size and uncertainty.
- [ ] A routing recommendation cannot rely on a single run.
- [ ] Rare catastrophic failures are surfaced rather than averaged away.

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

`AOSV1-049`, `AOSV1-050`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
