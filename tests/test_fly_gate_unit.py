"""Hermetic, in-memory proof for Linux-clean Fly gate orchestration."""

from __future__ import annotations

import json
import copy
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.runner.fly_gate import (
    DEFAULT_MODULE_WEIGHT_SECONDS,
    OUTPUT_CHANNEL_LOG,
    OUTPUT_CHANNEL_UPLOAD,
    SHARD_OUTPUT_URL_VAR,
    FlyCliTransport,
    FlyGateConfig,
    InfrastructureFailure,
    LocalExecutionRequest,
    MACOS_PINNED_MODULES,
    NATIVE_MODULE_WEIGHT_SECONDS,
    POOL_METADATA_KEY,
    POOL_MACHINE_PREFIX,
    SWEEP_LIMIT,
    ShardVerdict,
    dispatch_plan,
    module_weight,
    receipt_json,
    record_machine_in_hold,
    run_fly_gate,
)


CANDIDATE = "a" * 40
IMAGE = "registry.fly.io/agentos-gate@sha256:" + "b" * 64


class FakeTransport:
    def __init__(self, *, fail_stage=None, secret=""):
        self.fail_stage = fail_stage
        self.secret = secret
        self.created = []
        self.cleaned = []
        self.calls = []

    def _fail(self, stage, machine_id=None):
        if self.fail_stage == stage:
            raise InfrastructureFailure(
                stage, f"unobservable {self.secret}", machine_id=machine_id)

    def create(self, dispatch):
        self.calls.append(("create", dispatch))
        machine_id = f"machine-{dispatch.shard}"
        self.created.append(machine_id)
        self._fail("create", machine_id)
        return machine_id

    def boot(self, machine_id):
        self.calls.append(("boot", machine_id))
        self._fail("boot")

    def stream(self, machine_id):
        self.calls.append(("stream", machine_id))
        self._fail("stream")
        return f"remote output {self.secret}"

    def observe(self, machine_id):
        self.calls.append(("observation", machine_id))
        self._fail("observation")

    def report(self, machine_id):
        self.calls.append(("report", machine_id))
        self._fail("report")
        return {
            "schema": "agentos.fly-shard-report.v1",
            "passed": True,
            "evidence": [f"remote evidence {self.secret}"],
        }

    def cleanup(self, machine_id):
        self.calls.append(("cleanup", machine_id))
        self.cleaned.append(machine_id)
        self._fail("cleanup")

    def census_after_run(self):
        self.calls.append(("census", None))
        return {"running": [], "swept": [], "pool": {"size": 0, "members": 0}}


class LocalFake:
    def __init__(self, passed=True, secret=""):
        self.passed = passed
        self.secret = secret
        self.requests = []

    def __call__(self, request: LocalExecutionRequest):
        self.requests.append(request)
        return ShardVerdict(
            request.shard, request.modules, self.passed, "local",
            f"local output {self.secret}", (f"local evidence {self.secret}",))


class _ObservedMachine:
    """Machines API and log reads only; never starts a real process or Machine."""

    def __init__(self, *, passed=True, exit_code=None, fault=None, stopped=False):
        self.passed, self.exit_code, self.fault = passed, exit_code, fault
        self.stopped = stopped
        self.machine = None
        self.calls = []
        self.logs = 0
        self.status_reads = 0

    def http(self, method, url, body, headers):
        self.calls.append((method, url))
        if method == 'GET' and url.endswith('/machines'):
            return 200, json.dumps([self.machine] if self.machine else [])
        if method == 'DELETE' and self.machine:
            self.machine['state'] = 'destroyed'
        if method == 'POST':
            requested = json.loads(body)
            self.machine = {'id': 'owned-machine', 'name': requested['name'],
                            'config': requested['config'], 'state': 'stopped' if self.stopped else 'started'}
        if method == 'GET':
            self.status_reads += 1
            if self.fault == 'transient' and self.status_reads == 1:
                raise TimeoutError('temporary API read failure')
            if self.fault == 'unavailable' and self.logs >= 2:
                raise TimeoutError('API remains unavailable')
            observed = copy.deepcopy(self.machine)
            if self.fault == 'unknown' and self.logs >= 2:
                observed['state'] = 'unknown'
            if self.fault == 'malformed_state' and self.logs >= 2:
                observed['state'] = []
            if self.fault == 'identity' and self.logs >= 2:
                observed['config']['env']['AGENTOS_CANDIDATE_COMMIT'] = 'c' * 40
            if self.exit_code is not None and self.logs >= 6:
                observed.update(state='stopped', events=[{'type': 'exit', 'request': {
                    'exit_event': {'exit_code': self.exit_code}}}])
            return 200, json.dumps(observed)
        return 200, json.dumps(self.machine)

    def run(self, argv, **kwargs):
        self.logs += 1
        if self.fault == 'cancel' and self.logs == 6:
            raise KeyboardInterrupt()
        if self.fault == 'exit' and self.logs == 6:
            raise SystemExit(130)
        if self.fault == 'transient' and self.logs == 1:
            return SimpleNamespace(returncode=1, stdout='', stderr='temporary log read failure')
        if self.fault == 'logs_unavailable' and self.logs >= 3:
            return SimpleNamespace(returncode=1, stdout='', stderr='logs unavailable')
        assert kwargs['timeout'] == 60
        text = 'test work continues'
        if self.fault == 'malformed_report':
            text = FlyCliTransport._REPORT_PREFIX + '{malformed'
        if self.fault == 'invalid_verdict':
            text = FlyCliTransport._REPORT_PREFIX + json.dumps({
                'schema': 'agentos.fly-shard-report.v1', 'passed': 'unknown'})
        if self.fault in ('missing_chunks', 'corrupt_descriptor', 'corrupt_chunks', 'nonstring_evidence'):
            evidence = {'encoding': 'base64-json-v1', 'chunks': 1, 'bytes': 2, 'sha256': 'a' * 64}
            if self.fault == 'corrupt_descriptor':
                evidence['chunks'] = 'invalid'
            if self.fault == 'nonstring_evidence':
                evidence = [17]
            text = FlyCliTransport._REPORT_PREFIX + json.dumps({
                'schema': 'agentos.fly-shard-report.v1', 'passed': True, 'evidence': evidence})
            if self.fault == 'corrupt_chunks':
                text += '\nAGENTOS_FLY_EVIDENCE_CHUNK=' + json.dumps({
                    'sha256': 'a' * 64, 'index': 0, 'data': 'e30='})
        if self.exit_code is None and self.logs >= 7:
            text = FlyCliTransport._REPORT_PREFIX + json.dumps({
                'schema': 'agentos.fly-shard-report.v1', 'passed': self.passed,
                'evidence': [] if self.passed else ['worker-owned proof deadline failed']})
        return SimpleNamespace(returncode=0, stdout=text, stderr='')


class FlyObservationWindowTest(unittest.TestCase):
    def execute(self, machine, *, fallback=True):
        transport = FlyCliTransport(app='agentos-gate', region='sjc', token='secret',
            http=machine.http, run=machine.run, poll_seconds=0, max_observations=2)
        local = LocalFake()
        result = run_fly_gate(config(allow_local_fallback=fallback), [['test_linux']],
                              transport=transport, local_execute=local)
        return result, local

    def test_multiple_windows_wait_for_exact_worker_success_or_failure(self):
        for passed in (True, False):
            with self.subTest(passed=passed):
                machine = _ObservedMachine(passed=passed)
                result, local = self.execute(machine)
                self.assertEqual(result.passed, passed)
                self.assertEqual(machine.logs, 7)
                self.assertGreater(machine.status_reads, machine.logs)
                self.assertEqual([method for method, _ in machine.calls].count('POST'), 1)
                self.assertEqual([method for method, _ in machine.calls].count('DELETE'), 1)
                self.assertEqual(result.reconciliations[0].cleanup_result, 'destroyed')
                self.assertEqual(local.requests, [])
                self.assertEqual(result.fallbacks, [])
                if not passed:
                    self.assertEqual(result.verdicts[0].evidence, ('worker-owned proof deadline failed',))

    def test_lost_report_uses_terminal_exit_after_multiple_windows(self):
        for code in (0, 9):
            with self.subTest(code=code):
                machine = _ObservedMachine(exit_code=code)
                result, local = self.execute(machine)
                self.assertEqual(result.passed, code == 0)
                self.assertEqual(machine.logs, 6)
                self.assertEqual(local.requests, [])
                self.assertEqual(result.reconciliations[0].cleanup_result, 'destroyed')

    def test_transient_log_and_status_reads_recover_without_replay(self):
        machine = _ObservedMachine(fault='transient')
        result, local = self.execute(machine)
        self.assertTrue(result.passed)
        self.assertEqual(local.requests, [])
        self.assertEqual([method for method, _ in machine.calls].count('POST'), 1)

    def test_unobservable_running_work_is_retained_without_fallback_or_destroy(self):
        for fault in ('unknown', 'malformed_state', 'unavailable', 'identity',
                      'logs_unavailable', 'malformed_report', 'invalid_verdict',
                      'missing_chunks', 'corrupt_descriptor', 'corrupt_chunks', 'nonstring_evidence'):
            with self.subTest(fault=fault):
                machine = _ObservedMachine(fault=fault)
                result, local = self.execute(machine)
                self.assertFalse(result.passed)
                self.assertEqual(local.requests, [])
                self.assertEqual(result.fallbacks, [])
                self.assertNotIn('DELETE', [method for method, _ in machine.calls])
                self.assertEqual(result.reconciliations[0].machine_id, 'owned-machine')
                self.assertEqual(result.reconciliations[0].cleanup_result, 'cleanup_failed')
                self.assertTrue(all(not b['retryable'] for b in result.infrastructure_blockers))
                self.assertLess(machine.logs, 7)
                self.assertLess(machine.status_reads, 8)

    def test_bad_report_evidence_does_not_prevent_cleanup_of_observed_terminal_machine(self):
        for fault in ('missing_chunks', 'corrupt_descriptor', 'corrupt_chunks', 'nonstring_evidence'):
            with self.subTest(fault=fault):
                machine = _ObservedMachine(fault=fault, stopped=True)
                result, local = self.execute(machine, fallback=False)
                self.assertFalse(result.passed)
                self.assertEqual(local.requests, [])
                self.assertEqual(result.reconciliations[0].cleanup_result, 'destroyed')
                self.assertEqual([method for method, _ in machine.calls].count('DELETE'), 1)

    def test_explicit_interruption_cleans_owned_machine_and_never_reports_pass(self):
        for fault, error in (('cancel', KeyboardInterrupt), ('exit', SystemExit)):
            machine = _ObservedMachine(fault=fault)
            with self.subTest(fault=fault), self.assertRaises(error):
                self.execute(machine)
            self.assertEqual([method for method, _ in machine.calls].count('POST'), 1)
            self.assertEqual([method for method, _ in machine.calls].count('DELETE'), 1)

    def test_empty_observation_window_is_not_an_infinite_busy_loop(self):
        for invalid in (0, -1, False, 1.5):
            with self.assertRaises(ValueError):
                FlyCliTransport(app='unused', region='unused', token='secret', max_observations=invalid)


