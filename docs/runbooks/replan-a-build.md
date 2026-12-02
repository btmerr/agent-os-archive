---
title: Ask a Build's planner to re-plan
when: a Build failed for a reason its own spec cannot fix by retrying, such as a fixed main test or a missing writable path
last_proven: 2026-11-07
---

# Ask a Build's planner to re-plan

A reply on the Build's planning conversation produces a new spec that replaces
the old Build. Two replies on one conversation collide, so check first.

## Steps

1. Read the Build: `GET /api/agent/v1/missions/<id>`. Note `conversation_id`,
   `blocked_reason` and `recovery_hint`. A plain retry is refused after the
   executor reported unfinished work.
2. Check nothing else is replying: no queued or running job in
   `GET /api/agent/v1/jobs` names that conversation, the Build has no
   `delivery.gate_corrective_requested` event without a successor, and the
   Brain thread shows no reply to it in the last minutes.
3. Send one reply: `POST /api/agent/v1/conversations/<conversation_id>/reply`
   with `{"message": ...}`. Say what failed, why the candidate is not at fault
   if so, the fix that is now on main with its commit, and exactly what to
   change. End with "Keep every other success criterion, path, check and
   limit; add no new criterion." A spec over five behavioral criteria or six
   work paths is refused.

## Verify

- The reply job finishes with a `mission_id` result, and the old Build shows
  `superseded_by` that id.
- The new Build is approved and runs; re-check it at its next state.
