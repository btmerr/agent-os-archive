---
title: Trajectory-gated model escalation
source: 2026-08-25 multi-model harness research
fetched: 2026-08-25
topics: routing, escalation, partial trajectory, cost
kind: research
corpus_status: current
---

# Trajectory-gated model escalation

Status: **dormant and not queued**

## Outcome

Test a bounded read-only exploration stage before full execution. A cheaper
healthy engine inspects the repository, relevant tests, dependency dossier,
and approved obligations without changing files or calling external mutation
tools. It returns a typed, digest-bound discovery artifact.

The router then chooses one of two actions:

- continue with the same engine; or
- start the authorized execution with a stronger engine and give it the
  discovery artifact plus exact raw evidence references.

The decision should use observed facts such as scope growth, dependency
fan-out, proof availability, conflicting requirements, and unsupported
surfaces. It must not route from model self-confidence alone.

## Boundaries

- Run this as a matched shadow pilot before it can affect live routing.
- The exploration stage is read-only and has a small fixed budget.
- Do not swap models inside a mutable run. Escalation starts a fresh execution
  identity under the same approved authority.
- Record exploration cost even when the same engine continues.
- Compare against direct cheap and direct frontier routing. Retire the idea if
  it only adds latency or shifts failures into handoff loss.
- Keep current post-failure escalation semantics separate. This experiment
  aims to avoid a failed run, not reinterpret one.

## Adjacent queued work

The routing program already covers cold-start exploration, class repair,
post-failure escalation, and engine capacity. The provider-neutral
JobEnvelope `01M0XM70BT1TDH2JERDFVMFQ57` can carry the discovery artifact.
This idea adds a pre-execution evidence point rather than another routing
policy rewrite.