class FlyCreateManifestRetryTest(unittest.TestCase):
    """A just-pushed image the registry does not serve yet fails create 400."""

    TOKEN = "FlyV1 sentinel-token-must-not-leak"
    # Recorded Machines API response to a create naming an unserved digest.
    UNKNOWN = (400, json.dumps({"error": "failed to launch VM: unable to resolve image: "
                                "MANIFEST_UNKNOWN: manifest unknown; "
                                "token " + TOKEN}))

    def execute(self, failures):
        machine, posts, sleeps = _ObservedMachine(), [], []

        def http(method, url, body, headers):
            if method == "POST" and url.endswith("/machines"):
                posts.append(url)
                if len(posts) <= failures:
                    return self.UNKNOWN
            return machine.http(method, url, body, headers)

        transport = FlyCliTransport(app="agentos-gate", region="sjc", token=self.TOKEN,
            http=http, run=machine.run, poll_seconds=0, max_observations=2)
        result = run_fly_gate(config(), [["test_linux"]], transport=transport,
                              local_execute=LocalFake(), secret=self.TOKEN,
                              sleep=sleeps.append)
        return result, posts, sleeps

    def test_third_create_attempt_succeeds_and_the_shard_verdict_is_normal(self):
        result, posts, sleeps = self.execute(failures=2)
        self.assertEqual(len(posts), 3)
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertTrue(result.passed)
        self.assertEqual([(v.shard, v.source, v.passed) for v in result.verdicts], [(1, "fly", True)])
        self.assertEqual(result.infrastructure_blockers, [])
        self.assertEqual(result.reconciliations[0].cleanup_result, "destroyed")

    def test_three_unserved_manifests_block_the_shard_with_the_attempt_count(self):
        result, posts, sleeps = self.execute(failures=3)
        self.assertEqual(len(posts), 3)
        self.assertEqual(sleeps, [5.0, 5.0])
        self.assertFalse(result.passed)
        self.assertEqual(result.reconciliations, [])
        [blocker] = result.infrastructure_blockers
        self.assertEqual((blocker["shard"], blocker["reason"], blocker["machine_id"]),
                         (1, "fly_shard_unavailable", None))
        self.assertIn("MANIFEST_UNKNOWN", blocker["detail"])
        self.assertIn("after 3 create attempts", blocker["detail"])
        rendered = receipt_json(result, CANDIDATE)
        self.assertNotIn(self.TOKEN, rendered)
        self.assertNotIn("sentinel-token", rendered)


def config(*, allow_local_fallback=False):
    return FlyGateConfig(
        candidate=CANDIDATE, image=IMAGE, app="agentos-gate", region="sjc",
        allow_local_fallback=allow_local_fallback)


class FlyGatePartitionTest(unittest.TestCase):
    def test_portable_suites_offload_and_seatbelt_coverage_stays_local(self):
        from tools import test_gate
        lanes = test_gate.load_gate_registry().canonical_lanes
        remote, local = dispatch_plan(config(), lanes)
        remote_modules = {name for group in remote for name in group.modules}
        local_modules = {name for group in local for name in group.modules}
        self.assertTrue({"test_service_loop", "test_verification_policy_portable",
                         "test_delivery_binding", "test_remote_lifecycle"}
                        <= remote_modules)
        self.assertTrue({"test_service_loop_macos", "test_verification_policy_bridge",
                         "test_containment_parity", "test_sandbox"} <= local_modules)
        self.assertFalse(remote_modules & local_modules)
        assigned = [name for group in [*remote, *local] for name in group.modules]
        self.assertEqual(len(assigned), len(set(assigned)))
        from tools.release_browser_proof import SESSIONS_CHECK, qualified_selection
        routed, routes = qualified_selection(test_gate.discover_modules())
        self.assertEqual(set(assigned), set(routed) - {SESSIONS_CHECK})
        self.assertEqual({row['requested'] for row in routes},
                         {'test_brain_browser_native', 'test_browser_sessions_native'})

    def test_fixture_refuses_machine_boundary_on_ordinary_linux_host(self):
        from unittest import mock
        from tests import support
        with mock.patch.object(support.sys, "platform", "linux"), \
                mock.patch.object(support.Path, "exists", return_value=False), \
                mock.patch.object(self, "enterContext") as enter:
            with self.assertRaisesRegex(AssertionError, "disposable Fly Machine"):
                support.use_fly_verification_boundary(self)
        enter.assert_not_called()

    def test_fixture_preserves_native_mac_boundary(self):
        from unittest import mock
        from tests import support
        with mock.patch.object(support.sys, "platform", "darwin"), \
                mock.patch.object(self, "enterContext") as enter:
            support.use_fly_verification_boundary(self)
        enter.assert_not_called()

    def test_every_pinned_module_stays_local_and_nonempty_remainder_dispatches(self):
        pinned = sorted(MACOS_PINNED_MODULES)
        shards = [
            [pinned[0], "test_linux_a"],
            pinned[1:4],
            ["test_linux_b", "test_linux_c"],
            pinned[4:],
            [],
        ]

        dispatches, local = dispatch_plan(config(), shards)

        local_modules = {module for request in local for module in request.modules}
        remote_modules = {
            module for dispatch in dispatches for module in dispatch.modules}
        self.assertEqual(local_modules, set(MACOS_PINNED_MODULES))
        self.assertTrue(local_modules.isdisjoint(remote_modules))
        self.assertEqual(
            remote_modules, {"test_linux_a", "test_linux_b", "test_linux_c"})
        self.assertEqual([item.shard for item in dispatches], [1, 3])
        self.assertTrue(all(item.modules for item in dispatches))
        self.assertTrue(all(item.candidate == CANDIDATE for item in dispatches))
        self.assertTrue(all(item.image == IMAGE for item in dispatches))

    # The lane-3 module set that held the 2026-10-07 gate on one Machine for
    # 2,976 s while every other Fly shard finished in minutes.
    SLOW_LANE = ["test_deploy_env", "test_brain_browser", "test_browser_http_native",
                 "test_engine_slots_resolution", "test_routing_decision",
                 "test_brain_transport_failover", "test_brain_maintenance_native"]

    def test_weighted_packing_puts_two_heavy_modules_on_different_shards(self):
        weighted = replace(config(), module_weights={
            "test_browser_http_native": 1200, "test_brain_maintenance_native": 700})
        dispatches, _ = dispatch_plan(weighted, [self.SLOW_LANE, ["test_light"]])
        holders = {module: item.shard for item in dispatches for module in item.modules}
        self.assertNotEqual(holders["test_browser_http_native"],
                            holders["test_brain_maintenance_native"])
        self.assertEqual(sorted(holders), sorted([*self.SLOW_LANE, "test_light"]))
        # One Machine per calibrated lane with eligible work, as before.
        self.assertEqual([item.shard for item in dispatches], [1, 2])

    def test_partial_gate_on_one_lane_borrows_spare_lanes_for_heavy_work(self):
        weighted = replace(config(), module_weights={
            "test_browser_http_native": 2300, "test_brain_maintenance_native": 670})
        lanes = [[], [], self.SLOW_LANE] + [[] for _ in range(7)]
        dispatches, _ = dispatch_plan(weighted, lanes)
        self.assertEqual([item.shard for item in dispatches], [1, 3])
        self.assertEqual(dispatches[0].modules, ("test_browser_http_native",))
        # Light work never adds a Machine beyond its calibrated lanes.
        light, _ = dispatch_plan(config(), [["test_a", "test_b"], [], ["test_c"]])
        self.assertEqual([item.shard for item in light], [1, 3])

    def test_unweighted_native_modules_still_spread_across_shards(self):
        dispatches, _ = dispatch_plan(
            config(), [self.SLOW_LANE, ["test_light"], ["test_other"]])
        native = [[m for m in item.modules if m.endswith("_native")] for item in dispatches]
        self.assertEqual(sorted(len(group) for group in native), [0, 1, 1])

    def test_packing_is_deterministic_for_one_module_set_and_weights(self):
        lanes = [self.SLOW_LANE, ["test_b", "test_a"], ["test_c"]]
        weights = {"test_browser_http_native": 1200, "test_b": 30}
        first = dispatch_plan(replace(config(), module_weights=weights), lanes)[0]
        again = dispatch_plan(replace(config(), module_weights=dict(weights)),
                              [list(reversed(lane)) for lane in lanes])[0]
        self.assertEqual([(d.shard, d.modules, d.machine_name) for d in first],
                         [(d.shard, d.modules, d.machine_name) for d in again])

    def test_unlisted_module_gets_default_and_native_default_is_heavier(self):
        weights = {"test_listed": 42.5}
        self.assertEqual(module_weight("tests.test_listed", weights, frozenset()), 42.5)
        self.assertEqual(module_weight("test_unlisted", weights, frozenset()),
                         DEFAULT_MODULE_WEIGHT_SECONDS)
        self.assertEqual(module_weight("test_unlisted_native", weights, frozenset()),
                         NATIVE_MODULE_WEIGHT_SECONDS)
        self.assertEqual(module_weight("test_uses_cluster", weights,
                                       frozenset({"test_uses_cluster"})),
                         NATIVE_MODULE_WEIGHT_SECONDS)
        self.assertGreater(NATIVE_MODULE_WEIGHT_SECONDS, DEFAULT_MODULE_WEIGHT_SECONDS)
        self.assertEqual(module_weight("test_listed_native", {"test_listed_native": 3},
                                       frozenset()), 3.0)

    def test_native_case_users_are_detected_from_the_tests_tree(self):
        from tools import test_gate
        native = test_gate.native_test_modules()
        self.assertTrue({"test_browser_http_native", "test_brain_maintenance_native",
                         "test_remote_lifecycle"} <= native)
        self.assertNotIn("test_fly_gate_unit", native)

    def test_manifest_weights_name_real_modules_and_reject_bad_values(self):
        from tools import test_gate
        registry = test_gate.load_gate_registry()
        weights = registry.fly_module_weights
        self.assertGreater(weights["test_browser_http_native"],
                           DEFAULT_MODULE_WEIGHT_SECONDS)
        self.assertLessEqual(set(weights), set(test_gate.discover_modules()))
        for bad in ([], {"test_x": 0}, {"test_x": -1}, {"test_x": True},
                    {"test_x": "9"}, {"": 5}, {"test_x": float("inf")}):
            with self.subTest(bad=bad), self.assertRaisesRegex(
                    RuntimeError, "fly_module_weights_seconds"):
                test_gate._validate_gate_manifest({
                    "canonical_lanes": [["test_x"]], "hermetic_modules": [],
                    "fly_module_weights_seconds": bad}, Path("manifest"))
        self.assertEqual(dict(test_gate._validate_gate_manifest({
            "canonical_lanes": [["test_x"]], "hermetic_modules": []},
            Path("manifest")).fly_module_weights), {})

    def test_run_gate_hands_manifest_weights_and_native_set_to_the_fly_plan(self):
        from unittest import mock
        from tools import test_gate
        with mock.patch.object(test_gate, "_run_offloaded_gate", return_value=0) as offload, \
                mock.patch.object(test_gate, "requires_calibration", return_value=True):
            self.assertEqual(test_gate.run_gate(fly_config=config(), fly_token="token"), 0)
        handed = offload.call_args.kwargs["config"]
        self.assertEqual(dict(handed.module_weights),
                         dict(test_gate.load_gate_registry().fly_module_weights))
        self.assertIn("test_remote_lifecycle", handed.native_modules)

    def test_canonical_plan_keeps_machine_count_and_separates_heavy_natives(self):
        from tools import test_gate
        registry = test_gate.load_gate_registry()
        lanes = registry.canonical_lanes
        weighted = replace(config(), module_weights=registry.fly_module_weights,
                           native_modules=test_gate.native_test_modules())
        before, local_before = dispatch_plan(config(), lanes)
        after, local_after = dispatch_plan(weighted, lanes)
        self.assertEqual(len(after), len(before))
        self.assertEqual(local_after, local_before)
        self.assertEqual(sorted(m for d in after for m in d.modules),
                         sorted(m for d in before for m in d.modules))
        holders = {module: item.shard for item in after for module in item.modules}
        heavy = ["test_browser_http_native", "test_brain_maintenance_native",
                 "test_brain_landing_native", "test_brain_semantic_recovery_native"]
        self.assertEqual(len({holders[name] for name in heavy}), len(heavy))

    def test_dispatch_is_digest_and_candidate_bound_with_token_free_command(self):
        secret = "FlyV1 mission-token-contents"
        dispatches, _ = dispatch_plan(config(), [["test_linux"]])
        dispatch = dispatches[0]
        rendered = json.dumps({
            "command": dispatch.machine_config["init"]["cmd"],
            "config": dispatch.machine_config,
            "description": dispatch.__dict__,
        }, sort_keys=True, default=str)

        self.assertNotIn(secret, rendered)
        self.assertIn(CANDIDATE, rendered)
        self.assertIn(IMAGE, rendered)
        self.assertEqual(
            dispatch.machine_config["env"]["AGENTOS_CANDIDATE_COMMIT"],
            CANDIDATE)


