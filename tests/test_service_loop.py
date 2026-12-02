"""End-to-end lifecycle: idea → conversation → proposal → approval → run in a
REAL worktree under the REAL detached supervisor → verification → overseer
gate → delivery outcome. Models are stubbed; processes and git are not.

Swept 2026-08-08 against the merge-time recompose-and-reverify step:
these 21 pipeline proofs assert launch/verify/review/settle behavior
that the new step does not alter (it inserts between review and merge
observation); all 21 run green against the candidate unchanged."""

import copy
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.flight_recorder import close_recorders
from agentos.storage.blobs import BlobStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.oracle.transport import OracleError, OracleTurn
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.adapter import PreparedRun
from agentos.runner.deliver import PullRequestRecord
from agentos.runner.process import launch as _production_launch
import agentos.service as service_module
from agentos.build_product import BuildProduct
from agentos import approval_binding
from agentos.mission import mission_digest
from agentos.service import MissionService
try:
    from factories import NativeGraphCase
    from support import (
        copy_repository_fixture, install_thread_leak_check, wait_until)
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_service_loop by documentation gates
    from tests.factories import NativeGraphCase
    from tests.support import (
        copy_repository_fixture, install_thread_leak_check, wait_until)
    from tests.support_scorer import FakeGradeScorer
from tests.native_case import NativeCase


def _git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=cwd, capture_output=True, text=True,
        check=True,
        env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
             "HOME": str(cwd),
             **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
                if os.environ.get("DEVELOPER_DIR") else {})},
    ).stdout.strip()


def _integration_launch(*args, **kwargs):
    """Keep real supervisors while observing millisecond stubs promptly."""
    kwargs.setdefault("poll_interval_seconds", 0.01)
    return _production_launch(*args, **kwargs)


service_module.launch = _integration_launch


class StubOracle:
    """Scripted oracle: first turn asks a question, second proposes."""

    def __init__(self, engine_id, turns):
        self.engine_id = engine_id
        self.turns = list(turns)
        self.prompts = []

    def run_turn(self, *, prompt, workdir, thread_id=None, schema=None,
                 model=None, timeout_seconds=900, reasoning_effort=None,
                 stream_path=None, on_launch=None):
        if callable(on_launch):
            on_launch()
        self.prompts.append(prompt)
        message = self.turns.pop(0)
        return OracleTurn(
            engine_id=self.engine_id, thread_id="thread-1",
            message=json.dumps(message), tokens=10, raw_stdout="",
        )


class FailingOracle(StubOracle):
    def __init__(self, engine_id, error_code):
        super().__init__(engine_id, [])
        self.error_code = error_code

    def run_turn(self, **kwargs):
        self.prompts.append(kwargs["prompt"])
        raise OracleError(self.error_code)


class StubEngine:
    """A fake coding agent: a real subprocess that does real work in the
    worktree. The supervisor, worktree, and git are all genuine."""

    engine_id = "stub"

    def __init__(self, script):
        self.script = script

    def resolve_executable(self):
        return Path("/bin/sh")

    def build_argv(self, *, worktree, model=None, network=False, prompt_path=None):
        return ["/bin/sh", "-c", self.script]

    def environment(self):
        return {"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"}

    def prepare_run(self, context):
        environment = dict(self.environment())
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        argv = self.build_argv(
            worktree=context.worktree, model=context.model,
            network=context.network, prompt_path=context.prompt_path)
        return PreparedRun(tuple(argv), environment)

    def parse_stream(self, stdout_text):  # pragma: no cover - unused in test
        from agentos.runner.adapter import StreamSummary
        return StreamSummary(final_message=stdout_text.strip() or None)


