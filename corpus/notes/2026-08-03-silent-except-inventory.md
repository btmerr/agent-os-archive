# Silent-except inventory — core enforcement modules (2026-08-03)

A one-pass classification of every broad or silent `except` handler in the five
core enforcement modules, so the "swallowed error the system relies on seeing"
class (the AR-1 dispatch failure mode) is separated from the load-bearing
best-effort handlers that MUST stay silent and from the handlers that should be
upgraded to emit a `*.degraded` telemetry Event.

This note changes no code. It produces a queued-fix list for class (c) only.
Every grep-matched site below is assigned to **exactly one** class; where a
site's telemetry or swallow concern relates to another class, that relationship
is described in prose (and in the class-(c) fix list) without re-listing the
site under a second class heading.

## Scope and reproducible grep

The site set is exactly what this command finds, run from the repository root:

```
grep -nE 'except (Exception|BaseException)?:' \
  agentos/service.py \
  agentos/server.py \
  agentos/runner/deliver.py \
  agentos/runner/verify.py \
  agentos/doctor.py
```

That regex matches `except Exception:`, `except BaseException:`, and a bare
`except:` — the broad/silent shapes. It deliberately does NOT match handlers
that bind the exception (`except Exception as exc:`) or name a specific type
(`except DeliveryError as exc:`), because a bound/typed handler by construction
has a value it can record. As of this note the command returns **45 sites**:
32 in `agentos/service.py`, 5 in `agentos/server.py`, 0 in
`agentos/runner/deliver.py`, 2 in `agentos/runner/verify.py`, and 6 in
`agentos/doctor.py`. Every one of the 45 appears below in exactly one of the
three classes.

Line numbers are drifting hints — they were captured at this note's authoring
commit and will move; the guarded operation named alongside each is the durable
anchor.

### Note on `agentos/runner/deliver.py` (zero canonical matches)

The canonical grep finds nothing in `deliver.py`. This is not an omission: every
broad handler in that module binds the exception and folds it into a durable
`evidence` disposition rather than discarding it — e.g. `deliver.py:232`
`except Exception as exc:` sets `disposition="operational_failure",
error_code=type(exc).__name__` on the merge-gate evidence dict, and the cleanup
`finally` block appends typed `DeliveryError`/`OSError` failures into
`cleanup_errors`. None of these are silent, so none are class (c); they are
noted here only to show the module was inspected, not skipped.

---

## (a) Load-bearing best-effort — silence is required

For every site in this class, making the failure visible (re-raising, or letting
the caller fail) would violate an invariant: a durable authoritative fact has
ALREADY been committed, or the read is a strictly best-effort projection, and a
downstream adornment/notification/read must never be allowed to demote, retry,
or undo it. "A capture adapter can never demote a delivered Build" is the
governing principle. These stay `pass`/return-default/re-raise-after-repair on
purpose.

- **service.py:1228** — `notifier.notify(decision)` after a GitHub quota
  recovery Decision is committed. The Decision is source of truth; a push
  transport failure cannot become a GitHub replay. `pass`.
- **service.py:1306** — same pattern for the pipeline-recovery Decision
  notification. `pass`.
- **service.py:1576** — same pattern for the delivery-recovery Decision
  notification; the graph card is authoritative. `pass`.
- **service.py:1898** — `remote_factory(root).observe_pull_request(...)` reading
  a mission's live PR state; `return None`. An unavailable observation is
  "unknown," never a mutation.
- **service.py:2210** — worktree cleanup in a merge finalizer;
  `traceback.print_exc()` then `return True`. A stale/moved allocation must not
  turn a finalized merge into a caller failure.
- **service.py:2690** — `graph.require(mission_id)` for a cold goal-line card;
  `return None`. An unreachable mission yields no goal; a goal is never invented.
- **service.py:2748** — `int(pr.payload["number"])` building an
  auto-merge-blocked card; `pr_number = None`. Projection field degradation.
- **service.py:2776** — `remote.observe_pull_request(record)` in the
  prospective-merge gate; `live = {}`. Feeds a best-effort `trigger` hint only.
