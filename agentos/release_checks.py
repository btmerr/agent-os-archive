"""Focused release obligations, independent of mission review policy.

The existing architecture map owns file-to-test mappings. Unknown coverage
is an actionable blocker, never an invitation to run the entire suite.
"""
from __future__ import annotations

import json
import hashlib
import importlib.metadata
import os
import platform
import shutil
import subprocess
import sys
import time
import fnmatch
import uuid
from pathlib import Path

from .policy import FLOOR_MODULES, REGISTRY
from .test_impact import select_change_checks as candidate_scope, referenced_checks, test_references
from .test_impact import disposable_command_proofs

DRIVER_ROOT = Path(__file__).resolve().parents[1]

SMOKE_CHECKS = (
    "test_product_smoke",
    "test_release_mission",
    "tools/postgres_cli_startup_proof.py",
    "test_service_loop.ServiceLoopTest.test_wrong_digest_refused",
)
# These remain driver-owned even if a candidate changes its architecture map.
# They protect boundaries, not every path that requires a human/code review.
SAFETY_CHECKS = {
    "agentos/service.py": ("test_service_loop.ServiceLoopTest.test_wrong_digest_refused",),
    "agentos/mission.py": ("test_mission_contract", "test_service_loop.ServiceLoopTest.test_wrong_digest_refused"),
    "agentos/server.py": (
        "test_server.ServerTest.test_post_without_csrf_denied",
        "test_server.ServerTest.test_wrong_tailscale_identity_denied",
        "test_server.ServerTest.test_agent_api_disabled_and_unauthorized",
    ),
    "agentos/deploy.py": ("test_continuous_deploy", "test_deploy_env"),
    "agentos/release_checks.py": ("test_release_gate", "test_native_evidence"),
    "tools/release_gate.py": ("test_release_gate",),
    "tools/fastlane.py": ("test_fastlane_tool",),
    "agentos/runner/deliver.py": (
        "test_delivery_binding.DeliveryBindingTest.test_head_change_after_review_blocks_delivery",
        "test_prospective_merge_gate.ProspectiveMergeGateTest.test_full_gate_binds_the_single_base_first_prospective_commit",
        "test_prospective_merge_gate.ProspectiveMergeGateTest.test_green_result_is_invalidated_when_inputs_drift",
    ),
}