def proposal(goal="add greeting file", writable=("src",), verify=None,
             fix_budget=None):
    limits = {"timeout_seconds": 120, "max_files": 4, "max_diff_lines": 200}
    if fix_budget is not None:
        limits["max_fix_runs"] = fix_budget
    return {
        "kind": "proposal",
        "text": "I recommend adding the greeting file; low risk.",
        # A requirement's text is bounded (idea_requirements.MAX_TEXT); goals may be long.
        "requirements": [{"id": "R1", "text": goal[:200]}],
        "mission": {
            "covers": ["R1"],
            "goal": goal,
            "outcome": "src/out.txt exists and contains hello",
            "why": "test",
            "included_scope": ["create src/out.txt"],
            "excluded_scope": ["anything else"],
            "writable_paths": list(writable),
            "verification_commands": verify or [["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
            "network": False,
            "engine": "stub",
            "limits": limits,
            "delivery": {"title": "Add greeting"},
            "success_criteria": ["grep finds hello in src/out.txt"],
            "risks": [],
        },
    }


# The scripted reviewer reply for runs that reach delivery. Since the
# scorer-derived gate (2639ca70) the reviewer transport receives ONE
# analysis-only prompt and returns analysis text with no verdict authority;
# approve/block derives from the injected GradeScorer (support_scorer.
# FakeGradeScorer, top grade by default). The historical name is kept so the
# many pipeline modules importing it read unchanged.
APPROVE_REVIEW = {
    "criterion_analysis": "the diff matches the approved mission",
    "findings": [], "notes": "matches mission",
    "reviewed_criteria": [{"criterion": "grep finds hello in src/out.txt",
                           "citation": "verification: grep -q hello src/out.txt exited 0"}],
}


def review_prompts(oracle):
    """The reviewer-facing prompts a stub oracle received.

    The non-binding choices audit (d642a073) may consult any transport the
    binding review did not use, so reviewer-fallback assertions must count
    review prompts, not raw transport traffic."""
    return [prompt for prompt in oracle.prompts
            if not prompt.startswith("You are Agent OS's choices auditor.")]


def ledgered(script, sentinel="AGENTOS-COMPLETE: stub run complete"):
    """Append the minimal conforming executor tail to a stub script.

    A successful executor response must end with its decision ledger and a
    terminal sentinel (6a442e35); stubs that represent successful runs emit
    this tail so pipeline fixtures settle like real runs. Fixtures that
    represent incomplete or killed runs deliberately omit it."""
    return (
        script + " && printf '%s\\n' 'EXECUTOR DECISION LEDGER' "
        "'No material specification decisions; the specification settled "
        "every material choice.' "
        "'END EXECUTOR DECISION LEDGER' "
        f"'{sentinel}'"
    )


GOOD_SCRIPT = ledgered(
    "mkdir -p src && echo hello > src/out.txt && "
    "git add -A && git -c user.name=t -c user.email=t@t commit -qm 'add greeting'"
)


class ServiceLoopFixture(NativeCase):
    """Shared repo/graph fixture with thread hygiene for the pipeline tests.

    The graph is a native ProjectGraph on this class's disposable database."""

    def setUp(self):
        # Linux integration runs use the disposable Fly Machine as their OS
        # boundary. Never opt an ordinary Linux host into machine-cell mode.
        if sys.platform == "linux":
            self.assertTrue(Path("/.fly/api").exists(),
                            "service-loop integration requires a disposable Fly Machine")
            self.enterContext(mock.patch.dict(os.environ, {
                "AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell",
            }))
        # First, so the check runs after tearDown has drained the writers.
        install_thread_leak_check(self)
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        # macOS temporary directories sit behind /var -> /private/var.
        root = Path(self.tmp.name).resolve()
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = root / "state"
        self.blobs = BlobStore(root / "blobs")
        self.graph = ProjectGraph(self.database, self.scope, self.project, blobs=self.blobs)
        self.graph.state_root = self.state_root
        self.host = self.identities.host(self.scope.workspace, "service loop host")
        self.bind_checkout()

    def bind_checkout(self):
        """Native capacity admission launches only from a checkout bound to the project."""
        self.identities.bind_checkout(self.scope.workspace, self.host, str(self.repo), self.project)

    def persistence(self):
        """Native service persistence for one MissionService on this graph."""
        persistence = PostgresServicePersistence(
            self.graph, host=self.host, notification_channels=[], blobs=self.blobs)
        self.addCleanup(persistence.notifier.close)
        # Its artifact recorder owns a writer thread outside the recorder registry.
        self.addCleanup(persistence.artifact_recorder.close)
        return persistence

    def tearDown(self):
        # Each test's service captures prompts into a flight recorder keyed
        # by this test's throwaway state root; evict it or its writer thread
        # parks in the process-global registry for the rest of the shard.
        close_recorders()
        self.tmp.cleanup()


class EngineHealthRerouteLoopTest(ServiceLoopFixture):
    """Approved work waits, asks once, and moves only after Brian answers."""

    def _approved(self, ready="kimi"):
        service = MissionService(
            self.graph,
            state_root=self.state_root,
            persistence=self.persistence(),
            oracle_transports={
                "stub": StubOracle("stub", [proposal()]),
                "reviewer": StubOracle("reviewer", []),
            },
            engines={
                "stub": StubEngine(GOOD_SCRIPT),
                ready: StubEngine(GOOD_SCRIPT),
            },
        )
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
            execution_engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        unhealthy = {
            "stub": {
                "state": "unhealthy", "reason_code": "canary_failed",
                "canary": {"error": "auth unavailable"}, "quota": {},
                "eligibility": {"automatic_routing": False},
            },
            ready: {
                "state": "available", "reason_code": "available",
                "canary": {}, "quota": {},
                "eligibility": {"automatic_routing": True},
            },
        }
        service.engine_capabilities = mock.Mock(return_value=unhealthy)
        health_reason = service._engine_health_reason(
            "stub", capability=unhealthy["stub"])
        service._admission_assessment = mock.Mock(return_value=SimpleNamespace(
            blocker=health_reason, running_by_host={}))
        return service, view, unhealthy, health_reason

    @staticmethod
    def _reroute_window(seconds):
        """Set only the reroute window. The native store reads its own
        statement timeouts through the same policy getter."""
        real = service_module.policy_mod.get_int
        return mock.patch(
            "agentos.service.policy_mod.get_int",
            side_effect=lambda key, *args, **kwargs: seconds
            if key == "routing.reroute_decision_after_seconds" else real(key, *args, **kwargs))

    def _age_blocked_episode(self, service, mission_id):
        self.admin.execute(
            "UPDATE agentos.missions SET updated_at=%s WHERE workspace_id=%s AND project_id=%s AND id=%s",
            ("2020-01-01T00:00:00Z", self.scope.workspace, self.project, mission_id),
        )

    def _open_reroutes(self, service):
        return [item for item in service.open_decisions()
                if item.get("kind") == "engine_reroute"]

    def test_window_and_repeated_dispatch_create_exactly_one_offer(self):
        service, view, _, _ = self._approved()
        with self._reroute_window(1800):
            service.start_run(mission_id=view["mission_id"])
            self.assertEqual(self._open_reroutes(service), [])
            self._age_blocked_episode(service, view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
        cards = self._open_reroutes(service)
        self.assertEqual(len(cards), 1)
        self.assertEqual(cards[0]["options"], ["reroute", "keep_waiting"])
        self.assertEqual(cards[0]["option_labels"], {
            "reroute": "Re-route to kimi", "keep_waiting": "Keep waiting"})

    def test_keep_waiting_retains_binding_and_starts_a_fresh_window(self):
        service, view, unhealthy, health_reason = self._approved()
        with self._reroute_window(10):
            service.start_run(mission_id=view["mission_id"])
            self._age_blocked_episode(service, view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
            card = self._open_reroutes(service)[0]
            service.answer_decision(
                decision_id=card["decision_id"], choice="keep_waiting")
            service.start_run(mission_id=view["mission_id"])
            self.assertEqual(self._open_reroutes(service), [])
            future = service_module.time.time() + 11
            with mock.patch("agentos.service.time.time", return_value=future):
                service.start_run(mission_id=view["mission_id"])
        self.assertEqual(len(self._open_reroutes(service)), 1)
        mission = self.graph.require(view["mission_id"])
        self.assertEqual(mission.payload["engine"], "stub")
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_reroute_creates_freshly_approved_unchanged_successor(self):
        service, view, _, _ = self._approved()
        original = self.graph.require(view["mission_id"])
        with self._reroute_window(1):
            service.start_run(mission_id=view["mission_id"])
            self._age_blocked_episode(service, view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
            card = self._open_reroutes(service)[0]
            successor_view = service.answer_decision(
                decision_id=card["decision_id"], choice="reroute")
        successor = self.graph.require(successor_view["mission_id"])
        self.assertEqual(successor_view["state"], "APPROVED")
        self.assertIsNone(successor_view["run_id"])
        self.assertEqual(successor.payload["engine"], "kimi")
        self.assertEqual(
            successor.payload["routing_decision"]["winning_rule"],
            "owner-directive",
        )
        for field in (
                "repository", "goal", "outcome", "included_scope",
                "excluded_scope", "writable_paths", "limits",
                "verification_commands", "execution_role"):
            self.assertEqual(successor.payload.get(field), original.payload.get(field))
        self.assertNotEqual(successor.digest, original.digest)
        approval_decisions = [node for _, node in self.graph.neighbors(
            successor.id, edge_type="decides", direction="in")]
        approvals = [answer for decision in approval_decisions
                     for _, answer in self.graph.neighbors(
                         decision.id, edge_type="answers", direction="in")
                     if answer.payload.get("choice") == "approve"]
        self.assertEqual(len(approvals), 1)
        self.assertEqual(approvals[0].payload["digest"], successor.digest)
        self.assertNotEqual(approvals[0].payload["digest"], view["mission_digest"])
        self.assertEqual(service.show(view["mission_id"])["state"], "CANCELLED")

    def _approved_auto(self, reason_code):
        """An approved Build the system routed (no explicit execution engine)
        whose engine then reports ``reason_code``."""
        service = MissionService(
            self.graph,
            state_root=self.state_root,
            persistence=self.persistence(),
            oracle_transports={
                "stub": StubOracle("stub", [proposal()]),
                "reviewer": StubOracle("reviewer", []),
            },
            engines={
                "stub": StubEngine(GOOD_SCRIPT),
                "kimi": StubEngine(GOOD_SCRIPT),
            },
        )
        view = service.new_idea(idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        chosen = self.graph.require(view["mission_id"]).payload["engine"]
        offered = "kimi" if chosen == "stub" else "stub"
        capabilities = {
            chosen: {"state": "unhealthy", "reason_code": reason_code, "canary": {},
                     "quota": {}, "eligibility": {"automatic_routing": False}},
            offered: {"state": "available", "reason_code": "available", "canary": {},
                      "quota": {}, "eligibility": {"automatic_routing": True}},
        }
        service.engine_capabilities = mock.Mock(return_value=capabilities)
        service._admission_assessment = mock.Mock(return_value=SimpleNamespace(
            blocker=service._engine_health_reason(chosen, capability=capabilities[chosen]),
            running_by_host={}))
        # Native queue notices go to digest channels; none are configured.
        service.notifier = mock.Mock(**{"_digest_channels.return_value": []})
        return service, view, chosen, offered

    def _block_past_the_window(self, service, mission_id):
        with self._reroute_window(1):
            service.start_run(mission_id=mission_id)
            self._age_blocked_episode(service, mission_id)
            service.start_run(mission_id=mission_id)

    def test_system_routed_build_with_no_healthy_host_moves_without_a_card(self):
        # 2026-10-26: Builds sat two hours on an engine whose only host was
        # parked, behind an owner card (idea 01M5XB97CX).
        service, view, chosen, offered = self._approved_auto("fly_host_parked")
        original = self.graph.require(view["mission_id"])
        self.assertIn(original.payload["engine_mix"]["execution_mode"], ("auto", "auto_fallback"))
        self._block_past_the_window(service, view["mission_id"])
        self.assertEqual(self._open_reroutes(service), [])
        service.notifier.notify.assert_not_called()
        self.assertEqual(service.show(view["mission_id"])["state"], "CANCELLED")
        [automatic] = [node.payload for node in self.graph.produced_events(
            view["mission_id"], kind="engine_reroute.automatic")]
        self.assertEqual((automatic["blocked_engine"], automatic["offered_engine"], automatic["reason"]),
                         (chosen, offered, "fly_host_parked"))
        successor = self.graph.require(automatic["successor_mission"])
        [approved] = [node.payload for node in self.graph.produced_events(
            successor.id, kind="engine_reroute.approved_successor")]
        self.assertEqual((approved["predecessor_mission"], approved["actor"]), (original.id, "agentos"))
        self.assertEqual(successor.payload["engine"], offered)
        # Explicit now, so the successor can never move again on its own.
        self.assertEqual(successor.payload["engine_mix"]["execution_mode"], "explicit")
        self.assertEqual(service.show(successor.id)["state"], "APPROVED")
        for field in ("repository", "goal", "writable_paths", "limits", "verification_commands"):
            self.assertEqual(successor.payload.get(field), original.payload.get(field))

    def test_a_cooling_engine_keeps_the_owner_card(self):
        service, view, _, _ = self._approved_auto("quota_cooldown")
        self._block_past_the_window(service, view["mission_id"])
        [card] = self._open_reroutes(service)
        service.notifier.notify.assert_called_once()
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_an_owner_chosen_engine_with_no_healthy_host_keeps_the_owner_card(self):
        service, view, capabilities, _ = self._approved()
        capabilities["stub"]["reason_code"] = "fly_host_parked"
        # Native queue notices go to digest channels; none are configured.
        service.notifier = mock.Mock(**{"_digest_channels.return_value": []})
        self._block_past_the_window(service, view["mission_id"])
        self.assertEqual(len(self._open_reroutes(service)), 1)
        service.notifier.notify.assert_called_once()
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_recovery_withdraws_offer_and_stale_answer_is_refused(self):
        service, view, capabilities, _ = self._approved()
        with self._reroute_window(1):
            service.start_run(mission_id=view["mission_id"])
            self._age_blocked_episode(service, view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
            decision_id = self._open_reroutes(service)[0]["decision_id"]
            recovered = copy.deepcopy(capabilities)
            recovered["stub"].update({
                "state": "available", "canary": {},
                "eligibility": {"automatic_routing": True},
            })
            service.engine_capabilities.return_value = recovered
            service._admission_assessment.return_value = SimpleNamespace(
                blocker="queued: engine stub at capacity", running_by_host={})
            service.start_run(mission_id=view["mission_id"])
        self.assertEqual(self._open_reroutes(service), [])
        with self.assertRaises(service_module.ServiceError) as caught:
            service.answer_decision(decision_id=decision_id, choice="reroute")
        self.assertEqual(caught.exception.code, "engine_reroute.episode_changed")
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_disabled_window_and_no_replacement_never_offer(self):
        service, view, capabilities, _ = self._approved()
        service.start_run(mission_id=view["mission_id"])
        self._age_blocked_episode(service, view["mission_id"])
        with self._reroute_window(0):
            service.start_run(mission_id=view["mission_id"])
        self.assertEqual(self._open_reroutes(service), [])
        capabilities["kimi"]["eligibility"]["automatic_routing"] = False
        with self._reroute_window(1):
            service.start_run(mission_id=view["mission_id"])
        self.assertEqual(self._open_reroutes(service), [])

    # -- Paid recovery switch: only explicit owner consent moves the work. --

    @staticmethod
    def _paid_limit(limit):
        """Set only the paid-switch policy limit."""
        real = service_module.policy_mod.get_float
        return mock.patch(
            "agentos.service.policy_mod.get_float",
            side_effect=lambda key, *args, **kwargs: limit
            if key == "routing.paid_route_switch_limit_usd" else real(key, *args, **kwargs))

    def _paid_card(self, limit=5.0):
        """A Build blocked on stub with only grok (billed per use) ready."""
        service, view, capabilities, _ = self._approved(ready="grok")
        with self._reroute_window(1), self._paid_limit(limit):
            service.start_run(mission_id=view["mission_id"])
            self._age_blocked_episode(service, view["mission_id"])
            service.start_run(mission_id=view["mission_id"])
        cards = self._open_reroutes(service)
        return service, view, capabilities, (self.graph.require(cards[0]["decision_id"]) if cards else None)

    @staticmethod
    def _consent(**changes):
        return {"engine": "grok", "route": "api_charges", "limit_usd": 2.5, **changes}

    def _answers(self, decision_id):
        return [node for _, node in self.graph.neighbors(
            decision_id, edge_type="answers", direction="in")]

    def _successors(self, decision_id):
        return [node for node in self.graph.nodes_of_type("Mission", limit=100)
                if node.provenance.get("reroute_decision") == decision_id]

    def test_zero_paid_switch_limit_offers_nothing_and_names_the_paid_engine(self):
        service, view, _, card = self._paid_card(limit=0.0)
        self.assertIsNone(card)
        [withheld] = [node.payload for node in self.graph.produced_events(
            view["mission_id"], kind="engine_reroute.withheld")]
        self.assertEqual(withheld["withheld"], [{
            "engine": "grok", "route": "api_charges",
            "reason": "billed per use through API charges"}])
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_paid_offer_is_a_distinct_consent_choice(self):
        _, view, _, card = self._paid_card()
        self.assertEqual(card.payload["options"], ["reroute_paid", "keep_waiting"])
        self.assertEqual(card.payload["offered_engine"], "grok")
        self.assertEqual(card.payload["paid_switch"], {
            "engine": "grok", "route": "api_charges",
            "reason": "billed per use through API charges", "policy_limit_usd": 5.0})
        [withheld] = [node.payload for node in self.graph.produced_events(
            view["mission_id"], kind="engine_reroute.withheld")]
        self.assertEqual(withheld["decision_id"], card.id)
        self.assertEqual([entry["engine"] for entry in withheld["withheld"]], ["grok"])

    def test_consented_paid_reroute_records_identical_consent_once(self):
        service, view, _, card = self._paid_card()
        original = self.graph.require(view["mission_id"])
        with self._paid_limit(5.0):
            first = service.answer_decision(
                decision_id=card.id, choice="reroute_paid", consent=self._consent())
            repeat = service.answer_decision(
                decision_id=card.id, choice="reroute_paid", consent=self._consent())
        self.assertEqual(repeat["mission_id"], first["mission_id"])
        [successor] = self._successors(card.id)
        self.assertEqual(successor.id, first["mission_id"])
        self.assertEqual(successor.payload["engine"], "grok")
        self.assertEqual(service.show(successor.id)["state"], "APPROVED")
        self.assertEqual(service.show(original.id)["state"], "CANCELLED")
        expected = {"decision_id": card.id, "reroute_episode": card.payload["reroute_episode"],
                    "engine": "grok", "route": "api_charges", "limit_usd": 2.5}
        [answer] = self._answers(card.id)
        self.assertEqual(answer.payload["choice"], "reroute_paid")
        self.assertEqual(answer.payload["paid_switch_consent"], expected)
        [event] = [node.payload for node in self.graph.produced_events(
            successor.id, kind="engine_reroute.approved_successor")]
        self.assertEqual(event["paid_switch_consent"], expected)
        self.assertEqual(event["actor"], "brian")
        for field in (
                "repository", "goal", "outcome", "included_scope", "excluded_scope",
                "writable_paths", "limits", "verification_commands",
                "success_criteria", "execution_role"):
            self.assertEqual(successor.payload.get(field), original.payload.get(field), field)
        original_mix = service_module.mission_engine_mix(dict(original.payload))
        successor_mix = service_module.mission_engine_mix(dict(successor.payload))
        self.assertEqual((successor_mix["review"], successor_mix["review_mode"]),
                         (original_mix["review"], original_mix["review_mode"]))
        self.assertNotEqual(successor_mix["execution"], successor_mix["review"])

    def test_answer_refuses_consent_that_does_not_name_this_offer(self):
        service, view, _, card = self._paid_card()
        refused = [
            (None, "engine_reroute.consent_required"),
            ({"engine": "grok", "route": "api_charges"}, "engine_reroute.consent_required"),
            (self._consent(engine="kimi"), "engine_reroute.consent_mismatch"),
            (self._consent(route="unknown"), "engine_reroute.consent_mismatch"),
            (self._consent(decision_id="other"), "engine_reroute.consent_mismatch"),
            (self._consent(reroute_episode="other"), "engine_reroute.consent_mismatch"),
            (self._consent(note="x"), "engine_reroute.consent_invalid"),
            (self._consent(limit_usd=6.0), "engine_reroute.consent_limit_exceeds_policy"),
        ] + [(self._consent(limit_usd=limit), "engine_reroute.consent_limit_invalid")
             for limit in (0, 0.0, -1.0, float("nan"), float("inf"), True, "2.5", None)]
        with self._paid_limit(5.0):
            for consent, code in refused:
                with self.subTest(consent=consent), \
                        self.assertRaises(service_module.ServiceError) as caught:
                    service.answer_decision(
                        decision_id=card.id, choice="reroute_paid", consent=consent)
                self.assertEqual(caught.exception.code, code)
            # An ordinary or automatic answer never authorizes a paid route.
            with self.assertRaises(service_module.ServiceError) as caught:
                service.answer_decision(
                    decision_id=card.id, choice="reroute", consent=self._consent())
            self.assertEqual(caught.exception.code, "decision.choice_invalid")
            with self.assertRaises(service_module.ServiceError) as caught:
                service._answer_engine_reroute(
                    decision=card, mission_id=view["mission_id"], choice="reroute",
                    approver="agentos")
            self.assertEqual(caught.exception.code, "engine_reroute.consent_required")
            with self.assertRaises(service_module.ServiceError) as caught:
                service._answer_engine_reroute(
                    decision=card, mission_id=view["mission_id"], choice="reroute_paid",
                    approver="agentos", consent=self._consent())
            self.assertEqual(caught.exception.code, "engine_reroute.consent_owner_required")
        with self._paid_limit(0.0), self.assertRaises(service_module.ServiceError) as caught:
            service.answer_decision(
                decision_id=card.id, choice="reroute_paid", consent=self._consent())
        self.assertEqual(caught.exception.code, "engine_reroute.paid_switch_disabled")
        # Storage refuses consent bound to another offer even past the service.
        from agentos.storage.database import StorageError
        from agentos.storage.engine_reroute import answer
        row = service._mission_row(view["mission_id"])
        forged = {**self._consent(), "decision_id": "other",
                  "reroute_episode": card.payload["reroute_episode"]}
        with self.assertRaises(StorageError) as caught:
            answer(self.graph, card, view["mission_id"], "reroute_paid", "brian",
                   expected_version=row["workflow_version"],
                   episode=card.payload["reroute_episode"], consent=forged)
        self.assertEqual(str(caught.exception), "storage.reroute_consent_mismatch")
        self.assertEqual(self._answers(card.id), [])
        self.assertEqual(self._successors(card.id), [])
        self.assertEqual(len(self._open_reroutes(service)), 1)
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_keep_waiting_on_a_paid_offer_records_no_consent(self):
        service, view, _, card = self._paid_card()
        with self._paid_limit(5.0):
            with self.assertRaises(service_module.ServiceError) as caught:
                service.answer_decision(
                    decision_id=card.id, choice="keep_waiting", consent=self._consent())
            self.assertEqual(caught.exception.code, "engine_reroute.consent_unexpected")
            service.answer_decision(decision_id=card.id, choice="keep_waiting")
        [answer] = self._answers(card.id)
        self.assertEqual(answer.payload["choice"], "keep_waiting")
        self.assertNotIn("paid_switch_consent", answer.payload)
        self.assertEqual(self._successors(card.id), [])
        self.assertEqual(self.graph.require(view["mission_id"]).payload["engine"], "stub")
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")

    def test_successor_rechecks_route_and_current_policy(self):
        service, view, _, card = self._paid_card()
        with self._paid_limit(5.0), mock.patch.object(
                service, "_complete_engine_reroute", return_value={}):
            service.answer_decision(
                decision_id=card.id, choice="reroute_paid",
                consent=self._consent(limit_usd=4.0))
        with self._paid_limit(3.0), self.assertRaises(service_module.ServiceError) as caught:
            service.answer_decision(decision_id=card.id, choice="reroute_paid")
        self.assertEqual(caught.exception.code, "engine_reroute.paid_switch_limit_reduced")
        with self._paid_limit(0.0), self.assertRaises(service_module.ServiceError) as caught:
            service.answer_decision(decision_id=card.id, choice="reroute_paid")
        self.assertEqual(caught.exception.code, "engine_reroute.paid_switch_limit_reduced")
        from agentos import payment_routes
        with self._paid_limit(5.0), mock.patch.dict(
                payment_routes._ENGINE_ROUTES, {"grok": "unknown"}), \
                self.assertRaises(service_module.ServiceError) as caught:
            service.answer_decision(decision_id=card.id, choice="reroute_paid")
        self.assertEqual(caught.exception.code, "engine_reroute.paid_switch_route_changed")
        self.assertEqual(self._successors(card.id), [])
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")
        with self._paid_limit(4.0):
            first = service.answer_decision(decision_id=card.id, choice="reroute_paid")
            again = service.answer_decision(decision_id=card.id, choice="reroute_paid")
        self.assertEqual(first["mission_id"], again["mission_id"])
        [successor] = self._successors(card.id)
        self.assertEqual(successor.payload["engine"], "grok")
        [answer] = self._answers(card.id)
        [event] = [node.payload for node in self.graph.produced_events(
            successor.id, kind="engine_reroute.approved_successor")]
        self.assertEqual(event["paid_switch_consent"], answer.payload["paid_switch_consent"])
        self.assertEqual(event["paid_switch_consent"]["limit_usd"], 4.0)


class ServiceLoopTest(ServiceLoopFixture):
    def _service(self, oracle_turns, review_turns, script=GOOD_SCRIPT,
                 reviewers=None):
        # These are end-to-end verification/review proofs. Fast mode now
        # path-routes plain ``src`` work around that harness, so bind the
        # fixture to a guarded path without changing what its scripts write.
        guarded_turns = copy.deepcopy(oracle_turns)
        for turn in guarded_turns:
            mission = turn.get("mission") if isinstance(turn, dict) else None
            if isinstance(mission, dict):
                writable = mission.setdefault("writable_paths", [])
                if "agentos/service.py" not in writable:
                    writable.append("agentos/service.py")
        transports = {"stub": StubOracle("stub", guarded_turns)}
        if reviewers is None:
            transports["reviewer"] = StubOracle("reviewer", review_turns)
        else:
            transports.update(reviewers)
        service = MissionService(
            self.graph,
            state_root=self.state_root,
            persistence=self.persistence(),
            oracle_transports=transports,
            engines={"stub": StubEngine(script)},
        )
        # No review_scorer.json exists under the test state root, so the
        # constructor resolves ScorerUnavailable (fail-closed by design);
        # inject the shared fake so the real scored gate path runs.
        service.review_scorer = FakeGradeScorer()
        return service

    def _wait_state(self, service, mission_id, states, timeout=None):
        # Poll the reducer until the mission reaches one of ``states``. The
        # deadline is a hang-guard, not a schedule budget: driving verification
        # and reviewer fallback happens inside poll(), so a loaded runner needs
        # to be waited out, not raced. `last` survives the closure so the
        # timeout message can name the state we were actually stuck in.
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            if last["view"]["state"] == "RECOVERY_REQUIRED" and "RECOVERY_REQUIRED" not in states:
                raise AssertionError(f"pipeline requires recovery: {last['view']['blocked_reason']}"
                                     + self._last_verification())
            return last["view"] if last["view"]["state"] in states else None

        kwargs = {} if timeout is None else {"timeout": timeout}
        return wait_until(
            reached,
            describe=lambda: (
                f"never reached {states}; last: {last['view']['state']} "
                f"({last['view']['blocked_reason']})" + self._last_verification()),
            **kwargs)

    def _last_verification(self):
        """The newest recorded verification command, for a failure message:
        a gate receipt keeps only this traceback, and the disposable state
        root that holds the command's stderr is gone by the time anyone
        reads it (deploy-gate reds 2026-10-27)."""
        try:
            nodes = [node for node in self.graph.nodes_of_type("Evidence", limit=200)
                     if node.payload.get("observations")]
        except Exception:
            return ""
        if not nodes:
            return ""
        observation = nodes[-1].payload["observations"][-1]
        containment = observation.get("containment") or {}
        return (f"; last verification {observation.get('argv')} exit={observation.get('exit_code')}"
                f" containment={containment.get('provider')}/applied={containment.get('applied')}"
                f" stderr={str(observation.get('stderr_tail') or '')[-600:]!r}")

    def _run(self, service):
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=view["mission_id"])
        return self._wait_state(
            service, view["mission_id"], {"WAITING", "FAILED", "DRAFT_READY"},
        )

    def test_oracle_prompt_requires_individual_test_file_paths(self):
        oracle = StubOracle("stub", [proposal()])
        service = MissionService(
            self.graph,
            state_root=self.state_root,
            persistence=self.persistence(),
            oracle_transports={"stub": oracle},
            engines={"stub": StubEngine(GOOD_SCRIPT)},
        )
        service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        self.assertIn("tests/test_<feature>.py", oracle.prompts[0])
        self.assertIn("NEVER list the repository's root tests", oracle.prompts[0])

    def test_revised_spec_supersedes_and_withdraws_old_decision(self):
        """A reply that yields a new spec must retire the old SPEC_READY
        mission AND withdraw its open approval decision — a stale card
        got approved by the owner at 4:30am once."""
        service = self._service(
            oracle_turns=[proposal(), proposal()],
            review_turns=[],
        )
        first = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        self.assertEqual(first["state"], "SPEC_READY")
        commit_a = _git(self.repo, "rev-parse", "HEAD")
        self.assertEqual(first["mission"]["repository"]["base_commit"], commit_a)
        (self.repo / "README.md").write_text("advanced\n")
        _git(self.repo, "add", "README.md")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "advance main")
        commit_b = _git(self.repo, "rev-parse", "HEAD")
        self.assertNotEqual(commit_a, commit_b)
        second = service.reply(
            conversation_id=first["conversation_id"],
            message="tighten the writable paths",
        )
        self.assertEqual(second["state"], "SPEC_READY")
        self.assertNotEqual(first["mission_id"], second["mission_id"])
        self.assertEqual(second["mission"]["repository"]["base_commit"], commit_b)
        self.assertNotEqual(first["mission_digest"], second["mission_digest"])
        revised_decision = service.graph.require(second["decision_id"])
        self.assertEqual(revised_decision.payload["base_commit"], commit_b)
        self.assertEqual(revised_decision.payload["mission_digest"],
                         second["mission_digest"])
        # old mission left the active queue with an explanation
        old = service.show(first["mission_id"])
        self.assertEqual(old["state"], "CANCELLED")
        self.assertIn("superseded by revised spec", old["blocked_reason"])
        # its approval decision no longer waits on the owner
        open_ids = {d["decision_id"] for d in service.open_decisions()}
        self.assertNotIn(first["decision_id"], open_ids)
        self.assertIn(second["decision_id"], open_ids)
        # provenance: the new mission supersedes the old one
        older = [n.id for _, n in service.graph.neighbors(
            second["mission_id"], edge_type="supersedes", direction="out")]
        self.assertIn(first["mission_id"], older)
        transition = [n for _, n in service.graph.neighbors(
            first["mission_id"], edge_type="produced", direction="out")
            if n.type == "Event" and n.payload.get("trigger") == "cancel"][-1]
        self.assertNotIn("cause", transition.payload["detail"])

    def test_revised_spec_transition_derives_explicit_causes(self):
        cases = (
            ("revise because the CI runner infrastructure timed out",
             "environment_defect"),
            ("revise because the specification mistake made the requirement wrong",
             "spec_defect"),
            ("revise because this is out of scope; narrow scope", "owner_pivot"),
        )
        for reply, expected in cases:
            with self.subTest(expected=expected):
                service = self._service(
                    oracle_turns=[proposal(), proposal()], review_turns=[])
                first = service.new_idea(
                    idea_text="x", repo_root=self.repo.as_posix(), engine="stub")
                service.reply(conversation_id=first["conversation_id"],
                              message=reply)
                transition = [n for _, n in service.graph.neighbors(
                    first["mission_id"], edge_type="produced", direction="out")
                    if n.type == "Event" and n.payload.get("trigger") == "cancel"][-1]
                self.assertEqual(
                    transition.payload["detail"]["respin_cause"], expected)

    def test_decision_evidence_pack_carries_prior_art(self):
        """The second proposal of a near-identical idea gets graph memory on
        its approval card — snapshotted into the immutable Decision."""
        service = self._service(
            oracle_turns=[proposal(), proposal()],
            review_turns=[],
        )
        with mock.patch(
                "agentos.oracle.planner.policy_mod.fast_path_enabled",
                return_value=False):
            first = service.new_idea(
                idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
            )
            first_decision = service.graph.require(first["decision_id"])
            self.assertEqual(
                first_decision.payload["evidence_pack"]["prior_art"], [])
            second = service.new_idea(
                idea_text="x again", repo_root=self.repo.as_posix(), engine="stub",
            )
        pack = service.graph.require(
            second["decision_id"]).payload["evidence_pack"]
        self.assertTrue(pack["prior_art"])
        self.assertEqual(pack["prior_art"][0]["mission_id"],
                         first["mission_id"])
        self.assertTrue(pack["prior_art"][0]["near_duplicate"])
        self.assertIn("near-duplicate", pack["prior_art_summary"])
        # ...and it flows through the open-decisions projection untouched
        cards = {d["decision_id"]: d for d in service.open_decisions()}
        card_pack = cards[second["decision_id"]]["evidence_pack"]
        self.assertTrue(card_pack["prior_art"])

    def test_full_loop_reaches_delivery_gate(self):
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self._service(
            oracle_turns=[
                {"kind": "message",
                 "text": "1. Which greeting language?"},
                proposal(verify=[
                    ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
                    ["/bin/sh", "-c",
                     "printf 'stdout evidence'; printf 'stderr evidence' >&2"],
                ]),
            ],
            review_turns=[],
            reviewers={"reviewer": reviewer},
        )
        view = service.new_idea(
            idea_text="add a greeting file somewhere sensible",
            repo_root=self.repo.as_posix(), engine="stub",
        )
        self.assertEqual(view["state"], "PLANNING")
        view = service.reply(
            conversation_id=view["conversation_id"], message="english is fine",
        )
        self.assertEqual(view["state"], "SPEC_READY")
        mission_id = view["mission_id"]

        # approval binds the digest + observed base commit
        view = service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        self.assertEqual(view["state"], "APPROVED")

        service.start_run(mission_id=mission_id)
        final = self._wait_state(service, mission_id, {"WAITING", "FAILED", "DRAFT_READY"})
        # no GitHub origin in the test repo → branch delivered locally
        self.assertEqual(final["state"], "WAITING")
        self.assertIn("branch is ready locally", final["blocked_reason"])
        self.assertTrue(final["evidence"]["passed"])
        self.assertTrue(final["review"]["approve"])
        self.assertEqual(final["review"]["reviewer_engine"], "reviewer")
        self.assertEqual(final["review"]["fallback_from"], [])

        prompt = reviewer.prompts[0]
        self.assertIn("BEGIN HARNESS-OBSERVED VERIFICATION RESULTS", prompt)
        self.assertIn(
            "against the exact reviewed head commit "
            + final["review"]["head_commit"],
            prompt,
        )
        self.assertIn("do not need to rerun them", prompt)
        self.assertIn(
            'argv (JSON): ["/usr/bin/grep", "-q", "hello", "src/out.txt"]',
            prompt,
        )
        self.assertIn("outcome: PASS", prompt)
        self.assertEqual(prompt.count("outcome: PASS"), 2)
        self.assertIn("exit code: 0", prompt)
        self.assertIn("timed out: false", prompt)
        self.assertRegex(prompt, r"duration: \d+ ms")
        self.assertEqual(prompt.count("<empty>"), 2)
        self.assertIn("stdout evidence", prompt)
        self.assertIn("stderr evidence", prompt)
        self.assertIn("END HARNESS-OBSERVED VERIFICATION RESULTS", prompt)

        # lineage answers "why does this branch exist"
        types = {step["node_type"] for step in service.lineage(mission_id)}
        self.assertIn("Idea", types)
        self.assertIn("Conversation", types)

    def test_wrong_digest_refused(self):
        service = self._service([proposal()], [APPROVE_REVIEW])
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        from agentos.mission import MissionError
        with self.assertRaises(MissionError):
            service.approve(
                mission_id=view["mission_id"], digest="sha256:" + "0" * 64,
                base_commit=view["mission"]["repository"]["base_commit"],
            )

    def test_writable_path_violation_stops_run(self):
        bad_script = (
            "echo rogue > rogue.txt && sleep 45"
        )
        service = self._service([proposal()], [APPROVE_REVIEW], script=bad_script)
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=mission_id)
        final = self._wait_state(service, mission_id, {"RECOVERY_REQUIRED"})
        # Since 0ea421c8 a change outside writable_paths is also reported
        # by where it lands.
        self.assertEqual(
            final["blocked_reason"],
            "writable-path violation: writable_paths.violation:rogue.txt"
            ";writable_paths.escape:rogue.txt")

    def test_verification_failure_fails_mission(self):
        noop_script = ledgered(
            "mkdir -p src && echo goodbye > src/out.txt && "
            "git add -A && git -c user.name=t -c user.email=t@t commit -qm wrong"
        )
        service = self._service([proposal(fix_budget=0)], [APPROVE_REVIEW], script=noop_script)
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=mission_id)
        final = self._wait_state(service, mission_id, {"FAILED"})
        self.assertEqual(final["blocked_reason"], "command_failed")

    def test_browser_unavailable_is_verification_failure_without_a_review(self):
        proposed = proposal()
        criterion = 'The greeting appears in the browser'
        proposed['mission']['success_criteria'].append(criterion)
        proposed['mission']['criterion_obligations'] = [{'criterion': criterion,
            'required_proof_type': 'browser', 'probe': {'kind': 'browser', 'target': 'preview',
                'path': '/', 'selector': 'main', 'text': 'hello'}}]
        service = self._service([proposed], [APPROVE_REVIEW])
        unavailable = {'status': 'unavailable', 'reason': 'visual_capture.manifest_invalid',
                       'detail': 'unknown top-level field', 'checks': []}
        with mock.patch('agentos.criterion_browser.observe', return_value=unavailable):
            final = self._run(service)
        self.assertEqual(final['state'], 'FAILED')
        self.assertIsNone(final['review'])
        self.assertIn('unknown top-level field', final['blocked_reason'])
        self.assertEqual(service.recovery_hint(final['mission_id'])['recommended_action'], 'retry_pipeline')

    def test_changed_symbol_closure_names_stale_out_of_scope_fixture(self):
        (self.repo / "agentos").mkdir(exist_ok=True)
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / "agentos" / "__init__.py").write_text("")
        (self.repo / "tests" / "__init__.py").write_text("")
        (self.repo / "agentos" / "policy.py").write_text("""
class Sample:
    def start(self):
        return self._old()

    def _old(self):
        return "old"
""")
        (self.repo / "tests" / "test_impacted.py").write_text("""
import unittest
from unittest import mock
from agentos.policy import Sample

class ImpactedFixtureTest(unittest.TestCase):
    def test_old_seam(self):
        with mock.patch.object(Sample, "_old"):
            Sample().start()
""")
        (self.repo / "tools" / "test_gate.py").write_text(
            "# Gate-bearing-repo marker: the impact closure requires this\n"
            "# file at the committed head; lane data lives in\n"
            "# tests/gate_manifest.json, the sole registry authority.\n")
        (self.repo / "tests" / "gate_manifest.json").write_text(json.dumps({
            "canonical_lanes": [["test_impacted"]],
            "hermetic_modules": ["test_impacted"],
        }))
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "add impact fixture")
        # The interpreter by absolute path: the stub's shell PATH may not
        # reach python3 (the Linux core keeps it in /usr/local/bin).
        script = ledgered(
            f"{shlex.quote(sys.executable)} -c \"from pathlib import Path; p=Path('agentos/policy.py'); "
            "p.write_text(p.read_text().replace('_old','_new'))\" && "
            "git add agentos/policy.py && "
            "git -c user.name=t -c user.email=t@t commit -qm 'replace seam'"
        )
        service = self._service(
            [proposal(
                goal="replace old sample seam",
                writable=("agentos/policy.py",),
                verify=[["/usr/bin/grep", "-q", "_new", "agentos/policy.py"]],
                fix_budget=0,
            )],
            [APPROVE_REVIEW],
            script=script,
        )
        view = service.new_idea(
            idea_text="replace old sample seam",
            repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )

        service.start_run(mission_id=mission_id)
        final = self._wait_state(service, mission_id, {"FAILED"})

        self.assertIn("tests/test_impacted.py", final["blocked_reason"])
        self.assertIn("amend the mission spec", final["blocked_reason"])
        self.assertTrue(final["blocked_reason"].startswith("command_failed: "))
        events = [node.payload for _, node in self.graph.neighbors(
            final["run_id"], edge_type="produced", direction="out")
            if node.type == "Event"]
        selected = next(event for event in events
                        if event.get("kind") ==
                        "verification.test_impact_selected")
        self.assertEqual(selected["added_modules"], ["test_impacted"])

    def test_overseer_block_prevents_delivery(self):
        # The reviewer contributes analysis only; the block derives from the
        # scorer's low grades (criterion means at/below threshold).
        blocking = {
            "criterion_analysis": "src/out.txt: not the promised content",
            "findings": ["src/out.txt: not the promised content"],
            "notes": "no", "reviewed_criteria": [],
        }
        service = self._service([proposal(fix_budget=0)], [blocking])
        service.review_scorer = FakeGradeScorer("A")
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=mission_id)
        final = self._wait_state(service, mission_id, {"FAILED"})
        self.assertIn("overseer blocked", final["blocked_reason"])

    def test_primary_reviewer_error_falls_back_to_secondary(self):
        primary = FailingOracle("primary", "oracle.primary_unavailable")
        secondary = StubOracle("secondary", [APPROVE_REVIEW])
        service = self._service([proposal()], [], reviewers={
            "primary": primary, "secondary": secondary,
        })

        final = self._run(service)

        self.assertEqual(final["state"], "WAITING")
        self.assertEqual(final["review"]["reviewer_engine"], "secondary")
        self.assertEqual(final["review"]["fallback_from"], [{
            "engine": "primary", "error_code": "oracle.primary_unavailable",
        }])
        self.assertEqual(len(review_prompts(primary)), 1)
        self.assertEqual(len(review_prompts(secondary)), 1)
        self.assertEqual(primary.prompts[0], secondary.prompts[0])
        self.assertIn("BEGIN HARNESS-OBSERVED VERIFICATION RESULTS",
                      primary.prompts[0])

    def test_every_reviewer_error_blocks_delivery(self):
        """When independents AND the same-vendor last resort all fail,
        delivery stays blocked with the full fallback trail recorded."""
        first = FailingOracle("first", "oracle.first_failed")
        second = FailingOracle("second", "oracle.second_failed")
        service = self._service([proposal()], [], reviewers={
            "first": first, "second": second,
        })

        final = self._run(service)

        self.assertEqual(final["state"], "FAILED")
        self.assertFalse(final["review"]["approve"])
        self.assertIsNone(final["review"]["reviewer_engine"])
        # trail: both independents, then the executor engine's own oracle
        # transport tried last (also scripted to fail here via empty turns)
        engines = [item["engine"] for item in final["review"]["fallback_from"]]
        self.assertEqual(engines[:2], ["first", "second"])
        self.assertIn("stub", engines)

    def test_run_engine_reviews_only_as_last_resort(self):
        """Outage degradation: independents are tried first; the run's own
        engine reviews (fresh context, recorded fallback) only when every
        independent failed — a same-vendor review beats a failed mission."""
        same_engine = StubOracle("stub", [APPROVE_REVIEW])
        failed = FailingOracle("independent", "oracle.independent_failed")
        service = self._service([proposal()], [], reviewers={
            "same-engine-alias": same_engine, "independent": failed,
        })

        final = self._run(service)

        self.assertEqual(final["state"], "WAITING")  # delivered locally
        self.assertTrue(final["review"]["approve"])
        self.assertEqual(final["review"]["reviewer_engine"], "stub")
        trail = final["review"]["fallback_from"]
        self.assertEqual(trail[0], {
            "engine": "independent", "error_code": "oracle.independent_failed",
        })  # (an exhausted same-vendor planner transport may also appear)
        self.assertEqual(len(same_engine.prompts), 1)

    def test_blocking_review_stops_reviewer_fallback(self):
        blocking = StubOracle("blocking", [{
            "criterion_analysis": "src/out.txt: mismatch",
            "findings": ["src/out.txt: mismatch"], "notes": "no",
            "reviewed_criteria": [],
        }])
        unused = StubOracle("unused", [APPROVE_REVIEW])
        service = self._service([proposal(fix_budget=0)], [], reviewers={
            "blocking": blocking, "unused": unused,
        })
        service.review_scorer = FakeGradeScorer("A")

        final = self._run(service)

        self.assertEqual(final["state"], "FAILED")
        self.assertEqual(final["review"]["reviewer_engine"], "blocking")
        self.assertEqual(final["review"]["fallback_from"], [])
        # A blocking review must stop REVIEWER fallback; the non-binding
        # choices audit may still consult the unused transport afterwards.
        self.assertEqual(review_prompts(unused), [])

    def test_decision_queue_and_answer(self):
        service = self._service([proposal()], [APPROVE_REVIEW])
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        decisions = service.open_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertIn("approve", decisions[0]["options"])
        service.answer_decision(
            decision_id=decisions[0]["decision_id"], choice="approve",
        )
        self.assertEqual(service.show(view["mission_id"])["state"], "APPROVED")
        self.assertEqual(service.open_decisions(), [])

    def test_context_free_revision_leaves_approval_open(self):
        service = self._service([proposal()], [APPROVE_REVIEW])
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )

        with self.assertRaisesRegex(
                service_module.ServiceError,
                "decision.revision_context_required"):
            service.answer_decision(
                decision_id=view["decision_id"], choice="revise",
            )

        self.assertEqual(service.show(view["mission_id"])["state"], "SPEC_READY")
        self.assertEqual(
            self.graph.neighbors(
                view["decision_id"], edge_type="answers", direction="in"),
            [],
        )
        self.assertEqual(
            {item["decision_id"] for item in service.open_decisions()},
            {view["decision_id"]},
        )


