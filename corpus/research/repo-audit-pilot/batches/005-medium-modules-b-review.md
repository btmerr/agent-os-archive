---
source: repo
fetched: 2026-11-08
kind: research
applies: planning, review
---

# Medium module purpose review B, batch 005

Reviewed published baseline: `4359ddac0430b3767538f55b5f435b4c4d75ce9f`.
All 61 assigned source files were read completely, totaling 9,626 lines. The catalog accepts 54 existing purposes covering 8,398 lines. Seven declarations remain deferred, covering 1,228 lines. No assigned file remains unread. A Git comparison of all selected source paths against the published baseline returned exit code 0 with no differences.

Timing: started at 2026-11-08 22:10:00 UTC. Finished at 2026-11-08 22:16:46 UTC, after 6 minutes 46 seconds (406 seconds), including artifact creation and validation.
The ten-minute bound limits this measurement, not the full audit scope. This batch covers medium modules and must not be combined with the earlier short-module measurements without preserving that distinction.

Canonical purpose, owner and proof references remain in `agentos/architecture_modules.json`. Accepted records add specific source roles, lifecycles, direct relationships and named evidence. Source and evidence hashes identify reviewed versions. Meaning hashes bind only the selected canonical purpose, owner and sorted proof names. No supplemental feature association was invented.

The existing optional reader returned exit code 0, with 54 current records and no diagnostics. Its parsed output was checked for non-current rows. Matching bindings do not establish behavioral correctness. Both artifacts had no whitespace findings under git diff --no-index --check; exit 1 denotes their differences from /dev/null. The existing corpus metadata parser accepted source repo, kind research, fetched 2026-11-08 and CSV stages planning and review.

## Source-level counterexample requiring separate follow-up

`agentos/tool_interrupts.py` declares that an approved call never runs twice. Its `_events` function requests only the oldest 1,000 events with `newest_first=False` and `insertion_order=True`. The completely read `node_reads.select` implementation applies that limit directly; a request for exactly 1,000 rows does not probe for overflow or refuse truncation.

A sequence visible from these source rules contradicts the at-most-once claim:

1. Create one held interrupt: event 1.
2. Record 998 message answers with distinct answer IDs: events 2–999. Message answers keep the interrupt held.
3. Approve the matching digest before expiry: event 1,000. The folded state is approved.
4. Execute the interrupt. The execution intent and completion become events 1,001 and 1,002, beyond the selected history.
5. A later execute reads the same first 1,000 events and can again see approved, so it can invoke the callback again.

This is a source-level counterexample, not a runtime experiment. No callback, test, provider action or live system call was executed. It needs a separate bounded repair and behavioral proof before the original guarantee can be accepted. The parent coordinator was notified during the review. This finding does not justify silently rewriting the purpose to bless the behavior.

The file is excluded from the accepted catalog. The execution and compensation histories both depend on `_events`; this report establishes the execution counterexample above and does not claim an exhaustive investigation of all long-history effects.

## Other deferred declarations

| File | Purpose gap or uncertainty | Named source evidence |
| --- | --- | --- |
| `agentos/storage/job_service.py` | The purpose describes planning commands, but the dispatcher also invokes landing and browser actions. Its durable side-effect scope is broader than planning. | `KINDS` includes `land` and `browser_act`; `invoke` dispatches those kinds to separate execution adapters. `retry_allowed` also requires fresh landing requests and browser observations. |
| `agentos/storage/migration_manifest.py` | The purpose says it validates catalog and source bindings. It also creates identities, memberships, projects, hosts and checkout bindings. This mutation role should be explicit. | `read` validates the source fingerprints; `catalog` requires administration and an empty workspace, then calls `IdentityAdmin` creation and binding methods. |
| `agentos/storage/node_reads.py` | The bounded-materialization purpose does not cover its intentionally complete Decision backlog reader. | `decision_candidates` calls fetchall without a LIMIT and only logs when the backlog exceeds 200. `select` is separately bounded, while `iter_select` supplies paged iteration. |
| `agentos/storage/pipeline_restart.py` | The purpose limits restart recovery to a local pipeline. Its ownership helper also supports placed Runs. | `claim` and `resume` call `startup_reconcile.pipeline_owner`. That helper, read in this same assigned slice, validates a placed Run and only requires a local handle when no placed Run exists. |
| `agentos/storage/remote_return.py` | The phrase candidate bytes is unclear about what is retained. This module stores selected returned artifacts and handoff identity, not the candidate source tree or a patch. Artifact content is also sliced to 8 MiB per file. | `FILES` is outcome, engine/stdout and engine/stderr. `_artifacts` reads each file and slices to MAX_BYTES before hashing; it does not retain an original-length or truncation marker. `returned` records those artifacts plus base, branch and head identifiers. Clarify the declared role and separately assess whether silent artifact truncation is acceptable. |
| `agentos/storage/service_observations.py` | The counters-and-dispatch-failures purpose omits its substantial executor-ledger and candidate choices-audit evidence role. | `record_executor_ledger` validates and attaches exact Run evidence. `retain_choices_audit` validates candidate, ledger and optional binding-review identity before retaining advisory audit evidence. |

