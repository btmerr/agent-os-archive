# Frozen task: mission cost report

Baseline: cd28e0cc21ebeaf0a40141c8f2a275baa7604960. Freeze this task and
`tests/test_mission_cost_acceptance.py` before either candidate attempt. The
evaluator retains independent copies outside candidate writable paths.

Implement `tools/mission_cost.py MISSION_ID [--graph PATH] [--json]`.
Default graph: `$AGENTOS_STATE_ROOT/graph.sqlite3`, falling back to
`~/.local/state/agent-os-v1/graph.sqlite3`. Read only; never initialize a missing
database, migrate, write events, or modify the scoreboard. An open WAL must not
be ignored: read its committed rows consistently or report an explicit error.

Report known spending and missing accounting for one mission, not a fabricated
all-in price. Reuse `agentos.usage` normalization and lineage helpers where
applicable. Follow superseded Conversation/usage heads, include each execution
attempt once, exclude prepared candidates, and keep unpriced review distinct.
Do not read provider logs, infer prices, or attribute the whole run invoice to
recovery. These are diagnostics, not a new API or schema.

JSON contract:

- `mission_id`: resolved Mission ID.
- `sources`: list of records. Each has `phase` (planning, execution, review),
  `source_id`, `tokens` (nonnegative integer or null), `cost_usd` (finite
  nonnegative number or null), and `unknown_reason` (string or null).
  Planning source IDs are `<conversation-head-id>:<zero-based-turn-index>`;
  execution IDs are Run IDs; review IDs are Review IDs. Execution records also
  have `usage_event_id` (the current usage Event ID or null).
- `phases`: planning/execution/review keys, each with `record_count`,
  `observed_tokens`, `observed_cost_usd`, `unknown_token_records`,
  `unknown_cost_records`. Known sums are null if no values are known, never
  turn missing observations into zero. Explicit provider zero remains zero.
- `observed_cost_usd`: sum of known source costs, or null if none are known.
- `cost_complete`: true only if there are sources, all prices are known, and
  no unobserved phase prevents all-in accounting.
- `limitations`: strings explaining missing phases/accounting. A mission with
  no recorded review must say review accounting is unavailable, not imply zero.

Only Oracle turns are planning usage. Their cost is unknown in the current
schema. Reviews reached through each Run's `reviewed_by` edges are unpriced:
the current Review schema does not contain a provider usage receipt. Deduplicate
review heads. Do not treat arbitrary `cost_usd` on a Review as a trusted receipt.

Text output must name the mission, show known cost, phase coverage, and unknowns.
Unknown mission, wrong node type, missing/unreadable graph: useful stderr and
nonzero exit, no traceback. No mutation, network, model calls, or extra files.

Allowed implementation paths: `tools/mission_cost.py`, optionally
`agentos/mission_cost.py`, and `tests/test_mission_cost.py`. Existing helpers
may be imported but must not be edited during the comparison. No dependencies.

Acceptance: `python3 -B -m unittest tests.test_mission_cost_acceptance` plus
inspection of the candidate diff and text output. Passing fixture checks is
necessary, not sufficient: verify provenance, unknowns and read-only behavior.
