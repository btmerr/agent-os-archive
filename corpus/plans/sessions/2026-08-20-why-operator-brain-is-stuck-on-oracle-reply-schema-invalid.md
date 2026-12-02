---
title: Diagnose why Operator Brain is stuck on oracle.reply_schema_invalid
source: ~/.claude/plans/you-are-the-operator-crispy-harbor.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-20
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Diagnose why Operator Brain is stuck on oracle.reply_schema_invalid

## Context

The pasted turn dump shows Operator Brain (`brain_epoch: 2`, transport `claude`) failing
every attempt with `oracle.reply_schema_invalid`, culminating in `brain.turn_no_progress`
("Brain repeated the same rejected proposal and error; no action was taken and owner
direction is required"). No mission action has landed. This plan is the diagnosis of why,
plus the fix needed before Brain can make progress again.

## Finding 1 — the validator was recently tightened, and Claude's replies now fail it

Commit `e7b30056` ("Fix Claude's silent schema-mismatch acceptance", 2026-08-17) changed
`ClaudeOracleTransport.run_turn` (`agentos/oracle/transport.py:545-628`). Before that
commit, schema checking for the `claude` transport only confirmed the reply was *parseable
JSON* — it called `extract_json(message)` and discarded the result, never checking it
against the schema at all:

```python
# before e7b30056
if schema is not None:
    try:
        extract_json(message)
    except OracleError:
        raise OracleError("oracle.reply_schema_invalid")
```

After the fix, every transport funnels through `_project_schema_checked_reply`
(`transport.py:666-681`), which now actually calls `_schema_valid(parsed, schema)` —
a strict recursive checker enforcing `required`, `enum`, per-key types, and
`additionalProperties: False` at every nesting level (`transport.py:631-663`).

`BATCH_SCHEMA` (`agentos/brain.py:186-198`) is deep: `target` is a 13-way `anyOf` union
(one shape per action type, each `additionalProperties: False`), nested under
`mission_actions[]`/`actions[]`, which themselves sit under a strict top-level object.
Before 2026-08-17 a reply just had to be *some* well-formed JSON object. Since then it must
match this union exactly, byte-for-byte on keys. This is a plausible, well-evidenced
explanation for why failures started clustering now: real schema-shape mismatches that were
silently accepted for a long time are now correctly rejected — and Claude has apparently not
been getting the exact shape right since, at least for whatever action this state calls for.

## Finding 2 — the actual defect is currently unobservable

Two independent losses of information mean nobody can currently see *what* Claude actually
sent:

- `_project_schema_checked_reply` discards the parse-failure detail:
  `raise OracleError("oracle.reply_schema_invalid") from None` (`transport.py:678`) — the
  `text[:200]` detail captured by `extract_json`'s own `oracle.reply_not_json` never
  reaches the caller, and a genuine "JSON but wrong shape" case is raised with no detail at
  all either (`transport.py:679-681`).
- `Brain.step()` catches the exception and reports it with the response hard-coded to
  `None` (`agentos/brain.py:3957-3966`), so `_record_turn_feedback` computes
  `response_head = ""` regardless of what Claude actually said. This is why every failed
  attempt in the dump shows `"response_head": ""` — that is an artifact of this code path,
  not evidence Claude returned nothing.

So today: even after the true root cause (schema mismatch) is suspected, there is no way to
read the actual non-conforming JSON from the graph/logs to confirm which field/branch is
wrong.

## Finding 3 (separate anomaly, worth flagging) — standing_intent and assignment_targets don't overlap

`standing_intent` directs Brain to work four specific Idea IDs (`01M06FH5X3...`,
`01M06FH6AZ...`, `01M06FH6HW...`, `01M06FH6ZP...`, the WP 3.1/3.3/3.4/3.6 items) and
explicitly forbids starting WP 3.2/3.5. But `state.assignment_targets` contains none of
those IDs — it lists 18 unrelated auto-generated "Repair exact-main gate failure" Ideas plus
two empty `Conversation` targets. Per the turn contract, `assignment_targets` +
`state.missions` is Brain's *entire* authorized scope ("never adopt another repository
mission"). A model trying to reconcile an instruction naming out-of-scope work against an
authorized scope that doesn't contain it is a second, independent way to end up producing
something that doesn't cleanly resolve to a valid action — worth resolving regardless of
Finding 1/2, since even a perfectly schema-compliant Brain can't act on work it isn't
authorized to touch.

## Recommended fix (code, once out of plan mode)

1. **Restore diagnosability first** (small, safe, no behavior change to validation):
   - In `_project_schema_checked_reply` (`transport.py:666-681`), attach the offending
     text (bounded, e.g. `message[:400]`) as the `OracleError` detail on both the
     not-JSON and the wrong-shape paths, instead of swallowing it with `from None` /
     raising with no detail.
   - In `Brain.step()`'s except block (`brain.py:3957-3966`), forward that detail through
     to `_record_turn_feedback` as `response` instead of the hard-coded `None`, so
     `response_head` in the graph reflects what the model actually sent.
2. **Re-run/observe one real failing turn** with that fix in place to see the actual
   non-conforming JSON shape Claude is producing.
3. **Fix the real mismatch** based on what's observed — likely either: tighten/correct the
   prompt's schema instructions (e.g. add one concrete worked example per action `target`
   shape, since the schema is currently only shown as raw JSON Schema with no example), or
   relax an overly-strict branch in `BATCH_SCHEMA` if it's rejecting a reasonable shape.
4. **Separately**, decide whether `standing_intent` (WP 3.1/3.3/3.4/3.6) is stale and should
   be retired/replaced, or whether `assignment_targets` is wrong and should include those
   four Idea IDs — this is an owner call, not something to infer from code.

## Verification

- Add/extend a case in `tests/test_oracle_transport_schema_conformance.py` (added by
  `e7b30056`) asserting that a schema-invalid reply's detail is preserved through
  `_project_schema_checked_reply` and into whatever `Brain.step()` records.
- Manually trigger one Brain turn against the current stuck state (or a captured replay of
  it) and confirm `response_head` in the resulting turn-feedback record is non-empty and
  shows real content.
