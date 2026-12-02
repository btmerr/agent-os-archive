# JIT corpus retrieval evaluation — pre-promotion report

**Date:** 2026-08-11
**Status:** Offline gate passed; automatic Agent OS prompt injection remains
unapproved pending opt-in creator-journey evidence.

## Delivered retrieval path

- One stdlib retrieval implementation in `agentos/corpus.py` behind the CLI
  and the engine-neutral packet contract; production model consumers are not
  wired before the promotion gate.
- Digest-current, locked atomic FTS5 rebuild over Git-tracked `corpus/`,
  `docs/`, and `.claude/skills/`. Untracked files and the gitignored
  `.agents/skills/` local mirror are not sources, so clean clones and the owner
  checkout agree.
- H1–H3 ancestry with a 3,500-character chunk ceiling and FTS-matched packet
  excerpts, so evidence beyond the start of a chunk is not truncated away.
- Caller-classified trigger policy, complete pre-filter candidate scans,
  deterministic filtering/ranking, chunk-integrity validation, explicit
  skipped/empty/degraded states, source/currentness/qualification metadata, and
  a maximum of four source-diverse hits / 4,800 rendered characters.
- Model-neutral `search --json`, `packet`, `shadow`, `eval`, and expanded
  `doctor` commands.

## Index evidence

The old state-root index contained 1,584 chunks from 201 files, with a maximum
chunk of 67,654 characters, and could report freshness without checking index
coverage. The rebuilt v2 index at the initial evaluation point contained:

| Measure | Result |
| --- | ---: |
| Selected source documents | 294 |
| Indexed documents after exact-content deduplication | 293 |
| Bounded chunks | 2,428 |
| Maximum allowed chunk | 3,500 characters |
| Source/index/schema doctor errors | 0 |
| Physical duplicate groups reported | 1 |

The one exact duplicate is the pair of retained July Codex review documents.
It is deduplicated in the derived index but not deleted from repository history.
Four divergent local `.agents` mirrors are reported and ignored.

## Fixed offline evaluation

Command:

```bash
python3 tools/corpus.py eval
```

Thirty-one source-labeled cases span planning, execution, failure recovery,
verification, review, and consequential-action retrieval. They cover
authority, procedures, CLI/tool failures, design doctrine, product research,
stale/historical exclusions, and multiple engine families. Results on the
candidate implementation use `agentos.corpus-eval.v2`, which requires at
least one delivered-excerpt label instead of accepting path labels alone:

| Metric | Required | Observed |
| --- | ---: | ---: |
| Must-hit recall@3 | ≥ 0.90 | **1.00** |
| Useful precision@3 | ≥ 0.75 | **0.892** |
| Harmful/forbidden hits | 0 | **0** |
| Required delivered-excerpt recall@3 | 1.00 | **1.00** |
| Ready packets | all | **31/31** |
| Deterministic repeated packets | all | **31/31** |
| Raw-FTS baseline recall@3 | comparison | 0.935 |
| Raw-FTS baseline precision@3 | comparison | 0.505 |
| Maximum packet size | ≤ 4,800 chars | **3,967** |

Identical request/index inputs produce identical packet bytes and digests.
Changing only the engine name (for example Grok versus Claude) does not change
the packet.

The failure-recovery set includes a regression where the correct
`docs/AGENT_API.md` chunk contains `retry.recompose_candidate_changed` beyond
the old 1,100-character prefix. The gate now requires that the delivered
excerpt itself contain the labeled recovery evidence; a correct source path
with the relevant text truncated away no longer passes.

No incident capsule was added: every required fact in the fixed cases was
retrievable from existing bounded source material. New capsules should be
driven by repeated real misses, not written speculatively.

## Shadow evidence

One standalone Codex execution-stage shadow request was recorded without
showing packet contents to the model:

- Packet: `sha256:c5d30e0527925b417699a5d270db53c13720aae543ef5c7627816fba5b1ad451`
- Receipt: `sha256:7e10513f004b865931aa2671812e525d21a2b35bf040913258316ad25fa4262f`
- Local evidence: `<state-root>/corpus-experiments/shadow.jsonl` (0600)

## Promotion gate still open

Automatic Oracle, Brain, executor, recovery, verification-review, and reviewer
prompt integration is deliberately absent. Before that behavior-changing
change:

1. Run representative shadow requests at planning, path-discovery, failure,
   and review moments.
2. Run ten explicitly opt-in low-risk sessions across at least four healthy
   model families, including at least two beyond Codex/Claude.
3. Record plan corrections, repeated-error avoidance, owner effort, irrelevant
   context, packet cost, and outcome without retaining raw transcripts.
4. Present the creator-journey report to Brian for explicit promotion approval.

Embeddings, GraphRAG, external vector services, graph taxonomy changes, and
automatic corpus writes remain out of scope unless lexical misses provide new
evidence for them.
