---
title: File purpose pilot usage and evidence
source: repo
fetched: 2026-11-07
topics: file purpose, pilot, repository knowledge
kind: procedure
corpus_status: current
applies: planning, execution, review
paths: tools/file_purpose.py, tests/test_file_purpose.py, agentos/architecture_modules.json
---

# File-purpose lookup and retained pilot evidence

Checkpoint 1 began with 22 files around Graphmart, planning and proof. The
default lookup now reads the versioned index in `batches/inventory.v1.json` and
its reviewed shards. It explains purpose, ownership, direct relationships,
proof references and known limits. The original 22-file catalog remains
available explicitly for the retained pilot evidence.

Run it from the checkout whose files you want to inspect:

```sh
python3 -B tools/file_purpose.py agentos/pulse.py
python3 -B tools/file_purpose.py tools/graphmart.py --json
python3 -B tools/file_purpose.py --list
python3 -B tools/file_purpose.py --check --json
python3 -B tools/file_purpose.py --catalog corpus/research/repo-audit-pilot/file-purpose-catalog.v1.json --check --json
```

`--check` inspects the catalog's source and meaning bindings. A successful
inspection exits zero even when it reports stale or unavailable evidence.
Read the returned statuses and reasons. Unreadable JSON or an unsupported
top-level catalog schema is an error. A bad individual record gets its own
diagnostic while unrelated valid records remain usable. This command is not a
workflow gate and does not run the named proof commands.

For package modules, purpose, domain ownership, and focused proof come from
`agentos/architecture_modules.json`. The catalog shards reference those facts.
For selected tools, tests, documents, and assets outside that map's scope, the
catalog owns the supplementary description. Feature labels and feature owners
come from the existing feature registry. File stewardship and feature ownership
remain distinct concepts.

The catalog binds the inspected source and selected evidence by content hash,
and canonical meaning by a digest of the resolved purpose, owner, and proofs.
Changing another module's registry row does not by itself change that meaning
digest. A stale review is visible; it is not silently promoted to current.
Matching hashes establish unchanged evidence, not semantic correctness or a
passing runtime test.

`--list` names the indexed scope. A requested file without a usable record is
reported as out of scope, not absent from the repository. Individual queries
return only the requested paths rather than the entire repository inventory.
Audit bookkeeping has explicit `declared` purposes without circular self-hash
claims. `CLAUDE.md` is accepted only as the exact tracked link to a present,
tracked regular `AGENTS.md`. These statuses remain distinct from reviewed-byte
bindings. See `batches/README.md` for coverage and review limits.

These new pilot artifacts have distinct purposes:

- `tools/file_purpose.py` reads and presents the selected purpose records and
  their freshness diagnostics. It performs no operations or network requests.
- `tests/test_file_purpose.py` proves lookup, canonical fact reuse, boundedness,
  invalid input, stale/missing evidence, and read-only behavior using fixtures.
- `file-purpose-catalog.v1.json` stores the selected file set and supplementary
  review facts. It is evidence for this pilot, not a task queue or permission store.
- This README explains how to use and interpret the pilot. These new artifacts
  are documented here but are not claimed as part of the 22 pre-existing files.

## Change requirements in observation mode

The ordinary release planner also exposes direct maintenance requirements for
committed changes:

```sh
python3 -B -m tools.release_gate --plan --base BASE_COMMIT
```

Run this from the candidate checkout and replace `BASE_COMMIT` with the exact
base being compared. The plan reads committed base and head objects. Uncommitted
edits are not a candidate. At landing, the existing planner runs again against
the actual composed candidate and its current base.

Read `scope.change_requirements` alongside the existing `scope.kind`,
`scope.modules`, and any missing-proof reason. The added field is advisory.
It cannot add tests, remove existing proof, change a blocking result, execute
a command, or close a requirement. An inspection error is reported inside that
field while the original planner result is preserved.

Each requirement explains its trigger, affected path, source, action, proof
references, stage, and completion evidence. Base relationships remain visible
when the candidate removes them. New candidate relationships add information;
they do not replace base obligations. Changed review inputs and preserved
inputs are distinguished. Updating a digest alone does not establish that an
action is complete.

Traversal is limited to direct relationships. Specific generator, schema,
consumer, scheduler, and runtime-resource relations have explicit actions.
Broad navigation links receive bounded review advice. Unknown relations,
unreviewed paths, invalid records and expansion limits remain visible. The
report does not claim exhaustive dependency coverage or recursively expand to
every file or test.

The stage describes the advisory review or operational observation. It does
not move referenced tests out of their existing proof schedule. Review advice
uses `candidate/review`; operational observations use `post_deploy/deployed`.
Both come from `proof_stages.placement`.

| Relation or change | Direct action |
| --- | --- |
| Calls, reads, loads, and their inverse relations | A changed provider prompts compatibility review of its direct consumer. |
| Tests and tested-by | Check the named existing proof or reviewed replacement coverage. |
| Documentation links | Review the document's claims, links, and examples. Do not borrow runtime tests from the described code. |
| Generates, generated-by, generation input | Verify output generation and consumer compatibility, including evidence that output can remain unchanged. |
| Schema, reads-schema, writes-schema | Review the named producer or consumer and its compatibility with retained data. |
| Runtime resource, runtime dependency, scheduler | Observe applicable placement, access, output, and continuing health after deployment. Test-inventory membership is a registration relation. |
| Broad uses and registration links | Review the direct relationship or affected identity; do not infer a runtime or schema contract from its prose. |
| New or changed selected file | Review purpose and lifecycle; preserve accurate wording. Unselected paths remain explicit coverage gaps. |
| Removed file, relationship, proof reference, evidence reference, or limitation | Retain base facts and name the retirement or compatibility review needed. A copy does not retire its original. |
| Changed evidence or expected review bindings | Review the affected evidence. Preserve unchanged verified inputs; a new digest does not close the action. |

Cycles cannot recurse because advice expands only one direct edge from an
observed change. File, byte, relation, path, and requirement limits produce
diagnostics and mark the result incomplete. They do not select the full suite.

The first catalog used `scheduled_by` for three test-inventory entries and
reversed the watchdog's runbook link. Those records now use `registered_by`
and `documented_by`. The adapter recognizes the exact older forms in either
revision so a historical base cannot reintroduce false operational advice.

`agentos/change_requirements.py` adapts the existing committed change manifest
and the indexed reviewed catalogs into this report. `tests/test_change_requirements.py`
uses temporary Git histories to verify the report and preservation of the
existing planner behavior. The module is registered in the architecture map.
Both new files are outside the first 22-file audit slice.

`checkpoint2-evidence.json` records the development cases, actual proof,
independent findings and fixes, overhead measurements, and their limits. It
does not grant permission or represent a live runtime result.

## Current checkpoint and baseline

The [execution checklist](../../plans/2026-11-07-agent-codebase-audit-checklist.md)
owns checkpoint progress and links the actual evidence. The frozen checkpoint 0
controls are in [baseline-cases.v1.json](baseline-cases.v1.json), with their
[observed results](baseline-results.v1.json). Reserved agent-task contents remain
outside participant input; the [commitment](reserved-tasks.v1.json) is public.

[Checkpoint 1 evidence](checkpoint1-evidence.json) records the 22 matching
review bindings, focused fixture proof, baseline replay, and independent
review findings and their fixes. Read the recorded scope and limitations with
the results.

This pilot does not establish a before/after improvement in agent performance,
complete semantic review of the source, deployment health, or maintained
scheduled operation. Those claims require their later checkpoints.
