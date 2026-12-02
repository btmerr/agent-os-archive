from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest import mock
from types import SimpleNamespace

from agentos import git_inspection
from agentos.evidence import evidence_pack, render_markdown
from agentos.failure_cause import (
    CAUSE_COMMAND_FAILED,
    CAUSE_CONTAINMENT_UNAVAILABLE,
    CAUSE_ENVIRONMENT_MISSING_TOOL,
    CAUSE_ENVIRONMENT_RESOURCE,
    ENVIRONMENT_RECOVERY_CAUSES,
)
from agentos.git_inspection import GitInspectionError
from agentos.ids import ulid
from agentos.manifest import (
    ChangedFileManifest, ManifestError, _parse_numstat, _parse_raw, generate_manifest,
    validate_manifest,
)
from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
from agentos.overseer import GateVerdict, gate
from agentos.service import MissionService
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph

try:
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_changed_manifest by some gates
    from tests.support_scorer import FakeGradeScorer


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ChangedManifestTests(NativeCase):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Manifest Test")
        self.git("config", "user.email", "manifest@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, input=None):
        return subprocess.run(
            ["git", *args], cwd=self.repo, input=input, check=True,
            capture_output=True,
        ).stdout.decode().strip()

    def write(self, path, data, mode="w"):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, mode) as stream:
            stream.write(data)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def test_real_history_covers_change_metadata_and_is_deterministic(self):
        self.write("modify.txt", "old\n")
        self.write("delete.txt", "gone\n")
        self.write("rename.txt", "rename exact\n")
        self.write("copy-source.txt", "copy exact\n")
        self.write("mode.sh", "#!/bin/sh\n")
        self.write("becomes-link", "plain\n")
        self.write("generated/out.js", "old generated\n")
        self.write("generated/valued.js", "old valued generated\n")
        self.write(".gitattributes", "generated/out.js agentos-generated\n"
                   "generated/valued.js agentos-generated=true\n")
        base = self.commit("base")

        self.write("modify.txt", "new\n")
        (self.repo / "delete.txt").unlink()
        (self.repo / "rename.txt").rename(self.repo / "renamed.txt")
        self.write("copy.txt", "copy exact\n")
        self.write("added.txt", "added\n")
        self.write("binary.dat", b"a\0b", mode="wb")
        os.chmod(self.repo / "mode.sh", 0o755)
        (self.repo / "becomes-link").unlink()
        os.symlink("modify.txt", self.repo / "becomes-link")
        self.write("generated/out.js", "new generated\n")
        self.write("generated/valued.js", "new valued generated\n")
        # A real gitlink without requiring a nested repository checkout.
        self.git("add", "-A")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor/sub")
        self.git("commit", "-qm", "head")
        head = self.git("rev-parse", "HEAD")

        first = generate_manifest(self.repo, base, head)
        second = generate_manifest(self.repo, base, head)
        self.assertEqual(first.canonical, second.canonical)
        self.assertEqual(first.digest, second.digest)
        by_path = {entry.get("new_path") or entry.get("old_path"): entry
                   for entry in first.entries}
        self.assertEqual(by_path["added.txt"]["change_kind"], "added")
        self.assertEqual(by_path["modify.txt"]["change_kind"], "modified")
        self.assertEqual(by_path["delete.txt"]["change_kind"], "deleted")
        self.assertEqual(by_path["renamed.txt"]["change_kind"], "renamed")
        self.assertEqual(by_path["copy.txt"]["change_kind"], "copied")
        self.assertTrue(by_path["mode.sh"]["mode_changed"])
        self.assertEqual(by_path["becomes-link"]["change_kind"], "type_changed")
        self.assertTrue(by_path["binary.dat"]["binary"])
        self.assertTrue(by_path["generated/out.js"]["generated"])
        self.assertTrue(by_path["generated/valued.js"]["generated"])
        self.assertTrue(by_path["vendor/sub"]["submodule"])
        self.assertEqual(by_path["vendor/sub"]["new_object"], base)
        self.assertEqual(list(first.entries), sorted(first.entries, key=lambda item: (
            str(item.get("new_path") or item.get("old_path")),
            str(item.get("old_path") or ""), str(item["change_kind"]))))

    def observed_commands(self, base, head):
        """Generate one manifest and return it with the Git commands it ran."""
        commands = []

        def recording(args, **kwargs):
            commands.append(args[0] if not args[0].startswith("-") else args[2])
            return git_inspection.capture(args, **kwargs)

        with mock.patch("agentos.manifest.capture", side_effect=recording):
            manifest = generate_manifest(self.repo, base, head)
        return manifest, commands

    def test_same_commits_are_observed_once_and_reused(self):
        self.write("a.txt", "one\n")
        base = self.commit("base")
        self.write("a.txt", "two\n")
        head = self.commit("head")

        first, cold = self.observed_commands(base, "HEAD")
        second, warm = self.observed_commands(base, "HEAD")
        self.assertIn("diff-tree", cold)
        # The reuse still resolves both names and reads the attribute source.
        self.assertEqual(warm, ["rev-parse", "rev-parse", "rev-parse"])
        self.assertEqual(first, second)
        self.assertEqual(second.head_commit, head)
        # A caller that edits its copy does not change what the next caller gets.
        second.entries[0]["new_path"] = "edited"
        self.assertEqual(generate_manifest(self.repo, base, head), first)

    def test_a_moved_head_or_another_base_is_observed_afresh(self):
        self.write("a.txt", "one\n")
        base = self.commit("base")
        self.write("a.txt", "two\n")
        middle = self.commit("middle")
        first = generate_manifest(self.repo, base, "HEAD")
        self.write("b.txt", "new\n")
        head = self.commit("head")

        moved, commands = self.observed_commands(base, "HEAD")
        self.assertIn("diff-tree", commands)
        self.assertEqual(moved.head_commit, head)
        self.assertNotEqual(moved.digest, first.digest)
        self.assertEqual({entry["new_path"] for entry in moved.entries},
                         {"a.txt", "b.txt"})
        rebased, commands = self.observed_commands(middle, head)
        self.assertIn("diff-tree", commands)
        self.assertEqual([entry["new_path"] for entry in rebased.entries], ["b.txt"])

    def test_a_reused_manifest_still_refuses_a_tainted_attribute_source(self):
        self.write("a.txt", "one\n")
        base = self.commit("base")
        self.write("a.txt", "two\n")
        head = self.commit("head")
        generate_manifest(self.repo, base, head)
        info = self.repo / ".git" / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("* agentos-review=metadata-v1\n")
        with self.assertRaises(ManifestError) as raised:
            generate_manifest(self.repo, base, head)
        self.assertEqual(raised.exception.code, "manifest.attribute_source_untrusted")
        with self.assertRaises(ManifestError) as raised:
            generate_manifest(self.repo, base, "missing-branch")
        self.assertEqual(raised.exception.code, git_inspection.INVALID_REVISION)

    def test_unusual_utf8_tab_and_newline_paths_are_preserved(self):
        self.write("snowman-☃\tline\nname", "x")
        base = self.commit("base")
        self.write("snowman-☃\tline\nname", "y")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        self.assertEqual(manifest.entries[0]["new_path"], "snowman-☃\tline\nname")

    def test_binding_changes_digest_even_for_identical_trees(self):
        self.write("a", "x")
        base = self.commit("base")
        self.write("a", "y")
        head = self.commit("head")
        self.git("commit", "--allow-empty", "-qm", "empty")
        later = self.git("rev-parse", "HEAD")
        self.assertNotEqual(generate_manifest(self.repo, base, head).digest,
                            generate_manifest(self.repo, base, later).digest)

    def test_missing_commit_and_git_failure_fail_closed(self):
        with self.assertRaises(ManifestError) as caught:
            generate_manifest(self.repo, "0" * 40, "1" * 40)
        self.assertEqual(caught.exception.code, git_inspection.INVALID_REVISION)
        self.assertTrue(caught.exception.remediation)
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=OSError("no git")):
            with self.assertRaises(ManifestError) as caught:
                generate_manifest(self.repo, "HEAD", "HEAD")
        self.assertEqual(caught.exception.code, git_inspection.LAUNCH_FAILED)

    def test_manifest_errors_carry_the_shared_inspection_contract(self):
        """ManifestError is a GitInspectionError, so one handler catches both."""
        self.write("a", "x")
        base = self.commit("base")
        with mock.patch("agentos.git_inspection.subprocess.run",
                        side_effect=OSError("no git")):
            with self.assertRaises(GitInspectionError) as caught:
                generate_manifest(self.repo, base, base)
        error = caught.exception
        self.assertIsInstance(error, ManifestError)
        self.assertEqual(error.code, git_inspection.LAUNCH_FAILED)
        self.assertEqual(error.stage, "manifest_generation")
        self.assertTrue(error.operation.startswith("manifest."))
        self.assertTrue(error.remediation.strip())
        self.assertEqual(
            set(error.to_evidence()),
            {"code", "operation", "stage", "detail", "remediation"},
        )

    def test_manifest_rejects_git_that_warns_while_reporting_success(self):
        """Empty stdout plus a warning is a degraded observation, not "no changes"."""
        self.write("a", "x")
        base = self.commit("base")
        completed = subprocess.CompletedProcess(
            args=["git"], returncode=0, stdout=b"",
            stderr=b"warning: could not read some refs",
        )
        with mock.patch("agentos.git_inspection.subprocess.run",
                        return_value=completed):
            with self.assertRaises(ManifestError) as caught:
                generate_manifest(self.repo, base, base)
        self.assertEqual(caught.exception.code, git_inspection.STDERR_NOT_EMPTY)
        self.assertTrue(caught.exception.remediation.strip())

    def test_malformed_unsupported_and_unsafe_records_are_rejected(self):
        oid = b"0" * 40
        present = b"1" * 40
        for raw in (
            b":100644 100644 " + oid + b" " + oid + b" X\0a\0",
            b":100644 100644 " + oid + b" " + oid + b" M\0../a\0",
            b":100644 100644 " + oid + b" " + oid + b" M\0\xff\0",
            b":100644 100644 " + oid + b" " + oid + b" M\0a",
            b":100644 100644 " + present + b" " + present + b" A\0a\0",
            b":000000 100644 " + oid + b" " + present + b" R101\0a\0b\0",
            b":100664 100644 " + present + b" " + present + b" M\0a\0",
        ):
            with self.assertRaises(ManifestError):
                _parse_raw(raw)
        with self.assertRaises(ManifestError):
            _parse_numstat(b"1\t2\ta")

    def test_raw_delete_then_add_for_same_path_is_rejected(self):
        zero = b"0" * 40
        old = b"1" * 40
        new = b"2" * 40
        raw = (b":100644 000000 " + old + b" " + zero + b" D\0same.txt\0"
               b":000000 100644 " + zero + b" " + new + b" A\0same.txt\0")

        with self.assertRaisesRegex(
                ManifestError, "manifest.duplicate_or_contradictory"):
            _parse_raw(raw)

    def test_overseer_rejects_bad_binding_before_transport(self):
        self.write("a", "x")
        base = self.commit("base")
        self.write("a", "y")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        transport = mock.Mock()
        verdict = gate(
            mission={}, worktree_path=str(self.repo), base_commit=base,
            head_commit=head, stats={}, verification_observations=[],
            manifest=manifest.to_dict(), manifest_digest="0" * 64,
            review_transports=[transport],
        )
        self.assertFalse(verdict.approve)
        transport.run_turn.assert_not_called()
        validate_manifest(manifest.to_dict(), manifest.digest,
                          base_commit=base, head_commit=head)

    def _service_fixture(self):
        # Real commits: the impacted-test closure (agentos/test_impact.py)
        # inspects committed trees with git, so placeholder shas fail
        # inspection before verification ever runs.
        self.write("seed.txt", "base\n")
        base = self.commit("service seam base")
        self.write("seed.txt", "head\n")
        head = self.commit("service seam head")
        graph = self.graph
        mission = self.mission(ulid(), goal="manifest binding", payload={
            "engine": "codex", "verification_commands": [["true"]]})
        # The native ledger recorder binds the Run to its Mission by
        # provenance and the executed_as edge. A Run bound to its Mission
        # also binds the persisted review to the Mission's pipeline row,
        # so the Mission is at VERIFYING on this Run.
        run = graph.put_node(
            "Run", {"engine": "codex", "run_dir": str(self.repo / "run")},
            {"creator": "test", "mission": mission.id})
        graph.put_edge(mission.id, run.id, "executed_as")
        self.advance(mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), run_id=run.id)
        # A finished run carries its executor decision ledger (6a442e35);
        # pre-recording it keeps this seam fixture on the stage under test.
        ledger = graph.put_node(
            "Evidence",
            {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": run.id,
             "entries": [], "no_decisions": True},
            {"creator": "test"})
        graph.put_edge(run.id, ledger.id, "produced")
        service = SimpleNamespace(
            graph=graph, notifier=mock.Mock(),
            _observe=mock.Mock(), _command=mock.Mock(),
            # A native review persists its prompt through this factory; the
            # stand-in captures nothing.
            _prompt_capture_factory=mock.Mock(return_value=None),
            _event=mock.Mock(), _review_transports=mock.Mock(return_value=[]),
            _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
            _record_inspection_failure=mock.Mock(),
            _shadow_review=mock.Mock(),
            # The scorer-derived gate (2639ca70) reads self.review_scorer at
            # the review seam; the shared fake keeps the stand-in on the real
            # mechanical path.
            review_scorer=FakeGradeScorer(),
        )
        # The verdict-mode seam reads these two policy helpers on the
        # service; the stand-in keeps the real scorer-derived path.
        service._gate_review_scorer = lambda: service.review_scorer
        service._preferred_review_engine = lambda: None
        service._maybe_mission_row = MissionService._maybe_mission_row.__get__(service)
        manager = mock.Mock()
        manager.observe_head.return_value = head
        manager.is_dirty.return_value = False
        manager.observe_diff_stats.return_value = {}
        manager.observe_candidate_stats = manager.observe_diff_stats
        allocation = SimpleNamespace(
            worktree_path=str(self.repo), base_commit=base)
        return graph, mission, run, service, manager, allocation

    def test_service_manifest_failure_stops_verification_review_and_delivery(self):
        graph, mission, run, service, manager, allocation = self._service_fixture()
        try:
            zero = b"0" * 40
            old = b"1" * 40
            new = b"2" * 40
            contradictory = (
                b":100644 000000 " + old + b" " + zero + b" D\0same.txt\0"
                b":000000 100644 " + zero + b" " + new + b" A\0same.txt\0")

            def generate_contradictory_manifest(*_args, **_kwargs):
                _parse_raw(contradictory)

            with mock.patch("agentos.manifest.generate_manifest",
                            side_effect=generate_contradictory_manifest), \
                    mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                    mock.patch("agentos.service.overseer_mod.gate") as review:
                MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager)
            verifier.assert_not_called()
            review.assert_not_called()
            service._fail_or_fix.assert_not_called()
            service._deliver.assert_not_called()
            # A broken manifest is verification MACHINERY failing, observed —
            # not an operator verb, and not the code under test failing.
            self.assertEqual(service._observe.call_args.args,
                             (mission.id, "FAILED"))
            self.assertEqual(service._observe.call_args.kwargs["trigger"],
                             "verify_infra_fail")
            self.assertIsNone(service._observe.call_args.kwargs["cursor"])
            service._command.assert_not_called()
            # The blocking reason carries the stable code AND an actionable
            # remediation hint, not just the code.
            blocked = service._observe.call_args.kwargs["blocked"]
            self.assertIn("manifest.duplicate_or_contradictory", blocked)
            self.assertIn("Retry the pipeline for this run", blocked)
            # The failure is also recorded as linked evidence.
            recorded = service._record_inspection_failure.call_args
            self.assertEqual(recorded.args[0], run.id)
            self.assertEqual(recorded.args[1].code,
                             "manifest.duplicate_or_contradictory")
            self.assertEqual(recorded.kwargs["stage"], "manifest_generation")
        finally:
            graph.close()

    def test_service_shares_manifest_and_exports_json_and_markdown(self):
        graph, mission, run, service, manager, allocation = self._service_fixture()
        base = allocation.base_commit
        head = manager.observe_head.return_value
        payload = {"format": "agentos-changed-file-manifest", "version": 1,
                   "base_commit": base, "head_commit": head,
                   "entries": []}
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        manifest = ChangedFileManifest(
            base, head, (), canonical, digest)
        observation = SimpleNamespace(
            ok=True, to_dict=lambda: {
                "argv": ["true"], "exit_code": 0, "duration_ms": 1,
                "base_commit": manifest.base_commit,
                "head_commit": manifest.head_commit,
                "manifest_digest": digest, "manifest": payload})
        runner = mock.Mock()
        runner.run.return_value = observation
        verdict = GateVerdict.approved(
            notes="ok", reviewer_engine="claude", fallback_from=[])
        # Force the guarded lane so verification and review still run
        # regardless of ambient workflow.mode=fast policy.
        guarded = {"workflow_mode": "guarded",
                   "provenance": {"source": "test"}}
        try:
            with mock.patch("agentos.manifest.generate_manifest", return_value=manifest), \
                    mock.patch("agentos.runner.verify.VerificationRunner",
                               return_value=runner), \
                    mock.patch.object(MissionService, "_recorded_lane",
                                      return_value=guarded), \
                    mock.patch("agentos.service.overseer_mod.gate",
                               return_value=verdict) as review:
                MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager)
            run_call = runner.run.call_args.kwargs
            review_call = review.call_args.kwargs
            self.assertIs(run_call["manifest"], review_call["manifest"])
            self.assertEqual(run_call["manifest_digest"], digest)
            evidence = graph.neighbors(run.id, edge_type="produced", direction="out")
            evidence_node = next(node for _, node in evidence
                                 if node.type == "Evidence"
                                 and "manifest_digest" in node.payload)
            reviews = graph.neighbors(run.id, edge_type="reviewed_by", direction="out")
            review_node = next(node for _, node in reviews if node.type == "Review")
            self.assertEqual(evidence_node.payload["manifest_digest"], digest)
            self.assertEqual(review_node.payload["manifest"], payload)
            pack = evidence_pack(graph, mission.id)
            exported = pack["runs"][0]["changed_file_manifest"]
            self.assertEqual(exported["digest"], digest)
            self.assertEqual(exported["manifest"], payload)
            markdown = render_markdown(pack)
            self.assertIn(f"Changed-file manifest: `{digest}`", markdown)
            service._deliver.assert_called_once()
        finally:
            graph.close()

    def test_overseer_rejects_competing_verification_manifest(self):
        self.write("a", "x")
        base = self.commit("base")
        self.write("a", "y")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        transport = mock.Mock()
        observation = {
            "base_commit": base, "head_commit": head,
            "manifest_digest": "f" * 64, "manifest": manifest.to_dict(),
        }
        verdict = gate(
            mission={}, worktree_path=str(self.repo), base_commit=base,
            head_commit=head, stats={}, verification_observations=[observation],
            manifest=manifest.to_dict(), manifest_digest=manifest.digest,
            review_transports=[transport],
        )
        self.assertEqual(verdict.blockers[0],
                         "manifest.verification_binding_mismatch")
        # The stable code travels with a non-empty remediation hint, and the
        # failure is exposed as linked evidence for the service to record.
        self.assertTrue(verdict.blockers[1].startswith("remediation: "))
        self.assertGreater(len(verdict.blockers[1]), len("remediation: "))
        self.assertEqual(verdict.inspection_failure["code"],
                         "manifest.verification_binding_mismatch")
        self.assertTrue(verdict.inspection_failure["remediation"].strip())
        self.assertFalse(verdict.approve)
        self.assertIsNone(verdict.reviewer_engine)
        transport.run_turn.assert_not_called()