- **service.py:3282** — planning-snapshot preparation; on failure it durably
  re-queues the Idea and **re-raises**. Handled with a durable compensating
  write, not swallowed — the `raise` keeps the failure visible to the caller.
- **service.py:4249** — `graph.require(row["mission_id"])` while scanning other
  active missions for engine contention; `continue`. An unreadable sibling row
  is skipped, not fatal to the scan.
- **service.py:5326** — `WorktreeAllocation.from_dict(...)` comparing a prior
  allocation; sets `reason = "prior_allocation_malformed"`. The failure becomes
  a named, recorded reason (visible), not a silent drop.
- **service.py:5761** — graceful `executor.cancel(handle)` after an overseer
  hard violation; falls through to `cancel(handle, force=True)`. Handled by a
  stronger follow-up action, not swallowed.
- **service.py:7932** — graceful `executor.cancel(handle)` on the cancel path;
  falls through to forced cancel. Same handled shape as 5761.
- **service.py:9791** — PR observation while deciding whether to withdraw a
  stale blocked Decision; `merged = False`. In-line: "An unavailable/unknown
  observation is not evidence." Failing closed (keep the Decision) is safe.
- **service.py:9933** — `graph.require(row["run_id"])` + neighbor read building a
  merge-blocked detail; `return detail`. Returns the partial projection it
  already has; read-only degradation.
- **service.py:9944** — `int(pr.payload["number"])` filling a detail field;
  `pass` leaves the field as-is. Projection field degradation.
- **service.py:10611** — `adapter.parse_stream(stdout)` for a codex session
  manifest; `summary = None`. (Manifest is a resumption aid — see the (b) entry
  at 10611's sibling parse site 5502 for why the *quota* parse is telemetry; the
  manifest parse here is purely best-effort resumption, so it stays in (a).)
- **service.py:10719** — `WorktreeAllocation.from_dict(...)` before persisting a
  codex session manifest; `return`. A malformed legacy allocation skips a
  performance aid, never crashes the run.
- **service.py:10891** — worktree cleanup after cancellation;
  `traceback.print_exc()`. In-line: "Cancellation is authoritative before
  cleanup begins."
- **service.py:10909** — `drive_workflow_effects(...)` from `_run_effects`;
  `return`. In-line: "The authoritative transition is already committed. Its
  outbox row ... is the durable recovery contract." The outbox row is the
  visibility mechanism.
- **service.py:10972** — `notifier.flush_due_digests()` after a terminal notify
  effect is receipted; `pass`. The local enqueue is committed and receipted
  first; a provider ambiguity may retry the digest but cannot re-run the effect.
- **service.py:11003** — `_warn_once(...)` surfacing a dead-lettered
  workflow-effect failure; `pass`. `failure_receipt` is already the durable
  record; the warning card is a best-effort surfacing of it.
- **server.py:960** — `maybe_schedule_canary_refresh()` in the poll loop;
  `traceback.print_exc()`. A refresh-scheduling hiccup must not stop
  polling/dispatch; canary health is separately fail-closed at admission.
- **server.py:1022** — the outermost poll-loop body guard;
  `traceback.print_exc()` then wait for the next interval. A single bad poll
  iteration must not kill the Driver thread. This thread-survival role is
  load-bearing; however the guard *also* wraps `dispatch_queued()`, and that
  aspect — a swallowed per-mission start error — is the AR-1 concern addressed
  in class (c) below without re-listing this line there.
- **server.py:3030** — `policy_api.get_bool("runtime.split")` at serve boot;
  `split = False`. Fail-safe to the single-process rollback topology; the
  documented conservative default.
- **verify.py:2586** — `_descendant_process_count` ctypes/`proc_listpids` probe;
  `return 0`. Best-effort telemetry count for the RLIMIT_NPROC preexec math;
  zero is the safe under-count the cap logic tolerates.
