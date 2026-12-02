# Cost model — routing policy (advisory)

Agent OS makes two separate planning-cost decisions. Before each Oracle turn,
it conservatively selects the effort that turn will actually spend. After a
proposal exists, the routing policy recommends **planning effort**, **executor
engine**, and **reviewer tier** from `risk_tier` × mission size. That later
recommendation and selection snapshot is canonical Mission content bound by
approval digest; it cannot control an Oracle turn that already happened.

## Engines (how Agent OS actually drives them)

| Engine | Default model | Drive path | Billing shape | Stream cost/token (today) |
|--------|---------------|------------|---------------|---------------------------|
| **codex** | `gpt-6.1-sol` (execution); `gpt-6-astra` (Oracle planning default) | CLI: `codex exec` / `resume`; executor `--json` + isolation argv; oracle read-only sandbox + `model_reasoning_effort` | Host ChatGPT/Codex **subscription rate windows** + opaque **token credits**; no platform price list in-repo | Tokens often from JSONL (`token_count` / `turn.completed`). **`cost_usd` parsed** when the event carries `total_cost_usd`/`cost_usd`, which the CLI rarely emits |
| **claude** | host default (CLI `--model` optional) | CLI: `claude -p` stream-json; executor `acceptEdits` + Bash; oracle `permission-mode plan` + `--effort`; write-sandbox | Anthropic **subscription windows** (Max/Pro-style rate limits); spend surfaces as stream `total_cost_usd` when present | **Best metered**: result event → `total_cost_usd` + usage tokens (incl. cache keys). Oracle turns still **no tokens/cost** in transport |
| **grok** | `grok-4.7` (`grok-4.6`, `grok-4.5` selectable) | CLI: `grok` streaming-json; `--prompt-file`; oracle `permission-mode plan`; executor in macOS write sandbox | xAI / grok.com **login + credits/token burn** (not a codex-style rate-window CLI) | End event → `usage.total_tokens`. **`cost_usd` parsed** from `total_cost_usd`, else summed from `modelUsage[*].costUSD` |
| **opencode** | `opencode/deepseek-v4-pro` | CLI: `opencode --pure run --format json --model <pin>`; executor `build` agent in macOS write sandbox; oracle read-only `plan` agent with resumable session | Billing belongs to the host-selected provider/account; Agent OS neither changes nor reliably identifies it | Step-finish events are aggregated into tokens and USD cost when OpenCode reports them; completeness depends on the configured provider |
| **kimi** | `k3` alias | Kimi Code CLI 0.27 stream-json; executor prompt mode in macOS write sandbox; resumable `--plan` Oracle turns | Brian's managed Kimi Code subscription/OAuth provider | Reported token/usage fields are projected when present; the stream supplies no reliable monetary cost, so `cost_usd` remains unknown |

Honest cost characteristics (ops, not marketing):

- **codex** — default mission engine; effort knobs exist (`reasoning_effort`); isolation is strong; the parser reads `cost_usd` when present, but the CLI usually omits it, so dollar cost stays **effectively invisible** to the ledger until credits are inferred elsewhere.
- **claude** — reports `run.usage.cost_usd` most consistently (grok, codex, and opencode assign it when their streams carry it); since 2026-08-25 claude runs are priced by the RECORDED effective model rather than the engine default; planning/review Oracle turns still under-metered.
- **grok** — useful for web-capable / alt-stack runs; token totals partial; USD
  parsed when the end event reports it. Seatbelt confines executor writes to
  the worktree, run artifacts, temp roots, and `~/.grok` housekeeping; the
  harness host-commits because the linked worktree's external `.git` remains
  outside that boundary. The dated rate card prices Grok 4.6 on a named
  `estimated` basis (from the published Grok 4.5 API rate, checked
  2026-08-25) until xAI publishes a 4.6 price; provider-reported stream cost
  remains authoritative for 4.6 runs when present.
