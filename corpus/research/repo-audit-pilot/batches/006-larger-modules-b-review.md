---
source: repo
fetched: 2026-11-08
kind: research
applies: planning, review
---

# Larger module purpose review B, batch 006

Reviewed published baseline: `4359ddac0430b3767538f55b5f435b4c4d75ce9f`.
All 39 assigned modules were read completely, totaling 13,437 lines. The accepted catalog contains 32 existing purposes covering 10,836 lines. Seven declarations remain deferred, covering 2,601 lines. No assigned file remains unread. A Git comparison of every selected source path against the published baseline returned exit code 0 with no differences. Later audit-data publication does not change this reviewed source baseline.

Timing: started at 2026-11-08 22:19:18 UTC. Finished at 2026-11-08 22:25:48 UTC, after 6 minutes 30 seconds (390 seconds), including artifact creation and validation.
This measurement covers modules of 251–500 lines. Its ten-minute bound limits the measurement, not the full audit scope.

The review preserves canonical purpose, owner and test references in `agentos/architecture_modules.json`. Accepted records add source-specific roles, lifecycles, direct relationships and named symbols. Source hashes bind the reviewed file version; meaning hashes bind the selected canonical purpose, owner and sorted proof names. No additional feature associations were inferred.

The existing optional catalog reader returned exit code 0, with 32 current bindings and no diagnostics. Its parsed output was checked for non-current rows. Matching hashes and existing reference files do not establish functional proof. Both artifacts had no whitespace findings under git diff --no-index --check; exit 1 denotes their differences from /dev/null. The existing corpus metadata parser accepted source repo, kind research, fetched 2026-11-08 and CSV stages planning and review.

## Deferred purpose declarations

| File | Gap or uncertainty | Source evidence and follow-up scope |
| --- | --- | --- |
| `agentos/criterion_proof.py` | The declaration says it explains proof requirements. It also computes trusted mechanical criterion verdicts and selects criteria that may count toward acceptance. | `mechanical_proof`, `admitted`, `citation` and `shadow_record` implement this additional role. Selected `overseer._mechanical_rows` and `_first_turn_criteria` code calls those functions and adds admitted criteria when review.mechanical_criteria is enabled. Broaden the declaration to include proof evaluation and admission support; this is not a recommendation to change that policy. |
| `agentos/delivery_cards.py` | The declaration describes shared decision copy only. The module now also determines whether some notice cards are settled. | `notice_settled` consults automatic Goal coverage and gate-reissue events. The selected `MissionService._ceremony_condition_holds` branch uses that result for NOTICE_KINDS. Describe this operational condition alongside shared copy. |
| `agentos/storage/launch_recovery.py` | The adoption-only declaration omits distinct capacity and abandoned-launch settlement paths. | `release_abandoned` can mark the placed process, abort its reservation and release capacity. `settle_stopped` also settles stopped Runs and delegates no-process claims to release_no_run. Broaden the purpose to distinguish adoption from settlement. No supervisor or capacity claim was touched. |
| `agentos/groom_evidence.py` | The declaration overstates what is verified about current main and complete outcome delivery. | `assess` obtains a model verdict. `verify_citations` checks PR-like commit subjects on HEAD or path/symbol existence in working-tree files. `run_assessments` can retire when that verdict is positive and at least one citation survives. The module does not itself pin those observations to current main or mechanically establish full-outcome coverage. Clarify the model judgment and citation-validation boundary before accepting the stronger declaration. |
| `agentos/storage/project_graph.py` | The declaration limits the adapter to service read consumers, but it exposes meaningful native writes and adoption operations. | `transaction` requires write access; `put_node`, `put_edge`, `absorb_planner_view`, `claim_planning_retry`, `enter_queue` and `leave_queue` mutate native state through existing collaborators. Describe the scoped read/write facade and delegated operations explicitly. |
| `agentos/live_proof.py` | The observation-only purpose omits owner-approved probe retirement and regression notification. | `_retirement_approval`, `_retirement_declaration` and `_apply_retirements` validate and record retirement evidence that removes targets from later probing. `_notify_regression` dispatches through the existing notification path. These are explicit operational responsibilities beyond observing a feature response. |
| `agentos/setup_readiness.py` | The declaration names setup check and demo but omits resumable provider onboarding and its persisted progress. | `load_progress`, `save_progress`, `resume`, `_resume_cli` and the setup resume command recheck provider steps and maintain setup-progress.json. Add that role while retaining the distinction between onboarding completion and full Build readiness. |

These seven files are absent from the accepted catalog. The first, second, third, fifth, sixth and seventh findings concern incomplete role descriptions. The grooming finding concerns an evidence claim that the source does not independently establish. None was repaired, executed or behaviorally tested in this batch.

## Grooming evidence boundary

