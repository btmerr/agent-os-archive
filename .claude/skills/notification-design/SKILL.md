---
name: notification-design
description: Design guidance for Agent OS push, digest, attention payload, deep link, or interruption changes on the configured APNs channel and web attention surface. Referenced by ui-surface-parity; grounded in the 2026-08-06 notifications review and external doctrine (Apple HIG, Google SRE, PagerDuty).
---

# Agent OS — notification design

The product's job is to interrupt a human ONLY when a human is the unblock,
and to make that interruption decidable in one tap. Everything else is
inbox material. This skill encodes the rules; where a rule has no
mechanical gate yet, it is marked REVIEW OBLIGATION per AGENTS.md.

## Where truth lives

- Contract + channels + digests: `agentos/attention.py`
  (`build_notification_payload`, `CONTRACT_VERSION`,
  `LEGAL_NOTIFICATION_VERBS`, `Notifier`). The semantic payload
  (action / reason / consequence / recommendation / affected_goal) is the
  single server-side source; channels project it, never invent copy.
- Emission sites: `agentos/service.py` (`notifier.notify`,
  `notify_state`, `_notify_engine_unhealthy`, `_warn_once`).
- Cross-surface rules: `.claude/skills/ui-surface-parity/SKILL.md` —
  notification semantics are shared product semantics; payload, copy,
  actions, and consequence vocabulary move across web / iOS / push
  together.
- Historical program: the Attention v2 ideas tagged `attention-v2`
  (queued 2026-08-06) covered tiers, hold-down, deep links, safe actions,
  coalescing and budgets. Their original queued status is not current
  implementation evidence; inspect the existing code and tests before
  proposing another mechanism.

## Invariants (never relitigate)

- **Truthful cards:** a closed episode removes the CARD, never the state
  (27d44c8). Notifications never claim state the graph doesn't hold.
- **Single-attempt digests:** the pre-I/O `notification_digest_attempt`
  Receipt prevents replay after rejection, 429, ambiguity, interruption,
  or restart. New channels adopt the same discipline. ENFORCED
  (tests around `attention.py`).
- **No secrets in payloads:** no tokens, no full diffs, no PII in any
  push body (HIG rule; also an exfil surface — ntfy is a third party).
  REVIEW OBLIGATION.
- **No credentials through the channel:** a notification action must
  never embed a bearer token. One-tap actions use single-use, expiring,
  decision-bound nonces, safe verbs only (Resume-once / Keep-paused /
  Defer); approving consequential work requires an authenticated surface
  (owner constraint recorded on idea 01KZ7MBCZFYBCSCNRBAN8VNAAF).

## The three pipes

Every notification belongs to exactly one pipe, chosen by BLOCKAGE TRUTH
(what stops without a human), never by event type or enthusiasm:

| Tier | Meaning | Channel behavior |
|---|---|---|
| **BLOCKED** | Progress stops until a human acts: owner-blocking decision with no automated answerer, deploy gate red, worker heartbeat dead, sole-route engine unhealthy | Configured APNs push; no hold-down, subject to the existing budget. |
| **NEEDS-YOU** | A decision is open but work continues elsewhere; result ready for review; quota window opened | Configured APNs push after hold-down, subject to existing coalescing and budget rules |
| **FYI** | Terminal states (merged, finished), recoveries, routine progress | Digest/inbox only. Never heads-up. Recovery closes its episode silently. |

Apple's own ranking (iOS 18.4+/26 Priority + Summaries) demotes
undifferentiated volume; the OS is now an adversary of spam. Design to be
SELECTED, not to shout: correct interruption level, high relevance, short
actionable copy.

## The interrupt budget

SRE doctrine transfers directly (Google SRE Workbook: ≤~2 pages per
shift, ~1:1 alert:incident; PagerDuty: severity ≠ urgency, warnings never
auto-escalate):

- BLOCKED pages are a BUDGET (~2/day). A class that would exceed it is
  mis-tiered or needs coalescing, not louder delivery.
- Every new notification class states, in its spec: tier, expected
  frequency, coalescing key, and landing target. These remain design-review
  inputs. `agentos/attention.py` already implements a rolling decision-push
  budget and digest coalescing; inspect current telemetry before claiming a
  particular rate has been observed.
