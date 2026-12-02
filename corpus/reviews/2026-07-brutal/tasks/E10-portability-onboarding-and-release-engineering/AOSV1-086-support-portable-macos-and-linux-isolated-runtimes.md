---
id: AOSV1-086
title: "Support portable macOS and Linux isolated runtimes"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-006
  - AOSV1-007
  - AOSV1-008
  - AOSV1-009
  - AOSV1-085
review_findings:
  - F05
  - F26
  - F34
---

# AOSV1-086 — Support portable macOS and Linux isolated runtimes

## Objective

Make the safe execution path work on the two primary developer operating systems without relying on deprecated macOS-only mechanisms.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F05`, `F26`, `F34` and is ordered in phase 3 with priority P1.

## Included scope

- Use the RuntimeProvider abstraction for platform selection.
- Support OCI locally and document optional VM or remote providers.
- Keep trusted-host compatibility separate.
- Run cross-platform CI for core workflow and verifier code.

## Acceptance criteria

- [ ] The same mission policy has equivalent enforced semantics on supported platforms.
- [ ] Unsupported controls fail closed rather than silently degrading.
- [ ] The support matrix identifies platform-specific limits.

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

`AOSV1-006`, `AOSV1-007`, `AOSV1-008`, `AOSV1-009`, `AOSV1-085`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.
- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
