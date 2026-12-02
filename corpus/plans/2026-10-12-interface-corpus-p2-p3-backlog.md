# Interface-corpus backlog: P2 and P3 tasks (2026-10-12)

Source review: `corpus/notes/2026-10-12-agentic-interface-corpus-review.md`
(the agentic-interface corpus, 134 items, read 2026-10-12). P0 and P1 were
queued as worker missions on 2026-10-12. This file holds P2 and P3 as
ready-to-queue tasks for later; each can become a graph Idea as written.
Sizes are estimates for one worker in its own worktree.

## P2: surfaces and attention (small each)

### P2-8 OSC 7501 program status from the TUI and CLIs (half a day)

Research: "A Terminal Protocol for Program Status (OSC 7501)" (Hashimoto,
2026-10-09); Claude Code emits it since 2026-10-08.
Outcome: `agentos/tui.py`, `tools/tui.sh` and the long-running `agentos`
commands (serve, worker, watch loops) emit OSC 7501 state changes: `idle`,
`working`, `blocked` with kind `permission` | `question` | `auth`, `done`,
`error`, with the mission id as `id`, the mission title as `title`, and a
short `message`; `done`/`error` persist after exit, `working`/`blocked` do
not. Guard behind a terminal capability check and an env opt-out.
Writable: `agentos/tui.py`, `tools/tui.sh`, one small helper module,
tests. Proof: unit tests on the emitted sequences per state; a manual
check in Ghostty or another supporting terminal (screenshot).
Criteria: a blocked mission shows "waiting on you" on the tab without any
other UI change; no sequence is emitted when the terminal does not opt in.

### P2-9 Cost per mission on the Missions page (half a day, after the zero-touch scoreboard)

Research: JetBrains Air (per-session cost), ParallelPilot (tracking effort
drops when the dashboard carries it).
Outcome: each Missions row and the mission detail show Fly Machine minutes,
estimated dollars (the scoreboard's price table and "estimate" label),
engine tokens (from run usage), and wall time per stage. Reuse the
scoreboard's accounting; no second computation.
Writable: `agentos/web` Missions read model and template, the usage reader,
tests; iOS parity note if the read model is shared.
Criteria: numbers match the scoreboard for the same mission; missing usage
shows "n/a", never zero.

### P2-10 Withdrawal verbs on a surface (one day)

Research: "Emerging Agency-Aware Interface Patterns" (withdrawal: stop,
revoke, rollback, off-switch, is thin in most harnesses); "Designing
Oversight UI" (reversibility visible).
Outcome: three verbs on the Missions/Brain pages and the agent API, each
writing an Event with what it did and what it invalidated:
- revoke grant: `merge_grant` revocation through the API with the list of
  cards it invalidates (today a file edit);
- revert merged mission: a reverse PR of the mission's merge commit through
  the normal gate and the same grant rules (no admin merge);
- stop engine: park a Fly worker app (Machine stop + a hosts.json hold) with
  a reason; resume is a separate verb.
Writable: `agentos/service.py` (or a small `agentos/withdrawal.py`),
`agentos/web`, `docs/AGENT_API.md`, tests.
Criteria: each verb refuses without the owner principal; each leaves an
Event; revert runs through the gate; stop engine never touches credentials.

### P2-11 Line-anchored plan replies (half a day)

Research: Command Code plan mode (line-anchored review with sidecar
comments), plan-review-hub (structured verdict per plan).
Outcome: a planning `reply` may target a criterion id, a writable path, or
a verification command index; the planner's correction preserves every
other field (the per-field comparison in `agentos/planning_consistency.py`
already exists) and the Oracle sees the anchored comment with its target.
The spec card shows per-field reply affordances; the iOS card shows the
same anchors.
Writable: `agentos/planning_amendments.py`, `agentos/oracle/planner.py`
(prompt assembly), the card renderer, `docs/AGENT_API.md`, tests.
Criteria: an anchored reply changes only the targeted field in the
revised spec unless readiness requires more; unanchored replies behave as
today.

## P3: autonomy as a learned object (after a month of data)

### P3-12 The autonomy envelope as an inspectable control (two days)

Research: Hedwig (check-in policy learned from approve/deny/edit traces;
policy- vs agent-initiated check-ins separated), "Let the Agent Do It?"
(repeated approvals are not stable preferences; separate allowed from
intended), approval-queue demotion ladder.
Outcome: an "Envelope" page: per card class, which grant answers it (or
none), the approve/deny/edit/escalate history over 7 and 30 days, the
median time-to-answer, and a proposed change (tighten or loosen) with the
evidence rows; a proposal becomes a standing rule only through an owner
ruling recorded as a Decision. The Brain's "remove needless cards" work
reads the same table.
Writable: `agentos/brain_trust.py` (read side), a small
`agentos/envelope_report.py`, `agentos/web`, tests.
Criteria: every grant-answered card class appears; no proposal changes a
grant by itself; the page states the data window.

### P3-13 Harness changes as predictions (one day, after the zero-touch scoreboard)

Research: "Agentic Harness Engineering" (falsifiable change manifests;
tools/middleware/memory carry the gain, not prompts).
Outcome: a mission whose writable paths touch the harness (guarded paths)
may declare `predicted_effect`: a scoreboard metric (merge rate, zero-touch
rate, idea-to-live p50, reds caught, cost per merge), a direction, and a
window (N missions or days). After the window, the scoreboard records
whether the metric moved as predicted on the mission's node and the Brain
page lists confirmed, refuted, and unmeasured predictions.
Writable: `agentos/mission.py` (schema, optional field),
`agentos/scoreboard_report.py`, `agentos/web`, `docs/AGENT_API.md`, tests.
Criteria: a prediction never blocks delivery; refuted predictions are
visible for 30 days; the field is optional and validated.

### P3-14 Trace to reuse: spec templates from finished missions (one to two days)

Research: Trace2Flow (validation success 65% with a lifted workflow vs 30%
chat-only; reuse matched prompt adaptation), "The Work Behind Delegation"
(Update Assets as the learn loop).
Outcome: a merged mission's run stream and spec become a reusable template
(criteria shapes, verification commands that proved them, writable-path
pattern, the engine and effort that worked, the time it took); the planner
offers the best-matching template for a new idea (by repository, paths and
words) as context, never as a forced structure; templates live in the
graph as nodes with provenance to the source mission.
Writable: `agentos/oracle/planner.py` (context assembly), a small
`agentos/spec_templates.py`, the corpus writer, tests.
Criteria: a template is only offered when its source mission merged; the
planner prompt shows at most one template; the Oracle may ignore it.

## Not recommended now

Canvases and tiled panes; A2UI/GenUI; replacing engine CLIs with ACP
(revisit when the Claude and Codex ACP adapters are stable, because it
would unify the three adapters and the Mac/Fly transports).