Primary evidence: [SWE-Router](https://arxiv.org/abs/2607.00053).

## Evidence update 2026-09-11

Static prompt-only routers match a simple baseline across 400K instances
([LLMRouterBench](https://arxiv.org/abs/2601.07206)) because they learn
global averages ([Routing Plateau](https://arxiv.org/abs/2606.07587)).
Execution-grounded routing with per-dimension outcome statistics gave a
15.3% relative gain and generalized out of distribution
([Agent-as-a-Router](https://arxiv.org/abs/2606.22902)). Session-aware
locks during tool loops removed unsafe switches
([vLLM, 2026-06-02](https://vllm.ai/blog/2026-06-02-session-aware-agentic-routing)).
The routing ledger should record per-dimension outcomes so this experiment
has the information the static routers lack.

## Evidence update 2026-09-28

The escalation target moved and its published evidence changed shape. Claude
Opus 5.5 (2026-09-22, page read 2026-09-28) lists at $4/$20 per MTok, $8/$40
in fast mode, with cache reads at $0.20 and writes at $5, and reports
Terminal-Bench 4.0 at 66.4% at xhigh effort with a standard error of +/-2.6
points over 5 trials per task in the Claude Code harness. The page reports no
SWE-bench number.

Two consequences for the experiment. An escalation threshold has to be set
against a number that carries trials, standard error, harness, and effort
level, because a tier gap inside one standard error is not a gap. And effort
level is now a rung of its own: the same model at a higher effort level is a
cheaper escalation than the next model up, and the ladder should include it.

## Evidence update 2026-10-05

The effort rung this idea gained last week is not monotone, and that changes
how the ladder has to be evaluated. Claude Sonnet 5.5's launch page
(2026-09-28, read 2026-10-05) reports in footnote 2 that the model scores
lower on FrontierCode at Max effort than at Xhigh: at Max it more often ran
Claude Code's code-review skill, which splits the review across many
subagents, and in two cases Cognition examined this led to a timeout or to
edits beyond the task's scope. FrontierCode "evaluates whether a code change
could be merged without human edits. It penalizes out-of-scope changes, even
if they are high-quality or helpful." Vendor claim, self-reported, two
examined cases.

So an escalation that raises effort must be re-checked against the same
acceptance gate as the escalation that changes model, and the gate needs a
scope-adherence measure, not only a correctness one. An escalation that
widens the diff is a regression on a merge-readiness criterion even when it
raises a capability score.

The tier table also moved under the experiment. Sonnet 5.5 holds Sonnet 5's
price, $2/$10 per MTok with cache reads at $0.20 and writes at $2.50, and
reports Terminal-Bench 4.0 at 70.6% against Opus 5.5's 66.4%, while the
vendor states Opus 5.5 "remains clearly stronger at complex, open-ended work
requiring sustained judgment." A ladder keyed to a single headline number
would now escalate the wrong way on that pair, which is the argument for
keying it to per-dimension outcomes from the routing ledger instead.

## Evidence update 2026-10-12

Two corrections and one new rung, all read 2026-10-12.

First, the escalation ladder is not ordered by effort alone. The Sonnet 5.5
page states the model scores lower at Max effort than at Xhigh on
FrontierCode, which judges whether a change could be merged without human
edits and penalizes out-of-scope changes: at Max it more often ran the
harness's code-review skill, which fans out across subagents, and that
produced a timeout or out-of-scope edits in two examined cases. So a rung
that costs more can score worse on exactly the property this experiment
gates on. Vendor claim.

Second, the 2026-09-28 update said an escalation threshold can be set against
a number that carries trials and standard error. The Sonnet 5.5 and Haiku 5.5
pages carry neither, so the threshold has to be set against Agent OS's own
repeated measurements, not a published score.

The new rung is price shape rather than price level. Haiku 5.5 costs
$0.10/$0.50 per MTok for prompts up to 100,000 tokens and $0.50/$2.50 over
it; each request is priced on its own, and cache reads and writes count
toward the threshold (platform pricing page). A cheap-tier rung therefore
stops being cheap once the lane's conversation crosses the boundary, which
couples this experiment to the compaction window. Both launch pages publish
score-against-cost-per-task curves at Low, Med, High, Xhigh and Max, which is
the per-dimension data the ledger was meant to collect; and effort meters
subscription quota as well as spend (help centre, read 2026-10-12), so an
effort rung spends two budgets.

## Evidence update 2026-10-26

Prices held, the arithmetic did not. Re-verified unchanged on the platform
pricing page (read 2026-10-26): Opus 5.5 $4/$20 per MTok, Sonnet 5.5 $2/$10,
Haiku 5.5 $0.10/$0.50 up to 100,000 prompt tokens and $0.50/$2.50 over it,
and no other model has adopted prompt-length pricing. But the cache-hit
multiplier is now per model — 0.025x of base input on Fable 5.1 and Mythos
5.1, 0.05x on Opus 5.5 and Sonnet 5.5, "the standard 0.1x multiplier"
elsewhere. An escalation ladder costed on "a cache read is 10% of input" is
wrong by two times on the tiers it escalates to, which is larger than the
saving the ladder is meant to produce. Any router's cost model has to read
the multiplier per model, not assume it. Haiku 5.5 is also the one current
model excluded from the full 1M window at standard pricing.

A platform comparison appeared for the runtime side: Managed Agents bill
$0.08 per session-hour, metered to the millisecond and only while the
session's status is `running`, with idle and rescheduling time excluded,
replacing container-hour billing. An escalation stage that waits costs
nothing there. Their budget is also exactly specified now: enforcement is
"between model requests, not mid-request", "every thread pauses before its
next request", and "model spend past the cap is at most the cost of one
model request for each thread" — a useful shape for a bounded exploration
stage, which should be capped by a number of requests, not by elapsed spend.

On the quota side, the help centre now states plainly that "higher effort
uses more tokens" and still publishes no numeric weekly figure, so effort
remains a quota decision as well as a cost one. Two engine levers landed in
the window: `/usage` warns on max effort, workflows, always-on context and
large tool results (2.1.299), and Pro and Max sessions warn before resuming
an inactive conversation that "would use a noticeable share of your 5-hour
usage limit" (2.1.304). The 2026-10-12 caution stands: the Sonnet 5.5 launch
page remains the one vendor-published case where the highest effort setting
scored worse on merge readiness, so a higher rung is not strictly better.

`agentos/rate_card.json` is still dated 2026-08-28 and still stops at
`claude-sonnet-5` and `claude-opus-5` with no Haiku row. That correction is
now two generations of pricing behind, and it blocks any honest costing of
this brief.

## Evidence update 2026-11-02

Costing inputs re-verified unchanged on the platform pricing page, read
2026-11-02: Opus 5.5 $4/$20 per MTok, Sonnet 5.5 $2/$10, Haiku 5.5
$0.10/$0.50 up to 100,000 prompt tokens and $0.50/$2.50 over it, Fable 5.1 and
Mythos 5.1 at $10/$50, and the per-model cache-hit multipliers still 0.025x,
0.05x and "the standard 0.1x". Managed Agents still meter a session-hour at
$0.08. So the cost model this brief would use is stable for a second week.

Three things moved, and all three are about which effort a run actually pays
for.

**An administrator can cap a model's effort.** Sessions used to fail "turn
after turn with 'Invalid effort level'" where an organization's admin capped
it; the engine now "lowers the effort, retries, and says which level it uses"
(2.1.314, 2026-10-30). An escalation gate must therefore record the effort in
force rather than the effort it requested, or it will attribute an outcome to
a rung the run never reached.

**Subagent effort is now settable independently.**
`CLAUDE_CODE_SUBAGENT_EFFORT` sets the level subagents run at "when nothing
else names one, instead of inheriting the session's" (2.1.316, 2026-10-31).
That is a cheaper escalation lever than switching the session's model, and it
is the one this brief should measure first: fan-out at a lower rung under a
high-rung leader.

**One fast-mode rung is being withdrawn with no fallback.** Fast mode for
Opus 4.8 is "deprecated ... as of October 30, 2026" and will be removed on
2026-11-30, after which "fast mode requests on Opus 4.8 return an error and do
not fall back to standard Opus 4.8" (2.1.316). The pricing page, read the same
day, still lists it at $10/$50 as a research preview with no deprecation note.
A routing table that names a fast-mode model must name the model, not the
mode, and must treat the error as a routing failure rather than a slow path.

Quota context, from the help centre read 2026-11-02: the weekly reset is a
fixed per-account clock — "weekly limits reset at a fixed time each week that
is assigned to your account", unchanged by when use or the subscription began
— and "verified Ultra accounts don't have a five-hour limit". A quota-aware
escalation policy can hold a fixed reset time instead of inferring a rolling
window. Still no numeric weekly figure, a third week.

The 2026-10-12 finding is unchanged and now the oldest blocker here:
`agentos/rate_card.json` is still dated 2026-08-28, still stops at
`claude-sonnet-5` and `claude-opus-5`, and still has no Haiku row.
