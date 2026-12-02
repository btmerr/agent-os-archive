---
title: The core release is held or failed
when: main is ahead of the deployed core for hours, or a release candidate failed its gate
last_proven: 2026-11-07
---

# The core release is held or failed

The core releases itself when no work runs. While work runs, it holds the
release for at most six hours, measured from when the deployed core first
deferred. A failed candidate is not retried; the next commit on main gets a
fresh gate.

## Steps

1. Read the deployed commit and any failed candidate:
   `GET /api/v1/infra-status`, field `deploy`.
2. Read the release decisions. They print once a minute to the core's output,
   not to a file: `fly logs -a agentos-core | grep '"status": "'`.
   `deferred` with `work_active` lists the work holding it; `another
   continuous-deploy transaction owns the deploy lock` means a merge or release
   gate is running; `releasing` means it is going out.
3. Read the hold:
   `fly ssh console -a agentos-core -u agentos -C "python3 -c \"import json;print(json.load(open('/data/agentos/continuous-deploy.json'))['idle_hold'])\""`.
   `since` is when the six-hour clock started.
4. A failed candidate: find the failing check in the core log stream and
   reproduce it (`failed-merge-gate.md`). If it passes alone, compare the
   retained gate environment, inputs and load. An isolated pass alone does not
   explain the original failure. A later candidate receives a fresh gate.
5. Before commit d0e57583 a failed candidate also cleared the hold and
   restarted the six-hour clock. If the deployed core predates that commit and
   `since` moved after a failure, restore the original `since` with an atomic
   write of that one field, as the `agentos` user, keeping mode 0600.

## Verify

- `deploy.deployed_commit` equals or descends from the commit you
  expected, and `failed_candidate` is null.
- Check the change you needed on the live core, not only on main.
