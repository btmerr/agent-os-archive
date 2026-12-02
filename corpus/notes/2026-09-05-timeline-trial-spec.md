# Frozen timeline CLI trial

Build only `tools/mission_timeline.py`, optionally `agentos/mission_timeline.py`
and `tests/test_mission_timeline.py`. Do not change
the frozen acceptance test. No service, HTTP, graph schema, dispatch, policy,
model, or production-state changes. No model calls or network access.

Command:

```sh
python3 tools/mission_timeline.py MISSION_ID --graph PATH --json [--now ISO8601]
```

Read an existing graph through SQLite URI `mode=ro` with `PRAGMA query_only=ON`
or the established read-only graph facility. Never initialize/migrate a graph.
Do not open run artifacts, execute verification, or instantiate MissionService.
The test must leave every temporary graph and sidecar byte unchanged. A missing
database must remain absent. Missing mission: nonzero exit and
`mission_not_found` on stderr. Success: one JSON object on stdout, exit zero.

## Small stable output contract

Top-level keys: `schema` (`mission-timeline.v1`), `mission_id`, `as_of`, `state`,
`wall_elapsed_seconds`, `summary`, and `intervals`. Additive top-level or interval
fields are allowed. `as_of` is UTC ISO8601 with milliseconds and Z; use `--now`
when supplied, otherwise current UTC.

Each interval has `phase`, `run_id` (null unless tied to a run), `start_at`,
`end_at`, `duration_seconds`, `status`, and `source_ids`. Phases are `planning`,
`capacity_wait`, `execution`, `verification`, `review`, `delivery`, and `unknown`.
Status is `closed`, `open`, or `unknown`. Timestamps use the same normalized
format. Closed duration is end minus start. An open interval has null `end_at`
and elapsed duration through `as_of`; this is not a completion claim. A missing
boundary gives status unknown and null duration, never a guessed zero. Unknown
gap intervals have known boundaries and status closed. All observed phase
intervals cite graph node IDs. Unknown gaps may have an empty source list.

`summary` has exactly these numeric fields:

- `active_union_seconds`: union of execution, verification, review, and delivery
  spans; overlapping execution attempts count once.
- `active_sum_seconds`: sum of those same spans, exposing overlap.
- `planning_seconds`: observed planning span, not model compute time.
- `capacity_wait_seconds`: union of observed capacity-wait spans.
- `unknown_seconds`: gaps in the wall window not covered by any timed phase.
- `retry_count`: number of mission workflow transitions with trigger `retry_run`.

These are graph-observed phase times, not CPU time, token time, or billing.
Planning is deliberately excluded from active time: its observed wall span can
include owner conversation and scheduling. Summed time may exceed wall time.
Do not infer missing timestamps from usage totals or node IDs.

## Existing source shapes and boundary rules

Use asserted edges, not text searches across all payloads. Current examples are
mission `01M1MQVPTDVM61X5N1AT44SPG3` (September 3 success) and
`01M154XZX9AH95MHQB2S2MNA38` (August 29 provider failure/retries).

- Planning: Mission provenance `conversation` plus Conversation `proposes` Mission.
  Follow the linked conversation's `supersedes` ancestry to the oldest linked
  revision when present. Oldest conversation creation to Mission creation is
  the planning wall span. With no linked conversation, omit this phase; begin
  the wall window at Mission creation. Do not scan unrelated conversations.
- Workflow observations: Mission `produced` Event with
  `kind=workflow.transition`, `mission`, `state`, `trigger`, `at`, `blocked`,
  `version`, and optional `run_id`. Order by valid `at`, then version/id.
  Latest transition supplies state; otherwise SPEC_READY. `FAILED` and
  `RECOVERY_REQUIRED` remain recoverable. Wall ends only at the latest final
  transition (MERGED, CANCELLED, ALREADY_SATISFIED), otherwise `as_of`.
- Capacity wait starts only at APPROVED/admission with a `queued:` blocked
  reason. End at the next launch or departure from APPROVED; repeated queued
  observations update evidence, not a second overlapping wait. Plain APPROVED
  or a gap before launch is not evidence of capacity wait.
- Every Mission `executed_as` Run without `prepared_candidate` is an attempt.
  Prepared-candidate adoption is not another execution. Its asserted `produced`
  `run.started` and `run.finished` events supply execution boundaries using
  payload `at`. Do not substitute Run creation when run.started is missing.
  Missing finish is open only while the mission is RUNNING and no later
  terminal observation contradicts it; otherwise unknown. Failed attempts
  remain in the report. Retain separate overlapping attempts, rather than
  only the latest run. Do not double count a workflow launch as a second run.
- VERIFYING transition to the next workflow state change is verification.
- REVIEWING transition to the bound Run `reviewed_by` Review creation is
  review. Use a Review in that episode, never an earlier verdict. If no Review
  exists but a next workflow state change does, that transition is the observed
  end of review (not a claim that review passed).
- An approved Review creation to its Run's next `delivery.draft_pr` event is
  delivery. Without that event, an active matching delivery episode can remain
  open. DRAFT_READY to MERGED is an unattributed gap, not model-active work.
- Use workflow stage boundaries as observed phase bounds, not precise command
  runtimes. A malformed or unavailable event timestamp cannot create duration.
  Omit invalid spans from aggregates; retain unknown status for the affected
  observed attempt. Do not read unrelated runs or unlinked lookalike events.

The fixture uses Graph.put_node/put_edge with mocked Graph UTC timestamps,
matching `tests/test_graph.py`; it does not fabricate SQL projection rows.
Relevant helpers: `Graph.produced_events`, `Graph.neighbors`, `Graph.head_of`,
and `agentos.usage.mission_usage`'s executed_as traversal. Runtime state tables
are optional projections and not required for this CLI.

## Frozen acceptance

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest tests.test_mission_timeline_acceptance -v
git diff --check
```

Complete fixture: wall 230s; planning 10s; capacity wait 20s; three execution
attempts of 30s, 60s, 40s with 40s overlap; verification 20s; review 30s;
delivery 10s; unknown gaps 20s, 20s, 10s. Active union 150s, active sum 190s,
one observed retry. Open fixture: 60s open execution, null end, wall 100s,
unknown 30s. Missing-start fixture: null execution start/duration, active 0s,
wall 100s and unknown 90s. The test also rejects cross-mission leakage and
checks missing mission/database failures without writes.

Initial acceptance failure while the CLI is absent is the expected trial
baseline, not a product regression. Both candidates receive this same spec
and acceptance file before they implement anything.

Baseline recorded before candidate implementation: 5 tests ran; 4 failed only
because `tools/mission_timeline.py` was absent; the missing-database no-creation
check passed. Fixture setup and cleanup completed. `git diff --check` passed.
