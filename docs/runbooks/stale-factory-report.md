---
title: The factory report is stale
when: the watchdog pages factory_report, /pulse shows a stale or missing report, or tools/feature_status.py shows factory_report failing
last_proven: 2026-11-07
---

# The factory report is stale

The reports plane on the core rebuilds the graph mart, writes the seven-day
factory report, and deletes the mart, once a day
(`agentos/storage/report_walks.py`, walk kind `factory`, calling
`tools/graphmart.py refresh`). Serve starts the plane
(`agentos/core_supervisor.py`, `run_serve`); `ps -eo args | grep report_walks`
on the core shows it. `/pulse` reads the
newest `/data/agentos/analytics/factory-YYYY-MM-DD.json` and calls it stale
after 36 hours. The watchdog pages `factory_report` when it is stale or
missing and no refresh is running.

## Steps

1. Read the walk's status. The file name carries the workspace id:
   `fly ssh console -a agentos-core -u agentos -C "sh -c 'cat /data/agentos/reports/factory-*.status.json'"`.
   `state` is `ok`, `running` or `failed`; a failure has `error.code`.
2. `memory_cap` or `time_limit` means the serve supervisor stopped the walk.
   Compare the graph's size with the limits in `agentos/storage/report_walks.py`
   (`MEMORY_CAP_MB`, `TIME_LIMIT_SECONDS`) before raising either.
3. Any other code: run the refresh by hand as the `agentos` user to see the
   whole error:
   `fly ssh console -a agentos-core -u agentos -C "sh -c 'cd /opt/agentos && AGENTOS_REPORT_ROOT=/data/reports nice python3 -B tools/graphmart.py refresh --state-root /data/agentos'"`.
   It shares a lock with the walk, so it refuses while a walk runs. Delete
   `/data/agentos/analytics/graphmart.sqlite3` afterwards: it is about 5 GB.
   Never run it as root.
4. Fix the cause in `tools/graphmart.py` with a test in `tests/test_graphmart.py`,
   and land it (`docs/runbooks/land-a-direct-fix.md`). A failed walk retries
   one hour after failure. After success, it waits 24 hours. A restarted plane
   restores the due time from saved status and runs only when that time is due.

## Verify

- `python3 tools/feature_status.py` shows `factory_report: pass`.
- `/pulse` shows today's or yesterday's report.
- The watchdog's `factory_report` finding clears on its next tick.
