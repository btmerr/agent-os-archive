# Review: the agentic-interface corpus against Agent OS (2026-10-12)

Source: https://github.com/btmerr/agentic-interface-corpus at 75f6728 (134 items,
24 weekday briefs, 2026-09-07 to 2026-10-12). Read in full; items are cited by
title. Agent OS facts checked in the tree at c61c4df6+ on 2026-10-12.

## What the corpus says, in six lines

1. The approve click is not a boundary. Bind the decision to the exact
   action, revalidate at use time, fail closed on mismatch, never let an LLM
   mint a terminal allow (ADR 0030; Approval Laundering; Loopjacking; Claude
   Code approval-integrity fixes; hooks fail closed).
2. The plan is the approval surface, and the gate is a regime change the
   model cannot exit alone (Grida Plan Mode; go-steer plan-first; AgentScope;
   Command Code line-anchored plan review; "plan mode is prompt engineering").
3. Review is the bottleneck, so make it a ledger with checked evidence at
   the decision point; unchecked risk badges and flag-only alerts get clicked
   through (Groundability; Coding with "Enemy"; Trust-Calibrated Code Review;
   diffthing; ARCTIC; Codex Auto-review; OCL: recovery is part of the gate).
4. Supervision lives off the transcript: run queue, approval queue, trace,
   evidence, recovery; attention as infrastructure; phone-reachable gates
   (Supervision Surfaces; Control Surfaces; OSC 7501; ACP notices; Agentic
   Control Plane; Claude Code mobile; Cursor remote control).
5. Monitors fail silently and plans do not certify runtime state; developers
   do not watch continuously, they satisfice (Assuring AI-Written Software;
   Comparing Oversight Strategies; Human oversight in practice; ParallelPilot).
6. Autonomy should be an inspectable, learned, tightening-or-loosening
   control; harness changes should be falsifiable predictions (Hedwig; Let the
   Agent Do It?; AHE; Zoro active rules; Trace2Flow).

## Where Agent OS already stands

Strong, often ahead of the corpus: digest-bound specs and immutable
candidates; writable-path and sandbox enforcement below the model
(Seatbelt/bwrap, network off, protected paths); approval observations bound
to repository inputs and base commit with a fresh recheck under the publish
lock (planning amendments, merge grants); independent reviewer plus overseer
criteria confirmation; evidence-only blocking findings; drift gates; the
verification check cell; attention cards with push to the phone; the
"already answered" guard on cards; the fence and the writer handover;
zero-touch merge with re-arm; a scoreboard. The corpus' "approval ledger"
and "plan as contract" are largely what Agent OS is.

Gaps the corpus makes visible (verified by reading the tree):

- No approval expiry or use-time policy-version check on cards; an answered
  card stays valid however late it is consumed (ADR 0030: expiry, chain
  version, revalidate before execution).
- The Brain answers cards under standing grants. That is an LLM minting
  allow, bounded by grant scope and envelopes. The corpus' Delegation and
  Semantic laundering classes apply exactly here; nothing today audits a
  grant answer against the laundering classes.
- No typed mid-run verbs: cancel exists; pause, steer, inject, and
  "reject this action, not the approach" do not (Interrupts; Steering a
  Running Agent; Let the Agent Do It?). By design today, but worth naming.
- Withdrawal is thin: grant revocation exists (`merge_grant.py`), but there
  is no revert of a merged mission as a verb, no off-switch per engine, and
  revocation is not on a surface (Agency-Aware Interface Patterns: most
  harnesses are thin on withdrawal and evidence grounding).
- Review packets show findings, not drift: nothing computes intent-vs-output
  drift or a spotlight of where to look (ARCTIC; Trust-Calibrated Review).
- Monitor audit: the tripwire and watchdog were "structurally blind to product
  death" once (2026-08), and today the nightly gate is new; the four-question
  audit (observes the real outcome, proof it ran, missing results visible,
  authority bounded) is not applied to each monitor.
- No terminal status protocol: the TUI and CLIs do not emit OSC 7501, so a
  terminal cannot show "waiting on you" for an Agent OS session.
- Per-mission cost is not on the Missions page (JetBrains Air shows cost per
  session; ParallelPilot: tracking effort drops when the dashboard carries it).
- Repeated approvals become standing grants by owner ruling, not by evidence;
  the envelope is not an inspectable learned object (Hedwig).
- Harness changes do not state a predicted effect that the scoreboard then
  checks (AHE: change manifests as falsifiable predictions).

## Proposed improvements, ranked

