"""Replay observed closure contradictions on disposable repository fixtures."""

from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from agentos import planning_consistency, proof_stages, spec_gate
from agentos.verification_preflight import preflight_verification
from tests.support import copy_repository_fixture, git, write_slopcheck_baselines_fixture
from tests.factories import NativeGraphCase, ScriptedOracleTransport
from tests import test_submit_spec as submit_spec_fixture
from tests.test_submit_spec import _spec
from tests.test_planning_interview import proposal
from agentos.mission import mission_digest
from agentos.oracle.planner import Planner, _retained_planning_contracts, envelope_rules_context
from agentos.oracle.transport import OracleError
from agentos.errors import ServiceError
from agentos.runner.fly_gate import MACOS_PINNED_MODULES

#: These fixtures write their own tests/test_corpus.py and use it as the
#: Mac-pinned module. The real test_corpus runs on Linux since 2026-11-17.
PINNED_WITH_CORPUS = MACOS_PINNED_MODULES | {"test_corpus"}


class EnvelopeReadinessPromptTest(unittest.TestCase):
    def test_envelope_states_the_size_warning_from_live_limits(self):
        for criteria, paths in ((5, 6), (3, 4)):
            with self.subTest(criteria=criteria, paths=paths), \
                    mock.patch.object(spec_gate, "OVERSIZED_MAX_CRITERIA", criteria), \
                    mock.patch.object(spec_gate, "OVERSIZED_MAX_WORK_PATHS", paths):
                rules = envelope_rules_context("btmerr/agent-os-v1")
                self.assertIn(f"at most {criteria} success criteria", rules)
                self.assertIn(
                    'readiness warns that a spec is "oversized" when it has more than '
                    f"{criteria} behavioral success criteria, more than {paths} work paths, "
                    "or two deliverable classes.", rules)
                self.assertNotIn("readiness blocks a spec", rules)
                self.assertIn("merge about 30% of the time, against 89% for 1-2", rules)
                self.assertNotIn("the Brain will not approve them without the owner", rules)


class PlanningConsistencyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        copy_repository_fixture(self.repo)
        write_slopcheck_baselines_fixture(self.repo, "present")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.payload = {"goal": "Repair the observed behavior", "outcome": "Repair works",
            "repository": {"root": str(self.repo), "base_commit": git(self.repo, "rev-parse", "HEAD")},
            "writable_paths": ["agentos/service.py"], "included_scope": [], "excluded_scope": [],
            "limits": {"max_files": 6, "max_diff_lines": 500},
            "success_criteria": ["The existing behavior is preserved."],
            "verification_commands": [["python3", "-m", "unittest", "tests.test_feature"]]}

    def consistency(self, payload):
        result = spec_gate.evaluate(payload, mission_id="fixture", preflight_findings=[])
        return result, next(check for check in result["checks"] if check["id"] == "planning_consistency")

    def test_c02_baseline_wording_is_reported_and_no_longer_blocks(self):
        # Exact clauses from 01M3ZGE27MC7BEK73KCPS4WKG5. Until 2026-11-11 the
        # baseline wording blocked the plan and no correction could clear it.
        # Closure now adds the file and reports the clauses it overrode; the
        # plan's text is left as written.
        self.payload["writable_paths"] = ["agentos/build_product.py", "agentos/delivery_cards.py",
            "agentos/web/work-builds.js", "tests/test_work_entry.py"]
        self.payload["included_scope"] = [
            "This stage grants no baseline write access and must stay within its four listed files."]
        self.payload["excluded_scope"] = ["New tests modules, baseline edits, new dependencies, and unrelated UI redesign."]
        baseline = self.repo / spec_gate.SLOPCHECK_BASELINES
        configured = json.loads(baseline.read_text())
        hotspots = configured["ceilings"]["hotspots"]
        hotspots["agentos/build_product.py"] = hotspots["agentos/service.py"]
        baseline.write_text(json.dumps(configured))
        original = deepcopy(self.payload)
        closed, repairs = spec_gate.close_planning_requirements(self.payload)
        self.assertEqual(self.payload, original)
        self.assertIn(spec_gate.SLOPCHECK_BASELINES, closed["writable_paths"])
        self.assertEqual(closed["excluded_scope"], original["excluded_scope"])
        [repair] = [row for row in repairs if row["check"] == "slopcheck_baseline"]
        self.assertEqual(repair["overrode_exclusions"], [
            original["excluded_scope"][0], original["included_scope"][0]])
        result, check = self.consistency(closed)
        # Only the stated file count is left, and that has a deterministic repair.
        self.assertEqual({row["code"] for row in check["evidence"]["findings"]},
                         {"planning.path_count_conflict"})

    def test_an_excluded_edit_of_a_writable_path_is_a_conflict(self):
        # A writable file the plan also forbids editing is a conflict. The
        # baselines file in the same clause is not: the harness requires it.
        self.payload["writable_paths"] = ["agentos/brain_tools.py", "tests/test_brain_tools.py",
                                          spec_gate.SLOPCHECK_BASELINES]
        self.payload["included_scope"] = ["Use the canonical writable_paths list."]
        self.payload["excluded_scope"] = [
            "Do not edit agentos/brain_tools.py or tools/slopcheck_baselines.json.",
            "No edits to tests/test_brain_tools.py except the new wake test class.",
            "Do not touch agentos/server.py."]
        result, check = self.consistency(self.payload)
        self.assertFalse(result["ready"])
        conflicts = [row for row in check["evidence"]["findings"]
                     if row["code"] == "planning.scope_exclusion_conflict"]
        self.assertEqual([(row["index"], row["path"]) for row in conflicts], [(0, "agentos/brain_tools.py")],
                         "a qualified exclusion and a path that is not writable are not conflicts")

    def test_a_contradiction_is_reported_once_and_still_blocks(self):
        # 2026-11-16: 33 of 42 planning_consistency refusals repeated a
        # canonical_preflight finding word for word, so the planner answered it twice.
        self.payload["writable_paths"] = ["agentos/brain_tools.py", spec_gate.SLOPCHECK_BASELINES]
        self.payload["excluded_scope"] = ["Do not edit agentos/brain_tools.py."]
        self.payload["criterion_obligations"] = [{
            "criterion": self.payload["success_criteria"][0], "required_proof_type": "command", "required": True,
            "stage": "pre_landing", "environment": "host", "command": ["python3", "tools/release_gate.py"]}]
        preflight = spec_gate._canonical_findings(self.payload)
        result = spec_gate.evaluate(self.payload, mission_id="fixture")
        checks = {check["id"]: check for check in result["checks"]}
        owned = checks["planning_consistency"]["evidence"]["findings"]
        self.assertEqual({row["code"] for row in owned},
                         {"planning.scope_exclusion_conflict", "criterion_proof.stage_invalid"})
        self.assertTrue(all(row in preflight for row in owned), "preflight runs the same rules")
        self.assertFalse([row for row in checks["canonical_preflight"]["evidence"] if row in owned])
        self.assertEqual(checks["planning_consistency"]["severity"], "blocking")
        self.assertFalse(result["ready"])
        self.assertEqual(result["selected_correction"], "planning_consistency")

    def test_an_exclusion_limited_to_existing_or_other_edits_is_not_a_conflict(self):
        # 2026-10-30: the PX01 and fenced-job re-plans named the file they must
        # change in a limited exclusion and were refused as whole-file bans.
        from agentos.planning_consistency import authored_findings
        writable = ["corpus/research/px01.md", "tests/test_corpus.py", "tests/test_brain_planning_native.py"]
        for clause, conflict in [
                ("No edits, reordering or deletions of any existing test in tests/test_corpus.py.", False),
                ("No change to the other eight refusal cases in tests/test_brain_planning_native.py, "
                 "and no other edits to that file.", False),
                ("Do not edit tests/test_corpus.py.", True)]:
            with self.subTest(clause):
                problems = authored_findings(
                    writable_paths=writable, included_scope=[], excluded_scope=[clause],
                    success_criteria=[], criterion_obligations=None)
                self.assertEqual(any(row["code"] == "planning.scope_exclusion_conflict" for row in problems),
                                 conflict)

    def test_exclusion_conflict_names_the_path_and_the_clause(self):
        # The message is the planner's correction prompt; without the path it
        # could not tell which exclusion to drop (PX06 re-plan, 2026-10-30).
        from agentos.planning_consistency import authored_findings
        problems = authored_findings(
            writable_paths=["corpus/research/new.md", "tests/test_corpus.py"], included_scope=[],
            excluded_scope=["Keep the bar.", "Do not edit tests/test_corpus.py."],
            success_criteria=[], criterion_obligations=None)
        conflict = next(row for row in problems if row["code"] == "planning.scope_exclusion_conflict")
        self.assertIn("tests/test_corpus.py", conflict["message"])
        self.assertIn("excluded_scope[1]", conflict["message"])
        self.assertIn('"Do not edit tests/test_corpus.py."', conflict["message"])

    def test_native_recapture_is_an_operator_pre_landing_step(self):
        # PR #1248, change 1b: an executor (Fly Linux, no Simulator) advances
        # only the manifest digest; recapture is the operator's Mac step
        # before landing, proven by tests.test_ios_theme on the host.
        swift, capture = "apps/ios/Screen.swift", "docs/design/ios-proof/current/work.png"
        (self.repo / "apps/ios").mkdir(parents=True)
        (self.repo / swift).write_text("struct Screen {}\n")
        manifest = self.repo / spec_gate.PROOF_MANIFEST
        manifest.parent.mkdir(parents=True, exist_ok=True)
        manifest.write_text(json.dumps({"source_files": [swift], "captures": [
            {"file": "work.png", "source_commit": "abc", "source_files": [swift]}]}))
        closed, repairs = spec_gate.close_planning_requirements(
            {**self.payload, "writable_paths": [swift, capture]})
        self.assertNotIn(capture, closed["writable_paths"], "captures leave executor scope")
        self.assertIn(spec_gate.PROOF_MANIFEST, closed["writable_paths"])
        self.assertIn(spec_gate.NATIVE_RECAPTURE_CLAUSE, closed["included_scope"])
        # The digest step is an instruction to the executor. As a success
        # criterion a reviewer had to confirm that a command was run.
        self.assertIn(spec_gate.DIGEST_ADVANCE_CLAUSE, closed["included_scope"])
        self.assertNotIn(spec_gate.DIGEST_ADVANCE_CLAUSE, closed["success_criteria"])
        self.assertTrue(spec_gate._native_host_check_bound(closed))
        repair = next(row for row in repairs if row["check"] == "ios_proof_pins")
        self.assertEqual((repair["removed_writable_paths"], repair["operator_recaptures"]), ([capture], [capture]))
        root = str(self.repo)
        self.assertEqual(spec_gate._ios_pins(closed, root)["status"], "passed")
        self.assertEqual(spec_gate.close_planning_requirements(closed)[0], closed, "closure is idempotent")
        # Rejection paths: captures back in executor scope, or no host obligation.
        self.assertEqual(spec_gate._ios_pins({**closed, "writable_paths": closed["writable_paths"] + [capture]},
                                             root)["status"], "recapture_in_executor_scope")
        self.assertEqual(spec_gate._ios_pins({**closed, "criterion_obligations": []}, root)["status"],
                         "recapture_stage_missing")
        for scope in (capture, "docs/design/ios-proof/current", "docs/design", "docs", "docs/"):
            with self.subTest(scope=scope):
                finding = spec_gate._ios_pins(
                    {**closed, "writable_paths": closed["writable_paths"] + [scope]}, root)
                self.assertEqual(finding["status"], "recapture_in_executor_scope")
                self.assertIn(scope, finding["remedy"])
                self.assertEqual(spec_gate._ios_pins(
                    {**closed, "writable_paths": [scope]}, root)["status"],
                    "recapture_in_executor_scope", "capture-only scope also belongs to the operator")
        self.assertEqual(spec_gate._ios_pins(
            {**closed, "writable_paths": [spec_gate.PROOF_MANIFEST]}, root)["status"], "passed")
        self.assertEqual(spec_gate._ios_pins({**closed, "writable_paths": closed["writable_paths"]
            + ["docs/design/ios-proof/current-notes"]}, root)["status"], "passed")

    def test_already_closed_c02_cannot_be_called_ready(self):
        self.payload["writable_paths"] += [spec_gate.SLOPCHECK_BASELINES]
        self.payload["included_scope"] = ["Keep only one listed files. No baseline write access."]
        result, check = self.consistency(self.payload)
        self.assertFalse(result["ready"])
        # The baseline wording no longer conflicts (HARNESS_REQUIRED_PATHS); the count still does.
        self.assertEqual({row["code"] for row in check["evidence"]["findings"]},
            {"planning.path_count_conflict"})
        preflight = preflight_verification(self.payload["verification_commands"],
            writable_paths=self.payload["writable_paths"], repo_root=str(self.repo), payload=self.payload)
        self.assertIn("planning.path_count_conflict", {row["code"] for row in preflight})
        self.assertNotIn("planning.scope_exclusion_conflict", {row["code"] for row in preflight})

    def test_authorized_canonical_scope_is_stable_on_second_closure(self):
        self.payload["included_scope"] = ["Use the canonical writable_paths list. Preserve all unrelated baselines."]
        closed, _ = spec_gate.close_planning_requirements(self.payload)
        twice, _ = spec_gate.close_planning_requirements(closed)
        self.assertEqual(closed, twice)
        _, check = self.consistency(closed)
        self.assertEqual(check["status"], "passed")
        self.assertEqual(check["evidence"]["canonical"]["writable_path_count"], len(closed["writable_paths"]))

    def test_portable_coverage_does_not_demand_contained_host_proof(self):
        host = "tests.test_planning_interview_host"
        self.payload["writable_paths"] += ["tests/test_planning_interview_host.py", "tests/test_feature.py"]
        self.payload["verification_commands"] = [["git", "diff", "--check"]]
        closed, _ = spec_gate.close_planning_requirements(self.payload)
        commands = closed["verification_commands"]
        self.assertTrue(any(spec_gate._command_exercises(command, "tests.test_feature") for command in commands))
        self.assertFalse(any(spec_gate._command_exercises(command, host) for command in commands))
        self.assertNotIn(planning_consistency.LEGACY_CONTAINED_CLAUSE, closed["success_criteria"])
        obligation = next(row for row in closed["criterion_obligations"] if host in row["command"])
        self.assertEqual((obligation["stage"], obligation["environment"], obligation["required"]),
                         ("pre_landing", "host", True))
        self.assertIn(obligation["criterion"], closed["success_criteria"])
        twice, _ = spec_gate.close_planning_requirements(closed)
        self.assertEqual(closed, twice)

    def test_exact_kimi_universal_clause_and_unstaged_external_pass_are_blocked(self):
        # Exact defect from successor 01M3ZG4CEAJMWQAFXZM1C69NVM.
        external = ("The master's external proof on the exact successor head passes all 13 tests across "
                    "tests.test_mission_contract and tests.test_planning_interview_host with no skips.")
        self.payload["success_criteria"] += [external, planning_consistency.LEGACY_CONTAINED_CLAUSE]
        self.payload["writable_paths"] += ["tests/test_planning_interview_host.py"]
        result, check = self.consistency(self.payload)
        self.assertFalse(result["ready"])
        self.assertEqual({row["code"] for row in check["evidence"]["findings"]},
                         {"planning.proof_environment_conflict", "planning.proof_stage_missing"})
        self.payload["success_criteria"].remove(planning_consistency.LEGACY_CONTAINED_CLAUSE)
        self.payload["criterion_obligations"] = [{"criterion": external, "required": True,
            "required_proof_type": "command", "stage": "pre_landing", "environment": "host",
            "command": ["python3", "-m", "unittest", "tests.test_mission_contract", "tests.test_planning_interview_host"]}]
        self.assertEqual(self.consistency(self.payload)[1]["status"], "passed")

    def test_explicit_host_placement_is_not_duplicated_inside_containment(self):
        # Only for a module some landing host cannot run (test_brain_product
        # needs Node.js); any other writable module also runs on the
        # candidate (2026-11-13).
        criterion = "The complete native proof passes before landing."
        command = ["python3", "-m", "unittest", "tests.test_brain_product"]
        self.payload["success_criteria"].append(criterion)
        self.payload["writable_paths"].append("tests/test_brain_product.py")
        self.payload["verification_commands"] = [["git", "diff", "--check"]]
        self.payload["criterion_obligations"] = [{"criterion": criterion,
            "required_proof_type": "command", "required": True, "stage": "pre_landing",
            "environment": "host", "command": command}]
        closed, _ = spec_gate.close_planning_requirements(self.payload)
        self.assertNotIn(command, closed["verification_commands"])
        self.assertEqual([row for row in closed["criterion_obligations"] if row.get("command") == command],
                         self.payload["criterion_obligations"])
        self.payload["criterion_obligations"][0]["required"] = False
        required, _ = spec_gate.close_planning_requirements(self.payload)
        self.assertIn(command, required["verification_commands"])

    def test_explicit_host_placement_of_an_unlimited_writable_module_also_runs_contained(self):
        criterion = "The complete native proof passes before landing."
        command = ["python3", "-m", "unittest", "tests.test_feature"]
        self.payload["success_criteria"].append(criterion)
        self.payload["writable_paths"].append("tests/test_feature.py")
        self.payload["verification_commands"] = [["git", "diff", "--check"]]
        host = {"criterion": criterion, "required_proof_type": "command", "required": True,
                "stage": "pre_landing", "environment": "host", "command": command}
        self.payload["criterion_obligations"] = [host]
        closed, _ = spec_gate.close_planning_requirements(self.payload)
        self.assertIn(command, closed["verification_commands"])
        self.assertIn(host, closed["criterion_obligations"])

    def test_browser_deferral_preserves_unsupported_command_and_blocks_approval(self):
        browser = ["node", "tools/browser-proof.js"]
        self.payload["verification_commands"].append(browser)
        with mock.patch.object(spec_gate, "_canonical_findings", side_effect=[
                [{"code": "browser_environment", "command_index": 1}], []]):
            closed, _ = spec_gate.close_planning_requirements(self.payload)
        proof = next(row for row in closed["criterion_obligations"] if row["command"] == browser)
        self.assertTrue(proof["required"])
        self.assertIn(proof["criterion"], closed["success_criteria"])
        result, check = self.consistency(closed)
        self.assertFalse(result["ready"])
        self.assertIn("criterion_proof.stage_invalid", {row["code"] for row in check["evidence"]["findings"]})


class PlanningApprovalReplayTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        submit_spec_fixture.set_up_submit_spec(self)

    def fixture(self, paths):
        for path in paths:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("{}" if path.endswith(".json") else "")
        (self.repo / "tools/slopcheck_baselines.json").write_text('{"ceilings": {"hotspots": {}}}')
        registry = self.repo / "tests/gate_manifest.json"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(json.dumps({"canonical_lanes": [[
            Path(path).stem for path in paths if path.startswith("tests/test_")]],
            "hermetic_modules": []}))
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "proof fixture")
        git(self.repo, "remote", "add", "origin", "https://github.com/btmerr/agent-os-v1.git")
        git(self.repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        self.head = git(self.repo, "rev-parse", "HEAD")

    def replay(self, broken, corrected, *, executor="claude", reviewer="codex", model_corrections=1):
        transport = ScriptedOracleTransport([broken, corrected][:1 + model_corrections])
        planner = Planner(self.graph, {"codex": transport, "claude": transport},
                          {"codex", "claude", "kimi"})
        view = planner.start(idea_text="Repair this authorized scope; preserve every required proof.",
            repo_root=str(self.repo), engine="codex", execution_engine=executor, review_engine=reviewer)
        self.assertEqual(len(transport.prompts), 1 + model_corrections, "zero supervisor replies")
        events = [n for n in self.graph.nodes_of_type("Event")
                  if n.payload.get("kind") == "oracle.readiness_correction"]
        self.assertEqual(len(events), model_corrections)
        if model_corrections:
            self.assertIn("planning_consistency", transport.prompts[-1])
            self.assertTrue(events[0].payload["accepted"])
        self.service._absorb_planner_view(view)
        with mock.patch.object(self.service, "_run_effects"):
            approved = self.service.approve(mission_id=view["mission_id"],
                digest=view["mission_digest"], base_commit=self.head)
        self.assertEqual(approved["state"], "APPROVED")
        self.assertEqual(view["mission"]["engine_mix"]["review"], reviewer)
        self.assertEqual(view["mission"]["engine_mix"]["review_mode"], "explicit")
        self.assertEqual(view["mission"]["engine"], executor)
        return view

    def test_c02_scope_corrects_then_approves_without_supervisor_reply(self):
        paths = ["agentos/build_product.py", "agentos/delivery_cards.py", "agentos/web/work-builds.js",
                 "tests/test_work_entry.py", "tools/slopcheck_baselines.json"]
        self.fixture(paths)
        broken = proposal("C02 paused recovery copy")
        broken["mission"].update(writable_paths=paths, execution_effort="high",
            verification_commands=[["python3", "-m", "unittest", "tests.test_work_entry"],
                                   ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]],
            included_scope=["This stage must stay within its four listed files.",
                            "Baseline edits may only record lawful changed observations in the approved path.",
                            "Keep the linked uncertain-answer stage two outstanding."],
            excluded_scope=["Native recovery transaction changes"],
            limits={"max_files": 5, "max_diff_lines": 500, "timeout_seconds": 2700},
            success_criteria=["VERIFYING and REVIEWING records show Paused without claiming delivery.",
                              "Resume, defer and abandon keep exact identity and single-use semantics."])
        corrected = deepcopy(broken)
        # The prose count is repaired in code, without a model turn (PR #1248, change 3).
        corrected["mission"]["included_scope"][0] = "This stage must stay within the canonical writable_paths list."
        view = self.replay(broken, None, model_corrections=0)
        for field in ("writable_paths", "limits", "success_criteria", "execution_effort", "included_scope"):
            self.assertEqual(view["mission"][field], corrected["mission"][field], field)
        self.assertEqual(view["mission"]["model"], "claude-opus-5-5")
        self.assertIn("Native recovery transaction changes", view["mission"]["excluded_scope"])
        self.assertIn("Keep the linked uncertain-answer stage two outstanding.", view["mission"]["included_scope"])

    def test_kimi_external_proof_corrects_then_approves_with_proof_retained(self):
        # Six work paths: readiness blocks a spec with more (oversized, 2026-11-04).
        paths = ["agentos/architecture_modules.json", "agentos/mission.py", "agentos/oracle/planner.py",
                 "agentos/routing.py", "tests/gate_manifest.json", "tests/test_planning_interview.py",
                 "tests/test_planning_interview_host.py", "tools/slopcheck_baselines.json"]
        self.fixture(paths)
        external = "The master's external proof on the exact successor head passes tests.test_planning_interview_host with no skips, including both genuine Seatbelt cases."
        broken = proposal("Repair PR1211 without raising census ceiling 317")
        # No execution_effort: since 3ae17a8d a supplied effort is honored only
        # by executors whose routing entry selects one, and kimi's does not.
        broken["mission"].update(writable_paths=paths,
            verification_commands=[["python3", "-m", "unittest", "tests.test_planning_interview"],
                                   ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]],
            included_scope=["Preserve candidate 79e08d3999ab3a804b82896aa56aa1e38e509cc7 and PR1211 linkage.",
                            planning_consistency.LEGACY_CONTAINED_CLAUSE],
            excluded_scope=["Census evasion, authorization changes, new privileges, weakened rejection cases"],
            limits={"max_files": 11, "max_diff_lines": 1200, "timeout_seconds": 7200},
            success_criteria=["Portable amendment tests retain all owner settings and rejection semantics.", external])
        corrected = deepcopy(broken)
        corrected["mission"]["included_scope"].remove(planning_consistency.LEGACY_CONTAINED_CLAUSE)
        corrected["mission"]["criterion_obligations"] = [{"criterion": external, "required": True,
            "required_proof_type": "command", "stage": "pre_landing", "environment": "host",
            "command": ["python3", "-m", "unittest", "tests.test_planning_interview_host"]}]
        view = self.replay(broken, corrected, executor="kimi", reviewer="claude")
        for field in ("writable_paths", "limits", "excluded_scope", "success_criteria"):
            self.assertEqual(view["mission"][field], corrected["mission"][field], field)
        proof = next(row for row in view["mission"]["criterion_obligations"] if row["criterion"] == external)
        self.assertTrue(proof["required"])
        self.assertEqual((proof["stage"], proof["environment"]), ("pre_landing", "host"))
        self.assertFalse(any(spec_gate._command_exercises(command, "tests.test_planning_interview_host")
                             for command in view["mission"]["verification_commands"]))

    def test_a_prose_file_count_is_repaired_without_a_model_turn(self):
        # PR #1248, change 3: a known defect with one exact repair needs no
        # model-written successor proposal.
        paths = ["docs/widget.md", "tools/slopcheck_baselines.json"]
        self.fixture(paths)
        broken = proposal()
        broken["mission"].update(_spec(writable_paths=paths, included_scope=[
            "Change only its one listed files.", "Keep the widget wording unchanged."]))
        broken["mission"]["verification_commands"].append(["python3", "-m", "unittest", spec_gate.RATCHET_LANE])
        transport = ScriptedOracleTransport([broken])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        view = planner.start(idea_text="Repair only approved scope.", repo_root=str(self.repo), engine="codex",
                             execution_engine="claude", review_engine="codex")
        self.assertEqual(len(transport.prompts), 1, "no correction turn")
        self.assertEqual(view["mission"]["included_scope"], [
            "Change only the canonical writable_paths list.", "Keep the widget wording unchanged."])
        self.assertEqual(view["mission"]["writable_paths"], paths)
        readiness = {"checks": [{"id": "planning_consistency", "severity": "blocking", "evidence": {"findings": [
            {"code": "planning.path_count_conflict", "field": "included_scope", "index": 0}]}}]}
        self.assertIsNone(planning_consistency.deterministic_repair(view["mission"], readiness), "idempotent")
        for field, code in (("success_criteria", "planning.path_count_conflict"),
                            ("excluded_scope", "planning.scope_exclusion_conflict")):
            other = {"checks": [{"id": "planning_consistency", "severity": "blocking", "evidence": {"findings": [
                {"code": code, "field": field, "index": 0}]}}]}
            self.assertIsNone(planning_consistency.deterministic_repair(broken["mission"], other), code)
        mixed = {"checks": readiness["checks"] + [{"id": "test_lanes", "severity": "blocking"}]}
        self.assertIsNone(planning_consistency.deterministic_repair(broken["mission"], mixed))

    def test_identical_contradiction_stops_after_one_correction_without_mission(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        broken = proposal()
        broken["mission"].update(_spec(writable_paths=["docs/widget.md", "tools/slopcheck_baselines.json"],
            included_scope=["No baseline write access."]))
        transport = ScriptedOracleTransport([broken, broken])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked"):
            planner.start(idea_text="Repair only approved scope.", repo_root=str(self.repo), engine="codex",
                          execution_engine="claude", review_engine="codex")
        self.assertEqual(len(transport.prompts), 2)
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])

    def test_old_conflicting_card_cannot_override_final_consistency(self):
        view = self.service.submit_spec(spec=_spec(), repo_root=str(self.repo),
                                        execution_engine="claude", review_engine="codex")
        payload = {**view["mission"], "included_scope": ["Keep its four listed files."]}
        node = self.graph.put_node("Mission", payload, {"creator": "fixture"})
        before = len(self.graph.nodes_of_type("Answer"))
        with mock.patch.object(self.service, "_mission_row", return_value={"state": "SPEC_READY"}):
            with self.assertRaisesRegex(ServiceError, "approve.plan_inconsistent"):
                self.service.approve(mission_id=node.id, digest=mission_digest(payload),
                    base_commit=self.head, override_preflight=True,
                    preflight_override_reason="Fixture tries to bypass consistency")
        self.assertEqual(len(self.graph.nodes_of_type("Answer")), before)

    ADDED_CRITERION = "The widget section also links the changelog."

    def count_correction(self, change):
        """A stale file count the model repairs along with `change`; returns the planner's start."""
        original = proposal()
        original["mission"].update(_spec(
            writable_paths=["docs/widget.md", "tools/slopcheck_baselines.json"],
            included_scope=["Keep its one listed files.", "Retain the exact existing behavior."],
            excluded_scope=["No new privileges"], criteria_coverage=[["the widget section is documented"]]))
        corrected = deepcopy(original)
        corrected["mission"]["included_scope"][0] = "Keep its two listed files."
        # The missing ratchet lane keeps the count from being repaired in code.
        corrected["mission"]["verification_commands"].append(["python3", "-m", "unittest", spec_gate.RATCHET_LANE])
        corrected["mission"]["criteria_coverage"].append([])
        change(corrected["mission"])
        self.transport = ScriptedOracleTransport([original, corrected])
        planner = Planner(self.graph, {"codex": self.transport, "claude": self.transport}, {"codex", "claude"})
        return lambda: planner.start(idea_text="Repair only the stale file count.", repo_root=str(self.repo),
                                     engine="codex", execution_engine="claude", review_engine="codex")

    def correction_events(self, view=None):
        return [node.payload for node in self.graph.nodes_of_type("Event")
                if node.payload.get("kind") == "oracle.readiness_correction"
                and (view is None or node.payload["conversation_id"] == view["conversation_id"])]

    def add_criterion(self, mission):
        mission["success_criteria"].append(self.ADDED_CRITERION)
        mission["criteria_coverage"][0].append(self.ADDED_CRITERION)
        mission["criterion_obligations"] = [{"criterion": self.ADDED_CRITERION, "required": True,
            "required_proof_type": "command", "stage": "candidate", "environment": "contained", "command": None}]

    def test_autocorrection_cannot_drop_requirements_or_expand_authority(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        # An unnamed dropped clause comes back; the clause readiness named does
        # not, and an added clause cannot make that refusal pass.
        start = self.count_correction(lambda row: (row["included_scope"].pop(0),
                                                   row["included_scope"].append("Also change unrelated behavior.")))
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked") as raised:
            start()
        self.assertIn("correction_findings", raised.exception.detail)
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])
        self.assertEqual(len(self.transport.prompts), 2)
        self.assertNotIn("dropped_additions", self.correction_events()[0])
        # A clause the correction only added is dropped when readiness passes without it.
        view = self.count_correction(lambda row: row["included_scope"].append("Also change unrelated behavior."))()
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(view["mission"]["included_scope"],
                         ["Keep its two listed files.", "Retain the exact existing behavior."])
        self.assertEqual(len(self.transport.prompts), 2)
        event = self.correction_events(view)[0]
        self.assertEqual((event["accepted"], event["kept_additions"]), (True, []))
        self.assertEqual(event["dropped_additions"],
                         [{"field": "included_scope", "clause": "Also change unrelated behavior."}])

    def test_added_criterion_is_dropped_with_its_obligation_and_coverage_rows(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        view = self.count_correction(self.add_criterion)()
        mission = view["mission"]
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(mission["success_criteria"], ["the widget section is documented"])
        self.assertNotIn(self.ADDED_CRITERION, json.dumps(mission))
        self.assertEqual(mission["criteria_coverage"][0], ["the widget section is documented"])
        from agentos.mission import obligation_contract_problems
        self.assertEqual(obligation_contract_problems(dict(mission)), [])
        self.assertEqual(self.correction_events(view)[0]["dropped_additions"],
                         [{"field": "success_criteria", "clause": self.ADDED_CRITERION}])

    def test_additions_readiness_needs_are_kept_without_expanding_authority(self):
        added = "Also document the widget's keyboard shortcut."
        real = Planner._readiness_verdict

        def needs_addition(planner, payload, parsed):
            verdict = real(planner, payload, parsed)
            if verdict.get("ready") is True and added not in payload["included_scope"]:
                return {**verdict, "ready": False}
            return verdict

        def change(row):
            row["included_scope"].append(added)
            self.add_criterion(row)
            row["writable_paths"].append("docs/unauthorized.md")
            row.update(network=True, limits={**row["limits"], "max_files": 99})
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        start = self.count_correction(change)
        accepted = deepcopy(self.transport.turns[0]["mission"])
        with mock.patch.object(Planner, "_readiness_verdict", autospec=True, side_effect=needs_addition):
            view = start()
        mission = view["mission"]
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(mission["included_scope"][-1], added)
        self.assertIn(self.ADDED_CRITERION, mission["success_criteria"])
        for field in ("writable_paths", "limits", "network"):
            self.assertEqual(mission[field], accepted[field], field)
        event = self.correction_events(view)[0]
        self.assertEqual((event["accepted"], event["dropped_additions"]), (True, []))
        self.assertEqual(event["kept_additions"], [{"field": "included_scope", "clause": added},
                                                   {"field": "success_criteria", "clause": self.ADDED_CRITERION}])

    def test_additions_cannot_cover_a_dropped_requirement_or_proof(self):
        command = ["python3", "-m", "unittest", "tests.test_planning_interview_host"]
        host = {"criterion": "Host proof passes.", "required_proof_type": "command", "required": True,
                "stage": "pre_landing", "environment": "host", "command": command}
        original = _spec(included_scope=["Keep its one listed files.", "Retain the behavior."],
            success_criteria=["the widget section is documented", host["criterion"]],
            verification_commands=[["python3", "-c", "print('ok')"], ["git", "diff", "--check"]],
            criterion_obligations=[host])
        readiness = {"checks": [{"id": "planning_consistency", "evidence": {"findings": [
            {"code": "planning.path_count_conflict", "field": "included_scope", "index": 0}]}}]}
        added = {**original, "included_scope": original["included_scope"] + ["Also change more."]}
        findings = planning_consistency.correction_findings(original, added, readiness)
        self.assertEqual(planning_consistency.added_clauses(findings),
                         [{"field": "included_scope", "clause": "Also change more."}])
        for label, change in {"named clause dropped": {"included_scope": added["included_scope"][1:]},
                              "command removed": {"verification_commands": [["git", "diff", "--check"]]},
                              "host proof weakened": {"criterion_obligations": [{**host, "required": False}]}}.items():
            with self.subTest(label=label):
                findings = planning_consistency.correction_findings(original, {**added, **change}, readiness)
                self.assertGreater(len(findings), 1)
                self.assertEqual(planning_consistency.added_clauses(findings), [])

    def test_dropping_an_added_criterion_removes_each_row_form(self):
        criterion = self.ADDED_CRITERION
        payload = _spec(success_criteria=["the widget section is documented", criterion],
                        included_scope=["docs/widget.md gains the widget section", "Added clause."],
                        criteria_coverage=[[criterion, "the widget section is documented"]],
                        criterion_obligations={criterion: {"required_proof_type": "review"}})
        additions = [{"field": "success_criteria", "clause": criterion},
                     {"field": "included_scope", "clause": "Added clause."}]
        dropped = planning_consistency.drop_added_clauses(payload, additions)
        self.assertEqual(dropped, {**payload, "success_criteria": ["the widget section is documented"],
            "included_scope": ["docs/widget.md gains the widget section"],
            "criteria_coverage": [["the widget section is documented"]], "criterion_obligations": {}})
        self.assertIn(criterion, payload["success_criteria"])

    def test_autocorrection_restores_rewritten_authority_instead_of_refusing(self):
        # A correction that also rewrote accepted authority used to be refused
        # outright (every journal-head and quiet-hours correction on the core,
        # 2026-10-27). The authority now comes back as accepted, the model's
        # legitimate repair (dropping the unaccepted driver) stands, the
        # proposal publishes, and the restoration is recorded.
        changes = {
            "drop exclusion": lambda row: row.update(excluded_scope=[]),
            "extra path": lambda row: row["writable_paths"].append("docs/unauthorized.md"),
            "raise limits": lambda row: row["limits"].update(max_files=99),
            "change outcome": lambda row: row.update(outcome="A different request"),
            "replace criterion": lambda row: row.update(success_criteria=["An unrelated green result"]),
        }
        for label, change in changes.items():
            with self.subTest(label=label):
                self.setUp()
                self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
                broken = proposal()
                broken["mission"].update(_spec(
                    writable_paths=["docs/widget.md", "tools/slopcheck_baselines.json"],
                    verification_commands=[["git", "diff", "--check"],
                                           ["python3", "-m", "unittest", spec_gate.RATCHET_LANE],
                                           ["python3", "tools/release_gate.py", "--focused"]]))
                accepted = deepcopy(broken["mission"])
                corrected = deepcopy(broken)
                corrected["mission"]["verification_commands"].pop()
                change(corrected["mission"])
                transport = ScriptedOracleTransport([broken, corrected])
                planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
                view = planner.start(idea_text="Keep required native proof at the release gate.",
                                     repo_root=str(self.repo), engine="codex",
                                     execution_engine="claude", review_engine="codex")
                self.assertEqual(view["state"], "SPEC_READY")
                mission = view["mission"]
                for field in ("excluded_scope", "writable_paths", "limits", "outcome", "success_criteria"):
                    self.assertEqual(mission[field], accepted[field], field)
                self.assertEqual(mission["verification_commands"], [["git", "diff", "--check"],
                    ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]])
                # The contract must describe the restored text, or approval refuses it.
                from agentos.mission import obligation_contract_problems
                self.assertEqual(obligation_contract_problems(dict(mission)), [], label)
                events = [node.payload for node in self.graph.nodes_of_type("Event")
                          if node.payload.get("kind") == "oracle.readiness_correction"]
                self.assertEqual([row["accepted"] for row in events], [True])
                self.assertTrue(events[0]["restored"], label)
                self.assertEqual(len(transport.prompts), 2)

    def test_correction_preserves_implicit_command_mapping_and_policy_fields(self):
        original = _spec(criteria_coverage=[["the widget section is documented"]])
        for field, value in {"criteria_coverage": None, "model": "weaker-model",
                "structure_growth_budget": {"loc": 999}, "protected_acceptance": {"suite": "other"},
                "product_gate": {}, "network": True}.items():
            with self.subTest(field=field):
                revised = {**original, field: value}
                findings = planning_consistency.correction_findings(original, revised, {"checks": []})
                self.assertIn(field, {row["field"] for row in findings})

    def test_proof_stage_correction_cannot_add_an_unrelated_host_module(self):
        criterion = "The master's external proof passes tests.test_planning_interview_host with no skips."
        original = _spec(success_criteria=[criterion])
        readiness = {"checks": [{"id": "planning_consistency", "evidence": {
            "findings": planning_consistency.findings(original)}}]}
        revised = {**original, "criterion_obligations": [{"criterion": criterion, "required": True,
            "required_proof_type": "command", "stage": "pre_landing", "environment": "host",
            "command": ["python3", "-m", "unittest", "tests.test_planning_interview_host",
                        "tests.test_unrelated_privileged_action"]}]}
        problems = planning_consistency.correction_findings(original, revised, readiness)
        self.assertIn("criterion_obligations", {row["field"] for row in problems})

    @staticmethod
    def _readiness(original):
        return {"checks": [{"id": "planning_consistency", "evidence": {"findings":
            planning_consistency.findings(original) + proof_stages.authored_findings(original)}}]}

    def test_named_host_command_moves_with_coverage_and_authority_preserved(self):
        criterion = "The qualified host checks pass on the exact candidate."
        command = ["python3", "-m", "unittest", "tests.test_planning_interview_host"]
        row = {"criterion": criterion, "required_proof_type": "command", "required": True,
               "stage": "candidate", "environment": "contained", "command": command}
        original = _spec(success_criteria=[criterion], verification_commands=[command, ["git", "diff", "--check"]],
            criteria_coverage=[[criterion], []], criterion_obligations=[row], network=False)
        revised = {**original, "verification_commands": [["git", "diff", "--check"]],
            "criteria_coverage": [[]], "criterion_obligations": [
                {**row, "stage": "pre_landing", "environment": "host"}]}
        readiness = self._readiness(original)
        self.assertEqual(planning_consistency.correction_findings(original, revised, readiness), [])
        self.assertEqual(proof_stages.authored_findings(revised), [])
        self.assertNotEqual(mission_digest(original), mission_digest(revised))
        for change in ({"criterion_obligations": []}, {"network": True},
                       {"criterion_obligations": [{**revised["criterion_obligations"][0], "required": False}]},
                       {"writable_paths": ["docs/unauthorized.md"]}):
            self.assertTrue(planning_consistency.correction_findings(original, {**revised, **change}, readiness))

    def test_unaccepted_model_driver_corrects_once_before_publication(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        broken = proposal()
        broken["mission"].update(_spec(writable_paths=["docs/widget.md", "tools/slopcheck_baselines.json"],
            verification_commands=[["git", "diff", "--check"],
                                   ["python3", "-m", "unittest", spec_gate.RATCHET_LANE],
                                   ["python3", "tools/release_gate.py", "--focused"]]))
        corrected = deepcopy(broken)
        corrected["mission"]["verification_commands"].pop()
        transport = ScriptedOracleTransport([broken, corrected])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        view = planner.start(idea_text="Keep required native proof at the release gate.", repo_root=str(self.repo),
                             engine="codex", execution_engine="claude", review_engine="codex")
        self.assertIn("candidate_gate_driver", transport.prompts[-1])
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(view["mission"]["verification_commands"], [["git", "diff", "--check"],
            ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]])
        self.assertEqual(len(self.graph.nodes_of_type("Mission")), 1)
        events = [node.payload for node in self.graph.nodes_of_type("Event")
                  if node.payload.get("kind") == "oracle.readiness_correction"]
        self.assertEqual([row["accepted"] for row in events], [True])
        self.assertEqual(len(transport.prompts), 2)

    def _driver_contract(self):
        driver = ["python3", "tools/release_gate.py", "--focused"]
        original = _spec(verification_commands=[["git", "diff", "--check"], driver], criteria_coverage=[[], []])
        revised = {**original, "verification_commands": [["git", "diff", "--check"]], "criteria_coverage": [[]]}
        finding = next(row for row in preflight_verification(original["verification_commands"])
                       if row["code"] == "candidate_gate_driver")
        readiness = {"checks": [{"id": "canonical_preflight", "severity": "blocking", "evidence": [finding]}]}
        return original, revised, readiness

    def _invalid_host_contract(self):
        driver = ["python3", "tools/release_gate.py", "--focused"]
        criterion = "the widget section is documented"
        host = {"criterion": criterion, "required_proof_type": "command", "required": True,
                "stage": "pre_landing", "environment": "host", "command": driver}
        original = _spec(verification_commands=[driver, ["git", "diff", "--check"]],
                         criteria_coverage=[[criterion], []], criterion_obligations=[host])
        revised = {**original, "verification_commands": [["git", "diff", "--check"]],
                   "criteria_coverage": [[]], "criterion_obligations": [{**host, "command": [
                       "python3", "-m", "unittest", "tests.test_planning_interview_host"]}]}
        finding = next(row for row in preflight_verification(original["verification_commands"])
                       if row["code"] == "candidate_gate_driver")
        readiness = {"checks": [
            {"id": "canonical_preflight", "severity": "blocking", "evidence": [finding]},
            {"id": "planning_consistency", "severity": "blocking", "evidence": {
                "findings": proof_stages.authored_findings(original)}}]}
        return original, revised, readiness

    def test_named_invalid_command_and_host_replacement_publish_with_finding_evidence(self):
        self.maxDiff = None
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json", "tests/test_planning_interview_host.py"])
        original, revised, readiness = self._invalid_host_contract()
        self.assertEqual([row["code"] for row in readiness["checks"][0]["evidence"]], ["candidate_gate_driver"])
        self.assertEqual([row["code"] for row in readiness["checks"][1]["evidence"]["findings"]],
                         ["criterion_proof.stage_invalid"])
        broken, corrected = proposal(), proposal()
        for turn, payload in ((broken, original), (corrected, revised)):
            turn["mission"].update(deepcopy(payload))
            turn["mission"]["writable_paths"].append("tools/slopcheck_baselines.json")
            turn["mission"]["verification_commands"].append(["python3", "-m", "unittest", spec_gate.RATCHET_LANE])
            turn["mission"]["criteria_coverage"].append([])
        transport = ScriptedOracleTransport([broken, corrected])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        view = planner.start(idea_text="Repair the invalid proof while preserving the required result.",
            repo_root=str(self.repo), engine="codex", execution_engine="claude", review_engine="codex")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(len(self.graph.nodes_of_type("Mission")), 1)
        self.assertEqual(view["mission"]["verification_commands"], corrected["mission"]["verification_commands"])
        self.assertEqual(view["mission"]["criterion_obligations"], revised["criterion_obligations"])
        event = self.correction_events(view)[0]
        self.assertTrue(event["accepted"])
        command_finding = readiness["checks"][0]["evidence"][0]
        host_finding = readiness["checks"][1]["evidence"]["findings"][0]
        self.assertEqual(sorted(event["proof_changes"], key=lambda row: row["field"]), [
            {"field": "criterion_obligations", "criterion": original["success_criteria"][0],
             "command": original["verification_commands"][0], "action": "replaced",
             "replacement_command": revised["criterion_obligations"][0]["command"],
             "finding": {key: host_finding[key] for key in ("code", "message")}},
            {"field": "verification_commands", "command_index": 0, "command": original["verification_commands"][0],
             "action": "removed", "finding": {key: command_finding[key] for key in ("code", "message")}}])
        self.assertIn("candidate_gate_driver", transport.prompts[-1])
        self.assertIn(host_finding["message"], transport.prompts[-1])
        self.assertEqual(event["restored"], [])

    def test_invalid_proof_exception_requires_each_exact_blocking_finding(self):
        original, revised, readiness = self._invalid_host_contract()
        cases = {}
        for field, value in (("command_index", 1), ("command_index", True),
                             ("command", "python3 tools/release_gate.py"), ("severity", "warning")):
            changed = deepcopy(readiness)
            changed["checks"][0]["evidence"][0][field] = value
            cases[str((field, value))] = changed
        for index in (0, 1):
            changed = deepcopy(readiness)
            changed["checks"][index]["severity"] = "warning"
            cases[f"nonblocking check {index}"] = changed
        changed = deepcopy(readiness)
        changed["checks"][1]["evidence"]["findings"][0]["message"] = "An unrelated placement error."
        cases["unrelated host finding"] = changed
        cases["no findings"] = {"checks": []}
        # Evidence that lists plain text names no command (crashed live 2026-11-10).
        cases["text findings"] = {"checks": [
            {"id": "canonical_preflight", "severity": "blocking", "evidence": ["a plain note"]},
            {"id": "other", "severity": "blocking", "evidence": {"findings": ["a plain note"]}}]}
        for label, verdict in cases.items():
            with self.subTest(label=label):
                problems = planning_consistency.correction_findings(original, revised, verdict)
                self.assertEqual({row["code"] for row in problems}, {"planning.correction_not_preserved"})
        # A valid but unnamed host row and verification command keep their exact proof.
        valid = {**revised, "verification_commands": [["git", "diff", "--check"]],
                 "criteria_coverage": [original["success_criteria"]]}
        for change in ({"verification_commands": [], "criteria_coverage": []},
                       {"criterion_obligations": []}, {"criterion_obligations": [{
                           **valid["criterion_obligations"][0], "command": ["python3", "tools/postgres_service_proof.py"]}]}):
            problems = planning_consistency.correction_findings(valid, {**valid, **change}, {"checks": []})
            self.assertEqual({row["code"] for row in problems}, {"planning.correction_not_preserved"})

    def test_named_command_removal_cannot_leave_any_covered_criterion_proofless(self):
        original, revised, readiness = self._invalid_host_contract()
        uncovered = "The second required behavior is preserved."
        original["success_criteria"] = revised["success_criteria"] = original["success_criteria"] + [uncovered]
        original["criteria_coverage"][0].append(uncovered)
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, readiness)
        self.assertEqual(repaired["verification_commands"], revised["verification_commands"])
        self.assertEqual(restored, [])
        for rows in (revised["criterion_obligations"], revised["criterion_obligations"] + [
                {"criterion": uncovered, "required_proof_type": "review", "required": True}]):
            problems = planning_consistency.correction_findings(original, {**repaired, "criterion_obligations": rows}, readiness)
            self.assertTrue(any(row["code"] == "planning.correction_not_preserved"
                                and row.get("criterion") == uncovered for row in problems))
        # Keeping the same invalid host command cannot substitute for a valid proof.
        problems = planning_consistency.correction_findings(original, {**revised,
            "criterion_obligations": original["criterion_obligations"]}, readiness)
        self.assertIn("criteria_coverage", {row["field"] for row in problems})
        revised["criteria_coverage"] = [[uncovered]]
        self.assertEqual(planning_consistency.correction_findings(original, revised, readiness), [])

    def test_host_replacement_keeps_every_other_row_field_and_requires_valid_command(self):
        original, revised, readiness = self._invalid_host_contract()
        for change in ({"required": False}, {"advisory": True}, {"stage": "candidate", "environment": "contained"},
                       {"command": ["python3", "-c", "print('ok')"]}, {"probe": "added metadata"}):
            with self.subTest(change=change):
                weakened = {**revised, "criterion_obligations": [{**revised["criterion_obligations"][0], **change}]}
                self.assertTrue(planning_consistency.correction_findings(original, weakened, readiness))
        script = {**revised, "criterion_obligations": [{**revised["criterion_obligations"][0],
                   "command": ["python3", "tools/postgres_service_proof.py"]}]}
        with mock.patch.object(proof_stages, "host_contains_verification", return_value=True):
            self.assertEqual(planning_consistency.correction_findings(original, script, readiness), [])

    def test_an_unrunnable_host_proof_may_be_replaced_only_by_a_runnable_one(self):
        """Readiness refuses a host proof no landing host can run and names a
        runnable alternative; the correction turn may swap the command on the
        same row, never drop the proof or swap in another unrunnable one."""
        criterion = "capacity stays bounded"
        host = {"criterion": criterion, "required_proof_type": "command", "required": True,
                "stage": "pre_landing", "environment": "host",
                "command": ["python3", "tools/postgres_capacity_proof.py"]}
        original = _spec(success_criteria=[criterion], verification_commands=[["git", "diff", "--check"]],
                         criteria_coverage=[[]], criterion_obligations=[host])
        with mock.patch.object(proof_stages, "host_contains_verification", return_value=False):
            findings = proof_stages.authored_findings(original)
            self.assertEqual([row["code"] for row in findings], ["criterion_proof.host_unrunnable"])
            readiness = {"checks": [{"id": "planning_consistency", "severity": "blocking",
                                     "evidence": {"findings": findings}}]}

            def revised(command):
                rows = [] if command is None else [{**host, "command": command}]
                return {**original, "criterion_obligations": rows}
            runnable = ["python3", "-m", "unittest", "tests.test_brain_product"]
            self.assertEqual(planning_consistency.correction_findings(
                original, revised(runnable), readiness), [])
            for command in (None, ["python3", "tools/postgres_service_proof.py"]):
                with self.subTest(command=command):
                    self.assertTrue(planning_consistency.correction_findings(
                        original, revised(command), readiness))

    def test_driver_correction_needs_independent_floor_and_unmapped_instruction(self):
        original, revised, readiness = self._driver_contract()
        self.assertEqual(planning_consistency.correction_findings(original, revised, readiness,
                                                                 retained_contracts=()), [])
        for floor in (None, [], (original,), ({"criterion_obligations": [{
                "criterion": "Keep owner proof", "command": original["verification_commands"][1]}]},)):
            with self.subTest(floor=floor):
                self.assertTrue(planning_consistency.correction_findings(original, revised, readiness,
                                                                        retained_contracts=floor))
        for change in ({"criteria_coverage": [[], [original["success_criteria"][0]]]},
                       {"criterion_obligations": [{"criterion": original["success_criteria"][0],
                           "required_proof_type": "command", "required": True, "stage": "pre_landing",
                           "environment": "host", "command": original["verification_commands"][1]}]}):
            with self.subTest(change=change):
                self.assertTrue(planning_consistency.correction_findings({**original, **change}, revised,
                                                                        readiness, retained_contracts=()))
        for change in ({"network": True}, {"limits": {"max_files": 999}}, {"model": "weaker-model"},
                       {"writable_paths": ["docs/unauthorized.md"]}, {"success_criteria": []},
                       {"engine_mix": {"review": "same-provider"}}, {"included_scope": []}):
            self.assertTrue(planning_consistency.correction_findings(original, {**revised, **change},
                                                                    readiness, retained_contracts=()))
        self.assertTrue(planning_consistency.correction_findings(original, revised, {"checks": []},
                                                                retained_contracts=()))

    def test_owner_import_driver_remains_protected_in_model_reply(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        original, revised, _ = self._driver_contract()
        for row in (original, revised):
            row["writable_paths"] = ["docs/widget.md", "tools/slopcheck_baselines.json"]
        broken, corrected = proposal(), proposal()
        broken["mission"].update(original)
        broken["mission"]["verification_commands"] = [original["verification_commands"][0],
            ["python3", "-B", "tools/release_gate.py", "--focused"]]
        corrected["mission"].update(revised)
        transport = ScriptedOracleTransport([broken, corrected])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked"):
            planner.import_spec(spec=original, repo_root=str(self.repo),
                                execution_engine="claude", review_engine="codex")
        owner = self.graph.nodes_of_type("Conversation")[-1]
        self.assertEqual(_retained_planning_contracts(self.graph, owner), (original,))
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked") as raised:
            planner.reply(conversation_id=owner.id, user_message="Repair placement without dropping required proof.")
        # The correction cannot drop the owner's driver: it comes back, and
        # readiness still refuses it.
        post = raised.exception.detail["post_correction_blocking_checks"]
        self.assertTrue(any(check["id"] == "canonical_preflight"
                            and "tools/release_gate.py" in check["remedy"] for check in post), post)
        self.assertEqual(len(transport.prompts), 2)
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])
        self.assertEqual(json.loads(owner.payload["turns"][0]["text"]), original)

    def test_reply_floor_ignores_model_transcript_and_retains_published_mission(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        original, revised, _ = self._driver_contract()
        for row in (original, revised):
            row["writable_paths"] = ["docs/widget.md", "tools/slopcheck_baselines.json"]
            row["verification_commands"].append(["python3", "-m", "unittest", spec_gate.RATCHET_LANE])
            row["criteria_coverage"].append([])
        broken, corrected = proposal(), proposal()
        broken["mission"].update(original)
        corrected["mission"].update(revised)
        transport = ScriptedOracleTransport([broken, corrected])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        first = planner.import_spec(spec=revised, repo_root=str(self.repo),
                                    execution_engine="claude", review_engine="codex")
        owner = self.graph.require(first["conversation_id"])
        self.assertNotIn(original["verification_commands"][1], first["mission"]["verification_commands"])
        child = self.graph.put_node("Conversation", {**owner.payload, "engine": "codex",
            "turns": [{"role": "oracle", "kind": "proposal", "mission": original}]}, {"creator": "oracle"})
        self.graph.put_edge(child.id, owner.id, "supersedes")
        self.assertEqual(_retained_planning_contracts(self.graph, child), (first["mission"], revised))
        view = planner.reply(conversation_id=child.id, user_message="Repair the new proposal's placement.")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertEqual(view["mission"]["verification_commands"], revised["verification_commands"])
        self.assertEqual(len(transport.prompts), 2)
        # A separately retained typed Mission with the driver is immutable.
        historical = self.graph.put_node("Mission", original, {"creator": "oracle"})
        retained = self.graph.put_node("Conversation", {**owner.payload, "engine": "codex", "turns": []}, {"creator": "oracle"})
        self.graph.put_edge(retained.id, owner.id, "supersedes")
        self.graph.put_edge(retained.id, historical.id, "proposes")
        floor = _retained_planning_contracts(self.graph, retained)
        self.assertEqual(floor, (original, revised))
        self.assertTrue(planning_consistency.correction_findings(original, revised, self._driver_contract()[2],
                                                                retained_contracts=floor))
        transport.turns.extend([deepcopy(broken), deepcopy(corrected)])
        transport.turns[0]["mission"]["verification_commands"] = [original["verification_commands"][0],
            ["python3", "-m", "tools.release_gate"]]
        count = len(self.graph.nodes_of_type("Mission"))
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked"):
            planner.reply(conversation_id=retained.id, user_message="Keep retained proof while repairing placement.")
        self.assertEqual(len(self.graph.nodes_of_type("Mission")), count)
        self.assertEqual(dict(self.graph.require(historical.id).payload), original)

    def test_retained_driver_aliases_and_malformed_tokens_cannot_enable_removal(self):
        original, revised, readiness = self._driver_contract()
        for command in (["python3", "-m", "tools.release_gate"],
                        ["sh", "-c", "python3 -B tools/release_gate.py --prelanding"],
                        ["env", "PYTHONPATH=.", "python3", "./tools/release_gate.py"],
                        ["python3", None, "tools/release_gate.py"], [], "not argv", None):
            for floor in ({"verification_commands": [command]},
                          {"criterion_obligations": [{"criterion": "Keep owner proof", "command": command}]}):
                if command is None and 'criterion_obligations' in floor:
                    continue  # null is the supported spelling of no separate proof command.
                with self.subTest(floor=floor):
                    self.assertTrue(planning_consistency.correction_findings(original, revised, readiness,
                                                                            retained_contracts=(floor,)))

    def test_missing_and_ambiguous_reply_lineage_cannot_enable_driver_correction(self):
        original, revised, readiness = self._driver_contract()
        orphan = self.graph.put_node("Conversation", {"engine": "codex", "turns": []}, {"creator": "oracle"})
        self.assertIsNone(_retained_planning_contracts(self.graph, orphan))
        parent = self.graph.put_node("Conversation", {"engine": "codex", "turns": []}, {"creator": "oracle"})
        ambiguous = self.graph.put_node("Conversation", {"engine": "codex", "turns": []}, {"creator": "oracle"})
        self.graph.put_edge(ambiguous.id, orphan.id, "supersedes")
        self.graph.put_edge(ambiguous.id, parent.id, "supersedes")
        floor = _retained_planning_contracts(self.graph, ambiguous)
        self.assertIsNone(floor)
        self.assertTrue(planning_consistency.correction_findings(original, revised, readiness,
                                                                retained_contracts=floor))

    def test_correction_may_move_only_the_row_readiness_called_invalid(self):
        # Replays planning job 2ae50f09 on the core (2026-10-11): readiness ordered
        # "Proof stage, environment, and proof type must describe the same supported
        # check", the model moved that one row and added a risk, and the correction
        # was refused as planning.correction_not_preserved. Three jobs died this way.
        review = "The two sentences sit beside the fenced handover checklist and nothing else changes."
        checked = "docs/widget.md documents the widget"
        original = _spec(success_criteria=[checked, review], criteria_coverage=[[checked]],
            risks=["Earlier runs ended in RECOVERY_REQUIRED on infrastructure."],
            criterion_obligations=[
                {"criterion": checked, "required_proof_type": "command", "stage": "candidate",
                 "environment": "contained", "command": None},
                {"criterion": review, "required_proof_type": "review", "probe": None,
                 "stage": "pre_landing", "environment": "review", "command": None}])
        readiness = self._readiness(original)
        self.assertEqual([row["criterion"] for row in readiness["checks"][0]["evidence"]["findings"]
                          if row["code"] == "criterion_proof.stage_invalid"], [review])
        moved = {**original["criterion_obligations"][1], "stage": "candidate"}
        revised = {**original, "criterion_obligations": [original["criterion_obligations"][0], moved],
                   "risks": original["risks"] + ["tests/test_docs_consistency.py pins literal assertions."]}
        self.assertEqual(planning_consistency.correction_findings(original, revised, readiness), [])
        self.assertEqual(proof_stages.authored_findings(revised), [])
        rejected = {
            "weaker proof type": {"criterion_obligations": [original["criterion_obligations"][0],
                {**moved, "required_proof_type": "command", "environment": "contained"}]},
            "dropped risk": {"risks": []},
            "unflagged row moved": {"criterion_obligations": [
                {**original["criterion_obligations"][0], "stage": "pre_landing", "environment": "host",
                 "command": ["python3", "-m", "unittest", "tests.test_feature"]}, moved]},
            "row made optional": {"criterion_obligations": [original["criterion_obligations"][0],
                                                            {**moved, "advisory": True}]},
        }
        for label, change in rejected.items():
            with self.subTest(label=label):
                findings = planning_consistency.correction_findings(original, {**revised, **change}, readiness)
                self.assertEqual({row["code"] for row in findings}, {"planning.correction_not_preserved"})
                self.assertEqual({row["field"] for row in findings}, {next(iter(change))})

    def test_candidate_row_may_drop_its_command_only_into_verification_commands(self):
        # Jobs d1897bef and 3c2c7d4e: "Only pre-landing host proof carries a separate
        # command; candidate commands use criteria_coverage."
        checked = "docs/widget.md documents the widget"
        grep = ["grep", "-n", "-F", "widget", "docs/widget.md"]
        original = _spec(success_criteria=[checked], criteria_coverage=[[checked]],
            verification_commands=[grep],
            criterion_obligations=[{"criterion": checked, "required_proof_type": "command",
                                    "stage": "candidate", "environment": "contained", "command": grep}])
        readiness = self._readiness(original)
        revised = {**original, "criterion_obligations": [{**original["criterion_obligations"][0], "command": None}]}
        self.assertEqual(planning_consistency.correction_findings(original, revised, readiness), [])
        lost = {**revised, "verification_commands": [["python3", "-c", "print('ok')"]]}
        findings = planning_consistency.correction_findings(original, lost, readiness)
        self.assertIn({"field": "criterion_obligations", "criterion": checked},
                      [{key: row[key] for key in ("field", "criterion")} for row in findings if "criterion" in row])

    def test_an_edit_denial_needs_authorized_amendment_not_model_deletion(self):
        self.fixture(["docs/widget.md", "tools/slopcheck_baselines.json"])
        original = proposal()
        original["mission"].update(_spec(writable_paths=["docs/widget.md", "tools/slopcheck_baselines.json"],
            included_scope=["Document the widget."], excluded_scope=["Do not edit docs/widget.md."]))
        corrected = deepcopy(original)
        corrected["mission"].update(excluded_scope=[])
        transport = ScriptedOracleTransport([original, corrected])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked") as raised:
            planner.start(idea_text="Repair the contradictory plan without changing authority.",
                repo_root=str(self.repo), engine="codex", execution_engine="claude", review_engine="codex")
        # The deleted exclusion is restored as accepted authority, so the
        # contradiction it hid is what still blocks; nothing is silently waived.
        remedies = [check["remedy"] for check in raised.exception.detail["post_correction_blocking_checks"]]
        self.assertTrue(any("also excluded from editing" in remedy for remedy in remedies), remedies)
        events = [node.payload for node in self.graph.nodes_of_type("Event")
                  if node.payload.get("kind") == "oracle.readiness_correction"]
        self.assertIn({"field": "excluded_scope"}, events[0]["restored"])
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])

    def test_host_proof_cannot_be_deleted_or_made_optional_by_correction(self):
        self.fixture(["tests/test_planning_interview_host.py", "tools/slopcheck_baselines.json"])
        external = "Required host proof includes both genuine Seatbelt cases with no skips."
        original = proposal()
        original["mission"].update(_spec(
            writable_paths=["tests/test_planning_interview_host.py", "tools/slopcheck_baselines.json"],
            included_scope=[planning_consistency.LEGACY_CONTAINED_CLAUSE],
            success_criteria=["The typed contract repair preserves rejection semantics.", external],
            criterion_obligations=[{"criterion": external, "required": True,
                "required_proof_type": "command", "stage": "pre_landing", "environment": "host",
                "command": ["python3", "-m", "unittest", "tests.test_planning_interview_host"]}]))
        for optional, added in ((False, []), (True, []), (True, ["Also document the Seatbelt cases."])):
            with self.subTest(optional=optional, added=added):
                corrected = deepcopy(original)
                corrected["mission"]["included_scope"] = list(added)
                if optional:
                    corrected["mission"]["criterion_obligations"][0]["required"] = False
                else:
                    corrected["mission"]["success_criteria"].remove(external)
                    corrected["mission"]["criterion_obligations"] = []
                transport = ScriptedOracleTransport([deepcopy(original), corrected])
                planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
                with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked"):
                    planner.start(idea_text="Correct the generated containment clause only.", repo_root=str(self.repo),
                                  engine="codex", execution_engine="claude", review_engine="codex")
                self.assertEqual(self.graph.nodes_of_type("Mission"), [])


