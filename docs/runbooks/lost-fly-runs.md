---
title: Runs are lost on Fly workers
when: Builds end with "lost failed on fly-... after run.lost remote.supervisor_lost", or a run fails reading Python bytecode
last_proven: 2026-11-07
---

# Runs are lost on Fly workers

A lost run means the core could not find the run's supervisor on its Machine.
The usual causes are the Machine being stopped mid-run, or the Machine's root
filesystem being reset by a restart.

## Steps

1. Count losses per host:
   `python3 tools/operator.py core-sql "select substr(created_at,1,13), convert_from(payload,'UTF8')::jsonb->>'blocked' from agentos.graph_nodes where type='Event' and created_at > '<start>' and convert_from(payload,'UTF8')::jsonb->>'blocked' like 'lost failed%'"`.
2. Read the Machine's own events: `fly machine status <machine> -a <app>`.
   A `stop` from source `user` during a run is the core's idle sweep. The sweep
   must see runs under both the host root and per-repository roots; that was
   fixed in commit 3847c0d5.
3. A run that fails on "Permission denied" for a `.pyc` file under
   `/usr/local/lib/python3.14` met root-only bytecode. List them with
   `fly ssh console -a <app> --machine <machine> -C "find /usr/local/lib/python3.14 -name '*.pyc' ! -perm -o+r"`
   and make them readable with `chmod a+r`. The cause, root children started
   with `-I` and without `-B`, was fixed in commit 3c2788e5.
4. A Build that stays RUNNING while its Machine is stopped is marked lost at
   the next restart, or when a launch starts the Machine again.
5. Let Agent OS retry the lost Build; answer the Brain's retry card if it asks.

## Verify

- No new `lost failed` transitions on that host over the next hour.
- The retried Build reaches VERIFYING.
