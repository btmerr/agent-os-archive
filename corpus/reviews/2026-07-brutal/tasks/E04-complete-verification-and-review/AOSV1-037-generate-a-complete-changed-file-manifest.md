---
id: AOSV1-037
title: "Generate a complete changed-file manifest"
epic: E04
epic_name: "Complete verification and review"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-004
  - AOSV1-013
review_findings:
  - F13
  - F14
  - F28
---

# AOSV1-037 — Generate a complete changed-file manifest

## Objective

Create one canonical manifest for every candidate head before verification or review.

## Why this exists

This task implements part of **Complete verification and review**. It addresses review finding(s) `F13`, `F14`, `F28` and is ordered in phase 1 with priority P0.

## Included scope

- List added, modified, deleted, renamed, copied, mode-changed, binary, generated, and submodule changes.
- Normalize paths and reject unsafe or ambiguous Git output.
- Bind the manifest to base commit and candidate head.
- Store the manifest as observed evidence.

## Acceptance criteria

- [ ] Every delivered byte is represented in the manifest.
- [ ] Manifest generation failure blocks the pipeline.
- [ ] The reviewer and verifier consume the same manifest digest.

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

- `agentos/overseer.py`
- `agentos/runner/verify.py`
- `agentos/review/`
- `agentos/evidence.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-004`, `AOSV1-013`

## Traceability

- **F13:** The independent reviewer can currently approve a truncated diff and therefore incomplete evidence.
- **F14:** A git diff failure can be converted into an empty review input instead of a blocking failure.
- **F28:** Review must be complete and fail closed through a full manifest, hashes, deterministic chunks, coverage aggregation, and exact binding.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