NO_OP_SENTINEL_SCRIPT = ledgered(
    "printf 'nothing to do here.\\n'",
    sentinel="AGENTOS-NO-CHANGES: outcome already holds on this base",
)
# Legacy protocol-complete executor whose diff is empty. The harness now
# decides no-change settlement from the observed candidate, not this prose.
COMPLETE_NOOP_SCRIPT = ledgered("true")
SENTINEL_WITH_DIFF_SCRIPT = ledgered(
    "mkdir -p src && echo hello > src/out.txt && "
    "git add -A && git -c user.name=t -c user.email=t@t commit -qm 'add greeting'",
    sentinel="AGENTOS-NO-CHANGES: nothing needed",
)


class BrokeredDeliveryDiagnosticsTest(unittest.TestCase):
    """Socket-free proof of the broker-to-Build blocked reason."""

    def setUp(self):
        from tests.test_access_broker import receipt_graph
        from agentos.access_broker import AccessBroker
        self.graph = self.enterContext(receipt_graph())
        self.graph.neighbors.return_value = []
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            dir=os.environ.get("AGENTOS_STATE_ROOT"))))
        self.remote = mock.Mock()
        self.remote.observe_create_or_recover.return_value = None
        self.service = SimpleNamespace(
            graph=self.graph, state_root=self.root, access_broker=AccessBroker(self.graph),
            remote_factory=mock.Mock(return_value=self.remote),
            _receipt_for=mock.Mock(return_value=None), _pr_body=mock.Mock(return_value="body"),
            delivery=SimpleNamespace(_defer_github=mock.Mock(return_value=None)),
            _observe=mock.Mock())
        self.run = SimpleNamespace(id="diagnostics-run")
        self.allocation = SimpleNamespace(repository_root=str(self.root), branch_name="agentos/diagnostics")
        self.payload = {"goal": "deliver", "repository": {
            "slug": "acme/private", "base_branch": "main", "base_commit": "a" * 40}}
        for name, value in (("_delivery_approval", SimpleNamespace(id="answer-1")),
                            ("_access_approval_check", None), ("_approved_review_digest", "review")):
            self.enterContext(mock.patch.object(MissionService, name, return_value=value))
        self.enterContext(mock.patch.object(service_module, "await_core_release", return_value=True))
        self.finish = self.enterContext(mock.patch.object(
            service_module.corrective_replan_mod, "finish_delivery_failure"))

    def _deliver(self):
        MissionService._deliver(self.service, "mission-1", self.run, self.allocation,
                                "b" * 40, self.payload, fast_path=True)
        call = self.service._observe.call_args
        self.assertEqual(call.args[1], "RECOVERY_REQUIRED")
        from agentos.build_product import project_build_detail
        build = project_build_detail({"mission_id": "mission-1", "state": call.args[1],
                                      "blocked_reason": call.kwargs["blocked"], "mission": self.payload})
        self.assertEqual(build["operator"]["blocked_reason"], call.kwargs["blocked"])
        self.assertEqual(build["recovery"]["reason"], call.kwargs["blocked"])
        return build["recovery"]["reason"]

    def test_plain_exception_reaches_blocked_build_and_replay_with_sanitized_diagnostics(self):
        from agentos.access_broker import AccessBroker
        token = "github_pat_private_test_token"
        url = "https://user:password@github.test/path?token=private"
        self.remote.create_or_recover.side_effect = ValueError(f"draft rejected {token} {url}")
        blocked = self._deliver()
        self.assertIn("delivery failed: access.provider_failure: ValueError: draft rejected", blocked)
        for secret in (token, url, "user:password"):
            self.assertNotIn(secret, blocked)
        error = self.service.delivery._defer_github.call_args.args[2]
        self.assertEqual(error.code, "access.provider_failure")
        self.assertEqual(blocked, f"delivery failed: {error}")
        self.finish.assert_called_once_with(self.service, "mission-1", blocked)
        self.service.access_broker = AccessBroker(self.graph)
        self.assertEqual(self._deliver(), blocked)
        self.remote.create_or_recover.assert_called_once()

    def test_coded_exception_keeps_code_and_legacy_receipt_keeps_old_blocked_reason(self):
        from agentos.runner.deliver import DeliveryError
        self.remote.create_or_recover.side_effect = DeliveryError("github.refused", "draft denied")
        self.assertEqual(self._deliver(),
                         "delivery failed: github.refused: DeliveryError: github.refused: draft denied")
        # Simulate a historical serialized receipt, before diagnostics existed.
        from agentos.storage import node_reads
        failure = next(node for node in node_reads.select(self.graph, "Receipt", limit=10)
                       if node.payload.get("access_status") == "failure")
        failure.payload.pop("diagnostics")
        self.assertEqual(self._deliver(), "delivery failed: github.refused")
        self.remote.create_or_recover.assert_called_once()


