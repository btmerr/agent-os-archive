# Move the core's PostgreSQL to its own Fly Machine

Owner approval: Brian, 2026-11-25, including the spend.

Goal: the database runs on its own Machine (`agentos-db`, region lax), so a
core release or crash no longer restarts it. The core reaches it over Fly's
private network.

Code: branch `db/external-postgres`. The new module is
`agentos/external_postgres.py`. The database image is `containers/db/`, and
its Fly configuration is `fly.db.toml`.

## How it works, in short

- `postgres.json` selects the mode. Without `"mode"` the core runs its local
  cluster as before. With `"mode": "external"`, the supervisor never starts
  or initializes a local cluster. Its `postgres` child only probes the remote
  server, and exits when the server stays unreachable for 30 seconds, so the
  restart and ESSENTIAL rules still apply.
- Every DSN in external mode is TCP to `agentos-db.internal:5432` with
  `sslmode=require`, `channel_binding=require`, `target_session_attrs=primary`
  and a `passfile`. No DSN holds a password.
- Passwords live only in owner-only password files (`*.pgpass`). They are
  generated on the machine that keeps them. The database receives only the
  SCRAM verifier (the same thing `psql \password` sends). No password goes
  through a terminal, a log, argv, an environment variable or the graph.
- TLS: Fly's private network is already WireGuard-encrypted between hosts.
  The database adds TLS with a self-signed certificate. Clients do not check
  the certificate, but SCRAM channel binding ties the login to the TLS
  session, so a man in the middle without the verifier cannot log in.
- The move uses a streaming replica: the new server copies the core's
  cluster with `pg_basebackup`, follows it, and is promoted at cutover.

## Expected write outage

About 1.5 to 2.5 minutes, usually under the 3-minute target:

- cutover command (fence, catch up, promote, switch files): 5 to 20 seconds;
- core Machine restart, until serve answers readiness: about 60 to 120
  seconds. Serve's readiness wait is the largest and least certain part.

Reads stop too, for the same window.

## Before you start

Run every command from your Mac in a checkout of this branch. Define these
helpers in the same shell. They run each command on the Machine as its
service user, never as root:

```sh
core() { fly ssh console -a agentos-core -C "setpriv --reuid=agentos --regid=agentos --init-groups env HOME=/data/home AGENTOS_STATE_ROOT=/data/agentos PATH=/usr/lib/postgresql/18/bin:/usr/local/bin:/usr/bin:/bin sh -c '$1'"; }
db() { fly ssh console -a agentos-db -C "setpriv --reuid=postgres --regid=postgres --init-groups env HOME=/tmp PATH=/usr/lib/postgresql/18/bin:/usr/local/bin:/usr/bin:/bin sh -c 'cd /opt/agentos-db && $1'"; }
ext='python3 -B -m agentos.external_postgres'
```

Pick a quiet time with no Build running for the cutover (step 12). Steps 1
to 11 do not stop the core except for the one restart in step 2.

## Steps

### 1. Land the branch

Review and merge `db/external-postgres`. In local mode the new code behaves
as before; only the listen address can change (step 2).

The change touches supervisor modules (`core_supervisor.py`,
`external_postgres.py`), so it needs an image deploy (step 2); a code-swap
release refuses it. After the move, code-swap releases work as before.
Do not code-swap back to a commit older than this branch while in external
mode: its deploy child would clear the read-only login's password.

### 2. Deploy the core with the private listen address

This is a normal core release (one restart, about 1 to 2 minutes). The flag
makes the local cluster also listen on the core's private IPv6 address.
Every TCP line in the core's `pg_hba.conf` still rejects, so nothing can
connect yet.

```sh
fly deploy --config fly.core.toml --app agentos-core -e AGENTOS_POSTGRES_LISTEN_PRIVATE=1
```

Until cutover, every core deploy must repeat `-e AGENTOS_POSTGRES_LISTEN_PRIVATE=1`;
a deploy without it stops the replica from streaming.

Check the result and the replication settings (expected: the 6PN address
appears, `wal_level` is `replica`, `max_wal_senders` and
`max_replication_slots` are above 0):

```sh
core 'psql "$(cat /data/agentos/admin.dsn)" -Atc "SHOW listen_addresses" -c "SHOW wal_level" -c "SHOW max_wal_senders" -c "SHOW max_replication_slots"'
CORE_IP=$(fly ssh console -a agentos-core -C 'printenv FLY_PRIVATE_IP' | tr -d '\r')
echo "$CORE_IP"
```

