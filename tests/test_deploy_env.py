"""Regression tests for the shared serve restart posture."""

from __future__ import annotations

import importlib.util
import io
import json
import os
import plistlib
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import venv
from unittest import mock

from agentos import deploy as deploy_mod


ROOT = Path(__file__).resolve().parents[1]
DEPLOY_PATH = ROOT / "tools" / "deploy.sh"
POSTURE_PATH = ROOT / "tools" / "deploy_posture.env"
TEST_GATE_PATH = ROOT / "tools" / "test_gate.py"


def _deployer_with_token(tmp: Path) -> deploy_mod.Deployer:
    state_root = tmp / "state"
    state_root.mkdir()
    (state_root / "agent-token").write_text("test-token-value\n")
    config = deploy_mod.DeployConfig(
        repo=ROOT, python=Path(sys.executable), state_root=state_root)
    return deploy_mod.Deployer(config)


def load_installer():
    path = ROOT / "tools" / "install-continuous-deploy.py"
    spec = importlib.util.spec_from_file_location("deploy_installer_env", path)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def shell_posture(path: Path, environment: dict[str, str] | None = None):
    names = load_installer().POSTURE_ENV
    script = '. "$1"\n' + "\n".join(
        f"printf '%s\\0' \"${{{name}-}}\"" for name in names)
    result = subprocess.run(
        ["bash", "-c", script, "posture-reader", str(path)],
        env={"PATH": os.environ.get("PATH", "")} | (environment or {}),
        check=True, capture_output=True,
    )
    return dict(zip(names, result.stdout.decode().split("\0")[:-1]))