class ScriptedPullRequestRemote:
    """Synthetic GitHub: drafts one PR, then answers scripted reads.

    Each read records the PR URL it was asked about; any mutation fails."""

    def __init__(self):
        self.roots, self.reads, self.observed = [], [], []

    def create_or_recover(self, plan):
        return PullRequestRecord(
            number=42, url=f"https://github.com/{plan.repository}/pull/42",
            repository=plan.repository, base_branch=plan.base_branch,
            head_branch=plan.head_branch, head_commit=plan.head_commit,
            is_draft=True)

    def observe_pull_request(self, record):
        self.observed.append(record.url)
        read = self.reads.pop(0) if self.reads else {"state": "OPEN"}
        return {"head_commit": record.head_commit, **read}

    def _mutation(self, *args, **kwargs):
        raise AssertionError("observation attempted a GitHub mutation")

    merge_exact_head = push_delivery_head = _mutation
    close_superseded_pull_request = _mutation


class DetachedDeliverySettlementLoopTest(ServiceLoopFixture):
    """A delivered Build whose repository is gone here still settles."""

    _service = ServiceLoopTest._service
    _run = ServiceLoopTest._run
    _wait_state = ServiceLoopTest._wait_state
    _last_verification = ServiceLoopTest._last_verification

    def setUp(self):
        super().setUp()
        self.repo = Path(self.tmp.name).resolve() / "delivered"
        copy_repository_fixture(self.repo, origin=True)
        self.bind_checkout()

    def test_maintenance_settles_old_detached_closed_delivery_by_pr_url(self):
        remote = ScriptedPullRequestRemote()
        service = self._service([proposal()], [APPROVE_REVIEW])

        def remote_factory(root):
            if not Path(root).is_dir():
                raise FileNotFoundError(str(root))
            remote.roots.append(Path(root))
            return remote

        service.remote_factory = remote_factory
        view = self._run(service)
        self.assertEqual(view["state"], "DRAFT_READY", view["blocked_reason"])
        mission_id = view["mission_id"]
        pr = [node for _, node in self.graph.neighbors(
            view["run_id"], edge_type="delivered_as", direction="out")
            if node.type == "PullRequest"][-1]
        # The checkout is gone and was never registered; the delivery is
        # months old by the time the background sweep reaches it.
        shutil.rmtree(self.repo)
        self.assertFalse((self.state_root / "repositories.json").exists())
        remote.roots.clear()
        remote.reads = [{"state": "CLOSED"}, {"state": "CLOSED"}]
        months_later = service_module.time.time() + 90 * 86400
        with mock.patch("agentos.service.time.time", return_value=months_later):
            outcomes = service.reconcile_supersession_cleanup()

        settled = [item for item in outcomes if item.get("mission_id") == mission_id]
        self.assertEqual(len(settled), 1, outcomes)
        self.assertEqual(settled[0]["reason"], "observed_closed")
        self.assertTrue(settled[0]["finalized"])
        self.assertEqual(remote.observed, [pr.payload["url"]] * 2)
        # Read from the state root: no checkout is needed or touched.
        self.assertEqual(remote.roots, [self.state_root])
        self.assertEqual(service.show(mission_id)["state"], "CANCELLED")
        close_out = [node.payload["detail"] for _, node in self.graph.neighbors(
            mission_id, edge_type="produced", direction="out")
            if node.type == "Event" and node.payload.get("trigger") == "delivery_closed"]
        self.assertEqual([detail["close_out"] for detail in close_out],
                         ["closed_unmerged"])
        self.assertEqual(service.reconcile_supersession_cleanup(), [])


