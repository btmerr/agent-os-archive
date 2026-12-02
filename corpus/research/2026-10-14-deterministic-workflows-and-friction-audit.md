---
title: Remove repeated gate work and mechanical model turns
source: repo, captured local Claude logs, retained graphmart report
fetched: 2026-10-14
topics: friction, deterministic-control, planning, verification, recovery
kind: research
corpus_status: historical
applies: planning, failure_recovery, verification, review
paths: agentos/spec_gate.py, agentos/corrective_replan.py, agentos/overseer.py, tools/slopcheck.py, tools/release_gate.py
signals: planning.path_count_conflict, oracle.spec_readiness_blocked, structure_ratchet
---

# Remove repeated gate work and mechanical model turns

> Historical record, 2026-11-04. This is a point-in-time study. Its re-check date passed without a re-check, so read it as what was true when it was written.

Agent OS should own its mechanical requirements in code. Models should propose
the product change and investigate unfamiliar failures. Code should derive the
required files, checks, proof stages, eligible recovery actions, and status.
The same rules should produce the agent instructions and validate the result.

The highest-value changes are to resolve conflicting rules, stop treating test
boilerplate as a hard merge failure, and replace known corrective replans with
small validated amendments. This would reduce both repeated work and model
dependence. Removing safeguards by count would be a poor substitute: a gate
failure can mean a real defect, an unavailable environment, or an overly broad
quality measure. Those cases need different responses.

## Evidence and limits

The code snapshot is `2dc93d93520fdffeaec036e12fec797f98635f89`. These are source
observations and disposable local probes, not claims about the deployed build.

The log window runs from 2026-09-30 19:34:49 UTC through 2026-10-14 19:34:49 UTC.
The previous audit isolated 225 explicitly human-origin requests across four
local Claude sessions. It excluded generated prompts and removed duplicate
message copies. This audit reuses that captured evidence.

There are **13 tool-result records containing explicit structure-ratchet
failures, across five human request episodes on two days**. A request episode
groups results after one human request; it is not a Mission or an independent
defect. A broader search found 15 records, but two merely mentioned the baseline
file. Repeated output of one assertion counts once per tool-result record.

Two successive proof-selection attempts on October 13 failed with clone growth
of 18 lines, then 16 lines. Other errors also appeared in those runs. The logs
do not establish that the ratchet caused all the repeated work or that either
candidate was otherwise correct.

The retained graphmart report covers October 2 through October 9 and was
generated October 9. It records nine blocked independent reviews out of 31 and
nine non-green prospective-merge receipts out of 19. Its own definition calls
these interventions, not defect counts or
return on investment. They overlap and must not be added. We cannot derive
hours wasted, money saved, or useful catches from those counts alone.

## Ranked changes

| Order | Change | Concrete reason | Implementation direction |
| --- | --- | --- | --- |
| 1 | Resolve conflicting rules and derive instructions from the enforcing rule | The catalog omits the existing 50-line exception. Native-proof guidance and planning closure disagree about executor access. | Start with factual catalog alignment. Share typed rule facts and add focused agreement checks. |
| 2 | Make test-clone growth advisory; reconsider length-weighted complexity for small fixes | Shared test setup can consume a global clone ceiling. One statement with no new branches can defeat the line allowance. | Separate production code from test fixtures. Keep the measurements visible. Change hard-gate policy explicitly. |
| 3 | Replace known proposal repairs with deterministic amendments | A literal known failure can still invoke a model to write a complete successor proposal. | Extend existing closure and structured amendments for a closed set of exact repairs. Preserve approval binding and unknown-case fallback. |
| 4 | Satisfy objective criteria from trusted proof directly | The scored review path still depends on a reviewer and three model scoring calls. Missing criterion confirmation can add another turn. | Use existing typed criterion obligations and exact command evidence for mechanical criteria. Retain semantic review where needed. |
| 5 | Avoid running an identical qualified proof twice | A successful pre-landing check writes no reusable coverage; landing runs its proof again. | First integrate early checks into one qualified landing attempt. Reuse receipts only when their full identity and freshness hold. |
| 6 | Let state changes drive routine operation and status | Deterministic progress already runs, but a changed state can still lead into a model turn. The prior audit found 49 status/progress requests. | Extend the existing controller and render status from state. Call the model when new judgment is needed. |

