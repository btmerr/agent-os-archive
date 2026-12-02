"""Remote runner terminal lifecycle: execution, cancellation, and
reconciliation for jamburgr-dispatched runs (QJ4AJX4P containment lane,
backlog idea 01KYT7TGHQG7QZ30Q02DCKBSMT).

Hermetic throughout: no real ssh, no ``test_service_loop``/``runner.process``
import. The service-level suite drives a real ``MissionService`` against a
scripted ``FakeRemoteTransport`` -- git operations it performs are real and
local (a bare "origin" plus a "remote clone" directory standing in for the
remote host's clone), never over ssh or the network. The transport-level
suite drives ``SSHTransport`` directly with an injected argv-only runner,
exactly like ``tests/test_remote_containment.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.context_bill import mission_context_bill
from agentos.oracle.transport import OracleTurn
from agentos.runner.process import ProcessError
from agentos.runner.adapter import PreparedRun
from agentos.runner.remote import (
    SNAPSHOT_MIXED, ConfigurationSnapshotError, RemoteError, RemoteHost, SSHTransport, TransportFailure,
    bind_configuration_snapshot, configuration_snapshot_receipt, prepared_configuration_snapshot, remote_launch_profile,
    skill_snapshot, supervise, tool_description_snapshot, validate_configuration_snapshot_receipt,
    validate_launch_request, worktree_skill_files,
)
from agentos.service import MissionService, ServiceError
from agentos.storage.service_launch import host_busy_refusals, observe_remote_supervisor
from agentos.usage import mission_usage
from tests.support import use_fly_verification_boundary
from tests.factories import NativeGraphCase
from tests.native_case import NativeCase, refuse_sqlite_graph
from agentos.runner.worktrees import WorktreeManager

try:
    from support import copy_repository_fixture, git as _git
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_remote_lifecycle by documentation gates
    from tests.support import copy_repository_fixture, git as _git
    from tests.support_scorer import FakeGradeScorer


# ---------------------------------------------------------------------------
# Shared planning-side fakes for the MissionService integration suite. Never
# imported from test_service_loop -- this file is self-contained.
# ---------------------------------------------------------------------------

def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class StubOracle:
    def __init__(self, engine_id, turns):
        self.engine_id = engine_id
        self.turns = list(turns)

    def run_turn(self, *, prompt, workdir, thread_id=None, schema=None,
                 model=None, timeout_seconds=900, reasoning_effort=None,
                 stream_path=None):
        message = self.turns.pop(0)
        return OracleTurn(engine_id=self.engine_id, thread_id="thread-1",
                          message=json.dumps(message), tokens=10, raw_stdout="")


def _proposal():
    return {
        "kind": "proposal", "text": "I recommend adding the greeting file; low risk.",
        "mission": {
            "goal": "add greeting file",
            "outcome": "src/out.txt exists and contains hello",
            "why": "test", "included_scope": ["create src/out.txt"],
            "excluded_scope": ["anything else"],
            "writable_paths": ["src", "agentos/service.py"],
            "verification_commands": [["/usr/bin/grep", "-q", "hello", "src/out.txt"]],
            "network": False, "engine": "stub",
            "limits": {"timeout_seconds": 120, "max_files": 4, "max_diff_lines": 200},
            "delivery": {"title": "Add greeting"},
            "success_criteria": ["grep finds hello in src/out.txt"], "risks": [],
        },
    }


class StubEngineAdapter:
    """Minimal engine adapter: the executor decision-ledger recorder
    (6a442e35) parses the run's synced stdout through the engine adapter
    to find the final message."""

    def parse_stream(self, stdout_text):
        from agentos.runner.adapter import StreamSummary
        return StreamSummary(final_message=stdout_text.strip() or None)

    @staticmethod
    def effective_effort(effort):
        return effort if effort in ('low', 'medium', 'high') else None


class FakeRemoteTransport:
    """Scripted ``RemoteTransport``: real local git for worktree/branch
    plumbing, in-memory scripts for poll/cancel/sync outcomes. No ssh."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.requests: dict[str, dict] = {}
        self.poll_scripts: dict[str, list[dict]] = {}
        self.sync_fail_dirs: set[str] = set()
        self.reclaimed: list[tuple] = []
        self.control_writes: list[tuple[str, str]] = []
        self.observe_stats = {"files": ["src/out.txt"], "lines_added": 1,
                              "lines_removed": 0, "line_delta": 1}
        self.probe_ok = True

    def probe(self, host):
        self.calls.append(("probe", host.name))
        if not self.probe_ok:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.ssh_failed", host=host.name, leg="transfer"))
        return {"reachable": True, "remote_epoch": 0, "git_version": "git 2.40"}

    def run(self, host, argv, *, timeout=30, leg="transfer"):
        self.calls.append(("run", host.name))
        result = subprocess.run(
            argv, capture_output=True, text=True,
            # A real remote host finds python3 on its PATH. Linux hosts keep
            # it only under /usr/local/bin, so the fake host puts this test's
            # own interpreter first (2026-11-05: 13 failures on the core).
            env={"PATH": os.pathsep.join((str(Path(sys.executable).parent), "/usr/bin", "/bin")),
                 "GIT_CONFIG_NOSYSTEM": "1", "HOME": host.repository_path})
        if result.returncode:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.ssh_failed", host=host.name, leg=leg,
                argv=list(argv), exit_code=result.returncode,
                stderr=result.stderr))
        return {"exit_code": 0, "stdout": result.stdout, "stderr": result.stderr}

    def launch(self, host, request):
        self.calls.append(("launch", request["run_id"]))
        self.requests[request['run_id']] = json.loads(json.dumps(request))
        Path(request["run_dir"]).mkdir(parents=True, exist_ok=True)
        return {"supervisor_pid": 9000 + len(self.calls), "run_dir": request["run_dir"]}

    def poll(self, host, location):
        self.calls.append(("poll", location["run_dir"]))
        queue = self.poll_scripts.get(location["run_dir"])
        if not queue:
            return {"status": "running"}
        return queue.pop(0)

    def cancel(self, host, location):
        self.calls.append(("cancel", location["run_dir"]))
        control = Path(location["run_dir"]) / "control"
        control.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"action": "cancel"})
        control.write_text(payload, encoding="utf-8")
        # Cancellation reclamation (best-effort, wired to CANCELLED) can
        # remove run_dir -- including this file -- before a test gets to
        # inspect it, so the write is also recorded here directly.
        self.control_writes.append((location["run_dir"], payload))
        return {"exit_code": 0, "stdout": "", "stderr": ""}

    def observe_candidate(self, host, worktree, base_commit, *, max_diff_bytes=131072):
        self.calls.append(("observe_candidate", worktree))
        return dict(self.observe_stats)

    def sync_artifacts(self, host, remote_dir, local_dir, *, max_bytes=None):
        self.calls.append(("sync_artifacts", remote_dir))
        if remote_dir in self.sync_fail_dirs:
            raise RemoteError(TransportFailure.refused(
                code="remote.artifact_sync_failed", host=host.name,
                leg="artifact_handshake", detail="boom"))
        local_dir.mkdir(parents=True, exist_ok=True)
        copied = 0
        for source in Path(remote_dir).rglob("*"):
            if not source.is_file():
                continue
            target = local_dir / source.relative_to(remote_dir)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(source.read_bytes())
            copied += source.stat().st_size
        return {"bytes": copied, "method": "fake"}

    def transfer_branch(self, host, repository, branch, head):
        self.calls.append(("transfer_branch", branch, head))
        result = subprocess.run(
            ["/usr/bin/git", "-C", repository, "push", "origin", f"{head}:refs/heads/{branch}"],
            capture_output=True, text=True)
        if result.returncode:
            raise RemoteError(TransportFailure.process_exit(
                code="remote.branch_identity_invalid", host=host.name,
                leg="transfer", exit_code=result.returncode,
                stderr=result.stderr[-500:]))
        return {"branch": branch, "head": head, "stdout": result.stdout}

    def reclaim(self, host, worktree, run_dir):
        self.calls.append(("reclaim", worktree, run_dir))
        self.reclaimed.append((worktree, run_dir))
        subprocess.run(["/bin/rm", "-rf", "--", worktree, run_dir])
        return {"reclaimed": [worktree, run_dir]}


