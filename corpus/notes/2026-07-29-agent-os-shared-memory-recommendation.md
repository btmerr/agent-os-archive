# Agent OS shared-memory recommendation

**Date:** 2026-07-29

**Status:** Retired recommendation; current Memory behavior and graph Ideas supersede this proposal

This note is historical evidence, not an implementation plan. Do not run or
queue its tasks without reconciling them with current code and the live graph.

**Decision owner:** Brian

## Recommendation

Adopt the **hybrid shared-memory pattern inside Agent OS's existing
append-only graph**:

1. keep `Memory` nodes as the only canonical durable facts;
2. apply the queued Memory Firewall before broadening capture or recall;
3. replace newest-first prompt injection with governed, query-driven
   `search_memory`;
4. begin with deterministic scope filters and lexical retrieval, then admit
   embeddings only as a non-authoritative signal if evaluation demonstrates a
   real gain;
5. improve capture so the graph retains decisive failures, constraints,
   decisions, and successful reusable procedures rather than routine lifecycle
   receipts; and
6. optionally publish a derived Markdown brief for audit and clients that
   cannot use MCP.

Do **not** add memU, Mem0/OpenMemory, Warp, Cloudflare, Greplica, or another
service as a second canonical memory authority. Their strongest techniques are
useful implementation references, but their storage would duplicate Agent OS's
graph, provenance, correction, and authority model.

## Desired outcome

When an Oracle or coding agent starts work, it should receive a small set of
current, source-linked facts and relevant prior outcomes that materially affect
the task. The same knowledge should be available across models, sessions, and
machines without:

- replaying raw chat history;
- silently treating model synthesis as fact;
- creating competing stores or correction paths;
- allowing untrusted content to become future instructions;
- hiding stale, contradictory, or unavailable memory; or
- spending more context on low-information lifecycle receipts.

Success is improved planning and execution: fewer repeated owner decisions,
fewer repeated known failures, and less rebriefing, without an increase in
harmful or stale recall.

## Current implementation

Agent OS already implements most of the infrastructure described as
state-of-the-art shared memory:

- `Memory` is an append-only graph node with repository scope, kind, statement,
  detail, tags, provenance, and a source reference. Corrections append another
  node linked with `supersedes`; there is no update or delete path
  ([service implementation](../../agentos/service.py),
  [memory design note](memory-artifact.md)).
- The Agent API returns current, source-bearing Memory nodes and accepts
  authenticated writes ([Agent API](../../docs/AGENT_API.md)).
- MCP exposes `list_memories` and `record_memory`
  ([MCP tools](../../agentos/mcp.py)). Its authenticated Agent API base URL can
  point at a shared remote Agent OS instance, so the storage is already
  model-, session-, and machine-independent ([MCP transport](../../docs/MCP.md)).
- The Oracle injects repository Memory into planning prompts
  ([planner](../../agentos/oracle/planner.py)).
- A separate prior-art projection searches historical Missions using
  deterministic text/path-token Jaccard similarity and derived co-occurrence
  signals ([prior-art retrieval](../../agentos/memory.py)).
- The repository corpus, graph explorer, Library, replay, evidence packs, and
  impact projections already provide inspectable source material around the
  memory layer.

The missing capability is therefore not persistence or MCP portability. It is
selective, trustworthy recall and higher-signal capture.

## Observed evidence

### Retrieval behavior

The Oracle's `memory_context`:

- filters only by exact repository root;
- excludes superseded Memory nodes;
- reads newest first;
- stops at 20 statements; and
- performs no query matching, ranking, currentness check, contradiction
  detection, or relevance scoring.

Prior-art retrieval is stronger but separate from Memory facts. It:

- scans at most 500 Missions;
- uses Jaccard similarity over text and path/module tokens;
- returns at most three results;
- treats co-occurrence as a derived, non-authoritative signal; and
- catches every exception and silently returns an empty result.

This separation is important: canonical facts and derived similarity should
remain distinguishable even if one query surface returns both.

### Live graph snapshot

A read-only `list_memories` query on 2026-07-29 returned 374 current Memory
nodes for `/Users/owner/agent-os-v1`:

| Kind | Count |
| --- | ---: |
| Decision | 278 |
| Failure | 93 |
| Constraint | 3 |

The 20 statements currently reaching a new Oracle plan contained:

- 10 decisions, all routine mission-approval receipts;
- 10 failures; and
- 8 failures whose decisive reason was only `verification failed`.

The observed bottleneck is signal quality and retrieval relevance. In the
current window, 18 of 20 entries are likely to provide little task-specific
guidance while older relevant constraints or outcomes cannot be selected.