- **opencode** — un-routed runs and the cheap docs/test cells pin
  `opencode/deepseek-v4-pro` (hang-proof executor-only). Billing still belongs
  to the host-selected provider/account. Each run disables updates, sharing,
  snapshots, plugins, external-directory tools, and subagents; execution
  permits edit/shell and gates web tools on the Mission network bit.
  Seatbelt confines writes to the worktree, run artifacts, and OpenCode's XDG
  data/cache/state housekeeping roots. JSON step usage is recorded when present.
  Because Agent OS cannot reliably observe OpenCode's underlying provider,
  OpenCode is never an overseer fallback reviewer; a different configured engine
  may still review an OpenCode execution. V4 Pro is unpriced until a published
  figure is in-repo; `opencode/deepseek-v4-flash` remains the bulk historical row.

## Conservative pre-call Oracle effort

Before the initial Oracle call, Agent OS classifies the owner's idea against
the repository digest already produced for that prompt. Before every reply it
repeats the classification using all owner-authored thread text and a refreshed
digest. The classifier is deterministic and performs no repository reads,
model calls, or external-service calls of its own.

The classifier resolves every path-shaped fact in the owner text against the
bounded digest tree. A resolved, unambiguously documentation-only, low-risk
scope selects `low` (the `low` / `docs-only` policy cell). Positive evidence
for a localized, unprotected small-code scope selects `medium` (the `low` /
`small-code` cell). A broad or directory-wide scope, a protected path, mixed or
conflicting documentation/code evidence, an unresolved path, a missing digest
tree, or otherwise insufficient positive evidence selects `high`. In
particular, the classifier never guesses a cheaper effort from an incomplete
scope or from a path omitted by the bounded digest.

The selected value is passed to `OracleTransport.run_turn` as
`reasoning_effort`. Codex maps it to `model_reasoning_effort`; Claude maps it to
`--effort`. A default Claude Oracle transport also picks its model from the
effort (`claude_oracle_model`, owner 2026-10-07): `high`, the high-risk cells,
plans on `claude-fable-5-1`; every other effort plans on `claude-opus-5-5`. An
explicitly configured Claude model pins every turn, and Codex keeps
`CODEX_ORACLE_MODEL`. The web Build handoff's default planning engine prefers
vendors in the owner order claude, codex, grok, muse, kimi among canary-live
engines (`default_planning_engine`). Grok, OpenCode, and Kimi currently have no
equivalent per-turn dial,
so their transports accept the common argument but do not claim to enforce it.
Regardless of transport support, every persisted Oracle turn records the
selected effort and concise classifier evidence (policy cell, resolved and
unresolved paths, and fallback reason). This is the audit of the effort chosen
for that call, independent of the later Mission routing snapshot.

## Post-proposal routing table (`risk_tier` × size)

Mission size is a human/Oracle judgment: **docs-only** (markdown/text only),
**small code** (few files / localized), **large code** (broad surface or long run).
`risk_tier` ∈ {`low`, `high`} (planner already labels tame vs non-tame work).

| risk_tier | size | planning effort | executor | reviewer tier | Rationale |
|-----------|------|-----------------|----------|---------------|-----------|
| low | docs-only | low | opencode | light | Low-risk prose changes suit the OpenCode executor |
| low | small code | medium | codex | standard | Default stack; medium plan; one independent reviewer |
| low | large code | medium | claude | standard | Longer runs; prefer USD-metered executor; still single independent review |
| high | docs-only | medium | codex | standard | High risk still needs real review even when scope is prose |
| high | small code | high | claude | strict | High plan effort; cross-engine review + fallback chain expected |
| high | large code | high | claude | strict | Max judgment cost; meter burn; strict independent review before delivery |

The table's **planning effort** is a post-proposal Mission recommendation. It
does not retroactively describe or alter the pre-call Oracle effort recorded on
the conversation turn. An explicit owner-directed `planning_effort` remains a
Mission routing override, but a model-proposed value cannot be represented as
the control for a call that completed before the proposal existed.

**Reviewer tier:** `light` = single pass, may share engine family;
`standard` = independent different engine; `strict` = independent + fallback
chain (see overseer reviewer trail).

## Override rule

Every cell above is **advisory routing policy**, not runtime enforcement.

- A planned Mission defaults each selection to the matching recommendation and
  mirrors the selected executor into its existing `engine` field.
- An executor, planning-effort, or reviewer-tier selection explicitly requested
  in the original idea or a planning reply overrides only that value. An
  executor override must first pass engine-health eligibility. Missions,
  evidence packs, approval cards, and notifications retain both values and mark
  the override; changing either invalidates the approval digest.