if __name__ == "__main__":
    unittest.main()


class CorrectionAuthorityRestoreTest(unittest.TestCase):
    def test_correction_restores_authority_risks_clauses_and_dropped_proof(self):
        original = _spec(
            success_criteria=["docs/widget.md documents the widget", "git diff --check passes"],
            verification_commands=[["python3", "-c", "print('ok')"], ["git", "diff", "--check"]],
            criteria_coverage=[["docs/widget.md documents the widget"], ["git diff --check passes"]],
            risks=["r1", "r2"])
        revised = {**original, "outcome": "rewritten", "why": "rewritten", "goal": "rewritten",
                   "excluded_scope": [], "limits": {**original["limits"], "max_files": 99},
                   "writable_paths": original["writable_paths"] + ["docs/extra.md"],
                   "risks": ["r2", "r3"],
                   "success_criteria": ["docs/widget.md documents the widget", "The diff is clean"],
                   "verification_commands": [["python3", "-c", "print('ok')"]],
                   "criteria_coverage": [["docs/widget.md documents the widget"]]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, {"checks": []})
        for field in ("outcome", "why", "goal", "excluded_scope", "limits", "writable_paths",
                      "success_criteria", "verification_commands", "criteria_coverage"):
            self.assertEqual(repaired[field], original[field], field)
        self.assertEqual(repaired["risks"], ["r1", "r2", "r3"])
        self.assertEqual({row["field"] for row in restored},
                         {"outcome", "why", "goal", "excluded_scope", "limits", "writable_paths",
                          "risks", "success_criteria", "verification_commands"})
        self.assertEqual(planning_consistency.correction_findings(original, repaired, {"checks": []}), [])

    def test_correction_restores_a_dropped_scope_clause(self):
        # 2026-10-29: E22's and PX03's corrections each dropped one scope clause
        # and were refused; the clause now comes back, and readiness re-judges.
        original = _spec(included_scope=["Keep the widget docs.", "Retain the exact existing behavior."])
        for revised_scope, index in ((["Keep the widget docs."], 1), (["Retain the exact existing behavior."], 0)):
            with self.subTest(revised_scope=revised_scope):
                revised = {**original, "included_scope": revised_scope}
                repaired, restored = planning_consistency.preserve_correction_authority(
                    original, revised, {"checks": []})
                self.assertEqual(repaired["included_scope"], original["included_scope"])
                self.assertEqual(restored, [{"field": "included_scope", "index": index}])
                self.assertEqual(planning_consistency.correction_findings(original, repaired, {"checks": []}), [])
        # A clause reworded while another is dropped comes back too, in place.
        reworded = {**original, "included_scope": ["Keep the widget docs and behavior."]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, reworded, {"checks": []})
        self.assertEqual(repaired["included_scope"], original["included_scope"])
        self.assertEqual(restored, [{"field": "included_scope", "index": 0}, {"field": "included_scope", "index": 1}])
        self.assertEqual(planning_consistency.correction_findings(original, repaired, {"checks": []}), [])
        # So does a dropped success criterion.
        criteria = _spec(success_criteria=["a", "b"])
        repaired, _ = planning_consistency.preserve_correction_authority(
            criteria, {**criteria, "success_criteria": ["a"]}, {"checks": []})
        self.assertEqual(repaired["success_criteria"], ["a", "b"])
        self.assertEqual(planning_consistency.correction_findings(criteria, repaired, {"checks": []}), [])

    def test_px07_correction_that_drops_and_rewords_scope_gets_the_original_back(self):
        # PX07 (2026-10-31): the correction dropped the ratchet clause and
        # reworded another clause no finding named, and was refused.
        scope = ["Extend the restore step in agentos/planning_consistency.py.",
                 "Keep the correction_findings refusal rules unchanged.",
                 "tests.test_structure_ratchet_lane passes on the candidate.",
                 "Add the replay tests to tests/test_planning_consistency.py."]
        original = _spec(included_scope=scope)
        revised = {**original, "included_scope": [
            scope[0], "Leave the correction_findings refusal rules as they are.", scope[3]]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, {"checks": []})
        self.assertEqual(repaired["included_scope"], scope)
        self.assertEqual(restored, [{"field": "included_scope", "index": 1}, {"field": "included_scope", "index": 2}])
        self.assertEqual(planning_consistency.correction_findings(original, repaired, {"checks": []}), [])

    def test_cli_smoke_correction_that_drops_its_bound_criterion_gets_it_back(self):
        # The correction added the smoke command and dropped the requirement
        # closure had bound to scope and criteria, with its row and mapping.
        bound = ("Run each command-line entry point this plan adds or changes (`agentos recall`) "
                 "once on synthetic input as a contained verification command.")
        unit = ["python3", "-m", "unittest", "tests.test_recall"]
        smoke = ["python3", "-m", "agentos", "recall", "--fixture", "tests/fixtures/recall.json"]
        original = _spec(
            included_scope=["agentos/recall.py gains the command", bound],
            success_criteria=["the command recalls a note", bound],
            verification_commands=[unit], criteria_coverage=[["the command recalls a note", bound]],
            criterion_obligations=[
                {"criterion": "the command recalls a note", "required": True, "required_proof_type": "command"},
                {"criterion": bound, "required": True, "required_proof_type": "command"}])
        revised = {**original, "included_scope": original["included_scope"][:1],
                   "success_criteria": original["success_criteria"][:1],
                   "verification_commands": [unit, smoke],
                   "criteria_coverage": [["the command recalls a note"], []],
                   "criterion_obligations": original["criterion_obligations"][:1]}
        readiness = {"checks": [{"id": "cli_smoke_coverage", "severity": "blocking",
                                 "evidence": {"entry_points": ["agentos recall"], "uncovered": ["agentos recall"]}}]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, readiness)
        for field in ("included_scope", "success_criteria", "criterion_obligations"):
            self.assertEqual(repaired[field], original[field], field)
        self.assertEqual(repaired["verification_commands"], [unit, smoke])
        self.assertEqual(repaired["criteria_coverage"], [original["criteria_coverage"][0], []])
        self.assertEqual(restored, [{"field": "included_scope", "index": 1}, {"field": "success_criteria", "index": 1}])
        self.assertEqual(planning_consistency.correction_findings(original, repaired, readiness), [])

    def test_correction_leaves_out_a_clause_or_criterion_readiness_named(self):
        external = "The master's external proof passes tests.test_planning_interview_host."
        original = _spec(writable_paths=["docs/widget.md", "docs/other.md"],
                         included_scope=["Keep its one listed files.", "Retain the exact existing behavior."],
                         success_criteria=["the widget section is documented", external, "b"])
        named = planning_consistency.findings(original)
        self.assertEqual({(row["code"], row["field"], row["index"]) for row in named},
                         {("planning.path_count_conflict", "included_scope", 0),
                          ("planning.proof_stage_missing", "success_criteria", 1)})
        readiness = {"checks": [{"id": "planning_consistency", "evidence": {
            "findings": named + [{"code": "criterion_proof.stage_invalid", "criterion": "b"}]}}]}
        revised = {**original, "included_scope": [], "success_criteria": ["the widget section is documented"]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, readiness)
        # Only the unnamed clause comes back; the named ones stay with correction_findings.
        self.assertEqual(repaired, {**revised, "included_scope": ["Retain the exact existing behavior."]})
        self.assertEqual(restored, [{"field": "included_scope", "index": 1}])
        refused = planning_consistency.correction_findings(original, repaired, readiness)
        self.assertEqual({row.get("clause", row.get("criterion")) for row in refused},
                         {"Keep its one listed files.", external, "b"})

    def test_correction_rekeys_obligations_of_a_restored_criterion(self):
        original = _spec(success_criteria=["git diff --check passes"],
                         criterion_obligations=[{"criterion": "git diff --check passes", "required": True}])
        revised = {**original, "success_criteria": ["The diff is clean"],
                   "criterion_obligations": [{"criterion": "The diff is clean", "required": True}]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, {"checks": []})
        self.assertEqual(repaired["success_criteria"], original["success_criteria"])
        self.assertEqual(repaired["criterion_obligations"], original["criterion_obligations"])
        self.assertEqual(restored, [{"field": "success_criteria", "index": 0}])

    def test_correction_of_one_finding_keeps_every_other_obligation_and_command(self):
        # 2026-11-19: two corrections repaired the finding they were shown but
        # dropped a kept criterion's obligation row and a closure-appended
        # command with no coverage row. Each was refused as
        # correction_not_preserved; a plain retry then planned a valid spec.
        unit = ["python3", "-m", "unittest", "tests.test_widget"]
        diff = ["git", "diff", "--check"]
        policy = ["python3", "-m", "unittest", "tests.test_policy", "tests.test_settings_page"]
        host = ["python3", "-m", "unittest", "tests.test_supervisor"]
        criteria = ["the widget section is documented", "the supervisor still starts",
                    "git diff --check passes"]
        rows = [{"criterion": criteria[0], "required": True, "required_proof_type": "command"},
                {"criterion": criteria[1], "required": True, "required_proof_type": "command",
                 "stage": "pre_landing", "environment": "host", "command": host}]
        original = _spec(writable_paths=["docs/widget.md", "docs/other.md"],
                         included_scope=["Keep its one listed files.", "Retain the exact existing behavior."],
                         success_criteria=criteria, verification_commands=[unit, diff, policy],
                         criteria_coverage=[[criteria[0]], [criteria[2]]], criterion_obligations=rows)
        named = planning_consistency.findings(original)
        self.assertEqual([(row["code"], row["field"], row["index"]) for row in named],
                         [("planning.path_count_conflict", "included_scope", 0)])
        readiness = {"checks": [{"id": "planning_consistency", "severity": "blocking",
                                 "evidence": {"findings": named}}]}
        fixed = "Keep the canonical writable_paths list."
        revised = {**original, "included_scope": [fixed, original["included_scope"][1]],
                   "verification_commands": [unit, diff], "criterion_obligations": rows[:1]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, readiness)
        self.assertEqual(repaired["included_scope"], [fixed, original["included_scope"][1]])
        self.assertEqual(repaired["success_criteria"], criteria)
        self.assertEqual(repaired["verification_commands"], [unit, diff, policy])
        self.assertEqual(repaired["criterion_obligations"], rows)
        self.assertEqual(restored, [{"field": "verification_commands", "command": policy},
                                    {"field": "criterion_obligations", "criterion": criteria[1]}])
        self.assertEqual(planning_consistency.correction_findings(original, repaired, readiness), [])

    def test_correction_leaves_an_unaccepted_driver_command_out(self):
        driver = ["python3", "tools/release_gate.py", "--focused"]
        original = _spec(verification_commands=[["git", "diff", "--check"], driver], criteria_coverage=[[], []])
        revised = {**original, "verification_commands": [["git", "diff", "--check"]], "criteria_coverage": [[]]}
        finding = next(row for row in preflight_verification(original["verification_commands"])
                       if row["code"] == "candidate_gate_driver")
        readiness = {"checks": [{"id": "canonical_preflight", "severity": "blocking", "evidence": [finding]}]}
        repaired, restored = planning_consistency.preserve_correction_authority(
            original, revised, readiness, retained_contracts=())
        self.assertEqual(repaired["verification_commands"], [["git", "diff", "--check"]])
        self.assertEqual(restored, [])
        # Without the independent floor the gate would refuse the removal, so
        # the command comes back instead.
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, readiness)
        self.assertEqual(repaired["verification_commands"], original["verification_commands"])
        self.assertEqual(restored, [{"field": "verification_commands", "command": driver}])

    def test_correction_restores_a_dropped_criterion_but_keeps_an_added_clause(self):
        original = _spec(success_criteria=["a", "b"])
        revised = {**original, "success_criteria": ["a"]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, {"checks": []})
        self.assertEqual(repaired["success_criteria"], ["a", "b"])
        self.assertEqual(restored, [{"field": "success_criteria", "index": 1}])
        self.assertEqual(planning_consistency.correction_findings(original, repaired, {"checks": []}), [])
        # A model-added clause with no original counterpart stays, and is refused.
        added = "Also change unrelated behavior."
        revised = {**original, "included_scope": [*original["included_scope"], added]}
        repaired, restored = planning_consistency.preserve_correction_authority(original, revised, {"checks": []})
        self.assertEqual((repaired, restored), (revised, []))
        refused = planning_consistency.correction_findings(original, repaired, {"checks": []})
        self.assertEqual([row.get("added_clause") for row in refused], [added])


