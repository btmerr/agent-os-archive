---
id: AOSV1-049
title: "Build a representative real-task corpus"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-048
review_findings:
  - F23
  - F29
---

# AOSV1-049 — Build a representative real-task corpus

## Objective

Assemble versioned tasks across bug fixes, features, migrations, refactors, documentation, UI, security-sensitive changes, and ambiguous product work.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F23`, `F29` and is ordered in phase 2 with priority P1.

## Included scope

- Include multiple repositories, languages, and project sizes.
- Define observable success criteria and hidden tests where appropriate.
- Preserve realistic repository instructions and history.
- Prevent the corpus from becoming tailored to one engine.

## Acceptance criteria

- [ ] Each task has a reproducible starting commit and independent expected outcome.
- [ ] The corpus includes both small surgical tasks and multi-file changes.
- [ ] Task authorship and later exposure to models are tracked.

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

`AOSV1-048`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
