"""Digest-bound phase engine selection and its cross-surface contract."""

import contextlib
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
from types import MappingProxyType, SimpleNamespace
import tempfile
import time
import unittest
from unittest import mock

from agentos import approval_binding, cli, mcp
from agentos.engine_health import (
    EngineCapabilityError, record_canary_event,
    record_planning_schema_event,
)
from agentos.mission import (
    MissionError, PLANNING_INELIGIBLE_ENGINES, REVIEW_INELIGIBLE_ENGINES,
    check_engine_mix_request, engine_mix_request, mission_digest, mission_engine_mix,
    validate_mission_payload,
)
from agentos.oracle.planner import Planner
from agentos.oracle.transport import (
    CLAUDE_ORACLE_HIGH_EFFORT_MODEL, CLAUDE_ORACLE_MODEL, CODEX_ORACLE_MODEL,
    ClaudeOracleTransport,
    CodexOracleTransport, OracleTurn,
)
from agentos.roles import snapshot_role
from agentos import payment_routes
from agentos.payment_routes import (
    engine_route, mission_payment_view, route_needs_consent, split_by_consent)
from agentos.server import cockpit_fleet_projection
from agentos.errors import ServiceError
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


_BROWSER_SPEC = importlib.util.spec_from_file_location(
    "verify_engine_mixer_browser", Path("tools/verify_engine_mixer_browser.py"))
_BROWSER = importlib.util.module_from_spec(_BROWSER_SPEC)
assert _BROWSER_SPEC.loader is not None
_BROWSER_SPEC.loader.exec_module(_BROWSER)


def bind_launch_approval(case, service, payload):
    """Give a mocked service the bound approval Answer that launch consumes.

    _start_run_admitted revalidates the newest approval Answer for the exact
    mission (approval_binding.require_launch); a mocked graph cannot answer
    that search, so the Answer is supplied directly in the shape approve()
    records. The revocation check is an indexed read since 1343ed80, which a
    mocked graph cannot answer either, so it reports no revocation.
    """
    revoked = mock.patch("agentos.access_broker.grant_revoked", return_value=False)
    revoked.start()
    case.addCleanup(revoked.stop)
    digest = mission_digest(dict(payload))
    service._delivery_approval = mock.Mock(return_value=SimpleNamespace(
        id="answer-1", payload={
            "choice": "approve", "approver": "test", "digest": digest,
            "base_commit": payload["repository"]["base_commit"],
            approval_binding.BINDING_FIELD: approval_binding.issue(digest)}))


def proposal():
    return {"kind": "proposal", "text": "ready", "mission": {
        "goal": "ship", "outcome": "shipped", "why": "needed",
        "included_scope": ["code"], "excluded_scope": ["other"],
        "writable_paths": ["src/app.py"],
        "verification_commands": [["python3", "-m", "unittest"]],
        "network": False, "limits": {"timeout_seconds": 900, "max_files": 2,
                                      "max_diff_lines": 100},
        "delivery": {"title": "Ship"}, "success_criteria": ["works"],
        "risks": [], "size_judgment": "small-code", "executor": None,
        "planning_effort": None, "reviewer_tier": None,
    }}


class PaymentRoutesTest(unittest.TestCase):
    def setUp(self):
        self.card = {
            "schema_version": 1,
            "aggregate_token_blend": {"input": 1, "output": 3},
            "versions": [{
                "version": "test", "effective_from": "2026-01-01T00:00:00Z",
                "engine_defaults": {"grok": "priced"},
                "models": {"priced": {
                    "input_per_million_usd": 2, "output_per_million_usd": 6,
                    "source": "fixture", "pricing_basis": "published"}},
            }],
        }
        self.payload = {
            "engine": "grok", "model": "priced",
            "engine_mix": {
                "planning": "codex", "execution": "grok",
                "execution_mode": "explicit", "execution_fallback_reason": None,
                "review": "claude", "review_mode": "explicit"},
        }

    def view(self, payload=None, usage=None):
        return mission_payment_view(
            self.payload if payload is None else payload, usage,
            rate_card=self.card)

    def test_routes_follow_payment_accounts_not_rate_card_defaults(self):
        expected = {
            "codex": "provider_allowance", "claude": "provider_allowance",
            "kimi": "provider_allowance", "grok": "api_charges",
            "muse": "api_charges", "opencode": "unknown",
            "future-engine": "unknown", None: "unknown",
        }
        for engine, kind in expected.items():
            with self.subTest(engine=engine):
                self.assertEqual(engine_route(engine), {"kind": kind})

    def test_slots_auxiliary_and_all_amount_statuses(self):
        original = copy.deepcopy(self.payload)
        view = self.view()
        self.assertEqual(view["schema"], "payment-routes.v1")
        self.assertEqual(self.payload, original)
        self.assertEqual(list(view["slots"]), ["planning", "execution", "review"])
        self.assertEqual(view["auxiliary"], ["planning", "review"])
        execution = view["slots"]["execution"]
        self.assertEqual((execution["engine"], execution["model"]),
                         ("grok", "priced"))
        self.assertEqual(execution["rate_card"], {
            "amount_usd": 5.0, "status": "estimate",
            "basis": "api_equivalent_per_million_tokens"})
        for name in ("planning", "review"):
            self.assertIsNone(view["slots"][name]["model"])
            self.assertEqual(view["slots"][name]["rate_card"]["status"], "unknown")
            self.assertIsNone(view["slots"][name]["rate_card"]["amount_usd"])
        self.assertEqual(view["agentos_charges"], {
            "kind": "agentos_charges", "amount_usd": 0,
            "status": "hard_cap", "basis": "self_hosted"})
        self.assertEqual(view["infrastructure"]["status"], "unknown")
        self.assertIsNone(view["infrastructure"]["amount_usd"])
        self.assertEqual(view["cost_so_far"]["status"], "unknown")
        same = copy.deepcopy(self.payload)
        same["engine_mix"].update(execution="kimi")
        self.assertEqual(self.view(same)["auxiliary"], [])

    def test_missing_and_unpriced_models_never_use_an_engine_default(self):
        for model in (None, "unlisted"):
            with self.subTest(model=model):
                payload = {**self.payload, "model": model}
                amount = self.view(payload)["slots"]["execution"]["rate_card"]
                self.assertEqual(amount["status"], "unknown")
                self.assertIsNone(amount["amount_usd"])

    def test_legacy_mission_and_canonical_routing_model(self):
        view = self.view({"engine": "opencode"})
        self.assertEqual(view["slots"]["execution"]["engine"], "opencode")
        self.assertEqual(view["slots"]["execution"]["route"]["kind"], "unknown")
        self.assertIsNone(view["slots"]["planning"]["engine"])
        self.assertIsNone(view["slots"]["review"]["engine"])
        payload = {"engine": "grok", "routing_decision": {
            "model": "priced", "selected": {"executor": "grok"}}}
        self.assertEqual(self.view(payload)["slots"]["execution"]["model"], "priced")

    def test_observed_cost_requires_complete_finite_usage(self):
        for usage in (None, {}, {"observed_cost_usd": 4, "complete": False},
                      {"observed_cost_usd": None, "complete": True},
                      {"observed_cost_usd": float("nan"), "complete": True}):
            with self.subTest(usage=usage):
                cost = self.view(usage=usage)["cost_so_far"]
                self.assertEqual(cost["status"], "unknown")
                self.assertIsNone(cost["amount_usd"])
        for value in (0, 4.25):
            cost = self.view(usage={
                "observed_cost_usd": value, "complete": True})["cost_so_far"]
            self.assertEqual(cost["amount_usd"], value)
            self.assertEqual(cost["status"], "monitor")