The snapshot can be reproduced through:

```bash
python3 tools/mcpcall.py list_memories \
  '{"repo_root":"/Users/owner/agent-os-v1","limit":"500"}'
```

## Options considered

| Option | Expected value for Agent OS | Principal cost or risk | Verdict |
| --- | --- | --- | --- |
| Keep the current newest-20 behavior | No delivery cost; deterministic and legible | Recall quality degrades as low-information Memory grows | Reject as the long-term state |
| Add a third-party MCP memory server as canonical | Immediate search and, in some products, a UI or session adapters | Two truth stores, two correction models, ambiguous provenance, and weaker authority boundaries | Reject |
| Replace the graph with a vector or external graph database | Semantic and multi-hop retrieval become easier to prototype | High migration and operational cost without evidence that storage is the bottleneck | Reject |
| Git-synced Markdown as canonical memory | Portable, inspectable, and simple | Weak concurrent-write, correction, provenance, scope, and authority semantics compared with the existing graph | Use only as a derived projection |
| Native governed lexical retrieval | Directly fixes the observed recency-window failure while retaining legibility and low operational cost | May miss semantically similar wording | First retrieval release |
| Native hybrid lexical + semantic + graph retrieval | Potentially improves recall across vocabulary and connected facts | Embedding drift, opaque matches, latency, cost, and harmful recall unless evaluated | Target architecture; semantic signal remains conditional |
| Decentralized per-engine memory | May preserve engine specialization and reduce coordination overhead | Private heuristics can diverge from shared facts; current evidence is benchmark-based and uses LLM-judge feedback | Later shadow experiment only |

## Recommended product shape

### 1. Memory Firewall

Deliver queued Idea `01KY877YH446A428V6Q2XZY8SE` before broad ingestion or
more powerful recall.

Every candidate Memory should carry or derive:

- source evidence and principal;
- repository plus subsystem/path applicability;
- observational versus instructional status;
- trust or taint classification;
- currentness, expiry, or invalidation conditions; and
- contradiction and supersession status.

Retrieval must enforce these properties deterministically before prompt
assembly. Untrusted repository text, web pages, issues, messages, transcripts,
or tool output must not become future instructions merely because a model
summarized them.

### 2. One governed query surface

Add `search_memory` to the Agent API and existing MCP facade. A response should
contain typed hits rather than a synthesized answer:

- canonical Memory facts;
- derived historical Mission matches;
- exact source node and digest where available;
- currentness and contradiction status;
- scope and authority status;
- match signals and a concise reason for inclusion; and
- explicit degraded status when a retrieval component fails.

Deterministic filtering happens before ranking. A sensible initial ordering is:

1. authority and trust eligibility;
2. repository and subsystem/path applicability;
3. currentness and supersession;
4. exact/lexical match;
5. existing path and co-occurrence signals;
6. recency and result diversity; and
7. optional embedding similarity.

Embeddings and graph proximity may propose candidates. They must never create
facts, resolve contradictions, or override graph authority.

### 3. Higher-signal capture

Narrow the automatic writers:

- do not inject routine approval receipts unless the current query makes the
  settled choice relevant;
- do not preserve `verification failed` as the durable lesson when decisive
  Review, verification, Event, or trace evidence exists;
- deduplicate repeated manifestations of the same underlying failure without
  rewriting history;
- retain constraints and reasons, not only lifecycle outcomes; and
- derive candidate reusable procedures from successful Missions, while keeping
  the originating evidence and requiring a quality gate before they become
  canonical facts or skills.

External harness integration should submit source-bearing candidates through
the existing Agent API. Raw transcript ingestion should not bypass the firewall
or directly write authoritative Memory.

### 4. Inspectable projection

If non-MCP clients or humans need a portable view, periodically render a clean,
source-linked Markdown brief from current graph heads. The document is a cache
or export, never an independent write authority. Corrections continue to happen
through append-only Memory nodes and `supersedes`.

## Delivery sequence

Keep each step independently reviewable and reversible:

1. **Firewall:** deterministic retrieval eligibility, provenance, and poisoned
   fixtures.
2. **Lexical search:** read-only `search_memory` with source/currentness fields,
   visible degradation, and no Oracle behavior change.
3. **Shadow evaluation:** compare search results with the current newest-20
   baseline on real historical planning cases.
4. **Oracle adoption:** replace unconditional newest-20 injection only after the
   query path beats the baseline.
5. **Capture quality:** narrow automatic writers and add evidence-backed
   successful-procedure candidates.
6. **Semantic experiment:** add embeddings as a derived signal only if lexical
   evaluation demonstrates material misses.
