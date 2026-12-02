---
title: Native and shareable provenance
source: repo synthesis
fetched: 2026-08-25
topics: ios, live activities, replay, provenance, redaction
kind: research
corpus_status: current
---

# Native and shareable provenance

Status: **dormant and not queued**

## Outcome

Finish the product layer that makes durable execution evidence useful away
from the desktop: iOS Live Activities and WidgetKit for running Builds and
Needs-you counts; per-Build replay theater; native Visual Time Machine capture
and reproduction adapters; and a redaction/selective-disclosure contract for
shareable evidence, public ship logs, and public graph films.

The Visual Time Machine work should preserve the current Work / Canvas /
Builds / Library model and support compare, restore, fork, fix-forward, and
protect-a-quality actions using exact artifact identity.

## Boundaries

- Screenshots and generated visuals do not prove behavior or artifact
  identity.
- No private graph, prompt, repository, credential, or operator data becomes
  public without an explicit redaction contract and adversarial leak tests.
- Public receipts must distinguish local tamper evidence from external
  signatures or third-party attestation.
- Do not duplicate the queued accessible graph/proof work
  `01KY0R7GJ2QECZ5359YKD6KFXM`.

Sources: `corpus/research/2026-07-release-research.md` W5–W6,
`docs/design/visual-time-machine-agent-blame/`, and the presentation section
of `corpus/notes/2026-08-07-graph-insights-ideas.md`.

## Evidence update 2026-09-11

A census of 180 million repositories found bot-account lookup captures 3.3%
of coding-agent activity and a PR-based census misses 79% of Claude Code
commits ([arXiv:2606.24429](https://arxiv.org/abs/2606.24429)). A survey of
execution provenance names memory lineage and tool-use safety verification
as open problems ([arXiv:2606.04990](https://arxiv.org/abs/2606.04990)).
Native provenance that survives outside Agent OS is more valuable, not less.
