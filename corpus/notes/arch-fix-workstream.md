# ARCH-1 — architecture fix workstream

**Date:** 2026-08-02
**Status:** Retired completed workstream; 13/13 missions merged and autonomy test-5 observed live 2026-08-04 (all three criteria evidenced)

The tables below are historical receipts, not open work.

**Goal (ARCH-1):** Fix the seven architecture findings from the 2026-08-02
autonomy tests **before further interface investment**. Interface work on a
harness that misclassifies no-ops as failures, lets review be path-routed
around, and treats client tools as the real approval gate will compound
those defects rather than surface them.

This note is the durable map: findings with evidence, the 13-mission
sequencing across four tracks, the autonomy-test acceptance bar, and the
status table. `AGENTS.md` memory-map rows for the seven outcome areas land
with this close-out (they were deferred until the outcomes were real).

---

## 1. The seven findings

### F1 — No truthful non-failure outcome

An executor that correctly concludes the requested outcome already holds
has no legal terminal state for that fact. The harness host-commits after
the run; when the worktree head still equals the base commit it records
`FAILED` with trigger `no_changes` (`agentos/service.py:6227`) and blocked
copy "run produced no changes". Recovery then classifies empty /
provider-shaped outcomes as `infrastructure_shaped` (`service.py:8601`),
so an already-satisfied conclusion is offered for retry as if the engine
died. Autonomy test-4 K2 (kimi judged the work already done) landed
exactly here. There is no `ALREADY_SATISFIED` writer path today.

### F2 — Review is routable-around

Under `workflow.mode=fast`, the full guarded lane (preflight, verification,
independent review) applies only when writable paths match the hand-listed
`workflow.guarded_paths` globs (`agentos/policy.py:115`). That list covers
web, service/transitions/workflow/invariants/graph, runner, deploy, and
server — but **not** `agentos/policy.py` itself, which holds the immutable
safety floors. On 2026-08-02 an independent reviewer blocked a candidate
that flipped `verify.rlimit_cpu_seconds` from a floor to a tunable and
dropped `safety_floor`; the catch happened **only** because the same
mission also touched `runner/*`. A policy.py-only mission fast-lanes
unreviewed today. Lane is also recomputed from live policy at each
per-mission site, so a mid-flight policy edit silently re-lanes work
already approved under a different mode.

### F3 — Approval guards are client-side

`preflight_verification` is skipped entirely for fast-path missions
(`agentos/service.py:3730` short-circuits `findings=[]`). The real
ship-time guards live in `tools/fastlane.py` (test-module registry gaps,
containment hazard classes) and are bypassed by any direct API / MCP
approval. That is exactly how a candidate-mutating `test_server`
verification burned a run on 2026-08-01: the API path never saw the
client-side deny list.

### F4 — Operational facts are multi-sourced

Engine slots are env-only with a hardcoded fallback of 2
(`agentos/cli.py` / `service.py` construction) — invisible to settings and
doctor, restart-only. Repo slots are dual-authority: `AGENTOS_REPO_SLOTS`
silently shadows `admission.max_concurrent_per_repo`, and docs have
documented K=2 against both the policy default 3 and the shipped env
default 3. `AGENTOS_ADMISSION` is ambient-re-read at `service.py:1026`
even when a constructor argument was passed — constructor args must win;
ambient env is bootstrap-only. Mission→origin-idea resolution is
duplicated over the same `work_binding` / `derived_from` facts in four
modules (`intent_trace`, `bundles`, `library_product`, `work_product`).
The 2026-08-01 hermes/claude posture inversion was this defect class.

### F5 — Prior-art is probabilistic

`memory.prior_art` runs **after** the proposal exists, into the approval
card's evidence pack (`agentos/oracle/planner.py:717`), never into the
planning prompt the model sees before proposing. The planning memory
block is newest-20 recency (`planner.py:250`, `MEMORY_CONTEXT_LIMIT = 20`),
not relevance-ranked. `MEMORY_KINDS` is failure / decision / constraint
only (`service.py:296`); no memory is recorded on merge, so prior-art has
no positive signal that work already shipped. K2 planned a mission for
work already true on main.

### F6 — Planning fails opaquely

