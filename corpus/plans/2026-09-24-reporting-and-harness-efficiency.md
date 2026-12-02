---
title: Complete Agent OS reporting, telemetry, and harness-efficiency implementation
source: Brian's 2026-09-24 request, current Agent OS code, and Cursor's token-efficiency write-up
fetched: 2026-09-24
topics: telemetry, reporting, context, prompts, caching, tools, Programs, evaluation
kind: research
corpus_status: historical
applies: planning
---

# Complete reporting, telemetry, and harness efficiency in Agent OS

> Historical record, 2026-11-04. Parts of this plan shipped, for example `agentos/context_bill.py`. Check current code before acting on any item here.

## 1. Outcome and scope

Make Agent OS reliably show what each completed task consumed, then reduce unnecessary context and coordination without weakening the approved outcome, verification, review, or delivery requirements.

This plan covers all proposals in the preceding reporting and harness-efficiency discussion. Implement them directly in Agent OS through Codex and the repository's normal Git/proof/release path. Do not submit Agent OS repair Missions or build an external replacement harness. Saving this plan starts no implementation or model trial.

The product endpoint is an accepted result with inspectable accounting: the person can see the task's host/model/phase activity, total known consumption, unknown coverage, failure/retry burden, and the context policy used. Optimized prompts, evidence handoffs, selective context/tool loading, and authorized child handoffs must be exercised through the actual product.

### Complete proposal coverage

| ID | Proposal | Required delivered behavior |
| --- | --- | --- |
| P01 | Repair usage reporting | Warming, stale, failed, and ready states; observable refresh errors and recovery |
| P02 | Repair scoreboard latency | Fast native report reads with background refresh and trustworthy freshness |
| P03 | Complete model identity | Requested, configured, and provider-reported identity across all supported engines and phases |
| P04 | Complete host telemetry | Actual worker identity and placement reasons, with execution and verification separated |
| P05 | Recover missing telemetry | Idempotent evidence-based reconciliation and correction without duplicate accounting |
| P06 | Unified reporting | Project/window/host/model/phase views with explicit outcome denominators and coverage |
| P07 | Complete the Context Bill | Owned prompt, retrieval, tool, output, cache, and coordination measurements across the full task |
| P08 | Remove prompt duplication | Compact criterion/evidence representation without changing approved meaning |
| P09 | Improve cache reuse | Stable owned prompt layers and measured cache behavior where providers expose it |
| P10 | Evidence-backed handoffs | Useful compact results with recoverable, permission-checked complete evidence |
| P11 | Selective context and tools | Relevant context and specialized tools loaded when needed, with truthful omission and discovery |
| P12 | Efficient child handoffs | Narrow authorized child context and structured results, measured including coordination overhead |
| P13 | Validate and release improvements | Separate controlled comparisons and rollback for every optimization before making it default |

The source baseline inspected is `b3e834ab20e03ec65bb17c88ce1e3e8f0ad0ccb0`. Recheck current code before implementation; other work may deliver parts of this proposal.

### Constraints and defaults

- Keep model/provider, reasoning effort, authority, acceptance requirements, and requested endpoint fixed in initial comparisons.
- Preserve existing independent review and release gates. A cheaper candidate that needs more repair or human rescue is not automatically an improvement.
- Keep subscription CLI authentication. Do not replace it with API billing to obtain better telemetry or caching controls.
- Change Agent OS-owned prompts, API/tool results, context selection, and handoffs. Do not patch vendor CLI internals or claim control of hidden provider prompts.
- Distinguish observed measurements, estimates, and unavailable facts. A character count is not a token count; an API-equivalent estimate is not a subscription invoice.
- No automatic subagent delegation is introduced. Child execution follows explicit task authorization or an already-authorized Program.
- Historical records stay append-only. Policy/version changes apply at a declared task boundary and do not rewrite active approval bindings.

## 2. Current implementation and the gaps to close

