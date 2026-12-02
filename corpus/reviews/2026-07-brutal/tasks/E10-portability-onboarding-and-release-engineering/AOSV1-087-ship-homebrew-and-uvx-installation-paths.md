---
id: AOSV1-087
title: "Ship Homebrew and uvx installation paths"
epic: E10
epic_name: "Portability, onboarding, and release engineering"
priority: P1
phase: 3
status: proposed
dependencies:
  - AOSV1-085
  - AOSV1-086
review_findings:
  - F34
---

# AOSV1-087 — Ship Homebrew and uvx installation paths

## Objective

Provide repeatable, signed installation and upgrade mechanisms suitable for a public alpha.

## Why this exists

This task implements part of **Portability, onboarding, and release engineering**. It addresses review finding(s) `F34` and is ordered in phase 3 with priority P1.

## Included scope

- Package all web assets and schemas correctly.
- Publish Homebrew formula/tap and uvx-compatible package.
- Check Python, Git, runtime provider, and engine prerequisites.
- Document uninstall and state preservation.

## Acceptance criteria

- [ ] A new macOS user can install with one documented command.
- [ ] A Python user can trial through uvx without cloning the repo.
- [ ] Package tests catch missing assets and incompatible versions.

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

`AOSV1-085`, `AOSV1-086`

## Traceability

- **F34:** The product needs portable macOS/Linux runtime support, simple packaging, engine/auth detection, a demo mission, and first success in under fifteen minutes.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