class DeployPostureTests(unittest.TestCase):
    def test_installer_preserves_explicit_toolchain_and_rejects_relative_path(self):
        installer = load_installer()
        toolchain = "/Library/Developer/CommandLineTools"
        data = installer.launch_agent(ROOT, Path(sys.executable), Path('/fixture/state'),
                                      env={'DEVELOPER_DIR': toolchain})
        self.assertEqual(data['EnvironmentVariables']['DEVELOPER_DIR'], toolchain)
        with self.assertRaisesRegex(SystemExit, 'DEVELOPER_DIR must be an absolute path'):
            installer.managed_environment({'DEVELOPER_DIR': 'relative/toolchain'})
        self.assertNotIn('DEVELOPER_DIR', installer.managed_environment({}))

    def test_deploy_cli_and_installer_preserve_virtual_environment_python(self):
        from agentos import cli

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            environment = root / 'python-environment'
            venv.EnvBuilder(with_pip=False, symlinks=True).create(environment)
            python = environment / 'bin' / 'python'
            self.assertTrue(python.is_symlink())
            self.assertNotEqual(python, python.resolve())
            relative = Path(os.path.relpath(python))
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch('sys.stdout', new_callable=io.StringIO), \
                    mock.patch.object(deploy_mod, 'deploy_once', return_value={'status': 'fixture'}) as deploy:
                self.assertEqual(cli.main(['deploy-once', '--repo', str(ROOT),
                    '--python', str(relative), '--state-root', str(root / 'state')]), 0)
            configured = deploy.call_args.args[0].python
            self.assertEqual(configured, python)
            installer = load_installer()
            run = mock.Mock(return_value=subprocess.CompletedProcess([], 0, '', ''))
            with mock.patch.dict(os.environ, {}, clear=True), \
                    mock.patch('sys.stdout', new_callable=io.StringIO), \
                    mock.patch.object(installer, 'prepare_deploy_checkout', return_value=ROOT):
                path = installer.install(ROOT, relative, root / 'state', interval=60,
                    home=root / 'home', run=run)
            arguments = plistlib.loads(path.read_bytes())['ProgramArguments']
            self.assertEqual(arguments[0], str(python))
            self.assertEqual(arguments[arguments.index('--python') + 1], str(python))
            result = subprocess.run([str(configured), '-c', 'import sys; print(sys.prefix)'],
                check=True, capture_output=True, text=True)
            self.assertEqual(Path(result.stdout.strip()).resolve(), environment)

    def test_both_readers_leave_engine_slots_to_the_registry(self) -> None:
        installer = load_installer()
        expected = {
            "AGENTOS_DISABLED_ENGINES": "hermes",
            "AGENTOS_REPO_SLOTS": "default=5",
            "AGENTOS_FLY_GATE_IMAGE": "registry.fly.io/agentos-stage1-probe",
            "AGENTOS_FLY_GATE_APP": "agentos-stage1-probe",
            "AGENTOS_FLY_GATE_REGION": "lax",
            "AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK": "0",
        }
        shell = shell_posture(POSTURE_PATH)
        self.assertEqual(shell["AGENTOS_ENGINE_SLOTS"], "")
        self.assertEqual(
            {name: value for name, value in shell.items()
             if name != "AGENTOS_ENGINE_SLOTS"},
            expected,
        )
        self.assertEqual(installer.deploy_posture(), expected)
        self.assertEqual(installer.resolved_deploy_posture({}), expected)

    def test_exported_value_overrides_file_for_both_readers(self) -> None:
        installer = load_installer()
        override = {
            "AGENTOS_ENGINE_SLOTS": "codex=4,claude=3",
            "AGENTOS_REPO_SLOTS": "exported-value",
        }
        shell = shell_posture(POSTURE_PATH, override)
        resolved = installer.resolved_deploy_posture(override)
        for name, value in override.items():
            self.assertEqual(shell[name], value)
            self.assertEqual(resolved[name], value)

    def test_absent_disabled_engines_entry_disables_nothing(self) -> None:
        installer = load_installer()
        content = "\n".join(
            line for line in POSTURE_PATH.read_text().splitlines()
            if not line.startswith("AGENTOS_DISABLED_ENGINES=")
        ) + "\n"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "posture.env"
            path.write_text(content)
            self.assertEqual(shell_posture(path)["AGENTOS_DISABLED_ENGINES"], "")
            self.assertNotIn(
                "AGENTOS_DISABLED_ENGINES",
                installer.resolved_deploy_posture({}, path=path),
            )

    def test_manual_wrapper_sources_and_exports_posture_for_delegation(
        self,
    ) -> None:
        deploy = DEPLOY_PATH.read_text(encoding="utf-8")
        self.assertIn('. "$POSTURE_FILE"', deploy)
        self.assertIn(
            "export AGENTOS_ADMISSION AGENTOS_DISABLED_ENGINES "
            "AGENTOS_ENGINE_SLOTS AGENTOS_REPO_SLOTS", deploy)
        self.assertIn("-m agentos deploy-once", deploy)
        posture_block = '. "$1"' + deploy.split('. "$POSTURE_FILE"', 1)[1].split('\nDEPLOY_CHECKOUT=', 1)[0]
        reader = '\nexec "$2" -c \'import json, os; print(json.dumps({k:v for k,v in os.environ.items() if k.startswith("AGENTOS_FLY_GATE_")}))\''
        with tempfile.TemporaryDirectory() as directory:
            posture = Path(directory) / 'posture.env'
            for value in ('0', '1'):
                posture.write_text(POSTURE_PATH.read_text().replace('FALLBACK-0}', f'FALLBACK-{value}}}'))
                result = subprocess.run(['bash', '-c', posture_block + reader, 'posture-export',
                    str(posture), sys.executable], env={'PATH': os.environ.get('PATH', '')},
                    check=True, capture_output=True, text=True)
                exported = json.loads(result.stdout)
                self.assertEqual(exported['AGENTOS_FLY_GATE_ALLOW_LOCAL_FALLBACK'], value)
                self.assertEqual(exported['AGENTOS_FLY_GATE_APP'], 'agentos-stage1-probe')
        for hardcoded in (
            "codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1",
            "default=3",
            "optimistic",
        ):
            self.assertNotIn(hardcoded, deploy)

    def test_installer_prints_applied_posture(self) -> None:
        source = (ROOT / "tools" / "install-continuous-deploy.py").read_text()
        self.assertIn('print("LaunchAgent posture: "', source)


