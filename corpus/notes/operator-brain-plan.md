# Operator Brain — plan

**Status:** Retired implementation plan; phases 1a and 1b delivered 2026-07-20
(`agentos.brain.OperatorBrain`) plus resident hosting behind `AGENTOS_BRAIN=on`
with the `/brain` conversation surface. Live acceptance run recorded in
[`operator-brain-proof.md`](operator-brain-proof.md) (typed owner intent →
recovered a real stuck mission, no Claude Code session in the loop). Owner
direction is **UNHELD**. The Phase 2 board-sensing and action-binding substrate
was delivered 2026-08-08 (agentos/brain.py:601 sense, agentos/brain.py:981 _bind_sensed_mission, agentos/brain.py:1315 _dispatch_board_proposal; proofs tests/test_brain.py:1): one wake observes the bounded repository board, one
turn chooses one action per attention-worthy mission, and mission-version
claims prevent duplicate effects. Graduated autonomy and attention-surface work
remain pending; this does not complete Phase 2. Design mode still follows the
operator brain; strategy context in
`corpus/research/2026-07-competitive-strategy.md`.

Current Brain behavior lives in code, tests, policy, and graph Ideas. The
remaining-phase prose below is historical and cannot authorize work.

## Context
Agent OS today is powerful "hands": a crew of CLI coding agents (codex/claude/grok)
run in sandboxed worktrees, with digest-bound approval, cross-provider review, an
append-only provenance graph, agent API + MCP, and cockpit/iOS surfaces. But the
"head" — deciding what to do, dispatching the crew, watching, approving/escalating,
recovering, and conversing about intent — has been an external human operator in a
Claude Code session. To become a product (the "friendly + powerful" wedge), that
operator intelligence must move INSIDE Agent OS: a native, conversational,
mostly-autonomous **operator brain** the human directs, so Agent OS runs itself with
no external LLM chat window. Build the operator brain FIRST; design mode comes later
and will be driven BY the brain. Provenance proves the handoff ("Agent OS ran itself,
with less human-in-a-terminal each step").

## The shape (mental model)
An always-on **sense → think → act → report** loop with a conversational front. The
human flips from *operator* (must drive the harness) → *director* (states intent,
answers the few escalations).
- **Sense** — subscribe to graph/mission/event state (running, finished, failed, needs-you).
- **Think** — LLM reasoning: given state + standing goals + latest intent, pick the next action.
- **Act** — call the EXISTING seams (Oracle to spec a mission; agent API/MCP to submit/approve/retry/deploy).
- **Report** — conversation + push; surface what happened and the few things that need the human.

Design decisions (adopted; revisit before build):
1. **Graduated autonomy.** Brain always has a next intended action; a per-action-type /
   per-repo trust level decides do-and-report vs ask-first. Conservative first, earns rope.
   Escalations kept few + legible (batched, ranked, plain-language) to avoid rubber-stamp fatigue.
2. **Always-on, event-driven.** Persistent operator process (not request/response), waking on
   graph/mission events — NOT constant LLM polling (cost control). Graph = durable memory.
3. **Conversation lives inside Agent OS.** A "talk to Agent OS" thread in the cockpit + the iOS
   app; push is the async tap-on-the-shoulder. Situation-room and conversation are two views of one thing.

## Reuse, don't rebuild (verify exact seams at build kickoff)
- **Oracle** `agentos/oracle/planner.py` already runs a planning *conversation* (turns/replies,
  structured mission proposal). Brain SITS ABOVE it and uses it as the "spec a mission" tool;
  its turn/conversation machinery is likely reusable for the brain's own loop.
- **Hands exist:** agent API (`/api/agent/v1`, `agentos/server.py`) + MCP tools (`agentos/mcp.py`)
  already expose submit/queue/plan idea, answer decision, run/cancel/retry mission, query graph, doctor.
- **Memory:** append-only graph (`agentos/graph.py`) + Memory nodes = the brain's durable state;
  standing goals/preferences stored as Memory.
- **Attention/push:** existing decision/state push seam (`agentos/attention.py`, ntfy→APNs) is how the brain taps the human.
- **Gap to build:** the always-on loop, event/sense subscription, the operator reasoning (decide-next-action),
  the trust/autonomy policy, and the conversation thread surface. NO autonomous driver exists today — the
  operator loop is entirely human (the `agentos-babysit` skill).

## Delivered Phase 1a boundary

Phase 1a is a hermetic, caller-driven sense → think → act → report loop for one
repository-scoped standing intent. It persists intent as superseding Memory,
senses missions/open decisions/optional planning jobs, makes one structured
Oracle transport turn, applies the nine-action Phase 1a vocabulary, and records
reasoning, authorization, action, and report Events. Approval and decision
answers always require an immutable, plain-language human authorization; all
authorized work is bound and replay-safe across reconstructed brain instances.

There is intentionally no daemon, background thread, event bus, API/MCP route,
or UI in Phase 1a. Polling exists only in the bounded callable runner. Always-on
hosting and conversation surfaces remain separate Phase 1b/later work.

## Phased build
- **Phase 0 — grounding (build kickoff, read-only).** Confirm exact seams in planner.py, service.py,
  server.py, mcp.py, graph.py, attention.py before writing code.
- **Phase 1a — callable narrow loop (delivered).** Brain owns ONE intent end-to-end: stated intent →
  (Oracle) plan a mission → submit → watch → escalate the approval to the human in plain language →
  on approve, run → report. Human confirms each consequential step (ask-first for everything).
  Build: a minimal callable operator loop + conversational-intent entry point + a trust check.
  **Milestone: the brain drives a mission end-to-end with NO Claude Code session in the loop** — the graph records the handoff.
- **Phase 1b — hosting (delivered 2026-07-20).** Resident loop inside serve,
  gated behind `AGENTOS_BRAIN=on` (`agentos/server.py` BrainDriver): quiet
  ticks cost one sense() read, model turns happen only on owner message or a
  changed world digest. Conversation surface at `/brain`
  (`agentos/web/brain.html`) over `GET /api/v1/brain/status`,
  `GET /api/v1/brain/thread` (projection: `agentos/brain.py thread_view`),
  and CSRF-protected `POST /api/v1/brain/message`. The Phase 1a callable
  contract is unchanged; tests in `tests/test_brain_server.py`.
- **Phase 2 — widen (substrate delivered: agentos/brain.py:601 sense, agentos/brain.py:1315 _dispatch_board_proposal, proofs tests/test_brain.py:1; policy/surfaces pending).** Delivered:
  repository-wide active-mission sensing, stable board digests, one bounded
  batched reasoning turn, explicit `gate_spec` / `retry_pipeline` / `land`
  dispatch through existing authority seams, independent per-mission outcomes,
  and exact mission-version effect claims. Pending: broader recovery/re-spec
  strategy, graduated autonomy (earn auto-approve on low-risk classes), and
  "what needs you" batching + legible decision cards. Approval, recovery,
  Decision answers, and landing remain ask-first at every current tier.
- **Phase 3 — always-on + surfaces.** Persistent event-driven process; the conversation thread in the
  cockpit + iOS app; push tap-through into the conversation; standing-goals memory.
- **Phase 4 — design mode (later, separate plan).** Built and driven BY the brain: design missions
  producing visual assets; brain runs the parallel-directions exploration; resolves the design/verification
  clash (design missions have no tests — acceptance is a human looking at rendered boards).

## Risks / open decisions
- **Cost of an always-on LLM brain** — must be event-driven + cheap idle; pick the brain's model (Claude
  default, configurable) + a wake/throttle policy.
- **Autonomy safety** — the graduated-trust policy IS the safety mechanism; start ask-first-for-everything,
  widen only on demonstrated reliability (mirrors the documented approval-fatigue failure).
- **Node taxonomy is hard-capped** (`AGENTS.md` invariant) — check whether the conversation thread + brain
  decisions need a new node type or reuse existing ones (precedent: `corpus/notes/memory-artifact.md`).

## Verification / proof
- Phase 1 success = a scripted end-to-end run where the brain (no human operator, no Claude Code) takes an
  intent and drives a mission to a human-approved merge, with the full chain visible in the graph.
- The **provenance graph is the proof artifact**: reads "operator-brain decided → Oracle planned → crew ran →
  human approved → merged," with human-in-terminal decreasing across phases.
- Suite stays green; the operator loop gets hermetic tests with mock transports (mirror `tests/test_service_loop.py`).
