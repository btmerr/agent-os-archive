---
title: Agent approval queues — The Agent Practice
source: https://theagentpractice.com/blog/ai-agent-approval-queue-pattern
fetched: 2026-09-08
reverify: 90
topics: approval, decision-queue, feedback, idempotency
kind: research
corpus_status: current
applies: planning, review, failure_recovery
paths: agentos/workflow.py, agentos/service.py, agentos/web/work.js
---

# Agent approval queues

Source: [Building a human-in-the-loop approval queue for an AI agent](https://theagentpractice.com/blog/ai-agent-approval-queue-pattern), May 16, 2026. Practitioner examples; not independent performance or safety evidence.

## Source findings

Persist proposed actions with reviewable differences, rationale, decision history, and execution outcomes. Let independent work continue while approval waits. Return reviewer feedback to the agent so a rejection can change the next proposal.

## Agent OS interpretation

Reuse the existing Decision queue and revision conversation. Link requested changes to the successor proposal and show how it addressed them. Related queued Idea `01M21AE76P1FPY3GEAZ8863NND` already targets repeated rejected recovery suggestions; extend that work rather than create a duplicate.

## Limits

The sample's inline execution after an approval write is not sufficient concurrency protection: its update lacks a pending-state predicate, and HTTP execution alone does not prevent duplicate external effects. Preserve Agent OS's transactional workflow outbox and effect-specific recovery protections. The suggested promotion of action classes after many successful approvals is not authorization; any broader delegation still needs the owner's explicit scope decision.
