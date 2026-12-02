---
id: AOSV1-044
title: "Add deterministic policy checks before model review"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-038
review_findings:
  - F05
  - F28
  - F31
---

# AOSV1-044 — Add deterministic policy checks before model review

## Objective

Catch objective scope, path, size, secret, license, generated-file, dependency, and protected-area violations without spending a reviewer turn.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F05`, `F28`, `F31` and is ordered in phase 1 with priority P0.

## Included scope

- Define policy check interfaces and stable findings.
- Run checks against the complete manifest and runtime evidence.
- Keep model review focused on semantic correctness and mission fit.
- Record all checks in Evidence.

## Acceptance criteria

- [ ] Deterministic violations always block before LLM review.
- [ ] Checks are reproducible from the evidence pack.
- [ ] Policy-check failures never consume model fix budget as phantom reviewer defects.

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

- `agentos/overseer.py`
- `agentos/runner/verify.py`
- `agentos/review/`
- `agentos/evidence.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-037`, `AOSV1-038`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
