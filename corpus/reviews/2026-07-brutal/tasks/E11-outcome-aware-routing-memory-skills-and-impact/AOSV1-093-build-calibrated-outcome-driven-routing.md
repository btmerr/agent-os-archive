---
id: AOSV1-093
title: "Build calibrated outcome-driven routing"
epic: E11
epic_name: "Outcome-aware routing, memory, skills, and impact"
priority: P2
phase: 4
status: proposed
dependencies:
  - AOSV1-048
  - AOSV1-049
  - AOSV1-051
  - AOSV1-052
  - AOSV1-053
  - AOSV1-054
  - AOSV1-055
  - AOSV1-092
review_findings:
  - F19
  - F23
  - F29
  - F35
---

# AOSV1-093 — Build calibrated outcome-driven routing

## Objective

Use evaluation and production outcome data to recommend planner effort, executor, runtime, reviewer tier, and parallelism transparently.

## Why this exists

This task implements part of **Outcome-aware routing, memory, skills, and impact**. It addresses review finding(s) `F19`, `F23`, `F29`, `F35` and is ordered in phase 4 with priority P2.

## Included scope

- Define task features and minimum sample requirements.
- Use simple calibrated rules or statistical models before opaque optimization.
- Penalize uncertainty, recent provider failures, incomplete cost, and policy risk.
- Support offline backtesting and shadow recommendations.

## Acceptance criteria

- [ ] No learned route is activated without held-out improvement.
- [ ] Recommendations expose evidence, confidence, and alternatives.
- [ ] Operator overrides remain explicit and measurable.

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

- `agentos/routing.py`
- `agentos/memory.py`
- `agentos/skillscan.py`
- `agentos/impact.py`
- `agentos/scoreboard.py`
- `evals/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-048`, `AOSV1-049`, `AOSV1-051`, `AOSV1-052`, `AOSV1-053`, `AOSV1-054`, `AOSV1-055`, `AOSV1-092`

## Traceability

- **F19:** Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.
- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
