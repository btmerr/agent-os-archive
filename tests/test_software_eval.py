"""Hermetic tests for tools/software_eval.py.

Every test here runs against a fake dataset and a fake Docker seam: no
network, no real Docker daemon, no upstream SWE-bench-Live/MultiLang data,
no hidden test, and no gold patch ever leaves this process. The two CLI
subprocess tests only check that `docker` is genuinely absent from an
overridden PATH (or replaced by a small failing stub script), never that a
real Docker daemon exists.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.client
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
TOOLS_DIR = ROOT / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))
import software_eval as se  # noqa: E402

from tests.native_case import NativeCase, refuse_sqlite_graph  # noqa: E402


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


# --------------------------------------------------------------------------
# Fakes: dataset and Docker seams
# --------------------------------------------------------------------------

class FakeDatasetSource:
    """In-memory dataset seam: no network, no upstream data."""

    def __init__(self, records):
        self._records = list(records)
        self.load_calls: list[str] = []

    def load(self, revision):
        self.load_calls.append(revision)
        return list(self._records)


class FakeDockerRunner:
    """Scripted Docker seam: no real container is ever started.

    `scripts` maps a candidate's `docker_image` to the exact ordered queue
    of `DockerRunResult`s it should hand back, one per call, in call order
    (three base-reproduction calls followed by three gold-patch calls for
    an ordinary qualification). Every call is recorded so a test can
    inspect exactly what image/command/base_commit/patch/resource bounds
    were requested.
    """

    def __init__(self, scripts=None, default=None):
        self._scripts = {
            image: list(results) for image, results in (scripts or {}).items()
        }
        self._default = default or se.DockerRunResult(
            passed=True, exit_code=0, stdout="", stderr="")
        self.calls: list[dict] = []

    def run(self, *, image, command, base_commit, patch, timeout, cpus,
            memory, rebuild_cmds=(), print_cmds=()):
        self.calls.append({
            "image": image, "command": list(command),
            "base_commit": base_commit, "patch": patch, "timeout": timeout,
            "cpus": cpus, "memory": memory,
            "rebuild_cmds": list(rebuild_cmds),
            "print_cmds": list(print_cmds),
        })
        queue = self._scripts.get(image)
        if queue:
            return queue.pop(0)
        return self._default


# Container exit codes carry no verdict (a --keep-going suite exits
# nonzero in both arms); the fixture parser reads the printed report
# marker from the log, exactly like the real per-task parsers. FAIL's
# nonzero exit_code with a readable log doubles as proof that exit codes
# are ignored; INFRA (exit != 0 is only ever infrastructure now) proves
# the fail-closed skip.
FIXTURE_PARSER = (
    "def parser(log):\n"
    "    return {\"suite :: target\": "
    "(\"pass\" if \"TARGET-PASS\" in log else \"fail\"),\n"
    "            \"suite :: steady\": "
    "(\"pass\" if \"STEADY-FAIL\" not in log else \"fail\")}\n"
)
FAIL = se.DockerRunResult(
    passed=False, exit_code=0, stdout="report: target failed", stderr="")
PASS = se.DockerRunResult(
    passed=True, exit_code=0, stdout="report: TARGET-PASS", stderr="")
STEADY_BROKEN_PASS = se.DockerRunResult(
    passed=True, exit_code=0, stdout="report: TARGET-PASS STEADY-FAIL",
    stderr="")
INFRA = se.DockerRunResult(
    passed=False, exit_code=2, stdout="", stderr="git checkout failed")

QUALIFYING_SCRIPT = [FAIL, FAIL, FAIL, PASS, PASS, PASS]
INCONSISTENT_BASE_SCRIPT = [FAIL, PASS, FAIL, PASS, PASS, PASS]
NEVER_FIXED_SCRIPT = [FAIL, FAIL, FAIL, FAIL, FAIL, FAIL]


def make_record(task_id, language, *, image=None, base_commit="c" * 40,
                command=None, issue="Fix the reported bug.",
                test_patch="--- a/t\n+++ b/t\n", gold_patch="--- a/s\n+++ b/s\n",
                repo="acme/example", log_parser=None, fail_to_pass=None,
                pass_to_pass=None, rebuild_cmds=None, print_cmds=None):
    return {
        "task_id": task_id,
        "language": language,
        "issue": issue,
        "test_patch": test_patch,
        "gold_patch": gold_patch,
        "base_commit": base_commit,
        "docker_image": image or f"fake-registry/{task_id}:pinned",
        "command": list(["make", "test"] if command is None else command),
        "public_metadata": {"repo": repo},
        "log_parser": FIXTURE_PARSER if log_parser is None else log_parser,
        "fail_to_pass": (["suite :: target"] if fail_to_pass is None
                         else list(fail_to_pass)),
        "pass_to_pass": (["suite :: steady"] if pass_to_pass is None
                         else list(pass_to_pass)),
        "rebuild_cmds": list(rebuild_cmds or []),
        "print_cmds": list(print_cmds or []),
    }


def qualifying_dataset(per_language=2):
    """`per_language` distinct qualifying candidates for every required
    language, plus the FakeDockerRunner script that qualifies every one of
    them."""
    records = []
    scripts = {}
    for language in se.REQUIRED_LANGUAGES:
        for index in range(per_language):
            task_id = f"{language.lower()}-{index:04d}"
            record = make_record(task_id, language)
            records.append(record)
            scripts[record["docker_image"]] = list(QUALIFYING_SCRIPT)
    return records, scripts


class SoftwareEvalTestCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)
        # The deploy gate points AGENTOS_STATE_ROOT at a shard sandbox and
        # puts TMPDIR inside it, so every scratch path these tests create
        # would count as "under the production state root" and trip
        # reject_production_paths. Pin the guard's env override to a decoy
        # sibling instead: scratch cells never live under it, and the
        # production-path rejection tests exercise the guard against it
        # through _default_production_state_root() exactly as before.
        decoy = self.tmp_path / "decoy-production-state-root"
        decoy.mkdir()
        env_patch = mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(decoy)})
        env_patch.start()
        self.addCleanup(env_patch.stop)


# --------------------------------------------------------------------------
# Source pins
# --------------------------------------------------------------------------

class SourcePinTest(SoftwareEvalTestCase):
    def test_dataset_revision_is_pinned(self):
        self.assertEqual(
            se.DATASET_REVISION, "c34e508cb39f09c0369c62cb30bb24a9a86ed379")

    def test_evaluator_commit_is_pinned(self):
        self.assertEqual(
            se.EVALUATOR_COMMIT, "70ec57e852e3f2d195790fe71f553e272c691833")

    def test_prepare_loads_the_pinned_revision(self):
        records, scripts = qualifying_dataset()
        dataset = FakeDatasetSource(records)
        runner = FakeDockerRunner(scripts)
        se.prepare(
            dataset_source=dataset, runner=runner,
            output_path=self.tmp_path / "manifest.json",
            docker_check=lambda: None,
        )
        self.assertEqual(dataset.load_calls, [se.DATASET_REVISION])

    def test_manifest_binds_both_pinned_revisions(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        manifest = se.build_manifest(selected)
        self.assertEqual(
            manifest["pinned_revisions"],
            {"dataset_name": se.DATASET_NAME,
             "dataset_revision": se.DATASET_REVISION,
             "evaluator_commit": se.EVALUATOR_COMMIT})


# --------------------------------------------------------------------------
# Candidate record validation
# --------------------------------------------------------------------------

class CandidateRecordValidationTest(SoftwareEvalTestCase):
    def test_valid_record_loads(self):
        candidate = se.load_candidate(make_record("go-0001", "Go"))
        self.assertEqual(candidate.task_id, "go-0001")
        self.assertEqual(candidate.language, "Go")
        self.assertEqual(candidate.command, ("make", "test"))

    def test_rejects_non_mapping_record(self):
        with self.assertRaises(se.DatasetError):
            se.load_candidate(["not", "a", "mapping"])

    def _assert_missing_field_rejected(self, field, value):
        record = make_record("go-0001", "Go")
        record[field] = value
        with self.assertRaises(se.DatasetError):
            se.load_candidate(record)

    def test_empty_issue_rejected(self):
        self._assert_missing_field_rejected("issue", "")

    def test_whitespace_only_issue_rejected(self):
        self._assert_missing_field_rejected("issue", "   ")

    def test_missing_issue_key_rejected(self):
        record = make_record("go-0001", "Go")
        del record["issue"]
        with self.assertRaises(se.DatasetError):
            se.load_candidate(record)

    def test_empty_test_patch_rejected(self):
        self._assert_missing_field_rejected("test_patch", "")

    def test_empty_base_commit_rejected(self):
        self._assert_missing_field_rejected("base_commit", "")

    def test_empty_docker_image_rejected(self):
        self._assert_missing_field_rejected("docker_image", "")

    def test_non_string_base_commit_rejected(self):
        self._assert_missing_field_rejected("base_commit", 12345)

    def test_empty_command_rejected(self):
        record = make_record("go-0001", "Go", command=[])
        with self.assertRaises(se.DatasetError):
            se.load_candidate(record)

    def test_non_string_command_item_rejected(self):
        record = make_record("go-0001", "Go")
        record["command"] = ["make", 7]
        with self.assertRaises(se.DatasetError):
            se.load_candidate(record)

    def test_load_candidates_validates_every_record(self):
        good = make_record("go-0001", "Go")
        bad = make_record("go-0002", "Go", issue="")
        with self.assertRaises(se.DatasetError):
            se.load_candidates([good, bad])


# --------------------------------------------------------------------------
# Deterministic selection
# --------------------------------------------------------------------------

class DeterministicSelectionTest(SoftwareEvalTestCase):
    def test_selects_two_lexicographically_first_qualifiers_per_language(self):
        records, scripts = qualifying_dataset(per_language=3)
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        for language in se.REQUIRED_LANGUAGES:
            task_ids = sorted(c.task_id for c in selected[language])
            self.assertEqual(
                task_ids, [f"{language.lower()}-0000", f"{language.lower()}-0001"])

    def test_input_ordering_cannot_change_the_selected_task_ids(self):
        records, scripts = qualifying_dataset(per_language=3)
        forward = se.load_candidates(records)
        backward = se.load_candidates(list(reversed(records)))
        shuffled_raw = records[1::2] + records[0::2][::-1]
        shuffled = se.load_candidates(shuffled_raw)

        def selected_ids(candidates):
            outcome = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
            return {
                language: sorted(c.task_id for c in items)
                for language, items in outcome.items()
            }

        forward_result = selected_ids(forward)
        backward_result = selected_ids(backward)
        shuffled_result = selected_ids(shuffled)
        self.assertEqual(forward_result, backward_result)
        self.assertEqual(forward_result, shuffled_result)

    def test_unrecognized_language_is_ignored(self):
        records, scripts = qualifying_dataset(per_language=2)
        records.append(make_record("python-0000", "Python"))
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        self.assertNotIn("Python", selected)

    def test_saturated_language_is_never_qualified_against_again(self):
        records, scripts = qualifying_dataset(per_language=3)
        candidates = se.load_candidates(records)
        runner = FakeDockerRunner(scripts)
        se.select_qualifiers(candidates, runner)
        third_go_image = "fake-registry/go-0002:pinned"
        self.assertFalse(
            any(call["image"] == third_go_image for call in runner.calls))


# --------------------------------------------------------------------------
# Qualification counts and resource bounds
# --------------------------------------------------------------------------

class UpstreamSemanticsTest(SoftwareEvalTestCase):
    """The corrected qualification protocol: verdicts come from the task's
    own log parser over FAIL_TO_PASS / PASS_TO_PASS, never exit codes."""

    def _candidate(self):
        return se.load_candidate(make_record("sem-0001", "Go"))

    def test_exit_code_zero_carries_no_verdict(self):
        """The real script always exits 0 when infrastructure succeeded (a
        --keep-going suite's own exit code is deliberately swallowed), so a
        clean exit with a failing parsed report is a reproduction, and the
        same clean exit with a passing report is a pass — the parser alone
        decides."""
        candidate = self._candidate()
        self.assertEqual({r.exit_code for r in QUALIFYING_SCRIPT}, {0})
        runner = FakeDockerRunner(
            {candidate.docker_image: list(QUALIFYING_SCRIPT)})
        outcome = se.qualify_candidate(candidate, runner)
        self.assertTrue(outcome.qualified)

    def test_gold_run_breaking_a_pass_to_pass_test_disqualifies(self):
        candidate = self._candidate()
        runner = FakeDockerRunner({candidate.docker_image: [
            FAIL, FAIL, FAIL,
            STEADY_BROKEN_PASS, STEADY_BROKEN_PASS, STEADY_BROKEN_PASS]})
        outcome = se.qualify_candidate(candidate, runner)
        self.assertTrue(outcome.consistent)
        self.assertFalse(outcome.qualified)

    def test_infrastructure_exit_is_a_diagnosed_skip_not_a_reproduction(self):
        """A nonzero container exit means checkout/apply/rebuild/print
        failed; judging its empty log would fake a reproduction. The
        candidate is skipped with a diagnostic; the sweep continues."""
        candidate = self._candidate()
        runner = FakeDockerRunner({candidate.docker_image: [INFRA] * 6})
        with self.assertRaises(se.LogParserError):
            se.qualify_candidate(candidate, runner)
        with self.assertRaises(se.UnderfilledLanguageError):
            se.select_qualifiers([candidate], runner)

    def test_run_phase_forwards_rebuild_and_print_commands(self):
        candidate = se.load_candidate(make_record(
            "sem-0002", "Go", rebuild_cmds=["go mod download"],
            print_cmds=["cat reports/x.json"]))
        runner = FakeDockerRunner(
            {candidate.docker_image: list(QUALIFYING_SCRIPT)})
        se.qualify_candidate(candidate, runner)
        self.assertEqual(runner.calls[0]["rebuild_cmds"], ["go mod download"])
        self.assertEqual(runner.calls[0]["print_cmds"], ["cat reports/x.json"])

    def test_real_runner_script_shape(self):
        """checkout/apply/rebuild under set -e, tests under set +e, report
        print under set -e, exit 0, and NO network isolation (rebuild
        commands fetch pinned dependencies)."""
        captured = {}
        def fake_run(argv, **kwargs):
            captured["argv"] = argv
            import subprocess as sp
            return sp.CompletedProcess(argv, 0, b"", b"")
        runner = se.DockerCLIRunner(run=fake_run)
        runner.run(image="img",
                   command=["mkdir -p reports; make test"],
                   base_commit="a" * 40, patch="--- a/x\n",
                   timeout=10, cpus=1, memory="1g",
                   rebuild_cmds=["go mod download"],
                   print_cmds=["cat reports/r.json"])
        argv = captured["argv"]
        self.assertNotIn("--network", argv)
        script = argv[-1]
        # Shell fragments join raw -- the dataset's compound command
        # survives verbatim instead of being quoted into one word.
        self.assertIn("mkdir -p reports; make test", script)
        self.assertLess(script.index("go mod download"),
                        script.index("make test"))
        # A report baked into the image must never reach the parser.
        self.assertLess(script.index("rm -f -- reports/r.json"),
                        script.index("make test"))
        self.assertIn("rm -f -- reports/r.json 2>/dev/null || true", script)
        self.assertLess(script.index("set +e"), script.index("make test"))
        self.assertLess(script.index("make test"),
                        script.index("cat reports/r.json"))
        self.assertTrue(script.endswith("exit 0"))

    def test_non_selected_candidate_images_are_pruned(self):
        """Task images run 3-25GB; the first real sweep filled the disk.
        Non-qualifying candidates' images are removed; qualifiers keep
        theirs for the pilot."""
        loser = se.load_candidate(make_record("aa-loser", "Go"))
        winners, scripts = qualifying_dataset()
        candidates = [se.load_candidate(r) for r in winners] + [loser]
        scripts[loser.docker_image] = list(NEVER_FIXED_SCRIPT)
        class PruningRunner(FakeDockerRunner):
            def __init__(self, scripts):
                super().__init__(scripts)
                self.removed = []
            def remove_image(self, image):
                self.removed.append(image)
        runner = PruningRunner(scripts)
        selected = se.select_qualifiers(candidates, runner)
        self.assertIn(loser.docker_image, runner.removed)
        for language, records in selected.items():
            for record in records:
                self.assertNotIn(record.docker_image, runner.removed)


class QualificationTest(SoftwareEvalTestCase):
    def test_three_fails_then_three_passes_qualifies(self):
        candidate = se.load_candidate(make_record("go-0001", "Go"))
        runner = FakeDockerRunner({candidate.docker_image: list(QUALIFYING_SCRIPT)})
        outcome = se.qualify_candidate(candidate, runner)
        self.assertTrue(outcome.consistent)
        self.assertTrue(outcome.qualified)

    def test_inconsistent_base_runs_are_not_qualified_and_not_consistent(self):
        candidate = se.load_candidate(make_record("go-0001", "Go"))
        runner = FakeDockerRunner(
            {candidate.docker_image: list(INCONSISTENT_BASE_SCRIPT)})
        outcome = se.qualify_candidate(candidate, runner)
        self.assertFalse(outcome.consistent)
        self.assertFalse(outcome.qualified)

    def test_consistent_but_never_reproduced_is_not_qualified(self):
        candidate = se.load_candidate(make_record("go-0001", "Go"))
        runner = FakeDockerRunner(
            {candidate.docker_image: list(NEVER_FIXED_SCRIPT)})
        outcome = se.qualify_candidate(candidate, runner)
        self.assertTrue(outcome.consistent)
        self.assertFalse(outcome.qualified)

    def test_inconsistent_candidate_is_skipped_not_fatal(self):
        """A flaky suite is exactly what qualification filters out. The
        first real sweep aborted entirely when its lexicographically first
        candidate (a timing-sensitive DNS suite) flaked once across six
        runs; a flake now skips that candidate and the sweep continues to
        a consistent replacement."""
        records, scripts = qualifying_dataset(per_language=2)
        scripts["fake-registry/go-0000:pinned"] = list(INCONSISTENT_BASE_SCRIPT)
        replacement = make_record("go-0002", "Go")
        records.append(replacement)
        scripts[replacement["docker_image"]] = list(QUALIFYING_SCRIPT)
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        chosen = [record.task_id for record in selected["Go"]]
        self.assertEqual(chosen, ["go-0001", "go-0002"])

    def test_every_run_carries_the_required_resource_bounds(self):
        candidate = se.load_candidate(make_record("go-0001", "Go"))
        runner = FakeDockerRunner({candidate.docker_image: list(QUALIFYING_SCRIPT)})
        se.qualify_candidate(candidate, runner)
        self.assertEqual(len(runner.calls), 6)
        for call in runner.calls:
            self.assertEqual(call["timeout"], 30 * 60)
            self.assertEqual(call["cpus"], 4)
            self.assertEqual(call["memory"], "16g")

    def test_base_runs_use_only_the_test_patch(self):
        candidate = se.load_candidate(make_record(
            "go-0001", "Go", test_patch="TEST-PATCH", gold_patch="GOLD-PATCH"))
        runner = FakeDockerRunner({candidate.docker_image: list(QUALIFYING_SCRIPT)})
        se.qualify_candidate(candidate, runner)
        base_calls, gold_calls = runner.calls[:3], runner.calls[3:]
        for call in base_calls:
            self.assertEqual(call["patch"], "TEST-PATCH")
        for call in gold_calls:
            self.assertIn("TEST-PATCH", call["patch"])
            self.assertIn("GOLD-PATCH", call["patch"])

    def test_docker_cli_runner_builds_bounded_argv(self):
        captured = {}

        def fake_run(argv, *, input, capture_output, timeout, check):
            captured["argv"] = argv
            captured["timeout"] = timeout
            return subprocess.CompletedProcess(
                argv, 0, stdout=b"", stderr=b"")

        runner = se.DockerCLIRunner(run=fake_run)
        result = runner.run(
            image="fake/image:pinned", command=["make", "test"],
            base_commit="deadbeef", patch="p",
            timeout=se.RUN_TIMEOUT_SECONDS, cpus=se.RUN_CPUS,
            memory=se.RUN_MEMORY)
        self.assertTrue(result.passed)
        self.assertIn("--cpus", captured["argv"])
        self.assertIn("4", captured["argv"])
        self.assertIn("--memory", captured["argv"])
        self.assertIn("16g", captured["argv"])
        self.assertEqual(captured["timeout"], se.RUN_TIMEOUT_SECONDS)

    def test_docker_cli_runner_reports_timeout_as_failure(self):
        def fake_run(argv, *, input, capture_output, timeout, check):
            raise subprocess.TimeoutExpired(cmd=argv, timeout=timeout)

        runner = se.DockerCLIRunner(run=fake_run)
        result = runner.run(
            image="fake/image:pinned", command=["make", "test"],
            base_commit="deadbeef", patch="p", timeout=1, cpus=4,
            memory="16g")
        self.assertFalse(result.passed)
        self.assertNotEqual(result.exit_code, 0)


# --------------------------------------------------------------------------
# Underfilled languages
# --------------------------------------------------------------------------

class UnderfilledLanguageTest(SoftwareEvalTestCase):
    def test_raises_when_a_language_has_too_few_qualifiers(self):
        records, scripts = qualifying_dataset(per_language=2)
        records = [r for r in records if not (
            r["language"] == "Rust" and r["task_id"] == "rust-0001")]
        candidates = se.load_candidates(records)
        with self.assertRaises(se.UnderfilledLanguageError) as ctx:
            se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        self.assertIn("Rust", str(ctx.exception))

    def test_prepare_writes_nothing_when_underfilled(self):
        records, scripts = qualifying_dataset(per_language=2)
        records = [r for r in records if r["task_id"] != "rust-0001"]
        output_path = self.tmp_path / "manifest.json"
        with self.assertRaises(se.UnderfilledLanguageError):
            se.prepare(
                dataset_source=FakeDatasetSource(records),
                runner=FakeDockerRunner(scripts), output_path=output_path,
                docker_check=lambda: None)
        self.assertFalse(output_path.exists())


# --------------------------------------------------------------------------
# Atomic output
# --------------------------------------------------------------------------

class AtomicOutputTest(SoftwareEvalTestCase):
    def test_prepare_writes_a_valid_manifest(self):
        records, scripts = qualifying_dataset()
        output_path = self.tmp_path / "nested" / "manifest.json"
        result = se.prepare(
            dataset_source=FakeDatasetSource(records),
            runner=FakeDockerRunner(scripts), output_path=output_path,
            docker_check=lambda: None)
        self.assertTrue(output_path.exists())
        on_disk = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, result.manifest)
        se.validate_manifest(on_disk)

    def test_no_temp_file_left_behind_on_success(self):
        records, scripts = qualifying_dataset()
        output_path = self.tmp_path / "manifest.json"
        se.prepare(
            dataset_source=FakeDatasetSource(records),
            runner=FakeDockerRunner(scripts), output_path=output_path,
            docker_check=lambda: None)
        leftovers = list(self.tmp_path.glob(".software_eval_manifest_*"))
        self.assertEqual(leftovers, [])

    def test_replace_failure_leaves_no_partial_output_and_no_leftover_temp(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        manifest = se.build_manifest(
            se.select_qualifiers(candidates, FakeDockerRunner(scripts)))
        output_path = self.tmp_path / "manifest.json"
        with mock.patch.object(se.os, "replace", side_effect=OSError("boom")):
            with self.assertRaises(OSError):
                se.write_manifest_atomic(manifest, output_path)
        self.assertFalse(output_path.exists())
        self.assertEqual(list(self.tmp_path.glob(".software_eval_manifest_*")), [])

    def test_atomic_write_replaces_existing_content_wholesale(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        selected_a = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        manifest_a = se.build_manifest(selected_a)
        output_path = self.tmp_path / "manifest.json"
        se.write_manifest_atomic(manifest_a, output_path)

        # A distinct second selection (different base commits) so manifest_b
        # is guaranteed to differ from manifest_a.
        selected_b = {
            language: [dataclasses.replace(candidate, base_commit="f" * 40)
                       for candidate in items]
            for language, items in selected_a.items()
        }
        manifest_b = se.build_manifest(selected_b)
        se.write_manifest_atomic(manifest_b, output_path)

        on_disk = json.loads(output_path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, manifest_b)
        self.assertNotEqual(manifest_a["digest"], manifest_b["digest"])


# --------------------------------------------------------------------------
# Manifest schema and digest binding
# --------------------------------------------------------------------------

class ManifestSchemaAndDigestTest(SoftwareEvalTestCase):
    def _manifest(self, per_language=2):
        records, scripts = qualifying_dataset(per_language=per_language)
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        return se.build_manifest(selected)

    def test_valid_manifest_passes(self):
        se.validate_manifest(self._manifest())

    def test_digest_matches_canonical_body(self):
        manifest = self._manifest()
        body = {k: v for k, v in manifest.items() if k != "digest"}
        self.assertEqual(se.digest_of(body), manifest["digest"])

    def test_tampered_digest_rejected(self):
        manifest = dict(self._manifest())
        manifest["digest"] = "0" * 64
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(manifest)

    def test_tampered_task_field_after_digest_rejected(self):
        manifest = dict(self._manifest())
        tasks = [dict(t) for t in manifest["tasks"]]
        tasks[0] = dict(tasks[0], base_commit="f" * 40)
        manifest = dict(manifest, tasks=tasks)
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(manifest)

    def test_missing_top_level_key_rejected(self):
        manifest = dict(self._manifest())
        del manifest["pinned_revisions"]
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(manifest)

    def test_wrong_pinned_revision_rejected(self):
        manifest = self._manifest()
        body = {k: v for k, v in manifest.items() if k != "digest"}
        body["pinned_revisions"] = dict(
            body["pinned_revisions"], dataset_revision="0" * 40)
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(tampered)

    def test_wrong_task_count_for_language_rejected(self):
        manifest = self._manifest()
        body = {k: v for k, v in manifest.items() if k != "digest"}
        body["tasks"] = body["tasks"][1:]
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(tampered)

    def test_duplicate_task_id_rejected(self):
        manifest = self._manifest()
        body = {k: v for k, v in manifest.items() if k != "digest"}
        body["tasks"] = [body["tasks"][0], body["tasks"][0]] + body["tasks"][2:]
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(tampered)

    def test_out_of_order_tasks_rejected(self):
        manifest = self._manifest()
        body = {k: v for k, v in manifest.items() if k != "digest"}
        body["tasks"] = list(reversed(body["tasks"]))
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(tampered)

    def test_manifest_never_contains_gold_patch_or_test_patch_text(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        manifest = se.build_manifest(selected)
        blob = se.canonical_json(manifest)
        for candidates_for_language in selected.values():
            for candidate in candidates_for_language:
                self.assertNotIn(candidate.gold_patch, blob)
                self.assertNotIn(candidate.test_patch, blob)


# --------------------------------------------------------------------------
# Forbidden fields (recursive)
# --------------------------------------------------------------------------

class ForbiddenFieldsTest(SoftwareEvalTestCase):
    def test_clean_structure_passes(self):
        se._scan_forbidden_fields({"task_id": "x", "nested": {"repo": "y"}})

    def test_top_level_forbidden_field_rejected(self):
        with self.assertRaises(se.ManifestValidationError):
            se._scan_forbidden_fields({"gold_patch": "cheat"})

    def test_nested_dict_forbidden_field_rejected(self):
        with self.assertRaises(se.ManifestValidationError):
            se._scan_forbidden_fields({"outer": {"hidden_tests": ["t1"]}})

    def test_forbidden_field_inside_list_of_dicts_rejected(self):
        with self.assertRaises(se.ManifestValidationError):
            se._scan_forbidden_fields(
                {"tasks": [{"task_id": "a"}, {"command_override": ["rm"]}]})

    def test_hyphenated_and_cased_variants_rejected(self):
        with self.assertRaises(se.ManifestValidationError):
            se._scan_forbidden_fields({"Hidden-Test": "x"})

    def test_hint_variants_rejected(self):
        for key in ("hint", "hints", "hint_text"):
            with self.assertRaises(se.ManifestValidationError):
                se._scan_forbidden_fields({key: "nope"})

    def test_validate_manifest_rejects_forbidden_field_smuggled_in(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        manifest = se.build_manifest(selected)
        body = {k: v for k, v in manifest.items() if k != "digest"}
        tasks = [dict(t) for t in body["tasks"]]
        tasks[0] = dict(tasks[0], gold_patch="cheat")
        body["tasks"] = tasks
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ManifestValidationError):
            se.validate_manifest(tampered)


# --------------------------------------------------------------------------
# Docker prerequisites
# --------------------------------------------------------------------------

class DockerPrerequisitesTest(SoftwareEvalTestCase):
    def test_missing_docker_binary_raises_one_clear_error(self):
        with self.assertRaises(se.DockerUnavailableError) as ctx:
            se.check_docker_available(which=lambda name: None)
        self.assertIn("Docker", str(ctx.exception))

    def test_unreachable_daemon_raises(self):
        def raising_run(*args, **kwargs):
            raise OSError("no daemon")

        with self.assertRaises(se.DockerUnavailableError):
            se.check_docker_available(
                which=lambda name: "/usr/bin/docker", run=raising_run)

    def test_nonzero_docker_info_raises(self):
        def failing_run(*args, **kwargs):
            return subprocess.CompletedProcess(args, 1, stdout=b"", stderr=b"")

        with self.assertRaises(se.DockerUnavailableError):
            se.check_docker_available(
                which=lambda name: "/usr/bin/docker", run=failing_run)

    def test_available_docker_does_not_raise(self):
        def ok_run(*args, **kwargs):
            return subprocess.CompletedProcess(args, 0, stdout=b"", stderr=b"")

        se.check_docker_available(
            which=lambda name: "/usr/bin/docker", run=ok_run)


class DockerPrerequisitesCliTest(SoftwareEvalTestCase):
    """Runs the real CLI as a subprocess with `docker` genuinely absent (or
    replaced by a failing stub) from PATH -- no real Docker daemon involved."""

    def _run_cli(self, bin_dir):
        output_path = self.tmp_path / "manifest.json"
        env = dict(os.environ)
        env["PATH"] = str(bin_dir)
        completed = subprocess.run(
            [sys.executable, "-P", str(TOOLS_DIR / "software_eval.py"), "prepare",
             "--output", str(output_path)],
            capture_output=True, text=True, timeout=30, env=env,
        )
        return completed, output_path

    def test_missing_docker_exits_nonzero_with_clear_message_no_traceback(self):
        empty_bin = self.tmp_path / "empty-bin"
        empty_bin.mkdir()
        completed, output_path = self._run_cli(empty_bin)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Docker", completed.stdout + completed.stderr)
        self.assertNotIn("Traceback", completed.stdout + completed.stderr)
        self.assertFalse(output_path.exists())

    def test_failing_docker_daemon_exits_nonzero_with_clear_message_no_traceback(self):
        bin_dir = self.tmp_path / "fake-bin"
        bin_dir.mkdir()
        stub = bin_dir / "docker"
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
        completed, output_path = self._run_cli(bin_dir)
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("Docker", completed.stdout + completed.stderr)
        self.assertNotIn("Traceback", completed.stdout + completed.stderr)
        self.assertFalse(output_path.exists())


# --------------------------------------------------------------------------
# Broker: loopback binding, fixed-task behavior, command isolation
# --------------------------------------------------------------------------

def _valid_manifest_and_runner():
    records, scripts = qualifying_dataset()
    candidates = se.load_candidates(records)
    selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
    manifest = se.build_manifest(selected)
    return manifest, selected


class BrokerLoopbackBindingTest(SoftwareEvalTestCase):
    def test_binds_to_loopback_by_default(self):
        manifest, _ = _valid_manifest_and_runner()
        task_id = manifest["tasks"][0]["task_id"]
        broker = se.VerificationBroker(
            manifest=manifest, task_id=task_id, runner=FakeDockerRunner())
        try:
            self.assertEqual(broker.address()[0], "127.0.0.1")
        finally:
            broker.shutdown()

    def test_rejects_non_loopback_host(self):
        manifest, _ = _valid_manifest_and_runner()
        task_id = manifest["tasks"][0]["task_id"]
        with self.assertRaises(se.BrokerError):
            se.VerificationBroker(
                manifest=manifest, task_id=task_id, runner=FakeDockerRunner(),
                host="0.0.0.0")

    def test_rejects_unknown_task_id(self):
        manifest, _ = _valid_manifest_and_runner()
        with self.assertRaises(se.BrokerError):
            se.VerificationBroker(
                manifest=manifest, task_id="not-a-real-task",
                runner=FakeDockerRunner())

    def test_rejects_invalid_manifest(self):
        with self.assertRaises(se.ManifestValidationError):
            se.VerificationBroker(
                manifest={"not": "a manifest"}, task_id="x",
                runner=FakeDockerRunner())


class BrokerFixedTaskAndIsolationTest(SoftwareEvalTestCase):
    def setUp(self):
        super().setUp()
        self.manifest, self.selected = _valid_manifest_and_runner()
        self.fixed_task = self.manifest["tasks"][0]
        self.other_task = self.manifest["tasks"][1]
        self.runner = FakeDockerRunner(default=se.DockerRunResult(
            passed=True, exit_code=0, stdout="ok", stderr=""))
        self.broker = se.VerificationBroker(
            manifest=self.manifest, task_id=self.fixed_task["task_id"],
            runner=self.runner)
        self.broker.serve_in_background()
        self.addCleanup(self.broker.shutdown)
        self.host, self.port = self.broker.address()

    def _post(self, path, payload_bytes):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request(
                "POST", path, body=payload_bytes,
                headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            body = response.read()
            return response.status, body
        finally:
            conn.close()

    def test_accepts_a_patch_and_invokes_the_fixed_tasks_image_and_command(self):
        status, body = self._post("/verify", json.dumps({"patch": "diff"}).encode())
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["task_id"], self.fixed_task["task_id"])
        self.assertTrue(payload["passed"])
        self.assertEqual(len(self.runner.calls), 1)
        call = self.runner.calls[0]
        self.assertEqual(call["image"], self.fixed_task["image"])
        self.assertEqual(call["command"], self.fixed_task["command"])
        self.assertEqual(call["base_commit"], self.fixed_task["base_commit"])
        self.assertEqual(call["patch"], "diff")
        self.assertEqual(call["timeout"], se.RUN_TIMEOUT_SECONDS)
        self.assertEqual(call["cpus"], se.RUN_CPUS)
        self.assertEqual(call["memory"], se.RUN_MEMORY)

    def test_client_cannot_redirect_to_a_different_task_image_or_command(self):
        malicious = {
            "patch": "diff",
            "task_id": self.other_task["task_id"],
            "image": "attacker/image:latest",
            "command": ["rm", "-rf", "/"],
            "base_commit": "0" * 40,
            "gold_patch": "cheat",
            "hidden_tests": ["secret_test"],
        }
        status, _ = self._post("/verify", json.dumps(malicious).encode())
        self.assertEqual(status, 400)
        self.assertEqual(self.runner.calls, [])

    def test_only_patch_field_is_ever_accepted(self):
        status, _ = self._post(
            "/verify", json.dumps({"patch": "diff", "extra": "field"}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(self.runner.calls, [])

    def test_non_string_patch_rejected(self):
        status, _ = self._post("/verify", json.dumps({"patch": 12345}).encode())
        self.assertEqual(status, 400)
        self.assertEqual(self.runner.calls, [])

    def test_get_is_refused(self):
        conn = http.client.HTTPConnection(self.host, self.port, timeout=5)
        try:
            conn.request("GET", "/verify")
            response = conn.getresponse()
            response.read()
            self.assertEqual(response.status, 405)
        finally:
            conn.close()

    def test_unknown_path_refused(self):
        status, _ = self._post("/other", json.dumps({"patch": "diff"}).encode())
        self.assertEqual(status, 404)

    def test_broker_stays_fixed_to_its_task_across_multiple_requests(self):
        for _ in range(3):
            status, body = self._post(
                "/verify", json.dumps({"patch": "diff"}).encode())
            self.assertEqual(status, 200)
            payload = json.loads(body)
            self.assertEqual(payload["task_id"], self.fixed_task["task_id"])
        self.assertEqual(len(self.runner.calls), 3)
        self.assertTrue(
            all(call["image"] == self.fixed_task["image"]
                for call in self.runner.calls))


# --------------------------------------------------------------------------
# Paired experiment execution: fakes for every seam
# --------------------------------------------------------------------------

class FakeCellEnvironmentProvisioner:
    """In-memory cell environment allocation: no git, no real worktree.

    `patches` is the shared, cell-id-keyed registry a fake runtime writes a
    produced diff into and `patch_of` reads back from -- standing in for
    the real relationship where both sides operate on the same worktree.
    """

    def __init__(self):
        self.provisioned: dict[str, se.CellEnvironment] = {}
        self.provision_calls: list[str] = []
        self.patches: dict[str, str] = {}
        self._cell_id_by_worktree: dict[str, str] = {}

    def provision(self, *, root, cell_id, task):
        self.provision_calls.append(cell_id)
        safe = cell_id.replace(":", "_")
        cell_dir = Path(root) / "cells" / safe
        env = se.CellEnvironment(
            repo_root=str(cell_dir / "repo"),
            state_root=str(cell_dir / "state"),
            worktree_path=str(cell_dir / "worktree"),
            base_commit=str(task["base_commit"]),
            branch_name=f"agentos/{safe}",
        )
        self.provisioned[cell_id] = env
        self._cell_id_by_worktree[env.worktree_path] = cell_id
        return env

    def cell_id_for(self, env):
        return self._cell_id_by_worktree[env.worktree_path]

    def patch_of(self, env):
        return self.patches.get(self.cell_id_for(env), "")


class FakeDirectCodexRuntime:
    """Scripted direct-Codex seam: `outcomes[cell_id]` is an ordered queue
    of `EngineRunOutcome`s, one per call; the last-scripted (or the default
    success) repeats once the queue is empty."""

    def __init__(self, *, provisioner, default_status=se.CELL_SUCCEEDED):
        self.provisioner = provisioner
        self.outcomes: dict[str, list] = {}
        self.patches: dict[str, str] = {}
        self.default_status = default_status
        self.calls: list[dict] = []

    def run(self, *, env, prompt, model, resume_session_id):
        cell_id = self.provisioner.cell_id_for(env)
        self.calls.append({
            "cell_id": cell_id, "prompt": prompt, "model": model,
            "resume_session_id": resume_session_id,
        })
        queue = self.outcomes.get(cell_id)
        outcome = (queue.pop(0) if queue
                  else se.EngineRunOutcome(status=self.default_status))
        if (outcome.status != se.CELL_QUOTA_PAUSED
                and cell_id in self.patches):
            self.provisioner.patches[cell_id] = self.patches[cell_id]
        return outcome


class FakeBrokerClient:
    """Scripted patch-only broker seam: `fail_on` names task ids whose
    grading raises `BrokerError`, standing in for a real grading refusal."""

    def __init__(self):
        self.calls: list[dict] = []
        self.fail_on: set[str] = set()

    def grade(self, *, manifest, task_id, patch):
        self.calls.append({"task_id": task_id, "patch": patch})
        if task_id in self.fail_on:
            raise se.BrokerError(f"grading refused for {task_id!r}")
        return {"task_id": task_id, "passed": True, "patch_bytes": len(patch)}


def make_judgment(*, material_defect=False, score=4):
    return {
        "scores": {
            category: {"score": score, "note": f"note for {category}"}
            for category in se.JUDGE_CATEGORIES
        },
        "material_defect": material_defect,
    }


class FakeJudgeClient:
    """Scripted Grok judge seam: `queued[task_id]` is an ordered queue of
    results, one per call, where each result is either a judgment mapping,
    `se.JudgeUnavailableError` (raised), or any other malformed mapping. A
    default valid judgment repeats once a task's queue is empty."""

    def __init__(self, *, default_material_defect=False):
        self.calls: list[dict] = []
        self.queued: dict[str, list] = {}
        self._default_material_defect = default_material_defect

    def judge(self, *, task_text, patch, instructions):
        self.calls.append({
            "task_text": task_text, "patch": patch,
            "instructions": instructions,
        })
        queue = self.queued.get(patch)
        result = queue.pop(0) if queue else make_judgment(
            material_defect=self._default_material_defect)
        if isinstance(result, Exception):
            raise result
        return result


def make_fixed_specs(manifest):
    return {
        task["task_id"]: {"goal": f"Ship a fix for {task['task_id']}."}
        for task in manifest["tasks"]
    }


class ExperimentTestCase(SoftwareEvalTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.tmp_path / "experiments"
        records, scripts = qualifying_dataset(per_language=2)
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        self.manifest = se.build_manifest(selected)
        self.fixed_specs = make_fixed_specs(self.manifest)
        self.provider_config = se.ProviderConfig(
            direct_codex_model="gpt-test")
        self.provisioner = FakeCellEnvironmentProvisioner()
        self.direct_runtime = FakeDirectCodexRuntime(
            provisioner=self.provisioner)
        self.broker_client = FakeBrokerClient()
        self.judge_client = FakeJudgeClient()

    def _seams(self, **overrides):
        seams = dict(
            manifest=self.manifest, fixed_specs=self.fixed_specs,
            provider_config=self.provider_config,
            environment_provisioner=self.provisioner,
            direct_runtime=self.direct_runtime,
            broker_client=self.broker_client,
            judge_client=self.judge_client)
        seams.update(overrides)
        return seams

    def run_experiment(self, experiment_id="exp-1", **overrides):
        return se.run_experiment(
            experiment_id=experiment_id, root=self.root,
            **self._seams(**overrides))

    def resume_experiment(self, experiment_id="exp-1", **overrides):
        return se.resume_experiment(
            experiment_id=experiment_id, root=self.root,
            **self._seams(**overrides))

    def cell_id(self, task_index, track, arm):
        return se.cell_id_for(
            self.manifest["tasks"][task_index]["task_id"], track, arm)


# --------------------------------------------------------------------------
# The complete task x track x arm matrix
# --------------------------------------------------------------------------

class ExperimentMatrixTest(ExperimentTestCase):
    def test_exactly_one_cell_per_task_track_and_arm(self):
        experiment = self.run_experiment()
        counts: dict[tuple, int] = {}
        for cell in experiment.cells.values():
            key = (cell.task_id, cell.track, cell.arm)
            counts[key] = counts.get(key, 0) + 1
        task_ids = {task["task_id"] for task in self.manifest["tasks"]}
        for task_id in task_ids:
            for track in se.TRACKS:
                for arm in se.ARMS:
                    self.assertEqual(counts.get((task_id, track, arm)), 1)
        self.assertEqual(
            len(experiment.cells), len(task_ids) * len(se.TRACKS) * len(se.ARMS))
        self.assertEqual(se.ARMS, (se.ARM_DIRECT_CODEX,))

    def test_every_cell_environment_is_distinct(self):
        experiment = self.run_experiment()
        seen: set[str] = set()
        for cell in experiment.cells.values():
            for path in se._cell_env(cell).paths():
                self.assertNotIn(path, seen)
                seen.add(path)

    def test_resume_never_reprovisions_any_cell_environment(self):
        self.run_experiment()
        before = list(self.provisioner.provision_calls)
        self.resume_experiment()
        self.assertEqual(self.provisioner.provision_calls, before)


# --------------------------------------------------------------------------
# Production-path refusal
# --------------------------------------------------------------------------

class OnlyTaskSmokeTest(ExperimentTestCase):
    """The pre-pilot smoke: cells build for one named task against the
    full validated manifest; an unknown task id refuses."""

    def test_only_task_builds_every_cell_for_that_task(self):
        target = self.manifest["tasks"][0]["task_id"]
        experiment = self.run_experiment(only_task=target)
        self.assertEqual(len(experiment.cells), len(se.TRACKS) * len(se.ARMS))
        for cell in experiment.cells.values():
            self.assertEqual(cell.task_id, target)

    def test_only_task_unknown_id_refuses(self):
        with self.assertRaises(se.ExperimentError):
            self.run_experiment(only_task="no-such-task")


class ProductionPathRejectionTest(ExperimentTestCase):
    def test_repo_root_under_this_tools_own_repository_rejected(self):
        real_provision = self.provisioner.provision

        def poisoned(*, root, cell_id, task):
            env = real_provision(root=root, cell_id=cell_id, task=task)
            return dataclasses.replace(
                env, repo_root=str(se._PRODUCTION_REPO_ROOT / "evil"))

        self.provisioner.provision = poisoned
        with self.assertRaises(se.ProductionPathError):
            self.run_experiment()

    def test_state_root_under_default_production_state_root_rejected(self):
        production = se._default_production_state_root()
        real_provision = self.provisioner.provision

        def poisoned(*, root, cell_id, task):
            env = real_provision(root=root, cell_id=cell_id, task=task)
            return dataclasses.replace(
                env, state_root=str(production / "scratch"))

        self.provisioner.provision = poisoned
        with self.assertRaises(se.ProductionPathError):
            self.run_experiment()

    def test_managed_checkout_root_rejected(self):
        real_provision = self.provisioner.provision

        def poisoned(*, root, cell_id, task):
            env = real_provision(root=root, cell_id=cell_id, task=task)
            return dataclasses.replace(
                env, worktree_path=str(
                    se._PRODUCTION_MANAGED_CHECKOUT / "scratch"))

        self.provisioner.provision = poisoned
        with self.assertRaises(se.ProductionPathError):
            self.run_experiment()

    def test_ordinary_scratch_paths_are_accepted(self):
        self.run_experiment()  # must not raise


# --------------------------------------------------------------------------
# Direct-Codex arm: bypasses planning, approval, verification, review
# --------------------------------------------------------------------------

class DirectCodexBypassTest(ExperimentTestCase):
    def test_every_direct_cell_invokes_the_direct_engine_exactly_once(self):
        experiment = self.run_experiment()
        direct_ids = {cid for cid, cell in experiment.cells.items()
                     if cell.arm == se.ARM_DIRECT_CODEX}
        called = [c["cell_id"] for c in self.direct_runtime.calls]
        self.assertEqual(sorted(called), sorted(direct_ids))


# --------------------------------------------------------------------------
# Public task content given to the direct-Codex arm
# --------------------------------------------------------------------------

class DirectPromptContentTest(ExperimentTestCase):
    def test_raw_issue_prompt_is_the_issue_plus_the_environment_note(self):
        experiment = self.run_experiment()
        self.assertTrue(experiment.cells)  # exercised below
        task = self.manifest["tasks"][0]
        direct_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        direct_prompt = next(
            c["prompt"] for c in self.direct_runtime.calls
            if c["cell_id"] == direct_id)
        self.assertTrue(
            direct_prompt.startswith(task["public_metadata"]["issue"]))
        self.assertIn("Environment note", direct_prompt)
        self.assertEqual(direct_prompt, se.task_content_for(
            task, se.TRACK_RAW_ISSUE, self.fixed_specs))

    def test_fixed_spec_prompt_is_the_canonical_spec_json(self):
        self.run_experiment()
        task_id = self.manifest["tasks"][0]["task_id"]
        direct_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        direct_prompt = next(
            c["prompt"] for c in self.direct_runtime.calls
            if c["cell_id"] == direct_id)
        self.assertEqual(direct_prompt, se.canonical_json(self.fixed_specs[task_id]))
        self.assertEqual(json.loads(direct_prompt), self.fixed_specs[task_id])


# --------------------------------------------------------------------------
# Quota pauses are durable and resumable; everything else is terminal
# --------------------------------------------------------------------------

class DirectCodexQuotaPauseResumeTest(ExperimentTestCase):
    def test_quota_pause_then_resume_continues_the_same_session_and_environment(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.outcomes[cell_id] = [se.EngineRunOutcome(
            status=se.CELL_QUOTA_PAUSED, session_id="sess-42",
            reason="rate_limit",
            quota={"state": "cooldown", "family": "rate_limit"})]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertEqual(cell.status, se.CELL_QUOTA_PAUSED)
        self.assertEqual(cell.session_id, "sess-42")
        self.assertIsNone(cell.candidate_patch)
        env_before = se._cell_env(cell)
        calls_before = len(self.direct_runtime.calls)

        self.direct_runtime.patches[cell_id] = "--- a/x\n+++ b/x\n"
        resumed = self.resume_experiment()
        resumed_cell = resumed.cells[cell_id]
        self.assertEqual(resumed_cell.status, se.CELL_SUCCEEDED)
        self.assertEqual(se._cell_env(resumed_cell), env_before)
        self.assertEqual(len(self.direct_runtime.calls), calls_before + 1)
        self.assertEqual(
            self.direct_runtime.calls[-1]["resume_session_id"], "sess-42")
        self.assertIsNotNone(resumed_cell.broker_grade)

    def test_only_the_paused_cell_is_continued_on_resume(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.outcomes[cell_id] = [se.EngineRunOutcome(
            status=se.CELL_QUOTA_PAUSED,
            quota={"state": "cooldown", "family": "rate_limit"})]
        self.run_experiment()
        direct_cells = sum(
            1 for cell in self.provisioner.provisioned
            if cell.endswith(f"::{se.ARM_DIRECT_CODEX}"))
        calls_before = len(self.direct_runtime.calls)
        self.assertEqual(calls_before, direct_cells)
        self.resume_experiment()
        self.assertEqual(len(self.direct_runtime.calls), calls_before + 1)


class ResumeIdempotencyTest(ExperimentTestCase):
    def test_completed_cells_are_never_rerun_on_resume(self):
        experiment = self.run_experiment()
        direct_calls_before = len(self.direct_runtime.calls)
        resumed = self.resume_experiment()
        self.assertEqual(len(self.direct_runtime.calls), direct_calls_before)
        self.assertEqual(resumed.cells.keys(), experiment.cells.keys())

    def test_run_refuses_to_overwrite_an_existing_experiment(self):
        self.run_experiment()
        with self.assertRaises(se.ExperimentError):
            self.run_experiment()


# --------------------------------------------------------------------------
# Provider pinning: no fallback, ever
# --------------------------------------------------------------------------

class ProviderPinningTest(ExperimentTestCase):
    def test_every_cell_uses_the_pinned_provider(self):
        self.run_experiment()
        for call in self.direct_runtime.calls:
            self.assertEqual(call["model"], self.provider_config.direct_codex_model)

    def test_provider_is_unchanged_after_a_quota_pause_and_across_resume(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.outcomes[cell_id] = [se.EngineRunOutcome(
            status=se.CELL_QUOTA_PAUSED, session_id="s1",
            quota={"state": "cooldown", "family": "rate_limit"})]
        self.run_experiment()
        self.resume_experiment()
        models = {c["model"] for c in self.direct_runtime.calls
                 if c["cell_id"] == cell_id}
        self.assertEqual(models, {self.provider_config.direct_codex_model})


# --------------------------------------------------------------------------
# Resume identity validation
# --------------------------------------------------------------------------

class ResumeValidationTest(ExperimentTestCase):
    def _tamper_persisted_cell(self, experiment, cell_id, **field_updates):
        path = se._experiment_file(self.root, experiment.experiment_id)
        raw = json.loads(path.read_text(encoding="utf-8"))
        raw["cells"][cell_id].update(field_updates)
        se._atomic_write_text(
            se.canonical_json(raw), path, prefix=".software_eval_experiment_")

    def test_unknown_experiment_refused(self):
        with self.assertRaises(se.ExperimentNotFoundError):
            self.resume_experiment(experiment_id="does-not-exist")

    def test_manifest_digest_mismatch_refused(self):
        self.run_experiment()
        body = {k: v for k, v in self.manifest.items() if k != "digest"}
        tasks = [dict(t) for t in body["tasks"]]
        tasks[0] = dict(tasks[0], base_commit="f" * 40)
        body["tasks"] = tasks
        tampered = dict(body, digest=se.digest_of(body))
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment(manifest=tampered)

    def test_fixed_spec_mismatch_refused(self):
        self.run_experiment()
        task_id = self.manifest["tasks"][0]["task_id"]
        tampered_specs = dict(self.fixed_specs)
        tampered_specs[task_id] = {"goal": "A completely different goal."}
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment(fixed_specs=tampered_specs)

    def test_provider_config_mismatch_refused(self):
        self.run_experiment()
        other = dataclasses.replace(
            self.provider_config, direct_codex_model="a-different-model")
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment(provider_config=other)

    def test_persisted_base_commit_tamper_refused(self):
        experiment = self.run_experiment()
        cell_id = next(iter(experiment.cells))
        self._tamper_persisted_cell(experiment, cell_id, base_commit="f" * 40)
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment()

    def test_persisted_task_content_digest_tamper_refused(self):
        experiment = self.run_experiment()
        cell_id = next(iter(experiment.cells))
        self._tamper_persisted_cell(
            experiment, cell_id, task_content_digest="0" * 64)
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment()

    def test_persisted_track_tamper_refused(self):
        experiment = self.run_experiment()
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self._tamper_persisted_cell(
            experiment, cell_id, track=se.TRACK_RAW_ISSUE)
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment()

    def test_persisted_arm_tamper_refused(self):
        experiment = self.run_experiment()
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self._tamper_persisted_cell(
            experiment, cell_id, arm="agent_os")
        with self.assertRaises(se.ExperimentValidationError):
            self.resume_experiment()


# --------------------------------------------------------------------------
# Fixed-spec validation
# --------------------------------------------------------------------------

class FixedSpecValidationTest(ExperimentTestCase):
    def test_missing_task_spec_rejected(self):
        specs = dict(self.fixed_specs)
        del specs[next(iter(specs))]
        with self.assertRaises(se.FixedSpecValidationError):
            se.validate_fixed_specs(self.manifest, specs)

    def test_empty_goal_rejected(self):
        specs = dict(self.fixed_specs)
        first = next(iter(specs))
        specs[first] = {"goal": "   "}
        with self.assertRaises(se.FixedSpecValidationError):
            se.validate_fixed_specs(self.manifest, specs)

    def test_forbidden_field_in_fixed_spec_rejected(self):
        specs = dict(self.fixed_specs)
        first = next(iter(specs))
        specs[first] = dict(specs[first], gold_patch="cheat")
        with self.assertRaises(se.FixedSpecValidationError):
            se.validate_fixed_specs(self.manifest, specs)

    def test_run_experiment_rejects_forbidden_fixed_spec_before_provisioning(self):
        specs = dict(self.fixed_specs)
        first = next(iter(specs))
        specs[first] = dict(specs[first], hidden_tests=["t1"])
        with self.assertRaises(se.FixedSpecValidationError):
            self.run_experiment(fixed_specs=specs)
        self.assertEqual(self.provisioner.provision_calls, [])


# --------------------------------------------------------------------------
# Local-only termination and broker grading of every outcome kind
# --------------------------------------------------------------------------

class LocalTerminationAndGradingTest(ExperimentTestCase):
    def test_successful_cell_grades_its_patch(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        task_id = self.manifest["tasks"][0]["task_id"]
        self.direct_runtime.patches[cell_id] = "--- a/f\n+++ b/f\n"
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertEqual(cell.status, se.CELL_SUCCEEDED)
        self.assertEqual(cell.candidate_patch, "--- a/f\n+++ b/f\n")
        self.assertIsNotNone(cell.broker_grade)
        self.assertTrue(any(
            c["task_id"] == task_id and c["patch"] == cell.candidate_patch
            for c in self.broker_client.calls))

    def test_failed_cell_still_grades_its_patch(self):
        cell_id = self.cell_id(2, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.outcomes[cell_id] = [se.EngineRunOutcome(
            status=se.CELL_FAILED, reason="exit_code=1")]
        self.direct_runtime.patches[cell_id] = "--- a/h\n+++ b/h\n"
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertEqual(cell.status, se.CELL_FAILED)
        self.assertIsNotNone(cell.broker_grade)

    def test_cell_with_no_produced_patch_is_never_graded(self):
        experiment = self.run_experiment()
        for cell in experiment.cells.values():
            if cell.candidate_patch is None:
                self.assertIsNone(cell.broker_grade)
        self.assertTrue(any(
            cell.candidate_patch is None for cell in experiment.cells.values()))

    def test_broker_grading_failure_propagates(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        task_id = self.manifest["tasks"][0]["task_id"]
        self.direct_runtime.patches[cell_id] = "--- a/i\n+++ b/i\n"
        self.broker_client.fail_on.add(task_id)
        with self.assertRaises(se.BrokerError):
            self.run_experiment()


# --------------------------------------------------------------------------
# Forbidden-field absence in every persisted/captured surface
# --------------------------------------------------------------------------

class ForbiddenFieldAbsenceTest(ExperimentTestCase):
    def test_persisted_experiment_never_carries_a_forbidden_field(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/j\n+++ b/j\n"
        experiment = self.run_experiment()
        se._scan_forbidden_fields(experiment.to_dict())

    def test_captured_direct_prompts_never_contain_gold_or_test_patch_text(self):
        self.run_experiment()
        for call in self.direct_runtime.calls:
            self.assertNotIn("gold_patch", call["prompt"])
            self.assertNotIn("test_patch", call["prompt"])


# --------------------------------------------------------------------------
# LocalLoopbackBrokerClient: the real grading seam over a real loopback
# broker, backed by a fake Docker runner
# --------------------------------------------------------------------------

class LocalLoopbackBrokerClientTest(SoftwareEvalTestCase):
    def _manifest(self):
        records, scripts = qualifying_dataset()
        candidates = se.load_candidates(records)
        selected = se.select_qualifiers(candidates, FakeDockerRunner(scripts))
        return se.build_manifest(selected)

    def test_grades_a_patch_through_a_real_loopback_broker(self):
        manifest = self._manifest()
        task_id = manifest["tasks"][0]["task_id"]
        runner = FakeDockerRunner(default=se.DockerRunResult(
            passed=True, exit_code=0, stdout="ok", stderr=""))
        client = se.LocalLoopbackBrokerClient(runner=runner)
        result = client.grade(manifest=manifest, task_id=task_id, patch="diff-text")
        self.assertEqual(result["task_id"], task_id)
        self.assertTrue(result["passed"])
        self.assertEqual(runner.calls[-1]["patch"], "diff-text")

    def test_unknown_task_id_raises_broker_error(self):
        manifest = self._manifest()
        client = se.LocalLoopbackBrokerClient(runner=FakeDockerRunner())
        with self.assertRaises(se.BrokerError):
            client.grade(manifest=manifest, task_id="not-a-real-task", patch="x")


# --------------------------------------------------------------------------
# RealCellEnvironmentProvisioner: argv-building seams only (DI'd `run`,
# same pattern as `DockerCLIRunner` above) -- no real git or network.
# --------------------------------------------------------------------------

class RealCellEnvironmentProvisionerTest(SoftwareEvalTestCase):
    def test_clone_uses_the_repo_slug_and_base_commit_then_drops_origin(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        provisioner = se.RealCellEnvironmentProvisioner(run=fake_run)
        dest = self.tmp_path / "repo"
        provisioner._clone("acme/example", "c" * 40, dest)
        self.assertIn(
            ["git", "clone", "--no-single-branch",
             "https://github.com/acme/example.git", str(dest)],
            calls)
        self.assertIn(["git", "checkout", "--detach", "c" * 40], calls)
        self.assertIn(["git", "remote", "remove", "origin"], calls)

    def test_clone_without_a_repo_slug_raises(self):
        provisioner = se.RealCellEnvironmentProvisioner(
            run=lambda *a, **k: None)
        with self.assertRaises(se.ExperimentError):
            provisioner._clone("", "c" * 40, self.tmp_path / "repo")

    def test_clone_failure_raises(self):
        def failing_run(argv, **kwargs):
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="boom")

        provisioner = se.RealCellEnvironmentProvisioner(run=failing_run)
        with self.assertRaises(se.ExperimentError):
            provisioner._clone("acme/example", "c" * 40, self.tmp_path / "repo")

    def test_patch_of_is_the_staged_worktree_diff(self):
        """Direct-arm cells edit the worktree in place; the candidate is
        the staged diff against base."""
        calls = []

        def fake_run(argv, **kwargs):
            calls.append(argv)
            if argv[:2] == ["git", "diff"]:
                return subprocess.CompletedProcess(argv, 0, stdout="DIFF", stderr="")
            return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

        provisioner = se.RealCellEnvironmentProvisioner(run=fake_run)
        env = se.CellEnvironment(
            repo_root="r", state_root="s",
            worktree_path=str(self.tmp_path), base_commit="c" * 40,
            branch_name="b")
        self.assertEqual(provisioner.patch_of(env), "DIFF")
        self.assertIn(["git", "add", "-A"], calls)
        self.assertIn(["git", "diff", "--cached", "c" * 40], calls)


# --------------------------------------------------------------------------
# CLI parsing for `run`/`resume` (argument shape only)
# --------------------------------------------------------------------------

class RunResumeCLIParsingTest(unittest.TestCase):
    def test_run_parses_required_and_default_arguments(self):
        parser = se.build_arg_parser()
        args = parser.parse_args([
            "run", "--manifest", "m.json", "--fixed-specs", "f.json",
            "--output-root", "out", "--experiment-id", "exp-1"])
        self.assertEqual(args.command, "run")
        self.assertEqual(args.experiment_id, "exp-1")
        self.assertIsNone(args.direct_codex_model)
        self.assertFalse(hasattr(args, "agent_os_planning_engine"))

    def test_resume_parses_the_positional_experiment_id(self):
        parser = se.build_arg_parser()
        args = parser.parse_args([
            "resume", "exp-1", "--manifest", "m.json",
            "--fixed-specs", "f.json", "--output-root", "out"])
        self.assertEqual(args.command, "resume")
        self.assertEqual(args.experiment_id, "exp-1")


# --------------------------------------------------------------------------
# Blinded Grok judge: schema validation, retry-then-incomplete, anonymized
# request content
# --------------------------------------------------------------------------

class JudgmentValidationTest(unittest.TestCase):
    def test_valid_judgment_passes(self):
        self.assertTrue(se.validate_judgment(make_judgment()))

    def test_non_bool_material_defect_rejected(self):
        judgment = make_judgment()
        judgment["material_defect"] = "yes"
        self.assertFalse(se.validate_judgment(judgment))

    def test_missing_category_rejected(self):
        judgment = make_judgment()
        del judgment["scores"]["security"]
        self.assertFalse(se.validate_judgment(judgment))

    def test_extra_category_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["extra"] = {"score": 3, "note": "n"}
        self.assertFalse(se.validate_judgment(judgment))

    def test_score_out_of_range_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["correctness"]["score"] = 6
        self.assertFalse(se.validate_judgment(judgment))

    def test_score_zero_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["correctness"]["score"] = 0
        self.assertFalse(se.validate_judgment(judgment))

    def test_non_integer_score_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["correctness"]["score"] = 3.5
        self.assertFalse(se.validate_judgment(judgment))

    def test_bool_score_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["correctness"]["score"] = True
        self.assertFalse(se.validate_judgment(judgment))

    def test_empty_note_rejected(self):
        judgment = make_judgment()
        judgment["scores"]["correctness"]["note"] = "  "
        self.assertFalse(se.validate_judgment(judgment))

    def test_non_mapping_rejected(self):
        self.assertFalse(se.validate_judgment("not-a-mapping"))
        self.assertFalse(se.validate_judgment(None))


class JudgeRequestContentTest(ExperimentTestCase):
    def test_evaluator_runs_before_the_judge(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/order\n+++ b/order\n"
        self.run_experiment()
        self.assertTrue(self.broker_client.calls)
        self.assertTrue(self.judge_client.calls)

    def test_request_carries_only_task_patch_and_instructions(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/anon\n+++ b/anon\n"
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        call = next(c for c in self.judge_client.calls
                   if c["patch"] == "--- a/anon\n+++ b/anon\n")
        self.assertEqual(set(call), {"task_text", "patch", "instructions"})
        task = self.manifest["tasks"][0]
        self.assertTrue(
            call["task_text"].startswith(task["public_metadata"]["issue"]))
        self.assertIsNotNone(cell.broker_grade)

    def test_raw_issue_request_is_byte_identical_to_the_direct_prompt(self):
        cell_id_direct = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id_direct] = "--- a/p\n+++ b/p\n"
        self.run_experiment()
        call = next(c for c in self.judge_client.calls
                   if c["patch"] == "--- a/p\n+++ b/p\n")
        prompt_call = next(c for c in self.direct_runtime.calls
                          if c["cell_id"] == cell_id_direct)
        self.assertEqual(call["task_text"], prompt_call["prompt"])

    def test_fixed_spec_request_is_byte_identical_to_the_direct_prompt(self):
        cell_id_direct = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id_direct] = "--- a/q\n+++ b/q\n"
        self.run_experiment()
        call = next(c for c in self.judge_client.calls
                   if c["patch"] == "--- a/q\n+++ b/q\n")
        prompt_call = next(c for c in self.direct_runtime.calls
                          if c["cell_id"] == cell_id_direct)
        self.assertEqual(call["task_text"], prompt_call["prompt"])

    def test_request_never_contains_gold_or_test_patch_text(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/g\n+++ b/g\n"
        self.run_experiment()
        for call in self.judge_client.calls:
            self.assertNotIn("gold_patch", call["task_text"])
            self.assertNotIn("test_patch", call["task_text"])


class JudgeRetryTest(ExperimentTestCase):
    def test_malformed_once_then_valid_succeeds_with_a_byte_identical_retry(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/retry-ok\n+++ b/retry-ok\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            {"scores": {}, "material_defect": "not-a-bool"},
            make_judgment(material_defect=False),
        ]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertFalse(cell.judge_incomplete)
        self.assertIsNotNone(cell.judge_result)
        calls = [c for c in self.judge_client.calls if c["patch"] == patch]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], calls[1])

    def test_unavailable_once_then_valid_succeeds_with_a_byte_identical_retry(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/retry-avail\n+++ b/retry-avail\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), make_judgment(material_defect=True)]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertFalse(cell.judge_incomplete)
        self.assertTrue(cell.judge_result["material_defect"])

    def test_two_malformed_failures_mark_incomplete_never_failed(self):
        cell_id = self.cell_id(1, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        patch = "--- a/two-bad\n+++ b/two-bad\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            {"scores": {}, "material_defect": "no"},
            {"scores": {}, "material_defect": "no"},
        ]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertTrue(cell.judge_incomplete)
        self.assertIsNone(cell.judge_result)
        self.assertNotEqual(cell.status, se.CELL_FAILED)
        self.assertEqual(cell.status, se.CELL_SUCCEEDED)
        self.assertEqual(
            len([c for c in self.judge_client.calls if c["patch"] == patch]), 2)

    def test_two_unavailable_failures_mark_incomplete_never_failed(self):
        cell_id = self.cell_id(2, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/two-down\n+++ b/two-down\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertTrue(cell.judge_incomplete)
        self.assertIsNone(cell.judge_result)
        self.assertNotEqual(cell.status, se.CELL_FAILED)

    def test_a_third_attempt_is_never_made(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/no-third\n+++ b/no-third\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down"),
            make_judgment(),  # never reached
        ]
        self.run_experiment()
        self.assertEqual(
            len([c for c in self.judge_client.calls if c["patch"] == patch]), 2)


class JudgeResumeOnlyRetriesJudgeTest(ExperimentTestCase):
    def test_resume_retries_only_the_judge_not_the_runtime(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/resume-judge\n+++ b/resume-judge\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        experiment = self.run_experiment()
        cell = experiment.cells[cell_id]
        self.assertTrue(cell.judge_incomplete)
        self.assertEqual(cell.status, se.CELL_SUCCEEDED)
        direct_calls_before = len(self.direct_runtime.calls)

        self.judge_client.queued[patch] = [make_judgment(material_defect=False)]
        resumed = self.resume_experiment()
        resumed_cell = resumed.cells[cell_id]
        self.assertFalse(resumed_cell.judge_incomplete)
        self.assertIsNotNone(resumed_cell.judge_result)
        self.assertEqual(len(self.direct_runtime.calls), direct_calls_before)
        self.assertEqual(resumed_cell.status, se.CELL_SUCCEEDED)

    def test_resume_leaves_a_still_incomplete_cell_incomplete(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/still-incomplete\n+++ b/still-incomplete\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        self.run_experiment()

        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        resumed = self.resume_experiment()
        self.assertTrue(resumed.cells[cell_id].judge_incomplete)


# --------------------------------------------------------------------------
# Classification: accepted_change, verifier_false_pass, escaped_defect,
# reviewer_catch, false_block
# --------------------------------------------------------------------------

def make_cell(
    *, cell_id="t::raw_issue::direct_codex", task_id="t",
    track=se.TRACK_RAW_ISSUE, arm=se.ARM_DIRECT_CODEX,
    status=se.CELL_SUCCEEDED, candidate_patch="--- a/x\n+++ b/x\n",
    broker_grade=None, judge_result=None, judge_incomplete=False,
    intervention_count=0,
):
    return se.Cell(
        cell_id=cell_id, task_id=task_id, track=track, arm=arm, status=status,
        provider={"engine": "codex"}, task_content_digest="digest",
        repo_root="/repo", state_root="/state",
        worktree_path="/wt", base_commit="c" * 40, branch_name="branch",
        candidate_patch=candidate_patch, broker_grade=broker_grade,
        judge_result=judge_result, judge_incomplete=judge_incomplete,
        intervention_count=intervention_count,
    )


class ClassificationTest(unittest.TestCase):
    def test_accepted_change_when_verifier_passes_and_not_blocked(self):
        row = se.classify_cell(make_cell(
            broker_grade={"passed": True},
            judge_result=make_judgment(material_defect=False)))
        self.assertEqual(row["status"], "graded")
        self.assertTrue(row["accepted_change"])
        self.assertFalse(row["verifier_false_pass"])
        self.assertFalse(row["escaped_defect"])
        self.assertFalse(row["reviewer_catch"])
        self.assertFalse(row["false_block"])

    def test_verifier_false_pass_escapes_when_never_blocked(self):
        row = se.classify_cell(make_cell(
            status=se.CELL_SUCCEEDED, broker_grade={"passed": True},
            judge_result=make_judgment(material_defect=True)))
        self.assertTrue(row["verifier_false_pass"])
        self.assertTrue(row["escaped_defect"])
        self.assertTrue(row["accepted_change"])
        self.assertFalse(row["reviewer_catch"])

    def test_reviewer_catch_when_blocked_after_verifier_false_pass(self):
        row = se.classify_cell(make_cell(
            status=se.CELL_BLOCKED,
            broker_grade={"passed": True},
            judge_result=make_judgment(material_defect=True)))
        self.assertTrue(row["verifier_false_pass"])
        self.assertTrue(row["reviewer_catch"])
        self.assertFalse(row["escaped_defect"])
        self.assertFalse(row["accepted_change"])

    def test_false_block_when_blocked_but_no_material_defect(self):
        row = se.classify_cell(make_cell(
            status=se.CELL_BLOCKED,
            broker_grade={"passed": True},
            judge_result=make_judgment(material_defect=False)))
        self.assertTrue(row["false_block"])
        self.assertFalse(row["accepted_change"])
        self.assertFalse(row["reviewer_catch"])

    def test_false_block_when_verifier_fails_but_no_material_defect(self):
        row = se.classify_cell(make_cell(
            broker_grade={"passed": False},
            judge_result=make_judgment(material_defect=False)))
        self.assertTrue(row["false_block"])
        self.assertFalse(row["accepted_change"])

    def test_incomplete_cell_excluded_from_every_fact(self):
        row = se.classify_cell(make_cell(judge_incomplete=True, judge_result=None))
        self.assertEqual(row["status"], "incomplete")
        for key in ("accepted_change", "verifier_false_pass", "escaped_defect",
                   "reviewer_catch", "false_block"):
            self.assertIsNone(row[key])

    def test_no_patch_cell_is_a_certain_non_acceptance(self):
        row = se.classify_cell(make_cell(
            candidate_patch=None, broker_grade=None, judge_result=None,
            status=se.CELL_NEEDS_INPUT))
        self.assertEqual(row["status"], "no_patch")
        self.assertFalse(row["accepted_change"])
        self.assertIsNone(row["verifier_false_pass"])

    def test_aggregate_excludes_incomplete_from_every_rate_denominator(self):
        rows = [
            se.classify_cell(make_cell(
                cell_id="a", broker_grade={"passed": True},
                judge_result=make_judgment(material_defect=False))),
            se.classify_cell(make_cell(
                cell_id="b", judge_incomplete=True, judge_result=None)),
        ]
        agg = se.aggregate_classification(rows)
        self.assertEqual(agg["incomplete_count"], 1)
        self.assertEqual(agg["accepted_change"]["denominator"], 1)
        self.assertEqual(agg["accepted_change"]["count"], 1)

    def test_escaped_defect_is_a_subset_of_verifier_false_pass(self):
        rows = [
            se.classify_cell(make_cell(
                cell_id="a", status=se.CELL_SUCCEEDED,
                broker_grade={"passed": True},
                judge_result=make_judgment(material_defect=True))),
            se.classify_cell(make_cell(
                cell_id="b", status=se.CELL_BLOCKED,
                broker_grade={"passed": True},
                judge_result=make_judgment(material_defect=True))),
        ]
        agg = se.aggregate_classification(rows)
        self.assertEqual(agg["verifier_false_pass"]["count"], 2)
        self.assertEqual(agg["escaped_defect"]["count"], 1)
        self.assertLessEqual(
            agg["escaped_defect"]["count"], agg["verifier_false_pass"]["count"])


# --------------------------------------------------------------------------
# Durable Evidence recording: idempotency and incomplete-judge resumability
# --------------------------------------------------------------------------

class EvidenceRecordingTest(ExperimentTestCase, NativeCase):
    def setUp(self):
        super().setUp()
        # SoftwareEvalTestCase.setUp does not chain, so the native graph
        # comes from an explicit NativeCase.setUp.
        NativeCase.setUp(self)
        self.evidence_graph = self.graph

    def _evidence(self, kind=None):
        nodes = self.evidence_graph.iter_type("Evidence")
        return [n for n in nodes if kind is None or n.payload.get("kind") == kind]

    def test_records_experiment_cell_and_run_evidence_for_every_settled_cell(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/rec\n+++ b/rec\n"
        experiment = self.run_experiment()
        result = se.record_settled_evidence(self.evidence_graph, experiment)
        self.assertTrue(result["run_node_ids"])
        self.assertEqual(len(self._evidence("software_eval_experiment")), 1)
        settled = [c for c in experiment.cells.values()
                  if c.status in se.CELL_TERMINAL_STATUSES]
        self.assertEqual(len(self._evidence("software_eval_cell")), len(settled))
        self.assertEqual(len(self._evidence("software_eval_run")), len(settled))

    def test_second_call_never_duplicates_settled_evidence(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/dup\n+++ b/dup\n"
        experiment = self.run_experiment()
        se.record_settled_evidence(self.evidence_graph, experiment)
        before = len(self._evidence())
        se.record_settled_evidence(self.evidence_graph, experiment)
        self.assertEqual(len(self._evidence()), before)

    def test_incomplete_judge_cell_is_recorded_once_and_not_duplicated_while_incomplete(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/still-open\n+++ b/still-open\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        experiment = self.run_experiment()
        se.record_settled_evidence(self.evidence_graph, experiment)
        runs = [n for n in self._evidence("software_eval_run")
               if n.payload["cell_id"] == cell_id]
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs[0].payload["judge_incomplete"])
        se.record_settled_evidence(self.evidence_graph, experiment)
        runs_again = [n for n in self._evidence("software_eval_run")
                     if n.payload["cell_id"] == cell_id]
        self.assertEqual(len(runs_again), 1)

    def test_resolution_after_resume_supersedes_the_incomplete_run_without_duplicating_afterward(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/resolves\n+++ b/resolves\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        experiment = self.run_experiment()
        se.record_settled_evidence(self.evidence_graph, experiment)
        incomplete_run = next(
            n for n in self._evidence("software_eval_run")
            if n.payload["cell_id"] == cell_id)

        self.judge_client.queued[patch] = [make_judgment(material_defect=False)]
        resumed = self.resume_experiment()
        se.record_settled_evidence(self.evidence_graph, resumed)
        runs = [n for n in self._evidence("software_eval_run")
               if n.payload["cell_id"] == cell_id]
        self.assertEqual(len(runs), 2)
        newest = max(runs, key=lambda n: n.id)
        self.assertFalse(newest.payload["judge_incomplete"])
        superseded = self.evidence_graph.neighbors(
            newest.id, edge_type="supersedes", direction="out")
        self.assertTrue(any(node.id == incomplete_run.id
                            for _edge, node in superseded))

        se.record_settled_evidence(self.evidence_graph, resumed)
        runs_final = [n for n in self._evidence("software_eval_run")
                     if n.payload["cell_id"] == cell_id]
        self.assertEqual(len(runs_final), 2)

    def test_no_forbidden_field_in_recorded_evidence(self):
        cell_id = self.cell_id(0, se.TRACK_FIXED_SPEC, se.ARM_DIRECT_CODEX)
        self.direct_runtime.patches[cell_id] = "--- a/clean\n+++ b/clean\n"
        experiment = self.run_experiment()
        se.record_settled_evidence(self.evidence_graph, experiment)
        for node in self._evidence():
            se._scan_forbidden_fields(dict(node.payload))


# --------------------------------------------------------------------------
# report/compare: read-side projections over recorded Evidence
# --------------------------------------------------------------------------

class ReportAndCompareTest(ExperimentTestCase, NativeCase):
    def setUp(self):
        super().setUp()
        # SoftwareEvalTestCase.setUp does not chain, so the native graph
        # comes from an explicit NativeCase.setUp.
        NativeCase.setUp(self)
        self.evidence_graph = self.graph

    def _settle(self, experiment_id="exp-1"):
        cell_direct = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch_direct = "--- a/direct\n+++ b/direct\n"
        self.direct_runtime.patches[cell_direct] = patch_direct
        self.judge_client.queued[patch_direct] = [
            make_judgment(material_defect=False, score=2)]
        experiment = self.run_experiment(experiment_id=experiment_id)
        se.record_settled_evidence(self.evidence_graph, experiment)
        return experiment, cell_direct

    def test_report_shows_cell_facts_and_overall_accepted_change_rate(self):
        experiment, cell_direct = self._settle()
        result = se.report(self.evidence_graph, experiment.experiment_id)
        self.assertEqual(result["experiment_id"], experiment.experiment_id)
        # The paired quality lift and review rate measured the retired
        # Agent OS arm and are no longer reported.
        self.assertNotIn("quality_lift", result["overall"])
        self.assertNotIn("review_rate", result["overall"])
        self.assertTrue(any(c["cell_id"] == cell_direct for c in result["cells"]))
        overall = result["overall"]["classification"]["accepted_change"]
        self.assertGreaterEqual(overall["denominator"], 1)
        self.assertIsNotNone(overall["rate"])

    def test_report_splits_raw_issue_and_fixed_spec_sections(self):
        experiment, _ = self._settle()
        result = se.report(self.evidence_graph, experiment.experiment_id)
        self.assertIn(se.TRACK_RAW_ISSUE, result["by_track"])
        self.assertIn(se.TRACK_FIXED_SPEC, result["by_track"])
        raw_cells = result["by_track"][se.TRACK_RAW_ISSUE]["cell_count"]
        self.assertGreaterEqual(raw_cells, 2)

    def test_report_never_coerces_incomplete_or_unknown_cost_to_zero(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/incomp\n+++ b/incomp\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        experiment = self.run_experiment()
        se.record_settled_evidence(self.evidence_graph, experiment)
        result = se.report(self.evidence_graph, experiment.experiment_id)
        overall = result["overall"]
        self.assertGreaterEqual(overall["classification"]["incomplete_count"], 1)
        cost = overall["cost_per_accepted_change"]
        self.assertIsNone(cost["known_total_usd"])

    def test_compare_labels_an_incomplete_run_and_its_resolved_successor(self):
        cell_id = self.cell_id(0, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch = "--- a/rejudged\n+++ b/rejudged\n"
        self.direct_runtime.patches[cell_id] = patch
        self.judge_client.queued[patch] = [
            se.JudgeUnavailableError("down"), se.JudgeUnavailableError("down")]
        se.record_settled_evidence(self.evidence_graph, self.run_experiment())
        self.judge_client.queued[patch] = [make_judgment(material_defect=False)]
        se.record_settled_evidence(self.evidence_graph, self.resume_experiment())
        first, second = sorted(
            (n for n in self.evidence_graph.iter_type("Evidence")
             if n.payload.get("kind") == "software_eval_run"
             and n.payload["cell_id"] == cell_id), key=lambda n: n.id)
        result = se.compare(self.evidence_graph, first.id, second.id)
        self.assertEqual(result["run_a"]["arm"], se.ARM_DIRECT_CODEX)
        self.assertEqual(result["run_b"]["arm"], se.ARM_DIRECT_CODEX)
        self.assertIsNone(result["quality_delta"])
        self.assertIsNone(result["cost_delta"])
        self.assertEqual(result["intervention_delta"], 0)

    def test_compare_refuses_mismatched_task(self):
        experiment, cell_direct = self._settle()
        other_direct = self.cell_id(1, se.TRACK_RAW_ISSUE, se.ARM_DIRECT_CODEX)
        patch_other = "--- a/other\n+++ b/other\n"
        self.direct_runtime.patches[other_direct] = patch_other
        self.judge_client.queued[patch_other] = [
            make_judgment(material_defect=False)]
        experiment2 = self.run_experiment(experiment_id="exp-2")
        se.record_settled_evidence(self.evidence_graph, experiment2)
        run_a = next(
            n for n in self.evidence_graph.iter_type("Evidence")
            if n.payload.get("kind") == "software_eval_run"
            and n.payload["cell_id"] == cell_direct)
        run_b = next(
            n for n in self.evidence_graph.iter_type("Evidence")
            if n.payload.get("kind") == "software_eval_run"
            and n.payload["cell_id"] == other_direct)
        with self.assertRaises(se.ExperimentValidationError):
            se.compare(self.evidence_graph, run_a.id, run_b.id)

    def test_compare_refuses_an_id_that_is_not_a_run_evidence_node(self):
        experiment, cell_direct = self._settle()
        run_direct = next(
            n for n in self.evidence_graph.iter_type("Evidence")
            if n.payload.get("kind") == "software_eval_run"
            and n.payload["cell_id"] == cell_direct)
        with self.assertRaises(se.ExperimentError):
            se.compare(self.evidence_graph, run_direct.id, "not-a-real-id")


    def _native_state_root(self) -> Path:
        """A state root whose postgres.json selects this test's project."""
        root = (self.tmp_path / "production-state").resolve()
        root.mkdir(mode=0o700)
        dsn = root / "runtime.dsn"
        dsn.write_text(self.runtime_dsn, encoding="utf-8")
        dsn.chmod(0o600)
        host = self.identities.host(self.scope.workspace, "software eval fixture")
        config = root / "postgres.json"
        config.write_text(json.dumps({
            "version": 1, "workspace": str(self.scope.workspace),
            "principal": str(self.scope.principal), "project": str(self.project),
            "host": str(host), "dsn_file": str(dsn),
            "blobs_dir": str(root / "blobs")}), encoding="utf-8")
        config.chmod(0o600)
        return root

    def _main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
            code = se.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_report_and_compare_cli_read_the_native_production_graph(self):
        experiment, cell_direct = self._settle()
        graph_path = self._native_state_root() / "graph.sqlite3"
        code, out, err = self._main(
            ["report", experiment.experiment_id, "--graph", str(graph_path)])
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out),
                         se.report(self.evidence_graph, experiment.experiment_id))
        runs = {n.payload["cell_id"]: n.id
                for n in self.evidence_graph.iter_type("Evidence")
                if n.payload.get("kind") == "software_eval_run"}
        code, out, err = self._main(
            ["compare", runs[cell_direct], runs[cell_direct], "--graph", str(graph_path)])
        self.assertEqual((code, err), (0, ""))
        self.assertAlmostEqual(json.loads(out)["quality_delta"], 0.0)
        # No SQLite graph is created beside the native configuration.
        self.assertFalse(graph_path.exists())

    def test_cli_refuses_a_state_root_without_a_native_graph(self):
        retired = self.tmp_path / "retired-state"
        retired.mkdir()
        graph_path = retired / "graph.sqlite3"
        code, out, err = self._main(["report", "exp-1", "--graph", str(graph_path)])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("experiment.native_graph_required", err)
        self.assertEqual(list(retired.iterdir()), [])


# --------------------------------------------------------------------------
# Evidence recording and reads on the native PostgreSQL graph
# --------------------------------------------------------------------------

def _native_cell(cell_id, task_id, *, score):
    return se.Cell(
        cell_id=cell_id, task_id=task_id, track=se.TRACK_RAW_ISSUE,
        arm=se.ARM_DIRECT_CODEX,
        status=se.CELL_SUCCEEDED, provider={"engine": "codex"}, task_content_digest="digest",
        repo_root="/repo", state_root="/state",
        worktree_path="/wt", base_commit="c" * 40, branch_name="branch",
        candidate_patch="--- a/x\n+++ b/x\n", broker_grade={"passed": True},
        judge_result=make_judgment(material_defect=False, score=score),
        judge_incomplete=False, intervention_count=0)


class NativeEvidenceRecordingTest(NativeCase):
    """record_settled_evidence, report and scoreboard_block on a ProjectGraph,
    which refuses an unbounded nodes_of_type read (storage.invalid_page_size)."""

    def experiment(self):
        cells = [_native_cell("t1::raw_issue::direct_codex", "t1", score=2),
                 _native_cell("t2::raw_issue::direct_codex", "t2", score=5)]
        return se.Experiment(
            experiment_id="exp-native", manifest_digest="m" * 8, fixed_specs_digest="f" * 8,
            provider_config=se.ProviderConfig(direct_codex_model="gpt-test"),
            cells={cell.cell_id: cell for cell in cells})

    def evidence(self, kind):
        return list(self.graph.iter_type("Evidence", payload={"kind": kind}))

    def test_records_once_and_reads_back_through_bounded_pages(self):
        # Evidence of another kind is never read as software-eval evidence.
        self.graph.put_node("Evidence", {"kind": "harness_eval_run"}, {"creator": "harness_eval"})
        experiment = self.experiment()
        first = se.record_settled_evidence(self.graph, experiment)
        self.assertEqual(len(first["run_node_ids"]), 2)
        second = se.record_settled_evidence(self.graph, experiment)
        self.assertEqual((second["cell_node_ids"], second["run_node_ids"]), ([], []))
        self.assertEqual(second["experiment_node_id"], first["experiment_node_id"])
        self.assertEqual(len(self.evidence(se.EVIDENCE_KIND_EXPERIMENT)), 1)
        self.assertEqual(len(self.evidence(se.EVIDENCE_KIND_CELL)), 2)
        self.assertEqual(len(self.evidence(se.EVIDENCE_KIND_RUN)), 2)
        block = se.scoreboard_block(self.graph)
        self.assertEqual((block["experiment_ids"], block["cell_count"]), (["exp-native"], 2))
        self.assertEqual(block["classification"]["accepted_change"]["count"], 2)
        report = se.report(self.graph, "exp-native")
        self.assertEqual(report["overall"]["classification"], block["classification"])


if __name__ == "__main__":
    unittest.main()