The ordering reflects concrete evidence and likely relief. It is not a measured
ranking of saved time. The second and fourth changes alter acceptance policy;
they require a deliberate policy change and rejection-path proof.

## 1. Resolve contradictions before adding more checks

The `structure_ratchet` catalog rule says ceilings may grow only with an exact
owner authorization. Its remedy repeats that restriction. Current code and
`AGENTS.md` already permit up to 50 extra lines when the complexity measures
stay within their ceilings. An agent following the catalog can therefore ask
for approval or rewrite code that the enforcing rule already allows.

There is a second conflict in native proof. The catalog tells the planner to
exclude `docs/design/ios-proof/**` from executor writable paths and assign live
recapture to the operator after merge. Yet `close_planning_requirements` adds
the manifest and affected PNG paths to executor scope and adds a recapture
requirement. A disposable fixture reproduced both instructions for the same
pinned Swift source. This proves a rule conflict, not a completed native run
failing because of it.

Correct the line-allowance wording first. For native proof, resolve the stage
against the release invariant, then encode the chosen host, stage, and required
evidence once. Generate guidance and planning obligations from those facts.
A qualified host must take real captures of the relevant build; updating a
digest alone cannot satisfy recapture. Preserve required proof through delivery.

Use a small set of agreement cases at the existing boundary: permitted line
growth, excessive growth, complexity growth, unchanged proof sources, and a
pinned native edit. Avoid a second general rule engine or a new repository-wide
gate. The purpose is to remove inconsistent instructions.

