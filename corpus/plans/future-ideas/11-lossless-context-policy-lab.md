---
title: Lossless context-policy lab
source: 2026-08-25 multi-model harness research
fetched: 2026-08-25
topics: context management, memory, long horizon, handoff
kind: research
corpus_status: current
---

# Lossless context-policy lab

Status: **dormant and not queued**

## Outcome

Compare three context policies on the same long-horizon Agent OS tasks:

1. full usable history with no model-authored compaction;
2. clean context reset with the queued Program continuity snapshot;
3. agent-requested offload and exact retrieval from the durable event log.

Every transformation must record its version, input event range, retained
facts, omitted facts, output digest, and raw source references. Raw events stay
immutable and queryable. A model-authored summary can guide work but can never
replace an approved constraint, authority grant, observation, or proof.

Measure task outcome, seeded-constraint recall, repeated investigation,
handoff omission, peak input tokens, cache use, latency, cost, and consistency
across repeated runs.

## Boundaries

- This is an evaluation first. Do not change the production context policy
  until one arm wins on held-out long-horizon tasks.
- Start with exact event and artifact lookup. Do not add embeddings or a vector
  database without a measured vocabulary-recall failure.
- The model may request context management. The harness decides whether the
  request is valid and always preserves the raw source.
- A reset or compaction deadline is never a correctness verdict.
- Keep private reasoning out of the graph; retain only task inputs, observed
  tool results, model-visible messages, and transformation provenance already
  legal under the evidence contract.

## Adjacent queued work

The Program continuity snapshot `01M0XM6ZASQF4MX6F1F16EZJMA` supplies one
arm. The long-horizon benchmark `01M0XM6YJ1Q7V54BDHZ15BGD7Q` supplies the
tasks. This lab measures policy choice; it does not redesign either contract.

