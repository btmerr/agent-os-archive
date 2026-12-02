---
title: A Build sits in VERIFYING with no progress
when: the watchdog reports verification_overrun or stalled_build for a VERIFYING Build
last_proven: 2026-11-08
---

# A Build sits in VERIFYING with no progress

Verification is driven by a Driver advance on the core. A healthy Build records
its first verification Event within seconds of `verify_begin`. A Build with no
new Event for longer than its timeout has a dead advance.

## Steps

1. Read the Build: `GET /api/agent/v1/missions/<id>` with the agent token
   (`answer-cards.md`). List its `verification.*` events after the
   `verify_begin` transition. Commands still being dispatched mean it is
   working; wait.
2. No verification Event at all, and the core log shows
   `driver_advance_failed` with `transition.wrong_trigger`: the advance died at
   entry. Since 9068833e the stall sweep in `agentos/service.py` moves such a
   Build to RECOVERY_REQUIRED after its timeout plus 300 seconds.
3. A "Build verification was interrupted" card offers resume, defer and
   abandon. Answer resume once. If the core refuses it with
   `storage.pipeline_restart_candidate_changed`, answer abandon: it records an
   honest verification failure and keeps the candidate. Then run what the
   recovery hint recommends, usually
   `python3 tools/mcpcall.py retry_run '{"mission_id":"<id>"}'` with
   `AGENTOS_BASE_URL` set to the core API.
4. To find which verification command failed, match the
   `verification.command.result` event's `command_key` to its
   `verification.command.intent`; the argv is in the intent's
   `data.request.argv`. Results carry no output, so reproduce the command
   locally on the candidate or on a merge of its PR.

## Verify

- The Build leaves VERIFYING, and after a retry it shows a new run.
- The watchdog no longer lists it under verification_overrun.
