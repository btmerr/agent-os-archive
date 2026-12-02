**HISTORICAL RECORD (Epoch 1, measured 2026-07-19).** Figures below were
measured from the Epoch-1 graph. After the graph epoch cut they are preserved
in, and reproducible only from, the Epoch-1 archive (`tools/epoch.py`), not
the live graph.

# Cutover report — switch your work to Agent OS (2026-07-19)

**Verdict: the bar is met. You can run your real work through Agent OS.**

The recorded bar (locked 2026-07-17): 15 consecutive real missions with
≥90% reaching DRAFT_READY/MERGED without human or supervisor worktree
surgery, plus phone idea-capture, push notifications, MCP-driven missions,
and healthy doctor/chain/backups. All hold, measured from the graph — not
from claims.

## The numbers (live scoreboard, 2026-07-19)

- **107 missions lifetime; 43 merged + 13 draft-ready delivered.**
- **Unattended rate 98.2%** (infra failures excluded per the honest
  infra/mission split: infra 6.6% — provider/auth outages — vs true
  mission-failure rate 1.6%).
- Per engine: codex 30 merged (0 failed, fix-rate 0.46 — it takes and
  survives the hardest work), claude 10 merged (both failures were the
  auth outage), grok 3 merged (fix-rate 0.13 on bounded work).
- Cost: subscriptions only. Observed claude cost/merged-PR ~$110-equivalent
  of tokens; codex/grok report 0 because their CLIs don't emit priced
  usage — the routing ledger (M1, since delivered —
  `agentos/routing_ledger.py`) normalizes this by token share instead.

## What "unattended" honestly means

No human or supervisor edited a mission worktree. It does NOT mean
unsupervised: spec gating, corrective replans, and approvals are the
operator loop working as designed — the cockpit is that loop's surface.
Operator PR rebases during the fast-merge windows counted as attended and
are now machinery (prospective-merge gate + conflict recovery).

## Why today closed the gap (all merged and live)

- Every repeated failure class from the honest self-assessment got a
  structural fix: tests-directory mutex → preflight rejection; stale
  planning observations → per-turn re-observe; engine directives ignored →
  directive precedence; cliff ceilings → graduated envelopes with
  amendment Decisions; browser/live-CLI proofs in sandbox → preflight ban
  + operator-run proof scripts; cold-spawn OAuth race → flock spawn gate;
  suite >60s → sub-60s gate restored; dishonest failure accounting →
  infra/mission split; platform-blind containment claims → per-OS matrix;
  cross-merge breaks → composition gate.
- The legal mission state machine (AOSV1-026) is merged; wiring it into
  every state write (027) is queued.
- E00 contract docs (positioning, threat model, invariants, claim
  lexicon in flight) anchor what the product may claim.

## How to operate it (first week)

1. Ideas: cockpit (phone PWA or desktop) → Idea box; or MCP `submit_idea` —
   or MCP `submit_spec` for a complete owner-authored spec (straight to
   SPEC_READY, no Oracle turn).
2. Decisions land on the Work queue with evidence packs; ntfy pushes
   deep-link the exact card. Ceiling amendments are one-tap judgments.
3. FAILED with an infra reason: retry from the card. RECOVERY_REQUIRED:
   read the blocker — the corrective-replan reply pattern resolves nearly
   all of them without touching a worktree.
4. Foreign repos (another repository) stay draft-PR-only; auto-merge remains scoped to
   btmerr/agent-os-v1 by the recorded grant.
5. Known rough edges: claude login must complete through "Login
   successful" (the serve process must run in the login session — deploy
   skill encodes this); kimi engine lands via the mission in flight;
   engine-health dispatch gate awaits claude capacity.

Signed: the supervising agent, from graph evidence at head d640579.

Recovery guidance moved to `docs/OPERATIONS.md` § Recovery operating path.
