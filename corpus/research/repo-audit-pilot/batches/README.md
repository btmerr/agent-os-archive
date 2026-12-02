---
title: Repository file purposes, coverage and upkeep
source: repo
fetched: 2026-11-09
kind: procedure
corpus_status: current
applies: planning, execution, review
---

# Repository file purposes

Every tracked path in the closure revision has an explicit purpose. The index
is `inventory.v1.json`; it preserves the original 2,681-path baseline and
accounts separately for later additions. Current coverage counts come from
that index and the lookup's observed Git inventory, not from a hand-maintained
percentage here. The full audit retains scoped source-read limits per record.
Large files were inspected through structural inventories and selected bodies;
this is not a claim that every line or every possible behavior was certified.

Package-module purpose, functional ownership and focused unittest references
remain in `agentos/architecture_modules.json`. Other source, test, document,
configuration and asset descriptions live in the indexed shards. Owners name
responsibility domains, not newly appointed people or permission grants.
Historical plans, stopped experiments, licenses and retained proof artifacts
keep their roles and provenance. None was deleted merely because it was old.

## Find a file's role

Run from the checkout being inspected:

```sh
python3 -B tools/file_purpose.py agentos/storage/report_walks.py tools/graphmart.py
python3 -B tools/file_purpose.py agentos/control_evidence.py --json
python3 -B tools/file_purpose.py --check --json
python3 -B tools/file_purpose.py --list
```

A targeted query emits only requested paths and relevant catalog provenance.
A full check also reports tracked paths that have no indexed purpose. Exit zero
means the inspection ran; read statuses, uncovered paths and diagnostics.
`current` means reviewed source/meaning/evidence bindings match. It is not a
passing behavioral test, current deployment or security certificate.

Audit bookkeeping uses explicit `declared` purposes in the index, avoiding
circular self-hash review claims. The instruction alias is valid only when
tracked `CLAUDE.md` links exactly to a present, tracked regular `AGENTS.md`.
All other missing, stale, malformed or ambiguous observations remain visible.

The index activates full lookup with `lookup_mode: indexed`. Historical
inventories without that marker retain the original pilot interpretation.
The original 22-file catalog remains readable with `--catalog`; it is retained
comparison evidence, not a second current authority. Its valid relationships,
proof references and operational limitations were reviewed and carried into
the full records. Broad navigation links do not become runtime obligations.

## Update records with an ordinary change

1. Review the affected role, direct consumers and evidence. Preserve correct
   wording when responsibility is unchanged. Put module facts in the canonical
   module map, rather than copying them into supplemental metadata.
2. Add a specific record and index entry for a new file. Reconcile renamed or
   removed files and their consumers; similarity alone does not justify removal.
3. Update source/evidence hashes only after reviewing the actual change. A new
   hash is not proof that a source claim or behavior is correct.
4. Use the existing impact plan and appropriate proof. Where a tool lacks an
   existing proof link, declare its actual focused tests in the established
   release-check mapping. Do not substitute new catalog advice for that selector.

The ordinary committed-change plan includes optional one-hop maintenance advice:

```sh
python3 -B -m tools.release_gate --plan --base BASE_COMMIT
```

It retains base obligations after candidate metadata removal, names the actual
source shard and inspects bindings only for affected records. File, byte, edge
and output limits remain explicit diagnostics. There is no new blocking rule,
mandatory lookup command, model call, service or automatic metadata rewrite.

## What the audit repaired

The retained source reviews and completion evidence distinguish file-purpose
corrections from behavioral repairs. Completed repairs include:

- Read-only SQL transport no longer interprets a shared client script.
- Tool interruption histories and cancellation scans cover all pages, preventing
  later execution intent from disappearing behind a 1,000-event limit.
- Stack dumps use private per-invocation paths; login lease waiters cancel and
  acknowledge release, including failures before login starts.
- Seam-trace reads are capped before allocation. Unsupported browser capture
  no longer reports success, and the containment TCP probe actually attempts TCP.
- Approval reports check matching digests and recorded chronology. Held-only
  handoffs no longer say nothing is waiting. Failed Git reads cannot close a
  security finding as fixed.
- Unbound local deploy failures remain diagnostics instead of false remote
  preflight conflicts. Installer exceptions restore prior registration through
  one shared helper while preserving the original failure.
- Missing roadmap counts display unknown. Offline desktop/mobile rendering and
  table scrolling were checked in fresh browser contexts without live requests.
- Active guidance now reflects current gate behavior, topology, APNs settings
  and retained design evidence. Historical incidents and stopped scope remain.

The final compatibility check also exposed two failures present on unchanged
main. The legacy notification fixture now isolates native cache settlement,
with an injected failure control that retains recovery-notification coverage.
The new harness-proposal approval writer now has a producer-based packet fixture
and accurate approve/reject consequences; it no longer claims to launch a
Mission. These repairs preserve runtime authorization and notification behavior.
The audit's instruction pointer was shortened to fit the existing size limit.

The normal landing of `02706cf2e3bf` passed 5,692 tests in 123 modules and
two disposable browser proof checks. The gate retained its existing deferral
of 123 native/deployment checks when Fly preparation was unavailable; those
checks are not claimed passed. The lookup, advice and repair follow-up also
passed 113 focused checks. Concurrent changes through `04c378514362` were
reviewed and their exact source/meaning/evidence bindings reconciled afterward.
The resulting inventory accounts for 2,796 tracked paths: 2,681 current regular
records, 114 explicit bookkeeping declarations and one exact instruction alias,
with zero uncovered paths or catalog diagnostics at this closure revision.

The shared installer helper reduced the measured source-clone count from
2,540 to 2,501 in its proof. Other apparent duplication had distinct roles:
font licenses accompany separate distributions, and identical screenshots can
belong to different retained scenarios. No deletion was justified from bytes alone.

## Maintained operation and learning limits

[Checkpoint 4](../checkpoint4-results.md) records the successful normal-due
factory walk, changed report, Pulse response and deployed alert-recovery checks.
It proves one observed cycle. Independent source-input freshness and an actual
factory-alert delivery/clear cycle remain unproven; no production failure was
manufactured to obtain that evidence.

The [session-log analysis trial](../../2026-11-07-session-log-analysis-pilot.md)
provides the maintained analysis recipe: bounded source capture, identity and
provenance, precise phrase leads, complete-episode review, successful controls
and linkage to verified outcomes. Reuse its Inspect Scout and local analysis
workflow on authorized samples. Deduplicate incidents, keep warnings/questions
unresolved when evidence ends, and distinguish tool/setup errors from model
errors. Phrase counts are investigation leads, not causal diagnoses or authority
to add a refusal. Raw transcripts and private normalized events stay outside Git.

The original agent comparison remains 26 valid sessions with one incorrect
assisted result. It did not meet its promotion rule. This full file audit does
not reverse that result or establish a measured reduction in agent mistakes.
Brian authorized completion with assistance optional and no new blocking rules.

A later [small before-planning experiment](016-preplanning-context-review.md)
ran four fresh sessions on two historical failures. Baseline and context-assisted
plans both met every check. Added purpose summaries showed no incremental quality
benefit when both conditions already had relevant source excerpts. No expansion
or mandatory context injection followed.

## Purposes of these artifacts

Each numbered JSON shard stores its named reviewed records and byte bindings.
Each matching review note records inspection scope, findings and validation.
The inventory indexes active records and declares the bookkeeping roles;
this README explains use and maintenance. The lookup labels these declarations
separately from reviewed source records. The active checklist links the final
proof and remaining qualification limits.