Sources: [ratchet rules](../../tools/slopcheck.py#L650),
[gate catalog](../../agentos/gate_contracts.json),
[planning closure](../../agentos/spec_gate.py#L839).

## 2. Stop making quality proxies cause unrelated rewrites

The complexity mass is branch complexity multiplied by the square root of the
function's source span. It measures both branching and length. In a disposable
probe, adding one statement kept branch complexity at 11 but moved mass from
52.7541 to 53.8888. The file grew from 23 to 24 code lines. The current allowance
correctly rejected that growth under its actual definition of complexity.
Thus “no new branches” does not mean the line allowance applies.

The clone check counts repeated windows of six significant lines, with
whitespace normalized. It includes tests. A second test case with different
inputs and assertions, but shared setup, moved the synthetic clone count from
zero to 16. The measure can identify maintainability debt. It does not prove
that a delivered behavior is wrong.

My recommendation is to make test-fixture clone growth advisory. Keep
production duplication visible and retain controls for authorization, data,
exact candidate identity, and real behavioral failures. Evaluate a separate
small-fix allowance based on actual branch complexity, with length-weighted
mass reported as a trend. Do not silently reinterpret the current rule or
raise its baseline to make a failing candidate pass.

Before changing the hard-gate policy, replay the observed cases and include
deliberately bad controls: a newly complex production function, a duplicated
production implementation, and a broken behavioral test. Check the resulting
behavior, maintainability, and review burden. A lower red count alone is not
success. Repeated allowed growth also needs a visible trend; a per-change
allowance can otherwise hide cumulative expansion.

Sources: [complexity calculation](../../tools/slopcheck.py#L286),
[clone windows](../../tools/slopcheck.py#L243),
[current allowance](../../tools/slopcheck.py#L654),
[ratchet enforcement](../../tests/test_structure_ratchet.py#L94).

## 3. Apply exact repairs without rewriting the whole proposal

This is an extension of existing code. `close_planning_requirements` already
adds known baseline paths, lane registration, named test coverage, explicit
host obligations, and a file-count floor. The planner repairs criteria mapping
and has a structured amendment path. Building another spec compiler would
duplicate these mechanisms.

Two remaining model paths matter. `_correct_readiness` asks for a complete
corrected proposal. `corrective_replan.attempt` recognizes one literal catalog
failure and calls `Planner.reply` with the remedy. The system knows which rule
failed, yet still relies on model output to preserve every unrelated field.
The existing preservation validator limits that risk but does not remove the
model turn.

Extend the existing path with a small repair registry. Each repair should take
a typed finding and current bound repository facts. It should return one exact
patch, a reason, and the fields it is allowed to change. Re-evaluate readiness
after the patch. Require a second application to produce no further changes.

Start with derived presentation facts and already-supported metadata closure.
Render file counts from `writable_paths`; do not ask a model to repeat them in
prose. Derive check names and proof placement from the registered declarations.
Do not invent architecture ownership, choose between ambiguous lanes, change a
prompt's meaning, or manufacture captures.

An explicit human file limit, excluded path, engine choice, or proof requirement
remains a constraint. The disposable negative control preserved a two-file
restriction when a baseline path was required. That refusal is correct.
Generated presentation and human authority must have distinct provenance.

Before approval, finalize the derived fields and then compute the digest. After
approval, use the existing structured amendment and approval flow. A model-free
repair still cannot mutate an approved Mission in place. Unknown or ambiguous
failures go to investigation with the current evidence.

Sources: [closure](../../agentos/spec_gate.py#L839),
[readiness correction](../../agentos/oracle/planner.py#L2770),
[catalog corrective replan](../../agentos/corrective_replan.py#L113),
[structured amendments](../../agentos/planning_amendments.py#L344),
[preservation checks](../../agentos/planning_consistency.py#L285).

## 4. Separate mechanical proof from model judgment

The scored review path performs one reviewer analysis and one model scoring
call for each of three rubrics: specification compliance, output correctness,
and error handling. Its arithmetic is deterministic. Its inputs still come
from a model endpoint. It can also request a criterion-confirmation turn.

Agent OS already has typed command, review, browser, device, owner, and live
proof obligations. For an explicitly mechanical criterion, a trusted executor
can decide whether the exact declared check ran on the bound candidate and
passed. A model should not need to restate that fact before it counts.

Reuse that proof resolver. Admit only fixed, reviewed checks with complete
identity, required stage, and trusted observations. Keep semantic criteria with
the reviewer. A passing test does not automatically prove good UX, complete
intent, security, or broad correctness. Do not replace all review with “tests
green,” or turn arbitrary model-authored commands into sufficient acceptance.

Initially compare the mechanical result with the current review on saved cases
without changing acceptance. Test missing evidence, wrong candidate, skipped
commands, partial coverage, and a check modified to always succeed. Then make
the explicit policy change only for the narrow proven class.

Sources: [typed criterion proof](../../agentos/criterion_proof.py#L68),
[scored review](../../agentos/overseer.py#L1677),
[model scoring calls](../../agentos/overseer.py#L1387),
[endpoint-backed scorer](../../agentos/oracle/transport.py#L1262).

## 5. Run cheap checks early and retain qualified results

Several past fixes already exist: landing uses the deploy job's environment;
selected real-environment checks can run early; pushed landing receipts can
cover matching release checks; a recomposed candidate can retain qualified
coverage. Recommend extending those paths, not a new cache.

The remaining duplication is specific. `prelanding_checks` executes selected
local proofs, writes no receipt, and removes successful artifacts. Its result
is deliberately ineligible as coverage. A later landing must run the proof
again. One improvement is to make early checks the first phase of the same
qualified landing attempt, retaining their evidence through that attempt.

Any cross-attempt reuse needs matching candidate/tree, check selection and
contents, rule version, qualified environment, real exit status, and intact
artifacts. Live or time-sensitive checks also need an explicit freshness rule.
Main movement, a changed dependency, or an uncertain external effect can force
a rerun. Never reuse a shell's apparent exit code or an unqualified local pass.

Sources: [pre-landing checks](../../tools/release_gate.py#L541),
[landing runner](../../tools/fastlane.py#L1086),
[receipt validation](../../agentos/release_checks.py#L524),
[environment identity](../../agentos/release_checks.py#L581).

## 6. Extend the existing deterministic controller

`brain_progress` already fills goal capacity, sends a bounded corrective reply,
and reconciles unknown planning outcomes under current grants. Transient
planning recovery already handles five typed codes with a bounded attempt
count. The gate watchdog already observes process-group CPU, including child
processes. These are existing capabilities, even when older backlog text says
otherwise.

The driver still proceeds toward a model turn after mechanical progress changes
state. A next increment should classify whether that change actually requires
new judgment. Routine wait, retry scheduling, eligible reconciliation, status
rendering, and already-defined continuation can run through code. Goal
completion still requires the goal's real acceptance evidence.

Render ordinary status from retained facts: result, current stage, blocker,
next eligible action, and timestamp. Use the existing delivery/outbox path for
notifications. This extends the goal-progress brief proposed in
[PR #1247](https://github.com/btmerr/agent-os-v1/pull/1247); it does not activate
that proposal. Rich explanation can remain optional model work.

Sources: [progress controller](../../agentos/brain_progress.py),
[driver](../../agentos/brain_driver.py#L260),
[transient recovery](../../agentos/planning_retry_transient.py),
[watchdog CPU observation](../../tools/test_gate.py#L795).

## Implementation order and measurement

The first small change should align the ratchet catalog with the existing
50-line rule and cover agreement with the helper's boundary cases. This has a
clear result and does not alter which candidates pass. Follow with native-proof
stage reconciliation. Keep each behavior change separately reviewable.

Then extend deterministic closure and amendments for one known repair class,
with no change to approval authority. Treat test-clone policy, mechanical
criterion acceptance, and proof reuse as separate changes. They have different
rejection paths and should not share one large implementation.

Use the existing graph Event stream and graphmart. Reuse
`observed_gate_interventions`, `failure_episodes`, `retry_economics`,
`recovery_burden`, review-round counts, and Context Bill model usage. Add the
missing rule/attempt/candidate linkage there, rather than creating another
analytics database. Distinguish these causes in the recorded result:

- A real behavioral defect or boundary violation.
- A stale or missing environment or proof input.
- A contract contradiction or derived-metadata defect.
- A quality-proxy increase with no established behavioral defect.
- An unknown failure that still needs investigation.

Compare time to the first actionable failure, proposal corrections, repeated
checks on an unchanged candidate, model calls, time to delivered outcome, and
owner/operator touches. Keep unknown usage unknown. A retry association is not
proof that the retry caused recovery. Preserve cancelled and open outcomes.

For each increment, replay applicable captured cases and negative controls on
disposable state. Require unchanged rejection of unauthorized scope, stale
approval, invalid evidence, and real failed checks. Then observe ordinary work;
do not introduce production faults to manufacture a result. No numerical time
or cost saving is claimed by this audit.

## Reproduction and source trail

Private evidence is retained locally under
`~/.codex/artifacts/deterministic-friction-audit-20261014/`. `probes.py` analyzes
synthetic source and temporary repository files. It opens no live graph, invokes
no model, and changes no gate. Run it from the code snapshot with
`python3 -B ~/.codex/artifacts/deterministic-friction-audit-20261014/probes.py`.
Its SHA-256 is
`10fa1e056e6217f4ddd2e125ee680a2435f04b2ccb030ec27df07bcd710f8a77`.
`probes.json` contains the four observed results, including the preserved
explicit-scope negative control.

The captured source is the local session
`80597faf-dd47-41ad-8025-a1b9aafb6964`. These message UUIDs locate the narrow
examples without publishing transcript bodies:

| UTC time | Tool-result UUID | Observed failure |
| --- | --- | --- |
| October 13, 18:13:12 | `0347de7b-bc3b-42b0-9ca5-c0d386759e49` | `server.py` weighted complexity exceeded its ceiling by 7.2801. |
| October 13, 19:18:32 | `67b1575f-b944-47e1-b719-8505e3dfc710` | Clone count exceeded its ceiling by 18. |
| October 13, 19:20:33 | `c99c49e1-ea53-4636-abde-825e99715ff1` | The next attempt exceeded the clone ceiling by 16. |

Full message prefixes, source paths, deduplication evidence, and origin
classification remain in the private prior-audit directory
`~/.codex/artifacts/session-friction-audit-20261014/`. The retained graphmart
report is `~/.local/state/agent-os-v1/analytics/factory-2026-10-09.json`.
The earlier controlled trial also found useful gate catches; see
[the September 14 harness trial](../notes/2026-09-14-harness-value-trials.md).
Its seeded, test-detectable defects and small task sample do not establish
current gate value across the codebase.

This audit is a research proposal. The graph remains the work queue. No live
Mission, grant, automation, session, or release policy was changed.