def _typed_result_pipeline_fixture(
        case, *, goal, base, head, bind_real_event):
    """Shared Mission/Run/Evidence/service skeleton on the case's native
    graph for one candidate-pipeline consumer fixture; only the repo-observed
    base/head commits and the class-specific tuning (goal text, whether
    _event is a real bound method or a stand-in) differ per caller."""
    repo, graph = case.repo, case.graph
    mission = case.mission(ulid(), goal=goal, payload={
        "engine": "codex", "verification_commands": [["true"]]})
    run = graph.put_node(
        "Run", {"engine": "codex", "run_dir": str(repo / "run")},
        {"creator": "test"})
    graph.put_edge(mission.id, run.id, "executed_as")
    ledger = graph.put_node(
        "Evidence",
        {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": run.id,
         "entries": [], "no_decisions": True},
        {"creator": "test"})
    graph.put_edge(run.id, ledger.id, "produced")
    service = SimpleNamespace(
        graph=graph, notifier=mock.Mock(),
        _observe=mock.Mock(), _command=mock.Mock(),
        # A native review persists its prompt through this factory; the
        # stand-in captures nothing.
        _prompt_capture_factory=mock.Mock(return_value=None),
        _review_transports=mock.Mock(return_value=[]),
        _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
        _record_inspection_failure=mock.Mock(),
        _shadow_review=mock.Mock(),
        _no_changes_sentinel=mock.Mock(return_value=None),
        _request_envelope_amendment=mock.Mock(),
        review_scorer=FakeGradeScorer(),
    )
    service._event = (
        MissionService._event.__get__(service) if bind_real_event
        else mock.Mock())
    service._gate_review_scorer = lambda: service.review_scorer
    service._preferred_review_engine = lambda: None
    manager = mock.Mock()
    manager.observe_head.return_value = head
    manager.is_dirty.return_value = False
    manager.observe_diff_stats.return_value = {}
    manager.observe_candidate_stats = manager.observe_diff_stats
    allocation = SimpleNamespace(worktree_path=str(repo), base_commit=base)
    return graph, mission, run, service, manager, allocation