P0, correctness of the authorization boundary (small, high value):

1. Approval ledger hardening (ADR 0030 checklist). Give every Decision card
   an expiry and a policy version; at consumption, revalidate digest, expiry,
   policy version, and that the answer's principal is still authorized; fail
   closed. Record the consumed answer once. Touch: `agentos/attention.py`,
   `brain_delegation.py`, `delivery_request.py`, the card schema. One mission,
   under six files.
2. Laundering audit as a test lane. Write the six classes (Scope, Argument,
   Temporal, Tool, Delegation, Semantic) as scenario tests against Agent OS's
   dispatch: spec digest vs executed writable paths (Scope), verification
   command argv vs executed (Argument), base movement between approval and
   merge (Temporal: now covered by re-arm plus gate; prove it), Brain grant
   answers outside goal scope (Delegation), and a merge whose PR body differs
   from the reviewed candidate (Semantic). Keep it as a permanent lane.
3. Gate unavailability fails closed, everywhere. Inventory every gate
   component that can be unavailable (review scorer, classifier ladder, hook
   or proof runner, Mac gate host, Fly offload) and assert each one blocks
   rather than passes when missing (hooks `onFailure: block`; the 2026-10-11
   "scorer unavailable" incident).

P1, review and monitor quality (medium):

4. Checked evidence first in review packets. Mark each finding and each
   success criterion as checked (execution evidence: a test that fails on
   base and passes on the candidate, a proof file) or unchecked; the reviewer
   and the owner card show checked failures first and demote unchecked
   badges (Groundability). The overseer already binds criteria; expose the
   distinction.
5. Monitor hits as approvable fixes. When the overseer or watchdog blocks,
   attach a proposed remedy (a corrective spec draft or a recovery mission)
   so the card offers approve-fix, not just acknowledge (Coding with "Enemy";
   OCL: approve/revise/block/escalate). Agent OS has recovery missions; wire
   the card to them.
6. Four-question monitor audit. For each tripwire, watchdog check, nightly
   gate, and scoreboard row, record: what real outcome it observes, proof it
   ran (last run stamp on the surface), whether missing results are visible
   as failures, and what authority it has. Put the table in the Brain page.
7. Drift beside the diff. Compute intent-vs-output drift for a candidate
   (spec outcome and criteria versus the diff and the run transcript) and a
   spotlight list of files by risk; show both on the draft-PR card and the
   Missions page (ARCTIC; diffthing's content-hash "viewed" state is already
   implied by immutable candidates).

P2, surfaces and attention (small each):

8. OSC 7501 from the TUI and CLIs: idle, working, blocked(kind=permission,
   question, auth), done, error, with the mission id and title. Terminals
   that support it show "waiting on you" for free.
9. Cost per mission on the Missions page: Fly minutes, estimated dollars,
   engine tokens, wall time, alongside the state (ties to the zero-touch
   scoreboard work in round three).
10. Withdrawal verbs on a surface: revoke grant, revert merged mission (a
    reverse PR through the normal gate), stop engine, with evidence of what
    each did. Today they are file edits or absent.
11. Plan review as line-anchored comments: let an owner reply attach to a
    criterion or a writable path, not only to the whole spec; the planner
    already replays corrections per field (Command Code; plan-review-hub).

P3, autonomy as a learned object (larger, after a month of data):

12. Envelope as an inspectable control: show which card classes the Brain
    answers under which grant, the approve/deny/edit history per class, and
    propose tightening or loosening with evidence; never promote a repeated
    approval to a standing rule without an owner ruling (Hedwig; Let the
    Agent Do It?).
13. Harness changes as predictions: a mission that changes the harness states
    the metric it expects to move (merge rate, idea-to-live time, reds caught)
    and the scoreboard reports whether it did (AHE).
14. Trace to reuse: lift a finished mission's run stream into a reusable
    procedure (a spec template) for the next similar idea (Trace2Flow); the
    corpus and planner routing history are the inputs.

Not recommended now: canvases and tiled panes (Agent OS's problem is
authorization and evidence, not pane geometry); A2UI/GenUI; replacing engine
CLIs with ACP (worth a later look when Zed-style ACP adapters for Claude and
Codex are stable, because it would unify the three adapters and the Mac/Fly
transports).

## Suggested first missions

- P0-1 approval ledger hardening; P0-2 laundering lane; P0-3 fail-closed
  inventory: three missions, each one deliverable, each under six files.
- P2-8 OSC 7501 and P2-9 cost per mission: two small missions the Brain can
  run unattended once the round-three scoreboard lands.
