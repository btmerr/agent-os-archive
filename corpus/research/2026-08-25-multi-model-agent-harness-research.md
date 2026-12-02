---
title: State of the art in multi-model agent harnesses
source: Grok/X discovery reconciled with primary technical sources and Agent OS
fetched: 2026-08-25
topics: multi-agent systems, coding agents, orchestration, context, verification, routing
kind: research
corpus_status: current
---

# State of the art in multi-model agent harnesses

## Decision summary

The frontier is not a larger permanent agent team. It is a deterministic
control plane that selects the smallest useful topology for each task, keeps
raw state outside model context, isolates effects, and measures whether an
extra model adds independent evidence.

Agent OS already has, or has queued, most of the structural baseline:
worktree isolation, durable graph state, a workflow-effect outbox, exact-head
verification, independent review, provider-neutral execution envelopes,
contained Linux and Mac placement, Program DAGs, bounded handoffs, completion
obligations, and evidence-led routing. Rebuilding those ideas under a new
framework would add cost without a new outcome.

Five additional experiments survive the duplicate check:

1. Select single-agent or multi-agent topology from measured task traits.
2. Compare reversible context policies on the long-horizon benchmark.
3. Route from a bounded early trajectory, before paying for a failed run.
4. Select model teams from measured co-failure, not vendor diversity.
5. Test structured reviewer disagreement and verifier-horizon drift.

They belong on the future shelf. None is ready for the graph until the queued
Program benchmark and its underlying contracts land.

## Method and evidence standard

The first pass used the local Grok-backed `grok-x-research` skill to find
current practitioner language, failure reports, and source leads. The search
converged on five recurring complaints: duplicate work, lossy handoffs,
same-repository collisions, false completion, and reviewer agreement without
evidence. X posts were discovery evidence only. They did not support any
load-bearing claim in this note.

The second pass checked the repo corpus, current code, and all 46 queued Idea
heads. It then verified the retained mechanisms against official engineering
reports, protocol specifications, and primary papers.

The evidence has limits. Vendor engineering reports describe their own
systems. Recent arXiv papers may not have independent replication. Benchmark
results do not prove production value inside Agent OS. Every proposed change
therefore starts as an offline or shadow experiment with a predeclared exit.

## What the strongest systems now do

### 1. Separate the control loop, durable session, and execution environment

