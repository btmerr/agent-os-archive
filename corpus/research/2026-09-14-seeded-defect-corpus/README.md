---
title: Seeded-defect review corpus from the 2026-09-14 harness value trials
source: repo
fetched: 2026-09-14
topics: review, calibration, seeded defects, corpus
kind: research
---

# Seeded-defect review corpus (2026-09-14)

Seventeen merged pull requests (#880 to #957) that changed `agentos/` code
and tests, each with one mechanically seeded, test-killed defect and its
clean control. `corpus.json` records the base commit, the mutated file and
line, the original and mutated text, and the operator category for each PR;
`diffs/` holds both variants of every diff; `verdicts/` holds each review
arm's verdict per diff (Claude Code read-only, Codex CLI read-only, the
Agent OS review gate, and Claude Code with test execution on the three PRs
it had missed); `scores.json` is the adjudicated catch and false-block table.

The labels are independent of every arm: a seeded diff is defective at the
recorded line by construction, a clean diff is the merged change. This is
the adjudicated material the reviewer-calibration corpus
(`agentos/calibration.py`, Idea 01M26TFAVD315WSKZXBQRVHSBV) can be
harvested from. Method and results: `corpus/notes/2026-09-14-harness-value-trials.md`.
