"""Bounded Oracle interview and digest-binding contract."""

import importlib
import json
import os
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import sys
import unittest
from unittest import mock


# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from agentos.graph import GraphError
from factories import ScriptedOracleTransport as ScriptedTransport, with_requirements

from agentos.mission import MissionError, mission_digest, validate_mission_payload
from agentos.oracle.jobs import Jobs
from agentos.oracle import planner as planner_mod
from agentos.oracle.planner import (
    Planner, TURN_SCHEMA, _LOOK_BEFORE_ASKING_PROMPT, _evidence_pack)
from agentos.oracle.verification_dry_run import (
    dry_run_context, event_payload as dry_run_event, verification_dry_run)
from agentos.repository import canonical_verification
import subprocess
from agentos.oracle.transport import (
    GrokOracleTransport, OracleError, OracleTurn,
)
from agentos.roles import snapshot_role
from agentos import product_gate
from tests.support import git
from tests.native_case import refuse_sqlite_graph


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# The exact paths the effort-classification cases below resolve against.
# Kept as a small committed fixture tree (see digest_fixture_repo) instead
# of repo_root=ROOT so the digest classify_oracle_effort reads is fixed,
# not the live checkout's tree.
_EFFORT_FIXTURE_PATHS = (
    "docs/COST_MODEL.md", "agentos/routing.py", "agentos/oracle/planner.py",
)
QUESTIONS = "1. Should the command be public or admin-only?\n2. May it use the network?"
ANSWER = "Admin-only, and no network access."


def proposal(goal="Add the admin command"):
    # A schema-following model writes every key, sense included (null
    # unless it is looking); the strict transports check for it.
    return {"kind": "proposal", "text": "Ready to execute.", "sense": None, "mission": {
        "goal": goal, "outcome": "The admin command works without a network",
        "why": "Owner selected the bounded behavior",
        "included_scope": ["add the admin command"],
        "excluded_scope": ["public access", "network calls"],
        "writable_paths": ["agentos/oracle/planner.py"],
        "verification_commands": [["python3", "-m", "unittest",
                                   "tests.test_planning_interview"]],
        "network": False,
        "limits": {"timeout_seconds": 1800, "max_files": 2,
                   "max_diff_lines": 300},
        "delivery": {"title": "Add admin command", "endpoint": "pull_request",
                     "integrate_upstream": None},
        "success_criteria": ["An admin can run the command offline"],
        "risks": [], "size_judgment": "small-code", "executor": None,
        "execution_model": None, "execution_effort": None,
        "planning_effort": None, "reviewer_tier": None,
        "structure_growth_budget": None,
        "criterion_obligations": None,
    }}


def toy_repo(tmp_root, passing=True):
    """A committed toy repo with a README-declared verification command."""
    root = tmp_root / ("toy-pass" if passing else "toy-fail")
    (root / "tests").mkdir(parents=True)
    (root / "tests" / "__init__.py").write_text("")
    (root / "tests" / "test_ok.py").write_text(
        "import unittest\n\nclass T(unittest.TestCase):\n"
        f"    def test_it(self):\n        self.assertTrue({passing})\n")
    (root / "README.md").write_text(
        "# toy\n\nVerification command: `python3 -m unittest tests.test_ok`\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=t@t",
        "commit", "-qm", "seed")
    sha = git(root, "rev-parse", "HEAD").strip()
    repository = {"root": root.as_posix(), "base_commit": sha,
                  "slug": "btmerr/toy",
                  "canonical_verification": canonical_verification(
                      root, sha, "btmerr/toy")}
    return root, repository


class PlannerInterviewTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self._digest_fixture = None


    def planner(self, turns):
        transport = ScriptedTransport(turns)
        return Planner(self.graph, {"stub": transport}, {"stub"}), transport

    def planning_jobs(self, planner):
        jobs = Jobs(self.make_service())
        self.addCleanup(jobs.close)

        def invoke(graph, request, job_id, stream):
            request.update(planning_job_id=job_id, stream_path=stream)
            with mock.patch.object(planner, "graph", graph):
                if "conversation_id" in request:
                    request["user_message"] = request.pop("message")
                    return planner.reply(**request)
                return planner.start(**request)

        jobs.worker.handlers = {kind: invoke for kind in ("new_idea", "reply")}
        return jobs

    def start(self, planner, **kwargs):
        # The default repo_root is the committed fixture, never the live
        # checkout (see digest_fixture_repo).
        if "repo_root" not in kwargs:
            kwargs["repo_root"] = self.digest_fixture_repo()
        return planner.start(idea_text=kwargs.pop("idea_text", "Add a command"),
                             engine=kwargs.pop("engine", "stub"), **kwargs)

    def digest_fixture_repo(self) -> str:
        """A tiny committed repo pinning exactly _EFFORT_FIXTURE_PATHS.

        classify_oracle_effort resolves owner-text paths against
        repository_digest's tree of the *live* repo_root when tests bind
        repo_root=ROOT. Under parallel test-shard load that tree can observe
        a different working state than the one the assertions below assume,
        which flaked the deploy gate (flake-successor 01KZ7MBC7J). Binding
        to this fixture instead makes the digest, and the effort it selects,
        load-independent. Cached per test: the digest must not move between
        the start() default and the explicit binding sites in one case.
        """
        if self._digest_fixture is not None:
            return self._digest_fixture
        root = Path(self.tmp.name) / "digest-fixture"
        for rel in _EFFORT_FIXTURE_PATHS:
            path = root / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("")
        git(root, "init", "-q", "-b", "main")
        git(root, "add", "-A")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "seed")
        self._digest_fixture = root.as_posix()
        return self._digest_fixture

    def test_registrar_does_not_expand_readiness_writable_paths(self):
        """Readiness preserves scope even when an existing file registers a prompt."""
        root = Path(self.digest_fixture_repo())
        (root / "agentos/oracle/planner.py").write_text(
            "register_prompt" + "('brain.doctrine', 1)\n", encoding="utf-8")
        pin = root / "tests/test_prompt_registry.py"
        pin.parent.mkdir(parents=True, exist_ok=True)
        pin.write_text("EXPECTED = {}\n", encoding="utf-8")
        # The proposal's verification command runs this module.
        (pin.parent / "test_planning_interview.py").write_text("", encoding="utf-8")
        baseline = root / "tools/slopcheck_baselines.json"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps({
            "ceilings": {"hotspots": {"agentos/oracle/planner.py": {"loc": 1}}}}),
            encoding="utf-8")
        git(root, "add", "-A")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "registrar, pin test and baseline")
        git(root, "remote", "add", "origin",
            "https://github.com/btmerr/agent-os-v1.git")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        planner, _transport = self.planner([proposal()])

        result = self.start(
            planner, repo_root=root.as_posix(), planning_job_id="planningjob2")

        mission = result["mission"]
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertNotIn("tests/test_prompt_registry.py", mission["writable_paths"])
        self.assertGreaterEqual(
            mission["limits"]["max_files"], len(mission["writable_paths"]))

    def test_fully_specified_idea_proposes_without_interview(self):
        planner, transport = self.planner([proposal()])
        result = self.start(planner, idea_text=(
            "Add an admin-only offline command in planner.py with unit tests"))
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertNotIn("planning_interview", result["mission"])
        conversation = self.graph.require(result["conversation_id"])
        self.assertNotIn("planning_interview", conversation.payload)
        self.assertIn("skip interviewing and propose immediately",
                      transport.prompts[0])

    def test_follow_ups_publish_in_order_without_changing_mission_digest(self):
        staged = proposal()
        staged["follow_ups"] = [
            {"text": "Add command scheduling after the offline command works."},
            {"text": "Add schedule reporting after scheduling is available."},
        ]
        planner, _ = self.planner([staged, proposal()])

        result = self.start(planner)
        conversation = self.graph.require(result["conversation_id"])
        self.assertEqual(conversation.payload["follow_ups"], staged["follow_ups"])
        decision = self.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["evidence_pack"]["follow_up_count"], 2)
        self.assertNotIn("follow_ups", result["mission"])

        unstaged = self.start(planner)
        self.assertEqual(result["mission_digest"], unstaged["mission_digest"])
        self.assertEqual(decision.payload["mission_digest"],
                         unstaged["mission_digest"])
        self.assertNotIn("follow_ups", self.graph.require(
            unstaged["conversation_id"]).payload)
        self.assertNotIn("follow_up_count", self.graph.require(
            unstaged["decision_id"]).payload["evidence_pack"])

    def test_reply_replaces_follow_ups_and_omission_clears_them(self):
        original, replacement = proposal(), proposal()
        original["follow_ups"] = [{"text": "Original next piece"}]
        replacement["follow_ups"] = [{"text": "Replacement next piece"}]
        planner, _ = self.planner([original, replacement, proposal()])
        first = self.start(planner)

        second = planner.reply(conversation_id=first["conversation_id"],
                               user_message="Change the next piece.")
        self.assertEqual(self.graph.require(second["conversation_id"]).payload[
            "follow_ups"], replacement["follow_ups"])
        third = planner.reply(conversation_id=second["conversation_id"],
                              user_message="The mission now covers everything.")
        self.assertNotIn("follow_ups", self.graph.require(
            third["conversation_id"]).payload)
        self.assertNotIn("follow_up_count", self.graph.require(
            third["decision_id"]).payload["evidence_pack"])
        self.assertEqual(self.graph.require(first["conversation_id"]).payload[
            "follow_ups"], original["follow_ups"])

    def test_follow_ups_nullable_and_list_boundaries(self):
        planner, _ = self.planner([])
        for value in (None, [], [{"text": f"Piece {i}"} for i in range(5)]):
            with self.subTest(follow_ups=value):
                turn = proposal()
                turn["follow_ups"] = value
                self.assertEqual(planner._parse(json.dumps(turn))["follow_ups"],
                                 value)
        schema = TURN_SCHEMA["properties"]["follow_ups"]
        self.assertIn("follow_ups", TURN_SCHEMA["required"])
        self.assertEqual(schema["type"], ["array", "null"])
        self.assertEqual(schema["maxItems"], 5)
        self.assertEqual(schema["items"]["required"], ["text"])
        self.assertFalse(schema["items"]["additionalProperties"])

    def test_follow_ups_bad_shapes_are_refused(self):
        invalid = (
            [{"text": "Next piece"}] * 6,
            [{"text": ""}], [{"text": " \t\n"}], [{"text": None}],
            [{"text": 1}], [{}], ["Next piece"], [None],
            [{"text": "Next piece", "extra": "unrecognized"}],
            {"text": "Next piece"}, "Next piece", False,
        )
        for value in invalid:
            with self.subTest(follow_ups=value):
                turn = proposal()
                turn["follow_ups"] = value
                planner, _ = self.planner([turn])
                with self.assertRaises(OracleError) as caught:
                    self.start(planner)
                self.assertEqual(caught.exception.code,
                                 "oracle.turn_shape_invalid")

    def test_preamble_stages_the_full_outcome_as_ordered_pieces(self):
        planner, transport = self.planner([proposal()])
        self.start(planner)
        prompt = transport.prompts[0]
        # Since preamble v20 the whole scope is recorded as requirements and
        # each mission is the next piece that covers some of them.
        self.assertIn("list its COMPLETE scope in requirements", prompt)
        self.assertIn("The mission is the next piece that fits the envelope", prompt)
        self.assertIn("plans the next piece until every requirement is delivered", prompt)
        self.assertIn("Never drop or soften scope", prompt)
        self.assertNotIn("Propose the full outcome as one run", prompt)

    def test_agent_os_proposal_is_readiness_closed_before_spec_ready(self):
        root = Path(self.digest_fixture_repo())
        baseline = root / "tools/slopcheck_baselines.json"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps({
            "ceilings": {"hotspots": {"agentos/oracle/planner.py": {"loc": 1}}}}),
            encoding="utf-8")
        git(root, "add", "tools/slopcheck_baselines.json")
        git(root, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "-qm", "add readiness baseline")
        git(root, "remote", "add", "origin",
            "https://github.com/btmerr/agent-os-v1.git")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        previous = self.graph.put_node("Mission", {
            "goal": "prior", "repository": {"root": root.resolve().as_posix()},
            "writable_paths": ["agentos/oracle/planner.py"]},
            {"creator": "test"})
        run = self.graph.put_node("Run", {}, {"creator": "test"})
        review = self.graph.put_node("Review", {
            "approve": True, "effective_envelope": {
                "files": {"observed": 6}, "diff_lines": {"observed": 500}}},
            {"creator": "test"})
        self.graph.put_edge(previous.id, run.id, "executed_as")
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        planner, _transport = self.planner([proposal()])

        result = self.start(
            planner, repo_root=root.as_posix(), planning_job_id="planningjob1")

        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(result["mission"]["limits"]["max_files"], 2)
        self.assertEqual(result["mission"]["limits"]["max_diff_lines"], 300)
        self.assertIn("tools/slopcheck_baselines.json",
                      result["mission"]["writable_paths"])
        self.assertEqual(
            {repair["check"] for repair in
             result["planning_readiness_repairs"]},
            {"slopcheck_baseline", "mission_census"})
        # The bound clause is confirmable even when nothing moves, and the
        # hermetic ratchet lane is a verification command the reviewer sees.
        self.assertTrue(any(
            "tests.test_structure_ratchet_lane passes on the candidate" in clause
            and "no change to it when nothing moves" in clause
            for clause in result["mission"]["success_criteria"]))
        self.assertIn(["python3", "-m", "unittest", "tests.test_structure_ratchet_lane"],
                      result["mission"]["verification_commands"])
        self.assertEqual(
            planner.completed_job("planningjob1")["planning_readiness_repairs"],
            result["planning_readiness_repairs"])

    def test_new_attempt_receives_failed_planning_feedback(self):
        root = self.digest_fixture_repo()
        first = self.graph.put_node(
            "Idea", {"text": "Add a command", "status": "queued",
                     "repository_root": root}, {"creator": "test"})
        failed = self.graph.put_node(
            "Conversation", {
                "status": "failed",
                "planning_failure": {
                    "code": "oracle.spec_readiness_blocked",
                    "detail": "use a focused hermetic test",
                },
                "turns": [],
            }, {"creator": "oracle"})
        self.graph.put_edge(failed.id, first.id, "derived_from")
        infrastructure_failure = self.graph.put_node(
            "Conversation", {
                "status": "failed",
                "planning_failure": {
                    "code": "oracle.auth_failed",
                    "detail": "provider credentials expired",
                },
                "turns": [],
            }, {"creator": "oracle"})
        self.graph.put_edge(
            infrastructure_failure.id, first.id, "derived_from")
        requeued = self.graph.put_node(
            "Idea", dict(first.payload), {"creator": "agentos"})
        self.graph.put_edge(requeued.id, first.id, "supersedes")
        planner, transport = self.planner([proposal()])

        result = self.start(
            planner, repo_root=root, source_idea=requeued,
            idea_text="Add a command")

        self.assertEqual(result["state"], "SPEC_READY")
        prompt = transport.prompts[0]
        self.assertIn("Previous planning attempt", prompt)
        self.assertIn("oracle.spec_readiness_blocked", prompt)
        self.assertIn("use a focused hermetic test", prompt)
        self.assertNotIn("oracle.auth_failed", prompt)
        self.assertNotIn("provider credentials expired", prompt)

    def test_agent_os_readiness_reads_the_bound_planning_snapshot(self):
        snapshot = Path(self.digest_fixture_repo())
        baseline = snapshot / "tools/slopcheck_baselines.json"
        baseline.parent.mkdir(parents=True, exist_ok=True)
        baseline.write_text(json.dumps({
            "ceilings": {"hotspots": {"agentos/oracle/planner.py": {"loc": 1}}}}),
            encoding="utf-8")
        canonical = Path(self.tmp.name) / "canonical"
        canonical.mkdir()
        conversation = self.graph.put_node("Conversation", {
            "engine": "stub",
            "repository": {
                "root": canonical.as_posix(),
                "slug": "btmerr/agent-os-v1",
                "base_branch": "main",
                "base_commit": "a" * 40,
            },
            "planning_snapshot": {"snapshot_root": snapshot.as_posix()},
            "available_execution_engines": ["stub"],
            "execution_role": snapshot_role(phase="execution"),
        }, {"creator": "test"})
        parsed = proposal()
        parsed["proposal_source"] = "model"
        planner, _transport = self.planner([])

        mission = planner._canonical_mission(conversation, parsed)

        self.assertIn("tools/slopcheck_baselines.json",
                      mission["writable_paths"])
        self.assertEqual(
            parsed["readiness_observation_root"], snapshot.as_posix())

    def test_null_proposal_job_retains_body_and_failure_stream(self):
        planner, transport = self.planner([
            {"kind": "proposal", "text": "Unable to complete.",
             "mission": None},
        ])
        run_turn = transport.run_turn

        def streamed_turn(**kwargs):
            turn = run_turn(**kwargs)
            # The native job persists transcript bytes rather than a SQLite
            # file-path column; make this transport emit a real transcript.
            kwargs["stream_path"].write_text(turn.message + "\n", encoding="utf-8")
            kwargs["stream_path"].chmod(0o600)
            return turn

        transport.run_turn = streamed_turn

        jobs = self.planning_jobs(planner)
        stream_dir = jobs.worker.stream_root
        job_id = jobs.submit(
            kind="new_idea",
            request={
                "idea_text": "Plan the complete change",
                "repo_root": self.digest_fixture_repo(),
                "engine": "stub",
            },
            stream_dir=stream_dir,
        )
        for _ in range(200):
            record = jobs.get(job_id)
            if record["status"] == "error":
                break
            time.sleep(.01)
        else:
            self.fail("empty-proposal job did not fail")

        self.assertEqual(record["error"]["code"], "oracle.empty_proposal")
        stream, = stream_dir.glob("*.jsonl")
        self.assertEqual(
            jobs.blobs.read(record["stream_ref"]),
            stream.read_bytes(),
        )
        conversation = next(
            node for node in self.graph.nodes_of_type("Conversation")
            if node.provenance.get("planning_job") == job_id)
        oracle_turn = conversation.payload["turns"][-1]
        self.assertIn("mission", oracle_turn)
        self.assertIsNone(oracle_turn["mission"])

    def test_empty_object_is_empty_but_partial_proposal_stays_incomplete(self):
        empty, _ = self.planner([
            {"kind": "proposal", "text": "No body.", "mission": {}},
        ])
        with self.assertRaises(OracleError) as raised:
            self.start(empty)
        self.assertEqual(raised.exception.code, "oracle.empty_proposal")

        partial_body = proposal()["mission"]
        del partial_body["goal"]
        partial, _ = self.planner([
            {"kind": "proposal", "text": "Almost complete.",
             "mission": partial_body},
        ])
        with self.assertRaises(OracleError) as raised:
            self.start(partial)
        self.assertEqual(raised.exception.code, "oracle.proposal_incomplete")
        self.assertIn("missing:goal", raised.exception.detail)
        conversation = next(
            node for node in self.graph.nodes_of_type("Conversation")
            if node.payload["turns"][-1].get("text") == "Almost complete.")
        # The scripted planner records its goal as the one requirement it covers.
        self.assertEqual(
            conversation.payload["turns"][-1]["mission"],
            with_requirements({"kind": "proposal", "mission": partial_body})["mission"])

    def test_missing_model_writable_paths_is_a_typed_incomplete_proposal(self):
        parsed = proposal()
        del parsed["mission"]["writable_paths"]
        root = Path(self.digest_fixture_repo())
        git(root, "remote", "add", "origin", "https://github.com/btmerr/agent-os-v1.git")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        planner, _ = self.planner([parsed])
        with self.assertRaises(OracleError) as raised:
            self.start(planner)
        self.assertEqual(raised.exception.code, "oracle.proposal_incomplete")
        self.assertIn("invalid:writable_paths", raised.exception.detail)

    def test_initial_effort_is_selected_before_transport_and_audited(self):
        # Flake-successor 01KZ7MBC7J: repo_root=ROOT bound this test's
        # digest to the live checkout, so a concurrent shard mutating the
        # working tree could change classify_oracle_effort's answer out
        # from under these fixed expectations. A fixture tree keeps the
        # digest, and the four outcomes below, deterministic.
        repo_root = self.digest_fixture_repo()
        cases = (
            ("Correct a typo in docs/COST_MODEL.md only", "low"),
            ("Make a focused low-risk change in agentos/routing.py", "medium"),
            ("Improve the planning behavior", "high"),
            ("Change agentos/oracle/planner.py", "high"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                planner, transport = self.planner([proposal()])
                result = self.start(planner, idea_text=text,
                                    repo_root=repo_root)
                self.assertEqual(
                    transport.calls[0]["reasoning_effort"], expected)
                oracle_turn = self.graph.require(
                    result["conversation_id"]).payload["turns"][1]
                self.assertEqual(oracle_turn["reasoning_effort"], expected)
                self.assertTrue(
                    oracle_turn["reasoning_effort_evidence"]["reason"])

    def test_proposal_override_does_not_relabel_spent_oracle_effort(self):
        overridden = proposal()
        overridden["mission"]["planning_effort"] = "low"
        planner, transport = self.planner([overridden])

        result = self.start(planner, idea_text="Improve planning behavior")

        self.assertEqual(transport.calls[0]["reasoning_effort"], "high")
        self.assertEqual(result["mission"]["routing"]["selected"]
                         ["planning_effort"], "low")
        self.assertTrue(result["mission"]["routing"]["overrides"]
                        ["planning_effort"])
        oracle_turn = self.graph.require(
            result["conversation_id"]).payload["turns"][1]
        self.assertEqual(oracle_turn["reasoning_effort"], "high")

    def test_agent_os_keeps_focused_proof_in_digest_and_approval(self):
        planner, _ = self.planner([proposal()])
        result = self.start(planner)
        focused = [["python3", "-m", "unittest",
                    "tests.test_planning_interview"]]

        self.assertEqual(result["mission"]["verification_commands"], focused)
        self.assertEqual(
            self.graph.require(result["mission_id"]).payload[
                "verification_commands"],
            focused,
        )
        decision = self.graph.require(result["decision_id"])
        self.assertEqual(decision.payload["mission_digest"],
                         result["mission_digest"])
        self.assertEqual(
            decision.payload["evidence_pack"]["verification_commands"],
            ["python3 -m unittest tests.test_planning_interview"],
        )
        self.assertEqual(decision.payload["verification_preflight"], [])

    def test_approval_pack_carries_dossier_blast_radius_and_lens_reasons(self):
        from tests.test_review_lenses import _impact_dossier
        mission = proposal()["mission"]
        mission.update({
            "repository": {"slug": "acme/project", "base_commit": "a" * 40},
            "routing": {"risk_tier": "high"},
            "impact_dossier": _impact_dossier(consumers=[{
                "path": "src/consumer.py", "relationship_evidence": [{
                    "evidence": "src/consumer.py:1"}]}]),
        })

        blast = _evidence_pack(mission)["blast_radius"]

        self.assertEqual(blast["impact_dossier"]["identity"],
                         "evidence-impact-1")
        self.assertTrue(blast["impact_dossier"]
                        ["impact_evidence_may_be_incomplete"])
        self.assertEqual(blast["affected_consumers"]["items"][0]["path"],
                         "src/consumer.py")
        self.assertEqual(
            blast["affected_consumers"]["evidence_links"][0]["exact_ref"],
            "src/consumer.py:1")
        self.assertEqual(
            {"affected_consumers", "protected_boundaries",
             "migrations_and_deployment", "platform_surfaces",
             "unknown_regions", "required_proof"},
            {key for key in blast if key in {
                "affected_consumers", "protected_boundaries",
                "migrations_and_deployment", "platform_surfaces",
                "unknown_regions", "required_proof"}},
        )
        self.assertEqual(len(blast["lens_selection"]["lenses"]), 6)

    def test_foreign_repository_still_uses_its_canonical_proof(self):
        conversation = SimpleNamespace(payload={
            "engine": "stub",
            "repository": {
                "root": "/repo", "slug": "example/product",
                "base_branch": "main", "base_commit": "a" * 40,
                "canonical_verification": {
                    "argv": ["make", "verify-fast"],
                    "source": "Makefile:verify-fast@" + "a" * 40,
                },
            },
            "available_execution_engines": ["stub"],
            "execution_role": snapshot_role(phase="execution"),
        })

        parsed = proposal()
        checks = [["pnpm", "--dir", "apps/control-center", "test"],
                  ["pnpm", "--dir", "apps/control-center", "build"]]
        parsed['mission']['verification_commands'] = checks
        criterion = parsed['mission']['success_criteria'][0]
        parsed['mission']['criteria_coverage'] = [[criterion], []]
        mission = Planner._canonical_mission(None, conversation, parsed)
        self.assertEqual(mission["verification_commands"], [*checks, ["make", "verify-fast"]])
        self.assertEqual(mission['criteria_coverage'], [[criterion], [], []])
        parsed = proposal()
        parsed['mission']['verification_commands'] = [["make", "verify-fast"], *checks]
        parsed['mission']['criteria_coverage'] = [[], [criterion], []]
        mission = Planner._canonical_mission(None, conversation, parsed)
        self.assertEqual(mission['verification_commands'], [["make", "verify-fast"], *checks])
        self.assertEqual(mission['criteria_coverage'], [[], [criterion], []])

    def test_runtime_failure_is_not_reported_as_a_failing_repository_test(self):
        from agentos.oracle.verification_dry_run import infrastructure_failure
        from agentos.verification_preflight import preflight_verification
        snapshot = {'verdict': 'fail', 'exit_code': 1,
                    'tail': 'xcrun: error: unable to load libxcrun (file system sandbox blocked open())'}
        self.assertTrue(infrastructure_failure(snapshot))
        findings = preflight_verification([['make', 'verify-fast']],
                    payload={'planning_verification_dry_run': snapshot})
        self.assertTrue(any(f['code'] == 'verification.runtime_unavailable' and f['severity'] == 'blocking' for f in findings))
        self.assertFalse(infrastructure_failure({'verdict': 'fail', 'exit_code': 1, 'tail': 'FAIL: test_it'}))

    def test_a_machine_cell_host_skips_the_dry_run_without_blocking_approval(self):
        from agentos.oracle.verification_dry_run import infrastructure_failure
        from agentos.runner.verify import MACHINE_CELL_PROVIDER
        from agentos.verification_preflight import preflight_verification
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")
            snapshot = verification_dry_run(Path(tmp), {
                "slug": "btmerr/agentos-textstats-trial-20260912", "base_commit": "abc",
                "canonical_verification": {"argv": ["python3", "-m", "unittest"]}},
                run=run, containment=(MACHINE_CELL_PROVIDER, True))
        self.assertEqual((snapshot["verdict"], snapshot["reason"]),
                         ("unknown", "dry_run_skipped_on_machine_cell"))
        self.assertFalse(infrastructure_failure(snapshot))
        findings = preflight_verification([["python3", "-m", "unittest"]],
                                          payload={"planning_verification_dry_run": snapshot})
        self.assertFalse(any(f["code"] == "verification.runtime_unavailable" for f in findings))

    def test_a_check_cell_host_skips_the_dry_run_without_blocking_approval(self):
        # The hosted core has no local boundary; it verifies in Fly check
        # cells. Every Build was refused at approval until this (2026-10-29).
        from agentos.oracle.verification_dry_run import infrastructure_failure
        from agentos.runner.fly_verify import APP_ENV
        from agentos.verification_preflight import preflight_verification
        with tempfile.TemporaryDirectory() as tmp:
            run = lambda argv, **kw: subprocess.CompletedProcess(argv, 0, "", "")
            repository = {"slug": "btmerr/agentos-textstats-trial-20260912", "base_commit": "abc",
                          "canonical_verification": {"argv": ["python3", "-m", "unittest"]}}
            with mock.patch.dict(os.environ, {APP_ENV: "agentos-check-cell"}):
                skipped = verification_dry_run(Path(tmp), repository, run=run,
                                               containment=("unavailable", False))
            with mock.patch.dict(os.environ, {APP_ENV: ""}):
                missing = verification_dry_run(Path(tmp), repository, run=run,
                                               containment=("unavailable", False))
        self.assertEqual((skipped["verdict"], skipped["reason"]), ("unknown", "dry_run_skipped_on_check_cell"))
        self.assertFalse(infrastructure_failure(skipped))
        self.assertEqual(missing["reason"], "containment_unavailable")
        findings = preflight_verification([["python3", "-m", "unittest"]],
                                          payload={"planning_verification_dry_run": skipped})
        self.assertFalse(any(f["code"] == "verification.runtime_unavailable" for f in findings))

    def _canonicalize_coverage(self, mission_overrides: dict) -> tuple:
        """Run one proposal through _canonical_mission with a
        criteria_coverage override, returning (mission, repair_note).

        Stamps proposal_source="model" the way Planner._parse() does for a
        genuine Oracle turn, since this helper exercises the model-proposal
        repair path (#555), not the owner-spec path (which _parse() never
        touches and so never carries the flag)."""
        conversation = SimpleNamespace(payload={
            "engine": "stub",
            "repository": {
                "root": "/repo", "slug": None,
                "base_branch": "main", "base_commit": "a" * 40,
            },
            "available_execution_engines": ["stub"],
            "execution_role": snapshot_role(phase="execution"),
        })
        parsed = proposal()
        parsed["mission"].update(mission_overrides)
        parsed["proposal_source"] = "model"
        mission = Planner._canonical_mission(None, conversation, parsed)
        return mission, parsed.get("criteria_coverage_repair")

    def test_paraphrased_criteria_coverage_repairs_to_exact_string(self):
        mission, note = self._canonicalize_coverage({
            "criteria_coverage": [
                ["an admin can run the command offline."]],
        })
        self.assertEqual(
            mission["criteria_coverage"],
            [["An admin can run the command offline"]])
        self.assertEqual(note, {"repaired": [
            {"verification_index": 0,
             "from": "an admin can run the command offline.",
             "to": "An admin can run the command offline"}]})
        self.assertEqual(validate_mission_payload(mission), [])

    def test_length_mismatch_reconciles_to_verification_commands(self):
        mission, note = self._canonicalize_coverage({
            "criteria_coverage": [
                ["An admin can run the command offline"], []],
        })
        self.assertEqual(
            mission["criteria_coverage"],
            [["An admin can run the command offline"]])
        self.assertEqual(note, {"length_reconciled": {"from": 2, "to": 1}})
        self.assertEqual(validate_mission_payload(mission), [])

    def test_unmatched_entries_drop_without_killing_other_matches(self):
        overrides = {
            "verification_commands": [
                ["python3", "-m", "unittest", "tests.test_planning_interview"],
                ["python3", "-m", "unittest", "tests.test_planning_digest"],
            ],
            "success_criteria": [
                "An admin can run the command offline",
                "The command logs an audit line",
            ],
            "criteria_coverage": [
                ["An admin can run the command offline", "unrelated nonsense"],
                ["The command logs an audit line"],
            ],
        }
        mission, note = self._canonicalize_coverage(overrides)
        self.assertEqual(mission["criteria_coverage"], [
            ["An admin can run the command offline"],
            ["The command logs an audit line"],
        ])
        self.assertEqual(note, {"dropped": [
            {"verification_index": 0, "item": "unrelated nonsense",
             "reason": "unmatched"}]})
        self.assertEqual(validate_mission_payload(mission), [])

    def test_all_empty_after_repair_collapses_to_null(self):
        mission, note = self._canonicalize_coverage({
            "criteria_coverage": [["nothing that matches"]],
        })
        self.assertIsNone(mission["criteria_coverage"])
        self.assertEqual(note, {"dropped": [
            {"verification_index": 0, "item": "nothing that matches",
             "reason": "unmatched"}], "collapsed_to_null": True})
        self.assertEqual(validate_mission_payload(mission), [])

    def test_valid_criteria_coverage_passes_through_unchanged(self):
        valid = [["An admin can run the command offline"]]
        mission, note = self._canonicalize_coverage({
            "criteria_coverage": [list(entry) for entry in valid],
        })
        self.assertEqual(mission["criteria_coverage"], valid)
        self.assertIsNone(note)
        self.assertEqual(validate_mission_payload(mission), [])

    def test_every_mission_property_is_required_in_schema(self):
        """OpenAI's strict structured-output validator rejects a schema
        where a property is declared but missing from required (#555 broke
        codex planning by dropping criteria_coverage from this list).
        Optionality must be expressed as a nullable type, never an omitted
        key, so this pins the invariant for every mission property."""
        mission_schema = TURN_SCHEMA["properties"]["mission"]
        properties = set(mission_schema["properties"])
        required = set(mission_schema["required"])
        self.assertEqual(properties, required)

    def test_omitted_criteria_coverage_stays_null_without_a_note(self):
        parsed = proposal()
        self.assertNotIn("criteria_coverage", parsed["mission"])
        mission, note = self._canonicalize_coverage({})
        self.assertIsNone(mission["criteria_coverage"])
        self.assertIsNone(note)
        self.assertEqual(validate_mission_payload(mission), [])

    def test_full_flow_model_proposal_still_repairs_paraphrased_coverage(self):
        """A genuine Oracle turn (start() -> _parse()) still gets the #555
        repair — the source-scoping in #556 must not touch MODEL proposals
        reached through the real planning flow, not just direct
        _canonical_mission calls."""
        paraphrased = proposal()
        paraphrased["mission"]["criteria_coverage"] = [
            ["an admin can run the command offline."]]
        planner, _ = self.planner([paraphrased])

        result = self.start(planner)

        self.assertEqual(
            result["mission"]["criteria_coverage"],
            [["An admin can run the command offline"]])
        self.assertEqual(result["criteria_coverage_repair"], {"repaired": [
            {"verification_index": 0,
             "from": "an admin can run the command offline.",
             "to": "An admin can run the command offline"}]})

    def test_owner_spec_invalid_coverage_is_rejected_not_repaired(self):
        """import_spec's engine="owner_spec" conversation never runs the
        #555 repair: an absent-criterion or length-mismatched
        criteria_coverage must still fail loudly, per #541."""
        planner, _ = self.planner([])

        def spec(**coverage_overrides):
            body = {
                "goal": "Add the admin command",
                "outcome": "The admin command works without a network",
                "why": "Owner selected the bounded behavior",
                "included_scope": ["add the admin command"],
                "excluded_scope": ["public access", "network calls"],
                "writable_paths": ["agentos/oracle/planner.py"],
                "verification_commands": [["python3", "-m", "unittest",
                                           "tests.test_planning_interview"]],
                "success_criteria": ["An admin can run the command offline"],
                "limits": {"timeout_seconds": 1800, "max_files": 2,
                           "max_diff_lines": 300},
            }
            body.update(coverage_overrides)
            return body

        cases = {
            "absent_criterion": [["not a declared criterion"]],
            "length_mismatch": [["An admin can run the command offline"], []],
        }
        for name, criteria_coverage in cases.items():
            with self.subTest(name):
                with self.assertRaises(OracleError) as ctx:
                    planner.import_spec(
                        spec=spec(criteria_coverage=criteria_coverage),
                        repo_root=self.digest_fixture_repo(), actor="brian")
                self.assertEqual(ctx.exception.code,
                                 "oracle.proposal_incomplete")
                self.assertIn("invalid:criteria_coverage",
                              ctx.exception.detail)

    def test_initial_interview_is_one_exact_numbered_batch(self):
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None}])
        result = self.start(planner)
        self.assertEqual(result["state"], "PLANNING")
        conversation = self.graph.require(result["conversation_id"])
        self.assertEqual(conversation.payload["planning_interview"]
                         ["question_batch"], QUESTIONS)
        self.assertIn(
            "do not report findings or request an unnumbered choice",
            transport.prompts[0])
        self.assertIn(
            "put findings, recommendations, and tradeoffs in proposal.text",
            transport.prompts[0])
        self.assertIn(
            "After a proposal, ordinary specification-revision replies may "
            "use message",
            transport.prompts[0])
        with self.assertRaisesRegex(OracleError, "oracle.interview_invalid"):
            bad, _ = self.planner([{"kind": "message", "text": "\n".join(
                f"{number}. Question {number}?" for number in range(1, 7)),
                                    "mission": None}])
            self.start(bad)

    def test_initial_message_rejects_findings_and_malformed_choices(self):
        invalid = (
            "The implementation is already complete.",
            "Should I continue?",
            "Findings:\n1. Which scope?",
            "1. First?\n3. Third?",
            "2. Starts at two?",
            "1. Missing question mark",
        )
        for text in invalid:
            with self.subTest(text=text):
                before = len(self.graph.nodes_of_type("Conversation"))
                planner, _ = self.planner([
                    {"kind": "message", "text": text, "mission": None}])
                with self.assertRaisesRegex(
                        OracleError, "oracle.interview_invalid"):
                    self.start(planner)
                self.assertEqual(
                    len(self.graph.nodes_of_type("Conversation")), before)

    def test_initial_message_accepts_one_and_five_question_batches(self):
        batches = (
            "1. One question?",
            "\n".join(
                f"{number}. Question {number}?"
                for number in range(1, 6)),
        )
        for batch in batches:
            with self.subTest(batch=batch):
                planner, _ = self.planner([
                    {"kind": "message", "text": batch, "mission": None}])
                result = self.start(planner)
                conversation = self.graph.require(result["conversation_id"])
                self.assertEqual(
                    conversation.payload["planning_interview"],
                    {"question_batch": batch, "owner_answer": None})

    def test_grok_status_narration_is_corrected_into_approval_ready_mission(self):
        status = {
            "kind": "message",
            "text": "I am inspecting the repository and preparing a plan.",
            "sense": None, "mission": None,
        }
        corrected = proposal("Correct a typo")
        corrected["mission"]["criteria_coverage"] = None
        replies = [status, corrected]
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            reply = json.dumps(replies.pop(0))
            return "\n".join((
                json.dumps({"type": "text", "data": reply}),
                json.dumps({"type": "end", "sessionId": "grok-session-1",
                            "usage": {"total_tokens": 1}}),
            )), 0, ""

        transport = GrokOracleTransport(executable=Path("/tmp/fake-grok"))
        planner = Planner(self.graph, {"grok": transport}, {"grok"})
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                side_effect=fake_run):
            result = self.start(
                planner, engine="grok", idea_text="Correct a trivial typo")

        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(self.graph.require(result["mission_id"]).type,
                         "Mission")
        self.assertEqual(self.graph.require(result["decision_id"]).type,
                         "Decision")
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[1][calls[1].index("--resume") + 1], "grok-session-1")
        conversation = self.graph.require(result["conversation_id"])
        self.assertEqual(
            [turn["kind"] for turn in conversation.payload["turns"]
             if turn["role"] == "oracle"],
            ["message", "proposal"])

    def test_valid_grok_interview_does_not_make_correction_call(self):
        reply = json.dumps({"kind": "message", "text": QUESTIONS,
                            "sense": None, "mission": None})
        stream = "\n".join((
            json.dumps({"type": "text", "data": reply}),
            json.dumps({"type": "end", "sessionId": "grok-session-1"}),
        ))
        transport = GrokOracleTransport(executable=Path("/tmp/fake-grok"))
        planner = Planner(self.graph, {"grok": transport}, {"grok"})
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                return_value=(stream, 0, "")) as run:
            result = self.start(planner, engine="grok")

        self.assertEqual(result["message"], QUESTIONS)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(
            self.graph.require(result["conversation_id"]).payload[
                "planning_interview"]["question_batch"],
            QUESTIONS)

    def test_second_invalid_grok_message_stops_after_one_correction(self):
        replies = iter(("Still inspecting the repository.",
                        "Findings:\n1. Which scope?"))
        calls = []

        def fake_run(argv, **_kwargs):
            calls.append(list(argv))
            reply = json.dumps({
                "kind": "message", "text": next(replies), "sense": None,
                "mission": None,
            })
            return "\n".join((
                json.dumps({"type": "text", "data": reply}),
                json.dumps({"type": "end", "sessionId": "grok-session-1"}),
            )), 0, ""

        transport = GrokOracleTransport(executable=Path("/tmp/fake-grok"))
        planner = Planner(self.graph, {"grok": transport}, {"grok"})
        with mock.patch(
                "agentos.oracle.transport._run_streaming",
                side_effect=fake_run):
            with self.assertRaises(OracleError) as raised:
                self.start(planner, engine="grok")

        self.assertEqual(raised.exception.code, "oracle.interview_invalid")
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            calls[1][calls[1].index("--resume") + 1], "grok-session-1")

    def test_completed_reply_job_inherits_idea_source_through_history(self):
        idea = self.graph.put_node(
            "Idea", {"text": "Plan this"}, {"creator": "owner"})
        root = self.graph.put_node(
            "Conversation", {
                "turns": [
                    {"role": "owner", "text": "Plan this"},
                    {"role": "oracle", "kind": "message",
                     "text": QUESTIONS},
                ]},
            {"creator": "oracle"})
        self.graph.put_edge(root.id, idea.id, "derived_from")
        planning_reply = self.graph.put_node(
            "Conversation", {
                **dict(root.payload),
                "turns": [
                    *root.payload["turns"],
                    {"role": "owner", "text": ANSWER},
                    {"role": "oracle", "kind": "message",
                     "text": "Still planning."},
                ],
            },
            {"creator": "oracle", "planning_job": "reply-planning"})
        self.graph.put_edge(planning_reply.id, root.id, "supersedes")

        planner, _ = self.planner([])
        recovered = planner.completed_job("reply-planning")
        self.assertEqual(recovered["state"], "PLANNING")
        self.assertEqual(recovered["conversation_id"], planning_reply.id)

        proposal_reply = self.graph.put_node(
            "Conversation", {
                **dict(root.payload),
                "turns": [
                    *root.payload["turns"],
                    {"role": "owner", "text": ANSWER},
                    {"role": "oracle", "kind": "proposal",
                     "text": "Ready."},
                ],
            },
            {"creator": "oracle", "planning_job": "reply-proposal"})
        self.graph.put_edge(proposal_reply.id, root.id, "supersedes")
        mission_payload = proposal()["mission"]
        repository = self.digest_fixture_repo()
        mission_payload["repository"] = {"root": repository, "base_branch": "main",
                                          "base_commit": git(repository, "rev-parse", "HEAD")}
        mission = self.graph.put_node(
            "Mission", mission_payload,
            {"creator": "oracle", "planning_job": "reply-proposal"})
        decision = self.graph.put_node(
            "Decision", {"mission_digest": mission_digest(mission_payload),
                         "base_commit": mission_payload["repository"]["base_commit"],
                         "options": ["approve", "revise", "discard"]},
            {"creator": "oracle", "planning_job": "reply-proposal"})
        self.graph.put_edge(proposal_reply.id, mission.id, "proposes")
        self.graph.put_edge(decision.id, mission.id, "decides")

        recovered = planner.completed_job("reply-proposal")
        self.assertEqual(recovered["state"], "SPEC_READY")
        self.assertEqual(recovered["conversation_id"], proposal_reply.id)
        self.assertEqual(recovered["mission_id"], mission.id)
        self.assertEqual(recovered["decision_id"], decision.id)

    def test_one_reply_binds_transcript_and_changes_digest(self):
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            proposal(),
        ])
        first = self.start(planner)
        result = planner.reply(conversation_id=first["conversation_id"],
                               user_message=ANSWER)
        self.assertEqual(result["state"], "SPEC_READY")
        bound = result["mission"]["planning_interview"]
        self.assertEqual(bound, {"question_batch": QUESTIONS,
                                 "owner_answer": ANSWER})
        changed = dict(result["mission"])
        changed["planning_interview"] = dict(bound, owner_answer="Public")
        self.assertNotEqual(result["mission_digest"], mission_digest(changed))
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        self.assertEqual([turn["text"] for turn in turns],
                         ["Add a command", QUESTIONS, ANSWER,
                          "Ready to execute."])
        self.assertIn("Recorded question batch:\n" + QUESTIONS,
                      transport.prompts[1])
        self.assertIn("Recorded owner answer:\n" + ANSWER,
                      transport.prompts[1])

    def test_reply_reclassifies_full_owner_thread_before_transport(self):
        # Same live-repo effort dependency as
        # test_initial_effort_is_selected_before_transport_and_audited
        # (flake-successor 01KZ7MBC7J): bind a fixture digest instead of
        # repo_root=ROOT so "agentos/routing.py" resolving to "medium" does
        # not depend on the live checkout's tree.
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            proposal(),
        ])
        first = self.start(planner, idea_text="Improve the test coverage",
                           repo_root=self.digest_fixture_repo())

        result = planner.reply(
            conversation_id=first["conversation_id"],
            user_message=(
                "Only make a focused low-risk change in agentos/routing.py"),
        )

        self.assertEqual([call["reasoning_effort"] for call in transport.calls],
                         ["high", "medium"])
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        oracle_turns = [turn for turn in turns if turn["role"] == "oracle"]
        self.assertEqual([turn["reasoning_effort"] for turn in oracle_turns],
                         ["high", "medium"])
        self.assertEqual(
            oracle_turns[-1]["reasoning_effort_evidence"]["resolved_paths"],
            ["agentos/routing.py"],
        )

    def _toy_repo(self, passing=True):
        """A committed toy repo with a README-declared verification command."""
        return toy_repo(Path(self.tmp.name), passing=passing)

    def test_dry_run_is_contained_bounded_and_honest_about_unknowns(self):
        root, repository = self._toy_repo()
        self.assertEqual(repository["canonical_verification"]["argv"],
                         ["python3", "-m", "unittest", "tests.test_ok"])
        launches = []

        def fake_run(argv, **kwargs):
            if argv[0] == "/usr/bin/git":
                return subprocess.CompletedProcess(argv, 0, "", "")
            launches.append((argv, kwargs))
            code = 1 if "fail" in fake_run.mode else 0
            return subprocess.CompletedProcess(
                argv, code, "ran\n", "FAIL: test_it\n" if code else "")

        fake_run.mode = "pass"
        seams = dict(run=fake_run, containment=("seatbelt", True),
                     wrapper="/bin/echo")
        passed = verification_dry_run(root, repository, **seams)
        self.assertEqual((passed["verdict"], passed["exit_code"],
                          passed["reason"]), ("pass", 0, None))
        launch, kwargs = launches[-1]
        self.assertEqual(launch[:2], ["/bin/echo", "-f"])
        self.assertTrue(launch[2].endswith("planning-dry-run.sb"))
        self.assertTrue(launch[3].endswith("python3"))
        self.assertEqual(launch[4:], ["-m", "unittest", "tests.test_ok"])
        self.assertEqual(kwargs["cwd"], root)
        self.assertEqual(kwargs["timeout"], 120.0)
        self.assertNotIn("HOME=" + str(Path.home()), str(kwargs["env"]))
        self.assertTrue(kwargs["env"]["HOME"].startswith(tempfile.gettempdir()))
        fake_run.mode = "fail"
        failed = verification_dry_run(root, repository, **seams)
        self.assertEqual((failed["verdict"], failed["exit_code"]), ("fail", 1))
        self.assertIn("FAIL: test_it", failed["tail"])
        self.assertIn("already fails at the base", dry_run_context(failed))
        self.assertIn("PASS in", dry_run_context(passed))

        def timing_out(argv, **kwargs):
            if argv[0] == "/usr/bin/git":
                return subprocess.CompletedProcess(argv, 0, "", "")
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
        slow = verification_dry_run(root, repository, **{**seams, "run": timing_out})
        self.assertEqual((slow["verdict"], slow["reason"]), ("unknown", "timeout"))
        for label, snapshot in {
            "no command": verification_dry_run(
                root, {**repository, "canonical_verification": {}}, **seams),
            "agent os": verification_dry_run(
                root, {**repository, "slug": "btmerr/agent-os-v1"}, **seams),
            "no containment": verification_dry_run(
                root, repository, **{**seams, "containment": ("unavailable", False)}),
            "dirty": verification_dry_run(root, repository, **{
                **seams, "run": lambda argv, **kw: subprocess.CompletedProcess(
                    argv, 0, " M README.md\n", "")}),
        }.items():
            self.assertEqual(snapshot["verdict"], "unknown", label)
            self.assertIsNotNone(snapshot["reason"], label)
            self.assertIn("UNKNOWN (", dry_run_context(snapshot))
        self.assertEqual(dry_run_event(passed, engine="stub", repo_root="/r")[
            "verdict"], "pass")
        self.assertNotIn("tail", dry_run_event(failed, engine="stub", repo_root="/r"))

    def test_start_records_the_dry_run_and_tells_the_planner(self):
        planner, transport = self.planner([proposal()])
        red = {"schema": "planning-verification-dry-run.v1",
               "argv": ["python3", "-m", "unittest"], "base_commit": "abc",
               "verdict": "fail", "reason": None, "exit_code": 1,
               "elapsed_seconds": 2.0, "tail": "FAIL: test_it"}
        with mock.patch("agentos.oracle.planner.verification_dry_run",
                        return_value=red):
            result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertIn("Verification dry-run", transport.prompts[0])
        self.assertIn("FAIL (exit 1)", transport.prompts[0])
        conversation = self.graph.require(result["conversation_id"])
        self.assertEqual(conversation.payload["planning_verification_dry_run"],
                         red)
        self.assertEqual(result["mission"]["planning_verification_dry_run"], red)
        [event] = [node for node in self.graph.nodes_of_type("Event")
                   if node.payload.get("kind") == "oracle.verification_dry_run"]
        self.assertEqual((event.payload["verdict"], event.payload["engine"]),
                         ("fail", "stub"))
        self.assertNotIn("tail", event.payload)

    @staticmethod
    def check():
        draft = proposal()
        draft["kind"] = "check"
        return draft

    def test_check_returns_publication_findings_without_publishing(self):
        # The planner observes the resolved root (/tmp is /private/tmp on macOS).
        root = Path(self.digest_fixture_repo()).resolve()
        git(root, "remote", "add", "origin",
            "https://github.com/btmerr/agent-os-v1.git")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        draft = self.check()
        draft["mission"]["verification_commands"] = [
            ["python3", "-m", "unittest", "tests.test_sandbox"]]
        # Model-authored repository identity must never control a check.
        draft["mission"]["repository"] = {"root": "/untrusted"}
        planner, transport = self.planner([
            draft, {"kind": "message", "text": QUESTIONS, "mission": None}])
        run_turn = transport.run_turn
        verdicts = []
        evaluate = planner._readiness_verdict

        def readiness(mission, parsed):
            self.assertEqual(mission["repository"]["root"], root.as_posix())
            verdict = evaluate(mission, parsed)
            verdicts.append(verdict)
            return verdict

        def inspect_before_continuing(**kwargs):
            if transport.calls:
                for node_type in ("Mission", "Decision", "Conversation"):
                    self.assertEqual(list(self.graph.nodes_of_type(node_type)), [])
                self.assertEqual(len(writes.call_args_list), 1)
                args = writes.call_args.args
                self.assertEqual((args[0], args[1]["kind"]),
                                 ("Event", "oracle.check"))
            else:
                writes.reset_mock()
            return run_turn(**kwargs)

        # Transport schema-health bookkeeping is separate from the draft check.
        # The Mac-pinned finding exists only off a Mac: plan as the Linux core.
        with mock.patch.object(planner_mod, "record_planning_schema_event"), \
                mock.patch("sys.platform", "linux"), \
                mock.patch.object(self.graph, "put_node",
                                  wraps=self.graph.put_node) as writes, \
                mock.patch.object(planner, "_readiness_verdict",
                                  side_effect=readiness):
            transport.run_turn = inspect_before_continuing
            result = self.start(planner, planning_job_id="check-job")

        self.assertEqual(result["state"], "PLANNING")
        self.assertEqual([call.get("thread_id") for call in transport.calls],
                         [None, "thread-1"])
        event, = self.graph.iter_events_matching(kind="oracle.check")
        self.assertEqual(event.payload["planning_job_id"], "check-job")
        expected = [{key: finding.get(key) for key in
                     ("id", "status", "severity", "remedy")}
                    for finding in verdicts[0]["checks"]]
        self.assertEqual(event.payload["result"], {"checks": expected})
        findings = json.JSONDecoder().raw_decode(
            transport.prompts[1].split("result:\n", 1)[1])[0]
        self.assertEqual(findings, {"checks": expected})
        mac = next(row for row in findings["checks"]
                   if row["id"] == "mac_pinned_verification")
        self.assertEqual((mac["status"], mac["severity"]),
                         ("blocked", "blocking"))
        self.assertIn("run only the test classes the change adds or edits",
                      mac["remedy"])
        self.assertIn("pre-landing host proof on a Mac", mac["remedy"])
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        self.assertEqual(turns[-1]["prompt_ref"]["template"]["id"],
                         "oracle.check_result")
        self.assertEqual([turn["kind"] for turn in turns
                          if turn["role"] == "oracle"], ["check", "message"])

    def test_a_first_plan_checks_its_draft_on_a_graph_that_refuses_unknown_ids(self):
        # The native graph raises graph.node_missing for an unknown anchor;
        # the check's stand-in Conversation has no id yet (2026-11-03).
        planner, transport = self.planner([
            self.check(), {"kind": "message", "text": QUESTIONS, "mission": None}])
        neighbors = self.graph.neighbors

        def native_neighbors(node_id, *args, **kwargs):
            if self.graph.get(node_id) is None:
                raise GraphError("graph.node_missing", node_id)
            return neighbors(node_id, *args, **kwargs)
        with mock.patch.object(planner_mod, "record_planning_schema_event"), \
                mock.patch.object(self.graph, "neighbors", side_effect=native_neighbors):
            result = self.start(planner, planning_job_id="first-check")
        self.assertEqual(result["state"], "PLANNING")
        event, = self.graph.iter_events_matching(kind="oracle.check")
        self.assertEqual(event.payload["planning_job_id"], "first-check")

    def test_check_budget_refuses_third_and_survives_job_continuation(self):
        question = {"kind": "message", "text": QUESTIONS, "mission": None}
        planner, transport = self.planner([
            self.check(), self.check(), self.check(), question,
            self.check(), question, self.check(), question])
        with mock.patch.object(planner, "_readiness_verdict",
                               wraps=planner._readiness_verdict) as evaluate, \
                mock.patch.object(planner, "_validated_mission",
                                  wraps=planner._validated_mission) as validate:
            first = self.start(planner, planning_job_id="budget-job")
            self.assertEqual(evaluate.call_count, 2)
            self.assertEqual(validate.call_count, 2)
            self.assertIn("check budget used, publish or ask", transport.prompts[3])
            self.assertEqual(len(list(self.graph.iter_events_matching(
                kind="oracle.check"))), 2)
            # A resumed effort must recover its count from durable Events.
            # reply() intentionally returns a completed job without spending
            # another turn, so exercise its underlying effort loop here.
            planner._look_then_decide(
                transport, prompt="Continue planning", template=planner_mod.REPLY_TEMPLATE,
                planning_root=Path(self.digest_fixture_repo()), engine="stub",
                check_conversation=self.graph.require(first["conversation_id"]),
                planning_job_id="budget-job", thread_id="thread-1")
            self.assertEqual(evaluate.call_count, 2)
            self.assertEqual(validate.call_count, 2)
            self.assertIn("check budget used, publish or ask", transport.prompts[5])
            planner.reply(conversation_id=first["conversation_id"],
                          user_message=ANSWER, planning_job_id="another-job")
            self.assertEqual(evaluate.call_count, 3)
        events = list(self.graph.iter_events_matching(kind="oracle.check"))
        self.assertCountEqual([row.payload["planning_job_id"] for row in events],
                              ["budget-job", "budget-job", "another-job"])

    def test_check_returns_incomplete_proposal_problems(self):
        draft = self.check()
        del draft["mission"]["writable_paths"]
        planner, transport = self.planner([
            draft, {"kind": "message", "text": QUESTIONS, "mission": None}])
        with mock.patch.object(planner, "_readiness_verdict") as evaluate:
            self.start(planner, planning_job_id="incomplete-job")
        evaluate.assert_not_called()
        event, = self.graph.iter_events_matching(kind="oracle.check")
        self.assertTrue(event.payload["result"]["problems"])
        self.assertIn(json.dumps(event.payload["result"]), transport.prompts[1])
        self.assertEqual(list(self.graph.nodes_of_type("Mission")), [])
        self.assertEqual(list(self.graph.nodes_of_type("Decision")), [])

    def test_check_and_sense_have_separate_budgets(self):
        planner, transport = self.planner([
            self.check(), *[self.sense("list_dir", path=".")] * 4,
            self.check(), proposal()])
        self.assertEqual(self.start(planner)["state"], "SPEC_READY")
        self.assertIn("Observation 4 of 4", transport.prompts[5])
        self.assertNotIn("check budget used", transport.prompts[6])
        self.assertEqual(len(list(self.graph.iter_events_matching(
            kind="oracle.check"))), 2)

    def test_preamble_describes_when_to_check_a_draft(self):
        planner, transport = self.planner([proposal()])
        self.start(planner)
        prompt = transport.prompts[0]
        self.assertIn('kind="check"', prompt)
        self.assertIn("Check a draft before proposing whenever it names "
                      "verification commands, host proofs or more than 3 "
                      "writable paths", prompt)
        self.assertIn("at most 2 checks per planning job", prompt)

    @staticmethod
    def sense(name, **args):
        request = {"sense": name, "path": None, "pattern": None,
                   "commit": None, "limit": None, "max_lines": None, **args}
        return {"kind": "sense", "text": "", "mission": None, "sense": request}

    def test_sense_turns_look_at_the_repository_then_decide(self):
        # read_file, not grep: the gate's Linux shards carry no rg binary,
        # and a refused look there is a host fact, not the loop's behavior.
        planner, transport = self.planner([
            self.sense("list_dir", path="."),
            self.sense("read_file", path="docs/COST_MODEL.md"),
            proposal(),
        ])
        result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(len(transport.prompts), 3)
        self.assertTrue(transport.prompts[1].startswith(
            "Observation 1 of 4 (list_dir"), transport.prompts[1][:80])
        self.assertIn("agentos/", transport.prompts[1])
        self.assertIn("3 looks left", transport.prompts[1])
        self.assertIn("Observation 2 of 4 (read_file", transport.prompts[2])
        self.assertEqual([call.get("thread_id") for call in transport.calls],
                         [None, "thread-1", "thread-1"], "one session")
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        self.assertEqual([turn.get("kind") for turn in turns if
                          turn["role"] == "oracle"],
                         ["sense", "sense", "proposal"])
        events = sorted((node for node in self.graph.nodes_of_type("Event")
                         if node.payload.get("kind") == "oracle.sense"),
                        key=lambda node: node.id)
        self.assertEqual([(e.payload["sense"], e.payload["refused"])
                          for e in events],
                         [("list_dir", None), ("read_file", None)])
        self.assertEqual(events[0].payload["args"], {"path": "."})
        self.assertNotIn("output", events[0].payload,
                         "events carry metadata, not file contents")

    def test_a_session_lost_between_looks_continues_in_a_fresh_one(self):
        # 2026-10-31: a Fly worker lost the session between a look and its
        # observation, and the Idea lost a planning attempt.
        lost = OracleError("oracle.turn_failed",
                           "{'exit': 1, 'stderr': 'No conversation found with session ID: abc'}")
        planner, transport = self.planner([
            self.sense("list_dir", path="."), lost, proposal()])
        result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual([call.get("thread_id") for call in transport.calls],
                         [None, "thread-1", None])
        replayed = transport.prompts[2]
        self.assertIn("original session is not available", replayed)
        self.assertIn(transport.prompts[0][:200], replayed)
        self.assertTrue(replayed.endswith(transport.prompts[1]), "the lost prompt is resent")
        # Any other failure between looks still ends the effort.
        planner, transport = self.planner([
            self.sense("list_dir", path="."),
            OracleError("oracle.turn_failed", "{'exit': 1, 'stderr': 'boom'}")])
        with self.assertRaises(OracleError):
            self.start(planner)
        self.assertEqual(len(transport.calls), 2)

    def test_a_replayed_long_prompt_keeps_the_idea_at_its_end(self):
        # 2026-11-08: replay cut the first prompt at 40,000 characters, and the
        # idea, which the planning prompt puts last, never reached the session.
        prompt = "repository digest " * 4000 + "\nBrian's rough idea:\nRun the corpus check."
        hops = [(None, SimpleNamespace(message="look"), prompt, None)]
        replay = planner_mod._hops_replay(hops)
        self.assertIn("Brian's rough idea:\nRun the corpus check.", replay)
        self.assertIn("characters omitted", replay)
        self.assertLess(len(replay), len(prompt))
        self.assertTrue(replay.startswith("Earlier turns of this planning conversation"))

    def test_sense_refusals_and_the_budget_are_bounded(self):
        planner, transport = self.planner([
            self.sense("read_file", path="../../etc/passwd"),
            self.sense("mission_detail"),
            proposal(),
        ])
        result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertIn("refused: sense.", transport.prompts[1])
        self.assertIn("refused: sense.unknown", transport.prompts[2])
        planner, transport = self.planner(
            [self.sense("list_dir", path=".")] * 6 + [proposal()])
        with self.assertRaisesRegex(OracleError, "oracle.sense_budget_exhausted"):
            self.start(planner)
        self.assertEqual(len(transport.prompts), 6, "four looks, one demand to decide, then stop")
        self.assertIn("used all 4 looks", transport.prompts[5])
        # A planner that decides when told to keeps its plan.
        planner, transport = self.planner(
            [self.sense("list_dir", path=".")] * 5 + [proposal()])
        self.assertEqual(self.start(planner)["state"], "SPEC_READY")
        self.assertEqual(len(transport.prompts), 6)

    def test_first_question_without_looking_gets_one_correction(self):
        again = "1. Which name?"
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            self.sense("list_dir", path="."),
            proposal(),
        ])
        transport.engine_id = "codex"
        result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(transport.prompts[1], _LOOK_BEFORE_ASKING_PROMPT)
        self.assertIn("Observation 1 of 4", transport.prompts[2])
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            {"kind": "message", "text": again, "mission": None},
        ])
        transport.engine_id = "codex"
        result = self.start(planner)
        self.assertEqual(result["state"], "PLANNING")
        self.assertEqual(self.graph.require(result["conversation_id"]).payload[
            "planning_interview"], {"question_batch": again, "owner_answer": None},
            "the corrected batch stands")
        planner, transport = self.planner([
            self.sense("list_dir", path="."),
            {"kind": "message", "text": QUESTIONS, "mission": None},
        ])
        transport.engine_id = "codex"
        self.assertEqual(self.start(planner)["state"], "PLANNING")
        self.assertEqual(len(transport.prompts), 2,
                         "a question after looking needs no correction")
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None}])
        self.assertEqual(self.start(planner)["state"], "PLANNING")
        self.assertEqual(len(transport.prompts), 1,
                         "engines outside the rollout list are not corrected")

    def test_reply_may_look_before_answering(self):
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            self.sense("git_log", limit=3),
            proposal(),
        ])
        first = self.start(planner)
        result = planner.reply(conversation_id=first["conversation_id"],
                               user_message=ANSWER)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertIn("Observation 1 of 4 (git_log", transport.prompts[2])
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        self.assertEqual([turn.get("kind") for turn in turns
                          if turn["role"] == "oracle"],
                         ["message", "sense", "proposal"])

    def test_repeated_question_opens_a_second_round_no_corrective_retry(self):
        again = "1. Which name?"
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            {"kind": "message", "text": again, "mission": None},
            proposal(),
        ])
        first = self.start(planner)
        second = planner.reply(conversation_id=first["conversation_id"],
                               user_message=ANSWER)
        self.assertEqual(second["state"], "PLANNING")
        self.assertEqual(second["message"], again)
        self.assertEqual(len(transport.prompts), 2, "no corrective turn")
        head = self.graph.require(second["conversation_id"])
        self.assertEqual(head.payload["planning_interview"], {
            "question_batch": again, "owner_answer": None, "round": 2,
            "earlier": [{"question_batch": QUESTIONS,
                         "owner_answer": ANSWER}]})
        self.assertNotEqual(head.id, first["conversation_id"])
        result = planner.reply(conversation_id=head.id,
                               user_message="Call it admin-report.")
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertEqual(result["mission"]["planning_interview"], {
            "question_batch": again, "owner_answer": "Call it admin-report.",
            "round": 2, "earlier": [{"question_batch": QUESTIONS,
                                     "owner_answer": ANSWER}]})
        self.assertIn("owner response 2", transport.prompts[2])
        self.assertIn("Recorded question batch:\n" + again,
                      transport.prompts[2])
        turns = self.graph.require(result["conversation_id"]).payload["turns"]
        self.assertEqual([turn["text"] for turn in turns],
                         ["Add a command", QUESTIONS, ANSWER, again,
                          "Call it admin-report.", "Ready to execute."])

    def test_repeated_question_must_still_be_a_valid_batch(self):
        planner, transport = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            {"kind": "message", "text": "Thinking about names...",
             "mission": None},
        ])
        first = self.start(planner)
        with self.assertRaisesRegex(OracleError, "oracle.interview_invalid"):
            planner.reply(conversation_id=first["conversation_id"],
                          user_message=ANSWER)

    def test_durable_new_idea_then_single_reply_job(self):
        planner, _ = self.planner([
            {"kind": "message", "text": QUESTIONS, "mission": None},
            proposal(),
        ])

        jobs = self.planning_jobs(planner)

        def wait(job_id):
            for _ in range(200):
                record = jobs.get(job_id)
                if record["status"] in ("done", "error"):
                    return record
                time.sleep(.01)
            self.fail("planning job did not finish")

        first_job = jobs.submit(kind="new_idea", request={
            "idea_text": "Add a command",
            "repo_root": self.digest_fixture_repo(),
            "engine": "stub"})
        first = wait(first_job)
        self.assertEqual(first["result"]["state"], "PLANNING")
        reply_job = jobs.submit(kind="reply", request={
            "conversation_id": first["result"]["conversation_id"],
            "message": ANSWER})
        replied = wait(reply_job)
        self.assertEqual(replied["status"], "done")
        self.assertEqual(replied["result"]["state"], "SPEC_READY")

    def _owner_spec(self, **overrides):
        # The owner-spec body is the proposal contract minus Oracle-only
        # judgment fields; derive it from the same fixture so the two
        # shapes cannot drift apart.
        body = proposal()["mission"]
        spec = {key: body[key] for key in (
            "goal", "outcome", "why", "included_scope", "excluded_scope",
            "writable_paths", "verification_commands", "network", "limits",
            "success_criteria")}
        spec.update(overrides)
        return spec

    def _home_repo(self) -> str:
        root = Path(self.digest_fixture_repo())
        git(root, "remote", "add", "origin",
            "https://github.com/btmerr/agent-os-v1.git")
        git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
        return root.as_posix()

    def _reply_through_readiness_correction(self, owner_settings, mutate=None):
        """Owner spec, then a readiness-blocked reply with one correction turn.

        spec_gate's verdicts are scripted (ready at import, blocked on the
        first reply proposal, ready after correction) so the correction loop
        itself — not the gate's heuristics — is what the test exercises.
        """
        ready = {"ready": True, "checks": []}
        blocked = {
            "ready": False, "corrective_reply": "Map the missing proof.",
            "checks": [{"id": "criteria_test_coverage", "status": "fail",
                        "severity": "blocking",
                        "remedy": "Map each criterion to a command."}],
        }
        first, corrected = proposal(), proposal()
        if mutate is not None:
            mutate(corrected)
        importer = Planner(self.graph, {}, {"codex", "claude"})
        replier = Planner(
            self.graph, {"codex": ScriptedTransport([first, corrected])},
            {"codex", "claude"})
        verdicts = [dict(ready), dict(blocked), dict(ready)]
        with mock.patch.object(
                planner_mod.spec_gate, "evaluate",
                side_effect=verdicts), mock.patch.object(
                planner_mod.spec_gate, "close_planning_requirements",
                side_effect=lambda payload, **kwargs: (dict(payload), [])):
            view = importer.import_spec(
                spec=self._owner_spec(**owner_settings),
                repo_root=self._home_repo(), execution_engine="codex")
            self.assertEqual(view["state"], "SPEC_READY")
            result = replier.reply(
                conversation_id=view["conversation_id"],
                user_message="Replan the same work.")
        return view, result

    def test_readiness_correction_preserves_retained_owner_settings(self):
        view, result = self._reply_through_readiness_correction({
            "execution_effort": "high",
            "execution_host": "studio",
            "delivery": {"title": "Add admin command",
                         "integrate_upstream": False},
        })
        self.assertEqual(result["state"], "SPEC_READY")
        mission = result["mission"]
        self.assertEqual(mission["execution_effort"], "high")
        self.assertEqual(mission["routing_decision"]["selected"]
                         ["execution_effort"], "high")
        self.assertEqual(mission["routing_decision"]["reasons"]
                         ["execution_effort"], "owner-directive")
        self.assertEqual(mission["execution_host"], "studio")
        self.assertIs(mission["delivery"]["integrate_upstream"], False)
        self.assertEqual(result["mission_digest"], mission_digest(mission))
        self.assertEqual(validate_mission_payload(mission), [])
        corrections = [node for node in self.graph.nodes_of_type("Event")
                       if node.payload.get("kind")
                       == "oracle.readiness_correction"]
        self.assertEqual(len(corrections), 1)
        self.assertTrue(corrections[0].payload["accepted"])
        # The original owner-spec proposal kept the same settings.
        original = self.graph.require(view["mission_id"]).payload
        self.assertEqual(original["execution_effort"], "high")
        self.assertEqual(original["execution_host"], "studio")

    def test_readiness_correction_rejects_proof_phase_promotion(self):
        def promote(corrected):
            criterion = corrected["mission"]["success_criteria"][0]
            corrected["mission"]["criterion_obligations"] = [{
                "criterion": criterion, "required_proof_type": "live",
                "probe": None}]
        with self.assertRaises(OracleError) as caught:
            self._reply_through_readiness_correction({}, mutate=promote)
        self.assertEqual(caught.exception.code, "oracle.spec_readiness_blocked")
        self.assertTrue(caught.exception.detail["correction_findings"])
        corrections = [node for node in self.graph.nodes_of_type("Event")
                       if node.payload.get("kind")
                       == "oracle.readiness_correction"]
        self.assertEqual(len(corrections), 1)
        self.assertFalse(corrections[0].payload["accepted"])

    def test_readiness_amendment_rules(self):
        from agentos.planning_consistency import correction_findings
        before = {
            "delivery": {"endpoint": "merged"},
            "excluded_scope": ["no network", "no schema changes"],
            "writable_paths": ["agentos/oracle/planner.py"],
            "criterion_obligations": [{"criterion": "works", "required_proof_type": "command", "probe": None}],
            "success_criteria": ["works"],
        }
        self.assertEqual(correction_findings(before, before, {}), [])
        # A correction preserves the requested finish line and restrictions.
        for endpoint in ("pull_request", "live"):
            changed = json.loads(json.dumps(before))
            changed["delivery"]["endpoint"] = endpoint
            self.assertTrue(correction_findings(before, changed, {}))
        for exclusions in (["no network"], [*before["excluded_scope"], "no retries"]):
            changed = json.loads(json.dumps(before))
            changed["excluded_scope"] = exclusions
            self.assertTrue(correction_findings(before, changed, {}))
        changed = json.loads(json.dumps(before))
        changed["criterion_obligations"][0]["required_proof_type"] = "device"
        self.assertTrue(correction_findings(before, changed, {}))
        changed = json.loads(json.dumps(before))
        changed["writable_paths"].append("tests/test_new_lane.py")
        model_claim = {"planning_readiness_repairs": [{"added_writable_path": "tests/test_new_lane.py"}]}
        self.assertTrue(correction_findings(before, changed, model_claim),
                        "model-authored repair metadata cannot authorize scope growth")

    def test_advance_rejects_gated_proposal_missing_a_frame(self):
        gated = proposal()
        gated["mission"]["product_gate"] = {"frame": None}
        planner, _ = self.planner([gated])
        missions_before = len(self.graph.nodes_of_type("Mission"))
        decisions_before = len(self.graph.nodes_of_type("Decision"))
        with self.assertRaises(OracleError) as raised:
            self.start(planner)
        self.assertEqual(raised.exception.code, "oracle.product_gate_blocked")
        self.assertIn("invalid:frame", raised.exception.detail)
        self.assertIn("missing:owner_authority", raised.exception.detail)
        # No Mission and, per the outcome, no approval Decision are ever
        # created for a proposal the gate blocks.
        self.assertEqual(len(self.graph.nodes_of_type("Mission")), missions_before)
        self.assertEqual(len(self.graph.nodes_of_type("Decision")), decisions_before)

    def test_advance_allows_fast_lane_and_frame_complete_gated_proposals(self):
        evidence = self.graph.put_node(
            "Evidence", {"passed": False}, {"creator": "test"})
        fast_laned = proposal()
        fast_laned["mission"]["product_gate"] = {
            "fast_lane": {"kind": "known_defect", "evidence_id": evidence.id},
        }
        planner, _ = self.planner([fast_laned])
        result = self.start(planner)
        self.assertEqual(result["state"], "SPEC_READY")
        self.assertIn("product_gate", result["mission"])

        owner_authority = self.graph.put_node(
            "Decision", {"options": ["approve", "revise", "discard"]},
            {"creator": "test"})
        approval = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "owner"})
        self.graph.put_edge(approval.id, owner_authority.id, "answers")
        gated_but_complete = proposal("Add a second admin command")
        gated_but_complete["mission"]["product_gate"] = {
            "frame": {
                "settled_by_owner": [
                    {"statement": "Owner confirmed the bounded scope."}],
                "open_decisions": [],
                "evidence": [
                    {"label": "Observed",
                     "statement": "Support tickets cite the missing command."}],
                "owner_authority_decision_id": owner_authority.id,
            },
        }
        planner2, _ = self.planner([gated_but_complete])
        result2 = self.start(planner2)
        self.assertEqual(result2["state"], "SPEC_READY")
        decision = self.graph.require(result2["decision_id"])
        self.assertEqual(decision.payload["mission_digest"],
                         result2["mission_digest"])


