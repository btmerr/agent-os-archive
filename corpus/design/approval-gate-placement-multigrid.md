---
title: Approval gate placement — Multigrid
source: https://multigrid.ai/learn/human-in-the-loop-agents
fetched: 2026-09-08
reverify: 90
topics: approval, human-in-the-loop, authority, action-preview
kind: research
corpus_status: current
applies: planning, review
paths: agentos/build_product.py, agentos/service.py
---

# Approval gate placement

Source: [Human-in-the-Loop: Where to Put the Approval Gate](https://multigrid.ai/learn/human-in-the-loop-agents), updated August 3, 2026. Practitioner guidance; not an evaluated security specification.

## Source findings

Place review according to reversibility, external effects, affected scope, and cost. Show actual inputs or diffs, computed impact, immediate context, and rejection consequences. Bind consent to canonical arguments. Excessive low-value prompts can encourage reflexive approval.

## Agent OS interpretation

Extend existing Decision previews with computed consequences and the reason existing authority does or does not cover the action. Agent OS already exposes a canonical specification, approval digest, and base commit in `agentos/build_product.py`; retain that binding. This is a proposal, not permission to change authorization.

## Limits

The article's criticism of prose-only plans does not establish a defect in Agent OS's bound specifications. A low rejection rate alone cannot establish that a gate is useless. Do not adopt its sandbox bypass suggestion or require fresh consent for every action already covered by valid authority.