| Current component | Existing value | Remaining change |
| --- | --- | --- |
| `context_bill` | Prompt character attribution and usage categories with explicit unknowns | Instrument currently unmeasured owned context and join the whole task lifecycle |
| `prompt_registry` | Versioned template identity and assembled prompt references | Identify structured segments, stable-prefix identity, and selected policy version |
| Native usage observations | Incremental report intended to keep HTTP reads cheap | Expose refresh failures, persist useful checkpoints, and avoid project starvation |
| Native scoreboard | Current graph-derived analytics | Remove the per-request graph export to temporary SQLite and expensive synchronous recomputation |
| Engine adapters and `run.usage` | Token/cost/session observations and some effective-model fields | Replace the Kimi/Muse/Grok-only model recording restriction with common evidence contracts |
| Admission and Run events | Actual host, capacity, and placement facts | Normalize these facts into stable host/phase accounting and explain placement choices |
| `tool_result` | Compact projections bound to rich evidence, with redaction and omission markers | Extend useful evidence retrieval to review prompts and other owned handoffs |
| Corpus/orientation/memory | Source-linked retrieval, freshness, scoping, and continuity primitives | Route relevant context by phase and retain exact omitted-source recovery |
| Program continuity | Narrow, authority-bound child snapshots | Wire the snapshots into authorized execution and structured return paths, then measure their benefit |

During the preceding live inspection, the scoreboard timed out, usage returned `usage_observation_pending`, and model labels were sparse. A read-only replay of 848 current-project usage rows succeeded. That does not establish the background failure's cause: the refresher currently suppresses the diagnostic needed to distinguish scheduling, identity, query, and publication failures.

## 3. Reporting and telemetry implementation

### A. Repair the usage refresher before changing totals

Add sanitized refresh state: last attempt, last success, source cursor, publication time, last error code/category, retry time, and whether a refresh is running. Replace indefinite pending with explicit `warming`, `ready`, `stale`, or `failed`.

Reproduce the failure under the same principal/project context as the HTTP caller and the background scheduler. Check thread ownership, shutdown/cancellation, transaction budgets, query completion, and publication. Do not choose a diagnosis solely because manual replay worked.

Keep the last good result after refresh failure and label its age. Use a bounded, fair queue of coalesced project refreshes so a frequently updated project cannot monopolize the single worker. Background reporting uses the established report-budget snapshot transaction; it must not borrow a mutating request's context or hold application write locks for computation.

Persist the last successful projection and its checkpoint through existing native projection patterns. Publish the aggregate and cursor atomically. On restart, validate schema, recovery epoch, and project scope before serving it. Recheck authorization on every read, including cached responses.

### B. Replace synchronous scoreboard export

Compute typed aggregates from PostgreSQL's indexed Mission, Run, Review, Receipt, job, and usage facts. Materialize expensive summaries in the background. Keep a full native read-only rebuild as the comparison oracle and recovery path; it is not performed during every HTTP request.

Preserve existing scoreboard fields through a compatibility adapter while introducing a shared versioned reporting resource. Native source positions must use one defined ordering domain; do not mix graph-node offsets with journal positions.

Reports expose requested window, project scope, source/applied position, observed time, freshness, missingness, and whether details are paginated. Bound detail rows without silently bounding totals. Window expiry must work even when no new events arrive.

**Performance targets:** warm server-side report reads below 500 ms p95 and healthy updates visible within 30 seconds on the current retained dataset. Measure cold rebuild separately. An unavailable dependency yields a clear state rather than a longer request timeout disguised as a solution.

### C. Record host and model evidence at the source

Extend the shared adapter/phase observation with:

- Stable task/Mission/Run/attempt and optional parent/child identities.
- Phase: planning, execution, correction, verification, review, integration, or delivery.
- Requested model, launch-resolved configuration, provider-reported model, and provenance for each.
- Actual execution host ID/name/platform, separate from requested placement and the observing/controller host.
- Requested and reported reasoning effort where available; explicit unknown otherwise.
- CLI/adapter version, prompt/context-policy version, timestamps, token categories, cost basis, and result/termination facts.

Add provider-reported identity to the shared stream summary. Reuse the Claude/Codex model extraction already present in planning usage instead of maintaining unrelated parser behavior per phase. Support OpenCode and each other registered adapter through conformance fixtures. A CLI's configured alias must never masquerade as a provider-confirmed model version.

