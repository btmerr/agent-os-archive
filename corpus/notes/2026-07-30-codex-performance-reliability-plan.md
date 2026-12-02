# Agent OS Codex Performance and Reliability Plan

**Status:** Retired plan; delivered portions live in code and remaining work lives in the graph

Do not execute this document as a plan. Reconcile any useful historical
finding with current code and queued Ideas first.

## Summary

Optimize for **accepted outcomes per novel token and wall-clock minute**, not
raw token reduction. The live evidence shows why: a recent Codex run used
7.21M input tokens, but 7.02M were cached; Agent OS currently records only a
7.25M scalar and loses the thread ID entirely. The declared 400K cap is
therefore both unenforced and semantically ambiguous.

Execute six bounded work packets in order:

1. Make Codex usage and session telemetry truthful.
2. Make the backlog interface agent-efficient.
3. Add structured completion coverage without treating self-report as proof.
4. Resume Codex context within the same mission.
5. Enforce cache-aware mission budgets and evaluate app-server integration.
6. Reduce direct-session instruction overhead.

Extend existing Ideas instead of creating duplicates:

- Usage/budgets: `AOSV1-025`, `AOSV1-092`,
  `01KY877X7HYFT09MWVB8QHK85F`
- Agent-facing results: `01KY877XKZ36BJAXN59J27EYJ3`
- Session continuity: `01KYRNZ16Q0GAJ6G365TWFZHEC`
- Criterion evidence: `01KY877YT2SJYJG0RCATYE5S1M`,
  `01KY874750XYCN0FG3N8ES90FF`
- Repository orientation: `01KY874BJ5YCEKWYXFN2H7MQG7`
- Checkpoints/forks remain deferred under `AOSV1-081/082`