- **verify.py:2727** — `except BaseException:` around `subprocess.Popen` of the
  contained verification process. A CLEANUP guard: it closes capture pipes and
  the temp dir, then propagates the spawn failure (does not discard it).
  `BaseException` is deliberate so a `KeyboardInterrupt`/`SystemExit` during
  spawn still releases fds. Load-bearing cleanup, not a swallow.
- **doctor.py:128** — `_github_quota` snapshot parse; returns the `unknown`
  sentinel. Read-only projection field degradation.
- **doctor.py:168** — epoch-genesis lookup; returns
  `{"epoch": None, "detail": "epoch lookup failed"}`. Read-only, with an
  explicit detail string.
- **doctor.py:259** — second `_github_quota`-shaped snapshot parse (deep
  projection); returns `unknown`. Same as 128.
- **doctor.py:458** — `read_push_health(...)`; a graph-less doctor may point at
  an uninitialized state dir; `push_health = {}`. Read-only.
- **doctor.py:469** — `burn_report(graph)`; `report["usage"] = {}`. Read-only
  projection degradation.
- **doctor.py:512** — skill-candidate `scan(graph)`;
  `report["skill_candidates"] = []`. Read-only projection degradation.

---

## (b) Telemetry-eligible — silence is defensible but should emit a `*.degraded` Event

These handlers are correct to NOT fail the caller, but the failure they hide is
operationally interesting: a memory dropped, an enrichment lost, a parser
blanked, a routing table quietly pinned to its default. Today the only trace is
a `traceback.print_exc()` (or nothing). Each should append a structured Event
via the existing `self._event(run_id, "<area>.degraded", {...})` pattern
(`service.py:10585`) so the degradation is queryable in the graph instead of
scrolling past in stderr. Recommendation only; no code changes here.

- **service.py:2970** — prior-art enrichment (`prior_art`/`summarize`) for an
  Idea view; sets `[], ""`. A dropped enrichment is invisible; emit
  `memory.prior_art.degraded`.
- **service.py:3771** — `_record_decision_memory(...)` on the approve path;
  `traceback.print_exc()`. Correctly best-effort (an approve must not strand on
  a memory write), but a dropped decision memory silently erodes the Oracle's
  planning-time recall. Emit `memory.decision.degraded` with the decision id.
- **service.py:3862** — `_record_decision_memory(...)` on the answer path; same
  reasoning; emit `memory.decision.degraded`.
- **service.py:3907** — `_record_decision_memory(...)` on the GitHub-quota
  answer path; emit `memory.decision.degraded`.
- **service.py:3965** — `_record_decision_memory(...)` on the pipeline-recovery
  answer path; emit `memory.decision.degraded`.
- **service.py:4026** — `_record_decision_memory(...)` on the delivery-recovery
  answer path; emit `memory.decision.degraded`.
- **service.py:5502** — `adapter.parse_stream(stdout)` extracting quota error
  fields; `errors = ()`. A parser failure silently blanks the quota error
  evidence that classification then reads; emit `engine.quota_parse.degraded`.
- **service.py:6638** — `_shadow_review(...)`; `traceback.print_exc()`.
  Non-binding, so it must not fail the mission, but a shadow reviewer that keeps
  crashing silently stalls its own audition sample. Emit `shadow_review.degraded`.
- **service.py:9898** — `mission_usage(...)` for an attention-card cost field;
  `entry["cost_so_far"] = None`. Silent cost-projection degradation; emit
  `projection.cost.degraded`.
- **server.py:623** — `cached_canary_table(service.graph)` in the planner
  fallback; `return "codex"`. A repeatedly failing canary-table read silently
  pins routing to codex; emit `routing.canary_table.degraded`.

---

## (c) Genuine swallow — an error the system elsewhere relies on seeing (AR-1 class)