If a session switches models, retain observed segments and their attributable usage. If only aggregate usage exists, report a mixed-model session with unallocated consumption; do not assign it all to the final model.

Record local execution explicitly using the native host ID. Preserve observed remote placement and native binding. A local prepared-candidate adoption or verification stage is not a second remote coding attempt. Use existing admission/routing facts to expose eligible hosts, selected host, and exclusion reasons without changing scheduling policy.

### D. Reconcile missing and corrected observations

Create an idempotent telemetry-reconciliation job using existing job infrastructure. It finds completed attempts with missing/degraded observations and reads only retained attributable streams or provider receipts. Parsing must not call a provider again or incur new model spend.

Identify each enrichment by source artifact digest, parser version, phase/attempt identity, and prior observation. Append a correction/superseding record; retain raw evidence and prior facts. If evidence is missing or the provider never reported a field, persist that reason rather than infer today's model setting for yesterday's run.

Projection logic replaces the prior logical observation, including subtraction from its original time window, instead of counting both versions. Separate cumulative stream counters from incremental deltas. Replaying reconciliation, replaying the journal, and rebuilding projections must produce identical totals.

Malformed telemetry cannot turn a completed coding task into an execution failure. It creates visible accounting degradation and a retryable telemetry job. Authority/evidence corruption is still handled by the existing integrity boundary.

### E. Build one reporting experience

Expose a versioned project-scoped resource under `/api/agent/v1/reports/execution`, with filters for supported time windows, authorized project/workspace scope, phase, host, engine, and reported model. Add a task detail resource at `/api/agent/v1/reports/tasks/{task_id}`. Reuse browser-route and MCP transport conventions. Document fully qualified routes and their scope/freshness contracts.

The shared projection supplies:

- Started attempts, completed executions, accepted results, and actual requested-endpoint deliveries as separate counts.
- Failure causes, retries, queue time, execution time, verification/review time, and delivery waits.
- Host/model/phase distribution and placement reasons.
- Known token/cost totals, estimates, unpriced usage, and field-level coverage.
- Links to the underlying task, attempt, source observation, and correction history.

Use the existing operator reporting surface and Build detail. Keep Work a document workspace. Preserve semantics in compact web and native clients; loading, stale, failed, empty, and permission-denied states must not appear as zero activity. Separate release-gate compute and direct external coding sessions from Agent OS Mission activity.

## 4. Complete task accounting and context policy

### A. Extend the Context Bill across the whole outcome

Aggregate planning, execution, all corrections, independent review, verification, and delivery activity under one stable outcome identity. Programs aggregate child attempts plus parent coordination and final assembly without double counting adopted artifacts or shared phases.

For each Agent OS-assembled prompt, record ordered segment references, content digest, purpose, source scope/revision, byte and character lengths, inclusion reason, and policy/template version. Segment categories include stable role instructions, approved task/authority, repository guidance, retrieved sources, tool descriptors, tool results, progress, and handoff material.

Use exact token counts only when a compatible tokenizer or provider reports them, with tokenizer/version provenance. Keep approximations separate. Provider-owned hidden prompts, internal tool schemas, or compaction behavior remain unavailable unless exposed through a supported interface.

The report distinguishes:

| Measure | Meaning |
| --- | --- |
| Assembled context | Content Agent OS placed in a prompt or tool result |
| Observed billed token categories | Provider/CLI-reported input, cached input, cache creation, output, and reasoning where separately available |
| Repeated owned context | Re-inclusions demonstrated by recorded segment identities; a measured byte/character count or a labeled token estimate |
| Unknown internal context | Vendor-managed content not observable from Agent OS |
| Known cost | Provider-reported or externally recorded charge, with its stated basis |
| Price-weighted estimate | Calculation from frozen model/rate inputs and exclusive token categories; never represented as an invoice |

Do not sum overlapping token categories or count cached input twice. Do not claim character attribution apportions the provider bill exactly. Context Bill's cold-cache-miss category remains unknown where only cached/uncached token totals are observable.