class EngineMixerTest(unittest.TestCase):
    def canonical(self, request=None):
        conversation = SimpleNamespace(payload={
            "engine": "codex", "engine_mix": request or engine_mix_request(
                planning="codex", execution="claude", review="reviewer"),
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        return Planner._canonical_mission(None, conversation, proposal())

    def test_degraded_recommendation_suppresses_fallback_annotation(self):
        # The 2026-08-18 outage shape: every routing candidate quota-dark,
        # so the router's recommended executor degrades to the fallback
        # engine itself while resolution still reports winning_rule
        # deterministic-fallback. The mix must then be plain AUTO with no
        # fallback reason — auto_fallback with recommended == selected (or
        # any reason under explicit mode) fails validate_mission and took
        # every submit_spec down with HTTP 500.
        probe = SimpleNamespace(payload={
            "engine": "planner-only",
            "engine_mix": engine_mix_request(planning="planner-only"),
            "available_execution_engines": ["adapter-only"],
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        recommended = Planner._canonical_mission(
            SimpleNamespace(graph=None, execution_engines={"adapter-only"}),
            probe, proposal())["routing"]["recommended"]["executor"]
        conversation = SimpleNamespace(payload={
            **probe.payload,
            "available_execution_engines": [recommended],
        })
        mission = Planner._canonical_mission(
            SimpleNamespace(graph=None, execution_engines={recommended}),
            conversation, proposal())
        self.assertEqual(mission["engine"], recommended)
        self.assertEqual(
            mission["routing"]["recommended"]["executor"], recommended)
        self.assertEqual(mission["engine_mix"]["execution_mode"], "auto")
        self.assertIsNone(
            mission["engine_mix"]["execution_fallback_reason"])
        self.assertEqual(validate_mission_payload(mission), [])

    def test_explicit_mix_is_canonical_valid_and_digest_bound(self):
        mission = self.canonical()
        self.assertEqual(mission["engine"], "claude")
        self.assertEqual(mission["engine_mix"], {
            "planning": "codex", "execution": "claude",
            "execution_mode": "explicit", "execution_fallback_reason": None,
            "review": "reviewer",
            "review_mode": "explicit",
        })
        self.assertEqual(validate_mission_payload(mission), [])
        changed = copy.deepcopy(mission)
        changed["engine_mix"]["planning"] = "claude"
        self.assertNotEqual(mission_digest(changed), mission_digest(mission))

    def test_tampered_executor_and_reviewer_are_rejected(self):
        mission = self.canonical()
        mission["engine_mix"]["execution"] = "codex"
        self.assertIn("invalid:engine_mix.execution_engine_mismatch",
                      validate_mission_payload(mission))
        mission = self.canonical()
        mission["engine_mix"]["review"] = "claude"
        self.assertIn("invalid:engine_mix.review_matches_execution",
                      validate_mission_payload(mission))

    def test_invalid_requests_fail_before_planning(self):
        available = {"codex", "claude", "grok", "opencode", "kimi", "muse"}
        for request, code in (
            (engine_mix_request(planning="missing"),
             "engine_mix.unknown_planning_engine"),
            (engine_mix_request(planning="codex", execution="missing"),
             "engine_mix.unknown_execution_engine"),
            (engine_mix_request(planning="codex", review="grok"),
             "engine_mix.review_ineligible"),
            (engine_mix_request(planning="codex", execution="claude", review="claude"),
             "engine_mix.review_matches_execution"),
        ):
            with self.assertRaises(MissionError) as caught:
                check_engine_mix_request(request, oracle_engines=available,
                                         execution_engines=available)
            self.assertEqual(caught.exception.code, code)

    def test_mission_validation_rejects_every_review_ineligible_engine(self):
        # The one shared authority (mission.REVIEW_INELIGIBLE_ENGINES) must
        # reject Grok, Kimi, Muse, and OpenCode as explicit reviewers — not
        # just Grok.
        self.assertEqual(
            set(REVIEW_INELIGIBLE_ENGINES), {"grok", "opencode", "kimi", "muse"})
        available = {"codex", "claude", "grok", "opencode", "kimi", "muse"}
        for engine in REVIEW_INELIGIBLE_ENGINES:
            with self.subTest(engine=engine):
                with self.assertRaises(MissionError) as caught:
                    check_engine_mix_request(
                        engine_mix_request(planning="codex", review=engine),
                        oracle_engines=available, execution_engines=available)
                self.assertEqual(
                    caught.exception.code, "engine_mix.review_ineligible")

    def test_legacy_request_defaults_both_later_phases_to_auto(self):
        self.assertEqual(engine_mix_request(planning="codex"), {
            "planning": "codex", "execution": "auto", "review": "auto"})

    def test_text_directed_executor_overrides_advisory_route(self):
        proposed = proposal()
        proposed["mission"]["size_judgment"] = "large-code"
        proposed["mission"]["executor"] = "codex"
        conversation = SimpleNamespace(payload={
            "engine": "codex",
            "engine_mix": engine_mix_request(planning="codex", execution="auto"),
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        mission = Planner._canonical_mission(None, conversation, proposed)
        self.assertEqual(mission["engine"], "codex")
        self.assertEqual(mission["engine_mix"]["execution"], "codex")
        self.assertEqual(mission["engine_mix"]["execution_mode"], "explicit")
        self.assertEqual(mission["routing"]["selected"]["executor"], "codex")
        self.assertEqual(mission["routing"]["recommended"]["executor"], "claude")
        self.assertTrue(mission["routing"]["overrides"]["executor"])
        self.assertEqual(validate_mission_payload(mission), [])

    def test_auto_execution_without_text_directive_uses_policy(self):
        proposed = proposal()
        base = {
            "engine": "codex",
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        }
        omitted = Planner._canonical_mission(
            None, SimpleNamespace(payload={**base,
                "engine_mix": engine_mix_request(planning="codex")}),
            copy.deepcopy(proposed))
        literal = Planner._canonical_mission(
            None, SimpleNamespace(payload={**base,
                "engine_mix": engine_mix_request(
                    planning="codex", execution="auto")}),
            copy.deepcopy(proposed))
        self.assertEqual(omitted["engine"], literal["engine"])
        self.assertEqual(omitted["engine"],
                         omitted["routing"]["recommended"]["executor"])
        self.assertEqual(omitted["engine_mix"]["execution_mode"], "auto")
        self.assertFalse(omitted["routing"]["overrides"]["executor"])

    def test_explicit_cockpit_executor_outranks_oracle_directive(self):
        proposed = proposal()
        proposed["mission"]["executor"] = "codex"
        conversation = SimpleNamespace(payload={
            "engine": "codex",
            "engine_mix": engine_mix_request(
                planning="codex", execution="claude", review="reviewer"),
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        mission = Planner._canonical_mission(None, conversation, proposed)
        self.assertEqual(mission["engine"], "claude")
        self.assertEqual(mission["routing"]["selected"]["executor"], "claude")
        self.assertTrue(mission["routing"]["overrides"]["executor"])
        self.assertEqual(mission["engine_mix"]["execution_mode"], "explicit")
        self.assertEqual(validate_mission_payload(mission), [])

    def test_auto_executor_falls_back_only_to_configured_adapter(self):
        conversation = SimpleNamespace(payload={
            "engine": "planner-only",
            "engine_mix": engine_mix_request(planning="planner-only"),
            "available_execution_engines": ["adapter-only"],
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        planner = SimpleNamespace(graph=None, execution_engines={"adapter-only"})
        mission = Planner._canonical_mission(planner, conversation, proposal())
        mix = mission["engine_mix"]
        self.assertEqual(mission["engine"], "adapter-only")
        self.assertEqual(mix["execution_mode"], "auto_fallback")
        self.assertIn(mission["routing"]["recommended"]["executor"],
                      mix["execution_fallback_reason"])
        self.assertIn("adapter-only", mix["execution_fallback_reason"])
        self.assertFalse(mission["routing"]["overrides"]["executor"])
        self.assertEqual(validate_mission_payload(mission), [])

        tampered = copy.deepcopy(mission)
        tampered["engine_mix"]["execution_mode"] = "auto"
        self.assertIn("invalid:routing.default", validate_mission_payload(tampered))
        tampered = copy.deepcopy(mission)
        tampered["engine_mix"]["review_mode"] = "auto_fallback"
        self.assertIn("invalid:engine_mix.review_mode",
                      validate_mission_payload(tampered))

    def test_old_conversation_cannot_restore_a_now_disabled_executor(self):
        conversation = SimpleNamespace(payload={
            "engine": "codex",
            "engine_mix": engine_mix_request(planning="codex"),
            "available_execution_engines": ["claude", "codex"],
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        mission = Planner._canonical_mission(
            SimpleNamespace(graph=None, execution_engines={"codex"}),
            conversation, proposal())
        self.assertEqual(mission["engine"], "codex")
        self.assertNotEqual(mission["engine"], "claude")

    def test_old_explicit_executor_is_rejected_after_it_is_disabled(self):
        conversation = SimpleNamespace(payload={
            "engine": "codex",
            "engine_mix": engine_mix_request(
                planning="codex", execution="claude"),
            "available_execution_engines": ["claude", "codex"],
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        with self.assertRaises(MissionError) as caught:
            Planner._canonical_mission(
                SimpleNamespace(graph=None, execution_engines={"codex"}),
                conversation, proposal())
        self.assertEqual(
            caught.exception.code, "routing.owner_engine_unavailable")

    def test_approved_disabled_engine_parks_once_without_dispatch_failure(self):
        service = MissionService.__new__(MissionService)
        service.engines = {"codex": object()}
        service.engine_capabilities = mock.Mock(return_value={
            "claude": {
                "state": "disabled",
                "eligibility": {"admission": False},
            },
        })
        service.graph = mock.Mock()
        service.graph.neighbors.return_value = []
        payload = {"engine": "claude",
                   "repository": {"root": "/repo", "base_commit": "abc"}}
        service.graph.require.return_value = SimpleNamespace(payload=payload)
        bind_launch_approval(self, service, payload)
        blocker = "queued: engine claude disabled or unavailable"
        service._admission_assessment = mock.Mock(return_value=SimpleNamespace(
            blocker=blocker, health_blocked=True,
            running_by_host=MappingProxyType({})))
        # First read sees the not-yet-parked row; every later read (the
        # count varies with claim/reroute bookkeeping) sees the parked one.
        fresh_rows = iter([{"state": "APPROVED", "blocked_reason": None}])
        service._mission_row = mock.Mock(side_effect=lambda mission_id: next(
            fresh_rows, {"state": "APPROVED", "blocked_reason": blocker}))
        service._cursor_for = mock.Mock(
            return_value=SimpleNamespace(version=0))
        service._observe = mock.Mock()
        service._enter_queue = mock.Mock()
        service.show = mock.Mock(return_value={
            "state": "APPROVED", "blocked_reason": blocker})

        first = service._start_run_admitted(mission_id="mission-1")
        second = service._start_run_admitted(mission_id="mission-1")

        self.assertEqual(first["blocked_reason"], blocker)
        self.assertEqual(second["blocked_reason"], blocker)
        service._observe.assert_called_once()
        service._enter_queue.assert_called_once()

    def test_unknown_disabled_engine_is_stable_startup_error(self):
        with mock.patch.dict(
                os.environ, {"AGENTOS_DISABLED_ENGINES": "claude,typo"},
                clear=True):
            with self.assertRaises(EngineCapabilityError) as caught:
                cli.build_service()
        self.assertEqual(caught.exception.code, "engine.disabled.unknown")
        self.assertEqual(caught.exception.detail, "typo")

    def test_auto_executor_preserves_explicit_reviewer_independence(self):
        conversation = SimpleNamespace(payload={
            "engine": "claude",
            "engine_mix": engine_mix_request(
                planning="claude", execution="auto", review="codex"),
            "available_execution_engines": ["claude", "codex"],
            "repository": {"root": "/repo", "slug": "btmerr/agent-os-v1",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        proposed = proposal()
        proposed["mission"]["planning_effort"] = "high"
        mission = Planner._canonical_mission(
            SimpleNamespace(graph=None, execution_engines={"claude", "codex"}),
            conversation, proposed)

        self.assertEqual(mission["engine"], "claude")
        self.assertEqual(mission["engine_mix"]["execution_mode"], "auto_fallback")
        self.assertEqual(mission["engine_mix"]["review"], "codex")
        self.assertTrue(mission["routing"]["overrides"]["planning_effort"])
        self.assertFalse(mission["routing"]["overrides"]["reviewer_tier"])
        self.assertFalse(mission["routing"]["overrides"]["executor"])
        self.assertEqual(validate_mission_payload(mission), [])

    def test_auto_executor_without_independent_adapter_fails_pre_planning(self):
        with self.assertRaises(MissionError) as caught:
            check_engine_mix_request(
                engine_mix_request(planning="codex", review="codex"),
                oracle_engines={"codex"}, execution_engines={"codex"})
        self.assertEqual(caught.exception.code,
                         "engine_mix.review_matches_execution")

    def test_auto_fallback_executor_is_the_adapter_start_run_launches(self):
        conversation = SimpleNamespace(payload={
            "engine": "planner-only",
            "engine_mix": engine_mix_request(planning="planner-only"),
            "available_execution_engines": ["adapter-only"],
            "repository": {"root": "/repo", "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "abc"},
            "execution_role": snapshot_role(phase="execution"),
        })
        mission = Planner._canonical_mission(
            SimpleNamespace(graph=None, execution_engines={"adapter-only"}),
            conversation, proposal())
        node = SimpleNamespace(payload=mission)
        service = MissionService.__new__(MissionService)
        service.engines = {"adapter-only": SimpleNamespace(prompt_note="")}
        from agentos.runner.remote import local_platform
        service.local_platform = local_platform()
        service.graph = mock.Mock()
        service.graph.require.return_value = node
        service.graph.neighbors.return_value = []
        bind_launch_approval(self, service, mission)
        service._mission_row = mock.Mock(return_value={"state": "APPROVED"})
        assessment = SimpleNamespace(
            blocker=None, running_by_host=MappingProxyType({}))
        service._admission_assessment = mock.Mock(return_value=assessment)
        service._eligible_remote = mock.Mock(return_value=None)
        service._withdraw_engine_reroute_decisions = mock.Mock()
        service._reserve_mission_launch = mock.Mock(
            return_value=({"reservation_id": "res-1", "run_id": "run-1"}, True))
        service._resolve_launch_claim = mock.Mock()
        service._resolve_mission_launch = mock.Mock()
        service._leave_queue = mock.Mock()
        service._cursor_for = mock.Mock(
            return_value=SimpleNamespace(version=0))
        manager = mock.Mock()
        manager.allocate.return_value = SimpleNamespace(worktree_path="/worktree")
        service._worktree_manager = mock.Mock(return_value=manager)
        service._launch_engine = mock.Mock(return_value=SimpleNamespace(id="run-1"))
        service._event = mock.Mock()
        service.show = mock.Mock(return_value={"state": "RUNNING"})

        self.assertEqual(service.start_run(mission_id="mission-1")["state"],
                         "RUNNING")
        service._eligible_remote.assert_called_once_with(
            "adapter-only", assessment.running_by_host,
            exclude=frozenset(), platform_requirement=None, only=None)
        launched = service._launch_engine.call_args.kwargs["payload"]
        self.assertEqual(launched["engine"], "adapter-only")
        self.assertEqual(launched["engine_mix"]["execution_mode"],
                         "auto_fallback")
        self.assertIn(launched["routing"]["recommended"]["executor"],
                      launched["engine_mix"]["execution_fallback_reason"])
        self.assertIn("adapter-only", launched["engine_mix"][
            "execution_fallback_reason"])

    def test_stub_service_capabilities_record_quota_graph_degradation(self):
        service = MissionService.__new__(MissionService)
        service.engines = {"adapter-only": object()}
        service.transports = {}
        service.graph = mock.Mock()

        capability = service.engine_capabilities(now=100.0)["adapter-only"]

        self.assertEqual(capability["quota"]["state"], "unknown")
        self.assertEqual(capability["quota"]["consultation"], {
            "schema_version": "engine-capability-degradation.v1",
            "state": "degraded",
            "reason_code": "quota_graph_unavailable",
            "source": "service_without_graph",
        })

    def test_cli_forwards_mix_for_new_and_queued_ideas(self):
        service = mock.Mock()
        service.new_idea.return_value = {"ok": True}
        service.plan_queued_idea.return_value = {"ok": True}
        # An empty state root: the ambient one may be fenced by a handover.
        state = self.enterContext(tempfile.TemporaryDirectory())
        with mock.patch("agentos.cli.build_service", return_value=service), \
             mock.patch("agentos.cli.state_root", return_value=Path(state)), \
             mock.patch("builtins.print"):
            self.assertEqual(cli.main([
                "idea", "ship", "--repo", "/repo", "--engine", "codex",
                "--execute", "claude", "--review", "reviewer",
            ]), 0)
            self.assertEqual(cli.main([
                "plan-queued", "idea-1", "--engine", "claude",
                "--execute", "codex", "--review", "reviewer",
            ]), 0)
        self.assertEqual(service.new_idea.call_args.kwargs["execution_engine"],
                         "claude")
        self.assertEqual(service.new_idea.call_args.kwargs["review_engine"],
                         "reviewer")
        self.assertEqual(service.plan_queued_idea.call_args.kwargs[
            "execution_engine"], "codex")
        self.assertEqual(service.plan_queued_idea.call_args.kwargs[
            "review_engine"], "reviewer")

    def test_mcp_builds_phase_mix_request_body(self):
        arguments = {"text": "ship", "repo_root": "/repo", "engine": "codex",
                     "execution_engine": "claude", "review_engine": "reviewer"}
        with mock.patch.dict(os.environ, {
                "AGENTOS_AGENT_TOKEN": "token", "AGENTOS_BASE_URL": "http://agent"}):
            request = mcp._request_for(mcp.TOOLS_BY_NAME["submit_idea"], arguments)
        self.assertEqual(request.full_url, "http://agent/api/agent/v1/ideas")
        self.assertEqual(json.loads(request.data), arguments)

    def test_explicit_reviewer_is_first_without_removing_fallbacks(self):
        # Independent reviewers lead the chain; the run's own vendor stays
        # appended as the recorded last resort (restored by 2961fbbb after
        # missions died all_reviewers_failed without it). It is consulted
        # only when every independent transport fails.
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name)
            for name in ("codex", "claude", "other")
        }
        service.engines = {name: object() for name in service.transports}
        service.graph = object()
        service.engine_capabilities = lambda: {
            name: {"eligibility": {"automatic_routing": True}}
            for name in service.transports
        }
        ordered = service._review_transports("codex", preferred="other")
        self.assertEqual([item.engine_id for item in ordered],
                         ["other", "claude", "codex"])

    def test_review_routing_omits_unready_preferred_and_keeps_fallbacks(self):
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name)
            for name in ("codex", "claude", "other")
        }
        service.engines = {
            name: object() for name in service.transports if name != "claude"}
        service.graph = object()
        service.engine_capabilities = lambda: {
            "codex": {"eligibility": {"automatic_routing": True}},
            "claude": {"eligibility": {"automatic_routing": False}},
            "other": {"eligibility": {"automatic_routing": True}},
        }
        ordered = service._review_transports("codex", preferred="claude")
        self.assertEqual([item.engine_id for item in ordered],
                         ["other", "codex"])

    def test_runtime_review_chain_excludes_all_four_ineligible_engines(self):
        # No transport-local flags, no engine-specific literal: only
        # mission.REVIEW_INELIGIBLE_ENGINES decides exclusion here.
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name)
            for name in ("codex", "claude", "grok", "opencode", "kimi", "muse")
        }
        service.engines = {name: object() for name in service.transports}
        service.graph = object()
        service.engine_capabilities = lambda: {
            name: {"eligibility": {"automatic_routing": True}}
            for name in service.transports
        }
        for transport in service.transports.values():
            self.assertFalse(hasattr(transport, "independent_review_eligible"))
        ordered = [item.engine_id for item in service._review_transports("codex")]
        self.assertNotIn("grok", ordered)
        self.assertNotIn("opencode", ordered)
        self.assertNotIn("kimi", ordered)
        self.assertNotIn("muse", ordered)
        # claude independently, then the executor's own vendor as the
        # recorded last resort; the four ineligible engines never appear.
        self.assertEqual(ordered, ["claude", "codex"])

    def test_cross_vendor_required_keeps_same_vendor_tail_behind_independents(self):
        # review.cross_vendor_required strengthens ordering only: it never
        # converts the recorded same-vendor last resort into
        # all_reviewers_failed (restored by 2961fbbb). Independents always
        # lead; the tail is consulted only when they all fail.
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name) for name in ("codex", "claude")
        }
        service.engines = {name: object() for name in service.transports}
        service.graph = object()
        service.engine_capabilities = lambda: {
            name: {"eligibility": {"automatic_routing": True}}
            for name in service.transports
        }
        with mock.patch("agentos.service.policy_mod.get_bool", return_value=True):
            ordered = service._review_transports("codex")
        self.assertEqual([item.engine_id for item in ordered],
                         ["claude", "codex"])
        high = service._review_transports("codex", allow_same_vendor=False)
        self.assertEqual([item.engine_id for item in high], ["claude"])

    def test_cross_vendor_required_keeps_same_vendor_as_last_resort_when_none_ready(self):
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name) for name in ("codex", "claude")
        }
        service.engines = {name: object() for name in service.transports}
        service.graph = object()
        service.engine_capabilities = lambda: {
            "codex": {"eligibility": {"automatic_routing": True}},
            "claude": {"eligibility": {"automatic_routing": False}},
        }
        with mock.patch("agentos.service.policy_mod.get_bool", return_value=True):
            ordered = service._review_transports("codex")
        self.assertEqual([item.engine_id for item in ordered], ["codex"])
        self.assertEqual(
            service._review_transports("codex", allow_same_vendor=False), [])

    def test_cross_vendor_not_required_preserves_same_vendor_tail(self):
        service = MissionService.__new__(MissionService)
        service.transports = {
            name: SimpleNamespace(engine_id=name) for name in ("codex", "claude")
        }
        service.engines = {name: object() for name in service.transports}
        service.graph = object()
        service.engine_capabilities = lambda: {
            name: {"eligibility": {"automatic_routing": True}}
            for name in service.transports
        }
        with mock.patch("agentos.service.policy_mod.get_bool", return_value=False):
            ordered = service._review_transports("codex")
        self.assertEqual([item.engine_id for item in ordered], ["claude", "codex"])

    def _git_repo(self, tmp):
        repo = Path(tmp) / "repo"
        repo.mkdir()
        run = lambda *args: subprocess.run(
            ["git", *args], cwd=repo, check=True, capture_output=True, text=True)
        run("init", "-q")
        run("config", "user.name", "t")
        run("config", "user.email", "t@t")
        (repo / "README.md").write_text("hi")
        run("add", "-A")
        run("commit", "-qm", "init")
        return repo

    def test_cockpit_labels_requested_overrides_and_keeps_responsive_contract(self):
        web = Path("agentos/web/app.js").read_text()
        css = Path("agentos/web/style.css").read_text()
        html = Path("agentos/web/index.html").read_text()
        self.assertIn('value !== "auto"', web)
        self.assertIn('esc(engineMixText(job.meta.engine_mix))', web)
        self.assertIn('esc(engineMixText(conversation.engine_mix))', web)
        self.assertIn('"Planning not recorded"', web)
        self.assertIn('"Execution automatic"', web)
        self.assertIn('"Review independent order"', web)
        self.assertNotIn('value || "?"', web)
        for control in ("idea-engine", "idea-execute", "idea-review"):
            self.assertIn(f'id="{control}"', html)
        self.assertIn("grid-template-columns:repeat(3,minmax(0,1fr))", css)
        self.assertIn(".engine-mixer { grid-template-columns:1fr; }", css)
        self.assertIn("min-height:44px", css)

    def test_browser_proof_readme_assigns_the_external_operator_check(self):
        readme = Path("docs/design/engine-mixer-proof/README.md").read_text()
        self.assertIn("python3 tools/verify_engine_mixer_browser.py", readme)
        self.assertIn("1440x900", readme)
        self.assertIn("390x844", readme)
        self.assertIn("180-second timeout", readme)
        self.assertIn("supervising operator", readme)
        self.assertIn("ui-surface-parity", readme)
        self.assertIn("not an executor verification command", readme)


def _replayed_claude(reply):
    """Patch the subprocess boundary with one replayed Claude result event
    and the credential boundary with a deterministic absent credential;
    every launched argv is appended to the returned list. Entering the
    returned context yields the credential mock; both patches end on exit."""
    launched = []

    def run_streaming(argv, **kwargs):
        launched.append(list(argv))
        return (json.dumps({"type": "result", "result": reply,
                            "session_id": "s"}), 0, "")

    @contextlib.contextmanager
    def boundary():
        with mock.patch("agentos.oracle.transport._claude_oauth_token",
                        return_value=None) as credential, mock.patch(
                "agentos.oracle.transport._run_streaming",
                side_effect=run_streaming):
            yield credential

    return launched, boundary()


def _requested_models(launched):
    return [argv[argv.index("--model") + 1] for argv in launched]


def _library_review(service):
    """Run the real Library review consumer over a disposable bundle and a
    replayed Claude reply; returns (launched argv list, result, credential
    boundary mock)."""
    from agentos.library_agent_review import run_review
    bundle = {"material_id": "m", "source_key": "k", "evidence": [
        {"id": "source", "kind": "source", "text": "plan"}],
        "related_work": []}
    from agentos.library_drafts import FIELDS
    # The reply envelope has required a cited draft since 22d4c200 (2026-10-24).
    reply = {"disposition": "deferred", "reason": "check",
             "claims": [{"text": "plan", "evidence_ids": ["source"]}],
             "remaining_work": "check", "uncertainties": [],
             "related_ids": [],
             "draft": {"fields": {name: "" for name in FIELDS}, "sources": [], "unknowns": []}}
    launched, boundary = _replayed_claude(json.dumps(reply))
    with boundary as credential, mock.patch(
            "agentos.library_agent_review_jobs.require_reviewer"), \
            mock.patch("agentos.library_review_http.current_document",
                       return_value={"source_key": "k"}):
        result = run_review(
            service, SimpleNamespace(scope=SimpleNamespace(principal="p")),
            {"actor": "p", "bundle": bundle, "review_base": None}, "job", None)
    return launched, result, credential


class ReviewModelFloorTest(unittest.TestCase):
    """Oracle model floor: a defaulted Claude invocation requests
    claude-opus-5-5 at every planning effort (owner, 2026-10-30) and a
    captured Codex invocation requests gpt-6-astra, with no explicit per-turn
    override required. Explicit pins stay exact at every effort."""

    def test_claude_review_turn_requests_opus_five_five(self):
        self.assertEqual(CLAUDE_ORACLE_MODEL, "claude-opus-5-5")
        launched, boundary = _replayed_claude("ok")
        with boundary:
            ClaudeOracleTransport(executable=Path("/fake/claude")).run_turn(
                prompt="review this diff", workdir=Path("/tmp"))
        self.assertEqual(_requested_models(launched), ["claude-opus-5-5"])

    def test_default_claude_turn_uses_opus_at_every_effort(self):
        self.assertEqual(CLAUDE_ORACLE_HIGH_EFFORT_MODEL, "claude-opus-5-5")
        launched, boundary = _replayed_claude("ok")
        with boundary:
            default = ClaudeOracleTransport(executable=Path("/fake/claude"))
            for effort in ("high", "medium", "low", None):
                default.run_turn(prompt="plan", workdir=Path("/tmp"),
                                 reasoning_effort=effort)
            pinned = ClaudeOracleTransport(
                executable=Path("/fake/claude"), model=CLAUDE_ORACLE_MODEL)
            pinned.run_turn(prompt="plan", workdir=Path("/tmp"),
                            reasoning_effort="high")
            default.run_turn(prompt="plan", workdir=Path("/tmp"),
                             reasoning_effort="high", model="claude-opus-5")
        self.assertEqual(_requested_models(launched), [
            "claude-opus-5-5", "claude-opus-5-5", "claude-opus-5-5",
            "claude-opus-5-5", "claude-opus-5-5", "claude-opus-5"])
        self.assertEqual(default.model, "claude-opus-5-5")

    def test_explicit_constructor_and_turn_pins_keep_exact_models(self):
        launched, boundary = _replayed_claude("ok")
        pins = ("claude-opus-5", "claude-fable-5", "claude-fable-5-1")
        with boundary:
            for pin in pins:
                ClaudeOracleTransport(
                    executable=Path("/fake/claude"), model=pin,
                ).run_turn(prompt="plan", workdir=Path("/tmp"))
            default = ClaudeOracleTransport(executable=Path("/fake/claude"))
            for pin in pins:
                default.run_turn(prompt="plan", workdir=Path("/tmp"), model=pin)
            pinned = ClaudeOracleTransport(
                executable=Path("/fake/claude"), model="claude-opus-5")
            pinned.run_turn(prompt="plan", workdir=Path("/tmp"),
                            model="claude-fable-5-1")
        self.assertEqual(_requested_models(launched), [
            "claude-opus-5", "claude-fable-5", "claude-fable-5-1",
            "claude-opus-5", "claude-fable-5", "claude-fable-5-1",
            "claude-fable-5-1"])

    def _assert_isolated_launches(self, credential, launched):
        """Each captured invocation read only the replayed absent credential,
        and the fixture restored the real credential boundary on exit."""
        from agentos.oracle import transport as transport_module
        self.assertTrue(launched)
        self.assertEqual(credential.call_count, len(launched))
        self.assertIsNot(transport_module._claude_oauth_token, credential)
        self.assertNotIsInstance(transport_module._run_streaming, mock.Mock)

    def test_library_review_keeps_an_older_configured_pin(self):
        launched, result, _ = _library_review(SimpleNamespace(
            state_root=None, transports={"claude": ClaudeOracleTransport(
                executable=Path("/fake/claude"), model="claude-opus-5")}))
        self.assertEqual(result["model"], "claude-opus-5")
        self.assertEqual(_requested_models(launched), ["claude-opus-5"])

    def test_codex_turn_requests_astra_and_preserves_explicit_overrides(self):
        self.assertEqual(CODEX_ORACLE_MODEL, "gpt-6-astra")
        stdout = "\n".join([
            json.dumps({"type": "thread.started", "thread_id": "th1"}),
            json.dumps({"type": "item.completed", "item": {
                "type": "agent_message", "text": "ok"}}),
            json.dumps({"type": "turn.completed", "usage": {"total_tokens": 5}}),
        ])

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {}, clear=True), mock.patch(
                "agentos.oracle.transport._run_streaming",
                return_value=(stdout, 0, "")) as launch:
            for constructor, override, expected in (
                ({}, None, "gpt-6-astra"),
                ({"model": "gpt-6.1-sol"}, None, "gpt-6.1-sol"),
                ({}, "gpt-6.1-sol", "gpt-6.1-sol"),
                ({"model": "gpt-6-astra"}, "gpt-5.6-luna", "gpt-5.6-luna"),
            ):
                with self.subTest(constructor=constructor, override=override):
                    transport = CodexOracleTransport(
                        executable=Path("/fake/codex"), **constructor)
                    transport.run_turn(prompt="plan this change", workdir=Path(tmp),
                                       model=override)
                    argv = launch.call_args.args[0]
                    self.assertEqual(argv[argv.index("--model") + 1], expected)
                    self.assertIn('model_reasoning_effort="high"', argv)


class BrowserRunnerContractTest(unittest.TestCase):
    def test_capture_uses_180_second_timeout_and_retries_one_timeout(self):
        success = subprocess.CompletedProcess([], 0)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
                _BROWSER.subprocess, "run",
                side_effect=[subprocess.TimeoutExpired(["chrome"], 180), success],
        ) as run:
            result, _elapsed, attempts = _BROWSER.capture(
                ["chrome"], "file:///fixture", Path(root) / "proof.png",
                Path(root), "mobile-invalid",
            )
        self.assertIs(result, success)
        self.assertEqual(attempts, 2)
        self.assertEqual(run.call_count, 2)
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list],
                         [180, 180])
        commands = [call.args[0] for call in run.call_args_list]
        self.assertNotEqual(commands[0][1], commands[1][1])

    def test_failed_retry_names_capture_and_both_failures(self):
        failed = subprocess.CompletedProcess([], 9)
        with tempfile.TemporaryDirectory() as root, mock.patch.object(
                _BROWSER.subprocess, "run",
                side_effect=[subprocess.TimeoutExpired(["chrome"], 180), failed],
        ):
            with self.assertRaisesRegex(
                    RuntimeError, "desktop-populated.*attempt 1.*attempt 2"):
                _BROWSER.capture(
                    ["chrome"], "file:///fixture", Path(root) / "proof.png",
                    Path(root), "desktop-populated",
                )


class EngineMixerServiceTest(NativeGraphCase):
    """Engine-mix choices, fleet, admission and decision cards on a native service."""

    _git_repo = EngineMixerTest._git_repo
    _assert_isolated_launches = ReviewModelFloorTest._assert_isolated_launches

    def _cli_service(self, environment):
        adapters = ("ClaudeAdapter", "CodexAdapter", "GrokAdapter",
                    "HermesAdapter", "KimiAdapter", "MuseAdapter",
                    "OpenCodeAdapter")
        root = self.configure_native_state(self.root / "cli")
        with contextlib.ExitStack() as stack:
            for adapter in adapters:
                stack.enter_context(mock.patch(
                    f"agentos.cli.{adapter}.resolve_executable",
                    return_value=Path("/bin/true")))
            stack.enter_context(mock.patch.dict(
                os.environ, {**environment, "AGENTOS_STATE_ROOT": str(root)},
                clear=True))
            stack.enter_context(mock.patch("agentos.cli.state_root", return_value=root))
            service = cli.build_service()
        self.addCleanup(service.graph.close)
        return service

    def test_approval_cards_project_the_mission_and_same_usage(self):
        service = self.make_service()
        mission = self.mission("payment-view", goal="payment view", payload={
            "engine": "grok", "model": "priced", "repository": {},
            "engine_mix": {
                "planning": "codex", "execution": "grok",
                "execution_mode": "explicit", "execution_fallback_reason": None,
                "review": "claude", "review_mode": "explicit"}})
        decision = self.graph.put_node("Decision", {
            "options": ["approve", "discard"], "title": "Approve mission",
            "evidence_pack": {"engine": "opencode"}}, {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        card = service.open_decisions()[0]
        self.assertEqual(card["payment_routes"],
                         mission_payment_view(dict(mission.payload), card["cost_so_far"]))
        self.assertEqual(card["payment_routes"]["slots"]["execution"]["engine"], "grok")
        self.assertEqual(card["payment_routes"]["cost_so_far"]["status"], "unknown")
        run = self.graph.put_node("Run", {
            "engine": "grok", "tokens": 40, "cost_usd": 1.25},
            {"creator": "test"})
        self.graph.put_edge(mission.id, run.id, "executed_as")
        usage = self.graph.put_node("Event", {
            "kind": "run.usage", "engine": "grok", "tokens": 40,
            "cost_usd": 1.25}, {"creator": "test"})
        self.graph.put_edge(run.id, usage.id, "produced")
        card = service.open_decisions()[0]
        self.assertEqual(card["payment_routes"]["cost_so_far"]["amount_usd"],
                         card["cost_so_far"]["observed_cost_usd"])
        self.assertEqual(card["payment_routes"]["cost_so_far"]["status"], "monitor")
        with mock.patch("agentos.service.mission_usage", side_effect=ValueError):
            card = service.open_decisions()[0]
        self.assertIsNone(card["cost_so_far"])
        self.assertEqual(card["payment_routes"]["cost_so_far"]["status"], "unknown")
        with mock.patch("agentos.payment_routes.load_rate_card", side_effect=OSError("rate card")):
            cards = service.open_decisions()
        self.assertIsNone(cards[0]["payment_routes"], "a failed projection blanks only that field")
        self.assertEqual(cards[0]["title"], "Approve mission")

    def test_explicitly_disabled_engine_is_absent_from_runtime_and_fleet(self):
        service = self._cli_service({
            "AGENTOS_ENGINE_SLOTS": "codex=3,Claude=1",
            "AGENTOS_DISABLED_ENGINES": "claude",
        })
        self.assertNotIn("claude", service.engines)
        self.assertNotIn("claude", service.transports)
        self.assertNotIn("claude", service.engine_slots)
        self.assertIn("claude", service.engine_inventory)
        self.assertEqual(service.disabled_engines, frozenset({"claude"}))
        capability = service.engine_capabilities()["claude"]
        self.assertEqual(capability["state"], "disabled")
        self.assertEqual(capability["executable"]["state"], "available")
        self.assertEqual(service.engine_slots["codex"], 3)
        fleet = cockpit_fleet_projection(service)
        self.assertNotIn("claude", {row["engine"] for row in fleet["engines"]})

    def test_disabled_running_engine_has_truthful_fleet_and_admission(self):
        service = self.make_service(
            engines={"codex": object()}, engine_slots={"codex": 2})
        mission = self.mission("historical-run", goal="historical run", payload={
            "engine": "claude", "repository": {}})
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"))
        fleet = cockpit_fleet_projection(service)
        claude = next(row for row in fleet["engines"] if row["engine"] == "claude")
        self.assertEqual(claude["health"], "unavailable")
        self.assertEqual(claude["used_slots"], 1)
        self.assertEqual(claude["available_slots"], 0)
        self.assertEqual(claude["capacity"], 0)
        admission = service._admission_projection(mission.id, mission.payload)
        self.assertEqual(admission["status"], "queued")
        self.assertEqual(admission["kind"], "engine_unavailable")
        self.assertIn("disabled or unavailable", admission["reason"])

    def test_engine_mix_options_review_excludes_all_four_ineligible_engines(self):
        all_engines = ("codex", "claude", "grok", "opencode", "kimi", "muse")
        service = self.make_service(
            oracle_transports={name: object() for name in all_engines},
            engines={"codex": object(), "claude": object()},
            engine_inventory=set(all_engines))
        options = service.engine_mix_options()
        self.assertEqual(options["review"], ["claude", "codex"])
        self.assertEqual(set(options["review_ineligible"]),
                         {"grok", "opencode", "kimi", "muse"})

    def test_check_engine_mix_rejects_all_four_review_ineligible_engines(self):
        all_engines = ("codex", "grok", "opencode", "kimi", "muse")
        service = self.make_service(
            oracle_transports={name: object() for name in all_engines},
            engines={"codex": object()}, engine_inventory=set(all_engines))
        for engine in ("grok", "opencode", "kimi", "muse"):
            with self.subTest(engine=engine):
                with self.assertRaises(MissionError) as caught:
                    service.check_engine_mix(engine="codex", review_engine=engine)
                self.assertEqual(caught.exception.code, "engine_mix.review_ineligible")

    def test_transient_execution_choice_stays_selectable_but_parks(self):
        service = self.make_service(
            oracle_transports={"codex": object()},
            engines={"codex": object(), "claude": object()},
            engine_inventory={"codex", "claude"})
        now = time.time()
        record_canary_event(self.graph, {
            "engine": "codex", "passed": True, "latency_ms": 1, "observed_at": now})
        record_canary_event(self.graph, {
            "engine": "claude", "passed": False, "latency_ms": 1, "observed_at": now,
            "failure_kind": "nonzero_exit", "error": "bounded provider failure"})
        self.assertEqual(service.engine_mix_options()["execution"], ["claude", "codex"])
        self.assertEqual(service._planning_execution_engines(), {"codex"})
        self.assertEqual(service._planning_execution_engines().rejections, {
            "claude": "engine-unavailable:"
                      + service.engine_capabilities()["claude"]["reason_code"]})
        self.assertEqual(service._planning_execution_engines("claude"), {"claude", "codex"})
        self.assertEqual(service._planning_execution_engines("claude").rejections, {})
        conversation = self.graph.put_node(
            "Conversation", {"engine_mix": {"execution": "auto"}}, {"creator": "test"})
        service._absorb_planner_view = mock.Mock()
        with mock.patch("agentos.service.Planner") as planner:
            planner.return_value.reply.return_value = {}
            service.reply(conversation_id=conversation.id, message="continue")
        self.assertEqual(planner.call_args.kwargs["execution_engines"], {"codex"})
        mission = self.mission("park-transient", goal="park transient choice", payload={
            "engine": "claude", "repository": {"root": "/repo"}, "writable_paths": ["x"]})
        self.advance(mission.id, ("APPROVED", "approve"))
        admission = service._admission_projection(mission.id, mission.payload)
        self.assertEqual(admission["kind"], "engine_unhealthy")
        self.assertIn("bounded provider failure", admission["reason"])
        queued = service.queue_idea("ship", "/repo", "test")
        service._planning_execution_engines = mock.Mock(
            side_effect=EngineCapabilityError("no-auto-engine"))
        # Native planning runs only inside its job's claimed attempt.
        with mock.patch.object(self.graph, "_planning_attempt", SimpleNamespace(job_id="job-1")), \
                self.assertRaises(EngineCapabilityError):
            service.plan_queued_idea(queued["id"], "codex", planning_job_id="job-1")
        self.assertEqual(service.queued_ideas()[0]["idea_id"], queued["id"])

    def test_engine_mix_options_planning_eligib_excludes_declared_and_learned_ineligible(self):
        service = self.make_service(
            oracle_transports={"codex": object(), "claude": object(), "muse": object()},
            engines={"codex": object()}, engine_inventory={"codex", "claude", "muse"})
        self.assertEqual(service.engine_mix_options()["planning"], ["claude", "codex"])
        self.assertIn("muse", PLANNING_INELIGIBLE_ENGINES)
        record_planning_schema_event(self.graph, "claude", passed=False, observed_at=1.0)
        record_planning_schema_event(self.graph, "claude", passed=False, observed_at=2.0)
        self.assertEqual(service.engine_mix_options()["planning"], ["codex"])
        record_planning_schema_event(self.graph, "claude", passed=True, observed_at=3.0)
        self.assertEqual(service.engine_mix_options()["planning"], ["claude", "codex"])

    def test_check_engine_mix_planning_eligib_refuses_ineligible_engine_before_a_turn(self):
        service = self.make_service(
            oracle_transports={"codex": object(), "muse": object()},
            engines={"codex": object()}, engine_inventory={"codex", "muse"})
        with self.assertRaises(MissionError) as caught:
            service.check_engine_mix(engine="muse")
        self.assertEqual(caught.exception.code, "engine_mix.planning_ineligible")
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=1.0)
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=2.0)
        with self.assertRaises(MissionError) as caught:
            service.check_engine_mix(engine="codex")
        self.assertEqual(caught.exception.code, "engine_mix.planning_ineligible")

        with self.assertRaises(MissionError) as caught:
            check_engine_mix_request(
                engine_mix_request(planning="muse"),
                oracle_engines={"muse", "codex"}, execution_engines={"codex"})
        self.assertEqual(caught.exception.code, "engine_mix.planning_ineligible")
        # Distinct from the unrelated unknown-engine and review-ineligible codes.
        self.assertNotEqual(caught.exception.code, "engine_mix.unknown_planning_engine")
        self.assertNotEqual(caught.exception.code, "engine_mix.review_ineligible")

    def test_planning_eligib_recovers_after_planner_records_a_passing_turn(self):
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=1.0)
        record_planning_schema_event(self.graph, "codex", passed=False, observed_at=2.0)
        service = self.make_service(
            oracle_transports={"codex": object()},
            engines={"codex": object()}, engine_inventory={"codex"})
        self.assertEqual(service.engine_mix_options()["planning"], [])
        with self.assertRaises(MissionError) as caught:
            service.check_engine_mix(engine="codex")
        self.assertEqual(caught.exception.code, "engine_mix.planning_ineligible")

        class PassingTransport:
            engine_id = "codex"

            def run_turn(self, **kwargs):
                return OracleTurn("codex", "thread-1", json.dumps(proposal()), 5, "")

        repo = self._git_repo(self.tmp.name)
        Planner(self.graph, {"codex": PassingTransport()}).start(
            idea_text="ship it", repo_root=str(repo), engine="codex")

        self.assertEqual(service.engine_mix_options()["planning"], ["codex"])
        self.assertEqual(service.check_engine_mix(engine="codex")["planning"], "codex")

    def test_defaulted_consumers_reach_opus_five_five(self):
        from agentos.overseer import gate
        from agentos.manifest import generate_manifest
        service = self._cli_service({})
        tmp = self.tmp.name
        with mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.root / "cli")}, clear=True):
            claude = service.transports["claude"]
            self.assertIsNone(claude.cancelled)
            self.assertFalse(claude.input_only)

            repo = self._git_repo(tmp)
            launched, boundary = _replayed_claude(json.dumps(
                {"kind": "message", "text": "1. Which paths may change?"}))
            with boundary as credential:
                Planner(service.graph, {"claude": claude}).start(
                    idea_text="ship it", repo_root=str(repo), engine="claude")
            self._assert_isolated_launches(credential, launched)
            # An idea with no resolvable path scope classifies as high
            # effort; the default Claude planner still requests Opus 5.5.
            self.assertEqual(set(_requested_models(launched)),
                             {"claude-opus-5-5"})

            git = lambda *args: subprocess.run(
                ["git", *args], cwd=repo, check=True, capture_output=True,
                text=True).stdout.strip()
            base = git("rev-parse", "HEAD")
            (repo / "README.md").write_text("changed")
            git("commit", "-qam", "change")
            head = git("rev-parse", "HEAD")
            manifest = generate_manifest(repo, base, head)
            launched, boundary = _replayed_claude(json.dumps(
                {"approve": True, "blockers": [], "notes": "ok",
                 "reviewed_criteria": []}))
            with boundary as credential:
                verdict = gate(
                    mission={}, worktree_path=str(repo), base_commit=base,
                    head_commit=head, stats={}, verification_observations=[],
                    manifest=manifest.to_dict(),
                    manifest_digest=manifest.digest,
                    review_transports=[claude])
            self.assertEqual(verdict.reviewer_engine, "claude")
            self._assert_isolated_launches(credential, launched)
            self.assertEqual(set(_requested_models(launched)),
                             {"claude-opus-5-5"})

            launched, result, credential = _library_review(service)
            self._assert_isolated_launches(credential, launched)
            self.assertEqual(_requested_models(launched), ["claude-opus-5-5"])
            self.assertIn("--no-session-persistence", launched[0])
            self.assertEqual(result["model"], "claude-opus-5-5")


