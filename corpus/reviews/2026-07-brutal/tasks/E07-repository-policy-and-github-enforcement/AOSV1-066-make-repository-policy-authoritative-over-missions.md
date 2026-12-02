---
id: AOSV1-066
title: "Make repository policy authoritative over missions"
epic: E07
epic_name: "Repository policy and GitHub enforcement"
priority: P1
phase: 2
status: proposed
dependencies:
  - AOSV1-065
review_findings:
  - F02
  - F05
  - F31
---

# AOSV1-066 — Make repository policy authoritative over missions

## Objective

Prevent mission text or executor prompts from superseding repository security and governance rules.

## Why this exists

This task implements part of **Repository policy and GitHub enforcement**. It addresses review finding(s) `F02`, `F05`, `F31` and is ordered in phase 2 with priority P1.

## Included scope

- Remove language implying a mission automatically supersedes repository instructions.
- Classify repository instructions into policy, process guidance, and agent suggestions.
- Require an explicit separately approved policy-exception artifact for any weakening.
- Bind the exception scope and expiry.

## Acceptance criteria

- [ ] A mission cannot silently widen paths, network, runtime, reviewer, or delivery authority beyond policy.
- [ ] Policy exceptions are conspicuous and digest-bound.
- [ ] Expired or stale exceptions fail closed.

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

- `agentos/policy.py`
- `.agentos/`
- `.github/`
- `agentos/server.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-065`

## Traceability

- **F02:** The one-digest approval model, exact base commit, observed facts, and exact-head delivery are core strengths that must not regress.
- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