Report cost per accepted outcome alongside completion rate and the costs of failed/cancelled attempts in the same cohort. Do not compare only successful cheap attempts while dropping failed expensive ones. Human interventions are measured as events/counts; answer delay is not time spent working, and no labor-dollar estimate is invented.

### B. Version the owned context policy

Record one `context_policy_version` at task/run creation, plus the actual prompt, retrieval, output-format, and tool-profile versions used. Keep the existing policy for active work. A new attempt can adopt an approved compatible version with that transition recorded; never silently rebuild an old receipt against a new template.

Use a small policy selector for baseline versus individually qualified changes. Preserve immutable facts in the graph and keep replaceable report state in projections. Do not introduce another memory database or context authority store.

## 5. Harness changes to implement and qualify

### A. Deduplicate task instructions

Replace the duplicated success-criteria list plus proof checklist with one structured representation: criterion ID/text, required proof type, verification command or observation, and current obligation status. Render it into the model-facing prompt once.

Keep the complete approved Mission available by exact reference. Scope, prohibited effects, required evidence, unresolved obligations, and delivery endpoint remain explicit. Remove redundant prose only when the canonical renderer still expresses the same requirement. Preserve role precedence and instruction authority.

Use the existing prompt registry and digest references for versioning. Test before/after prompts for complete obligation coverage, including live/device/owner evidence and recovery paths. Do not optimize by deleting independent review instructions or weakening a requirement into advice.

### B. Stabilize the reusable prefix

Keep stable role/tool instructions deterministic, followed by task-specific scope and retrieved context, then changing progress or failure information. Avoid timestamps, random ordering, and growing status text in the reusable segment where they serve no instruction purpose.

Respect the vendor CLI's supported request and resume behavior. Do not invent explicit cache-breakpoint controls that its interface does not expose. Claim improved reuse only from measured provider cache evidence, or describe the narrower observed reduction in owned context.

Distinguish cold-start and resumed/warm-cache trials. Hash stability alone proves stable bytes, not a provider cache hit. Revalidate context after repository, authority, or source changes even if that sacrifices caching.

### C. Make evidence handoffs compact and recoverable

Extend the existing compact/rich tool-result contract to review and repair handoffs. Send the actual verdict, failed command/test, relevant error excerpt, candidate identity, full-evidence digest/reference, and explicit omission counts. Avoid repeatedly embedding successful log bulk.

Add authorized read operations for bounded ranges, tails, and exact search within retained artifacts. Every fetch rechecks project access and verifies the referenced artifact identity. A raw host path or bearer download URL is not an access grant.

Retain complete evidence before projecting a summary. Missing evidence is unavailable, not a clean result. A summary may direct attention but cannot satisfy a mechanical criterion or alter the underlying receipt. Redact secrets and exclude private model reasoning from new telemetry artifacts.

For Agent OS-owned renderers, remove redundant path prefixes, ANSI/progress noise, repeated headers, and unnecessary serialization overhead. Test sparse line numbering as a separate variant only where exact citation lookup remains available. Do not rewrite the built-in file tools of external CLIs.

### D. Load task-relevant context

Use phase, task scope, affected paths, and existing orientation/corpus metadata to select relevant material. A documentation task should not receive every security, design, and deployment guide; a security task must retain its governing invariants.

Always include the active goal, authority constraints, acceptance obligations, unresolved blocking facts, and required artifact references. Select optional context by relevance and freshness. Report unavailable sources and omitted optional material; provide an exact retrieval path for the latter.

Use existing commit/digest invalidation and the memory firewall. A compacted summary cannot replace owner authority, required evidence, or current source facts. Retain allowed raw records so omitted details can be recovered after reset or compaction. Do not claim access to vendor-private reasoning or transcripts the provider does not expose.

Begin with lexical/source-linked retrieval. Add semantic retrieval only if representative tests demonstrate a material recall gap and a separate comparison shows improvement without contamination or excessive overhead.

### E. Load specialized tools only when supported

