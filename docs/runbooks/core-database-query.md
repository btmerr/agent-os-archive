---
title: Query the core database
when: the API does not expose what you need, such as counts over Events, run history per host, or a Build's raw state
last_proven: 2026-11-07
---

# Query the core database

The core's PostgreSQL holds the append-only graph. Read it through the
`aos_readonly` login, whose database permissions and read-only default restrict
writes and whose statement timeout is 15 seconds. Never query as root, and
never use the administration login to read.

## Steps

1. Submit SQL:
   `python3 tools/operator.py core-sql "select state, count(*) from agentos.missions group by state"`.
   The helper requires SELECT, WITH, EXPLAIN, SHOW, TABLE or VALUES as the
   leading keyword. This is a prefix check, not a full SQL parser. It sends
   the text as one `psql -c` argument with startup scripts disabled; embedded
   psql client commands are not interpreted. Database permissions remain the
   authority for SQL write restrictions.
2. Useful tables: `agentos.missions` (one row per Build: state, blocked_reason,
   run_id), `agentos.graph_nodes` (every node; `payload` is JSON bytes, read
   with `convert_from(payload,'UTF8')::jsonb`), `agentos.graph_edges`,
   `agentos.idea_heads`, `agentos.job_current` and `agentos.process_registry`.
3. Filter `graph_nodes` by `type` and `created_at` first; it is large.
4. For a long session, `fly ssh console -a agentos-core -u agentos` and then
   `psql "$(cat /data/agentos/readonly.dsn)"`.

## Verify

- The command exits 0 and prints rows.
- A leading write command is refused locally. SQL syntax or database permission
  errors return a nonzero result from psql; do not infer success from printed rows.