class FlyGateMachineSizeTest(unittest.TestCase):
    def test_gate_shards_run_on_performance_cpus(self):
        from agentos.runner.fly_gate import describe_dispatch
        dispatch = describe_dispatch(config(), 1, ["test_linux"])
        guest = dispatch.machine_config["guest"]
        self.assertEqual(guest, {"cpu_kind": "performance", "cpus": 2, "memory_mb": 4096})


class FlyGateUploadedOutputTest(unittest.TestCase):
    def test_uploaded_output_replaces_the_log_window_and_is_redacted(self):
        class Uploading(FakeTransport):
            def full_output(self, machine_id):
                return f"FAIL: a\nFAIL: b\ntoken {self.secret}\n"

        transport = Uploading(secret="private-token")
        result = run_fly_gate(config(), [["test_linux"]], transport=transport,
                              local_execute=LocalFake(), secret="private-token")
        self.assertTrue(result.passed)
        verdict = result.verdicts[0]
        self.assertEqual(verdict.output, "FAIL: a\nFAIL: b\ntoken [REDACTED]\n")
        self.assertEqual(verdict.output_channel, OUTPUT_CHANNEL_UPLOAD)
        self.assertEqual(result.attempts[0]["output_channel"], OUTPUT_CHANNEL_UPLOAD)
        receipt = json.loads(receipt_json(result, CANDIDATE))
        self.assertEqual(receipt["verdicts"][0]["output_channel"], OUTPUT_CHANNEL_UPLOAD)
        self.assertNotIn("private-token", receipt_json(result, CANDIDATE))

    def test_missing_failed_or_absent_upload_keeps_the_machine_log(self):
        def absent(machine_id):
            return None

        def broken(machine_id):
            raise OSError("receiver closed")

        def not_text(machine_id):
            return 17

        for name, fetch in (("absent", absent), ("broken", broken), ("not_text", not_text), ("no_method", None)):
            with self.subTest(name=name):
                transport = FakeTransport()
                if fetch is not None:
                    transport.full_output = fetch
                result = run_fly_gate(config(), [["test_linux"]], transport=transport,
                                      local_execute=LocalFake())
                self.assertTrue(result.passed)
                self.assertEqual(result.verdicts[0].output, "remote output ")
                self.assertEqual(result.verdicts[0].output_channel, OUTPUT_CHANNEL_LOG)
                self.assertEqual(result.attempts[0]["output_channel"], OUTPUT_CHANNEL_LOG)

    def test_transport_hands_the_machine_its_upload_url_and_collects_the_output(self):
        class FakeReceiver:
            def __init__(self):
                self.outputs = {}

            def url_for(self, shard):
                return f"http://[2001:db8::7]:4321/route/{shard}"

            def output(self, shard):
                return self.outputs.get(shard)

        machine = _ObservedMachine()
        receiver = FakeReceiver()
        transport = FlyCliTransport(app="agentos-gate", region="sjc", token="secret-token",
                                    run=machine.run, http=machine.http, poll_seconds=0,
                                    output_receiver=receiver)
        dispatch, _ = dispatch_plan(config(), [["test_linux"]])
        machine_id = transport.create(dispatch[0])
        self.assertEqual(machine.machine["config"]["env"][SHARD_OUTPUT_URL_VAR],
                         "http://[2001:db8::7]:4321/route/1")
        self.assertNotIn(SHARD_OUTPUT_URL_VAR, dispatch[0].machine_config["env"])
        self.assertIsNone(transport.full_output(machine_id))
        receiver.outputs[1] = "FAIL: one\nsecret-token\nFAIL: two\n"
        self.assertEqual(transport.full_output(machine_id), "FAIL: one\n[REDACTED]\nFAIL: two\n")
        self.assertIsNone(transport.full_output("unknown-machine"))
        # The status read still accepts the Machine: the URL is part of its identity.
        self.assertEqual(transport._status(machine_id), "started")
        bare = FlyCliTransport(app="agentos-gate", region="sjc", token="secret-token",
                               run=machine.run, http=machine.http, poll_seconds=0)
        self.assertIsNone(bare.full_output(bare.create(dispatch[0])))
        self.assertNotIn(SHARD_OUTPUT_URL_VAR, machine.machine["config"]["env"])


