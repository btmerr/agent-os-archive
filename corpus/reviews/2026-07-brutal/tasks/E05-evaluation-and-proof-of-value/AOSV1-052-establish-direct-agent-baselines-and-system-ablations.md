---
id: AOSV1-052
title: "Establish direct-agent baselines and system ablations"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-051
review_findings:
  - F23
  - F24
  - F29
---

# AOSV1-052 — Establish direct-agent baselines and system ablations

## Objective

Compare Agent OS against the same agents used directly and against simplified versions of the control loop.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F23`, `F24`, `F29` and is ordered in phase 2 with priority P1.

## Included scope

- Baseline direct Claude, Codex, OpenCode, or other supported engines on the same tasks.
- Ablate planning, digest approval, runtime policy, independent review, auto-fix, memory, and routing separately.
- Measure coordination overhead as well as quality.

## Acceptance criteria

- [ ] The project can state which Agent OS layers materially improve outcomes.
- [ ] Complexity with no measurable benefit becomes a removal candidate.
- [ ] Comparisons use equal model and task inputs where possible.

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

`AOSV1-051`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F24:** Multi-agent launch, worktrees, task boards, dependency chains, remote control, PR creation, CI loops, and phone monitoring are becoming commodity features.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
