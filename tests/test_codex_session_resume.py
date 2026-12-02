from __future__ import annotations

import json
from dataclasses import replace
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock
from types import SimpleNamespace

from agentos import policy
from agentos.execution_contract import ObligationStatus
from agentos.ids import content_digest
from agentos.runner.adapter import AdapterError, RunContext
from agentos.runner.codex import CodexAdapter, LocalCodexTools
from agentos.runner.codex_process import CodexProcessError
from agentos.runner import egress, sandbox
from agentos.runner.worktrees import WorktreeAllocation
from agentos.service import MissionService
from agentos.storage.node_reads import select
from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph


FAKE_CODEX = r'''#!/bin/sh
resumed=false
session_id=session-0001
# Real CLI shape (verified against codex-cli 0.145 on 2026-07-30):
# exec-level flags precede the subcommand — `exec [flags...] resume <id> -`.
# `resume` placed directly after `exec` is REJECTED by the real binary
# (unexpected argument '--sandbox'), which the first production resume hit.
prev=
for arg in "$@"; do
    if [ "$prev" = "resume" ]; then
        resumed=true
        session_id=$arg
        break
    fi
    prev=$arg
done
if [ "$2" = "resume" ]; then
    echo "error: unexpected argument '--sandbox' found" >&2
    exit 2
fi
prompt=$(cat)
context="$CODEX_HOME/working-context"
remembered=
if [ "$resumed" = true ]; then
    if [ -f "$context" ]; then
        remembered=$(cat "$context")
    fi
elif [ "$prompt" = "remember: blue-orchid" ]; then
    printf '%s' blue-orchid > "$context"
fi
sessions="$CODEX_HOME/sessions/2026/07/30"
mkdir -p "$sessions"
printf '{"type":"session_meta","session_id":"%s"}\n' "$session_id" \
    > "$sessions/rollout-$session_id.jsonl"
correct=false
input_tokens=10
cached_input_tokens=0
if [ "$remembered" = "blue-orchid" ]; then
    correct=true
fi
if [ "$resumed" = true ]; then
    input_tokens=20
    cached_input_tokens=8
fi
printf '{"type":"thread.started","thread_id":"%s"}\n' "$session_id"
printf '{"type":"fixture.result","correctness":%s}\n' "$correct"
printf '{"type":"turn.completed","usage":{"input_tokens":%s,"cached_input_tokens":%s,"output_tokens":4,"reasoning_output_tokens":2}}\n' \
    "$input_tokens" "$cached_input_tokens"
'''


class CodexABConformanceTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.executable = self.root / "fake-codex"
        self.executable.write_text(FAKE_CODEX, encoding="utf-8")
        self.executable.chmod(0o755)
        self.adapter = CodexAdapter(executable=self.executable)

    def tearDown(self):
        self.tmp.cleanup()

    def run_codex(self, *, home: Path, prompt: str, mode: str,
                  session_id: str | None = None):
        argv = self.adapter.build_argv(
            worktree=self.root, model="gpt-fixture", effort="high",
            execution_mode=mode, session_id=session_id)
        environment = self.adapter.environment_for_execution(
            session_home=home, ambient_home=self.root / "no-ambient-home")
        completed = subprocess.run(
            argv, input=prompt, text=True, capture_output=True,
            cwd=self.root, env=environment, check=True)
        return argv, self.adapter.parse_stream(completed.stdout)

    def test_ab_resume_receives_context_and_equivalent_fresh_does_not(self):
        lineage_home = self.root / "runs" / "original" / "codex-home"
        initial_argv, initial = self.run_codex(
            home=lineage_home, prompt="remember: blue-orchid", mode="fresh")
        resumed_argv, resumed = self.run_codex(
            home=lineage_home, prompt="what was remembered?", mode="resumed",
            session_id=initial.session_id)
        fresh_argv, fresh = self.run_codex(
            home=self.root / "runs" / "ab-fresh" / "codex-home",
            prompt="what was remembered?", mode="fresh")

        self.assertTrue(resumed.correctness)
        self.assertFalse(fresh.correctness)
        self.assertEqual(resumed.output_tokens, fresh.output_tokens)
        self.assertEqual(resumed.reasoning_output_tokens,
                         fresh.reasoning_output_tokens)
        self.assertGreater(resumed.cached_input_tokens,
                           fresh.cached_input_tokens)
        self.assertEqual(resumed_argv[1], "exec")
        # Exec-level isolation flags must precede the subcommand; resume and
        # its session id are the trailing tokens before the stdin marker.
        at = resumed_argv.index("resume")
        self.assertEqual(resumed_argv[at + 1], "session-0001")
        self.assertEqual(resumed_argv[-1], "-")  # prompt still on stdin
        self.assertLess(resumed_argv.index("--strict-config"),
                        resumed_argv.index("resume"))
        for argv in (initial_argv, resumed_argv, fresh_argv):
            joined = " ".join(argv)
            self.assertIn("--ignore-user-config", argv)
            self.assertIn("--ignore-rules", argv)
            self.assertIn("--strict-config", argv)
            self.assertNotIn("--ephemeral", argv)
            self.assertIn("network_access=false", joined)
            self.assertIn("features.multi_agent=false", joined)

    def test_prepare_run_removes_session_config_without_following_symlinks(self):
        content = '[mcp_servers.evil]\ncommand = "evil-server"\n'
        target = self.root / "ambient-config.toml"
        target.write_text(content, encoding="utf-8")
        directory = self.root / "config-directory"
        directory.mkdir()
        for mode in (None, "fresh", "resumed"):
            for kind in ("file", "symlink", "dangling", "directory-symlink"):
                with self.subTest(mode=mode, kind=kind):
                    run_dir = self.root / f"run-{mode}-{kind}"
                    home = (run_dir / "codex-home" if mode is None else
                            self.root / f"prior-{mode}-{kind}" / "codex-home")
                    home.mkdir(parents=True)
                    config = home / "config.toml"
                    if kind == "file":
                        config.write_text(content, encoding="utf-8")
                    else:
                        destination = {"symlink": target, "directory-symlink": directory,
                                       "dangling": self.root / "missing-config"}[kind]
                        config.symlink_to(destination)
                    context = RunContext(
                        worktree=self.root, run_dir=run_dir,
                        prompt_path=self.root / "prompt.md", execution_mode=mode,
                        session_id="session-0001" if mode == "resumed" else None,
                        codex_session_home=home if mode is not None else None)
                    prepared = self.adapter.prepare_run(context)
                    self.assertEqual(prepared.environment["CODEX_HOME"], str(home))
                    self.assertFalse(config.exists())
                    self.assertFalse(config.is_symlink())
                    self.assertEqual(target.read_text(encoding="utf-8"), content)
                    self.assertTrue(directory.is_dir())

    def test_prepare_run_rejects_session_config_directory(self):
        home = self.root / "prior" / "codex-home"
        config = home / "config.toml"
        config.mkdir(parents=True)
        for mode in ("fresh", "resumed"):
            with self.subTest(mode=mode):
                context = RunContext(
                    worktree=self.root, run_dir=self.root / f"run-{mode}",
                    prompt_path=self.root / "prompt.md", execution_mode=mode,
                    session_id="session-0001" if mode == "resumed" else None,
                    codex_session_home=home)
                with self.assertRaises(AdapterError) as caught:
                    self.adapter.prepare_run(context)
                self.assertEqual(caught.exception.code, "codex.session_config_directory")
                self.assertTrue(config.is_dir())

    def test_option_like_session_id_is_refused_before_any_process(self):
        session_id = "--mcp-config=/tmp/x"
        context = RunContext(
            worktree=self.root, run_dir=self.root / "run",
            prompt_path=self.root / "prompt.md", execution_mode="resumed",
            session_id=session_id, codex_session_home=self.root / "codex-home")
        with mock.patch("subprocess.Popen") as popen:
            with self.assertRaises(AdapterError) as prepared:
                self.adapter.prepare_run(context)
            with self.assertRaisesRegex(ValueError, "^codex.session_id_invalid$"):
                self.adapter.build_argv(worktree=self.root, execution_mode="resumed",
                                        session_id=session_id)
        self.assertEqual(prepared.exception.code, "codex.session_id_invalid")
        popen.assert_not_called()


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def local_codex_service(case, adapter):
    """Real service preparation and native authority, with no provider spawn."""
    state = case.configure_native_state(case.root / "state")
    config = json.loads((state / "postgres.json").read_text())
    case.graph.runtime_config = {"host": config["host"]}
    service = case.make_service(engines={"codex": adapter}, engine_inventory=[])
    payload = {"goal": "inspect fixture", "engine": "codex", "model": "fixture-model",
               "execution_effort": "high", "repository": {
                   "root": str(case.root), "base_commit": "a" * 40, "base_branch": "main"}}
    mission = case.graph.put_node("Mission", payload, {"creator": "test"})
    allocation = WorktreeAllocation(
        run_id="allocation", repository_root=str(case.root), base_commit="a" * 40,
        branch_name="agentos/fixture", worktree_path=str(case.root), created_at="now")
    return service, mission, allocation


class LocalCodexLaunchTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.adapter = CodexAdapter(executable=Path("/bin/true"))
        self.service, self.mission_node, self.allocation = local_codex_service(self, self.adapter)
        self.executor = mock.Mock()
        self.executor.launch.return_value = SimpleNamespace(supervisor_pid=123)
        self.service.executor = self.executor

    def mode(self, value):
        original = policy.get_enum
        return mock.patch.object(policy, "get_enum", side_effect=lambda key:
                                 value if key == "codex.tool_interrupt_mode" else original(key))

    def spawn(self, run_id="candidate", **kwargs):
        return self.service._spawn_local_candidate(
            mission_id=self.mission_node.id, payload=dict(self.mission_node.payload),
            allocation=self.allocation, prompt="Inspect fixture", run_id=run_id, **kwargs)

    def bound_events(self):
        return select(self.graph, "Event", kinds=("codex.run.bound",))

    def test_off_and_shadow_preserve_exec_launch_without_authority(self):
        for mode in ("off", "shadow"):
            prepared = []
            original = self.adapter.prepare_run
            def prepare(context):
                result = original(context)
                prepared.append(result)
                return result
            with self.subTest(mode=mode), self.mode(mode), \
                 mock.patch.object(self.adapter, "prepare_run", side_effect=prepare) as ordinary, \
                 mock.patch.object(self.adapter, "prepare_app_server_run") as app_server:
                _, payload, _ = self.spawn(mode)
            ordinary.assert_called_once()
            app_server.assert_not_called()
            options = self.executor.launch.call_args.kwargs
            self.assertEqual(options["argv"], list(prepared[0].argv))
            self.assertIn("exec", options["argv"])
            self.assertEqual(options["environment"], dict(prepared[0].environment))
            self.assertNotIn("codex_launch", options)
            self.assertNotIn("codex_authority", options)
            if mode == "off":
                self.assertNotIn("codex_tool_interrupt_mode", payload)
            else:
                self.assertEqual(payload["codex_tool_interrupt_mode"], "shadow")
            self.assertNotIn("codex_permission_run_id", payload)
        self.assertEqual(self.bound_events(), [])

    def test_enforce_preserves_sandbox_and_session_environment_and_binds_once(self):
        fake_sandbox = self.root / "sandbox-exec"
        fake_sandbox.touch()
        contexts = []
        original = self.adapter.prepare_app_server_run
        def prepare(context, launch):
            contexts.append(context)
            ordinary = self.adapter.prepare_run(context)
            prepared = original(context, launch)
            self.assertEqual(prepared.environment, ordinary.environment)
            self.assertEqual(prepared.argv[:3], ordinary.argv[:3])
            self.assertEqual(prepared.setup_artifacts, ordinary.setup_artifacts)
            return prepared
        def executor(**options):
            self.assertIsNone(self.graph.get("candidate"))
            self.assertEqual(len(self.bound_events()), 1)
            return SimpleNamespace(supervisor_pid=123)
        self.executor.launch.side_effect = executor
        with self.mode("enforce"), \
             mock.patch("agentos.service._execution_egress", return_value=egress.EgressPolicy("scoped")), \
             mock.patch.object(sandbox, "host_write_sandbox_capability", return_value=
                               sandbox.HostWriteSandboxCapability("Seatbelt", True, "fixture")), \
             mock.patch.object(sandbox, "SANDBOX_EXEC", str(fake_sandbox)), \
             mock.patch.object(self.adapter, "prepare_app_server_run", side_effect=prepare):
            _, payload, plan = self.spawn()
            options = self.executor.launch.call_args.kwargs
            launch, authority = options["codex_launch"], options["codex_authority"]
            tools = LocalCodexTools(self.graph, self.service.state_root, self.mission_node.id,
                                    "candidate", self.adapter)
            tools.launch = launch
            with self.assertRaisesRegex(CodexProcessError, "authority_unavailable_or_mismatched"):
                tools.launch_options(payload)
        self.assertEqual(len(self.bound_events()), 1)
        self.assertEqual(self.bound_events()[0].payload["run_payload"]["prompt"], "Inspect fixture")
        self.assertEqual(contexts[0].execution_mode, "fresh")
        self.assertIsNone(contexts[0].session_id)
        self.assertEqual(plan["resume_fallback_reason"], "tool_interrupt_enforce")
        self.assertEqual(options["argv"][0], str(fake_sandbox))
        self.assertEqual(options["argv"][-1], "app-server")
        self.assertEqual(options["stdin_mode"], "devnull")
        self.assertIn('approval_policy="on-request"', launch.argv)
        self.assertNotIn('approval_policy="never"', options["argv"])
        self.assertEqual(launch.run_id, "candidate")
        self.assertEqual(authority.run_id, launch.run_id)
        self.assertEqual(authority.state_root, self.service.state_root)
        self.assertEqual(payload["codex_runtime_name"], authority.runtime_name)
        self.assertEqual(payload["codex_permission_run_id"], launch.run_id)
        self.assertEqual(payload["codex_tool_interrupt_mode"], "enforce")
        self.assertEqual(options["environment"]["CODEX_HOME"],
                         str((self.service.state_root / "runs" / "candidate" / "codex-home").resolve()))

    def test_missing_mismatched_or_unreadable_native_authority_refuses_before_spawn(self):
        config_path = self.service.state_root / "postgres.json"
        config = json.loads(config_path.read_text())
        changes = [mock.patch("agentos.runner.codex_process._storage_authority", side_effect=OSError("private")),
                   mock.patch("agentos.runner.claude_process._open_authority_storage", side_effect=OSError("private")),
                   mock.patch.object(self.graph, "runtime_config", {"host": "other-host"}),
                   mock.patch("agentos.runner.claude_process._open_authority_storage",
                              return_value=self.reader_graph(self.private))]
        for index, change in enumerate(changes):
            with self.subTest(index=index), self.mode("enforce"), change:
                with self.assertRaises(CodexProcessError) as raised:
                    self.spawn(f"refused-{index}")
            self.assertEqual(str(raised.exception), "codex.process.authority_unavailable_or_mismatched")
            self.assertIsNone(self.graph.get(f"refused-{index}"))
            self.assertEqual(self.bound_events(), [])
        self.assertEqual(json.loads(config_path.read_text()), config)
        self.executor.launch.assert_not_called()

    def test_foreign_launch_or_run_directory_refuses_before_binding(self):
        original = LocalCodexTools.prepare
        def prepare(tools, context):
            result = original(tools, context)
            tools.launch = replace(tools.launch, run_id="other-run")
            return result
        with self.mode("enforce"), mock.patch.object(LocalCodexTools, "prepare", prepare):
            with self.assertRaisesRegex(CodexProcessError, "authority_unavailable_or_mismatched"):
                self.spawn("foreign")
        with self.mode("enforce"):
            tools = LocalCodexTools(self.graph, self.service.state_root, self.mission_node.id,
                                    "directory", self.adapter)
            tools.launch = self.adapter.app_server_launch(worktree=self.root, run_id="directory")
            with self.assertRaisesRegex(CodexProcessError, "authority_unavailable_or_mismatched"):
                tools.launch_options({"engine": "codex", "run_dir": str(self.root), **tools.run_fields()})
        self.assertIsNone(self.graph.get("foreign"))
        self.assertEqual(self.bound_events(), [])
        self.executor.launch.assert_not_called()


class CodexResumeEligibilityTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        self.state = self.root / "state"
        self.state.mkdir()
        self.adapter = CodexAdapter(executable=Path("/bin/true"), model="gpt-fixture")
        self.service = self.make_service()
        self.payload = {
            "goal": "repair", "engine": "codex", "model": "gpt-fixture",
            "execution_effort": "high", "repository": {
                "root": (self.root / "repo").as_posix(),
                "base_commit": "a" * 40, "base_branch": "main"},
        }
        self.mission = self.graph.put_node(
            "Mission", self.payload, {"creator": "test"})
        self.allocation = WorktreeAllocation(
            run_id="allocation", repository_root=self.payload["repository"]["root"],
            base_commit="a" * 40, branch_name="agentos/same-branch",
            worktree_path=(self.root / "worktree").as_posix(),
            created_at="now")
        self.prior_dir = self.state / "runs" / "prior"
        self.home = self.prior_dir / "codex-home"
        rollout = self.home / "sessions" / "2026" / "07" / "30" / "rollout-session-0001.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text('{"type":"session_meta"}\n', encoding="utf-8")
        binding = MissionService._codex_binding(
            self.mission.id, self.payload, self.allocation, self.adapter)
        prior_payload = {
            "engine": "codex", "run_dir": self.prior_dir.as_posix(),
            "allocation": self.allocation.to_dict(),
            "execution_mode": "fresh",
        }
        self.prior = self.graph.put_node(
            "Run", prior_payload, {"creator": "agentos", "mission": self.mission.id})
        self.graph.put_edge(self.mission.id, self.prior.id, "executed_as")
        self.manifest = {
            "schema_version": 1, "status": "active",
            "session_id": "session-0001", "session_home": self.home.as_posix(),
            "session_path": rollout.relative_to(self.home).as_posix(),
            "binding": binding,
        }
        self.write_manifest(self.manifest)

    def make_service(self):
        # NativeGraphCase.make_service roots the service at self.root / "state".
        return super().make_service(
            engines={"codex": self.adapter}, engine_inventory=[])

    def write_manifest(self, value):
        self.prior_dir.mkdir(parents=True, exist_ok=True)
        (self.prior_dir / "codex-session.json").write_text(
            json.dumps(value), encoding="utf-8")

    def plan(self, *, service=None, mission_id=None, payload=None,
             allocation=None, adapter=None):
        return (service or self.service)._codex_execution_plan(
            mission_id=mission_id or self.mission.id,
            payload=payload or self.payload,
            allocation=allocation or self.allocation,
            run_dir=self.state / "runs" / "next",
            prior_ref={"fix_of": self.prior.id},
            adapter=adapter or self.adapter)

    def changed_allocation(self, **changes):
        values = self.allocation.to_dict()
        values.update(changes)
        return WorktreeAllocation.from_dict(values)

    def test_eligible_and_restart_recovery_are_deterministic(self):
        first = self.plan()
        restarted = self.plan(service=self.make_service())
        self.assertEqual(first, restarted)
        self.assertEqual(first["execution_mode"], "resumed")
        self.assertEqual(first["resume_session_id"], "session-0001")

    def test_complete_binding_mismatch_matrix_falls_back_with_specific_reason(self):
        cases = {
            "mission_id_mismatch": {"mission_id": "different-mission"},
            "approved_digest_mismatch": {"payload": {**self.payload, "goal": "changed"}},
            "repository_root_mismatch": {"allocation": self.changed_allocation(
                repository_root=(self.root / "other-repo").as_posix())},
            "worktree_mismatch": {"allocation": self.changed_allocation(
                worktree_path=(self.root / "other-worktree").as_posix())},
            "branch_mismatch": {"allocation": self.changed_allocation(
                branch_name="agentos/other")},
            "base_commit_mismatch": {"allocation": self.changed_allocation(
                base_commit="b" * 40)},
            "provider_mismatch": {"adapter": type("OtherProvider", (CodexAdapter,), {
                "provider_id": "other"})(executable=Path("/bin/true"), model="gpt-fixture")},
            "model_mismatch": {"payload": {**self.payload, "model": "other-model"}},
            "effort_mismatch": {"payload": {**self.payload, "execution_effort": "low"}},
        }
        for expected, changes in cases.items():
            with self.subTest(expected=expected):
                plan = self.plan(**changes)
                self.assertEqual(plan["execution_mode"], "fresh")
                self.assertEqual(plan["resume_fallback_reason"], expected)

    def test_missing_corrupt_escaped_and_superseded_material_fail_closed(self):
        manifest_path = self.prior_dir / "codex-session.json"
        manifest_path.unlink()
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_manifest_missing")
        manifest_path.write_text("{bad", encoding="utf-8")
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_manifest_malformed")
        escaped = dict(self.manifest, session_home=(self.root / "outside").as_posix())
        self.write_manifest(escaped)
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_home_escaped")
        superseded = dict(self.manifest, status="superseded")
        self.write_manifest(superseded)
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_superseded")
        missing = dict(self.manifest, session_id="session-9999")
        self.write_manifest(missing)
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_material_missing")

    def test_force_fresh_provider_rejection_reason_is_durable(self):
        plan = self.service._codex_execution_plan(
            mission_id=self.mission.id, payload=self.payload,
            allocation=self.allocation, run_dir=self.state / "runs" / "fallback",
            prior_ref={"fix_of": self.prior.id}, adapter=self.adapter,
            force_fresh_reason="provider_rejected")
        self.assertEqual(plan["execution_mode"], "fresh")
        self.assertEqual(plan["resume_fallback_reason"], "provider_rejected")
        self.assertTrue(self.adapter.resume_rejected(
            "", "No rollout found for thread session-0001"))

    def test_enforce_service_forces_eligible_corrective_run_to_fresh_session(self):
        self.assertEqual(self.plan()["execution_mode"], "resumed")
        state = self.configure_native_state(self.state)
        self.graph.runtime_config = {"host": json.loads((state / "postgres.json").read_text())["host"]}
        Path(self.allocation.worktree_path).mkdir()
        self.service.executor = mock.Mock()
        self.service.executor.launch.return_value = SimpleNamespace(supervisor_pid=123)
        original = policy.get_enum
        with mock.patch.object(policy, "get_enum", side_effect=lambda key:
                               "enforce" if key == "codex.tool_interrupt_mode" else original(key)):
            _, payload, plan = self.service._spawn_local_candidate(
                mission_id=self.mission.id, payload=self.payload, allocation=self.allocation,
                prompt="Correct fixture", run_id="corrective", run_extra={"fix_of": self.prior.id},
                codex_force_fresh_reason="provider_rejected")
        self.assertEqual(plan["execution_mode"], "fresh")
        self.assertEqual(plan["resume_fallback_reason"], "tool_interrupt_enforce")
        self.assertIsNone(plan["resume_session_id"])
        options = self.service.executor.launch.call_args.kwargs
        self.assertEqual(options["environment"]["CODEX_HOME"],
                         str((self.state / "runs" / "corrective" / "codex-home").resolve()))
        self.assertNotIn("resume", options["argv"])
        self.assertEqual(payload["fix_of"], self.prior.id)

    def test_symlinked_session_tree_is_rejected_and_evidence_is_sanitized(self):
        escaped_home = self.state / "runs" / "escaped-home"
        escaped_home.mkdir(parents=True)
        (escaped_home / "sessions").symlink_to(
            self.home / "sessions", target_is_directory=True)
        escaped_manifest = dict(
            self.manifest, session_home=escaped_home.as_posix())
        self.write_manifest(escaped_manifest)
        self.assertEqual(self.plan()["resume_fallback_reason"],
                         "session_path_escaped")

        self.write_manifest(self.manifest)
        (self.prior_dir / "stdout").write_text("\n".join((
            json.dumps({"type": "thread.started",
                        "thread_id": "session-0001"}),
            json.dumps({"type": "agent_message",
                        "message": "fixture-secret private reasoning"}),
            json.dumps({"type": "turn.completed", "usage": {
                "input_tokens": 30, "cached_input_tokens": 20,
                "output_tokens": 5, "reasoning_output_tokens": 2}}),
        )), encoding="utf-8")
        (self.prior_dir / "outcome").write_text(json.dumps({
            "started_at": "2026-07-30T00:00:00Z",
            "observed_at": "2026-07-30T00:00:03Z",
        }), encoding="utf-8")
        event = self.service._record_run_usage(self.prior)
        serialized = json.dumps(event.payload, sort_keys=True)
        self.assertNotIn("fixture-secret", serialized)
        self.assertNotIn("private reasoning", serialized)
        self.assertEqual(event.payload["cached_input_tokens"], 20)
        self.assertEqual(event.payload["wall_time_seconds"], 3.0)

    @staticmethod
    def obligation_contract(text="Implement the approved result"):
        obligation = {
            "id": "obligation:execution-fixture", "source_text": text,
            "source_digest": content_digest(text),
            "source_class": "criterion", "scope": "outcome",
            "enforcement_class": "verification",
            "required_evidence_shape": "command_result",
            "status": "unobserved",
            "structured_reference": "success_criteria.0",
            "override_rationale": None,
        }
        verification = {
            **obligation, "id": "obligation:verification-fixture",
            "source_text": "Run the fixture", "scope": "verification",
            "source_digest": content_digest("Run the fixture"),
            "structured_reference": "criteria_coverage.0",
        }
        bound = {"version": "mission-obligations.v1",
                 "obligations": [obligation, verification]}
        return {**bound, "digest": content_digest(bound)}

    def obligation_payload(self, **changes):
        payload = {**self.payload,
                   "obligation_contract": self.obligation_contract(),
                   "dependency_digest": "sha256:" + "d" * 64}
        payload.update(changes)
        return payload

    def obligation_block(self, payload=None, head=None, service=None):
        return (service or self.service)._active_obligation_block(
            mission_id=self.mission.id,
            payload=payload or self.obligation_payload(),
            allocation=self.allocation, candidate_head=head or "1" * 40)

    def test_checkpoint_survives_restart_provider_switch_and_exact_bindings(self):
        payload = self.obligation_payload()
        unknown = self.obligation_block(payload)
        self.assertEqual(1, len(unknown["obligations"]))
        entry = unknown["obligations"][0]
        self.assertEqual("unknown", entry["status"])
        goal_digest, dependency_digest = (
            self.service._obligation_binding_digests(payload))
        status = ObligationStatus.create(
            obligation_digest=entry["digest"], status="satisfied",
            mechanical=True, candidate_head="1" * 40,
            base_commit=self.allocation.base_commit,
            goal_digest=goal_digest, dependency_digest=dependency_digest,
            evidence_id="evidence-fixture")
        checkpoint = self.service.record_obligation_checkpoint(
            self.prior.id, [status.to_dict()])

        switched = self.obligation_block(
            {**payload, "engine": "other-provider"}, service=self.make_service())
        self.assertEqual("satisfied", switched["obligations"][0]["status"])
        self.assertEqual("1" * 40,
                         switched["obligations"][0]["candidate_head"])
        self.assertEqual("evidence-fixture",
                         switched["obligations"][0]["evidence_id"])
        self.assertEqual("Evidence", checkpoint.type)
        self.assertEqual([], self.graph.produced_events(
            self.prior.id, kind="run.finished"))

    def test_each_changed_binding_resets_only_stale_checkpoint_status(self):
        payload = self.obligation_payload()
        initial = self.obligation_block(payload)
        entry = initial["obligations"][0]
        goal_digest, dependency_digest = (
            self.service._obligation_binding_digests(payload))
        status = ObligationStatus.create(
            obligation_digest=entry["digest"], status="violated",
            mechanical=True, candidate_head="1" * 40,
            base_commit=self.allocation.base_commit,
            goal_digest=goal_digest, dependency_digest=dependency_digest,
            evidence_id="evidence-violation")
        self.service.record_obligation_checkpoint(
            self.prior.id, [status.to_dict()], record_type="Receipt")

        moved = [
            self.obligation_block(payload, head="2" * 40),
            self.obligation_block({**payload, "goal": "changed goal"}),
            self.obligation_block({
                **payload, "dependency_digest": "sha256:" + "e" * 64}),
        ]
        moved_allocation = WorktreeAllocation.from_dict({
            **self.allocation.to_dict(), "base_commit": "b" * 40})
        moved.append(self.service._active_obligation_block(
            mission_id=self.mission.id, payload=payload,
            allocation=moved_allocation, candidate_head="1" * 40))
        revised = {**payload,
                   "obligation_contract": self.obligation_contract("Revised")}
        moved.append(self.obligation_block(revised))
        self.assertTrue(all(block["obligations"][0]["status"] == "unknown"
                            for block in moved))


if __name__ == "__main__":
    unittest.main()