- The Oracle conversation engine remains independent of the selected executor.
- Mission planning effort and reviewer tier are advisory snapshots: they add no
  runtime refusal, Oracle CLI effort flag, reviewer-chain enforcement, quota
  probe, cost ceiling, provider fallback, or spend behavior. The separate
  pre-call classifier is what supplies the Oracle transport effort argument.

## Ledger-derived burn windows

No live platform quota APIs (`claude usage` / `codex usage` pty probes) are
wired. Operational substitute:

1. Project **mission** and **lifetime** spend from the append-only graph via
   `mission_usage` / `lifetime_usage` (`agentos/usage.py`): oracle turns +
   `run.usage` Event heads → `observed_tokens`, `observed_cost_usd`,
   `unknown_*_records`, `complete`.
2. Treat rising `observed_tokens` / `observed_cost_usd` over a wall-clock window
   as a **burn window** per engine (rate of ledger growth), not a vendor quota.
3. When `complete` is false or `unknown_cost_records` > 0, assume headroom is
   **unknown** — slow high-risk / large-code missions, do not claim remaining $.

Stream parser capability (what the run parsers extract today):

| Source | tokens | cost_usd |
|--------|--------|----------|
| codex run stream | extracted | extracted |
| claude run stream | extracted | extracted |
| grok run stream | extracted | extracted |
| opencode run stream | extracted | extracted |
| kimi run stream | extracted | not extracted |
| muse run stream | extracted | not extracted |

`extracted` means the parser assigns that field when the stream carries it —
not that every run produces a value. Streams that omit the field still leave
the ledger row unknown.

These rows are mechanically gated against their engine adapters by
`tests/test_docs_consistency.py`;
edit the parsers and this table moves with them. The Oracle claim below is
prose the gate does not evaluate:

- **Oracle conversation turns** — tokens sometimes (codex/grok), `cost_usd`
  **always null** in the ledger.

Use burn windows to pace concurrency across engines; do not treat incomplete
ledger rows as $0.

## API-equivalent run-cost projection

`agentos/rate_card.json` is the versioned source for comparable read-side run
cost. Each version has an effective date, engine default-model mappings,
published input/output API rates, and publisher provenance. A run uses the
newest card effective at its usage Event's recorded date; recomputation never
mutates or supersedes historical graph artifacts.

A finite, strictly positive reported `cost_usd` is authoritative (`reported`).
A subscription-reported zero is not free work: with usable tokens it falls
through to imputation, and without tokens it remains unpriced. Split input and
output counts are priced independently (`imputed_split`). Aggregate-only history
uses the declared 1:3 input-to-output blend (`imputed_blended`) and retains the
blend, model, and rate-card version. Aggregates preserve reported and imputed
subtotals, unpriced counts, versions, and blends; multiple bases are `mixed`.

A merged cell containing an unpriced run has incomplete COST evidence, but
since 2026-08-25 incomplete cost no longer disqualifies routing: cells with
token evidence remain rankable (see the shared-basis rule below). Scoreboard
labels are
`$… (basis)` when fully priced and `n/a (N unmetered runs)` with a null numeric
projection otherwise. This published-rate projection is separate from
subscription window-utilization shadow pricing: it does not amortize seats,
infer quota headroom, price tokenless records, or claim remaining budget.

## Activated outcome routing (M2)

Every newly planned Mission digest-binds `engine`, `model`,
`execution_effort`, and `routing_rationale` from the versioned policy.
The service's engine-health capability table first determines the eligible
execution-engine set (also excluding an explicitly selected independent
reviewer). An owner-directed executor is accepted only when it is in that set;
otherwise the request is refused. Among eligible engines, ordinary automatic
routing considers predecessor-failure escalation, cold-start exploration,
qualified ledger evidence, the M1 mission-class default, then the configured
class fallback or lexically first eligible engine. Health observations are
computed before the resolver; the resolver does not probe providers itself.
The owner's vendor order (2026-10-07) is claude, codex, grok, muse, kimi
(`VENDOR_PREFERENCE` in `agentos/routing_ledger.py`): the subscription lottery
table lists heavier candidates first and equal weights in that order, and each
class fallback is the next vendor after the class engine, never a dearer one.
Muse joined that lottery on 2026-10-12 (owner ruling: `muse-wonder-contributor`,
Muse in rotation); at the agentic tier it is admitted to ordinary-code and
docs-tools missions and falls below the guarded-core floor.

