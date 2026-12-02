---
title: Agor schedules, artifact proof, and credential mediation
source: https://agor.live/guide/scheduler
fetched: 2026-09-08
reverify: 60
topics: agor, scheduling, recurring-work, artifacts, preview, verification, credentials, MCP
kind: research
corpus_status: current
applies: planning, review, verification
paths: agentos/library_product.py, agentos/brain.py, agentos/workflow.py
---

# Agor schedules, artifact proof, and credential mediation

Vendor documentation reviewed September 8, 2026. Claims below have not been
independently exercised against an Agor installation.

## Recurring work

[Branch Scheduler](https://agor.live/guide/scheduler) records scheduled execution
time, rendered prompt, and configuration snapshots for fresh sessions. It
documents deduplication, limited catch-up after downtime, and UTC scheduling.

Agent OS interpretation: an owner-defined recurring Work feature could show the
next occurrence, current authority, and outcomes of prior runs. Reuse durable
execution machinery. Do not copy advice to enable permissive execution simply
to avoid prompts, or delete append-only evidence to trim visible history.

## Interactive artifacts and observed proof

[Artifacts](https://agor.live/guide/artifacts) publishes source-backed browser
apps. It separates browser-observed compilation from browserless checks and
reports when no viewer observed a render. Compilation is not behavioral proof.
The documented secret injection exposes values to trusted artifact JavaScript;
consent does not make that code unable to exfiltrate them.

Agent OS interpretation: attach candidate previews and revision-bound observation
receipts to Work. Keep preview, verified behavior, and owner acceptance separate.
Start with static or credential-free output; do not copy browser-secret injection
or advice to disable browser network protections.

## Credential mediation

[MCP egress operations](https://agor.live/guide/mcp-egress-gateway) describes
task-bound capabilities, daemon-owned credentials, and authority checks before
each admitted network hop. It explicitly limits its claim: already admitted
external effects cannot be retracted. The documented mediated modes exclude
stdio, redirects, and servers requiring unsupported per-tool approval.

Agent OS interpretation: retain this as a reference for future connector
authority design. Do not assume that a generic network permission supplies this
guarantee. Any adoption needs an inventory of Agent OS transports and enforcement
paths, revocation tests, and a compatibility plan. No gateway change is proposed
as an immediate implementation item here.
