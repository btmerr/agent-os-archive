---
title: Graph evidence for Agent OS research influences
source: repo
fetched: 2026-09-08
reverify: 90
topics: provenance, papers, research, attribution
kind: research
corpus_status: current
---

# Graph evidence for research influences

Read-only inspection on September 8, 2026 searched all nodes in the local graph
for `arxiv`, `SlopCodeBench`, `OrchBench`, and `NOOA`. There were 97 matching
records, including 83 with recognized paper identifiers or names. Historical
node payload status is not a current backlog verdict: revisions and retirement
can live in later records. These IDs establish recorded provenance only.

| Source | Recorded graph evidence | Current implementation check |
| --- | --- | --- |
| [CodeMonkeys](https://arxiv.org/abs/2501.14723) and [Scaling Test-Time Compute for Agentic Coding](https://arxiv.org/abs/2604.16529) | Idea `01KZCG184824PGB64E8E0VZ2GT` cites both for a Best-of-N candidate proposal, alongside Salesforce TEX. | No production adoption established. |
| [SWE-EVO](https://arxiv.org/abs/2512.18470) and [RoadmapBench](https://arxiv.org/abs/2605.15846) | Idea `01M0XJ1N7DR935FR8TQK6VMQAQ`, later revision `01M15T51TPP3WHQQ3PW6YTJPHZ`, cites both for Program benchmark work. | `tools/program_bench.py` and its fixtures exist; commit `e4bd36e1` records the case schema and suite. No published benchmark score is claimed. |
| [Dive into Claude Code](https://arxiv.org/abs/2604.14228) | Idea `01KZCG17QKJ633XXXF62EEPYCR` cites it for a harness-evaluation lane, alongside a Cline report. | Existing prompt registry is related; delivery of the proposed evaluation lane was not established. |
| [PEEK](https://arxiv.org/abs/2605.19932) | Idea `01KZE4XT3DMV0CA510KWWBBZ43` names PEEK as its research basis for a repository Orientation Map; later revision `01KZEYPPV48KNQ13XMSTD0VPN3` retains that basis. | `agentos/orientation_map.py` implements deterministic entries, bounds and invalidation. Commit `c91a5916` introduced the builder/resolver. |
| [Developer-agent misalignment study](https://arxiv.org/abs/2605.29442) | Idea `01M0XJ08N94H1XSCAEPD1Z2QXB` and revision `01M0XM8X81SNRPH8KZXHWJP7MM` cite the study for executable obligations. | `agentos/execution_contract.py` defines the obligation contract. Commit `491886e7` binds newly composed Missions to it. |
| [Cross-Model LLM Code Review](https://arxiv.org/abs/2607.21656) | Idea `01KZCG17HE9YP9Y3DD6JWZSR05` cites the paper and a Greptile report for directional reviewer capability. Missions `01KZE244MF3TEAAE783353DJV8` and `01KZE2FW8EHEH7RZ9M9H5CGGZ9` specify validation and the tier taxonomy. | `agentos/routing.py` contains the capability-tier validator and guard; `agentos/routing_policy.json` records the taxonomy. |

Paper titles and identifiers were checked against their arXiv landing pages.
The original Greptile, Cline, and Salesforce article URLs were not recovered;
their numerical claims are deliberately not reproduced as product evidence.
No graph records were changed, no benchmark was run, and no current queued
status was inferred from these historical payloads.