Keep frequently used capabilities and discovery available. Introduce versioned phase/tool profiles for Agent OS-controlled interfaces, with a concise catalog that allows a model to discover required specialized operations.

Where the client supports dynamic tool discovery, load the selected descriptor on demand. Where it does not, choose a complete phase-specific tool set before session launch. Preserve existing MCP clients' full-descriptor behavior unless they explicitly opt into the new profile contract.

Keep tool definitions stable and pin their version/digest. Changing the tool list mid-session must not silently expand authority. Server-side permissions still decide whether a call is allowed. A hidden descriptor is not a revoked permission, and a discovered descriptor is not a grant.

Measure descriptor bytes/tokens saved, discovery calls, failed discovery, tool-call errors, and task completion together. A small initial catalog that causes repeated lookup or hallucinated calls can be worse than the full list.

### F. Use narrow authorized child handoffs

Use the existing Program continuity snapshot as the child input contract: exact child goal, parent constraints, input/base identity, dependencies, necessary decisions, relevant sources, unresolved risks, and next authorized action. Preserve its rejection of private reasoning, stale facts, and widened authority.

Children return outcome status, candidate/artifact identities, observed verification, unresolved obligations, and references to recoverable evidence. The parent receives the integration-relevant result rather than the entire child transcript.

Wire this into the executable Program path, including local and supported remote handoff. If Program execution is not yet available, the final integration proof depends on completing the relevant R01 consumer; a fixture-only handoff is not full completion of P12. Earlier reporting and prompt improvements can ship independently.

Keep task topology and model assignments fixed during the initial handoff comparison. Later compare an authorized single-agent task against a justified child decomposition, counting duplicate exploration, scheduling, context transfer, parent integration, review, and failures. Retain single-agent execution when delegation adds no measured value.

## 6. Validation and rollout

### Correctness and compatibility checks

Use disposable native PostgreSQL and the existing focused proof mechanism. Required scenarios include:

- Refresh failure, cold start, fair refresh across projects, stale-result retention, scope revocation, and restart recovery.
- Native scoreboard and usage totals matching a separate full read-only calculation, including time-window expiry without new events.
- Missing usage recovery, corrections, cumulative counters, duplicate events, source-cursor reset, and deterministic rebuild.
- Requested model differing from reported model; session model changes; missing/unsupported identity; parser version changes.
- Local execution, remote execution followed by local adoption/verification, retries, and parent/child aggregation.
- All-unknown prices remaining unpriced, partial coverage remaining partial, and estimates not mixed with observed charges.
- Every canonical criterion and authority constraint surviving prompt deduplication, selective retrieval, reset, and child handoff.
- Complete artifact retrieval after compact output, wrong-digest rejection, secret redaction, and cross-project access denial.
- Supported dynamic discovery and legacy full-tool clients completing the same tasks without widened permissions.
- Shared web/native report states and working drill-downs, including slow, stale, empty, failed, and permission-denied states.

The report performance check uses the actual retained-data shape and reasonable growth fixtures. It does not revive the canceled synthetic enterprise-scale benchmark program.

### Controlled outcome comparisons

Select six representative tasks: documentation, a small bug repair, a multi-file feature, a UI change with observable behavior, an enforcement-sensitive change, and a long task with a correction or dependency handoff. Use fresh isolated candidates and the same requested endpoint in both arms.

Start with two paired repetitions per task for one candidate change: 24 end-to-end attempts. This is a screening experiment, not a statistically conclusive claim of quality equivalence. Use existing authorized trial capacity; obtain a concrete budget before new paid execution. This document does not start trials.

Run changes separately in this order: criterion deduplication, compact evidence handoffs, selective context, stable-prefix layout, tool profiles/output formatting, then child handoffs. Use cheap deterministic/fixture checks to reject bad variants before model runs. Freeze task, model/effort, adapter, code, acceptance, and rate assumptions; interleave arm order and record cache conditions.

Report paired task acceptance, failures, repair/review rounds, known and estimated cost, exclusive token categories, wall time, human interventions, and telemetry coverage. Preserve setup failures and unsuccessful trials. Do not attribute savings to a context change if model, effort, authority, task endpoint, or evidence quality also changed.

