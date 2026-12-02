"""The closed registry of Agent OS's ten non-regression invariants.

Standard library only, and deliberately free of any `agentos.service` import:
this module is a description of what the system already enforces, never a new
enforcement path. `verify_registry` resolves every claim in it against the real
source tree, so a registry entry that names a file, symbol, stable code, or
test that does not exist fails the invariant check. Focused release proof
is selected independently of mission review policy (`agentos/deploy.py:GATE`).

`docs/INVARIANTS.md` is rendered from this registry by `render_document`, and
`tests/test_invariants.py` holds the doc to it in both directions.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from functools import lru_cache
import importlib
from pathlib import Path
import re
import sys
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
DOC_PATH = REPO_ROOT / "docs" / "INVARIANTS.md"

COUNT = 10

_TEST_REF = re.compile(r"(tests/[\w/]+\.py)::(\w+)\.(test_\w+)")
_COMPONENT = re.compile(r"([\w./-]+\.py):([\w.]+)")


class InvariantError(AssertionError):
    """An entry in the registry (or in the doc) does not resolve."""


@dataclass(frozen=True)
class Invariant:
    """One non-regression invariant and everything needed to check it holds.

    `codes` are the stable tokens the enforcement path spells out verbatim: an
    error code where a violation raises, and the recorded effect token where
    the invariant is structural and nothing raises (INV-007). Every code is
    verified to appear literally in one of `components`, so renaming a code
    without updating the registry fails the suite.
    """

    id: str
    title: str
    statement: str
    codes: tuple[str, ...]
    components: tuple[str, ...]
    positive_tests: tuple[str, ...]
    negative_tests: tuple[str, ...]
    limitation: str = ""


INVARIANTS: tuple[Invariant, ...] = (
    Invariant(
        id="INV-001",
        title="One complete mission digest binds approval",
        statement=(
            "Approval binds a single content digest over the complete canonical "
            "Mission, so changing anything consequential invalidates the approval."
        ),
        codes=("approval.digest_mismatch",),
        components=(
            "agentos/mission.py:mission_digest",
            "agentos/mission.py:check_approval",
            "agentos/mission.py:validate_mission_payload",
        ),
        positive_tests=(
            "tests/test_invariants.py::ApprovalBindingTest.test_matching_digest_and_base_commit_is_accepted",
            "tests/test_service_loop.py::ServiceLoopTest.test_full_loop_reaches_delivery_gate",
        ),
        negative_tests=(
            "tests/test_invariants.py::ApprovalBindingTest.test_digest_mismatch_is_refused",
            "tests/test_service_loop.py::ServiceLoopTest.test_wrong_digest_refused",
        ),
    ),
    Invariant(
        id="INV-002",
        title="Exact base commit binding",
        statement=(
            "An approval is valid only against the exact base commit recorded in "
            "the mission's repository block."
        ),
        codes=("approval.base_commit_mismatch",),
        components=("agentos/mission.py:check_approval",),
        positive_tests=(
            "tests/test_invariants.py::ApprovalBindingTest.test_matching_digest_and_base_commit_is_accepted",
        ),
        negative_tests=(
            "tests/test_invariants.py::ApprovalBindingTest.test_base_commit_mismatch_is_refused",
        ),
    ),
    Invariant(
        id="INV-003",
        title="Observed facts over model narration",
        statement=(
            "Verification is a harness-executed observation carried to the "
            "reviewer as recorded fact, and a model's unsupported narration is "
            "never accepted in its place."
        ),
        codes=(
            "oracle.review_incomplete_no_blockers",
            "oracle.checkpoint_incomplete_no_concerns",
            "vacuous_command",
            "binary_not_found",
        ),
        components=(
            "agentos/runner/verify.py:VerificationObservation",
            "agentos/overseer.py:_format_verification_results",
            "agentos/overseer.py:_parse_review_verdict",
            "agentos/overseer.py:checkpoint_review",
            "agentos/overseer.py:gate",
            "agentos/verification_preflight.py:_check_command",
            "agentos/verification_preflight.py:_check_script",
            "agentos/verification_preflight.py:_resolve_head",
            "agentos/verification_preflight.py:preflight_verification",
        ),
        positive_tests=(
            "tests/test_verification_preflight.py::PreflightUnitTest.test_present_binaries_are_clean",
            "tests/test_service_loop.py::ServiceLoopTest.test_full_loop_reaches_delivery_gate",
        ),
        negative_tests=(
            "tests/test_verification_preflight.py::PreflightUnitTest.test_echo_and_true_are_vacuous",
            "tests/test_verification_preflight.py::PreflightUnitTest.test_missing_binary_is_blocking_and_names_it",
        ),
        limitation=(
            "Fast-lane missions outside workflow.guarded_paths run no mission "
            "verification; the continuous-deploy candidate gate is their test "
            "checkpoint."
        ),
    ),
    Invariant(
        id="INV-004",
        title="External bounds and containment",
        statement=(
            "Writable paths are hard violations; observed size at or below each "
            "approved ceiling is normal, sub-2x overage is advisory, and reaching "
            "exactly 2x either ceiling is a hard violation."
        ),
        codes=(
            "writable_paths.violation",
            "envelope.",
            "normal",
            "advisory",
            "hard",
        ),
        components=(
            "agentos/overseer.py:path_allowed",
            "agentos/overseer.py:assess_envelope",
            "agentos/overseer.py:check_live",
            "agentos/runner/sandbox.py:build_profile",
        ),
        positive_tests=(
            "tests/test_invariants.py::LiveBoundsTest.test_work_inside_all_bounds_is_ok",
            "tests/test_invariants.py::PathAllowedTest.test_paths_inside_writable_prefixes_are_allowed",
        ),
        negative_tests=(
            "tests/test_invariants.py::LiveBoundsTest.test_file_outside_writable_paths_is_a_hard_violation",
            "tests/test_invariants.py::LiveBoundsTest.test_normal_advisory_and_exact_twice_hard_boundary",
            "tests/test_service_loop.py::ServiceLoopTest.test_writable_path_violation_stops_run",
        ),
        limitation=(
            "Writable-path containment is a harness check of observed Git changes "
            "and violations are detected post-hoc; it is not a kernel capability. "
            "The execution sandbox supplies additional process policy, but "
            "verification commands are not claimed to be sandboxed."
        ),
    ),
    Invariant(
        id="INV-005",
        title="Independence-first recorded review",
        statement=(
            "Delivery requires a recorded approving binding review selected "
            "independence-first, with review-ineligible engines excluded. "
            "A success criterion the binding review does not confirm verbatim "
            "blocks delivery as criterion_unverified.N after one criteria "
            "confirmation pass, and the spec gate refuses a spec whose "
            "criteria, outcome, scope, or writable paths name a test module "
            "that no verification command or required pre-landing host "
            "proof runs (criteria_test_coverage; off a Mac, Mac-pinned "
            "modules go to the host proof the merge gate's Mac run proves), or "
            "that adds or changes a command-line entry point no verification "
            "command runs once on synthetic input (cli_smoke_coverage)."
        ),
        codes=(
            "engine_mix.review_ineligible",
            "engine_mix.review_matches_execution",
            "overseer.review_transport_unavailable",
            "criterion_unverified",
            "criteria_test_coverage",
            "cli_smoke_coverage",
            "shadow",
        ),
        components=(
            "agentos/mission.py:REVIEW_INELIGIBLE_ENGINES",
            "agentos/mission.py:check_engine_mix_request",
            "agentos/overseer.py:gate",
            "agentos/overseer.py:GateVerdict",
            "agentos/overseer.py:_unverified_criteria_blockers",
            "agentos/spec_gate.py:_criteria_test_coverage",
            "agentos/spec_gate.py:_cli_smoke_coverage",
            "agentos/bundles.py:is_binding_review",
        ),
        positive_tests=(
            "tests/test_service_loop.py::ServiceLoopTest.test_full_loop_reaches_delivery_gate",
            "tests/test_service_loop.py::ServiceLoopTest.test_primary_reviewer_error_falls_back_to_secondary",
            "tests/test_service_loop.py::ServiceLoopTest.test_run_engine_reviews_only_as_last_resort",
            "tests/test_review_verdict.py::UnverifiedCriteriaBlockTest.test_every_criterion_confirmed_first_time_is_approved_in_one_turn",
            "tests/test_spec_gate.py::CriteriaTestCoverageTest.test_module_run_by_name_path_or_discovery_passes",
        ),
        negative_tests=(
            "tests/test_service_loop.py::ServiceLoopTest.test_every_reviewer_error_blocks_delivery",
            "tests/test_service_loop.py::ServiceLoopTest.test_overseer_block_prevents_delivery",
            "tests/test_shadow_retired.py::NoLiveShadowMachineryTest.test_bundles_is_binding_review_no_longer_calls_is_shadow_review",
            "tests/test_review_verdict.py::UnverifiedCriteriaBlockTest.test_unconfirmed_criteria_get_one_confirmation_pass_then_block",
            "tests/test_spec_gate.py::CriteriaTestCoverageTest.test_criterion_naming_an_unrun_module_blocks_with_the_exact_remedy",
        ),
        limitation=(
            "Independence is first preference, not an absolute cross-provider "
            "guarantee: after independent transports fail, the recorded policy "
            "permits a same-vendor last resort. The shadow reviewer's live "
            "audition/creation machinery is retired: already-recorded shadow=true "
            "Review nodes are still excluded from binding selection, but no new "
            "one can ever be created. Applies to the guarded lane; "
            "workflow.mode=fast outside workflow.guarded_paths delivers without "
            "a binding review."
        ),
    ),
    Invariant(
        id="INV-006",
        title="Exact reviewed head at delivery",
        statement=(
            "Merge and push are bound to the exact commit that was reviewed. The "
            "only permitted descendant is a grant-authorized, mechanically merged "
            "candidate with an equivalent reviewed contribution, green canonical "
            "verification, exact remote head/base leases, and at most two recorded "
            "redelivery attempts."
        ),
        codes=(
            "merge.head_changed",
            "manifest.review_binding_mismatch",
            "manifest.candidate_changed",
        ),
        components=(
            "agentos/runner/deliver.py:GitHubDraftRemote.merge_exact_head",
            "agentos/runner/deliver.py:GitHubDraftRemote.push_delivery_head",
            "agentos/runner/deliver.py:GitHubDraftRemote.merge_origin_main",
            "agentos/runner/deliver.py:GitHubDraftRemote.push_mechanical_descendant",
            "agentos/runner/worktrees.py:WorktreeManager.mechanical_redelivery",
            "agentos/service.py:MissionService._mechanical_redelivery",
            "agentos/service.py:MissionService._artifacts_match_review",
            "agentos/manifest.py:compare_observation",
        ),
        positive_tests=(
            "tests/test_service_loop.py::ServiceLoopTest.test_full_loop_reaches_delivery_gate",
            "tests/test_mechanical_redelivery.py::MechanicalRedeliveryTest.test_clean_equivalent_redelivery",
        ),
        negative_tests=(
            "tests/test_delivery_binding.py::DeliveryBindingTest.test_head_change_after_review_blocks_delivery",
            "tests/test_artifact_identity.py::InvalidationTests.test_delivery_is_refused_without_a_review_bound_to_this_candidate",
            "tests/test_artifact_identity.py::InvalidationTests.test_delivery_is_refused_when_artifacts_differ_from_the_review",
            "tests/test_mechanical_redelivery.py::MechanicalRedeliveryTest.test_content_delta_is_rolled_back",
        ),
        limitation=(
            "The narrow descendant exception proves contribution equivalence by a "
            "deterministic diff-of-diffs; it never resolves conflicts or accepts a "
            "non-empty delta. Other candidate movement and manifest mismatch remain "
            "blocking. Before verification, an approved delivery.integrate_upstream "
            "flag permits one local conflict-integration Run within the original scope. "
            "Its durable claim precedes spawn, capacity is checked before registration, "
            "and its new head requires fresh verification and review. An uncertain "
            "launch never authorizes a second attempt."
        ),
    ),
    Invariant(
        id="INV-007",
        title="Idempotent receipts",
        statement=(
            "An external effect is recorded once: a receipt already in the graph "
            "suppresses a repeat, and only a genuine re-entry mints a new one."
        ),
        codes=("state_notification", "delivery.merged", "receipt_of"),
        components=(
            "agentos/service.py:MissionService._receipt_for",
            "agentos/service.py:MissionService._transition_token",
            "agentos/service.py:MissionService.merge_delivered",
            "agentos/service.py:MissionService._merge_delivered_locked",
            "agentos/storage/delivery_execution.py:resume",
        ),
        positive_tests=(
            "tests/test_state_notifications.py::StateNotificationTest.test_single_notification_per_terminal_transition",
            "tests/test_state_notifications.py::StateNotificationTest.test_retry_reentry_produces_second_distinct_transition",
        ),
        negative_tests=(
            "tests/test_state_notifications.py::StateNotificationTest.test_repeated_set_same_state_does_not_renotify",
            "tests/test_state_notifications.py::StateNotificationTest.test_no_decision_node_created_by_notification_path",
        ),
        limitation=(
            "Receipts make retries idempotent within the recorded Agent OS "
            "workflow; they do not provide a distributed exactly-once guarantee "
            "if an external effect succeeds but its receipt cannot be persisted."
        ),
    ),
    Invariant(
        id="INV-008",
        title="Append-only authoritative artifacts",
        statement=(
            "The artifact graph has no update or delete path; corrections are "
            "superseding nodes, and the hash chain detects tampering after the fact."
        ),
        codes=("chain_hash_mismatch",),
        components=(
            "agentos/storage/graph.py:GraphStore.put_node",
            "agentos/storage/graph.py:GraphStore.put_edge",
            "agentos/graph.py:Graph.verify_integrity",
            "agentos/graph.py:_NodeChainScan",
            "agentos/graph.py:_chain_hash",
        ),
        positive_tests=(
            "tests/test_graph.py::GraphTest.test_fresh_nodes_are_hash_chained",
            "tests/test_graph.py::GraphTest.test_supersedes_head",
        ),
        negative_tests=(
            "tests/test_graph.py::GraphTest.test_no_update_api_and_tamper_detection",
            "tests/test_graph.py::GraphTest.test_chain_reports_earliest_content_link_and_null_break",
        ),
        limitation=(
            "The application exposes no update or delete API and the hash chain "
            "detects database tampering after the fact; it does not prevent an "
            "attacker with direct state-file access from modifying the graph."
        ),
    ),
    Invariant(
        id="INV-009",
        title="Hard-capped graph taxonomy",
        statement=(
            "Node types, edge types, edge kinds, and worktree allocation states "
            "are closed sets, and an unknown member is refused at write time."
        ),
        codes=(
            "graph.unknown_node_type",
            "graph.unknown_edge_type",
            "graph.unknown_edge_kind",
        ),
        components=(
            "agentos/graph.py:NODE_TYPES",
            "agentos/graph.py:EDGE_TYPES",
            "agentos/graph.py:EDGE_KINDS",
            "agentos/storage/graph.py:GraphStore.put_node",
            "agentos/storage/graph.py:GraphStore.put_edge",
            "agentos/runner/worktrees.py:AllocationStatus",
        ),
        positive_tests=(
            "tests/test_graph.py::GraphTest.test_round_trips_every_node_type",
            "tests/test_graph.py::GraphTest.test_taxonomy_is_capped",
            "tests/test_worktrees.py::WorktreeTest.test_allocate_verify_observe_cleanup",
        ),
        negative_tests=(
            "tests/test_graph.py::GraphTest.test_unknown_types_rejected",
        ),
        limitation=(
            "The cap covers registered graph node types, edge types, edge kinds, "
            "and allocation states; it does not imply that every string-valued "
            "field inside arbitrary artifact payloads is a closed vocabulary."
        ),
    ),
    Invariant(
        id="INV-010",
        title="Fenced single writer lease per workspace",
        statement=(
            "Exactly one writer lease is live per workspace at a time: acquiring "
            "while the recorded holder's heartbeat has not gone stale is refused, "
            "and a caller whose epoch has been fenced by a newer holder is refused."
        ),
        codes=("writer_fence.lease_held", "writer_fence.stale_epoch"),
        components=(
            "agentos/storage/writer_fence.py:LeaseHeldError",
            "agentos/storage/writer_fence.py:StaleEpochError",
            "agentos/storage/writer_fence.py:decide_acquire",
            "agentos/storage/writer_fence.py:check_epoch",
            "agentos/storage/writer_fence.py:decide_heartbeat",
        ),
        positive_tests=(
            "tests/test_writer_fence.py::DecideAcquireTest.test_acquire_succeeds_once_heartbeat_is_older_than_the_timeout_and_fences_the_epoch",
            "tests/test_writer_fence.py::CheckEpochTest.test_current_holder_epoch_returns_normally",
        ),
        negative_tests=(
            "tests/test_writer_fence.py::DecideAcquireTest.test_second_acquire_is_refused_while_holder_heartbeat_is_within_timeout",
            "tests/test_writer_fence.py::DecideHeartbeatTest.test_fenced_holder_heartbeat_fails_and_current_holder_is_unchanged",
            "tests/test_writer_fence.py::CheckEpochTest.test_behind_epoch_raises_stale_epoch_error",
        ),
        limitation=(
            "Proves the lease decision machine alone: acquire, heartbeat, and the "
            "epoch check take a plain row and a timestamp, with no database, "
            "socket, or network. Calling this from an acquisition path, wiring the "
            "epoch check into the commit-order lock and durable write path, and "
            "exposing a fence CLI are later stages; the journal's own append-only "
            "guarantee -- rows are never deleted or rewritten -- is INV-008's domain."
        ),
    ),
)


@dataclass(frozen=True)
class GateComponent:
    """One gate component and what happens when it is missing, times out,
    crashes, or answers nothing (P0-3, 2026-10-12: gate unavailability fails
    closed, everywhere). `components` are `path:symbol` references that
    `tests/test_gate_fail_closed.py` resolves structurally; `codes` are the
    named reasons the unavailable path records; `verdict` is `fail-closed`
    (the action it gates stays blocked) or `advisory` (named as such, never a
    gate by itself)."""

    component: str
    components: tuple[str, ...]
    codes: tuple[str, ...]
    unavailable: str
    verdict: str


GATE_FAIL_CLOSED_INVENTORY: tuple[GateComponent, ...] = (
    GateComponent(
        "Review scorer",
        ("agentos/overseer.py:gate", "agentos/overseer.py:_score_criteria"),
        ("overseer.review_scorer_unavailable", "scorer.invalid_result"),
        "No scorer configured, a scorer call that raises, or an out-of-range "
        "score returns a transport-unavailable verdict; delivery stays blocked. "
        "`review.verdict_mode=model_authored` is the recorded owner override "
        "(2026-08-24) that selects the model-authored gate instead of the scorer.",
        "fail-closed"),
    GateComponent(
        "Independent reviewer engine",
        ("agentos/overseer.py:gate",),
        ("overseer.review_transport_unavailable",
         "overseer.review_failed:all_reviewers_failed"),
        "No reviewer transport, or every transport failing, returns a "
        "transport-unavailable verdict; nothing is approved.",
        "fail-closed"),
    GateComponent(
        "Verification failure classifier",
        ("agentos/failure_cause.py:classify_verification_failure",),
        ("command_failed", "containment_unavailable"),
        "Unknown, mixed, or incomplete evidence classifies as `command_failed`, "
        "which stays on the failed path. `agentos/routing_ledger.py` is engine "
        "routing advice, not a gate.",
        "fail-closed"),
    GateComponent(
        "Overseer drift and inspection",
        ("agentos/overseer.py:check_live", "agentos/overseer.py:_inspection_blocked",
         "agentos/candidate_pipeline.py:CandidatePipeline.verify"),
        ("hard_violation", "inspection_failed"),
        "A hard size or path violation is a mechanical block; a candidate the "
        "gate cannot inspect is an inspection failure routed to "
        "RECOVERY_REQUIRED, never an approval. `scope.writable_path_enforcement` "
        "is an owner policy switch.",
        "fail-closed"),
    GateComponent(
        "Spec gate",
        ("agentos/spec_gate.py:_unobservable", "agentos/spec_gate.py:_baseline_toll",
         "agentos/spec_gate.py:_ios_pins", "agentos/spec_gate.py:_test_lanes"),
        ("unobservable", "not_applicable"),
        "A repository fact file that exists but cannot be read is a blocking "
        "`unobservable` check with a remedy; only an absent file is "
        "`not_applicable`, and its evidence says so (fixed 2026-10-12).",
        "fail-closed"),
    GateComponent(
        "Verification preflight",
        ("agentos/verification_preflight.py:preflight_verification",
         "agentos/verification_preflight.py:check_impact_dossier"),
        ("verification.runtime_unavailable", "impact_dossier_unsupported"),
        "A recorded base check that could not run in containment, or an impact "
        "dossier that cannot be projected, is a blocking finding. "
        "`_check_drift_gate_pins` and `_check_slopcheck_toll` are warnings by "
        "design: overlap does not prove a measure will move.",
        "fail-closed"),
    GateComponent(
        "Verification runner and Fly check cell",
        ("agentos/candidate_pipeline.py:CandidatePipeline._verification_unavailable_outcome",
         "agentos/runner/fly_verify.py:verification_runner",
         "agentos/failure_cause.py:_containment_unavailable"),
        ("verification.check_cell_unavailable", "containment_unavailable"),
        "A check cell that cannot be provisioned, reached, or read routes the "
        "run to RECOVERY_REQUIRED with a named reason (fixed 2026-10-12); a host "
        "without a boundary records `containment_unavailable` and fails.",
        "fail-closed"),
    GateComponent(
        "Merge gate on Fly",
        ("agentos/runner/fly_gate.py:run_fly_gate",),
        ("fly_shard_unavailable", "fly_census_unavailable",
         "fly_running_machine_after_gate"),
        "A lost shard, an unreadable census, or a Machine still running after "
        "the gate is an infrastructure blocker and the aggregate is red. "
        "`allow_local_fallback` is explicit configuration.",
        "fail-closed"),
    GateComponent(
        "Mac gate host",
        ("tools/test_gate.py:_mac_gate_blocked", "tools/mac_gate.py:RemoteMac"),
        ("mac_gate_unavailable",),
        "A Linux host with no Mac gate configuration, or a configured Mac that "
        "cannot be prepared, wedges every macOS-parity module by name and exits "
        "75 so the deploy driver defers (fixed 2026-10-12). A remote group that "
        "fails mid-run is red with no local rerun. Owner ruling 2026-11-17: "
        "`agentos/runner/fly_gate.py:MACOS_RESULTS_ADVISORY` is false; setting "
        "it true records these results under `macos_advisory` instead. A merge "
        "gate for a change that is not Apple-native "
        "(`agentos/proof_stages.py:apple_native`) skips its macOS groups and "
        "records them under `macos_advisory` as `macos_skipped_not_apple_native`; "
        "the release gate and the nightly full gate still run them.",
        "fail-closed"),
    GateComponent(
        "Structure ratchet",
        ("tools/slopcheck.py:load_debt_ledger",
         "tests/test_structure_ratchet.py:check_baselines"),
        ("structure ratchet",),
        "A missing or malformed debt ledger raises; a hotspot or clone measure "
        "missing from the baselines is a named failure in the gate lane.",
        "fail-closed"),
    GateComponent(
        "Limit census",
        ("agentos/limit_inventory.py:lower_mission_ceiling",),
        ("limits.mission_census_baseline_missing", "limits.mission_census_grew"),
        "A missing census baseline or a grown census raises before landing.",
        "fail-closed"),
    GateComponent(
        "Browser proof runner",
        ("agentos/criterion_browser.py:blocking_findings",
         "agentos/criterion_browser.py:observe",
         "tools/release_gate.py:isolated_check"),
        ("criterion.browser_unavailable", "criterion.browser_failed"),
        "A required browser criterion with no recorded, matching, passing check "
        "blocks before review; a browser that cannot start is disclosed as "
        "unavailable. In the release gate an unavailable browser proof is exit "
        "75 with a retryable blocker, never a pass.",
        "fail-closed"),
    GateComponent(
        "Host-inapplicable protected proofs",
        ("tools/release_gate.py:host_inapplicable_checks",),
        ("verification_containment_unavailable_on_host",
         "qualified_native_browser_host_required"),
        "A host without a local verification boundary runs contained-verification "
        "proofs on the configured remote Mac, bound to the candidate, tree and "
        "hostname. Only without a Mac gate configuration do those proofs stay "
        "deferred with their reason under `not_applicable`, never as a pass. "
        "An invalid configuration or an unprepared Mac blocks with "
        "`mac_gate_unavailable`; a red remote proof keeps the gate red. Browser "
        "proofs still stay `not_applicable` on hosts that are not macOS. "
        "Deferred coverage is owed, not proven.",
        "advisory"),
    GateComponent(
        "Deploy gate and protected checks",
        ("agentos/deploy.py:Deployer._gate_verdict", "agentos/deploy.py:Deployer.gate_candidate",
         "agentos/deploy.py:Deployer._fly_gate_fallback",
         "tools/release_gate.py:run_checks", "tools/release_gate.py:RequiredResult"),
        ("fly_gate_unavailable", "required check skipped"),
        "An unreadable or malformed gate verdict is no verdict and the receipt "
        "is not passed; an empty or skipped required check is red; Fly "
        "unavailability raises unless the explicit local-fallback variable is set.",
        "fail-closed"),
    GateComponent(
        "Access broker and merge grant",
        ("agentos/access_broker.py:AccessBroker",
         "agentos/merge_grant.py:MergeGrantAuthority.current",
         "agentos/merge_grant.py:MergeGrantAuthority.covers"),
        ("access.provider_timeout_unresolved", "access.provider_failure",
         "access.expired_renewed"),
        "A provider timeout is recorded unresolved, never committed; an "
        "unreadable grant file is no grant, and a legacy grant without a repos "
        "list covers nothing. An expired grant whose call a restart cut off is "
        "renewed only when the caller supplies a fresh grant and the target is "
        "conclusively absent; the old grant is closed lapsed, and the new grant "
        "journals its own intent and rechecks approval before the provider "
        "call. An inconclusive observation stays unresolved.",
        "fail-closed"),
    GateComponent(
        "Doc-claims checker",
        ("agentos/verification_preflight.py:check_candidate_doc_claims",),
        ("doc_claim_inspection_failed",),
        "Any inability to read the candidate from Git objects is a blocking "
        "finding, not an empty pass.",
        "fail-closed"),
    GateComponent(
        "Session hooks",
        ("tools/hooks/session_guard.py:main",),
        ("session_guard.payload_unreadable",),
        "A PreToolUse payload the guard cannot read exits 2 with the reason "
        "(fixed 2026-10-12); a missing script also exits 2. A non-Bash tool or "
        "an empty command is not applicable. A hook timeout is decided by the "
        "harness, not by the script.",
        "fail-closed"),
)


def _defined_names(body: Sequence[ast.stmt]) -> dict[str, ast.stmt]:
    """Names bound by a module or class body: defs, classes, and assignments."""
    names: dict[str, ast.stmt] = {}
    for node in body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names[target.id] = node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names[node.target.id] = node
    return names


@lru_cache(maxsize=None)
def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _resolve_symbol(path: Path, symbol: str) -> ast.AST | None:
    """Return the node defining `symbol`, or None if it is not defined.

    Resolution is structural, never textual: a dotted `Class.member` walks into
    the class body, and a name that merely occurs somewhere in the file — in a
    string literal, a comment, an attribute access — does not resolve.
    """
    body: Sequence[ast.stmt] = _parse(path).body
    node: ast.AST | None = None
    for part in symbol.split("."):
        node = _defined_names(body).get(part)
        if node is None:
            return None
        body = node.body if isinstance(node, ast.ClassDef) else []
    return node


def _string_literals(node: ast.AST) -> tuple[str, ...]:
    """Every string constant under one resolved enforcement symbol."""
    return tuple(
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    )


def _resolve_component(entry: Invariant, component: str) -> ast.AST:
    match = _COMPONENT.fullmatch(component)
    if not match:
        raise InvariantError(
            f"{entry.id}: component must be path:symbol, got {component!r}"
        )
    path_text, symbol = match.groups()
    path = REPO_ROOT / path_text
    if not path.is_file():
        raise InvariantError(
            f"{entry.id}: component path does not exist: {path_text}"
        )
    node = _resolve_symbol(path, symbol)
    if node is None:
        raise InvariantError(
            f"{entry.id}: component symbol {symbol!r} is not defined in {path_text}"
        )
    return node


def _resolve_test(entry: Invariant, reference: str) -> None:
    match = _TEST_REF.fullmatch(reference)
    if not match:
        raise InvariantError(
            f"{entry.id}: malformed test reference {reference!r}"
        )
    path_text, class_name, method_name = match.groups()
    if not (REPO_ROOT / path_text).is_file():
        raise InvariantError(
            f"{entry.id}: test file does not exist: {path_text}"
        )
    # Test modules import their siblings by bare name, which resolves under
    # `unittest discover -s tests`. Match that so verification also works when
    # this module is imported on its own.
    tests_dir = (REPO_ROOT / "tests").as_posix()
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    try:
        module = importlib.import_module(path_text[:-3].replace("/", "."))
    except ImportError as exc:
        raise InvariantError(
            f"{entry.id}: test module {path_text} does not import: {exc}"
        ) from exc
    test_class = getattr(module, class_name, None)
    method = getattr(test_class, method_name, None) if test_class else None
    if not isinstance(test_class, type) or not callable(method):
        raise InvariantError(
            f"{entry.id}: test does not resolve to a callable: {reference}"
        )


def _verify_entry(entry: Invariant) -> None:
    if not isinstance(entry, Invariant):
        raise InvariantError(f"registry entry is not an Invariant: {entry!r}")
    for field_name in ("title", "statement"):
        value = getattr(entry, field_name)
        if not value.strip() or "\n" in value:
            raise InvariantError(
                f"{entry.id}: {field_name} must be one non-empty line"
            )
    if not entry.statement.endswith("."):
        raise InvariantError(f"{entry.id}: statement must be one sentence ending in '.'")
    if not entry.components:
        raise InvariantError(f"{entry.id}: declares no enforcing component")
    # Codes are matched against string constants inside the named symbols only:
    # a token elsewhere in the same file must not make a component claim pass.
    literals = [
        literal
        for component in entry.components
        for literal in _string_literals(_resolve_component(entry, component))
    ]
    if not entry.codes:
        raise InvariantError(f"{entry.id}: declares no stable code")
    for code in entry.codes:
        if not any(code in literal for literal in literals):
            raise InvariantError(
                f"{entry.id}: code {code!r} does not appear in any of its components"
            )
    if not entry.positive_tests:
        raise InvariantError(f"{entry.id}: declares no positive test")
    if not entry.negative_tests:
        raise InvariantError(f"{entry.id}: declares no negative test")
    for reference in entry.positive_tests + entry.negative_tests:
        _resolve_test(entry, reference)


def verify_registry(registry: Sequence[Invariant] | None = None) -> None:
    """Resolve every claim in the registry against the real source tree.

    Fails closed: an unresolvable path, symbol, code, or test reference, a
    duplicate id, or a registry that is not exactly nine entries long each
    raise `InvariantError` with a message naming the offending entry.
    """
    entries = list(INVARIANTS if registry is None else registry)
    if len(entries) != COUNT:
        raise InvariantError(
            f"registry must hold exactly {COUNT} invariants, found {len(entries)}"
        )
    ids = [entry.id for entry in entries]
    duplicates = sorted({name for name in ids if ids.count(name) > 1})
    if duplicates:
        raise InvariantError(f"duplicate invariant ids: {duplicates}")
    expected = [f"INV-{number:03d}" for number in range(1, COUNT + 1)]
    if ids != expected:
        raise InvariantError(f"ids must be {expected[0]}..{expected[-1]} in order, got {ids}")
    for entry in entries:
        _verify_entry(entry)


DOC_HEADER = """# Agent OS non-regression invariants