_VALID_FRAME = {
    "settled_by_owner": [{"statement": "Owner confirmed the bounded scope."}],
    "open_decisions": [{"statement": "Whether to extend this to iPad later."}],
    "evidence": [{"label": "Observed",
                  "statement": "Support tickets cite the missing command."}],
}


class ProductGateTest(NativeGraphCase):
    """Deterministic, hermetic scenario table for agentos/product_gate.py."""


    def _failing_evidence(self):
        return self.graph.put_node(
            "Evidence", {"passed": False}, {"creator": "test"}).id

    def _passing_evidence(self):
        return self.graph.put_node(
            "Evidence", {"passed": True}, {"creator": "test"}).id

    def _approved_decision(self):
        decision = self.graph.put_node(
            "Decision", {"options": ["approve", "revise", "discard"]},
            {"creator": "test"})
        answer = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "owner"})
        self.graph.put_edge(answer.id, decision.id, "answers")
        return decision.id

    def _unanswered_decision(self):
        return self.graph.put_node(
            "Decision", {"options": ["approve", "revise", "discard"]},
            {"creator": "test"}).id

    def test_scenarios(self):
        scenarios = (
            {
                "name": "known_defect_fast_lane",
                "build": lambda: {"product_gate": {"fast_lane": {
                    "kind": "known_defect",
                    "evidence_id": self._failing_evidence()}}},
                "lane": product_gate.FAST_LANE,
                "reason": product_gate.KNOWN_DEFECT,
                "blocked": False,
                "problems": (),
            },
            {
                "name": "known_defect_needs_a_real_failure_not_a_free_text_claim",
                "build": lambda: {"product_gate": {"fast_lane": {
                    "kind": "known_defect",
                    "evidence_id": self._passing_evidence()}}},
                "lane": product_gate.GATED,
                "reason": product_gate.CONSEQUENTIAL,
                "blocked": True,
                "problems": ("invalid:frame", "missing:owner_authority"),
            },
            {
                "name": "accepted_parity_fast_lane_with_valid_precedent",
                "build": lambda: {"product_gate": {"fast_lane": {
                    "kind": "accepted_parity",
                    "precedent_decision_id": self._approved_decision()}}},
                "lane": product_gate.FAST_LANE,
                "reason": product_gate.ACCEPTED_PARITY,
                "blocked": False,
                "problems": (),
            },
            {
                "name": "accepted_parity_fast_lane_without_a_valid_precedent",
                "build": lambda: {"product_gate": {"fast_lane": {
                    "kind": "accepted_parity",
                    "precedent_decision_id": self._unanswered_decision()}}},
                "lane": product_gate.GATED,
                "reason": product_gate.CONSEQUENTIAL,
                "blocked": True,
                "problems": ("invalid:frame", "missing:owner_authority"),
            },
            {
                "name": "consequential_with_a_complete_valid_frame_passes",
                "build": lambda: {"product_gate": {"frame": {
                    **_VALID_FRAME,
                    "owner_authority_decision_id": self._approved_decision()}}},
                "lane": product_gate.GATED,
                "reason": product_gate.CONSEQUENTIAL,
                "blocked": False,
                "problems": (),
            },
            {
                "name": "consequential_missing_evidence_labels_is_blocked",
                "build": lambda: {"product_gate": {"frame": {
                    **_VALID_FRAME,
                    "evidence": [{"statement": "No label at all."}],
                    "owner_authority_decision_id": self._approved_decision()}}},
                "lane": product_gate.GATED,
                "reason": product_gate.CONSEQUENTIAL,
                "blocked": True,
                "problems": ("invalid:evidence",),
            },
            {
                "name": "consequential_missing_owner_authority_is_blocked",
                "build": lambda: {"product_gate": {"frame": _VALID_FRAME}},
                "lane": product_gate.GATED,
                "reason": product_gate.CONSEQUENTIAL,
                "blocked": True,
                "problems": ("missing:owner_authority",),
            },
            {
                "name": "unclassifiable_input_fails_closed_to_gated",
                "build": lambda: {},
                "lane": product_gate.GATED,
                "reason": product_gate.UNCLASSIFIABLE,
                "blocked": True,
                "problems": ("invalid:product_gate",),
            },
        )
        for scenario in scenarios:
            with self.subTest(scenario["name"]):
                payload = scenario["build"]()
                result = product_gate.evaluate(payload, graph=self.graph)
                self.assertEqual(result.lane, scenario["lane"])
                self.assertEqual(result.reason, scenario["reason"])
                self.assertEqual(result.blocked, scenario["blocked"])
                for problem in scenario["problems"]:
                    self.assertIn(problem, result.problems)

    def test_non_mapping_and_missing_graph_also_fail_closed(self):
        self.assertTrue(product_gate.evaluate(None).blocked)
        self.assertTrue(product_gate.evaluate("not a payload").blocked)
        precedent = self._approved_decision()
        # No graph supplied: a claimed precedent cannot be verified, so the
        # mechanical fast lane never fires on trust alone.
        result = product_gate.evaluate({"product_gate": {"fast_lane": {
            "kind": "accepted_parity", "precedent_decision_id": precedent}}})
        self.assertEqual(result.lane, product_gate.GATED)
        self.assertTrue(result.blocked)

    def test_projection_counts_only_engaged_nodes_without_inventing_values(self):
        evidence = self._failing_evidence()
        engaged_fast = self.graph.put_node(
            "Mission", {"goal": "fix it", "product_gate": {"fast_lane": {
                "kind": "known_defect", "evidence_id": evidence}}},
            {"creator": "test"})
        owner_authority = self._approved_decision()
        engaged_gated_pass = self.graph.put_node(
            "Idea", {"text": "extend feature", "product_gate": {"frame": {
                **_VALID_FRAME,
                "owner_authority_decision_id": owner_authority}}},
            {"creator": "test"})
        engaged_gated_blocked = self.graph.put_node(
            "Mission", {"goal": "new feature",
                        "product_gate": {"frame": _VALID_FRAME}},
            {"creator": "test"})
        self.graph.put_node(
            "Idea", {"text": "unrelated idea, never engages the gate"},
            {"creator": "test"})

        projection = product_gate.project_gate_outcomes(self.graph)

        self.assertEqual(projection["examined"], 3)
        self.assertEqual(projection["fast_laned"], 1)
        self.assertEqual(
            projection["fast_lane_by_reason"][product_gate.KNOWN_DEFECT], 1)
        self.assertEqual(
            projection["fast_lane_by_reason"][product_gate.ACCEPTED_PARITY], 0)
        self.assertEqual(projection["gated"], 2)
        self.assertEqual(projection["gated_passed"], 1)
        self.assertEqual(projection["gated_blocked"], 1)
        self.assertEqual(projection["missing_owner_authority"], 1)
        self.assertEqual(projection["missing_evidence_labels"], 0)
        self.assertTrue(engaged_fast.id and engaged_gated_pass.id
                        and engaged_gated_blocked.id)