# Supplemental executable obligations, including native backends. A service
# import alone does not make every database rehearsal relevant to its change.
SUPPORT_CHECKS = {
    "tools/file_purpose.py": ("test_file_purpose",),
    "tools/feature_status.py": ("test_feature_status",),
    "tools/reviewer_calibration.py": ("test_bundles",),
    "tools/operator_core.py": ("test_operator_core",),
    "tools/fly-stage1/attack_checklist.sh": ("test_execution_cell_unit",),
    "tools/verify_remote_runner_browser.py": ("test_remote_runner_web",),
    # Shared Work and Build contract fixtures (PR 1605): the three client suites read them.
    "tests/fixtures/work_contract/lifecycle.json": ("test_work_product_api", "test_mcp", "test_work_cli"),
    "tests/fixtures/work_contract/errors.json": ("test_work_product_api", "test_mcp", "test_work_cli"),
    "tests/fixtures/work_contract/eligibility.json": ("test_work_product_api", "test_mcp", "test_work_cli"),
    "tools/check_ledger.py": ("test_check_ledger",),
    "tools/maintenance_history.py": ("test_maintenance_history", "test_maintenance_ci"),
    "tools/instruction_native.py": ("test_instruction_native", "test_instruction_experiments"),
    "tools/maintenance.py": ("test_maintenance_tool", "test_maintenance_ci", "test_maintenance_models",
                             "test_maintenance_retirement", "test_maintenance_feedback", "test_instruction_experiments", "test_maintenance_history"),
    "tools/instruction_experiments.py": ("test_instruction_experiments", "test_maintenance_tool", "test_instruction_native"),
    "tools/landing_candidate.py": ("test_landing_continuation_operator",),
    "tools/agent-tmux.sh": ("test_agent_tmux",),
    "tools/tui.sh": ("test_tui",),
    "apps/ios/AgentOS/Store/SettingsStore.swift": ("test_ios_theme",),
    "apps/ios/Signing.xcconfig": ("test_ios_theme",),
    "agentos/web/app.js": ("test_decision_card_web", "test_panel_parity", "test_remote_runner_web"),
    "tools/dev_cockpit.py": ("test_dev_cockpit",),
    "docs/design/mission-atelier-atlas/build_catalog.py": ("test_mission_atelier_catalog",),
    "tools/mission_cost.py": ("test_mission_cost", "test_mission_reports"),
    "tools/mission_timeline.py": ("test_mission_timeline", "test_mission_reports"),
    "tools/review_capacity_report.py": ("test_review_capacity_report",),
    "docs/POSITIONING.md": ("test_positioning",),
    "tools/program_bench.py": ("test_program_bench",),
    "tools/verify_queue_legibility_ui.py": ("test_queue_legibility",),
    "apps/ios/AgentOS/Models/Models.swift": ("test_remote_runner_ios",),
    "tools/hooks/session_guard.py": ("test_session_guard", "test_gate_fail_closed"),
    "tools/slopfix.py": ("test_slopfix",),
    "tests/support.py": ("test_test_liveness",),
    "docs/SECURITY_THREAT_MODEL.md": ("test_threat_model",),
    "tools/vendor_cli_docs.py": ("test_vendor_cli_docs",),
    "agentos/goal_contract.py": ("tools/postgres_acceptance_proof.py",),
    "agentos/goal_acceptance.py": ("tools/postgres_acceptance_proof.py",),
    "tools/deploy_posture.env": ("test_deploy_env",),
    "tools/postgres_planning_amendments_proof.py": ("test_planning_amendments_native",),
    "tools/postgres_planning_reconciliation_checks.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/planning_reconciliation.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/brain_thread_reads.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/brain_tools.py": ("test_brain_tools", "test_brain", "tools/postgres_service_jobs_proof.py"),
    "agentos/workflow_profiles.py": (
        "test_workflow_profiles", "test_engine_mixer", "test_auto_merge"),
    "docs/design/ios-proof/current/manifest.json": (
        "test_ios_theme", "test_brain", "test_continuous_deploy",
        "test_verification_preflight", "test_spec_gate"),
    "agentos/review_http.py": ("test_protected_acceptance_api", "test_docs_consistency"),
    "agentos/candidate_pipeline_factory.py": ("test_changed_manifest", "test_service_loop.ServiceLoopTest.test_full_loop_reaches_delivery_gate"),
    "agentos/protected_acceptance.py": ("test_protected_acceptance", "test_protected_acceptance_api"),
    "agentos/protected_acceptance_http.py": ("test_protected_acceptance_api",),
    "agentos/protected_acceptance_view.py": ("test_protected_acceptance_api", "test_build_product"),
    "agentos/web/work-protected-acceptance.js": ("test_protected_acceptance_api", "test_work_calibration"),
    "agentos/web/work-build-explanation.js": ("test_build_explanation", "test_work_calibration"),
    "agentos/verification_diagnosis.py": ("test_verification_diagnosis", "test_build_explanation"),
    "tools/protected_acceptance_pilot.py": ("test_protected_acceptance",),
    "tools/acceptance_check_proof.py": ("test_acceptance_check",),
    "tools/governance_contract_probe.py": ("test_governance_contracts", "test_governance_passkeys"),
    "tools/governance_browser_proof.py": ("test_governance_http",),
    "agentos/web/governance-auth.html": ("test_governance_http",),
    "agentos/web/governance-auth.css": ("test_governance_http",),
    "agentos/web/governance-auth.js": ("test_governance_http",),
    "agentos/library_capture.py": ("test_library_organization", "test_library_source_http"),
    "agentos/library_organization.py": ("test_library_organization",),
    "agentos/library_candidates.py": ("test_library_organization", "test_library_drafts"),
    "agentos/library_work_references.py": ("test_library_organization", "test_library_sections"),
    "agentos/library_sections.py": ("test_library_sections",),
    "agentos/web/work-library-sections.js": ("test_library_sections", "test_library_materials"),
    "agentos/web/work-library-organizer.js": ("test_library_organization", "test_library_materials"),
    "agentos/library_archive.py": ("test_library_archive", "test_library_source_http"),
    "agentos/library_evidence_freshness.py": ("test_library_evidence_freshness",),
    "agentos/library_imports.py": ("test_library_imports", "test_library_sources", "test_library_source_http"),
    "agentos/library_source_adapters.py": ("test_library_materials", "test_library_sources", "test_library_source_http"),
    "agentos/library_source_registry.py": ("test_library_sources", "test_library_source_http"),
    "agentos/library_source_http.py": ("test_library_source_http", "test_library_sources", "test_library_sections"),
    "agentos/library_materials.py": ("test_library_materials", "test_library_archive", "test_library_source_http"),
    "agentos/web/work-library-sources.js": ("test_library_materials", "test_library_source_http"),
    "agentos/web/work-library-freshness.js": ("test_library_evidence_freshness", "test_work_calibration"),
    "agentos/web/work-api.js": ("test_library_materials", "test_work_calibration", "tools/postgres_pipeline_recovery_browser_proof.py"),
    "agentos/web/work.js": ("tools/postgres_pipeline_recovery_browser_proof.py",),
    "agentos/web/work-builds.js": ("tools/postgres_pipeline_recovery_browser_proof.py",),
    "agentos/delivery_cards.py": ("tools/postgres_pipeline_recovery_browser_proof.py",),
    # The manifest publication and its refusals gate every native candidate
    # pipeline, so the proofs that drive a real candidate through
    # tools/postgres_candidate_checks.py run whenever this module changes
    # (a109e9d5 landed without them and left the deploy gate red).
    "agentos/storage/pipeline_choice_service.py": ("tools/postgres_pipeline_recovery_browser_proof.py",
                                                   "tools/postgres_pipeline_choices_proof.py",
                                                   "tools/postgres_unpark_proof.py",
                                                   "tools/postgres_failed_pipeline_proof.py"),
    "tools/release_browser_proof.py": ("test_release_gate",),
    "tools/postgres_browser_sessions_proof.py": ("test_release_gate", "tools/postgres_browser_sessions_proof.py",
                                                 "test_browser_proof_timing"),
    "agentos/browser_sessions.py": ("test_browser_sessions", "tools/postgres_browser_sessions_proof.py"),
    "agentos/browser_http.py": ("test_browser_http_native", "tools/postgres_browser_sessions_proof.py"),
    "agentos/browser_evidence.py": ("test_browser_evidence_native", "tools/postgres_browser_sessions_proof.py"),
    "agentos/brain_browser.py": ("test_brain_browser", "tools/postgres_browser_sessions_proof.py"),
    "agentos/brain_driver.py": ("test_brain_browser", "test_brain_continuation_autonomy"),
    "agentos/storage/browser_jobs.py": ("tools/postgres_browser_sessions_proof.py",),
    "tests/test_brain_browser_native.py": ("tools/postgres_browser_sessions_proof.py",),
    "tests/test_browser_sessions_native.py": ("tools/postgres_browser_sessions_proof.py",),
    "tools/postgres_pipeline_recovery_browser_proof.py": ("test_release_gate", "tools/postgres_pipeline_recovery_browser_proof.py"),
    "agentos/library_agent_review.py": ("test_library_agent_review",),
    "tools/library_agent_review_fixture.py": ("test_library_agent_review", "test_library_source_http", "test_library_sections"),
    "agentos/library_agent_review_jobs.py": ("test_library_agent_review", "test_library_evidence_freshness"),
    "agentos/library_review_evidence.py": ("test_library_agent_review", "test_library_evidence_freshness"),
    "agentos/library_agent_review_http.py": ("test_library_agent_review", "test_library_api"),
    "agentos/web/work-agent-review.js": ("test_library_agent_review", "test_library_materials"),
    "agentos/library_promotion.py": ("test_library_drafts", "test_library_api", "test_library_evidence_freshness"),
    "agentos/library_promotion_context.py": ("test_library_drafts", "test_library_api"),
    "agentos/storage/http_selection.py": ("test_http_hardening", "test_storage", "tools/postgres_http_context_proof.py"),
    "agentos/storage/brain_binding.py": ("test_brain_server", "tools/postgres_http_context_proof.py"),
    "agentos/library_comparison.py": ("test_library_drafts", "test_library_api"),
    "agentos/library_drafts.py": ("test_library_drafts", "test_library_api"),
    "agentos/library_draft_http.py": ("test_library_drafts", "test_library_api"),
    "tests/test_library_materials.mjs": ("test_library_materials",),
    "tests/test_findability.mjs": ("test_findability",),
    "tools/verify_work_browser.py": ("test_work_calibration", "test_library_api", "test_work_fixture_config"),
    "tools/verify_command_center_browser.py": ("test_verify_command_center_browser", "test_brain_product"),
    "agentos/library_links.py": ("test_library_reviews", "test_library_reviews_native", "test_library_drafts"),
    "agentos/library_reviews.py": ("test_library_reviews", "test_library_reviews_native", "test_library_evidence_freshness"),
    "agentos/library_review_http.py": ("test_library_reviews", "test_library_api", "test_library_reviews_native", "test_library_drafts", "test_library_source_http"),
    "tools/postgres_library_review_proof.py": ("test_library_reviews_native",),
    "tools/preview_library.py": ("test_library_materials", "test_library_api"),
    "tools/library_review_browser_proof.py": ("test_library_reviews", "test_library_api"),
    "agentos/criterion_browser.py": ("test_intent_trace_native", "test_visual_history"),
    "agentos/criterion_proof.py": ("test_intent_trace_native",),
    "agentos/completion_view.py": ("test_intent_trace_native",),
    "apps/ios/AgentOS/Models/ProductModels.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOS/Models/BuildReviewModels.swift": ("test_ios_contract", "test_ios_review_threads_native"),
    "apps/ios/AgentOS/Screens/ConsumerViews.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOSUITests/IntentTraceUITests.swift": ("test_ios_theme", "test_intent_trace_native"),
    "apps/ios/AgentOS/API/APIClient.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOS/API/MutationKeys.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOS/Screens/SettingsView.swift": (
        "test_settings_page", "test_ios_contract"),
    "apps/ios/AgentOS/Screens/BrainView.swift": ("test_ios_theme", "test_ios_contract", "test_decision_card_ios"),
    "apps/ios/AgentOS/Theme/Components.swift": ("test_ios_theme", "test_ios_contract", "test_decision_card_ios"),
    "apps/linux/agentos_linux/__init__.py": ("test_linux_contract",),
    "apps/linux/agentos_linux/contract.py": ("test_linux_contract",),
    "apps/ios/AgentOSContractTests/Fixtures/missions_valid.json": ("test_linux_contract",),
    "apps/ios/AgentOSContractTests/Fixtures/missions_shape_broken.json": ("test_linux_contract",),
    "apps/ios/AgentOSContractTests/Fixtures/decisions_valid.json": ("test_linux_contract",),
    "apps/ios/AgentOSContractTests/Fixtures/decisions_shape_broken.json": ("test_linux_contract",),
    "apps/ios/AgentOSUITests/BrainReachabilityUITests.swift": ("test_ios_theme", "test_decision_card_ios"),
    "apps/ios/AgentOSUITests/BuildDecisionUITests.swift": ("test_ios_theme", "test_decision_card_ios"),
    "apps/ios/AgentOSUITests/BrainRepositorySwitchUITests.swift": ("test_ios_theme", "test_decision_card_ios"),
    "apps/ios/AgentOS/Resources/Fonts/LICENSE.txt": ("test_ios_theme",),
    # Read through joined paths, which the reference scan cannot see (PR 1567).
    "apps/ios/AgentOS/Models/Format.swift": ("test_ios_theme",),
    "apps/ios/AgentOS/Push/PushRegistration.swift": ("test_ios_theme",),
    "apps/ios/AgentOS/Screens/BacklogView.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOS/Screens/HistoryView.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOS/Theme/Tokens.swift": ("test_ios_theme",),
    "apps/ios/AgentOSUITests/BacklogRetirementUITests.swift": ("test_ios_theme",),
    "apps/ios/AgentOSUITests/CanvasInteractionUITests.swift": ("test_ios_theme",),
    "docs/design/conversation-workspace/render_report.py": ("test_docs_consistency",),
    "tests/intent_trace_fixture.py": ("test_intent_trace_native", "test_work_calibration"),
    # PR 1701 added these with no Python suite naming them; the merge gate blocked it three times.
    "apps/ios/AgentOS/Models/NotificationPreferences.swift": ("test_ios_theme", "test_ios_contract"),
    "apps/ios/AgentOSUITests/NotificationPreferencesUITests.swift": ("test_ios_theme", "test_ios_contract"),
    "tests/notification_preferences_fixture.py": ("test_ios_contract", "test_attention"),
    # PR 1707: the same block, on a new UI test file and its fixture.
    "apps/ios/AgentOSUITests/ProjectPickerUITests.swift": ("test_ios_theme", "test_ios_contract"),
    "tests/project_picker_fixture.py": ("test_ios_contract",),
    "agentos/result_acceptance.py": ("test_intent_trace_native",),
    "agentos/intent_trace.py": ("test_intent_trace_native", "test_intent_trace"),
    "agentos/outcome.py": ("test_intent_trace_native", "test_creator_flow", "test_live_proof"),
    "agentos/limit_inventory.py": ("test_limit_inventory", "test_mission_contract"),
    "tools/postgres_watchdog_proof.py": ("tools/postgres_watchdog_proof.py",),
    "tools/postgres_checkpoint_proof.py": ("tools/postgres_checkpoint_proof.py",),
    "agentos/storage/recovery_checkpoint.py": ("tools/postgres_checkpoint_proof.py", "test_recovery_checkpoint"),
    "agentos/storage/recovery_restore.py": ("tools/postgres_recovery_restore_proof.py", "test_recovery_checkpoint"),
    "agentos/storage/checkpoint_upload.py": ("test_checkpoint_upload", "test_checkpoint_upload_native"),
    "agentos/storage/checkpoint_delta.py": ("test_checkpoint_delta", "tools/postgres_recovery_restore_proof.py"),
    "agentos/storage/binary_delta.py": ("test_checkpoint_delta",),
    "tools/checkpoint_delta.py": ("test_checkpoint_delta",),
    "tools/postgres_recovery_restore_proof.py": ("tools/postgres_recovery_restore_proof.py",),
    "tools/postgres_groom_sweep_proof.py": ("tools/postgres_groom_sweep_proof.py",),
    "agentos/limit_policy.py": ("test_operating_limits", "test_policy", "test_settings_page", "tools/postgres_policy_projection_proof.py"),
    "agentos/detectors.py": ("test_detector_limits", "test_infra_watchdog", "test_checkpoint_review"),
    "agentos/streamview.py": ("test_detector_limits", "test_adapters", "test_checkpoint_review"),
    "tools/pr_landing.py": ("test_pr_landing", "test_fastlane_tool"),
    "agentos/storage/node_scans.py": ("tools/postgres_service_reads_proof.py", "test_node_scans"),
    "agentos/storage/lifecycle_reads.py": ("tools/postgres_retirement_proof.py", "test_large_lifecycle"),
    "agentos/storage/query_pages.py": ("tools/postgres_retirement_proof.py", "test_large_lifecycle"),
    "tools/postgres_failed_recovery_proof.py": ("tools/postgres_failed_recovery_proof.py",),
    "tools/postgres_brain_recovery_proof.py": ("tools/postgres_brain_recovery_proof.py",),
    "tools/postgres_digest_proof.py": ("tools/postgres_digest_proof.py",),
    "tools/postgres_maintenance_proof.py": ("tools/postgres_maintenance_proof.py",),
    "agentos/storage/sweep_pages.py": ("tools/postgres_failed_pipeline_proof.py", "test_sweep_pages"),
    "tools/postgres_service_reads_proof.py": ("tools/postgres_service_reads_proof.py",),
    "agentos/projections.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/notification_warnings.py": ("tools/postgres_service_jobs_proof.py", "tools/postgres_notification_proof.py"),
    "agentos/storage/notification_pending.py": ("tools/postgres_service_jobs_proof.py", "tools/postgres_notification_proof.py"),
    "agentos/deslop.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/doctor.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/scoreboard.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/scoreboard_report.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/replay.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/live_proof.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/oracle/planner.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/visual_history.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/visual_capture.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/mission_queries.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/graph_window.py": ("tools/postgres_service_jobs_proof.py",),
    "tools/postgres_transition_proof.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/brain_recovery.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/brain_canary.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/brain_delegation.py": ("tools/postgres_service_jobs_proof.py", "tools/postgres_delegation_proof.py"),
    "agentos/scout.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/skillscan.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/product_gate.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/database.py": ("tools/postgres_service_jobs_proof.py", "tools/postgres_lock_contention_proof.py", "test_database_budgets"),
    # Existing focused contracts remain driver-owned. Newly added disposable
    # proofs may also declare their own candidate-bound manifest entry.
    "tools/postgres_lock_contention_proof.py": ("test_native_evidence",),
    "tools/postgres_background_tick_proof.py": ("test_native_evidence",),
    "agentos/storage/watchdog.py": ("tools/postgres_lock_contention_proof.py",),
    "agentos/storage/delivery_recovery_cards.py": ("tools/postgres_lock_contention_proof.py",
                                                   "tools/postgres_delivery_settlement_proof.py"),
    "agentos/storage/planning_worker.py": ("tools/postgres_lock_contention_proof.py",),
    "agentos/storage/integrity.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/brain_reads.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/query_documents.py": ("tools/postgres_service_jobs_proof.py",),
    # brain_trust.py overflows impact selection like deliver.py; a8cb706f broke
    # test_brain_progress unseen until the release gate.
    "agentos/brain_trust.py": ("tools/postgres_service_jobs_proof.py", "tools/postgres_brain_recovery_proof.py",
                               "test_brain_trust", "test_approval_laundering", "test_approval_binding",
                               "test_brain_progress", "test_brain"),
    "tools/postgres_brain_checks.py": ("tools/postgres_service_jobs_proof.py",),
    "tools/postgres_scoreboard_checks.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/brain_autopilot.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/brain_planning.py": ("tools/postgres_service_jobs_proof.py",),
    "tools/postgres_fast_delivery_checks.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_delivery_merge_cases.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_delivery_main_cases.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_delivery_conflict_cases.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_delivery_redrive_cases.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/delivery.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/storage/delivery_polling.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/storage/project_graph.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/storage/portfolio_report.py": ("tools/postgres_portfolio_query_proof.py",),
    "tests/native_case.py": ("test_portfolio_native",),
    "agentos/storage/writer_fence.py": ("test_writer_fence_native",),
    "tools/fly-gate/Dockerfile": ("test_fly_gate_unit", "test_portfolio_native"),
    "containers/core/Dockerfile": ("test_core_supervisor", "test_core_fly"),
    "containers/core/entrypoint.sh": ("test_core_fly",),
    "tools/core_image_proof.sh": ("test_core_supervisor",),
    "fly.core.toml": ("test_core_fly",),
    "containers/worker/Dockerfile": ("test_worker_image",),
    "containers/worker/entrypoint.sh": ("test_worker_image", "test_engine_credentials"),
    "fly.exec.toml": ("test_worker_image",),
    # Native evidence for storage modules no registered proof imports directly
    # (tests/test_native_evidence.py enforces the rule for every storage module).
    "agentos/storage/delivery_request.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/storage/delivery_attempt_heads.py": ("tools/postgres_delivery_settlement_proof.py",),
    "agentos/storage/usage_reads.py": ("tools/postgres_doctor_proof.py",),
    "agentos/storage/mission_pages.py": ("tools/postgres_mission_query_proof.py",),
    "agentos/storage/summary_reads.py": ("tools/postgres_mission_query_proof.py",),
    "agentos/storage/analytics.py": ("tools/postgres_analytics_proof.py",),
    "agentos/storage/__init__.py": ("tools/postgres_core_proof.py",),
    "agentos/storage/admission_preview.py": ("tools/postgres_service_proof.py",),
    "agentos/storage/queued_planning.py": ("tools/postgres_service_jobs_proof.py",),
    "agentos/storage/repository_reads.py": ("tools/postgres_service_reads_proof.py",),
    "agentos/storage/job_http.py": ("tools/postgres_jobs_proof.py",),
    "agentos/storage/connector_registry.py": ("tools/postgres_connector_proof.py",),
    "agentos/storage/connector_pairing.py": ("tools/postgres_connector_proof.py",),
    "agentos/storage/cooccurrence.py": ("tools/postgres_cooccurrence_proof.py",),
    "agentos/storage/health_alerts.py": ("tools/postgres_digest_proof.py",),
    "agentos/storage/notification_generic.py": ("tools/postgres_digest_proof.py",),
    "agentos/storage/notification_enqueue.py": ("tools/postgres_notification_proof.py",),
    "agentos/storage/groom_reconcile.py": ("tools/postgres_retirement_proof.py",),
    "agentos/storage/groom_offers.py": ("tools/postgres_retirement_proof.py",),
    "agentos/storage/groom_retirement.py": ("tools/postgres_retirement_proof.py",),
    "agentos/architecture_modules.json": ("test_native_evidence",),
    # Retired modules keep an explicit check so their deletion stays plannable.
    "agentos/launch_intents.py": ("test_architecture_contract",),
    "agentos/access_broker.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_access_broker_checks.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_delivery_settlement_proof.py": ("tools/postgres_delivery_settlement_proof.py",),
    "tools/postgres_worker_projects_proof.py": ("tools/postgres_worker_projects_proof.py",),
    "tools/postgres_jobs_proof.py": ("tools/postgres_jobs_proof.py",),
    "tools/postgres_launch_checks.py": ("tools/postgres_capacity_proof.py",),
    "tools/postgres_capacity_proof.py": ("tools/postgres_capacity_proof.py",),
    "tools/postgres_http_context_proof.py": ("tools/postgres_http_context_proof.py",),
    "agentos/storage/admission_reconciliation.py": ("tools/postgres_admission_proof.py",),
    "agentos/storage/admission_adoption.py": ("tools/postgres_admission_proof.py",),
    "tools/postgres_dispatch_api_checks.py": ("tools/postgres_http_context_proof.py",),
    "tools/postgres_admission_proof.py": ("tools/postgres_admission_proof.py",),
    "tools/postgres_run_retry_proof.py": ("tools/postgres_run_retry_proof.py",),
    "agentos/storage/run_retry.py": ("tools/postgres_run_retry_proof.py",),
    "agentos/dependency_recovery.py": ("test_dependency_runtime", "tools/postgres_run_retry_proof.py"),
    "agentos/service.py": ("tools/postgres_http_context_proof.py",),
    "agentos/server.py": ("tools/postgres_http_context_proof.py", "tools/postgres_bearer_proof.py", "test_library_source_http"),
    "agentos/cli.py": ("tools/postgres_cli_proof.py", "tools/postgres_cli_startup_proof.py"),
    "agentos/worker.py": ("tools/postgres_worker_projects_proof.py", "tools/postgres_cli_startup_proof.py"),
    "agentos/policy.py": ("tools/postgres_policy_projection_proof.py",),
    "agentos/deploy.py": ("tools/postgres_deploy_proof.py", "tools/postgres_deploy_receipts_proof.py"),
    # deliver.py has too many direct importers for impact selection, so its
    # behavior suites must be named here (ec6e0ffc reached main and the core
    # with eight red cases in test_mechanical_test_redelivery).
    "agentos/runner/deliver.py": ("tools/postgres_delivery_settlement_proof.py", "test_auto_merge",
                                  "test_mechanical_test_redelivery", "test_merge_ratchet_reconciliation"),
    "README.md": ("test_repository_observation", "test_invariants", "test_docs_consistency"),
    "tools/fastlane.py": ("test_fastlane_tool", "test_operator_tool", "test_fastlane"),
    "tools/release_gate.py": ("test_release_gate", "test_gate_contracts"),
    "tools/rule_firings.py": ("test_rule_firings",),
    "tools/test_gate.py": ("test_gate", "test_gate_contracts", "test_test_impact", "test_gate_fail_closed"),
    "agentos/candidate_pipeline.py": ("test_gate_fail_closed",),
    "agentos/spec_gate.py": ("test_spec_gate", "test_gate_fail_closed"),
    "agentos/invariants.py": ("test_invariants", "test_gate_fail_closed", "test_guarded_paths"),
    "tests/gate_manifest.json": ("test_gate_contracts", "test_test_impact"),
    "agentos/gate_contracts.json": ("test_gate_contracts", "test_recovery_actions", "test_planning_impact"),
    "tools/operator.py": ("test_operator_tool", "test_landing_continuation_operator"),
    "tools/landing_queue.py": ("test_operator_tool", "test_landing_continuation_operator"),
    "tools/mac_gate.py": ("test_mac_gate",),
    "tools/deploy.sh": ("test_deploy_env", "test_posture_consistency"),
    "tools/install-continuous-deploy.py": ("test_infra_watchdog", "test_continuous_deploy"),
    "tools/install-corpus-refresh.py": ("test_corpus",),
    "tools/install-factory-report.py": ("test_graphmart",),
    "tools/install-analytics-refresh.py": ("test_analytics_refresh",),
    "tools/launch_agent_install.py": ("test_graphmart", "test_corpus", "test_analytics_refresh"),
    "tools/infra_watchdog.py": ("test_infra_watchdog",),
    "tools/e2e_check.py": ("test_e2e_check", "test_infra_watchdog"),
    "tools/mcpcall.py": ("test_mcpcall",),
    "tools/brain_continuity_drill.py": ("test_brain_continuity",),
    "tools/brain_eval.py": ("test_brain_eval",),
    "tools/brain_zero_touch_report.py": ("test_brain_zero_touch_report", "test_brain_report_startup"),
    "tools/closed_loop_eval.py": ("test_closed_loop_eval",),
    "tools/attention.py": ("test_attention_tool",),
    "tools/housekeeping.py": ("test_housekeeping",),
    "tools/db_cost_report.py": ("test_db_cost_report",),
    "tools/query_cost_guard.py": ("test_query_cost_guard",),
    "tools/query_cost_allowlist.json": ("test_query_cost_guard",),
    "tools/hygiene_audit.py": ("test_hygiene_audit",),
    "tools/verify_kimi_live.py": ("test_kimi_inspection",),
    "tools/software_eval.py": ("test_software_eval",),
    "tools/software_eval_fly.py": ("test_software_eval_fly",),
    "tools/fly_exec_provision.py": ("test_fly_exec_provision",),
    "tools/verify_mobile_layout.py": ("test_release_tool_contracts.MobileLayoutValidatorTest",),
    "tools/verify_ios_proof.py": ("test_ios_theme",),
    "tools/verify_ios_contract.py": ("test_ios_contract",),
    "tools/verify_settings_page.py": ("test_settings_page",),
    "tools/verify_builds_lineage_browser.py": ("test_work_calibration",),
    "tools/verify_build_explanation_browser.py": ("test_work_calibration",),
    "tools/setup-jamburgr-linux-vm.sh": ("test_jamburgr_vm_setup",),
    "tools/gen_sweqb_fixed_specs.py": ("test_release_tool_contracts.FixedSpecGeneratorTest",),
    "pyproject.toml": ("test_product_smoke", "tools/postgres_cli_startup_proof.py"),
    "tools/slopcheck.py": ("test_structure_ratchet", "test_structure_ratchet_lane"),
    "tools/slopcheck_baselines.json": ("test_structure_ratchet", "test_structure_ratchet_lane", "test_merge_ratchet_reconciliation"),
    "tools/slopcheck_debt_ledger.json": ("test_structure_ratchet", "test_structure_ratchet_lane"),
    "agentos/routing_policy.json": ("test_routing_policy",),
    "agentos/rate_card.json": ("test_routing_ledger",),
}