class ServiceEnvironmentTests(unittest.TestCase):
    """Pin the serve-spawn environment contract in Deployer.service_environment:
    every AGENTOS_* variable in the driver's own environment reaches the
    spawned serve except the named RECOMPUTED_SERVICE_ENV / STRIPPED_SERVICE_ENV
    exceptions, and configured module-default keys win via setdefault."""

    def test_arbitrary_configured_agentos_variables_reach_serve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            overrides = {
                "AGENTOS_DISABLED_ENGINES": "hermes",
                "AGENTOS_ENGINE_SLOTS": "codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1",
            }
            with mock.patch.dict(os.environ, overrides):
                env = deployer.service_environment()
            for name, value in overrides.items():
                self.assertEqual(env[name], value)

    def test_configured_module_defaults_are_preserved_not_clobbered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            overrides = {
                "AGENTOS_TS_IDENTITY": "configured-identity@example.com",
                "AGENTOS_NTFY_TOPIC": "configured-topic",
                "AGENTOS_GROK_BIN": "/configured/path/to/grok",
            }
            with mock.patch.dict(os.environ, overrides):
                env = deployer.service_environment()
            for name, value in overrides.items():
                self.assertEqual(env[name], value)

    def test_unconfigured_defaults_use_installed_grok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            scrubbed = {
                name: os.environ[name] for name in
                ("AGENTOS_TS_IDENTITY", "AGENTOS_GROK_BIN")
                if name in os.environ
            }
            selected = Path("/installed/normal/grok")
            with mock.patch.dict(os.environ, {}, clear=False), mock.patch.object(
                    deploy_mod.GrokAdapter, "resolve_executable", return_value=selected):
                for name in scrubbed:
                    del os.environ[name]
                env = deployer.service_environment()
            self.assertEqual(env["AGENTOS_TS_IDENTITY"], deploy_mod.TS_IDENTITY)
            self.assertEqual(env["AGENTOS_GROK_BIN"], str(selected))

    def test_grok_pins_are_preserved_verbatim_without_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            rollback = str(Path.home() / ".grok/downloads/grok-macos-aarch64")
            for value in (rollback, "/missing/explicit/grok", "~/owner/grok", ""):
                with self.subTest(pin=value), mock.patch.dict(
                        os.environ, {"AGENTOS_GROK_BIN": value}), mock.patch.object(
                        deploy_mod.GrokAdapter, "resolve_executable") as resolve:
                    self.assertEqual(deployer.service_environment()["AGENTOS_GROK_BIN"], value)
                    resolve.assert_not_called()

    def test_missing_grok_does_not_block_deployment_of_other_engines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            # service_environment reads HEAD of this repository with git. Inside
            # contained verification the worktree belongs to the cell parent and
            # only the harness's GIT_CONFIG safe.directory override lets the
            # sandbox user read it; a full scrub dropped it and this test alone
            # died on "dubious ownership" on the core (2026-10-21).
            git_overrides = {name: value for name, value in os.environ.items()
                             if name.startswith("GIT_CONFIG")}
            with mock.patch.dict(os.environ, git_overrides, clear=True), mock.patch.object(
                    deploy_mod.GrokAdapter, "resolve_executable",
                    side_effect=deploy_mod.AdapterError("executable.missing", "grok")):
                env = deployer.service_environment()
            self.assertEqual(env["AGENTOS_GROK_BIN"], str(Path.home() / ".grok/bin/grok"))
            self.assertNotIn("downloads", env["AGENTOS_GROK_BIN"])

    def test_recomputed_keys_overwrite_configured_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            overrides = {name: "should-not-survive"
                         for name in deploy_mod.RECOMPUTED_SERVICE_ENV}
            with mock.patch.dict(os.environ, overrides):
                env = deployer.service_environment()
            self.assertEqual(
                env["AGENTOS_STATE_ROOT"], str(deployer.config.state_root))
            self.assertEqual(
                env["AGENTOS_BUILD_COMMIT"], deployer._output("rev-parse", "HEAD"))
            self.assertEqual(env["AGENTOS_AGENT_TOKEN"], "test-token-value")
            for name in deploy_mod.RECOMPUTED_SERVICE_ENV:
                self.assertNotEqual(env[name], "should-not-survive")

    def test_stripped_keys_are_absent_from_spawned_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            overrides = {name: "should-be-stripped"
                         for name in deploy_mod.STRIPPED_SERVICE_ENV}
            with mock.patch.dict(os.environ, overrides):
                env = deployer.service_environment()
            for name in deploy_mod.STRIPPED_SERVICE_ENV:
                self.assertNotIn(name, env)