class ReadinessRepairAndFieldQuestionTest(NativeGraphCase):
    """Readiness blocks code can repair, or the model can fix one clause at a time."""
    def setUp(self):
        super().setUp()
        submit_spec_fixture.set_up_submit_spec(self)
    fixture = PlanningApprovalReplayTest.fixture
    correction_events = PlanningApprovalReplayTest.correction_events

    PATHS = ["docs/widget.md", "tools/slopcheck_baselines.json"]
    RATCHET = ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]
    DIFF = list(spec_gate.DIFF_CHECK)
    CORPUS = ["python3", "-m", "unittest", "tests.test_corpus"]
    LIVE = "The widget appears on the deployed build."
    FIXED = "The widget section names the keyboard shortcut."

    def start(self, broken, *replies):
        self.transport = ScriptedOracleTransport([broken, *replies])
        planner = Planner(self.graph, {"codex": self.transport, "claude": self.transport}, {"codex", "claude"})
        self.verdicts = []
        real = Planner._readiness_verdict

        def observe(planner, payload, parsed):
            verdict = real(planner, payload, parsed)
            self.verdicts.append(verdict)
            return verdict
        # Planned off a Mac: the pinned modules cannot run in a Linux check cell.
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=PINNED_WITH_CORPUS), \
                mock.patch.object(Planner, "_readiness_verdict", autospec=True, side_effect=observe):
            return planner.start(idea_text="Repair only approved scope.", repo_root=str(self.repo),
                                 engine="codex", execution_engine="claude", review_engine="codex")

    def blocking(self, verdict):
        return [check["id"] for check in verdict["checks"] if check["severity"] == "blocking"]

    def field_events(self):
        return [node.payload for node in self.graph.nodes_of_type("Event")
                if node.payload.get("kind") == "oracle.field_correction"]

    def test_a_whole_mac_pinned_module_becomes_host_proof_without_a_model_turn(self):
        self.fixture([*self.PATHS, "tests/test_corpus.py"])
        moved = "the corpus index lists the widget"
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=["the widget section is documented", moved],
            verification_commands=[["python3", "-c", "print('ok')"], self.CORPUS, self.RATCHET],
            criteria_coverage=[["the widget section is documented"], [moved], []]))
        view = self.start(broken)
        # Closure places the proof before readiness, so no verdict blocks on it.
        self.assertEqual(self.blocking(self.verdicts[0]), [])
        self.assertEqual(len(self.transport.prompts), 1, "no correction prompt")
        self.assertEqual((self.correction_events(), self.field_events()), ([], []))
        self.assertEqual(view["state"], "SPEC_READY")
        mission = view["mission"]
        self.assertFalse(any(spec_gate._command_exercises(command, "tests.test_corpus")
                             for command in mission["verification_commands"]))
        self.assertEqual(len(mission["criteria_coverage"]), len(mission["verification_commands"]))
        self.assertFalse(any(moved in row for row in mission["criteria_coverage"]))
        generated = "Required host proof passes on the exact candidate: python3 -m unittest tests.test_corpus"
        self.assertIn(generated, mission["success_criteria"])
        rows = {row["criterion"]: row for row in mission["criterion_obligations"] if row.get("command") == self.CORPUS}
        self.assertEqual(set(rows), {generated, moved})
        for row in rows.values():
            self.assertEqual((row["stage"], row["environment"], row["required"], row["required_proof_type"]),
                             ("pre_landing", "host", True, "command"))
        repair = next(row for row in view["planning_readiness_repairs"] if row["check"] == "mac_pinned_verification")
        self.assertEqual(repair, {"check": "mac_pinned_verification", "host_proof_modules": ["tests.test_corpus"],
                                  "dropped_verification_commands": [self.CORPUS], "moved_criteria": [moved]})
        self.assertEqual(mission["planning_readiness_repairs"], view["planning_readiness_repairs"])

    def test_mac_pinned_repair_keeps_the_rest_of_a_mixed_command(self):
        payload = _spec(success_criteria=["a"], criteria_coverage=[["a"]], verification_commands=[
            ["python3", "-m", "unittest", "tests.test_feature", "tests.test_corpus", "-v"]])
        blocked = {"checks": [{"id": "mac_pinned_verification", "severity": "blocking",
                               "evidence": [{"command_index": 0, "modules": ["tests.test_corpus"]}]}]}
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=PINNED_WITH_CORPUS):
            self.assertIsNone(planning_consistency.mac_pinned_repair(payload, {"checks": []}))
            repaired, record = planning_consistency.mac_pinned_repair(payload, blocked)
        self.assertEqual(repaired["verification_commands"], [["python3", "-m", "unittest", "tests.test_feature", "-v"]])
        self.assertEqual(repaired["criteria_coverage"], [["a"]])
        self.assertEqual(record["moved_criteria"], [])
        self.assertEqual(record["dropped_verification_commands"], [])
        self.assertEqual([row["command"] for row in repaired["criterion_obligations"]], [self.CORPUS])
        self.assertEqual(payload["verification_commands"][0][-2:], ["tests.test_corpus", "-v"], "input unchanged")

    HOST = ["python3", "-m", "unittest", "tests.test_planning_interview_host"]

    def obligation(self, criterion, command):
        return {"criterion": criterion, "required_proof_type": "command", "required": True,
                "stage": "pre_landing", "environment": "host", "command": command}

    def test_host_proof_form_repair_writes_the_exact_command_once(self):
        criterion = "the widget section is documented"
        cases = {"one string": " ".join(self.HOST), "class selection": [*self.HOST[:3], f"{self.HOST[3]}.HostTest"],
                 "file path": ["python3", "-m", "pytest", "tests/test_planning_interview_host.py"]}
        for name, command in cases.items():
            for form in ("list", "mapping"):
                with self.subTest(name, form=form):
                    row = self.obligation(criterion, command)
                    rows = [row] if form == "list" else {criterion: {k: v for k, v in row.items() if k != "criterion"}}
                    payload = _spec(success_criteria=[criterion], criterion_obligations=rows)
                    blocked = {"checks": [{"id": "planning_consistency", "severity": "blocking",
                                           "evidence": {"findings": proof_stages.authored_findings(payload)}}]}
                    self.assertEqual([row["message"] for row in blocked["checks"][0]["evidence"]["findings"]],
                                     [planning_consistency.HOST_FORM_MESSAGE])
                    repaired, record = planning_consistency.host_proof_form_repair(payload, blocked)
                    self.assertEqual(repaired["criterion_obligations"], [self.obligation(criterion, self.HOST)])
                    self.assertEqual(record, {"check": "host_proof_form", "rewritten": [
                        {"criterion": criterion, "authored": command, "canonical": self.HOST}]})
                    self.assertEqual(proof_stages.authored_findings(repaired), [])
                    self.assertIsNone(planning_consistency.host_proof_form_repair(repaired, blocked), "idempotent")
                    self.assertEqual(payload["criterion_obligations"], rows, "input unchanged")

    def test_host_proof_form_repair_leaves_a_command_without_a_module_blocked(self):
        criterion = "the widget section is documented"
        payload = _spec(success_criteria=[criterion], criterion_obligations=[
            self.obligation(criterion, ["python3", "tools/release_gate.py", "--focused"])])
        blocked = {"checks": [{"id": "planning_consistency", "severity": "blocking",
                               "evidence": {"findings": proof_stages.authored_findings(payload)}}]}
        self.assertIsNone(planning_consistency.host_proof_form_repair(payload, blocked))
        self.assertIsNone(planning_consistency.host_proof_form_repair(payload, {"checks": []}))
        warned = {"checks": [{**blocked["checks"][0], "severity": "warning"}]}
        self.assertIsNone(planning_consistency.host_proof_form_repair(
            _spec(success_criteria=[criterion], criterion_obligations=[self.obligation(criterion, " ".join(self.HOST))]),
            warned), "only a blocking finding authorizes the repair")

    def test_criterion_name_repair_names_each_criterion_exactly_once(self):
        from agentos import criterion_proof
        criteria = ["the widget section is documented", "the widget wording stays plain and short"]
        row = {"required_proof_type": "review", "required": True}
        payload = _spec(success_criteria=criteria, criterion_obligations=[
            {"criterion": "The widget section is documented.", **row},
            {"criterion": "  the widget   wording stays plain…", **row},
            {"criterion": "  the widget   wording stays plain…", **row}])
        blocked = {"checks": [{"id": "canonical_preflight", "severity": "blocking",
                               "evidence": criterion_proof.authored_findings(payload)}]}
        self.assertIn(planning_consistency.CRITERION_NAME_MESSAGE,
                      [row["message"] for row in blocked["checks"][0]["evidence"]])
        repaired, record = planning_consistency.criterion_name_repair(payload, blocked)
        self.assertEqual(repaired["criterion_obligations"], [{"criterion": text, **row} for text in criteria])
        self.assertEqual(record["dropped_duplicate_rows"], 1)
        self.assertEqual([entry["criterion"] for entry in record["renamed"]], [criteria[0], criteria[1], criteria[1]])
        self.assertEqual(criterion_proof.authored_findings(repaired), [])
        self.assertIsNone(planning_consistency.criterion_name_repair(repaired, blocked), "idempotent")

    def test_criterion_name_repair_leaves_an_unknown_or_ambiguous_name_blocked(self):
        from agentos import criterion_proof
        criteria = ["the widget is documented", "The widget is documented!"]
        for name, rows in {
                "unknown": [{"criterion": "a criterion the plan dropped", "required_proof_type": "review"}],
                "ambiguous": [{"criterion": "the widget is…", "required_proof_type": "review"}],
                "same criterion, other terms": [{"criterion": criteria[0], "required_proof_type": "review"},
                                                {"criterion": criteria[0], "required_proof_type": "command"}]}.items():
            with self.subTest(name):
                payload = _spec(success_criteria=criteria, criterion_obligations=rows)
                findings = criterion_proof.authored_findings(payload)
                self.assertIn(planning_consistency.CRITERION_NAME_MESSAGE, [row["message"] for row in findings])
                blocked = {"checks": [{"id": "canonical_preflight", "severity": "blocking", "evidence": findings}]}
                self.assertIsNone(planning_consistency.criterion_name_repair(payload, blocked))

    def test_both_remedies_clear_readiness_without_a_model_turn(self):
        self.fixture([*self.PATHS, "tests/test_planning_interview_host.py"])
        criteria = ["the widget section is documented", "the widget section is reviewed"]
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=criteria,
            verification_commands=[self.RATCHET, self.DIFF], criteria_coverage=[[], []],
            criterion_obligations=[self.obligation(criteria[0], " ".join(self.HOST)),
                                   {"criterion": "The widget section is reviewed.", "required": True,
                                    "required_proof_type": "review"}]))
        view = self.start(broken, self.message("unused"))
        self.assertEqual(len(self.transport.prompts), 1, "no correction prompt")
        self.assertEqual(self.correction_events(), [])
        self.assertEqual(self.blocking(self.verdicts[0]), ["planning_consistency", "canonical_preflight"])
        self.assertEqual(view["state"], "SPEC_READY")
        rows = {row["criterion"]: row for row in view["mission"]["criterion_obligations"]}
        self.assertEqual(rows[criteria[0]]["command"], self.HOST)
        self.assertEqual(rows[criteria[1]]["required_proof_type"], "review")
        checks = [row["check"] for row in view["mission"]["planning_readiness_repairs"]]
        self.assertIn("host_proof_form", checks)
        self.assertIn("criterion_proof_names", checks)

    HISTORY = "docs/widget.md exists at the base commit."

    def test_git_history_repair_appends_the_named_listing_once(self):
        base = "a" * 40
        listing = ["git", "ls-tree", "-r", "--name-only", base, "--", "docs/widget.md"]
        payload = _spec(success_criteria=["the widget section is documented", self.HISTORY],
                        criteria_coverage=[["the widget section is documented"]],
                        repository={"base_commit": base})
        [check] = [check for check in spec_gate.evaluate(payload, mission_id="", preflight_findings=[])["checks"]
                   if check["id"] == "git_history_reference"]
        self.assertEqual((check["severity"], check["command"]), ("blocking", listing))
        blocked = {"checks": [check]}
        repaired, record = planning_consistency.git_history_repair(payload, blocked)
        self.assertEqual(repaired["verification_commands"], [*payload["verification_commands"], listing])
        self.assertEqual(repaired["criteria_coverage"], [*payload["criteria_coverage"], [self.HISTORY]])
        self.assertEqual(record, {"check": "git_history_reference", "added_verification_commands": [listing]})
        self.assertEqual(spec_gate._git_history_reference(repaired)["severity"], "none")
        self.assertIsNone(planning_consistency.git_history_repair(repaired, blocked), "idempotent")
        self.assertEqual(payload["verification_commands"], [["python3", "-c", "print('ok')"]], "input unchanged")
        self.assertIsNone(planning_consistency.git_history_repair(payload, {"checks": []}))
        self.assertIsNone(planning_consistency.git_history_repair(
            payload, {"checks": [{**check, "severity": "warning"}]}), "only a blocking finding repairs")

    def test_git_history_repair_leaves_a_criterion_without_a_path_blocked(self):
        for name, criteria, base in (
                ("no path", ["Every repository path named in the document exists at the base commit"], "a" * 40),
                ("one of two without a path", [self.HISTORY, "the widget is unchanged from the base"], "a" * 40),
                ("no full base commit", [self.HISTORY], "main")):
            with self.subTest(name):
                payload = _spec(success_criteria=criteria, repository={"base_commit": base})
                verdict = spec_gate.evaluate(payload, mission_id="", preflight_findings=[])
                [check] = [check for check in verdict["checks"] if check["id"] == "git_history_reference"]
                self.assertEqual(check["severity"], "blocking")
                self.assertNotIn("command", check)
                self.assertIsNone(planning_consistency.git_history_repair(payload, verdict))
                self.assertFalse(verdict["ready"])

    def test_a_git_history_finding_clears_without_a_model_turn(self):
        self.fixture(self.PATHS)
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=["the widget section is documented", self.HISTORY],
            verification_commands=[["python3", "-c", "print('ok')"], self.RATCHET, self.DIFF],
            criteria_coverage=[["the widget section is documented"], [], []]))
        view = self.start(broken, self.message("unused"))
        self.assertEqual(len(self.transport.prompts), 1, "no correction prompt")
        self.assertEqual(self.correction_events(), [])
        self.assertIn("git_history_reference", self.blocking(self.verdicts[0]))
        self.assertEqual(view["state"], "SPEC_READY")
        listing = ["git", "ls-tree", "-r", "--name-only", self.head, "--", "docs/widget.md"]
        self.assertIn(listing, view["mission"]["verification_commands"])
        self.assertIn({"check": "git_history_reference", "added_verification_commands": [listing]},
                      view["mission"]["planning_readiness_repairs"])

    CLAIM = "python3 -m unittest tests.test_planning_interview_host -v passes"

    def claim_proposal(self):
        """A proposal whose test-pass claim names a gate-only module no command runs."""
        self.fixture([*self.PATHS, "tests/test_planning_interview_host.py"])
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=["the widget section is documented", self.CLAIM],
            verification_commands=[["python3", "-c", "print('ok')"], self.RATCHET, self.DIFF],
            criteria_coverage=[["the widget section is documented"], [], []]))
        return broken

    def assert_blocked_only_by_the_claim(self, verdict):
        """Both checks that block report the one missing host proof of the claim."""
        self.assertEqual(self.blocking(verdict), ["canonical_preflight", "unconfirmable_criteria"])
        checks = {check["id"]: check["evidence"] for check in verdict["checks"]}
        self.assertEqual([(row["code"], row["criterion"]) for row in checks["canonical_preflight"]],
                         [("gate_only_module_proof_gap", self.CLAIM)])
        self.assertEqual(checks["unconfirmable_criteria"], [{
            "criterion": self.CLAIM, "reason": "host_only_test_claim", "module": "tests.test_planning_interview_host"}])

    def test_a_named_module_pass_claim_clears_without_a_model_turn(self):
        view = self.start(self.claim_proposal(), self.message("unused"))
        self.assert_blocked_only_by_the_claim(self.verdicts[0])
        self.assertEqual(len(self.transport.prompts), 1, "no correction prompt")
        self.assertEqual((self.correction_events(), self.field_events()), ([], []))
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertIn(self.obligation(self.CLAIM, self.HOST), view["mission"]["criterion_obligations"])
        self.assertIn({"check": "host_only_test_claim", "bound_host_proofs": [
            {"criterion": self.CLAIM, "command": self.HOST}]}, view["mission"]["planning_readiness_repairs"])
        self.assertEqual(view["mission"]["verification_commands"][:3],
                         [["python3", "-c", "print('ok')"], self.RATCHET, self.DIFF], "no command moved or dropped")

    def test_host_test_claim_repair_binds_the_module_and_the_plan_is_ready(self):
        view = self.start(self.claim_proposal(), self.message("unused"))
        # The published plan, with the claim's host row taken back off.
        blocked_plan = {**view["mission"], "criterion_obligations": [
            row for row in view["mission"]["criterion_obligations"] if row.get("criterion") != self.CLAIM]}
        verdict = spec_gate.evaluate(blocked_plan, mission_id="", graph=self.graph)
        self.assert_blocked_only_by_the_claim(verdict)
        repaired, record = planning_consistency.host_test_claim_repair(blocked_plan, verdict)
        [row] = [row for row in repaired["criterion_obligations"] if row.get("criterion") == self.CLAIM]
        self.assertEqual((row["stage"], row["environment"], row["required"], row["required_proof_type"], row["command"]),
                         ("pre_landing", "host", True, "command", self.HOST))
        self.assertEqual(record, {"check": "host_only_test_claim",
                                  "bound_host_proofs": [{"criterion": self.CLAIM, "command": self.HOST}]})
        self.assertEqual(repaired["verification_commands"], blocked_plan["verification_commands"])
        self.assertEqual(repaired["success_criteria"], blocked_plan["success_criteria"])
        self.assertTrue(spec_gate.evaluate(repaired, mission_id="", graph=self.graph)["ready"])
        self.assertIsNone(planning_consistency.host_test_claim_repair(repaired, verdict), "idempotent on its output")
        self.assertNotIn(self.CLAIM, [row.get("criterion") for row in blocked_plan["criterion_obligations"]],
                         "input unchanged")

    def test_host_test_claim_repair_binds_every_module_one_criterion_names_to_one_row(self):
        claim = "tests/test_alpha.py and tests/test_beta.py pass"
        payload = _spec(success_criteria=["the widget section is documented", claim])
        blocked = {"checks": [{"id": "unconfirmable_criteria", "severity": "blocking", "evidence": [
            {"criterion": claim, "reason": "host_only_test_claim", "module": module}
            for module in ("tests.test_alpha", "tests.test_beta")]}]}
        repaired, record = planning_consistency.host_test_claim_repair(payload, blocked)
        command = ["python3", "-m", "unittest", "tests.test_alpha", "tests.test_beta"]
        self.assertEqual(repaired["criterion_obligations"], [self.obligation(claim, command)])
        self.assertEqual(record["bound_host_proofs"], [{"criterion": claim, "command": command}])

    def test_host_test_claim_repair_leaves_other_findings_for_the_correction_turn(self):
        generic = "the existing preflight tests still pass"
        named = "tests/test_other.py passes."
        cases = {
            "names no module": (_spec(success_criteria=[generic]), {"checks": [{
                "id": "unconfirmable_criteria", "severity": "blocking", "evidence": [{
                    "criterion": generic, "reason": "host_only_test_claim",
                    "modules": ["tests.test_verification_preflight"]}]}]}),
            "no blocking finding": (_spec(success_criteria=[named]), {"checks": [{
                "id": "unconfirmable_criteria", "severity": "warning", "evidence": [{
                    "criterion": named, "reason": "host_only_test_claim", "module": "tests.test_other"}]}]}),
            "no unconfirmable check": (_spec(success_criteria=[named]), {"checks": []}),
            "already staged on host": (_spec(success_criteria=[named], criterion_obligations=[
                self.obligation(named, ["python3", "-m", "unittest", "tests.test_feature"])]), {"checks": [{
                    "id": "unconfirmable_criteria", "severity": "blocking", "evidence": [{
                        "criterion": named, "reason": "host_only_test_claim", "module": "tests.test_other"}]}]}),
            "other reason": (_spec(success_criteria=[named]), {"checks": [{
                "id": "unconfirmable_criteria", "severity": "blocking", "evidence": [{
                    "criterion": named, "reason": "test_impact_plan"}]}]})}
        for name, (payload, readiness) in cases.items():
            with self.subTest(name):
                before = deepcopy(payload)
                self.assertIsNone(planning_consistency.host_test_claim_repair(payload, readiness))
                self.assertEqual(payload, before, "plan unchanged")

    GENERIC = "the existing policy tests still pass"
    POLICY_PROOF = "tests.test_policy passes on the host."
    POLICY_HOST = ["python3", "-m", "unittest", "tests.test_policy"]

    def generic_claim_proposal(self):
        """A proposal whose generic test-pass claim only a test_policy host proof would run."""
        self.fixture([*self.PATHS, "tests/test_policy.py"])
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=["the widget section is documented", self.GENERIC,
                                                         self.POLICY_PROOF],
            verification_commands=[["python3", "-c", "print('ok')"], self.RATCHET, self.DIFF],
            criteria_coverage=[["the widget section is documented"], [], []],
            criterion_obligations=[self.obligation(self.POLICY_PROOF, self.POLICY_HOST)]))
        return broken

    def assert_blocked_only_by_the_generic_claim(self, verdict):
        self.assertEqual(self.blocking(verdict), ["unconfirmable_criteria"])
        [check] = [check for check in verdict["checks"] if check["id"] == "unconfirmable_criteria"]
        self.assertEqual(check["evidence"], [{
            "criterion": self.GENERIC, "reason": "host_only_test_claim", "modules": ["tests.test_policy"]}])

    def test_a_generic_policy_pass_claim_clears_without_a_model_turn(self):
        view = self.start(self.generic_claim_proposal(), self.message("unused"))
        self.assert_blocked_only_by_the_generic_claim(self.verdicts[0])
        self.assertEqual(len(self.transport.prompts), 1, "no correction prompt")
        self.assertEqual((self.correction_events(), self.field_events()), ([], []))
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertIn(self.obligation(self.GENERIC, self.POLICY_HOST), view["mission"]["criterion_obligations"])
        self.assertIn({"check": "generic_host_test_claim", "bound_host_proofs": [
            {"criterion": self.GENERIC, "command": self.POLICY_HOST}]}, view["mission"]["planning_readiness_repairs"])

    def test_generic_host_test_claim_repair_binds_the_one_module_and_the_plan_is_ready(self):
        view = self.start(self.generic_claim_proposal(), self.message("unused"))
        # The published plan, with the generic claim's host row taken back off.
        blocked_plan = {**view["mission"], "criterion_obligations": [
            row for row in view["mission"]["criterion_obligations"] if row.get("criterion") != self.GENERIC]}
        verdict = spec_gate.evaluate(blocked_plan, mission_id="", graph=self.graph)
        self.assert_blocked_only_by_the_generic_claim(verdict)
        self.assertIsNone(planning_consistency.host_test_claim_repair(blocked_plan, verdict), "not a named claim")
        repaired, record = planning_consistency.generic_host_test_claim_repair(blocked_plan, verdict)
        [row] = [row for row in repaired["criterion_obligations"] if row.get("criterion") == self.GENERIC]
        self.assertEqual(row, self.obligation(self.GENERIC, self.POLICY_HOST))
        self.assertEqual(record, {"check": "generic_host_test_claim",
                                  "bound_host_proofs": [{"criterion": self.GENERIC, "command": self.POLICY_HOST}]})
        for field in ("verification_commands", "success_criteria", "criteria_coverage"):
            self.assertEqual(repaired[field], blocked_plan[field], field)
        self.assertTrue(spec_gate.evaluate(repaired, mission_id="", graph=self.graph)["ready"])
        self.assertIsNone(planning_consistency.generic_host_test_claim_repair(repaired, verdict),
                          "None on its own output")
        self.assertNotIn(self.GENERIC, [row.get("criterion") for row in blocked_plan["criterion_obligations"]],
                         "input unchanged")

    def generic_case(self, criterion=GENERIC, modules=("tests.test_policy",), *, writable=None, extra=()):
        payload = _spec(success_criteria=[criterion], writable_paths=writable or ["docs/widget.md"],
                        repository={"root": str(self.repo)})
        readiness = {"checks": [{"id": "unconfirmable_criteria", "severity": "blocking", "evidence": [
            {"criterion": criterion, "reason": "host_only_test_claim", "modules": list(modules)}]}, *extra]}
        return payload, readiness

    def test_generic_host_test_claim_repair_names_the_module_by_a_writable_path(self):
        self.fixture([*self.PATHS, "tests/test_policy.py", "tests/test_policy_store.py"])
        unnamed = "the existing tests still pass"
        for writable in (["tests/test_policy.py"], ["agentos/policy.py"]):
            with self.subTest(writable=writable):
                repaired, record = planning_consistency.generic_host_test_claim_repair(
                    *self.generic_case(unnamed, writable=writable))
                self.assertEqual(repaired["criterion_obligations"], [self.obligation(unnamed, self.POLICY_HOST)])
                self.assertEqual(record["bound_host_proofs"], [{"criterion": unnamed, "command": self.POLICY_HOST}])
        store = ["python3", "-m", "unittest", "tests.test_policy_store"]
        repaired, _ = planning_consistency.generic_host_test_claim_repair(
            *self.generic_case("the policy store tests still pass", ["tests.test_policy_store"]))
        self.assertEqual(repaired["criterion_obligations"],
                         [self.obligation("the policy store tests still pass", store)], "underscores match as spaces")

    def test_generic_host_test_claim_repair_leaves_ambiguous_claims_blocked(self):
        self.fixture([*self.PATHS, "tests/test_policy.py", "tests/test_other.py"])
        canonical = {"id": "canonical_preflight", "severity": "blocking", "evidence": []}
        payload, named = self.generic_case()
        named["checks"][0]["evidence"] = [{
            "criterion": self.GENERIC, "reason": "host_only_test_claim", "module": "tests.test_policy"}]
        cases = {
            "another check also blocks": self.generic_case(extra=[canonical]),
            "two modules": self.generic_case(modules=("tests.test_policy", "tests.test_other")),
            "not in canonical_lanes": self.generic_case("the existing unlisted tests still pass",
                                                        ("tests.test_unlisted",)),
            "no landing host can run it": self.generic_case(),
            "neither the criterion nor writable_paths name it": self.generic_case(
                "the existing preflight tests still pass"),
            "a named-module finding": (payload, named),
        }
        for name, (payload, readiness) in cases.items():
            with self.subTest(name):
                before = deepcopy(payload)
                limits = ({"test_policy": {"hosts": ["deploy_gate"], "reason": "no landing host"}}
                          if name == "no landing host can run it" else {})
                with mock.patch.object(proof_stages, "landing_capabilities", return_value=limits):
                    self.assertIsNone(planning_consistency.generic_host_test_claim_repair(payload, readiness))
                self.assertEqual(payload, before, "plan unchanged")
        with mock.patch.object(proof_stages, "landing_capabilities", return_value={}):
            self.assertIsNotNone(planning_consistency.generic_host_test_claim_repair(*self.generic_case()),
                                 "the same claim binds when nothing else stands in the way")

    def lint_proposal(self):
        self.fixture(self.PATHS)
        criteria = ["the widget section is documented", "the widget wording stays plain", self.LIVE]
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=self.PATHS, success_criteria=criteria,
            verification_commands=[["python3", "-c", "print('ok')"], self.RATCHET, self.DIFF],
            criteria_coverage=[[criteria[0], self.LIVE], [], []],
            criterion_obligations=[{"criterion": self.LIVE, "required": True, "required_proof_type": "command",
                                    "stage": "candidate", "environment": "contained", "command": None}]))
        return broken

    def message(self, text):
        return {"kind": "message", "text": text, "sense": None, "mission": None}

    def assert_only_criterion_two_changed(self, broken, mission):
        original = broken["mission"]
        self.assertEqual(mission["success_criteria"][:3], [*original["success_criteria"][:2], self.FIXED])
        self.assertEqual(mission["criteria_coverage"], [[original["success_criteria"][0], self.FIXED], [], []])
        self.assertEqual(mission["criterion_obligations"], [{**original["criterion_obligations"][0],
                                                            "criterion": self.FIXED}])
        for field in ("goal", "outcome", "why", "included_scope", "excluded_scope", "writable_paths",
                      "verification_commands", "risks", "network"):
            self.assertEqual(mission[field], original[field], field)

    def test_a_spec_lint_block_asks_only_about_its_one_criterion(self):
        broken = self.lint_proposal()
        view = self.start(broken, self.message(self.FIXED))
        self.assertEqual(self.blocking(self.verdicts[0]), ["spec_lint"])
        self.assertEqual(len(self.transport.prompts), 2, "exactly one correction prompt")
        prompt = self.transport.prompts[1]
        self.assertIn("success_criteria[2]", prompt)
        self.assertIn(self.LIVE, prompt)
        for other in broken["mission"]["success_criteria"][:2]:
            self.assertNotIn(other, prompt)
        self.assertEqual(self.correction_events(), [], "no whole-proposal correction")
        event, = self.field_events()
        self.assertEqual((event["field"], event["index"], event["accepted"], event["reply_kind"]),
                         ("success_criteria", 2, True, "message"))
        self.assertEqual(event["prompt_ref"]["template"]["id"], "oracle.field_correction")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assert_only_criterion_two_changed(broken, view["mission"])

    def test_the_splice_changes_only_the_asked_entry_and_its_own_rows(self):
        original = self.lint_proposal()["mission"]
        readiness = spec_gate.evaluate(
            {**original, "repository": {"root": str(self.repo), "base_commit": self.head}},
            mission_id="fixture", preflight_findings=[])
        question, = planning_consistency.field_questions(original, readiness)
        self.assertEqual((question["field"], question["index"], question["text"]),
                         ("success_criteria", 2, self.LIVE))
        spliced = planning_consistency.splice_field_answer(original, question, self.FIXED)
        changed = {key for key in set(original) | set(spliced) if original.get(key) != spliced.get(key)}
        self.assertEqual(changed, {"success_criteria", "criteria_coverage", "criterion_obligations"})
        self.assert_only_criterion_two_changed({"mission": original}, spliced)
        with self.assertRaises(ValueError):
            planning_consistency.splice_field_answer(spliced, question, self.FIXED)
        # Another blocking check keeps the whole-proposal correction path.
        mixed = {"checks": [*readiness["checks"], {"id": "test_lane_registration", "severity": "blocking"}]}
        self.assertEqual(planning_consistency.field_questions(original, mixed), [])

    def test_a_reply_that_still_fails_spec_lint_is_refused_without_a_second_prompt(self):
        broken = self.lint_proposal()
        with self.assertRaisesRegex(OracleError, "oracle.spec_readiness_blocked") as raised:
            self.start(broken, self.message("The widget appears after deploy."), self.message("unused"))
        self.assertEqual(len(self.transport.prompts), 2, "no second correction prompt")
        self.assertNotIn("planning.correction_not_preserved", json.dumps(raised.exception.detail, default=str))
        self.assertEqual(self.blocking(self.verdicts[-1]), ["spec_lint"])
        self.assertEqual(self.correction_events(), [])
        self.assertEqual(self.graph.nodes_of_type("Mission"), [])

    def test_a_full_proposal_reply_changes_only_the_asked_criterion(self):
        broken = self.lint_proposal()
        rewrite = deepcopy(broken)
        rewrite["mission"].update(goal="Rewritten goal", included_scope=["Rewritten scope."],
                                  writable_paths=[*self.PATHS, "docs/extra.md"])
        rewrite["mission"]["success_criteria"] = ["Rewritten first.", "Rewritten second.", self.FIXED]
        view = self.start(broken, rewrite, self.message("unused"))
        self.assertEqual(len(self.transport.prompts), 2, "no second correction prompt")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertNotIn("planning.correction_not_preserved", json.dumps(view, default=str))
        self.assert_only_criterion_two_changed(broken, view["mission"])
        self.assertEqual(self.field_events()[0]["reply_kind"], "proposal")


