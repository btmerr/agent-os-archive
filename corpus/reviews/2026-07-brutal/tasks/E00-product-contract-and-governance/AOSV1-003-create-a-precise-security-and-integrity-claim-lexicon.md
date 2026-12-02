---
id: AOSV1-003
title: "Create a precise security and integrity claim lexicon"
epic: E00
epic_name: "Product contract and governance"
priority: P0
phase: 0
status: proposed
dependencies:
  - AOSV1-002
review_findings:
  - F03
  - F05
  - F06
  - F07
  - F08
  - F15
  - F39
---

# AOSV1-003 — Create a precise security and integrity claim lexicon

## Objective

Replace ambiguous words such as sandboxed, bounded, tamper-evident, independent, and network-off with defined terms tied to measurable guarantees.

## Why this exists

This task implements part of **Product contract and governance**. It addresses review finding(s) `F03`, `F05`, `F06`, `F07`, `F08`, `F15`, `F39` and is ordered in phase 0 with priority P0.

## Included scope

- Define trusted-host, write-contained, read-contained, egress-contained, isolated, independently reviewed, locally integrity-checked, signed, and externally anchored.
- Add badges or labels to mission and engine views showing the actual level achieved.
- Require new product copy to choose a defined claim rather than inventing a synonym.

## Acceptance criteria

- [ ] No surface says network-disabled when only web tools are disabled.
- [ ] No surface says auditor-grade or tamper-proof before signed external verification exists.
- [ ] Engine and mission views expose the achieved containment and evidence level.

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

`AOSV1-002`

## Traceability

- **F03:** The append-only typed artifact graph and causal provenance model are core strengths and the likely long-term substrate.
- **F05:** Current security and bounded-execution claims are stronger than the implementation can prove.
- **F06:** Mission network=false currently disables selected agent web tools but does not enforce OS-level network denial.
- **F07:** The current macOS sandbox leaves reads, keychain access, execution, and broad host visibility available.
- **F08:** Grok and Hermes do not currently have equivalent hard containment and must not be presented as safely bounded unattended executors.
- **F15:** The current hash chain does not commit provenance, node metadata, timestamps, types, or asserted edges and is not externally signed or anchored.
- **F39:** The release bar is seven independently testable claims: real network denial, real path capabilities, no host verification, race-safe state, complete review, tamper-evident evidence, and independent CI attestation.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
