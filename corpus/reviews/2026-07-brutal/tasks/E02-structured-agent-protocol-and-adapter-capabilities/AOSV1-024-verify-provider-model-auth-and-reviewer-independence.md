---
id: AOSV1-024
title: "Verify provider, model, auth, and reviewer independence"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-018
  - AOSV1-023
review_findings:
  - F17
  - F18
  - F25
  - F28
---

# AOSV1-024 — Verify provider, model, auth, and reviewer independence

## Objective

Make review independence and sanctioned authentication an observed capability rather than a naming convention.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F17`, `F18`, `F25`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- Resolve the actual provider and model behind each session where possible.
- Record authentication mechanism and whether it is provider-sanctioned.
- Detect same-provider execution and review even when routed through a meta-harness.
- Fail closed when independence is unknown and policy requires it.

## Acceptance criteria

- [ ] A reviewer cannot be labeled independent solely because its adapter name differs.
- [ ] OpenCode or other opaque providers are excluded when underlying identity is unknown.
- [ ] Evidence packs include the identity basis and uncertainty.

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

`AOSV1-018`, `AOSV1-023`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
