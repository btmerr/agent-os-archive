# Shared-memory implementation — one-shot execution prompt

**Date:** 2026-07-29
**Status:** Retired execution prompt; do not run

Current Memory code and graph authority supersede this one-shot prompt. It is
retained only as historical evidence. Companion to
[`2026-07-29-agent-os-shared-memory-recommendation.md`](2026-07-29-agent-os-shared-memory-recommendation.md).

Reviewer notes baked into this prompt (from the pre-execution review):
legacy-node defaulting is pinned explicitly; contradiction status is scoped
to explicit links only; ranking is frozen to deterministic filters + BM25 +
fixed tie-breaks on the `tools/corpus.py` FTS5 pattern; the eval fixture set
is mined from real history, not invented; the Oracle default flip is an
owner Decision and the prompt hard-stops there.

---

Paste everything between the rules into the new session verbatim:

---

Implement the approved shared-memory recommendation in
corpus/notes/2026-07-29-agent-os-shared-memory-recommendation.md — delivery
steps 1–4 only (Firewall → lexical search_memory → shadow evaluation →
policy-gated Oracle adoption). Steps 5–7 (capture narrowing, embeddings,
Markdown export) are OUT of scope. Work directly on branches; deliver draft
PRs; never merge, deploy, or restart serve (one-merger rule).

READ FIRST, in order: the recommendation note above (it is the spec);
corpus/notes/memory-artifact.md; AGENTS.md invariants; docs/AGENT_API.md;
docs/MCP.md; docs/SECURITY_THREAT_MODEL.md; the AOSV1-094 task file it links.

RECON BEFORE ANY EDIT:
- git fetch; branch each slice from current origin/main.
- Check for in-flight overlap: `gh pr list` for memory/firewall PRs, and
  `python3 tools/mcpcall.py list_queued_ideas` for the Memory Firewall idea
  01KY877YH446A428V6Q2XZY8SE. If a mission already delivered or is running
  the firewall, BUILD ON ITS ARTIFACTS — do not duplicate.
- `python3 tools/mcpcall.py doctor` before assuming pipeline health.

HARD INVARIANTS (violating any is a stop-and-report):
- Append-only graph. No new node or edge types. Firewall metadata is payload
  fields on NEW Memory nodes plus one documented deterministic default rule
  for legacy nodes: legacy = observational, internally-sourced trust class,
  no expiry, scope = its recorded repo_root. Corrections stay `supersedes`.
- Fully deterministic and LLM-free. No embeddings, no vector store, no
  model-ranked results. Responses are typed hits with source node id +
  digest, currentness/supersession status, scope, match reason, and an
  explicit `degraded` field when a retrieval component fails (never a
  silent empty result).
- Contradiction status v1 = explicit supersedes chains and same-scope
  duplicate-key conflicts ONLY. No fuzzy contradiction detection.
- Derived signals (prior-art Jaccard, co-occurrence) may propose candidates
  but are labeled derived and never authoritative; keep them distinguishable
  from canonical Memory facts in the response shape.
- MCP/API surface changes require matching doc-table updates and
  tests/test_docs_consistency.py in the same change (path-violation death
  otherwise). New policy keys trip the settings.html category test and the
  response_shape fixture (regenerate it).
- `python3 tools/test_gate.py` must stay green and under 60s, checked via
  its REAL exit code. The FTS index must build lazily at the state root
  (follow tools/corpus.py's pattern), never inside the gate.

DELIVER AS FOUR DRAFT PRs, each ≤6 writable files and ≤1200 diff lines,
gate-green before delivery:

PR1 — Memory Firewall (spec §Recommended-product-shape-1):
New agentos/memory_firewall.py: pure, deterministic retrieval-eligibility
over a Memory payload — trust/taint class, observational vs instructional,
repo+subsystem/path applicability, currentness/expiry, supersession. Wire
validation into the record_memory write path (Agent API + MCP). Tests must
include poisoned-content fixtures proving untrusted instructional text
(repo text, web content, tool output, transcripts) is never eligible to
become prompt instructions, plus the legacy-default rule.

PR2 — search_memory (spec §2):
Lexical retrieval over current Memory heads: SQLite FTS5 (BM25) at the
state root; deterministic pre-filters in the spec's order (authority/trust
→ scope → currentness) BEFORE ranking; fixed tie-breaks (score, then node
id) so output is byte-stable. Read-only Agent API route + MCP tool
`search_memory` + doc tables + tests, including: component failure returns
`degraded: true` with partial results; superseded facts excluded; derived
mission matches (reuse agentos/memory.py prior-art) returned in a separate
typed section, never merged with canonical facts. No Oracle behavior change
in this PR.

PR3 — evaluation harness (spec §Evaluation):
tools/memory_eval.py + a fixtures file. Mine the fixture cases from REAL
history (planning jobs, missions, decisions in the graph) covering the
spec's categories: exact-term, paraphrase, path-specific, corrected/
contradicted, stale, related merged+failed missions, cross-repo near-match,
poisoned instructional content, deliberate component failure. Clearly mark
any case you had to synthesize. Run three arms — no memory / newest-20 /
governed lexical — and emit a deterministic report (useful source-backed
hits in top-k, harmful/stale/cross-scope hits, prompt tokens, latency,
silent-vs-visible degradation). Do NOT build an embeddings arm.

PR4 — policy-gated Oracle adoption (spec §Delivery-4):
Policy key `memory.retrieval` = `newest20` (default) | `search`. In
`search` mode the planner's memory_context comes from the governed query
path (task-derived query, bounded count/tokens); newest-20 remains the
rollback. Include a shadow logging mode if cheap. DO NOT flip the default:
adoption is an owner Decision. When PR1–PR4 are delivered and the eval
report exists, STOP and surface the decision with the evidence; if this
becomes owner-blocking, follow the human-attention rule (agent-os
attention raise / the repo's documented channel) rather than burying it
in logs.

FINAL REPORT: list the four PR URLs, gate timings/exit codes, the eval
numbers per arm, the legacy-default rule as implemented, any deviation
from the spec with its reason, and the exact single decision Brian must
make (flip memory.retrieval to `search`: yes/no) with your recommendation.
