import copy
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import Mock

from agentos import policy as policy_mod
from agentos.mission_queries import MissionQueries
from agentos.ids import content_digest
from agentos.intent_trace import project_intent_trace
from agentos.mission import (
    AUTHORITY_ENVELOPE_DIMENSIONS, NETWORK_HOSTNAME_ADVISORY_RATIONALE,
    OBLIGATION_CONTRACT_VERSION,
    authority_envelope_with_destinations, default_authority_envelope,
    engine_mix_request, mission_authority_envelope, mission_digest,
    obligation_contract_problems, obligation_preapproval_findings,
    validate_mission_payload,
)
from agentos.oracle.planner import Planner
from agentos.overseer import (
    GateVerdict, assess_envelope, assess_network_envelope, check_live,
)
from agentos.roles import snapshot_role
from agentos.runner.deliver import PullRequestRecord
from agentos.runner.verify import (
    ProfileCompilationError, VerificationRunner, _compile_seatbelt_profile,
    _network_filter_label, _seatbelt_profile,
)
from agentos.runner.worktrees import WorktreeAllocation, WorktreeManager
from agentos.service import MissionService, ServiceError, _verified_criteria
from tests.test_service_loop import (
    APPROVE_REVIEW, StubEngine, StubOracle, _git, ledgered, proposal,
)
try:
    from support import copy_repository_fixture, wait_until
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_mission_envelopes by some gates
    from tests.support import copy_repository_fixture, wait_until
    from tests.support_scorer import FakeGradeScorer
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class NativeServiceCase(NativeGraphCase):
    """A disposable native project whose services plan, place and run "stub" Builds."""

    def setUp(self):
        from agentos.engine_health import record_planning_schema_event

        super().setUp()
        self.state_root = self.root / "state"
        self.state_root.mkdir()
        # The native planner requires a passing planning-schema check.
        record_planning_schema_event(self.graph, "stub", passed=True)

    def native_service(self, repo, **overrides):
        """A service on this project whose host has ``repo`` bound as a checkout."""
        service = self.make_service(**overrides)
        self.identities.bind_checkout(
            self.scope.workspace, service.registry.host, repo.as_posix(), self.project)
        return service


def mission(*, files=13, lines=800, writable=None):
    return {"limits": {"max_files": files, "max_diff_lines": lines},
            "writable_paths": writable or ["src"]}


def stats(*, files=0, lines=0, prefix="src"):
    return {"files": [f"{prefix}/f{i}" for i in range(files)],
            "lines_added": lines, "lines_removed": 0}