The plan reflects the
[Hugging Face agent-interface benchmark](https://huggingface.co/blog/hf-cli-for-agents),
[Effective Feedback Compute research](https://arxiv.org/abs/2605.29682),
[Harness Handbook](https://arxiv.org/abs/2607.13285),
[OpenAI's harness guidance](https://openai.com/index/harness-engineering/), and
current
[Codex session/usage capabilities](https://learn.chatgpt.com/docs/changelog).
Grok/X was used for discovery; load-bearing claims were checked against these
primary sources.

## Implementation sequence

### 1. Truthful Codex usage and capability telemetry

Extend `StreamSummary` and `run.usage` while preserving the existing `tokens`
field.

Record:

- `input_tokens`
- `cached_input_tokens`
- `output_tokens`
- `reasoning_output_tokens`
- `gross_tokens = input_tokens + output_tokens`
- `novel_tokens = max(input_tokens - cached_input_tokens, 0) + output_tokens`
- `cache_hit_ratio = cached_input_tokens / input_tokens`
- `usage_completeness = complete | partial | unknown`
- `session_id`
- `stream_event_count`

Do not add reasoning tokens to output again; they are a component of output
usage.

Fix the Codex parser to recognize the actual `thread.started.thread_id` event.
Retain support for older `session.created` shapes.

Malformed component relationships—negative values, cached input greater than
input, or missing required components—must produce `novel_tokens: null` and
incomplete usage, never guessed values.

Keep the current scalar `tokens` equal to gross tokens for compatibility. New
routing and budgets must use `novel_tokens`.

Acceptance:

- The recorded live fixture with 7,212,773 input, 7,021,056 cached input, and
  38,513 output yields 7,251,286 gross and 230,230 novel tokens.
- Its thread ID is recorded rather than `null`.
- Existing usage consumers remain compatible.
- Unknown usage is never represented as zero.

### 2. Compact, searchable backlog tools

Preserve the legacy raw `GET /api/agent/v1/backlog` response. Add:

```text
GET /api/agent/v1/backlog/summaries
GET /api/agent/v1/backlog/{idea_id}
```

The summary collection accepts:

```text
query, repo_root, tag, limit, cursor
```

Defaults and bounds:

- Default limit: 20
- Maximum limit: 50
- Newest-first keyset pagination by Idea ULID
- Case-insensitive substring search over Idea text
- Exact canonical repository-root match
- Exact tag match
- Opaque cursor; malformed cursors return a stable 400 error

Return:

```json
{
  "ideas": [{
    "idea_id": "...",
    "summary": "whitespace-normalized text capped at 320 characters",
    "repository_root": "...",
    "tags": [],
    "actor": "...",
    "created_at": "..."
  }],
  "integrity": {},
  "pagination": {
    "limit": 20,
    "returned": 20,
    "total": 39,
    "has_more": true,
    "next_cursor": "...",
    "truncated": true
  }
}
```

Map the existing MCP `list_queued_ideas` name to the summary route and add the
optional filter/pagination arguments. Add `show_idea(idea_id)` for the complete
raw artifact. Do not add a second competing list tool.

Reuse the mission-summary implementation pattern: one bounded indexed query,
no per-row `show()`, no full-chain scan on the hot fast-mode read path, and
stable structured errors.

Acceptance:

- A default page remains below 16 KB with maximum-length summaries.
- Pagination has no gaps or duplicate IDs.
- The current 39-item backlog no longer produces a roughly 67 KB raw payload
  through MCP.
- Legacy raw Agent API consumers remain unchanged.

### 3. Structured executor completion coverage

Add a provider capability for a constrained final response. Implement it for
Codex using `--output-schema`; other engines retain current behavior.

The Codex final response schema is:

```json
{
  "summary": "short description",
  "criteria": [{
    "criterion_index": 0,
    "status": "met | not_met | unknown",
    "evidence": ["bounded file, command, or artifact reference"]
  }],
  "incomplete_work": ["bounded description"]
}
```

Require exactly one entry for every approved success criterion, in source
order. Evidence strings are references, not trusted proof.

Append a `run.criteria_attestation` Event containing:

- `schema_version`
- Approved criterion text and index
- Claimed status
- Bounded evidence references
- `source: executor_claim`
- `independently_verified: false`
- Missing, duplicated, or malformed criterion indexes

Rollout in two steps:

1. Record-only for ten Codex missions.
2. If all ten parse correctly, make explicit `not_met`, `unknown`, missing, or
   malformed coverage prevent ordinary unguarded fast-path delivery and move
   the mission to `RECOVERY_REQUIRED` with no automatic fix.

For missions matching `workflow.guarded_paths`, the attestation remains
informational; existing verification and independent review remain
authoritative. A complete executor claim never upgrades evidence or bypasses a
gate.

### 4. Same-mission Codex continuation

Add a typed `codex.resume_continuations` policy switch, initially `false`.

When enabled:

- Initial eligible Codex execution omits `--ephemeral` so Codex records its
  thread.
- Fix and continuation runs use `codex exec resume <thread_id>`.
- Every resumed turn reapplies model, effort, sandbox, network,
  disabled-feature, environment, and strict-config settings.
- Session storage remains Codex-managed, matching the existing Oracle
  approach; do not copy credentials into mission directories.

Resume only when all facts match:

- Same mission
- Codex executor on both runs
- Direct `fix_of` or `continuation_of` lineage
- Same worktree path, branch, base commit, model, effort, network grant, and
  approved mission digest
- Prior thread ID is observed from the completed stream

Otherwise start a fresh turn and append `codex.resume_skipped` with a stable
reason. Never resume across missions, replans, superseded approvals, worktree
replacement, or engine changes.

A failed resume is an observed provider failure. Do not silently rerun a second
fresh process inside the same Run; existing retry/recovery machinery decides
the next action.

Promotion gate:

- Exercise five continuation-producing disposable missions.
- Require five correct outcomes, no cross-mission context leakage, and at
  least 20% lower median novel tokens on continuation turns.
- Enable the policy by default only after that gate; otherwise leave it off.

### 5. Cache-aware budgets and Codex app-server shadow

Replace ambiguous future budget use with explicit digest-bound fields:

```text
limits.max_novel_tokens
limits.max_wall_clock_seconds
```

Materialize routing defaults into the approved Mission. Preserve the existing
routing-policy field temporarily as a deprecated input, but migrate it to
`per_mission_novel_token_cap`.

Budget behavior:

- Aggregate novel tokens across every Run in a Mission.
- At a run boundary, do not start an automatic fix or continuation when
  remaining headroom is exhausted.
- Incomplete usage means headroom is unknown; when a cap is active, automatic
  continuation stops and the Mission enters `RECOVERY_REQUIRED`.
- Exhaustion appends a stable budget Event and does not consume a fix attempt.
- Wall-clock enforcement continues through the supervisor timeout.
- Do not claim mid-turn token enforcement while using `codex exec`, because
  its authoritative usage arrives at `turn.completed`.

Build an isolated, non-production app-server adapter experiment against pinned
Codex CLI 0.145 or newer. Exercise only:

- `thread/start`
- `thread/resume`
- `turn/start`
- `thread/tokenUsage/updated`
- Turn completion/failure
- Cancellation
- Output schema
- Workspace roots, sandbox, and approval policy

Compare it with the CLI adapter on five disposable missions. Promote it only
if it demonstrates:

- Equivalent write/network containment
- Exact cached/input/output/reasoning usage
- Reliable cancellation at the live novel-token cap
- Resumable turns
- No outcome regression
- No more than 5% median wall-clock overhead
- Stable recovery after app-server process death

Until every condition passes, keep `codex exec --json` as production authority.
Do not broaden this experiment into multi-agent delegation, Codex memory,
Guardian review, or external app capabilities.

### 6. Slim direct-session repository guidance

After runtime work lands, reduce `AGENTS.md` from 23.5 KB/220 lines to at most
12 KB/120 lines.

Retain:

- Throughput and tiny-repair rules
- Current fast/guarded-path and runtime posture
- Load-bearing invariants
- The behavior-to-source memory map
- Canonical commands and authority links

Remove duplicated PR history, dated incident narratives, and details already
authoritative elsewhere. Do not create a second handbook or documentation
hierarchy.

Benchmark six representative direct-Codex planning requests before and after
with identical model and effort. Accept only if:

- Initial instruction bytes fall by at least 40%
- Required edit-site localization does not regress
- No invariant or required posture row disappears
- `test_posture_consistency` remains green

This benefits direct repository sessions; do not claim it improves Agent OS
executor turns, which intentionally use `--ignore-rules`.

## Test and rollout contract

Each work packet stays within the repository mission envelope and lands
independently.

Required tests:

- Adapter fixtures for modern and legacy Codex JSONL, malformed usage, and
  thread IDs
- Additive `run.usage` compatibility and completeness tests
- Backlog pagination, filters, malformed cursor, stable errors, response-size
  bound, and raw-route compatibility
- Output-schema argv and criterion coverage tests
- Fast-path versus guarded-path attestation behavior
- Resume eligibility matrix and cross-mission rejection
- Aggregate novel-token budgets, unknown usage, cap exhaustion, and
  no-fix-budget consumption
- App-server disconnect, cancellation, containment, and protocol-version
  failure tests
- `git diff --check`
- Exact canonical gate: `python3 tools/test_gate.py`

Rollout defaults:

- Usage decomposition and compact backlog MCP ship enabled.
- Criterion attestation ships record-only, then advances after ten clean
  missions.
- Session resume ships disabled, then advances after five successful canaries.
- App-server remains shadow-only until every promotion condition passes.
- No change weakens digest-bound approval, writable-path containment,
  guarded-path review, or exact-main deployment proof.

## Assumptions and deferred work

- “Performance” means accepted outcomes per novel token and wall-clock minute,
  with success rate held constant or improved.
- Cached input remains visible in gross usage and cache ratios but does not
  consume the novel-token cap.
- Executor claims are useful control signals but never independent evidence.
- No new graph node or edge type is required; additive Event payloads are
  sufficient.
- No new shared-memory, ontology, graph-retrieval, or multi-agent initiative is
  included.
- Shepherd-style process-plus-filesystem reversible execution remains
  deferred. Revisit `AOSV1-081/082` only after session resume and budget
  controls are measured; the
  [Shepherd results](https://arxiv.org/abs/2605.10913) justify a later fixture
  experiment, not immediate production adoption.
