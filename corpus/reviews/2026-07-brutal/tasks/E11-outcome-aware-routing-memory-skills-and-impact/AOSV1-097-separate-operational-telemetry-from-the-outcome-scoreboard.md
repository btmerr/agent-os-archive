---
id: AOSV1-097
title: "Separate operational telemetry from the outcome scoreboard"
epic: E11
epic_name: "Outcome-aware routing, memory, skills, and impact"
priority: P2
phase: 4
status: proposed
dependencies:
  - AOSV1-048
  - AOSV1-053
  - AOSV1-054
  - AOSV1-055
review_findings:
  - F23
  - F29
  - F35
  - F36
---

# AOSV1-097 — Separate operational telemetry from the outcome scoreboard

## Objective

Rename the current scoreboard and build a second dashboard for correctness, escaped defects, review catches, reverts, attention, and cost per correct outcome.

## Why this exists

This task implements part of **Outcome-aware routing, memory, skills, and impact**. It addresses review finding(s) `F23`, `F29`, `F35`, `F36` and is ordered in phase 4 with priority P2.

## Included scope

- Preserve current mission/run/reviewer/usage telemetry as an operations view.
- Add evaluation and post-merge outcome metrics.
- Show sample sizes, confidence, and unknown data.
- Prevent routing from optimizing a vanity metric.

## Acceptance criteria

- [ ] Users can distinguish operational health from product effectiveness.
- [ ] Cost per merged PR is not conflated with cost per correct outcome.
- [ ] Dashboard metrics link back to exact missions and evaluation trials.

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

`AOSV1-048`, `AOSV1-053`, `AOSV1-054`, `AOSV1-055`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.
- **F36:** Memory, skills, impact analysis, and scoreboards should become outcome-aware intelligence only after safety and evaluation foundations exist.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
