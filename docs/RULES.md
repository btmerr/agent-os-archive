# Agent OS learned rules

DO NOT HAND EDIT. Rendered from `agentos/rule_registry.py:RULES` and checked
against it by `tests/test_rule_registry.py`, which also resolves every symbol,
test, and proof named below. Edit the registry, then regenerate:

`python3 -m agentos.rule_registry --write-doc`

Each rule came from an incident or an owner ruling. **Enforced** rules are
applied by code, and the named tests or proofs fail without them. **Partial**
rules are applied in part. **Memory** rules live only in prose or an operator's
notes; converting them to code is the backlog below. **Retired** rules no
longer apply, and say why. Review dates are reminders and never block a
release.

## Summary

| Status | Rules |
| --- | --- |
| enforced | 36 |
| partial | 7 |
| memory | 2 |
| retired | 0 |

| Action when it fires | Rules |
| --- | --- |
| repair | 11 |
| block | 17 |
| warn | 1 |
| act | 14 |
| page | 2 |

## Backlog: rules that still rely on memory

- **RULE-028** (planning, memory): Replies to an idle-stopped planning session fail. Queued as Agent OS idea g10 (01M6H41CN0): rerun once as a fresh session with the recorded history. Proving it needs a live Fly worker restart, so it is not coded here.
- **RULE-027** (approval, partial): Do not move an authorizing policy key while cards are open. The owner's settings page changes a key without asking, and cards in projects other than the core's base project are not listed.
- **RULE-040** (launch, partial): Claude engines use the subscription login. Fly workers stage only the subscription token; no check covers engine runs on other hosts.
- **RULE-039** (review, partial): Claude turns never drop below Opus 5. The default model is pinned; no check refuses a fallback below Opus 5 elsewhere, such as a third-party model catalog.
- **RULE-041** (review, partial): A stopgap lands with its sunset. Sunset entries are projected, but nothing requires one when a stopgap is added; review must notice it.
- **RULE-022** (landing, partial): Never trust a piped exit status. tools/operator.py prove and land report the real exit; nothing stops a hand-run pipeline from being read instead.
- **RULE-044** (landing, partial): Proof-manifest changes merge with a merge commit. The operator's landpr merges with a merge commit, and proof recaptures land that way; mission delivery always squash-merges (agentos/runner/deliver.py), so a Build must not edit a manifest.
- **RULE-024** (recovery, partial): A dead check operation gets a fresh run. The dead operation's check machine keeps running until someone destroys it.
- **RULE-045** (operator, memory): A progress claim cites a fresh change. Not coded: it governs the operator's own reports, which no Agent OS code reads; the operator's watch scripts live outside the repository.

## Caught later than they could be

Each stage later costs more work: readiness costs seconds, the merge gate a full build.

- **RULE-030** runs at readiness, could run at planning: Brand and visual design work is parked.

## Blocks with no repair

A rule that can fix the plan itself should, and say what it did.

- **RULE-022** (landing): Never trust a piped exit status.
- **RULE-027** (approval): Do not move an authorizing policy key while cards are open.
- **RULE-039** (review): Claude turns never drop below Opus 5.
- **RULE-044** (landing): Proof-manifest changes merge with a merge commit.
- **RULE-045** (operator): A progress claim cites a fresh change.

## Rules the counter cannot see

These record no stable code, so `tools/rule_firings.py` cannot count how often they fire.

- **RULE-003** (launch): No dependency project for a temporary or unsafe folder.
- **RULE-004** (release): The check cell runs the current worker image.
- **RULE-007** (approval): A notice never holds approvals.
- **RULE-012** (recovery): A lost launch is adopted at start-up.
- **RULE-013** (notification): The owner's phone hears from every project.
- **RULE-020** (planning): Planning never runs on Fable.
- **RULE-021** (landing): A storage change runs every database proof that reaches it.
- **RULE-022** (landing): Never trust a piped exit status.
- **RULE-031** (planning): An idea waits for its declared dependency.
- **RULE-032** (planning): Grooming retires an idea only with evidence bound to it.
- **RULE-033** (landing): Landing checks run in the deploy job's environment.
- **RULE-034** (landing): A small hotspot growth needs no ledger entry.
- **RULE-035** (verification): A hermetic test module that gains a host marker is deferred.
- **RULE-039** (review): Claude turns never drop below Opus 5.
- **RULE-040** (launch): Claude engines use the subscription login.
- **RULE-041** (review): A stopgap lands with its sunset.
- **RULE-042** (landing): A failed merge attempt does not hold a project.
- **RULE-044** (landing): Proof-manifest changes merge with a merge commit.

## Existing checks no rule explains

Check names and finding codes these inventories can record that no rule lists.

- `agentos/spec_gate.py` (30): `added_file_support`, `agent_api_doc_scope`, `base_freshness`, `broad_unittest_discovery`, `canonical_gate_command`, `canonical_preflight`, `corpus_retrieval`, `criteria_test_coverage`, `delivered_commit_reference`, `elapsed_poll_inventory`, `empirical_envelope`, `execution_request`, `generated_document_dependency`, `git_history_reference`, `goal_bound`, `host_proof_form`, `mac_pinned_verification`, `mission_census`, `oversized`, `planning.host_repair`, `planning_consistency`, `policy_registry_fixture`, `proof_source_digest`, `prose_style`, `requirements_coverage`, `scout_readonly`, `spec_lint`, `spec_shape`, `storage_native_evidence`, `verification_commands_missing`
- `agentos/verification_preflight.py` (26): `agent_api_doc_scope`, `binary_not_found`, `broad_tests_path`, `candidate_gate_driver`, `deploy_context_proof_out_of_scope`, `doc_claim_inspection_failed`, `empty_command`, `feature_claim_out_of_scope`, `gate_lane_characterization_gap`, `gate_lane_count_mismatch`, `gate_only_module_proof_gap`, `generated_copy_out_of_scope`, `impact_dossier_stale`, `impact_dossier_truncated`, `impact_dossier_unsupported`, `markup_literal_pin_overlap`, `missing_test_module`, `negated_check`, `pinned_surface_overlap`, `proof_digest_invalidation`, `proof_source_digest_unchecked`, `shell_parse_failed`, `unpaid_slopcheck_toll`, `unregistered_test_lane`, `vacuous_command`, `verification.runtime_unavailable`
- `agentos/monitor_registry.py` (45): `brain_heartbeat`, `core_deploy_tick`, `core_watchdog_tick`, `db_cost_check`, `deploy_attestation`, `deploy_lag`, `driver_failure`, `empty_runway`, `engine_canaries`, `factory_report`, `flaky_modules`, `fly_exec_minutes`, `fly_gate_reconciliation`, `front_door`, `graph_observation`, `integrity_walker`, `legacy_backups`, `live_proof`, `log_signals`, `main_red_parked`, `nightly_cost_guard`, `nightly_full_gate`, `orphan_tests`, `orphaned_workers`, `queued_planning`, `readiness_relay`, `release_blocked`, `remote_pool_health`, `scoreboard`, `serve_hung`, `serve_readiness`, `silent_park`, `stale_planning_snapshots`, `stale_runs`, `stale_temp`, `stale_worktrees`, `stranded_planning`, `system_health_deploy_gate_red`, `system_health_worker_heartbeat_stale`, `undeployed_selfheal`, `wedged_deploy_once`, `wedged_gate`, `worker_heartbeat`, `worker_heartbeat_file`, `worker_loop_stalled`

