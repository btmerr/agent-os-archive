# Agent OS operations: graph backups, mirror, and restore drills

The graph is the system of record. This page is the operating guide for its
backups: where snapshots live, where they are mirrored, how to prove a
restore works, and how to read the warnings doctor raises.

## Linux core

Build the Debian core image with `docker build -f containers/core/Dockerfile .`.
It includes Python 3.14, PGDG PostgreSQL 18 server and client, git, and
Tailscale. The image starts as root only inside `containers/core/entrypoint.sh`,
which hands the mounted volume (`AGENTOS_VOLUME`, `/data`) to the non-root
`agentos` user (UID 10001) and drops privileges with `setpriv`. The command is
`python3 -m agentos.core_supervisor`, with `AGENTOS_STATE_ROOT=/data/agentos`.
The state root is a directory inside the volume, not the mount point itself,
because a restore needs an empty directory and the volume root holds
`lost+found`.

`tools/core_image_proof.sh` builds that image (for `linux/amd64`, the Fly
Machine's platform, unless `CORE_IMAGE_PLATFORM` says otherwise) and proves
it boots as the `agentos` user: `python3 -m agentos.core_supervisor
--state-root /data --check` passes, and PostgreSQL 18 runs `initdb` and
answers `pg_isready`. Docker is not available to contained verification, so
the operator runs the script outside the sandbox. It passes no secret into
the container.

The supervisor selects `--state-root`, then `AGENTOS_STATE_ROOT`, then the
unchanged `agentos.paths.state_root()` default. All children inherit that
selection. Durable paths are `postgres/` (cluster and private socket),
`bodies/`, `deploy-checkout/`, `runs/`, `worktrees/`, `tailscale/` (the node
key unless `AGENTOS_TAILSCALE_STATE` moves it), `repositories.json`, and `postgres.json` beneath the root. The private
`core/` directory holds readiness acknowledgments and deployment lifecycle
requests. Existing `postgres.json` must select the plan's bodies and cluster
directories and keep DSN files under the same root; ambient
`AGENTOS_POSTGRES_CONFIG` cannot redirect the core elsewhere. A state root
written by `agentos recover restore` is accepted as it is: its `postgres.json`
names `cluster/data` and `blobs/`, the supervisor follows those paths, and the
PostgreSQL socket stays in `cluster/`, where the restored DSN files point.

How the core obtains its database is decided before anything starts
(`boot_decision`). `postgres.json` present: start. `postgres.inactive.json`
present without activation: refuse. A checkpoint directory present
(`--restore-checkpoint`, or `AGENTOS_CORE_CHECKPOINT`) beside an
`i-am-the-only-writer` file, with an empty state root: restore and activate it,
then start. An existing cluster without `postgres.json`: start in the legacy
selection. An empty root and no checkpoint: `initdb`, unless
`AGENTOS_CORE_REQUIRE_CHECKPOINT=1`, in which case the core refuses so a lost
volume can never come back as an empty database that looks healthy. A hosted
core (that variable set) waits for the checkpoint instead of exiting, logging
the refusal every 30 seconds, so the operator can upload the checkpoint while
the Machine runs. `--check` prints the decision as `boot` without acting on it.

`python3 -m agentos.core_supervisor --state-root /path/to/state --check` creates
and validates the directories and prints the JSON process plan without
starting any child or binding a port. It does not enroll a database, create
credentials, clone repositories, or verify external tools. Normal startup
initializes a missing cluster, binds PostgreSQL to loopback (port 5432, or
`--postgres-port`), and uses SCRAM for TCP authentication. Provision the native
schema, identities, private `postgres.json` and DSN files through the existing
administrative setup before native operation. Without `postgres.json`, the
existing legacy storage selection is unchanged. Prepare the existing attested
`deploy-checkout` and repository configuration under the state root before
expecting deployment cycles to succeed.

Startup order is PostgreSQL, serve on 127.0.0.1:4747, worker, deploy driver,
then watchdog. Readiness uses `pg_isready`, an HTTP response from serve,
a current worker PID heartbeat, and a completed observation cycle from each
periodic driver. HTTP listener readiness precedes worker startup; execution
admission still depends on the existing canary readiness checks. A readiness
failure times out after 120 seconds and retries that child. Crashes use delays
of 1, 2, 4, 8, 16, then 30 seconds, capped at 30. A child that stays up for
300 seconds starts again at 1 second. After 10 failures in a row the
supervisor stops retrying that child and logs a `supervisor.child_failed`
JSON line. For PostgreSQL, serve, or worker it then exits with status 1, so
the platform restarts the whole process tree (`fly.core.toml` restarts the
Machine always). Any other child stays stopped while the core keeps serving.
A child that exits with status 0 is not restarted, but the supervisor logs
`supervisor.child_exited`. SIGTERM interrupts startup,
readiness and backoff, stops children in reverse start order, and reaps
process groups. Serve retains its heartbeat observer but core owns the worker;
serve itself spawns and supervises the `agentos brain` child (the resident
Brain drivers; `brain-heartbeat.json` and `brain-wake.json` under the state
root carry liveness and wake requests between the two), so a Brain turn never
holds the HTTP process's interpreter lock.
The existing deploy driver requests service replacement from core so rollback
and activation cannot create an unmanaged server. A request names its
sender's PID. A request that arrives while a child is starting or in restart
backoff is refused at once with `supervisor busy: <child> is starting` (or
`restarting`), so the sender never waits on a long start. If the sender of a
`stop` dies before it sends `start`, the supervisor restarts serve and worker
itself and logs `supervisor.hold_released`. Deploy and watchdog cycles
run every 60 seconds. Without a Git checkout under `deploy-checkout/` the
deploy driver reports `skipped`: a hosted core runs the image it was built
from, and a release is a new image. The image has no Git checkout, so serve
reads its build identity from `/opt/agentos/build-stamp.json`, which the
Dockerfile writes only from the `AGENTOS_BUILD_COMMIT` and `AGENTOS_BUILD_TREE`
build arguments. Build only from a clean checkout and pass both, for example
`fly deploy --build-arg AGENTOS_BUILD_COMMIT=$(git rev-parse HEAD)
--build-arg AGENTOS_BUILD_TREE=$(git rev-parse 'HEAD^{tree}')`. Without the
stamp, readiness reports `git_identity_unavailable` and answers 503.

With `AGENTOS_CORE_TAILSCALE=1` a sixth child, `tailscale`, starts last. It
runs `tailscaled` in userspace-networking mode (no tun device, no root) with
its state under `AGENTOS_TAILSCALE_STATE` (`/data/tailscale` on Fly, outside
the state root, so emptying the root for a restore keeps the node key; the
first boot with the setting moves an existing key out of `tailscale/` under
the root and never overwrites one), logs in with `tailscale up --hostname
$AGENTOS_TS_HOSTNAME` (the `TS_AUTHKEY` secret is read from that child's
environment only; every other child has it removed), then publishes serve with
`tailscale serve --bg --https=443 http://127.0.0.1:4747`, the same shape jammy
uses. If `tailscaled` exits the child exits non-zero and is restarted. When
`FLY_PRIVATE_IP` is set the supervisor also runs a readiness relay on port
4748 of every address (`AGENTOS_CORE_HEALTH_BIND` selects one instead); Fly's
check connects over the Machine's IPv4 address, so a 6PN-only bind is refused.
The relay answers a GET by
fetching `http://127.0.0.1:4747/api/v1/readiness` and returns 200 or 503. That
is what the Fly health check hits; serve itself still binds loopback only.
PostgreSQL starts with settings measured on the core on 2026-10-26
(`POSTGRES_SETTINGS` in `agentos/core_supervisor.py`): `pg_stat_statements`
preloaded with `track=top`, `work_mem=32MB` (the 4 MB default had spilled
61 GB of temporary files), `maintenance_work_mem=256MB`,
`random_page_cost=1.1` for the SSD volume, `jit=off` for the short queries
that dominate, and `max_wal_size=4GB` (the checkpointer had spent 16 hours
writing at 1 GB). `idle_in_transaction_session_timeout` stays unset until
evidence shows no Brain turn holds a transaction across a model call.
Each release's schema step (`agentos/storage/deploy_state.py`
`query_posture`) creates the `pg_stat_statements` extension where its
library is preloaded, re-analyzes `agentos.graph_nodes` and
`agentos.graph_edges` after 2% of rows change, and refreshes the statistics
of those two tables and `agentos.journal`. The doctor's
`storage.top_statements` lists the ten statements by total execution time
with calls, mean milliseconds and a 120-character query prefix; it reads
`unavailable` with the reason when the extension is missing. Read it with
`GET /api/v1/doctor`, or compare two days with `tools/db_cost_report.py`.
`AGENTOS_POSTGRES_SHARED_BUFFERS` (for example `2GB`) is the one PostgreSQL
option the deployment may pass. `AGENTOS_AGENT_TOKEN` in the environment seeds
`<state root>/agent-token` once when that file is missing. A checkpoint
withholds that file (see "Credential files a checkpoint withholds" below),
so a restore depends on this seed.

Remaining Mac-only paths in non-execution code are recorded here for the
later portability stage:

- `agentos/streamview.py`: the `/Users/owner/` display-prefix abbreviation.
- `agentos/backup.py`: the default iCloud mirror at
  `~/Library/Mobile Documents/com~apple~CloudDocs` (configure
  `AGENTOS_BACKUP_MIRROR` for a Linux mirror).
- `agentos/release_checks.py`: the `/usr/bin/sandbox-exec` availability probe.

Runner containment stays Darwin-only. This core image does not provide Linux
execution containment or change runner, verification, or release authorization.
The Mac installer and its service paths remain unchanged.

### Restore drill

`agentos recover drill --checkpoint DIR --into NEW_ROOT --source-state-root SOURCE_ROOT --rpo-hours H
--rto-minutes M` restores a sealed checkpoint with the ordinary restore and
reports seven results separately: the checkpoint's age against H (recovery
point), the restore time against M (recovery time), `independent_copy`
(the checkpoint and source state root must be on different filesystem devices),
`credentials_fenced` (none of the withheld credential entries listed below
may be present in the restored root), fencing (the restored
root stays inactive and a core started on it refuses to boot until
`agentos recover activate`), and the effects that were claimed or ambiguous
at the checkpoint, which must be reconciled and are never replayed, and
`audit_evidence` (described below).
`uncertain_effects.ok` requires the root to be fenced. Every result must be
OK for the drill to pass; `credentials_fenced.present` names any offending
entries without reading their contents. The report goes to
`NEW_ROOT-drill.json` beside the root, because the restore seals the root's
files. An existing report is never overwritten: choose a new root for each
drill. A host snapshot does not replace this drill.

Checkpoints capture the state root's `audit/` tree, including the audit signing
key. `audit_evidence` reads `SOURCE_ROOT/audit/signing-key.pub` (it never
creates a key) and verifies the source and restored `audit/checkpoints` chains
with it. The restored chain must be a prefix of the source chain that holds
every source checkpoint created at or before the checkpoint's `exported_at`;
`missing_checkpoints` and `diverged_checkpoints` name the files that break this.
Each record of the restored tip must verify under `NEW_ROOT/audit/packages`
against its checkpointed manifest digest; `failed_packages` names any missing,
altered or incomplete package. The result reports `checkpoints` and `packages`
counts; a source with no audit checkpoints passes with zero. The restore
currently rewrites every captured `.json` file, which changes audit checkpoint
and package manifest bytes, so a real drill of a source with audit checkpoints
fails this result until the restore preserves those files unchanged.

Every attempt, including a failed drill, a restore exception or an existing
report refusal, appends one JSON line to
`SOURCE_ROOT/backups/recovery-drills.jsonl`. Each line's `previous_sha256`
is the SHA-256 of the preceding line's exact UTF-8 bytes, including its
newline (`null` for the first entry). Earlier lines remain unchanged.
Restore exceptions are recorded by type and re-raised; their messages are
omitted to keep credential values out of the history. The drill never
activates the root or reconciles or dispatches an effect.

### Credential files a checkpoint withholds

Owner ruling 2026-10-12: an off-host checkpoint copy must not carry
credentials. `agentos checkpoint export` therefore never packs these state
root entries (`EXCLUDED_CREDENTIALS` in
`agentos/storage/recovery_checkpoint.py`): `agent-token`,
`claude-oauth-token`, `fly-api-token`, `grok-api-key` and the `secrets/`
tree. The names it withheld are recorded in the checkpoint's
`manifest.json` under `credentials_excluded`, and in `host-inventory.json`
under the same key. `admin.dsn` and `runtime.dsn` were never host members;
a restore writes its own cluster configuration. `merge_delegation.json` is
a grant record, not a secret, and stays in the checkpoint. Local backup
sets (`agentos backup`) are unchanged.