Promote a variant only after every previously passing critical acceptance case still passes, no authority or evidence regression appears, and the measured efficiency benefit remains after retries and coordination. Inconclusive results retain the baseline. Small samples must not be advertised as proving universal non-regression or a guaranteed percentage saving.

### Product rollout

Ship versioned readers and accounting first. Roll out qualified policy variants per repository/task boundary, retaining a baseline selector and previous template versions. Keep report availability and telemetry degradation visible throughout rollout. A telemetry outage must not silently suppress required task proof.

Inspect desktop and phone-width reporting, task detail, evidence drill-down, and error recovery. Align affected native and notification semantics. Verify the selected policy and resulting observations on the deployed commit before claiming the product improvement is live.

Roll back optimization selection for new attempts if acceptance or operational behavior regresses. Retain all existing observations, corrections, prompt references, and trial records. Reverting a formatter does not justify deleting evidence or changing an old approval.

## 7. Ordered deliverables and completion

| Stage | Proposals covered | Exit condition |
| --- | --- | --- |
| 1. Restore reporting | P01–P02 | Usage refresh has actionable failure states; scoreboard reads meet the proposed performance target |
| 2. Complete observations | P03–P05 | Every supported phase emits typed host/model/usage evidence or explicit missingness; replay does not double count |
| 3. Show whole-task accounting | P06–P07 | One task report explains known consumption, failures, coverage, and its requested endpoint |
| 4. Simplify owned prompts | P08–P09 | Canonical meaning is preserved; measured prompt/cache comparison is available |
| 5. Improve evidence and selection | P10–P11 | Compact results are recoverable; relevant context/tools remain discoverable and permission-correct |
| 6. Integrate child handoffs | P12 | An authorized executable Program consumes narrow snapshots and returns evidence-linked results |
| 7. Qualify and release | P13 | Individual comparisons, product checks, rollout controls, and deployed observations support each enabled variant |

Completion is not a smaller prompt or a new dashboard alone. Agent OS must reliably account for the whole task, expose the remaining unknowns, and run the qualified efficiency changes through real planning, execution, review, recovery, and delivery paths. Preserve the full scope; dependencies may determine sequencing but may not turn an unimplemented proposal into a completed one.

Implement directly in isolated checkouts, use the current operator proof/landing path, and honor the existing deployment gate. Saving or landing this plan creates no graph backlog entries and authorizes no new provider spend or execution grants.

## References and prior work

- [Cursor: Improved token efficiency for longer agent runs](https://cursor.com/blog/improved-token-efficiency). Its reported savings concern Cursor's workload and directly controlled harness. They are motivation, not Agent OS acceptance thresholds.
- [Eric Zakariasson's post](https://x.com/ericzakariasson/status/2102853511637774551), retrieved through the Grok-backed X search skill; the exact post was not independently opened through the web fetcher. The original Cursor article was independently read.
- Existing [analytics follow-ons](future-ideas/07-factory-analytics-followons.md), [lossless context proposal](future-ideas/11-lossless-context-policy-lab.md), and [tool-descriptor proposal](future-ideas/17-tool-descriptor-pinning-and-side-channel-audit.md) contain overlapping work. Reconcile against current code and graph before implementing overlapping items.
- Baseline [Context Bill](https://github.com/btmerr/agent-os-v1/blob/b3e834ab20e03ec65bb17c88ce1e3e8f0ad0ccb0/agentos/context_bill.py), [compact tool-result contract](https://github.com/btmerr/agent-os-v1/blob/b3e834ab20e03ec65bb17c88ce1e3e8f0ad0ccb0/agentos/tool_result.py), [usage observations](https://github.com/btmerr/agent-os-v1/blob/b3e834ab20e03ec65bb17c88ce1e3e8f0ad0ccb0/agentos/storage/usage_observation.py), and [scoreboard](https://github.com/btmerr/agent-os-v1/blob/b3e834ab20e03ec65bb17c88ce1e3e8f0ad0ccb0/agentos/storage/scoreboard_report.py).