class FixedEnvelopeTests(unittest.TestCase):
    def test_any_sub_twice_overage_is_advisory(self):
        for observed in (838, 841):
            with self.subTest(lines=observed):
                self.assertEqual("advisory", assess_envelope(
                    mission=mission(), stats=stats(lines=observed)).band)
        self.assertEqual("advisory", assess_envelope(
            mission=mission(), stats=stats(files=14)).band)

    def test_line_integer_boundaries(self):
        expected = {800: "normal", 801: "advisory", 1000: "advisory",
                    1599: "advisory", 1600: "hard", 1601: "hard"}
        for observed, band in expected.items():
            with self.subTest(observed=observed):
                self.assertEqual(band, assess_envelope(
                    mission=mission(), stats=stats(lines=observed)).band)

    def test_file_integer_boundaries(self):
        expected = {20: "normal", 21: "advisory", 25: "advisory",
                    39: "advisory", 40: "hard", 41: "hard"}
        for observed, band in expected.items():
            with self.subTest(observed=observed):
                self.assertEqual(band, assess_envelope(
                    mission=mission(files=20), stats=stats(files=observed)).band)

    def test_either_dimension_records_advisory_overage(self):
        result = assess_envelope(mission=mission(files=20),
                                 stats=stats(files=25, lines=1001))
        self.assertEqual("advisory", result.band)
        self.assertEqual(("max_files", "max_diff_lines"), result.exceeded)

    def test_writable_path_is_always_hard(self):
        for lines in (1, 900, 1200, 1600):
            with self.subTest(lines=lines):
                live = check_live(mission=mission(),
                                  stats=stats(files=1, lines=lines, prefix="outside"))
                self.assertTrue(live.hard_violation)
                self.assertTrue(live.reasons[0].startswith("writable_paths.violation"))

    def test_tool_pollution_globs_are_not_hard_violations(self):
        """uv.lock / *.lock / .DS_Store outside writable_paths do not kill."""
        live = check_live(
            mission=mission(),
            stats={"files": ["uv.lock", "pkg/.DS_Store", "foo.lock"],
                   "lines_added": 1, "lines_removed": 0},
        )
        self.assertTrue(live.ok)
        self.assertFalse(live.hard_violation)
        # A real out-of-scope source file still hard-kills beside pollution.
        mixed = check_live(
            mission=mission(),
            stats={"files": ["uv.lock", "outside/real.py"],
                   "lines_added": 1, "lines_removed": 0},
        )
        self.assertTrue(mixed.hard_violation)
        self.assertIn("outside/real.py", mixed.reasons[0])
        self.assertNotIn("uv.lock", mixed.reasons[0])

    def test_advisory_is_observed_but_not_hard(self):
        live = check_live(mission=mission(), stats=stats(lines=841))
        self.assertFalse(live.ok)
        self.assertFalse(live.hard_violation)
        self.assertIn("envelope.advisory", live.reasons[0])

    def test_unbounded_zero_is_normal(self):
        self.assertEqual("normal", assess_envelope(
            mission=mission(files=0, lines=0), stats=stats(files=50, lines=9999)).band)

    def test_size_multiplier_is_not_a_policy_surface(self):
        self.assertNotIn("envelope.hard_multiplier", policy_mod.registry())

    def test_complete_candidate_stats_include_uncommitted_and_untracked_lines(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "repo"
            repo.mkdir()
            env = {"PATH": "/usr/bin:/bin"}
            subprocess.run(["/usr/bin/git", "init", "-b", "main"], cwd=repo,
                           check=True, capture_output=True, env=env)
            (repo / "src").mkdir()
            (repo / "src" / "tracked.txt").write_text("base\n")
            subprocess.run(["/usr/bin/git", "add", "-A"], cwd=repo,
                           check=True, capture_output=True, env=env)
            subprocess.run([
                "/usr/bin/git", "-c", "user.name=t", "-c", "user.email=t@t",
                "commit", "-qm", "base"], cwd=repo, check=True,
                capture_output=True, env=env)
            base = subprocess.run(["/usr/bin/git", "rev-parse", "HEAD"], cwd=repo,
                                  check=True, capture_output=True, text=True,
                                  env=env).stdout.strip()
            (repo / "src" / "tracked.txt").write_text("one\ntwo\n")
            (repo / "src" / "new.txt").write_text("three\nfour\nfive\n")
            allocation = WorktreeAllocation(
                run_id="run", repository_root=repo.as_posix(), base_commit=base,
                branch_name="agentos/test", worktree_path=repo.as_posix(),
                created_at="now",
            )
            manager = WorktreeManager(
                repository_root=repo, allocation_root=Path(raw) / "worktrees")
            observed = manager.observe_candidate_stats(allocation)
            self.assertEqual(["src/new.txt", "src/tracked.txt"], observed["files"])
            self.assertEqual(5, observed["lines_added"])
            self.assertEqual(1, observed["lines_removed"])


class HistoricalCeilingDecisionReadTests(NativeServiceCase):
    def test_historical_ceiling_decision_is_graph_readable_not_live(self):
        graph = self.graph
        service = self.make_service(remote_factory=Mock())
        mission_node = graph.put_node(
            "Mission", {"goal": "bounded change"}, {"creator": "test"})
        payload = {
            "kind": "ceiling_amendment", "title": "Approve size",
            "why_now": "completed", "options": ["approve_amendment", "reject_amendment"],
            "default": "wait", "consequence_if_ignored": "wait",
            "stats": stats(files=14, lines=1041),
            "changed_files": [f"src/f{i}" for i in range(14)],
            "rationale": "exact completed size", "original_limits": {"max_files": 13, "max_diff_lines": 800},
            "proposed_limits": {"max_files": 14, "max_diff_lines": 1041},
            "original_digest": "old", "effective_digest": "new",
            "base_commit": "base", "head_commit": "head",
            "mission_id": mission_node.id, "run_id": "run",
        }
        decision = graph.put_node("Decision", payload, {"creator": "test"})
        graph.put_edge(decision.id, mission_node.id, "decides")

        self.assertEqual(payload, graph.require(decision.id).payload)
        self.assertIn(decision.id, {
            item["id"] for item in
            MissionQueries(graph).subgraph(decision.id)["nodes"]})
        self.assertEqual([], service.open_decisions())


class FixedEnvelopeServiceIntegrationTests(NativeServiceCase):
    def setUp(self):
        self.guarded_lane = mock.patch.object(
            policy_mod, "fast_path_enabled", return_value=False)
        self.guarded_lane.start()
        self.addCleanup(self.guarded_lane.stop)
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("base\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "base")

        def successful_verification(runner, **kwargs):
            observation = mock.Mock(ok=True)
            observation.to_dict.return_value = {
                "argv": list(kwargs["argv"]), "exit_code": 0,
                "duration_ms": 1, "timed_out": False,
                "stdout_path": "", "stderr_path": "",
                "stdout_tail": "", "stderr_tail": "",
                "base_commit": kwargs["base_commit"],
                "head_commit": kwargs["head_commit"],
                "manifest_digest": kwargs["manifest_digest"],
                "manifest": kwargs["manifest"], "containment": {},
                "receipt": {},
            }
            return observation

        self.verifier = mock.patch.object(
            VerificationRunner, "run", autospec=True,
            side_effect=successful_verification)
        self.verifier.start()
        self.addCleanup(self.verifier.stop)
        self.receipts = mock.patch.object(
            MissionService, "_verification_receipts_valid", return_value=True)
        self.receipts.start()
        self.addCleanup(self.receipts.stop)

    @staticmethod
    def _candidate(lines):
        return ledgered(
            "mkdir -p src && /usr/bin/awk 'BEGIN { for (i=1; i<="
            f"{lines}; i++) print i }}' > src/out.txt && git add -A && "
            "git -c user.name=t -c user.email=t@t commit -qm candidate")

    def _service(self, lines, reviewer=None, remote_factory=None):
        spec = proposal(verify=[["/bin/test", "-f", "src/out.txt"]])
        spec["mission"]["limits"]["max_diff_lines"] = 4
        review = reviewer or StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [spec]),
                               "reviewer": review},
            engines={"stub": StubEngine(self._candidate(lines))},
            remote_factory=remote_factory,
        )
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        return service, review

    def _start_and_wait(self, service):
        view = service.new_idea(
            idea_text="bounded candidate", repo_root=self.repo.as_posix(),
            engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        service.start_run(mission_id=view["mission_id"])
        # Wait for the mission to settle. Envelope assessment and independent
        # review run inside poll(), so the deadline is a generous hang-guard,
        # not a schedule budget a slow runner could lose.
        settled = {"WAITING", "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED"}
        last = {}

        def reached():
            last["result"] = service.poll(mission_id=view["mission_id"])
            return last["result"] if last["result"]["state"] in settled else None

        return wait_until(
            reached,
            describe=lambda: f"mission did not settle: {last['result']}")

    def test_advisory_candidate_reaches_verification_and_review(self):
        service, reviewer = self._service(5)
        view = self._start_and_wait(service)
        self.assertEqual("WAITING", view["state"])
        self.assertEqual(1, len(reviewer.prompts))
        self.assertIn('"display": "5/4"', reviewer.prompts[0])
        run = self.graph.require(view["run_id"])
        reviews = [node for _, node in self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out")]
        self.assertEqual("advisory", reviews[-1].payload["envelope"]["band"])

    def test_sub_twice_overage_delivers_without_size_decision(self):
        _git(self.repo, "remote", "add", "origin", "https://github.com/t/t.git")

        class Remote:
            def create_or_recover(self, plan):
                return PullRequestRecord(
                    number=7, url="https://example.test/pr/7",
                    repository=plan.repository, base_branch=plan.base_branch,
                    head_branch=plan.head_branch, head_commit=plan.head_commit,
                    is_draft=True)

        remote = Remote()
        service, reviewer = self._service(6, remote_factory=lambda root: remote)
        delivered_view = self._start_and_wait(service)
        self.assertEqual("DRAFT_READY", delivered_view["state"])
        self.assertFalse(any(
            node.payload.get("kind") == "ceiling_amendment"
            for node in self.graph.nodes_of_type("Decision", limit=20)))
        original_run = delivered_view["run_id"]
        self.assertIn('"display": "6/4"', reviewer.prompts[0])
        reviews = [node for _, node in self.graph.neighbors(
            original_run, edge_type="reviewed_by", direction="out")]
        review = reviews[-1]
        self.assertTrue(review.payload["approve"])
        self.assertEqual("6/4", review.payload["envelope"]["diff_lines"]["display"])
        self.assertEqual("advisory", review.payload["envelope"]["band"])
        self.assertNotIn("effective_envelope", review.payload)
        self.assertNotIn("ceiling_amendment", review.payload)
        delivered = [node for _, node in self.graph.neighbors(
            original_run, edge_type="delivered_as", direction="out")]
        self.assertEqual(1, len(delivered))
        self.assertEqual("PullRequest", delivered[0].type)
        self.assertNotIn("ceiling_amendment", delivered[0].payload)
        receipts = [node for node in self.graph.nodes_of_type("Receipt", limit=20)
                    if node.payload.get("run") == original_run
                    and node.payload.get("effect") == "pull_request"]
        self.assertEqual(1, len(receipts))
        self.assertNotIn("ceiling_amendment", receipts[0].payload)

    def test_advisory_evidence_preserves_observed_counts_and_files(self):
        spec = proposal(verify=[["/bin/test", "-f", "src/verified.txt"]])
        spec["mission"]["limits"]["max_files"] = 4
        spec["mission"]["limits"]["max_diff_lines"] = 20
        candidate = ledgered(
            "mkdir -p src && for n in 1 2 3 4 5; do echo $n > src/f$n; done && "
            "echo verified > src/verified.txt && "
            "git add -A && git -c user.name=t -c user.email=t@t "
            "commit -qm candidate")
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [spec]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(candidate)}, remote_factory=None)
        service.review_scorer = FakeGradeScorer()

        completed = self._start_and_wait(service)
        run = self.graph.require(completed["run_id"])
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = service._worktree_manager(allocation.repository_root)
        self.assertFalse(manager.is_dirty(allocation))
        self.assertEqual(1, len(reviewer.prompts))
        evidence = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and node.payload.get("schema") == "size-overage-advisory.v1"]
        self.assertEqual(1, len(evidence))
        advisory = evidence[0].payload
        self.assertEqual("advisory", advisory["classification"])
        self.assertEqual({"files": 6, "diff_lines": 6}, advisory["observed"])
        self.assertEqual({"files": 4, "diff_lines": 20}, advisory["approved"])
        self.assertEqual(6, len(advisory["stats"]["files"]))
        self.assertIn("src/verified.txt", advisory["stats"]["files"])

    def test_candidate_artifact_in_normal_band_is_reviewed_at_committed_head(self):
        spec = proposal(verify=[["/bin/test", "-f", "src/verified.txt"]])
        spec["mission"]["limits"]["max_files"] = 4
        spec["mission"]["limits"]["max_diff_lines"] = 20
        candidate = ledgered(
            "mkdir -p src && echo 1 > src/out.txt && "
            "echo verified > src/verified.txt && git add -A && "
            "git -c user.name=t -c user.email=t@t commit -qm candidate")
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [spec]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(candidate)}, remote_factory=None)
        service.review_scorer = FakeGradeScorer()

        view = self._start_and_wait(service)
        run = self.graph.require(view["run_id"])
        allocation = WorktreeAllocation.from_dict(dict(run.payload["allocation"]))
        manager = service._worktree_manager(allocation.repository_root)
        reviews = [node for _, node in self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out")]

        self.assertEqual(1, len(reviewer.prompts))
        self.assertIn("src/verified.txt", reviewer.prompts[0])
        self.assertFalse(manager.is_dirty(allocation))
        self.assertEqual(manager.observe_head(allocation), reviews[-1].payload["head_commit"])
        self.assertIn("src/verified.txt", str(reviews[-1].payload["manifest"]))

    def test_twice_ceiling_completed_run_stops_without_fix_cycle(self):
        service, reviewer = self._service(8)
        view = self._start_and_wait(service)
        self.assertEqual("RECOVERY_REQUIRED", view["state"])
        self.assertEqual([], reviewer.prompts)
        self.assertEqual(1, len(self.graph.nodes_of_type("Run", limit=20)))
        run = self.graph.require(view["run_id"])
        self.assertFalse(self.graph.neighbors(
            run.id, edge_type="reviewed_by", direction="out"))
        events = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Event"
            and node.payload.get("kind") == "overseer.hard_violation"]
        self.assertTrue(events)
        self.assertIn('"display":"8/4"', str(events[-1].payload["reasons"]))

    def test_sub_twice_overage_never_creates_ceiling_decision(self):
        service, reviewer = self._service(6)
        completed = self._start_and_wait(service)
        self.assertEqual("WAITING", completed["state"])
        self.assertEqual(1, len(reviewer.prompts))
        self.assertFalse(any(
            node.payload.get("kind") == "ceiling_amendment"
            for node in self.graph.nodes_of_type("Decision", limit=100)))

    def test_writable_path_violation_stops_below_estimates(self):
        spec = proposal(verify=[["/bin/test", "-f", "forbidden.txt"]])
        spec["mission"]["limits"] = {"max_files": 100, "max_diff_lines": 100}
        candidate = ledgered(
            "echo outside > forbidden.txt && git add -A && "
            "git -c user.name=t -c user.email=t@t commit -qm candidate")
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [spec]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(candidate)}, remote_factory=None)
        service.review_scorer = FakeGradeScorer()

        stopped = self._start_and_wait(service)
        self.assertEqual("RECOVERY_REQUIRED", stopped["state"])
        self.assertIn("writable_paths.violation", stopped["blocked_reason"])
        self.assertEqual([], reviewer.prompts)