LANDING_RECEIPT_SCHEMA = "agentos.landing-gate-receipt.v2"
RELEASE_RECORD_SCHEMA = "agentos.release-record.v1"
GATE_CONTRACT_FILES = ("agentos/release_checks.py", "agentos/test_impact.py",
    "agentos/verification_preflight.py", "tools/release_gate.py", "tools/test_gate.py",
    "tools/release_browser_proof.py", "tools/fly-gate/Dockerfile", "tests/gate_manifest.json",
    "agentos/architecture_modules.json")


def gate_contract_identity(root=DRIVER_ROOT, *, commit=None) -> str:
    """Bind selection, routing, execution, and the shard recipe to this tree."""
    files = {}
    for name in GATE_CONTRACT_FILES:
        try:
            content = ((Path(root) / name).read_bytes() if commit is None else
                       subprocess.check_output(["git", "show", f"{commit}:{name}"], cwd=root,
                                               stderr=subprocess.DEVNULL))
        except FileNotFoundError:
            if commit is not None:
                raise
            files[name] = "absent"
            continue
        except subprocess.CalledProcessError:
            # Only a missing path is absent. Invalid commits and read errors fail.
            if subprocess.check_output(["git", "ls-tree", "--name-only", commit, "--", name], cwd=root):
                raise
            files[name] = "absent"
            continue
        files[name] = hashlib.sha256(content).hexdigest()
    return hashlib.sha256(json.dumps(files, sort_keys=True).encode()).hexdigest()