class RerouteApprovalMatchTest(unittest.TestCase):
    """A repeat successor() call rebuilds the approval card with a fresh
    binding; the recorded card must still count as the same card."""

    def _card(self, digest="d" * 64, **changes):
        card = {"title": "Approve rerouted mission", "options": ["approve"], "mission_digest": digest,
                "base_commit": "b" * 40, approval_binding.BINDING_FIELD: approval_binding.issue(digest)}
        card.update(changes)
        return card

    def test_same_card_with_a_later_binding_matches(self):
        from agentos.storage.engine_reroute import approval_matches
        recorded = self._card()
        later = self._card(**{approval_binding.BINDING_FIELD: approval_binding.issue(
            "d" * 64, expires_at="2099-01-01T00:00:00.000Z")})
        self.assertNotEqual(recorded, later)
        self.assertTrue(approval_matches(recorded, later))

    def test_different_card_binding_digest_or_missing_binding_does_not_match(self):
        from agentos.storage.engine_reroute import approval_matches
        recorded = self._card()
        self.assertFalse(approval_matches(recorded, self._card(base_commit="c" * 40)))
        self.assertFalse(approval_matches(recorded, self._card(digest="e" * 64,
                                                               mission_digest=recorded["mission_digest"])))
        unbound = {key: value for key, value in recorded.items() if key != approval_binding.BINDING_FIELD}
        self.assertFalse(approval_matches(unbound, self._card()))
        self.assertFalse(approval_matches(recorded, unbound))



