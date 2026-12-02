---
title: Runtime and test purpose review 007 shard 001
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

This shard classifies the first 30 assigned runtime paths at frozen source
`a107f1d6af1a493eb01e59f67cd8278fd26aa1ca`. Eight records are accepted.
Twenty-two have complete candidate records pending canonical-map correction.
Unknown purpose/owner objects cannot be shadowed by catalog meaning. The exact
proposed replacements, retained proof names, source evidence and hashes are in
`/Users/owner/.codex/artifacts/purpose-throughput-20261108/runtime-tests-canonical-proposals.json`.

The complete Python definition indexes and module docstrings were inspected.
Selected implementation ranges below substantiate each file purpose; only
rows marked full were read in full. The JSON registry was structurally parsed
and selected complete records were inspected. No claim of full implementation
or whole-registry semantic review is made.

# Individual source review

| Path | State | Read scope | Inspected responsibility |
| --- | --- | --- | --- |
| `agentos/__init__.py` | pending_canonical | full [[1, 3]] | Package initializer; declares 1.0.0a0 without runtime initialization. |
| `agentos/__main__.py` | pending_canonical | full [[1, 3]] | Module invocation entry point delegates immediately to cli.main. |
| `agentos/access_broker.py` | accepted | AST inventory and excerpts [[155, 272]] | Journal exact grant intent before a provider mutation, recheck authority, reuse terminal receipts and offer observation-only reconciliation. |
| `agentos/admission.py` | accepted | AST inventory and excerpts [[583, 658], [1065, 1105]] | Adjudicate engine/host/repository placement and atomically recheck live capacity and protected-path overlap before launch claims. |
| `agentos/advisory_analytics.py` | pending_canonical | AST inventory and excerpts [[29, 70], [158, 220], [682, 729]] | Aggregate supplied row evidence into observational cohorts; settled outcomes are labels rather than approval-time features. |
| `agentos/apns.py` | pending_canonical | AST inventory and excerpts [[153, 230], [273, 297]] | Build APNs alert/collapse identity and send via injected HTTP transport after checking current native registration. |
| `agentos/architecture_contract.py` | accepted | AST inventory and excerpts [[545, 610], [665, 704]] | Project existing bound architecture authorities and retain one full Evidence projection per digest for compact mission references. |
| `agentos/architecture_half_life.py` | pending_canonical | AST inventory and excerpts [[114, 185]] | Inspect direct AST imports for the declared graph-to-view dependency promise; report source snapshot trends without runtime wiring. |
| `agentos/architecture_modules.json` | accepted | JSON structure, first entry and selected complete records [[1, 20]] | Canonical architecture module metadata consumed by architecture_contract and impact_map; individual values remain declarations, not runtime proof. |
| `agentos/artifact_analytics.py` | pending_canonical | AST inventory and excerpts [[197, 280]] | Build a lineage index from supplied nodes/edges and expose bounded descendant counts distinct from source-code dependency or operational impact. |
| `agentos/assurance_suite.py` | accepted | AST inventory and excerpts [[312, 333], [1036, 1083]] | Run catalogued adversarial cases and protected owner-copy scenarios against exact candidates, preserving floor, completeness and receipt verdicts. |
| `agentos/attention.py` | pending_canonical | AST inventory and excerpts [[1393, 1445], [1753, 1786]] | Coordinate notification rendering, capability actions, scheduled pushes and digest flushes across native and SQLite stores. |
| `agentos/backlog.py` | pending_canonical | full [[1, 105]] | Preserve historical backlog content through an explicit one-shot append-and-document cutover. |
| `agentos/backup.py` | pending_canonical | AST inventory and excerpts [[349, 390], [827, 868]] | Maintain recovery set publication and restore-drill evidence with an opt-in recurring scheduler and a native backup adapter. |
| `agentos/best_of_n.py` | pending_canonical | AST inventory and excerpts [[230, 259], [346, 383]] | Reject invalid base/scope candidates and select a deterministic scored winner with explicit degraded fallback. |
| `agentos/blocker_severity.py` | pending_canonical | full [[1, 66]] | Apply keyword priority to recorded failure text; docs_only inputs currently do not affect the returned classification. |
| `agentos/brain.py` | pending_canonical | AST inventory and excerpts [[4399, 4445], [4593, 4654]] | Run one authority-checked model/action step and persist whether actual progress or corrective feedback warrants continuation. |
| `agentos/brain_autopilot.py` | pending_canonical | AST inventory and excerpts [[144, 201], [909, 947]] | Open or resume repository-scoped Autopilot intent and derive its cohort from the answered grant without silently expanding that grant. |
| `agentos/brain_canary.py` | pending_canonical | AST inventory and excerpts [[183, 240], [898, 954]] | Measure a declared canary cohort without planning, approving, retrying or landing its work. |
| `agentos/brain_continuity.py` | pending_canonical | full [[1, 187]] | Compare raw nodes, edges and Goal/branch/authorization bindings; provider session ids remain outside durable continuity. |
| `agentos/brain_delegation.py` | pending_canonical | AST inventory and excerpts [[2256, 2326], [2430, 2477]] | Rebuild grant authority from exact Goal, Decision, owner Answer, scope and live settings before action-specific bindings. |
| `agentos/brain_driver.py` | pending_canonical | AST inventory and excerpts [[285, 358]] | Run mechanical progress before optional model judgment and suppress unchanged idle turns while preserving explicit wakeups. |
| `agentos/brain_eval.py` | pending_canonical | AST inventory and excerpts [[606, 693]] | Compare observed action/authorization outcomes with case expectations while preserving provider, prompt and governance provenance. |
| `agentos/brain_eval_cases.json` | accepted | full [[1, 53]] | Provide correction, recovery, enforcement-denial and stale-replay expectations; they are fixture expectations rather than live outcomes. |
| `agentos/brain_gate.py` | pending_canonical | AST inventory and excerpts [[641, 691]] | Require complete exact-main verdict identity before proposing repair Work; incomplete evidence asks for reobservation. |
| `agentos/brain_persona.py` | pending_canonical | full [[1, 123]] | Keep authority guidance in a stable preamble and replace oversized nested provenance with explicit omission metadata. |
| `agentos/brain_product.py` | pending_canonical | AST inventory and excerpts [[371, 447]] | Build Now/Next/Recent state from current Goal evidence without treating old Goal questions as current progress. |
| `agentos/brain_progress.py` | accepted | AST inventory and excerpts [[461, 470], [710, 744], [1266, 1295], [1488, 1539]] | Advance existing Goal work deterministically, including selected repair-monitor paths, through current grant checks and transaction-bound effect guards. |
| `agentos/brain_recovery.py` | pending_canonical | AST inventory and excerpts [[171, 190], [622, 672]] | Select one precedence-ordered recovery diagnosis and optionally append its evidence identity; retry authority remains in the service. |
| `agentos/brain_scope_narrowing.py` | accepted | AST inventory and excerpts [[313, 391], [496, 531]] | Admit exact unapproved draft scope reductions under an existing planning grant and validate durable native publication ordering. |

# Specific findings

- `brain_autopilot.owner_idea_heads` supports an owner-authorized all-queued repository scope, including machine-queued families. Its canonical owner-queued-only wording is too narrow. The proposed replacement names the grant-bound scope distinction.
- `blocker_severity.classify_blocker_severity` says in its docstring that light classification requires docs-only work. Its final branches do not use docs_only or candidate_diff_docs_only. This is recorded separately as a source behavior finding; no code was changed or test executed.
- `brain_recovery` has a diagnosis Event writer despite a pure/read-only sentence in its module docstring. The proposed purpose explicitly includes deduplicated evidence recording while excluding recovery execution.

# Validation and limits

The existing optional file-purpose reader validates accepted records against
the frozen map. Candidate records retain proposed meaning hashes separately
for coordinator validation after canonical corrections. The corpus metadata
uses CSV applies values. No tests, model/provider calls, live service/storage
operations, source fixes, index updates or commits were performed.

Canonical focused-test names remain references, not passing test claims.
The coordinator owns canonical correction, integration and publication. Review
continues to the next assigned paths without a batch pause.
