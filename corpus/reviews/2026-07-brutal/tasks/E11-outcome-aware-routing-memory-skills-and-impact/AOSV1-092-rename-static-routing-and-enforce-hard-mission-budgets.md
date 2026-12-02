---
id: AOSV1-092
title: "Rename static routing and enforce hard mission budgets"
epic: E11
epic_name: "Outcome-aware routing, memory, skills, and impact"
priority: P2
phase: 4
status: proposed
dependencies:
  - AOSV1-025
  - AOSV1-054
  - AOSV1-069
review_findings:
  - F19
  - F23
  - F35
---

# AOSV1-092 — Rename static routing and enforce hard mission budgets

## Objective

Present the current routing table honestly while making token, dollar, wall-clock, fix, reviewer, and interruption budgets real enforcement inputs.

## Why this exists

This task implements part of **Outcome-aware routing, memory, skills, and impact**. It addresses review finding(s) `F19`, `F23`, `F35` and is ordered in phase 4 with priority P2.

## Included scope

- Rename intelligent or optimal routing language to static policy recommendation.
- Add hard budget fields with fail-closed or escalation behavior.
- Carry usage completeness and uncertainty into decisions.
- Record explicit override rationale.

## Acceptance criteria

- [ ] Budget exhaustion produces an observed state rather than uncontrolled burn.
- [ ] Unknown cost is never treated as zero headroom.
- [ ] Static recommendations remain digest-bound but are not marketed as learned.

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

- `agentos/routing.py`
- `agentos/memory.py`
- `agentos/skillscan.py`
- `agentos/impact.py`
- `agentos/scoreboard.py`
- `evals/`
- `tests/`
- `docs/`

These paths are planning hints, not pre-authorized writable paths. The Oracle must inspect the current repository and propose the minimal real path set.

## Dependencies

`AOSV1-025`, `AOSV1-054`, `AOSV1-069`

## Traceability

- **F19:** Current routing is a static default table, and the risk heuristic incorrectly makes the Agent OS home repository low risk by default.
- **F23:** The scoreboard measures operational telemetry, not true task success, escaped defects, reverts, or human attention saved.
- **F35:** Routing should become evidence-driven only after the evaluation dataset is trustworthy, with hard budgets and uncertainty made explicit.

Baseline reviewed commit: `95f8e8f8fe3dd4ccc5c6ab1567b737b9f141ba2a`.