Primary evidence:
[Anthropic long-running harness design](https://www.anthropic.com/engineering/harness-design-long-running-apps),
[Anthropic Managed Agents](https://www.anthropic.com/engineering/managed-agents),
and [Agentic Context Management](https://arxiv.org/abs/2607.23809).

## Evidence update 2026-09-11

Add a **constraint-pinning arm**. Claude Code `/compact` preserved 53% of
safety rules after one round and 10% after five
([Compaction Cliff, arXiv:2608.22752](https://arxiv.org/abs/2608.22752));
violation rose from 0% to 30% after compaction and fell back to 0% when
governance text was quarantined from lossy compaction
([Governance Decay, arXiv:2606.22528](https://arxiv.org/abs/2606.22528)).
The arm re-injects the execution contract's obligations from outside the
context on the engine's compaction hook and measures violation rate before
and after. Slipstream's independent-next-step validation is a candidate
judge ([arXiv:2605.08580](https://arxiv.org/abs/2605.08580)).

## Evidence update 2026-09-28

Add a **no-compaction control arm**, and run it first. The engine's compact
window is a setting now: `autoCompactWindow`, `--autocompact`, or
`CLAUDE_CODE_AUTO_COMPACT_WINDOW` accept 100K to 1M tokens, and
`DISABLE_COMPACT` turns compaction off (Claude Code model-configuration
docs, read 2026-09-28). The default is about 967K tokens on native-1M
models and the 200K boundary otherwise. A bounded mission sized under the
window never compacts, so the constraint-pinning arm should be measured
against that control rather than against the default.

A second channel belongs in this lab's scope. Claude Code auto memory is on
by default and writes the engine's own notes into a per-repository directory
that every worktree shares, loading the `MEMORY.md` index at the start of
every conversation; only the index's first 200 lines or 25 KB load and the
rest is dropped silently, and the files survive the transcript retention
sweep (Claude Code memory docs, read 2026-09-28). An earlier unrelated
run's notes reaching a later mission is a context-policy question, not a
memory feature. Levers: `autoMemoryEnabled`,
`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1`, `autoMemoryDirectory`, `--restricted`.

## Evidence update 2026-10-05

The no-compaction control arm added last week needs a guard, because the
window it depends on is not stable. Claude Code caps the auto-compact window
at the model's own context window, so a value above 200K cannot lift a 200K
hold, and it cannot detect a lower limit a gateway enforces
(model-configuration docs, read 2026-10-05). From 2.1.288 `/autocompact`
saves the window per model rather than once for all; a mid-session
`set_model` switch left the new model on the built-in window until restart
(2.1.285), as did the first request after a switch (2.1.288); and a model
fallback can drop the window from 1M to 200K mid-session, which the fallback
notice now states (2.1.286). From 2.1.284 a compacted request that is still
too long is compacted a second time, keeping less of the recent
conversation.

So the control arm must pin the model, record the window actually in force
at each turn rather than the one configured, and count a fallback, a
mid-run model switch, or any compaction as a failed control run. The second
compaction round also means the published single-round retention figures are
a floor for a run that reaches the limit twice, so the constraint-pinning
arm should measure a double-compaction case explicitly.

The memory channel narrows. Auto memory's default is per environment, on in
local sessions but off in a self-hosted environment outside Claude Tag; it is
machine-local and never shared across machines or cloud environments; and
the main conversation's memory is not loaded into subagents, a fork excepted
(memory docs, read 2026-10-05). One new lever and one new exposure:
`autoMemoryDirectory` is honored from a repository's own settings file under
the workspace-trust rule, and nothing loads from or saves to a
repository-chosen directory while
`permissions.blockReadsOutsideWorkingDirectories` is on.

## Evidence update 2026-10-12

The engine now publishes what compaction keeps, which turns part of this lab
into a placement decision rather than an experiment (Claude Code
context-window docs, read 2026-10-12). Project-root `CLAUDE.md`, unscoped
rules, auto memory and a plan-mode plan are re-injected from disk. Invoked
skill bodies are re-injected but capped at 5,000 tokens per skill and 25,000
in total, oldest dropped first and truncated from the end. A rule with
`paths:` frontmatter and a nested `CLAUDE.md` load on first touch and are
summarized away; the page's own advice is to drop the frontmatter or move the
rule to the project-root file. Context a hook added earlier is "summarized
with the rest of the conversation", and only a SessionStart hook matching the
`compact` source runs again — that hook is the documented re-injection point
this lab's pinning arm should use.

Two levers got finer. `/autocompact 500k` saves a window per model under
`modelSettings` from 2.1.288, and a subagent carries its own
`autoCompactWindow` in frontmatter from 2.1.296, so the no-compaction control
arm can be set per lane and per subagent rather than per machine.

The memory channel's default is narrower than recorded: auto memory is on by
default in local sessions but off by default in a self-hosted environment
(memory docs, read 2026-10-12). An over-limit `MEMORY.md` write now returns
an error telling Claude to rewrite the index instead of failing silently,
though content past the limit is still not loaded.

Compaction also fails in ways a text-fidelity measure would miss: Claude
treated its own pre-compaction actions as done afterwards and retracted
finished work (2.1.293), scheduled tasks stopped returning on resume
(2.1.290), and a summary that repeated a `/name` let Claude invoke a
user-reserved skill (2.1.292). Measure action state and obligation survival,
not only constraint recall.

## Evidence update 2026-10-26

Compaction is no longer only a context-pressure event, which changes what
this lab has to measure. Idle compaction is on by default (settings
reference, read 2026-10-26; shipped 2.1.290, `/config` row 2.1.302): a
conversation whose context has reached 200,000 tokens and that has sat
"about 54 minutes" since its last request is compacted "before the prompt
cache expired", with `idleCompaction: false`,
`CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` (floor 100,000) or
`DISABLE_AUTO_COMPACT` as the levers. It needs an interactive terminal
session or a selected account in VS Code and the desktop app,
`autoCompactEnabled` on, the one-hour prompt-cache TTL, and feature flags
fetched from Anthropic.

Two consequences for the comparison. Policy one, "full usable history with
no model-authored compaction", is not the default state of a long run any
more: a lane that waits on a review, a gate, or a person is precisely the
lane that gets compacted, so the arm has to set the key, not merely avoid
filling the window. And the key's scope is `Any file`, so a repository a
mission clones can override the operator's choice — the lab should record
which settings source decided, not just which policy was intended.

Three mechanisms now survive compaction that did not: skill descriptions are
"rebuilt from your current skills and re-injected" (2.1.304), a git status
snapshot is re-read, and background commands and subagents keep running with
Claude reminded which are live. The hazard rows are unchanged: a rule with
`paths:` frontmatter and a nested `CLAUDE.md` reload only on demand, and
context a hook added earlier is "summarized with the rest of the
conversation", leaving a SessionStart hook on the `compact` source the one
documented re-injection point. Skill bodies are truncated from the end, so
"truncation keeps the start of the file" is now an authoring rule.

Two defects in the 2026-10-14 to 2026-10-23 releases are the ones this lab
should instrument for, because a run cannot see them from inside: cloud
sessions and teammates were not telling Claude when a compaction "had to
leave the oldest messages out of its summary to fit" (2.1.305), and resuming
a headless or Agent SDK session lost the recent messages a compaction had
kept, or its summary, bringing back pre-compaction history (2.1.299,
2.1.300). Measure what the next turn can still account for, not whether a
summary was produced.

## Evidence update 2026-11-02

Four changes bear on the arms this lab would compare, all read 2026-11-02.

**Idle compaction widened and its published period moved.** The settings
reference now says "about an hour" since the last request, where it said
"about 54 minutes" a week ago, and its session condition covers an
interactive terminal, the VS Code chat panel, and the desktop app's Code tab
when the session runs on the machine or over SSH. The changelog goes further:
idle compaction now runs "for subscribers with telemetry turned off, and on
Bedrock, Vertex, Foundry and LLM gateways once the one-hour prompt cache is
on" (2.1.314, 2026-10-30). It has not reached headless or SDK runs. Note the
page's own aside: on a 200K-window model ordinary auto-compaction fires
first, so idle compaction is a hazard specific to the 1M windows a
long-horizon arm would choose.

**The off switch is now one-way, which the lab should exploit.**
`DISABLE_COMPACT` in a settings file or a mod's `$.env.set` "can only turn
compaction off, not back on" (2.1.311, 2026-10-26). Arm 1 — full usable
history with no model-authored compaction — can therefore be set from the
repository the mission clones without a repository being able to undo it.

**The re-injection channel has a hard ceiling.** A hook's
`additionalContext`, `systemMessage`, `initialUserMessage` and plain stdout
are "capped at 10,000 characters"; over the limit the engine passes "the file
path and a preview of up to the first 2,000 characters", "Claude Code doesn't
ask Claude to read the file", and the cap "has no setting or environment
variable to raise it" (hooks page). A PreCompact hook's output is cut the
same way from 2.1.314. So the continuity snapshot in arm 2 has a 10,000-character
budget for anything the next turn is guaranteed to see; design it as an index
with exact retrieval, which is arm 3's mechanism, not as a document.

**Two new failure modes to measure, not just summary quality.** A compaction
could replace the conversation with no summary at all — the engine "now
usually asks for the summary once more before it replaces the conversation"
(2.1.311) — and re-injection served "stale MEMORY.md and CLAUDE.md content
right after automatic compaction when those files were edited earlier in the
session" (2.1.311), so two mechanisms the survival table calls re-injected
from disk came back from a cache. A third is new in kind: a standard-context
session whose request passed 200K tokens used to stop with "Usage credits
required for 1M context" and now "compacts the conversation and continues"
(2.1.311). A billing refusal is now a context-rewrite trigger, so the lab's
instrumentation must record why a compaction fired, not only that it did. The
survival table itself is unchanged.

## Queued 2026-11-05

One measurement this lab needs is queued as Idea
`01M6MXY36WGG0VKBT11FHK7E2D`: count Claude engine compactions
(`compact_boundary` events) into the run summary, as the Codex runner already
does. The lab itself stays unqueued here.
