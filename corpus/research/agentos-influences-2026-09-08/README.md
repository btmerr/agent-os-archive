---
title: Where Agent OS gets its power — research and implementation lineage
source: repo
fetched: 2026-09-08
reverify: 90
topics: commercialization, provenance, research, attribution, product-positioning
kind: research
corpus_status: current
---

# Where Agent OS gets its power

Agent OS combines replaceable coding agents with explicit authority, durable
execution state, candidate-bound evidence, and owner-controlled acceptance.
Its product value comes from making those mechanisms work together across a
software change. The references explain the design lineage; the implementation
and observed results must substantiate the product claims.

This inventory contains **190 entries, including 24 papers**, and a bibliography
of **144 reference URLs**, plus 62 occurrences of references recorded without a
URL scheme. Entries distinguish actual software use, demonstrated
research-to-implementation trails, recorded design inputs, future experiments,
and historical comparisons. They are not 190 independent inventions or 190
implemented features.

- [Readable register](REGISTER.md): each source, its connection, code or document
  evidence, and limits.
- [Sortable influence register](influences.csv): the same entries for commercial
  briefs, diligence, or a future attribution page.
- [Reference bibliography](references.csv): URLs and recorded locations.
- [Unresolved references](unresolved-references.csv): original domain/path strings
  whose complete source identity needs confirmation.
- [Graph source evidence](GRAPH-SOURCES.md): research-bearing Idea/Mission IDs
  and corresponding implementation checks.
- [Coverage record](coverage.json): exact repository snapshot and search scope.

## The strongest research-to-implementation stories

These are more useful than a long list of famous projects because the connection
can be inspected.