class AlreadySatisfiedLoopTest(ServiceLoopFixture):
    """arch-fix T2: the AGENTOS-NO-CHANGES no-op sentinel, and the
    spoof-resistance invariant — the sentinel can only reclassify a run whose
    diff was ALREADY empty; a real diff always goes through normal
    verification untouched, sentinel or not."""

    def _service(self, script, writable=("src",), verify=None):
        transports = {
            "stub": StubOracle("stub", [proposal(writable=writable, verify=verify)]),
            "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
        }
        service = MissionService(
            self.graph, state_root=self.state_root, persistence=self.persistence(),
            oracle_transports=transports, engines={"stub": StubEngine(script)},
        )
        service.review_scorer = FakeGradeScorer()
        return service

    def _wait_state(self, service, mission_id, states):
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in states else None

        return wait_until(
            reached,
            describe=lambda: (
                f"never reached {states}; last: {last['view']['state']} "
                f"({last['view']['blocked_reason']})"),
        )

    def _run(self, service, states):
        view = service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"],
        )
        service.start_run(mission_id=view["mission_id"])
        return self._wait_state(service, view["mission_id"], states)

    def test_sentinel_with_empty_diff_lands_already_satisfied(self):
        # The claim is not just trusted: the harness replays the mission's
        # own verification_commands against the untouched base first. Use a
        # command that genuinely passes against the fixture's base commit
        # (README.md already contains "hi") so the replay is a real pass,
        # not a rubber stamp.
        service = self._service(
            NO_OP_SENTINEL_SCRIPT,
            verify=[["/usr/bin/grep", "-q", "hi", "README.md"]],
        )
        final = self._run(service, {"ALREADY_SATISFIED", "FAILED"})
        self.assertEqual(final["state"], "ALREADY_SATISFIED")
        self.assertEqual(
            final["blocked_reason"], "outcome already holds on this base")
        self.assertTrue(final["evidence"]["passed"])
        self.assertEqual(final["evidence"]["commands"], 1)
        # Since 6a442e35 the run also carries its executor-decision-ledger
        # Evidence; select the verification evidence by its observations.
        evidence_nodes = [
            node for _, node in self.graph.neighbors(
                final["run_id"], direction="out")
            if node.type == "Evidence"
            and "observations" in node.payload
        ]
        self.assertEqual(len(evidence_nodes), 1)
        evidence_payload = evidence_nodes[0].payload
        self.assertEqual(len(evidence_payload["observations"]), 1)
        self.assertEqual(evidence_payload["observations"][0]["exit_code"], 0)
        self.assertEqual(
            evidence_payload["already_satisfied_claim"]["reason"],
            "outcome already holds on this base")
        receipt = final["outcome_receipt"]
        self.assertEqual(receipt["overall"], "already_satisfied")
        self.assertEqual(receipt["claims"]["verified"]["status"], "confirmed")
        for claim in (
            "candidate", "pull_request", "merged", "deployed",
            "independently_reviewed",
        ):
            self.assertEqual(
                receipt["claims"][claim]["status"], "not_applicable")
        self.assertEqual(receipt["residual_risk"], [])
        # The story renders the executor decision ledger after execution
        # (6a442e35), shifting the review/base items one slot later.
        self.assertIn(
            "review was not applicable", final["story"][5]["text"])
        self.assertIn(
            "already held on the approved base", final["story"][6]["text"])

        build = BuildProduct(service).get(final["mission_id"])
        self.assertEqual(build["state"], "Finished")
        self.assertEqual(
            build["outcome_receipt"]["delivered"],
            "Recorded as already satisfied without a new change. "
            "Required evidence is incomplete for 1 criterion.")
        levels = {
            level["key"]: level["status"]
            for level in build["outcome_receipt"]["proof_levels"]
        }
        self.assertEqual(levels["verified"], "confirmed")
        self.assertEqual(levels["candidate"], "not_applicable")

    def test_failed_run_retry_can_settle_without_model_sentinel(self):
        ready = self.state_root / "already-satisfied-ready"
        service = self._service(
            "true",
            verify=[["/bin/test", "-f", str(ready)]],
        )
        failed = self._run(service, {"FAILED"})
        failed_run = failed["run_id"]

        ready.write_text("ready\n", encoding="utf-8")
        service.retry_run(failed["mission_id"])
        final = self._wait_state(
            service, failed["mission_id"], {"ALREADY_SATISFIED", "FAILED"})

        self.assertEqual(final["state"], "ALREADY_SATISFIED")
        self.assertNotEqual(final["run_id"], failed_run)
        self.assertEqual(
            final["outcome_receipt"]["overall"], "already_satisfied")
        self.assertEqual(
            final["outcome_receipt"]["claims"]["verified"]["status"],
            "confirmed")
        self.assertEqual(final["outcome_receipt"]["unresolved_work"], [])
        self.assertIsNone(final["outcome_receipt"]["recovery"])
        self.assertIn(
            "needed no delivery", final["story"][-1]["text"])

    def test_sentinel_whose_verification_fails_on_base_is_rejected(self):
        # The default proposal's verification_commands check for
        # src/out.txt, which does not exist on the fixture's base commit —
        # the replay must fail, and the claim must be refused rather than
        # trusted: the mission lands FAILED via the new distinct trigger,
        # never ALREADY_SATISFIED.
        service = self._service(NO_OP_SENTINEL_SCRIPT)
        final = self._run(service, {"ALREADY_SATISFIED", "FAILED"})
        self.assertEqual(final["state"], "FAILED")
        self.assertNotEqual(final["blocked_reason"], "run produced no changes")
        self.assertIn(
            "outcome already holds on this base", final["blocked_reason"])

    def test_empty_diff_without_nochanges_sentinel_is_verified_and_settled(self):
        service = self._service(
            "printf 'already done\n'",
            verify=[["/usr/bin/grep", "-q", "hi", "README.md"]],
        )
        final = self._run(service, {"ALREADY_SATISFIED", "FAILED"})
        self.assertEqual(final["state"], "ALREADY_SATISFIED")
        self.assertEqual(
            final["blocked_reason"],
            "executor completed successfully with no candidate changes")

    def test_sentinel_with_real_diff_proceeds_through_verification(self):
        # Attempt-1 review blocker: a rambling executor that both makes a
        # real change AND emits the sentinel must still go through NORMAL
        # verification, producing a real Evidence node — the sentinel is
        # consulted only inside the empty-diff branch, so a non-empty diff
        # never even reads the stream. "agentos/service.py" is a
        # workflow.guarded_paths pattern, so this declares the guarded lane
        # deterministically regardless of the ambient workflow.mode policy
        # default — the script itself still only ever writes under "src".
        service = self._service(
            SENTINEL_WITH_DIFF_SCRIPT, writable=("src", "agentos/service.py"))
        final = self._run(
            service,
            {"WAITING", "FAILED", "DRAFT_READY", "ALREADY_SATISFIED"},
        )
        self.assertEqual(final["state"], "WAITING")
        self.assertIn("branch is ready locally", final["blocked_reason"])
        self.assertTrue(final["evidence"]["passed"])

    def test_changed_candidate_with_plain_final_proceeds(self):
        service = self._service(
            "mkdir -p src && echo hello > src/out.txt && "
            "echo 'Implemented the approved change and checked the file'",
            writable=("src", "agentos/service.py"))

        final = self._run(service, {"FAILED", "DRAFT_READY", "WAITING"})

        self.assertEqual(final["state"], "WAITING")
        self.assertTrue(final["evidence"]["passed"])
        ledgers = [
            node for _, node in self.graph.neighbors(
                final["run_id"], edge_type="produced", direction="out")
            if node.type == "Evidence"
            and node.payload.get("schema") == "executor-decision-ledger.v1"
        ]
        self.assertEqual(len(ledgers), 1)
        self.assertEqual(ledgers[0].payload["ledger_source"], "harness_default")

    def _historical_protocol_failure(self, *, bound):
        """A changed candidate failed by the legacy executor-protocol gate.

        That gate ran before verification, so the candidate it left was
        never committed or bound. ``bound`` then commits it and records the
        manifest binding that verification records, the shape
        retry_pipeline's candidate check accepts."""
        service = self._service(
            "mkdir -p src && echo hello > src/out.txt && echo done",
            writable=("src", "agentos/service.py"),
        )

        def legacy_protocol_gate(
            instance, mission_id, run, _allocation, _manager, **kwargs,
        ):
            instance._observe(
                mission_id, "FAILED", trigger="provider_failed",
                cursor=kwargs.get("cursor"),
                blocked=("run.executor_incomplete: changed candidate omitted "
                         "the required terminal AGENTOS-COMPLETE claim"),
            )

        with mock.patch.object(
            MissionService, "_verify_and_review_inner",
            new=legacy_protocol_gate,
        ):
            failed = self._run(service, {"FAILED"})
        if bound:
            from agentos import manifest as manifest_mod
            from agentos.runner.worktrees import WorktreeAllocation
            run = self.graph.require(failed["run_id"])
            allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
            manager = service._worktree_manager(allocation.repository_root)
            head = manager.commit_all(allocation, message="agentos: legacy candidate")
            binding = manifest_mod.manifest_observation_payload(
                manifest_mod.generate_manifest(
                    allocation.worktree_path, allocation.base_commit, head),
                manager.observe_candidate_stats(allocation))
            event = self.graph.put_node(
                "Event", {"kind": "manifest.observed", **binding}, {"creator": "test"})
            self.graph.put_edge(run.id, event.id, "produced")
        return service, failed

    def test_historical_protocol_failure_resumes_same_candidate(self):
        service, failed = self._historical_protocol_failure(bound=True)
        failed_run_id = failed["run_id"]
        hint = service.recovery_hint(failed["mission_id"])
        self.assertEqual(hint["recommended_action"], "retry_pipeline")
        self.assertIsNone(service.retry_refusal(failed["mission_id"], "retry_pipeline"))

        service.retry_pipeline(failed["mission_id"])
        final = self._wait_state(
            service, failed["mission_id"],
            {"WAITING", "FAILED", "DRAFT_READY", "ALREADY_SATISFIED"},
        )
        self.assertEqual(final["state"], "WAITING")
        self.assertEqual(final["run_id"], failed_run_id)
        self.assertTrue(final["evidence"]["passed"])

    def test_historical_protocol_failure_on_uncommitted_candidate_is_not_resumed(self):
        """retry_pipeline refuses a candidate that is not committed and bound
        (storage.pipeline_restart_candidate_changed), so neither the hint
        nor retry_refusal may offer it (Builds 01M6WRVYAW, 01M6WQ0RY8,
        2026-11-08). retry_run is not admitted here, so the advice is replan."""
        service, failed = self._historical_protocol_failure(bound=False)
        mission_id = failed["mission_id"]
        self.assertEqual(
            service._recovery_eligibility(mission_id).retry_pipeline, "eligible")
        hint = service.recovery_hint(mission_id)
        self.assertEqual(hint["recommended_action"], "replan")
        self.assertEqual(hint["recovery_code"], "storage.pipeline_restart_candidate_changed")
        self.assertIn(failed["run_id"], hint["reason"])
        refusal = service.retry_refusal(mission_id, "retry_pipeline")
        self.assertEqual((refusal["requested_action"], refusal["recovery_hint"]),
                         ("retry_pipeline", hint))
        self.assertIsNotNone(service.retry_refusal(mission_id, "retry_run"))
        self.assertEqual(service.show(mission_id)["recovery_hint"], hint)

    def test_changed_candidate_with_completion_claim_proceeds(self):
        service = self._service(
            ledgered(
                "mkdir -p src && echo hello > src/out.txt",
                sentinel="AGENTOS-COMPLETE: implementation and checks finished",
            ),
            writable=("src", "agentos/service.py"),
        )
        final = self._run(service, {"FAILED", "DRAFT_READY", "WAITING"})

        self.assertEqual(final["state"], "WAITING")
        self.assertTrue(final["evidence"]["passed"])

    def test_changed_candidate_with_killed_background_task_names_cause(self):
        # A claude-shaped stream whose last assistant text carries no
        # final assistant prose, followed by the reap-burst shape a
        # backgrounded task leaves when the process exits while it is still
        # running (background_tasks_changed -> task_updated status=killed ->
        # task_notification -> background_tasks_changed empty). The FAILED
        # blocked_reason must name that cause distinctly from the generic
        # formatting error. The candidate must be retried, not verified.
        stream_lines = [
            json.dumps({"type": "system", "subtype": "init", "session_id": "abc"}),
            json.dumps({"type": "assistant", "message": {"content": [
                {"type": "text", "text": "Kicked off the suite in the "
                                          "background and stopped there."},
            ]}}),
            json.dumps({"type": "system", "subtype": "background_tasks_changed",
                        "tasks": [{"id": "bg-1", "status": "running"}]}),
            json.dumps({"type": "system", "subtype": "task_updated",
                        "task": {"id": "bg-1", "status": "killed"}}),
            json.dumps({"type": "system", "subtype": "task_notification",
                        "status": "stopped",
                        "message": "background command finished"}),
            json.dumps({"type": "system", "subtype": "background_tasks_changed",
                        "tasks": []}),
        ]
        script = (
            "mkdir -p src && echo hello > src/out.txt && cat <<'STREAMEOF'\n"
            + "\n".join(stream_lines) + "\nSTREAMEOF"
        )
        service = self._service(script, writable=("src", "agentos/service.py"))
        service.engines["stub"].parse_stream = ClaudeAdapter(
            executable=Path("/bin/sh")).parse_stream

        final = self._run(service, {"FAILED", "DRAFT_READY", "WAITING"})

        self.assertEqual(final["state"], "FAILED")
        self.assertTrue(
            final["blocked_reason"].startswith("run.executor_interrupted"))
        self.assertIn("background task", final["blocked_reason"])
        self.assertIn("killed", final["blocked_reason"])
        hint = service.recovery_hint(final["mission_id"])
        self.assertEqual(hint["recommended_action"], "retry_run")


