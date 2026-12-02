---
title: The worker or Brain seems stuck
when: delivered Builds get no merge attempt, approved Builds get no queue reason, or the Brain shows "working" with no output
last_proven: 2026-11-07
---

# The worker or Brain seems stuck

Silence is not progress and not a verdict. Read the process's own state, then
its stacks.

## Steps

1. Read the worker heartbeat:
   `fly ssh console -a agentos-core -u agentos -C "cat /data/agentos/worker-heartbeat.json"`.
   `startup_complete` false with a project in phase `reconcile` means startup is
   still adopting runs that finished during a restart; it verifies and reviews
   them inline, and the driver does not tick until it ends.
   `driver_last_tick_at` tells when the driver last ran.
2. Dump every thread: `python3 tools/operator.py stack-dump worker`
   (or `brain`, or `serve`). It uses `sys.remote_exec` for a consistent procedure.
   Worker and Serve can register SIGUSR1 handlers with a real state root;
   handler availability depends on the process and startup state. Do not infer
   that an arbitrary PID is safe to signal.
3. Read the stacks. Startup reconcile shows
   `startup_reconcile.py ... resume`; a lock-order deadlock shows every worker
   thread waiting in `futex` or `threading.wait`; a hung remote call shows
   `fly_exec.py ... _http_call`.
4. Fix the cause with a landed change. Restart the service only when Brian
   agrees or no work is in flight.

## Verify

- The heartbeat shows `startup_complete` true and a fresh `driver_last_tick_at`.
- Waiting Builds move: merge attempts start or queue reasons appear.