class GateEnvironmentTests(unittest.TestCase):
    """Pin the candidate-gate environment contract in
    Deployer.gate_environment: every ambient AGENTOS_* variable is stripped
    from the gate child's environment except the named GATE_ENV_PIN
    exceptions, and non-AGENTOS_* passthroughs survive untouched. This is
    defense in depth once deployed: tools/test_gate.py separately
    self-scrubs its own process by default regardless of this driver (see
    GateSelfScrubTests below), so the gate renders the same verdict even
    under a driver that predates this strip."""

    def test_hostile_ambient_posture_never_reaches_the_gate_child(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            hostile = {
                "AGENTOS_BRAIN": "on",
                "AGENTOS_ENGINE_SLOTS": "codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1",
                "AGENTOS_NTFY_TOPIC": "hostile-topic",
                "AGENTOS_DISABLED_ENGINES": "hermes",
                "AGENTOS_STATE_ROOT": "/tmp/hostile-state-root",
                "AGENTOS_GATE_LOAD_SCALING": "0",
                "AGENTOS_TS_IDENTITY": "hostile@example.com",
            }
            with mock.patch.dict(os.environ, hostile):
                env = deployer.gate_environment()
            for name in hostile:
                if name not in deploy_mod.GATE_ENV_PIN:
                    self.assertNotIn(name, env)
            forced = deploy_mod.GATE_ENV_PIN | {deploy_mod.GATE_SCRUBBED_ENV_VAR}
            self.assertFalse(any(
                name.startswith("AGENTOS_") and name not in forced
                for name in env
            ), f"ambient AGENTOS_* leaked into the gate child env: {env}")

    def test_pin_list_survives_and_named_passthroughs_are_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            pinned = {name: f"pinned-{name}" for name in deploy_mod.GATE_ENV_PIN}
            passthroughs = {
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", ""),
                "DEVELOPER_DIR": "/configured/developer-dir",
            }
            with mock.patch.dict(os.environ, {**pinned, **passthroughs}):
                env = deployer.gate_environment()
            for name, value in pinned.items():
                self.assertEqual(env[name], value)
            for name, value in passthroughs.items():
                self.assertEqual(env[name], value)

    def test_gate_forces_its_own_keys_regardless_of_ambient_values(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            overrides = {
                "PYTHONDONTWRITEBYTECODE": "0",
                deploy_mod.GATE_SCRUBBED_ENV_VAR: "0",
            }
            with mock.patch.dict(os.environ, overrides):
                env = deployer.gate_environment()
            self.assertEqual(env["PYTHONDONTWRITEBYTECODE"], "1")
            self.assertEqual(env[deploy_mod.GATE_SCRUBBED_ENV_VAR], "1")

    def test_legacy_scrubbed_env_signal_is_now_redundant_but_harmless(
        self,
    ) -> None:
        """deploy.py still forces GATE_SCRUBBED_ENV_VAR into the gate child
        as defense in depth once deployed, but tools/test_gate.py no longer
        reads that signal: its own default startup scrub strips every
        ambient AGENTOS_* variable -- including this one -- regardless of
        what driver (if any) set it or to what value."""
        with tempfile.TemporaryDirectory() as tmp:
            deployer = _deployer_with_token(Path(tmp))
            env = deployer.gate_environment()
        self.assertEqual(env[deploy_mod.GATE_SCRUBBED_ENV_VAR], "1")
        gate_source = TEST_GATE_PATH.read_text()
        self.assertNotIn(deploy_mod.GATE_SCRUBBED_ENV_VAR, gate_source)


class GateSelfScrubTests(unittest.TestCase):
    """Pin tools/test_gate.py's own startup self-scrub: by default it strips
    every ambient AGENTOS_* variable from its own process before spawning
    any shard, regardless of which driver -- including none at all --
    launched it; AGENTOS_GATE_KEEP_ENV=1 opts out, preserves ambient posture,
    and announces the env-tainted run loudly. Gate-owned fixture settings
    still override ambient values."""

    HOSTILE = {
        "AGENTOS_BRAIN": "on",
        "AGENTOS_ENGINE_SLOTS": "codex=1,claude=1,grok=1,kimi=1,opencode=1,muse=1",
        "AGENTOS_NTFY_TOPIC": "hostile-topic",
        "AGENTOS_GATE_SCRUBBED_ENV": "0",
        "AGENTOS_DISK_FLOOR_BYTES": "12345",
    }

    def _foreign_repo_with_probe(self, tmp: Path) -> Path:
        """A copied gate + one test module that reports its own AGENTOS_*
        env back to the caller, in a repo whose origin is not
        btmerr/agent-os-v1 so the gate runs portable (uncalibrated) lanes
        and does not require the probe module to be registered in the
        copied tests/gate_manifest.json."""
        remote = tmp / "origin.git"
        root = tmp / "repo"
        subprocess.run(
            ["git", "init", "--bare", "-q", str(remote)], check=True)
        subprocess.run(
            ["git", "init", "-q", "-b", "main", str(root)], check=True)
        subprocess.run(
            ["git", "-C", str(root), "config", "user.email",
             "test@example.test"], check=True)
        subprocess.run(
            ["git", "-C", str(root), "config", "user.name", "Test"],
            check=True)
        (root / "tools").mkdir()
        (root / "tests").mkdir()
        (root / "tools" / "test_gate.py").write_bytes(
            TEST_GATE_PATH.read_bytes())
        (root / "tests" / "gate_manifest.json").write_bytes(
            (ROOT / "tests" / "gate_manifest.json").read_bytes())
        (root / "tests" / "test_probe.py").write_text(
            "import json, os, unittest\n"
            "class T(unittest.TestCase):\n"
            "    def test_probe(self) -> None:\n"
            "        seen = {k: v for k, v in os.environ.items()\n"
            "                if k.startswith('AGENTOS_')\n"
            "                and k != 'AGENTOS_STATE_ROOT'}\n"
            "        with open(os.environ['PROBE_OUT'], 'w') as handle:\n"
            "            json.dump(seen, handle)\n"
        )
        subprocess.run(["git", "-C", str(root), "add", "."], check=True)
        subprocess.run(
            ["git", "-C", str(root), "commit", "-qm", "foreign"], check=True)
        subprocess.run(
            ["git", "-C", str(root), "remote", "add", "origin", str(remote)],
            check=True)
        subprocess.run(
            ["git", "-C", str(root), "push", "-qu", "origin", "main"],
            check=True)
        return root

    def _run_gate(self, tmp: Path, extra_env: dict[str, str]):
        root = self._foreign_repo_with_probe(tmp)
        probe_out = tmp / "probe.json"
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "TMPDIR": os.environ.get("TMPDIR", tempfile.gettempdir()),
            "PROBE_OUT": str(probe_out),
        }
        env.update(extra_env)
        result = subprocess.run(
            [sys.executable, "tools/test_gate.py"], cwd=root, env=env,
            capture_output=True, text=True, timeout=60,
        )
        seen = json.loads(probe_out.read_text()) if probe_out.exists() else None
        return result, seen

    def test_hostile_ambient_posture_is_scrubbed_with_no_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result, seen = self._run_gate(Path(tmp), self.HOSTILE)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, {"AGENTOS_DISK_FLOOR_BYTES": "0"})
        self.assertNotIn(
            "AGENTOS_GATE_KEEP_ENV", result.stdout + result.stderr)

    def test_keep_env_opt_out_preserves_posture_and_warns_loudly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            extra = dict(self.HOSTILE)
            extra["AGENTOS_GATE_KEEP_ENV"] = "1"
            result, seen = self._run_gate(Path(tmp), extra)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(seen, {**extra, "AGENTOS_DISK_FLOOR_BYTES": "0"})
        self.assertIn(
            "AGENTOS_GATE_KEEP_ENV", result.stdout + result.stderr)
        self.assertIn("env-tainted", result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