| Research | Recorded path into Agent OS | Implemented result | Honest product explanation |
| --- | --- | --- | --- |
| [SlopCodeBench](https://arxiv.org/abs/2603.24755) | The meter explicitly attributes the paper; main-history commit `b153eb84` introduced it. | [Code-quality metrics](../../../tools/slopcheck.py) measure erosion, verbosity, clones and changes from a baseline. | Agent OS has tooling to inspect how repeated edits change maintainability, beyond whether a candidate passes a test. |
| [PEEK](https://arxiv.org/abs/2605.19932) | A source-linked Orientation Map Idea precedes commit `c91a5916`. | [Orientation builder/resolver](../../../agentos/orientation_map.py) records repository facts with source paths, bounds and invalidation. | Repository orientation can be retained with traceable sources and explicit staleness checks. Universal prompt injection and measured savings are not established here. |
| [Developer-agent misalignment study](https://arxiv.org/abs/2605.29442) | A source-linked executable-obligation Idea leads to commit `491886e7`. | [Obligation contracts](../../../agentos/execution_contract.py) represent requirements and evidence obligations inside canonical execution contracts. | Approved requirements can remain explicit through execution and evaluation instead of relying only on conversational memory. |
| [Cross-Model LLM Code Review](https://arxiv.org/abs/2607.21656) | Source-linked directional-review Ideas and Missions map to current routing code. | [Capability-tier policy and guard](../../../agentos/routing.py) check the selected reviewer against the executor. | Reviewer selection considers direction and declared capability, in addition to provider separation. This is not a claim of the paper's measured uplift. |
| [SWE-EVO](https://arxiv.org/abs/2512.18470) and [RoadmapBench](https://arxiv.org/abs/2605.15846) | Program benchmark Ideas explicitly cite both; commit `e4bd36e1` records the suite. | [Program benchmark infrastructure](../../../tools/program_bench.py) supports deterministic long-horizon fixtures. | Evaluation infrastructure can test continuity and constraints across a sequence of work. It does not establish a public benchmark score. |

The [graph evidence note](GRAPH-SOURCES.md) preserves the originating IDs.
These trails support an influence claim, not sole causation or reproduction of
every algorithm in a paper. This audit inspected code and records; it did not
re-run product behavior or benchmark experiments.

## The product story that the implementation supports

The canonical positioning remains [verified change-control for AI coding
agents](../../../docs/POSITIONING.md). A useful commercial explanation is:

> Agent OS gives AI software changes a chain of accountability: what you
> authorized, which agent did the work, what evidence was observed, how the
> result was reviewed, and which exact commit is ready for your acceptance.

The implementation supports five connected demonstrations:

1. **Carry the owner's intent into execution.** Show a Work revision, its
   approved specification and base, and the exact authority binding. Change a
   material input and show the stale approval being refused.
2. **Recover from interruptions using durable state.** Show the workflow's
   versioned transition and effect records. Demonstrate recovery for a tested
   failure case without claiming that every external operation is exactly-once.
3. **Make acceptance depend on evidence.** Show criterion-level observations and
   the exact candidate they cover. Keep unobserved outcomes visibly unproven.
4. **Use review where the configured workflow requires it.** Show the guarded
   lane's recorded independent review, its requested/actual reviewer, and any
   fallback. Fast lanes have different review behavior; avoid an every-change
   review claim that erases that distinction.
5. **Let the owner inspect and act across surfaces.** Trace the same Work,
   Build, decision and result through the web/native product. The value is
   continuity of meaning and authority, not merely having a phone app.

These mechanisms draw on established software engineering: explicit state
machines, content addressing, transactional outboxes, compare-and-swap, versioned
read projections, separation of duties, and source-linked retrieval. The register
marks these as implemented techniques without inventing an original paper or
claiming a framework supplied their implementation.

## What was used, what was learned, and what was deliberately deferred

**Concrete software use.** Python, SQLite/FTS5, Git, GitHub/gh, MCP, provider
adapters, SwiftUI/UIKit/APNs, HTTPX, cryptography, optional Textual, vendored
force-graph, and fonts have direct code or manifest evidence. PostgreSQL/Psycopg
and DuckDB have migration/analytics code; production cutover is a separate claim.
Playwright, coverage.py and ast-grep belong to development/proof tooling.

**Selected lessons from other architectures.** NOOA informed typed completion
and evidence discussions, but its runtime was not adopted. Temporal supplies a
durable-workflow comparison, not Agent OS's workflow engine. memU, Cloudflare
Agent Memory, OpenMemory, Greplica and Warp informed memory discussions without
becoming an alternate authoritative memory store. Event-sourcing/CQRS references
in the September migration plan postdate the original graph and should not be
presented as its proven origin.

**Design lineage.** Apple guidance and native-app studies informed platform
adaptation. Flighty supplied a cause-oriented status precedent; Working Copy a
graph/diff precedent; Procreate and Muse spatial canvas precedents; LumaFusion a
timeline precedent. The register also includes the wider native-app canon,
Linear/Vercel/Warp/Zed references, and design-system/process sources. Much of
the early cockpit navigation was retired. Today's authority is
[Work / Builds / Library](../../../docs/design/DESIGN_SYSTEM.md).

**Future and historical work.** ACM, SWE-Router, co-failure research, structured
disagreement, CodeMonkeys and other test-time scaling work remain proposals or
research unless stronger implementation evidence is stated. The SWE-bench-Live
tooling remains in the repo, but the [September 1 record explicitly abandons
SWEQB](../../notes/2026-09-01-review-adjudication-study.md). It cannot supply a
current competitive score. OneCLI/Akeyless belong to commercial architecture
planning, not a completed customer credential-broker claim.

The September 8 Multigrid, UI Potion, Agent Practice and Agor notes generated
new proposals. They cannot retroactively be the source of Agent OS features
that existed before those reviews.

## How to use this for commercialization

Lead with the customer's outcome and show its evidence path. Use research as
support for why a design choice matters. Reserve third-party benchmark numbers
for accurately attributed descriptions of that study; do not present them as
Agent OS speed, quality or cost improvements.

A short technical narrative can connect four ideas:

- Long-horizon research motivates preserving requirements, context and quality
  across iterations.
- Durable-systems techniques make interruptions and stale state explicit.
- Review research motivates testing the reviewer as well as the executor.
- Product design makes authority and evidence understandable when the owner
  needs to make a decision.

Quantified claims about defect reduction, completion uplift, owner time saved,
or cost per accepted outcome still need Agent OS measurements with stated
baselines and populations. The [review adjudication study](../../notes/2026-09-01-review-adjudication-study.md)
also distinguishes block precision from recall and from improvement over a bare
agent. This inventory supplies provenance, not those missing measurements.

For external wording, follow the [claim lexicon](../../../docs/CLAIM_LEXICON.md).
A locally checked graph is not signed or externally witnessed. Current
containment depends on the engine and placement. Referencing a project's design
does not establish an endorsement, partnership, or incorporated code.

The register records the roles of dependencies, source-available products,
proprietary services and papers; it does not label every named project open
source. This is not a transitive dependency
SBOM or license clearance. Where vendored code is identified, its existing notice
is linked; named competitor references do not imply any right to reuse code.

## Coverage and remaining attribution gaps

Snapshot: `963be5e1a82ab5d869670bfea1cdd8e1a9dc527b`, September 8, 2026.

The discovery pass scanned 698 tracked Markdown, Python, TOML, Swift and text
files outside `tests/`, including current research, archives, skills, source,
manifests and notices. Named references were manually added. Targeted Git history
established several introduction commits. A read-only all-node graph search
added eight papers absent from the checked-in bibliography; a separate Memory
API read returned 500 records. All 24 paper identities were checked against
arXiv or the original publisher. That is bibliographic validation, not scientific
replication.

The inventory is a broad account of recorded evidence, not a claim to
recover every influence Brian or a model ever encountered. Deleted file history,
binary/PDF-only citations, private conversations, external personal skill
libraries and every semantic graph reference were not exhaustively searched.
Some old research contains names without recoverable primary URLs. Such rows
remain historical mentions rather than receiving guessed attribution. The
bibliography excludes private operational URLs, first-party PR/design links,
fixtures and download templates. Constructed WWDC links are labeled as such.

The remaining attribution work is precise: establish causal links for the rows
currently marked unproven, recover missing original sources, and attach measured
Agent OS outcomes to the commercial claims that need them. This report does not
start those experiments or resume the migration.