def _criteria_coverage_proposal():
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


def _canonical_mission_with_coverage(criteria_coverage=None):
    parsed = _criteria_coverage_proposal()
    if criteria_coverage is not None:
        parsed["mission"]["criteria_coverage"] = criteria_coverage
    conversation = SimpleNamespace(payload={
        "engine": "codex", "engine_mix": engine_mix_request(
            planning="codex", execution="claude", review="reviewer"),
        "repository": {"root": "/repo", "slug": "foreign/repo",
                       "base_branch": "main", "base_commit": "abc"},
        "execution_role": snapshot_role(phase="execution"),
    })
    return Planner._canonical_mission(None, conversation, parsed)


class CriteriaCoverageMissionValidationTests(unittest.TestCase):
    """agentos/mission.py's criteria_coverage shape/cross-reference check."""

    def test_absent_criteria_coverage_stays_valid(self):
        self.assertEqual([], validate_mission_payload(
            _canonical_mission_with_coverage()))

    def test_coverage_naming_a_real_criterion_is_valid(self):
        mission = _canonical_mission_with_coverage(criteria_coverage=[["works"]])
        self.assertEqual([], validate_mission_payload(mission))
        self.assertEqual([["works"]], mission["criteria_coverage"])

    def test_length_mismatch_against_verification_commands_is_rejected(self):
        mission = _canonical_mission_with_coverage(
            criteria_coverage=[["works"], ["works"]])
        self.assertIn("invalid:criteria_coverage",
                      validate_mission_payload(mission))


