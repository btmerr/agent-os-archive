---
title: Batch 001 operating tools review and repairs
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Operating tools: 11 source reviews

The coordinator read the complete ten tool files in the companion catalog,
plus `tests/test_operator_core.py`, which changed as part of the demonstrated
SQL repair. The starting source is `c28ae47b30b70bb59dbbdc4de2c29d5e14b5f2bf`.
Relevant consumers, declarations and proof sources were inspected selectively.
This is 11 paths within the 51-path batch; it is not whole-repository coverage.
Each record has a concrete purpose, responsibility domain, lifecycle, direct
relations, proof references and source/meaning/evidence hashes. The catalog
reuses the optional reader and does not introduce a gate.

## Repairs

`tools/operator_core.py:core_sql` previously accepted text beginning with a
query keyword and passed it to `psql -f` through a shared remote temporary
file. That client interprets embedded backslash commands, so the database's
read-only role did not confine those client effects. The shared file could
also be replaced by a concurrent query. A default psql script error could
still produce exit zero.

The repair transports encoded SQL into one quoted `psql -c` argument, adds
`-X` to disable startup files and `ON_ERROR_STOP=1` to preserve query errors,
and removes the shared input file. `readonly.dsn`, the existing query-prefix
check and the server's read-only role remain unchanged. This is a repair of
the existing query contract, not a new workflow approval or global rule.
[PostgreSQL's command documentation](https://www.postgresql.org/docs/18/app-psql.html)
explains why `-c` cannot mix SQL and client commands in the way a script can.

`tests/test_operator_core.py` now checks literal argument preservation with
quotes, backticks, shell substitution text and a client-command suffix. It
also checks that the child failure reaches the caller. The fake Fly transport
executes only a disposable local fake client. The existing operator tests,
including these additions, passed: **52 tests, REAL_EXIT=0**.

A separate disposable, socket-only PostgreSQL 18 probe confirmed actual client
behavior: a read returned 42; SQL writes and a write CTE failed; the repaired
path rejected a mixed SQL/client-command input without creating its marker;
and the old `-f` positive control created the harmless marker inside the
fixture directory. A private startup script was not executed by the new path.
The probe passed with `REAL_EXIT=0`, and the fixture shut down and was removed.
No production DSN, Fly call or live database was used. The independent reviewer
found no material issue in the repair, tests or retained native probe.

`tools/operator.py` described its proof child as sandboxed. Its implementation
restricts process environment and supplies disposable state; it is not OS
containment. Help and docstrings now say that directly. The stack-dump module
summary also no longer denies signal handlers that Worker and Serve can
register. These wording changes do not change command behavior.

## Open findings and consolidation candidates

The first normal landing gate caught a missed coupling: the prompt-registry
test pinned the obsolete baseline sentence, and the loaded Brain doctrine also
copied it. Nothing was published from that failed attempt. The correction
reconciles the doctrine's baseline, release-proof and quota passages with the
existing rules, bumps its registered version, and refreshes the exact source
passage pin. Historical incident text remains unchanged. These supporting
repairs do not inflate the 51-path purpose-review count.

The doctrine is maintained repository instruction authority, not an external
document fetched from a vendor. Its metadata now says `source: repo` and records
the actual review date; source citations remain in the body. Independent
review confirmed that classification by origin. The retrieval evaluation uses
current repository content with a fixed freshness clock, not a historical Git
replay. No evaluation query, threshold or expected answer was changed. The
22 prompt-registry checks and the retrieval-quality check passed after repair.

- `tools/feature_status.py:render_markdown` and `render_html` render missing
  roadmap counts as "not queued", including offline operation. The underlying
  data cannot distinguish absent work from an unavailable observation. Its
  test currently expects that label. Correcting this presentation and proving
  the rendered result remains open; no status assertion was invented here.
- `deploy_current` checks for a deployed hash and absence of a failed candidate.
  It does not compare that hash with the selected reference. The catalog states
  that limit; do not use the name as evidence that the latest main is live.
- The three LaunchAgent installers repeat activation and rollback structure.
  A shared helper is a possible refactor, but they schedule different work and
  are not demonstrated unused duplicates. No installer or service was removed.
  Exceptions during file replacement are a further rollback review point;
  only bootstrap's returned failure has explicit restoration in these files.
- `tools/operator_core.py:stack_dump` still uses fixed remote script/output
  paths. Concurrent diagnostic calls can replace or mix those files. The SQL
  repair removes its own shared input, not every temporary-file race in the
  module. A separate bounded diagnostic-capture repair remains open.
- `tools/postgres_operator_rows_proof.py` has an intentionally large native
  fixture and a separate time bound. It was reviewed as source, not executed
  for this purpose audit. No latency or permission-pass claim is borrowed from
  its assertions.

These are open work items or explicit limits, not owner-approved deferrals.
They must be reconciled before program closure. Source hashes matching a
review do not mean every behavior has been certified.

## Evidence

`/Users/owner/.codex/artifacts/full-file-audit-batch 001-20261108/` retains the
builder inputs, catalog inspection, operator proof, native SQL probe and its
actual exit evidence. Runtime/procedure corrections are recorded in the
companion reviewer report. Catalog validation and ordinary landing evidence
are reported in the batch index; they are distinct from the behavioral proofs.
