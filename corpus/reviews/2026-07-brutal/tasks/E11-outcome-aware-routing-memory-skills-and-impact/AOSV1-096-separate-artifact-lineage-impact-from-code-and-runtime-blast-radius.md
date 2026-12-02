---
id: AOSV1-096
title: "Separate artifact lineage impact from code and runtime blast radius"
epic: E11
epic_name: "Outcome-aware routing, memory, skills, and impact"
priority: P2
phase: 4
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-048
  - AOSV1-055
  - AOSV1-067
review_findings:
  - F22
  - F29
  - F36
---

# AOSV1-096 — Separate artifact lineage impact from code and runtime blast radius

## Objective

Rename the existing projection accurately and add source dependency, API consumer, migration, deployment, and runtime impact analysis as distinct evidence layers.

## Why this exists

This task implements part of **Outcome-aware routing, memory, skills, and impact**. It addresses review finding(s) `F22`, `F29`, `F36` and is ordered in phase 4 with priority P2.

## Included scope

- Keep artifact graph closure as provenance impact.
- Add language-aware or build-system-aware source dependency analysis.
- Map protected paths, runtime components, data migrations, and deploy surfaces.
- Expose confidence and missing-analysis conditions.

## Acceptance criteria

- [ ] No UI presents artifact closure as complete code impact.
- [ ] Impact evidence influences risk but cannot override policy.
- [ ] Evaluations measure false negatives and false positives.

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

`AOSV1-037`, `AOSV1-048`, `AOSV1-055`, `AOSV1-067`

## Traceability

- **F22:** Current impact analysis is artifact-graph closure, not source dependency or runtime blast-radius analysis.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F36:** Memory, skills, impact analysis, and scoreboards should become outcome-aware intelligence only after safety and evaluation foundations exist.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