def _typed_result_runner(*, exit_code=0, timed_out=False, stderr_tail="",
                         containment=None):
    runner = mock.Mock()

    def observe(*, argv, **_kwargs):
        payload = {
            "argv": list(argv), "exit_code": exit_code,
            "timed_out": timed_out, "stdout_tail": "",
            "stderr_tail": stderr_tail,
        }
        if containment is not None:
            payload["containment"] = containment
        return SimpleNamespace(
            ok=exit_code == 0 and not timed_out,
            to_dict=lambda payload=payload: payload)

    runner.run.side_effect = observe
    return runner


def _run_verify_and_review_inner(service, mission, run, allocation, manager,
                                 **kwargs):
    MissionService._verify_and_review_inner(
        service, mission.id, run, allocation, manager, **kwargs)


class _GitFixtureTestCase(unittest.TestCase):
    """A temp-dir git repo plus init/write/commit helpers, shared by the
    candidate-pipeline consumer suites below. Subclasses set GIT_USER and
    GIT_EMAIL; ``setUp``/``tearDown`` otherwise need no overriding."""

    GIT_USER = "Fixture Test"
    GIT_EMAIL = "fixture@example.invalid"

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", self.GIT_USER)
        self.git("config", "user.email", self.GIT_EMAIL)

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, check=True, capture_output=True,
        ).stdout.decode().strip()

    def write(self, path, data):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(data, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")


class CandidatePipelineTypedResultTests(_GitFixtureTestCase, NativeCase):
    """One consumer-applied case per typed result the pipeline can return.

    Each case drives the real MissionService._verify_and_review_inner
    consumer (unbound, on a lightweight double) against a real committed
    candidate, so it proves both the CandidatePipeline typed result and the
    reducer-verb application the consumer performs for it.
    """

    GIT_USER = "Pipeline Test"
    GIT_EMAIL = "pipeline@example.invalid"

    def setUp(self):
        NativeCase.setUp(self)
        super().setUp()
        # Pin the guarded lane; individual cases re-patch for fast mode.
        lane = mock.patch.object(
            MissionService, "_recorded_lane",
            return_value={"workflow_mode": "guarded",
                          "provenance": {"source": "test"}})
        lane.start()
        self.addCleanup(lane.stop)

    def fixture(self, *, docs=False):
        self.write("seed.txt", "base\n")
        base = self.commit("pipeline base")
        self.write("seed.txt", "head\n")
        if docs:
            self.write("docs/notes.md", "documented claim\n")
        head = self.commit("pipeline head")
        return _typed_result_pipeline_fixture(
            self, goal="typed results", base=base, head=head,
            bind_real_event=False)

    @staticmethod
    def runner(*, exit_code=0, timed_out=False, stderr_tail="",
               containment=None):
        return _typed_result_runner(
            exit_code=exit_code, timed_out=timed_out,
            stderr_tail=stderr_tail, containment=containment)

    @staticmethod
    def verification_evidence(graph, run):
        return next(
            node for _, node in graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "verified_criteria" in node.payload)

    @staticmethod
    def inner(service, mission, run, allocation, manager, **kwargs):
        _run_verify_and_review_inner(
            service, mission, run, allocation, manager, **kwargs)

    def observed_states(self, service):
        return [call.args[1] for call in service._observe.call_args_list]

    def event_kinds(self, service):
        return [call.args[1] for call in service._event.call_args_list]

    def test_fast_path_admission_skips_verification_and_delivers(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        fast = {"workflow_mode": "fast", "provenance": {"source": "test"}}
        try:
            with mock.patch.object(MissionService, "_recorded_lane",
                                   return_value=fast), \
                    mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager)
            verifier.assert_not_called()
            service._fail_or_fix.assert_not_called()
            service._deliver.assert_called_once()
            self.assertTrue(service._deliver.call_args.kwargs["fast_path"])
            self.assertEqual(self.observed_states(service),
                             ["VERIFYING", "REVIEWING"])
            self.assertIn("workflow.fast_path", self.event_kinds(service))
            evidence = next(
                node for _, node in graph.neighbors(
                    run.id, edge_type="produced", direction="out")
                if node.type == "Evidence"
                and node.payload.get("skipped"))
            self.assertTrue(evidence.payload["skipped"]["verification"])
        finally:
            graph.close()

    def test_no_change_settle_signal_routes_to_already_satisfied_claim(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        manager.observe_head.return_value = allocation.base_commit
        try:
            with mock.patch.object(
                    MissionService, "_settle_already_satisfied_claim") as settle:
                self.inner(service, mission, run, allocation, manager)
            settle.assert_called_once()
            self.assertEqual(
                settle.call_args.args[5],
                "executor completed successfully with no candidate changes")
            service._deliver.assert_not_called()
            service._fail_or_fix.assert_not_called()
        finally:
            graph.close()

    def test_manifest_failure_result_observes_verify_infra_fail(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        failure = ManifestError("manifest.duplicate_or_contradictory")
        try:
            with mock.patch("agentos.manifest.generate_manifest",
                            side_effect=failure), \
                    mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager)
            verifier.assert_not_called()
            self.assertEqual(service._observe.call_args.args,
                             (mission.id, "FAILED"))
            self.assertEqual(service._observe.call_args.kwargs["trigger"],
                             "verify_infra_fail")
            self.assertEqual(
                service._record_inspection_failure.call_args.kwargs["stage"],
                "manifest_generation")
            self.assertIn("manifest.failed", self.event_kinds(service))
        finally:
            graph.close()

    def test_a_claim_word_without_a_citation_is_a_note_not_a_failure(self):
        # 2026-11-12: "delivered" in an API reference sentence failed a Build
        # whose run had succeeded; the sixth such failure in twelve days.
        graph, mission, run, service, manager, allocation = self.fixture(
            docs=True)
        findings = [{"code": "ungrounded_delivered_claim", "severity": "warning",
                     "path": "docs/AGENT_API.md", "line": 1827, "phrase": "delivered"}]
        class NextStep(Exception):
            pass
        try:
            with mock.patch(
                    "agentos.candidate_pipeline.check_candidate_doc_claims",
                    return_value=findings), \
                    mock.patch("agentos.candidate_pipeline.check_move_only_lane",
                               side_effect=NextStep):
                # The step after the claim check is reached: the Build goes on.
                with self.assertRaises(NextStep):
                    self.inner(service, mission, run, allocation, manager)
            service._fail_or_fix.assert_not_called()
            kinds = self.event_kinds(service)
            self.assertIn("verification.claims_flagged", kinds)
            self.assertNotIn("verification.claims_failed", kinds)
        finally:
            graph.close()

    def test_an_unreadable_candidate_still_routes_doc_claims_to_the_fix_path(self):
        graph, mission, run, service, manager, allocation = self.fixture(
            docs=True)
        findings = [{"code": "doc_claim_inspection_failed", "severity": "blocking", "path": "docs/"}]
        try:
            with mock.patch(
                    "agentos.candidate_pipeline.check_candidate_doc_claims",
                    return_value=findings), \
                    mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager)
            verifier.assert_not_called()
            service._fail_or_fix.assert_called_once()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["cause"], "verification_failed")
            self.assertEqual(kwargs["blocked"],
                             "documentation claim verification failed")
            self.assertTrue(kwargs["failure_evidence"])
            self.assertIn("verification.claims_failed",
                          self.event_kinds(service))
        finally:
            graph.close()

    def test_a_seeded_secret_blocks_the_exact_candidate(self):
        # Roadmap E03: an open critical finding blocks this exact head, and
        # the recorded evidence never carries the secret itself.
        self.write("seed.txt", "base\n")
        base = self.commit("pipeline base")
        token = "ghp_" + "A1b2C3d4" * 5
        self.write("seed.txt", f"head\ntoken = {token}\n")
        head = self.commit("pipeline head")
        graph, mission, run, service, manager, allocation = _typed_result_pipeline_fixture(
            self, goal="typed results", base=base, head=head,
            bind_real_event=False)
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager)
            verifier.assert_not_called()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["blocked"], "security findings block this candidate")
            self.assertIn("github-token at seed.txt:2", kwargs["failure_evidence"])
            self.assertNotIn(token, kwargs["failure_evidence"])
            scanned = [call.args[2] for call in service._event.call_args_list
                       if call.args[1] == "verification.security_scanned"]
            self.assertEqual(scanned[0]["status"], "blocked")
            self.assertNotIn(token, repr(scanned))
        finally:
            graph.close()

    def test_move_only_findings_route_to_the_fix_path(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        findings = [{"code": "move_proof.novel_content", "path": "seed.txt"}]
        try:
            with mock.patch(
                    "agentos.candidate_pipeline.check_move_only_lane",
                    return_value=findings), \
                    mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager)
            verifier.assert_not_called()
            service._fail_or_fix.assert_called_once()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["cause"], "verification_failed")
            self.assertEqual(kwargs["blocked"], "move-only verification failed")
            self.assertIn("verification.move_proof_failed",
                          self.event_kinds(service))
        finally:
            graph.close()

    BUDGETED = "agentos/storage/planning_reconciliation.py"

    def budget_fixture(self, *, high_cc_mass):
        """A #1245-shaped candidate: one budgeted file gains a branchy
        function, so its high_cc_mass jumps far past a near-zero budget."""
        self.write(self.BUDGETED, "def simple():\n    return 1\n")
        base = self.commit("budget base")
        branches = "".join(
            f"    if value == {index}:\n        return {index}\n"
            for index in range(30))
        self.write(self.BUDGETED, "def simple():\n    return 1\n\n\n"
                   "def branchy(value):\n" + branches + "    return -1\n")
        head = self.commit("budget head")
        graph, mission, run, service, manager, allocation = (
            _typed_result_pipeline_fixture(
                self, goal="budgeted", base=base, head=head,
                bind_real_event=False))
        payload = {
            **mission.payload, "repository": {"base_commit": base},
            "structure_growth_budget": {
                "files": [{"path": self.BUDGETED, "loc": 100,
                           "high_cc_mass": high_cc_mass}],
                "near_clone_lines": None,
            },
        }
        return graph, mission, run, service, manager, allocation, payload

    def test_structure_budget_overrun_fails_before_review_with_exact_numbers(self):
        graph, mission, run, service, manager, allocation, payload = (
            self.budget_fixture(high_cc_mass=2.0))
        from agentos.runner.deliver import _load_slopcheck
        slop = _load_slopcheck()
        before = slop.measure_hotspot(
            self.repo, self.BUDGETED, revision=allocation.base_commit)
        after = slop.measure_hotspot(self.repo, self.BUDGETED, revision="HEAD")
        grew = round(after["high_cc_mass"] - before["high_cc_mass"], 4)
        self.assertGreater(grew, 100)
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner") as verifier:
                self.inner(service, mission, run, allocation, manager,
                           payload_override=payload)
            verifier.assert_not_called()
            service._review_transports.assert_not_called()
            service._deliver.assert_not_called()
            self.assertNotIn("REVIEWING", self.observed_states(service))
            service._fail_or_fix.assert_called_once()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["cause"], "verification_failed")
            self.assertEqual(
                kwargs["blocked"],
                "structure_growth_budget_exceeded: "
                f"{self.BUDGETED} high_cc_mass grew +{grew} against an "
                "approved +2.0")
            evidence = json.loads(kwargs["failure_evidence"].split("\n", 1)[1])
            self.assertEqual(evidence["base_commit"], allocation.base_commit)
            self.assertEqual(
                [(item["measure"], item["observed_delta"],
                  item["approved_delta"]) for item in evidence["excess"]],
                [("high_cc_mass", grew, 2.0)])
            self.assertIn("verification.structure_budget",
                          self.event_kinds(service))
        finally:
            graph.close()

    def test_structure_budget_within_limits_continues_to_verification(self):
        graph, mission, run, service, manager, allocation, payload = (
            self.budget_fixture(high_cc_mass=1000.0))
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner(exit_code=1)) as verifier:
                self.inner(service, mission, run, allocation, manager,
                           payload_override=payload)
            verifier.assert_called()
            budget = next(
                call.args[2] for call in service._event.call_args_list
                if call.args[1] == "verification.structure_budget")
            self.assertEqual(budget["excess"], [])
            self.assertEqual(service._fail_or_fix.call_args.kwargs["blocked"],
                             CAUSE_COMMAND_FAILED)
        finally:
            graph.close()

    def test_unmeasurable_structure_budget_leaves_the_verdict_to_delivery(self):
        graph, mission, run, service, manager, allocation, payload = (
            self.budget_fixture(high_cc_mass=2.0))
        payload["repository"] = {"base_commit": "0" * 40}
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner(exit_code=1)) as verifier:
                self.inner(service, mission, run, allocation, manager,
                           payload_override=payload)
            verifier.assert_called()
            self.assertIn("verification.structure_budget_unmeasured",
                          self.event_kinds(service))
        finally:
            graph.close()

    def test_verification_failure_routes_to_the_fix_path_with_evidence(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner(exit_code=1)):
                self.inner(service, mission, run, allocation, manager)
            service._fail_or_fix.assert_called_once()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["cause"], "verification_failed")
            self.assertEqual(kwargs["blocked"], CAUSE_COMMAND_FAILED)
            self.assertTrue(kwargs["failure_evidence"])
            evidence = self.verification_evidence(graph, run)
            self.assertFalse(evidence.payload["passed"])
            self.assertEqual(
                evidence.payload["failure_cause"], CAUSE_COMMAND_FAILED)
            selection = next(
                call.args[2] for call in service._event.call_args_list
                if call.args[1] == "verification.test_impact_selected")
            self.assertTrue(selection["recomputed"])
            self.assertEqual(selection["verify_trigger"], "verify_begin")
            service._deliver.assert_not_called()
            self.assertNotIn("REVIEWING", self.observed_states(service))
        finally:
            graph.close()

    def test_environment_verification_failures_park_with_typed_blocked_reason(self):
        cases = (
            (CAUSE_CONTAINMENT_UNAVAILABLE, dict(
                exit_code=126,
                stderr_tail="verification containment unavailable",
                containment={"available": False, "applied": False},
            )),
            (CAUSE_ENVIRONMENT_MISSING_TOOL, dict(
                exit_code=127,
                stderr_tail="cannot resolve or attest python3: missing",
            )),
            (CAUSE_ENVIRONMENT_RESOURCE, dict(exit_code=124, timed_out=True)),
        )
        self.assertEqual(
            {cause for cause, _ in cases}, ENVIRONMENT_RECOVERY_CAUSES)
        for cause, runner_kwargs in cases:
            with self.subTest(cause=cause):
                graph, mission, run, service, manager, allocation = (
                    self.fixture())
                try:
                    with mock.patch(
                            "agentos.runner.verify.VerificationRunner",
                            return_value=self.runner(**runner_kwargs)):
                        self.inner(service, mission, run, allocation, manager)
                    service._fail_or_fix.assert_not_called()
                    service._deliver.assert_not_called()
                    self.assertEqual(
                        self.observed_states(service),
                        ["VERIFYING", "RECOVERY_REQUIRED"])
                    self.assertEqual(
                        service._observe.call_args.kwargs["trigger"],
                        "inspection_failed")
                    self.assertEqual(
                        service._observe.call_args.kwargs["blocked"], cause)
                    evidence = self.verification_evidence(graph, run)
                    self.assertFalse(evidence.payload["passed"])
                    self.assertEqual(evidence.payload["failure_cause"], cause)
                    self.assertNotIn("REVIEWING", self.observed_states(service))
                finally:
                    graph.close()

    def test_ambiguous_verification_failure_stays_fail_closed(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        try:
            with mock.patch(
                    "agentos.runner.verify.VerificationRunner",
                    return_value=self.runner(
                        exit_code=71, timed_out=True,
                        stderr_tail="sandbox_apply: Operation not permitted",
                        containment={
                            "available": False, "applied": False,
                        })):
                self.inner(service, mission, run, allocation, manager)
            service._fail_or_fix.assert_called_once()
            kwargs = service._fail_or_fix.call_args.kwargs
            self.assertEqual(kwargs["cause"], "verification_failed")
            self.assertEqual(kwargs["blocked"], CAUSE_COMMAND_FAILED)
            evidence = self.verification_evidence(graph, run)
            self.assertEqual(
                evidence.payload["failure_cause"], CAUSE_COMMAND_FAILED)
            service._deliver.assert_not_called()
            self.assertNotIn("RECOVERY_REQUIRED", self.observed_states(service))
            self.assertNotIn("REVIEWING", self.observed_states(service))
        finally:
            graph.close()

    def test_network_envelope_amendment_raises_the_decision(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        assessment = SimpleNamespace(band="amendment")
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner()), \
                    mock.patch(
                        "agentos.candidate_pipeline.overseer_mod"
                        ".assess_network_envelope",
                        return_value=assessment):
                self.inner(service, mission, run, allocation, manager)
            service._request_envelope_amendment.assert_called_once()
            args = service._request_envelope_amendment.call_args.args
            self.assertEqual(args[0], mission.id)
            self.assertEqual(args[4], manager.observe_head.return_value)
            self.assertIs(args[6], assessment)
            self.assertEqual(self.observed_states(service), ["VERIFYING"])
            service._deliver.assert_not_called()
            service._fail_or_fix.assert_not_called()
        finally:
            graph.close()

    def test_amendment_candidate_drift_lands_recovery_required(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        amendment = {"head_commit": "f" * 40, "stats": {"files": []}}
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner()):
                self.inner(service, mission, run, allocation, manager,
                           amendment=amendment)
            self.assertEqual(service._observe.call_args.args,
                             (mission.id, "RECOVERY_REQUIRED"))
            self.assertEqual(service._observe.call_args.kwargs["trigger"],
                             "candidate_changed")
            self.assertEqual(
                service._observe.call_args.kwargs["blocked"],
                "amendment candidate changed during verification")
            self.assertIn("amendment.worktree_changed",
                          self.event_kinds(service))
            service._deliver.assert_not_called()
        finally:
            graph.close()

    def test_passing_verification_reaches_review_and_delivery(self):
        graph, mission, run, service, manager, allocation = self.fixture()
        verdict = GateVerdict.approved(
            notes="ok", reviewer_engine="claude", fallback_from=[])
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner",
                            return_value=self.runner()), \
                    mock.patch("agentos.service.overseer_mod.gate",
                               return_value=verdict):
                self.inner(service, mission, run, allocation, manager)
            self.assertEqual(self.observed_states(service),
                             ["VERIFYING", "REVIEWING"])
            service._deliver.assert_called_once()
            service._fail_or_fix.assert_not_called()
            evidence = next(
                node for _, node in graph.neighbors(
                    run.id, edge_type="produced", direction="out")
                if node.type == "Evidence"
                and "verified_criteria" in node.payload)
            self.assertTrue(evidence.payload["passed"])
        finally:
            graph.close()


