---
title: Independent review of the Agent OS repository audit proposal
source: repo; independent proposal_review agent
fetched: 2026-11-07
topics: repository audit, file purpose, change obligations, independent review
kind: historical
corpus_status: historical
applies: planning, review
paths: agentos/architecture_contract.py, agentos/manifest.py, agentos/test_impact.py, agentos/rule_registry.py, agentos/pulse.py, tools/install-factory-report.py
---

# Independent review of the Agent OS repository audit proposal

Reviewed proposal: `corpus/research/2026-11-07-agent-codebase-audit-proposal.md`
at commit `903e062f46b28d7b83e80ff83db174e0728d9339`.

Brian requested another agent's review and required a documented purpose for
every single file, with that data used to define obligations for later changes.
An independent agent, `proposal_review`, received a fresh context and a fixed
review target. It performed a read-only review. It did not edit files, mutate
runtime state, or verify the external research papers independently.

Line numbers below refer to that fixed proposal revision. The integration
record at the end is the coordinating agent's response, not a second approval
from the reviewer. These findings concern a design; their resolution in prose
does not establish implementation or runtime correctness.

## Review result

The reviewer found four substantive gaps and considered the overall direction
sound. It independently verified that all 2,631 census rows exactly match
`git ls-tree` at the census's stated baseline. It found the Graphmart lifecycle
and distinction between source evidence and runtime evidence well described.

### F1 P1 Complete accounting does not guarantee purpose coverage

Proposal lines 192–194 allow mapping a file to a subsystem or artifact class to
satisfy coverage. Lines 539–544 require a disposition and usable subsystem
contracts. Those conditions could pass while individual purposes remain
unknown. Lines 245–258 repeat purpose, owner, and tests in audit records without
specifying which existing fields remain authoritative.

Every tracked path must resolve to a concise, specific purpose and an accepted
requirement or supporting role. A generated family can share an explanation,
but each output must have an identifiable role. Unknown purpose must prevent
a claim of complete semantic coverage. One canonical statement must be
maintained through changes; it must not be permanently frozen.

Source evidence: `agentos/architecture_contract.py:232–289` accepts only the
exact existing module schema and `agentos/*.py` paths. It cannot currently
represent tools, configuration, documents, assets, or Swift files. Extend that
authority deliberately, with a compatibility projection if needed. Keep audit
observations separate from canonical purpose fields.

### F2 P1 Relationships do not yet yield explicit change requirements

Proposal lines 207–211 describe dependency discovery; lines 450–467 list desired
checks. Missing are the relation types, change triggers, required actions,
completion evidence, and treatment of uncertain relationships. A `documents`
relation must distinguish reviewing a document from requiring a textual edit.
Static discovery must not create new authorization.

Produce one deterministic impact result from the changed-file manifest:
affected requirements, consumers, documents, generated outputs, proof, and
operational checks. Run inexpensive checks during planning and reevaluate
against the composed candidate. Explain why each obligation applies and what
satisfies it.

Existing integration points:

- `agentos/test_impact.py:1243–1251`, `file_obligations()`, already selects
  artifact obligations through support mappings and consumer references.
- `agentos/test_impact.py:1411–1536`, `plan_release_impact()`, consumes the
  canonical changed-file manifest, processes old and new paths, and rejects
  missing required proof.
- `agentos/rule_registry.py:74–100` already provides rule IDs, enforcement
  stages, actions, enforcing symbols, rejection tests, and valid-use tests.
  The registry describes enforcement; it is not the enforcing path.

Extend those paths instead of building a parallel dependency-to-proof engine.

### F3 P1 Metadata edits could otherwise remove their own obligations

Proposal lines 213–217, 469–474, and 587 state revision binding, invalidation,
and protected acceptance principles. They do not define how these principles
apply to catalog edits. A candidate could remove a consumer edge, rename a
file, or mark it historical before deriving required checks.

Preserve applicable obligations from the trusted/base revision while adding
candidate obligations. Retirement needs explicit rationale and the governing
review. Deleting metadata cannot discharge its obligation. Bind the final
result to the composed tree and relevant contract digests, including unchanged
files whose dependencies changed.

Existing precedents:

- `merged_support_checks()`, `test_impact.py:1233–1240`, prevents candidate
  replacement of driver-owned mappings.
- `referenced_checks()`, `test_impact.py:1334–1338`, uses trusted references so
  deleting candidate imports cannot erase existing obligations.
- `plan_release_impact()`, `test_impact.py:1454–1463`, preserves checks for a
  deleted protected module from the base revision.
- `agentos/manifest.py:181–281` supplies committed before/after identities,
  rename/delete information, modes, and generated/binary classifications.

