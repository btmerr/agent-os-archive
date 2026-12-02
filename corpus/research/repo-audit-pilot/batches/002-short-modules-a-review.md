---
title: Batch 002 short modules A source-purpose review
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope and result

Read all 50 assigned Python modules in full at base commit
`4359ddac0430b3767538f55b5f435b4c4d75ce9f`: 3,044 source lines.
The companion catalog accepts 49 paths, representing 2,947 source lines.
One 97-line module remains pending because its declaration is broader than
its demonstrated inventory. No assigned path remains unread.

Canonical purposes, owners and proof references remain in
`agentos/architecture_modules.json`. The accepted catalog resolves those
fields through `meaning_source: architecture_modules`. It adds specific
roles, lifecycle descriptions, direct source relationships, source-symbol
evidence and hashes. This is optional review assistance, not a new gate,
mandatory workflow or freshness requirement.

The review began at 2026-11-08 21:24:11 UTC. Source review, catalog authoring
and the final catalog check finished at 2026-11-08 21:28:05 UTC: 234 seconds
(3 minutes 54 seconds). The eight-minute limit did not require leaving any
assigned source unread. This elapsed measure excludes writing this final
review note and the coordinator's integration. The completed artifact write
ended at 2026-11-08 21:28:42 UTC, 271 seconds (4 minutes 31 seconds)
after the start.

# Findings

## A01: Provider inventory declaration exceeds its scope

Deferred path: `agentos/effect_gateway.py`.

The canonical purpose calls this the typed inventory of every consequential
provider operation. `OPERATIONS` lists ACP permission replies and selected
GitHub/Git delivery effects. It does not list Fly Machine creation or start.
The inspected `FlyExecTransport._start_once` in
`agentos/runner/fly_exec.py` sends a provider mutation with
`self._call(host, "POST", f"/machines/{machine_id}/start", ...)`.
`_ensure_started` also calls `_create` when no Machine exists.

The existing `tests/test_effect_gateway.py` scanner does not substantiate
universal provider coverage. `_mutates` recognizes selected literal PR
subcommands and Git push arguments. It does not classify the Fly start
request. The test source was read in full; no test was run.

The exact remaining decision is whether the canonical purpose should name
the existing GitHub/ACP inventory scope, or whether the inventory should be
expanded to all consequential providers. That decision and any repair are
outside this review-only shard. The path is absent from the accepted catalog.
This finding does not establish a missing authorization check in Fly.

Reviewed finding evidence hashes:

- `agentos/effect_gateway.py`: `d897b3daeea743d8c8cbdb6c8b1f65c684222b418f70a684112cb24d468cb597`
- `tests/test_effect_gateway.py`: `4dc0dd47ce3fc75fe02e9cc964fdea06ac89fe87522da146372939d6f6b79167`
- `agentos/runner/fly_exec.py`: `137bef5ec7efeeb63a362333850e744ccfd1ffa695c39d480dbee63dbc7f0b90`

## A02: Result acceptance also dispatches other mission commands

`agentos/result_acceptance.py` has a well-supported primary purpose: bind an
owner's confirmation to an immutable completed result. Its
`dispatch_command` also routes run, cancellation and retry commands.
The accepted record states this secondary role and its limit explicitly.
The canonical primary purpose was not rewritten. This is a navigation detail,
not a demonstrated functional defect.

## A03: Maintenance-feedback docstring overstates evaluation

The first docstring in `agentos/maintenance_feedback.py` calls its outputs
"evaluated candidates". `feedback_candidates` actually emits
`evaluation_candidate`, `disputed` or `insufficient_evidence`, includes required
future validation, and sets `promoted` and `grants_authority` false.
The canonical purpose correctly says the candidates are unevaluated, so the
record is accepted. The contradictory source wording is left unchanged for
separate consideration. No functional defect was established.

# Evidence and limits

Selected caller/test source was inspected where a helper's declaration
needed context: approval persistence, approval configuration checks, browser
routing/CSRF, planning breaker consumption, queue grooming policy, Fly host
leases, native passkey loading, SQLite mission reads, remote observation
polling and Pulse report selection. These additional excerpts are not counted
as new completed module reviews. Their selected symbols and complete-file
hashes are recorded where used as accepted evidence. Import/call relationships
visible in a reviewed module do not assert that the whole dependency was read.

The existing optional reader was invoked as:

```sh
python3 tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/002-short-modules-a.json --check --json
```

It exited zero. Its output had no catalog diagnostics and all 49 accepted
records were `current`. The status means reviewed bytes and canonical meaning
bindings agree. It does not prove runtime behavior, semantic completeness or
live activation. Canonical test references were preserved but not executed or
requalified. No live service, network, credential, broker or database operation
was performed. No source or governance file was changed. No commit was made.
