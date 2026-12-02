# Owner decision brief — event diet Merkle anchoring (data-architecture P2)

**Date:** 2026-07-30 · **Status:** needs one owner decision before P2 starts
**Decision owner:** Brian

## The problem P2 solves

Events are 38,984 of 47,079 graph nodes (82.8%, P0 baseline). They dominate
chain-verification mass and node count while carrying the least value per
byte. P2 moves Event *storage* to a dedicated append-only event log (same
ULID cursor contract for the TUI/long-poll, which is already fast) and keeps
the canonical graph tamper-evident over them via periodic anchors: every N
events (or T minutes), a Merkle root over the batch is written into the
graph, so any later tampering with the event log breaks an anchored root.

## The one decision: how is an anchor represented?

The node taxonomy is hard-capped (invariant; `Memory` was the single
post-v1 admission). Three options that do NOT grow the taxonomy:

1. **Receipt node with `kind: "event_batch_anchor"`** (recommended).
   Receipts already exist (2,088 live) and already mean "durable proof of
   an outcome". Payload: `{kind, merkle_root, first_ulid, last_ulid,
   count, log_segment}`. Edges: none required (the ULID range is the
   reference), so the edge taxonomy is untouched.
2. **Event node that anchors other events.** Self-referential and
   confusing (the anchor would live in the store it anchors — defeats the
   diet), rejected.
3. **Evidence node.** Evidence is verification output bound to runs;
   overloading it muddies review semantics, rejected.

If option 1 is acceptable, the whole of P2 needs no taxonomy discussion.
The migration itself is mechanical and reversible: new events dual-write
during transition, backfill moves historical events in batches with anchors
written as it goes, the graph rows are never deleted (append-only) — the
old Event nodes simply stop growing and a later compaction decision (if
ever) is separate and explicitly out of scope here.

## What P2 buys (measured basis)

- Graph node count for chain verification drops ~6× going forward.
- `mission_summary_page` cold (5.3 s, dominated by first-pass verification
  over 47k nodes) shrinks proportionally as the ledger stops absorbing
  ~40k event rows/quarter.
- Long-poll behavior unchanged (already <2 ms warm; the contract tests
  stay as-is against the new store).

## Answer needed

Reply "P2 anchors as Receipt event_batch_anchor, go" (or name a different
representation) and P2 becomes plannable as 2–3 envelope-sized missions:
(a) event log store + dual-write + anchor writer, (b) read-path cutover for
long-poll/event queries, (c) backfill + doctor projection of anchor
verification.