If `wal_level` is `minimal` or a count is 0, stop: that needs a server
setting change and another restart (none is expected; these are
PostgreSQL 18 defaults and the core does not override them).

### 3. Create the database app and volume

```sh
ORG=$(fly status -a agentos-core --json | jq -r .Organization.Slug)
fly apps create agentos-db --org "$ORG"
fly volumes create agentos_db_data --app agentos-db --region lax --size 40 --yes
```

### 4. Allow only the core's address

Edit `fly.db.toml` and set the core's address, so every later deploy keeps
it (an empty value means nothing may connect):

```toml
  AGENTOS_DB_ALLOWED_CLIENTS = "<the CORE_IP value from step 2>"
```

Commit that change. If the core Machine is ever replaced, its address
changes and this value must be updated, or the core cannot connect.

### 5. Deploy the database Machine

```sh
fly deploy --config fly.db.toml --app agentos-db --ha=false --detach
fly logs -a agentos-db --no-tail | tail -5
DB_IP=$(fly ssh console -a agentos-db -C 'printenv FLY_PRIVATE_IP' | tr -d '\r')
echo "$DB_IP"
```

The log says `waiting for a base backup`. The Machine's TCP check fails
until step 9; that is expected. The server never creates an empty database
by itself.

### 6. Create the replication login (credential step)

The replication password is generated on the database Machine and stays
there, in `/data/conf/replication.pgpass` (owner-only). Only its SCRAM
verifier goes to the core, piped from one SSH session to the other. It is
not shown on screen and not written to your Mac's disk.

```sh
db "$ext db-replication-secret" | core "$ext replication-role"
```

Expected output: `{"command": "replication-role", "replication_role": "aos_replication"}`.

If the pipe does not carry standard input (the core command then says
`replication verifier is not a SCRAM-SHA-256 verifier`), use files instead.
The verifier is not the password, but delete the copies afterwards:

```sh
db "$ext db-replication-secret > /data/conf/replication.verifier"
fly ssh sftp get -a agentos-db /data/conf/replication.verifier ./replication.verifier
fly ssh sftp put -a agentos-core ./replication.verifier /data/agentos/replication.verifier
fly ssh console -a agentos-core -C 'chown agentos:agentos /data/agentos/replication.verifier'
core "$ext replication-role --verifier-file /data/agentos/replication.verifier"
core 'rm /data/agentos/replication.verifier'; db 'rm /data/conf/replication.verifier'; rm ./replication.verifier
```

### 7. Open the core's cluster to the replica only (network step)

This adds one marked line at the top of the core's `pg_hba.conf`:
`host replication aos_replication <DB_IP>/128 scram-sha-256`, then reloads.
Only replication connections from the database Machine, as the replication
login, with its password, are accepted. Every other TCP connection is still
rejected. The command fails safe: if the reloaded rules have an error, the
old rules stay in force.

```sh
core "$ext hba-replication --allow $DB_IP"
```

The core's cluster does not use TLS. The replication login uses SCRAM, so
the password is never sent, and the stream crosses only the WireGuard
private network.

### 8. Copy the cluster (base backup)

The core keeps serving. The copy (11 GB) takes a few minutes and forces one
checkpoint on the core, a short I/O spike. It creates the replication slot
`agentos_db` on the core, which keeps WAL until the replica reads it.

```sh
db "$ext db-basebackup --primary-host $CORE_IP"
```

Expected output: `{"command": "db-basebackup", "base_backup": "complete", "slot": "agentos_db"}`.
The database Machine starts the server within 30 seconds by itself.

### 9. Confirm the replica streams

```sh
fly logs -a agentos-db --no-tail | grep -E "ready to accept read-only|started streaming"
core 'psql "$(cat /data/agentos/admin.dsn)" -Atc "SELECT slot_name, active, pg_size_pretty(pg_wal_lsn_diff(pg_current_wal_lsn(), restart_lsn)) FROM pg_replication_slots"'
```

The slot must be `active` (`t`) with a small retained size. If the replica
stops, the slot keeps WAL on the core volume without limit: watch it, and
drop it if you abandon the move (see "Roll back before cutover").

### 10. Stage external mode on the core (credential step)

For the runtime, administration and read-only logins, this generates each
password on the core, writes it to `/data/agentos/<role>.pgpass` (owner-only),
and sets only the SCRAM verifier on the core's cluster, which streams it to
the replica. It writes `runtime-external.dsn`, `admin-external.dsn` and
`postgres.external.json`. It does not change `postgres.json` or the local DSN
files. It prints only which roles it handled.