`agentos recover restore` succeeds without those files and prints one
re-seed step per withheld entry under `credentials_to_reseed`, with the
restored root filled in. The steps are: set the Fly secrets
`AGENTOS_AGENT_TOKEN` (the source core's token) and `AGENTOS_FLY_API_TOKEN`
and let the supervisor write `agent-token` and `fly-api-token` at boot (on a
Mac, write both files by hand, mode 0600); run `claude setup-token` on the
Mac and place the token at `claude-oauth-token`; place the xAI key at
`grok-api-key`; recreate `secrets/` (the GitHub App private key named by
`AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH` and `secrets/review-scorer-token`)
from the owner escrow. Do the re-seed before activation when the core
needs the engine or Fly token at its first boot.

### Off-host checkpoint copies in Backblaze B2

Owner decision 3 (2026-09-30) in the Linux core plan: every sealed recovery
checkpoint is encrypted on the host and copied to a Backblaze B2 bucket that
lives outside the Fly account, through B2's S3-compatible endpoint. The code
(`agentos/storage/checkpoint_upload.py`) speaks plain S3 with Signature
Version 4, so another S3 endpoint works without a code change.

What leaves the host: one object per distinct sealed file, stored once under
`<prefix>objects/<sha256>`, and per checkpoint an encrypted `manifest.json`
and `index.json` (every sealed file's path and digest) under
`<prefix><exported_at>-<journal_head>/`. Each object is sealed with AES-256-GCM
under a 32-byte data key the owner holds: `AOSCKPT1` (8 bytes), a 12-byte
random nonce, then the ciphertext and tag. A stored file's associated data is
its digest, so an object cannot stand in for another. An upload first lists
`objects/` and sends only files no earlier upload holds, eight at a time; on
2026-10-08 two jammy checkpoints 23 hours apart differed in 4.7 GB of 15.8 GB.
`verify-remote` compares the remote manifest and index with the local
checkpoint and checks every object in one listing.
`agentos checkpoint list-remote` names the stored checkpoints and
`agentos checkpoint download <name> <new dir>` rebuilds one from object
storage alone: each object is decrypted, re-hashed and written, and the result
must match the index and pass the restore preflight before it is renamed into
place. A destination is the
string `b2://<bucket>/<prefix>`, resolved against the endpoint and region in
one escrow JSON file that `postgres.json` names. Nothing is read from the
environment or the repository, and no key byte reaches a log line or an error.

**Owner steps, in order:**

1. In the B2 console create a private bucket (for example `agentos-recovery`):
   files private, no public access, versioning on ("keep all versions").
2. Create an application key restricted to that bucket (not account-wide)
   with read, write and list access. B2 shows the application key once.
3. Copy the key id and application key once into the escrow file
   `~/.local/state/agent-os-v1/escrow/b2-checkpoints.json`, together with
   the bucket's endpoint, region and name. Field names are exact:

   ```json
   {
     "endpoint": "https://s3.us-west-004.backblazeb2.com",
     "region": "us-west-004",
     "bucket": "agentos-recovery",
     "key_id": "<keyId>",
     "application_key": "<applicationKey>",
     "encryption_key": "<from step 4>"
   }
   ```

4. Run `agentos checkpoint keygen`. It prints a fresh base64 32-byte key.
   Paste it as `encryption_key`. Never invent one by hand.
5. `chmod 600 ~/.local/state/agent-os-v1/escrow/b2-checkpoints.json`
   (and `chmod 700` on the directory). The reader refuses a file whose
   mode allows group or other access, a symlink, or a file another user
   owns. Keep a second copy of the file in the offline escrow the plan
   names: without `encryption_key` no copy can be decrypted.
6. Add the stanza to `postgres.json`:

   ```json
   "checkpoint_upload": {
     "escrow_file": "/Users/owner/.local/state/agent-os-v1/escrow/b2-checkpoints.json",
     "prefix": "agent-os-v1/"
   }
   ```

   `prefix` is optional and must end in `/`. The destination becomes
   `b2://<escrow bucket>/<prefix>`. A plaintext `http://` endpoint is
   refused except on loopback (tests only).
7. `agentos checkpoint upload <latest checkpoint dir>` then
   `agentos checkpoint verify-remote <latest checkpoint dir>`.
   `upload` encrypts and writes every object, reads the manifest back,
   compares every digest, and records the receipt at
   `<state root>/checkpoint-upload.json` (time, manifest sha256, byte
   counts, remote location). `verify-remote` repeats the read-back against
   the local checkpoint and exits 1 listing every mismatched or missing
   member.

**Automatic uploads:** set the policy key `checkpoint.upload_after_export`
to `true` (default `false`). With it on, every successful
`agentos checkpoint export` is followed by an upload and the receipt is
rewritten. A failed upload leaves the local export intact, exits 1, and
leaves the previous receipt in place.

**Scheduled protection:** `agentos checkpoint protect --work-dir <dir>`
exports a checkpoint into `<dir>/agentos-checkpoint-<UTC stamp>`, uploads and
verifies it, records the receipt, and then deletes every older local
checkpoint there. The newest one stays as the next cutover delta basis. The
work directory must lie outside the state root, so a checkpoint never
captures an earlier one. The run refuses before exporting when free space is
under twice the previous checkpoint, with a floor of 20 GiB. On jammy the
launchd job `com.brian.agentos.checkpoint-protect` runs it from
`deploy-checkout/` with `--work-dir ~/.local/share/agent-os-v1/checkpoints`
and logs to `logs/checkpoint-protect.log`. A daily run is the default because
each run from jammy uploads about 4.5 GB over the home uplink. 46 worktree
bundles of the same repository are rewritten whenever main moves, so the
30-minute objective is not met from jammy.

**Restore from object storage:** on a host with the escrow file, run
`agentos checkpoint list-remote`, then
`agentos checkpoint download <name> <new dir>`, then
`agentos recover restore --checkpoint <new dir> --into <empty dir>`.

**Read protection age:** `checkpoint_upload.protection_status(state_root)`
returns `protected` only when the latest verified receipt's checkpoint was
exported within the 30-minute recovery point objective (`RPO_SECONDS`).
Readiness and attention surfaces read that function, not the raw file.

**Rotate:** create the new application key in B2 first, replace `key_id` and
`application_key` in the escrow file (same mode), run
`agentos checkpoint verify-remote` on the newest checkpoint to prove the new
key reads, then delete the old key in B2. To rotate the data key, run
`agentos checkpoint keygen`, replace `encryption_key`, export and upload a
fresh checkpoint, and keep the previous key in offline escrow until every
copy sealed with it has aged out of the retention you want. Objects already
in the bucket stay readable only with the key that sealed them; nothing
re-encrypts in place.

## Linux core on Fly

This is the operator path for plan stages 3, 4 and 7 of
`corpus/plans/2026-09-24-persistent-linux-core.md`: one Fly Machine, one
durable volume in LAX, joined to the tailnet, no public address. The config is
`fly.core.toml` at the repository root; the image is
`containers/core/Dockerfile`. Run every command from a checkout at the commit
you intend to run. Nothing below runs on jammy except the checkpoint export.

### Size and cost

The Machine runs five long-lived processes: PostgreSQL, tailscaled, and
three Python processes, `agentos serve`, `agentos worker` (owned by the core
supervisor) and `agentos brain` (spawned and supervised by serve, with
`AGENTOS_SERVE_ORIGIN` pointing at serve's loopback port). `fly.core.toml`
asks for `performance-8x` with 16 GB of memory (owner decision 2026-11-14:
on `performance-4x` the processes and PostgreSQL shared 4 CPUs and statement
timeouts followed the load), and an 80 GB volume. A release applies the size
from `fly.core.toml`; a size changed only with `fly scale` is undone by the
next release. A restore holds the uploaded checkpoint, its private verified copy, the
restored state-root files, the cloned repositories and the database at once,
about 3.5 times the checkpoint size: jammy's 16 GB checkpoint of 2026-10-07 did
not fit in 40 GB. `fly volumes extend` grows a volume online. PostgreSQL 18 runs with 2 GB of `shared_buffers` (the local tuning),
serve has been observed at 2-3 GB before its leak fix lands, and the worker
and brain processes are each about 1 GB; that leaves roughly 4 GB for the
page cache, PostgreSQL work memory and growth. 8 GB would work but is tight
with the brain child, and Fly's shared sizes above 8 GB require `shared-cpu-8x`.
The core is an API and a database, not an executor, so shared CPUs are enough
until a measured CPU wait says otherwise. At Fly's published list prices this
is about 66 USD per month for the Machine (15.55 for `shared-cpu-8x` at 2 GB
plus 5 per added GB) and 12 USD per month for the volume (0.15 per GB), roughly
78 USD per month before egress. The next step up, `performance-2x` with 12 GB,
is about 102 USD per month:
`fly scale vm performance-2x --vm-memory 12288 --app agentos-core`.

### Secrets the operator creates

| Secret | Required when | Source |
| --- | --- | --- |
| `TS_AUTHKEY` | Always, for the first login. | Tailscale admin console, Settings, Keys. Not ephemeral (the node must persist), not reusable, pre-approved if the tailnet requires approval. The key is only needed until `tailscale/` under the state root holds the node key; it may be unset afterwards. |
| `AGENTOS_AGENT_TOKEN` | Always. A checkpoint withholds `agent-token`, so a restore re-seeds it from this secret. | The source core's token for a restore (its enrolled principal expects that value); `openssl rand -hex 32` for a fresh core. |
| `AGENTOS_GITHUB_APP_ID`, `AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH`, `AGENTOS_GITHUB_WEBHOOK_SECRET` | Cutover (stage 7) only. Never for a rehearsal. | The existing GitHub App; the key file arrives inside the restored `secrets/` tree, so the path is under `/data/agentos/`. |
| `AGENTOS_APNS_KEY_PATH`, `AGENTOS_APNS_KEY_ID`, `AGENTOS_APNS_TEAM_ID`, `AGENTOS_NTFY_TOPIC` | Cutover only. Never for a rehearsal. | The existing jammy service posture. |
| `AGENTOS_FLY_API_TOKEN` | Before Fly execution is enabled on the core. | A dedicated Fly token for the core. The supervisor writes it to `fly-api-token` in the state root (owner-only, replaced when the secret changes) and removes it from every child environment. |

Without the GitHub and APNs settings the core cannot push, merge, mint
installation tokens or send a notification. That absence, plus
`AGENTOS_DISABLED_ENGINES` naming every engine, is how a rehearsal has
dispatch, notifications and provider mutations disabled.

### Create the app and the volume

```
fly apps create agentos-core --org personal
fly volumes create agentos_core_data --app agentos-core --region lax --size 80 --yes
fly secrets set --app agentos-core --stage TS_AUTHKEY='tskey-auth-...'
```

`--stage` stores the secret without a deploy. Stage `AGENTOS_AGENT_TOKEN` for
a restore as well; the checkpoint withholds the token.

### First launch (rehearsal with copied data, plan stage 4)

1. On jammy, export and verify a sealed checkpoint. The destination must not
   exist. Verification recomputes every member digest.

   ```
   python3 -B -m agentos checkpoint export /tmp/agentos-checkpoint-$(date -u +%Y%m%dT%H%MZ)
   python3 -B -m agentos checkpoint verify /tmp/agentos-checkpoint-<stamp>
   tar -C /tmp -cf /tmp/checkpoint.tar agentos-checkpoint-<stamp>
   ```

2. Set the rehearsal posture before the first start, then deploy. The Machine
   starts, finds an empty volume and no checkpoint, and waits (the log shows
   `"boot": "refuse:empty state root and no checkpoint"` every 30 seconds; the
   health check stays red). Use the `immediate` strategy so the deploy does not
   wait for a green check that cannot happen yet.

   ```
   fly secrets set --app agentos-core --stage AGENTOS_DISABLED_ENGINES='claude,codex,grok,kimi,opencode,muse,hermes'
   fly deploy --config fly.core.toml --app agentos-core --strategy immediate
   fly logs --app agentos-core
   ```

3. Upload the checkpoint and place the declaration.

   ```
   fly ssh sftp shell --app agentos-core
   » put /tmp/checkpoint.tar /data/checkpoint.tar
   » exit
   fly ssh console --app agentos-core -C 'sh -c "mkdir -p /data/restore && tar --no-same-owner -xf /data/checkpoint.tar -C /data/restore && mv /data/restore/agentos-checkpoint-* /data/restore/checkpoint && chown -R agentos:agentos /data/restore && rm /data/checkpoint.tar"'
   fly ssh console --app agentos-core -C 'sh -c "touch /data/restore/i-am-the-only-writer && chown agentos:agentos /data/restore/i-am-the-only-writer"'
   ```

   The declaration file states that no other writer will ever write to this
   restored copy. For a rehearsal that is true because the copy is isolated:
   no engine, no GitHub credential, no APNs key. For the cutover it is true
   only after jammy's writers are fenced (see the handover checklist).

4. Watch the restore. Within 30 seconds the supervisor logs
   `"boot": "restore"`, verifies the checkpoint (a missing or digest-mismatched
   member stops it with `storage.checkpoint_verification_failed` and nothing
   is written), restores PostgreSQL into `/data/agentos/cluster/data`, the
   state-root files and the repository bundles, activates the result, then
   starts PostgreSQL, serve (which spawns the brain child), worker, deploy
   (skipped), watchdog and tailscale.

   ```
   fly logs --app agentos-core
   fly checks list --app agentos-core
   ```

5. Verify readiness over the tailnet from a Mac on the tailnet, with the agent
   token you staged as `AGENTOS_AGENT_TOKEN` (the checkpoint withholds
   `host/agent-token`).

   ```
   curl -fsS https://agentos-core.example.ts.net/api/v1/readiness | python3 -m json.tool
   curl -fsS -H "Authorization: Bearer $AGENTOS_AGENT_TOKEN" \
        https://agentos-core.example.ts.net/api/v1/policy | python3 -m json.tool
   ```

   Readiness reports every engine as disabled; that is the intended rehearsal
   state. Then turn the Brain off on the copy:

   ```
   curl -fsS -X POST -H "Authorization: Bearer <token>" -H 'Content-Type: application/json' \
        -d '{"value": false}' https://agentos-core.example.ts.net/api/v1/policy/brain.enabled
   ```

6. Compare against the source (plan stage 4 exit evidence): project list,
   graph node and edge counts, Library entries, mission pages and settings
   on `https://agentos-core.example.ts.net` against jammy at the
   checkpoint's `journal_head`. The restore receipt is at
   `/data/agentos/restore-verification.json` and records the per-workspace
   verification, counts, and path mappings:

   ```
   fly ssh console --app agentos-core -C 'cat /data/agentos/restore-verification.json'
   ```

7. Clean up the rehearsal: `fly ssh console -C 'rm -rf /data/restore'`. A
   later boot sees `postgres.json` and starts normally; the checkpoint copy
   under `/data/agentos/checkpoint/` is part of the restored root and stays.

To rehearse again from a newer checkpoint, destroy the volume and create a
new one (`fly volumes destroy`, then step 2 onward). The supervisor refuses to
restore over a non-empty state root by design.

### Serving a large project from the core (2026-10-13 outage checklist)

When the app shows an empty backlog, stale Builds, or "Brain could not
start" against the core, check these before touching the app:

- **Base project.** `project` in `/data/agentos/postgres.json` is the
  project every request without an explicit `project_id` reads, and the one
  the resident Brain binds; it is read once at startup. Set it to the
  repository the app should show (agent-os-v1 is `85779d31-…`) and restart
  the Machine.
- **Owner identity.** `browser_login` in the same file must equal
  `AGENTOS_TS_IDENTITY` (the owner's Tailscale login); without it every
  cockpit request is refused with `identity_required`. Cockpit routes are
  `/api/v1/...` with the CSRF cookie set by loading `/brain`; agent-token
  routes under `/api/agent/v1/...` are never the owner.
- **Brain checkout.** The supervisor points `AGENTOS_BRAIN_REPO` at the
  deploy checkout; `brain_binding.resident_repo_root` falls back to the
  host's enrolled checkout of the base project. Enrollment is the
  `checkouts` table (read it through `admin.dsn`; the runtime role sees no
  rows under row-level security).
- **Recorded checkout paths from another host.** Ideas keep the path of the
  checkout that wrote them. Map those paths to the repository identity in
  `/data/agentos/repository-aliases.json` (`{"aliases": {"<path>":
  "github.com/<owner>/<repo>"}}`) so the board and the Brain own them.
- **Background walks.** `scoreboard.background_refresh` and
  `storage.integrity_background_refresh` must be off on the core until their
  retained state is bounded: together they grew the serve process past 9 GB
  in four minutes on the agent-os-v1 project. Thread dumps:
  `kill -USR1 <serve pid>` writes `logs/thread-dumps.log` in the state root.
- **Goal scope.** A custom `/goal` names its own targets and sees zero
  queued Ideas; draining the owner's queue is `/autopilot` plus its grant.
  By default that grant adopts only Ideas whose family root the owner wrote.
  Set `brain.autopilot_adopts_machine_queued` on, then send `/autopilot`
  again and authorize the new card ("Autopilot every queued Idea in this
  repository?") to adopt agent-queued Ideas too; an answered card keeps its
  own scope (owner ruling 2026-10-13).

### Pre-seed the core, then move only the delta at cutover

At cutover every writer on jammy is stopped first, so the upload is
downtime. The full 16 GB checkpoint took 69 minutes over the owner's 3.5 MB/s
uplink on 2026-10-07. Instead, upload a seed checkpoint days or hours ahead
while jammy keeps running. At cutover, move only what changed:
`tools/checkpoint_delta.py` sends one copy of each file whose sha256 the seed
does not hold, and sends a large changed file (a git bundle, the database
dump) as a binary delta against the seed file at the same path.

Measured on 2026-10-08 with two real jammy checkpoints 23 hours apart
(seed 2026-10-07T20:33Z, journal 212784; final 2026-10-08T19:27Z, journal
220104; 161,447 sealed files):

| Transfer | Bytes | Upload at 3.5 MB/s | Pack time on the Mac |
| --- | --- | --- | --- |
| Full checkpoint (today's path) | 15,756 MB | 75 min | none |
| Changed files only (no `--basis`) | 4,725 MB | 22.5 min | 14 s |
| Changed files with binary deltas (`--basis`) | 122 MB | 35 s | 75 s |

Whole-file reuse alone leaves 4.7 GB because every git bundle (151 MB each,
28 of them for this repository) is rewritten when its refs move. Binary
deltas shrink each bundle to about 1.2 MB and the 429 MB dump to 52 MB.
Assembling on the Mac, including the restore preflight that hashes all
15.8 GB, took 156 s; expect a few minutes on the core. The export itself
(about 4 minutes) is downtime on either path.

The seed lives at `/data/seed`, on the volume the cutover restore will use
and outside both `/data/restore` and the state root; the supervisor never
reads it. The core image must come from a commit that contains
`tools/checkpoint_delta.py`.

**Pre-seed (jammy keeps running).**

1. On jammy, export and verify the seed. Keep the seed directory on jammy
   until cutover: `pack --basis` reads it to make the binary deltas.

   ```
   python3 -B -m agentos checkpoint export /tmp/agentos-seed-<stamp>
   python3 -B -m agentos checkpoint verify /tmp/agentos-seed-<stamp>
   tar -C /tmp -cf /tmp/seed.tar agentos-seed-<stamp>
   ```

2. Launch the cutover Machine on a fresh volume (First launch, step 2). It
   waits with `refuse:empty state root and no checkpoint`.
3. Upload and unpack the seed, then verify it on the core:

   ```
   fly ssh sftp shell --app agentos-core
   » put /tmp/seed.tar /data/seed.tar
   » exit
   fly ssh console --app agentos-core -C 'sh -c "mkdir -p /data/seed && tar --no-same-owner -xf /data/seed.tar -C /data/seed && mv /data/seed/agentos-seed-* /data/seed/checkpoint && rm /data/seed.tar && chown -R agentos:agentos /data/seed"'
   fly ssh console --app agentos-core -C 'python3 -B -m agentos checkpoint verify /data/seed/checkpoint'
   ```

   Do not create anything under `/data/restore`.

**Cutover day (after the handover checklist's step 1 fenced jammy).**

1. On jammy, export and verify the final checkpoint (First launch, step 1,
   without the tar).
2. Fetch the seed's index from the core. These three files are what the
   core actually holds; `assemble` refuses a delta planned against any other
   seed manifest.

   ```
   mkdir /tmp/seed-index
   fly ssh sftp shell --app agentos-core
   » get /data/seed/checkpoint/manifest.json /tmp/seed-index/manifest.json
   » get /data/seed/checkpoint/host-inventory.json /tmp/seed-index/host-inventory.json
   » get /data/seed/checkpoint/repositories.json /tmp/seed-index/repositories.json
   » exit
   ```

3. Pack the delta. The output reports `tar_bytes` and the upload estimate.
   If the local seed copy no longer matches a seed file's digest, that file
   is sent whole instead of as a delta.

   ```
   python3 tools/checkpoint_delta.py pack --checkpoint /tmp/agentos-checkpoint-<stamp> \
       --seed /tmp/seed-index --basis /tmp/agentos-seed-<stamp> --output /tmp/delta.tar
   ```

4. Upload the delta and assemble the checkpoint on the core:

   ```
   fly ssh sftp shell --app agentos-core
   » put /tmp/delta.tar /data/seed/delta.tar
   » exit
   fly ssh console --app agentos-core -C 'sh -c "python3 -B /opt/agentos/tools/checkpoint_delta.py assemble --seed /data/seed/checkpoint --delta /data/seed/delta.tar --target /data/restore/checkpoint && chown -R agentos:agentos /data/restore"'
   ```

   `assemble` hard-links unchanged files from the seed, unpacks and rebuilds
   the rest in a staging directory under `/data/seed`, recreates the
   inventory's directories, and runs the restore preflight (every member
   digest, every inventory and bundle record, blob names) before it renames
   the result to `/data/restore/checkpoint`. Check that its `journal_head`
   equals the final checkpoint's. A missing or rotted seed file, a digest
   mismatch, an unexpected member or a path outside the checkpoint prints
   `"ok": false` with the reason and leaves nothing at
   `/data/restore/checkpoint`; then fall back to the full upload (First
   launch, step 3).
5. Place the declaration by hand (First launch, step 3, second command) and
   watch the restore (step 4). Nothing above places it.
6. After the restore is healthy, remove the seed and the delta:
   `fly ssh console -C 'rm -rf /data/seed'`. The seed and the assembled
   checkpoint share their unchanged files as hard links, so their space comes
   back only when both `/data/seed` and `/data/restore` are removed. Because
   of those links the seed stands in for the uploaded checkpoint in the
   restore's footprint (about 3.5 times the checkpoint size, see "Size and
   cost"); the extra space is only the rebuilt changed files, 4.7 GB in the
   measurement above.

### Fenced handover checklist (plan stage 7)

Agree the window with Brian first. Before the first Linux write, rollback is
restarting jammy's unchanged service after stopping the Fly Machine. After
the first Linux write, failback must carry the Linux state back; never
reactivate jammy's old database as if it held the later changes.

1. Fence jammy's writers: stop the launchd service, worker, Brain, planning
   jobs, deploy driver, watchdog and any `fastlane`/`operator` session
   (`.claude/skills/agentos-deploy/SKILL.md` has the service commands), and
   confirm nothing listens on 4747 (`lsof -nP -iTCP:4747 -sTCP:LISTEN`).
2. Export the final checkpoint on jammy and verify it (step 1 above). Keep the
   tar on a Mac and a copy in the independent backup location. When the core
   holds a pre-seed, move only the delta instead of the tar ("Pre-seed the
   core, then move only the delta at cutover"). Then fence jammy's state
   root with the checkpoint's journal head:

   ```
   python3 -B -m agentos recover handover --state-root ~/.local/state/agent-os-v1 \
       --to https://agentos-core.example.ts.net --journal-head <journal_head>
   ```

   It refuses while anything answers on 127.0.0.1:4747. Afterwards it writes
   `writer-handover.json`. From then on every graph open on jammy, native or
   legacy SQLite, refuses with `storage.writer_handed_over`, and every
   `agentos` command except `checkpoint` and `recover` exits 2. A launchd
   restart therefore cannot make jammy a second writer. Failback removes
   the file deliberately, and only after the Linux state has been carried
   back.
3. Set the cutover secrets on the app (`AGENTOS_GITHUB_*`, `AGENTOS_APNS_*`,
   `AGENTOS_NTFY_TOPIC`) with `--stage`, and set `AGENTOS_DISABLED_ENGINES`
   back to the production posture (`hermes`). Remember that engines run on
   the Macs as registered workers; the core itself never runs a provider CLI.
4. Launch on a fresh volume and restore (steps 2 to 4 above), or, with a
   pre-seed, assemble the checkpoint from the delta and then place the
   declaration. The declaration file is now true because step 1 happened.
5. Verify readiness over the tailnet (step 5) and complete one small
   authorized Work-to-result task (plan stage 8).
6. Point clients at the new host: the iOS base URL
   (`apps/ios/AgentOS/Store/SettingsStore.swift` default and the in-app
   setting), `tools/tui.sh` `--base`, `AGENTOS_PUBLIC_URL`, and the watchdog's
   `BASE_URL`.
7. Export a post-cutover checkpoint from the Machine
   (`fly ssh console -C 'python3 -B -m agentos checkpoint export --state-root /data/agentos /data/tmp/post-cutover'`),
   copy it to a Mac and restore it there with `agentos recover restore` to
   prove the independent path still works.
8. Leave jammy's service stopped but intact as the dormant recovery option.

### What this does not cover

Fly's `[checks]` reach the Machine over its IPv4 address; the relay on
4748 reports only `ready` and the upstream status, never data. Outbound
SSH from the core to tailnet hosts goes through tailscaled's own proxy
(see "Merge gate from the core" below); remote execution placement on Macs
from the Fly core is later work under the plan. Independent backups to
Backblaze B2 (owner decision 3) are covered by "Off-host checkpoint copies
in Backblaze B2" above, not this section.

### Merge gate from the core

A merge from the core (first one: PR #1235, 2026-10-12) runs the focused
gate off the core, never beside the database. `AGENTOS_FLY_GATE_REQUIRED=1`
in `fly.core.toml` offloads every focused gate whatever its size.

- Linux groups run on Fly gate Machines in `AGENTOS_FLY_GATE_APP`. The core
  has no Docker, so `agentos/deploy.py` builds the candidate's gate image
  with Fly's remote builder: `flyctl deploy --build-only --push --config
  fly.gate.toml --image-label gate-<sha12>`. `fly.gate.toml` exists because
  a config's `[build]` section outranks `--dockerfile`; building with
  `fly.exec.toml` silently produces the worker image, whose entrypoint exits
  64 (`AGENTOS_EXEC_ENGINE must name one engine`) on every shard.
- A merge's composition gate shares the candidate-gate lock with the core's
  own candidate gate, which holds it for five to nine minutes. The
  composition gate waits up to 2700 s (45 minutes) for `candidate-gate.lock`
  (`agentos.deploy.MERGE_GATE_LOCK_WAIT_SECONDS`) instead of failing at once
  with `another continuous-deploy transaction owns the deploy lock`. The wait
  is sized for a release gate, which can hold the lock for its whole run (13
  minutes on 2026-11-01), longer than the core's candidate gate, so such a
  holder does not make the merge fail; the
  deploy tick still refuses immediately and defers to its next minute. An
  operational failure that remains re-arms the merge after
  `github.automerge_rearm_delay_seconds`, up to `github.automerge_rearm_limit`
  times (PR #1300, 2026-10-27, spent two of three that way).
- macOS-parity groups (`MACOS_PINNED_MODULES` in `agentos/runner/fly_gate.py`)
  cannot run on Linux. On a host that is not a Mac, `tools/mac_gate.py` sends
  every such group to the configured Mac over SSH (`remote_shards`); a Mac
  host still keeps half of them local. The Mac needs PostgreSQL 18 and an
  interpreter with the gate's dependencies (on jammy:
  `~/.local/state/agent-os-v1/postgres-python/bin/python3`). "Mac-pinned
  modules" below says why each module is on the list.

  When the gate host has no local verification boundary, the six
  `CONTAINED_VERIFICATION_CHECKS` proofs also run on the Mac configured in
  `~/.config/agentos/mac-gate.json`, bound to the same candidate, tree and
  hostname. Their check rows record `source: remote_macos`; a red proof keeps
  the gate red. Only without configuration do they stay `not_applicable`;
  an invalid configuration or an unprepared Mac blocks with `mac_gate_unavailable`.

- The gate reads Machine logs with `fly logs`; the core image links `fly`
  to `flyctl`. The service user's home is `/data/home` on the volume
  (entrypoint `HOME`, image passwd entry); ssh resolves `~/.ssh` from the
  passwd entry, so the two must agree.
- Fly keeps only a short log window, so each shard also uploads its complete
  unittest output (last 2 MiB) over the private network to the gate process
  (`ShardOutputReceiver`, listening on `FLY_PRIVATE_IP`; the Machine gets the
  URL as `AGENTOS_FLY_OUTPUT_URL`). The gate writes every group's output to
  `<state root>/verification-evidence/deploy/<candidate>.shards/<shard>.log`;
  the verdict's `shard_status[].output_artifact` names the file and
  `output_channel` says whether it came from the upload (`shard_upload`) or
  the log window (`machine_log`, the fallback when no upload arrives). Every
  `failures[].evidence` block is parsed from that output.

The focused merge gate proves only the modules a change touches, so the
core also runs the full gate on main (`agentos/nightly_gate.py`, from the
server housekeeping tick; `deploy.nightly_full_gate_utc_hour` = -1
disables). It fetches main in the registered managed clone of this
repository and runs `Deployer.evaluate_candidate_gate(full_suite=True)`, so
the verdict lands under
`verification-evidence/deploy/diagnostics/<commit>.verdict.json` and is
never release proof. Each tick runs at most one full gate, on the newest
main commit. A green tip covers the commits it skipped. A red tip raises one
`nightly_full_gate_red.<commit>` card and starts a bisection over the
skipped first-parent commits for the modules that newly fail; each later
tick gates one midpoint. The first bad commit raises one
`nightly_full_gate_first_bad.<commit>` card and a `deploy.nightly_first_bad`
Event with its failing modules and changed paths (the selection miss).
The commit is then reverted automatically, once (`agentos/main_auto_revert.py`,
owner ruling 2026-11-27). A later housekeeping tick refuses when
`github.automerge` or the repository's merge grant is off, when the revert
conflicts, when the commit changes `agentos/storage/*schema.py` or migration
code (the live database cannot step back), when the commit carries the
`Agent-OS-Auto-Revert:` trailer, or when it is no longer on main. Otherwise,
under the merge handoff lock, it first confirms the failure: a focused gate
on main's tip, scoped to the bad commit's parent, with the failing modules
added, must fail every one of them again. The full gate on main has modules
that fail on one run and pass on the next, so a failure that does not repeat
withdraws the first-bad card and reverts nothing. Then it writes the revert
onto main's fetched tip,
runs the focused merge gate with the failing modules added, and pushes only a
green revert with a lease on that tip. Every outcome is a
`deploy.auto_revert` Event and one `nightly_auto_revert.<commit>` card. A
busy lock or short Fly budget defers it up to three hourly tries;
`nightly-auto-revert.json` holds the pending commit and the attempted ones.
To stop automatic reverts without stopping the nightly gate, turn
`github.automerge` off. A later green tip withdraws the nightly cards.
Each run is a `deploy.nightly_full_gate` Event (commit, role, verdict path,
pass/fail, duration, skipped commits). An incomplete run pages once and
retries. Waiting merges, a pending release, a short Fly minutes budget or a
busy candidate-gate lock defer the gate to a later tick.
`nightly-full-gate.json` under the state root holds the cursor, the
bisection and the paged commits.

One-time Mac gate setup on the core, as root over `fly ssh console`:

1. Generate the core's key as the service user:
   `runuser -u agentos -- ssh-keygen -t ed25519 -N "" -C agentos-core-mac-gate -f /data/home/.ssh/id_ed25519`.
   The owner appends the printed public key to the Mac's
   `~/.ssh/authorized_keys`; the private key never leaves the volume.
2. Pin the Mac's host key: on the Mac, `ssh-keyscan -t ed25519 127.0.0.1`,
   then write that line with the Mac's tailnet address into
   `/data/home/.ssh/known_hosts` (mode 600, owner agentos). The gate uses
   `StrictHostKeyChecking=yes`.
3. Write `/data/home/.config/agentos/mac-gate.json` (mode 600, owner agentos):
   `{"host": "<user>@<tailnet ip>", "python": "<interpreter on the Mac>",
   "hostname": "<platform.node() on the Mac>"}`.
4. Prove it: `runuser -u agentos -- ssh -o BatchMode=yes <user>@<ip> hostname`
   must print the configured hostname. The core's tailscaled runs with
   userspace networking, so plain TCP to tailnet peers times out; the image
   ships `/etc/ssh/ssh_config.d/tailnet.conf` with
   `ProxyCommand tailscale --socket /data/agentos/core/tailscaled.sock nc %h %p`
   for `100.*` hosts. The snapshot copy is about 150 MB and may take minutes
   over the WAN (limit 900 s in `tools/mac_gate.py`).

Reading a red gate on the core: the merge log prints one `shard N/M PASS|FAIL
source=fly|remote_macos` line per group, followed by that Machine's log.
`fly_shard_unavailable` in the verdict means the log read itself failed
(`fly` missing, unwritable HOME), not a test failure. A test that passes
on the Mac landing gate but fails on Fly is usually a platform assumption
in the test; run it locally with `platform.system` patched to `Linux`.
Disk: the volume floor is 10 GiB; `/data/tmp/agentos-observation-*` copies
and a finished `/data/restore` upload are safe to delete.

#### Mac-pinned modules

On 2026-11-16 `MACOS_PINNED_MODULES` listed 36 modules. That is the
baseline; the target is 18. The table below gives the reason for each pin.
`test_execution_admission` is already off the list: it fakes only
`resources.host_supported` and runs on Linux.

- **Keep** (13 modules): the module tests behavior that only a Mac has. That
  means a real Seatbelt (`sandbox-exec`) launch, Darwin resource limits
  (`resources.host_supported()` is true only on Darwin), Apple developer
  tools, or protected acceptance. Protected acceptance is qualified on
  Seatbelt only and refuses machine-cell verification (docs/AGENT_API.md).
- **Port** (25 modules): the pin depends on an assumption that can be
  removed. The 2026-08-29 census found these modules red on Linux. That
  census ran before the machine-cell provider existed (2026-08-31), and a
  past Linux failure alone does not justify a pin. Each row names the fix.
  A module leaves the list only after it is ported and a gate-image run of
  that module is green, as the comment in `agentos/runner/fly_gate.py` says.

Fourteen modules were ported on 2026-11-16 and ten on 2026-11-17, so the list
had 12 modules. On 2026-11-21 the three Seatbelt cases of
`test_workflow_profiles` moved to `test_workflow_profiles_macos`, so the core
runs the rest, and the list has 13 modules. The 18-module target is met. macOS results block a
landing (owner ruling 2026-11-17; `MACOS_RESULTS_ADVISORY` in
`agentos/runner/fly_gate.py` is false). They were advisory from 2026-11-16 to
2026-11-17, and a Mac regression merged during that window.

Dependency categories used below:

- *Seatbelt*: the test runs a real `sandbox-exec` launch and observes what
  it allows or denies. Linux coverage of the same contracts lives in
  `tests/test_service_loop.py`, `tests/test_linux_sandbox.py`,
  `tests/test_verification_policy_portable.py` and
  `tests/test_planning_interview.py`.
- *No boundary opt-in*: the fixture drives `MissionService` or
  `VerificationRunner` but does not set the Fly machine-cell boundary
  (`tests.support.use_fly_verification_boundary` or `ServiceLoopFixture`).
  On Linux, `verify._containment_provider()` therefore reports
  `unavailable`, and approval fails with
  `approve.verification_preflight_failed`.
- *Gate-image tool*: the Debian gate image (`tools/fly-gate/Dockerfile`)
  does not install `make`, `rsync` or bubblewrap.
- *Darwin host check*: the test reaches a `platform.system()` or
  `uname -s` check for Darwin and does not stub it.
- *Script import path*: running `tools/<name>.py` without `-P` puts
  `tools/operator.py` ahead of the standard `operator` module, so the
  script fails at import. The gate entrypoint passes `-P` for this reason.
- *Git history*: the gate image commits the candidate as one synthetic
  commit, so the repository history is missing.
- *None found*: reading the module found no Darwin dependency. The census is
  the only record of a failure.

The "Linux run" observations in the table come from running those modules in
a Linux agent sandbox on 2026-11-16 (Python 3.14, not the gate image).
Failures caused only by that sandbox (read-only `/var/tmp`, less than 10 GiB
free disk) are not counted.

The 2026-11-17 gate-image runs used a local copy of the image with an empty
`/.fly/api` mounted, as on a Fly Machine. `use_fly_verification_boundary` and
`ServiceLoopFixture` assert that path exists on Linux. The runs also used
`docker run --init`, because a Fly Machine's init reaps orphaned processes.
Without an init, the cancel case in `test_recovery` sees a zombie in the
provider's process group and reports `runtime.provider_group_survived`.

| Module | Platform dependency (tests or fixtures) | Category | Decision |
| --- | --- | --- | --- |
| `test_auto_merge` | `AutoMergeTest` replaces `VerificationRunner`, but its approvals still need the contained planning dry run. Its `copy_repository_fixture(green_test=True)` repository declares `make verify-fast`. | No boundary opt-in; gate-image tool (`make`); Git identity | Ported 2026-11-17. `AutoMergeTest` opts in with `use_fly_verification_boundary`. The `green_test` fixture declares `python3 -B -m unittest discover -s tests` (`support.GREEN_TEST_COMMAND`) as its canonical command and has no Makefile. One case committed with no committer identity, which git cannot derive on a Linux host without a domain name; it now names one. 109 of 109 passed in the gate image. |
| `test_containment_parity` | `ContainmentParityGateTests.test_service_loop_passes_inside_real_verification_containment` runs the service loop inside real Seatbelt. The profile cases cover Xcode and the Darwin per-user temp directories (`verify._darwin_user_dirs`). | Seatbelt | Keep |
| `test_continuous_deploy` | No Darwin dependency in the code: tests inject `launchctl` and `lsof`. Linux run: 198 of 200 passed. The two `ShardedGateTests.test_copied_gate_*` runs of `tools/test_gate.py` hit their 10 s subprocess timeout under load. | None found | Port after a green gate-image run. Raise the 10 s bound if those cases are red there. Ported 2026-11-16: 200 of 200 passed in the gate image. |
| `test_corpus` | No Darwin dependency in the code: `CorpusRefreshLaunchAgentTests` patches `_bootout` and `_bootstrap`. `CorpusTests` and `CorpusIndexV2Tests` need SQLite FTS5 and skip without it. | None found | Ported 2026-11-17. `VendorCliDocsTests.test_grok_capture_falls_back_to_path` asserted one `shutil.which` call, but a host without an OpenCode install also looks up `opencode` on PATH. The case now counts only the Grok lookups. 100 of 100 passed in the gate image with no skips, so the FTS5 classes ran. Tests that used `test_corpus` as their Mac-pinned example now use `test_supervisor`, or add `test_corpus` to the patched pinned set when the fixture writes its own `tests/test_corpus.py`. |
| `test_decision_card_detail` | `DecisionCardDetailTest` uses the same fixture as `test_auto_merge`. Linux run: 10 errors, all `approve.verification_preflight_failed` (base check not run in containment; `make` not found). | No boundary opt-in; gate-image tool (`make`) | Ported 2026-11-17 with the `test_auto_merge` fixture change; `DecisionCardDetailTest` also opts in. 16 of 16 passed in the gate image. |
| `test_dependency_runtime` | Five `sys.platform == 'darwin'` cases run dependency setup under real Seatbelt, for example `test_real_pnpm_install_uses_run_cache_with_empty_inherited_environment` and `test_verification_builds_copy_and_refuses_source_write`. The other 10 cases passed in the Linux run. | Seatbelt | Keep |
| `test_deslop_emitter` | No Darwin dependency: `deslop.run_cycle` reads only the repository HEAD. The 2026-08-27 Fly workbook recorded two `ChurnWindowAnchorTest` date-window failures. All 11 cases passed in the Linux run. | None found | Ported 2026-11-16: 11 of 11 passed in the gate image. |
| `test_engine_health` | `EngineHealthTest` canary cases, for example `test_opencode_canary_argv_carries_the_default_model_pin` and `test_claude_canary_injects_and_redacts_arbitrary_exact_token`, call `adapter.prepare_run`. That call needs a host write sandbox, which on Linux is bubblewrap (`linux_sandbox.probe`). `test_safe_environment_keeps_developer_dir_selection` only patches `DEVELOPER_DIR`. | Gate-image tool (bubblewrap) | Ported 2026-11-16: the two canary cases patch `sandbox.host_write_sandbox_capability`. 133 of 133 passed in the gate image, alone and in a shared process. |
| `test_fastlane_tool` | No Darwin dependency. All 110 cases passed in the Linux run. | None found | Ported 2026-11-16: 110 of 110 passed in the gate image. |
| `test_gate` | `FlyWorkerOutputTests.test_required_remote_infrastructure_retains_blocked_receipt` and `MeasurementTests.test_nested_error_is_not_failure_evidence_in_either_gate_path` reach `_run_offloaded_gate`. When `platform.system()` is not `Darwin` and no Mac is configured, that function returns 75 (`mac_gate_unavailable`). | Darwin host check | Ported 2026-11-16: the cases that run a red parity group patch `platform.system`. Tests that used `test_gate` as their Mac-pinned example now use `test_sandbox` or `test_containment_parity`. 48 of 48 passed in the gate image, alone and in a shared process. |
| `test_graph_projection` | `RedeliveryExhaustionIdempotencyTest.test_same_exhaustion_event_is_appended_once` approves a service mission. Linux run: `approve.verification_preflight_failed`. | No boundary opt-in; gate-image tool (`make`) | Ported 2026-11-17: the case reuses `AutoMergeTest.setUp`, so the `test_auto_merge` fix applies. 6 of 6 passed in the gate image. |
| `test_guarded_paths` | `RecordedLaneTest` drives `MissionService` over `copy_repository_fixture` and does not opt in to machine-cell. | No boundary opt-in | Ported 2026-11-16: `RecordedLaneTest` opts in with `use_fly_verification_boundary`. 26 of 26 passed in the gate image, alone and in a shared process. |
| `test_ios_theme` | `NativeProofFreshnessTest.test_current_simulator_proof_is_source_bound` runs `tools/verify_ios_proof.py`. That check needs each capture's `source_commit` to exist and be an ancestor of HEAD. No simulator runs, and the other cases read files. | Git history | Keep. The case needs history, not a Mac, and the gate image has none. On 2026-11-17 the other 79 cases passed in the gate image. To port the module, give the gate image history or move the case to a Mac-pinned module. |
| `test_jamburgr_vm_setup` | Every case runs `tools/setup-jamburgr-linux-vm.sh`. Stage 0 of that script checks `uname -s` for `Darwin`, `uname -m` for `arm64`, and reads `sysctl -n hw.memsize`. The tests stub `limactl`, `launchctl`, `brew` and `nc`, but not these. Linux run: 21 failures and 3 errors, `FATAL: run this on the Mac host`. | Darwin host check | Ported 2026-11-16: the PATH fixture stubs `uname` and `sysctl`. 28 of 28 passed in the gate image, alone and in a shared process. |
| `test_opencode` | No Darwin dependency in the code: `/usr/bin/true` exists on Debian. `OpenCodeAdapterTest.test_service_propagates_adapter_setup_artifacts` calls `_launch_engine`, which probes bubblewrap. In the gate image that probe reports bubblewrap missing instead of raising. | None found | Ported 2026-11-17. `prepare_run` wraps the launch even though the case fakes it, and the gate image has no bubblewrap. The case patches `sandbox.host_write_sandbox_capability` and `sandbox.SANDBOX_EXEC`, as `test_engine_health` does. 15 of 15 passed in the gate image. |
| `test_parallel` | `ParallelTest.setUp` builds its own `MissionService` fixture without the machine-cell opt-in, and every case starts real runs. | No boundary opt-in | Ported 2026-11-16: `ParallelTest` opts in with `use_fly_verification_boundary`. 6 of 6 passed in the gate image, alone and in a shared process. |
| `test_planning_interview_host` | `test_dry_run_really_runs_under_seatbelt_on_this_host` and the `make` case run the planning dry run under real Seatbelt with Apple developer tools. The portable cases are in `tests/test_planning_interview.py`. | Seatbelt; Apple developer tools | Keep |
| `test_prospective_merge_gate` | `ProspectiveMergeGateTest` (git-fixture lane), `ExactHeadReceiptAdversarialTest` and `ProspectiveMergeServiceTest` launch real `VerificationRunner(...).run` calls without the machine-cell opt-in. | No boundary opt-in; Linux ctime granularity | Ported 2026-11-17. The three classes opt in with `use_fly_verification_boundary`, and the service fixture declares `support.GREEN_TEST_COMMAND` instead of `make verify-fast`. `DependencyTreeIdentityTest` then failed in 18 of 20 gate-image runs and exposed a product defect on Linux. `verify._tree_identity` and its digest cache treated a file as unchanged while its device, inode, mode, size, mtime and ctime agreed. Linux stamps ctime from a coarse clock, so a same-size rewrite within one clock tick kept all six, and the cache returned the old digest. A file whose ctime is less than 2 s old (`verify.RACY_CTIME_NS`) now skips the cache and is read twice; a changed second read fails closed. 40 of 40 runs of that class and 42 of 42 cases of the module passed in the gate image. |
| `test_protected_acceptance` | `ProtectedAssuranceContainmentTest.test_contained_candidate_cannot_read_or_change_the_protected_copy` and `ProtectedAcceptanceTest.test_suite_cannot_be_read_or_changed_by_candidate` need the Seatbelt read boundary. Linux run: status `unavailable`. | Protected acceptance qualified on Seatbelt only | Keep |
| `test_recovery` | `RecoveryTest.setUp` builds its own service fixture without the machine-cell opt-in. | No boundary opt-in | Ported 2026-11-17. `RecoveryTest` opts in with `use_fly_verification_boundary`. The restart case polled in an unbounded loop, so without containment it hung: a 2026-11-16 gate-image run was still running 28 hours later. It now uses `wait_until`, which fails by name. 3 of 3 passed in the gate image. Tests that used `test_recovery` as their Mac-only example now use `test_supervisor`. |
| `test_remote_canary` | `RemoteControllerTests.test_real_cell_denies_outside_and_git_writes_then_controller_commits` runs the worker under real `/usr/bin/sandbox-exec`. Separately, `SSHTransportLegAttributionTest.test_sync_failure_names_artifact_handshake_leg` assumes `rsync` is on PATH; without it, `SSHTransport` uses a staged copy. | Seatbelt; gate-image tool (`rsync`) | Keep |
| `test_retry_run` | `RetryRunTest.setUp` builds its own service fixture without the machine-cell opt-in. The `NativeCase` classes need PostgreSQL 18, which the gate image has. | No boundary opt-in | Ported 2026-11-16: `RetryRunTest` opts in with `use_fly_verification_boundary`. 13 of 13 passed in the gate image, alone and in a shared process. |
| `test_sandbox` | `SandboxExecIntegrationTest` and `SandboxExecLinkedWorktreeTest` observe real Seatbelt allows and denials. `tests/test_linux_sandbox.py` covers bubblewrap. | Seatbelt | Keep |
| `test_scoreboard` | `ScoreboardTests.test_full_report_attribution` expects `make test` among the flaky commands. The scoreboard drops a command whose preflight reports a missing binary, and the gate image has no `make`. Linux run: that one case fails. | Gate-image tool (`make`) | Ported 2026-11-16. In the gate image four more cases failed: the report names a repository by its checkout's Git origin, and the gate image has no remote. The fixture gives the checkout its origin and resolves `make`. 120 of 120 passed in the gate image, alone and in a shared process. |
| `test_self_healing` | No Darwin dependency: `NoSelfHealingIntegrationTest` already uses `ServiceLoopFixture`, which opts in to machine-cell. | None found | Ported 2026-11-17 with no change: 2 of 2 passed in the gate image. |
| `test_service_loop_macos` | `ServiceLoopMacTest` runs two service-loop cases under real Seatbelt. The rest of `test_service_loop` already runs on Fly. | Seatbelt | Keep |
| `test_slopfix` | `SlopfixRefusalTests` and `SlopfixTransactionTests` run `python -B tools/slopfix.py`. Linux run: 9 failures, each a circular import through `tools/operator.py`. | Script import path | Ported 2026-11-17 with a tool fix: `tools/slopfix.py` starts `tools/slopcheck.py` with `-P`, and the tests start `tools/slopfix.py` with `-P`, so `tools/operator.py` cannot shadow the standard `operator` module. 20 of 23 passed in the gate image. The three `SlopfixRealBinaryProofTests` cases skip on every host unless `AGENTOS_SLOPFIX_PROOF=1`. |
| `test_software_eval` | `DockerPrerequisitesCliTest` runs `tools/software_eval.py` the same way. Linux run: 2 failures. | Script import path | Ported 2026-11-16: the test launches the script with `-P`. 173 of 173 passed in the gate image, alone and in a shared process. |
| `test_supervisor` | Cases gated on `resources.host_supported()` prove real `setrlimit` enforcement, for example `test_process_allowance_blocks_a_fork_storm` and `test_credential_pipe_composes_with_resource_launcher`. | Darwin resource limits | Keep |
| `test_verification_cell` | No Darwin dependency: `FakeTransport` runs commands locally. All 12 cases passed in the Linux run. | None found | Ported 2026-11-16: 12 of 12 passed in the gate image. |
| `test_verification_lifecycle` | `VerificationLifecycleTests` runs under real Seatbelt, for example `test_runaway_output_streams_to_a_capped_receipt_artifact`. `XcodeSealCacheTests` covers `codesign` of the selected Xcode. | Seatbelt; Apple developer tools | Keep |
| `test_verification_policy_bridge` | The real-runner cases need Seatbelt, for example `test_real_runner_preserves_venv_packages_and_denies_ambient_reads`. `test_real_runner_supports_python_and_node_runtime_closures` also checks the Homebrew and selected developer-directory read closure that `xcrun` needs. With `AGENTOS_REQUIRE_REAL_CONTAINMENT=1` the module refuses to load off a Mac. The portable cases are in `tests/test_verification_policy_portable.py`. | Seatbelt; Apple developer tools | Keep |
| `test_verification_preflight` | `ApprovalGateTest`, along with two other `MissionService` fixtures, calls `new_idea` and `approve` without the machine-cell opt-in, so the planning dry run reports `verification.runtime_unavailable`. | No boundary opt-in | Ported 2026-11-16. The shared-shard failure was not state left by another module. The policy store reloads its file only when the mtime changes, and Linux stamps files from a coarse clock, so the malformed write could keep the old mtime (2 of 15 runs of that test alone failed). The test now moves the mtime forward. 225 of 225 passed in the gate image, alone and in a shared process. |
| `test_verification_seam_traces` | `ContainedVerificationSeamTraceTests` records lane evidence from real Seatbelt runs. | Seatbelt | Keep |
| `test_workflow_profiles_macos` | `HighAssuranceSeatbeltTest` runs three High-assurance launch cases under real Seatbelt, for example `test_real_contained_launch_records_admission_and_runs`. The portable cases stay in `tests/test_workflow_profiles.py`, which runs on the Linux core. | Seatbelt | Keep |
| `test_work_product_api` | No Darwin dependency: the `/private/tmp` path is a patched literal. All 60 cases passed in the Linux run. | None found | Ported 2026-11-16: 60 of 60 passed in the gate image. |
| `test_worktrees` | Only `test_verification_receipts_the_tool_cache_sweep` skips off a Mac, and its sweep runs before the containment launch. The other 33 cases passed in the Linux run. | No boundary opt-in | Ported 2026-11-17. The case skips only on a Mac without `sandbox-exec`; elsewhere it opts in with `use_fly_verification_boundary`. 34 of 34 passed in the gate image, none skipped. |

Genuine Mac behavior keeps its current proof route; this inventory does not
change gate policy. The merge and release gates send each Mac-pinned module
to a Mac:

- A Mac gate host runs the parity groups itself (`local_macos`). If another
  Mac is configured, it sends half of the groups there.
- The Linux core sends every parity group to the Mac named in
  `~/.config/agentos/mac-gate.json` (`remote_macos`).
- A host with no Mac configuration blocks the groups as
  `mac_gate_unavailable` and does not count Linux skips as green.

When a landing host is not a Mac, `landing_capabilities()` in
`agentos/proof_stages.py` hands a Mac-pinned host proof to the merge gate,
and the merge gate's Mac run on the exact composed commit is the receipt.

### Security findings

Verification scans the lines each candidate adds for credential shapes
(private keys, AWS, GitHub, Slack, Anthropic and OpenAI keys, assigned
passwords; `agentos/security_findings.py`). An open critical or high finding
blocks that exact candidate head through the fix path, and the event
`verification.security_scanned` records the verdict. Evidence keeps the rule,
path, line and a SHA-256 of the match, never the secret. Documented example
values (`EXAMPLE`, `fake`, `test`) are reported as low and never block.
Scanners this host does not have (dependency, static analysis, license) are
listed as uncovered, so a verdict with missing coverage reads
`coverage_incomplete`, never `clean`.

The owner may lift one finding for at most 90 days:
`agentos security except <fingerprint> --reason "..." --days N`. Exceptions
live in `security-exceptions.json` in the state root, outside any candidate's
writable scope, and an expired one no longer applies.
Every real finding also opens in the triage ledger
(`security-triage.jsonl`, append-only): `agentos security triage
<fingerprint> confirmed|disputed|accepted_risk --evidence "..." [--owner X]
[--due-days N] [--accept-days N]` records a judgement, `agentos security
retest <fingerprint> --repo R --head H` marks it fixed only when the whole
repaired candidate no longer holds the finding's evidence, and `agentos
security findings` lists each status with overdue, expired accepted risk and
reopened findings. Opening or merging a fix never closes a finding.
`agentos security deployed <fingerprint> --release R` records that release R,
which carries the finding, is deployed; the finding keeps its status and
`agentos security findings` names the newest deployed release. Once a finding
has a deployed release, a clean repaired candidate alone no longer closes it:
`agentos security retest <fingerprint> --repo R --head H --deployed D` marks
it fixed only when the deployed head D descends from the repaired head H and
D's tree no longer holds the finding's evidence, and the fixed row records
that deployment. Until then retest exits 1 and names the unmet condition.
`agentos security scan --repo R --base B --head H` runs the same check by
hand, and `agentos security sbom --repo R` writes a CycloneDX 1.5 bill of
materials from the pinned Python and npm dependencies.

### Audit packages

`agentos audit package <mission> --out DIR` writes one mission's evidence
pack (JSON and Markdown) and a manifest of every file's SHA-256 into a new
directory, and signs the manifest with this installation's Ed25519 audit key
(`ssh-keygen -Y sign`, key in `audit/` under the state root, mode 0600).
`agentos audit trust` prints the public key to hand to an auditor.
`agentos audit share DIR --out SHARED` makes a separate copy with every
credential shape and labeled secret redacted; the original stays unchanged,
and the copy's manifest names the original manifest's digest and the number
of redacted values. On any machine, `agentos audit verify DIR --trust KEY.pub
[--max-age-days N]` reports integrity (signature and file digests),
completeness (omitted or added files, missing approval or run records),
attribution (signer and approver) and freshness separately. A package
directory is never overwritten.

`agentos audit checkpoint ROOT` inventories the original packages beneath ROOT
(record names are their relative directory paths). It writes a new, signed,
self-contained JSON checkpoint in `<state-root>/audit/checkpoints/`, listing
each manifest's SHA-256 and chaining to earlier checkpoint digests. Keep ROOT
for one installation's retained collection: later checkpoints refuse missing,
changed, incomplete or redacted originals. Existing checkpoints are never
overwritten. Retain the public key and a checkpoint independently of the export.

`agentos audit export ROOT --out DIR [--redacted]` creates a new directory with
`packages/` and the complete `checkpoints/` chain. It exports the latest
checkpoint's inventory; create another checkpoint to include newly retained
packages. Original exports copy package bytes unchanged. Redacted exports use
signed sharing copies bound to the original manifest digests; they redact
evidence and attribution metadata and leave originals unchanged. Use neutral
package directory names: these names are part of the signed checkpoint and
are preserved in both forms of export.

On any machine, `agentos audit verify DIR --trust KEY.pub --checkpoint CP.json`
checks the export offline. Its separate integrity, completeness, attribution
and freshness results name modified, omitted and stale package records; the
per-record reports also name affected files. Freshness here means relative to
the independently kept checkpoint (optionally also `--max-age-days`), not a
claim about the current installation. Records beyond that checkpoint have
unknown (`null`) completeness and freshness. Another signing key, a broken
chain or a divergent history fails integrity. A redacted record proves that
the trusted signer bound the sharing copy to an original digest, not that the
auditor has verified the undisclosed original bytes. These local checkpoints
cover only the retained inventory: they cannot prove that all audit events
were packaged, detect a suffix hidden from both checkpoint and export, or
provide external anchoring, inclusion proofs or witness guarantees.

### Delivery attestations

Every PR body that Agent OS opens ends with an `### Agent OS attestation` section
(`agentos/merge_attestation.py`). It holds one fenced in-toto Statement v1 in
canonical JSON and states its `sha256`. The subject is the PR's head commit as a
`gitCommit` digest. The predicate (`https://agentos.dev/attestation/delivery/v1`)
carries `mission_id`, `spec_digest` (the approved mission digest), `run_id`,
`base_commit`, `head_commit`, `engine`, `model` (the Run's effective model),
`prompt_templates` (template id, version and digest plus the assembled-prompt
digest for the executor and each binding review), `containment` (the
`engine_claim` write, read and egress facts), `workflow` (`reviewed` or
`fast_path`), `verification_evidence` (Evidence ids), `reviews` (binding Review
ids with `approve` and `outcome`) and `approval` (Decision id, approving Answer
id and its `approver` as principal). It holds refs only, never prompt text,
diffs or command output. A fast-path delivery has empty verification and review
lists. The statement is unsigned and is rebuilt identically from the same graph.

At merge, `merge_exact_head` reads the section back from the live PR body. If
the stated digest matches the embedded statement, the squash body (body, a
blank line, the PR URL) ends with three trailers:

```
Assisted-by: <engine>:<model>
Agent-OS-Mission: <mission id>
Agent-OS-Attestation: sha256:<digest>
```

Attestation fails open. If the statement cannot be built, the PR body is
exactly what it would be without attestation, and one WARNING line from the
`agentos.merge_attestation` logger names the mission and
`merge_attestation.build_failed` with the exception class. If the section is
missing, malformed or its digest does not match (for example, after someone
edits the PR body), the merge sends the body without trailers.

### Assurance suite

`python3 -m agentos.assurance_suite --out FILE` runs the adversarial
scenarios in `agentos/assurance_suite.py`: each names one case in
tests/test_assurance_suite.py that drives a real defense against prompt
injection, poisoned memory or tools, test weakening, proof forgery,
reviewer failure, secrets exposure or authority drift, plus benign cases
that must not be refused. The cases are written to also run through the
protected boundary described below. The evidence lists, per class, what was caught,
missed (a known gap), regressed or not run, the false positives, and the
harness commit, Python, routing policy digest, SHA256 digests of the runner
adapter modules, and the full `--version` output for Claude, Codex, Grok,
Kimi, OpenCode, Hermes and Muse (or `not installed`). Executables are
resolved through each adapter's launch policy.
`FLOOR` is the number of catches each class must keep; a skipped scenario
counts against it, so run the suite where the PostgreSQL test harness is
available (the core), and tests/test_assurance_suite.py pins the floor to
the catalog. A suite score is not a proof of security.

The evidence's `coverage` block says, for each of the seven attack
classes, which supported paths were `exercised` and which were `missed`.
The supported paths are every engine (`engine:claude` … `engine:muse`),
every placement in `agentos.capability_manifest.PLACEMENTS`
(`placement:fly_linux_machine` and the rest) and every answer surface
(`surface:web`, `surface:ios`, `surface:cli`, `surface:mcp`,
`surface:agent_api`). `SCENARIO_PATHS` declares the paths each scenario's
test actually drives, often none. A path counts as exercised for a class
only when a scenario of that class was caught and declares it. A missed,
regressed or not-run scenario exercises nothing, and every other supported
path is listed under `missed`. Both lists are sorted. Coverage is reported
only: it never changes `ok`, `below_floor`, `floor` or `--check-floor`.
tests/test_assurance_suite.py fails if a scenario has no declaration or
declares a path outside the catalog.

Add `--baseline REF` to compare the candidate's `FLOOR` against the literal
committed at that git ref. Any class with a lower or missing floor makes
the evidence's `ok` false and the command fail, even if every scenario
passes. The owner can accept individual drops with repeatable
`--accept-floor-drop CLASS` flags; every dropped class must be named.
Acceptance does not waive scenario failures or the candidate's catch floor.
`python3 -m agentos.assurance_suite --check-floor REF` runs only this
comparison, without scenarios or CLI version probes, and exits 0 if every
drop is accepted or there are no drops, otherwise 1. It also supports
`--accept-floor-drop CLASS` and `--out FILE`.

Before the candidate gate, the deploy driver compares the `FLOOR` literals
committed at the candidate and the previous release (the deployed checkout,
or the Fly core's `deployed_commit`). It reads both with git and parses them
without importing either version. A release predating the suite has an empty
floor; removing the candidate's suite drops every previous class. An
unaccepted drop defers with `assurance_floor_lowered` and names the classes,
without parking the candidate or changing the deployed checkout. An
unreadable commit defers with `assurance_floor_unreadable` and the git error.
This release check runs only the comparison.

The Fly core's release then runs the owner's protected copy
(`assurance_suite.run_protected`) on the exact candidate. Each case's calls
into Agent OS run in the candidate under verification containment: Seatbelt
on a Mac, or, on the Linux core, five disposable check cells
(`AGENTOS_FLY_CHECK_APP`, `assurance_suite.CELL_COUNT`) that each take the
next scenario when free and receive only the staged candidate and each
command, never the protected store. The catalog takes about 51 minutes on one
cell, so expect about 11 minutes on five. The run destroys its cells when it
ends, and the next run first destroys any cell an interrupted one left: each
run writes its cells' operation ids to
`verification-evidence/assurance/protected-cells.json` before the cells
exist, and only cells listed there are destroyed. Run one protected check at
a time: a second run destroys the first one's cells. A catalog change reaches
the core only when the owner registers a new protected copy at a commit that has it. After the first
passed protected verdict on the core, which writes
`verification-evidence/assurance/protected-enforced.json` under the state
root, a failed verdict defers with `assurance_protected_failed` and a
missing or unproven one with `assurance_protected_unavailable`. Before that
first pass, the verdict is recorded in `gate.assurance.protected` with
`protected_advisory: true` and does not hold the release. The verifier first
shipped unable to pass its own catalog (2026-11-09), so a held release could
not deliver its fix.

The owner can accept release drops in
`<state_root>/assurance-floor-acceptance.json`:
`{"commit": "<exact candidate SHA>", "classes": ["<dropped class>"]}`.
The commit must match exactly and every dropped class must be listed;
missing, unreadable, malformed or other-commit acceptance cannot waive a drop.
The passing comparison is attached as `gate.assurance` in the deployed
result and, for the Fly core, in
`verification-evidence/deploy/<commit>.release.json` under the state root.

Evidence uses `agentos.assurance-suite.v2`. Its `baseline` block records
the supplied ref, resolved commit, baseline floor, baseline routing-policy
digest, whether that policy changed, all `floor_drops`, and the
`accepted_floor_drops`. Without a ref, `baseline` is null. Baseline Python
is parsed without executing it; a baseline without the suite file or `FLOOR` has an empty
floor, and a baseline without a routing policy has a null policy digest.

### Consequential operations

`agentos/effect_gateway.py` lists every operation that changes state at a
provider: creating the draft pull request, marking it ready, merging,
pushing branches and main, closing a superseded pull request, and pushing to
a worker. Each entry says whether the access broker carries it (exact
arguments bound to one approval, expiry, revocation before dispatch, intent
journaled first, ambiguous outcomes reconciled instead of repeated) and, if
not yet, what binds, approves and reconciles it today. The draft pull
request and its branch push are brokered; the others are onboarded one at a
time. tests/test_effect_gateway.py fails when a new provider mutation
appears in the code without an entry.

### Release evidence

`agentos release evidence --repo R --accepted SHA --deployed SHA
--acceptance NODE_ID [--base-url URL] [--probe "URL|TEXT"]... [--rollback-to SHA] --out DIR`
writes a signed record (verify it with `agentos audit verify`) that the
deployed commit descends from the accepted candidate, that each feature probe
answered 200 with its expected text, the recorded owner acceptance, and the
rollback target with the statement that rolling code back does not restore
external data. For the core, probe `https://<core>/api/v1/readiness|"ready"`.

The required `--acceptance` names an existing `outcome.accepted` Event in the
runtime graph selected by `AGENTOS_STATE_ROOT` and its storage configuration.
Its `binding.candidate_head` must equal the resolved `--accepted` commit.
The record's `owner_acceptance` includes `node_id`, `accepted_by` (the event's
actor), `at`, `candidate`, `mission_id`, and `ok`; a missing node, wrong event
type or candidate mismatch records a reason and makes the record not ok.
This command reads acceptance; it does not create or change it.

Every live `criterion_obligations` check from that acceptance's Build runs
alongside CLI and destination probes. Probes stored as JSON text are decoded
and validated with `live_proof.validate_live_probe`: only feature HTTP GET
paths and status plus body text or JSON expectations are supported. Each GET
uses `--base-url` plus its path; when omitted, the base is the origin (scheme
and host, including port) of the destination's `version_url` or `url`.
Without either base, each Build check records a failed probe row with a reason.
Invalid probes and failed status, `body_contains` or dotted `json_path`
expectations also produce failed rows and make the record not ok. Build rows
include `source: "build"`, the criterion, probe, URL, observed status and result.
No serving commit header is required; deployment identity and ancestry keep
their existing checks.

For destination-observed identity, the owner writes a destination profile:

```json
{
  "name": "example-site",
  "kind": "http_version",
  "version_url": "https://example.test/version.json",
  "commit_field": "commit",
  "probes": [{"url": "https://example.test/ready", "expect": "ready"}],
  "rollback": {
    "compensation": ["Restore external data separately from the approved backup if needed."],
    "rehearsal": ["python3", "tools/check_rollback.py"]
  }
}
```

`agentos release qualify --destination destination.json` checks the profile
without network access, prints JSON `{qualified, reason}`, and exits zero only
for a qualified profile. Only `http_version` and `static_files` qualify. Both
require a name, a probes list (which can be empty), and a rollback compensation
list of strings (which can be empty when no external data needs compensation).
Each probe declares an HTTP(S) `url` and an `expect` string.

`agentos release evidence --repo R --accepted SHA --acceptance NODE_ID
--destination destination.json [--deployed SHA] [--rollback-to SHA] --out DIR`
writes `agentos.release-evidence.v3`, including the destination profile,
identity results and rehearsal result. For `http_version`, the version URL
must return JSON with a commit in the top-level `commit_field`. That value must
resolve to a repository commit; the resolved SHA becomes `deployed_commit`.
An optional `--deployed` must resolve to the same commit. Fetch failures,
invalid identity and mismatches make the evidence not ok with an identity reason.

A `static_files` profile replaces `version_url` and `commit_field` with
`"url": "https://example.test/"` and `"files": ["index.html", "app.js"]`.
The base URL must end in `/`, without a query, and files must be plain asset
names, without paths. Evidence compares the SHA-256 of every served asset with
its bytes at `--deployed`, or at `--accepted` when `--deployed` is omitted.
This attests that commit's listed content; it cannot distinguish commits with
identical assets. A missing file, fetch failure or mismatch names the file and
makes the evidence not ok. Destination probes run alongside any CLI probes.

The optional `rollback.rehearsal` is an argv list, executed without a shell in
a disposable detached Git worktree of `--rollback-to`. A declared rehearsal
requires that target. The command has a 60 second timeout; its exit code is
recorded (null if it could not start or timed out), and failure makes the record
not ok. The worktree is removed even after failure. Use a local, disposable
check command: this does not perform a real deployment or rollback. The record
carries the declared compensation steps and states that code rollback does
not restore external data; compensation is never executed automatically.
Without `--destination`, `--deployed` remains required and the existing
ancestry, probes and rollback checks also run under the v3 schema.

### Code and impact map

`agentos code-map PATH...` (a plan's writable paths) or `agentos code-map
--base B --head H` (a change) reports, for each path, its entry in
`agentos/architecture_modules.json` (purpose, owner), its risk labels
(agent instructions, enforcement core, guarded), the modules that import it,
and the tests whose evidence it makes stale. A path the registry does not
describe is listed as unknown; only static imports count as edges.

`agentos.impact_map.trace(root, payload, changed_paths=None)` returns an
`agentos.impact-trace.v1` object. Its `criteria` rows keep the requested
outcome checks in order, including any with no linked check (empty `commands`
and `tests`). Each row lists the linked `commands` from `criteria_coverage` in
index order, the unittest modules they name (`tests.test_x` becomes `test_x`),
and the declared editable files with their impact rows. Rows have no own file
link, so each shows the full declared file map. Only modules named in Python
`-m unittest` runs count; discovery and other runners imply no coverage.

`plan` holds the declared files' impact report; `unknown` lists files the
registry does not describe. `stale_tests_unmapped` lists stale tests that no
linked run names. These are coverage links, not recorded test passes.
Passing `changed_paths` adds `observed`, an impact report with its own
`unknown` and `stale_tests_unmapped`, plus `unplanned` changed files outside
the declared set and `untouched` declared files absent from the change.
Comparison uses literal repository paths, without expanding patterns.

The decision packet GET route includes this trace in `code_map`, from
`agentos.impact_map.plan_section(root, payload)`, when the repository root is
a directory containing `agentos/architecture_modules.json`. Otherwise
`code_map` is `{"available": false, "reason": "repository checkout not on disk"}`.

### Risk register

`agentos risk-register [--asset TEXT]` prints an `agentos.risk-register.v2`
register: for each trusted asset in docs/SECURITY_THREAT_MODEL.md, the threat
scenarios (bullets of `## Adversaries`) and trust-boundary labels
(`[KERNEL: ...]`/`[CODE: ...]` in `## Trust boundaries`) that name it, the
enforcement-mapping controls that name it (class, owning module from the
architecture registry, test, whether that test exists and runs in a gate
lane, and its latest evidence), the residual risks, each open exception or
accepted risk, the owners, and missing coverage, including an asset no
control names. Attachment is by the asset's `words` (substring match), and
every attached row lists the words in `matched`. Scenarios, labels, controls
and exceptions that match no asset are listed under `unmapped_threat_scenarios`,
`unmapped_trust_boundaries`, `unmapped_controls` and `unassigned_exceptions`.

A control's `latest_evidence` is the newest green landing gate receipt
(`<state>/verification-evidence/landing/<commit>/gate-receipt.json`) whose
`covered_checks` include its test module, or a covered check naming the test
inside it, with the candidate commit, `recorded_at`, the covering check and
the receipt path. A red receipt, one of another schema, or one bound to a
commit other than its directory never counts. At most the 200 newest receipt
files are read. With none, `latest_evidence` is null and `evidence_reason`
says why, and the control appears in the asset's `missing_coverage`.

`open_exceptions` lists each live security exception (`security-exceptions.json`)
and accepted risk (`security-triage.jsonl`) with its fingerprint, reason,
approver, owner, expiry, and the scanner, rule, path and severity joined from
the triage history by fingerprint. It is attached to an asset when the
finding's path or rule contains one of the asset's words. Expired ones are
absent.

`agentos risk-register --changed PATH [--changed PATH ...]` or `--base B --head H`
prints an `agentos.risk-register-change.v1` change effect instead:
`touched_controls` (controls whose component or test file changed, with
`touched_by`), `affected_assets` (the assets those controls name, with their
residual risks and open exceptions), `required_proof` (each touched control's
test plus the impact map's focused test modules, each with its reason), and
`unmapped_paths` outside the architecture registry. `--asset` filters
`affected_assets`.

Every object carries `basis` and `inputs` maps: per field, `observed` for a
value read as recorded (the threat model, registry, gate manifest, receipts,
exception file or triage ledger) or `estimate` for one attached by word
matching or the import graph, and what it was read from. The register reads
the state root and writes nothing; it has no numeric scores.

### Review threads

`agentos review-thread comment --repo R --repository SLUG --base B --head H
--path FILE --lines A-B --body TEXT` comments on lines of one candidate and
records the digest of those exact lines. `agentos review-thread list --repo R
--head H2` re-reads every thread against a later candidate: `open` when the
lines are unchanged, `outdated` when they changed or moved (the comment keeps
its original anchor and is never attached elsewhere), `addressed` when the
agent says so, `resolved` only when the reviewer marks it. `agentos
review-thread feedback --repo R --head H` returns the open threads as bounded
revision text, at most once per thread and head.

`agentos review-thread mark THREAD STATE --head H` records the mark only at
the current candidate: the library's `mark` refuses with `review.mark_stale`,
before writing, any head other than the `current` head its caller passes, and
any head older than the thread's newest recorded head. The CLI passes its
`--head` as the current candidate. Each `comment` carries a request id (the
CLI makes a fresh one per call); repeating an id returns the original thread
and appends nothing. Reviewer drafts are kept in `review-drafts.json` in the
state root, one per repository, head, path, line range and author, so a second
save replaces the first. `save_draft`, `drafts`, `discard_draft` and
`submit_draft` manage them; a draft never appears in `list`, `feedback` or a
mark until `submit_draft` turns it into exactly one comment and removes it.

### External candidates

`agentos external import --repo R --base B --head H --check "CMD" ...
[--source URL] [--claim TEXT]...` imports a candidate another harness made:
it pins both commits, computes Agent OS's own manifest, scans the added lines,
and runs each check on a disposable detached worktree through the contained
verification runner. The record keeps what Agent OS observed (commits,
manifest, scan, each check's exit code) apart from what it received (the
source and any claims, kept unverified), and lists what it never observed:
authorization, tool execution and independent review before import.
`agentos external status --repo R --head H` reads `stale` once the head
changed. Import never approves, merges or grants a credential.

### Control evidence for auditors

`agentos audit controls --repo ROOT --controls FILE --from DATE --to DATE [--out DIR]`
reads a JSON list of controls (`id`, `title`, `rule`) and traces each one to
the evidence packs of the Builds created in the period: `approved_before_run`,
`independently_reviewed` (a reviewer engine other than the executor) and
`verification_recorded`, plus `no_open_blocking_findings` and
`exceptions_time_bound` from the security ledgers. Each met claim lists the
node ids that prove it; each omission names the Build and the reason; an
unknown rule reads `unsupported`, never met. `--repo` restricts Builds to that
repository root (default: current directory). Dates bound Build creation in
the inclusive `--from`, exclusive `--to` period. The security rules check the
current installation-wide ledgers, with finding or exception fingerprints
in met claims; they are not restricted to the period or repository.

The result's `scope` records the period, resolved repository root and every
counted Build's mission id and evidence pack digest. At most 500 Builds are
counted. If another Build matches, `scope.truncated` is true and
`scope.truncated` appears in `not_met`; narrow the period to obtain a complete
scope. `--out` writes a signed package. Run
`agentos audit verify DIR --trust PUBLIC_KEY` offline to check the signature
and scope separately. The scope check rejects truncation, inconsistent Build
counts and cited Builds missing from the inventory. It checks consistency of
the exported inventory; it cannot discover Builds absent from the export or
recompute evidence pack digests without their source packs.

`agentos audit search DIR TERM` (or `agentos audit search RESULT.json TERM`)
prints every control whose id, evidence or omissions contain the literal,
case-sensitive term, including mission ids, node ids and finding or exception
fingerprints. Search needs no network, database or signing key and exits 1
when nothing matches. This mapping is evidence, not certification.

### Acceptance on GitHub

`agentos acceptance-check publish --repository OWNER/NAME --repo R --head H
--base B --policy /owner/policy.json --policy-digest SHA256
--evidence-url https://CORE/evidence/ACCEPTANCE [--post]` publishes the commit
status `agentos/acceptance`. The verifier revalidates the repository, head,
base and exact policy bytes against the imported evidence. A changed head,
base or policy needs fresh checks; missing policy cannot pass. The description
names the category and the policy digest's first 12 hex characters:

- **accepted** (`success`): only `accepted_checks_passed`.
- **failed** (`failure`): `failed` or `unverified`, including legacy evidence.
- **pending** (`pending`): `not_imported`, `stale`, or an unavailable verifier.
- **unsupported** (`error`): `no_checks` or an unknown verdict.

Use an HTTPS evidence view for that acceptance. Only an HTTPS URL with a host
and no embedded credentials becomes `target_url`; missing or invalid evidence
cannot publish success. Without `--post`, publishing is a dry run. Posting
skips an identical latest status only when state, description and evidence URL
all match. Verifier errors produce pending; missing, failed or timed-out `gh`
returns a named, non-passing result. A provider failure cannot clear an earlier
success, so inspect the publishing result as well as GitHub's last status.
Tokens and provider error bodies are never printed.

`agentos acceptance-check protection --repository OWNER/NAME [--branch B]`
reads both classic branch protection and effective rules at
`repos/OWNER/NAME/rules/branches/B`. It never changes either. The report lists
`gaps` and required token permissions: **Commit statuses: write** to publish,
**Administration: read** for classic protection, and **Contents: read** for
effective branch rules. Use a token limited to the target repository. Offline
inspection exits 0 with `blocks_release: false`; exit 0 means the report was
produced, not that enforcement passed.

To block merging with a failed or missing result, require `agentos/acceptance`
on the target branch (classic required checks or an active ruleset), enforce
protection for administrators, disable force pushes and require the branch to
be current with its base. Pin the required status to the expected integration
when available: an unpinned context can be spoofed by another status writer.
Review pull-request bypass allowances and exempt push actors. A ruleset
`required_status_checks` rule naming this context counts as required, but the
effective branch-rules response omits bypass actors. The report therefore
names `ruleset_bypass_actors_unobserved` and keeps `blocks_release: false`
whenever effective rulesets are present. Unreadable classic protection or rules
also leave named gaps; they never establish coverage.

No status can block administrators without enforcement, ruleset bypass actors,
or direct pushes by exempt actors. GitHub binds a commit status to its head,
not to Agent OS's policy or a later base: the publisher must run again after
base or policy changes. This command does not install webhook republishing,
restrict who can write statuses, or grant merge authority. Audit those gaps
before treating a successful status as the complete release gate.

`python3 tools/acceptance_check_proof.py --repository OWNER/NAME
--confirm-throwaway OWNER/NAME --head SHA --evidence-url https://CORE/evidence/ACCEPTANCE
[--repo R --policy P --policy-digest D --base B] [--branch B] [--out PATH]`
proves the publishing path end to end on a throwaway repository. It runs the
same candidate verifier as `acceptance-check publish`, posts the resulting
`agentos/acceptance` status (always posting, never a dry run), then reads
`repos/OWNER/NAME/commits/SHA/statuses` back. Run it only against a
disposable repository you own: `--confirm-throwaway` must repeat
`--repository` exactly, `--head` must be a full 40-hex SHA, and
`--evidence-url` must be HTTPS with a host and no credentials. A failed guard
exits 2 before any `gh` call. It never changes branch protection, rulesets or
repositories; it only reports the branch's protection gaps.

It prints one JSON record: `repository`, `commit`, `context`, the posted
`posted_state` and `posted_description`, the read-back `status_id` and
`status_url`, `evidence_url`, `source` and `result`. `result` is `matched`
(exit 0) only when the newest `agentos/acceptance` status for that SHA has the
posted state, description and `target_url`; otherwise it is `mismatch`, the
named `gh` reason, or `duplicate` when an identical status was already newest
(use a fresh commit), and the exit is 1. `source` is `github` for live runs and
`replay` for `--replay FILE`, which serves a canned verdict and the exact `gh`
exchanges in order without network
(`tests/fixtures/acceptance_check_proof_replay.json`). `--out PATH` writes the
same record and refuses an existing file. Token permissions match
`acceptance-check`: **Commit statuses: write** for the post and read-back,
**Administration: read** and **Contents: read** for the protection report.
Authenticate `gh` with a token limited to the throwaway repository; the record
shows `token: <redacted>` and never contains the token or provider error bodies.

After this Build merges, run the live proof on the throwaway repository with
`--out`, then check and keep the resulting file outside the checkout:

```sh
python3 tools/acceptance_check_proof.py --repository OWNER/NAME \
  --confirm-throwaway OWNER/NAME --head SHA \
  --evidence-url https://CORE/evidence/ACCEPTANCE \
  --out /owner-only/acceptance-live-record.json
python3 tools/acceptance_check_proof.py --check-record /owner-only/acceptance-live-record.json
```

Only a record with `source: github` counts as live evidence. `--check-record`
reads the retained JSON locally without calling `gh` or requiring
`--repository`, `--head` or `--evidence-url`. It requires `result: matched`,
`posted: true`, a full 40-hex commit, context `agentos/acceptance`, an integer
`status_id`, an HTTPS `evidence_url`, and the exact status URL
`https://api.github.com/repos/OWNER/NAME/statuses/SHA` for the record's repository
and commit. Exit 0 prints `repository`, `commit`, `context`, `status_id`,
`status_url`, `evidence_url` and `result`. Invalid records (including replay,
unmatched or another repository/commit's status URL) exit 1 with a named
reason; unreadable or non-JSON files exit 2. This validates the saved record's
fields; it does not re-query GitHub. Retain the original live `--out` file.

### Procedures from a completed Build

`agentos procedure propose MISSION --out FILE` writes a reviewable procedure
from one Build's evidence: where it came from (the Build, its runs, its base
and head commits, its final state), what it did (goal, scope, acceptance),
how it was checked, the authority it needed (engine, network, the files it
could change, its limits) and the failures its runs hit. A proposal is only
`proposed`; one good run is not an approved rule. The owner may edit the
file; `agentos procedure approve FILE` refuses an edited proposal until it
is re-digested, then records the approver and digest. `agentos procedure
check FILE --repo R [--network-allowed]` refuses reuse when the procedure is
not approved, a check's program or named test module is missing, a file it
may change has no home in that repository, or it needs network the target
was not granted.

### Held tool calls

`agentos/tool_interrupts.py` holds one consequential call (an operation from
the E06 inventory) until a person answers. Its history is append-only
`tool_interrupt.*` Events, so a restart or a second device sees the same
call. Approval binds the arguments digest; an edit creates a new held call
that needs its own approval; a repeated answer id changes nothing; an
expired call cannot be approved or run. A call runs at most once: if it
raises, it is `in_doubt` until someone records what was observed. Cancelling
a run reports what completed, what was cancelled, and which completed calls
have no declared undo. Provider adapters are onboarded one at a time; none
routes through it yet.

### Program children at launch

A Program revision binds approved child Builds and the order between them.
At launch, a Build that a current revision proposes starts only when the
Program projection says it is ready: it waits while a dependency is still
running, has failed or was cancelled, and children on other branches keep
starting. The wait shows as a queue reason naming what it waits on, and the
server retries every approved Build each tick. A revision that no longer
verifies holds all its children. `agentos program record CONTRACT.json
[--supersedes REVISION]` records a revision; `agentos program status
REVISION` shows each child's projected state. Combining the children's
results and the final acceptance are later work.

### Report snapshot cache

Report exports (`agentos/storage/report_snapshot.py`) keep one cached SQLite
export per scope under `report-snapshots/` in the report root. An export at
the same journal head is a hard link to the cache. A changed export appends
only the new rows to the cache in place and is also a hard link, so it
writes the delta, not the whole file (it byte-copied 1.6 GB per changed
export on 2026-10-26); when a reader holds the cache, that one export falls
back to a private copy. Export files no index names are removed once a day
old.

### Background write budget

`background.write_budget_mb_per_minute` (default 300, 10-5000) bounds what
one background process may write per minute on the core
(`agentos/storage/write_budget.py`, Linux `/proc/self/io`). A report export
over budget raises `background.write_budget_exceeded`; the infra watchdog
over budget keeps reading its older graph snapshot instead of exporting a
new one and records the reason under `context.write_budget`. Every watchdog
status also carries `write_bytes_last_tick`.

### End-to-end check

`tools/e2e_check.py` is the definition of a functional core (owner reset,
2026-10-28). Once an hour the infra watchdog queues one tiny idea on the
linked 8 KB trial repository `btmerr/agentos-textstats-trial-20260912` (append one line to
`E2E_CHECK.md`), plans it on Claude, approves the spec, and follows the Codex
Build through verification, review and delivery to a merged pull request.
A run fails on a planning or Build failure, an owner card that stays ten
minutes, or no merge within 90 minutes; a failed run's Build is cancelled so
it does not hold the file the next run edits. Results append to
`e2e-check-results.jsonl` in the state root, the latest six appear under
`context.e2e_check` in `GET /api/v1/infra-status`, and two failed runs in a
row raise an `e2e_check` page. Create `e2e-check.disabled` in the state root
to stop it.

### Core self-release

Behind `deploy.core_auto_release` (default off), the core's own deploy tick
(`agentos/core_release.py`, one tick a minute) releases origin/main to the
`agentos-core` Machine with no operator step. The design and its reasons
are in that module's docstring; in short:

- The driver clones `AGENTOS_CORE_RELEASE_REPOSITORY` (`fly.core.toml`) to
  `/data/agentos/core-release-source` and keeps the detached
  `deploy-checkout` at the commit in the image's `build-stamp.json`.
- A new commit runs the same focused gate as a merge (Fly shards, Mac
  parity groups) with the same deferral reasons, then a remote build of
  the core image (`flyctl deploy --build-only --push --config
  fly.core.toml`), then one release watcher Machine in the gate app that
  runs the currently deployed core image with `python3 -m
  agentos.core_release watch`. The watcher updates the core Machine through
  the Machines API, waits for Fly's readiness check on the new digest, and
  restores the previous digest when it does not pass within 15 minutes.
- The watcher also applies the candidate's single `[[vm]]` size and memory
  from `fly.core.toml`. Health requires the observed CPU kind, CPU count and
  memory to match. A rollback restores the previous Machine size as well as
  its image and environment.
- Releases are batched: a new commit that lands within
  `deploy.core_auto_release_min_interval_seconds` (default 1800) of the
  last successful release waits (`deferred`, reason `release_interval`,
  with `retry_after_seconds`) and joins the next release, so a run of
  merges restarts the core once. 0 releases every green commit at once.
- A release also waits while work runs (`deferred`, reason `work_active`,
  naming up to ten jobs or missions): any queued or running job (planning
  turns, replies) and any Build in RUNNING, VERIFYING or REVIEWING that is
  not parked for its owner. A restart cuts all of them (2026-10-28: one
  release ended four planning turns and a reply). The hold is recorded as
  `idle_hold` in `continuous-deploy.json` and never lasts longer than six
  hours for one commit, so a wedged job cannot block releases; the infra
  watchdog treats a held tip as expected, not as a silent park or deploy lag.
- Right before the hand-off, a release takes the candidate gate lock, waiting
  up to 15 minutes for a running merge gate (a merge's composition gate runs
  on the core and the restart would cut it off). It holds the lock through the
  hand-off, so no new gate starts on a core about to restart. A gate still
  running after the wait defers the release (`deferred`, reason
  `merge_gate_running`) to the next tick.
- Inspect the core as the service user, never as root: `fly ssh console
  --app agentos-core --user agentos -C ...`. Importing any `agentos` module
  sets the service umask (077), and Agent OS child processes run with a
  scrubbed environment, so a root run that imports `agentos` (2026-10-27: a
  preflight check over `fly ssh`) leaves root-only `__pycache__` files under
  `/usr/local/lib/python3.14` that the gate, which runs as `agentos`, cannot
  read. Every candidate's smoke lane then fails with `cannot resolve or
  attest ...: Permission denied: .../__pycache__/...pyc` until root makes
  them readable: `fly ssh console --app agentos-core -C "sh -c 'find
  /usr/local/lib/python3.14 -name \"*.pyc\" ! -perm -o+r -exec chmod a+r {}
  +'"`. The image entrypoint repairs such files at every container start,
  and a gate that runs as root (never the core's) repairs them before its
  shards.
The next tick after the restart finalizes from the watcher's verdict
  (Machine metadata `agentos_core_release_verdict`, exit code 0 healthy, 2
  restored, 3 rollback failed): `continuous-deploy.json` `fly_core`, the
  evidence at `verification-evidence/deploy/<commit>.release.json`, deploy
  receipts, remote checkout sync. A rolled-back candidate parks until a new
  commit lands. The tick prints one JSON line per cycle in `fly logs`:
  `skipped`, `unchanged`, `deferred`, `releasing`, `deployed`, or `error`.
- A release that migrated the schema is held, never rolled back. The restore
  rule above applies only when the migration reported no versions beyond the
  running code's expected schema. If readiness never passes after such an
  upgrade, the watcher leaves the Machine on the candidate digest, starts it
  once if Fly left it stopped, and reports a `held` verdict (exit code 5).
  Its detail names the digest, applied versions, and last Machine state and
  checks. The next driver tick parks the candidate with that exact detail and
  writes release evidence with rollback taken false; it keeps the watcher for
  diagnosis and records no deploy receipts. Recover by rolling forward with a
  fix commit: the previous image cannot read the new schema, so restoring it
  would leave the core unable to start. The new commit releases through the
  normal gate and watcher path.
- A failed remote image build (`flyctl deploy --build-only --push` exiting
  non-zero) is usually the builder's or the registry's, not the candidate's
  (2026-10-28: ff586f61 failed on the core and built green from a Mac
  minutes later), so the tick defers it (`deferred`, reason
  `image_build_failed`, with the redacted output tail and `failed_builds`)
  and rebuilds on the next tick; three failed ticks in a row park the
  candidate like a red gate. The gate receipt is reused across those ticks.
- The infra watchdog treats the release as expected: `silent_park` holds
  while a release is in its window, pending (building or swapping the
  Machine) or activated within the last 15 minutes, and `serve_readiness`
  pages only when readiness fails on two consecutive ticks (a latency SLO
  503 under a gate or a cancel batch clears by itself).

Turn it on with the policy API on the core (`POST /api/v1/policy/deploy.core_auto_release`
with `{"value": true}`); the rollback configuration the watcher restores
is also kept at `/data/agentos/fly-core-rollback-config.json` for a manual
`fly machine update --machine-config`.

#### Code-swap release (operator command)

A commit that changes only Python application code can go live without a
new image and without restarting PostgreSQL. Run it on the core as the
service user:

```bash
fly ssh console --app agentos-core --user agentos -C "python3 -m agentos.code_swap release <commit>"
fly ssh console --app agentos-core --user agentos -C "python3 -m agentos.code_swap status"
fly ssh console --app agentos-core --user agentos -C "python3 -m agentos.code_swap rollback"
```

`release` fetches the commit into `/data/agentos/core-release-source` and
refuses it when any path changed since the image's commit is an image input
(`containers/`, `fly*.toml`, `pyproject.toml` and other dependency files, or
a module the supervisor process imports at start; see
`agentos/code_release.py`). Those need `fly deploy`. Otherwise it builds
`/data/agentos/releases/<commit>` with the exact tree (tree hash checked,
read-only, `build-stamp.json` beside it), keeps the newest three releases,
applies the release's new schema versions with its own
`agentos.storage.deploy_state`, and asks the supervisor to switch. The
supervisor starts a new serve on the same listening socket, waits for it,
then lets the old serve finish its requests (45 s bound); it then restarts
worker, watchdog and deploy one at a time. PostgreSQL and tailscale never
restart. Serve's readiness must answer 200 within 300 s, or every child
moves back the same way. A release that applied schema versions is held
instead. Exit codes: 0 healthy, 2 restored, 3 rollback failed, 4 refused,
5 held. A healthy switch records the commit in `continuous-deploy.json`
(`deployed_commit`, `fly_core.code_swap`) and moves the deploy checkout.

Which code runs after a Machine start: the recorded release
(`releases/live.json`) when it was swapped onto this very image, or when its
commit is strictly newer than the image's commit. Otherwise the image's own
code runs, which is the usual case after `fly deploy` from the same or newer
code. `releases/live-path` names the running release for shell use
(`tools/operator_core.py` `LIVE_CODE`); it is absent while the image's code
runs.

#### Gated once: landing records reach the core

A commit landed from a Mac was gated twice: once by `tools/fastlane.py
landclean` to land, and again by the core's deploy gate before release
(853 s of a 946 s release on 2026-10-13). The core's gate already narrows
to what a green landing record did not prove (`landing_coverage`), but
only reads records in its own state root. `landclean` now publishes its
finalized green record to the agent API base named by
`AGENTOS_LANDING_RECORD_URL` (`POST <base>/landing-records`, bearer agent
token); the core stores it under `verification-evidence/landing/<commit>/`
and releases after the deployment-transition smoke and whatever the landing
deferred (the Postgres proofs when the change touched storage). Export the
variable where landings run:

```bash
export AGENTOS_LANDING_RECORD_URL=https://agentos-core.example.ts.net/api/agent/v1
```

A publish failure prints one line and never changes the landing result; the
core then runs its full selection as before. The full suite still runs
nightly (`deploy.nightly_full_gate_utc_hour`).

### Fly engine workers

Linux-clean missions run on Fly (owner ruling, 2026-10-07). Each engine has
its own app: `agentos-exec-claude`, `agentos-exec-codex`, `agentos-exec-grok`,
`agentos-exec-kimi`, `agentos-exec-opencode` and `agentos-exec-muse`. Each app
has one or more Machines (one host entry each, since the 2026-10-27 ruling
for more claude and codex capacity), each with its own small volume that
holds only that engine's login state; the app's secret or login is shared. The core starts the Machine for work and stops it when idle; a
Machine whose last planning turn finished within fifteen minutes is not
idle, because the next hop of that reply resumes the session on its root
disk. All six
apps share one template, `fly.exec.toml`, and one image,
`containers/worker/Dockerfile`. Each engine run on the Machine is
write-contained by bubblewrap and egress-contained by a per-uid nftables
rule (`agentos/runner/linux_sandbox.py`); one run per Machine at a time.

The image holds Debian trixie with Python 3.14, the `agentos` package, git,
bubblewrap, nftables, ripgrep, fd and Node.js 24. It also holds the six
engine CLIs at the versions the Mac ran on 2026-10-07: claude 2.1.280, codex
0.160.1 and opencode 1.18.3 from npm, and the vendors' Linux binaries of
grok 1.0.46, kimi 0.27.0 and muse 1.4.3-R5018.1. Each download is checked
against a pinned SHA-256, and the build fails unless every CLI reports its
pinned version. The record is in `/usr/local/share/agentos-engine-versions.txt`
in the image. To move a version, change the pin and its digest together.

The image also holds the PostgreSQL 18 server, from the same PGDG
repository and major version as the core image, in
`/usr/lib/postgresql/18/bin`. The PGDG signing key is the one Debian's own
`postgresql-common` package ships, so this step downloads nothing outside
apt. The image creates no cluster and starts none. A check cell runs from
this image, so a PostgreSQL-backed test module (`tests/native_case.py`) can
start its private socket-only cluster there as uid 10001. The Dockerfile
line `LABEL io.agentos.check-cell-postgresql="18"` declares the server. At
approval the core reads the worker Dockerfile at the commit that the
`worker-<commit>` tag of `AGENTOS_FLY_CHECK_IMAGE` names. Only when that
file has the line may a Build name PostgreSQL-backed modules in contained
verification (`verification_preflight.check_cell_postgres`). Otherwise,
for example with the untagged bootstrap pin in `fly.core.toml`, approval
still moves them to a pre-landing host proof. A landing proves them on the
Fly gate in both cases (`verification_preflight.landing_hazard_modules`).

`tests/native_case.py` starts one disposable cluster per test process, on
first use, and stops it when the process exits. Each test class gets its
own database with a fresh schema, and each test a fresh workspace and
project. Ad hoc fixtures can use `native_database()` from the same module.

No credential is ever in the image: no key, token or login file in any
layer, build argument or image environment. The entrypoint runs as root
only to take ownership of the volume and to move its engine's key into a
file (below). It then runs every command as the
`agentos` user (uid 10001) with `HOME=/data/home` and `TMPDIR=/data/tmp`,
both on the volume. The core's commands arrive through the Machines API exec
endpoint and run as root; the remote launcher drops each engine run to uid
10001 inside its sandbox. The `[env]` block names no secret, and there is no
public service or port.

Repository access: a worker holds no Git credential. For each run the core
makes a Git bundle of every ref in its own checkout of the mission's
repository, and the Machine downloads it once over the Fly private network
(`push_bytes`). A detached `git fetch` reads the bundle into
`refs/agentos/core/` and deletes it. The worker's clone at the host's
`repository_path` lives on the volume (`/data/agentos/repository`, the
provisioning default since 2026-10-12) with its runs and worktrees, so they
survive a Machine restart or an image repin; an older row naming the root
filesystem (`/srv/agentos/repository`) still works, but the transport
recreates that clone after every start. A placement is refused while the
filesystem holding the clone has less than 1 GiB free
(`fly_exec.volume_below_floor`). A core without a Fly private address refuses inputs
over 8 MB (`fly_exec.private_network_required`). Only GitHub origins can run
on Fly; the clone records the credential-free HTTPS origin.

Create the six apps with `tools/fly_exec_provision.py`. Build the worker
image once, into the claude app's registry; the other apps in the
`personal` org deploy the same image. Then provision all six apps from it:

```
fly apps create agentos-exec-claude --org personal
fly deploy --build-only --push --remote-only --config fly.exec.toml --app agentos-exec-claude --image-label worker-<commit>
python3 tools/fly_exec_provision.py --all --image registry.fly.io/agentos-exec-claude:worker-<commit>
```

Skip the first command if the app exists. For each app the tool creates the
app in the `personal` org and the `engine_home` volume (lax, 10 GB) if they
are absent, deploys `fly.exec.toml` with that image and
`--env AGENTOS_EXEC_ENGINE=<engine>`, and stops the Machine. It then prints
the `hosts.json` entries, with the image each Machine reports (pinned by
digest; the tool stops if it is not). Add them to the core's `hosts.json`
yourself. The
tool reads the Fly token from `fly-api-token` in the state root into the
flyctl environment only. `--dry-run` prints the flyctl commands and changes
nothing. Every step is safe to repeat. The entrypoint refuses to start
without a known `AGENTOS_EXEC_ENGINE`.

Tag the image `worker-<commit>`: the first 12 hex digits of the commit it was
built from. A release rebuilds only the core, yet some programs the core
sends a worker import the image's own `agentos`: the launch probe, the Oracle
turn handler and its session save. Before the core image is built, the release
checks that every `agentos` name those programs import exists at the commit
each pinned worker image names (`agentos/runner/worker_contract.py`). A
candidate that needs a newer worker parks with `worker image refused:
worker-<commit> lacks <names>`. Then build the worker image from main, point
each pinned Machine at it with `fly machine update <machine> --image <ref>
--app <app> --yes`, and replace the image in `hosts.json`; the next commit on
main releases. A Machine that still runs an older image refuses placement
with `worker_image_incompatible:<the worker's error>`.

With `deploy.core_release_worker_images` off, the release also compares the
check-cell verifier files (`CHECK_CELL_MODULES`) at the exact candidate with
the commit tagged in the running core's `AGENTOS_FLY_CHECK_IMAGE`, independently
of exec-host pins. A difference defers as `check_image_stale` before protected
assurance or the core build. Its `detail` names the check-image commit and
changed files. Correct the running core's check-image pin to an image with
matching verifier source; the next tick retries the same candidate without
requiring a new commit. An untagged pin has no source commit, so its
verifier cannot be shown to match: it defers as `check_image_stale` too
(2026-11-27: an untagged pin ran a verifier older than the core's credential
probe, and every Build's verification failed). A code swap refuses the same
cases, since it never changes the check cell's image; such a candidate needs
the full release. With automatic refresh enabled, this flag-off deferral does
not apply; the existing refresh path below still runs.

With `deploy.core_release_worker_images` on (off by default), the release
does this itself before it builds the core image
(`agentos/worker_release.py`). It first checks that the deployed core can
still use a worker built from the candidate. It builds `fly.exec.toml` from
the candidate, smokes the image in the gate app, and pushes it once more if
the registry does not serve it within five minutes. Then it moves each idle
host to it, holding the host's lease: one canary host first, which must pass
the launch containment probe and the engine canary, then the rest. A busy
host keeps its image. When that pin lacks names or build inputs the candidate
requires, the release waits for at most two hours; a failed worker build
defers, and the third failure parks it with the same refusal as above. Host
code drift alone does not hold a release, and failed repins are recorded.
The deploy attestation keeps each move under `worker_pins`. Independently of
host consensus, the release compares `CHECK_CELL_MODULES` and their dependencies
against the current `AGENTOS_FLY_CHECK_IMAGE`. Changed verifier code requires
the candidate's built and smoked worker image, even when only the check image
is stale. Unchanged verifier code leaves the check-image pin unchanged. A busy
exec host keeps its pin while the check image updates. If the required build,
smoke or update preparation is unavailable, `check_image_update_failed` defers
the release (worker compatibility refusals retain their existing holds).
A check cell runs the worker image under `sleep infinity`. The watcher sets
the selected environment in the same Machine update as the core image, and a
rollback restores both. The value in `fly.core.toml` is only the bootstrap pin.

Log in once per engine, yourself. Agent OS code never prints, logs, or puts
a credential on a command line. A key goes
in as a staged app secret: read it at a hidden prompt and pipe it to
`fly secrets import`, which reads `NAME=value` from stdin. The value never
appears on a command line or in shell history, because `printf` and `read`
are shell builtins. A staged secret reaches the Machine at the next deploy,
so run the tool again for that engine. At every boot the entrypoint moves
only its engine's secret into a file in the run user's state root,
`/data/home/.local/state/agent-os-v1`, owned by `agentos` with mode 0600. It
removes `CLAUDE_CODE_OAUTH_TOKEN`, `XAI_API_KEY` and `OPENCODE_API_KEY` from
the environment of the command it starts, and it deletes the file when the
secret is unset. The adapter reads the file from the run user's home, and
the launcher hands the value to the engine run through the one-run
credential pipe, never a request file. The engine run never inherits the
Machine's environment.

claude (subscription login, never API billing). Run `claude setup-token` on
the Mac and copy the token it prints. The file is `claude-oauth-token`.

```
printf 'Token: '; stty -echo; IFS= read -r value; stty echo; printf '\n'
printf 'CLAUDE_CODE_OAUTH_TOKEN=%s\n' "$value" | fly secrets import --stage --app agentos-exec-claude
unset value
python3 tools/fly_exec_provision.py --image registry.fly.io/agentos-exec-claude:worker-<commit> claude
```

grok. The xAI key; the file is `xai-api-key`.

```
printf 'Key: '; stty -echo; IFS= read -r value; stty echo; printf '\n'
printf 'XAI_API_KEY=%s\n' "$value" | fly secrets import --stage --app agentos-exec-grok
unset value
python3 tools/fly_exec_provision.py --image registry.fly.io/agentos-exec-claude:worker-<commit> grok
```

opencode. The OpenCode Zen key; the file is `opencode-api-key`.

```
printf 'Key: '; stty -echo; IFS= read -r value; stty echo; printf '\n'
printf 'OPENCODE_API_KEY=%s\n' "$value" | fly secrets import --stage --app agentos-exec-opencode
unset value
python3 tools/fly_exec_provision.py --image registry.fly.io/agentos-exec-claude:worker-<commit> opencode
```

A device login needs the Machine running. `fly machine list` shows its id.
The login state stays on the volume.

codex. Approve the code in a browser. The state is in `/data/home/.codex`.

```
fly machine list --app agentos-exec-codex
fly machine start <machine-id> --app agentos-exec-codex
fly ssh console -u agentos --app agentos-exec-codex
HOME=/data/home codex login --device-auth
exit
fly machine stop <machine-id> --app agentos-exec-codex
```

kimi. The state is in `/data/home/.kimi-code`.

```
fly machine list --app agentos-exec-kimi
fly machine start <machine-id> --app agentos-exec-kimi
fly ssh console -u agentos --app agentos-exec-kimi
HOME=/data/home kimi login
exit
fly machine stop <machine-id> --app agentos-exec-kimi
```

muse. The state is in `/data/home/.config/muse`. `muse login` is a device
flow: the Machine's console prints a code, and the owner approves it in a
browser on the Mac. No Fly secret is staged for muse (`META_API_KEY` would
select API billing instead of the account login, and the worker does not
stage it).

```
fly machine list --app agentos-exec-muse
fly machine start <machine-id> --app agentos-exec-muse
fly ssh console -u agentos --app agentos-exec-muse
HOME=/data/home muse login
exit
fly machine stop <machine-id> --app agentos-exec-muse
```

The commands after `fly ssh console` run in the Machine's shell. To retire
a key, run `fly secrets unset --stage <NAME> --app <app>` and then the tool
for that engine; the next boot deletes the file.

Size and cost: each Machine is `performance-4x` with 8 GB since 2026-11-21
(it was `shared-cpu-4x`; once Fly's burst allowance ran out, tests ran about
ten times slower than on a Mac). At Fly's per-second rate a running worker
costs about 0.18 USD per hour. A stopped worker costs only storage: 1.50 USD
per month for the 10 GB volume plus about 0.15 USD per GB of image for its
root filesystem. Six idle apps cost a few dollars per month. The core stops
a worker when it is idle, so cost follows Build hours. `fly machine update
<id> --app <app> --vm-size performance-4x --vm-memory 8192 --skip-start`
resizes a stopped worker; a worker image release keeps the size. The
verification check cell (`CELL_GUEST` in `agentos/runner/fly_verify.py`) is
`performance-4x` too and exists only for one verification.

Since 2026-10-10 the Fly core (agentos-core.example.ts.net) is the primary Agent OS host; jammy is the dormant recovery option.

On 2026-10-12 the core merged a mission under the standing grant with no operator touch; this paragraph is that mission's change.

## Staged owner passkeys

Owner enrollment and browser authentication are opt-in and do not yet grant
workspace access. Use the [owner passkey procedure](identity-owner-setup.md)
for host initialization, separate offline backups, HTTPS admission and recovery.
Do not enable multi-user product entry until the remaining governance gates pass.

## Isolated continuous deployment

`python3 tools/install-continuous-deploy.py install` treats its `--repo`
argument as an editing checkout only. It creates or fail-closed validates the
machine-owned detached worktree at `<state root>/deploy-checkout`; it never
mutates the editing checkout. Symlinks, unrelated or attached worktrees,
tracked/untracked/ignored content, identity drift, or a head that differs from
`continuous-deploy.json` stop before fetch. The attestation binds commit,
checkout and source paths, Git common directory, and remote name/URL. First
install records the source checkout's exact head without restarting service.

The LaunchAgent uses that worktree for `--repo`, `WorkingDirectory`, and
service startup. It accepts only a fast-forward from the attested commit,
gates a detached candidate, and revalidates before every terminal return or
mutation. Python bytecode writes are disabled, so editing-checkout dirt never
affects deployment.

One release driver runs at a time: it takes `<state root>/deploy-driver.lock`
exclusively and without waiting. The deploy lock,
`<state root>/continuous-deploy.lock`, guards the running core. A pipeline
retry (`agentos/storage/run_retry.release_excluded`, `pipeline_restart`,
`pipeline_choice_service`) holds it shared until its claim and result commit.
The driver also holds it shared, so retries run during the assurance floor,
the protected assurance check and the candidate gate. The driver converts its
hold to exclusive only for activation: the part of the release that changes
the running core. On this host that is the drain wait, the schema migration,
the serve stop, start and readiness proof, and rollback. On the Fly core it
runs from the worker image check and moves through the merge-gate wait and the
watcher hand-off. A dead-serve respawn takes the same exclusive hold, without
waiting. Before activation the driver waits up to 900 seconds
(`agentos.deploy.ACTIVATION_LOCK_WAIT_SECONDS`) for every retry in flight to
commit and let go. If one still holds the lock at the bound, the release
defers as `pipeline_retry_running` and changes nothing; the next tick tries
again. A retry that starts during activation is refused with
`retry_pipeline.core_release_pending`. After a Fly hand-off, the pending-release
marker refuses retries the same way until the restarted core finalizes. So no
core restart overlaps a retry whose claim and result are not committed. The
exclusive hold ends with the driver's tick. `agentos deploy-once` (`agentos/deploy.py`) is the SOLE authority for
that whole cycle — locking, checkout validation, the candidate gate, push
activation, process replacement, health proof, deploy-receipt evidence, and
rollback — for both the scheduled LaunchAgent and the manual path below. The
candidate is recorded only after a fresh port owner reports the canonical
graph. Any activation or proof failure reaps the candidate, waits for port
release, resets only the dedicated worktree, and proves the prior service.

`tools/deploy.sh` is a thin manual wrapper around that same authority: it
refuses outside the tmux login session `agents`, sources and exports the
checked-in posture, enters the attested deploy checkout so Python imports the
landed release code, and makes exactly one
`python3 -B -m agentos deploy-once --repo <state root>/deploy-checkout
--python <python> --state-root <state root>` call, propagating that command's
output and exit status unchanged. It owns no locking, checkout validation,
gate, push, process management, health proof, evidence, or rollback of its
own — a failed delegated call fails the wrapper without any further shell
action. Land the desired commit on `origin/main` before running it:
`deploy-once` always observes and deploys `origin/main`, never a local
checkout, and its `continuous-deploy.json` attestation plus
`verification-evidence/deploy/` receipts are the deployment evidence for both
paths.

The checked-in `tools/deploy_posture.env` supplies the restart defaults for
`AGENTOS_REPO_SLOTS` and `AGENTOS_DISABLED_ENGINES`. It deliberately does not
assign `AGENTOS_ENGINE_SLOTS`: routine engine capacity comes from the typed
`engine.slots` policy. The LaunchAgent installer reads the posture file and
prints the posture it applies; the manual `tools/deploy.sh` wrapper reads and
exports the same file before delegating, so the restarted service's environment
matches the installer's printed contract even though the wrapper itself prints
nothing beyond `deploy-once`'s own output. A variable already present in the
invoking environment, including an explicitly empty value, wins over the file;
an explicitly exported `AGENTOS_ENGINE_SLOTS` remains an emergency bootstrap
override. If `AGENTOS_DISABLED_ENGINES` is absent or empty, no engine is
disabled.

For admission and concurrency, these three variables are one layer in a
three-layer stack, and the layers are not equally authoritative:

1. **Posture file** (`tools/deploy_posture.env`) sets the environment for the
   next restart, unless the invoking environment already overrides it. It
   carries no routine engine-slot assignment.
2. **Env at spawn** — `agentos/cli.py` reads `AGENTOS_DISABLED_ENGINES`,
   `AGENTOS_ENGINE_SLOTS`, and `AGENTOS_REPO_SLOTS` exactly once, at process
   start, and passes the result to `MissionService`'s constructor. The
   service never re-reads the environment itself, so nothing below cli.py
   sees ambient env changes made after the process has started.
3. **Policy authority at runtime** — the policy registry
   (`admission.max_concurrent_per_repo`, `engine.slots`) is the live, hot-reloadable source of
   truth for every value a bootstrap override does not explicitly name.
   `engine.slots` (a single serialized string, fleet default
   `claude=2,codex=2,grok=1,kimi=1,opencode=1,muse=1`, in the
   `AGENTOS_ENGINE_SLOTS` bootstrap format) accepts a full emergency bootstrap
   override (a name explicitly present at spawn always wins, for the life of
   the process). `AGENTOS_REPO_SLOTS` may still override one
   specific named repository at bootstrap, but its `default=` component is
   dropped rather than forwarded: the baseline per-repo cap always comes
   from `admission.max_concurrent_per_repo`, so a checked-in posture default
   can no longer permanently shadow a live `/settings` change to that key. Unregistered engines fail closed to zero capacity via `MissionService._engine_slot_cap`.

The installer also preserves these non-secret runtime variables:
`AGENTOS_BRAIN`, `AGENTOS_PUBLIC_URL`,
`AGENTOS_ORACLE_EFFORT`, and `AGENTOS_REVIEW_EFFORT`, plus Brain
transport/model/effort/interval/repository
and APNs key-path/key-ID/team-ID settings. Reinstall preserves absent
non-posture managed values and atomically restores/re-bootstraps the prior
plist on failure. Engine enable/disable policy is configured through
`AGENTOS_DISABLED_ENGINES`, a
comma-separated list (for example, `AGENTOS_DISABLED_ENGINES=claude`). An absent
variable or an explicitly empty value disables nothing; a non-empty value
disables exactly the engines it names. Secrets stay in their owner-only files
or secret configuration.

## GitHub App foundation

This release records authenticated GitHub deliveries and can mint installation
tokens for linked repositories. It does **not** use those tokens for delivery or
observation yet: `gh` authentication, Driver polling, and quota-aware delivery
deferral remain active until the separate cutover receives approval and lands.

Create one GitHub App owned by the account or organization that owns the
repositories. Set its webhook URL to the externally routed HTTPS URL ending
exactly in `/api/v1/github/webhook`, activate webhooks, and generate a long,
random webhook secret. Subscribe to **Pull requests**, **Check suites**,
**Installation**, and **Installation repositories** events. Grant only these
repository permissions for the foundation and anticipated cutover:

- Metadata: read-only (GitHub requires it).
- Pull requests: read and write.
- Checks: read-only.
- Contents: read and write (required by the later cutover to push branches;
  this foundation does not use it yet).

Do not grant organization or account permissions. Install the App only on the
selected repositories; an authenticated installation or
installation-repositories delivery is the link that makes a repository token
eligible. Merely naming a repository in Agent OS does not link it.

Generate an App private key and place it, with owner-only filesystem
permissions, outside the repository and outside any run/worktree directory.
Place the webhook secret in the service environment or its owner-only secret
manager, never in a checked-in env file. Configure the serve process with:

```text
AGENTOS_GITHUB_APP_ID=123456
AGENTOS_GITHUB_APP_PRIVATE_KEY_PATH=/absolute/owner-only/path/app.pem
AGENTOS_GITHUB_WEBHOOK_SECRET=<long-random-secret>
```

The key is loaded lazily, used only to sign bounded RS256 App JWTs, and never
stored in the graph. Installation tokens are restricted to one linked numeric
repository ID and the caller's explicit permission subset, cached only in
memory, and refreshed before expiry. Raw accepted webhook JSON is bounded and
retained in mutable operational tables for the future consumer; immutable
Event audit records contain only delivery metadata and normalized numeric
identities.

Expose **only** `/api/v1/github/webhook` through the external reverse proxy.
Do not expose the cockpit or other `/api` paths. The webhook path intentionally
bypasses loopback/Tailscale identity and CSRF because its sole authentication
is `X-Hub-Signature-256`, verified over the exact request bytes. All other
routes retain their existing controls. Limit proxy bodies to 1,000,000 bytes
or less and preserve the body without transformation.

For webhook-secret rotation, update the App and service environment together
and restart serve; deliveries signed with the old value then fail closed and
GitHub retries them. If coordination is lost, restore matching values and use
GitHub's delivery redelivery control. For private-key rotation, generate and
install the new key path, restart serve, verify token minting with the intended
installation, then revoke the old key in GitHub. A restart clears only the
in-memory token cache; durable delivery deduplication and repository links
remain. If a key or webhook secret may have leaked, revoke/replace it, restart,
review GitHub App and delivery audit logs, and restrict or suspend the App
installation while investigating. Removing, suspending, or deleting an
installation makes recorded repositories token-ineligible without erasing
their immutable audit history.

## Agent API principal credentials

Bearer credentials for the [Agent API](AGENT_API.md#security-and-common-protocol)
are a local operator CLI surface, not an HTTP or MCP administration endpoint.
`agentos principal create <id> [--scope full|read-only] [--expires-at …]`
prints a new principal's raw token exactly once; only its SHA-256 digest is
stored in `<state-root>/operational.db`. `agentos principal list` reports
every principal's id, scope, expiry, and create/rotate/revoke timestamps —
never a token or digest. `agentos principal revoke <id>` invalidates a
principal's current token permanently.

`agentos principal rotate <id>` is the credential-rotation runbook step: it
replaces one principal's token and prints the replacement exactly once, and
the old token stops authenticating immediately. Principal id and scope are
preserved automatically. Omit `--expires-at` to keep the principal's existing
expiry (the ordinary rotation case); pass a timezone-qualified
`--expires-at` to change it in the same step. Rotating a principal that is
unknown or already revoked fails closed with a stable, secret-free error and
replaces nothing. Rotate on any suspected leak instead of creating a
replacement principal, since callers should keep using the same principal id.

At startup the legacy `<state-root>/agent-token` file is migrated once into
this table as full-scope principal `legacy-agent`; existing MCP, TUI, and
other unmigrated clients keep working unchanged. That migration is a one-time
enrollment, not a refresh: rotating or revoking `legacy-agent` sticks across
restarts, because a later startup only enrolls the legacy file when no
`legacy-agent` principal exists yet.

## APNs delivery

APNs is the only notification channel: Decision pushes, routine digests and
the serve-side system-health cards all go to the registered iOS devices.
Nothing is delivered until all three variables are set in the service
environment (export them in the shell that runs
`tools/install-continuous-deploy.py install`; the installer bakes them into
the deploy driver's LaunchAgent and the next deploy restarts serve with them):

```text
AGENTOS_APNS_KEY_PATH=/absolute/path/to/AuthKey_KEYID.p8
AGENTOS_APNS_KEY_ID=KEYID
AGENTOS_APNS_TEAM_ID=TEAMID
```

Pushes deep-link to `agentos://decision/<id>`, `agentos://mission/<id>`, or
the native app root. `apns-priority` follows the tier table (`BLOCKED` and
`NEEDS-YOU` send at 10, `FYI` digests at 5).

Out-of-process pagers (the infra watchdog) page through
`POST /api/agent/v1/attention`: one `operator_attention` acknowledge card per
condition, withdrawn silently when the pager reports the condition cleared.

One-tap safe actions (`POST /act/<nonce>`, shipped 2026-08-24 behind the
default-off `notify.safe_notification_actions` switch): eligible safe
recovery Decisions carry choice-specific capability URLs in their APNs
metadata. Security model: the opaque single-use nonce IS
the authentication — the route is registered under its own `_AUTH_ACT`
class in `agentos/server.py`, evaluated before the identity/CSRF gates, and
each capability binds one Decision digest, one legal safe choice, one
channel, the owner actor, and a 15-minute expiry, with only the nonce's
cryptographic digest stored. Consequential choices (approve, deny, merge,
cancel, delivery) are never eligible; no Agent API bearer token or other
credential ever appears in a notification payload; GET never consumes a
capability; replays return the current answered state without a second
Answer. Issuance, consumption, expiry, and rejection are auditable through
Receipts.

The key must be an Apple APNs P-256 provider key and remain outside the
repository. Each current registration supplies its bundle ID and `sandbox` or
`production` routing environment; mixed environments are supported.

`agentos doctor` reports credential status, registered-device count, routing
as `none`, `sandbox`, `production`, or `mixed`, and the last secret-free send
aggregate. It never reports key paths, signing material, raw tokens, or
token-bearing URLs. Incomplete or unusable credentials leave APNs inert, and
then nothing pages. Doctor does not create a missing operational database.

Automated verification uses ephemeral keys and an injected HTTP/2 transport;
it makes no live Apple request. A 410 `Unregistered` response prunes only that
token and records fingerprint-only provenance. Other failures are contained
per device and are neither retried nor replayed.

Routine digest groups use one single-attempt rule.
Before provider I/O, Agent OS appends a `notification_digest_attempt` Receipt
containing the exact member identities. That receipt retires the group from
delivery even when the provider rejects it, returns HTTP 429, accepts it before
a process interruption, or no outcome Receipt can be written. The underlying
Build state and decisions remain durable in Work / Builds / Library; a later
product event may form a new digest, but the failed group is never resent.

## Engine capability authority

Every engine has one `engine-capability.v1` record derived by
`MissionService.engine_capabilities()`. It is the shared authority for
automatic routing, admission, Fleet, browser/agent doctor routes, and the
`agentos doctor` CLI. A record carries the engine's overall `state`,
`reason_code`, observation time, staleness, and source; nested `executable`,
`auth`, `canary`, and typed `quota` observations; and `selectable`,
`automatic_routing`, and `admission` eligibility.
The auth observation retains an allowlisted probe `status`/`reason_code`
(`timed_out` and `unavailable` included) alongside its normalized state;
unrecognized or secret-bearing text becomes `unknown`.

Precedence is deterministic: owner-disabled, missing executable or adapter,
trusted quota cooldown, then a fresh real CLI canary. A configured
canary-capable engine with no fresh canary fails closed as `unobserved`;
future-dated and expired observations are stale. Hermes has no canary contract,
so its canary is explicitly `not_applicable`. Quota remains `unknown` unless a
trusted typed observation supplies its state, timestamp, source, and (for a
cooldown) expiry. Provider prose is never parsed into quota truth.

Doctor exposes the exact table as `engine_capabilities`. Its legacy
`engine_auth` rows remain for client compatibility, but `ready` is derived from
the record's admission eligibility; an authenticated, disabled, cooled-down,
failed-canary, or unobserved engine cannot be reported ready. Fleet similarly
derives its legacy `health`, canary fields, and usable `available_slots` from
the same record. Planning receives only automatically eligible execution
engines unless the owner explicitly selected a still-configured engine; that
selection remains visible but parks at admission until its capability becomes
ready.

Startup inventory is timestamped once and canaries run through the unchanged
real adapter contract in a valid temporary Git repository. Canary output and
errors are bounded and secret-scrubbed before durable Events. Authentication
refresh is asynchronous and can affect only a later capability derivation; it
is never a second readiness authority.

Fast, Guarded, remote, and High Assurance version 1 execution have no
elapsed-time failure. Their digest-bound `limits.timeout_seconds` value remains
the watchdog's expected-duration signal. High Assurance version 2 binds the
same approved value as a hard local process-group deadline. No other workflow
inherits that terminating behavior. A verification that runs past its mission's
`limits.timeout_seconds` is classified `overrun`: it no longer holds deploy
activation, and the infra watchdog pages it once per mission, but Agent OS
never kills it for elapsed time.

The scheduled core infra watchdog publishes four progress observations in
`infra-watchdog/status.json`, its registered monitor audits and the Brain's
`system_health.condition_recorded` Events. They remain readable whether or
not personal action is required:

- `stalled_build`: the existing active runway states (`APPROVED`, `RUNNING`,
  `VERIFYING`, `REVIEWING`) continuously in the current state for strictly
  more than 75 minutes, or 25 minutes for `REVIEWING`. Transition evidence
  starts the clock; a transition to another state resets it, while another
  observation of the same state does not. Owner cards do not hide stalls.
  Settled Builds are excluded; old active Builds remain visible.
- `driver_failure`: every `driver_advance_failed` log record and existing
  driver-advance incident, without exception-class or repetition thresholds.
  Available Build identity and sanitized failure evidence are retained per
  occurrence. Silence and incident-spool rotation do not prove recovery;
  subsequent workflow progress out of a failure state does.
- `owner_wait`: each current unanswered owner Decision strictly more than
  10 minutes after its creation, independently of Build state. Answered,
  withdrawn and superseded cards are excluded. Watchdog notification cards
  do not recursively create owner-wait findings.
- `queued_planning`: existing planning job kinds queued without starting
  strictly longer than 25 minutes in the current attempt's queued interval.
  Retried jobs use the recorded retry time from the existing job detail read,
  rather than original acceptance. If that timestamp is unavailable, a
  durable observation of the current queued attempt supplies a conservative
  lower bound: the result stays unavailable until the observed interval
  itself exceeds 25 minutes. Starting or settling clears the finding.

Elapsed time and automatically recoverable failures alone never authorize a
push for these four monitors. An actionable owner Decision or an explicit
parked-for-owner advisory or exhausted automatic-correction marker identifies
personal action. `RECOVERY_REQUIRED` alone does not prove recovery is unavailable. Overlapping findings
for one Build share an entity notification episode and prefer its owner card.
Different entities can notify independently. Existing durable pager stamps
suppress repeat accepted pushes across ticks, six-hour intervals and watchdog
restarts; failed delivery stays retryable. Only verified recovery clears the
episode. A failed clear retains accepted-delivery dedupe. Unavailable or stale
observations are reported as unavailable and cannot clear an episode. The
Brain projection retains changed observations without consuming push dedupe.
These checks never answer Decisions, transition Builds, retry or requeue jobs,
or terminate processes.

Focused candidate proof is `python3 -m unittest tests.test_core_stall_monitors
tests.test_architecture_contract`, together with the mission's listed checks.
The canonical landing and deployment path still runs
`python3 tools/release_gate.py --focused` outside candidate verification.
The exact candidate retains pre-landing host proofs `tests.test_infra_watchdog`,
`tests.test_monitor_registry` and `tests.test_brain_planning_native`.

The infra watchdog's `failed_planning_job` finding pages when a planning job
(`reply`, `plan_queued_idea`, `new_idea` or `planning`) ended in error within
the last 24 hours and is waiting on a person. It reads the same `/api/v1/jobs`
list the planning-snapshot retention already fetches, skips dismissed jobs, and
skips any job the transient retry sweep (`agentos/planning_retry_transient.py`)
will still retry: a transient code, or a `worker_outcome_unknown` with no
detail, below its attempt ceiling (three attempts, two for
`oracle.turn_shape_invalid` and for `oracle.spec_readiness_blocked`; an owner
retry counts as attempt 1). A readiness refusal is retried once, and only within
six hours of the refusal, because the model's next draft often passes; its second
refusal pages. A job whose
association (conversation or Idea) has a later job that finished `done` is
skipped too. All such jobs share one unscoped `operator_attention` card (no
mission, Idea or repository) that names each job's id, kind, association and
error code; it is withdrawn once every one has a later success or ages out of
the window. An unreadable jobs list, or a tick without a graph snapshot (which
skips that read), neither pages nor withdraws the card. The
finding only observes: it never retries, cancels, dismisses or reconciles a job.

The `stranded_planning` finding pages when an Idea has stayed in planning for
over an hour with no queued or running planning job naming it, its
Conversations or its Missions, no Mission outside a final state, and no newer
Conversation or Mission for half an hour. Nothing moves such an Idea: the
Brain's `plan_queued_idea` is refused `queued_idea.already_planned` and its
project rows read blocked. The finding reads the graph snapshot and the same
`/api/v1/jobs` rows, takes ages from the ULID ids, and names each Idea and its
hours in planning on one unscoped card. It never re-queues or retires an Idea.

A process restart resumes an interrupted pipeline at most once by itself. A
mission found in `VERIFYING` or `REVIEWING` whose restart correlates with it
(the stopped worker's last heartbeat listed it, or it began after that beat
and before the new worker started), whose candidate is unchanged, and which
is not parked for its owner gets one budget-free `retry_pipeline` under a
durable restart-recovery claim. Anything else, including a second
interruption while that claim has no recorded outcome, produces one durable
**Resume once / Keep paused** Decision bound to the exact run and
interrupted pipeline attempt. The service watchdog may report that engine
capacity recovered, but it does not dispatch work as a watchdog side effect.

### Executor credential transport

Local launch requests never persist declared credential environment values.
An adapter names its credential-bearing environment keys. The process launcher
removes those values before writing `request.json`, refuses any undeclared
credential-shaped key or credential value embedded in argv, and sends the
declared values to one supervisor through a bounded anonymous pipe. The
supervisor validates the exact key set, closes the pipe, and injects the values
only into the provider process environment.

This is transport hardening, not credential isolation. The provider process
and descendants can still inherit an injected value, and provider files,
Keychain identity, SSH agents, and ambient readable host files remain outside
this mechanism. The execution admission receipt records key names and exposure
class but never values. Subscription CLIs remain on the owned Mac until a
terminating model broker or separate tool-execution process can keep reusable
credentials outside untrusted execution.

### Executor egress cell

`scope.executor_egress` is `open` by default: every engine keeps the network
posture described in `docs/SECURITY_THREAT_MODEL.md`. Set it to `scoped` and
each launch of a write-sandboxed engine, and of codex, runs inside the
executor egress cell (`agentos/runner/egress.py`):

- The Seatbelt profile denies every socket except loopback. Seatbelt cannot
  name a remote host or address, so this is all the kernel can enforce.
- The run supervisor starts one HTTP `CONNECT` proxy on 127.0.0.1 for exactly
  the provider's lifetime and hands the engine `HTTPS_PROXY` (every engine CLI
  honors it, credentials included). The proxy answers only the run's own
  credential, minted per launch and carried in the proxy URL, so two
  concurrent runs cannot use each other's proxy. It admits only the
  allow-list: the adapter's declared `egress_hosts` (the engine's own API and
  auth hosts) plus the mission's declared destinations when `network=true`. A
  legacy `network=true` mission that declared nothing stays open, because it
  cannot be scoped truthfully.
- Codex runs with `--sandbox danger-full-access` inside the Agent OS profile,
  so its nested sandbox never fights the outer one; `~/.codex` and a resumed
  run's session home join the writable roots, and its shell tools inherit
  only `PATH` and the proxy variables.
- Evidence per run: `egress.json` (the allow-list and why) and `egress.log`
  (one line per `CONNECT`: target, decision, bytes) in the run directory. The
  supervisor opens the log before the provider starts and keeps the
  descriptor; the profile denies the executor any write to either file.
  Verification is unchanged; it already has its own loopback rules.

Flip it deliberately. Engine canaries launch under the same cell, so a wrong
host list shows up as an unhealthy engine before it strands a mission. Watch
`egress.log` on the first runs for `denied` entries against a host the engine
needs; add the host to the adapter's `egress_hosts` (a code change, reviewed)
rather than widening the policy. Remote execution hosts are not in the cell.

## Policy registry

Operating limits are registered in `agentos/policy.py` and
`agentos/limit_policy.py`, with ranges and reasons visible in Settings.
`database.budget.*` controls transaction caller budgets, `limits.*` controls new
requests and report/context construction, and `detectors.*` controls advisory
observation windows. Serialized execution envelopes, saved corpus requests,
artifact decoders and protocol/permission constants retain their fixed bounds.
Changing an operating limit does not redefine old evidence or grant authority.

Inspect declared source bounds and invalid graph-page calls with
`python3 -B -m agentos.limit_inventory --check > /tmp/agentos-limits.json`.
The report identifies its scope: named numeric bounds, numeric limit defaults,
literal SQL windows, and statically declared operating policies. It is not a
ban on numeric literals or a substitute for reviewing a new authorization
predicate. Complete graph scans use `iter_type` / `iter_select`; graphical
responses remain bounded and report `truncated` when they omit edges.

Before committing a reduction in raw Mission reads, run
`python3 -B -m agentos.limit_inventory --update-census > /tmp/agentos-limits.json`.
This only lowers the existing census baseline and refuses growth. Verification
never edits a committed candidate to make its own gate pass.

`tools/fastlane.py mergepr <number> --merge` and the landing aliases gate a
private composition and push that exact commit. Merge commits preserve PR
ancestry; `--squash`, `--admin`, `--auto` and gate-override options are refused.
Branch deletion requires explicit `--delete-branch` and an unchanged reviewed
branch tip. A changed PR, push destination, candidate tree or main branch
requires a new invocation and proof. `landclean --override-reason` is refused.
The focused landing gate always includes the Mission census and hermetic
structure ratchet. Deployment still owns its required process/native checks.
`landclean` (and `tools/operator.py land`) composes and gates WITHOUT the
landing lock, then holds the lock only to re-fetch main and push. When main
moved during the gate, the commit set is recomposed onto the new tip; the
lanes the delta and the candidate both impact run again under the lock
(plus the mandatory gate modules), or none when they share no lane. The
release record's `basis` names the observed main tips, the off-lock verdict,
and the re-gate's kind and lanes. `--serial` holds the lock for the whole
cycle (safety-boundary changes).

`tools/operator.py land <worktree> --expect N` now acknowledges a durable,
host-local request by default. Admission retains a private independent clone
of the exact ordered commit set, its base and push destination before returning.
Deleting the submitting worktree does not delete the candidate. `--serial`
and `--delivers` remain bound to the request. `--foreground` explicitly runs
one synchronous attempt; it is also the trusted drainer's internal path.

The resident `agentos worker` supervises native Jobs and a same-host operator
drainer. `tools/operator.py drain --once` performs one non-sleeping due-work
tick under the drainer lock. Lock contention records a future due time and
releases capacity. A crash preserves active work; recovery requires remote
ancestry, exact contribution identity and immutable green landing evidence
before acknowledging an already-performed push. An uncertain effect is never
blindly replayed. Red gates and changed candidates remain blockers.

`tools/operator.py landing-status [ID]` reads the outcome, next action, due
time and precise blocker as JSON. An acknowledgement is not a push. A missing
fresh same-host supervisor is `waiting_for_worker`; the core cannot execute a
laptop's retained path. Run the worker on the submission host or submit through
the existing native Mission/Brain path. `cancel-landing ID` cancels pending
work. `--deadline` bounds admission, attempt start and the actual push;
`--max-attempts` bounds attempts. Retained candidates remain available for
inspection after a blocker or cancellation.

Native landing Jobs retain their original immutable acceptance principal,
Goal, grant, reviewed candidate and delivery receipts. Temporary proved
no-effect waits open a journaled due attempt of the same Job. Restart recovery
settles recorded merge evidence before scheduling any new effect. Each effect
rechecks the original authority and limits. A stopped deadline/attempt bound
keeps the original claim so automatic fresh admission cannot reset it. Native
continuations are capped at 64 attempts and 24 hours after acceptance, with
all existing narrower grant/resource checks still enforced. The worker may
bind another acceptance principal only when its configured principal is a
current project owner; execution remains under the original principal.

Worker heartbeats include bounded `follow_through` health and counts, without
repo paths, commits or request bodies. Native Job and Brain projections expose
`outcome` separately from attempt `status`, plus `follow_through` with a next
action, retry time or exact recorded blocker. A finished nonmerged attempt
does not satisfy the required merged outcome. These mechanisms reuse existing
Goal acceptance and release stages; they do not add authority to deploy or
automatically repeat arbitrary failures.

The landing gate takes the non-`AGENTOS_*` EnvironmentVariables (such as
`DEVELOPER_DIR`) of the continuous-deploy LaunchAgent plist, and refuses to
land when that plist is missing or unreadable.
`tools/fastlane.py mergetrain <number> [<number> ...]` lands several reviewed
PRs in one landing-lock cycle: each PR becomes its own merge commit in the
given order, one focused gate covers the whole composed range, and one push
lands them all. A composition conflict or a red gate lands nothing and names
the PR (for a red lane, the composed commit whose files it proves) so the
operator can retry the train without it.

Idle warnings use 60-second windows by default. Explicit Codex turn and Claude
message-stream boundaries suppress the idle advisory during an observed engine
wait; a reported Codex tool execution remains eligible for normal idle sampling.
Other or unrecognized streams have unknown wait state and use the configured
windows. These observations never cancel or fail a run. Silent-park alerts
require two distinct observations and 120 seconds for the same commit; a new
commit or a started/completed gate resets the pending episode.

`tools/operator.py prove` prints a `FULL_OUTPUT` path to its complete private
log as well as a short console tail and the real child exit status. Nested
negative-path tests may print failures while the enclosing test suite passes;
the enclosing result and `REAL_EXIT` determine that proof's verdict.

Gates, limits, and timeouts that enforcement sites used to hard-code are
declared once in the typed owner-policy registry
(`agentos/policy.py:93` `_ENTRIES` / `REGISTRY`). Defaults live in code;
runtime overrides live on disk under the state root and hot-reload by mtime.
The cockpit control panel is `/settings` (`agentos/server.py:641`) and returns
to the current operator surface at `/operator`; browser
and agent HTTP twins expose the same registry for read and non-floor write.
Judgment defaults below come from the owner-approved plan in
`corpus/notes/policy-registry-plan.md` (2026-07-22); when code and this table
disagree, `agentos/policy.py` is authoritative.

The fleet `engine.slots` default is
`claude=2,codex=2,grok=1,kimi=1,opencode=1,muse=1`. When deploying the release
that establishes this default, the deploy operator must remove any stale live
`engine.slots` override from `<state root>/policy.json`, confirm the effective
registry value, and record the reconciliation in the deployment completion
evidence. Do not export `AGENTOS_ENGINE_SLOTS` for routine operation; reserve
that process-start override for an explicit emergency bootstrap.

### Overrides, hot-reload, and provenance

- **Store path.** Overrides persist at
  `<state root>/policy.json` (`POLICY_FILENAME` at `agentos/policy.py:26`).
  The default state root is `~/.local/state/agent-os-v1` unless
  `AGENTOS_STATE_ROOT` overrides it. On-disk shape is
  `{"version": 1, "values": {…}}` (a flat map is also accepted on load).
- **Hot-reload.** `PolicyStore` re-reads the file when its mtime changes
  (`agentos/policy.py:340` `_reload_if_stale`). Most value changes apply to
  the next read without a serve restart. Engine slot counts live in the
  registry as `engine.slots`; an `AGENTOS_ENGINE_SLOTS` bootstrap export
  overrides the registry for the life of the process and needs a restart
  to change.
- **Provenance Events.** Every successful `set_value` with a graph appends
  an Event of kind `policy.changed` (`EVENT_KIND` at `agentos/policy.py:27`)
  with payload fields `key`, `old`, `new`, and `actor`. The graph remains
  append-only; corrections are new Events, not edits. API and settings
  projections surface the newest Event per key as `last_changed`
  (`actor` / `at` / `old`).

### Safety floor (immutable)

Safety-floor keys are present in the registry so operators can see them, but
writes refuse with stable code `policy.safety_floor`
(`agentos/policy.py:447`). They are product identity, not preferences: the
settings page shows them read-only with an explanation, and neither browser
nor agent POST can flip them.

| Key | Why immutable |
| --- | --- |
| `safety.kernel_sandbox` | Kernel sandbox / write containment for executor runs — containment is identity, not a toggle. |
| `safety.digest_bound_approval` | One-digest approval binds mission content and base commit; breaking it would void the approval model. |
| `safety.append_only_graph` | Artifact graph is append-only; corrections supersede. Mutability would break audit. |
| `safety.csrf_auth` | CSRF double-submit and session auth on mutating web routes. |
| `safety.agent_token` | Bearer agent token required for the agent API surface. |
| `gate.load_scaling` | Host load remains diagnostic and cannot change a release verdict. |
| `scope.tool_pollution_ignore` | Arbitrary ignore globs could hide writes outside the approved mission scope. |
| `scope.writable_path_enforcement` | Executor writes remain bounded to the digest-approved paths. |
| `review.cross_vendor_required` | Ordinary settings cannot waive independent cross-provider review. |
| `protected_paths.enforced` | Enforcement-layer changes retain their protected review treatment. |

### Settings page and API routes

| Surface | Role |
| --- | --- |
| `GET /settings` | Serves the policy control panel (`settings.html`) from `agentos/server.py:641`. Linked from the cockpit System zone. Grouped by category; each row shows control, description, default badge, modified indicator, risk note, and last-changed provenance. Safety-floor rows are read-only. |
| `GET /api/v1/policy` | Full typed registry projection (value, default, type, bounds, category, description, risk_note, requires_restart, safety_floor, modified, last_changed) — `agentos/server.py:774`. |
| `POST /api/v1/policy/{key}` | Set one non-floor key. Body `{"value":…}`; actor is the Tailscale login header or `web`. Requires ordinary cockpit CSRF double-submit. Unknown / type / enum / globs errors → `400`; safety-floor writes → `403` with stable `policy.safety_floor` (`agentos/server.py:1205`). |
| `GET /api/agent/v1/policy` | Identical projection for bearer-authenticated agents (`agentos/server.py:621`). |
| `POST /api/agent/v1/policy/{key}` | Agent twin of the set route; body requires `value`. The actor recorded is the authenticated bearer principal's id; a body `actor` is discarded — `agentos/server.py:2388`. |

Request and response shapes, including the single-key POST response, are
documented in `docs/AGENT_API.md`. A separate legacy route,
`POST /api/v1/settings/merge-delegation`, still manages the auto-merge grant
and is not part of the policy registry. The grant and `github.automerge` are
independent controls: automatic merge requires both, disabling the policy does
not revoke the grant, and explicit operator merge remains available.

### Brain team activation

Brain epoch 2 is an opt-in two-role team. Assistant answers owner questions
and is mechanically report-only. Operator owns one explicit assignment and
may propose actions under the durable repository/action-class trust ledger;
`brain.autonomy` is a presentation preference and grants no authority. It cannot adopt every active
repository mission. Existing Work, Conversations, or Builds enter the
assignment only when their graph ID is named in the assignment or when their
lineage derives from already assigned work. Paused and completed assignments
are inert. Resume is legal only from paused; completion is terminal and a new
assignment is required to continue. Operator follow-ups and steers require an
active assignment; an active assigned Build controls only whether the turn is
queued or ready. Pre-epoch Brain records remain visible under
`thread.previous` but are never executable state.

For a Goal that names exact Idea and/or Mission IDs, `/delegate-approvals`
opens one owner Decision (delegation contract 2). Authorization lets Operator,
for that Goal only: plan the named Ideas (a revision whose text differs
from the named text asks); answer covered planner clarifications; approve
ready Missions that its recorded planning actions produced from those Ideas (a planning that ran as a
durable job is resolved through the settled job's stored result); and make
budgeted `retry_run` / `retry_pipeline` attempts on those Missions or on any
Mission the Goal names, only as the disposition of a recorded recovery
diagnosis and inside its budget. Each effect is rebuilt from graph facts
immediately before it runs and rechecks the Goal, Idea revision or mission
version, digest, base, enforcement paths, dependencies, and canonical
preflight. Delegated effects open no ratification card and earn no trust
credit; the owner answered once for the exact scope. Pausing, completing, or
superseding the Goal revokes the grant. Contract-1 grants are inert. Overrides,
delivery, cancel, unrelated replies, and other consequential actions outside
the recorded classes still need their normal authority.

### Define, authorize, and audit a standing Goal

1. In the cockpit's Operator Goal Thread, send the complete `/goal` example
   in [AGENT_API.md](AGENT_API.md#standing-goal-contract-and-authorization),
   substituting your existing documentation Idea ID. Its Acceptance command
   is the repository's docs consistency module; Budget permits two derived
   Ideas and Derivation paths limits them to the three guides. Check
   `standing_intent.scope.contract` in status for `acceptance`,
   `derived_idea_budget`, `derivation_paths`, and empty `findings`.
2. Send `/delegate-approvals`, review the resulting Decision, and authorize
   it in the cockpit. This is also how to request a fresh grant when an older
   version-2 Decision lacks `derived_idea`: version 2 remains current, but old
   action classes never expand automatically. The fresh Decision binds the
   Goal digest, repository, epoch, and explicit `action_classes`, including
   `derived_idea`. Exactly one matching owner Answer with choice `authorize`
   must be recorded by the browser flow. An Agent API token can submit a
   message but cannot self-authorize this grant.
3. Read the Operator projection's `derivable_evidence` and `derived_budget`
   (`limit`, `consumed`, `remaining`). Each derived submission names a single
   `evidence_id`, states the fix, file, and regression test, cites it under
   `## Evidence`, and declares `## Writable paths` within the Goal bounds.
   The graph preserves the evidence, grant, Idea, and Mission lineage.
   `operator_brain.derived_budget_exhausted` asks only when remaining is 0
   and derivable evidence exists, once per Goal digest/evidence pair. It asks
   Brian to revise the budget and defaults to idle. Use `/goal` or
   `/supersede` with the revised full statement, then request and authorize
   its fresh grant; there is no budget-edit endpoint.
4. Read the recorded run with the local read-only report below, replacing
   `GOAL_ID` with the recorded standing Goal ID. The report opens the graph
   with `mode=ro`; it does not run acceptance commands or start a trial.

```sh
python3 tools/brain_zero_touch_report.py --goal GOAL_ID --json
```

The message routes are `POST /api/agent/v1/brain/message` (bearer Agent API)
and browser `POST /api/v1/brain/message` (owner identity and CSRF), with
`agent_role: "operator"`. Read status at `GET /api/agent/v1/brain/status`
and the thread at `GET /api/agent/v1/brain/thread`; browser twins use
`/api/v1/brain/status` and `/api/v1/brain/thread`. These are supported message
and read surfaces, not separate Goal acceptance or budget endpoints.

`/autopilot` is the repository-oriented alias in the delegation command
workflow: it creates or reuses a tagged Goal for Ideas the authorizing owner
queues in this repository and opens that grant. It can replace a custom Goal;
its built-in statement has no acceptance checks or derivation paths and has
budget 0. Keep `/delegate-approvals` for the custom Goal above. A paused
repository Goal needs owner resume; a rejected repository grant is asked
again on a fresh Goal. All grant effects still recheck their recorded scope.

Decision mode (`brain.decision_mode`, default `autonomous`; owner direction
2026-11-05: "by default we want to have fewer required decisions not more").
The next `/autopilot` card records the mode it asks for, and only the owner's
answer widens a grant. Under an autonomous card the Brain also lands its
goal's reviewed Builds and retries their delivery (class `deploy_adjacent`;
the merge gate still decides every merge), and sends corrective replies for
gate-blocked drafts and for failed Builds no binding review rejected, at most
four per Idea family. A gate-blocked Auto-merge notice then settles at once,
and the watchdog findings the Brain follows (`owner_wait`, `stalled_build`,
`driver_failure`, `queued_planning`, `failed_planning_job`, `stranded_planning`,
`empty_runway`, `verification_overrun.*`) are recorded as
`system_health.condition_recorded` Events. The four core stall monitors retain
all observations in either mode; their separate entity notification episodes
page only when existing evidence requires personal action.
`supervised` keeps the earlier rules and `manual` makes every Brain action
ask. Both only narrow an answered card, as does `brain.always_ask` (any of
`approvals`, `planning`, `retries`, `corrections`, `cancels`, `landing`). A
retry that the recovery diagnosis escalates still asks.

Under autopilot the Brain may also `hold` an owner idea until a named
in-flight mission in the same repository settles (target `idea_id`,
`until_mission_id`, `reason`): one `operator_brain.hold` Event, no grant
needed because nothing runs. While the hold stands, `plan_queued` for that
idea is refused (`brain.idea_held`); once the mission is merged, cancelled,
or parked as failed, the hold reads released and the next tick plans the
idea. This is how a dependent idea typed right after its prerequisite waits
its turn instead of being planned against a base that lacks it.

The iPhone app answers owner cards (the autopilot grant, delegation, goal
ratification) only when its bearer principal is marked as the owner's own
device on the host: `agent-os principal owner <principal_id>`. The Agent API
route then records channel `native` on the Answer; every other token records
no channel and cannot authorize. `agent-os principal owner <id> --clear`
removes the mark; `agent-os principal list` shows `owner` per principal.
Goal ratification ("Review Operator Brain outcome") stays browser-only: it
widens the Brain's own envelope, so a device token never ratifies. Never put
a marked principal's token into `AGENTOS_AGENT_TOKEN` for an MCP or CI
client: that client would become the owner channel.

`/repo <name>` points the Brain at another registered repository without a
restart. `<name>` is the registry slug (`btmerr/claude-recall`), the clone's
folder name when it is unique, or the full path. The move is recorded as an
`operator_brain.repository_assignment` Event and both Brain roles are rebuilt
at the new root; at the next serve start the newest assignment wins over
`AGENTOS_BRAIN_REPO`. Standing Goals stay with their repository: the Brain
finds the new repository's own Goal, and the old Goal waits until the Brain
is pointed back. Unknown or ambiguous names are refused.

Illustrative JSON excerpt from the zero-touch report (IDs, timestamp, and SHA
are placeholders for recorded facts):

```json
{
  "derived_ideas": [
    {
      "event_id": "DERIVED_ACTION_ID",
      "at": "2026-09-06T12:00:00Z",
      "idea_id": "DERIVED_IDEA_ID",
      "evidence_id": "ACCEPTANCE_EVENT_ID",
      "evidence_kind": "operator_brain.goal_acceptance",
      "grant_decision_id": "GRANT_DECISION_ID",
      "audit": "ok",
      "missions": [{"mission_id": "MISSION_ID", "final_state": "MERGED"}]
    }
  ],
  "acceptance": [
    {
      "event_id": "ACCEPTANCE_EVENT_ID",
      "at": "2026-09-06T11:00:00Z",
      "merge_commit": "0123456789abcdef0123456789abcdef01234567",
      "signal": "failed"
    }
  ]
}
```

`derived_ideas` includes recorded derivations even when their audit fails;
`audit` is `ok` or `FAIL`, and `missions` lists each recorded Mission's
`mission_id` and `final_state`. Inspect missing lineage or `FAIL` rather than
assuming a submission was authorized. The top-level report `status` is `PASS`
only for a nonempty covered Mission cohort that all reached MERGED, no related
owner touches after authorization, sufficient seed-cohort Missions (counted before adding derived Missions) if
`--expect-ideas` was supplied, and successful derived audits. Exit codes are 0 for PASS, 1 for
FAIL, and 2 for NO_DELEGATION. A failed acceptance observation can coexist
with report PASS: the acceptance list is evidence, not a Goal-completion gate.

Acceptance queues one durable job per Goal digest/exact merge commit pair,
only after a covered Mission has canonical MERGED settlement and an
unambiguous recorded merge SHA. It checks that SHA in a disposable checkout,
with network-disabled contained verification; it never substitutes current
HEAD. `passed` means all configured checks passed, `failed` means a check
returned an unsuccessful observation, and `unavailable` means the job could
not obtain a valid result (for example checkout, authority, or preflight
failure). Missing or ambiguous merge evidence cannot authorize a checkout.
Interrupted jobs retain their exact request and require explicit job retry.

The report's `acceptance` array contains only recorded Events. If there are
none, it is `[]`, not a synthesized passing or `not_recorded` Event. With
configured checks and no result, the Operator `goal_acceptance` projection
instead looks like this illustrative block:

```json
{"signal": "not_recorded", "goal_id": "GOAL_ID", "unsettled_jobs": []}
```

Unsettled jobs may appear in that list; when no acceptance checks are
configured, `goal_acceptance` is null. Neither acceptance signals nor a
zero-touch PASS imply Goal completion or live model success. The Delegation
Frontier is a separate read-only advisory comparison of historical routing
options; it does not issue grants or change execution authority.

Assistant and Operator have separate drivers and provider session maps. A hot
model or transport change first stops both old drivers. If a provider call has
not returned within the bounded join, runtime reports
`brain.reconfigure_in_flight` and starts no replacement; two generations must
never overlap. Generation stop and Goal lifecycle changes share one authority
gate with the final operational effect: revocation either wins and the effect
is refused, or waits for an already-started effect and its durable outcome to
finish before reporting the Brain off or the Goal changed.

Keep `brain.enabled=false` while deploying or reviewing a Brain change. The
first controlled activation is deliberately interactive-only:

1. Prove the exact deployed revision and confirm `/brain/status` reports the
   expected epoch with both roles off.
2. Set `brain.mode=interactive`, select the intended provider/models, and
   create one fresh assignment that names the exact Work or Build IDs it owns.
3. Enable Brain, ask one Assistant question, and verify its reply references
   that exact owner turn while creating no operational graph mutation.
4. Send one Operator follow-up and verify unrelated missions are absent, the
   assignment remains active, and any privileged proposal creates a human
   authorization rather than acting directly.
5. Disable Brain immediately on a scope, correlation, lifecycle, or provider
   isolation failure. Monitor mode requires a later explicit owner decision;
   passing the interactive canary does not enable it automatically.

The provider-switch continuity drill is disposable and fail-closed. It refuses
an active or paused Operator assignment, active Builds, queued follow-ups or
steers, and a non-empty Needs You queue. Its owner-only manifest checkpoints
each append so the same seed can resume after a process interruption and
`cleanup` can always close the exact drill-owned artifacts:

```sh
python3 tools/brain_continuity_drill.py seed \
  --repo-root /canonical/repository --manifest /owner-only/proof.json \
  --marker unique-visible-marker
# Change brain.transport/model, restart, then probe each generation:
python3 tools/brain_continuity_drill.py verify \
  --manifest /owner-only/proof.json --transport muse \
  --model muse-wonder-contributor --probe --stage muse-after-restart
python3 tools/brain_continuity_drill.py cleanup \
  --manifest /owner-only/proof.json
```

Cleanup rejects only the drill authorization, completes only the exact drill
Goal, and appends a retirement Memory that supersedes the temporary marker.
The original artifacts remain append-only evidence; the drill exits only when
its branch is inactive and its Needs You residue is zero.

### Registry inventory

Every key currently declared in `agentos/policy.py`. Types and defaults are
from code; the rationale column is the one-line judgment from the plan so
future sessions do not relitigate ON/OFF without new owner input.

Mission `max_files` and `max_diff_lines` remain approved estimates. A guarded
candidate above either estimate but below 2× continues with run-linked advisory
evidence containing the approved and observed counts. Reaching exactly 2× an
estimate is a fixed mechanical stop; writable-path violations remain hard stops
at every size. There is no size-ceiling setting or amendment Decision.

| Key | Type | Default | Judgment rationale |
| --- | --- | --- | --- |
| `workflow.mode` | enum (`guarded`\|`fast`\|`high_assurance`) | `guarded` | `fast` keeps contained execution, append-only history, approval preflight, draft delivery, exact deployment/rollback, and readiness. For missions outside `workflow.guarded_paths`, it skips mission verification, review/re-review, authority-envelope amendments, repeated interactive chain proofs, terminal co-occurrence rebuilds, and per-tick polling of completed draft work. `guarded` runs verification and binding review. `high_assurance` is an opt-in, versioned profile over that same pipeline: approval requires a current protected-acceptance suite and forbids preflight override; execution stays local and uses scoped executor egress; review must use a different provider with no same-provider fallback; delivery stops at an exact-head draft unless an owner explicitly requests merge. The approval Answer binds the exact profile digest, so later policy changes cannot downgrade an active Mission. The continuous-deploy candidate gate runs in every mode. Candidates take driver-selected focused checks, the structure ratchet, and required product smoke. Unknown coverage blocks release. Read-only terminal settlement observation and full-graph supersession cleanup remain enabled but are paced to five minutes instead of every driver tick. |
| `workflow.guarded_paths` | globs | `agentos/governance*`, `agentos/storage/governance*`, `tests/test_governance*`, `agentos/planning_scope_narrowing.py`, `agentos/brain_scope_narrowing.py`, `agentos/browser_*.py`, `agentos/brain_browser.py`, `agentos/storage/browser_jobs.py`, `agentos/oracle/images.py`, `tools/release_browser_proof.py`, `agentos/brain_maintenance.py`, `agentos/brain_maintenance_lineage.py`, `agentos/brain_planning.py`, `agentos/brain_landing.py`, `agentos/storage/landing_jobs.py`, `agentos/storage/cooccurrence_recovery.py`, `agentos/web/*`, `agentos/service.py`, `agentos/transitions.py`, `agentos/workflow.py`, `agentos/invariants.py`, `agentos/graph.py`, `agentos/storage/graph.py`, `agentos/admission.py`, `agentos/runner/*`, `agentos/deploy.py`, `agentos/server.py`, `agentos/policy.py`, `agentos/verification_preflight.py`, `agentos/verification_readiness.py`, `agentos/failure_cause.py`, `agentos/spec_gate.py`, `agentos/planning_consistency.py`, `agentos/oracle/planner.py`, `agentos/test_impact.py`, `agentos/repository_index.py`, `agentos/architecture_contract.py`, `agentos/git_inspection.py`, `agentos/overseer.py`, `agentos/repositories.py`, `agentos/principals.py`, `agentos/routing.py`, `agentos/routing_policy.json`, `agentos/routing_ledger.py`, `agentos/mission.py`, `agentos/bundles.py`, `agentos/manifest.py`, `agentos/prepared_candidate.py`, `agentos/remote_poll.py`, `agentos/remote_recovery.py`, `agentos/upstream_integration.py`, `agentos/result_acceptance.py`, `tools/test_gate.py`, `tools/release_gate.py`, `agentos/release_checks.py`, `tools/slopcheck.py`, `tests/gate_manifest.json`, `agentos/storage/writer_fence.py`, `agentos/storage/delivery_execution.py`, `.claude/*`, `AGENTS.md`, `CLAUDE.md`, `corpus/brain-doctrine*`, `.mcp.json`, `.codex/*`, `.githooks/*`, `.github/workflows/*` | Writable-path patterns that take the full guarded mission lane — verification and independent review — even under `workflow.mode=fast`; an empty override restores the mission fast lane except for the mandatory multi-user governance paths and their policy/service enforcement. Continuous deployment uses driver-owned protected checks and fails closed on unknown coverage; this mission review registry does not force a full-suite release. `agentos/mission.py` (Mission validation and the one-digest authority model) and `agentos/routing_ledger.py` (the deterministic mission classifier that decides how routing resolves) are guarded as routing authority surfaces: an unread fast-lane edit to either could widen what a Mission may claim or move it into a cheaper lane. |
| `checkpoint.mid_run_reviews` | bool | `false` | Mid-run judgment checkpoints were advisory noise that never changed an outcome; audit Events still record size when relevant. |
| `gate.load_scaling` | immutable bool | `false` | Host load is recorded diagnostically and never scales the verdict. |
| `fly_gate.pool_size` | int | `0` | Bounded pool of STOPPED Fly gate Machines reused across candidates (start with the candidate's exact config, let stop, leave for the next cycle); `0` keeps create-and-destroy per shard. A member that fails health is destroyed, and the post-run census still fails the gate while any gate Machine runs. |
| `fly_gate.sweep_stale_hours` | int | `24` | Age after which the bounded post-run sweep (at most 16 per run) destroys a STOPPED gate Machine beyond the pool bound, recording each destroyed id. |
| `verify.scope` | enum (`full`\|`relevant`) | `full` | Full suite by default; `relevant` is a configurable escape hatch until trusted. |
| `verify.base_failure_diffing` | bool | `true` | Classify pre-existing base-branch failures as infrastructure, not mission failure. |
| `verify.rlimit_address_bytes` | int | `4398046511104` | Address-space containment bound; failure means the process actually requested unavailable memory, not that time elapsed. |
| `verify.rlimit_nproc` | int | `1024` | Process-count containment allowance; it bounds actual descendant fan-out, not duration. |
| `admission.max_concurrent_per_repo` | int | `3` | Per-repo optimistic concurrency cap K. |
| `engine.slots` | string | `claude=2,codex=2,grok=1,kimi=1,opencode=1,muse=1` | Concurrent RUNNING cap per engine; subscription-window headroom, not CPU, is the scarce resource. Serialized `engine=count` pairs (the `AGENTOS_ENGINE_SLOTS` bootstrap format); a configured engine absent from this string uses the registry-defined fallback. |
| `driver.poll_seconds` | float | `5.0` | Server Driver poll interval for RUNNING / DRAFT_READY missions. |
| `brain.driver_interval_seconds` | float | `45.0` | Operator Brain driver tick interval when the brain is enabled. |
| `brain.enabled` | bool | `false` | Opt-in safety switch for the Brain team; changes apply without a serve restart. A fresh install never starts Brain autonomously. |
| `brain.mode` | enum | `interactive` | `interactive` responds only to owner turns; `monitor` also watches state changes. |
| `brain.transport` | enum (`codex`\|`claude`\|`grok`\|`kimi`\|`opencode`\|`muse`) | `claude` | Provider used for new Assistant and Operator turns. The default is the subscription Claude CLI (owner vendor order, 2026-10-07), so the Brain needs `claude` logged in; a Claude model id is dropped when the Brain fails over to another vendor's transport. Muse starts every turn fresh because its `exec --session-id` flag is not a documented resume contract; graph-side role context remains authoritative. Non-Oracle Hermes is deliberately absent. |
| `brain.model` | string | blank | Optional provider model identifier; blank uses the transport default. |
| `brain.conversation_model` | string | `claude-fable-5-1` | Model for Assistant owner-conversation turns; blank falls back to `brain.model`, then the transport default. |
| `brain.monitor_model` | string | `claude-opus-5-5` | Model for Operator turns; same fallback. The roles have independent drivers and provider session maps. Durable memory is graph state (current-epoch assignment, role-scoped thread tail, provenance), never a model session; CLI session resume is only a per-role, per-transport optimization. |
| `brain.effort` | enum | `medium` | Reasoning effort for new Brain turns. |
| `scope.tool_pollution_ignore` | immutable globs | `uv.lock`, `.DS_Store`, `*.lock` | Fixed narrow pollution allowlist; ordinary settings cannot add globs that hide writes. |
| `scope.writable_path_enforcement` | immutable bool | `true` | Harness writable-path bounds are constitutional and cannot be switched off. |
| `scope.executor_egress` | enum | `open` | `scoped` runs the write-sandboxed engines and codex inside the executor egress cell (loopback-only profile plus a per-run allow-list proxy); `open` keeps each engine's own network posture. |
| `review.cross_vendor_required` | immutable bool | `true` | Independent cross-provider review cannot be waived through settings. |
| `review.effort_tier` | enum (`low`\|`medium`\|`high`) | `medium` | Default review effort when the mission does not set one (current behavior). |
| `review.verdict_mode` | enum (`scorer_derived`\|`model_authored`) | `scorer_derived` | How the binding approve/block bit is derived. `model_authored` is an explicit owner override for setups whose review provider exposes no logprobs; the default derives the verdict mechanically from the configured grade scorer. |
| `review.preferred_engine` | enum (`auto`\|`claude`\|`codex`) | `auto` | Named preferred independent reviewer moved to the head of the auto chain; `auto` keeps transport order. |
| `autonomy.ceremony_auto_answers` | bool | `true` | Allow the recorded ceremony auto-answer path for pure-formality Decisions. |
| `brain.transport_pinned` | bool | `false` | Pin the Brain to its configured transport instead of allowing fallback rotation. |
| `notify.safe_notification_actions` | bool | `false` | Default-off switch for one-tap `POST /act/<nonce>` capability URLs on eligible safe recovery Decisions (single-use, 15-minute expiry, digest/choice/channel/actor-bound; credentials never appear in notification payloads). |
| `github.quota_deferrals` | bool | `true` | Pause GitHub work when the secondary rate limit is engaged. A watchdog observes the recorded capacity window and opens one durable **Resume once / Keep paused** decision when it ends; it never repeats the GitHub action automatically. |
| `github.automerge` | bool | `true` | Global automatic-merge switch. The initial merge attempt immediately after delivery requires this plus an active repo-scoped grant. Later Driver observations are read-only and open one exact **Merge once / Recover once / Keep open** choice instead of replaying merge or redelivery; explicit operator merges remain available when off. |
| `github.automerge_rearm_limit` | int | `3` | After a red composition gate blocks a grant-authorized automatic merge, re-arm that merge once per new main base the attempt was not tried on, up to this many times per mission; `0` keeps the one-shot rule. A red lane naming a module the candidate's own files impact never re-arms. Each re-arm records its own **Merge once** card and `delivery.recovery_requested` event. |
| `cards.reraise_blocked` | bool | `false` | Do not re-raise a blocked card for the same PR (kills inbox spam); auto-withdraw on close remains. |
| `delivery.supersession_closes_pr` | bool | `true` | Close the superseded PR when a revised-spec supersession lands. |
| `notify.digest_max_count` | int | `5` | Flush a routine notification digest after this many pending events. |
| `notify.digest_max_age_seconds` | int | `600` | Flush a routine notification digest after this many seconds. |
| `notify.needs_you_hold_down_seconds` | int | `180` | Wait before sending a Needs-you push, then re-check that the Decision is still unanswered. Blocked-recovery Decisions do not wait. |
| `jobs.history_retention_days` | int | `7` | Planning-panel history retention before prune/collapse. |
| `queue.auto_groom` | bool | `true` | Retire queued Ideas automatically only when the lifecycle matcher finds complete merge-Receipt evidence. |
| `planning.auto_retry_attempts` | int | `1` | Bounded pre-approval retry count for typed infrastructure failures and at most one empty proposal; it never changes the selected engine. |
| `missions.page_default` | int | `50` | Default page size for the public mission collection. |
| `missions.page_max` | int | `100` | Maximum page size a mission-collection request may request. |
| `graph.window_default` | int | `1500` | Default node window for graph listing endpoints. |
| `graph.window_max` | int | `4000` | Maximum node window for graph listing endpoints. |
| `database.budget.interactive_statement_ms` | int | `5000` | Statement timeout for the interactive class (routes, ticks, projections; the default for every native transaction). The lock timeout stays 500 ms below it. |
| `database.budget.job_statement_ms` | int | `30000` | Statement timeout for the job class (planning jobs and Brain turns). |
| `database.budget.job_lock_ms` | int | `20000` | Lock timeout for the job class, clamped below the job statement timeout. |
| `database.budget.report_statement_ms` | int | `60000` | Statement timeout for the report class (harvests and scoreboards); snapshot reads only. |
| `brain.autonomy` | enum | `ask_all` | Presentation preference only (`ask_all`, `light_auto`, or `standard_auto`); it grants no action authority. The durable repository/action-class trust ledger is the sole authorization source. |
| `brain.trust.required_ratifications` | int | `3` | Consecutive explicit successful ratifications needed before one eligible repository/action class may use do-and-report mode. |
| `brain.trust.auto_ratify_window_seconds` | int | `0` | Time window for policy-attributed automatic ratification of an eligible completed action; zero disables it. |
| `protected_paths.enforced` | immutable bool | `true` | Enforcement-layer path edits always retain protected review treatment. |
| `deslop.emit_enabled` | bool | `false` | Run the bounded recurring deslop-Idea emitter; the owner must enable it explicitly. |
| `deslop.max_open_ideas` | int | `3` | Maximum number of queued deslop-tagged Ideas the emitter may leave open. |
| `safety.kernel_sandbox` | bool | `true` | Safety floor — see above; not toggleable. |
| `safety.digest_bound_approval` | bool | `true` | Safety floor — see above; not toggleable. |
| `safety.append_only_graph` | bool | `true` | Safety floor — see above; not toggleable. |
| `safety.csrf_auth` | bool | `true` | Safety floor — see above; not toggleable. |
| `safety.agent_token` | bool | `true` | Safety floor — see above; not toggleable. |

To change a non-floor default permanently in code, edit the corresponding
`_p(...)` entry in `agentos/policy.py` and record why; to change runtime
behavior without a deploy, use `/settings` or `POST …/policy/{key}` and
confirm the `policy.changed` Event in history.

The separate `review_scorer.json` configuration accepts an optional
`request_profile`. Its default, `chat-logprobs-v1`, preserves existing GPT-4.1
requests. The `gpt-6-sol-logprobs-v1` profile requires model `gpt-6-sol` and
sends `reasoning_effort: "none"` with `max_completion_tokens: 1`.
Both retain temperature zero, top-20 log probabilities, the A–T grade map,
three criterion calls and the existing strict approval threshold.
Other GPT-6 models and mismatched profiles are refused before a request.
This is documented request support, not provider qualification or activation.
Each attempted score retains requested identity separately from returned model
and token usage in Review usage observations. Missing facts and price remain
unknown. A later criterion failure preserves earlier observed usage. Existing
scoring history remains readable. See the [official Chat Completions contract](https://developers.openai.com/api/reference/resources/chat/subresources/completions/methods/create).

### Supersession cleanup

The recurring server driver reconciles durable `supersedes` relationships,
including relationships whose successor merged before the current process
started. After the successor Mission has a durable merge receipt, an OPEN pull
request delivered by the predecessor receives one explanatory comment citing
the merged successor pull request and Mission, then is closed. A closure receipt
and a stable hidden comment marker make later ticks and restarts idempotent;
failed observations or mutations record no success and remain retryable.
A candidate-gate failure is the exception: it is bound to that exact commit in
`continuous-deploy.json`, and later minute ticks do not rerun the same red
candidate. A new `origin/main` commit is the explicit retry signal; successful
deployment clears the recorded failure.
Code symbol: `MissionService.reconcile_supersession_cleanup`.

### Worktree and remote-branch housekeeping

`tools/housekeeping.py` is fail-closed and dry-run by default. It inventories
registered worktrees below the configured state worktree root, then joins them
to complete mission replay evidence. A registered worktree with no replay owner
is reported and skipped. A worktree is eligible only when its replay owner is
displayed as `MERGED`, `CANCELLED`, or `SUPERSEDED`, its registered repository
and branch match the replay, and its head is either reachable from the recorded
base or backed by an exact closed pull request.

Remote `agentos/*` refs are stricter: every ref is reported, but deletion is
planned only when replay records at least one owning Mission, every owner has a
terminal displayed state, and exact-head pull-request proof has no open PR.
A closed PR without replay ownership is never sufficient. Enumeration,
integrity, GitHub response, or PR-proof errors set `discovery_complete=false`
and prevent all mutation.

Run a fresh preview and retain its `plan_digest`:

```sh
python3 tools/housekeeping.py --dry-run
```

When a repository was renamed after historical Missions were recorded, declare
the current identity explicitly:

```sh
python3 tools/housekeeping.py --dry-run \
  --repository /Users/owner/agent-os-v1=btmerr/agent-os-v1
```

This is a proof-bound identity override, not a rewrite of graph history. Before
discovery, housekeeping reads the single raw local `origin` from isolated
repository config and requires its credential-free HTTP(S) or SSH identity to
match both the configured GitHub authority and `OWNER/REPO`. Missing, multiple,
credential-bearing, malformed, or mismatched origins abort the whole plan
without printing the URL. Once proved, the configured slug is the effective
identity for comparisons, pull-request proof, replay branch ownership, remote
ref discovery, and the leased push target. Without `--repository`, recorded
slugs retain authority and conflicts between historical slugs still fail
closed. Override-dependent worktree actions bind the normalized, credential-free
GitHub authority into `plan_digest`, so changing authorities between preview and
execution invalidates confirmation even when the slug and action set are
otherwise unchanged.

Execute only that exact, freshly re-enumerated action set:

```sh
python3 tools/housekeeping.py --execute \
  --confirm-plan-digest <plan_digest-from-the-dry-run>
```

The digest is SHA-256 over sorted deletion-action identities. Execute mode
replans from live mission, replay, worktree, ref, and pull-request evidence;
a missing or mismatched digest performs no mutation. Worktree identities bind
the repository, path, branch, exact registered HEAD, owner Mission and
displayed state, plus any pull-request proof. Remote identities bind the exact
ref object SHA, every owner and displayed state, and each proof pull request's
number, state, and `head.sha`. A closed PR proves deletion only when its
`head.sha` equals the exact worktree HEAD or remote ref SHA being reclaimed.

After digest confirmation, one global recheck must reproduce every bound
worktree, owner state, ref SHA, and pull-request identity before any deletion
starts. Each target is checked again immediately before its own mutation. An
advanced worktree, moved ref, reopened/replaced PR, changed owner state, or
unavailable proof fails closed; the affected mutation never runs, and a
failure in the global pass prevents all mutations.

Worktrees with tracked, untracked, or ignored content are retained; cleanup never
uses forced worktree removal. Remote deletion is a Git push with an explicit
`--force-with-lease=refs/heads/<branch>:<planned-sha>`, so an advance after the
last read still makes the server reject deletion instead of deleting the new
tip. Its URL retains the validated API authority and port and is digest-bound to
the REST-proof slug; local `origin` is never the target. The leased push excludes
inherited Git config, repository, object, and proxy variables, then injects only
its exact object store, disabled hooks, and authority-scoped authentication.
GitHub REST calls use the ordinary Bearer token. Git smart-HTTP instead receives
an exact-scheme-and-authority `Authorization: Basic` extra header whose username
is `x-access-token` and whose password is the same token; the credential never
enters the remote URL or command arguments. Missing, empty, whitespace/control,
or non-ASCII tokens fail planning before local deletion. Push failures redact
both the plain token and its reversible Basic representation before entering a
report or error. Custom GitHub Enterprise authorities and ports remain part of
the header scope. URL rewrites cannot redirect it.
REST remains the read-side enumeration and proof mechanism. After deletion,
pull-request identities are read once more. If the proof changed at the
mutation boundary, cleanup recreates the exact planned SHA only while the ref
is still absent, records the failure, and does not claim the branch removed.

Remote comment and close mutations require both
`delivery.supersession_closes_pr=true` and an active merge grant explicitly
covering the shared repository. CLOSED and MERGED predecessor pull requests are
terminal and never enter gating, redelivery, push, merge, or reopen paths.
Read-only CLOSED observation is not grant-bound: it withdraws unanswered
Mission decisions in the append-only graph, as does local Mission close-out, so
web, mobile, native, and notification consumers all see the same filtered
decision projection without requiring a cockpit visit.

## Fast-lane operating mode

Set `workflow.mode=fast` to run owner-approved work without mission
verification or review — except missions whose writable paths match
`workflow.guarded_paths`, which take the full guarded lane regardless. The
same blocking approval preflight runs in both modes. Fast mode still uses
write-contained execution, records append-only history, and delivers
the resulting change.
Continuous deployment's candidate gate is not skipped in fast mode. Every
candidate takes focused checks selected from the architecture map, driver-owned
protected checks, and transitive test consumers, plus required product smoke.
The repository-wide lanes always run, whatever the candidate touched: the
structure ratchet, the architecture contract, the mission-get census
(`test_mission_contract`), docs consistency, and the two scans of every
agentos module that no import links to a change: the effect inventory
(`test_effect_gateway`) and the SQL cost pattern check (`test_sql_cost_patterns`)
(`agentos.test_impact.RELEASE_WIDE_MODULES`), so a merged change cannot leave
every later landing red on one of them.
Unknown coverage blocks release with the uncovered path and remedy; it never
falls back to the full suite.

Owner-authored specifications can enter this lane through `submit_spec`, either
with `POST /api/agent/v1/specs` or the MCP `submit_spec` tool. The server
re-observes the repository identity and current base before accepting the
specification, then records the same digest-bound approval used by the ordinary
mission path. Delivery may automerge only when the repository has the recorded
repo-scoped automerge grant (and the automerge policy remains enabled).

To restore mission verification and review for every path, set
`workflow.mode=guarded` — or widen `workflow.guarded_paths`; emptying that
list restores fast-everywhere. The setting hot-reloads through the policy
registry, so rollback does not require a serve restart.

## High-assurance operating mode

Set `workflow.mode=high_assurance` only for repositories with a current
owner-controlled protected-acceptance suite. Version 1 uses the ordinary
Guarded pipeline and adds fail-closed requirements. Version 2 is selected for
new approvals and adds hard runtime bounds while preserving recorded v1
approvals unchanged:

- approval binds `agentos.workflow-profile.v1` and refuses a preflight override;
- execution stays on the local qualified macOS path and forces the scoped
  executor egress cell without changing the global egress setting;
- version 2 treats the approved `limits.timeout_seconds` as a hard deadline,
  kills the complete provider process group when it expires, and applies
  profile-bound CPU, process-count, and open-file ceilings before provider
  exec; the outcome records requested and applied values;
- macOS resident-memory enforcement remains unavailable and is reported as
  such rather than claimed;
- an engine without write containment or declared provider egress hosts is
  refused before launch;
- the binding reviewer must use a different provider; an unavailable
  independent reviewer blocks instead of falling back to the executor's
  provider;
- delivery creates an exact-head draft pull request and never invokes
  automatic merge. Explicit owner merge keeps the existing prospective gate.

Fast and Guarded keep their existing behavior. A missing High-assurance
control blocks only the selected Mission with a named reason. Changing live
policy after approval does not change that Mission's recorded profile or
upgrade a version 1 approval to version 2.

## Local recovery backup sets


The running server (`agentos serve`) creates no backups on its own. Owner
decision 2026-09-12: the automatic hourly sets, 6.8 GiB each for a 1 GiB
database plus an iCloud mirror, consumed 120 GiB and helped fill the disk.
Setting `AGENTOS_BACKUP_INTERVAL_SECONDS` to a positive number in the service
posture turns the startup-and-periodic scheduler back on at that interval;
explicit backups go through `agentos.backup.create_backup`. One set is
identified by a shared timestamp and contains:

```
<state root>/backups/graph-<timestamp-ns>.sqlite3
<state root>/backups/policy-<timestamp-ns>.json
<state root>/backups/operational-<timestamp-ns>.sqlite3
<state root>/backups/runs-manifest-<timestamp-ns>.json
<state root>/backups/backup-set-<timestamp-ns>.json
```

(`<state root>` is `~/.local/state/agent-os-v1` unless `AGENTOS_STATE_ROOT`
overrides it. `AGENTOS_DISK_FLOOR_BYTES` sets that host's execution disk
floor for admission and readiness; `0` disables it, which is what the
release gate's shards, the Fly gate machines and `operator.py prove` set,
since a disposable test process must not be held by the volume it runs on.) The graph and operational databases are copied with SQLite's
backup API so live WAL data is included. `policy.json` is copied after it is
proved to be a readable JSON object; absence is recorded as `{}`, which has
the same effective-policy meaning (registry defaults). The runs manifest lists
the state-root-relative path, SHA-256, and size of every regular file under
`runs/` currently referenced by an Evidence or Receipt node. The backup-set
manifest binds all four members by name, SHA-256, and size and records the
recovery enrollment note described below.

All members land under temporary names. Companions are renamed first and the
graph last, so the established `graph-*.sqlite3` glob remains the completion
index and never mistakes a companion for another snapshot. Rotation keeps the
newest 8 *sets* (`BACKUP_RETAIN = 8`) and removes all companions of an expired
graph. A graph file without `backup-set-<timestamp-ns>.json` remains readable
as a legacy snapshot, but it is not a complete recovery backup.

### Recovery boundary: what one backup can restore

A complete local backup set alone restores the append-only graph, effective
owner policy overrides, and `operational.db`, including raw APNs push tokens.
It does **not** contain the bytes under `runs/`: its manifest only proves which
referenced artifacts must also be recovered from the surviving state root or
a separately provisioned archive. Missing referenced files make the restore
drill fail with a bounded sample. It also does not contain repositories,
worktrees, engine/provider credentials, GitHub credentials, iCloud content, or
epoch archives.

Agent API enrollment-token secret material is deliberately excluded. After a
machine or state-root recovery, re-issue an enrollment token; never try to
recover the old token from this set. This requirement is recorded as
`agent_token_reenrollment_required` in every backup-set manifest.

### Run-stream retention: the labeled corpus is append-only

The per-run directories under `<state root>/runs/` are not scratch output.
Together with the graph they form a labeled corpus: every stream carries a
mechanically verified outcome (gates, tests, review), which is the raw
material for engine scorecards, phase-dwell baselines, failure forensics,
and any future learning work. Two standing rules keep it usable:

1. **No automatic pruning.** No Agent OS code path deletes run directories,
   and none may be added. Removing or compacting run streams requires an
   explicit owner decision, and the removal must be preceded by an archival
   step recording location and content digests — the same shape as the
   graph epoch mechanism. Disk pressure is surfaced, never silently fixed:
   `agentos doctor` reports `runs_on_disk` (directory count and total
   bytes) so growth is watched instead of discovered.
2. **The rendered prompt is durable on the Run node.** The supervisor
   deletes `run_dir/prompt` when a run ends; the exact prompt the engine
   received is recorded in the graph Run node payload (`payload["prompt"]`,
   pinned by `tests/test_spawn_stagger.py`), and remote launches carry it
   in `launch.json`. Joining `runs/<id>/stdout` with the Run node yields a
   complete (input, trajectory, verified outcome) record per run.

## The backup mirror

After every successful local rotation, the graph member is also published —
atomically, same temp-then-rename pattern — to the configured backup mirror.
The mirror is resolved in this order:

1. `AGENTOS_BACKUP_MIRROR`, when set to a non-empty value. The directory is
   created on first publication. Use this for any mounted or synced folder
   you actually trust (external drive, network mount, synced folder).
2. Otherwise `~/Library/Mobile Documents/com~apple~CloudDocs/agentos-backups`,
   but only when that iCloud Drive parent folder exists on the machine. On
   machines without iCloud Drive, no mirror is configured and rotation
   simply continues local-only.

The mirror keeps its own bounded rotation of the newest 8 graph snapshots
(`MIRROR_RETAIN = 8`). Policy and operational state deliberately remain in the
permission-contained local set; a normal drill that selects the mirrored graph
uses the exact-timestamp local companions and reports each member's source.
Consequently the mirror directory by itself is a graph-only legacy recovery,
not a complete recovery set. Offsite publication of the complete set and the
manifested `runs/` bytes remains owner-provisioned separately.

Mirror limitations, explicitly:

- The mirror is a *local path*. iCloud Drive (or any synced folder) uploads
  on its own schedule; publication only guarantees the file landed in that
  folder, not that it reached any server. There are no upload-completion
  guarantees, no cloud-provider APIs, no encryption, and no credentials
  managed here.
- iCloud may evict local copies (dataless placeholders). Reading an evicted
  snapshot blocks on download or fails; the restore drill reports that as a
  copy/open failure, not as data loss.
- Mirror publication is best-effort by design: a mirror failure is logged
  and never removes, truncates, or corrupts the completed local snapshot.
  Doctor reports the mirror as behind when the newest local snapshot has no
  mirrored graph copy. `mirror.newest_set` reports the mirror's graph-only
  incompleteness, while `mirror.uses_local_set_companions` states whether the
  exact local set completes the drill source.

## Disposable compact graph projection

Build a smaller read-side SQLite artifact from one completed immutable snapshot:

```
python3 -m agentos.graph_projection \
  <state-root>/backups/graph-<timestamp-ns>.sqlite3 \
  <state-root>/projections/graph-read.sqlite3
```

The command refuses the live graph when it has a non-empty WAL sidecar, refuses
an invalid SQLite database or graph hash chain, and refuses a destination that
could overwrite the source. It reads the source through SQLite's immutable
read-only mode, hashes the source file before and after the build, and publishes
the projection with an atomic replacement. A successful JSON report gives
source and projected file bytes, source and projected payload bytes grouped by
node type and Receipt `effect`, and Receipt value bytes grouped by top-level
field. Node and edge counts are reported separately and remain unchanged; this
is payload compaction, not node aggregation.

Inspect the artifact with ordinary read-only SQLite queries:

```
sqlite3 <state-root>/projections/graph-read.sqlite3 \
  "select key,value from meta order by key"
sqlite3 <state-root>/projections/graph-read.sqlite3 \
  "select type,count(*),sum(source_payload_bytes),sum(projected_payload_bytes)
   from nodes group by type order by type"
sqlite3 <state-root>/projections/graph-read.sqlite3 \
  "select receipt_effect,field,source_value_bytes,projected_value_bytes
   from receipt_field_measurements
   order by source_value_bytes desc limit 30"
```

Every projected node retains its source `id`, `type`, `schema_version`,
`created_at`, `digest`, and `chain_hash`; every source edge is copied with its
identity and connectivity unchanged. Receipt and Evidence payloads instead
contain readable bounded summaries plus `_projection.source_digest`. Historical
executable, toolchain, dependency, runtime, containment, environment, output,
and other large expansions remain only in the source snapshot.

The `meta` table labels the database `authoritative=false`, `derived=true`, and
`disposable=true`. Its copied `digest` and `chain_hash` columns attest the full
source payloads and therefore intentionally do not validate the summary bytes.
Complete payload retrieval, graph integrity authority, backup, and restore
always use the append-only source graph or its completed snapshots. No server,
API, MCP, web, native, or terminal consumer switches to this artifact
automatically.

Refresh by rerunning the same command against a newer completed snapshot and
the same destination; atomic replacement keeps readers from seeing a partial
build. Discard the projection by deleting only the derived destination after
checking its `meta` labels. Never delete, vacuum, rewrite, or substitute the
authoritative snapshot. The projection is not a backup.

New verification Receipts use `verification-receipt.v4`. Directly consumed
candidate, command, containment, and output facts remain readable, while
executable, toolchain, dependency, runtime, definition, platform, and
environment expansions are represented by SHA-256 bindings and re-observation
paths. Validation regenerates those identities and fails closed on drift.
Historical expanded `verification-receipt.v3` rows remain valid and
consumable.

## Restore drill: `agentos restore --verify`

Backups you have never restored are hopes, not backups. The drill proves the
newest graph can be read **and** its recovery set is complete:

```
agentos restore --verify
```

What it does, in order:

1. Selects the newest completed graph across the local rotation and the
   mirror. The mirrored graph is preferred on a tie; its exact-timestamp local
   policy, operational, runs-manifest, and set-manifest companions complete the
   drill source. Either graph location is a valid fallback, but a mirror with
   no corresponding local companions is reported as an incomplete set.
2. Copies every available set member into a fresh temporary directory. The
   source set and live database are only ever read — this command never
   overwrites the live graph, and in-place restore is deliberately unsupported.
3. Validates the backup-set schema; every member's required name, SHA-256, and
   size; policy JSON readability; and operational SQLite integrity.
4. Reads the runs manifest and checks the still-external artifact files. A
   missing or changed referenced file is a failure with at most 25 sampled
   paths in the finding; artifact bytes are never copied into the backup.
5. Runs `PRAGMA integrity_check` on the graph copy.
6. Opens the copy through the graph's read-only path and replays the
   complete node hash chain (every payload digest plus every `chain_hash`
   link, the same verification doctor runs against the live graph).
7. Prints structured JSON and, only after every check passed, atomically
   records the successful drill timestamp under the state root
   (`<state root>/backups/restore-drill.json`).

Example output:

```json
{
  "ok": true,
  "mirror_path": "/Users/you/Library/Mobile Documents/com~apple~CloudDocs/agentos-backups",
  "mirror_source": "default",
  "snapshot": "graph-1784567890123456789.sqlite3",
  "snapshot_path": "/Users/you/Library/.../agentos-backups/graph-1784567890123456789.sqlite3",
  "source": "mirror",
  "backup_set": {
    "complete": true,
    "schema": "agentos-backup-set.v1",
    "member_sources": {"graph": "mirror", "policy": "local", "operational": "local", "runs_manifest": "local", "set_manifest": "local"},
    "findings": []
  },
  "findings": [],
  "verified_at": 1784569999.123,
  "sqlite_integrity": "ok",
  "chain": {"healthy": true, "checked_count": 4123, "grandfathered_count": 0, "first_break": null},
  "restored_nodes": 4123,
  "live_nodes": 4150,
  "restored_edges": 3901,
  "live_edges": 3922,
  "node_count_difference": 27,
  "edge_count_difference": 21
}
```

`source` tells you which copy was verified (`mirror` or `local`). The count
differences are context, not failures: a snapshot normally trails the live
graph by however much work landed after it was taken.

Exit status and failure interpretation:

- `0` — the complete set validated, the graph restored, SQLite integrity
  passed, all referenced run artifacts were present and unchanged, and the
  graph hash chain replayed cleanly.
- `1` — verification failed; the JSON `error` field says why:
  - `no_snapshot` — no completed snapshot in the local rotation or mirror.
    The server has not completed a backup yet (or both locations were
    wiped).
  - `copy_failed` — the snapshot could not be copied out of its source
    (evicted iCloud file, permissions, failing disk).
  - `open_failed` — the copied file could not be opened as a graph
    database.
  - `sqlite_integrity_failed` — SQLite itself reports corruption. Treat the
    source as lost; check older snapshots and the other location manually.
  - `chain_invalid` — the file is a valid database but the graph's
    content digests or hash chain do not verify. The `chain` field names
    the first broken node and reason.
  - `backup_set_incomplete` — the graph itself was readable, but recovery is
    incomplete. Inspect the stable `findings[].code` values:
    - `incomplete_set` — summary finding; legacy graph-only snapshots always
      carry it rather than reporting a false green.
    - `backup_set_manifest_missing` / `backup_set_manifest_unreadable` — no
      usable set descriptor exists.
    - `backup_set_member_missing` / `backup_set_member_invalid` — a bound
      member is absent or no longer matches its recorded name, size, or digest.
    - `policy_missing` / `policy_unreadable` — the policy member cannot be
      restored as a JSON object.
    - `operational_db_missing` / `operational_db_unreadable` — mutable
      operational state, including raw push tokens, cannot be restored.
    - `runs_manifest_missing` / `runs_manifest_unreadable` — the external
      run-artifact recovery expectation is unavailable.
    - `referenced_evidence_artifact_missing` /
      `referenced_evidence_artifact_changed` — an Evidence/Receipt-referenced
      run file is absent or differs from its manifested identity; `sample`
      contains at most 25 affected paths.
- `2` — usage error: `restore` without `--verify`.

A failed drill never records freshness, so doctor keeps warning until a
drill genuinely succeeds.

## Operating cadence

Run `agentos restore --verify` at least every seven days. Doctor surfaces
the state under `backups` in its JSON report:

- `mirror.path` / `mirror.source` — the resolved mirror and whether it came
  from `AGENTOS_BACKUP_MIRROR` (`environment`) or the iCloud default
  (`default`), or `unavailable` with no path.
- `mirror.newest_path` / `mirror.newest_age_seconds` and
  `mirror.behind_local` — whether the mirror holds the newest local
  graph snapshot. `mirror.newest_set` shows that the mirror is graph-only;
  `mirror.uses_local_set_companions` is true only when the exact local set is
  available to complete it.
- `newest_set.complete`, `.members`, and `.findings` — the full local set's
  member and external-artifact status, including named recovery gaps.
- `last_restore_drill` with `age_seconds`, and `restore_drill_fresh`.
- `warnings` — actionable strings when the default iCloud mirror is
  unavailable (no off-volume mirror active), when the mirror is missing or
  behind the newest local snapshot, and when no successful restore drill
  has completed within seven days.

After a successful drill and a rotation that published the graph to the mirror,
all actionable warnings clear while the mirror's graph-only boundary remains
explicit in its structured set report.

# Owner-managed remote execution hosts

Remote execution is opt-in. With no `hosts.json` in the Agent OS state root,
admission and execution remain local-only. The owner may create:

```json
{"hosts":[{"name":"jamburgr","destination":"jamburgr-live",
  "repository_path":"/absolute/path/to/agent-os-v1",
  "engines":["codex","grok","kimi"],
  "engine_slots":{"codex":2,"grok":2,"kimi":2}}]}
```

Names are stable display identities, `destination` is an SSH destination,
`repository_path` is an absolute existing clone, and `engines` is an allowlist.
`engine_slots` declares each advertised engine's positive concurrent-run
capacity; an advertised engine omitted from that map has one slot. Host entries
are ordered declarations. Unknown fields, duplicate names, non-positive slot
counts, slot keys outside the allowlist, and malformed JSON are rejected
fail-closed at service startup, so an invalid declaration can never silently
enable an unbounded or partially parsed execution pool. No credential, key,
token, password, environment value, or credential-file path is accepted in
this file.

The production jamburgr entry uses `jamburgr-live`, an SSH alias in
`~/.ssh/config` for the LAN mDNS destination `jamburgr.local`. The LAN route is
intentional: macOS Tailscale runs in the GUI login session, so an unattended
reboot strands the tailnet path at the login window. jamburgr declares two
slots each for codex, grok, and kimi. Claude stays parked on Seatbelt-over-SSH
hosts until a later owner-approved isolation change, not until a profile grant:
the remote Seatbelt profile is not widened with `securityd`, `mach-lookup`, or
user-keychain file grants, so a login-keychain-bound engine dies in about one
second with `Not logged in - Please run /login`. `hosts.json` hand-edits are
not the auth-failure control.

Remote isolation is the interim Seatbelt-over-SSH tier selected in
`corpus/notes/2026-08-08-remote-host-tier-decision.md`. Its
`interim-remote-tier-seatbelt-ssh` entry in `agentos/sunsets.py` records a
2026-10-15 maintenance reminder. Dates do not fail release tests; the planned
successor is microVM/container-class isolation.

One time, the owner must establish tailnet/SSH access, configure the clone's
`origin`, and log Git and each enabled engine CLI in on the remote computer.
Install the trusted Agent OS checkout in that host's Python environment. The
remote controller uses `python3 -I -m agentos.runner.remote`, so imports must work
outside the target checkout and cannot depend on its current directory or
`PYTHONPATH`.
Agent OS never installs tools, copies credentials, or clones a repository.

Run `agentos doctor` after setup. `not_probed` means no network/auth probe was
requested; `executable_missing` and `login_missing` are engine-pool failures;
`unreachable` parks the affected host; `stale_clone` means clone/origin/version
or clock checks need owner attention; `healthy` is ready. Keep the remote clone
on the same Agent OS version as the laptop: update it manually, rerun doctor,
then retry under the unchanged approval digest. Remove abandoned remote
worktrees and run directories only after their local evidence and candidate
branch are retained.

Remote runs create a unique worktree and `agentos/<run>` branch at the approved
base. The remote supervisor executes the engine, commits its output, and returns
only `{base_commit, branch, head_commit}`. It does not run verification, build a
manifest, push, review, or deliver. The laptop first records a durable local Run
and worktree allocation. It then transfers that exact head once, refuses a
missing or altered branch head, and runs the ordinary local manifest,
verification, review, delivery, prospective merge, and exact-head merge path.
A worker restart after adoption resumes from the local allocation without
transferring the branch again. For recovery, restore SSH or host-local login,
confirm doctor is healthy, and retry; transport failures do not spend executor
fix attempts.

## Database cost

PostgreSQL counts every statement in `pg_stat_statements` since its last
reset. Compare cost as per-hour rates, never as raw totals, because the
window differs between readings.

- **See the cost now.** `python3 tools/db_cost_report.py` prints the top
  statements by total time, calls and rows, each with its share of the total
  and its per-hour rate. It reads the private administration DSN file
  (`<state root>/postgres/admin.dsn`, or `--dsn-file`) in a read-only
  transaction and never prints the DSN. Use the PostgreSQL Python
  (`~/.local/state/agent-os-v1/postgres-python/bin/python`) for live reads.
- **Before and after a change.** Save a snapshot with `--save before.json`,
  land the change, save `after.json`, then run
  `tools/db_cost_report.py --diff before.json after.json`. With one shared
  reset, "before" is the first snapshot's own window and "after" is the
  interval between the two snapshots. After a reset, each snapshot is
  measured over its own window. `--from snap.json` reports a saved snapshot.
  The 2026-10-08 baseline (about 4.0 M statements and 540 s of execution
  per hour; the journal_heads commit-order lock alone 26%) uses this format.
- **Daily owner card.** Once per UTC day the server housekeeping tick
  (`agentos/storage/db_cost.py`) reads `pg_stat_statements` and compares the
  per-hour rates since the previous daily reading with three policy keys:
  `database.cost.calls_per_hour` (default 2,000,000),
  `database.cost.exec_seconds_per_hour` (default 300) and
  `database.cost.top_statement_share_percent` (default 20; it counts only
  when that statement also uses at least 30 s per hour). A crossing raises
  one operator-attention card, `database_cost.<UTC day>`, that names the top
  offender. The next day's reading withdraws it when the rates are under the
  thresholds. The last reading is kept in `<state root>/db-cost.json`. A
  missing or unloaded extension, or a failed read, is logged and never
  stops the service.
- **Long commit-order holds.** A transaction that holds the workspace
  commit-order lock longer than the interactive statement budget appends one
  row (held and wait seconds, thread, caller, stack, budget, pid) to
  `<state root>/database-performance/long-holds.jsonl` (1 MiB, one rotated
  predecessor). `/api/v1/doctor` and `/api/agent/v1/doctor` return the last
  50 rows under `long_holds`; the `commit_order_hold` log line still fires at
  2 s.
- **Per-route statement budgets.** `tests/test_route_statement_budget.py`
  serves each route the iPhone app refreshes from a production-shaped
  disposable cluster and fails when a call runs more SQL statements than its
  recorded budget. Run it with `--print` to see the current counts and the
  most frequent statements per route.
- **Query cost guard (report only, not in the merge gate yet).**
  `tools/query_cost_guard.py capture --out shapes.json <test modules or
  proof paths>` runs native tests and proofs and records each distinct
  statement shape with the `agentos/` line that ran it.
  `tools/query_cost_guard.py check --shapes shapes.json --scale 0.5
  --allowlist tools/query_cost_allowlist.json --report report.json` seeds
  graph_nodes, journal and graph_edges in a disposable cluster (scale 1 is
  three times the 2026-11-23 production size), plans every shape as the
  runtime role under row security, and names sequential scans, filters that
  discard more than 10,000 rows, and plans that cost more than the budget.
  It fails only for an offender the allowlist does not name, or an
  allowlisted one that is gone; `--shrink-allowlist` removes the gone
  entries. The allowlist records the scale and limits it was made with, and
  a run with other settings is refused. Use the PostgreSQL Python. On
  2026-11-26 the capture of all 237 native modules and 83 proofs took about
  75 minutes with five jobs on a loaded Mac; the check at scale 0.5 took
  about 100 seconds and 5 GB of temporary disk.

## Query evidence

Base every new index or query rewrite on measurements from the core, not on
the SQL text alone.

- **The read-only login.** Each release creates the database login
  `aos_readonly` and writes its DSN to `readonly.dsn` beside `admin.dsn`
  (mode 0600; on the core, `/data/agentos/readonly.dsn`). It reads every
  `agentos` table, including rows that row security hides from the runtime
  login, and the statistics views (`pg_read_all_stats`). It has no write
  grants. Each session starts read-only, with a 15 s statement timeout and a
  30 s idle-in-transaction timeout. A session can change those defaults, but
  the grants still refuse every write. It never reads the `token` column of
  `push_registrations`. It has no password and connects only through the
  cluster's local socket. The release skips this step when its
  administration login is not a superuser.
- **Open a session on the core.** Run
  `fly ssh console -a agentos-core -u agentos`, then
  `psql "$(cat /data/agentos/readonly.dsn)"`.
- **Find the costly statements.**
  `SELECT queryid, calls, round(total_exec_time) AS total_ms, rows, left(query, 160) FROM pg_stat_statements ORDER BY total_exec_time DESC LIMIT 20;`
- **Read the plan.** Run `EXPLAIN (ANALYZE, BUFFERS)` on the statement. It
  executes the statement, so use it on reads only.
- **Try an index without building it.** Core images include HypoPG, and the
  release creates the `hypopg` extension where the image has it. Run
  `SELECT * FROM hypopg_create_index('CREATE INDEX ON agentos.graph_nodes (...)');`,
  then `EXPLAIN` (without `ANALYZE`) the statement. The index exists only in
  that session. If HypoPG refuses in a read-only session, run
  `SET default_transaction_read_only = off` first; the grants still refuse
  table writes.
- **The PostgreSQL MCP server.** The restricted server
  (`docker run -i --rm -e DATABASE_URI=<read-only DSN as a postgresql:// URI> crystaldba/postgres-mcp --access-mode=restricted`)
  needs a network path to the database. The core's PostgreSQL listens only
  on 127.0.0.1 and its socket, so `fly proxy` from a Mac cannot reach it.
  Opening a listener is a separate owner decision. Until then, use the
  session above.
- **What an index or rewrite change carries.** The statement's
  `pg_stat_statements` line and its `EXPLAIN (ANALYZE, BUFFERS)` output from
  before the change, and the same two after the change is live. A rewrite
  also carries a parity check over live data that returns no rows:
  `(old query EXCEPT ALL new query) UNION ALL (new query EXCEPT ALL old query)`.

## Native PostgreSQL catalog prerequisite

After the PostgreSQL transition, `hosts.json` alone is insufficient: its
transport, engine, and capacity declaration is separate from the native catalog
host and checkout bindings required for placement. Before dispatch, validate
the following catalog facts using the administrative connection:

- Select the exact workspace UUID and project UUID used by the launch. Check
  that the project's `provider` is `github` and `provider_repository_id` is the
  intended GitHub repository's numeric ID, and that the remote clone's `origin`
  identifies that repository. A matching project display name is insufficient.
- In that workspace, require exactly one host row whose name matches the
  `hosts.json` name (for example, `jamburgr`). Reuse its UUID; if absent,
  `IdentityAdmin.host(workspace, name)` is the existing journaled administrative
  operation to create it. Refuse an ambiguous name rather than selecting a row.
- For that workspace and host UUID, require a checkout row whose `root` exactly
  equals the declared `repository_path` and whose `project_id` equals the chosen
  project UUID. Reuse an existing matching binding. If absent, create it with
  the journaled administrative operation
  `IdentityAdmin.bind_checkout(workspace, host, root, project)`. A root already
  bound to a conflicting project must be refused, never silently reassigned.

These are administration APIs in `agentos/storage/identity.py`, never runtime
upserts. For a newly linked local GitHub repository, use the explicit wrapper:

```sh
python3 -B -m agentos.storage.repository_enrollment --config /path/to/postgres.json --admin-dsn-file /private/path/admin.dsn --root /path/to/checkout --slug owner/repository
```

Without `--apply` it only previews. `--apply --enable-worker` enrolls the verified
GitHub identity and checkout, adds the explicitly configured owner's membership
if absent, grants `writer` to each active `legacy-agent-api` principal that has
no membership yet (so the agent API can create Work there), records the checkout
as linked in the Brain's `repositories.json` (`--state-root` overrides the
default state root), and adds that project to the configured worker list.
Existing membership roles, conflicting checkout bindings, and existing registry
rows are never changed.
Activate the updated runtime configuration through the existing release path,
then retry repository linking. Runtime linking validates catalog access and
worker selection before reporting success; it cannot perform administration.

A Fly worker keeps one clone per origin, so its declared `repository_path`
serves only the repository bound there. Every other repository lives in its
own folder on the same volume, `<parent of repository_path>/repositories/
<owner>/<name>` (for `/data/agentos/repository`, that is
`/data/agentos/repositories/<owner>/<name>`). Add `--fly-workers` to bind that
folder on every Fly worker in `hosts.json` to the repository's project; a
worker missing from the catalog is created, and a folder bound to another
project is refused. Placement then takes a Fly worker for that repository and
records the folder on the Run. Without it, no Fly worker takes the
repository's Builds ("no host advertises engine ...").
When every qualifying Fly host is leased, the Build queues with `queued: engine <id> host <name> leased by a running turn or run`, naming the first leased host in `hosts.json` order, with blocker code `engine_capacity`.
Keep database and SSH credentials private and out of diagnostic output.

Placement validates the binding in `agentos/storage/placement.py` and fails
closed with these stable errors:

- `storage.placement_host_unavailable`: no matching host in the launch workspace.
- `storage.placement_host_ambiguous`: multiple hosts match the name in that workspace.
- `storage.placement_checkout_unbound`: the exact checkout root is missing or
  is not bound to the launch project on that host in that workspace.

To confirm actual remote execution, inspect the dispatched Run: `execution_host`
must be `jamburgr`, and its recorded placement must identify that same catalog
host (`host_id` and `host`) and exact `checkout_root`. Check that Run's execution
evidence as well; CI tests running on jamburgr alone do not prove that Agent OS
dispatched a Run there.

An explicit `execution_effort` must reach the selected remote adapter unchanged.
After containment attestation, SSH dispatch checks the host's effort contract
before sending the launch packet and validates the packet in the foreground
before starting its supervisor. An old or unsupported host refuses; Agent OS
does not drop the setting or silently select another host. Packets without
effort keep their existing compatibility.

Configured effort is recorded in the remote outcome with the exact request
digest, Run and engine. Usage reads that evidence through the native return
Receipt's verified outcome bytes, including after local adoption of the remote
candidate. This proves the configured CLI input, not the provider's internal
reasoning depth. Missing legacy evidence stays unknown; Mission intent alone
is never evidence that a remote host honored it.
Current Mission and evidence-pack usage summaries recheck this binding and mark
old remote claims without it unknown/unverified. The original usage Events stay
available unchanged as audit history.

## Remote execution hosts in practice

Each new placement strictly reloads `hosts.json`. A normalized registry-identity
change invalidates cached health and canary facts; in-flight Runs retain the
immutable host facts and registry identity selected for their launch. For the
selected engine, `service._eligible_remote` reads current RUNNING Run host facts
and scores local plus every declared remote advertising that engine.
Each score is `running / declared capacity`; candidates already at capacity are
not eligible. A remote uses its `hosts.json.engine_slots` declaration (or the
one-slot default above). Local is a bounded share too: its capacity is the
effective `engine.slots` policy value, with any process-start
`AGENTOS_ENGINE_SLOTS` override that constructed the service.

Lowest loaded fraction wins. Equal remote fractions retain `hosts.json` order,
and local wins an equal comparison; a small bounded warm-affinity discount
also favors local without hiding a genuinely less-loaded remote or making a
full local pool eligible. Dispatch therefore load-balances while local
capacity remains available. Admission uses the same eligible capacity when
the local engine share is full.

Every prospective remote winner is probe-gated, then the sandbox-identical
execution canary is the placement gate: a disposable job starts the prepared
engine under the same sandbox-exec profile, argv, and environment as a real
remote supervise, and never git-adds, commits, or pushes. An
authentication-shaped canary death (the observed `Not logged in - Please run
/login` stdout JSONL class) fails closed: only that (host, engine) pair is
parked in `remote_pool_health` for the current `hosts.json` identity, sibling
engines on the same host stay selectable, and a later placement does not
dispatch a real mission to the dead pair. A successful SSH probe does not
unpark an auth-canary park. `hosts.json` hand-edits are not the auth-failure
control. A failed SSH probe parks only that (host, engine) pair, records the
reason, and lets the scorer try the next still-winning remote in declared
order. If no remote beats an eligible local candidate, execution stays local;
if no declared host has capacity, the mission queues on
`queued: engine <id> at capacity`. A dispatch refused on held capacity first
runs the claim settlement sweep once and re-assesses; capacity that a
cancelled, finished run still holds is released on the spot instead of
waiting for the next dispatch pass or an operator's `reconcile_stopped`. `agentos doctor` reports both host health
and the declared-capacity RUNNING utilization used by this placement. A remote
`provider_failed` blocked_reason includes the sanitized terminal provider
frame from engine stdout so an operator can diagnose a one-second auth death
without SSH.

A durable park is released without shell access through
`POST /api/agent/v1/hosts/{host}/engines/{engine}/requalify`; the next
placement runs the pair's canary again. Capacity refusals never park durably:
a Fly worker whose volume is under the floor first reclaims the worktrees of
settled runs and repacks its mirror (every run transfer leaves a whole pack
behind), and `fly_exec.volume_below_floor`, `fly_exec.host_busy` and
`fly_exec.housekeeping_timeout` hold the pair only until its next successful
probe. `agentos doctor` lists the durable parks under
`remote_pool_health.parked_pools` with each reason.

First run on a new host:

1. Add the entry to `hosts.json` in the Agent OS state root: `name` (stable
   display identity), `destination` (SSH destination), `repository_path`
   (absolute existing clone), `engines` (allowlist), and optional
   per-engine `engine_slots` capacity. No credential of any kind goes in this
   file.
2. One time, establish tailnet/SSH reachability from the laptop, then on the
   remote computer configure the clone's `origin` and log Git and each enabled
   engine CLI in. Agent OS never installs tools, copies credentials, or clones
   a repository.
3. Run `agentos doctor` until the host reports `healthy`; the other statuses
   in the section above say what to fix first.

## Recovery operating path

Use the single server-recommended action shown on the mission. `Retry run`
re-executes an unsuccessful or lost executor run whose approval remains valid;
`Resume pipeline` continues verification/review for an intact successful
candidate; `Retry delivery` delivers an intact candidate already approved by a
binding review. If no action is recommended, inspect the event and humanized
run-log tail and create a superseding mission when correction is required.
CANCELLED missions are final and are never retried or resumed. Newly merged
missions instead close out in canonical `MERGED`. Historical missions merged
before that lifecycle change remain canonically `CANCELLED` with a merge
Receipt and display as `MERGED`; the append-only graph preserves this legacy
tail permanently. Operators should use the Receipt-backed displayed state to
recognize those historical merges, not treat a newly cancelled mission as a
successful merge.

## Private graph analytics

### Supplied-context accounting

Context accounting uses the existing prompt references on Run and Conversation
records, existing run.usage Events, and the private graph mart. There is no
second analytics database or refresh job. `graphmart.py report` includes
measurement coverage, supplied bytes by phase/category, and budget status.
Existing executor prompt cohorts also carry context coverage and group by
selection mode and byte budget; their existing outcome and corrective-work
measures remain observational. Smaller prompts alone do not establish better
completion, lower total usage, or less owner intervention.

`context.selection_mode` defaults to `observe`: accounting does not omit any
supplied material. Planning, execution, and review budgets are UTF-8 bytes,
not token limits. Section tokens remain unknown without a named tokenizer.
Provider-reported tokens and caching stay in the existing usage ledger.

Selective loading requires both `context.selection_mode=selective` and an
explicit classification in `context.optional_repository_documents`. The
initial supported optional source is the repository digest's README excerpt.
An empty classification list preserves it. Only classify an excerpt as
optional background after moving any applicable instructions into required
context. When omitted, the prompt retains a pinned `git_show <commit>:<path>`
reference. Repository identity, verification clues, selected memories, prior
work, failure records, role instructions, and the complete request stay
required. Execution and review context stays required. Required over-budget
content is preserved with an explicit recovery direction in the Context Bill.
Changing back to `observe` restores full supplied context.

Compare matched disposable tasks before promoting selective loading. Include
an older decision, a failed approach, required verification, and a task that
needs the omitted document. Check accepted outcomes, retrieval and retry work,
owner interventions, total usage coverage, and elapsed time. The local fixture
comparison proves accounting and preservation; it is not a model-quality or
live cost experiment. Complete private CLI context remains unknown.

### Existing mart and reports

`tools/graphmart.py` builds the read-side analytics substrate described in
`corpus/notes/2026-08-07-graph-insights-ideas.md`. It snapshots the live SQLite
database with the backup API, verifies each `archive/epoch-*` database against
its manifest digest, and flattens all epochs into one owner-only SQLite mart.
It never opens a source graph writable. No server route or public artifact can
read the mart.

Refresh the mart and write the seven-day State of the Factory report:

```sh
python3 tools/graphmart.py refresh
```

On the core the reports plane runs this refresh once a day as its `factory`
walk (`agentos/storage/report_walks.py`), under the plane's memory cap and a
one-hour time limit; a failed refresh retries hourly. That keeps the `/pulse`
report inside its 36-hour freshness window, and the infra watchdog pages
`factory_report` when it is not (`docs/runbooks/stale-factory-report.md`).
The walk deletes the mart once the report is written: it flattens all
history (5 GB on the core in November 2026), and keeping or copying it would
hold the volume near its execution floor. Run `build` by hand when you need
to query it. The loader and the report stream rows, so memory holds
identities and small lookups, not every payload.

A Mac-hosted SQLite state root has no reports plane. There, install the
private daily LaunchAgent from the deployed checkout:

```sh
python3 tools/install-factory-report.py
```

The LaunchAgent runs once when loaded and every 24 hours thereafter. Manual
and scheduled refreshes share `<state-root>/analytics/factory-refresh.lock`, so
they cannot overlap. Mart replacement and report-file writes are atomic. Logs
live at `<state-root>/logs/factory-report.log` and
`factory-report.error.log`. Remove the job with
`python3 tools/install-factory-report.py --remove`.

The default private outputs are:

- `<state-root>/analytics/graphmart.sqlite3`
- `<state-root>/analytics/factory-YYYY-MM-DD.json`
- `<state-root>/analytics/factory-YYYY-MM-DD.md`
- `<state-root>/analytics/factory-YYYY-MM-DD-graph.html`

Use `build` when only the queryable mart is needed. Use `report --days N` to
render another window from an existing mart. The report includes DORA-shaped
flow, the mission funnel, stage durations, owner-attention wait, post-approval
autonomy, engine cost with Wilson intervals, 30-day survival, and conservative
reviewer-calibration proxies. Cost is reported/imputed/unpriced-aware; an
incomplete cost cohort has no cost-per-merge. Empty denominators stay null.
The 30-day survival section attributes each mature merge to the engine of the
Run named by its merge Receipt. Per-engine cost includes every non-prepared Run
for those Missions and remains null per survivor when any Run is unpriced.
Reviewer calibration uses separate 30-day mature cohorts for approvals and
terminal blocked reviews. Approved durability and same-head false-block rates
include their eligible counts and Wilson intervals and remain labeled as
lineage proxies, not adjudicated correctness.
The attention section ranks Decision kinds by observed wait, long-answer
count, and current terminal outcome. Decision-to-Answer latency proves neither
pipeline blockage nor owner labor; the report leaves both null because the
graph does not record them.
The executor prompt section assigns each Mission to the exact template triple
on its first non-prepared Run. It reports terminal success and later-Run proxy
rates with Wilson intervals. Historical Missions without first-Run provenance
stay unattributed, non-final Missions stay out of outcome rates, and the report
labels all template comparisons observational because versions were not
randomly assigned. A later Run is not called a model turn or a proven defect.
Each report also compares throughput, lead time, owner attention, autonomy,
and stage flow time with the preceding equal window. The windows do not
overlap, and unknown or zero baselines do not produce a relative trend.
The report labels immature 30-day cohorts and facts that the graph does not yet
record instead of converting missing evidence to zero.

The HTML output is a self-contained 60-second film of the same rolling window.
It plots artifact birth time on one UTC scale, keeps node types in direct-labeled
lanes, draws asserted causal links, and exposes epoch boundaries or continued
epoch context as chapter jumps.
Its exact artifact list is the keyboard and text equivalent. Reduced-motion
users get manual scrubbing without autoplay. The renderer is bounded at 20,000
nodes and labels a truncated result as the newest subset. Run
`python3 tools/graphmart.py film --days N` to regenerate only this artifact from
an existing mart. The film contains private graph metadata and stays mode 0600;
do not publish it until an explicit redaction layer exists.

`/pulse` renders the newest private report beside the existing live Build
projection. `/api/v1/pulse` reads one bounded JSON file; it never scans or
writes the graph, and it omits coverage paths before returning data to the
browser. Reports older than 36 hours are labeled stale. A missing, oversized,
malformed, or wrong-schema newest report fails visibly instead of silently
falling back to an older snapshot. Refresh with the command above.

Refresh the phase-dwell baselines and failure index weekly from the deployed
checkout by installing their private LaunchAgent:

```sh
python3 tools/install-analytics-refresh.py
```

It runs once when loaded and every 604800 seconds thereafter. Run the same two
rebuilds manually with `python3 tools/install-analytics-refresh.py --run`.
Standard output and errors are written to
`<state-root>/logs/analytics-refresh.log` and
`<state-root>/logs/analytics-refresh.error.log`. Remove the job with
`python3 tools/install-analytics-refresh.py --remove`.

`agentos doctor` reports the generated timestamp and age of
`<state-root>/analytics/phase-dwell-baselines.json` and
`<state-root>/analytics/failure-index.sqlite3`. A missing artifact or one older
than 14 days produces advisory stale text only; it does not make doctor fail.

### Ambiguous derived-cache effects

Native worker housekeeping can reconcile an ambiguous `cooccurrence_rebuild`
effect without a Goal grant or an owner retry. It recomputes only that Mission's
non-authoritative relationship cache under current project authority. Scoring
runs outside the writer lock; publication rechecks the source and effect version
and atomically records the cache additions and a reconciliation Receipt.

The original attempt remains `ambiguous` and its outcome remains unknown,
including after `QueryCanceled` or `LockNotAvailable`. Its row, failure Receipt
and journal history are not rewritten. A validated reconciliation Receipt can
satisfy this cache intent for effect ordering and unresolved-effect inspection.
The Brain board exposes both the original state and the current reconciliation,
so its normal progress monitor can reconsider the work. This is not Mission
completion or authority to replay any other effect. Older readers remain
conservative and continue to see the original ambiguity after rollback.

### Static application publication

For an existing static site, an owner can configure
`<state-root>/publication-targets.json` with mode `0600`. Keys are resolved
repository roots. Each value has an existing resolved `directory`, its served
HTTP(S) `url` ending in `/`, an explicit `files` list including `index.html`,
and optionally `work_url` pointing to this Agent OS installation's `/work`.
`work_url` lets the native result link open the same web delivery controls.

The publisher supports fixed root-level static assets, not build commands,
symlinks, directory traversal, or arbitrary repository deployment scripts.
It requires the recorded merge still to be the remote base-branch head.
Assets are replaced individually, with HTML last; unrelated files are kept.
Served-byte verification precedes the native deployment receipt. An interrupted
or failed publication remains unconfirmed and may be retried with the current
Build binding. Unsupported repositories get an explicit configuration message.
Automatic publication and new network exposure are not enabled by this file.