The prompt asks the model to cover the whole outcome, but the mechanical checker confirms citations rather than the claimed outcome. A path citation is accepted when the path exists under the supplied root and, if provided, the symbol appears in its text. A PR citation is accepted when a matching merge-style subject appears in HEAD history. It does not inspect the PR's content or prove that the cited code fulfills the Idea.

`run_assessments` requires a positive verdict and a nonempty verified citation list before calling the retirement callback. It does not require every proposed citation to verify. `git_head` records HEAD afterward, while `sweep` selects the recorded repository directory without checking that its current branch is main. These facts make the canonical current-main/full-delivery wording too strong for this source-only review. No Idea was assessed or retired, and no model was called.

## Accepted-role qualifications

`credential_broker.py` remains an inactive local foundation in this review. It supplies Linux peer-credential and shared private-fence checks and delegates to existing access receipts. The reference check found its credential-free client, not a running service registration. No credential file, socket, cgroup or provider was inspected or used.

`procedure_proposal.py` replays supplied checks in a disposable clone. That clone is not an OS sandbox. Its network_allowed option checks declared compatibility and does not enforce network isolation. `release_evidence.py` similarly runs a declared rollback rehearsal in a temporary worktree; destination qualification is structural. The audit did not execute either utility or certify containment.

`native_backup.py` explicitly distinguishes a consistent database snapshot from roles and host files that are not coordinated with that snapshot. Backup capture is not a completed restore drill. `report_snapshot.py` exports analytical files and caches, not recovery authority; concurrency and cleanup behavior were not exercised.

`nightly_gate.py` has disabled, prior-verdict, missing-clone and budget skip paths, plus an explicit rerun action. Its output is diagnostic evidence rather than release proof. `work_cli.py` uses repeated GETs for follow and no request for offline capabilities, while individual exchanges reuse the MCP request contract. No gate or API command ran during this review.

The portfolio module retains its SQLite reporting path and shared assembler while dispatching native HTTP requests to the scoped storage adapter. The acceptance of its reporting purpose does not turn repository filters into authorization or recorded delivery into independently observed live behavior.

## Deferred source bindings

| File | SHA256 | Complete lines read |
| --- | --- | ---: |
| `agentos/criterion_proof.py` | `ffec66c98e9fc935e1bfc59041725040a7970afce849293feeab3b8107583ab2` | 281 |
| `agentos/delivery_cards.py` | `b98732da1a3f0f717e32823de99a905bf2c7f01e902ab17413ec3688ed0e2fe9` | 291 |
| `agentos/storage/launch_recovery.py` | `fe52283fbd0f386e44d0540ec805b59c57adbf7ab3e818cc72bbb82fab327fc0` | 301 |
| `agentos/groom_evidence.py` | `b355759e5aab6ed4b2439e2d879b233beab6268d8a2cb7bfa1fecb0f8b8a0df0` | 318 |
| `agentos/storage/project_graph.py` | `0d84c35f5c4ff91bc0c97323ce369c61cd4d57c002a10afe83ead12469045ff2` | 427 |
| `agentos/live_proof.py` | `bf2430acdfe556d69b4cc65b57d755ea782a4b7c0cc784244837345a77c6bef2` | 483 |
| `agentos/setup_readiness.py` | `924b383d37a9a29983245ef2a270cd4360f86e46e70b30e5573250e72cf6528b` | 500 |

Selected supplemental caller evidence:

- `agentos/overseer.py`, `_mechanical_rows` and `_first_turn_criteria`, lines 1705–1738; SHA256 `212a64e870063e4821430920c2cdc6e5d09d3e1b7572bc3ba02a93ce9ab7e0dd`.
- `agentos/service.py`, `_ceremony_condition_holds`, lines 2390–2398; SHA256 `47516ba7262b791ec0b4a51174a55d4bc2677006e2e6456964ff9c68a12b27b9`.

These whole-file hashes identify the supplemental versions; only the named excerpts were reviewed for these findings.

## Scope limits

This is source-purpose coverage. It is not a security audit, proof of functional correctness or a production incident report. Canonical tests were kept as references without running them or assessing their complete coverage. No live database, API, provider, browser, credential or deployment was accessed. No new runtime blocker or mandatory rule was introduced.

Only this report and its matching catalog were written. No source repair, test, commit, new framework or edit to prior batches or the inventory was performed. Work pauses after this batch pending the coordinator's next assignment.

## Coordinator reconciliation before publication

The coordinator compared the ACP adapter against published commit
`ea041dc1526ca9cffb0b662dd8a2f64476ab4347`. The complete intervening diff replaces
PYTHONPATH-based driver startup with Python `-I -B -c`, using an explicit checkout
path in the driver program. It removes the obsolete runtime PYTHONPATH cleanup.
The reviewed one-turn adapter, write-sandbox wrapper, JSON events and refusal
of permission requests remain its purpose. The coordinator refreshed that
record's source and self-evidence hashes after reading this diff. The frozen
review baseline above remains the original review; this paragraph identifies
the later source version included in the catalog. No source code was edited.