class FlyGateFallbackTest(unittest.TestCase):
    def test_required_remote_failure_never_runs_linux_work_locally(self):
        for stage in ("create", "boot", "stream", "observation", "report", "cleanup"):
            local = LocalFake()
            transport = FakeTransport(fail_stage=stage, secret="private-token")
            result = run_fly_gate(config(), [["test_linux", "test_containment_parity"]],
                transport=transport, local_execute=local, secret="private-token")
            self.assertFalse(result.passed, stage)
            self.assertEqual([r.modules for r in local.requests], [("test_containment_parity",)])
            self.assertFalse(result.fallbacks)
            self.assertTrue(result.infrastructure_blockers)
            self.assertEqual(result.infrastructure_blockers[0]["retryable"], stage != "cleanup")
            self.assertNotIn("private-token", receipt_json(result, CANDIDATE))
            self.assertEqual(transport.cleaned, ["machine-1"])

    def test_unknown_create_never_authorizes_automatic_retry(self):
        transport = FakeTransport()
        def unknown(dispatch):
            raise InfrastructureFailure("create", "lost response")
        transport.create = unknown
        result = run_fly_gate(config(), [["test_linux"]], transport=transport,
                              local_execute=LocalFake())
        self.assertFalse(result.passed)
        self.assertFalse(result.infrastructure_blockers[0]["retryable"])
        self.assertTrue(result.infrastructure_blockers[0]["machine_name"])

    def test_other_create_errors_are_never_retried(self):
        transport, sleeps = FakeTransport(), []
        def refused(dispatch):
            transport.calls.append(("create", dispatch))
            raise RuntimeError("Machines API 422: invalid guest")
        transport.create = refused
        result = run_fly_gate(config(), [["test_linux"]], transport=transport,
                              local_execute=LocalFake(), sleep=sleeps.append)
        self.assertEqual([name for name, _ in transport.calls].count("create"), 1)
        self.assertEqual(sleeps, [])
        self.assertNotIn("detail", result.infrastructure_blockers[0])

    def test_terminal_cleanup_observation_is_read_only_and_exact(self):
        for status, body, expected in [(404, '{}', True), (200, '{"state":"destroyed"}', True),
                (200, '{"state":"stopped"}', False), (403, '{}', False), (200, 'bad', False)]:
            calls = []
            def http(method, url, payload, headers):
                calls.append((method, url, payload))
                return status, body
            transport = FlyCliTransport(app='recorded-app', region='', token='secret', http=http)
            self.assertEqual(transport.cleanup_observed('recorded-id'), expected)
            self.assertEqual(calls, [('GET', 'https://api.machines.dev/v1/apps/recorded-app/machines/recorded-id', None)])
            self.assertFalse(transport.cleanup_observed('../other'))

    def test_each_infrastructure_stage_requests_local_execution_with_reason(self):
        for stage in ("create", "boot", "stream", "observation", "report"):
            with self.subTest(stage=stage):
                local = LocalFake(passed=False)
                result = run_fly_gate(
                    config(allow_local_fallback=True), [["test_linux"]],
                    transport=FakeTransport(fail_stage=stage),
                    local_execute=local)

                self.assertFalse(result.passed)
                self.assertEqual(len(local.requests), 1)
                self.assertEqual(local.requests[0].modules, ("test_linux",))
                self.assertIn(stage, local.requests[0].reason)
                self.assertEqual(result.fallbacks, local.requests)
                self.assertEqual(result.verdicts[0].source, "local")

    def test_local_rerun_may_pass_but_is_never_a_synthetic_remote_pass(self):
        local = LocalFake(passed=True)
        result = run_fly_gate(
            config(allow_local_fallback=True), [["test_linux"]],
            transport=FakeTransport(fail_stage="boot"), local_execute=local)

        self.assertTrue(result.passed)
        self.assertEqual(len(result.fallbacks), 1)
        self.assertEqual([item.source for item in result.verdicts], ["local"])

    def test_remote_test_failure_remains_red_without_local_rerun(self):
        transport = FakeTransport()
        transport.report = lambda machine_id: {
            "schema": "agentos.fly-shard-report.v1",
            "passed": False,
            "evidence": ["tests.test_linux.Case.test_red"],
        }
        local = LocalFake()

        result = run_fly_gate(
            config(), [["test_linux"]], transport=transport,
            local_execute=local)

        self.assertFalse(result.passed)
        self.assertEqual(result.fallbacks, [])
        self.assertEqual(local.requests, [])
        self.assertEqual(result.verdicts[0].source, "fly")
        self.assertFalse(result.verdicts[0].passed)


class FlyGateReconciliationTest(unittest.TestCase):
    def test_all_remote_machines_launch_before_local_parity_runs(self):
        transport = FakeTransport()
        observed_at_local = []

        def local_execute(request):
            observed_at_local.append(tuple(transport.created))
            return ShardVerdict(
                request.shard, request.modules, True, "local")

        result = run_fly_gate(
            config(),
            [["test_linux_a", "test_containment_parity"], ["test_linux_b"]],
            transport=transport, local_execute=local_execute)

        self.assertTrue(result.passed)
        self.assertEqual(observed_at_local, [("machine-1", "machine-2")])
        self.assertEqual(transport.cleaned, ["machine-1", "machine-2"])

    def test_local_parity_groups_execute_concurrently(self):
        barrier = threading.Barrier(2)
        thread_ids = set()
        lock = threading.Lock()

        def local_execute(request):
            with lock:
                thread_ids.add(threading.get_ident())
            barrier.wait(timeout=2)
            return ShardVerdict(
                request.shard, request.modules, True, "local")

        result = run_fly_gate(
            config(), [["test_containment_parity"], ["test_sandbox"]],
            transport=FakeTransport(), local_execute=local_execute)

        self.assertTrue(result.passed)
        self.assertEqual(len(thread_ids), 2)
        self.assertEqual([item.shard for item in result.verdicts], [1, 2])

    def test_every_created_machine_gets_terminal_cleanup_bookkeeping(self):
        for stage in (None, "create", "boot", "stream", "observation", "report"):
            with self.subTest(stage=stage):
                transport = FakeTransport(fail_stage=stage)
                result = run_fly_gate(
                    config(), [["test_linux"]], transport=transport,
                    local_execute=LocalFake())

                self.assertEqual(transport.created, ["machine-1"])
                self.assertEqual(transport.cleaned, ["machine-1"])
                self.assertEqual(len(result.reconciliations), 1)
                record = result.reconciliations[0]
                self.assertEqual(record.machine_id, "machine-1")
                self.assertEqual(record.cleanup_result, "destroyed")

    def test_cleanup_failure_is_a_terminal_reconciliation_result(self):
        result = run_fly_gate(
            config(), [["test_linux"]],
            transport=FakeTransport(fail_stage="cleanup"),
            local_execute=LocalFake())

        self.assertFalse(result.passed)
        self.assertEqual(
            result.reconciliations[0].cleanup_result, "cleanup_failed")
        self.assertIn("cleanup", result.reconciliations[0].cleanup_detail)


class FlyGateMacosAdvisoryTest(unittest.TestCase):
    """Owner ruling 2026-11-16: a red macOS group never blocks the verdict."""

    def _run(self, *, macos_passed, linux_passed=True):
        transport = FakeTransport()
        if not linux_passed:
            transport.report = lambda machine_id: {
                "schema": "agentos.fly-shard-report.v1", "passed": False,
                "evidence": ["tests.test_linux.Case.test_red"]}

        def local_execute(request):
            return ShardVerdict(request.shard, request.modules, macos_passed, "remote_macos",
                                "mac output", () if macos_passed else ("tests.test_containment_parity.T.test_red",))
        return run_fly_gate(config(), [["test_linux", "test_containment_parity"]],
                            transport=transport, local_execute=local_execute)

    @mock.patch('agentos.runner.fly_gate.MACOS_RESULTS_ADVISORY', True)  # advisory mode
    def test_red_macos_group_is_advisory_and_recorded(self):
        result = self._run(macos_passed=False)
        self.assertTrue(result.passed)
        receipt = json.loads(receipt_json(result, CANDIDATE))
        self.assertEqual(receipt["macos_advisory"],
                         [{"shard": 1, "modules": ["test_containment_parity"], "source": "remote_macos"}])
        self.assertFalse(next(v for v in result.verdicts if v.source == "remote_macos").passed)

    def test_red_linux_shard_stays_red_beside_an_advisory_macos_group(self):
        self.assertFalse(self._run(macos_passed=False, linux_passed=False).passed)
        self.assertFalse(self._run(macos_passed=True, linux_passed=False).passed)

    def test_switch_off_makes_a_red_macos_group_block_again(self):
        from unittest import mock
        from agentos.runner import fly_gate
        with mock.patch.object(fly_gate, "MACOS_RESULTS_ADVISORY", False):
            result = self._run(macos_passed=False)
            self.assertEqual(result.receipt(CANDIDATE)["macos_advisory"], [])
        self.assertFalse(result.passed)