These are the handlers where the swallowed failure is one another part of the
system is COUNTING ON observing. AR-1 ("dispatch is fire-once with swallowed
errors; bare-APPROVED missions strand — after any approve, kick start_run so the
mission starts or records its queue position") is the archetype: a start failure
that is caught and dropped leaves a mission APPROVED-but-not-running with no
durable trace, and the reconcile/attention machinery has nothing to act on. The
distinguishing test for (c) vs (b): in (b) the caller correctly continues and
only *observability* is missing; in (c) the swallow lets the system proceed as
if a REQUIRED downstream step happened when it did not, and a specific consumer
is left waiting on evidence that never arrives.

- **server.py:1004** — the per-draft `observe_draft_ready(...)` loop guard, one
  layer above the `dispatch_queued()` call in the same poll iteration. A broad
  `except: traceback.print_exc()` per draft means a draft that repeatedly fails
  settlement/observation is retried every interval with no durable failure
  record and no attention Decision — the "swallowed, invisible, self-repeating"
  AR-1 shape. **Swallowed:** the settlement/observation failure for a specific
  draft mission. **Consumer that needed it:** the Needs-you / attention
  projection and the operator, who never learn the draft is wedged.

- **service.py:10694** — the `_record_run_usage` outer guard; `return None`. The
  method is fire-once (it early-returns the existing Event if present), so a
  first-attempt failure is never retried and the `run.usage` Event for a
  completed run is permanently absent with no signal. **Swallowed:** the usage
  observation for a completed run. **Consumer that needed it:** `burn_report` /
  `mission_usage` / the scoreboard, which then undercount cost with no marker
  that a datapoint is missing.

The related AR-1 surface at the outermost poll-loop guard (`server.py:1022`,
classified in (a) for its thread-survival role) is addressed by fix #1 below:
the correct remedy is to record per-mission start outcomes *inside*
`dispatch_queued`, not to narrow the survival net. No other site among the 45
meets the (c) bar: the rest either commit their authoritative fact first
(class a) or degrade a read-only/enrichment field no enforcement consumer treats
as ground truth (class a/b).

---

## Prioritized class-(c) fix list (each one future mission)

1. **Dispatch records per-mission start outcomes (AR-1 core).** In
   `dispatch_queued` (`service.py:4660`), wrap each mission's start attempt so a
   failure records a durable `dispatch.failed` / queue-position Event and, on
   repeated failure, raises one attention Decision — instead of letting the
   outermost poll-loop guard (`server.py:1022`) swallow it.
   *Swallowed error:* a dispatch/start error for an APPROVED mission.
   *Consumer that needed it:* the mission's own lifecycle + reconcile + the
   attention queue (an APPROVED-but-never-started mission strands invisibly).
   *One-mission fix scope:* `service.py` dispatch path + one Event kind + one
   attention Decision path, with tests; the loop guard's thread-survival role is
   unchanged. Priority: HIGHEST — this is the named AR-1 stranding bug.

2. **Draft-observation failures become durable, not per-interval reprints.**
   Replace the per-draft `except: traceback.print_exc()` at `server.py:1004`
   with a bounded failure record (a `draft.observe.degraded` Event, and after N
   consecutive failures one **Resume once / Keep paused**-style attention
   Decision for that draft) so a wedged draft surfaces instead of silently
   retrying forever.
   *Swallowed error:* the settlement/observation failure for a specific draft.
   *Consumer that needed it:* the Needs-you projection + the merger session,
   which keep seeing a draft that "should" settle.
   *One-mission fix scope:* `server.py` poll body + `observe_draft_ready`
   failure path + one Event/Decision kind, with tests. Priority: HIGH.

3. **`run.usage` gaps are recorded, not silently dropped.** In
   `_record_run_usage` (`service.py:10592`, guard at 10694), on a first-attempt
   failure append a `run.usage.degraded` marker Event — carefully guarded so the
   telemetry write cannot recurse into the same failure — so the cost read-paths
   can see, and later backfill, the hole rather than undercount silently.
   *Swallowed error:* the usage observation for a completed run.
   *Consumer that needed it:* `burn_report` / `mission_usage` / the scoreboard,
   which undercount cost with no missing-datapoint signal.
   *One-mission fix scope:* the single method + one Event kind + a
   scoreboard/doctor surfacing of the gap count, with tests. Priority: MEDIUM
   (accounting integrity, not liveness).