```sh
core "$ext prepare --host agentos-db.internal"
```

Running it again keeps the same passwords.

### 11. Check the replica and the logins

```sh
core "$ext check"
```

Expected: `runtime` and `admin` logins with `"ssl": true` and
`"in_recovery": true`, and `replay_lag_bytes` near 0. Run it a few times;
lag should stay small. Optionally let the replica soak for a few hours and
check again.

### 12. Cut over (the write outage starts here)

Run these two commands back to back:

```sh
core "$ext cutover --wait-seconds 60"
fly machine restart $(fly machine list -a agentos-core --json | jq -r '.[0].id') -a agentos-core
```

The cutover command:

1. checks that the external server is still a replica;
2. fences the core's cluster: every database stops accepting new
   connections and open sessions end, so nothing can write there again
   (the data is untouched);
3. waits until the replica has replayed everything up to that point;
   if that takes longer than 60 seconds, it lifts the fence and stops,
   and nothing else has changed;
4. promotes the replica, and lets it accept connections;
5. drops the replication slot on the core;
6. writes a test transaction through the new runtime DSN;
7. keeps the local selection as `postgres.local.json` and switches
   `postgres.json` to external mode.

Expected output ends with `"promoted": true` and
`"next": "restart the core Machine now"`.

Between the two commands, serve and worker fail to connect and restart. A
restarted child whose own reading of `postgres.json` differs from the
supervisor's refuses to run, so nothing works against the wrong database.
The restart starts the supervisor in external mode: it does not start the
old cluster.

### 13. Verify

```sh
core 'python3 -B -m agentos.core_supervisor --check' | jq '.postgres_external'
core 'psql "$(cat /data/agentos/readonly.dsn)" -Atc "SELECT pg_is_in_recovery(), inet_server_addr()"'
core 'psql "$(cat /data/agentos/readonly.dsn)" -Atc "SELECT max(position) FROM agentos.journal"'
```

Expected: the plan names `agentos-db.internal`; the server is not in
recovery; `readonly.dsn` names `readonly.pgpass` (the deploy child rewrites
it at boot). Run the journal query again after a minute: the number grows
when the service writes.

Then check readiness and the end-to-end path:

```sh
curl -fsS https://agentos-core.example.ts.net/api/v1/readiness
```

Run one end-to-end check (`tools/e2e_check.py`; its schedule is off since
2026-11-25, so run it by hand the way you do now) and confirm it merges.

Take one checkpoint to prove backups work over TCP. It is written to the
core volume, which still holds the old 11 GB cluster, so check free space
first and delete the checkpoint once `verify` passes:

```sh
core 'df -h /data'
core 'python3 -B -m agentos.cli checkpoint export --state-root /data/agentos /data/tmp/checkpoint-after-move'
core 'python3 -B -m agentos.cli checkpoint verify /data/tmp/checkpoint-after-move'
```

## Roll back

### Before cutover (steps 2 to 11)

Nothing the service uses has changed. To undo the preparation, stop the
replica, then drop its slot and its `pg_hba.conf` line:

```sh
fly machine stop $(fly machine list -a agentos-db --json | jq -r '.[0].id') -a agentos-db
core "$ext abandon"
fly deploy --config fly.core.toml --app agentos-core   # drops the listen flag (one restart)
```

`abandon` refuses while the replica still reads the slot.

The role verifiers and the `aos_replication` login stay on the core's
cluster; they are harmless because the core accepts only socket logins. The
`agentos-db` app can stay stopped (`fly machine stop`) or be destroyed
later; destroying it deletes its volume.

### During cutover

If the cutover command fails before promotion, it reopens the local cluster
itself. If its session drops before it prints a result, check where it got
to and reopen the local cluster:

```sh
core 'cat /data/agentos/postgres.json' | jq -r '.mode // "local"'
core "$ext unfence-local"   # only while the mode above is "local"
```

### After cutover

The old cluster stays on the core volume, intact and fenced. To go back:

```sh
core "$ext rollback"
fly machine restart $(fly machine list -a agentos-core --json | jq -r '.[0].id') -a agentos-core
core "$ext unfence-local"
```

`rollback` first fences the external database, so it takes no more
writes, then selects `postgres.local.json` again. Run `unfence-local` as
soon as the core is back up: until then serve cannot connect.

