---
id: AOSV1-001
title: "Adopt the canonical product positioning"
epic: E00
epic_name: "Product contract and governance"
priority: P0
phase: 0
status: proposed
dependencies: []
review_findings:
  - F01
  - F24
  - F25
---

# AOSV1-001 — Adopt the canonical product positioning

## Objective

Define Agent OS as the verified change-control plane for AI coding agents, not as another multi-agent coding harness.

## Why this exists

This task implements part of **Product contract and governance**. It addresses review finding(s) `F01`, `F24`, `F25` and is ordered in phase 0 with priority P0.

## Included scope

- Write the one-sentence product promise and supporting explanation.
- List commodity capabilities that are not the wedge.
- Name the four differentiators: exact authority, mandatory independent review, causal provenance, and exact-head delivery.
- Update README, cockpit copy, and release messaging to use the same language.

## Acceptance criteria

- [ ] The README and UI lead with verified change control rather than orchestration.
- [ ] The product promise does not claim stronger isolation or auditability than the implementation provides.
- [ ] Every public description distinguishes the control plane from the underlying coding agents.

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

None

## Traceability

- **F01:** Agent OS should be positioned as a verified AI change-control plane, not as another generic multi-model coding harness.
- **F24:** Multi-agent launch, worktrees, task boards, dependency chains, remote control, PR creation, CI loops, and phone monitoring are becoming commodity features.
- **F25:** The defensible wedge is the combination of exact authority, mandatory independent recorded review, causal provenance, and exact-head delivery.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