class ManifestPublicationRecoveryTests(NativeGraphCase):
    """The pre-verification manifest record through the real publication path.

    Every case drives the real ``MissionService._verify_and_review`` wrapper,
    so ``CandidatePipeline.verify`` generates the real manifest and publishes
    ``manifest.observed`` through the bound ``MissionService._event`` into the
    native graph transaction. Verification, review and delivery are counted
    at their external seams.

    Faults meet the PostgreSQL write boundary only. A competing session holds
    the workspace commit-order lock, and a commit acknowledgment is lost
    after a real commit or rollback (tools/postgres_pipeline_choices_proof.py
    owns both). Each fault is armed once the real manifest is generated, so
    it meets the publication and no earlier pipeline write. The project's
    real worker fence is advanced to epoch 4 before the service starts, so
    the service's registry and the database agree on that epoch.
    """

    GIT_USER = "Publication Test"
    GIT_EMAIL = "publication@example.invalid"
    EPOCH = 4
    LOCKED = "LockNotAvailable"
    LOST = "connection lost awaiting the commit acknowledgment"

    git = _GitFixtureTestCase.git
    write = _GitFixtureTestCase.write
    commit = _GitFixtureTestCase.commit

    def setUp(self):
        super().setUp()
        _GitFixtureTestCase.setUp(self)
        self.addCleanup(self.temp.cleanup)
        self.repo = self.repo.resolve()
        from agentos.storage import pipeline_choice_service as recovery
        from agentos.service import mission_digest
        self.recovery = recovery
        recovery._attempts.clear()
        self.addCleanup(recovery._attempts.clear)
        self.addCleanup(recovery._unrecorded.clear)
        self.write("seed.txt", "base\n")
        self.base = self.commit("publication base")
        self.write("seed.txt", "head\n")
        self.head = self.commit("publication head")
        self.state = self.root.resolve()
        for _ in range(self.EPOCH):
            self.fence()
        self.service = self.bound_service()
        self.assertEqual(self.service.registry.epoch, self.EPOCH)
        self.mission = NativeCase.mission(self, "manifest-publication", goal="publish manifest", payload={
            "engine": "codex", "verification_commands": [["true"]],
            "repository": {"root": str(self.repo), "base_commit": self.base}})
        digest = mission_digest(dict(self.mission.payload))
        decision = self.graph.put_node("Decision", {"title": "approve", "mission_digest": digest},
                                       {"creator": "test"})
        self.graph.put_edge(decision.id, self.mission.id, "decides")

        def answer(**changes):
            node = self.graph.put_node("Answer", {
                "choice": "approve", "digest": digest, "base_commit": self.base, **changes}, {"creator": "owner"})
            self.graph.put_edge(node.id, decision.id, "answers")
            return node
        self.answer = answer
        self.approve = lambda: answer()
        # First-publication cases establish their own authority, so none exists yet.
        if not self._testMethodName.startswith("test_first_publication"):
            self.approve()
        self.run = self.graph.put_node("Run", {
            "engine": "codex", "run_dir": str(self.state / "run"),
            "allocation": {"run_id": "r", "repository_root": str(self.repo),
                           "base_commit": self.base, "branch_name": "agentos/r",
                           "worktree_path": str(self.repo), "created_at": "now"},
        }, {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.run.id, "executed_as")
        self.advance(self.mission.id, ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("VERIFYING", "verify_begin"), run_id=self.run.id)
        self.manager = mock.Mock()
        self.manager.observe_head.return_value = self.head
        self.manager.is_dirty.return_value = False
        self.manager.observe_candidate_stats.return_value = {}
        self.allocation = SimpleNamespace(worktree_path=str(self.repo), base_commit=self.base)
        self.verifications = self.reviews = 0
        for name in ("_observe", "_command", "_deliver", "_fail_or_fix", "_shadow_review"):
            setattr(self.service, name, mock.Mock())
        self.service._review_transports = mock.Mock(return_value=[])
        # The receipt seam belongs to the stage after this one, as in the typed fixture.
        self.service._persist_verification_receipts = None
        self.service._verification_receipts_valid = None
        lane = mock.patch.object(MissionService, "_recorded_lane", return_value={
            "workflow_mode": "guarded", "provenance": {"source": "test"}})
        lane.start()
        self.addCleanup(lane.stop)

    def fence(self):
        """Advance the project's real worker fence by one epoch, past any fault on the graph."""
        from agentos.storage.process_registry import fence
        from agentos.storage.project_graph import ProjectGraph
        with ProjectGraph.transaction(self.graph) as tx:
            fence(tx.conn, tx.scope, tx.project, reason="manifest publication fixture")

    def bound_service(self, graph=None):
        """A service bound to this project; ``graph`` gives it its own connection pool."""
        if graph is None:
            return self.make_service()
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence
        from tests.factories import make_service
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(self.root / "blobs"),
            host=self.identities.host(self.scope.workspace, "native graph fixture"),
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        return make_service(graph, self.root / "state", persistence=persistence)

    def move_run(self, run_id):
        """Bind the Mission to ``run_id`` through a real VERIFYING re-entry."""
        from agentos.workflow import WorkflowCommand
        version = self.workflow.get(self.graph.scope, self.graph.project, self.mission.id)["version"]
        self.workflow.apply(self.graph.scope, self.graph.project, WorkflowCommand(
            mission_id=self.mission.id, to_state="VERIFYING", trigger="retry_pipeline",
            expected_version=version, run_id=run_id), key=f"{self.mission.id}:{version}")

    def other_run(self):
        """A second real Run of the Mission, so the Mission can be bound away from this one."""
        run = self.graph.put_node("Run", {"engine": "codex", "run_dir": str(self.state / "other-run")},
                                  {"creator": "test", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, run.id, "executed_as")
        return run.id

    def drive(self, fault=None):
        """One real pipeline pass; ``fault`` wraps only the graph boundary."""
        runner = _typed_result_runner()
        verdict = GateVerdict.approved(notes="ok", reviewer_engine="claude", fallback_from=[])

        def verifier(*_args, **_kwargs):
            self.verifications += 1
            return runner

        def review(*_args, **_kwargs):
            self.reviews += 1
            return verdict
        with mock.patch("agentos.runner.verify.VerificationRunner", side_effect=verifier), \
                mock.patch("agentos.service.overseer_mod.gate", side_effect=review), \
                mock.patch.object(MissionService, "_record_executor_decision_ledger", return_value=None), \
                mock.patch("agentos.service.executor_incomplete_observation", return_value=None), \
                (fault if fault is not None else nullcontext()):
            self.service._verify_and_review(self.mission.id, self.run, self.allocation, self.manager)

    def manifests(self):
        return self.graph.produced_events(self.run.id, kind="manifest.observed")

    def interruptions(self):
        return self.graph.produced_events(self.run.id, kind=self.recovery.INTERRUPTED)

    def downstream(self):
        return (self.verifications, self.reviews, self.service._deliver.call_count)

    def contention(self, *, blocked, change=None):
        """The publication's first ``blocked`` attempts meet the commit-order lock.

        ``change`` commits through real stores at the publication's first
        attempt, before the competitor takes the lock. The competitor stays
        readable as ``self.competitor``.
        """
        from tools.postgres_pipeline_choices_proof import Contention, at_publication
        self.competitor = Contention(self.dsn, self.graph, blocked=blocked, change=change)
        return at_publication(self.competitor)

    @contextmanager
    def transactions(self):
        """Count the graph write transactions the manifest publication opens.

        A repeated interruption report reopens the existing owner card in a
        native transaction that writes nothing; assertInterrupted proves it
        added no second card or report, so only publication writes count.
        """
        opened, publishing = [], []
        publish, original = self.recovery.publish_manifest, self.graph.transaction

        def publication(*args, **kwargs):
            publishing.append(1)
            try:
                return publish(*args, **kwargs)
            finally:
                publishing.pop()

        @contextmanager
        def counted():
            if publishing:
                opened.append(1)
            with original() as tx:
                yield tx
        with mock.patch.object(self.recovery, "publish_manifest", publication), \
                mock.patch.object(self.graph, "transaction", counted):
            yield opened

    def commit_fault(self, *, committed, rollbacks=0):
        """After ``rollbacks`` rolled-back attempts, the publication's commit
        acknowledgment is lost after a real commit or rollback."""
        from tools.postgres_pipeline_choices_proof import at_publication
        return at_publication(self._lost_commit(committed, rollbacks))

    @contextmanager
    def _lost_commit(self, committed, rollbacks):
        import psycopg
        from tools.postgres_pipeline_choices_proof import Contention

        class RolledBack(Exception):
            pass
        with ExitStack() as stack:
            if rollbacks:
                stack.enter_context(Contention(self.dsn, self.graph, blocked=rollbacks))
            graph, calls = self.graph, []
            previous, replaced = graph.transaction, "transaction" in vars(graph)

            @contextmanager
            def transaction():
                calls.append(1)
                if len(calls) != rollbacks + 1:
                    with previous() as tx:
                        yield tx
                    return
                try:
                    with previous() as tx:
                        yield tx
                        if not committed:
                            raise RolledBack
                except RolledBack:
                    pass
                raise psycopg.OperationalError(f"fixture: {self.LOST}")
            graph.transaction = transaction
            stack.callback(lambda: setattr(graph, "transaction", previous) if replaced
                           else delattr(graph, "transaction"))
            yield

    def exact_detail(self):
        from agentos.manifest import manifest_observation_payload
        return manifest_observation_payload(generate_manifest(self.repo, self.base, self.head), {})

    def assertBound(self, node):
        binding = node.payload["publication"]
        manifest = generate_manifest(self.repo, self.base, self.head)
        self.assertEqual((binding["mission"], binding["run"], binding["epoch"], binding["state"]),
                         (self.mission.id, self.run.id, self.EPOCH, "VERIFYING"))
        self.assertEqual((binding["base_commit"], binding["head_commit"], binding["manifest_digest"]),
                         (self.base, self.head, manifest.digest))
        self.assertEqual(node.payload["manifest"], manifest.to_dict())
        self.assertIsNotNone(binding["authority"])
        self.assertEqual(binding["workflow_version"], self.service._mission_row(self.mission.id)["workflow_version"])

    def assertInterrupted(self, *, outcome, attempts, exhausted):
        [event] = self.interruptions()
        details = event.payload["recovery"]
        self.assertEqual((details["stage"], details["outcome"], details["attempts"],
                          details["retry_budget_exhausted"], details["committed"]),
                         ("manifest_publication", outcome, attempts, exhausted,
                          False if outcome == "rolled_back" else None))
        [card] = [node for node in self.graph.nodes_of_type("Decision", limit=50)
                  if node.payload.get("kind") == "pipeline_recovery"]
        self.assertIn("changed-file manifest record", card.payload["why_now"])
        self.assertEqual(card.payload["options"], ["resume", "defer", "abandon"])
        return details

    def test_native_uuid_scope_is_json_compatible_and_preserves_absence(self):
        from uuid import UUID
        from agentos.ids import canonical_json
        detail = self.exact_detail()
        binding = self.recovery._manifest_binding(self.service, self.run.id, detail)
        self.assertEqual(binding["scope"], [str(self.scope.workspace), str(self.project)])
        canonical_json(binding)

        def scoped(scope, project):
            # The same bound service and graph reads, seen under another scope and project.
            view = SimpleNamespace(get=self.graph.get, scope=scope, project=project)
            return self.recovery._manifest_binding(
                SimpleNamespace(graph=view, registry=self.service.registry,
                                _maybe_mission_row=self.service._maybe_mission_row,
                                _delivery_approval=self.service._delivery_approval), self.run.id, detail)["scope"]
        self.assertEqual(scoped(None, None), [None, None])
        self.assertEqual(scoped(self.scope, None), [str(self.scope.workspace), None])
        self.assertNotEqual(binding["scope"], scoped(self.scope, UUID(int=3)))

    def test_duplicate_reuse_requires_authoritative_epoch_not_cached_epoch(self):
        from agentos.storage.database import StorageError
        detail = self.exact_detail()
        stored = self.recovery.publish_manifest(self.service, self.run.id, detail)
        self.assertEqual(self.recovery.publish_manifest(self.service, self.run.id, detail).id, stored.id)
        self.fence()
        with self.assertRaisesRegex(StorageError, "worker_fenced"):
            self.drive()
        self.assertEqual(self.service.registry.epoch, self.EPOCH)
        self.assertEqual([node.id for node in self.manifests()], [stored.id])
        self.assertEqual(self.downstream(), (0, 0, 0))

    def test_uncertain_reobservation_rejects_advanced_database_epoch(self):
        import psycopg
        transaction = self.graph.transaction

        @contextmanager
        def fenced_commit():
            with transaction() as tx:
                yield tx
            self.fence()
            raise psycopg.OperationalError("fixture: lost acknowledgment after fencing")

        detail = self.exact_detail()
        with mock.patch.object(self.graph, "transaction", fenced_commit), \
                self.assertRaises(self.recovery.JournalWriteInterrupted):
            self.recovery.publish_manifest(self.service, self.run.id, detail)
        [stored] = self.manifests()
        pinned = dict(self.recovery._attempts)
        with self.transactions() as opened, self.assertRaises(self.recovery.JournalWriteInterrupted):
            self.recovery.publish_manifest(self.service, self.run.id, detail)
        self.assertEqual(opened, [])
        self.assertEqual(self.recovery._attempts, pinned)
        self.assertEqual(self.service.registry.epoch, self.EPOCH)
        self.assertEqual([node.id for node in self.manifests()], [stored.id])
        self.assertEqual(self.downstream(), (0, 0, 0))

    def test_concurrent_initial_absence_reuses_one_serialized_publication(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from agentos.storage.database import Database
        from agentos.storage.project_graph import ProjectGraph
        barrier = Barrier(2, timeout=10)
        detail = self.exact_detail()
        services = []
        for _ in range(2):
            # Each publisher has its own connection pool, as a second process would.
            database = Database(self.runtime_dsn)
            self.addCleanup(database.close)
            services.append(self.bound_service(ProjectGraph(database, self.scope, self.project)))

        def publish(service):
            read, initial = service.graph.produced_events, True

            def observed(node_id, *, kind):
                nonlocal initial
                rows = read(node_id, kind=kind)
                if kind == "manifest.observed" and initial:
                    initial = False
                    self.assertEqual(rows, [])
                    barrier.wait()
                return rows
            with mock.patch.object(service.graph, "produced_events", observed):
                return self.recovery.publish_manifest(service, self.run.id, detail)

        with ThreadPoolExecutor(max_workers=2) as pool:
            records = list(pool.map(publish, services))
        [stored] = self.manifests()
        self.assertEqual([node.id for node in records], [stored.id, stored.id])
        self.assertEqual(len([edge for edge, node in self.graph.neighbors(
            self.run.id, edge_type="produced", direction="out") if node.id == stored.id]), 1)
        self.assertEqual(self.downstream(), (0, 0, 0))

    def test_rolled_back_publication_retries_then_runs_downstream_once(self):
        from tools.postgres_pipeline_choices_proof import publication_busy
        self.drive(self.contention(blocked=1))
        self.assertGreaterEqual(self.competitor.attempts, 2)
        publication_busy(self.competitor, 1)
        [manifest] = self.manifests()
        self.assertBound(manifest)
        self.assertEqual(self.downstream(), (1, 1, 1))
        self.assertEqual(self.interruptions(), [])

    def test_commit_with_lost_acknowledgment_reuses_the_exact_record(self):
        self.drive(self.commit_fault(committed=True))
        [manifest] = self.manifests()
        self.assertBound(manifest)
        self.assertEqual((self.downstream(), self.interruptions()), ((1, 1, 1), []))

    def _fresh_service(self):
        fresh = self.bound_service()
        fresh.registry.epoch = self.service.registry.epoch
        for name in ("_observe", "_command", "_deliver", "_fail_or_fix", "_shadow_review"):
            setattr(fresh, name, getattr(self.service, name))
        fresh._review_transports = self.service._review_transports
        fresh._persist_verification_receipts = None
        fresh._verification_receipts_valid = None
        return fresh

    def exhaust_uncertain(self):
        """Two proven rollbacks, then a final attempt whose commit outcome is lost."""
        self.drive(self.commit_fault(committed=False, rollbacks=2))
        [(used, _, uncertain, _)] = self.recovery._attempts.values()
        self.assertEqual((used, uncertain), (3, True))
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))

    def store(self, **binding_changes):
        detail = self.exact_detail()
        binding = {**self.recovery._manifest_binding(self.service, self.run.id, detail), **binding_changes}
        with self.graph.transaction() as tx:
            return self.recovery._event_write(
                self.run.id, "manifest.observed", {**detail, "publication": binding})(tx)

    def test_exhausted_uncertainty_settles_only_on_the_exact_stored_record(self):
        self.exhaust_uncertain()
        stored = self.store()
        self.drive()
        self.assertEqual([node.id for node in self.manifests()], [stored.id])
        self.assertEqual(self.downstream(), (1, 1, 1))

    def test_mismatched_stored_records_are_not_evidence(self):
        self.exhaust_uncertain()
        for changes in ({"workflow_version": 99}, {"epoch": self.EPOCH + 1}, {"authority": "01OTHERAUTHORITY"},
                        {"manifest_digest": "f" * 64}, {"mission": "01OTHERMISSION"}, {"run": "01OTHERRUN"}):
            self.store(**changes)
        self.drive()
        self.assertEqual(self.downstream(), (0, 0, 0))
        self.assertEqual(len(self.manifests()), 6)
        self.assertTrue(self.interruptions()[-1].payload["recovery"]["uncertain"])

    def test_stale_bindings_refuse_another_attempt(self):
        from agentos.errors import ServiceError

        def moved_head():
            self.write("seed.txt", "moved\n")
            self.commit("moved candidate")

        def fenced():
            self.service.registry.epoch = self.EPOCH + 1

        def version():
            MissionService._command(self.service, self.mission.id, "VERIFYING", trigger="retry_pipeline",
                                    cursor=self.service._cursor(self.mission.id))
        # The moved candidate is last: every later first attempt validates the candidate on disk.
        cases = (("authority", self.approve), ("epoch", fenced), ("workflow_version", version),
                 ("candidate", moved_head))
        for field, change in cases:
            with self.subTest(field=field):
                self.recovery._attempts.clear()
                # The native write checks the worker fence, so the cached epoch
                # a case advanced is reset before the next case's first attempt.
                self.service.registry.epoch = self.EPOCH
                with self.assertRaises(ServiceError) as caught:
                    self.drive(self.contention(blocked=1, change=change))
                self.assertEqual(caught.exception.code, "pipeline.journal_binding_changed")
                self.assertIn(field, str(caught.exception))
                self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))

    def binding_changes(self):
        """Each change a continuation can observe; the moved candidate is last."""
        def fenced():
            self.service.registry.epoch += 1

        def version():
            MissionService._command(self.service, self.mission.id, "VERIFYING", trigger="retry_pipeline",
                                    cursor=self.service._cursor(self.mission.id))

        def moved():
            self.write("seed.txt", "moved\n")
            self.head = self.commit("moved candidate")
            self.manager.observe_head.return_value = self.head
        return (("authority", self.approve), ("epoch", fenced), ("workflow_version", version),
                ("candidate", moved))

    def assertContinuationRefused(self, field):
        """Both continuations are refused unspent: no write, no new budget, nothing downstream."""
        from agentos.errors import ServiceError
        [(key, entry)] = self.recovery._attempts.items()
        for fresh in (False, True):
            if fresh:
                self.service = self._fresh_service()
            with self.transactions() as opened, self.assertRaises(ServiceError) as caught:
                self.drive()
            self.assertEqual((caught.exception.code, caught.exception.detail, opened),
                             ("pipeline.journal_binding_changed", f"manifest:{field}", []))
            self.assertEqual(self.recovery._attempts, {key: entry})
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))

    def test_changed_bindings_after_uncertainty_get_no_fresh_budget(self):
        for field, change in self.binding_changes():
            with self.subTest(field=field):
                self.recovery._attempts.clear()
                # The native write checks the worker fence; see test_stale_bindings_refuse_another_attempt.
                self.service.registry.epoch = self.EPOCH
                self.drive(self.commit_fault(committed=False))
                [(used, _, uncertain, _)] = self.recovery._attempts.values()
                self.assertEqual((used, uncertain), (1, True))
                change()
                self.assertContinuationRefused(field)

    def test_changed_bindings_after_exhaustion_get_no_fresh_budget(self):
        for field, change in self.binding_changes():
            with self.subTest(field=field):
                self.recovery._attempts.clear()
                self.service.registry.epoch = self.EPOCH
                self.drive(self.contention(blocked=3))
                [(used, _, uncertain, _)] = self.recovery._attempts.values()
                self.assertEqual((used, uncertain), (3, False))
                change()
                self.assertContinuationRefused(field)

    def assertFirstPublicationRefused(self, reason="authority"):
        """Refused before any publication write, recovery record or downstream call."""
        from agentos.errors import ServiceError
        with self.transactions() as opened, self.assertRaises(ServiceError) as caught:
            self.drive()
        self.assertEqual((caught.exception.code, caught.exception.detail),
                         ("pipeline.manifest_publication_refused", f"manifest:{reason}"))
        self.assertEqual(opened, [])
        self.assertEqual((self.downstream(), self.interruptions(), self.recovery._attempts), ((0, 0, 0), [], {}))

    def test_first_publication_with_valid_authority_runs_downstream_once(self):
        self.approve()
        with self.transactions() as opened:
            self.drive()
        [manifest] = self.manifests()
        self.assertBound(manifest)
        self.assertGreaterEqual(len(opened), 1)
        self.assertEqual((self.downstream(), self.interruptions(), self.recovery._attempts), ((1, 1, 1), [], {}))

    def test_first_publication_without_authority_is_refused(self):
        self.assertFirstPublicationRefused()
        self.assertEqual(self.manifests(), [])

    def test_first_publication_under_stale_authority_is_refused(self):
        # Approvals of an earlier Mission digest or another base do not authorize this candidate.
        self.answer(digest="sha256:" + "0" * 64)
        self.answer(base_commit="0" * 40)
        self.assertFirstPublicationRefused()
        self.assertEqual(self.manifests(), [])

    def test_first_publication_under_invalid_authority_is_refused(self):
        self.answer(choice="reject")
        self.answer(choice="approve", digest=None)
        self.assertFirstPublicationRefused()
        self.assertEqual(self.manifests(), [])

    def test_first_publication_under_revoked_authority_is_refused(self):
        approval = self.approve()
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": approval.id}, {"creator": "owner"})
        self.assertFirstPublicationRefused()
        self.assertEqual(self.manifests(), [])

    def test_first_publication_never_accepts_a_stored_record_under_revoked_authority(self):
        approval = self.approve()
        stored = self.store()
        self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                        "approving_answer_id": approval.id}, {"creator": "owner"})
        self.assertFirstPublicationRefused()
        self.assertEqual([node.id for node in self.manifests()], [stored.id])

    def test_first_attempt_rechecks_every_binding_at_the_write_boundary(self):
        """A change after the initial checks but before the write commits nothing."""
        from agentos.errors import ServiceError

        def revoke():
            approval = self.service._delivery_approval(self.mission.id, dict(self.mission.payload))
            self.graph.put_node("Receipt", {"effect": "access_grant_revocation",
                                            "approving_answer_id": approval.id}, {"creator": "owner"})
        other = self.other_run()
        # Each change lands between publish_manifest's own validation and the
        # first transaction; a fresh real approval replaces the revoked one, the
        # Mission is bound back to this Run through another real re-entry, and
        # the moved candidate is last, as in binding_changes.
        cases = (("authority", revoke, self.approve),
                 ("run_bound", lambda: self.move_run(other), lambda: self.move_run(self.run.id)),
                 *((field, change, None) for field, change in self.binding_changes()))
        for field, change, restore in cases:
            with self.subTest(field=field):
                self.recovery._attempts.clear()
                # The native write checks the worker fence; see test_stale_bindings_refuse_another_attempt.
                self.service.registry.epoch = self.EPOCH
                with self.assertRaises(ServiceError) as caught:
                    self.drive(self.contention(blocked=0, change=change))
                self.assertEqual((caught.exception.code, caught.exception.detail),
                                 ("pipeline.journal_binding_changed", f"manifest:{field}"))
                self.assertEqual((self.manifests(), self.downstream(), self.interruptions()), ([], (0, 0, 0), []))
                # The refused operation keeps its original binding: no fresh budget on a duplicate.
                [(key, entry)] = self.recovery._attempts.items()
                with self.transactions() as opened, self.assertRaises(ServiceError):
                    self.drive()
                self.assertEqual((opened, self.recovery._attempts), ([], {key: entry}))
                self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
                if restore is not None:
                    restore()

    def test_first_attempt_with_unchanged_bindings_publishes_at_the_write_boundary(self):
        self.drive(self.contention(blocked=0, change=lambda: None))
        [manifest] = self.manifests()
        self.assertBound(manifest)
        self.assertEqual((self.downstream(), self.interruptions(), self.recovery._attempts), ((1, 1, 1), [], {}))

    def test_first_publication_validates_run_and_candidate_bindings(self):
        self.approve()
        other = self.other_run()
        self.move_run(other)
        self.assertFirstPublicationRefused("unbound")
        self.move_run(self.run.id)
        # The worktree moved past the head this pipeline pass generated its manifest from.
        self.write("seed.txt", "moved\n")
        self.commit("moved candidate")
        self.assertFirstPublicationRefused("candidate")
        self.assertEqual(self.manifests(), [])

    def assertObservedOnly(self, *, attempts, exhausted):
        """A duplicate and a fresh bound service only re-read; nothing writes, reports or runs."""
        [(key, entry)] = self.recovery._attempts.items()
        for fresh in (False, True):
            if fresh:
                self.service = self._fresh_service()
            with self.transactions() as opened:
                self.drive()
            self.assertEqual(opened, [])
            self.assertEqual(self.recovery._attempts, {key: entry})
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
        # Identical observations append no report and offer no second choice.
        details = self.assertInterrupted(outcome="uncertain", attempts=attempts, exhausted=exhausted)
        self.assertTrue(details["uncertain"])
        return key

    def test_exhausted_rollback_runs_nothing_downstream_and_duplicates_do_not_refill(self):
        self.drive(self.contention(blocked=3))
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
        details = self.assertInterrupted(outcome="rolled_back", attempts=3, exhausted=True)
        self.assertIn(self.LOCKED, details["error"])
        self.assertIn(self.LOCKED, self.service._mission_row(self.mission.id)["blocked_reason"])
        # A duplicate pass under no contention is fenced from writing again.
        with self.transactions() as opened:
            self.drive()
        self.assertEqual(opened, [])
        self.assertEqual((self.manifests(), self.downstream(), len(self.interruptions())), ([], (0, 0, 0), 1))

    def test_committed_publication_seen_later_is_reused_without_another_write(self):
        import psycopg
        # The acknowledgment and the immediate re-read both fail: still uncertain.
        read, transaction, writing = self.graph.produced_events, self.graph.transaction, []

        @contextmanager
        def tracked():
            writing.append(1)
            try:
                with transaction() as tx:
                    yield tx
            finally:
                writing.pop()

        def unreadable(node_id, *, kind):
            if kind == "manifest.observed" and not writing:
                raise psycopg.OperationalError("fixture: read failed")
            return read(node_id, kind=kind)
        with mock.patch.object(self.graph, "transaction", tracked), \
                mock.patch.object(self.graph, "produced_events", side_effect=unreadable):
            self.drive(self.commit_fault(committed=True))
        self.assertEqual(self.downstream(), (0, 0, 0))
        details = self.assertInterrupted(outcome="uncertain", attempts=1, exhausted=False)
        self.assertTrue(details["uncertain"])
        [stored] = self.manifests()
        # A continuation reads first and reuses the exact record: no second write.
        self.drive()
        self.assertEqual([node.id for node in self.manifests()], [stored.id])
        self.assertEqual(self.downstream(), (1, 1, 1))
        self.assertEqual(self.recovery._attempts, {})
        # A duplicate publication of the same bound manifest returns the same record.
        with self.transactions() as opened:
            self.service._event(self.run.id, "manifest.observed", self.exact_detail())
        self.assertEqual(opened, [])
        self.assertEqual([node.id for node in self.manifests()], [stored.id])
        self.assertEqual(self.downstream(), (1, 1, 1))

    def test_uncertain_commit_is_reobserved_and_never_written_again(self):
        import psycopg
        self.drive(self.commit_fault(committed=False))
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
        [(used, error, uncertain, _)] = self.recovery._attempts.values()
        self.assertEqual((used, uncertain), (1, True))
        self.assertIn(self.LOST, error)
        self.assertObservedOnly(attempts=1, exhausted=False)
        # Remaining attempts, a missing record or a failed read never authorize a write.
        read = self.graph.produced_events
        for unreadable in (False, True):
            def produced(node_id, *, kind):
                if unreadable and kind == "manifest.observed":
                    raise psycopg.OperationalError("fixture: read failed")
                return read(node_id, kind=kind)
            with self.transactions() as opened, mock.patch.object(self.graph, "produced_events", side_effect=produced), \
                    self.assertRaises(self.recovery.JournalWriteInterrupted) as caught:
                self.service._event(self.run.id, "manifest.observed", self.exact_detail())
            self.assertEqual(opened, [])
            recovery = caught.exception.recovery
            self.assertEqual((recovery["committed"], recovery["uncertain"], recovery["attempts"],
                              recovery["retry_budget_exhausted"]), (None, True, 1, False))
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
        self.assertIn("could not confirm", self.service.recovery_hint(self.mission.id)["reason"])

    def test_rollbacks_then_an_uncertain_final_attempt_stay_exhausted_and_uncertain(self):
        # Two proven rollbacks, then a final attempt whose commit outcome is lost.
        self.drive(self.commit_fault(committed=False, rollbacks=2))
        self.assertEqual((self.manifests(), self.downstream()), ([], (0, 0, 0)))
        [(used, error, uncertain, _)] = self.recovery._attempts.values()
        self.assertEqual((used, uncertain), (3, True))
        self.assertIn(self.LOST, error)
        self.assertObservedOnly(attempts=3, exhausted=True)
        reason = self.service.recovery_hint(self.mission.id)["reason"]
        self.assertIn("could not confirm", reason)
        self.assertIn("retry budget is exhausted after 3 attempts", reason)