class MissionObligationContractTests(unittest.TestCase):
    """Canonical executable obligations compiled before Mission approval."""

    @staticmethod
    def composed(criteria_coverage=None, configure=None):
        mission = _canonical_mission_with_coverage(criteria_coverage)
        if configure is not None:
            configure(mission)
        problems = validate_mission_payload(mission)
        return mission, problems

    @staticmethod
    def obligations(mission):
        return mission["obligation_contract"]["obligations"]

    def test_mechanical_and_verification_obligations_are_unobserved(self):
        mission, problems = self.composed([["works"]])
        self.assertEqual([], problems)
        obligations = self.obligations(mission)
        criterion = next(item for item in obligations
                         if item["source_class"] == "criterion")
        included = next(item for item in obligations
                        if item["source_class"] == "included_scope")
        mapping = next(item for item in obligations
                       if item["source_class"] == "verification_mapping")
        self.assertEqual("verification", criterion["enforcement_class"])
        self.assertEqual("mechanical", included["enforcement_class"])
        self.assertEqual("verification", mapping["enforcement_class"])
        self.assertTrue(all(item["status"] == "unobserved"
                            for item in obligations))

    def test_review_only_criterion_is_reported_exactly_as_uncovered(self):
        mission, problems = self.composed()
        self.assertEqual([], problems)
        criterion = next(item for item in self.obligations(mission)
                         if item["source_class"] == "criterion")
        self.assertEqual("review", criterion["enforcement_class"])
        self.assertEqual("binding_review_verdict",
                         criterion["required_evidence_shape"])
        self.assertEqual([{
            "name": "obligation.uncovered_criterion",
            "severity": "advisory", "criterion": "works", "text": "works",
        }], obligation_preapproval_findings(mission))

    def test_owner_or_device_observed_authority_invents_no_evidence(self):
        mission, problems = self.composed([["works"]])
        self.assertEqual([], problems)
        authority = {
            item["structured_reference"]: item
            for item in self.obligations(mission)
            if item["source_class"] == "authority_dimension"
        }
        self.assertEqual(set(AUTHORITY_ENVELOPE_DIMENSIONS), {
            reference.rsplit(".", 1)[-1] for reference in authority})
        self.assertEqual(
            "mechanical",
            authority["authority_envelope.writable_data"]["enforcement_class"])
        readable = authority["authority_envelope.readable_data"]
        self.assertEqual("owner_observed", readable["enforcement_class"])
        self.assertEqual("owner_or_device_observation",
                         readable["required_evidence_shape"])
        self.assertEqual("unobserved", readable["status"])

    def test_repository_constraint_override_is_exact_and_advisory(self):
        def configure(mission):
            mission["repository_constraints"] = ["Run the device smoke check"]
            mission["repository_constraint_overrides"] = {
                "Run the device smoke check": "Device is unavailable today"}

        mission, problems = self.composed([["works"]], configure)
        self.assertEqual([], problems)
        constraint = next(item for item in self.obligations(mission)
                          if item["source_class"] == "repository_constraint")
        self.assertEqual("Run the device smoke check", constraint["source_text"])
        self.assertEqual("owner_observed", constraint["enforcement_class"])
        self.assertEqual("Device is unavailable today",
                         constraint["override_rationale"])
        self.assertEqual([{
            "name": "obligation.repository_constraint_override",
            "severity": "advisory",
            "constraint": "Run the device smoke check",
            "rationale": "Device is unavailable today",
            "text": "Run the device smoke check",
        }], obligation_preapproval_findings(mission))

    def test_conflicting_duplicate_repository_constraints_are_rejected(self):
        def configure(mission):
            mission["repository_constraints"] = [
                {"text": "One exact constraint",
                 "enforcement_class": "mechanical"},
                {"text": "One exact constraint",
                 "enforcement_class": "review"},
            ]

        _, problems = self.composed([["works"]], configure)
        self.assertIn("invalid:obligation_contract.duplicate_conflict", problems)

    def test_contradictory_override_declarations_are_rejected(self):
        def configure(mission):
            mission["repository_constraints"] = [{
                "text": "Preserve the golden output",
                "enforcement_class": "owner_observed",
                "override_rationale": "Owner accepted output A",
            }]
            mission["repository_constraint_overrides"] = {
                "Preserve the golden output": "Owner accepted output B"}

        _, problems = self.composed([["works"]], configure)
        self.assertIn(
            "invalid:obligation_contract.contradictory_override", problems)

    def test_identical_inputs_are_canonical_and_changes_rebind_both_digests(self):
        first, first_problems = self.composed([["works"]])
        second, second_problems = self.composed([["works"]])
        self.assertEqual([], first_problems)
        self.assertEqual([], second_problems)
        self.assertEqual(first["obligation_contract"],
                         second["obligation_contract"])
        self.assertEqual(mission_digest(first), mission_digest(second))

        changed = copy.deepcopy(first)
        changed["obligation_contract"]["obligations"][0][
            "required_evidence_shape"] = "binding_review_verdict"
        bound = {
            "version": OBLIGATION_CONTRACT_VERSION,
            "obligations": changed["obligation_contract"]["obligations"],
        }
        changed["obligation_contract"]["digest"] = content_digest(bound)
        self.assertNotEqual(first["obligation_contract"]["digest"],
                            changed["obligation_contract"]["digest"])
        self.assertNotEqual(mission_digest(first), mission_digest(changed))
        self.assertIn("invalid:obligation_contract.incompatible_enforcement",
                      obligation_contract_problems(changed))

    def test_tampered_source_digest_and_reference_are_rejected_without_repair(self):
        mission, problems = self.composed([["works"]])
        self.assertEqual([], problems)
        tampered = copy.deepcopy(mission)
        item = tampered["obligation_contract"]["obligations"][0]
        item["source_digest"] = "sha256:tampered"
        item["structured_reference"] = "success_criteria.99"
        before = copy.deepcopy(tampered)
        observed = obligation_contract_problems(tampered)
        self.assertIn("invalid:obligation_contract.source_digest", observed)
        self.assertIn(
            "invalid:obligation_contract.structured_reference", observed)
        self.assertEqual(before, tampered)

    def test_historical_payload_digest_read_does_not_backfill_contract(self):
        historical = _canonical_mission_with_coverage([["works"]])
        self.assertNotIn("obligation_contract", historical)
        first = mission_digest(historical)
        self.assertEqual(first, mission_digest(historical))
        self.assertNotIn("obligation_contract", historical)
        self.assertEqual(["missing:obligation_contract"],
                         obligation_contract_problems(historical))

    def test_criterion_absent_from_success_criteria_is_rejected(self):
        mission = _canonical_mission_with_coverage(
            criteria_coverage=[["not a declared criterion"]])
        self.assertIn("invalid:criteria_coverage",
                      validate_mission_payload(mission))