class FlyGateTokenHygieneTest(unittest.TestCase):
    def test_token_is_redacted_from_output_evidence_fallback_and_receipt(self):
        secret = "FlyV1 super-secret-token"
        result = run_fly_gate(
            config(allow_local_fallback=True), [["test_linux"]],
            transport=FakeTransport(fail_stage="report", secret=secret),
            local_execute=LocalFake(secret=secret), secret=secret)

        rendered = receipt_json(result, CANDIDATE)
        self.assertNotIn(secret, rendered)
        self.assertIn("[REDACTED]", rendered)
        self.assertNotIn(secret, result.verdicts[0].output)
        self.assertNotIn(secret, "".join(result.verdicts[0].evidence))
        self.assertNotIn(secret, result.fallbacks[0].reason)

    def test_cli_transport_keeps_token_out_of_machine_configuration(self):
        secret = "FlyV1 argv-must-not-contain-this"
        requests = []

        def http(method, url, body, headers):
            requests.append((method, url, body, headers))
            return 200, '{"id":"machine-1","state":"created"}'

        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token=secret, http=http)
        dispatch = dispatch_plan(config(), [["test_linux"]])[0][0]
        machine_id = transport.create(dispatch)

        self.assertEqual(machine_id, "machine-1")
        method, url, body, headers = requests[0]
        self.assertEqual(method, "POST")
        self.assertIn("/apps/agentos-gate/machines", url)
        payload = json.loads(body)
        # The token travels only as the Authorization header, never inside
        # the Machine name, region, or configuration Fly persists.
        self.assertEqual(headers["Authorization"], f"Bearer {secret}")
        self.assertNotIn(secret, json.dumps(payload))
        self.assertEqual(payload["name"], dispatch.machine_name)
        self.assertEqual(payload["region"], "sjc")
        self.assertEqual(payload["config"], dispatch.machine_config)

    def test_cli_transport_cleanup_force_destroys_via_api(self):
        secret = "FlyV1 cleanup-token"
        requests = []

        def http(method, url, body, headers):
            requests.append((method, url))
            return 200, '{"ok":true}'

        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token=secret, http=http)
        transport.cleanup("machine-9")
        self.assertEqual(
            requests, [("DELETE",
                        "https://api.machines.dev/v1/apps/agentos-gate"
                        "/machines/machine-9?force=true")])

    def test_cli_transport_cleanup_retries_a_lost_api_response(self):
        requests = []

        def http(method, url, body, headers):
            requests.append((method, url))
            if len(requests) == 1:
                raise TimeoutError("Machines API timed out")
            return 200, '{"ok":true}'

        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token="FlyV1 t",
            http=http, poll_seconds=0.0)
        transport.cleanup("machine-9")

        self.assertEqual(len(requests), 2)

    def test_cli_transport_cleanup_accepts_already_destroyed_machine(self):
        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token="FlyV1 t",
            http=lambda *args: (404, '{"error":"not found"}'),
            poll_seconds=0.0)

        transport.cleanup("machine-9")

    def test_cli_transport_cleanup_remains_red_after_bounded_retries(self):
        attempts = []

        def http(*args):
            attempts.append(1)
            raise TimeoutError("Machines API remains unavailable")

        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token="FlyV1 t",
            http=http, poll_seconds=0.0)

        with self.assertRaisesRegex(RuntimeError, "remains unavailable"):
            transport.cleanup("machine-9")
        self.assertEqual(len(attempts), 3)

    def test_cli_transport_report_falls_back_to_recorded_exit_code(self):
        """A lost log report resolves from the Machines API exit event."""
        for exit_code, expect_pass in ((0, True), (5, False)):
            def http(method, url, body, headers, _code=exit_code):
                return 200, json.dumps({
                    "id": "machine-3", "state": "stopped",
                    "events": [{"type": "exit", "request": {"exit_event": {
                        "exit_code": _code}}}],
                })

            def run(argv, **kwargs):
                return SimpleNamespace(
                    args=argv, returncode=0, stdout="no report here",
                    stderr="")

            transport = FlyCliTransport(
                app="agentos-gate", region="sjc", token="FlyV1 t",
                run=run, http=http, poll_seconds=0.0)
            output = transport.stream("machine-3")
            report = transport.report("machine-3")
            self.assertEqual(report["passed"], expect_pass)
            self.assertIn("agentos.fly-shard-report.v1", output)

    def test_create_replaces_a_resting_twin_left_by_an_earlier_run(self):
        dispatch = dispatch_plan(config(), [["test_linux"]])[0][0]
        calls = []
        state = {"twin": "stopped", "posts": 0}

        def http(method, url, body, headers):
            calls.append((method, url.rsplit("/apps/agentos-gate", 1)[1]))
            if method == "POST":
                state["posts"] += 1
                if state["posts"] == 1:
                    return 409, ('{"error":"already_exists: unique machine name violation, '
                                 f'machine ID old-1 already exists with name \\"{dispatch.machine_name}\\""}}')
                return 200, '{"id":"new-1","state":"created"}'
            if method == "GET":
                return 200, json.dumps({"name": dispatch.machine_name, "state": state["twin"]})
            return 200, "{}"

        transport = FlyCliTransport(app="agentos-gate", region="sjc", token="FlyV1 t",
                                    http=http, poll_seconds=0.0)
        self.assertEqual(transport.create(dispatch), "new-1")
        self.assertIn(("DELETE", "/machines/old-1?force=true"), calls)

        # A running twin belongs to a live run: leave it and fail the create.
        calls.clear()
        state.update(twin="started", posts=0)
        with self.assertRaises(RuntimeError):
            transport.create(dispatch)
        self.assertNotIn("DELETE", [method for method, _ in calls])

    def test_cli_transport_create_failure_is_infrastructure_failure(self):
        transport = FlyCliTransport(
            app="agentos-gate", region="sjc", token="FlyV1 t",
            http=lambda *args: (200, '{"no_id": true}'))
        dispatch = dispatch_plan(config(), [["test_linux"]])[0][0]
        with self.assertRaises(InfrastructureFailure):
            transport.create(dispatch)


if __name__ == "__main__":
    unittest.main()


def timing_sample(modules, source='fly', platform='linux'):
    return {'schema': 'agentos.gate-timing.v1', 'complete': True,
        'reason': None, 'identity': {'candidate': CANDIDATE, 'tree': 'c' * 40,
            'manifest_digest': 'd' * 64, 'requested_modules': modules,
            'source': source, 'platform': platform,
            'python': {'implementation': 'CPython', 'version': '3.13.2'},
            'hardware': {'machine': 'x86_64', 'cpu_count': 2}},
        'elapsed_seconds': 7.0, 'overhead_seconds': 1.0,
        'modules': [{'module': 'tests.' + modules[0],
                     'loading_seconds': 2.0, 'execution_seconds': 4.0}]}



