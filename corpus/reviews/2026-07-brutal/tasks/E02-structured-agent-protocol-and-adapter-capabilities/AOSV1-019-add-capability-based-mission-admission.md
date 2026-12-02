---
id: AOSV1-019
title: "Add capability-based mission admission"
epic: E02
epic_name: "Structured agent protocol and adapter capabilities"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-018
review_findings:
  - F05
  - F17
  - F31
---

# AOSV1-019 — Add capability-based mission admission

## Objective

Fail closed before approval or execution when the selected engine/runtime cannot satisfy the mission’s declared policy.

## Why this exists

This task implements part of **Structured agent protocol and adapter capabilities**. It addresses review finding(s) `F05`, `F17`, `F31` and is ordered in phase 1 with priority P0.

## Included scope

- Compare mission requirements against engine and runtime manifests.
- Explain every incompatibility in the approval card.
- Offer only policy-preserving alternative routes.
- Prevent reviewer selection when provider independence cannot be verified.

## Acceptance criteria

- [ ] An incompatible mission cannot enter RUNNING.
- [ ] Operator overrides are explicit, digest-bound policy exceptions rather than silent downgrades.
- [ ] Admission behavior is deterministic and fully tested.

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

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F31:** Repository-owned policy and native GitHub checks should enforce protected paths, network, verification, review, and delivery rules.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
