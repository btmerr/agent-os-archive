"""workflow.guarded_paths: surfaces where fast mode still takes the full
guarded lane (owner decision 2026-07-30 — the deploy gate runs tests but
reads no code, and fast-mode missions on these paths repeatedly shipped
defects no test caught)."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
import re
import unittest
from unittest import mock

from agentos import invariants as invariants_mod
from agentos import policy as policy_mod
from agentos.overseer import GateVerdict
from agentos.service import MissionService
from agentos.workflow_profiles import profile
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.support import (
    copy_repository_fixture, use_fly_verification_boundary, wait_until)
from tests.test_service_loop import (
    APPROVE_REVIEW, StubEngine, StubOracle, ledgered, proposal,
    review_prompts,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
_REAL_GET_GLOBS = policy_mod.get_globs
_REAL_GET_BOOL = policy_mod.get_bool
_LANE_SCRIPT = ledgered(
    "mkdir -p docs && echo hello > docs/out.txt && git add -A && "
    "git -c user.name=t -c user.email=t@t commit -qm 'add lane fixture'"
)
# The two routing authority surfaces: agentos/mission.py validates the
# Mission payload and holds the one-digest authority model, and
# agentos/routing_ledger.py holds the deterministic mission classifier whose
# class and precedence order decide how routing resolves.
ROUTING_AUTHORITY_SURFACES = ("agentos/mission.py", "agentos/routing_ledger.py")


def authority_lane_script(path):
    """A stub run that writes one authority surface and commits it."""
    return ledgered(
        f"mkdir -p agentos && echo hello > {path} && git add -A && "
        f"git -c user.name=t -c user.email=t@t commit -qm 'touch {path}'"
    )


def fast_for(paths, *, mode="fast", patterns=None):
    payload = {"writable_paths": list(paths)}
    with mock.patch.object(policy_mod, "get_enum", return_value=mode):
        if patterns is None:
            return MissionService._fast_path_for(payload)
        with mock.patch.object(
                policy_mod, "get_globs", return_value=list(patterns)):
            return MissionService._fast_path_for(payload)


class GuardedPathsTest(unittest.TestCase):
    def test_web_and_enforcement_paths_take_the_guarded_lane(self):
        for path in (
            "agentos/web/work.js",
            "agentos/web/vendor/force-graph.js",
            "agentos/service.py",
            "agentos/runner/codex.py",
            "agentos/deploy.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(fast_for([path, "docs/OPERATIONS.md"]))

    def test_policy_only_takes_the_guarded_lane(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        self.assertFalse(fast_for(["agentos/policy.py"], patterns=patterns))

    def test_docs_tools_and_tests_stay_fast(self):
        self.assertTrue(fast_for(
            ["docs/AGENT_API.md", "tools/fastlane.py",
             "tests/test_fastlane_tool.py", "agentos/work_product.py"]))

    def test_unrelated_paths_stay_fast_under_the_registry_defaults(self):
        """The guard is targeted, not a fast-lane repeal: paths outside the
        registry-default patterns still qualify for the fast lane."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        for path in (
            "docs/AGENT_API.md",
            "tools/fastlane.py",
            "tests/test_fastlane_tool.py",
            "agentos/work_product.py",
            # A real near-miss neighbour: the guard matches whole paths, so
            # it must not swallow the file next to an authority surface.
            "agentos/mission_pages.py",
        ):
            with self.subTest(path=path):
                self.assertTrue(
                    fast_for([path], patterns=patterns),
                    f"{path} lost the fast lane under the registry defaults",
                )

    def test_guarded_mode_is_never_widened(self):
        self.assertFalse(fast_for(["docs/README.md"], mode="guarded"))

    def test_empty_pattern_list_restores_fast_outside_mandatory_floor(self):
        self.assertTrue(fast_for(["agentos/web/app.js"], patterns=[]))

    def test_multi_user_contracts_cannot_remove_review_via_empty_override(self):
        for path in ("agentos/governance_authorization.py",
                     "agentos/storage/governance_identity.py", "agentos",
                     "agentos/storage/", ".", "agentos/policy.py", "agentos/service.py",
                     "tests/test_governance_contracts.py", "agentos/workflow_profiles.py"):
            with self.subTest(path=path):
                self.assertFalse(fast_for([path], patterns=[]))
                self.assertFalse(fast_for([path], patterns=["unrelated/*"]))

    def test_directory_pattern_covers_nested_paths(self):
        self.assertFalse(fast_for(
            ["agentos/web/deep/nested/file.css"],
            patterns=["agentos/web/*"]))

    def test_default_patterns_match_the_recorded_decision(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        self.assertIn("agentos/web/*", patterns)
        self.assertIn("agentos/service.py", patterns)

    def test_default_patterns_include_agent_instruction_paths(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        expected = (
            ".claude/*",
            "AGENTS.md",
            "CLAUDE.md",
            "corpus/brain-doctrine*",
            ".mcp.json",
            ".codex/*",
            ".githooks/*",
            ".github/workflows/*",
        )
        self.assertEqual(expected, policy_mod.AGENT_INSTRUCTION_PATHS)
        for path in expected:
            with self.subTest(path=path):
                self.assertIn(path, patterns)

    def test_agent_instruction_paths_take_the_guarded_lane(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        for path in (
            ".claude/skills/x/SKILL.md",
            ".claude/settings.json",
            "AGENTS.md",
            "CLAUDE.md",
            "corpus/brain-doctrine.md",
            ".mcp.json",
            ".codex/config.toml",
            ".githooks/pre-commit",
            ".github/workflows/ci.yml",
        ):
            with self.subTest(path=path):
                self.assertFalse(fast_for([path], patterns=patterns))

    def test_brain_doctrine_spec_takes_the_guarded_lane(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        spec = {"writable_paths": ["corpus/brain-doctrine.md"]}
        with mock.patch.object(policy_mod, "get_enum", return_value="fast"), \
                mock.patch.object(
                    policy_mod, "get_globs", return_value=list(patterns)):
            self.assertFalse(MissionService._fast_path_for(spec))

    def test_floor_and_protected_admission_modules_are_guarded_by_default(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        inventories = {
            "FLOOR_MODULES": policy_mod.FLOOR_MODULES,
            "PROTECTED_ADMISSION_PREFIXES": (
                MissionService.PROTECTED_ADMISSION_PREFIXES),
            "AGENT_INSTRUCTION_PATHS": policy_mod.AGENT_INSTRUCTION_PATHS,
        }
        for inventory, paths in inventories.items():
            for path in paths:
                with self.subTest(inventory=inventory, path=path):
                    self.assertFalse(
                        fast_for([path], patterns=patterns),
                        f"{path} from {inventory} is not guarded by default",
                    )

    def test_routing_authority_surfaces_are_guarded_by_default(self):
        """Mission validation and routing resolution both take the guarded
        lane: agentos/mission.py decides what a Mission may claim, and
        agentos/routing_ledger.py decides which class — and so which lane —
        a Mission resolves to. Either one is reprogramming authority, so
        neither may be edited without verification and independent review."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        for path in ROUTING_AUTHORITY_SURFACES:
            with self.subTest(path=path):
                self.assertIn(path, patterns)
                self.assertFalse(
                    fast_for([path], patterns=patterns),
                    f"{path} is not guarded by the registry-default patterns",
                )
                self.assertFalse(
                    fast_for([path, "docs/OPERATIONS.md"], patterns=patterns),
                    f"{path} lost the guard when mixed with an unguarded "
                    "path in the same writable set",
                )

    def test_documented_guarded_paths_match_the_runtime_default(self):
        """docs/OPERATIONS.md's registry row is the operator-facing copy of
        the runtime default; a drifted row would tell an operator the wrong
        lane."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        row = [
            line for line in (REPO_ROOT / "docs" / "OPERATIONS.md").read_text(
                encoding="utf-8").splitlines()
            if line.startswith("| `workflow.guarded_paths` |")
        ]
        self.assertEqual(len(row), 1, "expected exactly one registry row")
        documented = re.findall(r"`([^`]+)`", row[0].split("|")[3])
        self.assertEqual(documented, list(patterns))
        for path in ROUTING_AUTHORITY_SURFACES:
            self.assertIn(path, documented)

    def test_new_enforcement_authority_modules_take_the_guarded_lane(self):
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        for path in (
            "agentos/mission.py", "agentos/bundles.py", "agentos/manifest.py",
        ):
            with self.subTest(path=path):
                self.assertFalse(
                    fast_for([path], patterns=patterns),
                    f"{path} is not guarded by the registry-default patterns",
                )

    def test_invariant_enforcement_components_are_guarded_by_default(self):
        """Every module named as an AOSV1-004 enforcement component in
        agentos.invariants.INVARIANTS must keep guarded-path coverage, so a
        future authority module cannot land in the enforcement map and stay
        fast-lane-routable."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        modules = sorted({
            component.split(":", 1)[0]
            for entry in invariants_mod.INVARIANTS
            for component in entry.components
        })
        for module in modules:
            with self.subTest(module=module):
                self.assertFalse(
                    fast_for([module], patterns=patterns),
                    f"{module}, named as an enforcement component in "
                    "agentos.invariants.INVARIANTS, is not guarded by the "
                    "workflow.guarded_paths registry default",
                )


class RecordedLaneTest(NativeGraphCase):
    """The approval-pinned lane on the PostgreSQL project graph."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.addClassCleanup(refuse_sqlite_graph())

    def setUp(self):
        super().setUp()
        use_fly_verification_boundary(self)
        # Resolved: a Build records its repository by resolved path, so the
        # checkout binding must name the same resolved root.
        self.root = self.root.resolve()
        self.repo = self.root / "repo"
        copy_repository_fixture(self.repo)
        self.state_root = self.root / "state"

    @staticmethod
    def _live_lane(*, fast: bool, guarded_patterns=None):
        patterns = [] if guarded_patterns is None else list(guarded_patterns)
        return mock.patch.multiple(
            policy_mod,
            fast_path_enabled=mock.Mock(return_value=fast),
            get_globs=mock.Mock(side_effect=lambda key: (
                patterns if key == "workflow.guarded_paths"
                else _REAL_GET_GLOBS(key)
            )),
            get_bool=mock.Mock(side_effect=_REAL_GET_BOOL),
        )

    def _service(self, *, script=_LANE_SCRIPT, writable=("docs",), verify=None):
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        planned = proposal(
            writable=writable,
            verify=verify or [["/usr/bin/grep", "-q", "hello", "docs/out.txt"]],
        )
        service = self.make_service(
            oracle_transports={
                "stub": StubOracle("stub", [planned]),
                "reviewer": reviewer,
            },
            engines={"stub": StubEngine(script)},
        )
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host,
            self.repo.as_posix(), self.project)
        # The lane tests exercise service orchestration, not receipt parsing.
        # Keep review/delivery focused on whether the pinned lane admitted it.
        service._verification_receipts_valid = mock.Mock(return_value=True)
        return service, reviewer

    @contextmanager
    def _pipeline_under_live_lane(self, *, fast, guarded_patterns=None,
                                   verify_argv=None):
        observation = mock.Mock(ok=True)
        observation.to_dict.return_value = {
            "argv": verify_argv or
                    ["/usr/bin/grep", "-q", "hello", "docs/out.txt"],
            "exit_code": 0,
            "timed_out": False,
            "stdout_tail": "",
            "stderr_tail": "",
        }
        verdict = GateVerdict.approved(
            notes="matches mission", reviewer_engine="reviewer",
            fallback_from=[])
        with self._live_lane(fast=fast, guarded_patterns=guarded_patterns), \
                mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                mock.patch(
                    "agentos.service.overseer_mod.gate",
                    return_value=verdict,
                ) as review_gate:
            verifier.return_value.run.return_value = observation
            yield verifier, review_gate

    def _proposal(self, service):
        return service.new_idea(
            idea_text="x", repo_root=self.repo.as_posix(), engine="stub",
        )

    def _approve(self, service, view, *, fast, guarded_patterns=None):
        with self._live_lane(fast=fast, guarded_patterns=guarded_patterns):
            service.approve(
                mission_id=view["mission_id"],
                digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"],
            )

    @staticmethod
    def _wait(service, mission_id, states):
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            if last["view"]["state"] in states:
                return last["view"]
            if last["view"]["state"] == "RECOVERY_REQUIRED":
                raise AssertionError(f"pipeline requires recovery: {last['view']}")
            return None

        return wait_until(
            reached,
            describe=lambda: (
                f"never reached {states}; last={last.get('view')}"),
        )

    def _approval_answer(self, decision_id):
        return [
            node for _, node in self.graph.neighbors(
                decision_id, edge_type="answers", direction="in")
            if node.payload.get("choice") == "approve"
        ][-1]

    def _settle(self, service, view, *, fast, guarded_patterns=None,
                verify_argv=None, retry=False):
        """Drive the pinned run under one live lane and return the settled
        view together with the verification and review seams it used."""
        with self._pipeline_under_live_lane(
                fast=fast, guarded_patterns=guarded_patterns,
                verify_argv=verify_argv) as (verifier, review_gate):
            if retry:
                service.retry_run(view["mission_id"])
            else:
                service.start_run(mission_id=view["mission_id"])
            final = self._wait(
                service, view["mission_id"],
                {"WAITING", "FAILED", "DRAFT_READY"})
        return final, verifier, review_gate

    def _assert_took_guarded_lane(self, final, verifier, review_gate, reviewer):
        """The mission verified and was independently reviewed: nothing was
        skipped, the verification runner ran, and the gate returned once."""
        self.assertEqual(final["state"], "WAITING")
        self.assertEqual(final["evidence"]["skipped"], {})
        self.assertTrue(final["review"]["approve"])
        verifier.return_value.run.assert_called_once()
        review_gate.assert_called_once()
        self.assertEqual(review_prompts(reviewer), [])

    def _assert_took_fast_lane(self, final, verifier, review_gate, reviewer):
        """The mission skipped review: the settled view records the skip and
        neither the verification runner nor the review gate was constructed."""
        self.assertEqual(final["state"], "WAITING")
        self.assertTrue(final["evidence"]["skipped"]["review"])
        self.assertIsNone(final["review"])
        verifier.assert_not_called()
        review_gate.assert_not_called()
        self.assertEqual(review_prompts(reviewer), [])

    def test_approved_guarded_stays_guarded_when_live_policy_turns_fast(self):
        service, reviewer = self._service()
        view = self._proposal(service)
        self._approve(service, view, fast=False)
        answer = self._approval_answer(view["decision_id"])
        self.assertEqual(answer.payload["workflow_mode"], "guarded")

        self._assert_took_guarded_lane(
            *self._settle(service, view, fast=True), reviewer)

    def test_approved_fast_stays_fast_when_live_policy_turns_guarded(self):
        service, reviewer = self._service()
        view = self._proposal(service)
        self._approve(service, view, fast=True)
        answer = self._approval_answer(view["decision_id"])
        self.assertEqual(answer.payload["workflow_mode"], "fast")

        self._assert_took_fast_lane(
            *self._settle(service, view, fast=False), reviewer)

    def test_pre_pin_approval_falls_back_to_live_policy_with_provenance(self):
        mission = self.graph.put_node(
            "Mission", {"writable_paths": ["agentos/work_product.py"]},
            {"creator": "test"})
        decision = self.graph.put_node(
            "Decision", {"options": ["approve"]}, {"creator": "test"})
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "test"})
        self.graph.put_edge(decision.id, mission.id, "decides")
        self.graph.put_edge(answer.id, decision.id, "answers")

        service = mock.Mock(graph=self.graph)
        with mock.patch.object(
                MissionService, "_fast_path_for", return_value=True) as live:
            lane = MissionService._recorded_lane(service, mission.id)

        self.assertEqual(lane, {
            "workflow_mode": "fast",
            "workflow_profile": profile("fast").binding(),
            "provenance": {
                "source": "live_policy_fallback",
                "reason": "approval_answer_missing_workflow_mode",
            },
        })
        live.assert_called_once_with(dict(mission.payload))

    def test_recorded_fast_answer_cannot_bypass_mandatory_governance_review(self):
        for path in ('agentos/governance_audit.py', 'agentos/', '.', 'agentos/policy.py'):
            mission = self.graph.put_node('Mission', {'writable_paths': [path]}, {'creator': 'test'})
            decision = self.graph.put_node('Decision', {'options': ['approve']}, {'creator': 'test'})
            answer = self.graph.put_node('Answer', {'choice': 'approve', 'workflow_mode': 'fast'}, {'creator': 'test'})
            self.graph.put_edge(decision.id, mission.id, 'decides')
            self.graph.put_edge(answer.id, decision.id, 'answers')
            service = mock.Mock(graph=self.graph)
            with self.subTest(path=path):
                lane = MissionService._recorded_lane(service, mission.id)
                self.assertEqual(lane['workflow_mode'], 'guarded')
                self.assertEqual(lane['provenance']['source'], 'mandatory_governance_review')
                self.assertEqual(self.graph.require(answer.id).payload['workflow_mode'], 'fast')

    def test_governance_floor_preserves_high_assurance_and_rejects_invalid_binding(self):
        from agentos.errors import ServiceError
        for valid in (True, False):
            mission = self.graph.put_node('Mission', {'writable_paths': ['agentos/governance_audit.py']}, {'creator': 'test'})
            decision = self.graph.put_node('Decision', {'options': ['approve']}, {'creator': 'test'})
            binding = profile('high_assurance').binding()
            if not valid:
                binding['digest'] = 'tampered'
            answer = self.graph.put_node('Answer', {'choice': 'approve', 'workflow_mode': 'high_assurance',
                'workflow_profile': binding}, {'creator': 'test'})
            self.graph.put_edge(decision.id, mission.id, 'decides')
            self.graph.put_edge(answer.id, decision.id, 'answers')
            service = mock.Mock(graph=self.graph)
            if not valid:
                with self.assertRaisesRegex(ServiceError, 'workflow.profile_binding_invalid'):
                    MissionService._recorded_lane(service, mission.id)
            else:
                lane = MissionService._recorded_lane(service, mission.id)
                self.assertEqual(lane['workflow_mode'], 'high_assurance')
                self.assertEqual(lane['workflow_profile'], binding)
                self.assertEqual(lane['provenance']['source'], 'approval_answer')

    def test_retry_run_inherits_guarded_pin_after_live_policy_flip(self):
        flag = self.root / "retry-ready"
        script = (f"if [ -f {flag} ]; then {_LANE_SCRIPT}; "
                  f"else {ledgered('true')}; fi")
        service, reviewer = self._service(script=script)
        view = self._proposal(service)
        self._approve(service, view, fast=False)

        with self._live_lane(fast=False):
            service.start_run(mission_id=view["mission_id"])
            first = self._wait(service, view["mission_id"], {"FAILED"})
        self.assertIn("already-satisfied claim rejected", first["blocked_reason"])
        self.assertIn("docs/out.txt: No such file", first["blocked_reason"])

        flag.write_text("ready\n", encoding="utf-8")
        self._assert_took_guarded_lane(
            *self._settle(service, view, fast=True, retry=True), reviewer)

    def _assert_pins_guarded_under_live_fast_defaults(self, path):
        """A mission writable only in `path` must be denied the fast path and
        take the full guarded lane while live policy is fast, using the
        registry-default guarded_paths (not an empty override)."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        verify = [["/usr/bin/grep", "-q", "hello", path]]
        service, reviewer = self._service(
            script=authority_lane_script(path),
            writable=(path,),
            verify=verify,
        )
        view = self._proposal(service)
        self.assertEqual(view["mission"]["writable_paths"], [path])
        self._approve(service, view, fast=True, guarded_patterns=patterns)
        answer = self._approval_answer(view["decision_id"])
        self.assertEqual(answer.payload["workflow_mode"], "guarded")

        self._assert_took_guarded_lane(
            *self._settle(service, view, fast=True, guarded_patterns=patterns,
                          verify_argv=verify[0]),
            reviewer)
        fast_path_events, _ = self.graph.mission_events(
            mission_id=view["mission_id"], kind="workflow.fast_path")
        self.assertEqual(fast_path_events, [])

    def test_mission_py_writable_mission_pins_guarded_under_live_fast_defaults(
            self):
        """agentos/mission.py — Mission validation and the one-digest
        authority model — is one of the enforcement-map modules in
        FLOOR_MODULES, so a fast-mode mission writing it still verifies and
        is independently reviewed."""
        self._assert_pins_guarded_under_live_fast_defaults(
            "agentos/mission.py")

    def test_routing_ledger_writable_mission_pins_guarded_under_fast_defaults(
            self):
        """agentos/routing_ledger.py holds the deterministic mission
        classifier and its precedence order, so an edit there moves how
        routing resolves — including which missions reach the cheaper lane.
        A fast-mode mission writing it must still verify and be reviewed."""
        self._assert_pins_guarded_under_live_fast_defaults(
            "agentos/routing_ledger.py")

    def test_unrelated_writable_path_keeps_the_fast_lane_under_defaults(self):
        """The guard stays targeted: with the same registry-default patterns
        that pin both authority surfaces, a mission writable only in an
        unrelated existing fast-path directory still skips verification and
        review under workflow.mode=fast."""
        patterns = policy_mod.REGISTRY["workflow.guarded_paths"].default
        service, reviewer = self._service()
        view = self._proposal(service)
        self.assertEqual(view["mission"]["writable_paths"], ["docs"])
        self._approve(service, view, fast=True, guarded_patterns=patterns)
        answer = self._approval_answer(view["decision_id"])
        self.assertEqual(answer.payload["workflow_mode"], "fast")

        self._assert_took_fast_lane(
            *self._settle(service, view, fast=True, guarded_patterns=patterns),
            reviewer)


if __name__ == "__main__":
    unittest.main()