class FlyTimingTests(unittest.TestCase):
    def test_terminal_report_bounds_escaped_evidence_without_changing_red(self):
        import io
        from unittest import mock
        from tools import test_gate as gate
        verdict = ShardVerdict(1, ('test_linux',), False, 'fly',
                               evidence=('\U0001f600' * 250,) * 100)
        output = io.StringIO()
        with mock.patch.object(gate, '_execute_module_group', return_value=verdict), \
                mock.patch('sys.stdout', output):
            self.assertEqual(gate.run_fly_worker(modules=['test_linux']), 1)
        line = output.getvalue().splitlines()[-1]
        payload = line.removeprefix(gate.FLY_REPORT_PREFIX)
        self.assertLessEqual(len(payload.encode()), gate.FLY_REPORT_MAX_BYTES)
        report = json.loads(payload)
        self.assertFalse(report['passed'])
        self.assertFalse(report['timing']['complete'])

    def test_lossless_failure_ids_and_missing_chunk_rejection(self):
        import io
        from unittest import mock
        from tools import test_gate as gate
        from agentos.runner.fly_gate import FLY_EVIDENCE_PREFIX, _remote_verdict
        dispatch = dispatch_plan(config(), [['test_linux']])[0][0]
        # More than eight IDs, long IDs, escaped unicode and a single ID that
        # cannot fit in one transport unit. Duplicated IDs also stay ordered.
        for ids in ([f'tests.test_linux.Case.test_{i}_' + 'x' * 300 for i in range(19)],
                    ['tests.test_linux.Case.' + '\U0001f600' * 4000] * 2,
                    ['tests.test_linux.Case.' + 'x' * 15750]):
            worker = ShardVerdict(1, ('test_linux',), False, 'fly', evidence=tuple(ids))
            output = io.StringIO()
            with mock.patch.object(gate, '_execute_module_group', return_value=worker), \
                    mock.patch('sys.stdout', output):
                self.assertEqual(gate.run_fly_worker(modules=['test_linux']), 1)
            lines = output.getvalue().splitlines()
            for line in lines:
                self.assertLessEqual(len(line.encode()) + 1, gate.FLY_REPORT_MAX_BYTES)
            parser = FlyCliTransport(app='app', region='sjc', token='secret')
            parser._output['machine'] = output.getvalue()
            report = parser.report('machine')
            verdict = _remote_verdict(dispatch, report, '', '')
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.evidence, tuple(ids))
            chunks = [line for line in lines if line.startswith(FLY_EVIDENCE_PREFIX)]
            if chunks:
                missing = json.loads(chunks[0].removeprefix(FLY_EVIDENCE_PREFIX))['index']
                parser._output['machine'] = '\n'.join(line for line in lines
                    if not line.startswith(FLY_EVIDENCE_PREFIX)
                    or json.loads(line.removeprefix(FLY_EVIDENCE_PREFIX))['index'] != missing)
                with self.assertRaisesRegex(InfrastructureFailure, 'incomplete'):
                    parser.report('machine')

    def test_ten_lane_artifacts_fit_the_actual_operator_reader(self):
        import copy
        import io
        import tempfile
        from pathlib import Path
        from unittest import mock
        from agentos.brain_gate import project_verdict
        from agentos.service import MissionService
        from agentos.runner.fly_gate import FlyGateResult
        from tests.test_gate import _padded_popen
        from tools import test_gate as gate
        lanes = gate.load_gate_registry().canonical_lanes
        self.assertEqual(len(lanes), 10)
        bound = FlyGateConfig(CANDIDATE, IMAGE, 'app', 'sjc', 'c' * 40, 'd' * 64)
        remote, local = dispatch_plan(bound, lanes)
        fixtures = {
            'long_ids': [f'{i:03d}_' + 'x' * 300 + '\\"😀' for i in range(100)],
            '4000_emoji_id': ['😀' * 4000],
            '6000_emoji_id': ['😀' * 6000],
            'transport_output': ['short'],
            'short_ids': ['one', 'two'],
        }
        for offloaded in (False, True):
            groups = ([(d.shard, d.modules, 'fly') for d in remote] +
                      [(r.shard, r.modules, 'local_macos') for r in local] if offloaded else
                      [(n, tuple(m), 'local') for n, m in enumerate(lanes, 1)])
            for name, suffixes in fixtures.items():
                with self.subTest(offloaded=offloaded, fixture=name), \
                        tempfile.TemporaryDirectory() as directory, \
                        mock.patch('sys.stderr', io.StringIO()), mock.patch('sys.stdout', io.StringIO()):
                    result = FlyGateResult(passed=False)
                    module = groups[0][1][0]
                    failing_ids = [f'tests.{module}.Case.test_{suffix}' for suffix in suffixes]
                    output = ''.join(f'FAIL: test_red ({test})\ntraceback\n' for test in failing_ids)
                    noise = '😀' * 4000 if name == 'transport_output' else ''
                    for index, (n, modules, source) in enumerate(groups):
                        sample = copy.deepcopy(timing_sample(list(modules), source,
                            'darwin' if source == 'local_macos' else 'linux'))
                        sample['modules'] = [{'module': 'tests.' + m,
                            'loading_seconds': 2.0, 'execution_seconds': 4.0} for m in modules]
                        sample['elapsed_seconds'] = 1.0 + len(modules) * 6.0
                        identifier = f'run:{source}:{n}'
                        result.verdicts.append(ShardVerdict(n, modules, index != 0, source,
                            output=output + noise, evidence=() if index else tuple(failing_ids),
                            timing=sample, group_id=identifier))
                        result.attempts.append({'group_id': identifier, 'attempt': 1,
                            'source': source, 'timing': sample, 'modules': list(modules)})
                    if noise:
                        result.fallbacks.append(LocalExecutionRequest(groups[0][0], groups[0][1], noise))
                    path = Path(directory) / 'verdict.json'
                    if offloaded:
                        # The parity groups are faked as already run on a Mac, so the
                        # Linux fail-closed Mac check must not pre-empt the reader.
                        with mock.patch('agentos.runner.fly_gate.run_fly_gate', return_value=result), \
                                mock.patch('agentos.runner.fly_gate.FlyCliTransport'), \
                                mock.patch.object(gate.platform, 'system', return_value='Darwin'):
                            code = gate._run_offloaded_gate(config=bound, token='',
                                shards=lanes, python='unused', verdict_path=path)
                    else:
                        popen, _ = _padded_popen([{'returncode': 1, 'output': output + noise}], 10)
                        samples = [item['timing'] for item in result.attempts]
                        with mock.patch.object(gate, '_read_measurement', side_effect=samples):
                            code = gate.run_gate(modules=[m for lane in lanes for m in lane],
                                lane_map=lanes, popen=popen, verdict_path=path)
                    self.assertEqual(code, 1)
                    self.assertLessEqual(path.stat().st_size, 65536)
                    payload = MissionService._bounded_json(path)
                    self.assertIsNotNone(payload)
                    self.assertFalse(payload['passed'])
                    retained = payload['failing_tests']
                    self.assertEqual(payload['total_failing_count'], len(failing_ids))
                    self.assertEqual(retained, [test for test in failing_ids if test in retained])
                    self.assertEqual([row['test'] for row in payload['failures']], retained)
                    for row in payload['failures']:
                        self.assertEqual(set(row), {'module', 'test', 'evidence'})
                        self.assertTrue(all(isinstance(value, str) and value for value in row.values()))
                    self.assertEqual(payload['complete'], len(retained) == len(failing_ids))
                    if name in ('short_ids', 'transport_output'):
                        self.assertEqual(retained, failing_ids)
                        self.assertTrue(project_verdict(payload, evidence_root=path.parent)['complete'])
                        if any(row['evidence'] == 'See diagnostics_artifact' for row in payload['failures']):
                            self.assertFalse(project_verdict(payload)['complete'])
                    if name == 'long_ids':
                        self.assertGreater(len(retained), 0)
                        self.assertLess(len(retained), len(failing_ids))
                    if not payload['complete']:
                        self.assertEqual(payload['incomplete_reason'], 'inline_failure_evidence_overflow')
                        # No omitted bundle can be added intact within the limit.
                        for test in set(failing_ids) - set(retained):
                            trial = copy.deepcopy(payload)
                            trial['failing_tests'].append(test)
                            trial['failures'].append({'module': module, 'test': test,
                                                      'evidence': 'See diagnostics_artifact'})
                            self.assertGreater(len((json.dumps(trial, sort_keys=True,
                                separators=(',', ':')) + '\n').encode()), 65536)
                        # A writer-marked incomplete verdict must not become
                        # complete in the Brain projection merely because its
                        # retained subset of rows is internally consistent.
                        projected = project_verdict(payload)
                        self.assertFalse(projected['complete'])
                        self.assertEqual(projected['failures'], [])
                        self.assertEqual(
                            projected['diagnostics_artifact'], payload['diagnostics_artifact'])
                        self.assertEqual(
                            projected['diagnostics_sha256'], payload['diagnostics_sha256'])
                    if 'diagnostics_artifact' in payload:
                        diagnostics = json.loads(Path(payload['diagnostics_artifact']).read_text())
                        self.assertEqual(diagnostics['failing_tests'], failing_ids)
                        self.assertEqual([row['test'] for row in diagnostics['failures']], failing_ids)
                        if not offloaded:
                            self.assertEqual(diagnostics['failures'], gate._failure_evidence(output + noise, [module]))
                    else:
                        self.assertTrue(payload['complete'])
                    self.assertTrue(all('timing' not in status for status in payload['shard_status']))
                    artifact = Path(payload['timing']['artifact'])
                    import hashlib
                    self.assertEqual(payload['timing']['sha256'], hashlib.sha256(artifact.read_bytes()).hexdigest())
                    details = json.loads(artifact.read_text())
                    self.assertEqual(len(details['groups']), len(groups))
                    for group in details['groups']:
                        self.assertEqual(group['timing']['identity']['candidate'], CANDIDATE)
                        self.assertTrue(group['timing']['complete'])

    def test_verdict_selection_precedes_sidecar_publication(self):
        import io
        import tempfile
        from pathlib import Path
        from unittest import mock
        from tools import test_gate as gate
        for huge in (False, True):
            with self.subTest(huge=huge), tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / 'verdict.json'
                test = 'tests.test_linux.Case.' + ('😀' * 6000 if huge else 'short')
                events = []
                dumps, write_bytes, replace = json.dumps, Path.write_bytes, gate.os.replace
                def encode(value, *args, **kwargs):
                    payload = dumps(value, *args, **kwargs)
                    if isinstance(value, dict) and value.get('schema') == gate.GATE_VERDICT_SCHEMA:
                        events.append(('encode', len((payload + '\n').encode()), value['complete']))
                    return payload
                def write(target, payload):
                    events.append(('write', target.name))
                    return write_bytes(target, payload)
                def publish(source, target):
                    events.append(('replace', target.name))
                    return replace(source, target)
                with mock.patch.object(gate.json, 'dumps', side_effect=encode), \
                        mock.patch.object(Path, 'write_bytes', autospec=True, side_effect=write), \
                        mock.patch.object(gate.os, 'replace', side_effect=publish):
                    gate._write_gate_verdict(path, passed=False, failed_modules=['test_linux'],
                        wedged_modules=[], failing_tests=[test], failures=[{
                            'module': 'test_linux', 'test': test, 'evidence': 'original traceback'}],
                        shard_status=[])
                first_write = next(i for i, event in enumerate(events) if event[0] == 'write')
                self.assertEqual(events[first_write - 1][0], 'encode')
                self.assertLessEqual(events[first_write - 1][1], 65536)
                self.assertEqual(events[first_write - 1][2], not huge)
                self.assertFalse(any(event[0] == 'encode' for event in events[first_write:]))
                self.assertEqual(events[-1], ('replace', 'verdict.json'))
                self.assertEqual(json.loads(path.read_text())['complete'], not huge)
                self.assertEqual(path.with_suffix('.json.diagnostics.json').exists(), huge)

    def test_many_proof_groups_compact_inline_rows_and_keep_full_rows_in_sidecars(self):
        import json
        import tempfile
        from pathlib import Path
        from tools import test_gate as gate
        # A release check runs every proof as its own group. With no failures at
        # all, the inline rows alone used to overflow and crash the release gate.
        proofs = [f'tools/postgres_{index:03d}_proof.py' for index in range(400)]
        rows = [{'shard': index + 1, 'modules': [name], 'group_id': f'group-{index:03d}-' + 'g' * 40,
                 'attempt': 1, 'output_channel': 'artifact',
                 'output_artifact': '/data/agentos/gate/' + 'a' * 80 + f'/{index}.out',
                 'proofs': [{'name': name, 'passed': True, 'failures': []}],
                 'status': 'PASS:fly'} for index, name in enumerate(proofs)]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            gate._write_gate_verdict(path, passed=True, failed_modules=[], wedged_modules=[],
                                     failing_tests=[], failures=[], shard_status=rows)
            raw = path.read_bytes()
            self.assertLessEqual(len(raw), 65536)
            payload = json.loads(raw)
            self.assertTrue(payload['passed'])
            self.assertTrue(payload['complete'])
            self.assertTrue(payload['shard_status_compacted'])
            self.assertEqual([row['modules'] for row in payload['shard_status']], [[name] for name in proofs])
            self.assertTrue(all(row['status'] == 'PASS:fly' and set(row) == {'shard', 'status', 'modules'}
                                for row in payload['shard_status']))
            diagnostics = json.loads(Path(payload['diagnostics_artifact']).read_text())
            self.assertEqual([row['proofs'][0]['name'] for row in diagnostics['shard_status']], proofs)
            self.assertEqual(len(json.loads(Path(payload['timing']['artifact']).read_text())['groups']), len(rows))
            # A red proof among many groups keeps its failure inline once the
            # rows are compacted, so the verdict stays complete.
            rows[7]['status'] = 'FAIL:fly'
            failing = 'tools/postgres_007_proof.py::fixture.lost'
            gate._write_gate_verdict(path, passed=False, failed_modules=[proofs[7]], wedged_modules=[],
                                     failing_tests=[failing], failures=[{
                                         'module': proofs[7], 'test': failing, 'evidence': 'traceback'}],
                                     shard_status=rows)
            payload = json.loads(path.read_bytes())
            self.assertLessEqual(len(path.read_bytes()), 65536)
            self.assertTrue(payload['complete'])
            self.assertEqual(payload['failing_tests'], [failing])
            self.assertEqual(payload['shard_status'][7]['status'], 'FAIL:fly')

    def test_failed_final_byte_check_publishes_no_sidecars(self):
        import tempfile
        from pathlib import Path
        from unittest import mock
        from tools import test_gate as gate
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'verdict.json'
            targets = [path, path.with_suffix('.json.timing.json'),
                       path.with_suffix('.json.diagnostics.json')]
            for target in targets:
                target.write_text('previous contents')
            with mock.patch.object(Path, 'write_bytes') as write, \
                    mock.patch.object(gate.os, 'replace') as replace:
                # Metadata outside the bounded manifest cannot fit even after
                # selecting an empty inline evidence list. Nothing is published.
                with self.assertRaisesRegex(ValueError, 'metadata exceeds'):
                    gate._write_gate_verdict(path, passed=False,
                        failed_modules=['x' * 65536], wedged_modules=[],
                        failing_tests=[], failures=[], shard_status=[])
                write.assert_not_called()
                replace.assert_not_called()
            self.assertTrue(all(target.read_text() == 'previous contents' for target in targets))


    def test_invalid_or_missing_timing_does_not_change_correctness(self):
        import copy
        from tools.test_gate import validate_timing
        valid = timing_sample(['test_linux'])
        variants = [None, {}, {'schema': 'future'}, {'complete': True}]
        for key, value in (('elapsed_seconds', float('nan')), ('overhead_seconds', -1),
                           ('complete', 1), ('modules', []), ('elapsed_seconds', True),
                           ('elapsed_seconds', float('inf'))):
            sample = copy.deepcopy(valid)
            sample[key] = value
            variants.append(sample)
        for key, value in (('candidate', 'e' * 40), ('tree', 'e' * 40),
                           ('requested_modules', ['wrong']), ('source', 'local'),
                           ('platform', 'darwin'), ('hardware', {'cpu_count': True})):
            sample = copy.deepcopy(valid)
            sample['identity'][key] = value
            variants.append(sample)
        partial = copy.deepcopy(valid)
        partial.update(complete=False, reason='interrupted')
        self.assertEqual(validate_timing(partial, modules=['test_linux'], source='fly'), partial)
        oversized = copy.deepcopy(valid)
        oversized['padding'] = 'x' * 20000
        variants.append(oversized)
        for sample in variants:
            timing = validate_timing(sample, modules=['test_linux'], source='fly',
                candidate=CANDIDATE, tree='c' * 40, manifest_digest='d' * 64)
            self.assertIs(timing['complete'], False)
            transport = FakeTransport()
            transport.report = lambda machine, sample=sample: {
                'schema': 'agentos.fly-shard-report.v1', 'passed': True,
                'evidence': [], 'timing': sample}
            result = run_fly_gate(config(), [['test_linux']],
                transport=transport, local_execute=LocalFake())
            self.assertTrue(result.passed)
            self.assertFalse(result.fallbacks)
            self.assertFalse(result.verdicts[0].timing['complete'])

    def test_transport_intervals_and_failed_remote_attempt_survive_fallback(self):
        now = [0.0]
        transport = FakeTransport(fail_stage='stream')
        for name, duration in (('create', 1), ('boot', 2), ('stream', 3), ('cleanup', 4)):
            original = getattr(transport, name)
            def timed(*args, original=original, duration=duration):
                now[0] += duration
                return original(*args)
            setattr(transport, name, timed)
        result = run_fly_gate(config(allow_local_fallback=True), [['test_linux']], transport=transport,
            local_execute=LocalFake(), monotonic=lambda: now[0])
        remote, fallback = result.attempts
        self.assertEqual(remote['group_id'], fallback['group_id'])
        self.assertEqual((remote['attempt'], fallback['attempt']), (1, 2))
        self.assertEqual((remote['source'], fallback['source']), ('fly', 'local_fallback'))
        self.assertEqual(remote['coordinator'], {
            'create_seconds': 1, 'boot_observation_seconds': 2,
            'collection_seconds': 3, 'cleanup_seconds': 4,
            'relationship': 'observation_intervals_overlap_worker_execution'})
        self.assertFalse(remote['timing']['complete'])
        self.assertTrue(result.passed)


