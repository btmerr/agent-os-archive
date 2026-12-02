"""The rules Agent OS learned from incidents and owner rulings, and what enforces each.

A rule that lives only in someone's memory is applied at random; a rule in code
is applied every time. This registry lists each learned rule once, with the
incident that taught it, the stage where it runs, and its status:

- ``enforced``: code applies it, and named tests or proofs fail without it.
- ``partial``: code applies part of it; ``gap`` says what still relies on memory.
- ``memory``: only prose or an operator's notes hold it; ``gap`` says what code
  would enforce it, or why no Agent OS code can. These rules are the backlog.
- ``retired``: no longer needed; ``gap`` says why, such as a later rule that
  removed the harm.

Each rule also names its ``owner``, its ``action`` when it fires (repair,
block, warn, act, or page), the ``earliest`` stage it could run at, the stable
``codes`` it records when it fires (so ``tools/rule_firings.py`` can count
firings and overrides), the tests that prove correct work still passes, and the
``policy`` keys that switch it. The rendered doc lists the gaps: rules caught
later than they could be, blocks with no repair, rules the counter cannot see,
and existing checks that no rule explains.

Like ``agentos/invariants.py`` (whose resolvers it reuses) this module only
describes; it is never an enforcement path and imports no service code.
``verify_registry`` resolves every enforcing symbol, test, and proof against the
source tree. Review dates are reminders and never gate releases, the same
contract as ``agentos/sunsets.py``.

``docs/RULES.md`` is rendered from ``RULES``; ``tests/test_rule_registry.py``
holds the two together. Regenerate with
``python3 -m agentos.rule_registry --write-doc``.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
import datetime as _datetime
from functools import lru_cache
import re
import sys
from typing import Sequence

from . import invariants

REPO_ROOT = invariants.REPO_ROOT
DOC_PATH = REPO_ROOT / "docs" / "RULES.md"

#: Where a rule runs, earliest first. A rule enforced earlier costs less when
#: it fires: readiness costs seconds, the release gate costs a full build.
STAGES = ("planning", "readiness", "approval", "launch", "verification", "review",
          "landing", "release", "recovery", "notification", "operator")
STATUSES = ("enforced", "partial", "memory", "retired")
#: Who answers for a rule: an Agent OS area, the operator, or Brian (owner rulings).
OWNERS = ("planning", "verification", "delivery", "release", "brain", "attention",
          "runtime", "architecture", "operator", "Brian")
#: What happens when a rule fires. Repair beats block: a rule that can fix the
#: plan itself should, and say what it did.
ACTIONS = ("repair", "block", "warn", "act", "page")
#: Existing check inventories the registry ties together; a check name or
#: finding code no rule lists shows up as unexplained.
CHECK_SOURCES = ("agentos/spec_gate.py", "agentos/verification_preflight.py",
                 "agentos/monitor_registry.py")
CHECK_SOURCE_READERS = ("test_rule_registry",)

_ID = re.compile(r"RULE-\d{3}")
_DATED = re.compile(r"(\d{4}-\d{2}-\d{2})(?![\d-])")
_PROOF = re.compile(r"tools/[\w/]+\.py")


class RuleError(AssertionError):
    """A rule entry (or the rendered doc) does not hold."""


@dataclass(frozen=True)
class Rule:
    """One learned rule and the evidence that it is applied.

    ``learned`` starts with the ISO date of the incident or ruling. ``tests``
    take the invariants form ``tests/x.py::Class.test_y``; ``proofs`` name
    disposable-database proof scripts under ``tools/``.
    """

    id: str
    title: str
    rule: str
    learned: str
    stage: str
    status: str
    enforced_by: tuple[str, ...] = ()
    tests: tuple[str, ...] = ()
    proofs: tuple[str, ...] = ()
    repair: str = ""
    gap: str = ""
    review_by: str = "2027-02-04"
    owner: str = ""
    action: str = ""
    earliest: str = ""
    codes: tuple[str, ...] = ()
    false_positive_tests: tuple[str, ...] = ()
    policy: tuple[str, ...] = ()


RULES: tuple[Rule, ...] = (
    Rule(
        id="RULE-001",
        owner='planning',
        action='repair',
        codes=('cli_smoke_coverage',),
        false_positive_tests=(
            'tests/test_spec_gate.py::CliSmokeCoverageTest.test_a_command_the_plan_cannot_change_needs_no_smoke',
            'tests/test_spec_gate.py::CliSmokeCoverageTest.test_smoke_command_in_either_form_satisfies_the_check',),
        title="A new command-line entry point gets a start-up check",
        rule=("A plan that adds or changes a `python3 -m` entry point no check command "
              "runs gets `python3 -m <package> --help` added and bound to a criterion."),
        learned=("2026-11-03 trial piece 1 (01M6HQ34W3): readiness blocked a correct plan "
                 "for a missing start-up check, and the planner could not see the fix (aaa077d7)."),
        stage="readiness",
        status="enforced",
        enforced_by=("agentos/spec_gate.py:_cli_smoke_coverage",
                     "agentos/spec_gate.py:_close_planning_requirements"),
        tests=("tests/test_spec_gate.py::CliSmokeCoverageTest.test_new_subcommand_without_a_smoke_command_is_blocked_with_the_remedy",
               "tests/test_spec_gate.py::CliSmokeCoverageTest.test_closure_adds_a_start_up_run_for_a_module_entry_point",
               "tests/test_spec_gate.py::CliSmokeCoverageTest.test_a_command_the_plan_cannot_change_needs_no_smoke"),
        repair="Adds the `--help` command and its criterion, and records the repair on the plan.",
    ),
    Rule(
        id="RULE-002",
        owner='planning',
        action='block',
        repair='None: dropping or rewording a criterion changes what the owner approves, so the planner restates it.',
        codes=('unconfirmable_criteria',),
        false_positive_tests=(
            'tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_ordinary_criteria_pass',),
        title="A criterion review cannot confirm is refused early",
        rule=("A criterion that asks for a test-impact plan, or for a key to be updated in a "
              "named repository JSON file, blocks readiness because review cannot confirm it."),
        learned=("2026-11-03 drain: the overseer refused finished Builds on criteria the "
                 "reviewer could not see, after a full build (8af1269a)."),
        stage="readiness",
        status="enforced",
        enforced_by=("agentos/spec_gate.py:_unconfirmable_criteria",),
        tests=("tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_a_test_impact_plan_criterion_blocks",
               "tests/test_spec_gate.py::UnconfirmableCriteriaTest.test_an_updated_key_the_named_file_lacks_blocks"),
    ),
    Rule(
        id="RULE-003",
        owner='runtime',
        action='repair',
        repair='Leaves that folder out of the dependency projects, so the launch goes on.',
        false_positive_tests=(
            'tests/test_dependency_runtime.py::DependencyRuntimeTest.test_projects_follow_commands_not_unrelated_fixture_locks',),
        title="No dependency project for a temporary or unsafe folder",
        rule=("A check command that changes into an absolute, escaping, or shell-expanded "
              "folder, such as `cd \"$d\"`, names no dependency project."),
        learned=("2026-11-04 trial Follow-up 1 (01M6HZJYEB) failed to launch on "
                 "remote.request.dependency_projects_invalid (df9ac79e)."),
        stage="launch",
        status="enforced",
        enforced_by=("agentos/runner/executor.py:_static_project_dir",
                     "agentos/runner/executor.py:requested_projects"),
        tests=("tests/test_dependency_runtime.py::DependencyRuntimeTest.test_a_temporary_or_unsafe_folder_names_no_project",),
    ),
    Rule(
        id="RULE-004",
        owner='release',
        action='act',
        policy=('deploy.core_release_worker_images',),
        title="The check cell runs the current worker image",
        rule=("Each release moves the core's check-cell image to the one worker image every "
              "Fly host pins, and the release watcher applies that move with the core image."),
        learned=("2026-11-04 trial Build 01M6J2RDKQ: the check cell still ran the 2026-10-19 "
                 "image because the watcher dropped the move (e410cbaa)."),
        stage="release",
        status="enforced",
        enforced_by=("agentos/worker_release.py:check_cell_env",
                     "agentos/core_release.py:CoreReleaser._launch_watcher",
                     "agentos/core_release.py:watch"),
        tests=("tests/test_core_release.py::CoreReleaseTests.test_the_watcher_receives_the_check_cell_pin_that_moves",
               "tests/test_worker_release.py::WorkerReleaseTest.test_changed_verifier_selects_smoked_candidate_despite_a_busy_host"),
    ),
    Rule(
        id="RULE-005",
        owner='release',
        action='act',
        codes=('predates changes to',),
        false_positive_tests=(
            'tests/test_worker_contract.py::WorkerContractTest.test_an_image_built_from_the_current_tree_passes',),
        policy=('deploy.core_release_worker_images',),
        title="A verifier change rebuilds the worker image",
        rule=("A change to the check cell's verifier counts as worker drift, so the release "
              "rebuilds the worker image and its smoke test imports the verifier."),
        learned=("2026-11-04: the core had the df9ac79e fix and the check cell did not, so the "
                 "cell refused a command the core had planned (e410cbaa)."),
        stage="release",
        status="enforced",
        enforced_by=("agentos/runner/worker_contract.py:CHECK_CELL_MODULES",
                     "agentos/runner/worker_contract.py:drift",
                     "agentos/worker_release.py:smoke_spec"),
        tests=("tests/test_worker_contract.py::WorkerContractTest.test_a_changed_check_cell_verifier_is_drift",
               "tests/test_worker_release.py::CheckCellPinTest.test_the_worker_smoke_imports_the_check_cell_verifier"),
    ),
    Rule(
        id="RULE-006",
        owner='verification',
        action='block',
        repair='None: the cell already ran or refused the command; only a fresh run can try it again.',
        codes=('check_cell.command_not_launched', 'check_cell.run_user_unenforced'),
        false_positive_tests=(
            'tests/test_fly_verify.py::CheckCellTest.test_one_command_runs_on_a_credential_free_cell_and_returns_its_output',),
        title="A command the check cell refuses names its reason",
        rule=("When the check cell refuses a command before launch, the core reports "
              "check_cell.command_not_launched with the cell's reason, never a run-user failure."),
        learned=("2026-11-04: a stale-image refusal surfaced as check_cell.run_user_unenforced "
                 "and hid its cause (75939598)."),
        stage="verification",
        status="enforced",
        enforced_by=("agentos/runner/fly_verify.py:_trusted_observation",),
        tests=("tests/test_fly_verify.py::CheckCellTest.test_forged_lost_or_inconsistent_terminal_records_are_refused",),
    ),
    Rule(
        id="RULE-007",
        owner='brain',
        action='act',
        false_positive_tests=(
            'tests/test_brain_progress.py::QueuedPlanNativeTest.test_ordinary_approval_keeps_unready_and_judgment_cases_out',),
        title="A notice never holds approvals",
        rule="An open notice card that asks nothing, such as the Brain transport notice, never holds a goal approval.",
        learned="2026-11-04 trial: notice card 01M6HY30CN held the Brain's goal approvals (ca1b18d1).",
        stage="approval",
        status="enforced",
        enforced_by=("agentos/brain_progress.py:NON_BLOCKING_CARD_KINDS",
                     "agentos/brain_progress.py:_Pass.card_blocks_approval"),
        tests=("tests/test_brain_progress.py::QueuedPlanNativeTest.test_retrospective_card_does_not_block_exact_delegated_approval",),
    ),
    Rule(
        id="RULE-008",
        owner='brain',
        action='act',
        codes=('brain.delegation.corrective_reply_consumed',),
        false_positive_tests=(
            'tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_nonfailed_and_out_of_scope_builds_get_no_binding',),
        title="The Brain corrects its own goal's waiting Builds",
        rule=("Under a goal grant, the Brain may send a plain correction to its goal's FAILED, "
              "SPEC_READY, or RECOVERY_REQUIRED Build without a card, at most four times per idea family."),
        learned=("2026-11-03 trial: touches 1 to 4 were all 'Allow Operator Brain to reply?' "
                 "cards (0131ed6b, ca83d3a1)."),
        stage="recovery",
        status="enforced",
        enforced_by=("agentos/brain_trust.py:classify_action",
                     "agentos/brain_delegation.py:_corrective_binding",
                     "agentos/brain_delegation.py:_spec_ready_correction",
                     "agentos/brain_delegation.py:SPEC_READY_CORRECTIONS"),
        tests=("tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_waiting_spec_takes_bounded_corrections_without_a_label",
               "tests/test_brain_delegation.py::CorrectiveReplyGrantTest.test_nonfailed_and_out_of_scope_builds_get_no_binding"),
    ),
    Rule(
        id="RULE-009",
        owner='brain',
        action='act',
        codes=('grant_covers_action',),
        false_positive_tests=(
            'tests/test_brain.py::BrainExactScopeGrantTest.test_named_mission_grant_never_approves_without_planning_lineage',),
        title="A card the grant now covers is withdrawn",
        rule="When a goal grant comes to cover what an open owner card asks, Agent OS withdraws the card and acts.",
        learned="2026-11-04 01:27Z: card 01M6J0FPBR was withdrawn as grant_covers_action once ca83d3a1 went live.",
        stage="approval",
        status="enforced",
        enforced_by=("agentos/brain_delegation.py:withdraw_grant_covered_cards",),
        tests=("tests/test_brain.py::BrainExactScopeGrantTest.test_grant_authorized_after_a_card_opened_withdraws_it_and_acts",),
    ),
    Rule(
        id="RULE-010",
        owner='attention',
        action='act',
        codes=('authority_replaced', 'mission_missing'),
        false_positive_tests=(
            'tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_live_answered_unreadable_and_other_cards_stay_open',
            'tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_card_answered_meanwhile_is_not_withdrawn',),
        title="Stale owner cards are withdrawn",
        rule="An owner card whose Build ended, was replaced, or has no record is withdrawn once with a named reason.",
        learned="2026-11-03: 24 unanswered cards sat in Needs you, most for Builds that had ended (c7730dda).",
        stage="recovery",
        status="enforced",
        enforced_by=("agentos/stale_owner_cards.py:withdraw_unanswerable",
                     "agentos/stale_owner_cards.py:_stale_approval_reason"),
        tests=("tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_card_whose_mission_has_no_record_is_withdrawn_once",
               "tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_a_replaced_card_or_mission_is_withdrawn_as_authority_replaced",
               "tests/test_stale_owner_cards.py::StaleOwnerCardsTest.test_live_answered_unreadable_and_other_cards_stay_open"),
    ),
    Rule(
        id="RULE-011",
        owner='brain',
        action='block',
        repair='None: a real loop has no safe older Build to choose.',
        codes=('repair_lineage_cycle',),
        false_positive_tests=(
            'tests/test_brain_progress.py::RepairLineageWalkTest.test_diamond_reads_the_shared_older_build_once',),
        title="Two paths to one older Build are not a loop",
        rule="The repair-lineage walk reads a Build reached by two paths once and refuses only a real loop.",
        learned=("2026-11-03 22:23Z: an operator cancel made a diamond in the supersedes graph and "
                 "w20b failed repair_lineage_cycle (6f88eed2)."),
        stage="recovery",
        status="enforced",
        enforced_by=("agentos/brain_progress.py:_repair_source",),
        tests=("tests/test_brain_progress.py::RepairLineageWalkTest.test_diamond_reads_the_shared_older_build_once",
               "tests/test_brain_progress.py::RepairLineageWalkTest.test_loop_is_still_refused"),
    ),
    Rule(
        id="RULE-012",
        owner='runtime',
        action='act',
        title="A lost launch is adopted at start-up",
        rule="At start-up, a placed launch whose Build moved only by a queue note is adopted, so its finished work is kept.",
        learned="2026-11-04 00:20Z: w20b's finished run was orphaned by a version bump (2827c085).",
        stage="recovery",
        status="enforced",
        enforced_by=("agentos/storage/launch_recovery.py:candidates",),
        proofs=("tools/postgres_launch_recovery_proof.py",),
    ),
    Rule(
        id="RULE-013",
        owner='attention',
        action='act',
        title="The owner's phone hears from every project",
        rule="A project where the owner has no push device borrows the owner's devices from their other projects.",
        learned="2026-11-03 trial: the trial project pushed to no device, and a card waited 40 minutes (cafe169f).",
        stage="notification",
        status="enforced",
        enforced_by=("agentos/storage/push_registry.py:PushRegistry.current_devices",
                     "agentos/storage/push_registry.py:PushRegistry._borrow"),
        proofs=("tools/postgres_push_proof.py",),
    ),
    Rule(
        id="RULE-014",
        title="Every test module sits in one gate lane",
        rule=("Every tests/test_*.py module appears in exactly one canonical lane of tests/gate_manifest.json; "
              "readiness adds the manifest to a plan that adds a test module, and the landing gate checks the map."),
        learned="2026-10-28 backlog drain: each new test module left out of the lane map cost a red gate run.",
        owner="release",
        stage="readiness",
        status="enforced",
        action="repair",
        enforced_by=("agentos/spec_gate.py:_close_planning_requirements", "tools/test_gate.py:load_gate_registry"),
        codes=("test_lane_registration",),
        tests=("tests/test_brain.py::SpecReadinessTest.test_model_plan_closes_empirical_and_drift_gate_requirements",
               "tests/test_continuous_deploy.py::ShardedGateTests.test_canonical_lane_map_matches_complete_current_discovery"),
        false_positive_tests=(
            "tests/test_continuous_deploy.py::ShardedGateTests.test_canonical_lane_map_matches_complete_current_discovery",),
        repair="Adds tests/gate_manifest.json to the plan's allowed paths so the Build can register its module, and records the repair.",
    ),
    Rule(
        id="RULE-015",
        title="Ratcheted size measures do not grow unrecorded",
        rule=("A change that grows a ratcheted hotspot or clone measure beyond its allowance fails "
              "unless it re-records the baseline or the debt ledger authorizes it; readiness adds the "
              "baseline file to a plan that may move a measure."),
        learned="2026-08-05: structure debt joined the gated class after hotspots grew unnoticed (df6253cb).",
        owner="architecture",
        stage="readiness",
        status="enforced",
        action="repair",
        enforced_by=("agentos/spec_gate.py:_close_planning_requirements",
                     "tests/test_structure_ratchet.py:check_baselines"),
        codes=("slopcheck_baseline",),
        tests=("tests/test_brain.py::SpecReadinessTest.test_model_plan_closes_empirical_and_drift_gate_requirements",
               "tests/test_structure_ratchet.py::MechanismTest.test_growth_fails_naming_measure_and_legal_moves"),
        false_positive_tests=("tests/test_structure_ratchet.py::MechanismTest.test_reduction_passes_without_rerecording",
                              "tests/test_structure_ratchet.py::MechanismTest.test_exact_match_passes"),
        repair="Adds tools/slopcheck_baselines.json to the plan's allowed paths so the Build can re-record a measure it moves.",
    ),
    Rule(
        id="RULE-016",
        owner='verification',
        action='block',
        earliest='readiness',
        repair='None: only the planner knows which tool the check meant to test.',
        codes=('vacuous_negation',),
        false_positive_tests=(
            'tests/test_spec_gate.py::VacuousNegationReadinessTest.test_negating_a_present_tool_does_not_block_readiness',
            'tests/test_verification_preflight.py::PreflightUnitTest.test_negating_a_present_tool_is_only_a_warning',),
        title="No check passes by negating a missing tool",
        rule=("Readiness blocks a plan whose check command negates an absent tool, because it "
              "passes without testing anything; approval refuses it as the backstop."),
        learned="2026-07-18: `! cmd` checks passed without testing anything when cmd was missing (9d792d4d).",
        stage="readiness",
        status="enforced",
        enforced_by=("agentos/verification_preflight.py:_negation_findings",
                     "agentos/spec_gate.py:_evaluate_readiness"),
        tests=("tests/test_spec_gate.py::VacuousNegationReadinessTest.test_negating_an_absent_tool_blocks_readiness",
               "tests/test_verification_preflight.py::PreflightUnitTest.test_negating_an_absent_tool_is_blocking",
               "tests/test_verification_preflight.py::PreflightUnitTest.test_negating_a_present_tool_is_only_a_warning"),
    ),
    Rule(
        id="RULE-017",
        title="Browser proofs leave the contained checks",
        rule=("A browser proof never runs as a contained check: readiness moves it to a host proof "
              "the operator runs after delivery, and approval refuses any that remains."),
        learned="2026-07-19: browser proofs inside the sandbox could never run (ef47546d).",
        owner="verification",
        stage="readiness",
        status="enforced",
        action="repair",
        enforced_by=("agentos/spec_gate.py:_close_planning_requirements",
                     "agentos/verification_preflight.py:_browser_launcher",
                     "agentos/verification_preflight.py:_browser_finding"),
        codes=("browser_proof_externalized", "browser_environment"),
        tests=("tests/test_brain.py::SpecReadinessTest.test_model_plan_preserves_unsupported_browser_proof_as_blocked",
               "tests/test_verification_preflight.py::PreflightUnitTest.test_direct_browser_families_are_blocking",
               "tests/test_verification_preflight.py::PreflightUnitTest.test_browser_launchers_inside_shell_scripts_are_blocking"),
        false_positive_tests=(
            "tests/test_verification_preflight.py::PreflightUnitTest.test_non_browser_shell_and_interpreter_commands_remain_clean",),
        repair="Moves the browser proof to a host proof bound to its criterion, and records the repair on the plan.",
    ),
    Rule(
        id="RULE-018",
        title="Containment-hazard test modules leave the contained checks",
        rule=("A test module that spawns nested verification or changes the candidate never runs as a "
              "contained check: readiness moves it to the deploy gate, and approval refuses any that remains."),
        learned="2026-08-02: such modules ran one sandbox level too deep and changed the candidate (774579c3).",
        owner="verification",
        stage="readiness",
        status="enforced",
        action="repair",
        enforced_by=("agentos/spec_gate.py:_close_planning_requirements",
                     "agentos/verification_preflight.py:_check_containment_hazards"),
        codes=("hermetic_verification", "deferred_to_deploy_gate"),
        tests=("tests/test_brain.py::SpecReadinessTest.test_model_plan_defers_containment_hazards_to_deploy_gate",
               "tests/test_verification_preflight.py::ContainmentHazardTest.test_hazard_inside_a_shell_script_is_caught",
               "tests/test_verification_preflight.py::SourceScannerPrecisionTest.test_real_import_statement_is_a_hazard"),
        false_positive_tests=("tests/test_verification_preflight.py::ContainmentHazardTest.test_calm_module_is_clean",),
        repair="Moves the module and any criterion only it proved to the deploy gate, and records the repair on the plan.",
    ),
    Rule(
        id="RULE-019",
        title="Path entries are files or prefixes, never globs",
        rule=("A trailing directory glob in an allowed path is rewritten at readiness to its folder prefix; "
              "any other glob is refused at approval, because it can never match a changed file."),
        learned="2026-08-05: `agentos/web/*` entries matched nothing and Builds stopped on drift (d768e604).",
        owner="verification",
        stage="readiness",
        status="enforced",
        action="repair",
        enforced_by=("agentos/spec_gate.py:_rewrite_directory_globs",
                     "agentos/verification_preflight.py:_check_writable_paths",
                     "agentos/verification_preflight.py:_glob_reason"),
        codes=("glob_writable_path",),
        tests=("tests/test_spec_gate.py::DirectoryGlobRepairTest.test_directory_globs_become_prefixes_and_other_globs_stay",
               "tests/test_writable_path_guards.py::GlobWritablePathTest.test_star_glob_blocks_and_names_the_entry",
               "tests/test_writable_path_guards.py::GlobWritablePathTest.test_question_mark_glob_blocks"),
        false_positive_tests=("tests/test_spec_gate.py::DirectoryGlobRepairTest.test_a_plan_without_directory_globs_is_untouched",
                              "tests/test_writable_path_guards.py::GlobWritablePathTest.test_exact_file_path_passes"),
        repair="Rewrites `dir/*` and `dir/**` to the `dir` prefix, which means the same thing, and records the repair.",
    ),
    Rule(
        id="RULE-020",
        owner='Brian',
        action='act',
        title="Planning never runs on Fable",
        rule="Claude planning turns use Opus 5.5 at every effort; Codex planning stays on gpt-6-astra.",
        learned=("2026-10-30 owner ruling: Fable needs usage credits, and when they ran out every "
                 "high-effort planning turn failed (a5325af9)."),
        stage="planning",
        status="enforced",
        enforced_by=("agentos/oracle/transport.py:CLAUDE_ORACLE_MODEL",
                     "agentos/oracle/transport.py:CLAUDE_ORACLE_HIGH_EFFORT_MODEL"),
        tests=("tests/test_engine_mixer.py::ReviewModelFloorTest.test_default_claude_turn_uses_opus_at_every_effort",),
    ),
    Rule(
        id="RULE-021",
        title="A storage change runs every database proof that reaches it",
        rule=("When a change touches storage, the landing runs every PostgreSQL proof whose module-level "
              "imports reach a changed storage module; other proofs stay with the release gate."),
        learned=("2026-11-03: the cafe169f landing missed postgres_cutover_authority_proof, which reaches "
                 "push_registry through agentos/push.py, and the release failed on it (fixed by 9ee321fd)."),
        owner="delivery",
        stage="landing",
        status="enforced",
        action="act",
        enforced_by=("agentos/test_impact.py:native_checks",
                     "agentos/test_impact.py:proof_reach",
                     "tools/release_gate.py:storage_touched"),
        tests=("tests/test_test_impact.py::ProofReachTest.test_a_proof_reaching_storage_through_helpers_is_selected",),
        false_positive_tests=("tests/test_release_gate.py::RunnerTest.test_landing_defers_postgres_proofs_unless_storage_changed",),
    ),
    Rule(
        id="RULE-022",
        owner='operator',
        action='block',
        title="Never trust a piped exit status",
        rule="A landing or proof verdict comes from the child's own exit status, never from displayed or piped output.",
        learned="2026-08-10: a0e30cb landed while its lane proof printed FAILED, because a pipe hid the exit code.",
        stage="landing",
        status="partial",
        enforced_by=("tools/operator.py:prove",),
        gap="tools/operator.py prove and land report the real exit; nothing stops a hand-run pipeline from being read instead.",
    ),
    Rule(
        id="RULE-023",
        title="A cancel never names a descendant as its replacement",
        rule=("A Build is never cancelled as superseded by a Build that already descends from it; the "
              "refusal names the Build that replaced it directly."),
        learned=("2026-11-03 21:31Z: the operator cancelled 01M6G6WJ5T as superseded by its own "
                 "descendant, and w20b failed repair_lineage_cycle."),
        owner="delivery",
        stage="recovery",
        status="enforced",
        action="block",
        enforced_by=("agentos/service.py:MissionService._respin_successor",
                     "agentos/service.py:MissionService._refuse_descendant_successor"),
        codes=("supersession.successor_descends",),
        tests=("tests/test_ledger_truth.py::LedgerTruthTest.test_a_replacement_that_already_descends_is_refused_with_the_direct_successor",),
        false_positive_tests=("tests/test_ledger_truth.py::LedgerTruthTest.test_the_third_same_work_respin_is_refused",),
        repair="None: picking the direct successor silently could close the wrong Build; the refusal names it.",
    ),
    Rule(
        id="RULE-024",
        title="A dead check operation gets a fresh run",
        rule=("When the check cell refused a command it had finished, recovery recommends retry_run, "
              "a fresh run with a new check operation, because retry_pipeline on the same run replays "
              "the refusal."),
        learned="2026-11-04 01:34Z: the Brain's one retry of 01M6J2RDKQ replayed the dead operation and failed the same way.",
        owner="verification",
        stage="recovery",
        status="partial",
        action="repair",
        enforced_by=("agentos/failure_cause.py:fresh_run_for_dead_check",
                     "agentos/failure_cause.py:DEAD_CHECK_CODES",
                     "agentos/brain_recovery.py:_diagnose_infrastructure_death"),
        codes=("retry.check_operation_replays", "dead_check_operation"),
        tests=("tests/test_verification_readiness.py::DeadCheckOperationTest.test_a_dead_check_points_at_retry_run_and_a_lost_machine_stays_resumable",
               "tests/test_brain_recovery.py::BrainRecoveryDiagnosisTest.test_a_dead_check_operation_proposes_a_fresh_run"),
        false_positive_tests=(
            "tests/test_verification_readiness.py::DeadCheckOperationTest.test_a_dead_check_points_at_retry_run_and_a_lost_machine_stays_resumable",),
        repair="Recommends retry_run with the reason, so the Brain retries on a fresh run within its own budget.",
        gap="The dead operation's check machine keeps running until someone destroys it.",
    ),
    Rule(
        id="RULE-025",
        title="Waiting cards in every project are watched",
        rule=("Agent OS pages the owner when a Build in any project has waited on an unanswered owner "
              "card for more than 30 minutes, and again every 6 hours while it waits."),
        learned=("2026-11-03 trial: a trial card waited 40 minutes unseen; no push reached a device and "
                 "the operator's watch read only agent-os-v1."),
        owner="attention",
        stage="notification",
        status="enforced",
        action="page",
        enforced_by=("tools/infra_watchdog.py:observe_owner_waits",
                     "tools/infra_watchdog.py:evaluate_owner_wait",
                     "agentos/monitor_registry.py:WATCHDOG_MONITORS"),
        codes=("owner_wait",),
        tests=("tests/test_infra_watchdog.py::StalledBuildTest.test_a_build_waiting_on_its_owner_card_pages_as_owner_wait",
               "tests/test_monitor_registry.py::InventoryTest.test_every_watchdog_finding_is_registered"),
    ),
    Rule(
        id="RULE-026",
        owner='brain',
        action='repair',
        repair='Resolves a unique short name to its registered repository instead of refusing it.',
        codes=('brain.repository_unknown', 'brain.repository_ambiguous'),
        false_positive_tests=(
            'tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_moves_the_brain_now_and_durably',),
        title="Moving the Brain accepts the repository's short name",
        rule=("The Brain's /repo command accepts a repository's root, slug, folder name, or the name "
              "after the slash in its slug, when only one registered repository matches."),
        learned=("2026-11-03: `/repo agentos-mdlinkcheck-trial-20261103` failed brain.repository_unknown, "
                 "because the core keeps that clone in a folder named 8."),
        stage="operator",
        status="enforced",
        enforced_by=("agentos/brain_autopilot.py:_registered_repository",),
        tests=("tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_takes_the_repository_name_of_a_numbered_clone",
               "tests/test_brain_autopilot.py::RepositoryCommandTest.test_repo_command_resolves_registered_names_only"),
    ),
    Rule(
        id="RULE-027",
        title="Do not move an authorizing policy key while cards are open",
        rule=("An agent's change to an authorizing policy key is refused while open approval cards bind "
              "the current policy, unless it confirms void_open_cards; the refusal names the cards."),
        learned="2026-10-29 drain: a release-interval change voided the open approval cards as approval.policy_moved.",
        owner="Brian",
        stage="approval",
        status="partial",
        action="block",
        enforced_by=("agentos/approval_binding.py:voided_by_policy_change",
                     "agentos/server.py:_post_agent_policy"),
        codes=("policy.voids_open_cards",),
        tests=("tests/test_approval_binding.py::BindingHelperTest.test_an_authorizing_change_names_the_open_cards_it_would_void",
               "tests/test_policy_api.py::PolicyApiTest.test_agent_post_that_would_void_open_cards_needs_confirmation"),
        false_positive_tests=("tests/test_policy_api.py::PolicyApiTest.test_agent_post_happy_path_and_auth",),
        gap="The owner's settings page changes a key without asking, and cards in projects other than the core's base project are not listed.",
    ),
    Rule(
        id="RULE-028",
        owner='planning',
        action='repair',
        repair='Reruns the reply once as a fresh session that carries the recorded history.',
        title="Replies to an idle-stopped planning session fail",
        rule="A reply to a Claude planning conversation whose worker was idle-stopped fails; the work goes back as a fresh idea.",
        learned="2026-11-03 16:35Z: g9's gate correction failed with 'No conversation found with session ID'.",
        stage="planning",
        status="memory",
        gap=("Queued as Agent OS idea g10 (01M6H41CN0): rerun once as a fresh session with the recorded "
             "history. Proving it needs a live Fly worker restart, so it is not coded here."),
    ),
    Rule(
        id="RULE-029",
        title="A release waits for planning jobs and running Builds",
        rule=("A core release holds while planning jobs are queued or running, or Builds run, in any "
              "project, for at most 6 hours; past that it releases, and the jobs it cuts retry."),
        learned=("2026-11-04 00:00Z: a release cut two trial planning jobs after the long drain had held "
                 "releases past the cap."),
        owner="release",
        stage="release",
        status="enforced",
        action="block",
        enforced_by=("agentos/storage/deploy_state.py:busy",
                     "agentos/core_release.py:CoreReleaser._planning_deferral",
                     "agentos/core_release.py:IDLE_HOLD_MAX_SECONDS"),
        codes=("work_active",),
        tests=("tests/test_core_release.py::CoreReleaseTests.test_running_work_holds_the_release_until_idle_or_the_cap",
               "tests/test_core_release.py::CoreReleaseTests.test_a_hold_never_outlasts_its_cap"),
        proofs=("tools/postgres_deploy_proof.py",),
        false_positive_tests=(
            "tests/test_core_release.py::CoreReleaseTests.test_gated_drain_survives_idle_tick_until_release_is_live",),
        repair="None: the cap keeps a busy drain from holding releases for good; the cut jobs retry.",
    ),
    Rule(
        id="RULE-030",
        title="Brand and visual design work is parked",
        rule=("A plan whose goal or outcome is about brand or visual design is blocked at readiness with "
              "the owner's ruling, until the owner turns planning.brand_design_parked off."),
        learned="2026-10-31 owner ruling, restated 2026-11-04: no brand or design work until Brian says so.",
        owner="Brian",
        stage="readiness",
        earliest="planning",
        status="enforced",
        action="block",
        enforced_by=("agentos/spec_gate.py:_brand_design_parked", "agentos/spec_gate.py:_BRAND_DESIGN"),
        codes=("brand_design_parked",),
        policy=("planning.brand_design_parked",),
        tests=("tests/test_spec_gate.py::BrandDesignParkedTest.test_a_brand_or_design_plan_is_parked_with_the_ruling",),
        false_positive_tests=("tests/test_spec_gate.py::BrandDesignParkedTest.test_ordinary_work_and_a_lifted_ruling_pass",),
        repair="None: only the owner lifts the ruling; the remedy tells the Brain to retire the idea.",
    ),
    Rule(
        id="RULE-031",
        owner='planning',
        action='block',
        repair='None: the idea must wait for the work it depends on.',
        false_positive_tests=(
            'tests/test_brain_delegation.py::GoalRatificationBatchTest.test_dependency_delivered_reads_workflow_state_not_payload',),
        title="An idea waits for its declared dependency",
        rule=("An idea with a `Dependencies: <id>` line is not planned until that Idea or Build "
              "merges; prose such as 'plan only after X' is not read."),
        learned="2026-11-02 backlog hygiene: ordering written as prose was ignored, and ideas were planned too early.",
        stage="planning",
        status="enforced",
        enforced_by=("agentos/brain_delegation.py:unmet_dependencies",),
        tests=("tests/test_brain_delegation.py::ExactScopeGrantTest.test_plan_grant_refuses_unmet_dependency_and_foreign_repository",
               "tests/test_brain_delegation.py::GoalRatificationBatchTest.test_dependency_delivered_reads_workflow_state_not_payload"),
    ),
    Rule(
        id="RULE-032",
        owner='planning',
        action='block',
        repair='None: retiring an idea without evidence could drop live work.',
        false_positive_tests=(
            'tests/test_queue_groom.py::QueueGroomTest.test_groom_retires_own_merged_family_once_with_mission_evidence',),
        title="Grooming retires an idea only with evidence bound to it",
        rule=("The queue groomer proposes retiring an idea only when a merged Build of its own family "
              "or a commit naming its id shows it is done; a matching path or symbol alone defers."),
        learned="2026-11-03 02:23Z: the groomer proposed retirements on path evidence alone and repeated single-idea cards (d4bc3324).",
        stage="planning",
        status="enforced",
        enforced_by=("agentos/queue_groom.py:OriginMainProbe._idea_bound_commit",),
        tests=("tests/test_queue_groom.py::QueueGroomTest.test_groom_retires_own_merged_family_once_with_mission_evidence",
               "tests/test_queue_groom.py::QueueGroomTest.test_merge_evidence_cannot_cross_repository_roots"),
    ),
    Rule(
        id="RULE-033",
        owner='delivery',
        action='block',
        repair='None: an unreadable deploy-job environment cannot be guessed safely.',
        false_positive_tests=(
            'tests/test_fastlane_tool.py::SingleProofLandingTest.test_landing_gate_takes_the_deploy_job_environment_not_the_callers_shell',),
        title="Landing checks run in the deploy job's environment",
        rule=("The landing gate and the pre-landing proofs take their environment from the deploy job, "
              "never the caller's shell, and refuse to land when that environment cannot be read."),
        learned="2026-10-09 fail-early rule A: changes passed in an operator's shell and failed in the deploy job.",
        stage="landing",
        status="enforced",
        enforced_by=("tools/fastlane.py:_impacted_lane_gate", "tools/operator.py:run_prelanding"),
        tests=("tests/test_fastlane_tool.py::SingleProofLandingTest.test_landing_gate_takes_the_deploy_job_environment_not_the_callers_shell",
               "tests/test_fastlane_tool.py::SingleProofLandingTest.test_unreadable_deploy_job_environment_refuses_the_landing",
               "tests/test_operator_tool.py::RunPrelandingTest.test_prelanding_gets_the_deploy_job_environment",
               "tests/test_operator_tool.py::RunPrelandingTest.test_unreadable_deploy_job_environment_refuses_prelanding"),
    ),
    Rule(
        id="RULE-034",
        owner='Brian',
        action='act',
        title="A small hotspot growth needs no ledger entry",
        rule="A hotspot file may grow by up to 50 lines per change without a ledger authorization while its complexity stays within its ceilings.",
        learned="2026-09-24 owner ruling (#1104): ledger entries for a few added lines were blocking ordinary fixes.",
        stage="landing",
        status="enforced",
        enforced_by=("tools/slopcheck.py:loc_growth_allowed",),
        tests=("tests/test_structure_ratchet.py::MechanismTest.test_small_loc_growth_passes_while_complexity_holds",
               "tests/test_structure_ratchet.py::MechanismTest.test_loc_growth_beyond_allowance_fails"),
    ),
    Rule(
        id="RULE-035",
        owner='architecture',
        action='act',
        title="A hermetic test module that gains a host marker is deferred",
        rule=("A module listed as hermetic is added to contained verification only while it is free of the "
              "marker families that show it touches the state root, real processes, or the network. A listed "
              "module that gains one is deferred to the gate; no Build fails for it."),
        learned=("2026-11-03 11:12Z: a test patched a service subprocess call and turned main red on the marker "
                 "scan (ff79f86c). 2026-11-11: as a pinned test the scan failed 22 merge gates in five days, so "
                 "it moved to where the list is used."),
        stage="verification",
        status="enforced",
        enforced_by=("agentos/test_impact.py:_marker_hits_at",),
        tests=("tests/test_test_impact.py::ChangedSymbolTestImpactTest.test_listed_module_that_gains_a_marker_is_deferred_not_failed",
               "tests/test_test_impact.py::ChangedSymbolTestImpactTest.test_marker_scan_reads_the_candidate_not_the_working_tree"),
    ),
    Rule(
        id="RULE-036",
        owner='attention',
        action='page',
        codes=('stalled_build', 'failed_planning_job', 'low_disk'),
        title="Stalls and failures page the owner",
        rule=("The infrastructure watchdog pages the owner for a stalled Build, a failed planning job, "
              "low disk and the other registered monitors, and a stopped monitor turns red."),
        learned="2026-10-29: a drain stall went unseen for 39 minutes.",
        stage="notification",
        status="enforced",
        enforced_by=("agentos/monitor_registry.py:WATCHDOG_MONITORS", "agentos/monitor_registry.py:MONITORS"),
        tests=("tests/test_monitor_registry.py::InventoryTest.test_every_watchdog_finding_is_registered",
               "tests/test_monitor_registry.py::AuditTest.test_a_stopped_monitor_loses_its_run_proof_and_turns_red"),
    ),
    Rule(
        id="RULE-037",
        owner='verification',
        action='block',
        repair="None: a new capture needs the simulator, which runs only on the operator's Mac.",
        codes=('ios_proof_pins', 'provenance_bound'),
        false_positive_tests=(
            'tests/test_verification_preflight.py::ProofDigestHazardTest.test_disjoint_paths_are_clean',),
        title="A proof-pinned iOS source needs a new capture",
        rule="A plan that may change an iOS source pinned by the simulator proof is blocked at readiness, and again at approval, and told to recapture the proof.",
        learned="2026-08-03: changes to pinned iOS sources reached the gate and failed there (06792d2a).",
        stage="readiness",
        status="enforced",
        enforced_by=("agentos/spec_gate.py:_ios_pins",
                     "agentos/verification_preflight.py:_check_proof_digest_hazards"),
        tests=("tests/test_spec_gate.py::SharedStaticFactsParityTest.test_ios_pins_agree_with_preflight",
               "tests/test_verification_preflight.py::ProofDigestHazardTest.test_writable_pinned_source_is_blocking_and_names_the_remedy"),
    ),
    Rule(
        id="RULE-038",
        owner='architecture',
        action='repair',
        repair="Adds the settings-page test command to plans covering agentos/policy.py without widening writable paths.",
        codes=('settings_page',),
        false_positive_tests=(
            "tests/test_spec_gate.py::SettingsPageClosureTest.test_plan_already_running_settings_gains_no_duplicate",
            "tests/test_spec_gate.py::SettingsPageClosureTest.test_unrelated_scope_gains_no_settings_command",
            "tests/test_spec_gate.py::SettingsPageClosureTest.test_tree_without_settings_test_gains_no_settings_command"),
        earliest='readiness',
        title="Every policy category shows on the settings page",
        rule="Every policy registry category appears on the settings page, and every field the page renders exists in the policy projection.",
        learned="2026-07-25: a new policy key left the settings page and its fixture behind, and two guards went red after merge.",
        stage="readiness",
        status="enforced",
        enforced_by=("agentos/spec_gate.py:_close_planning_requirements",
                     "tests/test_settings_page.py:SettingsPageTest.test_every_registry_category_appears_in_html"),
        tests=("tests/test_spec_gate.py::SettingsPageClosureTest.test_policy_scope_gains_exactly_one_settings_command_without_widening",
               "tests/test_settings_page.py::SettingsPageTest.test_every_registry_category_appears_in_html",
               "tests/test_settings_page.py::SettingsPageTest.test_render_fields_exist_in_policy_projection"),
    ),
    Rule(
        id="RULE-039",
        owner='Brian',
        action='block',
        title="Claude turns never drop below Opus 5",
        rule="Claude planning and review turns request Opus 5.5, and a model downgrade goes to Opus 5, never Opus 4.8.",
        learned="2026-07-30 owner ruling: the model floor is Opus 5 everywhere Claude picks a model.",
        stage="review",
        status="partial",
        enforced_by=("agentos/oracle/transport.py:CLAUDE_ORACLE_MODEL",),
        tests=("tests/test_engine_mixer.py::ReviewModelFloorTest.test_claude_review_turn_requests_opus_five_five",),
        gap="The default model is pinned; no check refuses a fallback below Opus 5 elsewhere, such as a third-party model catalog.",
    ),
    Rule(
        id="RULE-040",
        owner='Brian',
        action='act',
        title="Claude engines use the subscription login",
        rule="A Claude engine run gets only its staged subscription token, never ANTHROPIC_API_KEY or another core credential.",
        learned="2026-07-25 owner ruling: Claude work runs on the subscription CLI login, never API billing.",
        stage="launch",
        status="partial",
        enforced_by=("agentos/runner/engine_credentials.py:ENGINE_SECRETS",),
        tests=("tests/test_engine_credentials.py::StageTest.test_writes_only_this_engines_secret_owner_only",
               "tests/test_engine_credentials.py::EntrypointStepTest.test_child_environment_holds_no_secret_and_argv_passes_through"),
        gap="Fly workers stage only the subscription token; no check covers engine runs on other hosts.",
    ),
    Rule(
        id="RULE-041",
        owner='architecture',
        action='warn',
        title="A stopgap lands with its sunset",
        rule=("A compatibility shim, rollback flag, retained old name, or other stopgap lands with a "
              "sunset entry that names the condition for removing it."),
        learned="2026-08-03 owner adopted the AGENTS.md principles: a 'delete after X' comment is a defect.",
        stage="review",
        status="partial",
        enforced_by=("agentos/sunsets.py:SUNSETS", "agentos/architecture_contract.py:evaluate_sunset"),
        gap="Sunset entries are projected, but nothing requires one when a stopgap is added; review must notice it.",
    ),
    Rule(
        id="RULE-042",
        title="A failed merge attempt does not hold a project",
        rule=("A merge attempt that was issued but never reached the merge call settles on its own once "
              "its lease is long expired and a read of main shows the merge was not performed."),
        learned="2026-11-03: an errored merge attempt silently held a project's later merges (delivery_repository_held).",
        owner="delivery",
        stage="landing",
        status="enforced",
        action="act",
        enforced_by=("agentos/storage/delivery_main_recovery.py:observe_quiet_main",
                     "agentos/storage/delivery_main_recovery.py:require_unperformed"),
        proofs=("tools/postgres_delivery_settlement_proof.py",),
    ),
    Rule(
        id="RULE-043",
        title="Never merge main into a work branch",
        rule=("The landing tool refuses a commit set that merges main into the work branch, because the "
              "structure ratchet reads the first parent; rebase, or let the tool compose onto main."),
        learned="2026-09-01: after a merge from main, main's own ceiling raises read as unauthorized growth.",
        owner="delivery",
        stage="landing",
        status="enforced",
        action="block",
        enforced_by=("tools/fastlane.py:_merges_of_main", "tools/fastlane.py:_confirmed_commits"),
        codes=("merge main into the work branch",),
        tests=("tests/test_fastlane_tool.py::LandCleanConfirmationTest.test_refuses_a_set_that_merges_main_into_the_work_branch",),
        false_positive_tests=("tests/test_fastlane_tool.py::LandCleanConfirmationTest.test_a_merge_of_a_side_branch_is_not_a_merge_of_main",),
        repair="None: rewriting a branch's history is the author's call; the refusal names the commit.",
    ),
    Rule(
        id="RULE-044",
        title="Proof-manifest changes merge with a merge commit",
        rule=("A pull request that changes a commit-bound proof manifest merges with a merge commit, "
              "never a squash, so the recorded source commit stays an ancestor."),
        learned="2026-08-02: a squash merge cut the iOS proof manifest's ancestry (recovered in cefe8b3).",
        owner="delivery",
        stage="landing",
        status="partial",
        action="block",
        enforced_by=("tools/fastlane.py:_landpr_locked",),
        tests=("tests/test_fastlane_tool.py::LandingLockVerbTest.test_landpr_merges_with_a_merge_commit",),
        gap=("The operator's landpr merges with a merge commit, and proof recaptures land that way; mission "
             "delivery always squash-merges (agentos/runner/deliver.py), so a Build must not edit a manifest."),
    ),
    Rule(
        id="RULE-045",
        owner='operator',
        action='block',
        title="A progress claim cites a fresh change",
        rule=("A report that background work is progressing cites a fresh positive change, such as grown "
              "output or an advanced phase, never process existence or silence."),
        learned="2026-09-01: a stalled job was reported as progressing because its process still existed.",
        stage="operator",
        status="memory",
        gap=("Not coded: it governs the operator's own reports, which no Agent OS code reads; the operator's "
             "watch scripts live outside the repository."),
    ),
)


def _one_line(rule: Rule, name: str, value: str, *, required: bool = True) -> None:
    if (required and not value.strip()) or "\n" in value:
        raise RuleError(f"{rule.id}: {name} must be one non-empty line")


def _resolve_proof(rule: Rule, proof: str) -> None:
    if not _PROOF.fullmatch(proof) or not (REPO_ROOT / proof).is_file():
        raise RuleError(f"{rule.id}: proof does not exist: {proof}")


def _verify_rule(rule: Rule) -> None:
    if not isinstance(rule, Rule):
        raise RuleError(f"registry entry is not a Rule: {rule!r}")
    for name in ("title", "rule", "learned"):
        _one_line(rule, name, getattr(rule, name))
    for name in ("repair", "gap"):
        _one_line(rule, name, getattr(rule, name), required=False)
    if not rule.rule.endswith("."):
        raise RuleError(f"{rule.id}: rule must end in '.'")
    dated = _DATED.match(rule.learned)
    if not dated:
        raise RuleError(f"{rule.id}: learned must start with an ISO date")
    for text in (dated.group(1), rule.review_by):
        try:
            _datetime.date.fromisoformat(text)
        except ValueError:
            raise RuleError(f"{rule.id}: {text!r} is not a date") from None
    if rule.stage not in STAGES:
        raise RuleError(f"{rule.id}: stage {rule.stage!r} is not one of {STAGES}")
    if rule.status not in STATUSES:
        raise RuleError(f"{rule.id}: status {rule.status!r} is not one of {STATUSES}")
    if rule.status in ("memory", "retired"):
        if rule.enforced_by or rule.tests or rule.proofs:
            raise RuleError(f"{rule.id}: a {rule.status} rule names no enforcing code; mark it partial or enforced")
    elif not rule.enforced_by:
        raise RuleError(f"{rule.id}: an {rule.status} rule names the code that enforces it")
    if rule.status == "enforced":
        if rule.gap:
            raise RuleError(f"{rule.id}: an enforced rule has no gap; mark it partial")
        if not (rule.tests or rule.proofs):
            raise RuleError(f"{rule.id}: an enforced rule names a test or proof that fails without it")
    elif not rule.gap:
        raise RuleError(f"{rule.id}: a {rule.status} rule says what still relies on memory, or why it retired")
    for component in rule.enforced_by:
        invariants._resolve_component(rule, component)
    for reference in rule.tests:
        invariants._resolve_test(rule, reference)
    for proof in rule.proofs:
        _resolve_proof(rule, proof)
    _verify_shape(rule)


def _verify_shape(rule: Rule) -> None:
    """Owner, action, earliest stage, codes, false-positive tests, and policy keys."""
    if rule.owner not in OWNERS:
        raise RuleError(f"{rule.id}: owner {rule.owner!r} is not one of {OWNERS}")
    if rule.action not in ACTIONS:
        raise RuleError(f"{rule.id}: action {rule.action!r} is not one of {ACTIONS}")
    earliest = rule.earliest or rule.stage
    if earliest not in STAGES or STAGES.index(earliest) > STAGES.index(rule.stage):
        raise RuleError(f"{rule.id}: earliest stage {earliest!r} must be no later than {rule.stage!r}")
    if rule.action == "repair" and (not rule.repair or rule.repair.startswith("None:")):
        raise RuleError(f"{rule.id}: a repair rule says what it repairs")
    if rule.action != "repair" and rule.repair and not rule.repair.startswith("None:"):
        raise RuleError(f"{rule.id}: only a repair rule describes a repair; another may say 'None: <why>'")
    runtime = [component for component in rule.enforced_by if not component.startswith("tests/")]
    if rule.codes:
        if rule.status not in ("enforced", "partial") or not runtime:
            raise RuleError(f"{rule.id}: only a rule enforced by runtime code records codes")
        literals = [literal for component in runtime
                    for literal in invariants._string_literals(invariants._resolve_component(rule, component))]
        for code in rule.codes:
            if not any(code in literal for literal in literals):
                raise RuleError(f"{rule.id}: code {code!r} does not appear in its enforcing code")
    if (rule.status == "enforced" and rule.action in ("block", "repair", "warn") and runtime
            and not rule.false_positive_tests):
        raise RuleError(f"{rule.id}: a rule that can stop or change work names a test that correct work passes")
    for reference in rule.false_positive_tests:
        invariants._resolve_test(rule, reference)
    unknown = sorted(set(rule.policy) - _policy_keys())
    if unknown:
        raise RuleError(f"{rule.id}: policy keys {unknown} are not registered in agentos/policy.py")


@lru_cache(maxsize=None)
def _policy_keys() -> frozenset[str]:
    """Keys registered with ``_p(...)`` in agentos/policy.py, read structurally."""
    tree = invariants._parse(REPO_ROOT / "agentos" / "policy.py")
    return frozenset(node.args[0].value for node in ast.walk(tree)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                     and node.func.id == "_p" and node.args
                     and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str))


def _check_names(path: str) -> frozenset[str]:
    """Check names and finding codes an existing inventory can record."""
    names = set()
    for node in ast.walk(invariants._parse(REPO_ROOT / path)):
        if isinstance(node, ast.Call):
            func = node.func.id if isinstance(node.func, ast.Name) else ""
            if (func in ("_check", "_watchdog_monitor") and node.args
                    and isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str)):
                names.add(node.args[0].value)
            for keyword in node.keywords:
                if (keyword.arg in ("code", "id") and isinstance(keyword.value, ast.Constant)
                        and isinstance(keyword.value.value, str)):
                    names.add(keyword.value.value)
        elif isinstance(node, ast.Dict):
            for key, value in zip(node.keys, node.values):
                if (isinstance(key, ast.Constant) and key.value in ("check", "code")
                        and isinstance(value, ast.Constant) and isinstance(value.value, str)):
                    names.add(value.value)
    return frozenset(names)


def verify_registry(registry: Sequence[Rule] | None = None) -> None:
    """Resolve every claim in the registry against the source tree.

    Raises ``RuleError`` (or the ``InvariantError`` of a reused resolver) naming
    the entry that does not hold. Ids run RULE-001 upward without gaps.
    """
    entries = list(RULES if registry is None else registry)
    if not entries:
        raise RuleError("the registry is empty")
    ids = [entry.id for entry in entries]
    expected = [f"RULE-{number:03d}" for number in range(1, len(entries) + 1)]
    if ids != expected:
        raise RuleError(f"ids must be {expected[0]}..{expected[-1]} in order, got {ids}")
    for entry in entries:
        _verify_rule(entry)


def backlog(registry: Sequence[Rule] | None = None) -> tuple[Rule, ...]:
    """Rules that still rely on memory in whole or in part, earliest stage first."""
    entries = RULES if registry is None else registry
    return tuple(sorted((rule for rule in entries if rule.status in ("partial", "memory")),
                        key=lambda rule: (STAGES.index(rule.stage), rule.id)))


def late(registry: Sequence[Rule] | None = None) -> tuple[Rule, ...]:
    """Rules that run later than they could: each stage later costs more work."""
    entries = RULES if registry is None else registry
    return tuple(rule for rule in entries if rule.status != "retired"
                 and rule.earliest and rule.earliest != rule.stage)


def repair_candidates(registry: Sequence[Rule] | None = None) -> tuple[Rule, ...]:
    """Blocking rules that neither repair nor say why they cannot."""
    entries = RULES if registry is None else registry
    return tuple(rule for rule in entries if rule.action == "block" and not rule.repair
                 and rule.status != "retired")


def uncounted(registry: Sequence[Rule] | None = None) -> tuple[Rule, ...]:
    """Code-enforced rules that record no code, so their firings cannot be counted."""
    entries = RULES if registry is None else registry
    return tuple(rule for rule in entries if rule.status in ("enforced", "partial") and not rule.codes)


def unlinked_checks(registry: Sequence[Rule] | None = None) -> dict[str, tuple[str, ...]]:
    """Existing check names and finding codes that no rule lists among its codes."""
    entries = RULES if registry is None else registry
    linked = {code for rule in entries for code in rule.codes}
    return {path: tuple(sorted(_check_names(path) - linked)) for path in CHECK_SOURCES}


def overdue(today: _datetime.date, registry: Sequence[Rule] | None = None) -> tuple[Rule, ...]:
    """Rules past their review date: a reminder, never a release gate."""
    entries = RULES if registry is None else registry
    return tuple(rule for rule in entries if _datetime.date.fromisoformat(rule.review_by) < today)


DOC_HEADER = """# Agent OS learned rules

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
"""


def _refs(references: Sequence[str]) -> str:
    return ", ".join(f"`{reference}`" for reference in references)


def render_document(registry: Sequence[Rule] | None = None) -> str:
    entries = list(RULES if registry is None else registry)
    lines = [DOC_HEADER, "## Summary", "",
             "| Status | Rules |", "| --- | --- |"]
    for status in STATUSES:
        lines.append(f"| {status} | {sum(1 for rule in entries if rule.status == status)} |")
    lines += ["", "| Action when it fires | Rules |", "| --- | --- |"]
    for action in ACTIONS:
        lines.append(f"| {action} | {sum(1 for rule in entries if rule.action == action)} |")
    lines += ["", "## Backlog: rules that still rely on memory", ""]
    for rule in backlog(entries):
        lines.append(f"- **{rule.id}** ({rule.stage}, {rule.status}): {rule.title}. {rule.gap}")
    lines += ["", "## Caught later than they could be", "",
              "Each stage later costs more work: readiness costs seconds, the merge gate a full build.", ""]
    for rule in late(entries):
        lines.append(f"- **{rule.id}** runs at {rule.stage}, could run at {rule.earliest}: {rule.title}.")
    lines += ["", "## Blocks with no repair", "",
              "A rule that can fix the plan itself should, and say what it did.", ""]
    for rule in repair_candidates(entries):
        lines.append(f"- **{rule.id}** ({rule.stage}): {rule.title}.")
    lines += ["", "## Rules the counter cannot see", "",
              "These record no stable code, so `tools/rule_firings.py` cannot count how often they fire.", ""]
    for rule in uncounted(entries):
        lines.append(f"- **{rule.id}** ({rule.stage}): {rule.title}.")
    lines += ["", "## Existing checks no rule explains", "",
              "Check names and finding codes these inventories can record that no rule lists.", ""]
    for path, names in unlinked_checks(entries).items():
        lines.append(f"- `{path}` ({len(names)}): {', '.join(f'`{name}`' for name in names) or 'none'}")
    for rule in entries:
        lines += ["", f"## {rule.id} — {rule.title}", "",
                  f"- **Rule:** {rule.rule}",
                  f"- **Learned:** {rule.learned}",
                  f"- **Owner:** {rule.owner}",
                  f"- **Stage:** {rule.stage}"
                  + (f" (could run at {rule.earliest})" if rule.earliest and rule.earliest != rule.stage else ""),
                  f"- **Status:** {rule.status}",
                  f"- **When it fires:** {rule.action}"]
        if rule.enforced_by:
            lines.append(f"- **Enforced by:** {_refs(rule.enforced_by)}")
        if rule.codes:
            lines.append(f"- **Records:** {_refs(rule.codes)}")
        if rule.policy:
            lines.append(f"- **Switched by policy:** {_refs(rule.policy)}")
        if rule.tests or rule.proofs:
            lines.append(f"- **Fails without it:** {_refs(rule.tests + rule.proofs)}")
        if rule.false_positive_tests:
            lines.append(f"- **Correct work passes:** {_refs(rule.false_positive_tests)}")
        if rule.repair:
            lines.append(f"- **Repair:** {rule.repair}")
        if rule.gap:
            lines.append(f"- **Gap:** {rule.gap}")
        lines.append(f"- **Review by:** {rule.review_by}")
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """``--write-doc`` renders docs/RULES.md; ``--check`` verifies the registry and
    the doc; no flag prints the backlog and any rule past its review date."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args == ["--help"]:
        print("usage: python3 -m agentos.rule_registry [--write-doc | --check]")
        return 0
    if args == ["--write-doc"]:
        verify_registry()
        DOC_PATH.write_text(render_document(), encoding="utf-8")
        return 0
    if args == ["--check"]:
        verify_registry()
        if DOC_PATH.read_text(encoding="utf-8") != render_document():
            print("docs/RULES.md is stale: python3 -m agentos.rule_registry --write-doc")
            return 1
        return 0
    if args:
        print("usage: python3 -m agentos.rule_registry [--write-doc | --check]")
        return 0 if args == ["--help"] else 64
    for rule in backlog():
        print(f"{rule.id} {rule.status:<7} {rule.stage:<12} {rule.title}")
    for rule in overdue(_datetime.date.today()):
        print(f"{rule.id} review overdue since {rule.review_by}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