class NativeCandidateReturnTests(NativeCase):
    """Return exact Git candidates using launch facts stored in PostgreSQL."""

    def setUp(self):
        super().setUp()
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.origin = self.root / "origin.git"
        _git(self.root, "init", "--bare", "-b", "main", str(self.origin))
        self.repo = self.root / "repo"
        _git(self.root, "clone", str(self.origin), str(self.repo))
        (self.repo / "hello.txt").write_text("before\n")
        _git(self.repo, "add", ".")
        _git(self.repo, "-c", "user.name=test", "-c", "user.email=t@t",
             "commit", "-m", "base")
        _git(self.repo, "push", "origin", "main")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.remote = self.root / "remote"
        _git(self.root, "clone", str(self.origin), str(self.remote))
        self.branch = "agentos/remote-candidate"
        _git(self.remote, "checkout", "-b", self.branch)
        (self.remote / "hello.txt").write_text("after\n")
        _git(self.remote, "-c", "user.name=test", "-c", "user.email=t@t",
             "commit", "-am", "candidate")
        self.head = _git(self.remote, "rev-parse", "HEAD")
        self.host = RemoteHost("added-after-start", "launch-host.local",
                               str(self.remote), ("stub",))
        self.original = self.graph.put_node("Run", {
            "execution_host": self.host.name, "remote_host": self.host.to_dict(),
        }, {"creator": "test"})
        self.mission("return", payload={"repository": {"base_commit": self.base}})
        self.prepared = self.graph.put_node("Run", {"prepared_candidate": {
            "remote_run_id": self.original.id, "remote_host": self.host.name,
            "remote_repository": str(self.remote), "branch": self.branch,
            "head_commit": self.head, "base_commit": self.base,
        }}, {"creator": "test"})
        self.manager = WorktreeManager(repository_root=self.repo,
                                       allocation_root=self.root / "allocations")
        self.allocation = self.manager.ensure_allocation(
            run_id="prepared", base_commit=self.base, branch_name="agentos/prepared")
        self.service = MissionService.__new__(MissionService)
        self.service.graph = self.graph
        self.service.remote_hosts = ()
        self.service.remote_transport = FakeRemoteTransport()
        self.service._observe = mock.Mock()
        self.service._finalize_succeeded_run = mock.Mock()

    def resume(self):
        self.service._resume_prepared_candidate(
            "return", self.prepared, self.allocation, self.manager, None)

    def assert_return_uses_saved_launch_connection(self):
        with mock.patch.object(self.service.remote_transport, "run",
                               wraps=self.service.remote_transport.run) as transfer:
            self.resume()
        self.service._finalize_succeeded_run.assert_called_once()
        self.service._observe.assert_not_called()
        self.assertEqual(transfer.call_args.args[0], self.host)
        self.assertTrue(self.manager.is_exact_candidate(self.allocation, head_commit=self.head))

    def test_host_added_after_start_returns_using_saved_launch_connection(self):
        self.assert_return_uses_saved_launch_connection()

    def test_retargeted_registry_cannot_redirect_candidate_return(self):
        self.service.remote_hosts = (RemoteHost(
            self.host.name, "replacement.local", "/wrong/repository", ("stub",)),)
        self.assert_return_uses_saved_launch_connection()

    def test_changed_origin_head_still_blocks_return(self):
        _git(self.repo, "push", "origin", f"{self.base}:refs/heads/{self.branch}")
        self.resume()
        self.service._finalize_succeeded_run.assert_not_called()
        self.assertIn("remote.candidate_head_altered",
                      self.service._observe.call_args.kwargs["blocked"])
        self.assertEqual(self.service.remote_transport.calls, [])


class NativeRemoteEffortTests(NativeCase):
    """Scoped immutable return bytes, not Mission intent, prove configuration."""

    def setUp(self):
        super().setUp()
        from agentos.storage.blobs import BlobStore
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.graph.blobs = BlobStore(self.root / 'blobs')
        self.mission('effort', payload={'engine': 'codex', 'execution_effort': 'high'})
        self.service = MissionService.__new__(MissionService)
        self.service.graph, self.service.state_root, self.service.engines = self.graph, self.root, {}
        self.handoff = {'base_commit': 'a' * 40, 'head_commit': 'b' * 40, 'branch': 'agentos/effort'}

    def remote_run(self, *, legacy=False):
        from agentos.ids import ulid
        from agentos.runner.remote import execution_effort_binding
        identity = ulid().lower()
        request = {'run_id': identity, 'engine': 'codex', 'execution_effort': 'high', 'prompt': 'fixture'}
        payload = {'engine': 'codex', 'execution_host': 'fixture-host', 'run_dir': str(self.root / identity),
            'allocation': {'base_commit': self.handoff['base_commit'], 'branch_name': self.handoff['branch']}}
        if not legacy:
            payload['remote_execution_effort'] = execution_effort_binding(request)
        run = self.graph.put_node('Run', payload, {'creator': 'agentos', 'mission': 'effort'}, node_id=identity)
        self.graph.put_edge('effort', run.id, 'executed_as')
        binding = payload.get('remote_execution_effort')
        outcome = {'status': 'succeeded', 'run_id': identity, 'handoff': dict(self.handoff)}
        if binding:
            outcome['execution_effort'] = {**binding, 'configured': 'high', 'basis': 'adapter_argument'}
        return run, outcome

    def returned(self, run, outcome):
        from agentos.storage.remote_return import returned
        directory = Path(run.payload['run_dir']); directory.mkdir(exist_ok=True)
        (directory / 'outcome').write_text(json.dumps(outcome))
        return returned(self.graph, run, self.handoff, directory, blobs=self.graph.blobs)

    def adopted(self, run, *, link=True, **changes):
        prepared = {'remote_run_id': run.id, 'remote_host': run.payload['execution_host'],
            'remote_repository': '/fixture', **self.handoff, **changes}
        child = self.graph.put_node('Run', {'engine': 'codex', 'execution_host': 'local',
            'run_kind': 'prepared_candidate', 'prepared_candidate': prepared},
            {'creator': 'agentos', 'mission': 'effort'})
        self.graph.put_edge('effort', child.id, 'executed_as')
        if link:
            self.graph.put_edge(child.id, run.id, 'derived_from')
        return child

    def test_verified_receipt_drives_remote_and_adopted_usage_without_local_inference(self):
        from agentos.storage.remote_return import execution_effort
        run, outcome = self.remote_run()
        self.assertIsNone(execution_effort(self.graph, run))
        receipt = self.returned(run, outcome)
        self.assertEqual(self.returned(run, outcome).id, receipt.id)
        for target in (run, self.adopted(run)):
            with mock.patch.object(self.service, '_codex_effective_effort', side_effect=AssertionError('Not a local launch')):
                event = self.service._record_run_usage(target)
            self.assertIsNotNone(event)
            self.assertEqual(event.payload['effective_execution_effort'], 'high')
        (Path(run.payload['run_dir']) / 'outcome').write_text('{}')
        self.assertEqual(execution_effort(self.graph, run), 'high', 'Usage reads immutable receipt bytes, not mutable synced files')

    def test_legacy_remote_and_adopted_runs_keep_effort_unknown(self):
        from agentos.storage.remote_return import execution_effort
        run, outcome = self.remote_run(legacy=True)
        self.returned(run, outcome)
        for target in (run, self.adopted(run)):
            self.assertIsNone(execution_effort(self.graph, target))
            self.assertIsNone(self.service._record_run_usage(target).payload['effective_execution_effort'])

    def test_current_usage_views_hide_old_unbound_claim_without_rewriting_event(self):
        from agentos.evidence import evidence_pack
        from agentos.usage import mission_usage, run_usage_projection
        run, outcome = self.remote_run(legacy=True)
        self.returned(run, outcome)
        for target in (run, self.adopted(run)):
            event = self.graph.put_node('Event', {'kind': 'run.usage', 'engine': 'codex',
                'effective_execution_effort': 'high', 'tokens': 31}, {'creator': 'agentos'})
            self.graph.put_edge(target.id, event.id, 'produced')
            projection = run_usage_projection(self.graph, target, event)
            self.assertIsNone(projection['effective_execution_effort'])
            self.assertEqual(projection['execution_effort_status'], 'unknown')
            self.assertEqual(projection['execution_effort_basis'], 'unverified_remote_configuration')
            self.assertEqual(projection['usage_event_id'], event.id)
            self.assertEqual(self.graph.require(event.id), event)
        position = self.graph.mutation_token()
        summary = mission_usage(self.graph, self.graph.require('effort'))
        self.assertIsNone(summary['runs'][0]['effective_execution_effort'])
        pack = evidence_pack(self.graph, 'effort')
        self.assertEqual(len(pack['runs']), 2)
        self.assertTrue(all(row['usage']['effective_execution_effort'] is None for row in pack['runs']))
        self.assertEqual(self.graph.mutation_token(), position)

    def test_missing_mismatched_or_stale_effort_evidence_cannot_create_return_receipt(self):
        for field, value in (('schema', 'old'), ('request_digest', '0' * 64), ('run_id', 'other'),
                ('engine', 'claude'), ('requested', 'low'), ('configured', 'low'), ('basis', 'model_claim')):
            with self.subTest(field=field):
                run, outcome = self.remote_run()
                outcome['execution_effort'][field] = value
                before = self.graph.mutation_token()
                with self.assertRaisesRegex(ValueError, 'execution_effort_unproven'):
                    self.returned(run, outcome)
                self.assertEqual(self.graph.mutation_token(), before)
        run, outcome = self.remote_run(); outcome.pop('execution_effort')
        with self.assertRaisesRegex(ValueError, 'execution_effort_unproven'):
            self.returned(run, outcome)

    def test_forged_receipt_origin_corrupt_artifact_and_private_scope_refuse(self):
        from agentos.storage.remote_return import execution_effort, RECEIPT_EFFECT
        from agentos.storage.database import StorageError
        run, outcome = self.remote_run()
        data = json.dumps(outcome).encode(); reference = self.graph.blobs.put(data)
        receipt = self.graph.put_node('Receipt', {'effect': RECEIPT_EFFECT, 'run': run.id,
            'host': run.payload['execution_host'], **self.handoff, 'artifacts': {'outcome': {
                'bytes': len(data), 'sha256': reference['sha256'], 'body_ref': reference}}}, {'creator': 'model'})
        self.graph.put_edge(receipt.id, run.id, 'receipt_of')
        with self.assertRaisesRegex(StorageError, 'receipt_mismatch'):
            execution_effort(self.graph, run)
        with self.assertRaisesRegex(StorageError, 'receipt_mismatch'):
            self.returned(run, outcome)
        run, outcome = self.remote_run(); receipt = self.returned(run, outcome)
        for child in (self.adopted(run, link=False), self.adopted(run, head_commit='c' * 40)):
            with self.assertRaisesRegex(StorageError, 'origin_invalid'):
                execution_effort(self.graph, child)
        with self.assertRaises(Exception):
            execution_effort(self.reader_graph(self.private), run)
        with mock.patch.object(self.graph.blobs, 'read', return_value=b'{}'):
            with self.assertRaisesRegex(StorageError, 'artifact_mismatch'):
                execution_effort(self.graph, run)

    def test_real_blob_failures_project_unknown_without_rewriting_usage_or_hiding_authority(self):
        import hashlib
        import psycopg
        from agentos.evidence import evidence_pack
        from agentos.storage.database import StorageError
        from agentos.storage.remote_return import execution_effort, RECEIPT_EFFECT
        from agentos.usage import mission_usage, run_usage_projection
        for failure in ('missing', 'digest', 'size', 'reference', 'invalid_digest', 'missing_digest'):
            with self.subTest(failure=failure):
                run, outcome = self.remote_run()
                data = json.dumps(outcome).encode()
                reference = self.graph.blobs.put(data)
                path = self.graph.blobs.path(reference['sha256'])
                if failure == 'missing':
                    path.unlink()
                elif failure == 'digest':
                    path.write_bytes(b'x' + data[1:])
                elif failure == 'size':
                    path.write_bytes(b'bad')
                elif failure == 'reference':
                    reference = {**reference, 'bytes': 'invalid'}
                elif failure == 'invalid_digest':
                    reference = {**reference, 'sha256': 'invalid'}
                else:
                    reference = {'bytes': len(data)}
                receipt = self.graph.put_node('Receipt', {'effect': RECEIPT_EFFECT, 'run': run.id,
                    'host': run.payload['execution_host'], **self.handoff, 'artifacts': {'outcome': {
                        'bytes': len(data), 'sha256': hashlib.sha256(data).hexdigest(), 'body_ref': reference}}},
                    {'creator': str(self.scope.principal)})
                self.graph.put_edge(receipt.id, run.id, 'receipt_of')
                event = self.graph.put_node('Event', {'kind': 'run.usage', 'engine': 'codex',
                    'effective_execution_effort': 'high'}, {'creator': 'agentos'})
                self.graph.put_edge(run.id, event.id, 'produced')
                with self.assertRaisesRegex(StorageError, 'storage.remote_effort_artifact_'):
                    execution_effort(self.graph, run)
                position = self.graph.mutation_token()
                for summary in (run_usage_projection(self.graph, run, event),
                        next(row for row in mission_usage(self.graph, self.graph.require('effort'))['runs']
                             if row['run_id'] == run.id),
                        next(row['usage'] for row in evidence_pack(self.graph, 'effort')['runs'] if row['id'] == run.id)):
                    self.assertIsNone(summary['effective_execution_effort'])
                    self.assertEqual(summary['execution_effort_status'], 'unknown')
                self.assertEqual(self.graph.require(event.id), event)
                self.assertEqual(self.graph.mutation_token(), position)
        run, outcome = self.remote_run(); self.returned(run, outcome)
        for error in (StorageError('storage.job_lease_lost'), psycopg.errors.InsufficientPrivilege('fixture')):
            with mock.patch.object(self.graph.blobs, 'read', side_effect=error):
                with self.assertRaises(type(error)):
                    run_usage_projection(self.graph, run, None)