## RULE-001 — A new command-line entry point gets a start-up check

- **Rule:** A plan that adds or changes a `python3 -m` entry point no check command runs gets `python3 -m <package> --help` added and bound to a criterion.
- **Learned:** 2026-11-03 trial piece 1 (01M6HQ34W3): readiness blocked a correct plan for a missing start-up check, and the planner could not see the fix (aaa077d7).
- **Owner:** planning
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_cli_smoke_coverage`, `agentos/spec_gate.py:_close_planning_requirements`
- **Records:** `cli_smoke_coverage`
- **Fails without it:** `tests/test_spec_gate.py::CliSmokeCoverageTest.test_new_subcommand_without_a_smoke_command_is_blocked_with_the_remedy`, `tests/test_spec_gate.py::CliSmokeCoverageTest.test_closure_adds_a_start_up_run_for_a_module_entry_point`, `tests/test_spec_gate.py::CliSmokeCoverageTest.test_a_command_the_plan_cannot_change_needs_no_smoke`
- **Correct work passes:** `tests/test_spec_gate.py::CliSmokeCoverageTest.test_a_command_the_plan_cannot_change_needs_no_smoke`, `tests/test_spec_gate.py::CliSmokeCoverageTest.test_smoke_command_in_either_form_satisfies_the_check`
- **Repair:** Adds the `--help` command and its criterion, and records the repair on the plan.
- **Review by:** 2027-02-04

## RULE-002 — A criterion review cannot confirm is refused early

- **Rule:** A criterion that asks for a test-impact plan, or for a key to be updated in a named repository JSON file, blocks readiness because review cannot confirm it.
- **Learned:** 2026-11-03 drain: the overseer refused finished Builds on criteria the reviewer could not see, after a full build (8af1269a).
- **Owner:** planning
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/spec_gate.py:_unconfirmable_criteria`
- **Records:** `unconfirmable_criteria`
- **Fails without it:** `tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_a_test_impact_plan_criterion_blocks`, `tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_an_updated_key_the_named_file_lacks_blocks`
- **Correct work passes:** `tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_ordinary_criteria_pass`
- **Repair:** None: dropping or rewording a criterion changes what the owner approves, so the planner restates it.
- **Review by:** 2027-02-04

## RULE-003 — No dependency project for a temporary or unsafe folder

- **Rule:** A check command that changes into an absolute, escaping, or shell-expanded folder, such as `cd "$d"`, names no dependency project.
- **Learned:** 2026-11-04 trial Follow-up 1 (01M6HZJYEB) failed to launch on remote.request.dependency_projects_invalid (df9ac79e).
- **Owner:** runtime
- **Stage:** launch
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/runner/executor.py:_static_project_dir`, `agentos/runner/executor.py:requested_projects`
- **Fails without it:** `tests/test_dependency_runtime.py::DependencyRuntimeTest.test_a_temporary_or_unsafe_folder_names_no_project`
- **Correct work passes:** `tests/test_dependency_runtime.py::DependencyRuntimeTest.test_projects_follow_commands_not_unrelated_fixture_locks`
- **Repair:** Leaves that folder out of the dependency projects, so the launch goes on.
- **Review by:** 2027-02-04

## RULE-004 — The check cell runs the current worker image

- **Rule:** Each release moves the core's check-cell image to the one worker image every Fly host pins, and the release watcher applies that move with the core image.
- **Learned:** 2026-11-04 trial Build 01M6J2RDKQ: the check cell still ran the 2026-10-19 image because the watcher dropped the move (e410cbaa).
- **Owner:** release
- **Stage:** release
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/worker_release.py:check_cell_env`, `agentos/core_release.py:CoreReleaser._launch_watcher`, `agentos/core_release.py:watch`
- **Switched by policy:** `deploy.core_release_worker_images`
- **Fails without it:** `tests/test_core_release.py::CoreReleaseTests.test_the_watcher_receives_the_check_cell_pin_that_moves`, `tests/test_worker_release.py::WorkerReleaseTest.test_changed_verifier_selects_smoked_candidate_despite_a_busy_host`
- **Review by:** 2027-02-04

## RULE-005 — A verifier change rebuilds the worker image

- **Rule:** A change to the check cell's verifier counts as worker drift, so the release rebuilds the worker image and its smoke test imports the verifier.
- **Learned:** 2026-11-04: the core had the df9ac79e fix and the check cell did not, so the cell refused a command the core had planned (e410cbaa).
- **Owner:** release
- **Stage:** release
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/runner/worker_contract.py:CHECK_CELL_MODULES`, `agentos/runner/worker_contract.py:drift`, `agentos/worker_release.py:smoke_spec`
- **Records:** `predates changes to`
- **Switched by policy:** `deploy.core_release_worker_images`
- **Fails without it:** `tests/test_worker_contract.py::WorkerContractTest.test_a_changed_check_cell_verifier_is_drift`, `tests/test_worker_release.py::CheckCellPinTest.test_the_worker_smoke_imports_the_check_cell_verifier`
- **Correct work passes:** `tests/test_worker_contract.py::WorkerContractTest.test_an_image_built_from_the_current_tree_passes`
- **Review by:** 2027-02-04

## RULE-006 — A command the check cell refuses names its reason

- **Rule:** When the check cell refuses a command before launch, the core reports check_cell.command_not_launched with the cell's reason, never a run-user failure.
- **Learned:** 2026-11-04: a stale-image refusal surfaced as check_cell.run_user_unenforced and hid its cause (75939598).
- **Owner:** verification
- **Stage:** verification
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/runner/fly_verify.py:_trusted_observation`
- **Records:** `check_cell.command_not_launched`, `check_cell.run_user_unenforced`
- **Fails without it:** `tests/test_fly_verify.py::CheckCellTest.test_forged_lost_or_inconsistent_terminal_records_are_refused`
- **Correct work passes:** `tests/test_fly_verify.py::CheckCellTest.test_one_command_runs_on_a_credential_free_cell_and_returns_its_output`
- **Repair:** None: the cell already ran or refused the command; only a fresh run can try it again.
- **Review by:** 2027-02-04

