# Memory: growing the node taxonomy by one

The taxonomy is hard-capped on purpose — taxonomy creep is how the previous
system rotted, and `agentos/graph.py` says so in its own docstring. This note
records why `Memory` was admitted anyway, what it is allowed to be, and what
was deliberately left out. Anyone proposing the thirteenth node type should be
able to point at a demonstrated need this concrete.

## The demonstrated need

The Oracle plans every mission with no knowledge of the graph it lives in.
`Planner.start` built its prompt from exactly three things: the preamble, the
observed repository identity, and Brian's rough idea. That is the whole
context. The system accumulates a rich, append-only record of what happened —
Runs that failed, Reviews that blocked, Decisions that were answered — and
then plans the next mission as if none of it had occurred.

The consequences were visible in the graph long before this note:

- Missions were proposed that repeated a failure a previous mission had
  already discovered, because nothing carried the discovery forward.
- Settled questions were re-opened as fresh Decisions, spending the owner's
  attention twice on the same call.
- A failure reason lived only in the `blocked_reason` column of a mutable
  operational row and in an Event payload buried under a Run — legible to
  someone reading SQLite by hand, invisible to the thing doing the planning.

The missing artifact is not "more history" — the history is already there and
already durable. It is a *durable statement*: one sentence, scoped to a
repository, that a planning prompt can carry cheaply. Nothing in the existing
eleven types is that. `Event` is per-run telemetry, `Review` is a verdict on
one diff, `Answer` is a choice with no context around it, and every one of
them is bound to a single mission's lineage. A fact that must outlive its
mission had no home. That is the demonstrated need.

## The payload

```json
{
  "scope": {"repo_root": "/abs/path", "slug": "owner/name or null"},
  "kind": "failure | decision | constraint",
  "statement": "one durable sentence",
  "detail": "longer context, may be empty",
  "tags": ["freeform"],
  "source": {"node_id": "ULID", "node_type": "Mission", "mission_id": "ULID or null"}
}
```

Provenance carries `creator` as usual: `agentos` for the automatic writers,
the actor's own name for a hand-written memory.

`statement` is the whole point of the node. It is what reaches a prompt, so it
must stand alone: readable without opening the mission it came from. `detail`
is where the untruncated reason goes. `scope.repo_root` is the retrieval key —
memories do not leak between checkouts.

Three kinds, and only three. `failure` and `decision` are what the automatic
writers produce. `constraint` is the hand-written kind: a durable rule about
this repository that no transition would ever derive on its own.

## The automatic writers and their idempotency key

Two writers, both in `agentos/service.py`:

| Trigger | Kind | Statement |
| --- | --- | --- |
| a mission enters `FAILED` or `RECOVERY_REQUIRED` | `failure` | the goal plus the blocked reason |
| an open Decision is answered | `decision` | the title plus the option chosen |

**The idempotency key is the source node's id.** At most one Memory is ever
appended per source node, and the check and the append happen as one unit
under the graph lock. This is not defensive decoration; it is the only thing
that makes automatic recording safe here:

- `poll()` runs on a 5-second timer from the driver thread *and* from API
  calls. It is deliberately re-entrant and deliberately re-derives state from
  observed facts.
- A retry leaves a terminal state and re-enters it. `_set_state` is called
  again with the same mission and the same reason.
- The two answer paths overlap by design: `answer_decision` with
  `choice="approve"` delegates to `approve()`, and `approve()` is also
  reachable directly from its own route. Both record; the key collapses them
  to one node.

Two rules keep the writers subordinate to the transitions they observe.
**Recording is best-effort**: every call site wraps the writer in a
`try/except` that prints the traceback, so a memory that cannot be written
never strands a mission short of `APPROVED` or swallows a cancel/deliver
branch. And **an answered Decision is closed**: `answer_decision` refuses a
repeat with `decision.already_answered` before appending a second Answer or
re-running a transition that already happened. The source-node key is the
backstop underneath that guard, not a substitute for it.

An append-only store has no way to take a duplicate back, so "append at most
once" has to be a property of the writer. Keying on the source node makes the
rule checkable by reading the graph rather than by trusting the caller: the
Memory for mission M is the one whose `source.node_id` is M, and there is
exactly one.

Recording never fails a state transition. The mission's own truth is more
important than the memory about it, so a writer that raises is logged and
swallowed.

## Retrieval

`memory_context(graph, repository)` in `agentos/oracle/planner.py` returns a
compact block: statements whose `scope.repo_root` matches the *observed*
repository root, newest first, capped at 20, superseded ones excluded. It is
appended to `Planner.start`'s prompt after the observed-repository line.

The retrieval rule is recency plus repository scoping and nothing else. No
embeddings, no similarity, no relevance model, no derived-edge pass. A bounded
newest-first window is legible, cheap, and explains its own output; every
alternative would need a quality bar this system has no way to measure yet.

`Planner.reply` does not inject the block. The conversation thread already
carries the started prompt, and re-injecting on every turn would spend tokens
restating what the model has already read.

## Why no new edge type

`EDGE_TYPES` did not grow, and that was a constraint on the design rather than
a happy accident.

- **Provenance** — a Memory points at the node it came from with
  `derived_from`, which already means "this exists because of that". A
  `remembers` edge would carry no information `derived_from` does not.
- **Correction** — a wrong memory is corrected by appending a new one linked
  to the stale one with `supersedes`. This is the same correction mechanism
  every other artifact uses, which means `graph.head_of()` already returns the
  current version and `lineage()` already walks the correction chain. A
  bespoke edge would have required teaching both of those about it.

Both traversals were reused unchanged. The reader excludes any Memory with an
incoming `supersedes` edge, so a corrected statement never reaches a prompt
beside the statement that replaced it — while the stale node stays in the
graph, which is the point of an append-only store.

## Deliberately left out

- **No UI.** No cockpit panel, list, or feed surface. Memories reach humans
  through the activity feed and the read routes; the cockpit surface is
  separate work.
- **No semantic retrieval.** No embeddings, no ranking, no relevance scoring,
  no derived-edge pass for memories. `agentos/cooccurrence.py` is untouched.
- **No backfill.** Existing Run, Review, Event, and Decision nodes were not
  mined for retroactive memories. Synthesizing statements from history would
  invent durable facts nobody asserted, and every one would carry `agentos` as
  creator while being a guess. Memory starts empty and fills from live events.
- **No forgetting.** There is no delete or update path, and the append-only
  guarantee was not weakened to add one. A memory that is wrong gets
  superseded; a memory that is merely old falls out of the recency window on
  its own.
- **No memory in `Planner.reply`**, and no change to `TURN_SCHEMA` or the
  Oracle preamble rules.

## What would make this wrong

Worth naming, so the next person can check rather than re-argue:

- If the 20-item recency window starts truncating memories that mattered,
  scoping is too coarse — the fix is narrower scope (per-path, per-subsystem),
  not a relevance model bolted onto the window.
- If failure statements read as noise in prompts, the statement templates are
  wrong, not the artifact.
- If memories are routinely superseded within days, they are recording
  situational state rather than durable facts, and the writers' triggers need
  narrowing.