class RemoteLifecycleFixture(NativeGraphCase):
    """A real native MissionService, a scripted transport and a remote clone."""

    def setUp(self):
        from agentos.engine_health import record_planning_schema_event
        from agentos.runner.remote import _adapter_registry
        super().setUp()
        self.enterContext(mock.patch('agentos.runner.remote._adapter_registry',
            return_value={**_adapter_registry(), 'stub': StubEngineAdapter}))
        use_fly_verification_boundary(self)
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = self.root.resolve()
        self.origin = root / "origin.git"
        _git(root, "init", "--bare", "-b", "main", self.origin.as_posix())
        self.repo = root / "repo"
        copy_repository_fixture(self.repo)
        _git(self.repo, "remote", "add", "origin", self.origin.as_posix())
        _git(self.repo, "push", "origin", "main")
        self.remote_clone = root / "remote-clone"
        _git(root, "clone", self.origin.as_posix(), self.remote_clone.as_posix())
        self.state_root = root / "state"
        self.state_root.mkdir()
        self.transport = FakeRemoteTransport()
        self.host = RemoteHost("studio", "studio.local",
                               self.remote_clone.as_posix(), ("stub",))
        # One core host across restarts: the process registry is host-bound.
        self.core_host = self.identities.host(self.scope.workspace, "remote lifecycle core")
        # The remote host a native dispatch places the run on; a restart
        # re-observes the run through this placement's registry row.
        self.placement = {"host_id": str(self.identities.host(self.scope.workspace, self.host.name)),
                          "host": self.host.name, "checkout_root": self.remote_clone.as_posix()}
        # The native planner requires a passing planning-schema check and a
        # checkout bound to this project on the service's host.
        record_planning_schema_event(self.graph, "stub", passed=True)
        self.identities.bind_checkout(
            self.scope.workspace, self.core_host, self.repo.as_posix(), self.project)
        self.service = self._service(self.graph)

    def _restarted_graph(self):
        """The same project through a new database connection, as a restarted core opens it."""
        from agentos.storage.database import Database
        from agentos.storage.project_graph import ProjectGraph

        database = Database(self.runtime_dsn)
        self.addCleanup(database.close)
        return ProjectGraph(database, self.scope, self.project)

    def _service(self, graph):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.service import PostgresServicePersistence

        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(self.root / "blobs"), host=self.core_host,
            notification_channels=[])
        self.addCleanup(persistence.notifier.close)
        service = MissionService(
            graph, state_root=self.state_root, persistence=persistence,
            oracle_transports={
                "stub": StubOracle("stub", [_proposal() for _ in range(5)]),
                # Analysis-only reviewer replies: since the scorer-derived
                # gate (2639ca70), approve/block comes from the scorer below.
                "reviewer": StubOracle("reviewer", [
                    {"criterion_analysis": "matches the approved mission",
                     "findings": [], "notes": "n/a",
                     "reviewed_criteria": [{"criterion": "grep finds hello in src/out.txt",
                                           "citation": "verification: grep -q hello exited 0"}]}
                    for _ in range(5)]),
            },
            engines={"stub": StubEngineAdapter()},
            remote_transport=self.transport,
        )
        service.remote_hosts = (self.host,)
        # ScorerUnavailable under a bare test state root (fail-closed by
        # design); the shared fake keeps runs on the real scored gate path.
        service.review_scorer = FakeGradeScorer()
        return service

    def _dispatch(self, service=None):
        service = service or self.service
        view = service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(), engine="stub")
        mission_id = view["mission_id"]
        service.approve(
            mission_id=mission_id, digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        row = service._mission_row(mission_id)
        payload = dict(service.graph.require(mission_id).payload)
        cursor = service._cursor_for(mission_id, row)
        branch = f"agentos/remote-{mission_id[:16]}"
        # As the native dispatcher does: bind the Run to its placed host and
        # record the remote supervisor before the Run is observed RUNNING.
        run = service._launch_remote_engine(
            mission_id=mission_id, payload=payload, host=self.host,
            branch=branch, prompt="do it", cursor=cursor,
            run_extra={"placement": self.placement},
            register=lambda run: observe_remote_supervisor(
                service.registry, service.graph, run, self.placement))
        return mission_id, run

    def _complete_remote_run(self, run):
        """Simulate one exact prepared-candidate handoff."""
        allocation = run.payload["allocation"]
        worktree = Path(allocation["worktree_path"])
        (worktree / "src").mkdir(exist_ok=True)
        (worktree / "src" / "out.txt").write_text("hello\n")
        _git(worktree, "add", "-A")
        _git(worktree, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "candidate")
        head = _git(worktree, "rev-parse", "HEAD")
        base_commit = allocation["base_commit"]
        remote_engine_dir = Path(run.payload["remote_run_dir"]) / "engine"
        remote_engine_dir.mkdir(parents=True, exist_ok=True)
        (remote_engine_dir / "stdout").write_text(
            "EXECUTOR DECISION LEDGER\n"
            "No material specification decisions; the specification settled "
            "every material choice.\n"
            "END EXECUTOR DECISION LEDGER\n"
            "AGENTOS-COMPLETE: remote candidate ready\n",
            encoding="utf-8")
        outcome = {
            "status": "succeeded", "provider_exit_code": 0,
            'run_id': run.id,
            "handoff": {
                "base_commit": base_commit,
                "branch": allocation["branch_name"],
                "head_commit": head,
            },
        }
        from agentos.runner.remote import execution_effort_binding
        binding = execution_effort_binding(self.transport.requests[run.id])
        if binding is not None:
            outcome['execution_effort'] = {**binding, 'configured': binding['requested'], 'basis': 'adapter_argument'}
        location = dict(run.payload["remote_location"])
        self.transport.poll_scripts[location["run_dir"]] = [outcome]
        return head

    def _commit_to_base(self, relative, text=None, *, link=None):
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if link is not None:
            path.symlink_to(link)
        else:
            path.write_text(text)
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "skill")
        _git(self.repo, "push", "origin", "main")