A class/engine cell qualifies with at least five merged Missions, a usable
numeric merged rate, and MEASURED USAGE (`cost_evidence.usage_measured` —
token evidence at minimum; complete cost is no longer required, since
2026-08-25 / 285218c8). Within a class every qualified candidate is ranked
on ONE shared economics basis chosen by `_ledger_ranking_basis`: `reported`
when every candidate has reported cost, else `imputed` for all, else
`tokens_per_merged_pr`; on the tokens basis the winner records
`cost_per_merged_pr_usd: null` with `cost_basis: "tokens_per_merged_pr"`.
Ranking remains efficiency descending, merged rate descending, cost (or
tokens) ascending, then engine identifier ascending. `resolve_routing`'s
rejection-reason set is exactly `engine-ineligible`,
`below-merged-threshold`, `merged-rate-unusable`, and `usage-unmeasured`
(the blanket `cost-incomplete` rejection is retired there), plus
`scores-below-threshold` when the verified-cheap rule rejects a qualified
generator; every rejection is recorded as evidence. Cold starts still use the
class policy.
`engine: inherit` retains
the prior risk/size executor recommendation.

For a low-risk automatic route, `verified-cheap` runs after owner directive,
predecessor-failure escalation, and cold-start exploration, and before the
ordinary qualified-ledger result. It computes the ordinary winner and the
cheapest qualified engine on the same shared price field. Positive savings are
ordinary price minus cheap price. `VERIFIED_CHEAP_SAVINGS_SLICE = 0.25` makes
`slice_budget = savings * 0.25`; evidence records both candidates and prices,
the savings, fraction, slice budget, and the cheapest remaining eligible
different-family verifier that meets the generator capability floor. This is
economics evidence only and does not change the overseer's binding reviewer.
`VERIFIED_CHEAP_SCORE_THRESHOLD = 0.7` and
`VERIFIED_CHEAP_MIN_SCORES = LEDGER_MERGED_THRESHOLD = 5`: five or more
verifier scores with a mean below 0.7 reject that cheap generator, while fewer
than five scores (including no scores) do not invent a perfect score and do
not prevent the rule from selecting an otherwise qualified generator.

Guarded-core allocation floor (2026-10-07, routing policy version 5). For the
guarded-core macro class (service-core, enforcement-core, graph-module,
hardest-design) the subscription-pool lottery only admits engines whose class
model meets a capability floor. The floor is the lower of the tiers that claude
and codex would actually request for the class, resolved through
`resolve_execution_model` (a null model fills with the engine default), not
the engine's bare default tier. With `claude-opus-5-5` and `gpt-6.1-sol` both
tiered frontier, grok and kimi (agentic) fall below the floor on guarded code
and keep their ordinary-code and docs-tools shares. Basis: independent
Terminal-Bench 4.0 (Vals, 2026-10-06) places Opus 5.5 at 65%, GPT-6.1 Sol at
55%, Grok 4.7 at 29%, and Kimi k3 at 17%; the all-time ledger shows 34
guarded-core missions auto-routed to grok or kimi. One trade-off: a route
already on claude-opus-5-5 is frontier and cannot escalate to claude-fable-5-1.

Execution effort (`low`, `medium`, `high`) specifies execution-agent depth. It
is separate from Oracle planning effort and reviewer effort and does not imply
a CLI flag where an engine has none. An eligible owner execution directive is
authoritative; engine-health eligibility is validated before planning accepts
it.

The existing Mission-to-service model path forwards top-level `model`
unchanged. Un-routed OpenCode runs launch with `--model opencode/deepseek-v4-pro`
from `OPENCODE_DEFAULT_MODEL`. Routed selections such as
`opencode/deepseek-v4-flash` still launch with that explicit `--model`.
Missions stored before M2, without these fields, retain legacy risk/size
snapshot validation and are not backfilled.

## Outcome routing ledger (M1 observation foundation)

