---
title: Agent OS action review — feature proposals
source: repo
fetched: 2026-09-08
reverify: 90
topics: approval, action-preview, decision-queue, feedback, recovery
kind: research
corpus_status: current
applies: planning, review
paths: agentos/build_product.py, agentos/web/work.js, agentos/service.py, agentos/workflow.py, apps/ios
---

# Agent OS action review — feature proposals

Proposals for owner consideration, not accepted requirements or execution authority.
The database migration remains paused.

## Evidence and existing behavior

Reviewed September 8, 2026 against origin/main `87af333f` and the live
`list_queued_ideas` response (11 queued Ideas). This is a code and source review,
not a visual audit or a claim that every production surface was tested.

Three external references were distilled into the corpus:

- [Multigrid: gate placement](../design/approval-gate-placement-multigrid.md).
- [UI Potion: action review](../design/ai-action-review-uipotion.md).
- [The Agent Practice: approval queues](../design/approval-queue-agent-practice.md).

`agentos/build_product.py::_canonical_specification` already exposes the complete
specification, digest, and base commit. `_current_action` projects option effects
and why-now context. `agentos/web/app.js::decisionDetailRows` already renders
evidence, changed files, and option explanations. `agentos/web/work.js` separates
recorded approval from starting execution and preserves revision drafts.
`agentos/workflow.py` persists effects in a transactional outbox. These are
foundations to extend, not missing features to rebuild.

The queued recovery-feedback Idea `01M21AE76P1FPY3GEAZ8863NND` overlaps proposal 3.
The other returned Ideas concern deployment speed, failed planning-state
settlement, and Apple guidance. No separate queued action-preview proposal was
returned. Recheck the graph before creating or changing backlog work.

## 1. Explain the concrete action and its authority — first priority

Extend the existing Decision contract with an action-specific preview: target,
proposed change, affected scope where computable, external destination,
reversibility, and the exact reason owner input is needed. Show when a valid
existing grant covers execution. Keep the canonical specification available;
the preview must identify the same revision and must not substitute model prose
for authoritative effect data. Unknown impact stays visibly unknown.

Observable acceptance: a reviewer can identify what will change and what each
choice permits without opening logs. Changing the target or approved inputs
invalidates stale consent under the relevant binding contract. A covered action
does not generate another approval merely because it was retried or resumed.
Web, native, and notification destinations lead to the same decision revision.

Why first: the current option explanations are useful but do not provide a
uniform, typed consequence preview across action classes. Start with one existing
recovery action, then extend only after its contract is proven.

## 2. Show the result of each consequential action

Extend Build recovery with a compact receipt containing the requested effect,
confirmed outcome, evidence link, and remaining work. Distinguish a recorded
decision from a dispatched effect and a confirmed external result. If transport
fails after dispatch, show uncertainty until reconciliation resolves it.

Observable acceptance: when one step succeeds and a later step fails, both remain
visible; recovery describes its exact remaining effect and does not replay the
confirmed step. A stale tab or duplicate click cannot duplicate execution. Expose
partial retry only for operations whose dependencies and idempotency permit it.
Offer reversal only when its actual capability is established.

Why next: the current approved/waiting-to-start UI already handles one transition.
Apply that clarity to downstream effects, building on existing outbox and recovery
contracts rather than changing execution architecture to the article's sample.

## 3. Make requested changes traceable through revisions

Extend queued Idea `01M21AE76P1FPY3GEAZ8863NND` with a visible connection between
the owner's feedback, the rejected proposal, and its successor. Preserve the
existing free-text revision flow. On the next review, show which requested changes
were addressed and which remain unresolved, with evidence from the revision diff.

Observable acceptance: after rejecting a recovery suggestion, refresh and replan
retain the reason; the same rejected suggestion is not silently offered again.
A materially changed successor explains the difference. Feedback applies to its
actual context and does not silently become a global prohibition or broader grant.

## 4. Measure where human review delays useful work

As a follow-up, add queue views for age, blocked dependent work, and stale
decisions, using existing timestamps and dependency evidence. Separate owner
waiting time from execution and infrastructure waiting time. Measure repeated
requests and revision outcomes to identify friction worth investigating.

Observable acceptance: refreshing or deduplicating a card preserves its original
waiting age; missing data is explicit; resolved and superseded decisions leave
the active queue. Metrics suggest changes for owner consideration and never
modify authority automatically. Approval rate alone is insufficient evidence
that a gate should be removed.

## Proposed order

Start with the concrete preview. Add effect receipts next. Fold revision feedback
into the existing queued recovery item. Pursue queue analytics only if observed
review delays justify it. None of these proposals requires resuming the migration,
launching a mission, or adding a generic approval step to already authorized work.
