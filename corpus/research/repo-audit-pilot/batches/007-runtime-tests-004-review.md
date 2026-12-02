---
title: Runtime and test purpose review 007 shard 004
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope

Individually reviewed assigned paths 91–120 at frozen source a107f1d6af1a493eb01e59f67cd8278fd26aa1ca. 6 accepted records and 24 exact canonical corrections are retained. Pending candidates are in the private runtime-tests-canonical-proposals.json.

Definition inventories were inspected for Python files. Only files marked full were read in full. Other conclusions use the exact listed excerpts. Purpose review does not establish passing tests or live behavior.

| Path | Status | Source read | Inspected responsibility |
| --- | --- | --- | --- |
| `agentos/log_signals.py` | accepted | AST inventory and excerpts [[511, 551]] | Expose stale-monitor and active process-error findings and retain each observed signal once as a graph Event. |
| `agentos/manifest.py` | accepted | AST inventory and excerpts [[181, 230], [289, 341]] | Observe exact committed Git artifacts, require declared review coverage and reject candidate observations that differ from recorded verification identity. |
| `agentos/mcp.py` | pending_canonical | AST inventory and excerpts [[602, 692]] | Keep authorization behind the Agent API while mapping arguments and compacting evidence-pack responses for planning. |
| `agentos/memory.py` | pending_canonical | AST inventory and excerpts [[106, 161]] | Rank current Mission heads and discounted co-occurrence candidates into compact evidence snapshots. |
| `agentos/memory_firewall.py` | pending_canonical | full [[1, 68]] | Reject cross-repository, superseded or untrusted-creator memories in a fixed deterministic order. |
| `agentos/mission.py` | pending_canonical | AST inventory and excerpts [[889, 901], [1043, 1090], [1330, 1344]] | Keep one validation and digest boundary for authority, including absent-only obligation compilation before immutable Mission creation. |
| `agentos/mission_contract.py` | pending_canonical | AST inventory and excerpts [[383, 420]] | Delegate payload validation to mission while returning tagged rejections or frozen contracts without leaking adapter fields into bound payloads. |
| `agentos/mission_pages.py` | pending_canonical | AST inventory and excerpts [[525, 582]] | Keep stable page ordering and separate compact summary reads from exact execution verification; cache legacy graph pages only across unchanged mutation tokens. |
| `agentos/mission_queries.py` | accepted | AST inventory and excerpts [[55, 82], [513, 547]] | Read bounded provenance neighborhoods, story and lineage views, current Conversations and repository-scoped unsuperseded Memories. |
| `agentos/monitor_registry.py` | accepted | AST inventory and excerpts [[553, 609]] | Report each monitor observation, run evidence, missing-result visibility and authority bound; stale or absent evidence yields a danger tone. |
| `agentos/move_proof.py` | pending_canonical | AST inventory and excerpts [[59, 117], [112, 149]] | Compare declared moved symbols through normalized ASTs; this mechanical relocation verdict does not establish behavioral equivalence. |
| `agentos/oracle/__init__.py` | pending_canonical | full empty file [] | Provide the empty package boundary for Oracle imports. |
| `agentos/oracle/jobs.py` | pending_canonical | AST inventory and excerpts [[351, 435]] | Keep queued and uncertain Oracle work durable, release interrupted planning claims transactionally and expose retry/dismiss state. |
| `agentos/oracle/planner.py` | pending_canonical | AST inventory and excerpts [[2418, 2472], [2817, 2865], [4759, 4801]] | Observe repository identity outside the model, prepare bounded planning evidence, retain full requested scope and reconcile completed planning jobs before spending another turn. |
| `agentos/oracle/remote_turn.py` | accepted | AST inventory and excerpts [[125, 169], [515, 559]] | Stage read-only Oracle inputs on a registered worker, share one deadline and report containment or provider failure without exposing worker paths. |
| `agentos/oracle/transport.py` | pending_canonical | AST inventory and excerpts [[502, 548], [1479, 1502], [1600, 1624]] | Construct read-only provider invocations, select registered remote workers when needed and preserve grade-scorer request/response failures as typed evidence. |
| `agentos/orientation_map.py` | pending_canonical | AST inventory and excerpts [[292, 341], [477, 523]] | Deduplicate provenance-bearing entries, pack by deterministic value order and downgrade or remove stale entries before reuse. |
| `agentos/outcome.py` | pending_canonical | AST inventory and excerpts [[290, 335], [577, 616]] | Keep absent proof missing and compute criterion obligations from exact recorded candidate bindings rather than review prose. |
| `agentos/overseer.py` | pending_canonical | AST inventory and excerpts [[941, 987], [1887, 1935]] | Distinguish advisory drift from hard stops and reject malformed proof placement before binding end-of-run review. |
| `agentos/paths.py` | pending_canonical | AST inventory and excerpts [[1, 72], [88, 125]] | Set the service umask on import, reject symlink state roots and expose descriptor-anchored permission inspection and explicit repair. |
| `agentos/phase_analytics.py` | pending_canonical | AST inventory and excerpts [[284, 322], [330, 354], [385, 429]] | Persist rebuildable baseline quantiles while keeping low-sample or absent stream observations separate from executable authority. |
| `agentos/plan_lift.py` | pending_canonical | AST inventory and excerpts [[315, 384]] | Reuse canonical scoreboard cost evidence while comparing engine, planning effort and reviewer dimensions without routing or causal claims. |
| `agentos/planning_consistency.py` | accepted | AST inventory and excerpts [[87, 129], [232, 260]] | Detect explicit scope/proof conflicts and provide narrowly classified correction helpers that preserve authored authority and required proof. |
| `agentos/policy.py` | pending_canonical | AST inventory and excerpts [[1402, 1509]] | Stage file updates around graph transaction authority and recover committed policy overrides before returning failures. |
| `agentos/prepared_candidate.py` | pending_canonical | AST inventory and excerpts [[24, 106]] | Validate remote base/branch/head identity and reject ambiguous or mismatched adoption before linking one prepared local Run. |
| `agentos/principals.py` | pending_canonical | AST inventory and excerpts [[176, 205], [230, 293]] | Return raw tokens only at issuance while resolving stored digests against revocation, expiry and required scope. |
| `agentos/product_copy.py` | pending_canonical | AST inventory and excerpts [[371, 414], [427, 463]] | Render completion, billing and recovery messages without inventing actions; normalize legacy titles consistently across surfaces. |
| `agentos/product_core.py` | pending_canonical | full [[1, 195]] | Use live open Decision facts for Needs You and emit a data-health warning when legacy SPEC_READY facts lack an approval Decision. |
| `agentos/product_gate.py` | pending_canonical | AST inventory and excerpts [[20, 40], [144, 217]] | Reject malformed engaged gate payloads; recognize known-defect or accepted-parity evidence and otherwise require a valid frame and owner approval. |
| `agentos/program_conflicts.py` | pending_canonical | AST inventory and excerpts [[423, 466]] | Treat omitted fact categories as unknown, reject duplicate child identity and emit each unordered pair once with unchanged capacity. |


# Validation and limits

The optional existing purpose reader and corpus metadata parser validate the accepted records. Canonical proofs are retained as references only. No test suite, provider or live action was executed.