Every newly planned Mission records `mission_class`,
`mission_class_version`, and `routing_rationale` in its canonical payload.
Consequently the approval digest binds both the classification and rationale.
The rationale names the structured class evidence, the selected class/engine
sample count (or `sample-gap`), the authority that selected the executor, and
`advisory_only: true`. An eligible explicit owner executor directive remains
controlling; an ineligible directive is refused before ledger results or class
policy can select an executor.

Classifier version 1 uses normalized `writable_paths`, `limits.max_files`,
`limits.max_diff_lines`, `verification_commands`, documentation breadth, and
explicit `ui_proof`/`ui_proof_evidence` when recorded. It never reads `goal`,
`outcome`, `why`, or other arbitrary prose. Its first-matching precedence is:

1. **ui-proofed** — a web/iOS/macOS path plus explicit UI-proof evidence, or a
   verification command naming screenshot, Playwright, xcodebuild, or simctl.
2. **docs-sweep** — every writable path is documentation and the recorded
   breadth is more than one path (or the file ceiling is more than one).
3. **adapter** — runner, adapter, or Oracle transport paths.
4. **graph-module** — `agentos/graph.py` or its module subtree.
5. **test-infra** — tests/tools/CI paths without an `agentos/` product path.
6. **service-core** — the remaining scope unless both ceilings qualify for a
   bounded fix.
7. **bounded-fix** — at most three files and at most 300 changed lines.

The order is intentional for overlapping signals. Any predicate or precedence
change requires a new classifier version. Missions predating these fields are
classified at read time from the same recorded features and appear with source
`inferred-legacy`; the graph is not mutated or backfilled.

The scoreboard JSON preserves its existing fields and adds
`routing_ledger`, containing deterministic class-major, engine-minor rows.
Each row carries explicit mission, planning-time/inferred, quality, merge,
infrastructure, substantive-review, and substantive-block sample counts. Empty
class/engine combinations have zero counts and null rates, not claims of zero
cost or zero failure.

Metric definitions are exact:

- `merged_rate` = merged missions / (merged missions + terminal
  mission-caused failures). Infrastructure failures and unresolved states are
  excluded from this quality denominator. A graph merge Receipt overrides a
  stale operational state.
- `median_attempts_to_merge` is the median count of all Run artifacts attached
  to each merged Mission. It is null when there are no merged Missions.
- `cost_per_merged_pr_usd` = observed run cost of merged Missions / merged
  Missions, but only when every Run of every merged Mission has numeric cost
  evidence. Otherwise it is null and `cost_evidence` reports the observed
  subtotal, unknown-record count, and `complete: false`; missing cost is never
  represented as zero. Since 2026-08-25 ledger rows also carry
  `cost_per_merged_pr_usd_imputed`, `tokens_per_merged_pr`, `cost_basis`,
  `cost_evidence.usage_measured`, and `cost_evidence.imputed_complete` so the
  shared-basis routing rule and the scoreboard's `routing_measurement` panel
  (trailing-14-day engine share, winning_rule distribution, qualification
  coverage with per-reason rejection counts) can rank and report engines that
  report tokens but no dollars.
- `infrastructure_failure_rate` = infrastructure terminal failures / (merged
  + mission-caused terminal failures + infrastructure terminal failures).
  It reuses the scoreboard's infrastructure-first terminal classifier,
  including provider, transport, authentication, spawn, supervisor, and
  reviewer-transport failures.
- `substantive_reviewer_block_rate` = disapproving substantive Review artifacts
  / all substantive Review artifacts. Infrastructure-only verdicts are
  excluded from both numerator and denominator, including on Missions whose
  terminal evidence also contains substantive blockers or drift.
- `verifier_score_mean` = mean verifier score over binding, non-infrastructure
  Reviews whose reviewer engine differs from the class/engine row's generator;
  `verifier_score_samples` is that Review count. A finite numeric Review score
  in [0, 1] is used when present; otherwise approve projects to 1.0 and block
  to 0.0. No samples produce a null mean, never a perfect score.
