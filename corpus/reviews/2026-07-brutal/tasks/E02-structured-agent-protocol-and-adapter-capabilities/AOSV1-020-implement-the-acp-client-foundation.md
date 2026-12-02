---
id: AOSV1-020
title: "Implement the ACP client foundation"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-018
review_findings:
  - F17
  - F18
---

# AOSV1-020 — Implement the ACP client foundation

## Objective

Use ACP or an equivalent structured protocol for session lifecycle, messages, tool activity, permissions, and terminal events.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F17`, `F18` and is ordered in phase 1 with priority P0.

## Included scope

- Implement connection, initialization, capability negotiation, session creation, prompt turns, cancellation, and event streaming.
- Keep runtime isolation independent from the agent protocol.
- Persist structured session identifiers and event provenance.

## Acceptance criteria

- [ ] A reference ACP agent completes planning and execution through the shared client.
- [ ] No provider-specific stdout parser is required for supported structured events.
- [ ] Protocol errors produce stable observed outcomes and fallbacks.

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

`AOSV1-018`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