## RULE-007 — A notice never holds approvals

- **Rule:** An open notice card that asks nothing, such as the Brain transport notice, never holds a goal approval.
- **Learned:** 2026-11-04 trial: notice card 01M6HY30CN held the Brain's goal approvals (ca1b18d1).
- **Owner:** brain
- **Stage:** approval
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/brain_progress.py:NON_BLOCKING_CARD_KINDS`, `agentos/brain_progress.py:_Pass.card_blocks_approval`
- **Fails without it:** `tests/test_brain_progress.py::QueuedPlanNativeTest.test_retrospective_card_does_not_block_exact_delegated_approval`
- **Correct work passes:** `tests/test_brain_progress.py::QueuedPlanNativeTest.test_ordinary_approval_keeps_unready_and_judgment_cases_out`
- **Review by:** 2027-02-04

## RULE-008 — The Brain corrects its own goal's waiting Builds

- **Rule:** Under a goal grant, the Brain may send a plain correction to its goal's FAILED, SPEC_READY, or RECOVERY_REQUIRED Build without a card, at most four times per idea family.
- **Learned:** 2026-11-03 trial: touches 1 to 4 were all 'Allow Operator Brain to reply?' cards (0131ed6b, ca83d3a1).
- **Owner:** brain
- **Stage:** recovery
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/brain_trust.py:classify_action`, `agentos/brain_delegation.py:_corrective_binding`, `agentos/brain_delegation.py:_spec_ready_correction`, `agentos/brain_delegation.py:SPEC_READY_CORRECTIONS`
- **Records:** `brain.delegation.corrective_reply_consumed`
- **Fails without it:** `tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_waiting_spec_takes_bounded_corrections_without_a_label`, `tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_nonfailed_and_out_of_scope_builds_get_no_binding`
- **Correct work passes:** `tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_nonfailed_and_out_of_scope_builds_get_no_binding`
- **Review by:** 2027-02-04

## RULE-009 — A card the grant now covers is withdrawn

- **Rule:** When a goal grant comes to cover what an open owner card asks, Agent OS withdraws the card and acts.
- **Learned:** 2026-11-04 01:27Z: card 01M6J0FPBR was withdrawn as grant_covers_action once ca83d3a1 went live.
- **Owner:** brain
- **Stage:** approval
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/brain_delegation.py:withdraw_grant_covered_cards`
- **Records:** `grant_covers_action`
- **Fails without it:** `tests/test_brain.py::BrainExactScopeGrantTest.test_grant_authorized_after_a_card_opened_withdraws_it_and_acts`
- **Correct work passes:** `tests/test_brain.py::BrainExactScopeGrantTest.test_named_mission_grant_never_approves_without_planning_lineage`
- **Review by:** 2027-02-04

## RULE-010 — Stale owner cards are withdrawn

- **Rule:** An owner card whose Build ended, was replaced, or has no record is withdrawn once with a named reason.
- **Learned:** 2026-11-03: 24 unanswered cards sat in Needs you, most for Builds that had ended (c7730dda).
- **Owner:** attention
- **Stage:** recovery
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/stale_owner_cards.py:withdraw_unanswerable`, `agentos/stale_owner_cards.py:_stale_approval_reason`
- **Records:** `authority_replaced`, `mission_missing`
- **Fails without it:** `tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_card_whose_mission_has_no_record_is_withdrawn_once`, `tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_replaced_card_or_mission_is_withdrawn_as_authority_replaced`, `tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_live_answered_unreadable_and_other_cards_stay_open`
- **Correct work passes:** `tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_live_answered_unreadable_and_other_cards_stay_open`, `tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_card_answered_meanwhile_is_not_withdrawn`
- **Review by:** 2027-02-04

## RULE-011 — Two paths to one older Build are not a loop

- **Rule:** The repair-lineage walk reads a Build reached by two paths once and refuses only a real loop.
- **Learned:** 2026-11-03 22:23Z: an operator cancel made a diamond in the supersedes graph and w20b failed repair_lineage_cycle (6f88eed2).
- **Owner:** brain
- **Stage:** recovery
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/brain_progress.py:_repair_source`
- **Records:** `repair_lineage_cycle`
- **Fails without it:** `tests/test_brain_progress.py::RepairLineageWalkTest.test_diamond_reads_the_shared_older_build_once`, `tests/test_brain_progress.py::RepairLineageWalkTest.test_loop_is_still_refused`
- **Correct work passes:** `tests/test_brain_progress.py::RepairLineageWalkTest.test_diamond_reads_the_shared_older_build_once`
- **Repair:** None: a real loop has no safe older Build to choose.
- **Review by:** 2027-02-04

## RULE-012 — A lost launch is adopted at start-up

- **Rule:** At start-up, a placed launch whose Build moved only by a queue note is adopted, so its finished work is kept.
- **Learned:** 2026-11-04 00:20Z: w20b's finished run was orphaned by a version bump (2827c085).
- **Owner:** runtime
- **Stage:** recovery
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/storage/launch_recovery.py:candidates`
- **Fails without it:** `tools/postgres_launch_recovery_proof.py`
- **Review by:** 2027-02-04

## RULE-013 — The owner's phone hears from every project