class VerifiedCriteriaUnionTests(unittest.TestCase):
    """agentos/service.py's `_verified_criteria` — the union every
    verification-running Evidence call site (already-satisfied, main-loop,
    and rebound) delegates to."""

    def test_no_coverage_mapping_yields_nothing(self):
        self.assertEqual([], _verified_criteria(
            None, [{"exit_code": 0, "timed_out": False}]))

    def test_failing_mapped_command_contributes_nothing(self):
        self.assertEqual([], _verified_criteria(
            [["criterion one"]], [{"exit_code": 1, "timed_out": False}]))

    def test_timed_out_mapped_command_contributes_nothing(self):
        self.assertEqual([], _verified_criteria(
            [["criterion one"]], [{"exit_code": 0, "timed_out": True}]))

    def test_passing_mapped_command_contributes_its_criteria(self):
        self.assertEqual(["criterion one"], _verified_criteria(
            [["criterion one"]], [{"exit_code": 0, "timed_out": False}]))

    def test_union_dedupes_and_skips_unmapped_or_failed_commands(self):
        observations = [
            {"exit_code": 0, "timed_out": False},
            {"exit_code": 1, "timed_out": False},
            {"exit_code": 0, "timed_out": False},
        ]
        coverage = [["shared", "only-first"], ["never seen"], ["shared"]]
        self.assertEqual(
            ["shared", "only-first"], _verified_criteria(coverage, observations))