Anthropic's Managed Agents architecture makes the session an append-only log,
the harness a replaceable control loop, and each sandbox a replaceable tool.
Credentials stay outside generated-code environments. A failed harness can
rebuild from the session log, while a failed sandbox can be reprovisioned.
[Anthropic: Scaling Managed Agents](https://www.anthropic.com/engineering/managed-agents)

OpenAI's current Agents SDK reaches the same boundary from another direction:
externalized state, portable workspace manifests, controlled sandboxes, and
snapshot/rehydration after a container disappears.
[OpenAI: The next evolution of the Agents SDK](https://openai.com/index/the-next-evolution-of-the-agents-sdk/)

This validates Agent OS's graph/control-plane and remote-execution direction.
It does not justify a second state store or another orchestration service.

### 2. Select topology from task shape

Google Research evaluated 180 configurations across single, independent,
centralized, decentralized, and hybrid topologies. Multi-agent coordination
helped parallelizable work and could hurt sequential work. Its predictive
model selected the best architecture for 87% of unseen tasks in that study.
[Google Research: Towards a science of scaling agent systems](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/)

OrchBench reached the same practical warning through deterministic plan
simulation. Preserving task-critical information predicted quality better
than adding agents, and coordination failures eroded the benefit of
parallelism. Its simulated scores correlated with Claude Code executions in
the authors' evaluation.
[OrchBench](https://arxiv.org/abs/2607.25656)

The useful unit is therefore not "agent count." It is a topology decision
bound to decomposition quality, dependency depth, information-transfer cost,
and proof availability.

### 3. Keep raw history recoverable while changing the active context

Anthropic reports that clean context resets plus structured artifacts can
restore coherence, but that resets add latency and depend on handoff quality.
Its newer architecture keeps the complete session separate from the model's
current context so the harness can reread or transform old events later.
[Anthropic: Harness design for long-running applications](https://www.anthropic.com/engineering/harness-design-long-running-apps)

Agentic Context Management adds two model-facing operations: offload a span
while preserving its raw messages, and query those messages later. The paper's
important property is reversibility, not autonomous summarization. Its own
analysis also finds that strong models do not reliably invoke context tools
without specific training.
[ACM: Agentic Context Management](https://arxiv.org/abs/2607.23809)

Agent OS should retain raw graph/session facts and test context policies. It
should not let a model-authored summary replace authority or evidence.

### 4. Put deterministic execution and external evaluation around generation

Anthropic's long-running harness separates planner, generator, and evaluator.
Its compiler experiment used continuous executable tests to let parallel
agents converge on disjoint failures over roughly two thousand sessions.
[Anthropic: Building a C compiler with parallel agents](https://www.anthropic.com/engineering/building-c-compiler)

Adversarial Review reports that one reviewer plus one critic can outperform a
larger review team, but only when the protocol forces evidence-grounded
disagreement. A naive version produced false consensus.
[Adversarial Review](https://arxiv.org/abs/2608.18167)

The Verification Horizon paper explains the deeper limit: any automated gate
is a proxy for intent, and optimization can saturate or game that proxy.
[The Verification Horizon](https://arxiv.org/abs/2606.26300)

This supports calibration, hidden challenges, and signal retirement. It does
not support reviewer quorums or a model vote as release authority.

### 5. Route on observed trajectories and measured complementarity

SWE-Router lets a cheaper model take a few exploratory turns, then routes from
the partial trajectory instead of the issue text alone. This addresses a real
information gap: two similar issue descriptions can reveal very different
scope after repository inspection.
[SWE-Router](https://arxiv.org/abs/2607.00053)

Research across 67 frontier models shows why generic model ensembles often
disappoint. The useful limit is the all-models-wrong rate on the same cases,
not average pairwise correlation or the number of vendors. On checkable tasks
in that study, combinations rarely beat the best single model without a
strong query-level routing signal.
[When Does Combining Language Models Help?](https://arxiv.org/abs/2606.27288)

Agent OS already measures individual engines. The missing experiment measures
conditional incremental value: which second engine catches errors the first
engine actually makes.

### 6. Keep effects durable and permissions outside model narration

Temporal's agent integrations keep the control workflow replay-safe and run
LLM/tool calls as recorded activities. A restart replays history instead of
reissuing completed calls. This is the correct conceptual boundary even when
Temporal is not the implementation.
[Temporal durable AI](https://github.com/temporalio/documentation/blob/main/docs/ai/index.mdx)

Anthropic's containment review puts the same principle at the security layer:
the deterministic environment boundary must cap what probabilistic models and
monitors can reach.
[Anthropic: How we contain Claude](https://www.anthropic.com/engineering/how-we-contain-claude)

Agent OS already has a reducer, durable outbox, idempotency, capability work,
and contained placement. The right next step is to finish and test those
contracts, not replace them with a general workflow engine.

### 7. Protocols help interoperability, not correctness

ACP v2 standardizes client-to-agent sessions, updates, permission requests,
resume, cancellation, and stop reasons.
[Agent Client Protocol v2](https://github.com/agentclientprotocol/agent-client-protocol/blob/main/docs/protocol/v2/overview.mdx)

A2A 1.0 standardizes discovery, tasks, messages, artifacts, streaming, and
cross-organization authentication.
[A2A 1.0](https://a2a-protocol.org/latest/announcing-1.0/)

Neither protocol supplies Agent OS's authority, containment, exact-candidate
identity, or completion truth. The repo also contains a retired ACP plan. Do
not revive it until a supported production engine can replace a brittle parser
with a materially better structured path.

## Agent OS gap map

| Frontier mechanism | Agent OS position | Remaining gap |
|---|---|---|
| Durable session separate from compute | Graph, worker plane, outbox; Fly and JobEnvelope work queued | Finish queued work |
| Isolated parallel work | Worktrees and optimistic admission; Program dispatcher queued | No evidence-led topology selector |
| Structured handoff | Program continuity snapshot queued | No controlled context-policy comparison |
| External verification | Exact-head gates, independent review, clean-Machine verification queued | No verifier-horizon or false-consensus test |
| Multi-model routing | Routing ledger, exploration and escalation work queued | No partial-trajectory decision or co-failure measure |
| Containment and credentials | Seatbelt plus authority compiler, secretless Fly cells, mutation broker queued | Finish queued work |
| Structured agent protocols | Historical ACP research only | Watch for real engine support; no current build case |

## Additional future ideas

The detailed dormant briefs are:

1. [Adaptive topology and harness ablation lab](../plans/future-ideas/10-adaptive-agent-topology-lab.md)
2. [Lossless context-policy lab](../plans/future-ideas/11-lossless-context-policy-lab.md)
3. [Trajectory-gated model escalation](../plans/future-ideas/12-trajectory-gated-model-escalation.md)
4. [Co-failure-aware model teams](../plans/future-ideas/13-cofailure-aware-model-teams.md)
5. [Verification horizon and structured disagreement](../plans/future-ideas/14-verification-horizon-and-structured-disagreement.md)

## Deliberate no-build calls

- Do not make maximum parallelism the default. Use one agent when the work is
  sequential or fits one coherent context.
- Do not add a peer-to-peer agent mesh. It weakens central authority and adds
  message, conflict, and failure states without proven coding value.
- Do not replace the graph and outbox with Temporal. Borrow the replay-safe
  activity boundary and test it in the current design.
- Do not add a vector database for context management. Start with exact raw
  event references and measure recall before adding approximate retrieval.
- Do not add reviewer votes or majority approval. Executable proof and one
  binding authority remain stronger.
- Do not revive ACP/A2A integration work until an engine and user need make a
  structured path measurably better than the maintained CLI adapter.

## Grok/X discovery record

Grok surfaced current discussion around lossy context, duplicate work,
same-repository collisions, false completion, and verifier calibration. These
links are retained as practitioner leads, not verified factual sources:

- [Context engineering discussion](https://x.com/CoreyGallon/status/2091604463559541210)
- [Compaction discussion](https://x.com/pauliusztin_/status/2089993270575190262)
- [Multi-agent failure discussion](https://x.com/hanakoxbt/status/2084418314873250194)
- [Verification discussion](https://x.com/jackyk02/status/2089421448784023553)
- [Structured review discussion](https://x.com/omarsar0/status/2091631620025647184)

The primary sources above, not these posts, support the recommendations.