- **Rule:** A project where the owner has no push device borrows the owner's devices from their other projects.
- **Learned:** 2026-11-03 trial: the trial project pushed to no device, and a card waited 40 minutes (cafe169f).
- **Owner:** attention
- **Stage:** notification
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/storage/push_registry.py:PushRegistry.current_devices`, `agentos/storage/push_registry.py:PushRegistry._borrow`
- **Fails without it:** `tools/postgres_push_proof.py`
- **Review by:** 2027-02-04

## RULE-014 — Every test module sits in one gate lane

- **Rule:** Every tests/test_*.py module appears in exactly one canonical lane of tests/gate_manifest.json; readiness adds the manifest to a plan that adds a test module, and the landing gate checks the map.
- **Learned:** 2026-10-28 backlog drain: each new test module left out of the lane map cost a red gate run.
- **Owner:** release
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_close_planning_requirements`, `tools/test_gate.py:load_gate_registry`
- **Records:** `test_lane_registration`
- **Fails without it:** `tests/test_brain.py::SpecReadinessTest.test_model_plan_closes_empirical_and_drift_gate_requirements`, `tests/test_continuous_deploy.py::ShardedGateTests.test_canonical_lane_map_matches_complete_current_discovery`
- **Correct work passes:** `tests/test_continuous_deploy.py::ShardedGateTests.test_canonical_lane_map_matches_complete_current_discovery`
- **Repair:** Adds tests/gate_manifest.json to the plan's allowed paths so the Build can register its module, and records the repair.
- **Review by:** 2027-02-04

## RULE-015 — Ratcheted size measures do not grow unrecorded

- **Rule:** A change that grows a ratcheted hotspot or clone measure beyond its allowance fails unless it re-records the baseline or the debt ledger authorizes it; readiness adds the baseline file to a plan that may move a measure.
- **Learned:** 2026-08-05: structure debt joined the gated class after hotspots grew unnoticed (df6253cb).
- **Owner:** architecture
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_close_planning_requirements`, `tests/test_structure_ratchet.py:check_baselines`
- **Records:** `slopcheck_baseline`
- **Fails without it:** `tests/test_brain.py::SpecReadinessTest.test_model_plan_closes_empirical_and_drift_gate_requirements`, `tests/test_structure_ratchet.py::MechanismTest.test_growth_fails_naming_measure_and_legal_moves`
- **Correct work passes:** `tests/test_structure_ratchet.py::MechanismTest.test_reduction_passes_without_rerecording`, `tests/test_structure_ratchet.py::MechanismTest.test_exact_match_passes`
- **Repair:** Adds tools/slopcheck_baselines.json to the plan's allowed paths so the Build can re-record a measure it moves.
- **Review by:** 2027-02-04

## RULE-016 — No check passes by negating a missing tool

- **Rule:** Readiness blocks a plan whose check command negates an absent tool, because it passes without testing anything; approval refuses it as the backstop.
- **Learned:** 2026-07-18: `! cmd` checks passed without testing anything when cmd was missing (9d792d4d).
- **Owner:** verification
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/verification_preflight.py:_negation_findings`, `agentos/spec_gate.py:_evaluate_readiness`
- **Records:** `vacuous_negation`
- **Fails without it:** `tests/test_spec_gate.py::VacuousNegationReadinessTest.test_negating_an_absent_tool_blocks_readiness`, `tests/test_verification_preflight.py::PreflightUnitTest.test_negating_an_absent_tool_is_blocking`, `tests/test_verification_preflight.py::PreflightUnitTest.test_negating_a_present_tool_is_only_a_warning`
- **Correct work passes:** `tests/test_spec_gate.py::VacuousNegationReadinessTest.test_negating_a_present_tool_does_not_block_readiness`, `tests/test_verification_preflight.py::PreflightUnitTest.test_negating_a_present_tool_is_only_a_warning`
- **Repair:** None: only the planner knows which tool the check meant to test.
- **Review by:** 2027-02-04

## RULE-017 — Browser proofs leave the contained checks

- **Rule:** A browser proof never runs as a contained check: readiness moves it to a host proof the operator runs after delivery, and approval refuses any that remains.
- **Learned:** 2026-07-19: browser proofs inside the sandbox could never run (ef47546d).
- **Owner:** verification
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_close_planning_requirements`, `agentos/verification_preflight.py:_browser_launcher`, `agentos/verification_preflight.py:_browser_finding`
- **Records:** `browser_proof_externalized`, `browser_environment`
- **Fails without it:** `tests/test_brain.py::SpecReadinessTest.test_model_plan_preserves_unsupported_browser_proof_as_blocked`, `tests/test_verification_preflight.py::PreflightUnitTest.test_direct_browser_families_are_blocking`, `tests/test_verification_preflight.py::PreflightUnitTest.test_browser_launchers_inside_shell_scripts_are_blocking`
- **Correct work passes:** `tests/test_verification_preflight.py::PreflightUnitTest.test_non_browser_shell_and_interpreter_commands_remain_clean`
- **Repair:** Moves the browser proof to a host proof bound to its criterion, and records the repair on the plan.
- **Review by:** 2027-02-04

## RULE-018 — Containment-hazard test modules leave the contained checks

- **Rule:** A test module that spawns nested verification or changes the candidate never runs as a contained check: readiness moves it to the deploy gate, and approval refuses any that remains.
- **Learned:** 2026-08-02: such modules ran one sandbox level too deep and changed the candidate (774579c3).
- **Owner:** verification
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_close_planning_requirements`, `agentos/verification_preflight.py:_check_containment_hazards`
- **Records:** `hermetic_verification`, `deferred_to_deploy_gate`
- **Fails without it:** `tests/test_brain.py::SpecReadinessTest.test_model_plan_defers_containment_hazards_to_deploy_gate`, `tests/test_verification_preflight.py::ContainmentHazardTest.test_hazard_inside_a_shell_script_is_caught`, `tests/test_verification_preflight.py::SourceScannerPrecisionTest.test_real_import_statement_is_a_hazard`
- **Correct work passes:** `tests/test_verification_preflight.py::ContainmentHazardTest.test_calm_module_is_clean`
- **Repair:** Moves the module and any criterion only it proved to the deploy gate, and records the repair on the plan.
- **Review by:** 2027-02-04

## RULE-019 — Path entries are files or prefixes, never globs