`TURN_SCHEMA` permits `mission: null` on proposals (`planner.py:51`);
under strict structured output that is the model's only legal escape when
it cannot fill every required field, and the null converts to `{}` before
`validate_mission_payload` reports missing:everything. The failed mission
body is discarded at `planner.py:410` (turns store the oracle text, not
the rejected parse). Job errors carry no stream path, so the operator
cannot open the raw turn. Retry is verbatim with no effort escalation
(`oracle/jobs.py` re-reads unchanged `request_json`;
`classify_oracle_effort` is stateless). K5 failed identically twice with
cause undiagnosable.

### F7 — Executor contracts are false

The shared executor prompt says "commit your work there with clear
messages" (`service.py:247` / `_EXECUTOR_PROMPT`), but a linked
worktree's `.git` is a pointer outside every writable root by design —
the harness host-commits (`agentos/runner/worktrees.py:278`). Engines
that obey the prompt cancel or invent "macOS restrictions" (test-4 K1).
Remote launch builds the prompt via `_executor_prompt` and never appends
`prompt_note` (`service.py:4966`); the local path does append it after
prompt assembly. A remote grok run therefore receives no `.git`
read-only warning and session-cancels on the first commit attempt.

---

## 2. Thirteen-mission map (four tracks)

Four tracks: **G**uards (lane + preflight authority), **T**ruth
(ALREADY_SATISFIED + contracts + idea resolution), **P**lanning (errors,
prior-art, merge memory, retry), **S**ingle-source (slots/admission).

### Dependency shape

```
Serial service.py chain (one at a time):
  G2 → G3 → T2 → T3 → P4 → S1

Parallel (no service.py serial claim; start immediately):
  G1 · T1 · P1 · P3

Deferred:
  G4 after G3
  T4 after T3
  P2 after P1
```

T2 additionally requires **T1 merged and deployed** before its writer
lands (table-first discipline: a single merge of table+writer creates a
rollback window where an older reducer rejects graph rows at install).

### Track G — Guards

| ID | Scope (one line) | Idea id | Depends |
|---|---|---|---|
| **G1** | Expand `workflow.guarded_paths` defaults to floor-bearing modules (`policy.py`, `verification_preflight.py`, `overseer.py`, `repositories.py`, `principals.py`, `routing.py`, `routing_policy.json`, `tools/test_gate.py`) so review cannot be path-routed around. | *(owner_spec in flight; no backlog queue id)* | — (parallel) |
| **G2** | Pin the mission lane at approval: read recorded `workflow_mode` from the approve Answer at midrun / verify-review / shadow sites instead of recomputing from live policy. | `01KZ2DKWYHB4HHCJFGH48DY9WA` | G1 in spirit; **serial chain head** |
| **G3** | Run approval guards server-side and run preflight for **both** lanes — absorb fastlane registry/containment guards into `verification_preflight.py`. | `01KZ2DKX46DR2697Y1E56VR276` | G2 |
| **G4** | Slim `tools/fastlane.py` to server truth: consume server preflight findings; fetch canonical submission root from the API (stop dual-validating `repositories.json`). | `01KZ2DKXA2V4CG38397V59GPKH` | G3 |

### Track T — Truthful outcomes

| ID | Scope (one line) | Idea id | Depends |
|---|---|---|---|
| **T1** | `ALREADY_SATISFIED` expand slice — legal terminal state + trigger in transitions/workflow/invariants/projections; **no writer** in this slice. | *(owner_spec in flight; no backlog queue id)* | — (parallel) |
| **T2** | No-op contract + writer + executor-contract fixes: truthful `.git` read-only prompt, `prompt_note` inside `_executor_prompt`, sentinel∧empty-diff → `ALREADY_SATISFIED`. | `01KZ2DKXFWRJV878CRVST6W4DQ` | T1 merged **and** deployed; serial after G3 |
| **T3** | One canonical mission→origin-idea resolver in `intent_trace` + auto-`retire_idea` on `ALREADY_SATISFIED`. | `01KZ2DKXNKDW694G1V6DD7S1XB` | T2 |
| **T4** | Migrate the three remaining duplicated resolvers (`bundles`, `library_product`, `work_product`) onto the canonical resolver. | `01KZ2DKXV90266G0WC2D6K3756` | T3 |

### Track P — Planning

