---
title: Pause the Brain and the drain, and resume
when: Brian asks to stop new work, or the operator needs a quiet period to repair Agent OS
last_proven: 2026-11-07
---

# Pause the Brain and the drain, and resume

Pausing stops new planning, approvals and replies by the Brain. Builds that are
already running or approved finish, and their merges continue. Never stop a
running Build to get quiet; let it finish or ask Brian.

## Steps

1. Record the current values so the resume restores them exactly. Read
   `brain.enabled` and `engine.slots` on the Settings page, or in
   `/data/agentos/policy.json` on the core (under `values`).
2. Turn the Brain off:
   `POST /api/agent/v1/policy/brain.enabled` with body `{"value": false}` and the
   agent token from `~/.local/state/agent-os-v1/agent-token`.
3. Leave `engine.slots` alone. Changes to authorizing policy can invalidate open
   approvals and be refused with `policy.voids_open_cards`; this does not apply
   to every key. `brain.enabled` is non-authorizing. Pausing the Brain does not
   prevent dispatch of existing approved work or approvals by another actor.
4. Write the pause, its reason and the values to restore in the active plan
   under `corpus/plans/`.
5. Restore the recorded `brain.enabled` value to the same route. Send
   `{"value": true}` only if it was enabled before this pause. Do not overwrite
   unrelated policy changes made by another operator.

## Verify

- The Brain thread shows no new actions after the pause time.
- `python3 tools/operator.py core-sql "select state, count(*) from agentos.missions group by state"`
  shows the remaining work; these aggregate counts alone do not attribute
  approvals to the Brain. Check the Brain's action history for that claim.
- If the prior enabled state was restored, the Brain records an action within
  a few minutes. Otherwise it remains disabled.
