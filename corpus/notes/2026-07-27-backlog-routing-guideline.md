# Backlog model routing — guideline (owner-approved 2026-07-27)

Owner framing: the current backlog drain is a deliberate test of Agent OS
as a multi-model, multi-host (jammy + jamburgr), parallel harness —
getting real work merged **without defaulting to the most expensive
frontier model**. This note records how each job class was assigned a
model and why, so future routing changes argue with the reasoning, not
just the table. The enforceable defaults live in
`agentos/routing_policy.json` (v2); precedence remains owner directive >
engine-health gate > routing ledger (>=5 merged missions per cell) >
policy.

## The decision procedure, in priority order

1. **Invariants and owner rulings are absolute.** grok and kimi never
   review; reviews are independent-engine first; claude is subscription
   CLI only (never API billing); execution uses frontier agentic models
   only — the sonnet/haiku/deepseek tier does docs, review auditions, and
   classification, never agentic coding.
2. **Spend prepaid windows before metered dollars, and cheap windows
   before scarce ones.** kimi (k3) and grok (4.5) are the cheapest
   healthy capacity — they take every job at or below their capability
   floor. The claude window is one shared weekly pool where model choice
   is the cost lever: a Haiku turn costs roughly a tenth of a Fable turn.
   Metered OpenCode is for the bulk floor (deepseek-v4-flash docs sweeps)
   and for models unreachable through any subscription.
3. **Match the capability floor to the blast radius, not the prestige of
   the task.** Enforcement-layer paths (service/transitions/workflow/
   invariants/graph — the AR-9 surface), novel security design, and
   cross-surface product coherence need claude-opus-5-or-better
   execution. Everything else runs cheap *because* the harness catches
   failures: the canonical gate, Seatbelt containment, and independent
   review are the quality backstop, and that safety net is precisely what
   makes cheap execution rational.
4. **Never cheap out on the backstop itself.** Review of high-risk work
   stays at claude-opus-5 / gpt-5.6; first-pass review effort medium,
   repeat review high (existing policy). A cheap executor plus a strong
   reviewer beats the reverse — a review miss is the one failure the
   harness cannot catch downstream.
5. **claude-fable-5 is a planning-scarce resource.** Its highest leverage
   per token is at plan time: one Oracle plan shapes an entire mission's
   spend across execution, fix runs, and review. Fable concentrates in
   Oracle planning for P0/enforcement missions, the Brain's conversation
   voice, and the `hardest-design` execution class. Everything else
   gets opus-5 or below.
6. **Evidence beats the table.** Routing-ledger cells with >=5 merged
   missions override policy automatically; the scoreboard's
   cost-per-merged-PR per class/engine cell is the scorecard for the
   whole experiment. Owner directives always win over both.
7. **Effort is a dial, not a default.** high/xhigh only for
   enforcement-path execution and repeat reviews; medium for standard
   code; low for bounded fixes and docs.

## Standing consequences

- `brain.monitor_model` runs `claude-haiku-4-5` (the 45-second monitor
  ticks were the dominant quota burn); `brain.conversation_model` stays
  on fable-5 so the Brain keeps its voice.
- Remote execution on jamburgr is provisioned for kimi and grok first
  (`hosts.json`), and routine remote missions wait for the fail-closed
  remote containment P0 (`01KY837WE37EXQQ96YQJ4AJX4P`) — the multi-host
  half of the test proves itself on that mission's own verification.
- Deepseek- and codex-assigned work falls back to kimi k3 while the
  OpenCode key rotation and codex credit reset are pending, recorded as
  `auto_fallback`, never silently.

## What would change this guideline

A ledger cell showing a cheap engine's merged-rate collapsing on a class
(promote the class one tier); the claude weekly window recovering
headroom (relax rule 2's ordering); codex credits returning (service-core
reverts to its policy default); or an owner directive. Each change lands
as a policy version bump plus a note here — the table is never edited
silently.
