---
title: Agent OS is archived: what is kept, and how to start it again
when: Brian asks to start Agent OS again, or to delete what is still kept on Fly
last_proven: 2026-11-29
---

# Agent OS is archived: what is kept, and how to start it again

Brian stopped the project on 2026-11-29. Two trials showed that Agent OS
delivered changes two to four times slower than a plain model session and
did not deliver measurably better code
(`corpus/notes/2026-11-29-jq-evolution-trial.md`). The Machines are stopped.
Nothing was deleted.

## What is kept

- **Code, documents and trial reports:** this repository on GitHub.
- **All records (the graph and the journal):** the 40 GB disk
  `agentos_db_data` of the Fly app `agentos-db`.
- **Core state:** the 100 GB disk `agentos_core_data` of the Fly app
  `agentos-core`. It holds the repositories, run files, code releases and one
  verified database export, `/data/agentos/checkpoints/pre-cleanup-2026-11-28b`
  (15 GB, taken 2026-11-28). No export was taken on the day of the stop.
- **Engine logins:** nine 10 GB disks named `engine_home`, one per worker
  Machine in the `agentos-exec-*` apps. Logins that are not used expire.
- **Fly keeps five daily snapshots of each disk.** There is no copy outside
  Fly. The Backblaze backup was never set up.

The disks cost about 35 dollars a month while they exist (Fly list prices,
2026-11).

## State at the stop

- Core code and image: commit `ea50cc4a`. Database schema version 42.
- Worker and check-cell image: `worker-9b7402f79334`.
- Policy: `deploy.core_auto_release` off, `brain.enabled` on in interactive
  mode, automatic merge on.
- The hourly end-to-end check is off: the file
  `/data/agentos/e2e-check.disabled` exists on the core disk.
- The merge grant covers `btmerr/agent-os-v1`, the mdlinkcheck and textstats
  trial repositories and `btmerr/claude-recall`.
- The weekly research routine in Claude's cloud is disabled.
- On Brian's Mac the LaunchAgent `com.brian.agentos.corpus-refresh` is
  disabled. The other `com.brian.agentos.*` LaunchAgents were already unloaded.

## Steps

To start Agent OS again:

1. Start the database Machine, then the core Machine:
   `fly machine start 00000000000002 -a agentos-db`, then
   `fly machine start 00000000000001 -a agentos-core`.
2. Expect the engine logins to have expired. Log each engine in again
   (`docs/runbooks/fly-worker-engine-login.md`).
3. Remove `/data/agentos/e2e-check.disabled` to restore the hourly check.
4. Enable the weekly research routine again if it is wanted, and load the
   LaunchAgent with `launchctl enable` and `launchctl bootstrap`.

## Verify

`GET /api/v1/infra-status` on the core answers with the agent token, names
the deployed commit and reports a worker heartbeat. The next hourly check
passes: read `context.e2e_check` in the same answer.

## Before deleting anything on Fly

Deleting a Fly app deletes its disks, and that is permanent. Ask Brian first.
Before the `agentos-db` or `agentos-core` disk is deleted, start both
Machines, take a fresh export with `agentos checkpoint export`, verify it
with `agentos checkpoint verify`, and copy it off Fly. The worker disks hold
live subscription logins and nothing else worth keeping.
