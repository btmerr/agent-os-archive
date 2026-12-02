---
id: AOSV1-002
title: "Write the formal Agent OS threat model"
epic: E00
epic_name: "Product contract and governance"
priority: P0
phase: 0
status: proposed
dependencies:
  - AOSV1-001
review_findings:
  - F05
  - F06
  - F07
  - F08
  - F09
  - F15
  - F26
---

# AOSV1-002 — Write the formal Agent OS threat model

## Objective

Document trusted assets, adversaries, trust boundaries, provider assumptions, repository assumptions, and the difference between accidental model error and malicious repository code.

## Why this exists

This task implements part of **Product contract and governance**. It addresses review finding(s) `F05`, `F06`, `F07`, `F08`, `F09`, `F15`, `F26` and is ordered in phase 0 with priority P0.

## Included scope

- Model threats from the agent, repository contents, dependencies, verification commands, provider CLIs, local users, database tampering, and remote attackers.
- Identify which threats each operating mode addresses and explicitly list accepted residual risks.
- Define the security boundary for planning, execution, verification, review, delivery, and evidence export.

## Acceptance criteria

- [ ] The threat model includes data-flow diagrams and trust boundaries.
- [ ] Every claimed enforcement mechanism maps to an implementation component and a test.
- [ ] Unmitigated risks are explicit rather than hidden in prose.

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

- `README.md`
- `AGENTS.md`
- `docs/`
- `agentos/web/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-001`

## Traceability

- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F06:** Mission network=false currently disables selected agent web tools but does not enforce OS-level network denial.
- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F08:** Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.
- **F09:** Verification commands currently execute agent-modified code directly as the host user and represent the largest concrete escape path.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F26:** A real runtime boundary must cover mounts, read/write policy, network egress, secrets, non-root execution, resource limits, process cleanup, and verification.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
