---
title: Batch 005 medium modules A source-purpose review
source: repo
fetched: 2026-11-08
kind: research
corpus_status: current
applies: planning, review
---

# Scope and result

Read all 61 assigned sources in full: 8,952 lines. The reviewed source base is
`4359ddac0430b3767538f55b5f435b4c4d75ce9f`; later workspace commits add audit
artifacts without changing these assigned sources.

The companion catalog accepts 58 primary-purpose records covering 8,549 lines.
Three records covering 403 lines remain pending for declaration gaps.
Zero assigned sources remain unread. Accepted purpose records are not a claim
that every branch is correct; the separate behavior finding below is retained
as an explicit limitation on its accepted record.

Canonical purpose, owner and proof names resolve from
`agentos/architecture_modules.json` through `meaning_source: architecture_modules`.
No canonical declaration was rewritten. Records add source-specific roles,
lifecycles, direct relationships, reviewed symbols and source/meaning/evidence
hashes. This remains optional audit assistance, not a new gate or workflow rule.

The review began at 2026-11-08 22:09:51 UTC. Complete-source review, selected
caller reading, catalog authoring and the reader check were complete at
2026-11-08 22:14:58 UTC: 307 seconds (5 minutes 7 seconds). That interval
excludes this note, its metadata check and coordinator integration. The
ten-minute bound did not require leaving a source unread. Artifact writing and
the corpus metadata check completed at 2026-11-08 22:15:40 UTC, 349 seconds
(5 minutes 49 seconds) after the start.

# Pending declaration gaps

## A01: Owner-card cleanup is broader than Mission approvals

Deferred path: `agentos/stale_owner_cards.py` (174 lines).

The canonical purpose names withdrawing unanswered Mission approval cards
whose mission is missing or replaced. `withdraw_unanswerable` also calls
`withdraw_dead_brain_cards`. That second operation selects owner-only Brain
cards and withdraws them for expired/moved approval bindings, elapsed legacy
card lifetime, the one-hour planning review window, or a settled target Mission.
It includes planning ratification/reversal cards, not just Mission approval.

That is a material additional owner-attention mutation responsibility. The
remaining task is to reconcile the canonical purpose with both card families
and their distinct conditions. This finding does not assert that the additional
cleanup is unintended. No cleanup was run or changed.

## A02: Claim-fact batches have no total result ceiling

Deferred path: `agentos/storage/idea_claim_facts.py` (105 lines).

The canonical purpose says the graph and job inputs are bounded. `ClaimFacts`
materializes `complete_rows` results for recursive lineage, nodes, edges and
jobs into lists/dictionaries. The reviewed `complete_rows` implementation fetches
1,000 rows per iteration but continues until the complete result is consumed.
It imposes no total row or byte ceiling. The recursive graph predicates restrict
node/relation types; they do not cap the size of the connected family.

The source supports complete batched facts for selected eligibility work. It
does not substantiate a bounded total materialization claim. The remaining task
is to make the declaration precise about transfer pages versus total inputs,
or identify a governing total bound. No new limit or partial-result behavior
was introduced by this audit.

## A03: Backlog reader now materializes complete selected results

Deferred path: `agentos/storage/idea_queue_reads.py` (124 lines).

The canonical purpose describes a bounded native backlog. `actionable_nodes`
selects all matching queued heads with `list(complete_rows(...))`, constructs
ClaimFacts for all selected ids, and appends every eligible node to its result.
There is no limit/cursor argument or total row/byte ceiling in this path.
The module's own docstring describes complete backlog inputs.

The same helper distinction applies here: 1,000-row fetch batches do not bound
the final collection. The remaining task is to reconcile the declaration with
complete project-snapshot reads. This is not a recommendation to truncate
eligibility facts or add a blocking rule.

# Separate source behavior finding

## A04: Secret retest ignores a failed per-file Git read

Accepted purpose path with an explicit limitation: `agentos/security_triage.py`.

`_tree_evidence` lists tracked paths with `check=True`, then reads each blob
with `git show` using `check=False`. It scans `blob.stdout` without checking
`blob.returncode`. A failed blob read with empty stdout therefore contributes
no evidence hash. `retest` can interpret absence from that set as a clean
candidate and append a fixed status when no deployment gap applies.

This is a source-supported error-handling gap, not a reproduced incident.
A separate correction and focused failure-path proof would be needed to
establish that all read failures keep a finding open. No retest or security
scan was executed. The module's primary lifecycle purpose remains accurate,
so its purpose record is accepted with this limitation.

# Finding evidence hashes

- `agentos/stale_owner_cards.py`: `01dde77399421c141e0c256d8ea1202ce0b73a3ae48725a2e38f78dd48857155`
- `agentos/storage/idea_claim_facts.py`: `40c20c15417b9af46b78c8740e9af66987d933e9f9affd296ba1233769953a41`
- `agentos/storage/idea_queue_reads.py`: `7fc76824e96f162c73f32b3220242ae33145b6fc9be3e3a18df610e0d751ab2d`
- `agentos/storage/query_pages.py`: `d046a804f326f43b7f6eb44e0c8427682bad847b1e2a0f0d7c5d3dd7c4059b3b`
- `agentos/security_triage.py`: `c07a39d48b6f97efba237ca8aab8f6ccb03bfda28fc40c74529b1edced505e6d`

# Validation and limits

The existing optional reader was invoked with:

```sh
python3 tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/batches/005-medium-modules-a.json --check --json
```

Its actual command exit status was zero. Structured output reported all
58 accepted records `current` and zero catalog diagnostics. This confirms
reviewed byte and canonical meaning bindings, not runtime correctness or
live activation. Canonical test references were preserved but not executed
or requalified.

Selected caller source substantiated the anonymous credential pipe and public
launch request, prompt redaction before queueing, prior Brain-driver retirement
before rebinding, and webhook signature checking before native adoption.
The complete query paging helper was read for the two boundedness gaps.
Extra caller excerpts do not count as completed module reviews. A direct
import/call relation observed in an assigned file does not imply review of its
whole dependency.

The review note uses the existing corpus metadata parser with CSV applies
values (`planning, review`). The parser returned source `repo`, kind `research`,
fetched `2026-11-08`, applies `(planning, review)` and status `current`; the
command exited zero. No corpus index is rebuilt. No tests, functional
repairs, provider/model calls, credential operations or live database/service
queries were performed. Only this shard's catalog and review note were
written. No earlier batch, inventory, index, source or governance file changed.
No commit was made.