class RerouteConsentTest(NativeGraphCase):
    """A reroute moves work only onto an engine on a provider allowance."""

    def setUp(self):
        super().setUp()
        self.payload = {"goal": "ship", "engine": "codex"}
        mission = self.mission("reroute-consent", goal="ship", payload={"engine": "codex"})
        self.advance(mission.id, ("APPROVED", "approve"))
        self.mission = mission

    def _service(self, *ready):
        service = MissionService.__new__(MissionService)
        service.graph = self.graph
        service.engines = {name: object() for name in ("codex", *ready)}
        service.notifier = mock.Mock()
        service._answer_engine_reroute = mock.Mock(return_value={"mission_id": "successor"})
        return service

    @staticmethod
    def _capabilities(*ready, reason_code="canary_failed"):
        table = {"codex": {"state": "unhealthy", "reason_code": reason_code,
                           "eligibility": {"automatic_routing": False}}}
        for name in ready:
            table[name] = {"state": "available", "reason_code": "available",
                           "eligibility": {"automatic_routing": True}}
        return table

    def _row(self):
        [row] = self.graph.mission_rows(mission_id=self.mission.id)
        return row

    def _offer(self, service, capabilities, *, window_elapsed=True):
        # The offer waits a full 60 s window from the Build's last change.
        now = time.time() + (3600 if window_elapsed else 0)
        with mock.patch("agentos.service.policy_mod.get_int", return_value=60):
            return service._maybe_offer_engine_reroute(
                self.mission.id, self.payload, self._row(),
                blocker="queued: engine codex is not healthy",
                capabilities=capabilities, now=now)

    def _decisions(self):
        return [node for _, node in self.graph.neighbors(
            self.mission.id, edge_type="decides", direction="in")]

    def _withheld_events(self):
        return [node.payload for node in self.graph.produced_events(
            self.mission.id, kind="engine_reroute.withheld")]

    def test_cooldown_offer_records_wait_recovery_for_blocked_engine(self):
        capabilities = self._capabilities("kimi", reason_code="quota_cooldown")
        capabilities["codex"].update({
            "state": "cooldown", "quota": {"cooldown_until": 2_000_000_000},
            "canary": {"state": "failed", "error": "login expired"},
        })
        service = self._service("kimi")
        decision = self._offer(service, capabilities)

        self.assertEqual(decision.payload["kind"], "engine_reroute")
        self.assertEqual(decision.payload["limit_recovery"], {
            "engine": "codex", "provider": "openai",
            "route": {"kind": "provider_allowance"},
            "actions": [{"kind": "wait", "cooldown_until": 2_000_000_000}],
        })
        self.assertEqual(self.graph.get(decision.id).payload["limit_recovery"],
                         decision.payload["limit_recovery"])
        with mock.patch.object(service, "_maybe_mission_row", return_value=None):
            [open_decision] = service.open_decisions()
        self.assertEqual(open_decision["limit_recovery"],
                         decision.payload["limit_recovery"])

    def test_auth_failed_canary_offer_records_login_recovery(self):
        capabilities = self._capabilities("kimi")
        capabilities["codex"]["canary"] = {
            "state": "failed", "failure_kind": "exit_nonzero",
            "error": "Your authentication token has expired. Please login again.",
        }
        decision = self._offer(self._service("kimi"), capabilities)

        self.assertEqual(decision.payload["limit_recovery"], {
            "engine": "codex", "provider": "openai",
            "route": {"kind": "provider_allowance"},
            "actions": [{"kind": "reconnect", "label":
                         "Run `codex login` in the `agents` tmux window."}],
        })

    def test_non_auth_failed_canary_offer_has_no_recovery_actions(self):
        capabilities = self._capabilities("kimi")
        capabilities["codex"]["canary"] = {
            "state": "failed", "failure_kind": "timeout",
            "error": "canary timed out",
        }
        decision = self._offer(self._service("kimi"), capabilities)

        self.assertEqual(decision.payload["limit_recovery"]["actions"], [])

    def test_routes_that_need_consent(self):
        for engine in ("grok", "muse", "opencode", None, "stub"):
            self.assertTrue(route_needs_consent(engine), engine)
        for engine in ("codex", "claude", "kimi"):
            self.assertFalse(route_needs_consent(engine), engine)
        with mock.patch.dict(payment_routes._ENGINE_ROUTES, {"hosted": "agentos_charges"}):
            self.assertTrue(route_needs_consent("hosted"))
            allowed, withheld = split_by_consent(["claude", "grok", "hosted", "kimi", "opencode"])
        self.assertEqual(allowed, ["claude", "kimi"])
        self.assertEqual([(entry["engine"], entry["route"]) for entry in withheld], [
            ("grok", "api_charges"), ("hosted", "agentos_charges"), ("opencode", "unknown")])
        self.assertTrue(all(entry["reason"] for entry in withheld))

    def test_only_paid_or_unknown_engines_ready_opens_no_decision_and_names_them_once(self):
        service = self._service("grok", "opencode")
        capabilities = self._capabilities("grok", "opencode")
        self.assertIsNone(self._offer(service, capabilities, window_elapsed=False))
        self.assertEqual(self._withheld_events(), [])

        self.assertIsNone(self._offer(service, capabilities))
        self.assertIsNone(self._offer(service, capabilities))

        self.assertEqual(self._decisions(), [])
        service.notifier.notify.assert_not_called()
        service._answer_engine_reroute.assert_not_called()
        [event] = self._withheld_events()
        self.assertEqual(event["blocked_engine"], "codex")
        self.assertEqual(event["reroute_episode"], f"{self.mission.id}:codex:{self._row()['updated_at']}")
        self.assertIsNone(event["decision_id"])
        self.assertEqual([(entry["engine"], entry["route"]) for entry in event["withheld"]],
                         [("grok", "api_charges"), ("opencode", "unknown")])
        self.assertEqual([entry["reason"] for entry in event["withheld"]], [
            "billed per use through API charges",
            "payment route unknown, so its cost is unknown"])

    def test_offer_skips_a_paid_engine_that_sorts_first_and_names_it(self):
        service = self._service("grok", "kimi")
        self.assertEqual(service._reroute_replacement(
            self.payload, "codex", capabilities=self._capabilities("grok", "kimi")), "kimi")

        decision = self._offer(service, self._capabilities("grok", "kimi"))

        self.assertEqual(decision.payload["offered_engine"], "kimi")
        self.assertEqual(decision.payload["option_labels"]["reroute"], "Re-route to kimi")
        self.assertEqual([node.id for node in self._decisions()], [decision.id])
        service.notifier.notify.assert_called_once_with(decision)
        [event] = self._withheld_events()
        self.assertEqual(event["decision_id"], decision.id)
        self.assertEqual(event["reroute_episode"], decision.payload["reroute_episode"])
        self.assertEqual(event["withheld"], [{
            "engine": "grok", "route": "api_charges",
            "reason": "billed per use through API charges"}])

    def test_system_routed_offer_of_a_paid_engine_is_never_answered_automatically(self):
        service = self._service("grok", "kimi")
        service._event = mock.Mock()
        parked = self._capabilities(reason_code="fly_host_parked")["codex"]
        self.assertEqual(mission_engine_mix(self.payload)["execution_mode"], "auto")

        def decision(offered):
            return self.graph.put_node("Decision", {
                "kind": "engine_reroute", "reroute_episode": f"{self.mission.id}:codex:{offered}",
                "blocked_engine": "codex", "offered_engine": offered}, {"creator": "test"})

        paid = decision("grok")
        service._deliver_reroute_offer(paid, self.mission.id, self.payload, parked)
        service.notifier.notify.assert_called_once_with(paid)
        service._answer_engine_reroute.assert_not_called()

        allowance = decision("kimi")
        service._deliver_reroute_offer(allowance, self.mission.id, self.payload, parked)
        service.notifier.notify.assert_called_once_with(paid)
        service._answer_engine_reroute.assert_called_once_with(
            decision=allowance, mission_id=self.mission.id, choice="reroute", approver="agentos")

    def test_positive_paid_switch_limit_asks_for_consent_but_never_selects_a_paid_engine(self):
        service = self._service("grok", "opencode")
        capabilities = self._capabilities("grok", "opencode", reason_code="fly_host_parked")
        self.assertEqual(mission_engine_mix(self.payload)["execution_mode"], "auto")
        self.assertIsNone(service._reroute_replacement(
            self.payload, "codex", capabilities=capabilities))

        with mock.patch("agentos.service.policy_mod.get_float", return_value=5.0):
            decision = self._offer(service, capabilities)

        self.assertEqual(decision.payload["offered_engine"], "grok")
        self.assertEqual(decision.payload["options"], ["reroute_paid", "keep_waiting"])
        self.assertEqual(decision.payload["paid_switch"]["route"], "api_charges")
        service.notifier.notify.assert_called_once_with(decision)
        service._answer_engine_reroute.assert_not_called()
        [event] = self._withheld_events()
        self.assertEqual(event["decision_id"], decision.id)
        self.assertEqual(event["withheld"], [
            {"engine": "grok", "route": "api_charges",
             "reason": "billed per use through API charges"},
            {"engine": "opencode", "route": "unknown",
             "reason": "payment route unknown, so its cost is unknown"}])

    def test_paid_switch_consent_validation(self):
        bound = {"engine": "grok", "route": "api_charges", "policy_limit": 5.0,
                 "episode": "e", "decision_id": "d"}
        consent = {"engine": "grok", "route": "api_charges", "limit_usd": 5}
        self.assertEqual(payment_routes.paid_switch_consent(consent, **bound), {
            "decision_id": "d", "reroute_episode": "e", "engine": "grok",
            "route": "api_charges", "limit_usd": 5.0})
        refused = [({"policy_limit": limit}, consent, "paid_switch_disabled")
                   for limit in (0.0, -1.0, float("nan"))]
        refused.append(({"route": "provider_allowance"}, {**consent, "route": "provider_allowance"},
                        "consent_unsupported"))
        refused += [({}, {**consent, "limit_usd": limit}, "consent_limit_invalid")
                    for limit in (0, -0.01, float("nan"), float("-inf"), False)]
        refused.append(({}, {**consent, "limit_usd": 5.01}, "consent_limit_exceeds_policy"))
        for changes, offered, code in refused:
            with self.subTest(changes=changes, consent=offered), \
                    self.assertRaises(ServiceError) as caught:
                payment_routes.paid_switch_consent(offered, **{**bound, **changes})
            self.assertEqual(caught.exception.code, f"engine_reroute.{code}")

if __name__ == "__main__":
    unittest.main()
