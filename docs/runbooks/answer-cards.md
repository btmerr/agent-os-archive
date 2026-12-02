---
title: Answer or clear cards with the agent token
when: cards block the Brain's approvals, a merge waits on "Reviewed change is still open", or a spec waits for approval
last_proven: 2026-11-07
---

# Answer or clear cards with the agent token

Cards are decisions. Some only Brian may answer; the agent token answers the
rest. Read each card's options and effects before answering.

## Steps

1. List open cards: `GET /api/agent/v1/decisions`. Each has `kind`, `options`,
   `option_effects`, `why_now` and `mission_id`.
2. "Deploy gate red" and infra watchdog cards block every Brain approval. When
   the cause is fixed or proven a flake, answer `acknowledge`:
   `POST /api/agent/v1/decisions/<id>/answer` with `{"choice": "acknowledge"}`.
3. A `delivery_recovery` card ("Reviewed change is still open") after a
   restart or a fix on main: answer `resume` for one merge attempt at the exact
   reviewed head. If `why_now` says Agent OS already re-armed the merge, leave
   it.
4. A spec approval card: check the spec has no blocking preflight finding and
   fits its owner rulings, then
   `POST /api/agent/v1/missions/<id>/approve` with `digest` and `base_commit`.
5. Owner cards (the Brain asking Brian, such as "Allow Operator Brain to retry
   run?") cannot be answered with the agent token. Tell Brian what to choose and
   why.

## Verify

- `GET /api/agent/v1/decisions` no longer lists the card.
- The Build it held moves to its next state.
