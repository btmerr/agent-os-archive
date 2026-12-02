"""Disposable fixtures for native shard placement and SSH result binding."""

import copy
from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.runner.fly_gate import LocalExecutionRequest
from tools import mac_gate
from tools.test_gate import GATE_MANIFEST, _failing_test_ids, required_host_proofs
from agentos.proof_stages import CONTAINED_VERIFICATION_CHECKS
from tests.test_fly_gate_unit import CANDIDATE, timing_sample


class MacGateTests(unittest.TestCase):
    def test_missing_native_dependency_refuses_readiness(self):
        def dependency(name):
            if name == 'psycopg':
                raise ModuleNotFoundError(name)
        with mock.patch('platform.system', return_value='Darwin'), \
                mock.patch('importlib.import_module', side_effect=dependency):
            with self.assertRaisesRegex(RuntimeError, 'missing psycopg'):
                mac_gate.native_runtime_probe()

    def test_native_runtime_requires_postgres_18_tools(self):
        with mock.patch('platform.system', return_value='Darwin'), \
                mock.patch('importlib.import_module'), \
                mock.patch.object(Path, 'is_file', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'PostgreSQL 18 binaries'):
                mac_gate.native_runtime_probe()

    def test_preparation_preserves_proof_history_and_excludes_dirty_work(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / 'repo'
            root.mkdir()
            git = lambda *args: mac_gate.snapshot_git(root, *args)
            git('init', '-q')
            git('config', 'user.name', 'Fixture')
            git('config', 'user.email', 'fixture@example.invalid')
            git('remote', 'add', 'origin', 'https://example.invalid/repo.git')
            (root / 'tests').mkdir()
            (root / 'tests/gate_manifest.json').write_text('{}')
            (root / 'old').write_text('history')
            git('add', '.')
            git('commit', '-qm', 'parent')
            git('rm', '-q', 'old')
            (root / 'current').write_text('committed')
            git('add', '.')
            git('commit', '-qm', 'candidate')
            candidate = git('rev-parse', 'HEAD')
            (root / 'current').write_text('dirty')
            (root / 'untracked').write_text('private')
            remote = mac_gate.RemoteMac({'host': 'fixture', 'hostname': 'fixture',
                'python': '/python'}, root, candidate)
            original_run = mac_gate._run
            def run(argv, **kwargs):
                if argv[0] == 'scp':
                    source = Path(argv[-2]).parent / 'candidate'
                    self.assertEqual(mac_gate.snapshot_git(source, 'rev-parse', 'HEAD'), candidate)
                    self.assertEqual(mac_gate.snapshot_git(source, 'rev-parse', 'HEAD^{tree}'), remote.tree)
                    self.assertEqual(mac_gate.snapshot_git(source, 'rev-list', '--count', 'HEAD'), '2')
                    self.assertEqual(mac_gate.snapshot_git(source, 'show', 'HEAD^:old'), 'history')
                    self.assertEqual((source / 'current').read_text(), 'committed')
                    self.assertFalse((source / 'untracked').exists())
                    self.assertFalse((source / '.git/objects/info/alternates').exists())
                    return ''
                if 'fetch' in argv:
                    self.assertIsNone(kwargs['timeout'])
                return original_run(argv, **kwargs)
            with mock.patch.object(mac_gate, '_run', side_effect=run), \
                    mock.patch.object(remote, 'ssh', side_effect=[
                        '/private/tmp/ag-mac-fixture', '', 'fixture', '']) as ssh:
                with remote.prepared():
                    self.assertEqual(remote.directory, '/private/tmp/ag-mac-fixture')
                self.assertIsNone(remote.directory)
                self.assertIn('shutil.rmtree', ssh.call_args.args[0][2])

    def setUp(self):
        # The Mac split under test is the Darwin one wherever the gate runs.
        self.enterContext(mock.patch.object(mac_gate.platform, 'system', return_value='Darwin'))
        self.request = LocalExecutionRequest(2, ("test_example",), "macos_parity_module")
        self.expected = dict(candidate=CANDIDATE, tree="c" * 40,
                             manifest="d" * 64, hostname="second-mac")
        self.payload = dict(schema="agentos.mac-gate.v1", candidate=CANDIDATE,
            tree="c" * 40, hostname="second-mac", modules=["test_example"], shard=2,
            passed=True, exit_code=0, evidence=[], output="",
            timing=timing_sample(["test_example"], "remote_macos", "darwin"))

    def test_every_native_group_has_exactly_one_host(self):
        requests = [LocalExecutionRequest(shard, ("test_example",), "macos_parity_module")
                    for shard in [1, 2, 5, 6, 7, 8, 9, 10]]
        requests.append(LocalExecutionRequest(3, ("test_linux",), "transport_failed"))
        self.assertEqual(mac_gate.remote_shards(requests), {2, 6, 8, 10})
        self.assertEqual(mac_gate.remote_shards([]), set())
        self.assertEqual(mac_gate.remote_shards(requests[:1]), set())

    def test_protected_acceptance_keeps_its_native_database_runtime(self):
        requests = [LocalExecutionRequest(index, modules, "macos_parity_module")
            for index, modules in enumerate([
                ("test_example",), ("test_protected_acceptance", "test_brain"),
                ("test_other",)], start=1)]
        self.assertEqual(mac_gate.remote_shards(requests), {3})

    def test_bound_pass_and_failure_keep_the_actual_verdict(self):
        for passed in (False, True):
            with self.subTest(passed=passed):
                self.payload.update(passed=passed, exit_code=0 if passed else 1)
                result = mac_gate.decode_result(self.payload, self.request, **self.expected)
                self.assertEqual(result.passed, passed)
                self.assertEqual(result.source, "remote_macos")

    def test_rejects_another_candidate_tree_host_or_group(self):
        for key, value in (("candidate", "b" * 40), ("tree", "e" * 40),
                           ("hostname", "unexpected"), ("modules", ["test_other"]),
                           ("shard", 1), ("exit_code", 1), ("passed", "true")):
            with self.subTest(key=key):
                payload = dict(self.payload, **{key: value})
                with self.assertRaises(mac_gate.MacGateError):
                    mac_gate.decode_result(payload, self.request, **self.expected)

    def test_missing_stale_or_non_native_measurement_is_rejected(self):
        for key, value in (("candidate", "b" * 40), ("tree", "b" * 40),
                           ("manifest_digest", "b" * 64), ("platform", "linux"),
                           ("requested_modules", ["test_other"]), ("source", "local_macos")):
            with self.subTest(key=key):
                payload = copy.deepcopy(self.payload)
                payload["timing"]["identity"][key] = value
                with self.assertRaises(mac_gate.MacGateError):
                    mac_gate.decode_result(payload, self.request, **self.expected)
        self.payload["timing"] = None
        with self.assertRaises(mac_gate.MacGateError):
            mac_gate.decode_result(self.payload, self.request, **self.expected)

    def test_configuration_is_explicit_and_private(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            self.assertIsNone(mac_gate.load_config(path))
            config = {"host": "second-mac", "hostname": "second-mac", "python": "/venv/bin/python"}
            path.write_text(json.dumps(config)); path.chmod(0o600)
            self.assertEqual(mac_gate.load_config(path), config)
            path.chmod(0o644)
            with self.assertRaises(mac_gate.MacGateError):
                mac_gate.load_config(path)
            path.chmod(0o600)
            for host in ("-oProxyCommand=bad", "host;command", "host\ncommand"):
                path.write_text(json.dumps(dict(config, host=host)))
                with self.assertRaises(mac_gate.MacGateError):
                    mac_gate.load_config(path)

    def test_transport_failure_is_red_without_a_local_rerun(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory); (root / "tests").mkdir()
            (root / "tests/gate_manifest.json").write_text("{}")
            with mock.patch.object(mac_gate, "snapshot_git", return_value="c" * 40):
                remote = mac_gate.RemoteMac({"host": "second-mac", "hostname": "second-mac",
                    "python": "/venv/bin/python"}, root, CANDIDATE)
            remote.directory = "/private/tmp/ag-mac-fixture"
            with mock.patch.object(remote, "ssh", side_effect=mac_gate.MacGateError("SSH unavailable")):
                verdict = remote.execute_native_group(self.request)
            self.assertFalse(verdict.passed)
            self.assertIn("SSH unavailable", verdict.output)

    def remote_fixture(self, root):
        (root / "tests").mkdir()
        (root / "tests/gate_manifest.json").write_text("{}")
        with mock.patch.object(mac_gate, "snapshot_git", return_value="c" * 40):
            return mac_gate.RemoteMac({"host": "second-mac", "hostname": "second-mac",
                "python": "/venv/bin/python"}, root, CANDIDATE)

    def scripted_transport(self, replies):
        """Synthetic ssh/scp exits in order; every other command runs for real."""
        real, calls = subprocess.run, []
        def run(argv, **kwargs):
            if Path(argv[0]).name not in ("ssh", "scp"):
                return real(argv, **kwargs)
            calls.append((argv, kwargs))
            code, output = replies.pop(0)
            return subprocess.CompletedProcess(argv, code, output if code == 0 else "",
                                               "" if code == 0 else output)
        return run, calls

    def test_connection_failures_retry_three_times_with_bounded_waits(self):
        lost = subprocess.CompletedProcess([], 255, "", "Timeout, server not responding.")
        done = subprocess.CompletedProcess([], 0, "ok", "")
        for program in ("ssh", "scp"):
            with self.subTest(program=program), redirect_stdout(io.StringIO()), \
                    mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    mock.patch.object(subprocess, "run", side_effect=[lost, lost, done]) as run:
                self.assertEqual(mac_gate._run([program, "second-mac", "true"], text=True, timeout=9), "ok")
            self.assertEqual(run.call_count, 3)
            self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [9, 9, 9])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 30])
        final = subprocess.CompletedProcess([], 255, "", b"ssh: connect to host second-mac: refused")
        with redirect_stdout(io.StringIO()), mock.patch.object(mac_gate.time, "sleep") as sleep, \
                mock.patch.object(subprocess, "run", side_effect=[lost, lost, final, done]) as run:
            with self.assertRaises(mac_gate.MacGateConnectionLost) as gone:
                mac_gate._run(["ssh", "second-mac", "true"])
        self.assertEqual(run.call_count, 3)
        self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 30])
        self.assertIn("(255)", str(gone.exception))
        self.assertIn("connect to host second-mac: refused", str(gone.exception))
        self.assertIn("after 3 attempts", str(gone.exception))

    def test_command_and_non_transport_failures_are_not_retried(self):
        for argv, code in ((["ssh", "second-mac", "false"], 1), (["scp", "a", "b"], 1),
                           (["git", "status"], 255), (["rsync", "a", "b"], 255)):
            failed = subprocess.CompletedProcess(argv, code, "", "no such file")
            with self.subTest(argv=argv), mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    mock.patch.object(subprocess, "run", return_value=failed) as run:
                with self.assertRaises(mac_gate.MacGateError) as refused:
                    mac_gate._run(argv, text=True)
            self.assertNotIsInstance(refused.exception, mac_gate.MacGateConnectionLost)
            self.assertIn("no such file", str(refused.exception))
            self.assertEqual(run.call_count, 1)
            sleep.assert_not_called()
        with mock.patch.object(mac_gate.time, "sleep") as sleep, \
                mock.patch.object(subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 60)) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                mac_gate._run(["ssh", "second-mac", "true"], timeout=60)
        self.assertEqual(run.call_count, 1)
        sleep.assert_not_called()

    def test_preparation_and_transfer_recover_from_lost_connections(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "repo"
            root.mkdir()
            git = lambda *args: mac_gate.snapshot_git(root, *args)
            git("init", "-q")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.invalid")
            git("remote", "add", "origin", "https://example.invalid/repo.git")
            (root / "tests").mkdir()
            (root / "tests/gate_manifest.json").write_text("{}")
            git("add", ".")
            git("commit", "-qm", "candidate")
            remote = mac_gate.RemoteMac({"host": "second-mac", "hostname": "second-mac",
                "python": "/venv/bin/python"}, root, git("rev-parse", "HEAD"))
            lost = (255, "Connection closed by remote host")
            run, calls = self.scripted_transport([
                lost, (0, "/private/tmp/ag-mac-fixture\n"),   # mktemp
                lost, lost, (0, ""),                          # scp transfer
                (0, ""), (0, "second-mac\n"), (0, "")])       # extract, probe, cleanup
            with mock.patch.object(subprocess, "run", side_effect=run), \
                    mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    redirect_stdout(io.StringIO()):
                with remote.prepared():
                    self.assertEqual(remote.directory, "/private/tmp/ag-mac-fixture")
            self.assertIsNone(remote.directory)
            self.assertEqual([Path(argv[0]).name for argv, _ in calls],
                             ["ssh", "ssh", "scp", "scp", "scp", "ssh", "ssh", "ssh"])
            self.assertEqual([kwargs["timeout"] for argv, kwargs in calls if argv[0] == "scp"],
                             [900, 900, 900])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 10, 30])

    def test_persistent_preparation_failure_stops_after_three_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            remote = self.remote_fixture(Path(directory))
            run, calls = self.scripted_transport([(255, "No route to host")] * 4)
            with mock.patch.object(subprocess, "run", side_effect=run), \
                    mock.patch.object(mac_gate, "snapshot_git", return_value=""), \
                    mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    redirect_stdout(io.StringIO()):
                with self.assertRaises(mac_gate.MacGateConnectionLost) as gone:
                    with remote.prepared():
                        self.fail("must not prepare")
            self.assertEqual(len(calls), 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 30])
            self.assertIn("No route to host", str(gone.exception))

    def test_group_execution_recovers_from_a_lost_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            remote = self.remote_fixture(Path(directory))
            remote.directory = "/private/tmp/ag-mac-fixture"
            lost = (255, "client_loop: send disconnect: Broken pipe")
            run, calls = self.scripted_transport([lost, lost, (0, json.dumps(self.payload))])
            with mock.patch.object(subprocess, "run", side_effect=run), \
                    mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    mock.patch.object(mac_gate, "decode_result", return_value="verdict") as decode, \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(remote.execute_native_group(self.request), "verdict")
            self.assertEqual(len(calls), 3)
            self.assertEqual([kwargs["timeout"] for _, kwargs in calls], [3600] * 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 30])
            self.assertEqual(decode.call_args.args[0], self.payload)

    def test_persistent_group_connection_loss_is_red_after_three_attempts(self):
        with tempfile.TemporaryDirectory() as directory:
            remote = self.remote_fixture(Path(directory))
            remote.directory = "/private/tmp/ag-mac-fixture"
            run, calls = self.scripted_transport(
                [(255, "Timeout"), (255, "Timeout"), (255, "Connection reset by peer"), (0, "unused")])
            with mock.patch.object(subprocess, "run", side_effect=run), \
                    mock.patch.object(mac_gate.time, "sleep") as sleep, \
                    redirect_stdout(io.StringIO()):
                verdict = remote.execute_native_group(self.request)
            self.assertEqual(len(calls), 3)
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [10, 30])
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.source, "remote_macos")
            self.assertIn("Connection reset by peer", verdict.output)
            self.assertIn("after 3 attempts", verdict.output)

    def test_group_verdicts_and_result_problems_are_not_retried(self):
        failed = dict(self.payload, passed=False, exit_code=1, output="AssertionError")
        cases = (("failed verdict", (0, json.dumps(failed)), "AssertionError"),
                 ("binding mismatch", (0, json.dumps(dict(self.payload, shard=9))), "binding mismatch"),
                 ("malformed result", (0, "not json"), "Expecting value"),
                 ("command failure", (1, "worker crashed"), "worker crashed"))
        for name, reply, diagnostic in cases:
            with tempfile.TemporaryDirectory() as directory:
                remote = self.remote_fixture(Path(directory))
                remote.directory = "/private/tmp/ag-mac-fixture"
                run, calls = self.scripted_transport([reply, (0, json.dumps(self.payload))])
                with self.subTest(case=name), mock.patch.object(subprocess, "run", side_effect=run), \
                        mock.patch.object(mac_gate.time, "sleep") as sleep, \
                        mock.patch.object(mac_gate, "validate_timing",
                                          return_value={"complete": True}):
                    verdict = remote.execute_native_group(self.request)
                    self.assertEqual(len(calls), 1)
                    sleep.assert_not_called()
                    self.assertFalse(verdict.passed)
                    self.assertIn(diagnostic, verdict.output)

    def test_deployment_reports_remote_native_execution_separately(self):
        from agentos.deploy import Deployer
        sources, counts = Deployer._gate_execution_summary({"shard_status": [
            {"shard": 2, "status": "PASS:remote_macos"}]})
        self.assertEqual(sources, [{"shard": 2, "source": "mac_remote"}])
        self.assertEqual(counts["mac_remote"], 1)
        self.assertEqual(counts["fallback"], 0)

    def test_worker_checks_source_before_and_after_tests(self):
        result = SimpleNamespace(passed=True, exit_code=0, timing={}, evidence=(), output="")
        def execute(*args, **kwargs):
            self.assertNotIn("SSH_AUTH_SOCK", os.environ)
            self.assertNotIn("AGENTOS_AGENT_TOKEN", os.environ)
            self.assertEqual(os.environ["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(os.environ["PYTHONSAFEPATH"], "1")
            return result
        gate = SimpleNamespace(ROOT=Path("/fixture"), sys=SimpleNamespace(executable="/python"),
                               _execute_module_group=mock.Mock(side_effect=execute))
        cases = ((["b" * 40], 0), ([CANDIDATE, "b" * 40], 0),
                 ([CANDIDATE, "c" * 40, "", CANDIDATE, "c" * 40, " M changed.py"], 1))
        for replies, executed in cases:
            gate._execute_module_group.reset_mock()
            with self.subTest(replies=replies), \
                    mock.patch.dict(os.environ, {"SSH_AUTH_SOCK": "/must-not-leak",
                                                  "AGENTOS_AGENT_TOKEN": "fixture"}), \
                    mock.patch.object(mac_gate.platform, "system", return_value="Darwin"), \
                    mock.patch.object(mac_gate.platform, "node", return_value="second-mac"), \
                    mock.patch.object(mac_gate.Path, "is_file", return_value=True), \
                    mock.patch.object(mac_gate, "snapshot_git", side_effect=replies):
                with self.assertRaises(mac_gate.MacGateError):
                    mac_gate.worker([CANDIDATE, "c" * 40, "second-mac", "2", "test_example"], gate)
            self.assertEqual(gate._execute_module_group.call_count, executed)

    def test_worker_selects_the_command_line_tools_unless_a_developer_dir_is_set(self):
        result = SimpleNamespace(passed=True, exit_code=0, timing={}, evidence=(), output="")
        for inherited, expected in (({}, mac_gate.COMMAND_LINE_TOOLS),
                                    ({"DEVELOPER_DIR": "/Applications/Xcode.app"}, "/Applications/Xcode.app")):
            seen = []
            gate = SimpleNamespace(ROOT=Path("/fixture"), sys=SimpleNamespace(executable="/python"),
                                   _execute_module_group=mock.Mock(side_effect=lambda *a, **k: (
                                       seen.append(os.environ.get("DEVELOPER_DIR")), result)[1]))
            with self.subTest(inherited=inherited), \
                    mock.patch.dict(os.environ, inherited), \
                    mock.patch.object(mac_gate.platform, "system", return_value="Darwin"), \
                    mock.patch.object(mac_gate.platform, "node", return_value="second-mac"), \
                    mock.patch.object(mac_gate.Path, "is_file", return_value=True), \
                    mock.patch.object(mac_gate, "snapshot_git", side_effect=[
                        CANDIDATE, "c" * 40, "", CANDIDATE, "c" * 40, ""]), \
                    redirect_stdout(io.StringIO()):
                os.environ.pop("DEVELOPER_DIR", None) if not inherited else None
                mac_gate.worker([CANDIDATE, "c" * 40, "second-mac", "2", "test_example"], gate)
            self.assertEqual(seen, [expected])

    def run_worker_fixture(self, modules, runner):
        from tools import test_gate
        with mock.patch.dict(os.environ), \
                mock.patch.object(mac_gate.platform, "node", return_value="second-mac"), \
                mock.patch.object(Path, "is_file", return_value=True), \
                mock.patch.object(mac_gate, "snapshot_git", side_effect=[
                    CANDIDATE, "c" * 40, "", CANDIDATE, "c" * 40, ""]) as source, \
                mock.patch.object(test_gate, "timing_identity", return_value={
                    **self.payload["timing"]["identity"], "requested_modules": modules}), \
                mock.patch("tools.release_gate.isolated_check", side_effect=runner) as isolated, \
                mock.patch.object(test_gate, "_execute_module_group") as native, \
                redirect_stdout(io.StringIO()) as output:
            code = mac_gate.worker([CANDIDATE, "c" * 40, "second-mac", "2", *modules], test_gate)
        self.assertEqual(code, 0)
        self.assertEqual(source.call_count, 6)
        native.assert_not_called()
        return json.loads(output.getvalue()), isolated

    def test_worker_runs_each_contained_proof_with_its_release_budget_and_binding(self):
        from tools import release_gate
        for name in sorted(CONTAINED_VERIFICATION_CHECKS):
            for code in (0, 1, 124):
                def run(checks, seconds, *, output):
                    output.write("proof diagnostics")
                    return {"checks": checks, "exit_code": code, "incomplete": code == 124}
                with self.subTest(proof=name, code=code):
                    payload, isolated = self.run_worker_fixture([name], run)
                    self.assertEqual(isolated.call_args.args, ([name],
                        600 if name in release_gate.EXTENDED_CHECKS else 300))
                    request = LocalExecutionRequest(2, (name,), "contained_verification")
                    result = mac_gate.decode_result(payload, request, **self.expected)
                    self.assertEqual(result.exit_code, code)
                    self.assertEqual(result.passed, code == 0)
                    self.assertEqual(result.output, "proof diagnostics")

    def test_worker_accepts_mixed_modules_and_only_allowlisted_tool_paths(self):
        proof = sorted(CONTAINED_VERIFICATION_CHECKS)[0]
        payload, isolated = self.run_worker_fixture(["test_example", proof],
            lambda checks, seconds, **kwargs: {"checks": checks, "exit_code": 0})
        self.assertEqual([call.args[0] for call in isolated.call_args_list], [["test_example"], [proof]])
        self.assertTrue(payload["passed"])
        for name in ("tools/postgres_core_proof.py", "tools/unknown.py", "tools/../" + proof,
                     "./" + proof, proof + "/extra", "test_example.method"):
            with self.subTest(name=name), self.assertRaises(mac_gate.MacGateError):
                self.run_worker_fixture([name], mock.Mock(side_effect=AssertionError("must refuse")))

    def test_linux_host_sends_every_parity_group_remote(self):
        """The hosted Linux core has no macOS runtime: nothing stays local."""
        requests = [LocalExecutionRequest(1, ("test_verification_policy_bridge",), "macos_parity_module"),
                    LocalExecutionRequest(2, ("test_protected_acceptance",), "macos_parity_module"),
                    LocalExecutionRequest(3, ("test_service_loop_macos",), "macos_parity_module"),
                    LocalExecutionRequest(4, ("test_example",), "local_fallback")]
        self.assertEqual(mac_gate.remote_shards(requests, system="Linux"), frozenset({1, 2, 3}))
        self.assertEqual(mac_gate.remote_shards(requests, system="Darwin"), frozenset({3}))

    def test_coordinator_sends_selected_group_only_to_second_mac(self):
        from contextlib import nullcontext, redirect_stdout
        import io
        from tools import test_gate
        from agentos.runner import fly_gate
        from tests.test_fly_gate_unit import config
        requests = [LocalExecutionRequest(1, ("test_verification_policy_bridge",), "macos_parity_module"),
                    LocalExecutionRequest(2, ("test_service_loop_macos",), "macos_parity_module")]
        local = fly_gate.ShardVerdict(1, requests[0].modules, True, "local_macos")
        remote = mock.Mock()
        remote.execute_native_group.return_value = fly_gate.ShardVerdict(2, requests[1].modules, True, "remote_macos")
        remote.prepared.return_value = nullcontext(remote)
        def coordinate(*args, local_execute, **kwargs):
            verdicts = [local_execute(request) for request in requests]
            return fly_gate.FlyGateResult(verdicts=verdicts, passed=True)
        with mock.patch.object(mac_gate, "RemoteMac", return_value=remote), \
                mock.patch.object(fly_gate, "FlyCliTransport"), \
                mock.patch.object(fly_gate, "run_fly_gate", side_effect=coordinate), \
                mock.patch.object(test_gate, "_execute_module_group", return_value=local) as execute, \
                redirect_stdout(io.StringIO()):
            self.assertEqual(test_gate._run_offloaded_gate(config=config(), token="fixture",
                shards=[list(r.modules) for r in requests], python="/python", verdict_path=None,
                mac_config={"host": "second-mac"}), 0)
        remote.execute_native_group.assert_called_once_with(requests[1])
        self.assertEqual(execute.call_args.args[0], requests[0].modules)
        self.assertEqual(execute.call_count, 1)


SKIPS_UNLESS_SWITCHED = ('import os, unittest\n'
    '@unittest.skipUnless(os.environ.get("AGENTOS_FIXTURE_PROOF") == "1", "set the switch")\n'
    'class Case(unittest.TestCase):\n def test_proof(self): pass\n')


class RequiredHostProofTest(unittest.TestCase):
    """A required host proof on the Mac gate must run a test, not skip them all."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        source = Path(__file__).resolve().parents[1]
        (self.root / 'agentos').symlink_to(source / 'agentos', target_is_directory=True)
        (self.root / 'tools').mkdir()
        (self.root / 'tests').mkdir()
        (self.root / 'tests/__init__.py').write_text('')
        (self.root / 'tools/test_gate.py').write_text((source / 'tools/test_gate.py').read_text())

    def run_group(self, body, declaration, source='remote_macos'):
        """The measured worker every Mac gate and Fly group runs, on this fixture."""
        (self.root / 'tests/test_fixture.py').write_text(body)
        (self.root / 'tests/gate_manifest.json').write_text(json.dumps({
            'canonical_lanes': [['test_fixture']], 'hermetic_modules': [],
            'required_host_proofs': {'test_fixture': declaration}}))
        env = {key: value for key, value in os.environ.items()
               if key not in ('PYTHONPATH', 'AGENTOS_FIXTURE_PROOF')}
        return subprocess.run([sys.executable, '-B', '-P', str(self.root / 'tools/test_gate.py'),
                               '--measure-worker', str(self.root / 'timing.json'), source, 'test_fixture'],
                              cwd=self.root, env={**env, 'PYTHONSAFEPATH': '1'},
                              capture_output=True, text=True, timeout=120)

    def test_a_required_proof_that_skips_every_test_fails_on_the_mac_gate(self):
        required = {'required': True, 'hosts': ['mac', 'mac_gate']}
        for body in (SKIPS_UNLESS_SWITCHED, 'import unittest\n'):
            with self.subTest(body=body):
                result = self.run_group(body, required)
                self.assertNotEqual(result.returncode, 0, result.stderr)
                if 'class' in body:
                    self.assertIn('tests_skipped: required host proof tests.test_fixture ran 1 test(s) '
                                  'and skipped 1', result.stderr)
                    self.assertEqual(_failing_test_ids(result.stderr), ['tests.test_fixture'])
        # The Fly gate is not a declared host here: a skip there stays a skip.
        self.assertEqual(self.run_group(SKIPS_UNLESS_SWITCHED, required, source='fly').returncode, 0)

    def test_a_required_proof_with_a_real_test_passes_with_its_declared_switch(self):
        partial = ('import unittest\nclass Case(unittest.TestCase):\n def test_real(self): pass\n'
                   ' @unittest.skip("not here")\n def test_other(self): pass\n')
        for body, env in ((SKIPS_UNLESS_SWITCHED, {'AGENTOS_FIXTURE_PROOF': '1'}), (partial, {})):
            with self.subTest(body=body):
                result = self.run_group(body, {'required': True, 'hosts': ['mac_gate'], 'env': env})
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn('tests_skipped', result.stderr)

    def test_an_optional_proof_that_skips_keeps_todays_result(self):
        result = self.run_group(SKIPS_UNLESS_SWITCHED, {
            'required': False, 'hosts': ['mac_gate'], 'env': {'AGENTOS_FIXTURE_PROOF': '1'}})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('OK (skipped=1)', result.stderr)

    def test_a_declaration_may_set_only_proof_switches(self):
        (self.root / 'tests/gate_manifest.json').write_text(json.dumps({'required_host_proofs': {
            'test_fixture': {'required': True, 'hosts': ['mac_gate'], 'env': {
                'AGENTOS_FIXTURE_PROOF': '1', 'AGENTOS_STATE_ROOT': '/production',
                'PYTHONPATH': '/elsewhere', 'AGENTOS_OTHER_PROOF': 'yes'}}}}))
        self.assertEqual(required_host_proofs(self.root / 'tests/gate_manifest.json', 'mac_gate'),
                         {'test_fixture': {'AGENTOS_FIXTURE_PROOF': '1'}})

    def test_the_native_review_proof_declares_its_enabling_switch(self):
        from tests.test_ios_review_threads_native import ENABLE
        for host in ('mac', 'mac_gate'):
            self.assertEqual(required_host_proofs(GATE_MANIFEST, host)['test_ios_review_threads_native'],
                             {ENABLE: '1'})
        self.assertNotIn('test_ios_review_threads_native', required_host_proofs(GATE_MANIFEST, 'fly_gate'))


class SameHostTest(unittest.TestCase):
    """macOS names one Mac "jammy.local" or "jammy" depending on its network."""

    def test_the_bonjour_suffix_and_case_do_not_change_the_mac(self):
        for observed, configured in (("jammy", "jammy.local"), ("jammy.local", "jammy"),
                                     ("Jammy.local", "jammy.local"), ("jammy", "jammy")):
            with self.subTest(observed=observed, configured=configured):
                self.assertTrue(mac_gate.same_host(observed, configured))

    def test_another_mac_or_an_empty_name_is_refused(self):
        for observed, configured in (("jamburgr", "jammy.local"), ("jammy.localhost", "jammy"),
                                     ("jammy.example.com", "jammy"), ("", ""), (".local", "")):
            with self.subTest(observed=observed, configured=configured):
                self.assertFalse(mac_gate.same_host(observed, configured))
