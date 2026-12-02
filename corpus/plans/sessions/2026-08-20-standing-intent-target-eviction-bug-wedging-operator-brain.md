---
title: Fix: standing-intent target eviction bug wedging Operator Brain
source: ~/.claude/plans/you-are-the-operator-swift-perlis.md (Claude Code plan-mode file, imported 2026-09-11)
fetched: 2026-08-20
topics: session plan, claude code, agent os
kind: historical
corpus_status: historical
status: session plan record; outcome and current status live in the graph, not here
---

# Fix: standing-intent target eviction bug wedging Operator Brain

## Context

The pasted Operator Brain turn payload shows the Brain wedged: two rounds of
`oracle.reply_schema_invalid` / `brain.turn_no_progress`, ending in "owner
direction is required." The standing intent (`01M0AGYTBK68HTB9PSZTYT4Q81`)
explicitly names four Idea IDs the owner wants worked on (WP 3.1, 3.3, 3.4,
3.6) and says "Work only on these four exact Ideas." But
`state.assignment_targets` — the Brain's own authorized-scope list, which its
doctrine calls "the entire authorized assignment scope" — contains 18
unrelated "repair exact-main gate failure" Ideas plus 2 Conversations (20
entries), and none of the 4 owner-named Ideas appear in it. The Brain is
correctly refusing to act outside its authorized scope, but the owner's
explicit instruction is structurally invisible to it. That's a real deadlock
in `agentos/brain.py`, not a model reasoning failure, and it will recur for
any long-lived standing intent.

**Root cause** (confirmed by reading `agentos/brain.py`):

- `_record_goal_target(goal_id, target_id, *, reason)` (brain.py:1133-1160)
  records an `operator_brain.goal_target_added` event.
- `_record_explicit_goal_targets(intent)` (brain.py:1162-1166), called once
  at intent creation/replace (brain.py:799), records each ID found in the
  statement text with `reason="named_in_goal"`.
- Separately, every successful `submit_idea` / `plan_queued` /
  `queue_gate_repair` action executed under an active goal auto-records its
  own result as a new goal target with `reason=f"created_by_{action}"`
  (brain.py:3648-3658) — i.e. every gate-repair Idea the Brain itself queued
  over this intent's lifetime silently became a "goal target" too.
- `_goal_target_nodes(intent)` (brain.py:1168-1192) iterates
  `operator_brain.goal_target_added` events **newest-first** (the default
  order of `Graph.nodes_of_type`), mixing `named_in_goal` and `created_by_*`
  events with no priority, then appends statement-regex-matched IDs as a
  fallback (a no-op here since they're already in the event stream, just
  older). Because `named_in_goal` events are recorded once, at creation, they
  are the *oldest* events for this goal_id — any of the 18+ later
  `created_by_queue_gate_repair` events outrank them in the newest-first scan.
- `_assignment_targets(intent)` (brain.py:1286-1297) truncates to
  `_goal_target_nodes(intent)[:20]`. Once ≥20 auto-bound targets accumulate,
  they alone fill the cap and evict the owner-named IDs entirely.
- `_goal_scope` (brain.py:1210-1246), the *other* consumer of
  `_goal_target_nodes`, folds results into sets with no cap — it is not
  starved, so this is specifically a truncation/display defect in
  `_assignment_targets`'s one capped call site, not a deeper authorization
  bug. Fixing ordering in `_goal_target_nodes` is sufficient.

## Fix

**File: `agentos/brain.py`, function `_goal_target_nodes` (lines 1168-1192).**

Rewrite to bucket goal-target-added events by `reason` before deduping, so
explicitly-named targets always win a slot and auto-bound targets only fill
what's left (newest-first, same as today):