- One notification per work-unit phase transition that matters —
  fingerprint `(mission, phase-class)` is the design intent. The APNs channel
  already supplies thread and collapse identifiers (`agentos/apns.py`);
  those identifiers alone do not prove every delivered-notification update.

## The answer-race rule (kills approval floods)

Never fire a decision push at creation when an automation may answer it.
Decisions get a tier-dependent hold-down (BLOCKED 0s; NEEDS-YOU minutes),
and the notifier re-checks AT FIRE TIME that the decision is still open —
an answered decision never fires. Fastlane/babysit/brain answering within
the window is the system working, not a missed notification. Any new
decision-shaped class must state its hold-down. Scheduling and the fire-time
open-decision check are implemented in `agentos/attention.py`; the
answered-during-hold-down control is in `tests/test_attention.py`.

## Copy budgets

- **Push title:** verb + short object, ≤48 chars. "Approve · guard
  agent-config paths". Never a raw spec sentence, never truncated
  mid-word.
- **Push body:** ≤2 lines — one consequence phrase + one context fact.
  The full five-field semantic document renders on the IN-APP card, never
  the lock screen.
- **Consumer voice:** active, actor named, outcome first ("Checks passed
  on 3 files"), no ledger passive voice, no raw ULIDs/digests/repo slugs
  in push copy.
- **Digests name decisions FIRST** (highest-actionability class leads),
  then counts. "3 approvals waiting: X, Y, Z · 4 builds finished."
- Budgets belong in tests next to the projection (the `consumer_title`
  limit pattern). ENFORCE WHEN TOUCHED.

## Deep-link contract

- Every notification carries a typed target (decision/build/mission id +
  surface hint). Tapping lands on the EXACT thing that needs the person —
  the bar is GitHub Mobile's scroll-to-the-comment, not "opens the app".
- Consumer-class notifications land on consumer surfaces (Builds /
  needs-you / Blockers instrument). `/operator` is a legal target only
  for operator-class events. A decision push that lands anywhere but that
  decision's card is a defect.
- Stale target (already resolved): land on an "already resolved — here's
  what happened" state. Never a dead anchor, never a generic sheet.
- App routing changes exercise the cold-start / warm-start / foregrounded
  matrix and preserve the back stack. Actions are idempotent: acting on
  an answered decision returns current state.
- Existing contract tests cover parts of deep-link behavior. They do not by
  themselves prove every rendered lifecycle case; use the proportional
  changed-surface proof described by `ui-surface-parity`.

## Checklist for any notification change

1. Tier declared, justified by blockage truth? Pipe correct?
2. Expected frequency stated? Within the page budget if BLOCKED?
3. Coalescing key named? Episode updates instead of appending?
4. Hold-down stated for decision-shaped classes?
5. Title/body within budgets, consumer voice, no internals, no secrets?
6. Target typed, consumer surface, stale-target behavior defined?
7. Actions: safe verbs only, nonce-based, idempotent, no bearer in
   channel?
8. Parity: payload/copy/action changes moved across web + iOS + push
   together (ui-surface-parity)? Digest discipline preserved?
9. Recovery path closes the episode silently (quiet recovery)?

## External doctrine (verified 2026-08-06 research sweep)

Apple HIG interruption levels (`UNNotificationInterruptionLevel`;
Time-Sensitive = "needs the person within the hour", overuse is revoked)
and Live Activities (bounded start→end work; alert only on essential
transitions; never dual-fire push + Live Activity). Google SRE Workbook
(page budget, burn-rate alerting). PagerDuty severity-vs-urgency.
Grafana group_wait/group_interval as coalescing vocabulary. Product
precedents: GitHub Mobile (exact-context links, Working Hours), Linear
(urgency-grouped channels, schedules), Duo Push (lock-screen approve as
decision instrument — corpus: corpus/research/2026-07-release-research.md
§1, §5). Agent-product gap discourse: approval/completion push is the
open race (Cursor/Codex/Claude Code, 2026); Agent OS wins it by being
sparse, actionable, and exactly-landing — not by volume.