class PlanningMechanicsTest(NativeGraphCase):
    """Agent OS fills a proposal's mechanical fields from its writable paths."""
    def setUp(self):
        super().setUp()
        submit_spec_fixture.set_up_submit_spec(self)

    RATCHET = ["python3", "-m", "unittest", spec_gate.RATCHET_LANE]
    DIFF = list(spec_gate.DIFF_CHECK)
    CORPUS = ["python3", "-m", "unittest", "tests.test_corpus"]
    PASSING = "import unittest\n\n\nclass {name}(unittest.TestCase):\n    def test_it(self):\n        pass\n"
    CORPUS_TESTS = PASSING.format(name="CorpusIndexTest") + "\n\n" + PASSING.format(name="CorpusSandboxTest")

    def repository(self, files, *, hotspots=(), focus=None, advance_origin=False):
        """Commit the fixture; optionally move origin/main one commit past HEAD."""
        for path, text in files.items():
            (self.repo / path).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / path).write_text(text)
        (self.repo / "tools").mkdir(exist_ok=True)
        (self.repo / spec_gate.SLOPCHECK_BASELINES).write_text(json.dumps(
            {"ceilings": {"hotspots": {path: {"loc": 1} for path in hotspots}}}))
        (self.repo / "tests").mkdir(exist_ok=True)
        (self.repo / spec_gate.GATE_MANIFEST).write_text(json.dumps({"canonical_lanes": [[
            Path(path).stem for path in files if path.startswith("tests/test_")]], "hermetic_modules": []}))
        if focus:
            (self.repo / "agentos").mkdir(exist_ok=True)
            (self.repo / "agentos/architecture_modules.json").write_text(json.dumps({"modules": [
                {"path": path, "focused_test_modules": modules} for path, modules in focus.items()]}))
        git(self.repo, "add", "-A")
        git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "mechanics fixture")
        git(self.repo, "remote", "add", "origin", "https://github.com/btmerr/agent-os-v1.git")
        self.head = self.origin = git(self.repo, "rev-parse", "HEAD")
        if advance_origin:
            (self.repo / "README.md").write_text("merged elsewhere\n")
            git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "origin moved")
            self.origin = git(self.repo, "rev-parse", "HEAD")
            git(self.repo, "reset", "-q", "--hard", self.head)
        git(self.repo, "update-ref", "refs/remotes/origin/main", self.origin)

    def start(self, broken, *, pinned=frozenset()):
        transport = ScriptedOracleTransport([broken])
        planner = Planner(self.graph, {"codex": transport, "claude": transport}, {"codex", "claude"})
        self.verdicts = []
        real = Planner._readiness_verdict

        def observe(planner, payload, parsed):
            verdict = real(planner, payload, parsed)
            self.verdicts.append(verdict)
            return verdict
        # The observation never fetches, and its worktree stays in the fixture.
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=pinned), \
                mock.patch.object(Planner, "_readiness_verdict", autospec=True, side_effect=observe), \
                mock.patch.object(Planner, "_observe_origin_main", side_effect=Planner._origin_main_commit), \
                mock.patch("agentos.oracle.planner.tempfile.gettempdir", return_value=str(self.repo.parent)):
            view = planner.start(idea_text="Repair only approved scope.", repo_root=str(self.repo),
                                 engine="codex", execution_engine="claude", review_engine="codex")
        self.assertEqual(len(transport.prompts), 1, "no correction turn")
        self.assertEqual(view["state"], "SPEC_READY")
        self.assertTrue(self.verdicts[0]["ready"], self.verdicts[0]["corrective_reply"])
        return view

    @staticmethod
    def checks(view):
        return [row["check"] for row in view["planning_readiness_repairs"]]

    def test_spec_gate_proposal_without_commands_gains_mechanics_on_the_observed_base(self):
        self.repository({"agentos/spec_gate.py": "", "tests/test_spec_gate.py": self.PASSING.format(name="GateTest")},
                        hotspots=["agentos/spec_gate.py"], focus={"agentos/spec_gate.py": ["test_spec_gate"]},
                        advance_origin=True)
        broken = proposal("Fill readiness mechanics")
        broken["mission"].update(writable_paths=["agentos/spec_gate.py"], verification_commands=[])
        authored = deepcopy(broken["mission"])
        view = self.start(broken)
        mission = view["mission"]
        self.assertNotEqual(self.origin, self.head)
        self.assertEqual(mission["repository"]["base_commit"], self.origin)
        freshness = next(check for check in self.verdicts[0]["checks"] if check["id"] == "base_freshness")
        self.assertEqual(freshness["status"], "current")
        self.assertEqual(mission["verification_commands"], [
            self.RATCHET, ["python3", "-m", "unittest", "tests.test_mission_contract"], ["python3", "-m", "unittest", "tests.test_spec_gate"], self.DIFF])
        self.assertEqual(mission["writable_paths"], ["agentos/spec_gate.py", spec_gate.SLOPCHECK_BASELINES])
        self.assertEqual(mission["success_criteria"][0], authored["success_criteria"][0])
        self.assertEqual(mission["limits"], authored["limits"])
        self.assertEqual(self.checks(view), ["base_freshness", "slopcheck_baseline", "mission_census", "impact_selection", "diff_check"])
        base = view["planning_readiness_repairs"][0]
        self.assertEqual((base["from_base_commit"], base["bound_base_commit"]), (self.head, self.origin))
        self.assertEqual(mission["planning_readiness_repairs"], view["planning_readiness_repairs"])
        decision = next(node for node in self.graph.nodes_of_type("Decision")
                        if node.payload.get("mission_digest") == view["mission_digest"])
        self.assertEqual(decision.payload["base_commit"], self.origin)

    def test_mac_pinned_coverage_gains_class_checks_and_whole_module_host_proof(self):
        self.repository({"docs/widget.md": "", "tests/test_corpus.py": self.CORPUS_TESTS})
        documented, indexed = "the widget section is documented", "The corpus index lists the widget (CorpusIndexTest)."
        broken = proposal()
        broken["mission"].update(_spec(
            writable_paths=["docs/widget.md", spec_gate.SLOPCHECK_BASELINES],
            success_criteria=[documented, indexed],
            verification_commands=[["python3", "-c", "print('ok')"], [*self.CORPUS, "-v"], self.RATCHET],
            criteria_coverage=[[documented], [indexed], []]))
        view = self.start(broken, pinned=PINNED_WITH_CORPUS)
        mission = view["mission"]
        self.assertEqual(mission["verification_commands"], [
            ["python3", "-c", "print('ok')"], ["python3", "-m", "unittest", "tests.test_corpus.CorpusIndexTest", "-v"],
            self.RATCHET, self.DIFF])
        self.assertEqual(mission["criteria_coverage"], [[documented], [indexed], [], []])
        self.assertEqual(mission["success_criteria"][:2], [documented, indexed])
        generated = "Required host proof passes on the exact candidate: python3 -m unittest tests.test_corpus"
        self.assertIn(generated, mission["success_criteria"])
        host = next(row for row in mission["criterion_obligations"] if row["criterion"] == generated)
        self.assertEqual((host["stage"], host["environment"], host["required"], host["command"]),
                         ("pre_landing", "host", True, self.CORPUS))
        self.assertEqual(self.checks(view), ["mac_pinned_verification", "diff_check"])
        self.assertEqual(view["planning_readiness_repairs"][0], {
            "check": "mac_pinned_verification", "host_proof_modules": ["tests.test_corpus"],
            "dropped_verification_commands": [], "moved_criteria": [],
            "class_selections": ["tests.test_corpus.CorpusIndexTest"]})

    def test_gate_composition_surface_gains_lane_characterization(self):
        lane = "tests.test_gate_lane_characterization"
        self.repository({"agentos/mission_pages.py": "",
                         "tests/test_gate_lane_characterization.py": self.PASSING.format(name="LaneTest")})
        broken = proposal("Coalesce mission pages")
        broken["mission"].update(writable_paths=["agentos/mission_pages.py"],
                                 verification_commands=[["python3", "-c", "print('ok')"]])
        view = self.start(broken)
        self.assertEqual(view["mission"]["verification_commands"], [
            ["python3", "-c", "print('ok')"], ["python3", "-m", "unittest", "tests.test_mission_contract"], ["python3", "-m", "unittest", lane], self.DIFF])
        self.assertEqual(self.checks(view), ["mission_census", "gate_lane_characterization", "diff_check"])

    def payload(self, **overrides):
        criteria = ["Retries stop after three attempts.", "The corpus index lists retries (CorpusIndexTest)."]
        payload = {"goal": "Bound the retries", "outcome": "Retries stop",
                   "repository": {"root": str(self.repo), "base_commit": self.head},
                   "writable_paths": ["agentos/spec_gate.py"], "included_scope": [], "excluded_scope": [],
                   "limits": {"max_files": 2, "max_diff_lines": 400}, "success_criteria": criteria,
                   "verification_commands": [["python3", "-m", "unittest", "tests.test_feature"], self.CORPUS],
                   "criteria_coverage": [[criteria[0]], [criteria[1]]]}
        payload.update(overrides)
        return payload

    def test_normalization_preserves_authored_proof_and_is_idempotent(self):
        self.repository({"agentos/spec_gate.py": "", "tests/test_feature.py": self.PASSING.format(name="FeatureTest"),
                         "tests/test_spec_gate.py": self.PASSING.format(name="GateTest"),
                         "tests/test_corpus.py": self.CORPUS_TESTS},
                        hotspots=["agentos/spec_gate.py"],
                        focus={"agentos/spec_gate.py": ["test_spec_gate", "test_corpus"]})
        authored = self.payload()
        with mock.patch.object(spec_gate, "mac_only_modules", return_value=PINNED_WITH_CORPUS):
            closed, repairs = spec_gate.close_planning_requirements(deepcopy(authored), mechanics=True)
            again, repeated = spec_gate.close_planning_requirements(deepcopy(closed), mechanics=True)
            verdict = spec_gate.evaluate(closed, mission_id="fixture", preflight_findings=[])
            plain, _ = spec_gate.close_planning_requirements(deepcopy(authored))
            excluded = self.payload(excluded_scope=["Do not edit tools/slopcheck_baselines.json."])
            conflicted, conflict_repairs = spec_gate.close_planning_requirements(deepcopy(excluded), mechanics=True)
            refused = spec_gate.evaluate(conflicted, mission_id="fixture", preflight_findings=[])
        self.assertTrue(verdict["ready"], verdict["corrective_reply"])
        self.assertEqual(closed["success_criteria"][:2], authored["success_criteria"])
        self.assertEqual(closed["verification_commands"][:2], [
            authored["verification_commands"][0], ["python3", "-m", "unittest", "tests.test_corpus.CorpusIndexTest"]])
        self.assertEqual(closed["criteria_coverage"][:2], authored["criteria_coverage"])
        self.assertEqual(len(closed["criteria_coverage"]), len(closed["verification_commands"]))
        self.assertIn(["python3", "-m", "unittest", "tests.test_spec_gate"], closed["verification_commands"])
        self.assertIn(self.DIFF, closed["verification_commands"])
        self.assertTrue(any(row["command"] == self.CORPUS and row["required"] is True
                            and (row["stage"], row["environment"]) == ("pre_landing", "host")
                            for row in closed["criterion_obligations"]))
        self.assertEqual([row["check"] for row in repairs],
                         ["mac_pinned_verification", "slopcheck_baseline", "mission_census", "impact_selection",
                          "diff_check"])
        self.assertEqual((again, repeated), (closed, []), "normalization is idempotent")
        self.assertNotIn(self.DIFF, plain["verification_commands"], "only Agent OS plans opt in")
        # The ratchet's file is added although the plan excluded it, and the record says so.
        self.assertIn(spec_gate.SLOPCHECK_BASELINES, conflicted["writable_paths"])
        self.assertEqual(conflicted["excluded_scope"], excluded["excluded_scope"])
        [baseline_repair] = [row for row in conflict_repairs if row["check"] == "slopcheck_baseline"]
        self.assertEqual(baseline_repair["overrode_exclusions"], excluded["excluded_scope"])
        consistency = next(check for check in refused["checks"] if check["id"] == "planning_consistency")
        self.assertNotIn("planning.scope_exclusion_conflict",
                         {row["code"] for row in consistency["evidence"]["findings"]})