```python
def _goal_target_nodes(self, intent) -> list:
    if intent is None:
        return []
    statement_ids = [
        value.upper() for value in dict.fromkeys(
            _GRAPH_ID_RE.findall(str(intent.payload.get("statement") or "")))
    ]
    named_event_ids, auto_event_ids = [], []
    for event in self.graph.nodes_of_type("Event", limit=100000):  # newest-first
        if not (event.payload.get("kind") == "operator_brain.goal_target_added"
                and event.payload.get("goal_id") == intent.id
                and event.payload.get("brain_epoch") == BRAIN_EPOCH
                and event.payload.get("agent_role") == "operator"
                and event.provenance.get("creator") == self.operator_actor
                and self._same_repository(event.payload.get("repo_root"))):
            continue
        target_id = str(event.payload.get("target_id") or "")
        bucket = named_event_ids if event.payload.get("reason") == "named_in_goal" \
            else auto_event_ids
        bucket.append(target_id)

    # Explicit targets (statement-named now, or ever recorded
    # reason="named_in_goal" -- covers pre-epoch-2 assignments) always win a
    # slot. Auto-bound created_by_* targets only fill what's left, newest
    # first, so accumulated side effects can never evict what the owner
    # actually named.
    explicit_ids = list(dict.fromkeys(statement_ids + named_event_ids))
    auto_ids = [tid for tid in dict.fromkeys(auto_event_ids)
                if tid not in explicit_ids]

    targets = []
    for node_id in explicit_ids + auto_ids:
        node = self.graph.get(node_id)
        if (node is not None and node.type in {"Idea", "Conversation", "Mission"}
                and self._node_in_repository(node)):
            targets.append(node)
    return targets
```

No change needed to `_assignment_targets` (keep `[:20]` as-is — with explicit
IDs sorted first, the cap only ever trims auto-bound targets now) or to
`_goal_scope` (order/cap-insensitive, confirmed only two call sites of
`_goal_target_nodes` exist).

Known residual edge case, not being fixed here: if an owner ever names more
than 20 IDs directly in one statement, `explicit_ids` itself would still be
truncated by the `[:20]` cap. Out of scope for this fix; flag only.

## Regression test

**File: `tests/test_brain.py`**, add near the existing related tests
`test_standing_intent_projects_its_fail_closed_target_scope` (line 431) and
`test_untrusted_goal_target_event_cannot_expand_assignment` (line 2629),
reusing the same `BrainTest` fixtures (`self.graph.put_node`, `self.repo`,
`OperatorBrain`, `BRAIN_EPOCH`):

```python
def test_named_goal_targets_survive_auto_bound_truncation(self):
    named_ideas = [
        self.graph.put_node(
            "Idea", {"text": f"WP {i}", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        for i in range(4)
    ]
    brain = OperatorBrain(self.service()[0], self.repo)
    goal = brain.nudge("Work on " + " ".join(idea.id for idea in named_ideas))

    # 21 auto-bound targets recorded *after* the goal's named_in_goal
    # events, each for a distinct Idea -- mirrors 21 queue_gate_repair
    # actions accumulating over the goal's lifetime.
    for i in range(21):
        decoy = self.graph.put_node(
            "Idea", {"text": f"Gate repair {i}", "status": "queued",
                     "repository_root": str(self.repo.resolve())},
            {"creator": "test"})
        self.graph.put_node("Event", {
            "kind": "operator_brain.goal_target_added",
            "brain_epoch": BRAIN_EPOCH, "agent_role": "operator",
            "repo_root": str(self.repo.resolve()), "goal_id": goal["id"],
            "target_id": decoy.id, "target_type": "Idea",
            "reason": "created_by_queue_gate_repair",
        }, {"creator": "operator-brain"})

    scope = brain.standing_intent()["scope"]

    self.assertLessEqual(scope["target_count"], 20)
    target_ids = {row["id"] for row in scope["targets"]}
    for idea in named_ideas:
        self.assertIn(idea.id, target_ids)
```

Pre-fix this fails (0 of 4 named ideas present — 21 newer decoys alone fill
the cap). Post-fix it passes with `target_count == 20` (4 named + 16
most-recent decoys).

## Verification

1. Run `python3 -m unittest tests.test_brain` (hermetic, targeted lane —
   touches only `agentos/brain.py`) and confirm the new test fails before the
   fix and passes after, and that the two neighboring existing tests
   (`test_standing_intent_projects_its_fail_closed_target_scope`,
   `test_untrusted_goal_target_event_cannot_expand_assignment`) still pass
   unchanged.
2. Separately, **after** this fix is deployed to `main`: confirm the
   already-wedged live standing intent `01M0AGYTBK68HTB9PSZTYT4Q81` clears on
   its own. `_goal_target_nodes` re-derives from stored events + current
   statement text on every call (not a cached snapshot), so it should
   self-resolve on the next `sense()`/`standing_intent()` call with no data
   migration — but this must be confirmed against the live graph
   (`brain.standing_intent()["scope"]["targets"]` should include the 4 WP
   Idea IDs), not assumed.
