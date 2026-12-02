---
id: AOSV1-095
title: "Create the skill promotion pipeline from successful work"
epic: E11
epic_name: "Outcome-aware routing, memory, skills, and impact"
priority: P2
phase: 4
status: proposed
dependencies:
  - AOSV1-048
  - AOSV1-052
  - AOSV1-055
  - AOSV1-094
review_findings:
  - F21
  - F29
  - F36
---

# AOSV1-095 — Create the skill promotion pipeline from successful work

## Objective

Turn skill candidates into executable, versioned, tested workflows only after repeated successful outcomes demonstrate value.

## Why this exists

This task implements part of **Outcome-aware routing, memory, skills, and impact**. It addresses review finding(s) `F21`, `F29`, `F36` and is ordered in phase 4 with priority P2.

## Included scope

- Require successful missions, stable inputs/outputs, and measurable repetition.
- Extract a candidate workflow and generate a reviewable skill package.
- Add tests, provenance, versioning, rollback, and adoption/dismissal decisions.
- Benchmark the skill against no-skill baselines before promotion.

## Acceptance criteria

- [ ] Token overlap alone cannot promote a skill.
- [ ] Every skill traces to teaching missions and measured benefit.
- [ ] A degraded skill is automatically flagged or rolled back.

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

`AOSV1-048`, `AOSV1-052`, `AOSV1-055`, `AOSV1-094`

## Traceability

- **F21:** Skill discovery is repeated-token clustering and does not yet extract, validate, generate, or benchmark executable skills.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F36:** Memory, skills, impact analysis, and scoreboards should become outcome-aware intelligence only after safety and evaluation foundations exist.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
