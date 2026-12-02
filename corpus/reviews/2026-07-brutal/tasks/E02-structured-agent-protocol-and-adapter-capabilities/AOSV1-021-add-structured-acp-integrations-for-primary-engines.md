---
id: AOSV1-021
title: "Add structured ACP integrations for primary engines"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-020
review_findings:
  - F18
  - F34
---

# AOSV1-021 — Add structured ACP integrations for primary engines

## Objective

Implement or adopt ACP-compatible integrations for Codex, Claude Code, and OpenCode where supported, without weakening official authentication paths.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F18`, `F34` and is ordered in phase 1 with priority P0.

## Included scope

- Use registry or adapter discovery rather than hard-coded executable paths where practical.
- Preserve provider-sanctioned authentication.
- Normalize session resume, permission, usage, and final-result behavior.
- Document gaps where a provider still requires the legacy CLI path.

## Acceptance criteria

- [ ] Each engine has a tested structured path or an explicit unsupported reason.
- [ ] The structured path reports more reliable events than the legacy parser.
- [ ] Engine upgrades are caught by compatibility tests.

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

`AOSV1-020`

## Traceability

- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