These six entries are declaration reconciliation work. The remote artifact question remains a source-review uncertainty, not a tested defect. No source correction was made. Together with the tool-interrupt counterexample, they account for all seven deferred files.

## Accepted-role qualifications

`writer_fence.py` is a caller-managed lease primitive. Its idempotent installer is outside the versioned schema migration chain. A bounded reference search found its invariant and proof references but no runtime acquisition call under `agentos`. The record does not claim that the running service currently enforces a global writer lease.

`work_observation.py` first builds complete snapshot membership facts, using paged cold hydration or incremental additions. The selected `WorkProduct._list_candidates` and `_hydrate_work_rows` excerpts show that detailed Mission status rows are then hydrated only for the selected display page. The catalog explicitly distinguishes these two meanings of hydration.

`metrics_cursor.py` preserves client versus server cursor classes, but also checks explicitly installed read deadlines. Its role is not an unconditional claim that instrumentation cannot affect execution. `notification_pending.py` preserves the complete eligible relation; no total-result memory bound is inferred from complete_rows or from constructing its result list.

The sunset catalog is advisory. Selected `architecture_contract.py` source marks the projected architecture.sunsets fact ADVISORY even when an entry reports mechanical_expiry. No date was treated as release authority or as permission to delete compatibility code.

Native recovery modules distinguish retained observations from current process or execution authority. Imports preserve exact archived source references and explicitly report incomplete service cutover. Notification dispatch records intent before a provider callback and leaves uncertain outcomes for reconciliation. These statements describe reviewed source structure; they are not safety certifications or evidence of current production configuration.

## Deferred source bindings

| File | SHA256 | Complete lines read |
| --- | --- | ---: |
| `agentos/storage/job_service.py` | `4c9a7e70a8760d5a463bb1e2b5fc4cb52283b4d60265e7c1b80204450ca58826` | 164 |
| `agentos/storage/migration_manifest.py` | `e148a0b6a3b3961dd3272ccb7ee74b45231c65e39e6f29b06ec4f501efc7f77b` | 155 |
| `agentos/storage/node_reads.py` | `decdb59adcacaeb6147da430a949019d05fd33ec3846edec0fcf2d03120f6805` | 206 |
| `agentos/storage/pipeline_restart.py` | `bfb8109a973e1557bbb85df6175a031ce879bd0bbebcfa91c09876e044b6b295` | 166 |
| `agentos/storage/remote_return.py` | `759f944c544ed377f54bc3f71a7c77e01635f3dd4f2270e022aa8268dce97820` | 164 |
| `agentos/storage/service_observations.py` | `7c52bc3e182146498dbac6f83a4f196a9b5fa7f61d65fe9eae5eeba1df1ccfbb` | 157 |
| `agentos/tool_interrupts.py` | `1a60e6667e6bdb380b5227ab5fc3ff0dd641f32b83c23e61a72c274c5032e899` | 216 |

The tool-interrupt finding uses both complete source files listed above: tool_interrupts.py and node_reads.py. The placed-pipeline finding additionally uses the completely read startup_reconcile.py, whose reviewed bytes are bound in the accepted catalog.

## Scope limits

All assigned source was read. Supplemental reads were limited to selected Work product hydration, sunset projection and writer-lease invariant code. Whole-file evidence hashes identify versions without expanding those selected read scopes. Test references and a few test names were located where helpful; no behavioral tests were run and no full coverage claim is made.

Only this report and its matching catalog were written. There were no source repairs, live calls, commits, new frameworks, governance changes or edits to earlier batches. These artifacts are optional assistance and add no blocking rule or automatic freshness requirement.