- `score_vs_outcome` has one aggregate row per (`mission_class`,
  `generator_engine`, `verifier_engine`). `sample_counts.paired` is the number
  of binding, non-infrastructure verifier scores paired with a resolved merged
  or mission-caused quality-failure outcome; `merged` and `quality_failures`
  partition it. `mean_score` is the mean of those paired scores.
  `merged_rate_at_or_above_threshold` = merged pairs with score >= 0.7 / all
  resolved pairs with score >= 0.7, and `merged_rate_below_threshold` = merged
  pairs with score < 0.7 / all resolved pairs with score < 0.7. An empty cohort
  has a null rate. `cost_per_merged_pr_usd` and `cost_evidence` copy the
  generator cell's complete-or-null cost projection; missing cost is never
  zero. The list is aggregate-only and contains no per-Mission dump.

The ledger remains an observation product. M2 planning consumes only qualified
rows under the rules above; it does not change reviewer selection, runtime
parallelism, dispatch behavior, health probes, or freeze lists.

## Shadow reviewer (M3, non-binding) — RETIRED

The shadow reviewer's live audition/creation machinery was retired
2026-08-17. What used to happen — after the binding overseer verdict was
recorded, a mission whose `routing.risk_tier` was not `high` additionally
asked a declared candidate, through its transport, to review the same
committed diff, manifest, and verification results the binding gate saw, and
appended the answer as a second Review artifact tagged `shadow: true` — no
longer happens. `agentos/overseer.py`'s shadow-turn subsystem
(`shadow_candidate`, `bounded_shadow_turn`, `shadow_review`,
`ShadowAttemptResult`), `agentos/service.py`'s post-gate call site and
promotion decisioning, the `review.shadow_enabled` policy flag, and
`agentos/routing_policy.json`'s `review.shadow_candidate` key are all gone. No code
path can append a new `shadow: true` Review or raise a
`shadow_reviewer_promotion` Decision. The final in-flight candidate,
`codex`/`gpt-5.6-luna`, closes out unfinished as a terminal entry in
`agentos/routing_policy.json`'s `review.retired_shadow_candidates`, alongside the
earlier retirees below.

Already-recorded shadow=true Review nodes from before the retirement still
render and score exactly as before — this is a historical-read guarantee,
not a live feature:

- One selector in `agentos/bundles.py` (`is_binding_review`) decides what
  "binding" means (a Review that is neither a checkpoint nor a shadow, now
  an inlined payload check) and every binding-review lookup goes through it.
  A historical shadow Review still cannot affect mission state, fix/repair
  routing, delivery, delivery retry, the approved-review head, the mission
  view's review field, DRAFT_READY notifications, evidence-pack delivery
  verdicts, per-engine or per-reviewer scoreboard review statistics, terminal
  failure classification, or the routing ledger's substantive review and
  block counts.
- The scoreboard payload still carries a `shadow_review` block, rendered in
  the cockpit system tab as a panel labelled non-binding, scored against the
  terminal (most recently retired) `review.retired_shadow_candidates` entry
  instead of a live policy key:
  - Every summary measure is scoped by exact `reviewer_model` equality with
    that terminal entry's model. Reviews naming any earlier-retired candidate
    never contribute to missions, verdicts, comparisons, rates, disagreement
    categories, or the (now permanently inert) promotion fields.
  - `missions` = distinct Missions with at least one recorded shadow verdict
    naming that model. `verdicts` = all matching shadow Review artifacts,
    which can exceed `missions`.
  - `paired_comparisons` = shadow verdicts that recorded the binding verdict
    from their own Run alongside them. Pairing is per-run, never against a
    later mission's review; an unpaired verdict counts in `verdicts` and is
    excluded from every rate.
  - `agreement_rate` = `agreements` / `paired_comparisons`, where agreement
    means the shadow and binding approve bits match.
  - `shadow_blocked_binding_approved` and `shadow_approved_binding_blocked`
    split the disagreements — would-be false blocks and would-be misses.
    They are reported as counts, not folded into one number.
  - Every rate is `null`, never `0`, when its denominator is empty. No shadow
    data must never read as perfect agreement.
  - `retired_shadow_candidates` is copied from the policy-authored
    `review.retired_shadow_candidates` history. The scoreboard does not
    derive, recompute, or rewrite those owner-recorded models and verdicts.
  - `promotion_after_missions` and `missions_remaining` are always `0` and
    `promotion_due` is always `false`: the audition itself is retired, so no
    threshold is ever due again. No promotion Decision can be raised.

## Phase selection

