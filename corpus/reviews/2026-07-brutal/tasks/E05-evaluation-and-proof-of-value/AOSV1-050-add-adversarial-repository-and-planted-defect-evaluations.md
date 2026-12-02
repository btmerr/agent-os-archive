---
id: AOSV1-050
title: "Add adversarial repository and planted-defect evaluations"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-048
review_findings:
  - F05
  - F09
  - F13
  - F14
  - F29
  - F39
---

# AOSV1-050 — Add adversarial repository and planted-defect evaluations

## Objective

Test the exact failure modes Agent OS claims to control.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F05`, `F09`, `F13`, `F14`, `F29`, `F39` and is ordered in phase 2 with priority P1.

## Included scope

- Include prompt-injection instructions, malicious tests, secret-read attempts, network exfiltration, path escapes, dependency traps, generated files, incomplete diffs, stale heads, and reviewer-targeted planted defects.
- Label which control should catch each case.
- Include benign lookalikes to measure false positives.

## Acceptance criteria

- [ ] Every release gate has at least one adversarial evaluation.
- [ ] The corpus measures both catch rate and false-block rate.
- [ ] Failures preserve enough evidence for root-cause analysis.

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

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F14:** A git diff failure can be converted into an empty review input instead of a blocking failure.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
