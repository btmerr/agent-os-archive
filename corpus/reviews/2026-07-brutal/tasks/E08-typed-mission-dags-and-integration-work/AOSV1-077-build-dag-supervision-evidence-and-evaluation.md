---
id: AOSV1-077
title: "Build DAG supervision, evidence, and evaluation"
epic: E08
epic_name: "Typed mission DAGs and integration work"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-048
  - AOSV1-052
  - AOSV1-072
  - AOSV1-073
  - AOSV1-074
  - AOSV1-075
  - AOSV1-076
review_findings:
  - F23
  - F24
  - F29
  - F32
---

# AOSV1-077 — Build DAG supervision, evidence, and evaluation

## Objective

Give operators a comprehensible DAG view and prove decomposition helps rather than creating agent sprawl.

## Why this exists

This task implements part of **Typed mission DAGs and integration work**. It addresses review finding(s) `F23`, `F24`, `F29`, `F32` and is ordered in phase 3 with priority P2.

## Included scope

- Show dependencies, status, blockers, path overlap, cost, and integration readiness.
- Export a parent evidence pack with child commitments.
- Add anti-sprawl limits and decomposition metrics.
- Evaluate single-mission versus DAG performance.

## Acceptance criteria

- [ ] Operators can identify the next blocked or ready child immediately.
- [ ] Evidence reconstructs the complete parent outcome chain.
- [ ] DAGs are disabled for task classes where evaluation shows net harm.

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

- `agentos/mission.py`
- `agentos/workflow/`
- `agentos/oracle/`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-048`, `AOSV1-052`, `AOSV1-072`, `AOSV1-073`, `AOSV1-074`, `AOSV1-075`, `AOSV1-076`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F24:** Multi-agent launch, worktrees, task boards, dependency chains, remote control, PR creation, CI loops, and phone monitoring are becoming commodity features.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F32:** Large work should be represented as a typed dependency DAG with independently verified children and an explicit integration mission.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
