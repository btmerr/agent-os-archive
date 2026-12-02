---
id: AOSV1-055
title: "Create release thresholds and continuous evaluation CI"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-051
  - AOSV1-052
  - AOSV1-053
  - AOSV1-054
review_findings:
  - F23
  - F29
  - F38
  - F39
---

# AOSV1-055 — Create release thresholds and continuous evaluation CI

## Objective

Turn the evaluation program into enforced release criteria with public methodology.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F23`, `F29`, `F38`, `F39` and is ordered in phase 2 with priority P1.

## Included scope

- Set minimum containment, correctness, review coverage, reviewer catch, verifier safety, workflow race, and evidence-integrity thresholds.
- Run a fast subset on every change and the full suite on release candidates.
- Publish methodology, sample sizes, known limitations, and regression history.
- Link the release dashboard to immutable results.

## Acceptance criteria

- [ ] A release cannot pass on unit tests alone.
- [ ] Threshold changes require an explicit reviewed decision.
- [ ] The seven release claims have independent CI evidence.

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

`AOSV1-051`, `AOSV1-052`, `AOSV1-053`, `AOSV1-054`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F38:** Nonessential expansion should be frozen until the stop-ship safety, correctness, completeness, and evaluation gates are satisfied.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