7. **Optional adapters/export:** cross-harness capture adapters and Markdown
   projection after the canonical path is proven.

This is the smallest useful ordering because better retrieval before the
firewall increases the reach of poisoned memory, while broader capture before
retrieval quality increases noise.

## Evaluation and decision rule

Build a fixed set of real Agent OS planning questions whose relevant evidence
is known. Include:

- exact term matches;
- paraphrases;
- subsystem/path-specific questions;
- corrected and contradicted facts;
- stale facts;
- related successful and failed Missions;
- cross-repository near matches;
- poisoned instructional content; and
- deliberate retrieval-component failure.

Compare:

1. no memory;
2. current newest-20 Memory;
3. governed lexical retrieval; and
4. governed lexical plus semantic retrieval.

Observe:

- useful, source-supported recall in the top results;
- harmful, stale, contradicted, or cross-scope recall;
- repeated owner questions and repeated known failures;
- plan corrections or approval revisions;
- prompt tokens;
- retrieval latency and cost; and
- visible versus silent degradation.

Adopt governed lexical retrieval when it improves useful recall over newest-20
without increasing harmful recall and remains operationally bounded. Admit the
semantic signal only when it produces additional useful, source-bearing hits
that lexical retrieval misses, without worsening harmful recall or hiding why a
result appeared. Otherwise retain lexical retrieval.

## Guardrails and non-goals

- Preserve the append-only graph, existing node and edge taxonomy, and
  `derived_from`/`supersedes` semantics.
- Preserve observed facts, one-digest authority, independent review, and human
  control over consequential decisions.
- Never make vector similarity, graph proximity, an LLM summary, or an
  LLM-as-judge verdict authoritative.
- Never silently merge shared facts with private engine heuristics.
- Never persist secrets or make raw conversation capture the default.
- Do not introduce a new database, cloud dependency, memory UI, or broad
  ingestion program in the first delivery.
- Planning may proceed when retrieval is unavailable, but degradation must be
  explicit rather than silently returning no memory.

## Relationship to existing work

This recommendation advances rather than replaces the existing direction:

- [`memory-artifact.md`](memory-artifact.md) established the canonical Memory
  artifact and deliberately deferred semantic retrieval, backfill, and
  forgetting until a quality bar existed.
- [AOSV1-094](../reviews/2026-07-brutal/tasks/E11-outcome-aware-routing-memory-skills-and-impact/AOSV1-094-upgrade-memory-into-sourced-contradiction-aware-organizational-facts.md)
  already proposes source, confidence, scope, expiry, contradiction, semantic
  retrieval, visible degradation, and harmful-recall evaluation.
- Queued Idea `01KY877YH446A428V6Q2XZY8SE` supplies the required Memory
  Firewall and should remain the prerequisite.

The roadmap change recommended here is to bring forward the smallest
firewall-and-retrieval slice because live Memory volume now demonstrates the
failure condition anticipated by the original design note.

## External techniques worth borrowing

- [Greplica](https://autoloops.ai/) combines keyword, embedding, and graph
  signals and periodically saves structured engineering context. Its retrieval
  composition is a useful reference; its separate local graph is not needed.
- [memU](https://github.com/NevaMind-AI/memU) provides cross-harness adapters
  that mine session logs and let the agent distill reusable skill Markdown.
  The adapter boundary and explicit skill artifact are useful references.
- [Cloudflare Agent Memory](https://blog.cloudflare.com/introducing-agent-memory/)
  separates bulk ingestion, explicit remembering, scoped profiles, recall,
  source identification, and supersession. Its pipeline is a useful reference;
  a managed store would duplicate Agent OS authority.
- [OpenMemory MCP](https://mem0.ai/blog/introducing-openmemory-mcp) validates the
  value of a small `add/search/list` MCP surface, but its destructive
  `delete_all_memories` operation conflicts with Agent OS correction semantics.
- [Warp Agent Memory](https://www.warp.dev/oz/agent-memory) validates demand for
  cross-harness continuity, but it is a research preview and does not provide a
  capability that justifies replacing Agent OS's existing shared graph.
- [DecentMem](https://arxiv.org/abs/2605.22721) reports gains from per-agent
  dual-pool memory across several multi-agent benchmarks. It is relevant to a
  future shadow trial for engine-specific procedural heuristics, not to
  canonical facts or present roadmap priority.

## Bottom line

Agent OS does not need another memory database. It needs a trustworthy,
query-driven retrieval and synthesis layer over the memory it already owns.
The highest-leverage next move is:

> **Memory Firewall → governed lexical `search_memory` → measured Oracle
> adoption → higher-signal capture → evaluation-gated semantic retrieval.**