class ExecutorPromptTemplateTest(unittest.TestCase):
    """arch-fix T2: the HARNESS CONTRACT fix — the prompt must state the
    host-commit truth and never tell a sandboxed executor to commit its own
    work (it cannot; the worktree's .git is read-only by design)."""

    def test_prompt_never_instructs_the_executor_to_commit(self):
        service = MissionService.__new__(MissionService)
        service.engines = {}
        payload = {
            "goal": "g", "outcome": "o", "included_scope": [],
            "excluded_scope": [], "writable_paths": [],
            "success_criteria": [], "verification_commands": [],
        }
        prompt = service._executor_prompt(payload, "branch")
        self.assertNotIn("commit your work", prompt)
        self.assertNotIn("commit when coherent", prompt)
        self.assertIn("leave your changes uncommitted", prompt)
        self.assertIn("the harness commits your work after the run", prompt)
        self.assertIn("the harness owns completion", prompt)
        self.assertIn("Do not run the full repository suite", prompt)
        self.assertIn("Do not spawn another agent", prompt)
        self.assertNotIn("AGENTOS-COMPLETE: <one-line summary>", prompt)

class RemoteLaunchPromptNoteTest(NativeGraphCase):
    """arch-fix T2: prompt_note plumbing moved INTO _executor_prompt, so the
    remote launch path — which used to build its prompt straight from
    _executor_prompt and drop the note entirely — now inherits it exactly
    like the local path does.

    On the native store the remote launch runs through
    agentos/storage/service_launch.start; its placement, capacity and
    dispatch seams are stubbed so the test stays on prompt plumbing."""

    def test_remote_launch_prompt_carries_the_engine_note(self):
        from agentos.storage import service_launch
        service = self.make_service(engines={
            "stub": SimpleNamespace(prompt_note="never touch the sandbox network"),
        })
        self.addCleanup(close_recorders)
        self.addCleanup(service.notifier.close)
        mission_payload = {
            "engine": "stub", "goal": "g", "outcome": "o",
            "included_scope": [], "excluded_scope": [], "writable_paths": [],
            "success_criteria": [], "verification_commands": [],
            "repository": {"root": "/repo", "base_commit": "0" * 40},
        }
        service.graph.require = mock.Mock(return_value=SimpleNamespace(payload=mission_payload))
        service.graph.neighbors = mock.Mock(return_value=[])
        service.graph.iter_type = mock.Mock(return_value=[])
        # The launch consumes a bound approval Answer for this exact mission.
        digest = mission_digest(mission_payload)
        service._delivery_approval = mock.Mock(return_value=SimpleNamespace(
            id="answer-1", payload={
                "choice": "approve", "digest": digest, "base_commit": "0" * 40,
                approval_binding.BINDING_FIELD: approval_binding.issue(digest)}))
        service._mission_row = mock.Mock(
            return_value={"state": "APPROVED", "blocked_reason": None})
        assessment = SimpleNamespace(blocker=None, running_by_host={}, fingerprint="fixture")
        service._admission_assessment = mock.Mock(return_value=assessment)
        service._cursor_for = mock.Mock(return_value=SimpleNamespace(version=1))
        service._leave_queue = mock.Mock()
        host = SimpleNamespace(name="host-1", engine_slot_cap=lambda _: 1, repository_path="/repo")
        service.remote_hosts = (host,)
        service._eligible_remote = mock.Mock(return_value=host)
        # Selection records the registry the host came from.
        service._remote_selection_identities[id(host)] = "fixture-registry"
        # The placement canary gate runs between selection and launch; it is
        # mocked here so this test stays focused on prompt plumbing.
        service._remote_launch_canary = mock.Mock(
            return_value=SimpleNamespace(
                profile_binding="b" * 64,
                to_evidence=lambda: {"profile_binding": "b" * 64}))
        service._launch_remote_engine = mock.Mock(
            return_value=SimpleNamespace(id="run-1"))
        service._event = mock.Mock()
        service.show = mock.Mock(return_value={"state": "RUNNING"})

        def worker(graph, *, launch, **kwargs):
            # One admitted reservation, as the dispatch worker hands it over.
            return SimpleNamespace(run=lambda *args, **options: launch(
                graph, {"run_id": "run-1", "reservation_id": "r1"}))

        with mock.patch.object(service_launch, "host_binding", return_value={"host": "host-1"}), \
                mock.patch.object(service_launch, "_serving", side_effect=lambda _service, served, _slug: served), \
                mock.patch.object(service_launch, "bound_service", return_value=service), \
                mock.patch.object(service_launch, "close_bound_service"), \
                mock.patch.object(service_launch, "DispatchWorker", side_effect=worker), \
                mock.patch("agentos.program_admission.launch_blocker", return_value=None), \
                mock.patch("agentos.review_queue.launch_blocker", return_value=None), \
                mock.patch("agentos.program_candidates.launch_candidate", return_value=(None, None)):
            result = service.start_run(mission_id="mission-1")

        self.assertEqual(result["state"], "RUNNING")
        service._launch_remote_engine.assert_called_once()
        prompt = service._launch_remote_engine.call_args.kwargs["prompt"]
        self.assertIn(
            "ENGINE NOTE (overrides anything above that conflicts): "
            "never touch the sandbox network",
            prompt,
        )