def _immutable_json(path, payload):
    """Publish a complete file without replacing an earlier record."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        with temporary.open("x") as stream:
            stream.write(json.dumps(payload, sort_keys=True) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.chmod(0o444)
        os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _index_record(path, payload):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True) + "\n")
    os.replace(temporary, path)


def landing_receipt_path(state_root: Path, candidate: str) -> Path:
    return Path(state_root) / "verification-evidence" / "landing" / candidate / "gate-receipt.json"


def record_landing_receipt(state_root: Path, *, candidate: str, tree: str, base_commit: str,
                           verdict, exit_code: int, python, contract_root=DRIVER_ROOT) -> dict:
    """Record which checks the landing gate proved green for one exact commit.

    Coverage is the verdict's own executed list plus the requested names it
    routed to an executed qualified check. A red, incomplete, or missing
    verdict is recorded red with no coverage, so it can never read as proof.
    """
    verdict = verdict if isinstance(verdict, dict) else {}
    attempts = [*(verdict.get("checks") or []), *((verdict.get("rerun") or {}).get("checks") or [])]
    outcomes = {}
    for row in attempts:
        for name in row.get("checks") or []:
            code = row.get("exit_code")
            module = next((item for item in row.get("module_results") or []
                           if item.get("check") == name), {})
            if (row.get("runner") == "tools/test_gate.py" and module.get("passed") is True
                    and module.get("exit_code") == 0 and not row.get("infrastructure_blockers")
                    and row.get("incomplete") is not True):
                code = 0
            outcomes[name] = {"check": name, "exit_code": code,
                              "passed": code == 0 and row.get("incomplete") is not True}
    passed = (exit_code == 0 and verdict.get("passed") is True
              and verdict.get("complete") is True
              and not verdict.get("failed_modules") and not verdict.get("wedged_modules"))
    executed = [name for name in verdict.get("executed_checks") or [] if isinstance(name, str)]
    executed = [name for name in executed if (outcomes.get(name) or {}).get("passed") is True]
    routed = [row.get("requested") for row in verdict.get("qualified_test_routes") or []
              if isinstance(row, dict) and row.get("qualified_check") in executed]
    covered = list(dict.fromkeys([*executed, *(name for name in routed if isinstance(name, str))]))
    required = list(verdict.get("required_checks") or [])
    deferred = list(verdict.get("deferred_checks") or [])
    passed = passed and bool(covered) and all(isinstance(name, str) and (
        name in deferred or any(name == check or name.startswith(check + ".") for check in covered))
        for name in required)
    receipt = {
        "schema": LANDING_RECEIPT_SCHEMA,
        "record_id": uuid.uuid4().hex,
        "gate_contract": gate_contract_identity(contract_root),
        "proof_artifact": verdict.get("proof_artifact"),
        "required_checks": required,
        "executed_checks": list(outcomes.values()),
        "attempts": attempts,
        "qualified_test_routes": list(verdict.get("qualified_test_routes") or []),
        "eligible": False,
        "binding": {"head_commit": candidate, "tree": tree, "base_commit": base_commit,
                    "python": str(python)},
        "result": {"passed": passed, "exit_code": exit_code,
                   "covered_checks": covered if passed else [],
                   "deferred_checks": deferred,
                   "failed_modules": list(verdict.get("failed_modules") or []),
                   "wedged_modules": list(verdict.get("wedged_modules") or []),
                   "recorded_at": time.time()},
    }
    path = landing_receipt_path(state_root, candidate)
    path.parent.mkdir(parents=True, exist_ok=True)
    _immutable_json(path.parent / "attempts" / (receipt["record_id"] + ".json"), receipt)
    _index_record(path, receipt)  # Discovery index; the attempt itself is immutable.
    return receipt


def record_landing_push(state_root: Path, *, candidate: str, tree: str,
                        record_id: str, exit_code: int, basis: dict | None = None) -> dict:
    """Finalize one attempt once, after observing the push's real exit status.

    ``basis`` names which gate verdict backed the push and the main tips the
    landing observed (an optimistic landing's off-lock and lock-time views).
    """
    root = landing_receipt_path(state_root, candidate).parent
    receipt = json.loads((root / "attempts" / (record_id + ".json")).read_text())
    if receipt["binding"]["head_commit"] != candidate or receipt["binding"]["tree"] != tree:
        raise ValueError("push result does not bind the gated commit and tree")
    record = {**receipt, "schema": RELEASE_RECORD_SCHEMA, "push_exit_code": exit_code,
              "eligible": exit_code == 0 and receipt["result"]["passed"] is True}
    if basis is not None:
        record["basis"] = basis
    _immutable_json(root / "records" / (record_id + ".json"), record)
    _index_record(root / "release-record.json", record)
    return record


def store_landing_record(state_root: Path, record) -> dict:
    """Keep a landing release record published by another host (the landing Mac).

    The deploy gate on this host then narrows its selection to what that
    landing did not prove (``landing_coverage``): the same commit was gated
    twice before, once to land and once to release. Only the record's shape
    is checked here; ``landing_coverage`` re-verifies the binding, the gate
    contract and the result before any check is skipped. A record already
    stored with identical content is accepted again; different content under
    the same id is refused.
    """
    if not isinstance(record, dict) or record.get("schema") != RELEASE_RECORD_SCHEMA:
        raise ValueError("record must be an agentos.release-record.v1 document")
    record_id, binding = record.get("record_id"), record.get("binding")
    if not isinstance(record_id, str) or len(record_id) != 32 or any(c not in "0123456789abcdef" for c in record_id):
        raise ValueError("record_id must be 32 hex characters")
    candidate = binding.get("head_commit") if isinstance(binding, dict) else None
    if (not isinstance(candidate, str) or len(candidate) != 40 or any(c not in "0123456789abcdef" for c in candidate)
            or not isinstance(binding.get("tree"), str) or not binding.get("tree")):
        raise ValueError("record binding must name a 40-hex head_commit and a tree")
    root = landing_receipt_path(state_root, candidate).parent
    path = root / "records" / (record_id + ".json")
    try:
        _immutable_json(path, record)
    except FileExistsError:
        if json.loads(path.read_text()) != record:
            raise ValueError("record_id is already stored with different content")
        return {"candidate": candidate, "record_id": record_id, "stored": False}
    _index_record(root / "release-record.json", record)
    return {"candidate": candidate, "record_id": record_id, "stored": True}


def landing_coverage(state_root: Path, *, candidate: str, tree: str,
                     contract_root=DRIVER_ROOT, contract_commit=None) -> list[str] | None:
    """Checks a green landing receipt proved for exactly this commit and tree.

    Anything else -- a missing, unreadable, red, or differently bound
    receipt -- is None, and the deploy gate runs its own full selection.
    """
    try:
        root = landing_receipt_path(state_root, candidate).parent
        receipt = json.loads((root / "release-record.json").read_text())
        if not isinstance(receipt, dict):
            return None
        record_id = receipt.get("record_id")
        if not isinstance(record_id, str) or len(record_id) != 32 or any(c not in "0123456789abcdef" for c in record_id):
            return None
        if receipt != json.loads((root / "records" / (record_id + ".json")).read_text()):
            return None
        if receipt.get("gate_contract") != gate_contract_identity(contract_root, **(
                {"commit": contract_commit} if contract_commit is not None else {})):
            return None
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
    if not isinstance(receipt, dict) or receipt.get("schema") != RELEASE_RECORD_SCHEMA:
        return None
    binding, result = receipt.get("binding"), receipt.get("result")
    if not isinstance(binding, dict) or not isinstance(result, dict):
        return None
    covered = result.get("covered_checks")
    if (binding.get("head_commit") != candidate or binding.get("tree") != tree
            or receipt.get("eligible") is not True or receipt.get("push_exit_code") != 0
            or result.get("passed") is not True or result.get("exit_code") != 0
            or result.get("failed_modules") or result.get("wedged_modules")
            or not isinstance(covered, list) or not covered
            or any(not isinstance(name, str) for name in covered)
            or len(covered) != len(set(covered))):
        return None
    rows, routes = receipt.get("executed_checks"), receipt.get("qualified_test_routes")
    if (not isinstance(rows, list) or not isinstance(routes, list)
            or any(not isinstance(row, dict) or not isinstance(row.get("check"), str) for row in rows)
            or any(not isinstance(row, dict) or not isinstance(row.get("requested"), str)
                   or not isinstance(row.get("qualified_check"), str) for row in routes)):
        return None
    proved = {row["check"] for row in rows
              if row.get("passed") is True and row.get("exit_code") == 0}
    proved.update(row["requested"] for row in routes
                  if row.get("qualified_check") in proved)
    if not set(covered) <= proved:
        return None
    return list(covered)


def protected_path(path: str) -> bool:
    return path in FLOOR_MODULES or any(
        fnmatch.fnmatch(path, pattern)
        for pattern in REGISTRY["workflow.guarded_paths"].default)


def environment_identity(python: Path) -> str:
    """Conservative identity for the scrubbed local proof environment."""
    executables = []
    for path in (python, Path("/usr/bin/git"), Path("/usr/bin/sandbox-exec"),
                 *(directory / name for directory in (
                     Path("/opt/homebrew/opt/postgresql@18/bin"),
                     Path("/usr/local/opt/postgresql@18/bin"), Path("/usr/lib/postgresql/18/bin"),
                     Path(shutil.which("initdb") or "/missing/initdb").parent)
                   for name in ("initdb", "postgres", "pg_ctl", "pg_dump", "pg_restore"))):
        try:
            stat = path.stat()
            executables.append((str(path.resolve()), stat.st_size, stat.st_mtime_ns))
        except OSError:
            executables.append((str(path), "missing"))
    value = {
        "contract": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "selection_inputs": [(str(path.relative_to(DRIVER_ROOT)), hashlib.sha256(path.read_bytes()).hexdigest())
                             for path in sorted({DRIVER_ROOT / "agentos/architecture_modules.json",
                                                 DRIVER_ROOT / "agentos/policy.py",
                                                 DRIVER_ROOT / "agentos/test_impact.py",
                                                 DRIVER_ROOT / "agentos/architecture_contract.py",
                                                 DRIVER_ROOT / "tools/release_gate.py",
                                                 DRIVER_ROOT / "tests/gate_manifest.json",
                                                 *(DRIVER_ROOT / path for path in disposable_command_proofs(DRIVER_ROOT)),
                                                 *(DRIVER_ROOT / "tests").glob("*.py")})],
        "platform": platform.platform(), "executables": executables,
        "path": os.environ.get("PATH", os.defpath),
        "developer": os.environ.get("DEVELOPER_DIR"),
        "dependencies": (sorted((dist.metadata.get("Name", ""), dist.version)
                                for dist in importlib.metadata.distributions())
                         if python.absolute() == Path(sys.executable).absolute() else
                         json.loads(subprocess.check_output([str(python), "-c",
                             "import importlib.metadata as m,json; "
                             "print(json.dumps(sorted((d.metadata.get('Name',''), d.version) for d in m.distributions())))"],
                             text=True, timeout=15))),
    }
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()