Writes made on the external database after cutover are not in the old
cluster. They stay on the fenced external database; copying them back is a
manual repair. Decide on a rollback early: in the first minutes after
cutover there are very few such writes. After a rollback the replica has
diverged; a second attempt starts again from step 8 with an emptied
`/data/pgdata` on the database Machine.

## Clean up after a soak (about a week)

Do these only after the external database has run cleanly and at least one
checkpoint has been exported from it:

1. Deploy the core without the listen flag:
   `fly deploy --config fly.core.toml --app agentos-core`.
2. On the database, clear the old standby settings:
   `core 'psql "$(cat /data/agentos/admin-external.dsn)" -c "ALTER SYSTEM RESET primary_conninfo" -c "ALTER SYSTEM RESET primary_slot_name"'`.
3. Delete the old cluster and the kept local files on the core (permanent):
   `/data/agentos/cluster/data`, `postgres.local.json`, `runtime.dsn`,
   `admin.dsn`, `postgres.external.json`. Keep the `cluster` directory path
   itself: `postgres.json` still names it.
4. Confirm Fly's daily volume snapshots exist for `agentos_db_data`:
   `fly volumes snapshots list <volume id> -a agentos-db`.

## If the core volume is lost while in external mode

The database is safe on its own Machine, but the core's password files are
gone with the volume. Do not restore a checkpoint into a local cluster:
that would make a second writable database.

There is no one-command repair for this yet. The safe path: set
`AGENTOS_DB_LOCAL_TRUST=1` on the database Machine
(`fly machine update <id> -a agentos-db --env AGENTOS_DB_LOCAL_TRUST=1`;
this restarts PostgreSQL and lets a shell on that Machine log in through the
socket), generate new passwords on the core, send only their verifiers to
the database as in step 6, write the external DSN files, then remove the
flag again (`--env AGENTOS_DB_LOCAL_TRUST=`). Ask for a tool for this before
it is needed.

## Decisions about local-cluster code

| Place | External mode |
| --- | --- |
| Supervisor `postgres` child (`run_postgres`, `postgres_argv`, `initdb`) | Not run. `run_child` runs the remote probe instead; `run_postgres` refuses. |
| Readiness (`application_ready` `pg_isready`) | Probes `agentos-db.internal` as the runtime role; the probe stops before the password, so the server logs nothing. |
| ESSENTIAL and restart policy | Unchanged: the probe child exits after 30 s of failures and is restarted; repeated failure exits the supervisor. |
| `validate_plan` | Refuses an external selection whose DSN files, password files or plan disagree. |
| A child started after `postgres.json` changed mode | Refuses (mode passed from the supervisor). |
| `boot_decision`, `AGENTOS_CORE_CHECKPOINT`, `AGENTOS_CORE_REQUIRE_CHECKPOINT`, `restore_into`, `recovery_activation` | Unchanged. They act only on an empty state root, and always build a local cluster. In external mode, do not use them (see above). |
| `postgres_socket`, `data_dir`, `cluster` paths | Kept in `postgres.json` for the old cluster; nothing in external mode uses them. |
| `dsn_file`, `backup_dsn_file` users (storage runtime, backups, checkpoints, maintenance, runners, Brain, CLI tools) | Unchanged code. They read the DSN file, which is TCP with a `passfile`. `native_backup.database_command` maps `passfile`, `sslmode` and `channel_binding` to libpq environment variables; no password is involved. |
| Checkpoints (`recovery_checkpoint._run_dump`), backups, cloud backup | Unchanged; `pg_dump` and `pg_dumpall` run on the core against the remote server over TLS. Blobs stay on the core volume. |
| Schema migrations (`deploy_state.migrate`) | Unchanged; it connects with the administration DSN, now remote. Run it from the core as today. |
| `readonly.dsn` writer (`readonly_login`) | In external mode it keeps the read-only password in `readonly.pgpass`, sets only its verifier, and names the file in `readonly.dsn`. In local mode it still clears the password. |
| Release gate PostgreSQL proofs, `disposable_cluster`, `tests/native_case.py` | Unchanged; they run disposable local clusters. External mode adds no environment variable they could pick up, and the password files are named only in the state root's DSN files. |
| Watchdog disk checks | Unchanged; they measure the core volume (blobs, runs). The database volume is not measured by the watchdog yet; use Fly's volume metrics. |
| Governance owner login (`governance_owner_init`) | Unchanged. If it is ever run, it stores its own role password in its private DSN file, as it does today. |
