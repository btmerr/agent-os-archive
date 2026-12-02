---
id: AOSV1-018
title: "Define the engine capability manifest schema"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-003
  - AOSV1-006
review_findings:
  - F17
  - F18
---

# AOSV1-018 — Define the engine capability manifest schema

## Objective

Replace implicit booleans and provider-specific assumptions with a typed, versioned capability description.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F17`, `F18` and is ordered in phase 1 with priority P0.

## Included scope

- Cover structured events, resume, permission requests, provider identity, model identity, usage reporting, read/write containment, network containment, auth posture, review eligibility, and supported runtimes.
- Distinguish exact, partial, unknown, unsupported, and externally enforced capabilities.
- Bind the resolved manifest to each Run and Review.

## Acceptance criteria

- [ ] Every adapter emits a validated manifest.
- [ ] Unknown capability never satisfies a required mission policy.
- [ ] Capabilities include adapter and provider CLI version provenance.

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

`AOSV1-003`, `AOSV1-006`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
