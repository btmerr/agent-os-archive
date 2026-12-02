---
title: Adaptive agent topology and harness ablation lab
source: 2026-08-25 multi-model harness research
fetched: 2026-08-25
topics: orchestration, multi-agent, topology, evaluation
kind: research
corpus_status: current
---

# Adaptive agent topology and harness ablation lab

Status: **dormant and not queued**

## Outcome

Build an offline experiment that determines when Agent OS should use one
agent, independent parallel investigators, or a centralized Program. Use the
same task, model pool, total token budget, time budget, repository snapshot,
and verifier across arms.

The lab should measure:

- accepted and partial task outcome;
- constraint and obligation retention;
- duplicate work and conflicting edits;
- handoff omissions;
- wall time, model tokens, compute cost, and owner interventions;
- verification failures and escaped defects.

Train or encode a topology selector only after task traits predict a stable
benefit on held-out cases. Relevant traits include dependency depth,
parallelizable leaves, writable-scope overlap, expected context size,
available executable proof, and information-transfer cost.

## Boundaries

- Start with the queued long-horizon Program benchmark. Do not create a second
  benchmark corpus.
- Do not revive the retired OrchBench simulator task list. This lab compares
  real Agent OS benchmark arms after the queued Program contracts land.
- Keep the first version offline. It cannot change live admission or routing.
- Treat decentralized peer-to-peer coordination as a comparison arm only, not
  a proposed production architecture.
- Count all worker, coordinator, reviewer, retry, and composition cost.
- Reject the project if no topology beats the single-agent baseline on a
  predeclared quality-and-cost measure.

## Adjacent queued work

This experiment consumes the long-horizon Program benchmark
`01M0XM6YJ1Q7V54BDHZ15BGD7Q`, verified Program contract
`01M0XM6YTMKH9BXW1FGBKDSNRK`, continuity snapshot
`01M0XM6ZASQF4MX6F1F16EZJMA`, and dispatcher
`01M0XM6ZJPPKJY2G57QT12R800`. It does not duplicate them.

Primary evidence:
[Google agent-system scaling study](https://research.google/blog/towards-a-science-of-scaling-agent-systems-when-and-why-agent-systems-work/)
and [OrchBench](https://arxiv.org/abs/2607.25656).

## Evidence update 2026-09-11

Retrieval-conditioned topology selection from a code-structure index cut
misrouting from 30.1% to 8.2% with provable budget conservation
([RGAO, arXiv:2605.05657](https://arxiv.org/abs/2605.05657)). Google's
study reports independent multi-agent error amplification of 17.2x versus
4.4x under central coordination, with saturation at 3 to 4 agents. Both
support selecting topology from measured repository structure, not agent
count.

## Evidence update 2026-10-19

A vendor now publishes a token multiple for one topology. The Claude Code
costs page (read 2026-10-19) states that agent teams use "approximately 7x
more tokens than standard sessions when teammates run in plan mode", because
each teammate holds its own context window, and gives the cost advice this lab
would otherwise have to derive: keep teams small, use a cheaper model for
teammates, keep spawn prompts focused because teammates load CLAUDE.md, MCP
servers and skills on their own, and shut teammates down when their work ends.
Agent teams stay off unless `CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS=1` is set.
Vendor claim, not a measurement this lab can reuse as a baseline, but it sets
the order of magnitude an ablation has to beat.

Two mechanisms change what a fan-out costs beyond token count. Subagents,
workflows, in-process teammates and forks all fall outside the
main-conversation prompt-cache bucket and get a five-minute TTL rather than an
hour unless `subagentPromptCacheTtl` is set, and a subagent's first request
cannot read the parent's cache because its prefix differs — only a fork
inherits it. In a workflow fan-out the engine holds all but the first
same-prefix agent for up to five seconds so they can read the prefix the first
one wrote (prompt-caching docs, read 2026-10-19). Topology therefore sets cache
behaviour, not only request count, and an ablation that ignores the TTL bucket
will misattribute the difference.