class LocalClaudeToolModeTest(NativeCase):
    """Host-only caller proofs: synthetic children own fresh process groups.

    The graph is a native ProjectGraph. The storage config read and the
    supervisor-side storage open are stubbed seams that answer with this
    graph's own scope; preparation, admission, configuration validation and
    the integrated permission owner are real.
    No fake handle ever names the caller or its process group.
    """

    def setUp(self):
        super().setUp()
        from tests.test_claude_process import CHILD, SANDBOX
        from agentos.runner import sandbox
        from agentos.runner.worktrees import WorktreeAllocation
        from agentos import workflow_profiles
        scratch = os.environ.get("AGENTOS_STATE_ROOT")
        if scratch:
            Path(scratch).mkdir(parents=True, exist_ok=True)
        directory = tempfile.TemporaryDirectory(dir=scratch)
        self.addCleanup(directory.cleanup)
        # macOS temporary directories sit behind /var -> /private/var.
        self.root = Path(directory.name).resolve()
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        self.state = self.root / "state"
        self.state.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {"AGENTOS_STATE_ROOT": str(self.state)}))
        host = self.identities.host(self.scope.workspace, "local claude host")
        self.graph.runtime_config = {"host": host}
        self.graph.state_root = self.state
        ordinary = '''
if "manual" not in sys.argv:
    sys.stdin.read()
    for identity, name in (("call-1", "Bash"), ("call-2", "Write")):
        print(json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": identity, "name": name,
             "input": {"secret": "not-evidence"}}]}}), flush=True)
    root.joinpath("executions").write_text('{"ordinary": true}\\n')
    sys.exit(0)
'''
        # Reuse the certified adapter's synthetic child for permission traffic.
        child = CHILD.replace('grandchild = None', ordinary + '\ngrandchild = None')
        for name, source in (("claude-fixture", f"#!{sys.executable}\n" + child),
                             ("sandbox-fixture", SANDBOX)):
            path = self.root / name
            path.write_text(source)
            path.chmod(0o700)
        token = self.state / "claude-oauth-token"
        token.write_text("synthetic-caller-token\n")
        token.chmod(0o600)
        self.adapter = ClaudeAdapter(executable=self.root / "claude-fixture", state_root_path=self.state)
        self.adapter.spawn_stagger_seconds = 0
        self.mode, self.child_mode = None, "normal"
        environment = self.adapter.environment
        self.adapter.environment = lambda: {**environment(), "FIXTURE_MODE": self.child_mode}
        self.ordinary_prepare = self.enterContext(mock.patch.object(
            self.adapter, "prepare_run", wraps=self.adapter.prepare_run))
        self.permission_prepare = self.enterContext(mock.patch.object(
            self.adapter, "prepare_permission_run", wraps=self.adapter.prepare_permission_run))
        self.enterContext(mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=
            sandbox.HostWriteSandboxCapability("Seatbelt", True, "fail-closed")))
        self.enterContext(mock.patch.object(sandbox, "SANDBOX_EXEC", str(self.root / "sandbox-fixture")))
        self.enterContext(mock.patch("agentos.execution_admission.SANDBOX_EXEC", str(self.root / "sandbox-fixture")))
        self.enterContext(mock.patch("agentos.runner.engine_credentials.worker_home", return_value=None))
        enum = service_module.policy_mod.get_enum
        self.enterContext(mock.patch.object(service_module.policy_mod, "get_enum", side_effect=
            lambda key: (self.mode or "off") if key == "claude.tool_interrupt_mode" else enum(key)))
        self.storage = {"workspace": str(self.scope.workspace), "principal": str(self.scope.principal),
                        "project": str(self.project), "host": str(host), "dsn": "private-native-dsn"}
        self.storage_select = self.enterContext(mock.patch(
            "agentos.runner.claude_process._storage_authority", return_value=self.storage))
        self.native = SimpleNamespace(require=self.graph.require, close=mock.Mock())
        self.storage_open = self.enterContext(mock.patch(
            "agentos.runner.claude_process._open_authority_storage", return_value=self.native))
        lane = {"workflow_mode": "guarded", "workflow_profile": workflow_profiles.profile("guarded").binding()}
        self.enterContext(mock.patch.object(MissionService, "_recorded_lane", return_value=lane))
        self.payload = proposal()["mission"]
        self.payload.update(engine="claude", model="claude-opus-5-5", execution_effort="high",
                            repository={"root": str(self.repo), "base_commit": _git(self.repo, "rev-parse", "HEAD")})
        # The tests read the created Mission node as self.mission.
        self.mission = NativeCase.mission(self, "mission-caller", goal=self.payload["goal"], payload=self.payload)
        self.allocation = WorktreeAllocation("run-caller", str(self.repo),
            self.payload["repository"]["base_commit"], "fixture-branch", str(self.repo), "2026-11-19T00:00:00Z")
        self.service = object.__new__(MissionService)
        self.service.graph, self.service.state_root = self.graph, self.state
        self.service.engines = {"claude": self.adapter, "stub": StubEngine("printf ordinary")}
        self.service._active_obligation_block = mock.Mock(return_value=None)
        self.service.executor = SimpleNamespace(launch=mock.Mock(side_effect=self.execute))
        def record(handle):
            # Match native registration's immutable Run/PID/directory contract.
            run = self.graph.require(handle.run_node_id)
            self.assertEqual(run.type, "Run")
            self.assertEqual(run.payload["supervisor_pid"], handle.supervisor_pid)
            self.assertEqual(run.payload["run_dir"], str(handle.paths.run_dir))
        self.service.registry = SimpleNamespace(record=mock.Mock(side_effect=record))
        self.service._observe = mock.Mock()
        self.owner = lambda: False
        self.deadline = 3
        self.result = None

    def execute(self, **options):
        from agentos.runner.claude_process import run_claude_process
        from agentos.runner.process import ProcessHandle, RunPaths
        paths = RunPaths(options["run_dir"])
        self.assertEqual(options["cwd"], self.repo)
        self.assertEqual(options["timeout_seconds"], 120)
        if "claude_launch" in options:
            launch = options["claude_launch"]
            bound = self.graph.require(f"claude-run:{launch.run_id}")
            self.assertEqual(bound.payload["run"], options["run_node_id"])
            self.assertEqual(bound.payload["session_id"], launch.session_id)
            self.assertEqual(bound.payload["run_payload"], options["attachment"]["run_payload"])
            self.assertEqual(bound.provenance["mission"], self.mission.id)
            owned = self.graph.require(f"claude-session:{launch.session_id}")
            self.assertEqual(owned.payload["run"], launch.run_id)
            self.assertEqual(options["claude_authority"].state_root, self.state)
            with paths.stdout.open("wb") as stdout, paths.stderr.open("wb") as stderr:
                self.result = run_claude_process(self.graph, launch=launch,
                    authority=options["claude_authority"], cwd=options["cwd"], prompt=options["prompt"],
                    prepared=PreparedRun(tuple(options["argv"]), options["environment"]),
                    stdout=stdout, stderr=stderr, hard_deadline_seconds=self.deadline,
                    credential_environment_keys=options["credential_environment_keys"],
                    cancelled=self.owner, poll_interval=0.005, resource_limits=options["resource_limits"])
                self.assertTrue(self.result.provider_group_dead)
                pid = self.result.pid
        else:
            with paths.stdout.open("wb") as stdout, paths.stderr.open("wb") as stderr:
                child = subprocess.Popen(options["argv"], cwd=options["cwd"], env=options["environment"],
                    stdin=subprocess.PIPE, stdout=stdout, stderr=stderr, start_new_session=True)
                child.communicate(options["prompt"].encode(), timeout=3)
                self.assertEqual(child.returncode, 0)
                pid = child.pid
        self.assertNotEqual(pid, os.getpid())
        identity = self.repo / "identity"
        if identity.exists():
            fields = json.loads(identity.read_text())
            self.assertEqual((fields["pgid"], fields["sid"]), (pid, pid))
            self.assertIsNone(fields["graph_authority"])
            self.assertIsNone(fields["credential_fd"])
            self.assertEqual(fields["credential"], "synthetic-caller-token")
        return ProcessHandle(options["run_node_id"], pid, paths)

    def spawn(self):
        return self.service._spawn_local_candidate(mission_id=self.mission.id, payload=self.payload,
            allocation=self.allocation, prompt="Inspect λ", run_id="run-caller", reservation_id="reservation")

    def held(self):
        from agentos import tool_interrupts
        return [tool_interrupts.state(self.graph, node.payload["interrupt_id"])
                for node in self.graph.nodes_of_type("Event", limit=1000)
                if node.payload.get("kind") == "tool_interrupt.held" and not node.payload.get("supersedes")]

    def answer(self, held, choice, **options):
        from agentos import tool_interrupts
        return tool_interrupts.answer(self.graph, held["interrupt_id"], choice=choice, actor="owner",
            answer_id=f"{held['interrupt_id']}:{choice}", digest=held["digest"], **options)

    def approve(self):
        for held in self.held():
            if held["status"] == "held":
                self.answer(held, "approve")
        return False

    def executions(self):
        path = self.repo / "executions"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def test_absent_and_explicit_off_preserve_ordinary_launch(self):
        for mode in (None, "off"):
            with self.subTest(mode=mode):
                self.mode = mode
                handle, payload, _ = self.spawn()
                self.assertNotIn("claude_tool_interrupt_mode", payload)
                self.assertNotIn("claude_authority", self.service.executor.launch.call_args.kwargs)
                self.assertIn("acceptEdits", self.service.executor.launch.call_args.kwargs["argv"])
                self.assertEqual(self.executions(), [{"ordinary": True}])
                self.assertEqual(self.held(), [])
                self.assertEqual(self.graph.nodes_of_type("Evidence", limit=100)[-1].payload["kind"], "execution_admission")
                shutil.rmtree(handle.paths.run_dir)
        self.assertEqual(self.ordinary_prepare.call_count, 2)
        self.permission_prepare.assert_not_called()
        self.storage_select.assert_not_called()

    def test_shadow_records_each_call_without_authority_or_approval(self):
        from agentos.runner.claude import observe_local_claude
        self.mode = "shadow"
        self.storage_select.side_effect = RuntimeError("no authority")
        handle, payload, _ = self.spawn()
        run = self.graph.put_node("Run", payload, {"creator": "agentos", "mission": self.mission.id},
                                  node_id=handle.run_node_id)
        self.service._record_run_usage(run)
        for _ in range(2):
            observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        evidence = [node.payload for node in self.graph.nodes_of_type("Evidence", limit=100)
                    if node.payload.get("kind") == "claude.tool_interrupt.shadow"]
        self.assertEqual({item["tool"] for item in evidence}, {"Bash", "Write"})
        self.assertEqual(len(evidence), 2)
        for item in evidence:
            self.assertEqual(item["mission"], self.mission.id)
            self.assertEqual(item["reason"], "manual_permission_required")
        self.assertNotIn("not-evidence", json.dumps(evidence))
        self.assertEqual(self.held(), [])
        self.assertEqual(self.executions(), [{"ordinary": True}])
        self.storage_select.assert_not_called()
        self.permission_prepare.assert_not_called()
        with handle.paths.stdout.open("ab") as stream:
            stream.write(b'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"call-3","name":"Edit"}]}}\n')
        with mock.patch.object(self.graph, "transaction", side_effect=RuntimeError("observer failed")):
            observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        self.assertEqual(self.executions(), [{"ordinary": True}])
        observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        observed = [node for node in self.graph.nodes_of_type("Evidence", limit=100)
                    if node.payload.get("kind") == "claude.tool_interrupt.shadow"]
        self.assertEqual(len(observed), 3)

    def test_enforce_holds_pauses_and_executes_once_then_registers_actual_run(self):
        self.mode = "enforce"
        states = []
        def owner():
            for held in self.held():
                states.append(held["status"])
                if held["status"] == "held":
                    self.assertEqual(self.executions(), [])
                    self.answer(held, "approve")
                    self.answer(held, "pause")
                elif held["status"] == "paused":
                    self.assertEqual(self.executions(), [])
                    self.answer(held, "resume")
            return False
        self.owner = owner
        handle, payload, codex = self.spawn()
        self.assertIn("paused", states)
        self.assertEqual(self.executions(), [{"command": "original"}])
        self.assertEqual(self.held()[0]["status"], "executed")
        self.assertEqual(self.held()[0]["run"], "run-caller")
        self.storage_select.assert_called_once_with(self.state)
        run = self.service._register_local_run(mission_id=self.mission.id, run_id="run-caller",
            handle=handle, run_payload=payload, codex_execution=codex)
        self.assertEqual(run.id, "run-caller")
        self.assertEqual(run.payload["supervisor_pid"], handle.supervisor_pid)
        self.service.registry.record.assert_called_once()
        self.ordinary_prepare.assert_not_called()
        self.permission_prepare.assert_called_once()
        options = self.service.executor.launch.call_args.kwargs
        for flag in ("--safe-mode", "--strict-mcp-config", "--disable-slash-commands", "--disallowedTools"):
            self.assertIn(flag, options["argv"])
        self.assertNotIn("acceptEdits", options["argv"])
        self.assertIn("claude-opus-5-5", options["argv"])
        self.assertIn("high", options["argv"])
        self.assertEqual(options["credential_environment_keys"], ("CLAUDE_CODE_OAUTH_TOKEN",))
        self.assertNotIn("synthetic-caller-token", json.dumps(payload))
        self.assertNotIn("private-native-dsn", json.dumps(payload))
        self.assertEqual(options["attachment"]["reservation_id"], "reservation")

    def test_shadow_observes_a_bounded_snapshot_then_catches_up(self):
        from agentos.runner.claude import observe_local_claude
        self.mode = "shadow"
        handle, payload, _ = self.spawn()
        from agentos.storage.graph import GraphStore
        put = GraphStore.put_node
        appended = False
        # Native observation writes through its transaction's GraphStore.
        def append_during_observation(store, node_type, data, provenance, **options):
            nonlocal appended
            if node_type == "Evidence" and not appended:
                appended = True
                with handle.paths.stdout.open("ab") as stream:
                    stream.write(b'{"type":"assistant","message":{"content":[{"type":"tool_use","id":"later","name":"Edit"}]}}\n')
            return put(store, node_type, data, provenance, **options)
        def count():
            return len([node for node in self.graph.nodes_of_type("Evidence", limit=100)
                        if node.payload.get("kind") == "claude.tool_interrupt.shadow"])
        with mock.patch.object(GraphStore, "put_node", append_during_observation):
            observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        self.assertTrue(appended)
        self.assertEqual(count(), 2)
        observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        self.assertEqual(count(), 3)
        # An aliased or non-regular output path cannot block the mission poll.
        handle.paths.stdout.unlink()
        os.mkfifo(handle.paths.stdout)
        observe_local_claude(self.graph, self.mission.id, handle.run_node_id, payload)
        self.assertEqual(count(), 3)

    def test_enforce_rejection_executes_nothing(self):
        self.mode = "enforce"
        def reject():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "reject")
            return False
        self.owner = reject
        self.spawn()
        self.assertEqual(self.executions(), [])
        self.assertEqual(self.held()[0]["status"], "rejected")

    def test_enforce_edit_needs_fresh_approval(self):
        self.mode, self.child_mode = "enforce", "edit"
        seen = set()
        def edit():
            for held in self.held():
                if held["status"] != "held":
                    continue
                seen.add(held["arguments"]["request_id"])
                if held["arguments"]["request_id"] == "req-1":
                    self.answer(held, "edit", arguments={**held["arguments"], "input": {"command": "edited"}})
                else:
                    self.assertEqual(self.executions(), [])
                    self.answer(held, "approve")
            return False
        self.owner = edit
        self.spawn()
        self.assertEqual(seen, {"req-1", "req-2"})
        self.assertEqual(self.executions(), [{"command": "edited"}])

    def test_enforce_duplicate_delivery_never_replays(self):
        self.mode, self.child_mode, self.owner = "enforce", "duplicate", self.approve
        self.spawn()
        self.assertEqual(self.executions(), [{"command": "original"}])
        self.assertEqual(len(self.held()), 1)

    def test_enforce_disconnect_never_replies_or_reconnects(self):
        self.mode, self.child_mode = "enforce", "disconnect"
        with self.assertRaisesRegex(RuntimeError, "claude.process.disconnected"):
            self.spawn()
        held = self.held()[0]
        self.answer(held, "approve")
        self.assertEqual(self.executions(), [])
        from agentos.runner.claude_process import run_claude_process
        from io import BytesIO
        options = self.service.executor.launch.call_args.kwargs
        with self.assertRaisesRegex(RuntimeError, "session_already_used"):
            run_claude_process(self.graph, launch=options["claude_launch"], authority=options["claude_authority"],
                prepared=PreparedRun(tuple(options["argv"]), options["environment"]), cwd=self.repo,
                prompt="Inspect λ", stdout=BytesIO(), stderr=BytesIO(), hard_deadline_seconds=1)
        self.assertEqual(self.executions(), [])

    def test_enforce_missing_storage_refuses_before_executor_without_fallback(self):
        self.mode = "enforce"
        self.storage_select.side_effect = RuntimeError("secret authority failure")
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched") as caught:
            self.spawn()
        self.assertNotIn("secret", str(caught.exception))
        self.service.executor.launch.assert_not_called()
        self.ordinary_prepare.assert_not_called()

    def test_enforce_mismatched_storage_scope_refuses_before_executor(self):
        self.mode = "enforce"
        self.storage["project"] = "other-project"
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched"):
            self.spawn()
        self.service.executor.launch.assert_not_called()

    def test_enforce_mismatched_native_run_refuses_before_executor(self):
        self.mode = "enforce"
        self.native.require = lambda identity: self.mission
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched"):
            self.spawn()
        self.service.executor.launch.assert_not_called()

    def test_enforce_reused_run_or_session_refuses_before_executor(self):
        self.mode = "enforce"
        self.graph.put_node("Run", {}, {"creator": "test"}, node_id="run-caller")
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched"):
            self.spawn()
        self.service.executor.launch.assert_not_called()

    def test_enforce_exclusively_owned_session_cannot_be_reused(self):
        from uuid import UUID
        self.mode = "enforce"
        session = "11111111-1111-1111-1111-111111111111"
        self.graph.put_node("Event", {"kind": "claude.session.owned", "run": "another-run"},
                            {"creator": "test"}, node_id=f"claude-session:{session}")
        with mock.patch("agentos.runner.claude.uuid4", return_value=UUID(session)):
            with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched"):
                self.spawn()
        self.assertIsNone(self.graph.get("run-caller"))
        self.service.executor.launch.assert_not_called()

    def test_enforce_mismatched_launch_session_refuses_before_executor(self):
        self.mode = "enforce"
        prepare = self.permission_prepare._mock_wraps
        def mismatch(context, launch):
            prepared = prepare(context, launch)
            object.__setattr__(launch, "session_id", "11111111-1111-1111-1111-111111111111")
            return prepared
        self.permission_prepare.side_effect = mismatch
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched"):
            self.spawn()
        self.service.executor.launch.assert_not_called()

    def test_enforce_cancellation_reaps_its_own_descendant_group(self):
        self.mode, self.child_mode = "enforce", "descendant"
        self.owner = lambda: bool(self.held())
        self.spawn()
        self.assertEqual(self.result.status, "cancelled")
        self.assertTrue(self.result.provider_group_dead)
        self.assertEqual(self.executions(), [])

    def test_enforce_deadline_reaps_its_own_group_and_preserves_outcome(self):
        self.mode, self.child_mode, self.deadline = "enforce", "ignore_term", 0.2
        self.spawn()
        self.assertEqual(self.result.status, "timed_out")
        self.assertNotEqual(self.result.exit_code, 0)
        self.assertEqual(self.executions(), [])

    def test_configuration_and_admission_checks_still_precede_enforce_authority(self):
        self.mode = "enforce"
        with mock.patch.object(service_module, "verify_prepared_configuration", side_effect=RuntimeError("changed")):
            with self.assertRaisesRegex(RuntimeError, "changed"):
                self.spawn()
        self.storage_select.assert_not_called()
        self.service.executor.launch.assert_not_called()
        shutil.rmtree(self.state / "runs" / "run-caller")
        inspect = service_module.inspect_launch
        def refuse(**options):
            result = inspect(**options)
            result["decision"].update(admitted=False, refusals=["fixture refusal"])
            return result
        with mock.patch.object(service_module, "inspect_launch", side_effect=refuse):
            with self.assertRaisesRegex(Exception, "run.high_assurance_admission_refused"):
                self.spawn()
        self.storage_select.assert_not_called()
        self.service.executor.launch.assert_not_called()

    def test_shadow_preserves_network_and_obligation_propagation(self):
        self.mode, self.payload["network"] = "shadow", True
        block = {"fixture": "obligation block"}
        self.service._active_obligation_block.return_value = block
        _, payload, _ = self.spawn()
        options = self.service.executor.launch.call_args.kwargs
        self.assertNotIn("--disallowedTools", options["argv"])
        self.assertEqual(options["obligation_block"], block)
        self.assertEqual(payload["active_obligation_block"], block)
        self.assertTrue(self.ordinary_prepare.call_args.args[0].network)

    def test_non_claude_ignores_enforce_switch(self):
        self.mode, self.payload["engine"] = "enforce", "stub"
        _, payload, codex = self.spawn()
        self.assertEqual(codex, {})
        self.assertNotIn("claude_tool_interrupt_mode", payload)
        self.assertNotIn("claude_launch", self.service.executor.launch.call_args.kwargs)
        self.storage_select.assert_not_called()


    def remote_spawn(self):
        from agentos.runner import remote
        from tests.test_remote_runner import CoreChannel, ByteReader, ClaudeRemoteRelay, BytesIO
        host = remote.RemoteHost.from_dict({"name": "mission-remote", "destination": "fixture",
            "repository_path": str(self.repo), "engines": ["claude"],
            "os": "darwin", "architecture": "arm64", "version": "15.6", "capabilities": []})
        _git(self.repo, "remote", "add", "origin", "https://example.invalid/repository.git")
        self.payload["repository"]["base_branch"] = "main"
        self.service._assert_canary_profile_binding = mock.Mock()
        self.service._remote_selection_identities = {}
        self.service._remote_registry_identity = "fixture"
        self.service._remote_parking = {}
        self.remote_requests = []

        def dispatch(target, request):
            self.remote_requests.append(request)
            run_dir, worktree = Path(request["run_dir"]), Path(request["worktree_path"])
            run_dir.mkdir(parents=True)
            shutil.copytree(self.repo, worktree, ignore=shutil.ignore_patterns(".git", ".agentos-remote"))
            path = run_dir / "launch.json"
            path.write_text(json.dumps(request))
            options = {}
            if "claude_permission" in request:
                authority = request.authority
                channel = CoreChannel(ClaudeRemoteRelay(self.graph, authority=authority,
                                                       reader=ByteReader(), writer=BytesIO()))
                def consume(identity, digest):
                    with self.graph.transaction() as tx:
                        key = "service-remote-claim:" + identity
                        if tx.get(key) is not None:
                            return False
                        tx.put_node("Event", {"kind": "test.remote.claim", "digest": digest},
                                    {"creator": "test"}, node_id=key)
                    return True
                channel.consume, channel.owner = consume, self.remote_owner
                options.update(claude_authority=authority, claude_control=channel)
            factory = mock.Mock(return_value=self.adapter,
                                credential_environment_keys=self.adapter.credential_environment_keys)
            ordinary_launch = remote._launch_prepared_engine
            def launch(request, engine_dir, worktree, prepared, environment, **kwargs):
                if kwargs:
                    return ordinary_launch(request, engine_dir, worktree, prepared, environment, **kwargs)
                with (engine_dir / "stdout").open("wb") as stdout, (engine_dir / "stderr").open("wb") as stderr:
                    child = subprocess.run(prepared.argv, cwd=worktree, env=environment,
                        input=request["prompt"].encode(), stdout=stdout, stderr=stderr, check=False)
                return remote._SettledEngine({"status": "succeeded" if child.returncode == 0 else "provider_failed"})
            with mock.patch.object(remote, "_adapter_registry", return_value={"claude": factory}), \
                    mock.patch.object(remote, "_launch_prepared_engine", side_effect=launch):
                remote.supervise(path, **options)
            self.remote_outcome = json.loads((run_dir / "outcome").read_text())
            return {"supervisor_pid": 1, "run_dir": str(run_dir)}

        self.service.remote_transport = SimpleNamespace(launch=mock.Mock(side_effect=dispatch))
        with mock.patch.object(service_module, "prepare_remote_checkout"):
            return self.service._launch_remote_engine(mission_id=self.mission.id, payload=self.payload,
                host=host, branch="agentos/remote-caller", prompt="Inspect λ", run_id="remote-caller")

    def test_remote_mission_enforce_waits_then_approves_once(self):
        self.mode = "enforce"
        waited = []
        def approve():
            for held in self.held():
                if held["status"] == "held":
                    worktree = self.repo / ".agentos-remote/worktrees/remote-caller"
                    self.assertFalse((worktree / "executions").exists())
                    waited.append(True)
                    if len(waited) == 3:
                        self.answer(held, "approve")
        self.remote_owner = approve
        run = self.remote_spawn()
        self.assertEqual(self.remote_outcome["status"], "succeeded", self.remote_outcome)
        self.assertEqual(len(waited), 3)
        self.assertEqual(run.payload["claude_tool_interrupt_mode"], "enforce")
        self.assertEqual(run.payload["claude_permission"]["run_id"], run.id)
        worktree = Path(run.payload["allocation"]["worktree_path"])
        self.assertEqual((worktree / "executions").read_text().splitlines(), ['{"command": "original"}'])
        secret = self.remote_requests[0].authority.secret
        artifacts = b"".join(path.read_bytes() for path in Path(run.payload["remote_run_dir"]).rglob("*") if path.is_file())
        for private in (secret, secret.hex().encode(), self.storage["dsn"].encode()):
            self.assertNotIn(private, artifacts)
            self.assertNotIn(private, json.dumps(dict(run.payload)).encode())
        self.permission_prepare.assert_called_once()
        self.ordinary_prepare.assert_not_called()

    def test_remote_mission_off_keeps_ordinary_launch(self):
        self.remote_ordinary("off")

    def test_remote_mission_shadow_keeps_ordinary_launch(self):
        self.remote_ordinary("shadow")

    def remote_ordinary(self, mode):
        self.mode, self.remote_owner = mode, lambda: self.fail("ordinary launch entered relay")
        run = self.remote_spawn()
        self.assertEqual(self.remote_outcome["status"], "succeeded", self.remote_outcome)
        if mode == "off":
            self.assertNotIn("claude_tool_interrupt_mode", run.payload)
        else:
            self.assertEqual(run.payload["claude_tool_interrupt_mode"], mode)
        self.assertNotIn("claude_permission", run.payload)
        self.assertFalse(hasattr(self.remote_requests[0], "authority"))
        self.ordinary_prepare.assert_called_once()
        self.permission_prepare.assert_not_called()
        self.storage_select.assert_not_called()

    def test_remote_mission_core_poll_reconstructs_and_never_replays(self):
        import base64
        import io
        from contextlib import redirect_stdout
        from agentos.runner import remote
        from agentos.runner.claude_remote import ClaudeRemoteEnvelope
        from tests.test_claude_tool_interrupts import control_request
        self.mode = "enforce"
        def approve():
            for held in self.held():
                if held["status"] == "held":
                    self.answer(held, "approve")
        self.remote_owner = approve
        run = self.remote_spawn()
        binding = run.payload["claude_permission"]
        authority = self.remote_requests[0].authority
        root = remote._claude_control_root(self.repo, authority.session_id)
        root.mkdir(parents=True)
        request = control_request("req-next", command="fresh")
        raw = ClaudeRemoteEnvelope(authority).request(request) + b"\n"
        import hashlib
        remote._exclusive_bytes(root / ("request-" + hashlib.sha256(raw).hexdigest()), raw)
        host = SimpleNamespace(name=authority.host_id, repository_path=str(self.repo))
        self.service._remote_host_for_run = mock.Mock(return_value=host)
        def execute(target, argv):
            output = io.StringIO()
            with redirect_stdout(output):
                remote.claude_mailbox_exchange(*argv[-4:])
            return {"exit_code": 0, "stdout": output.getvalue()}
        self.service.remote_transport.run = mock.Mock(side_effect=execute)
        self.service.remote_transport.cancel = mock.Mock()
        remote.poll_remote_claude(self.service, run)
        [held] = [row for row in self.held() if row["status"] == "held"]
        self.assertEqual(list(root.glob("reply-*")), [])
        self.answer(held, "approve")
        remote.poll_remote_claude(self.service, run)
        [reply] = list(root.glob("reply-*"))
        message = ClaudeRemoteEnvelope(authority).reply(reply.read_bytes().rstrip(b"\n"), request=request)
        self.assertEqual(message["response"]["response"]["updatedInput"], {"command": "fresh"})
        remote.poll_remote_claude(self.service, run)
        self.assertEqual(list(root.glob("reply-*")), [reply])
        self.service.remote_transport.cancel.assert_not_called()
        self.assertFalse(list(root.glob("request-*")))
        self.assertNotIn(base64.b64encode(authority.secret), reply.read_bytes())
        # Losing the private core key cancels; it never falls back to automatic permissions.
        (self.state / "claude-relays" / binding["session_id"]).unlink()
        remote.poll_remote_claude(self.service, run)
        self.service.remote_transport.cancel.assert_called_once()
        self.assertEqual(list(root.glob("reply-*")), [reply])

    def test_remote_mission_missing_native_authority_never_dispatches(self):
        self.mode, self.remote_owner = "enforce", lambda: None
        self.storage_select.side_effect = RuntimeError("private-native-dsn")
        with self.assertRaisesRegex(ValueError, "authority_unavailable_or_mismatched") as caught:
            self.remote_spawn()
        self.assertNotIn(self.storage["dsn"], str(caught.exception))
        self.service.remote_transport.launch.assert_not_called()
        self.assertIsNone(self.graph.get("remote-caller"))


if __name__ == "__main__":
    unittest.main()
