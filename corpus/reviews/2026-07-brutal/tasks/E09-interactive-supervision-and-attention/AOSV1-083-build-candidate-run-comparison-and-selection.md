---
id: AOSV1-083
title: "Build candidate-run comparison and selection"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-037
  - AOSV1-043
  - AOSV1-048
  - AOSV1-052
  - AOSV1-078
  - AOSV1-082
review_findings:
  - F23
  - F24
  - F29
  - F33
---

# AOSV1-083 — Build candidate-run comparison and selection

## Objective

Compare multiple implementations against the same mission using observed evidence rather than model self-promotion.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F23`, `F24`, `F29`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Compare manifest, verification, review, policy, cost, latency, complexity, and operator notes.
- Require an explicit selection decision.
- Preserve rejected candidates and rationale.
- Re-verify or integrate if selection changes the head.

## Acceptance criteria

- [ ] Selection is bound to an exact candidate head.
- [ ] The UI distinguishes objective evidence from model summaries.
- [ ] Evaluation can measure whether multi-candidate runs are worth their cost.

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

- `agentos/attention.py`
- `agentos/service.py`
- `agentos/server.py`
- `agentos/web/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-037`, `AOSV1-043`, `AOSV1-048`, `AOSV1-052`, `AOSV1-078`, `AOSV1-082`

## Traceability

- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F24:** Multi-agent launch, worktrees, task boards, dependency chains, remote control, PR creation, CI loops, and phone monitoring are becoming commodity features.
- **F29:** Agent OS needs a controlled evaluation program with real tasks, adversarial tasks, repeated trials, baselines, ablations, and outcome metrics.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
