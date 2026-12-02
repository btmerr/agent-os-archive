from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from agentos.execution_contract import (
    CandidateBundle,
    domain_digest,
    manifest_for_checkout,
)
from agentos.verification_cell import (
    BundleUnavailableError,
    CommandOutput,
    REFUSED,
    UNAVAILABLE,
    UNRESOLVED_INFRASTRUCTURE,
    VERIFIED,
    VerificationCapabilityManifest,
    VerificationCell,
    validate_evidence_payload,
)


IMAGE_DIGEST = "sha256:" + "4" * 64


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True,
        capture_output=True, text=True).stdout.strip()


def commit(root: Path, subject: str) -> str:
    git(root, "add", "-A")
    git(root, "-c", "user.name=cell fixture",
        "-c", "user.email=cell@example.test", "commit", "-qm", subject)
    return git(root, "rev-parse", "HEAD")


class FakeTransport:
    """Local fixture standing in for the clean-machine enforcement layer."""

    def __init__(self, artifact: bytes) -> None:
        self.artifact = artifact
        self.fetch_error: Exception | None = None
        self.requests = []
        self.processes: list[subprocess.Popen] = []
        self.cleanup_calls: list[str] = []

    def fetch_bundle(self, candidate, timeout_seconds):
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise TimeoutError
        if self.fetch_error is not None:
            raise self.fetch_error
        return self.artifact

    def execute(self, request, timeout_seconds):
        self.requests.append(request)
        started = time.monotonic()
        process = subprocess.Popen(
            request.argv, cwd=request.cwd, env=dict(request.environment),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            start_new_session=True)
        self.processes.append(process)
        try:
            stdout, stderr = process.communicate(timeout=timeout_seconds)
            return CommandOutput(
                process.returncode, stdout, stderr,
                int((time.monotonic() - started) * 1000))
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            stdout, stderr = process.communicate()
            return CommandOutput(
                process.returncode, stdout, stderr,
                int((time.monotonic() - started) * 1000), True)

    def cleanup(self, cell_id):
        self.cleanup_calls.append(cell_id)
        for process in self.processes:
            if process.poll() is None:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=2)

    def children_alive(self) -> bool:
        return any(process.poll() is None for process in self.processes)


class VerificationCellTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.executor = self.root / "executor"
        self.worker = self.root / "worker"
        self.executor.mkdir()
        self.worker.mkdir()
        self.repository = self.executor / "repository"
        self.repository.mkdir()
        git(self.repository, "init", "-q")
        (self.repository / "base.txt").write_text("base\n", encoding="utf-8")
        self.base = commit(self.repository, "base fixture")
        (self.repository / "proof.py").write_text(
            "print('candidate')\n", encoding="utf-8")
        self.head = commit(self.repository, "candidate fixture")
        self.tree = git(self.repository, "rev-parse", "HEAD^{tree}")
        artifact_path = self.executor / "candidate.bundle"
        git(self.repository, "bundle", "create", str(artifact_path), "--all")
        self.artifact = artifact_path.read_bytes()
        self.candidate = CandidateBundle.create_local(
            artifact_bytes=self.artifact,
            repository_identity="repo:verification-cell",
            base_commit=self.base,
            head_commit=self.head,
            tree_identity=self.tree,
            manifest=manifest_for_checkout(self.repository),
            commit_subject="candidate fixture",
        )
        self.transport = FakeTransport(self.artifact)
        self.cell = VerificationCell(
            worker_root=self.worker,
            worker_image_digest=IMAGE_DIGEST,
            transport=self.transport,
            inherited_environment={
                "LANG": "C.UTF-8",
                "PATH": "/executor/cache/bin",
                "AWS_SECRET_ACCESS_KEY": "must-not-escape",
                "GITHUB_TOKEN": "must-not-escape",
            },
        )

    def manifest(self, command, **changes):
        values = {
            "commands": [command],
            "inherited_environment": ["LANG"],
            "network_destinations": [],
        }
        values.update(changes)
        return VerificationCapabilityManifest.create(**values)

    def run_cell(self, command, *, manifest=None, **changes):
        capability = manifest or self.manifest(command)
        return self.cell.run(
            candidate=self.candidate.canonical_bytes(),
            capability_manifest=capability.canonical_bytes(),
            argv=command,
            **changes,
        )

    def test_reconstructs_and_reobserves_exact_candidate(self) -> None:
        command = ("/usr/bin/true",)
        result = self.run_cell(command)
        self.assertEqual(result.outcome, VERIFIED)
        self.assertEqual(result.verification_verdict, "passed")
        observed = result.evidence_payload["observed_candidate"]
        self.assertEqual(observed["head_commit"], self.head)
        self.assertEqual(observed["tree_identity"], self.tree)
        self.assertEqual(observed["base_commit"], self.base)
        self.assertTrue(observed["base_present"])
        self.assertTrue(observed["base_ancestor"])
        self.assertEqual(observed["manifest"], self.candidate.manifest)
        self.assertFalse(any(self.worker.iterdir()))
        self.assertFalse(self.transport.children_alive())

    def test_exact_argv_approval_refuses_every_other_command(self) -> None:
        approved = ("/usr/bin/true",)
        result = self.cell.run(
            candidate=self.candidate.to_dict(),
            capability_manifest=self.manifest(approved).to_dict(),
            argv=("/usr/bin/false",),
        )
        self.assertEqual(result.outcome, REFUSED)
        self.assertEqual(result.reason, "command_not_approved")
        self.assertIsNone(result.verification_verdict)
        self.assertEqual(self.transport.requests, [])
        self.assertFalse(self.transport.children_alive())

    def test_environment_is_scrubbed_and_writes_and_cache_stay_in_scratch(self) -> None:
        code = (
            "import json,os,pathlib; "
            "pathlib.Path(os.environ['HOME'],'home-write').write_text('ok'); "
            "pathlib.Path(os.environ['AGENTOS_DEPENDENCY_CACHE'],'cache-write')"
            ".write_text('ok'); print(json.dumps(dict(os.environ),sort_keys=True))"
        )
        command = (sys.executable, "-c", code)
        before = {
            path.relative_to(self.executor): path.read_bytes()
            for path in self.executor.rglob("*") if path.is_file()
        }
        result = self.run_cell(command)
        self.assertEqual(result.outcome, VERIFIED)
        environment = json.loads(result.evidence_payload["observations"][0]["stdout"])
        self.assertEqual(set(environment), {
            "LANG", "HOME", "TMPDIR", "XDG_CACHE_HOME",
            "AGENTOS_DEPENDENCY_CACHE", "__CF_USER_TEXT_ENCODING",
        })
        request = self.transport.requests[0]
        for name in ("HOME", "TMPDIR", "XDG_CACHE_HOME",
                     "AGENTOS_DEPENDENCY_CACHE"):
            self.assertTrue(Path(environment[name]).is_relative_to(request.scratch_root))
        self.assertEqual(request.dependency_cache_root,
                         request.scratch_root / "dependency-cache")
        self.assertNotIn("AWS_SECRET_ACCESS_KEY", environment)
        self.assertNotIn("GITHUB_TOKEN", environment)
        self.assertNotIn("PATH", environment)
        after = {
            path.relative_to(self.executor): path.read_bytes()
            for path in self.executor.rglob("*") if path.is_file()
        }
        self.assertEqual(after, before)
        self.assertFalse(request.scratch_root.exists())

    def test_network_is_loopback_only_unless_destination_is_separately_approved(self) -> None:
        command = ("/usr/bin/true",)
        default = self.run_cell(command)
        self.assertEqual(
            self.transport.requests[-1].network_profile.mode, "loopback-only")
        self.assertEqual(default.outcome, VERIFIED)

        capability = self.manifest(
            command, network_destinations=["packages.example.test:443"])
        refused = self.run_cell(
            command, manifest=capability,
            requested_destinations=["unapproved.example.test:443"])
        self.assertEqual(refused.outcome, REFUSED)
        request_count = len(self.transport.requests)
        scoped = self.run_cell(
            command, manifest=capability,
            requested_destinations=["packages.example.test:443"])
        self.assertEqual(scoped.outcome, VERIFIED)
        self.assertEqual(len(self.transport.requests), request_count + 1)
        profile = self.transport.requests[-1].network_profile
        self.assertEqual(profile.mode, "destination-scoped")
        self.assertEqual(profile.allowed_destinations,
                         ("packages.example.test:443",))

    def test_mutated_artifact_digest_is_candidate_tamper(self) -> None:
        self.transport.artifact = self.artifact + b"tamper"
        result = self.run_cell(("/usr/bin/true",))
        self.assertEqual(result.outcome, REFUSED)
        self.assertEqual(result.reason, "candidate_tamper")
        self.assertIsNone(result.verification_verdict)
        self.assertEqual(self.transport.requests, [])
        self.assertFalse(self.transport.children_alive())

    def test_mutated_git_identity_or_manifest_is_candidate_tamper(self) -> None:
        mutations = {
            "head_commit": "a" * 40,
            "tree_identity": "b" * 40,
            "base_commit": "c" * 40,
            "manifest": [{
                **self.candidate.manifest[0],
                "content_digest": "sha256:" + "d" * 64,
            }, *self.candidate.manifest[1:]],
        }
        for field, value in mutations.items():
            with self.subTest(field=field):
                values = {
                    "repository_identity": self.candidate.repository_identity,
                    "base_commit": self.base,
                    "head_commit": self.head,
                    "tree_identity": self.tree,
                    "manifest": self.candidate.manifest,
                    "commit_subject": self.candidate.commit_subject,
                }
                values[field] = value
                candidate = CandidateBundle.create_local(
                    artifact_bytes=self.artifact, **values)
                transport = FakeTransport(self.artifact)
                cell = VerificationCell(
                    worker_root=self.worker, worker_image_digest=IMAGE_DIGEST,
                    transport=transport)
                command = ("/usr/bin/true",)
                result = cell.run(
                    candidate=candidate.to_dict(),
                    capability_manifest=self.manifest(command).to_dict(),
                    argv=command)
                self.assertEqual(result.outcome, REFUSED)
                self.assertEqual(result.reason, "candidate_tamper")
                self.assertIsNone(result.verification_verdict)
                self.assertFalse(transport.children_alive())

    def test_mutated_candidate_record_identity_is_tamper(self) -> None:
        payload = self.candidate.to_dict()
        payload["head_commit"] = "e" * 40
        result = self.cell.run(
            candidate=payload,
            capability_manifest=self.manifest(("/usr/bin/true",)).to_dict(),
            argv=("/usr/bin/true",))
        self.assertEqual(result.outcome, REFUSED)
        self.assertEqual(result.reason, "candidate_record_tamper")
        self.assertIsNone(result.verification_verdict)

    def test_missing_and_unreadable_artifact_are_unavailable(self) -> None:
        command = ("/usr/bin/true",)
        for error in (
                FileNotFoundError("relay miss"),
                BundleUnavailableError("unreadable relay object")):
            with self.subTest(error=type(error).__name__):
                self.transport.fetch_error = error
                result = self.run_cell(command)
                self.assertEqual(result.outcome, UNAVAILABLE)
                self.assertIsNone(result.verification_verdict)
                self.assertIsNone(result.evidence_payload["passed"])
                self.assertFalse(self.transport.children_alive())
        corrupt = b"not a git bundle"
        candidate = CandidateBundle.create_local(
            artifact_bytes=corrupt,
            repository_identity="repo:verification-cell",
            base_commit=self.base, head_commit=self.head,
            tree_identity=self.tree, manifest=self.candidate.manifest,
            commit_subject="candidate fixture")
        transport = FakeTransport(corrupt)
        cell = VerificationCell(
            worker_root=self.worker, worker_image_digest=IMAGE_DIGEST,
            transport=transport)
        result = cell.run(
            candidate=candidate.to_dict(),
            capability_manifest=self.manifest(command).to_dict(), argv=command)
        self.assertEqual(result.outcome, UNAVAILABLE)
        self.assertEqual(result.reason, "candidate_bundle_unreadable")

    def test_deadline_is_unresolved_and_reaps_process_tree(self) -> None:
        pid_file = self.root / "should-not-be-written"
        code = (
            "import subprocess,sys,time; "
            "subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']); "
            "time.sleep(30)"
        )
        command = (sys.executable, "-c", code)
        result = self.run_cell(command, deadline_seconds=0.2)
        self.assertEqual(result.outcome, UNRESOLVED_INFRASTRUCTURE)
        self.assertIn(result.reason, {
            "cell_deadline_exceeded", "command_deadline_exceeded"})
        self.assertIsNone(result.verification_verdict)
        self.assertIsNone(result.evidence_payload["passed"])
        self.assertFalse(self.transport.children_alive())
        self.assertFalse(pid_file.exists())
        self.assertFalse(any(self.worker.iterdir()))

    def test_transport_timeout_is_explicit_unresolved_infrastructure(self) -> None:
        self.transport.fetch_error = TimeoutError("relay timeout")
        result = self.run_cell(("/usr/bin/true",), deadline_seconds=2)
        self.assertEqual(result.outcome, UNRESOLVED_INFRASTRUCTURE)
        self.assertEqual(result.reason, "artifact_transport_timeout")
        self.assertIsNone(result.verification_verdict)
        self.assertFalse(self.transport.children_alive())

    def test_evidence_is_portable_and_integrity_bound_after_scratch_deletion(self) -> None:
        command = ("/usr/bin/printf", "portable output")
        result = self.run_cell(command)
        payload = json.loads(json.dumps(result.evidence_payload))
        self.assertFalse(any(self.worker.iterdir()))
        shutil.rmtree(self.worker)
        self.assertTrue(validate_evidence_payload(payload))
        self.assertEqual(payload["worker_image_digest"], IMAGE_DIGEST)
        self.assertEqual(payload["candidate_bundle_identity"],
                         self.candidate.identity)
        self.assertEqual(payload["observations"][0]["stdout"], "portable output")
        self.assertNotIn(str(self.root), json.dumps(payload))
        changed = dict(payload)
        changed["worker_image_digest"] = "sha256:" + "5" * 64
        with self.assertRaisesRegex(ValueError, "identity_mismatch"):
            validate_evidence_payload(changed)

    def test_capability_manifest_itself_is_integrity_checked(self) -> None:
        command = ("/usr/bin/true",)
        payload = self.manifest(command).to_dict()
        payload["commands"] = [["/usr/bin/false"]]
        result = self.cell.run(
            candidate=self.candidate.to_dict(), capability_manifest=payload,
            argv=command)
        self.assertEqual(result.outcome, REFUSED)
        self.assertEqual(result.reason, "capability_manifest_invalid")
        self.assertEqual(self.transport.requests, [])


if __name__ == "__main__":
    unittest.main()
