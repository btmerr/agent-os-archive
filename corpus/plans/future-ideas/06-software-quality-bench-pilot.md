---
title: Software Quality Bench real pilot
source: repo synthesis
fetched: 2026-08-25
topics: evaluation, swe-bench-live, software quality
kind: research
corpus_status: current
---

# Software Quality Bench real pilot

Status: **implemented machinery; dormant operator work, not queued**

## Outcome

Run the real evidence-producing evaluation that the shipped benchmark tooling
was built for. Qualify the pinned SWE-bench-Live tasks on the dedicated Docker
host, run one real task through all four arm/track combinations, then complete
the 96-cell paired Codex pilot with hidden-test and blinded-Grok grading.

Publish the immutable advisory report with accepted-change, paired outcome,
escaped-defect, false-block, catch, cost, token, elapsed-time, intervention,
incomplete, and unknown-cost measures split by raw-issue and fixed-spec tracks.

## Boundaries

- This is an operator experiment, never a Mission in the production graph.
- Gold patches and hidden tests never enter prompts, worktrees, logs, or
  Agent OS Evidence.
- Quota failures pause and resume without provider substitution.
- Results remain advisory until a later owner decision backed by repeat runs.

Primary source: `corpus/notes/2026-08-13-software-quality-bench-plan.md`.
Implementation source: `tools/software_eval.py`.
