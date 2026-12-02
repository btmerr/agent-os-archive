---
id: AOSV1-022
title: "Harden the legacy CLI fallback contract"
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
  - F34
---

# AOSV1-022 — Harden the legacy CLI fallback contract

## Objective

Retain direct CLI adapters only as explicit compatibility fallbacks with pinned, probed behavior.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F17`, `F18`, `F34` and is ordered in phase 1 with priority P0.

## Included scope

- Version-gate argv flags and stream parsers.
- Isolate config directories and disable ambient plugins, hooks, rules, and sharing.
- Record all known limitations in the capability manifest.
- Provide a probe command that validates an installed CLI before use.

## Acceptance criteria

- [ ] Unsupported versions fail before a mission starts.
- [ ] Fallback adapters never claim structured capabilities they do not have.
- [ ] Prompt, credentials, and mission content are not exposed through process listings or ambient config.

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
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
