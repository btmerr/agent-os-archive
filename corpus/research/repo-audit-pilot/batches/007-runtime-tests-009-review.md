---
title: Runtime and test purpose review 007 shard 009
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

Assigned paths 241–255 reviewed at a107f1d6af1a493eb01e59f67cd8278fd26aa1ca: 12 accepted and 3 exact canonical corrections. Pending candidate records remain in the private runtime-tests-canonical-proposals.json.

This closes the assigned agentos paths. Test and fixture review continues in later shards. Source scope remains explicit; no browser, provider or runtime behavior was exercised.

| Path | Status | Source read | Inspected responsibility |
| --- | --- | --- | --- |
| `agentos/web/work-promotion.js` | accepted | full [[1, 76]] | Bind promotion to preview digest and retained request identity, surface changed confirmations and return existing Idea receipts instead of creating duplicates. |
| `agentos/web/work-protected-acceptance.js` | accepted | full [[1, 12]] | Show success only for a passed current suite binding and distinguish missing execution proof, revoked suites and authoritative test changes. |
| `agentos/web/work-repositories.js` | accepted | full [[1, 25]] | Keep the first checkout root and union all equivalent roots without offering explicitly remote-only rows. |
| `agentos/web/work-review-load.js` | accepted | full [[1, 60]] | Display explicit unavailable status when the review-load endpoint fails instead of fabricating an empty queue. |
| `agentos/web/work-reviews.js` | accepted | Entry inventory and excerpts [[17, 45], [185, 207]] | Retain local draft identity, require an assessment reason and distinguish saved review from queued or started work. |
| `agentos/web/work-search.js` | accepted | Entry inventory and excerpts [[13, 44], [103, 132]] | Restore loaded result depth and selection, reject stale async pages and withhold links for revoked or unavailable records. |
| `agentos/web/work-state.js` | accepted | full [[1, 122]] | Preserve accepted content and canvas coordinates across view changes rather than deriving new server authority. |
| `agentos/web/work-visual-history.js` | accepted | Entry inventory and excerpts [[181, 204], [226, 300]] | Use server restore eligibility and stable restore tokens; fixture flows explicitly report that no Build was created. |
| `agentos/web/work.css` | accepted | Stylesheet entry and media-rule excerpts [[1, 48], [1630, 1665]] | Define product typography and semantic colors, accessible navigation and narrow-screen layout changes with reduced-motion rules. |
| `agentos/web/work.html` | accepted | full [[1, 67]] | Load shared helpers and the module controller with both desktop and compact navigation and live announcements. |
| `agentos/web/work.js` | accepted | Function inventory and excerpts [[1, 65], [1017, 1033], [1130, 1144], [2309, 2379]] | Serialize Work draft/canvas revisions against confirmed digests, preserve route identity across async responses and delegate specialized views to their modules. |
| `agentos/work_product.py` | pending_canonical | AST/public-entry inventory and excerpts [[636, 724], [797, 856]] | Append successor Idea revisions under expected digests and resolve existing Builds or planning jobs before proposing a new handoff. |
| `agentos/worker.py` | pending_canonical | AST/public-entry inventory and excerpts [[466, 535]] | Keep execution work outside HTTP request threads, publish bounded startup phases and stop when the launch parent disappears. |
| `agentos/workflow.py` | accepted | AST/public-entry inventory and excerpts [[441, 497]] | Reduce typed commands and observed facts into one atomic version-checked lifecycle transition with causal Event and effect intents. |
| `agentos/workflow_effects.py` | pending_canonical | AST/public-entry inventory and excerpts [[45, 90], [119, 140], [146, 174]] | Validate each effect against its causal transition Event, renew authority during callbacks and complete claims only after current ownership checks. |


# Validation and limits

Accepted records use the existing optional reader and corpus metadata parser. All candidate records also pass the existing schema validator and reference existence checks. Existing test references are not passing-test claims.
