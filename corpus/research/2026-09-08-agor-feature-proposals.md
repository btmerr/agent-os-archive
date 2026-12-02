---
title: Agor research — feature proposals for Agent OS
source: repo
fetched: 2026-09-08
reverify: 60
topics: agor, knowledge, corpus, handoff, lineage, recurring-work, preview
kind: research
corpus_status: current
applies: planning, review
paths: agentos/corpus.py, agentos/library_product.py, agentos/work_product.py, agentos/mcp.py
---

# Agor research — feature proposals for Agent OS

Proposals for owner consideration. This research does not queue work, authorize
implementation, or resume the paused database migration.

## Evidence and current baseline

Reviewed the [Agor site](https://agor.live/) and its session, knowledge,
scheduler, artifact, and MCP egress guides on September 8, 2026. These are vendor
claims, not a hands-on benchmark or visual audit. Distilled evidence and caveats:

- [Collaboration and knowledge](../design/agor-collaboration-and-knowledge.md).
- [Schedules, artifact proof, and egress](../design/agor-schedules-artifacts-and-egress.md).

Agent OS comparison uses origin/main `b03a87ee` and a live read of all 11 returned
queued Ideas. No direct duplicate of the four proposals below was returned.
The queued failed-Idea settlement and rejected-recovery work are related to
history correctness, not substitutes for a navigable handoff surface. Recheck
the graph before turning a proposal into backlog work.

Relevant existing behavior:

- `agentos/corpus.py` already provides source digests, freshness checks, lexical
  search, and bounded evidence packets. `agentos/mcp.py` has no corresponding
  corpus discovery/section-reading tools in the inspected tool descriptors.
- `agentos/library_product.py::list_knowledge` projects graph Memory, and
  `project_knowledge` carries provenance. Corpus research is a separate source.
- `agentos/work_product.py` already links Idea revisions, Conversations, and
  Missions, with related Builds and a revision-bound handoff projection.
  `agentos/brain_continuity.py` preserves graph identity across provider changes;
  provider session handles are explicitly outside its continuity contract.
- Agent OS has recurring internal sweeps and Brain execution cadence. The
  inspected product/MCP surfaces do not expose a general owner-authored schedule.
- Library already distinguishes accepted Visuals and proof levels. Its existing
  acceptance model should govern any new preview flow.

## 1. Make the corpus usable from Library and MCP — first priority

First deliverable: bounded source discovery and section reading over the existing
corpus, with a Library view and an explicit Attach to Work action. Display source,
knowledge class, freshness, and digest. Keep graph Memory distinguishable from
research and repository instructions; do not silently merge their authority.

Acceptance: a user or agent finds this Agor research, reads one relevant section,
and attaches that source version to Work. Changes invalidate a stale section
selector explicitly. Pagination and truncation are visible. Only eligible tracked
files are readable; out-of-repository and untracked paths are refused.

Basis: [Agor Knowledge](https://agor.live/guide/knowledge). The gap is access and
provenance continuity; this proposal does not require embeddings or a new store.

## 2. Make handoffs and successor Builds easy to follow

First deliverable: a history view inside Work showing its revisions, associated
Builds, why one superseded another, and the current continuation point. A handoff
summary links completed evidence, unresolved decisions, and applicable authority.
Use existing graph relationships; label missing links instead of inventing them.

Acceptance: another session can identify the current revision and unfinished work
without rereading a full transcript. A provider change preserves those links.
Refreshing never presents a retired Build as the active continuation. A handoff
does not copy credentials or expand authority.

Basis: [Agor Sessions](https://agor.live/guide/sessions). This extends Agent OS's
existing lineage rather than introducing a second session graph.

## 3. Add owner-defined recurring Work — later, broader feature

First deliverable: a schedule attached to Work with readable local time and time
zone, next occurrence, pause/resume, an authority summary, and run history.
Snapshot the Work revision and schedule configuration for each occurrence.

Acceptance: duplicate ticks cannot create duplicate occurrences; downtime follows
an explicit missed-run rule. Concurrent runs follow a declared overlap policy.
Pausing prevents future dispatch without rewriting history. Each run still uses
the applicable authorization and release rules; scheduling is not blanket consent.

Basis: [Agor Scheduler](https://agor.live/guide/scheduler). Start with an authorized
read-only digest if this feature is accepted, before broader effects.

## 4. Bring candidate previews and proof into Work

First deliverable: a credential-free candidate preview linked to its source
revision, with separate indicators for render observation, behavioral checks,
and owner acceptance. Preserve the current accepted-Visuals contract.

Acceptance: an unseen preview cannot be marked rendered; compilation alone cannot
be marked behaviorally verified. Source changes stale prior observations. A
failed preview preserves the previous accepted version. Untrusted content cannot
inherit Agent OS credentials or same-origin application privileges.

Basis: [Agor Artifacts](https://agor.live/guide/artifacts). This complements the
[action outcome receipt proposal](2026-09-08-agent-action-review.md), focused on
what a reviewer can actually inspect.

## Recommendation

Prioritize corpus access, then handoff history. Keep recurring Work and interactive
previews as separate future decisions. Preserve Work / Builds / Library and the
Work-local Canvas. Keep Agor's egress design as a reference for connector work;
it does not establish an Agent OS security defect or justify changing credentials
or infrastructure during this research task.