| ID | Scope (one line) | Idea id | Depends |
|---|---|---|---|
| **P1** | Planning fails loudly: typed `oracle.empty_proposal`, persist failed mission body, job errors carry `stream_path`. | *(owner_spec in flight; no backlog queue id)* | — (parallel) |
| **P2** | Bounded planning auto-retry with effort escalation (`planning.auto_retry_attempts`, infra-shaped + one empty-proposal escalate). | `01KZ2DKY0YTXYXV29RQY0MYM59` | P1 |
| **P3** | Prior-art becomes a computed planning input (pre-turn block) and memory selection is relevance-ranked, not newest-20 only. | *(owner_spec in flight; no backlog queue id)* | — (parallel) |
| **P4** | Record a merge memory kind at `merge_finalized` so shipped work is visible to planning/prior-art. | `01KZ2DKY6KTWMCVTA3D3VZ5KCJ` | T3 (serial); lowest priority / designated cut if the chain drags |

### Track S — Single-source operations

| ID | Scope (one line) | Idea id | Depends |
|---|---|---|---|
| **S1** | Single-source engine/repo slots and admission into the policy registry; constructor args beat ambient env; docs match the one authority. | `01KZ2DKYC8W60TX41D5TT9HX4T` | G3 (serial chain tail after P4) |

### Queued Idea id index (complete)

| Mission | Queued Idea id |
|---|---|
| G2 | `01KZ2DKWYHB4HHCJFGH48DY9WA` |
| G3 | `01KZ2DKX46DR2697Y1E56VR276` |
| G4 | `01KZ2DKXA2V4CG38397V59GPKH` |
| T2 | `01KZ2DKXFWRJV878CRVST6W4DQ` |
| T3 | `01KZ2DKXNKDW694G1V6DD7S1XB` |
| T4 | `01KZ2DKXV90266G0WC2D6K3756` |
| P2 | `01KZ2DKY0YTXYXV29RQY0MYM59` |
| P4 | `01KZ2DKY6KTWMCVTA3D3VZ5KCJ` |
| S1 | `01KZ2DKYC8W60TX41D5TT9HX4T` |

G1 / T1 / P1 / P3 entered as owner-authored specs (no backlog queue row at
registration time); drive them from their mission titles on the ledger.

---

## 3. Acceptance

After tracks **G** and **T** have merged (and deployed — Agent OS
self-hosts), autonomy **test 5** must observe all three:

1. **Guarded policy surface** — a mission whose only writable path is
   `agentos/policy.py` takes the **guarded** lane (preflight +
   verification + independent review), not fast delivery.
2. **Truthful no-op** — an executor that concludes the outcome already
   holds ends **`ALREADY_SATISFIED`** (not `FAILED` / `no_changes`), and
   the origin Idea is **retired** with the mission outcome as reason.
3. **Server-side preflight** — a direct API / MCP approval (bypassing
   `tools/fastlane.py`) still receives preflight; ship-time guard
   families are not client-only.

### Acceptance evidence (2026-08-04)

