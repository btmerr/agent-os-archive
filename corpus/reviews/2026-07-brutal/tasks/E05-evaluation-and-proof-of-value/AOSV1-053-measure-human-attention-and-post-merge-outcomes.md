---
id: AOSV1-053
title: "Measure human attention and post-merge outcomes"
epic: E05
epic_name: "Evaluation and proof of value"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-048
  - AOSV1-049
review_findings:
  - F04
  - F23
  - F29
---

# AOSV1-053 — Measure human attention and post-merge outcomes

## Objective

Track the scarce resource Agent OS claims to manage: operator attention and downstream trust.

## Why this exists

This task implements part of **Evaluation and proof of value**. It addresses review finding(s) `F04`, `F23`, `F29` and is ordered in phase 2 with priority P1.

## Included scope

- Record interruption count, decision latency, review minutes, manual fixes, steering turns, and abandoned work.
- Follow merged changes for reverts, fix-forward PRs, incidents, and later defect discovery.
- Separate operator confidence from objective correctness.

## Acceptance criteria

- [ ] The scoreboard can report human minutes per accepted outcome.
- [ ] Post-merge defects feed back into evaluation labels.
- [ ] Approval speed is never treated as quality by itself.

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

`AOSV1-048`, `AOSV1-049`

## Traceability

- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
