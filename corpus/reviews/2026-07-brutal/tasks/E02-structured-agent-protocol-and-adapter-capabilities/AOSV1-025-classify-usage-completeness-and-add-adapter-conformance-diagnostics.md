---
id: AOSV1-025
title: "Classify usage completeness and add adapter conformance diagnostics"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-017
  - AOSV1-018
  - AOSV1-021
  - AOSV1-022
  - AOSV1-023
  - AOSV1-024
review_findings:
  - F17
  - F19
  - F23
  - F35
---

# AOSV1-025 — Classify usage completeness and add adapter conformance diagnostics

## Objective

Stop treating missing token and cost fields as zero and make adapter observability quality visible.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F17`, `F19`, `F23`, `F35` and is ordered in phase 1 with priority P0.

## Included scope

- Classify usage as exact, estimated, partial, or unknown.
- Add adapter protocol, identity, auth, usage, and containment probes to doctor.
- Generate a support matrix from probe results.
- Prevent cost-aware routing from using incomplete records without uncertainty penalties.

## Acceptance criteria

- [ ] Mission and lifetime reports expose completeness alongside totals.
- [ ] Doctor identifies broken parsers, unsupported versions, and missing capabilities.
- [ ] Adapter conformance results are saved as evidence and tested in CI.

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

`AOSV1-017`, `AOSV1-018`, `AOSV1-021`, `AOSV1-022`, `AOSV1-023`, `AOSV1-024`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F19:** Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.
- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