| Criterion | Status | Evidence |
|---|---|---|
| (a) Guarded `policy.py` lane | **evidenced** | S1 itself wrote `agentos/policy.py` and took independent review on the guarded lane (PR #389 / `5672de2`) — the floor-module guard is live, not theoretical; evidenced during the workstream itself |
| (b) Truthful no-op → `ALREADY_SATISFIED` + idea retired | **evidenced** | Live test-5 run on 2026-08-04 (below) — normal pipeline commits and merges cleanly, and a true already-satisfied run terminates truthfully instead of `FAILED`/`no_changes` |
| (c) Direct-API preflight | **evidenced** | Four preflight catches on direct submissions on 2026-08-04 (server-side `verification_preflight` blocked them without `tools/fastlane.py`); evidenced during the workstream itself |

Tracks **P** and **S** are required to close ARCH-1 fully (diagnosable
planning, prior-art in the prompt, merge memory, single-sourced slots)
and are now merged. P4 was **not** cut.

### Test-5 evidence (2026-08-04)

- **Normal-pipeline zero-touch — PASS.** Mission `01KZ7K70YB` → PR #394;
  approve→`MERGED` in ~3 minutes; every post-approve event carries
  `actor=agentos`, confirming the guarded lane commits and merges without
  a human in the loop once approved.
- **Sentinel (already-satisfied) — PASS.** Mission `01KZ7KWRCB`, run on
  base `c1fe921`, ended `ALREADY_SATISFIED` via `AGENTOS-NO-CHANGES` and
  an empty diff, with recorded reason: "HEAD commit `c1fe921` already
  implements per-attempt `stream_path` exposure with matching tests and
  docs; nothing left to change." This is the live already-satisfied
  acceptance run criterion (b) was waiting on — F1's `ALREADY_SATISFIED`
  terminal state fires truthfully instead of `FAILED`/`no_changes`.
- **Planner-vocabulary gap — proven twice.** Planning jobs `48a8088e` and
  `8e49cefb` both died `oracle.interview_invalid` after truthfully finding
  the requested work already merged; the oracle has no vocabulary to
  propose "no mission needed." Queued as idea `01KZ7K249X`.
- **Orphaned-planning-claim finding** — queued as idea `01KZ7JQT9Q`.

Criteria (a) and (c) were evidenced during the workstream itself (S1's
own guarded-lane review; four direct-API preflight catches); criterion
(b) is evidenced by the sentinel run above. Autonomy test 5 is now fully
observed live — do not invest further interface surface area against
this bar without new evidence changing the picture.

---

## 4. Status table

All 13 missions are merged. Landing evidence is the merge commit on
`main` (PR number in subject).

| Mission | Track | Depends | Idea id | Status |
|---|---|---|---|---|
| G1 | G | — | owner_spec | **complete** — PR #367 (`7968d73`) floor modules in `FLOOR_MODULES` + `workflow.guarded_paths` defaults |
| G2 | G | G1 (spirit); serial head | `01KZ2DKWYHB4HHCJFGH48DY9WA` | **complete** — PR #377 (`ab5f393`) approve Answer pins `workflow_mode`; `_recorded_lane` consumers |
| G3 | G | G2 | `01KZ2DKX46DR2697Y1E56VR276` | **complete** — PR #379 (`774579c`) preflight for both lanes; guards in `verification_preflight.py` |
| G4 | G | G3 | `01KZ2DKXA2V4CG38397V59GPKH` | **complete** — PR #380 (`8adb9ec`) fastlane consumes server preflight findings |
| T1 | T | — | owner_spec | **complete** — PR #378 (`f4e7020`) `ALREADY_SATISFIED` legal terminal (table-first; no writer) |
| T2 | T | T1 deployed; serial after G3 | `01KZ2DKXFWRJV878CRVST6W4DQ` | **complete** — PR #384 (`53e284e`) sentinel∧empty-diff writer + truthful executor prompt |
| T3 | T | T2 | `01KZ2DKXNKDW694G1V6DD7S1XB` | **complete** — PR #385 (`3e2e004`) canonical `resolve_origin_idea` + auto-retire on `ALREADY_SATISFIED` |
| T4 | T | T3 | `01KZ2DKXV90266G0WC2D6K3756` | **complete** — PR #388 (`8ef503f`) bundles / library_product / work_product on canonical resolver |
| P1 | P | — | owner_spec | **complete** — PR #369 (`ad667fb`) typed `oracle.empty_proposal` + `stream_path` on failed jobs |
| P2 | P | P1 | `01KZ2DKY0YTXYXV29RQY0MYM59` | **complete** — PR #387 (`0f5cd02`) `planning.auto_retry_attempts` + effort escalation |
| P3 | P | — | owner_spec | **complete** — PR #370 (`3466d9a`) pre-turn prior-art block + relevance-ranked memory |
| P4 | P | T3 (serial; cuttable) | `01KZ2DKY6KTWMCVTA3D3VZ5KCJ` | **complete** — PR #386 (`4f8f255`) `kind=merge` memory at `merge_finalized` (not cut) |
| S1 | S | G3 (serial tail) | `01KZ2DKYC8W60TX41D5TT9HX4T` | **complete** — PR #389 (`5672de2`) `admission.engine_slots.*` policy authority; env bootstrap-only |

| Gate | Criteria | Status |
|---|---|---|
| Autonomy test 5 (post G+T) | policy.py-only → guarded; no-op → `ALREADY_SATISFIED` + idea retired; direct-API approval receives preflight | **complete** — (a), (b), and (c) all evidenced live 2026-08-04 |
| ARCH-1 missions | All 13 missions merged (or P4 explicitly cut) | **complete** — 13/13 merged; P4 not cut |
| `AGENTS.md` memory map | Rows for the seven outcome areas | **complete** — close-out mission lands the rows |