class RetainedCandidateConsistencyTest(unittest.TestCase):
    """Consistency checks permit the retained-candidate repair and nothing else."""

    OWN = ["agentos/delivery.py", "agentos/delivery_hooks.py"]
    OWNER = {"execution_effort": "high", "execution_host": "studio", "integrate_upstream": False}

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repo = Path(temporary.name) / "repo"
        (self.repo / "agentos").mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        (self.repo / "agentos/delivery.py").write_text("one = 1\n")
        (self.repo / "agentos/legacy.py").write_text("old = 1\n")
        self.base = self.commit("base")
        (self.repo / "agentos/delivery.py").write_text("one = 1\ntwo = 2\n")
        (self.repo / "agentos/legacy.py").unlink()
        (self.repo / "agentos/report.py").write_text("report = 1\n")
        self.head = self.commit("retained candidate")
        self.reference = {"source": "executor_starting_point", "head_commit": self.head}

    def git(self, *args):
        return git(self.repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@local", *args)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def plan(self, **changes):
        return {"goal": "Finish the delivery report", "outcome": "The report is delivered.",
                "included_scope": ["Change only its two listed files."],
                "excluded_scope": ["Do not edit agentos/legacy.py."],
                "success_criteria": ["The delivery report names its hooks."],
                "writable_paths": list(self.OWN),
                "verification_commands": [["python3", "-m", "unittest", "tests.test_delivery"]],
                "limits": {"max_files": 2, "max_diff_lines": 100},
                "repository": {"root": str(self.repo), "base_commit": self.base}, **self.OWNER, **changes}

    def test_retained_paths_satisfy_exclusions_and_counts_written_for_the_plan(self):
        plan = self.plan()
        closed, [repair] = spec_gate.close_retained_candidate(plan, self.reference)
        self.assertEqual(repair["added_writable_paths"], ["agentos/legacy.py", "agentos/report.py"])
        self.assertEqual((closed["limits"]["max_files"], closed["limits"]["max_diff_lines"]), (4, 103))
        self.assertEqual(planning_consistency.findings(closed), [])
        for field in ("success_criteria", "verification_commands", "included_scope", "excluded_scope", *self.OWNER):
            self.assertEqual(closed[field], plan[field], field)
        # Without the binding the same paths contradict the plan's own text.
        unbound = {key: value for key, value in closed.items() if key != planning_consistency.RETAINED_FIELD}
        self.assertEqual({row["code"] for row in planning_consistency.findings(unbound)},
                         {"planning.scope_exclusion_conflict", "planning.path_count_conflict"})
        # An exclusion of the plan's own path stays a conflict.
        own, _ = spec_gate.close_retained_candidate(
            self.plan(excluded_scope=["Do not edit agentos/delivery_hooks.py."]), self.reference)
        self.assertEqual([(row["code"], row.get("path")) for row in planning_consistency.findings(own)],
                         [("planning.scope_exclusion_conflict", "agentos/delivery_hooks.py")])
        # A binding that could not measure the diff permits nothing.
        failed, repairs = spec_gate.close_retained_candidate(plan, {**self.reference, "head_commit": "f" * 40})
        self.assertEqual(repairs, [])
        self.assertEqual(failed[planning_consistency.RETAINED_FIELD]["problem"]["code"], "retained_head_missing")
        self.assertEqual(planning_consistency.findings({**failed, "writable_paths": closed["writable_paths"]}),
                         planning_consistency.findings({**unbound}))

    def test_a_correction_turn_keeps_the_accepted_retained_repair(self):
        closed, _ = spec_gate.close_retained_candidate(self.plan(), self.reference)
        # The model's correction raised its own allowance; readiness sized that too.
        revised, _ = spec_gate.close_retained_candidate(
            self.plan(limits={"max_files": 3, "max_diff_lines": 300}), self.reference)
        self.assertEqual(revised["limits"]["max_diff_lines"], 303)
        readiness = {"checks": []}
        self.assertEqual({row["field"] for row in planning_consistency.correction_findings(
            closed, revised, readiness)}, {"limits", planning_consistency.RETAINED_FIELD})
        repaired, restored = planning_consistency.preserve_correction_authority(closed, revised, readiness)
        self.assertEqual({row["field"] for row in restored}, {"limits", planning_consistency.RETAINED_FIELD})
        self.assertEqual(repaired, closed)
        self.assertEqual(planning_consistency.correction_findings(closed, repaired, readiness), [])