class AlreadySatisfiedClaimReplayTests(_GitFixtureTestCase, NativeCase):
    """An empty-diff claim replays on the pipeline's check-cell runner.

    Each case drives the real consumer to NO_CHANGE_SETTLE and the real
    MissionService._settle_already_satisfied_claim, with only
    fly_verify.verification_runner patched.
    """

    GIT_USER = "Claim Test"
    GIT_EMAIL = "claim@example.invalid"

    def setUp(self):
        NativeCase.setUp(self)
        super().setUp()
        lane = mock.patch.object(
            MissionService, "_recorded_lane",
            return_value={"workflow_mode": "guarded",
                          "provenance": {"source": "test"}})
        lane.start()
        self.addCleanup(lane.stop)

    def fixture(self):
        self.write("seed.txt", "base\n")
        base = self.commit("claim base")
        fixture = _typed_result_pipeline_fixture(
            self, goal="claimed already satisfied", base=base,
            head=base, bind_real_event=False)
        graph, mission, run, service, manager, allocation = fixture
        allocation.repository_root = str(self.repo / "origin")
        self.addCleanup(graph.close)
        return fixture

    def replay(self, runner=None, *, side_effect=None, commands=None):
        graph, mission, run, service, manager, allocation = self.fixture()
        payload = dict(mission.payload)
        if commands is not None:
            payload["verification_commands"] = commands
        with mock.patch("agentos.runner.fly_verify.verification_runner",
                        return_value=runner,
                        side_effect=side_effect) as factory, \
                mock.patch("agentos.runner.verify.VerificationRunner") as local:
            _run_verify_and_review_inner(
                service, mission, run, allocation, manager,
                payload_override=payload)
        local.assert_not_called()
        service._deliver.assert_not_called()
        service._fail_or_fix.assert_not_called()
        return graph, mission, run, service, allocation, factory

    def observed(self, service):
        self.assertEqual(
            [call.args[1] for call in service._observe.call_args_list][:-1],
            ["VERIFYING"])
        return service._observe.call_args

    def test_replay_builds_the_pipeline_runner_and_closes_it_completed(self):
        from functools import partial
        from agentos.storage.pipeline_choice_service import (
            VerificationOperation)
        runner = CandidatePipelineTypedResultTests.runner()
        commands = [["true"], ["test", "-f", "seed.txt"]]
        graph, mission, run, service, allocation, factory = self.replay(
            runner, commands=commands)
        factory.assert_called_once()
        kwargs = factory.call_args.kwargs
        self.assertEqual(kwargs["output_root"],
                         Path(run.payload["run_dir"]) / "verification")
        self.assertEqual(kwargs["worktree"], allocation.worktree_path)
        self.assertEqual(kwargs["repository_root"], allocation.repository_root)
        operation = kwargs["operation_factory"]
        self.assertIsInstance(operation, partial)
        self.assertIs(operation.func, VerificationOperation)
        self.assertEqual(operation.args, (service, run.id))
        self.assertEqual([call.kwargs["argv"] for call in runner.run.call_args_list],
                         commands)
        for call in runner.run.call_args_list:
            self.assertEqual(call.kwargs["cwd"], Path(allocation.worktree_path))
            self.assertEqual(call.kwargs["base_commit"], allocation.base_commit)
            self.assertEqual(call.kwargs["head_commit"], allocation.base_commit)
        runner.close.assert_called_once_with(completed=True)
        observed = self.observed(service)
        self.assertEqual(observed.args, (mission.id, "ALREADY_SATISFIED"))
        self.assertEqual(observed.kwargs["trigger"], "already_satisfied")
        evidence = [
            node for _, node in graph.neighbors(
                run.id, edge_type="produced", direction="out")
            if node.type == "Evidence"
            and "already_satisfied_claim" in node.payload]
        self.assertEqual(len(evidence), 1)
        self.assertTrue(evidence[0].payload["passed"])
        self.assertEqual(len(evidence[0].payload["observations"]), 2)

    def test_failing_replayed_command_is_still_rejected_failed(self):
        runner = CandidatePipelineTypedResultTests.runner(
            exit_code=1, stderr_tail="claim does not hold")
        graph, mission, run, service, allocation, _factory = self.replay(
            runner)
        runner.run.assert_called_once()
        runner.close.assert_called_once_with(completed=True)
        observed = self.observed(service)
        self.assertEqual(observed.args, (mission.id, "FAILED"))
        self.assertEqual(observed.kwargs["trigger"],
                         "already_satisfied_claim_rejected")
        self.assertTrue(observed.kwargs["blocked"].startswith(
            "already-satisfied claim rejected"))
        self.assertFalse(any(
            "already_satisfied_claim" in node.payload
            for _, node in graph.neighbors(
                run.id, edge_type="produced", direction="out")))

    def assertParkedUnavailable(self, service, mission, code):
        from agentos.candidate_pipeline import VERIFICATION_UNAVAILABLE
        observed = self.observed(service)
        self.assertEqual(observed.args, (mission.id, "RECOVERY_REQUIRED"))
        self.assertEqual(observed.kwargs["trigger"], "inspection_failed")
        self.assertEqual(observed.kwargs["blocked"],
                         f"{VERIFICATION_UNAVAILABLE}: {code}")
        self.assertTrue(observed.kwargs["blocked"].startswith(
            "verification.check_cell_unavailable"))
        self.assertNotIn("already_satisfied_claim_rejected", [
            call.kwargs.get("trigger")
            for call in service._observe.call_args_list])
        events = [call.args for call in service._event.call_args_list
                  if call.args[1] == "verification.infrastructure_unavailable"]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][2]["reason"], VERIFICATION_UNAVAILABLE)

    def test_unavailable_check_cell_parks_recovery_required(self):
        from agentos.runner.fly_verify import CheckCellError
        graph, mission, run, service, allocation, factory = self.replay(
            side_effect=CheckCellError("check_cell.image_unavailable"))
        factory.assert_called_once()
        self.assertParkedUnavailable(
            service, mission, "check_cell.image_unavailable")

    def test_cell_lost_mid_replay_parks_and_closes_incomplete(self):
        from agentos.runner.fly_verify import CheckCellError
        runner = mock.Mock()
        runner.run.side_effect = CheckCellError("check_cell.no_report")
        graph, mission, run, service, allocation, _factory = self.replay(
            runner)
        runner.close.assert_called_once_with(completed=False)
        self.assertParkedUnavailable(service, mission, "check_cell.no_report")


class CandidatePipelineSourceContractTests(unittest.TestCase):
    """The ownership boundary, proven at the source level."""

    ROOT = Path(__file__).resolve().parents[1]

    def test_pipeline_never_calls_the_reducer_verbs(self):
        source = (self.ROOT / "agentos" / "candidate_pipeline.py").read_text(
            encoding="utf-8")
        for verb in ("_observe", "_command"):
            self.assertIsNone(
                re.search(verb + r"\s*\(", source),
                f"agentos/candidate_pipeline.py must not call {verb}")

    def test_service_no_longer_calls_the_moved_verification_seams(self):
        source = (self.ROOT / "agentos" / "service.py").read_text(
            encoding="utf-8")
        for seam in ("execute_impacted_verification", "check_move_only_lane",
                     "check_candidate_doc_claims", "enforce_artifact_policy"):
            self.assertIsNone(
                re.search(seam + r"\s*\(", source),
                f"agentos/service.py must not call {seam}")



if __name__ == "__main__":
    unittest.main()
