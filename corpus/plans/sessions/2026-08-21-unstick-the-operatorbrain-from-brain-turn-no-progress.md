---
title: Unstick the OperatorBrain from `brain.turn_no_progress`
source: ~/.claude/plans/you-are-the-operator-dreamy-valley.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-21
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Unstick the OperatorBrain from `brain.turn_no_progress`

## Context

The turn payload I was handed is the OperatorBrain's turn contract for
standing intent `01M0AGYTBK68HTB9PSZTYT4Q81` (drain WP 3.1/3.3/3.4/3.6).
The provenance log shows the Brain is not actually stuck on a hard
decision — it hit the same transport-layer failure twice in a row and the
turn loop escalated that into a terminal state that now refuses to call
the model again until the owner intervenes. Rather than have me
fabricate a JSON turn response on top of a state the harness has already
marked terminal, the right fix is to unstick the loop the way this
repository's own operator runbook says to.

## What actually happened (diagnosis)

- `agentos/oracle/transport.py:666-681` (`_project_schema_checked_reply`)
  raises `OracleError("oracle.reply_schema_invalid")` whenever the raw
  model reply either isn't parseable JSON or doesn't structurally match
  `BATCH_SCHEMA` from `agentos/brain.py:151-198` (closed objects, `target`
  must match one of the 12 permitted `anyOf` shapes, `action` must be one
  of the 14 vocabulary values). No field-level diagnostic survives this
  failure — `response` is `None` at the point the exception fires, so the
  turn-feedback event has no `response_head` to inspect
  (`agentos/brain.py` turn-feedback recording, ~line 2445).
- `agentos/brain.py:2464-2480` fingerprints each failure by
  `(error_code, error_detail, response_digest)`. The provenance shows
  attempt 1 (`01M0KG7N26EE1H0HNSTTD8RJQE`) got `oracle.reply_schema_invalid`
  and was treated as retryable/correctable. Attempt 2
  (`01M0KGJV6Q9YCQ2SN76HQBVWH3`) got the **identical** fingerprint, so the
  code escalated to `brain.turn_no_progress` — a terminal `failure`
  status with the report "Brain repeated the same rejected proposal and
  error; no action was taken and owner direction is required."
- Once terminal, `agentos/brain_driver.py:119-134` pins `_last_digest` to
  the current state digest and goes idle — it will not re-invoke the
  model on this state again by itself.
- This exact error code is already a documented, known-benign trap:
  `corpus/notes/2026-08-19-operator-handoff.md:112-113` — **"`oracle.reply_schema_invalid`
  is a transient claude flake. Plain retry works."** The fix on record is
  not a replan or a schema change; it's nudging the loop so it takes a
  fresh model turn.

## Recommended action

Send an owner message over the documented Brain HTTP channel to advance
the state digest and force a fresh turn, per
`corpus/notes/2026-08-19-operator-handoff.md:53-63`:

```
TOKEN=$(cat ~/.local/state/agent-os-v1/agent-token)
curl -s -X POST -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: <unique>" \
  https://jammy.example.ts.net/api/agent/v1/brain/message \
  -d '{"agent_role":"operator","message":"/follow-up plain retry — oracle.reply_schema_invalid is a known transient claude flake, try the turn again"}'
```

Do **not** touch the standing intent's scope (still just the four named
WP ideas, still claude-only, still no WP 3.2/3.5). This is a transport
nudge, not a redirection — `/follow-up` (not `/steer` or `/goal`) keeps
the existing standing intent and simply reopens the turn.

## Verification

- After sending, poll `/brain/status` (or the next scheduled watcher
  tick) and confirm a new `operator_brain.continuation` or turn event
  appears with a fresh `episode_id`/`state_digest`, distinct from
  `93d4abbd3c8c75dd96960310c2d8b897de58a4f18a7e99b5f417b87a0b92f34c`.
- Confirm the new turn either succeeds (produces a valid
  `mission_actions`/`actions` batch) or fails with a **different**
  fingerprint — if it repeats `oracle.reply_schema_invalid` a third time
  with the same detail, stop and escalate for real investigation rather
  than retrying again, since the documented precedent only covers an
  isolated flake, not a persistent one.
- No code changes are required; this is an operational recovery step
  using the existing documented mechanism, not a bug fix.