DO NOT HAND EDIT. The code is the source of truth. This file is rendered from
`agentos/invariants.py:INVARIANTS` and mechanically verified against it by
`tests/test_invariants.py`, which also resolves every path, symbol, stable
code, and test reference below. Edit the registry, then regenerate:

`python3 -m agentos.invariants --write-doc`

There are exactly ten invariants. The registry is closed: adding an eleventh,
or dropping one, fails `python3 -m unittest tests.test_invariants`.
Affected safety boundaries require focused negative proof; deployment uses
focused checks and product smoke rather than the full suite.
"""


def _render_refs(references: Sequence[str]) -> str:
    return ", ".join(f"`{reference}`" for reference in references)


def render_document(registry: Sequence[Invariant] | None = None) -> str:
    """Render the canonical human-readable doc from the registry."""
    entries = list(INVARIANTS if registry is None else registry)
    parts = [DOC_HEADER]
    for entry in entries:
        lines = [
            f"## {entry.id} — {entry.title}",
            "",
            f"- **Statement:** {entry.statement}",
            f"- **Codes:** {_render_refs(entry.codes)}",
            f"- **Enforced by:** {_render_refs(entry.components)}",
            f"- **Positive tests:** {_render_refs(entry.positive_tests)}",
            f"- **Negative tests:** {_render_refs(entry.negative_tests)}",
        ]
        if entry.limitation:
            lines.append(f"- **Limitation:** {entry.limitation}")
        parts.append("\n".join(lines) + "\n")
    parts.append(render_gate_inventory())
    return "\n".join(parts)


GATE_INVENTORY_HEADER = """## Gate components fail closed