class EvidencePayloadCriteriaCoverageTests(NativeServiceCase):
    """Directly exercises `_evidence_payload`, the exact helper every
    verification-running call site (already-satisfied at 5758, the main
    verify loop at 6934, and the post-amendment rebound at 7067) delegates
    to for `verified_criteria` — reproducing the rebound site's call shape:
    a mix of mapped-passing and mapped-failing commands re-verified after
    an amendment resume."""

    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("base\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "base")
        self.base_commit = _git(self.repo, "rev-parse", "HEAD")
        self.service = self.make_service()

    def test_rebound_style_call_maps_only_the_passing_command(self):
        run = self.graph.put_node(
            "Run", {"run_dir": str(self.repo)}, {"creator": "test"})
        allocation = WorktreeAllocation(
            run_id=run.id, repository_root=self.repo.as_posix(),
            base_commit=self.base_commit, branch_name="agentos/test",
            worktree_path=self.repo.as_posix(), created_at="now",
        )
        observations = [
            {"argv": ["true"], "exit_code": 0, "timed_out": False},
            {"argv": ["false"], "exit_code": 1, "timed_out": False},
        ]
        payload = MissionService._evidence_payload(
            self.service, run, allocation,
            base_commit=self.base_commit, head_commit=self.base_commit,
            manifest_digest="sha256:x", manifest_payload={}, manifest_summary="",
            observations=observations, passed=False,
            criteria_coverage=[["command one passes"], ["command two never runs"]],
        )
        self.assertEqual(["command one passes"], payload["verified_criteria"])


class CriteriaCoverageServicePipelineTests(NativeServiceCase):
    """The real MissionService verify+review pipeline (VerificationRunner and
    overseer_mod.gate mocked at the same seam
    tests/test_guarded_paths.py's RecordedLaneTest already uses) threading a
    Mission's criteria_coverage into verified_criteria/reviewed_criteria on
    the produced graph nodes, and unmodified project_intent_trace reading
    those nodes back as status='supported', coverage_scope='criterion'."""

    CRITERION = "grep finds hello in src/out.txt"
    SCRIPT = ledgered(
        "mkdir -p src && echo hello > src/out.txt && git add -A && "
        "git -c user.name=t -c user.email=t@t commit -qm greeting"
    )

    def setUp(self):
        self.guarded_lane = mock.patch.object(
            policy_mod, "fast_path_enabled", return_value=False)
        self.guarded_lane.start()
        self.addCleanup(self.guarded_lane.stop)
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)

    @staticmethod
    def _wait(service, mission_id, states):
        last = {}

        def reached():
            last["view"] = service.poll(mission_id=mission_id)
            return last["view"] if last["view"]["state"] in states else None

        return wait_until(
            reached,
            describe=lambda: f"never reached {states}; last={last.get('view')}")

    def _service(self):
        planned = proposal(
            writable=("src",),
            verify=[["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
        )
        planned["mission"]["criteria_coverage"] = [[self.CRITERION]]
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [planned]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(self.SCRIPT)},
        )
        service._verification_receipts_valid = mock.Mock(return_value=True)
        service.review_scorer = FakeGradeScorer()
        return service

    def test_passing_command_records_verified_and_reviewed_criteria(self):
        service = self._service()
        view = service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        self.assertEqual(
            [[self.CRITERION]], view["mission"]["criteria_coverage"])

        observation = mock.Mock(ok=True)
        observation.to_dict.return_value = {
            "argv": ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
            "exit_code": 0, "timed_out": False,
            "stdout_tail": "", "stderr_tail": "",
        }
        verdict = GateVerdict.approved(
            notes="matches mission", reviewer_engine="reviewer",
            fallback_from=[], reviewed_criteria=[self.CRITERION])
        with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                mock.patch(
                    "agentos.service.overseer_mod.gate", return_value=verdict,
                ) as gate:
            verifier.return_value.run.return_value = observation
            service.start_run(mission_id=view["mission_id"])
            final = self._wait(
                service, view["mission_id"],
                {"WAITING", "FAILED", "DRAFT_READY"})

        self.assertEqual("WAITING", final["state"])
        gate.assert_called_once()
        self.assertEqual(
            [self.CRITERION], final["review"]["reviewed_criteria"])

        run = self.graph.require(final["run_id"])
        # Since 6a442e35 the run also carries its executor-decision-ledger
        # Evidence; select the verification evidence by its criteria field.
        evidence_nodes = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "verified_criteria" in node.payload]
        self.assertEqual(1, len(evidence_nodes))
        self.assertEqual(
            [self.CRITERION], evidence_nodes[0].payload["verified_criteria"])

        trace = project_intent_trace(self.graph, view["mission_id"], {
            "mission_digest": final["mission_digest"],
            "outcome_receipt": {"claims": {
                "verified": {"status": "confirmed",
                             "evidence_refs": [evidence_nodes[0].id]},
            }},
            "superseded_by": None,
        })
        row = next(
            row for row in trace["criteria"] if row["criterion"] == self.CRITERION)
        self.assertEqual("supported", row["status"])
        self.assertEqual("criterion", row["coverage_scope"])

    def test_no_criteria_coverage_or_failing_command_yields_no_verified_criteria(self):
        planned = proposal(
            writable=("src",),
            verify=[["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
        )
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [planned]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(self.SCRIPT)},
        )
        service._verification_receipts_valid = mock.Mock(return_value=True)
        view = service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(),
            engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        self.assertIsNone(view["mission"].get("criteria_coverage"))

        observation = mock.Mock(ok=True)
        observation.to_dict.return_value = {
            "argv": ["/usr/bin/grep", "-q", "hello", "src/out.txt"],
            "exit_code": 0, "timed_out": False,
            "stdout_tail": "", "stderr_tail": "",
        }
        verdict = GateVerdict.approved(
            notes="matches mission", reviewer_engine="reviewer",
            fallback_from=[])
        with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                mock.patch(
                    "agentos.service.overseer_mod.gate", return_value=verdict,
                ):
            verifier.return_value.run.return_value = observation
            service.start_run(mission_id=view["mission_id"])
            final = self._wait(
                service, view["mission_id"],
                {"WAITING", "FAILED", "DRAFT_READY"})

        self.assertEqual("WAITING", final["state"])
        run = self.graph.require(final["run_id"])
        # Since 6a442e35 the run also carries its executor-decision-ledger
        # Evidence; select the verification evidence by its criteria field.
        evidence_nodes = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "verified_criteria" in node.payload]
        self.assertEqual(1, len(evidence_nodes))
        self.assertEqual([], evidence_nodes[0].payload["verified_criteria"])

    def test_fast_mode_skip_path_produces_no_verified_criteria(self):
        service = self._service()
        real_get_globs = policy_mod.get_globs
        with mock.patch.multiple(
                policy_mod,
                fast_path_enabled=mock.Mock(return_value=True),
                get_globs=mock.Mock(side_effect=lambda key: (
                    [] if key == "workflow.guarded_paths"
                    else real_get_globs(key)))):
            view = service.new_idea(
                idea_text="add greeting", repo_root=self.repo.as_posix(),
                engine="stub")
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"])
            service.start_run(mission_id=view["mission_id"])
            final = self._wait(
                service, view["mission_id"],
                {"WAITING", "FAILED", "DRAFT_READY"})

        self.assertEqual("WAITING", final["state"])
        self.assertTrue(final["evidence"]["skipped"]["verification"])
        run = self.graph.require(final["run_id"])
        # Since 6a442e35 the run also carries its executor-decision-ledger
        # Evidence; select the verification evidence by its criteria field.
        evidence_nodes = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "verified_criteria" in node.payload]
        self.assertEqual(1, len(evidence_nodes))
        self.assertEqual([], evidence_nodes[0].payload["verified_criteria"])

    def test_already_satisfied_sentinel_records_verified_criteria(self):
        criterion = "README already says hi"
        planned = proposal(
            writable=("src",),
            verify=[["/usr/bin/grep", "-q", "hi", "README.md"]],
        )
        planned["mission"]["success_criteria"] = [criterion]
        planned["mission"]["criteria_coverage"] = [[criterion]]
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={"stub": StubOracle("stub", [planned]),
                               "reviewer": reviewer},
            engines={"stub": StubEngine(ledgered(
                "printf 'nothing to do here.\\n'",
                sentinel="AGENTOS-NO-CHANGES: outcome already holds "
                "on this base"))},
        )
        view = service.new_idea(
            idea_text="already satisfied", repo_root=self.repo.as_posix(),
            engine="stub")
        service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])

        observation = mock.Mock(ok=True)
        observation.to_dict.return_value = {
            "argv": ["/usr/bin/grep", "-q", "hi", "README.md"],
            "exit_code": 0, "timed_out": False,
            "stdout_tail": "", "stderr_tail": "",
        }
        with mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
            verifier.return_value.run.return_value = observation
            service.start_run(mission_id=view["mission_id"])
            final = self._wait(
                service, view["mission_id"], {"ALREADY_SATISFIED", "FAILED"})

        self.assertEqual("ALREADY_SATISFIED", final["state"])
        run = self.graph.require(final["run_id"])
        # Since 6a442e35 the run also carries its executor-decision-ledger
        # Evidence; select the verification evidence by its criteria field.
        evidence_nodes = [node for _, node in self.graph.neighbors(
            run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "verified_criteria" in node.payload]
        self.assertEqual(1, len(evidence_nodes))
        self.assertEqual(
            [criterion], evidence_nodes[0].payload["verified_criteria"])


class AuthorityEnvelopeSchemaTests(unittest.TestCase):
    @staticmethod
    def _payload(**overrides):
        payload = {
            "goal": "g", "outcome": "o", "included_scope": [],
            "excluded_scope": [], "writable_paths": ["src"],
            "repository": {}, "verification_commands": [["true"]],
            "network": True, "engine": "codex", "limits": {},
            "delivery": {}, "success_criteria": [], "routing": {},
            "engine_mix": {},
        }
        payload.update(overrides)
        return payload

    def test_default_and_recorded_envelopes_have_all_eight_dimensions(self):
        payload = self._payload(network=False)
        envelope = default_authority_envelope(payload)
        self.assertEqual(8, len(AUTHORITY_ENVELOPE_DIMENSIONS))
        self.assertEqual(set(AUTHORITY_ENVELOPE_DIMENSIONS), set(envelope))
        self.assertEqual(envelope, mission_authority_envelope(payload))
        for dimension, entry in envelope.items():
            with self.subTest(dimension=dimension):
                self.assertEqual(
                    {"granted", "enforced", "rationale"}, set(entry))
                self.assertIsInstance(entry["enforced"], bool)
                self.assertTrue(entry["rationale"])

    def test_changing_each_granted_dimension_changes_digest(self):
        base = self._payload()
        base["authority_envelope"] = authority_envelope_with_destinations(
            base, ["198.51.100.1:443"])
        expected = mission_digest(base)
        self.assertEqual(expected, mission_digest(copy.deepcopy(base)))
        for dimension in AUTHORITY_ENVELOPE_DIMENSIONS:
            with self.subTest(dimension=dimension):
                changed = copy.deepcopy(base)
                entry = changed["authority_envelope"][dimension]
                if dimension == "network_destinations":
                    changed["authority_envelope"][dimension] = (
                        authority_envelope_with_destinations(
                            base, ["198.51.100.1:443", "203.0.113.2:443"])
                        [dimension])
                elif isinstance(entry["granted"], list):
                    entry["granted"].append("tests")
                else:
                    entry["granted"] = str(entry["granted"]) + " amended"
                self.assertNotEqual(expected, mission_digest(changed))

    def test_malformed_or_untruthful_envelopes_fail_closed(self):
        payload = self._payload()
        payload["authority_envelope"] = authority_envelope_with_destinations(
            payload, ["198.51.100.1", "api.example.test:443"])
        self.assertFalse(
            payload["authority_envelope"]["network_destinations"]["enforced"])
        hostname = payload["authority_envelope"]["network_destinations"] \
            ["granted"]["allowed"][1]
        hostname["enforced"] = True
        self.assertIn(
            "invalid:authority_envelope.network_destinations.allowed",
            validate_mission_payload(payload))


class AuthorityEnvelopeNetworkTests(unittest.TestCase):
    def test_literal_ipv4_ipv6_and_loopback_are_enforced(self):
        payload = {"writable_paths": ["src"], "network": True}
        destinations = [
            "198.51.100.7:443", "[2001:db8::7]:8443", "localhost:9000",
            "127.0.0.1", "::1",
        ]
        envelope = authority_envelope_with_destinations(payload, destinations)
        allowed = envelope["network_destinations"]["granted"]["allowed"]
        self.assertEqual(destinations, [item["destination"] for item in allowed])
        self.assertTrue(all(item["enforced"] for item in allowed))
        profile = _seatbelt_profile(
            [], [], ["/scratch"], [], True,
            destinations=[item["destination"] for item in allowed])
        _compile_seatbelt_profile(profile)
        self.assertIn('(literal "198.51.100.7:443")', profile)
        self.assertIn('(literal "[2001:db8::7]:8443")', profile)
        self.assertIn('(remote ip "localhost:9000")', profile)

    def test_hostname_and_mixed_lists_are_truthful_and_complete(self):
        payload = {"writable_paths": ["src"], "network": True}
        destinations = ["198.51.100.7:443", "api.example.test:443"]
        envelope = authority_envelope_with_destinations(payload, destinations)
        network = envelope["network_destinations"]
        self.assertFalse(network["enforced"])
        self.assertEqual(destinations, [
            item["destination"] for item in network["granted"]["allowed"]])
        hostname = network["granted"]["allowed"][1]
        self.assertFalse(hostname["enforced"])
        self.assertEqual(NETWORK_HOSTNAME_ADVISORY_RATIONALE,
                         hostname["rationale"])
        mission = dict(payload, authority_envelope=envelope)
        self.assertEqual(["198.51.100.7:443"],
                         MissionService._network_destinations_for(mission))

    def test_mixed_profile_never_compiles_advisory_hostname(self):
        profile = _seatbelt_profile(
            [], [], ["/scratch"], [], True,
            destinations=["198.51.100.7:443"])
        _compile_seatbelt_profile(profile)
        self.assertIn('(remote ip "*:443")', profile)
        self.assertIn('(literal "198.51.100.7:443")', profile)
        self.assertNotIn("api.example.test", profile)
        with self.assertRaises(ProfileCompilationError):
            _seatbelt_profile(
                [], [], ["/scratch"], [], True,
                destinations=["api.example.test:443"])

    def test_only_undeclared_enforceable_overage_is_amendable(self):
        payload = {"writable_paths": ["src"], "network": True}
        payload["authority_envelope"] = authority_envelope_with_destinations(
            payload, ["198.51.100.7:443", "api.example.test:443"])
        declared_advisory = assess_network_envelope(
            mission=payload, denied_destination="api.example.test:443")
        self.assertEqual("normal", declared_advisory.band)
        overage = assess_network_envelope(
            mission=payload, denied_destination="203.0.113.9:443")
        self.assertEqual("amendment", overage.band)

    def test_unrequested_network_with_empty_enforced_list_keeps_loopback(self):
        """A network=False mission whose envelope carries an empty enforced
        destination list is loopback-only, exactly like a legacy payload;
        mission 01M2NF21MWW23ZCKK82VKM1WJZ (2026-09-16) lost its loopback
        test server to the fully denied shape instead."""
        profile = _seatbelt_profile([], [], ["/scratch"], [], False, destinations=[])
        _compile_seatbelt_profile(profile)
        for rule in ('(allow network-bind (local ip "localhost:*"))',
                     '(allow network-inbound (local ip "localhost:*"))',
                     '(allow network-outbound (remote ip "localhost:*"))'):
            self.assertIn(rule, profile)
        self.assertIn("(deny network*)", profile)
        self.assertNotIn("localhost:*", _seatbelt_profile(
            [], [], ["/scratch"], [], True, destinations=[]))

    def test_legacy_loopback_receipt_label_is_byte_identical(self):
        self.assertIsNone(MissionService._network_destinations_for({
            "writable_paths": ["src"], "network": False}))
        self.assertEqual("loopback-only", _network_filter_label(False, None))
        profile = _seatbelt_profile([], [], ["/scratch"], [], False)
        self.assertIn('(remote ip "localhost:*")', profile)


class AuthorityEnvelopeProfileCompileTests(unittest.TestCase):
    def test_all_emitted_profiles_compile_before_run(self):
        profiles = {
            "network-disabled": _seatbelt_profile(
                [], [], ["/scratch"], [], True, destinations=[]),
            "loopback-only": _seatbelt_profile(
                [], [], ["/scratch"], [], False),
            "literal-ip-allowlist": _seatbelt_profile(
                [], [], ["/scratch"], [], True,
                destinations=["198.51.100.8", "[2001:db8::8]:443"]),
        }
        for shape, profile in profiles.items():
            with self.subTest(shape=shape):
                _compile_seatbelt_profile(profile)
        self.assertNotIn("localhost:*", profiles["network-disabled"])

        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw) / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "main")
            (repo / "README.md").write_text("base\n")
            _git(repo, "add", "-A")
            _git(repo, "-c", "user.name=t", "-c", "user.email=t@t",
                 "commit", "-qm", "base")
            head = _git(repo, "rev-parse", "HEAD")
            runner = VerificationRunner(output_root=Path(raw) / "evidence")
            with mock.patch(
                    "agentos.runner.verify._compile_seatbelt_profile",
                    side_effect=ProfileCompilationError("synthetic invalid profile")), \
                    mock.patch(
                        "agentos.runner.verify._run_contained_process") as launch:
                observation = runner.run(
                    argv=["/usr/bin/true"], cwd=repo,
                    base_commit=head, head_commit=head,
                    manifest_digest="unused", manifest={},
                    network=True, destinations=["198.51.100.8"])
            launch.assert_not_called()
            self.assertEqual(126, observation.exit_code)
            if sys.platform == "darwin":
                self.assertIn(
                    "profile compilation failed", observation.stderr_tail)
            else:
                # Since the machine-cell provider landed, Linux without the
                # explicit opt-in refuses before any Seatbelt compile runs:
                # unavailability is the honest fact there, not a compile
                # failure of a profile no compiler exists for.
                self.assertIn(
                    "verification containment unavailable",
                    observation.stderr_tail)


