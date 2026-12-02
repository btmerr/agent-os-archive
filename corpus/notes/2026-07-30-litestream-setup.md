# Litestream replication setup (data-architecture P5) — owner steps

**Date:** 2026-07-30 · **Status:** blocked on owner-provisioned credentials;
everything else is a one-mission wiring job once these exist.

## What Brian provisions (≈10 minutes)

1. A Cloudflare R2 bucket (or S3; R2 has zero egress fees and the
   S3-compatible API Litestream speaks): suggested name `agentos-ledger`.
2. An R2 API token scoped to that bucket (Object Read & Write).
3. Put the credentials in the keychain or an env file the LaunchAgent can
   read — NOT in the repo:
   `LITESTREAM_ACCESS_KEY_ID` / `LITESTREAM_SECRET_ACCESS_KEY`.
4. `brew install benbjohnson/litestream/litestream` (single static binary;
   record it in docs/DEPENDENCY_POLICY.md as an operator-host tool — it is
   never imported or required by agentos code or tests).

## What the wiring mission then does

- `litestream.yml` at the state root replicating `graph.sqlite3` and
  `operational.db` to `s3://agentos-ledger/agent-os-v1/{db}` with
  `sync-interval: 10s`, plus a LaunchAgent
  `com.brian.agentos.litestream` running `litestream replicate`.
- Passive by construction: Litestream tails the WAL; serve/driver never
  know it exists; a Litestream outage affects nothing but replication lag
  (doctor gains a replication-age check with a generous threshold).
- `docs/OPERATIONS.md` gains the restore drill:
  `litestream restore -o /tmp/restored.sqlite3 s3://agentos-ledger/agent-os-v1/graph.sqlite3`
  then `python3 tools/bench_graph.py --graph /tmp/restored.sqlite3` as the
  integrity smoke (chain verification runs inside it). The drill must be
  executed once, for real, before P5 is called done — a backup that has
  never been restored is a hope, not a backup.

## Explicitly out of scope

CAS blob replication (flight recorder artifacts) — bulky,
reconstructible-in-spirit; revisit after M2 ships and real sizes are known.
The 180-day-old question of APNs/anything else at that bucket: one bucket,
one purpose.