Not an eleventh invariant: an inventory of every gate component that can be
missing, time out, crash, or answer nothing, and what it does then. Every row
blocks the action it gates with a named reason; a legitimate skip is recorded
as not applicable, and advisory checks are named as such in the row. Rendered
from `agentos/invariants.py:GATE_FAIL_CLOSED_INVENTORY`; each reference and
each behaviour is checked by `tests/test_gate_fail_closed.py`.

| Component | Enforced by | Named reasons | When unavailable | Verdict |
| --- | --- | --- | --- | --- |"""


def render_gate_inventory() -> str:
    rows = [GATE_INVENTORY_HEADER]
    for entry in GATE_FAIL_CLOSED_INVENTORY:
        rows.append("| " + " | ".join((
            entry.component, _render_refs(entry.components),
            _render_refs(entry.codes), entry.unavailable, entry.verdict)) + " |")
    return "\n".join(rows) + "\n"


_SECTION = re.compile(r"^## (INV-\d{3}) — (.+?)$(.*?)(?=^## |\Z)", re.MULTILINE | re.DOTALL)
_BULLET = re.compile(r"^- \*\*(.+?):\*\* (.+?)$", re.MULTILINE)
_BACKTICKED = re.compile(r"`([^`]+)`")


def parse_document(text: str) -> tuple[Invariant, ...]:
    """Parse the doc back into registry entries, so drift is detectable.

    Anything the renderer would not have produced raises `InvariantError`
    naming the section it came from.
    """
    entries = []
    for id_text, title, body in _SECTION.findall(text):
        bullets = dict(_BULLET.findall(body))
        missing = {"Statement", "Codes", "Enforced by",
                   "Positive tests", "Negative tests"} - set(bullets)
        if missing:
            raise InvariantError(f"{id_text}: doc section missing {sorted(missing)}")
        entries.append(Invariant(
            id=id_text,
            title=title.strip(),
            statement=bullets["Statement"].strip(),
            codes=tuple(_BACKTICKED.findall(bullets["Codes"])),
            components=tuple(_BACKTICKED.findall(bullets["Enforced by"])),
            positive_tests=tuple(_BACKTICKED.findall(bullets["Positive tests"])),
            negative_tests=tuple(_BACKTICKED.findall(bullets["Negative tests"])),
            limitation=bullets.get("Limitation", "").strip(),
        ))
    if not entries:
        raise InvariantError("doc contains no invariant sections")
    return tuple(entries)


def main(argv: Sequence[str] | None = None) -> int:
    """Write or check the generated invariant document."""
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--write-doc", action="store_true")
    action.add_argument("--check-doc", action="store_true")
    args = parser.parse_args(argv)
    verify_registry()
    rendered = render_document()
    if args.write_doc:
        DOC_PATH.write_text(rendered, encoding="utf-8")
        return 0
    try:
        checked_in = DOC_PATH.read_text(encoding="utf-8")
    except OSError as exc:
        print(f"{DOC_PATH}: {exc}", file=sys.stderr)
        return 1
    if checked_in != rendered:
        print(
            "docs/INVARIANTS.md differs from agentos/invariants.py; "
            "run python3 -m agentos.invariants --write-doc",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
