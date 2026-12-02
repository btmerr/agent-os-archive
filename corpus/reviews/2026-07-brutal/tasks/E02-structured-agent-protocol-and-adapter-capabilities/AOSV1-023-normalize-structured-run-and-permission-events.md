---
id: AOSV1-023
title: "Normalize structured run and permission events"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-020
  - AOSV1-021
  - AOSV1-022
review_findings:
  - F04
  - F17
  - F18
  - F33
---

# AOSV1-023 — Normalize structured run and permission events

## Objective

Create one provider-neutral event vocabulary for agent messages, tool calls, permission requests, progress, usage, errors, completion, and cancellation.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F04`, `F17`, `F18`, `F33` and is ordered in phase 1 with priority P0.

## Included scope

- Map ACP and legacy events into the common schema.
- Separate observed transport events from model-authored narration.
- Persist event source, sequence, timestamp, engine version, and raw reference.
- Support operator answers without provider-specific UI branches.

## Acceptance criteria

- [ ] All cockpit streams and evidence packs consume the normalized schema.
- [ ] Out-of-order, duplicate, and malformed events are handled deterministically.
- [ ] Raw data remains available for audit without polluting the canonical event model.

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

- `agentos/runner/`
- `agentos/oracle/`
- `agentos/adapters/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-020`, `AOSV1-021`, `AOSV1-022`

## Traceability

- **F04:** The local-first cockpit, attention queue, mobile/desktop parity, receipts, and read-only GET architecture are meaningful current strengths.
- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.
- **F33:** Interactive supervision should support pause, resume, steer, answer, request evidence, checkpoint, fork, reroute, escalate, compare, and terminate.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