`planning` chooses the Oracle transport. `execution=auto` uses the unchanged
risk-and-size table; an eligible explicit executor overrides only that phase.
Execution availability comes only from configured execution adapters, never
planner transports. If the recommendation has no adapter, Agent OS chooses the
deterministic configured fallback, records digest-bound `auto_fallback` and a
reason naming both engines, and leaves the explicit override bit false.
`review=auto` preserves independent reviewer order; an explicit eligible
reviewer is first, with remaining independent reviewers as infrastructure
fallbacks and the executor only as the recorded last resort. Transport or
malformed-response failures may fall through, but a substantive verdict is
final. Requested, resolved, actual, and fallback values remain evidence, and
changing a canonical selection changes the Mission approval digest.

## OpenCode Zen metered pricing (2026-07 research; $/Mtok in/out)

| Model | In | Out | Tier |
|---|---|---|---|
| opencode/claude-fable-5 | 10.00 | 50.00 | frontier (hardest-design only) |
| opencode/claude-opus-4-8 | 5.00 | 25.00 | frontier fallback |
| opencode/claude-sonnet-5 | 3.00 | 15.00 | mid |
| opencode/claude-haiku-4-5 | 1.00 | 5.00 | historical light tier |
| opencode/grok-4.5 | 2.00 | 6.00 | token-frugal agentic |
| opencode/kimi-k2.7-code | 0.95 | 4.00 | cheap near-frontier code |
| opencode/gemini-3.5-flash | 1.50 | 9.00 | tool-reliable mid (retired shadow candidate) |
| opencode/deepseek-v4-pro | unpriced | unpriced | agentic cheap-executor pin (2026-08-21; no published in-repo figure) |
| opencode/deepseek-v4-flash | 0.14 | 0.28 | bulk floor (historical) |
| free tier (deepseek-flash-free, nemotron-3-ultra-free, north-mini-code-free) | 0 | 0 | quarantine grunt work |

Routing defaults live in `agentos/routing_policy.json`. Engine health first
determines eligibility; an owner-directed executor is accepted only from that
eligible set, followed by automatic escalation/exploration, the qualified
ledger (>=5 merged/cell), class policy, and deterministic fallback.

## Muse Code metered pricing (beta; released 2026-08-05; $/Mtok)

Verified against Muse Code 0.1.0 on 2026-08-06. Operator recipe:
`.claude/skills/muse-code/SKILL.md`.

| Model | In | Cached in | Out | Tier |
|---|---|---|---|---|
| muse-wonder-contributor | 4.00 (ceiling) | 0.20 (ceiling) | 20.00 (ceiling) | Agent OS pipeline default (owner ruling 2026-10-12); contributor rate unverified, so the rate card carries the published Wonder API rate as an estimated ceiling |
| muse-wonder | 4.00 | 0.20 | 20.00 | published Wonder API rate (public reporting 2026-10-12; 1,048,576-token context); Wonder Full is Muse Code-subscriber only |
| muse-spark-1.3-contributor | 0.10 (assumed) | 0.002 (assumed) | 0.20 (assumed) | `MUSE_FALLBACK_MODEL`: the explicit override while the account lacks Wonder access; rate assumed equal to spark-1.2-contributor |
| muse-spark-1.2 | 1.25 | 0.15 | 4.25 | privacy-preserving standard tier (explicit override) |
| muse-spark-1.2-contributor | 0.10 | 0.002 | 0.20 | former pipeline default (2026-08-28 to 2026-10-12); Meta may use prompts AND outputs for product improvement |

Under the 2026-10-12 owner ruling, Agent OS uses `muse-wonder-contributor`
whenever it uses the Muse engine, and Muse joins the engine rotation
(`SUBSCRIPTION_POOL` in `agentos/routing_ledger.py`, agentic tier in
`agentos/routing_policy.json` version 6). The 2026-08-28 contributor-tier
ruling still applies: Meta may use pipeline prompts and outputs for product
improvement. Explicit per-run model overrides remain unchanged. While the Meta
account lacks Wonder access a Wonder run fails with "model `muse-wonder` does
not exist or you lack access" (exit 1); the engine canary reports that as an
authentication failure, and the owner may pin `muse-spark-1.3-contributor`
explicitly until access is granted.
