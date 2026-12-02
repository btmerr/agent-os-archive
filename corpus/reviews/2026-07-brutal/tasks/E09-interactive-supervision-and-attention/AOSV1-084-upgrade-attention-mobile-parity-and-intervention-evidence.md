---
id: AOSV1-084
title: "Upgrade attention, mobile parity, and intervention evidence"
epic: E09
epic_name: "Interactive supervision and attention"
priority: P2
phase: 3
status: proposed
dependencies:
  - AOSV1-031
  - AOSV1-032
  - AOSV1-047
  - AOSV1-078
  - AOSV1-079
  - AOSV1-080
  - AOSV1-081
  - AOSV1-082
  - AOSV1-083
review_findings:
  - F04
  - F12
  - F33
---

# AOSV1-084 — Upgrade attention, mobile parity, and intervention evidence

## Objective

Make high-signal decisions easy from phone or desktop without increasing approval fatigue.

## Why this exists

This task implements part of **Interactive supervision and attention**. It addresses review finding(s) `F04`, `F12`, `F33` and is ordered in phase 3 with priority P2.

## Included scope

- Move since-last-look state to a server-side, cross-device projection.
- Batch low-priority notifications, support quiet hours, and rank decisions by risk and blocked value.
- Keep all UI surfaces semantically aligned.
- Include intervention and attention history in evidence packs.

## Acceptance criteria

- [ ] The operator sees only actionable, evidence-rich interruptions by default.
- [ ] Phone actions have the same authority and safeguards as desktop actions.
- [ ] Notification retries do not duplicate decisions or effects.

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

`AOSV1-031`, `AOSV1-032`, `AOSV1-047`, `AOSV1-078`, `AOSV1-079`, `AOSV1-080`, `AOSV1-081`, `AOSV1-082`, `AOSV1-083`

## Traceability

- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F12:** External effects and idempotency need a durable outbox and restart-safe workers rather than process-local coordination alone.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