class HostSeatbeltSeparationTest(unittest.TestCase):
    """Socket-free proof that the two real-Seatbelt dry-run cases moved to
    the host-only module: absent from portable collection, collected
    exactly once from the host module, registered exactly once in the
    canonical lane that carries test_planning_interview, excluded from the
    hermetic allowlist, and retained in verification_dry_run's
    affected-module coverage. Loading the host suite here only collects;
    it must not execute the Seatbelt cases."""

    HOST_MODULE = "test_planning_interview_host"
    PORTABLE_MODULE = "test_planning_interview"
    SEATBELT_CASES = (
        "test_dry_run_really_runs_under_seatbelt_on_this_host",
        "test_dry_run_supports_make_without_allowing_candidate_writes_or_network",
    )
    ROOT = Path(__file__).resolve().parents[1]

    @staticmethod
    def _collected_method_names(module):
        names = []

        def walk(suite):
            for item in suite:
                if isinstance(item, unittest.TestSuite):
                    walk(item)
                else:
                    names.append(item._testMethodName)

        walk(unittest.TestLoader().loadTestsFromModule(module))
        return names

    def test_seatbelt_cases_are_absent_from_portable_collection(self):
        portable = importlib.import_module(f"tests.{self.PORTABLE_MODULE}")
        names = self._collected_method_names(portable)
        for case in self.SEATBELT_CASES:
            self.assertNotIn(case, names)

    def test_seatbelt_cases_are_collected_exactly_once_from_the_host_module(self):
        host = importlib.import_module(f"tests.{self.HOST_MODULE}")
        names = self._collected_method_names(host)
        for case in self.SEATBELT_CASES:
            self.assertEqual(names.count(case), 1, case)

    def test_host_module_is_registered_once_in_the_portable_module_lane(self):
        manifest = json.loads(
            (self.ROOT / "tests" / "gate_manifest.json").read_text())
        lanes = manifest["canonical_lanes"]
        self.assertEqual(
            sum(lane.count(self.HOST_MODULE) for lane in lanes), 1)
        [lane] = [lane for lane in lanes if self.HOST_MODULE in lane]
        self.assertIn(self.PORTABLE_MODULE, lane)

    def test_host_module_is_excluded_from_the_hermetic_allowlist(self):
        manifest = json.loads(
            (self.ROOT / "tests" / "gate_manifest.json").read_text())
        self.assertNotIn(self.HOST_MODULE, manifest["hermetic_modules"])

    def test_host_module_retains_affected_module_coverage(self):
        mapping = json.loads(
            (self.ROOT / "agentos" / "architecture_modules.json").read_text())
        [entry] = [row for row in mapping["modules"]
                   if row.get("path") == "agentos/oracle/verification_dry_run.py"]
        self.assertIn(self.HOST_MODULE, entry["focused_test_modules"])
        self.assertIn(self.PORTABLE_MODULE, entry["focused_test_modules"])


if __name__ == "__main__":
    unittest.main()