NOW = 1_800_000_000.0


def _iso(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat().replace('+00:00', 'Z')


def seeded(machine_id, name, state, age_hours, *, pooled=False):
    """One pre-existing gate Machine as the Machines API lists it."""
    metadata = {'candidate': 'x' * 40, 'gate_shard': '1'}
    if pooled:
        metadata[POOL_METADATA_KEY] = '1'
    return {'id': machine_id, 'name': name, 'state': state,
            'created_at': _iso(NOW - age_hours * 3600),
            'config': {'image': IMAGE, 'metadata': metadata}}


class _PoolApp:
    """In-memory Machines API for one app: list, create, update, stop, destroy.

    Never starts a process or a Machine. The worker's report is served from
    the log read, and a launched Machine stops once its report was read
    unless ``exits`` is False.
    """

    def __init__(self, machines=(), *, update_status=200, list_status=200, exits=True):
        self.machines = {row['id']: dict(row) for row in machines}
        self.update_status, self.list_status, self.exits = update_status, list_status, exits
        self.calls = []
        self.serial = 0

    def http(self, method, url, body, headers):
        path = url.split('/apps/pool-app', 1)[1]
        self.calls.append((method, path))
        if path == '/machines':
            if method == 'GET':
                if self.list_status != 200:
                    return self.list_status, '{"error":"census down"}'
                return 200, json.dumps([row for row in self.machines.values()
                                        if row['state'] != 'destroyed'])
            requested = json.loads(body)
            self.serial += 1
            row = {'id': f'new-{self.serial}', 'name': requested['name'], 'state': 'started',
                   'config': requested['config'], 'created_at': _iso(NOW)}
            self.machines[row['id']] = row
            return 200, json.dumps(row)
        row = self.machines.get(path.split('/')[2].split('?')[0])
        if row is None or row['state'] == 'destroyed':
            return 404, '{"error":"not found"}'
        if method == 'DELETE':
            row['state'] = 'destroyed'
        elif path.endswith('/stop'):
            if self.exits:
                row['state'] = 'stopped'
        elif method == 'POST':
            if self.update_status != 200:
                return self.update_status, '{"error":"update refused"}'
            row['config'] = json.loads(body)['config']
            row['state'] = 'started'
        return 200, json.dumps(row)

    def run(self, argv, **kwargs):
        row = self.machines[argv[argv.index('--machine') + 1]]
        if self.exits and row['state'] == 'started':
            row['state'] = 'stopped'
        report = {'schema': 'agentos.fly-shard-report.v1', 'passed': True, 'evidence': []}
        return SimpleNamespace(returncode=0, stdout=FlyCliTransport._REPORT_PREFIX + json.dumps(report), stderr='')


def pooled_transport(app, *, pool_size=1, stale_hours=24):
    return FlyCliTransport(
        app='pool-app', region='sjc', token='secret', http=app.http, run=app.run,
        poll_seconds=0, pool_size=pool_size, sweep_stale_hours=stale_hours,
        clock=lambda: NOW, stop_polls=3)


class FlyMachinePoolTest(unittest.TestCase):
    def test_resting_pool_member_is_started_reused_and_left_stopped(self):
        app = _PoolApp([seeded('member', POOL_MACHINE_PREFIX + 'aaa', 'stopped', 48, pooled=True)])
        result = run_fly_gate(config(), [['test_linux']], transport=pooled_transport(app),
                              local_execute=LocalFake())
        self.assertTrue(result.passed)
        record = result.reconciliations[0]
        self.assertEqual((record.machine_id, record.cleanup_result), ('member', 'pooled_stopped'))
        self.assertNotIn(('POST', '/machines'), app.calls)
        self.assertIn(('POST', '/machines/member'), app.calls)
        self.assertNotIn(('DELETE', '/machines/member'), app.calls)
        member = app.machines['member']
        self.assertEqual(member['state'], 'stopped')
        self.assertEqual(member['config']['metadata'][POOL_METADATA_KEY], '1')
        self.assertEqual(member['config']['env']['AGENTOS_CANDIDATE_COMMIT'], CANDIDATE)
        self.assertEqual(result.census['pool'], {'size': 1, 'members': 1})
        self.assertEqual(result.census['swept'], [])

    def test_pool_grows_to_its_bound_and_extra_shards_stay_ephemeral(self):
        app = _PoolApp()
        result = run_fly_gate(config(), [['test_linux_a'], ['test_linux_b']],
                              transport=pooled_transport(app), local_execute=LocalFake())
        self.assertTrue(result.passed)
        rows = list(app.machines.values())
        pooled = [row for row in rows if row['config']['metadata'].get(POOL_METADATA_KEY) == '1']
        self.assertEqual(len(pooled), 1)
        self.assertTrue(pooled[0]['name'].startswith(POOL_MACHINE_PREFIX))
        self.assertEqual(pooled[0]['state'], 'stopped')
        self.assertEqual([row['state'] for row in rows if row is not pooled[0]], ['destroyed'])
        self.assertEqual(sorted(record.cleanup_result for record in result.reconciliations),
                         ['destroyed', 'pooled_stopped'])

    def test_pooled_member_that_fails_health_is_destroyed(self):
        member = seeded('member', POOL_MACHINE_PREFIX + 'aaa', 'stopped', 1, pooled=True)
        for label, app in (('update_refused', _PoolApp([member], update_status=500)),
                           ('never_stops', _PoolApp([member], exits=False))):
            with self.subTest(label):
                result = run_fly_gate(config(), [['test_linux']], transport=pooled_transport(app),
                                      local_execute=LocalFake())
                self.assertEqual(app.machines['member']['state'], 'destroyed')
                self.assertEqual(result.reconciliations[0].cleanup_result, 'destroyed')
                self.assertEqual(result.passed, label == 'never_stops')
                self.assertTrue(all(blocker['retryable'] for blocker in result.infrastructure_blockers))

    def test_post_run_census_reports_other_gates_running_machines_and_sweeps_stale_stopped_ones(self):
        # A concurrent gate (the deploy driver beside a landing) shares the app:
        # its running Machine is reported, never treated as this gate's leak.
        app = _PoolApp([
            seeded('runner', 'agentos-gate-9-zzzz', 'started', 1),
            seeded('old-a', 'agentos-gate-1-aaaa', 'stopped', 30),
            seeded('old-b', 'agentos-gate-2-bbbb', 'stopped', 25),
            seeded('young', 'agentos-gate-3-cccc', 'stopped', 2),
            seeded('newest-pool', POOL_MACHINE_PREFIX + 'new', 'stopped', 26, pooled=True),
            seeded('oldest-pool', POOL_MACHINE_PREFIX + 'old', 'stopped', 60, pooled=True),
            {'id': 'other', 'name': 'web-1', 'state': 'stopped', 'created_at': _iso(0), 'config': {}},
        ])
        result = run_fly_gate(config(), [['test_linux']], transport=pooled_transport(app),
                              local_execute=LocalFake())
        self.assertTrue(result.passed)
        running = [b for b in result.infrastructure_blockers if b['reason'] == 'fly_running_machine_after_gate']
        self.assertEqual(running, [])
        self.assertEqual([row['id'] for row in result.census['foreign_running']], ['runner'])
        self.assertEqual([row['id'] for row in result.census['swept']], ['oldest-pool', 'old-a', 'old-b'])
        states = {key: row['state'] for key, row in app.machines.items()}
        self.assertEqual(states, {'runner': 'started', 'old-a': 'destroyed', 'old-b': 'destroyed',
                                  'young': 'stopped', 'newest-pool': 'stopped',
                                  'oldest-pool': 'destroyed', 'other': 'stopped'})
        self.assertEqual(result.reconciliations[0].machine_id, 'newest-pool')

    def test_census_blocks_a_machine_this_gate_dispatched_that_is_still_running(self):
        app = _PoolApp([seeded('mine', 'agentos-gate-1-mine', 'started', 0)])
        transport = pooled_transport(app)
        transport._owned['mine'] = {'name': 'agentos-gate-1-mine', 'config': {}}
        census = transport.census_after_run()
        self.assertEqual([row['id'] for row in census['running']], ['mine'])
        self.assertEqual(census['foreign_running'], [])

    def test_sweep_destroys_at_most_its_bound_per_run(self):
        stale = [seeded(f'stale-{index}', f'agentos-gate-{index}-x', 'stopped', 30 + index)
                 for index in range(SWEEP_LIMIT + 3)]
        app = _PoolApp(stale)
        result = run_fly_gate(config(), [['test_linux']], transport=pooled_transport(app, pool_size=0),
                              local_execute=LocalFake())
        self.assertTrue(result.passed)
        self.assertEqual(len(result.census['swept']), SWEEP_LIMIT)
        self.assertEqual(result.census['swept'][0]['id'], f'stale-{SWEEP_LIMIT + 2}')
        self.assertEqual(sum(row['state'] == 'stopped' for row in app.machines.values()), 3)

    def test_unavailable_census_parks_the_candidate_without_a_machine_id(self):
        app = _PoolApp(list_status=500)
        result = run_fly_gate(config(), [['test_linux']], transport=pooled_transport(app, pool_size=0),
                              local_execute=LocalFake())
        self.assertFalse(result.passed)
        self.assertIsNone(result.census)
        [blocker] = [b for b in result.infrastructure_blockers if b['reason'] == 'fly_census_unavailable']
        self.assertEqual((blocker['machine_id'], blocker['retryable']), (None, False))
        self.assertEqual(result.reconciliations[0].cleanup_result, 'destroyed')

    def test_hold_reconciliation_reads_settled_members_and_newer_machines(self):
        app = _PoolApp([seeded('rest', POOL_MACHINE_PREFIX + 'r', 'stopped', 1, pooled=True),
                        seeded('newer', 'agentos-gate-4-dddd', 'stopped', 1),
                        seeded('run', 'agentos-gate-5-eeee', 'started', 30),
                        seeded('older', 'agentos-gate-6-ffff', 'stopped', 30)])
        transport = pooled_transport(app)
        self.assertTrue(transport.cleanup_observed('rest'))
        self.assertFalse(transport.cleanup_observed('older'))
        self.assertTrue(transport.cleanup_observed('gone'))
        census = transport.census_since(NOW - 10 * 3600)
        self.assertEqual([row['id'] for row in census['created_after_hold']], ['newer'])
        self.assertEqual([row['id'] for row in census['running']], ['run'])
        self.assertIn('agentos-gate-6-ffff', census['names'])
        self.assertEqual(census['since'], NOW - 10 * 3600)
        app.list_status = 500
        self.assertIsNone(transport.census_since(NOW))

    def test_census_for_a_candidate_sets_aside_other_gate_runs_and_lists_named_shards(self):
        def other(machine_id, name, state, candidate):
            row = seeded(machine_id, name, state, 1)
            row['config']['metadata']['candidate'] = candidate
            return row
        unlabeled = seeded('bare', 'agentos-gate-7-gggg', 'stopped', 1)
        unlabeled['config']['metadata'].pop('candidate')
        app = _PoolApp([seeded('mine', 'agentos-gate-4-dddd', 'stopped', 1),
                        other('landing', 'agentos-gate-5-eeee', 'started', 'y' * 40),
                        other('landed', 'agentos-gate-6-ffff', 'stopped', 'y' * 40),
                        unlabeled,
                        seeded('rest', POOL_MACHINE_PREFIX + 'r', 'stopped', 1, pooled=True)])
        transport = pooled_transport(app)
        census = transport.census_since(NOW - 10 * 3600, candidate='x' * 40,
                                        names=['agentos-gate-4-dddd', 'agentos-gate-5-eeee'])
        self.assertEqual(sorted(row['id'] for row in census['created_after_hold']), ['bare', 'mine'])
        self.assertEqual(census['running'], [])
        self.assertEqual(sorted(row['id'] for row in census['foreign']), ['landed', 'landing'])
        self.assertEqual([row['id'] for row in census['named']], ['mine'])
        # Without the hold's candidate nothing is set aside.
        census = transport.census_since(NOW - 10 * 3600)
        self.assertEqual([row['id'] for row in census['running']], ['landing'])
        self.assertEqual(census['foreign'], [])

    def test_destroy_recorded_sweeps_only_resting_gate_machines(self):
        app = _PoolApp([seeded('rest', 'agentos-gate-4-dddd', 'stopped', 1),
                        seeded('born', 'agentos-gate-5-eeee', 'created', 1),
                        seeded('run', 'agentos-gate-6-ffff', 'started', 1),
                        {**seeded('other', 'worker-7', 'stopped', 1), 'name': 'worker-7'}])
        transport = pooled_transport(app)
        for machine_id, destroyed, detail in [('rest', True, None), ('born', True, None),
                                              ('run', False, 'started'), ('other', False, 'not a gate'),
                                              ('gone', False, 'Machines API 404'), ('../x', False, 'well formed')]:
            with self.subTest(machine_id=machine_id):
                result = transport.destroy_recorded(machine_id)
                self.assertEqual(result['destroyed'], destroyed)
                if detail:
                    self.assertIn(detail, result['error'])
        self.assertEqual([row['state'] for row in app.machines.values()],
                         ['destroyed', 'destroyed', 'started', 'stopped'])
        self.assertEqual([path for method, path in app.calls if method == 'DELETE'],
                         ['/machines/rest?force=true', '/machines/born?force=true'])


class FlyGateHoldLedgerTest(unittest.TestCase):
    def test_concurrent_passes_keep_every_recorded_id(self):
        # Two gate passes of one landing append to the same hold at once.
        with tempfile.TemporaryDirectory() as directory:
            hold = Path(directory) / 'hold.json'
            hold.write_text(json.dumps({'pending': {'commit': CANDIDATE}, 'history': []}))

            def record(prefix):
                for index in range(40):
                    self.assertTrue(record_machine_in_hold(hold, f'{prefix}-{index}'))
            writers = [threading.Thread(target=record, args=(prefix,)) for prefix in 'ab']
            for writer in writers:
                writer.start()
            for writer in writers:
                writer.join()
            self.assertEqual(len(json.loads(hold.read_text())['pending']['machine_ids']), 80)
            self.assertFalse(record_machine_in_hold(Path(directory) / 'absent.json', 'm'))
            self.assertFalse((Path(directory) / 'absent.lock').exists())

    def test_every_created_id_reaches_the_hold_before_boot(self):
        with tempfile.TemporaryDirectory() as directory:
            hold = Path(directory) / 'hold.json'
            hold.write_text(json.dumps({'pending': {'commit': CANDIDATE, 'infrastructure_blockers': []},
                                        'history': []}))
            transport = FakeTransport()

            def killed_before_boot(machine_id):
                raise KeyboardInterrupt
            transport.boot = killed_before_boot
            with self.assertRaises(KeyboardInterrupt):
                run_fly_gate(config(), [['test_linux_a'], ['test_linux_b']], transport=transport,
                             local_execute=LocalFake(),
                             on_machine=lambda machine_id: record_machine_in_hold(hold, machine_id))
            self.assertEqual(json.loads(hold.read_text())['pending']['machine_ids'], ['machine-1'])

    def test_ledger_refuses_missing_or_settled_holds_and_dedups_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            hold = Path(directory) / 'hold.json'
            self.assertFalse(record_machine_in_hold(hold, 'm'))
            hold.write_text(json.dumps({'pending': None, 'history': []}))
            self.assertFalse(record_machine_in_hold(hold, 'm'))
            hold.write_text(json.dumps({'pending': {'commit': 'c'}, 'history': []}))
            self.assertTrue(record_machine_in_hold(hold, 'm'))
            self.assertTrue(record_machine_in_hold(hold, 'm'))
            self.assertEqual(json.loads(hold.read_text())['pending']['machine_ids'], ['m'])


class GateEntrypointTest(unittest.TestCase):
    def test_entrypoint_matches_the_gate_image(self):
        # The test-impact fallback runs GATE_ENTRYPOINT directly; without -P,
        # tools/operator.py shadows the standard operator module and every
        # shard dies at import (2026-11-17, Build 01M7KD78C8).
        import re as _re
        from agentos.runner import fly_gate
        dockerfile = (Path(__file__).resolve().parents[1]
                      / "tools" / "fly-gate" / "Dockerfile").read_text(encoding="utf-8")
        match = _re.search(r"^ENTRYPOINT\s+(\[.*\])\s*$", dockerfile, _re.M)
        self.assertIsNotNone(match)
        self.assertEqual(tuple(json.loads(match.group(1))), fly_gate.GATE_ENTRYPOINT)