Also specify how the catalog documents itself without embedding its own hash
inside the hashed content. Derive Git identities in a projection or store
review evidence separately.

### F4 P2 Operational resources need a structured maintenance contract

Proposal lines 393–448 cover schedules, runtime dependencies, freshness, and
recovery. File records at lines 245–254 still need references to resources
that are not tracked files: installed schedulers, persistent outputs,
configuration, database schemas, supported hosts, and external consumers.

Use stable logical resource identifiers linked to existing capability
contracts. Declare observation methods, freshness windows, accountable roles,
and recovery routes. Keep runtime observations separate from source facts.
Establish these contracts during the pilot; do not postpone the machinery that
preserves audit validity until phase 5.

Source evidence: `tools/install-factory-report.py:23–50` binds the job to a
Python executable, checkout, state root, interval, and environment.
`agentos/pulse.py:62–84` checks report availability and output age. File
presence and source hashes cannot establish that the installed job runs or
that input data is fresh. The proposal correctly avoids claiming otherwise.

## Recommended record shapes

| Record | Minimum fields |
| --- | --- |
| Canonical file meaning | Repository/path key, artifact kind and lifecycle, purpose, requirement/supporting role, subsystem and maintainer references |
| Typed relationship | Source, relation type, target file/contract/resource, declared or observed origin, evidence reference |
| Change obligation | Existing rule ID, trigger, required action/proof, completion evidence, applicable stage |
| Review observation | Reviewed content identity, relevant dependency/contract digests, reviewer/method, result or unresolved gap, evidence references |
| Generated inventory | Commit/tree, paths, modes, object identities, generator/schema version |

Keep test mappings, owners, document status, and work status in their existing
authoritative locations. Other views reference or generate those fields.
Generated, vendored, and binary records also need producer/upstream provenance,
version/license where relevant, and review method. Rename/deletion history
belongs in transition evidence instead of duplicate active records.

## Decisive acceptance scenarios

1. **Mixed artifact change.** Add source, a fixture, generated output, an asset,
   and configuration; rename one file and delete another. Every surviving path
   has a specific purpose. Missing coverage fails. Regeneration, old consumers,
   provenance, and document-review obligations appear where applicable.
   Harmless prose corrections receive proportionate checks.
2. **Concurrent change and removal of metadata.** Two branches change a shared
   schema and consumer. One removes a dependency or required test link. The
   composed candidate preserves prior obligations, detects stale evidence, and
   requires affected consumer proof. Unrelated records remain valid.
3. **Graphmart lifecycle.** In disposable environments, change host/configuration
   and exercise a missing scheduler, stale source with fresh output, and
   recovery. The ordinary impact path selects required checks. Verify
   detection, assignment, and useful recovered output. Observe a subsequent
   scheduled refresh through the declared runtime route.

## Inspection scope

The reviewer inspected the fixed proposal and census, architecture loader and
selected manifest records, rule registry, changed-file manifest, release-impact
selection, support checks, release-gate entry points, Graphmart installer, and
Pulse reader. This was a source review, not a live operational audit. No files
or runtime state were changed by the reviewer.

## Integration by the coordinating agent

All four findings were incorporated into the accompanying
[proposal revision](../research/2026-11-07-agent-codebase-audit-proposal.md).

| Finding | Design change |
| --- | --- |
| F1 | Require one specific reviewed purpose for every tracked file. Define canonical field authorities and separate file meaning, relationships, obligations, observations, and inventory. Unknown or generic purposes cannot count as complete. |
| F2 | Specify triggers, actions, evidence, stages, bounded traversal, and proportionate treatment of uncertain edges. Name `generate_manifest`, `file_obligations`, `plan_release_impact`, trusted references, and `proof_stages` as integration points. |
| F3 | Preserve trusted obligations across candidate metadata edits and composed changes. Define rename/copy/delete identity handling, protect catalog tooling under existing rules, and avoid recursive self-hashing. |
| F4 | Add logical runtime-resource contracts and their observation/freshness/recovery fields in phases 1 and 2. Link files to jobs, configuration, outputs, schemas, hosts, and consumers. |

The three integration scenarios are now explicit acceptance requirements.
The coordinator checked the reported source integration points. No second
independent review or implementation acceptance is claimed.

Before landing the revision, main advanced to `b9a80b99`, adding the feature
registry, computed feature status, runbooks, and operator commands. The
coordinator inspected those additions and the four-line runbook selection
change in `plan_release_impact`. The proposal now references those concrete
integration points and recognizes the corrected status wording. The independent
review remains bound to `903e062f`; it is not a review of the new implementation.
