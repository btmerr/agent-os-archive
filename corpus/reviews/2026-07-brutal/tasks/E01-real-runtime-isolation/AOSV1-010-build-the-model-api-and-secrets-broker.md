---
id: AOSV1-010
title: "Build the model API and secrets broker"
epic: E01
epic_name: "Real runtime isolation"
priority: P0
phase: 1
status: proposed
dependencies:
  - AOSV1-008
  - AOSV1-009
review_findings:
  - F07
  - F17
  - F26
---

# AOSV1-010 — Build the model API and secrets broker

## Objective

Let isolated runtimes use provider services without exposing broad host credentials or unrestricted network access.

## Why this exists

This task implements part of **Real runtime isolation**. It addresses review finding(s) `F07`, `F17`, `F26` and is ordered in phase 1 with priority P0.

## Included scope

- Proxy model API traffic through a host or remote broker.
- Issue short-lived mission-scoped credentials or opaque tokens.
- Prevent the agent from enumerating unrelated provider credentials, SSH keys, keychain items, or environment secrets.
- Redact secrets from argv, logs, graph artifacts, and evidence exports.

## Acceptance criteria

- [ ] A sandboxed agent can call only the approved provider endpoint.
- [ ] The agent cannot read the underlying long-lived credential.
- [ ] Credential revocation terminates or blocks the mission without restarting Agent OS.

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

- `agentos/runtime/`
- `agentos/runner/`
- `agentos/service.py`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-008`, `AOSV1-009`

## Traceability

- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F17:** The engine adapter seam is too thin; important capabilities and safety properties are implicit and provider-specific.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
