---
id: AOSV1-088
title: "Detect engines, versions, authentication, and capabilities on first run"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-018
  - AOSV1-021
  - AOSV1-022
  - AOSV1-024
  - AOSV1-025
  - AOSV1-085
review_findings:
  - F17
  - F18
  - F34
---

# AOSV1-088 — Detect engines, versions, authentication, and capabilities on first run

## Objective

Replace manual executable assumptions with guided discovery and honest readiness checks.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F17`, `F18`, `F34` and is ordered in phase 3 with priority P1.

## Included scope

- Probe installed ACP agents and legacy CLIs.
- Detect provider-sanctioned authentication without exposing secrets.
- Run capability and compatibility probes.
- Recommend valid engine/runtime combinations.

## Acceptance criteria

- [ ] First-run output distinguishes installed, authenticated, compatible, isolated, and review-eligible.
- [ ] Broken or unsupported versions have actionable remediation.
- [ ] Discovery results feed the capability support matrix.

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

- `pyproject.toml`
- `agentos/cli.py`
- `agentos/doctor.py`
- `agentos/config.py`
- `tools/`
- `docs/`
- `tests/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-018`, `AOSV1-021`, `AOSV1-022`, `AOSV1-024`, `AOSV1-025`, `AOSV1-085`

## Traceability

- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F18:** ACP or an equivalent structured agent protocol should become the preferred integration seam, with legacy CLI adapters as fallbacks.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