- **Rule:** A trailing directory glob in an allowed path is rewritten at readiness to its folder prefix; any other glob is refused at approval, because it can never match a changed file.
- **Learned:** 2026-08-05: `agentos/web/*` entries matched nothing and Builds stopped on drift (d768e604).
- **Owner:** verification
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_rewrite_directory_globs`, `agentos/verification_preflight.py:_check_writable_paths`, `agentos/verification_preflight.py:_glob_reason`
- **Records:** `glob_writable_path`
- **Fails without it:** `tests/test_spec_gate.py::DirectoryGlobRepairTest.test_directory_globs_become_prefixes_and_other_globs_stay`, `tests/test_writable_path_guards.py::GlobWritablePathTest.test_star_glob_blocks_and_names_the_entry`, `tests/test_writable_path_guards.py::GlobWritablePathTest.test_question_mark_glob_blocks`
- **Correct work passes:** `tests/test_spec_gate.py::DirectoryGlobRepairTest.test_a_plan_without_directory_globs_is_untouched`, `tests/test_writable_path_guards.py::GlobWritablePathTest.test_exact_file_path_passes`
- **Repair:** Rewrites `dir/*` and `dir/**` to the `dir` prefix, which means the same thing, and records the repair.
- **Review by:** 2027-02-04

## RULE-020 — Planning never runs on Fable

- **Rule:** Claude planning turns use Opus 5.5 at every effort; Codex planning stays on gpt-6-astra.
- **Learned:** 2026-10-30 owner ruling: Fable needs usage credits, and when they ran out every high-effort planning turn failed (a5325af9).
- **Owner:** Brian
- **Stage:** planning
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/oracle/transport.py:CLAUDE_ORACLE_MODEL`, `agentos/oracle/transport.py:CLAUDE_ORACLE_HIGH_EFFORT_MODEL`
- **Fails without it:** `tests/test_engine_mixer.py::ReviewModelFloorTest.test_default_claude_turn_uses_opus_at_every_effort`
- **Review by:** 2027-02-04

## RULE-021 — A storage change runs every database proof that reaches it

- **Rule:** When a change touches storage, the landing runs every PostgreSQL proof whose module-level imports reach a changed storage module; other proofs stay with the release gate.
- **Learned:** 2026-11-03: the cafe169f landing missed postgres_cutover_authority_proof, which reaches push_registry through agentos/push.py, and the release failed on it (fixed by 9ee321fd).
- **Owner:** delivery
- **Stage:** landing
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/test_impact.py:native_checks`, `agentos/test_impact.py:proof_reach`, `tools/release_gate.py:storage_touched`
- **Fails without it:** `tests/test_test_impact.py::ProofReachTest.test_a_proof_reaching_storage_through_helpers_is_selected`
- **Correct work passes:** `tests/test_release_gate.py::RunnerTest.test_landing_defers_postgres_proofs_unless_storage_changed`
- **Review by:** 2027-02-04

## RULE-022 — Never trust a piped exit status

- **Rule:** A landing or proof verdict comes from the child's own exit status, never from displayed or piped output.
- **Learned:** 2026-08-10: a0e30cb landed while its lane proof printed FAILED, because a pipe hid the exit code.
- **Owner:** operator
- **Stage:** landing
- **Status:** partial
- **When it fires:** block
- **Enforced by:** `tools/operator.py:prove`
- **Gap:** tools/operator.py prove and land report the real exit; nothing stops a hand-run pipeline from being read instead.
- **Review by:** 2027-02-04

## RULE-023 — A cancel never names a descendant as its replacement

- **Rule:** A Build is never cancelled as superseded by a Build that already descends from it; the refusal names the Build that replaced it directly.
- **Learned:** 2026-11-03 21:31Z: the operator cancelled 01M6G6WJ5T as superseded by its own descendant, and w20b failed repair_lineage_cycle.
- **Owner:** delivery
- **Stage:** recovery
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/service.py:MissionService._respin_successor`, `agentos/service.py:MissionService._refuse_descendant_successor`
- **Records:** `supersession.successor_descends`
- **Fails without it:** `tests/test_ledger_truth.py::LedgerTruthTest.test_a_replacement_that_already_descends_is_refused_with_the_direct_successor`
- **Correct work passes:** `tests/test_ledger_truth.py::LedgerTruthTest.test_the_third_same_work_respin_is_refused`
- **Repair:** None: picking the direct successor silently could close the wrong Build; the refusal names it.
- **Review by:** 2027-02-04

## RULE-024 — A dead check operation gets a fresh run

- **Rule:** When the check cell refused a command it had finished, recovery recommends retry_run, a fresh run with a new check operation, because retry_pipeline on the same run replays the refusal.
- **Learned:** 2026-11-04 01:34Z: the Brain's one retry of 01M6J2RDKQ replayed the dead operation and failed the same way.
- **Owner:** verification
- **Stage:** recovery
- **Status:** partial
- **When it fires:** repair
- **Enforced by:** `agentos/failure_cause.py:fresh_run_for_dead_check`, `agentos/failure_cause.py:DEAD_CHECK_CODES`, `agentos/brain_recovery.py:_diagnose_infrastructure_death`
- **Records:** `retry.check_operation_replays`, `dead_check_operation`
- **Fails without it:** `tests/test_verification_readiness.py::DeadCheckOperationTest.test_a_dead_check_points_at_retry_run_and_a_lost_machine_stays_resumable`, `tests/test_brain_recovery.py::BrainRecoveryDiagnosisTest.test_a_dead_check_operation_proposes_a_fresh_run`
- **Correct work passes:** `tests/test_verification_readiness.py::DeadCheckOperationTest.test_a_dead_check_points_at_retry_run_and_a_lost_machine_stays_resumable`
- **Repair:** Recommends retry_run with the reason, so the Brain retries on a fresh run within its own budget.
- **Gap:** The dead operation's check machine keeps running until someone destroys it.
- **Review by:** 2027-02-04

## RULE-025 — Waiting cards in every project are watched

- **Rule:** Agent OS pages the owner when a Build in any project has waited on an unanswered owner card for more than 30 minutes, and again every 6 hours while it waits.
- **Learned:** 2026-11-03 trial: a trial card waited 40 minutes unseen; no push reached a device and the operator's watch read only agent-os-v1.
- **Owner:** attention
- **Stage:** notification
- **Status:** enforced
- **When it fires:** page
- **Enforced by:** `tools/infra_watchdog.py:observe_owner_waits`, `tools/infra_watchdog.py:evaluate_owner_wait`, `agentos/monitor_registry.py:WATCHDOG_MONITORS`
- **Records:** `owner_wait`
- **Fails without it:** `tests/test_infra_watchdog.py::StalledBuildTest.test_a_build_waiting_on_its_owner_card_pages_as_owner_wait`, `tests/test_monitor_registry.py::InventoryTest.test_every_watchdog_finding_is_registered`
- **Review by:** 2027-02-04

## RULE-026 — Moving the Brain accepts the repository's short name

- **Rule:** The Brain's /repo command accepts a repository's root, slug, folder name, or the name after the slash in its slug, when only one registered repository matches.
- **Learned:** 2026-11-03: `/repo agentos-mdlinkcheck-trial-20261103` failed brain.repository_unknown, because the core keeps that clone in a folder named 8.
- **Owner:** brain
- **Stage:** operator
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/brain_autopilot.py:_registered_repository`
- **Records:** `brain.repository_unknown`, `brain.repository_ambiguous`
- **Fails without it:** `tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_takes_the_repository_name_of_a_numbered_clone`, `tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_resolves_registered_names_only`
- **Correct work passes:** `tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_moves_the_brain_now_and_durably`
- **Repair:** Resolves a unique short name to its registered repository instead of refusing it.
- **Review by:** 2027-02-04

## RULE-027 — Do not move an authorizing policy key while cards are open

- **Rule:** An agent's change to an authorizing policy key is refused while open approval cards bind the current policy, unless it confirms void_open_cards; the refusal names the cards.
- **Learned:** 2026-10-29 drain: a release-interval change voided the open approval cards as approval.policy_moved.
- **Owner:** Brian
- **Stage:** approval
- **Status:** partial
- **When it fires:** block
- **Enforced by:** `agentos/approval_binding.py:voided_by_policy_change`, `agentos/server.py:_post_agent_policy`
- **Records:** `policy.voids_open_cards`
- **Fails without it:** `tests/test_approval_binding.py::BindingHelperTest.test_an_authorizing_change_names_the_open_cards_it_would_void`, `tests/test_policy_api.py::PolicyApiTest.test_agent_post_that_would_void_open_cards_needs_confirmation`
- **Correct work passes:** `tests/test_policy_api.py::PolicyApiTest.test_agent_post_happy_path_and_auth`
- **Gap:** The owner's settings page changes a key without asking, and cards in projects other than the core's base project are not listed.
- **Review by:** 2027-02-04

## RULE-028 — Replies to an idle-stopped planning session fail

- **Rule:** A reply to a Claude planning conversation whose worker was idle-stopped fails; the work goes back as a fresh idea.
- **Learned:** 2026-11-03 16:35Z: g9's gate correction failed with 'No conversation found with session ID'.
- **Owner:** planning
- **Stage:** planning
- **Status:** memory
- **When it fires:** repair
- **Repair:** Reruns the reply once as a fresh session that carries the recorded history.
- **Gap:** Queued as Agent OS idea g10 (01M6H41CN0): rerun once as a fresh session with the recorded history. Proving it needs a live Fly worker restart, so it is not coded here.
- **Review by:** 2027-02-04

## RULE-029 — A release waits for planning jobs and running Builds

- **Rule:** A core release holds while planning jobs are queued or running, or Builds run, in any project, for at most 6 hours; past that it releases, and the jobs it cuts retry.
- **Learned:** 2026-11-04 00:00Z: a release cut two trial planning jobs after the long drain had held releases past the cap.
- **Owner:** release
- **Stage:** release
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/storage/deploy_state.py:busy`, `agentos/core_release.py:CoreReleaser._planning_deferral`, `agentos/core_release.py:IDLE_HOLD_MAX_SECONDS`
- **Records:** `work_active`
- **Fails without it:** `tests/test_core_release.py::CoreReleaseTests.test_running_work_holds_the_release_until_idle_or_the_cap`, `tests/test_core_release.py::CoreReleaseTests.test_a_hold_never_outlasts_its_cap`, `tools/postgres_deploy_proof.py`
- **Correct work passes:** `tests/test_core_release.py::CoreReleaseTests.test_gated_drain_survives_idle_tick_until_release_is_live`
- **Repair:** None: the cap keeps a busy drain from holding releases for good; the cut jobs retry.
- **Review by:** 2027-02-04

## RULE-030 — Brand and visual design work is parked

- **Rule:** A plan whose goal or outcome is about brand or visual design is blocked at readiness with the owner's ruling, until the owner turns planning.brand_design_parked off.
- **Learned:** 2026-10-31 owner ruling, restated 2026-11-04: no brand or design work until Brian says so.
- **Owner:** Brian
- **Stage:** readiness (could run at planning)
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/spec_gate.py:_brand_design_parked`, `agentos/spec_gate.py:_BRAND_DESIGN`
- **Records:** `brand_design_parked`
- **Switched by policy:** `planning.brand_design_parked`
- **Fails without it:** `tests/test_spec_gate.py::BrandDesignParkedTest.test_a_brand_or_design_plan_is_parked_with_the_ruling`
- **Correct work passes:** `tests/test_spec_gate.py::BrandDesignParkedTest.test_ordinary_work_and_a_lifted_ruling_pass`
- **Repair:** None: only the owner lifts the ruling; the remedy tells the Brain to retire the idea.
- **Review by:** 2027-02-04

## RULE-031 — An idea waits for its declared dependency

- **Rule:** An idea with a `Dependencies: <id>` line is not planned until that Idea or Build merges; prose such as 'plan only after X' is not read.
- **Learned:** 2026-11-02 backlog hygiene: ordering written as prose was ignored, and ideas were planned too early.
- **Owner:** planning
- **Stage:** planning
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/brain_delegation.py:unmet_dependencies`
- **Fails without it:** `tests/test_brain_delegation.py::ExactScopeGrantTest.test_plan_grant_refuses_unmet_dependency_and_foreign_repository`, `tests/test_brain_delegation.py::GoalRatificationBatchTest.test_dependency_delivered_reads_workflow_state_not_payload`
- **Correct work passes:** `tests/test_brain_delegation.py::GoalRatificationBatchTest.test_dependency_delivered_reads_workflow_state_not_payload`
- **Repair:** None: the idea must wait for the work it depends on.
- **Review by:** 2027-02-04

## RULE-032 — Grooming retires an idea only with evidence bound to it

- **Rule:** The queue groomer proposes retiring an idea only when a merged Build of its own family or a commit naming its id shows it is done; a matching path or symbol alone defers.
- **Learned:** 2026-11-03 02:23Z: the groomer proposed retirements on path evidence alone and repeated single-idea cards (d4bc3324).
- **Owner:** planning
- **Stage:** planning
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/queue_groom.py:OriginMainProbe._idea_bound_commit`
- **Fails without it:** `tests/test_queue_groom.py::QueueGroomTest.test_groom_retires_own_merged_family_once_with_mission_evidence`, `tests/test_queue_groom.py::QueueGroomTest.test_merge_evidence_cannot_cross_repository_roots`
- **Correct work passes:** `tests/test_queue_groom.py::QueueGroomTest.test_groom_retires_own_merged_family_once_with_mission_evidence`
- **Repair:** None: retiring an idea without evidence could drop live work.
- **Review by:** 2027-02-04

## RULE-033 — Landing checks run in the deploy job's environment

- **Rule:** The landing gate and the pre-landing proofs take their environment from the deploy job, never the caller's shell, and refuse to land when that environment cannot be read.
- **Learned:** 2026-10-09 fail-early rule A: changes passed in an operator's shell and failed in the deploy job.
- **Owner:** delivery
- **Stage:** landing
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `tools/fastlane.py:_impacted_lane_gate`, `tools/operator.py:run_prelanding`
- **Fails without it:** `tests/test_fastlane_tool.py::SingleProofLandingTest.test_landing_gate_takes_the_deploy_job_environment_not_the_callers_shell`, `tests/test_fastlane_tool.py::SingleProofLandingTest.test_unreadable_deploy_job_environment_refuses_the_landing`, `tests/test_operator_tool.py::RunPrelandingTest.test_prelanding_gets_the_deploy_job_environment`, `tests/test_operator_tool.py::RunPrelandingTest.test_unreadable_deploy_job_environment_refuses_prelanding`
- **Correct work passes:** `tests/test_fastlane_tool.py::SingleProofLandingTest.test_landing_gate_takes_the_deploy_job_environment_not_the_callers_shell`
- **Repair:** None: an unreadable deploy-job environment cannot be guessed safely.
- **Review by:** 2027-02-04

## RULE-034 — A small hotspot growth needs no ledger entry

- **Rule:** A hotspot file may grow by up to 50 lines per change without a ledger authorization while its complexity stays within its ceilings.
- **Learned:** 2026-09-24 owner ruling (#1104): ledger entries for a few added lines were blocking ordinary fixes.
- **Owner:** Brian
- **Stage:** landing
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `tools/slopcheck.py:loc_growth_allowed`
- **Fails without it:** `tests/test_structure_ratchet.py::MechanismTest.test_small_loc_growth_passes_while_complexity_holds`, `tests/test_structure_ratchet.py::MechanismTest.test_loc_growth_beyond_allowance_fails`
- **Review by:** 2027-02-04

## RULE-035 — A hermetic test module that gains a host marker is deferred

- **Rule:** A module listed as hermetic is added to contained verification only while it is free of the marker families that show it touches the state root, real processes, or the network. A listed module that gains one is deferred to the gate; no Build fails for it.
- **Learned:** 2026-11-03 11:12Z: a test patched a service subprocess call and turned main red on the marker scan (ff79f86c). 2026-11-11: as a pinned test the scan failed 22 merge gates in five days, so it moved to where the list is used.
- **Owner:** architecture
- **Stage:** verification
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/test_impact.py:_marker_hits_at`
- **Fails without it:** `tests/test_test_impact.py::ChangedSymbolTestImpactTest.test_listed_module_that_gains_a_marker_is_deferred_not_failed`, `tests/test_test_impact.py::ChangedSymbolTestImpactTest.test_marker_scan_reads_the_candidate_not_the_working_tree`
- **Review by:** 2027-02-04

## RULE-036 — Stalls and failures page the owner

- **Rule:** The infrastructure watchdog pages the owner for a stalled Build, a failed planning job, low disk and the other registered monitors, and a stopped monitor turns red.
- **Learned:** 2026-10-29: a drain stall went unseen for 39 minutes.
- **Owner:** attention
- **Stage:** notification
- **Status:** enforced
- **When it fires:** page
- **Enforced by:** `agentos/monitor_registry.py:WATCHDOG_MONITORS`, `agentos/monitor_registry.py:MONITORS`
- **Records:** `stalled_build`, `failed_planning_job`, `low_disk`
- **Fails without it:** `tests/test_monitor_registry.py::InventoryTest.test_every_watchdog_finding_is_registered`, `tests/test_monitor_registry.py::AuditTest.test_a_stopped_monitor_loses_its_run_proof_and_turns_red`
- **Review by:** 2027-02-04

## RULE-037 — A proof-pinned iOS source needs a new capture

- **Rule:** A plan that may change an iOS source pinned by the simulator proof is blocked at readiness, and again at approval, and told to recapture the proof.
- **Learned:** 2026-08-03: changes to pinned iOS sources reached the gate and failed there (06792d2a).
- **Owner:** verification
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `agentos/spec_gate.py:_ios_pins`, `agentos/verification_preflight.py:_check_proof_digest_hazards`
- **Records:** `ios_proof_pins`, `provenance_bound`
- **Fails without it:** `tests/test_spec_gate.py::SharedStaticFactsParityTest.test_ios_pins_agree_with_preflight`, `tests/test_verification_preflight.py::ProofDigestHazardTest.test_writable_pinned_source_is_blocking_and_names_the_remedy`
- **Correct work passes:** `tests/test_verification_preflight.py::ProofDigestHazardTest.test_disjoint_paths_are_clean`
- **Repair:** None: a new capture needs the simulator, which runs only on the operator's Mac.
- **Review by:** 2027-02-04

## RULE-038 — Every policy category shows on the settings page

- **Rule:** Every policy registry category appears on the settings page, and every field the page renders exists in the policy projection.
- **Learned:** 2026-07-25: a new policy key left the settings page and its fixture behind, and two guards went red after merge.
- **Owner:** architecture
- **Stage:** readiness
- **Status:** enforced
- **When it fires:** repair
- **Enforced by:** `agentos/spec_gate.py:_close_planning_requirements`, `tests/test_settings_page.py:SettingsPageTest.test_every_registry_category_appears_in_html`
- **Records:** `settings_page`
- **Fails without it:** `tests/test_spec_gate.py::SettingsPageClosureTest.test_policy_scope_gains_exactly_one_settings_command_without_widening`, `tests/test_settings_page.py::SettingsPageTest.test_every_registry_category_appears_in_html`, `tests/test_settings_page.py::SettingsPageTest.test_render_fields_exist_in_policy_projection`
- **Correct work passes:** `tests/test_spec_gate.py::SettingsPageClosureTest.test_plan_already_running_settings_gains_no_duplicate`, `tests/test_spec_gate.py::SettingsPageClosureTest.test_unrelated_scope_gains_no_settings_command`, `tests/test_spec_gate.py::SettingsPageClosureTest.test_tree_without_settings_test_gains_no_settings_command`
- **Repair:** Adds the settings-page test command to plans covering agentos/policy.py without widening writable paths.
- **Review by:** 2027-02-04

## RULE-039 — Claude turns never drop below Opus 5

- **Rule:** Claude planning and review turns request Opus 5.5, and a model downgrade goes to Opus 5, never Opus 4.8.
- **Learned:** 2026-07-30 owner ruling: the model floor is Opus 5 everywhere Claude picks a model.
- **Owner:** Brian
- **Stage:** review
- **Status:** partial
- **When it fires:** block
- **Enforced by:** `agentos/oracle/transport.py:CLAUDE_ORACLE_MODEL`
- **Fails without it:** `tests/test_engine_mixer.py::ReviewModelFloorTest.test_claude_review_turn_requests_opus_five_five`
- **Gap:** The default model is pinned; no check refuses a fallback below Opus 5 elsewhere, such as a third-party model catalog.
- **Review by:** 2027-02-04

## RULE-040 — Claude engines use the subscription login

- **Rule:** A Claude engine run gets only its staged subscription token, never ANTHROPIC_API_KEY or another core credential.
- **Learned:** 2026-07-25 owner ruling: Claude work runs on the subscription CLI login, never API billing.
- **Owner:** Brian
- **Stage:** launch
- **Status:** partial
- **When it fires:** act
- **Enforced by:** `agentos/runner/engine_credentials.py:ENGINE_SECRETS`
- **Fails without it:** `tests/test_engine_credentials.py::StageTest.test_writes_only_this_engines_secret_owner_only`, `tests/test_engine_credentials.py::EntrypointStepTest.test_child_environment_holds_no_secret_and_argv_passes_through`
- **Gap:** Fly workers stage only the subscription token; no check covers engine runs on other hosts.
- **Review by:** 2027-02-04

## RULE-041 — A stopgap lands with its sunset

- **Rule:** A compatibility shim, rollback flag, retained old name, or other stopgap lands with a sunset entry that names the condition for removing it.
- **Learned:** 2026-08-03 owner adopted the AGENTS.md principles: a 'delete after X' comment is a defect.
- **Owner:** architecture
- **Stage:** review
- **Status:** partial
- **When it fires:** warn
- **Enforced by:** `agentos/sunsets.py:SUNSETS`, `agentos/architecture_contract.py:evaluate_sunset`
- **Gap:** Sunset entries are projected, but nothing requires one when a stopgap is added; review must notice it.
- **Review by:** 2027-02-04

## RULE-042 — A failed merge attempt does not hold a project

- **Rule:** A merge attempt that was issued but never reached the merge call settles on its own once its lease is long expired and a read of main shows the merge was not performed.
- **Learned:** 2026-11-03: an errored merge attempt silently held a project's later merges (delivery_repository_held).
- **Owner:** delivery
- **Stage:** landing
- **Status:** enforced
- **When it fires:** act
- **Enforced by:** `agentos/storage/delivery_main_recovery.py:observe_quiet_main`, `agentos/storage/delivery_main_recovery.py:require_unperformed`
- **Fails without it:** `tools/postgres_delivery_settlement_proof.py`
- **Review by:** 2027-02-04

## RULE-043 — Never merge main into a work branch

- **Rule:** The landing tool refuses a commit set that merges main into the work branch, because the structure ratchet reads the first parent; rebase, or let the tool compose onto main.
- **Learned:** 2026-09-01: after a merge from main, main's own ceiling raises read as unauthorized growth.
- **Owner:** delivery
- **Stage:** landing
- **Status:** enforced
- **When it fires:** block
- **Enforced by:** `tools/fastlane.py:_merges_of_main`, `tools/fastlane.py:_confirmed_commits`
- **Records:** `merge main into the work branch`
- **Fails without it:** `tests/test_fastlane_tool.py::LandCleanConfirmationTest.test_refuses_a_set_that_merges_main_into_the_work_branch`
- **Correct work passes:** `tests/test_fastlane_tool.py::LandCleanConfirmationTest.test_a_merge_of_a_side_branch_is_not_a_merge_of_main`
- **Repair:** None: rewriting a branch's history is the author's call; the refusal names the commit.
- **Review by:** 2027-02-04

## RULE-044 — Proof-manifest changes merge with a merge commit

- **Rule:** A pull request that changes a commit-bound proof manifest merges with a merge commit, never a squash, so the recorded source commit stays an ancestor.
- **Learned:** 2026-08-02: a squash merge cut the iOS proof manifest's ancestry (recovered in cefe8b3).
- **Owner:** delivery
- **Stage:** landing
- **Status:** partial
- **When it fires:** block
- **Enforced by:** `tools/fastlane.py:_landpr_locked`
- **Fails without it:** `tests/test_fastlane_tool.py::LandingLockVerbTest.test_landpr_merges_with_a_merge_commit`
- **Gap:** The operator's landpr merges with a merge commit, and proof recaptures land that way; mission delivery always squash-merges (agentos/runner/deliver.py), so a Build must not edit a manifest.
- **Review by:** 2027-02-04

## RULE-045 — A progress claim cites a fresh change

- **Rule:** A report that background work is progressing cites a fresh positive change, such as grown output or an advanced phase, never process existence or silence.
- **Learned:** 2026-09-01: a stalled job was reported as progressing because its process still existed.
- **Owner:** operator
- **Stage:** operator
- **Status:** memory
- **When it fires:** block
- **Gap:** Not coded: it governs the operator's own reports, which no Agent OS code reads; the operator's watch scripts live outside the repository.
- **Review by:** 2027-02-04