class _AuthorityObservation:
    def __init__(
        self, *, ok, denied=None, base_commit="", head_commit="",
        manifest_digest="", manifest=None,
    ):
        self.ok = ok
        self.denied = denied
        self.base_commit = base_commit
        self.head_commit = head_commit
        self.manifest_digest = manifest_digest
        self.manifest = manifest or {}

    def to_dict(self):
        return {
            "argv": [], "exit_code": 0 if self.ok else 7,
            "duration_ms": 1, "timed_out": False,
            "stdout_path": "", "stderr_path": "", "stdout_tail": "",
            "stderr_tail": "", "base_commit": self.base_commit,
            "head_commit": self.head_commit,
            "manifest_digest": self.manifest_digest,
            "manifest": self.manifest, "receipt": {},
            "containment": {"network_denied_destination": self.denied},
        }


class AuthorityEnvelopeIntegrationTests(NativeServiceCase):
    _CANDIDATE = ledgered(
        "mkdir -p src && echo hello > src/out.txt && git add -A && "
        "git -c user.name=t -c user.email=t@t commit -qm candidate")

    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.repo = root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "main")
        (self.repo / "README.md").write_text("base\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "base")

    @staticmethod
    def _proposal():
        spec = proposal(
            verify=[["/usr/bin/grep", "-q", "hello", "src/out.txt"]])
        spec["mission"]["network"] = True
        spec["mission"]["authority_envelope"] = (
            authority_envelope_with_destinations(
                spec["mission"], ["198.51.100.7:443"]))
        return spec

    def _service(self):
        reviewer = StubOracle("reviewer", [APPROVE_REVIEW])
        service = self.native_service(
            self.repo,
            oracle_transports={
                "stub": StubOracle("stub", [self._proposal()]),
                "reviewer": reviewer,
            },
            engines={"stub": StubEngine(self._CANDIDATE)},
            remote_factory=None,
        )
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        return service, reviewer

    def _start(self, service):
        with mock.patch.object(
                policy_mod, "fast_path_enabled", return_value=False):
            view = service.new_idea(
                idea_text="bounded candidate", repo_root=self.repo.as_posix(),
                engine="stub")
            service.approve(
                mission_id=view["mission_id"], digest=view["mission_digest"],
                base_commit=view["mission"]["repository"]["base_commit"])
            service.start_run(mission_id=view["mission_id"])
            last = {}

            def settled():
                last["view"] = service.poll(mission_id=view["mission_id"])
                return (last["view"] if last["view"]["state"] in {
                    "WAITING", "FAILED", "DRAFT_READY", "RECOVERY_REQUIRED"}
                    else None)

            return wait_until(
                settled, describe=lambda: f"mission did not settle: {last}")

    def test_amendment_approval_resumes_exact_run(self):
        service, reviewer = self._service()
        calls = []

        def fake_run(runner, **kwargs):
            calls.append(copy.deepcopy(kwargs.get("destinations")))
            binding = {key: kwargs[key] for key in (
                "base_commit", "head_commit", "manifest_digest", "manifest")}
            if len(calls) == 1:
                return _AuthorityObservation(
                    ok=False, denied="203.0.113.9:443", **binding)
            return _AuthorityObservation(ok=True, **binding)

        with mock.patch.object(
                VerificationRunner, "run", autospec=True,
                side_effect=fake_run), mock.patch.object(
                    MissionService, "_verification_receipts_valid",
                    return_value=True):
            waiting = self._start(service)
            decision = next(item for item in service.open_decisions()
                            if item.get("kind") == "envelope_amendment")
            node = self.graph.require(decision["decision_id"])
            self.assertNotEqual(node.payload["original_digest"],
                                node.payload["effective_digest"])
            resumed = service.answer_decision(
                decision_id=decision["decision_id"],
                choice="approve_amendment")

        self.assertEqual(waiting["run_id"], resumed["run_id"])
        self.assertEqual(["198.51.100.7:443"], calls[0])
        self.assertEqual(
            ["198.51.100.7:443", "203.0.113.9:443"], calls[1])
        self.assertEqual(1, len(reviewer.prompts))
        answers = self.graph.neighbors(
            decision["decision_id"], edge_type="answers", direction="in")
        self.assertEqual(1, len(answers))
        with self.assertRaises(ServiceError) as duplicate:
            service.answer_decision(
                decision_id=decision["decision_id"],
                choice="approve_amendment")
        self.assertEqual("decision.already_answered", duplicate.exception.code)

    def test_rejection_and_no_answer_never_expand_authority(self):
        service, reviewer = self._service()
        with mock.patch.object(
                VerificationRunner, "run",
                return_value=_AuthorityObservation(
                    ok=False, denied="203.0.113.9:443")):
            waiting = self._start(service)
            decision = next(item for item in service.open_decisions()
                            if item.get("kind") == "envelope_amendment")
            mission_node = self.graph.require(waiting["mission_id"])
            self.assertEqual(
                ["198.51.100.7:443"],
                MissionService._network_destinations_for(
                    dict(mission_node.payload)))
            rejected = service.answer_decision(
                decision_id=decision["decision_id"],
                choice="reject_amendment")
        self.assertEqual("FAILED", rejected["state"])
        self.assertEqual([], reviewer.prompts)
        self.assertEqual(
            ["198.51.100.7:443"],
            MissionService._network_destinations_for(
                dict(self.graph.require(waiting["mission_id"]).payload)))


if __name__ == "__main__":
    unittest.main()