class RemoteLifecycleServiceTests(RemoteLifecycleFixture):
    """Service-side wiring for all three lifecycle legs, against a real
    MissionService and a scripted transport."""

    # -- EXECUTION leg ------------------------------------------------------

    def test_remote_launch_binds_one_snapshot_its_prepared_worktree_reproduces(self):
        self._commit_to_base(".agents/skills/greet/SKILL.md", "Greet the reader.\n")
        _mission_id, run = self._dispatch()
        request = self.transport.requests[run.id]
        sources = request["configuration_snapshot"]
        validate_launch_request(request)
        self.assertEqual(run.payload["configuration_snapshot_sources"], sources)
        files = worktree_skill_files(request["worktree_path"])
        self.assertEqual(list(files), [".agents/skills/greet/SKILL.md"])
        self.assertEqual(sources, {"skills": skill_snapshot(files)})
        prepared = WorkerConfigurationSnapshotTests.prepared()
        receipt = configuration_snapshot_receipt(request, request["worktree_path"], prepared)
        self.assertEqual(receipt, {**prepared_configuration_snapshot(
            request["worktree_path"], prepared, sources["skills"]), "basis": "prepared_inputs"})
        self.assertEqual(receipt["tool_descriptions"],
                         tool_description_snapshot(WorkerConfigurationSnapshotTests.TOOLS)["digest"])
        validate_configuration_snapshot_receipt(sources, receipt)

    def test_unbindable_skills_stop_the_remote_launch_before_the_host(self):
        self._commit_to_base(".claude/skills/leak", link="../../outside.txt")
        with self.assertRaises(ServiceError) as raised:
            self._dispatch()
        self.assertEqual(raised.exception.code, "run.configuration_snapshot_unverifiable")
        self.assertEqual(self.transport.requests, {})
        self.assertFalse([call for call in self.transport.calls if call[0] in ("run", "launch")])

    def test_approved_effort_is_serialized_and_bound_to_the_remote_run(self):
        from agentos.runner.remote import execution_effort_binding
        mission_id, run = self._dispatch()
        request = self.transport.requests[run.id]
        self.assertEqual(request['execution_effort'], self.graph.require(mission_id).payload['execution_effort'])
        self.assertEqual(run.payload['remote_execution_effort'], execution_effort_binding(request))

    def test_running_observes_candidate_and_cancels_on_hard_violation(self):
        mission_id, run = self._dispatch()
        self.transport.observe_stats = {
            "files": ["src/out.txt"], "lines_added": 5000, "lines_removed": 0,
            "line_delta": 5000,
        }
        view = self.service.poll(mission_id=mission_id)
        self.assertTrue(any(c[0] == "observe_candidate" for c in self.transport.calls))
        self.assertTrue(any(c[0] == "cancel" for c in self.transport.calls))
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")

    def test_no_changes_handoff_is_collected_without_a_bundle(self):
        # The candidate of a no-changes run is the base commit the core
        # already holds: there is nothing to bundle, and git refuses an empty
        # bundle (read as remote.ssh_failed on 2026-10-13). The collected ref
        # still names the head so every later reader finds it in place.
        mission_id, run = self._dispatch()
        allocation = run.payload["allocation"]
        base = allocation["base_commit"]
        remote_engine_dir = Path(run.payload["remote_run_dir"]) / "engine"
        remote_engine_dir.mkdir(parents=True, exist_ok=True)
        (remote_engine_dir / "stdout").write_text("AGENTOS-NO-CHANGES: fixture base satisfies the request\n")
        outcome = {"status": "succeeded", "provider_exit_code": 0, "run_id": run.id, "handoff": {
            "base_commit": base, "branch": allocation["branch_name"], "head_commit": base}}
        from agentos.runner.remote import execution_effort_binding
        binding = execution_effort_binding(self.transport.requests[run.id])
        if binding is not None:
            outcome["execution_effort"] = {**binding, "configured": binding["requested"], "basis": "adapter_argument"}
        self.transport.poll_scripts[dict(run.payload["remote_location"])["run_dir"]] = [outcome]
        view = self.service.poll(mission_id=mission_id)
        self.assertNotEqual(view["state"], "RECOVERY_REQUIRED", view.get("blocked_reason"))
        self.assertEqual(_git(self.repo, "rev-parse", f"refs/agentos/incoming/{run.id}"), base)
        [collected] = self.graph.produced_events(run.id, kind="candidate.collected")
        self.assertEqual(collected.payload["head_commit"], base)

    def test_succeeded_outcome_ingested_once_artifacts_synced_within_bounds(self):
        mission_id, run = self._dispatch()
        head = self._complete_remote_run(run)
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "WAITING")
        self.assertTrue(view["evidence"]["passed"])
        transfer_calls = [c for c in self.transport.calls if c[0] == "transfer_branch"]
        self.assertEqual(transfer_calls, [])
        self.assertEqual(_git(self.repo, "rev-parse", f"refs/agentos/incoming/{run.id}"), head)
        sync_calls = [c for c in self.transport.calls if c[0] == "sync_artifacts"]
        self.assertEqual(len(sync_calls), 1)
        current = self.graph.require(self.service._mission_row(mission_id)["run_id"])
        self.assertEqual(current.payload["execution_host"], "local")
        self.assertEqual(current.payload["prepared_candidate"]["head_commit"], head)
        self.assertTrue(Path(current.payload["allocation"]["worktree_path"]).is_dir())
        # double-poll does not double-ingest: the mission already left
        # RUNNING, so a second poll is a pure no-op at the state-guard.
        calls_before = list(self.transport.calls)
        view2 = self.service.poll(mission_id=mission_id)
        self.assertEqual(view2["state"], "WAITING")
        self.assertEqual(self.transport.calls, calls_before)

    def test_remote_run_records_its_model_and_tokens_from_returned_engine_stdio(self):
        # Fly runs from 2026-10-10 on recorded no model and no tokens: the Run
        # carried no configured model, and usage read stdout from the run
        # directory's top level while a remote run returns it under engine/.
        class UsageStub(StubEngineAdapter):
            @staticmethod
            def effective_model(model):
                return model or "stub-default-1"

            def parse_stream(self, stdout_text):
                from agentos.runner.adapter import StreamSummary
                return StreamSummary(final_message=stdout_text.strip() or None,
                                     tokens=154, input_tokens=120, output_tokens=34)

        self.service.engines["stub"] = UsageStub()
        mission_id, run = self._dispatch()
        self.assertEqual(run.payload["effective_model"], "stub-default-1")
        self._complete_remote_run(run)
        self.service.poll(mission_id=mission_id)
        [usage] = self.graph.produced_events(run.id, kind="run.usage")
        self.assertEqual(usage.payload["execution_host"], self.host.name)
        self.assertEqual(usage.payload["effective_model"], "stub-default-1")
        self.assertEqual((usage.payload["tokens"], usage.payload["input_tokens"],
                          usage.payload["output_tokens"]), (154, 120, 34))

    def test_missing_handoff_head_fails_closed_before_transfer(self):
        mission_id, run = self._dispatch()
        self._complete_remote_run(run)
        location = run.payload["remote_location"]["run_dir"]
        del self.transport.poll_scripts[location][0]["handoff"]["head_commit"]

        view = self.service.poll(mission_id=mission_id)

        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("remote.candidate_identity_invalid", view["blocked_reason"])
        self.assertFalse(any(
            call[0] == "transfer_branch" for call in self.transport.calls))

    def test_altered_origin_head_fails_closed_without_overwrite(self):
        mission_id, run = self._dispatch()
        head = self._complete_remote_run(run)
        allocation = run.payload["allocation"]
        _git(
            self.repo, "push", "origin",
            f"{allocation['base_commit']}:refs/heads/{allocation['branch_name']}")

        view = self.service.poll(mission_id=mission_id)

        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("remote.candidate_head_altered", view["blocked_reason"])
        self.assertNotEqual(allocation["base_commit"], head)
        self.assertFalse(any(
            call[0] == "transfer_branch" for call in self.transport.calls))

    def test_out_of_band_cancelled_status_observes_cancelled_like_a_local_run(self):
        mission_id, run = self._dispatch()
        location = dict(run.payload["remote_location"])
        self.transport.poll_scripts[location["run_dir"]] = [{
            "status": "cancelled", "reasons": ["runtime.cancelled"],
            "provider_group_dead": True,
        }]
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "CANCELLED")

    def test_lost_run_records_the_loss_as_failure_not_a_silent_retry(self):
        mission_id, run = self._dispatch()
        location = dict(run.payload["remote_location"])
        self.transport.poll_scripts[location["run_dir"]] = [{"status": "lost"}]
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("lost", view["blocked_reason"])
        calls_before = list(self.transport.calls)
        view2 = self.service.poll(mission_id=mission_id)
        self.assertEqual(view2["state"], "RECOVERY_REQUIRED")
        self.assertEqual(self.transport.calls, calls_before)

    def test_sync_failure_is_recorded_evidence_not_a_silent_drop(self):
        mission_id, run = self._dispatch()
        self._complete_remote_run(run)
        self.transport.sync_fail_dirs.add(run.payload["remote_run_dir"])
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("sync_artifacts", view["blocked_reason"])
        self.assertIn("run.succeeded", view["blocked_reason"])
        self.assertIn("remote.artifact_sync_failed", view["blocked_reason"])

    # -- CANCELLATION leg -----------------------------------------------

    def test_cancel_writes_control_reclaims_worktree_and_poll_after_confirms_exit(self):
        mission_id, run = self._dispatch()
        worktree = run.payload["allocation"]["worktree_path"]
        remote_run_dir = run.payload["remote_run_dir"]
        location = dict(run.payload["remote_location"])

        view = self.service.cancel(mission_id)
        self.assertEqual(view["state"], "CANCELLED")

        self.assertEqual(len(self.transport.control_writes), 1)
        written_run_dir, written_payload = self.transport.control_writes[0]
        self.assertEqual(written_run_dir, location["run_dir"])
        self.assertEqual(json.loads(written_payload)["action"], "cancel")
        self.assertTrue(any(c[0] == "sync_artifacts" and c[1] == remote_run_dir
                            for c in self.transport.calls))
        # No orphaned remote process left untracked: reclaim removed the
        # exact worktree/run_dir this run was launched with.
        self.assertIn((worktree, remote_run_dir), self.transport.reclaimed)
        self.assertFalse(Path(worktree).exists())

        # A supervisor that honored the control file would now be gone; a
        # subsequent poll confirms exit rather than reporting "running".
        self.transport.poll_scripts[location["run_dir"]] = [
            {"status": "cancelled", "provider_group_dead": True}]
        confirmed = self.transport.poll(self.host, location)
        self.assertNotEqual(confirmed["status"], "running")

    # -- RECONCILIATION leg ---------------------------------------------

    def test_reconcile_reobserves_still_running_run_untouched(self):
        mission_id, run = self._dispatch()
        row_before = self.service._mission_row(mission_id)

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        findings = service2.reconcile()

        # The native startup pass reports each resumed run with its state.
        self.assertIn({"run": run.id, "mission": mission_id, "state": "RUNNING"}, findings)
        view = service2.show(mission_id)
        self.assertEqual(view["state"], "RUNNING")
        row_after = service2._mission_row(mission_id)
        # Re-adoption is itself a recorded lifecycle fact even though the
        # poll (re-observing by supervisor_pid + run_dir) changed nothing.
        self.assertGreater(row_after["workflow_version"], row_before["workflow_version"])

    def test_reconcile_ingests_a_finished_run_exactly_once(self):
        mission_id, run = self._dispatch()
        self._complete_remote_run(run)

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        service2.reconcile()
        # Startup adopts the candidate and leaves its verification to the
        # next driver tick (tests.test_remote_reliability.StartupDeferredAdoptionTests).
        self.assertEqual(service2.show(mission_id)["state"], "RUNNING")
        view = service2.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "WAITING")
        transfer_calls_after_first = [
            c for c in self.transport.calls if c[0] == "transfer_branch"]
        self.assertEqual(len(transfer_calls_after_first), 0)
        calls_after_first = list(self.transport.calls)
        self.assertEqual(_git(self.repo, "rev-parse", f"refs/agentos/incoming/{run.id}"),
                         view["evidence"]["head_commit"])

        service2.reconcile()
        self.assertEqual(service2.show(mission_id)["state"], "WAITING")
        transfer_calls_after_second = [
            c for c in self.transport.calls if c[0] == "transfer_branch"]
        self.assertEqual(transfer_calls_after_second, transfer_calls_after_first)
        self.assertEqual(self.transport.calls, calls_after_first)

    def test_restart_resumes_durable_local_candidate_without_retransfer(self):
        mission_id, remote_run, head = self._adopt_without_finalizing()
        adopted_row = self.service._mission_row(mission_id)
        adopted = self.graph.require(adopted_row["run_id"])
        self.assertEqual(adopted_row["state"], "RUNNING")
        self.assertEqual(adopted.payload["execution_host"], "local")
        self.assertEqual(
            adopted.payload["prepared_candidate"]["head_commit"], head)
        self.assertEqual(len([
            call for call in self.transport.calls
            if call[0] == "transfer_branch"]), 0)
        calls_before_restart = list(self.transport.calls)

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        findings = service2.reconcile()

        self.assertEqual(service2.show(mission_id)["state"], "WAITING")
        # The native startup pass reports each resumed run with its state.
        self.assertIn({"run": adopted.id, "mission": mission_id, "state": "WAITING"}, findings)
        self.assertEqual(len([
            call for call in self.transport.calls
            if call[0] == "transfer_branch"]), 0)
        self.assertEqual(self.transport.calls, calls_before_restart)

    def _adopt_without_finalizing(self):
        """Dispatch, complete and adopt one candidate; the local pipeline never starts."""
        mission_id, remote_run = self._dispatch()
        head = self._complete_remote_run(remote_run)
        with mock.patch.object(
                self.service, "_finalize_succeeded_run",
                side_effect=RuntimeError("simulated worker stop")):
            with self.assertRaisesRegex(RuntimeError, "simulated worker stop"):
                self.service.poll(mission_id=mission_id)
        return mission_id, remote_run, head

    # -- Candidate collection at run end ---------------------------------

    def test_candidate_is_collected_before_any_later_step_can_fail(self):
        """The worker's copy is ephemeral (a Fly Machine's root filesystem is
        gone after a stop or an image repin). The poll that sees the run
        succeed brings the commits to the core first, so a later failure
        leaves the candidate here instead of only on the worker."""
        mission_id, run = self._dispatch()
        head = self._complete_remote_run(run)
        self.transport.sync_fail_dirs.add(run.payload["remote_run_dir"])
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("sync_artifacts", view["blocked_reason"])
        self.assertEqual(
            _git(self.repo, "rev-parse", f"refs/agentos/incoming/{run.id}"), head)

    def test_collected_candidate_resumes_after_the_worker_lost_its_copy(self):
        mission_id, remote_run, head = self._adopt_without_finalizing()
        self.assertEqual(self.service._mission_row(mission_id)["state"], "RUNNING")
        # The worker Machine is replaced: its worktree and branch are gone.
        allocation = remote_run.payload["allocation"]
        subprocess.run(["/bin/rm", "-rf", "--", allocation["worktree_path"]], check=True)
        _git(self.remote_clone, "worktree", "prune")
        _git(self.remote_clone, "branch", "-D", allocation["branch_name"])
        calls_before = list(self.transport.calls)
        with mock.patch.object(self.transport, "run",
                               side_effect=AssertionError("worker copy must not be needed")):
            view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "WAITING")
        self.assertEqual(self.transport.calls, calls_before)
        current = self.graph.require(self.service._mission_row(mission_id)["run_id"])
        self.assertEqual(current.payload["prepared_candidate"]["head_commit"], head)

    def _collected_then_parked(self):
        """A succeeded run whose candidate was collected, then parked in
        RECOVERY_REQUIRED by the artifact sync; the worker's copy is gone."""
        mission_id, run = self._dispatch()
        head = self._complete_remote_run(run)
        self.transport.sync_fail_dirs.add(run.payload["remote_run_dir"])
        view = self.service.poll(mission_id=mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        allocation = run.payload["allocation"]
        subprocess.run(["/bin/rm", "-rf", "--", allocation["worktree_path"]], check=True)
        _git(self.remote_clone, "worktree", "prune")
        _git(self.remote_clone, "branch", "-D", allocation["branch_name"])
        return mission_id, run, head

    def test_retry_pipeline_resumes_from_the_collected_candidate_without_the_engine(self):
        """retry_pipeline on the parked mission re-adopts the collected ref
        (refs/agentos/incoming/<run>) and continues verification; the
        engine does not run again and the worker is not needed."""
        mission_id, run, head = self._collected_then_parked()
        [recorded] = self.graph.produced_events(run.id, kind="candidate.collected")
        self.assertEqual(recorded.payload["head_commit"], head)
        with mock.patch.object(self.transport, "launch",
                               side_effect=AssertionError("the engine must not run again")), \
                mock.patch.object(self.transport, "transfer_branch",
                                  side_effect=AssertionError("no worker copy is needed")):
            view = self.service.retry_pipeline(mission_id)
        self.assertEqual(view["state"], "WAITING", view.get("blocked_reason"))
        self.assertTrue(view["evidence"]["passed"])
        current = self.graph.require(self.service._mission_row(mission_id)["run_id"])
        self.assertEqual(current.payload["prepared_candidate"]["head_commit"], head)
        self.assertEqual(_git(Path(current.payload["allocation"]["worktree_path"]),
                              "rev-parse", "HEAD"), head)
        transitions = [event.payload for event in
                       self.graph.produced_events(mission_id, kind="workflow.transition")]
        self.assertIn(("retry_pipeline", "RUNNING"),
                      [(t.get("trigger"), t.get("to_state") or t.get("state")) for t in transitions])
        self.assertEqual(len(self.graph.produced_events(run.id, kind="artifacts.sync_skipped")), 1)

    def test_retry_pipeline_without_a_matching_collected_ref_keeps_todays_refusal(self):
        from agentos.errors import ServiceError
        mission_id, run, head = self._collected_then_parked()
        # The collected ref no longer names the recorded head: nothing to re-adopt.
        _git(self.repo, "update-ref", "-d", f"refs/agentos/incoming/{run.id}")
        with mock.patch.object(self.transport, "launch",
                               side_effect=AssertionError("the engine must not run again")):
            with self.assertRaises(ServiceError) as refused:
                self.service.retry_pipeline(mission_id)
        self.assertEqual(refused.exception.code, "recovery.action_ineligible")
        self.assertEqual(self.service._mission_row(mission_id)["state"], "RECOVERY_REQUIRED")
        # A lost run never collected anything either.
        lost_id, lost = self._dispatch()
        self.transport.poll_scripts[dict(lost.payload["remote_location"])["run_dir"]] = [
            {"status": "lost"}]
        self.assertEqual(self.service.poll(mission_id=lost_id)["state"], "RECOVERY_REQUIRED")
        with self.assertRaises(ServiceError) as refused:
            self.service.retry_pipeline(lost_id)
        self.assertEqual(refused.exception.code, "recovery.action_ineligible")

    def test_adoption_crash_reuses_one_prepared_run_and_allocation(self):
        class SimulatedProcessDeath(BaseException):
            pass

        mission_id, remote_run = self._dispatch()
        self._complete_remote_run(remote_run)
        location = remote_run.payload["remote_location"]["run_dir"]
        outcome = self.transport.poll_scripts[location][0]
        self.transport.poll_scripts[location].append(outcome)
        with mock.patch.object(
                self.service, "_observe",
                side_effect=SimulatedProcessDeath()):
            with self.assertRaises(SimulatedProcessDeath):
                self.service.poll(mission_id=mission_id)
        prepared_before = [
            node for node in self.graph.nodes_of_type("Run", limit=100)
            if node.payload.get("prepared_candidate")]
        self.assertEqual(len(prepared_before), 1)
        allocation_path = Path(
            prepared_before[0].payload["allocation"]["worktree_path"])
        self.assertTrue(allocation_path.is_dir())

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        service2.reconcile()

        prepared_after = [
            node for node in graph2.nodes_of_type("Run", limit=100)
            if node.payload.get("prepared_candidate")]
        self.assertEqual(len(prepared_after), 1)
        self.assertEqual(
            prepared_after[0].payload["allocation"]["worktree_path"],
            allocation_path.as_posix())
        # Startup adopts the candidate and leaves its verification to the
        # next driver tick, which reuses the same prepared Run.
        self.assertEqual(service2.show(mission_id)["state"], "RUNNING")
        self.assertEqual(service2.poll(mission_id=mission_id)["state"], "WAITING")
        self.assertEqual([node.id for node in graph2.nodes_of_type("Run", limit=100)
                          if node.payload.get("prepared_candidate")], [prepared_after[0].id])

    def test_adopted_candidate_restart_no_longer_needs_remote_host(self):
        mission_id, _remote_run, _head = self._adopt_without_finalizing()

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        service2.remote_hosts = ()
        service2.reconcile()

        self.assertEqual(service2.show(mission_id)["state"], "WAITING")

    def test_cancel_after_adoption_reclaims_local_and_remote_allocations(self):
        mission_id, remote_run = self._dispatch()
        self._complete_remote_run(remote_run)
        with mock.patch.object(
                self.service, "_finalize_succeeded_run",
                side_effect=RuntimeError("stop before local pipeline")):
            with self.assertRaisesRegex(RuntimeError, "stop before"):
                self.service.poll(mission_id=mission_id)
        current = self.graph.require(self.service._mission_row(mission_id)["run_id"])
        local_path = Path(current.payload["allocation"]["worktree_path"])
        remote_path = Path(remote_run.payload["allocation"]["worktree_path"])
        remote_run_dir = Path(remote_run.payload["remote_run_dir"])

        view = self.service.cancel(mission_id)

        self.assertEqual(view["state"], "CANCELLED")
        self.assertFalse(local_path.exists())
        self.assertFalse(remote_path.exists())
        self.assertFalse(remote_run_dir.exists())
        self.assertIn(
            (remote_path.as_posix(), remote_run_dir.as_posix()),
            self.transport.reclaimed)

    def test_prepared_pipeline_run_does_not_double_execution_usage(self):
        mission_id, _remote_run = self._dispatch()
        self._complete_remote_run(_remote_run)
        self.assertEqual(
            self.service.poll(mission_id=mission_id)["state"], "WAITING")

        usage = mission_usage(self.graph, self.graph.require(mission_id))

        execution_sources = [
            source for source in usage["sources"]
            if source["source"] == "run"]
        self.assertEqual(len(execution_sources), 1)
        bill = mission_context_bill(
            self.graph, self.graph.require(mission_id))
        self.assertEqual(bill["run_count"], 1)

    def test_reconcile_records_a_lost_run_as_failure_never_a_silent_retry(self):
        mission_id, run = self._dispatch()
        location = dict(run.payload["remote_location"])
        self.transport.poll_scripts[location["run_dir"]] = [{"status": "lost"}]

        graph2 = self._restarted_graph()
        service2 = self._service(graph2)
        service2.reconcile()
        view = service2.show(mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertIn("lost", view["blocked_reason"])
        # Never a silent retry: the mission stays parked, not re-dispatched.
        service2.reconcile()
        self.assertEqual(service2.show(mission_id)["state"], "RECOVERY_REQUIRED")


class NativeHostBusyLaunchTests(RemoteLifecycleFixture):
    """A Fly host lease race refusing a native launch returns the Build to
    admission; the third refusal in a row requires recovery. The native twin
    of HostBusyLaunchRefusalTest in tests/test_admission_controller.py: it
    drives start_run through the native launch path with only the scorer's
    placement and the transport's launch scripted."""

    HOST_BUSY = "fly_exec.host_busy"

    def setUp(self):
        super().setUp()
        self.launches, self.refusals = [], []
        launch = self.transport.launch

        def refusing(host, request):
            self.launches.append(request["run_id"])
            if self.refusals:
                raise RemoteError(TransportFailure.refused(
                    code=self.refusals.pop(0), host=host.name, leg="supervisor_boot",
                    engine=request["engine"], detail="scripted refusal"))
            return launch(host, request)

        self.transport.launch = refusing
        # The native catalog serves this project from the remote clone.
        from uuid import UUID
        self.identities.bind_checkout(
            self.scope.workspace, UUID(self.placement["host_id"]),
            self.remote_clone.as_posix(), self.project)

    def _approved(self):
        view = self.service.new_idea(
            idea_text="add greeting", repo_root=self.repo.as_posix(), engine="stub")
        self.service.approve(
            mission_id=view["mission_id"], digest=view["mission_digest"],
            base_commit=view["mission"]["repository"]["base_commit"])
        return view["mission_id"]

    def _placed(self, service):
        return mock.patch.object(service, "_select_remote_with_canary", return_value=self.host)

    def _admit(self, mission_id, service=None):
        """One ordinary admission pass that places the Build on the remote host."""
        service = service or self.service
        with self._placed(service):
            return service.start_run(mission_id=mission_id)

    def _live_claims(self, mission_id):
        return self.admin.execute(
            "SELECT reservation_id FROM agentos.capacity_claims WHERE workspace_id=%s"
            " AND mission_id=%s AND status<>'released'",
            (self.scope.workspace, mission_id)).fetchall()

    def _last_transition(self, mission_id, graph=None):
        from agentos.workflow import transition_events
        return transition_events(graph or self.graph, mission_id)[-1]

    def _evidence(self, transition):
        detail = transition["detail"]
        return {key: detail.get(key) for key in ("launch_refusal", "host", "consecutive_refusals")}

    def test_host_busy_refusals_queue_the_build_until_the_lease_frees(self):
        from agentos.runner.remote import leased_reason
        mission_id = self._approved()
        self.refusals = [self.HOST_BUSY, self.HOST_BUSY]
        for refusals in (1, 2):
            view = self._admit(mission_id)
            self.assertEqual(view["state"], "APPROVED")
            self.assertEqual(view["blocked_reason"], leased_reason("stub", "studio"))
            self.assertEqual(self._live_claims(mission_id), [])
            transition = self._last_transition(mission_id)
            self.assertEqual(transition["trigger"], "admission")
            self.assertEqual(self._evidence(transition), {
                "launch_refusal": self.HOST_BUSY, "host": "studio",
                "consecutive_refusals": refusals})
        # The lease frees: the next ordinary dispatch pass launches the Build.
        with self._placed(self.service):
            self.assertEqual(self.service.dispatch_queued(), [mission_id])
        self.assertEqual(self.service.show(mission_id)["state"], "RUNNING")
        self.assertEqual(len(self.launches), 3)
        self.assertEqual(host_busy_refusals(self.graph, mission_id), 0)

    def test_third_consecutive_refusal_requires_recovery_after_restart(self):
        mission_id = self._approved()
        self.refusals = [self.HOST_BUSY] * 4
        for _ in range(2):
            self.assertEqual(self._admit(mission_id)["state"], "APPROVED")
        # The count is read from durable transitions, not this process.
        graph = self._restarted_graph()
        restarted = self._service(graph)
        with self.assertRaises(RemoteError) as raised:
            self._admit(mission_id, restarted)
        self.assertEqual(raised.exception.code, self.HOST_BUSY)
        view = restarted.show(mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertEqual(
            view["blocked_reason"],
            "launch failed: fly_exec.host_busy (3 consecutive refusals on studio)")
        self.assertEqual(self._live_claims(mission_id), [])
        transition = self._last_transition(mission_id, graph)
        self.assertEqual(transition["trigger"], "launch_failed")
        self.assertEqual(transition["detail"]["consecutive_refusals"], 3)
        # No automatic redispatch: the dispatch pass skips the Build.
        with self._placed(restarted):
            self.assertEqual(restarted.dispatch_queued(), [])
        self.assertEqual(len(self.launches), 3)

    def test_other_remote_refusal_requires_recovery_naming_its_code(self):
        mission_id = self._approved()
        self.refusals = ["fly_exec.machine_not_started"]
        with self.assertRaises(RemoteError):
            self._admit(mission_id)
        view = self.service.show(mission_id)
        self.assertEqual(view["state"], "RECOVERY_REQUIRED")
        self.assertEqual(view["blocked_reason"], "launch failed: fly_exec.machine_not_started")
        self.assertEqual(self._last_transition(mission_id)["detail"], {})


# ---------------------------------------------------------------------------
# Transport-level unit tests: SSHTransport against an injected argv-only
# runner. No subprocess, no network -- same shape as
# tests/test_remote_containment.py's ScriptedTransport pattern.
# ---------------------------------------------------------------------------

HOST = RemoteHost("studio", "studio.local", "/srv/agent-os", ("codex",))


def _fake_runner(responses):
    class _Result:
        def __init__(self, returncode, stdout="", stderr=""):
            self.returncode, self.stdout, self.stderr = returncode, stdout, stderr

    calls: list[list[str]] = []

    def runner(argv, **_kwargs):
        calls.append(list(argv))
        index = len(calls) - 1
        if index >= len(responses):
            raise AssertionError(f"unexpected transport call: {argv}")
        returncode, stdout = responses[index]
        return _Result(returncode, stdout)

    runner.calls = calls
    return runner


class SSHTransportLifecycleUnitTests(unittest.TestCase):
    def test_poll_reports_lost_when_outcome_absent_and_pid_dead(self):
        runner = _fake_runner([(0, json.dumps({"status": "lost"}))])
        transport = SSHTransport(runner=runner)
        result = transport.poll(HOST, {
            "run_dir": "/srv/agent-os/.agentos-remote/runs/r1",
            "supervisor_pid": 4242})
        self.assertEqual(result, {"status": "lost"})

    def test_cancel_writes_the_control_file_contract(self):
        runner = _fake_runner([(0, "")])
        transport = SSHTransport(runner=runner)
        transport.cancel(HOST, {"run_dir": "/srv/agent-os/.agentos-remote/runs/r1"})
        command = " ".join(runner.calls[0])
        self.assertIn('"action":"cancel"', command)
        self.assertIn("/srv/agent-os/.agentos-remote/runs/r1/control", command)

    def test_reclaim_removes_exact_worktree_and_run_dir(self):
        runner = _fake_runner([(0, "")])
        transport = SSHTransport(runner=runner)
        result = transport.reclaim(
            HOST, "/srv/agent-os/.agentos-remote/worktrees/r1",
            "/srv/agent-os/.agentos-remote/runs/r1")
        self.assertEqual(result["reclaimed"], [
            "/srv/agent-os/.agentos-remote/worktrees/r1",
            "/srv/agent-os/.agentos-remote/runs/r1"])
        command = " ".join(runner.calls[0])
        self.assertIn("rm -rf", command)
        self.assertIn("/srv/agent-os/.agentos-remote/worktrees/r1", command)
        self.assertIn("/srv/agent-os/.agentos-remote/runs/r1", command)

    def test_reclaim_refuses_relative_paths(self):
        transport = SSHTransport(runner=_fake_runner([]))
        with self.assertRaises(ValueError):
            transport.reclaim(HOST, "relative/worktree", "/srv/agent-os/runs/r1")

    def test_sync_artifacts_refuses_when_remote_size_exceeds_bound(self):
        runner = _fake_runner([(0, "2048\t/srv/agent-os/.agentos-remote/runs/r1\n")])
        transport = SSHTransport(runner=runner)
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(RemoteError) as ctx:
                transport.sync_artifacts(
                    HOST, "/srv/agent-os/.agentos-remote/runs/r1",
                    Path(tmp) / "local", max_bytes=1024)
        self.assertEqual(ctx.exception.code, "remote.artifacts_too_large")

    def test_launch_location_carries_the_containment_attestation(self):
        import hashlib
        request = {
            "run_id": "r1", "run_dir": "/srv/agent-os/.agentos-remote/runs/r1",
            "repository_path": "/srv/agent-os",
            "worktree_path": "/srv/agent-os/.agentos-remote/worktrees/r1",
            "branch": "agentos/remote-r1", "base_branch": "main",
            "base_commit": "a" * 40, "origin": "git@example/repo.git",
            "engine": "codex", "model": None, "network": False,
            "prompt": "do it", "writable_paths": ["agentos/"], "limits": {},
            "timeout_seconds": 30,
        }
        profile = remote_launch_profile(request)
        digest = hashlib.sha256(profile.encode("utf-8")).hexdigest()
        runner = _fake_runner([
            (0, "studio-host\n/usr/bin/sandbox-exec\n"),
            (0, digest + "\n"),
            (0, "1\n"),
            (0, "12345\n"),
        ])
        transport = SSHTransport(runner=runner)
        location = transport.launch(HOST, request)
        self.assertEqual(location["containment"], {
            "mode": "remote", "host_identity": "studio-host",
            "profile_digest": "sha256:" + digest,
        })


@dataclass(frozen=True)
class _ToolPreparedRun(PreparedRun):
    """A prepared launch configuration that supplies its engine tool descriptions."""
    tool_descriptions: tuple = ()


class WorkerConfigurationSnapshotTests(unittest.TestCase):
    """The remote host binds its prepared skills and the prepared adapter's
    tool descriptions, against the request's revision binding, before its
    engine starts."""

    TOOLS = ({"name": "board", "description": "Read the board.", "inputSchema": {"type": "object"}},)

    @classmethod
    def prepared(cls, tools=None):
        return _ToolPreparedRun(("/bin/true",), {"PATH": "/usr/bin:/bin"},
                                tool_descriptions=tuple(dict(tool) for tool in (tools or cls.TOOLS)))

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.worktree = self.root / "worktree"
        self.skill = self.worktree / ".claude/skills/ship/SKILL.md"
        self.skill.parent.mkdir(parents=True)
        self.skill.write_text("Ship through review.\n")
        # The installation catalog is not a launch input; keep it unrelated.
        catalog = mock.patch("agentos.mcp.tool_descriptors",
                             return_value=[{"name": "list_missions", "description": "List."}])
        catalog.start()
        self.addCleanup(catalog.stop)
        self.sources = {"skills": skill_snapshot(worktree_skill_files(self.worktree))}
        self.run_dir = self.root / "run"
        self.request = {
            "run_id": "r", "run_dir": self.run_dir.as_posix(), "repository_path": self.root.as_posix(),
            "worktree_path": self.worktree.as_posix(), "branch": "agentos/remote-r",
            "base_branch": "main", "base_commit": "a" * 40, "origin": "git@example/repo.git",
            "engine": "codex", "model": None, "network": False, "prompt": "do it",
            "writable_paths": ["src/"], "limits": {}, "timeout_seconds": 30,
            "configuration_snapshot": self.sources,
        }

    def supervise(self, request, prepared=None, *, prepare=None):
        shutil.rmtree(self.run_dir, ignore_errors=True)
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(request))
        adapter = mock.Mock()
        adapter.prepare_run.side_effect = prepare or (lambda _context: prepared or self.prepared())
        handle = mock.Mock()
        handle.outcome.return_value = {"status": "succeeded", "provider_exit_code": 0}
        with mock.patch("agentos.runner.codex.CodexAdapter", return_value=adapter), \
                mock.patch("agentos.runner.process.launch", return_value=handle) as engine:
            self.assertEqual(supervise(request_path), 0)
        return json.loads((self.run_dir / "outcome").read_text()), engine

    def test_matching_worker_inputs_start_the_engine_and_return_the_combined_digest(self):
        outcome, engine = self.supervise(self.request)
        engine.assert_called_once()
        self.assertEqual(outcome["status"], "succeeded")
        receipt = outcome["configuration_snapshot"]
        self.assertEqual(receipt, {**prepared_configuration_snapshot(
            self.worktree, self.prepared(), self.sources["skills"]), "basis": "prepared_inputs"})
        self.assertEqual(receipt["skills"], self.sources["skills"]["digest"])
        validate_configuration_snapshot_receipt(self.sources, receipt)
        moved, _engine = self.supervise(
            self.request, self.prepared([{**self.TOOLS[0], "description": "Edit the board."}]))
        self.assertEqual(moved["configuration_snapshot"]["skills"], receipt["skills"])
        self.assertNotEqual(moved["configuration_snapshot"]["tool_descriptions"], receipt["tool_descriptions"])
        self.assertNotEqual(moved["configuration_snapshot"]["digest"], receipt["digest"])

    def test_mixed_worker_snapshot_never_invokes_the_engine(self):
        def prepare_from_another_snapshot(_context):
            self.skill.write_text("Prepared from another snapshot.\n")
            return self.prepared()
        for case in ("worktree", "preparation"):
            with self.subTest(case=case):
                self.skill.write_text("Ship without review.\n" if case == "worktree"
                                      else "Ship through review.\n")
                outcome, engine = self.supervise(
                    self.request, prepare=prepare_from_another_snapshot if case == "preparation" else None)
                engine.assert_not_called()
                self.assertEqual(outcome["status"], "engine_initialization_failed")
                self.assertNotIn("configuration_snapshot", outcome)
                detail = outcome["failure"]["detail"]
                self.assertIn(SNAPSHOT_MIXED, detail)
                skills = skill_snapshot(worktree_skill_files(self.worktree))["digest"]
                tools = tool_description_snapshot(self.TOOLS)["digest"]
                self.assertNotEqual(skills, self.sources["skills"]["digest"])
                for digest in (skills, tools, self.sources["skills"]["digest"]):
                    self.assertIn(digest, detail)

    def test_request_start_commit_must_be_a_commit_id(self):
        validate_launch_request({**self.request, "start_commit": "a" * 40})
        with self.assertRaisesRegex(ValueError, "remote.request.start_commit_invalid"):
            validate_launch_request({**self.request, "start_commit": "main"})

    def test_request_without_a_binding_keeps_the_fly_launch_contract(self):
        legacy = {key: value for key, value in self.request.items() if key != "configuration_snapshot"}
        validate_launch_request(legacy)
        validate_launch_request(self.request)
        skills = self.sources["skills"]
        for broken in (None, {}, {"skills": {**skills, "entries": {}}}, {**self.sources, "extra": True},
                       {"skills": skills["digest"]}):
            with self.subTest(broken=broken), self.assertRaises(ConfigurationSnapshotError):
                validate_launch_request({**legacy, "configuration_snapshot": broken})
        outcome, engine = self.supervise(legacy)
        engine.assert_called_once()
        self.assertNotIn("configuration_snapshot", outcome)

    def test_root_launcher_refuses_a_success_without_the_bound_receipt(self):
        from agentos.runner import remote
        self.run_dir.mkdir(mode=0o700)
        request_path = self.run_dir / "launch.json"
        request_path.write_text(json.dumps(self.request))
        request_path.chmod(0o600)
        handoff = {"base_commit": "a" * 40, "branch": "agentos/remote-r", "head_commit": "b" * 40}
        receipt = {**prepared_configuration_snapshot(self.worktree, self.prepared(), self.sources["skills"]),
                   "basis": "prepared_inputs"}
        # Well formed, but over skills the request never bound.
        forged = {**bind_configuration_snapshot(skill_snapshot({".claude/skills/other/SKILL.md": "0" * 64}),
                                                tool_description_snapshot(self.TOOLS)),
                  "basis": "prepared_inputs"}
        for name, worker_receipt, status in (("absent", None, "lost"), ("other_skills", forged, "lost"),
                                             ("bound", receipt, "succeeded")):
            with self.subTest(receipt=name):
                worker = {"status": "succeeded",
                          **({"configuration_snapshot": worker_receipt} if worker_receipt else {})}

                def contained(request, path, profile, worker=worker):
                    remote._write_outcome_atomic(self.run_dir / "execution-outcome", worker)
                    return 0, os.getuid()
                with mock.patch.object(remote, "_candidate_git", return_value=(None, None)), \
                        mock.patch.object(remote, "_contained_supervisor", side_effect=contained), \
                        mock.patch.object(remote, "_finalize_candidate", return_value=handoff):
                    self.assertEqual(remote.launch(request_path, "profile"), 0)
                outcome = json.loads((self.run_dir / "outcome").read_text())
                self.assertEqual(outcome["status"], status)
                if status == "lost":
                    self.assertIn("remote.configuration_snapshot_unproven", outcome["failure"]["detail"])
                    self.assertNotIn("handoff", outcome)


# ---------------------------------------------------------------------------
# supervise() cancel-control relay: the outer, laptop-visible control file
# (SSHTransport.cancel's contract) must reach the inner engine process.
# ---------------------------------------------------------------------------

class CandidateStartBindingTests(unittest.TestCase):
    """A gate re-issue prepares the worktree at its start commit (2026-11-15:
    every re-issued Build on a Fly worker was lost at supervisor boot with
    remote.candidate_binding_changed because the check demanded the base)."""

    def setUp(self):
        from agentos.runner import remote as remote_mod
        self.remote = remote_mod
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.repo = root / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q", "-b", "main")
        (self.repo / "a.txt").write_text("base\n")
        _git(self.repo, "add", "-A")
        _git(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base")
        self.base = _git(self.repo, "rev-parse", "HEAD")
        self.worktree = root / "worktree"
        _git(self.repo, "worktree", "add", "-q", "-b", "agentos/start", str(self.worktree), self.base)
        (self.worktree / "a.txt").write_text("reviewed\n")
        _git(self.worktree, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qam", "start")
        self.start = _git(self.worktree, "rev-parse", "HEAD")
        self.request = {"worktree_path": str(self.worktree), "base_commit": self.base,
                        "branch": "agentos/start"}

    def test_a_reissue_start_binds_the_prepared_head(self):
        self.remote._candidate_git({**self.request, "start_commit": self.start})

    def test_a_worktree_ahead_of_the_base_without_a_start_is_refused(self):
        with self.assertRaisesRegex(ValueError, "remote.candidate_binding_changed"):
            self.remote._candidate_git(self.request)

    def test_a_start_that_is_not_the_prepared_head_is_refused(self):
        with self.assertRaisesRegex(ValueError, "remote.candidate_binding_changed"):
            self.remote._candidate_git({**self.request, "start_commit": self.base})


class SuperviseCancelRelayTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _request(self, run_dir, worktree):
        return {
            "run_id": "r", "run_dir": run_dir.as_posix(),
            "repository_path": self.root.as_posix(),
            "worktree_path": worktree.as_posix(),
            "branch": "agentos/remote-r", "base_branch": "main",
            "base_commit": "a" * 40, "origin": "git@example/repo.git",
            "engine": "codex", "model": None, "network": False,
            "prompt": "do it", "writable_paths": ["agentos/"], "limits": {},
            "timeout_seconds": 30,
        }

    def _adapter(self):
        adapter = mock.Mock()
        adapter.prepare_run.return_value = PreparedRun(
            ("/bin/true",), {"PATH": "/usr/bin:/bin"})
        return adapter

    def test_outer_control_file_relays_into_inner_cancel(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        worktree = self.root / "worktree"
        worktree.mkdir()
        (run_dir / "control").write_text(json.dumps({"action": "cancel"}))
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(self._request(run_dir, worktree)))

        handle = mock.Mock()
        handle.outcome.return_value = None
        handle.cancel.return_value = {
            "status": "cancelled", "reasons": ["runtime.cancelled"],
            "provider_group_dead": True,
        }
        with mock.patch("agentos.runner.codex.CodexAdapter",
                        return_value=self._adapter()), \
                mock.patch("agentos.runner.process.launch", return_value=handle):
            self.assertEqual(supervise(request_path), 0)
        handle.cancel.assert_called_once()
        outcome = json.loads((run_dir / "outcome").read_text())
        self.assertEqual(outcome["status"], "cancelled")
        self.assertFalse((run_dir / "outcome.tmp").exists())

    def test_cancel_confirmation_failure_still_records_evidence(self):
        run_dir = self.root / "run"
        run_dir.mkdir()
        worktree = self.root / "worktree"
        worktree.mkdir()
        (run_dir / "control").write_text(json.dumps({"action": "cancel"}))
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(self._request(run_dir, worktree)))

        handle = mock.Mock()
        handle.outcome.return_value = None
        handle.cancel.side_effect = ProcessError("cancel.provider_group_survived")
        with mock.patch("agentos.runner.codex.CodexAdapter",
                        return_value=self._adapter()), \
                mock.patch("agentos.runner.process.launch", return_value=handle):
            self.assertEqual(supervise(request_path), 0)
        outcome = json.loads((run_dir / "outcome").read_text())
        self.assertEqual(outcome["status"], "cancelled")
        self.assertFalse(outcome["provider_group_dead"])

    def test_no_control_file_runs_to_normal_outcome(self):
        run_dir = self.root / "run"
        worktree = self.root / "worktree"
        worktree.mkdir()
        request_path = self.root / "request.json"
        request_path.write_text(json.dumps(self._request(run_dir, worktree)))

        handle = mock.Mock()
        handle.outcome.return_value = {
            "status": "provider_failed", "provider_exit_code": 1,
        }
        with mock.patch("agentos.runner.codex.CodexAdapter",
                        return_value=self._adapter()), \
                mock.patch("agentos.runner.process.launch", return_value=handle):
            self.assertEqual(supervise(request_path), 0)
        handle.cancel.assert_not_called()
        outcome = json.loads((run_dir / "outcome").read_text())
        self.assertEqual(outcome["status"], "provider_failed")
        self.assertFalse((run_dir / "outcome.tmp").exists())


if __name__ == "__main__":
    unittest.main()
