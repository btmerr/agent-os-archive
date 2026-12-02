"""Engine credential files on a Fly worker (agentos/runner/engine_credentials.py).

Hermetic: every path is a temporary directory, the run user is a fake
password entry, and the exec at the end of the entrypoint step is a fake.
No test reads the real HOME, state root, or any credential.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from agentos.runner import credentials as credentials_mod
from agentos.runner import engine_credentials as ec
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.grok import GrokAdapter
from agentos.runner.opencode import OpenCodeAdapter

SECRETS = {
    "CLAUDE_CODE_OAUTH_TOKEN": "fixture-claude-value-7f3a",
    "XAI_API_KEY": "fixture-grok-value-91c2",
    "OPENCODE_API_KEY": "fixture-opencode-value-55d0",
}
ADAPTERS = {"claude": ClaudeAdapter, "grok": GrokAdapter, "opencode": OpenCodeAdapter}


def entry(home: Path, name: str = "agentos") -> SimpleNamespace:
    return SimpleNamespace(pw_name=name, pw_dir=str(home), pw_uid=os.getuid(),
                           pw_gid=os.getgid())


class Case(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.dict(os.environ, {}, clear=False))
        # Off a worker unless a test says otherwise: the core's check cell runs
        # these tests as the worker's run user, which made every state-root
        # read resolve to that user's real home (2026-11-05, 8 failures).
        self.enterContext(mock.patch.object(ec, "_on_linux", return_value=False))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.home = self.root / "data" / "home"
        self.home.mkdir(parents=True, mode=0o700)
        self.directory = self.home / ec.WORKER_CREDENTIAL_DIR

    def stage(self, engine, environ):
        return ec.stage(engine, environ, home=self.home, uid=os.getuid(), gid=os.getgid())


class StageTest(Case):
    def test_writes_only_this_engines_secret_owner_only(self):
        for engine, (name, filename) in ec.ENGINE_SECRETS.items():
            with self.subTest(engine=engine):
                self.assertEqual(self.stage(engine, dict(SECRETS)), "staged")
                path = self.directory / filename
                metadata = path.lstat()
                self.assertTrue(stat.S_ISREG(metadata.st_mode))
                self.assertEqual(stat.S_IMODE(metadata.st_mode), 0o600)
                self.assertEqual((metadata.st_uid, metadata.st_gid), (os.getuid(), os.getgid()))
                self.assertEqual(path.read_text(encoding="utf-8").strip(), SECRETS[name])
                for part in (self.home / ".local", self.home / ".local/state", self.directory):
                    self.assertEqual(stat.S_IMODE(part.stat().st_mode), 0o700)
                    self.assertEqual(part.stat().st_uid, os.getuid())
                other = {f for _, f in ec.ENGINE_SECRETS.values()} - {filename}
                self.assertFalse(other & set(os.listdir(self.directory)))
                path.unlink()
                self.assertEqual(os.listdir(self.directory), [])

    def test_device_login_engines_write_nothing(self):
        for engine in ("codex", "kimi", "muse", ""):
            self.assertEqual(self.stage(engine, dict(SECRETS)), "none")
        self.assertFalse((self.home / ".local").exists())

    def test_unset_secret_removes_the_stale_file(self):
        self.assertEqual(self.stage("grok", {"XAI_API_KEY": "old-value"}), "staged")
        self.assertEqual(self.stage("grok", {"XAI_API_KEY": "  "}), "removed")
        self.assertFalse((self.directory / "xai-api-key").exists())
        self.assertEqual(self.stage("grok", {}), "none")

    def test_restaging_replaces_the_file_and_never_follows_a_planted_link(self):
        self.stage("claude", {"CLAUDE_CODE_OAUTH_TOKEN": "first"})
        target = self.directory / "claude-oauth-token"
        decoy = self.root / "decoy"
        decoy.write_text("untouched", encoding="utf-8")
        target.unlink()
        target.symlink_to(decoy)
        self.assertEqual(self.stage("claude", {"CLAUDE_CODE_OAUTH_TOKEN": "second"}), "staged")
        self.assertFalse(target.is_symlink())
        self.assertEqual(target.read_text(encoding="utf-8").strip(), "second")
        self.assertEqual(decoy.read_text(encoding="utf-8"), "untouched")

    def test_refuses_a_symlinked_credential_directory(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.home / ".local").symlink_to(elsewhere)
        with self.assertRaises(OSError) as raised:
            self.stage("opencode", dict(SECRETS))
        self.assertEqual(os.listdir(elsewhere), [])
        self.assertNotIn(SECRETS["OPENCODE_API_KEY"], str(raised.exception))


class EntrypointStepTest(Case):
    def run_step(self, environ, argv=("--", "setpriv", "--reuid=agentos", "sleep", "infinity")):
        calls, lines = [], []
        code = ec.run(list(argv), environ, lookup=lambda name: entry(self.home),
                      execvpe=lambda *args: calls.append(args), log=lines.append)
        return code, calls, lines

    def test_child_environment_holds_no_secret_and_argv_passes_through(self):
        environ = {"AGENTOS_EXEC_ENGINE": "grok", "PATH": "/usr/bin", "HOME": str(self.home),
                   **SECRETS}
        code, calls, lines = self.run_step(environ)
        self.assertEqual(code, 0)
        (program, argv, child) = calls[0]
        self.assertEqual((program, argv), ("setpriv", ["setpriv", "--reuid=agentos", "sleep", "infinity"]))
        self.assertEqual(child, {"AGENTOS_EXEC_ENGINE": "grok", "PATH": "/usr/bin",
                                 "HOME": str(self.home)})
        self.assertEqual((self.directory / "xai-api-key").read_text().strip(), SECRETS["XAI_API_KEY"])
        self.assertEqual(sorted(os.listdir(self.directory)), ["xai-api-key"])
        text = "\n".join(lines) + json.dumps(calls)
        for value in SECRETS.values():
            self.assertNotIn(value, text)
        self.assertIn("ignored CLAUDE_CODE_OAUTH_TOKEN", text)

    def test_device_login_engine_still_scrubs_every_secret(self):
        code, calls, _ = self.run_step({"AGENTOS_EXEC_ENGINE": "codex", **SECRETS})
        self.assertEqual(code, 0)
        self.assertFalse(set(SECRETS) & set(calls[0][2]))
        self.assertFalse((self.home / ".local").exists())

    def test_usage_error_execs_nothing(self):
        code, calls, _ = self.run_step({"AGENTOS_EXEC_ENGINE": "claude", **SECRETS}, argv=("sleep",))
        self.assertEqual((code, calls), (64, []))
        self.assertFalse((self.home / ".local").exists())


class WorkerResolutionTest(Case):
    def on_worker(self, name="agentos"):
        self.enterContext(mock.patch.object(ec, "_on_linux", return_value=True))
        self.enterContext(mock.patch.object(ec.pwd, "getpwuid", return_value=entry(self.home, name)))

    def test_worker_home_comes_from_the_password_database(self):
        with mock.patch.object(ec, "_on_linux", return_value=False):
            self.assertIsNone(ec.worker_home())
        self.on_worker()
        os.environ["HOME"] = str(self.root / "importer-home")
        self.assertEqual(ec.worker_home(), self.home)

    def test_another_user_is_not_the_run_user(self):
        self.on_worker(name="root")
        self.assertIsNone(ec.worker_home())

    def test_each_adapter_reads_the_run_users_file_not_the_importers(self):
        self.on_worker()
        importer = self.root / "importer"
        importer.mkdir()
        os.environ["HOME"] = str(importer)
        os.environ["AGENTOS_STATE_ROOT"] = str(importer)
        for engine, adapter_class in ADAPTERS.items():
            name, filename = ec.ENGINE_SECRETS[engine]
            with self.subTest(engine=engine):
                decoy = importer / filename
                decoy.write_text("importer-value", encoding="utf-8")
                decoy.chmod(0o600)
                self.stage(engine, dict(SECRETS))
                executable = self.root / "bin" / engine
                executable.parent.mkdir(exist_ok=True)
                executable.write_text("#!/bin/sh\n", encoding="utf-8")
                executable.chmod(0o755)
                adapter = adapter_class(executable=executable, state_root_path=importer)
                run_dir = self.root / f"run-{engine}"
                run_dir.mkdir()
                if engine == "opencode":
                    environment = adapter.environment_for_run(run_dir=run_dir, network=False)
                else:
                    environment = adapter.environment()
                self.assertEqual(environment[name], SECRETS[name])
                self.assertIn(name, adapter.credential_environment_keys)
                argv = adapter.build_argv(worktree=self.root / "wt", prompt_path=run_dir / "prompt")
                self.assertNotIn(SECRETS[name], " ".join(argv))
                # The launcher moves it to the one-run pipe, never the request file.
                public, payload, _ = credentials_mod.split_environment(
                    environment, adapter.credential_environment_keys)
                self.assertNotIn(name, public)
                self.assertIn(SECRETS[name].encode(), payload)

    def test_off_a_worker_the_state_root_file_is_read(self):
        state = self.root / "state"
        state.mkdir()
        for engine, adapter_class in ADAPTERS.items():
            name, filename = ec.ENGINE_SECRETS[engine]
            with self.subTest(engine=engine):
                (state / filename).write_text(SECRETS[name], encoding="utf-8")
                (state / filename).chmod(0o600)
                self.assertEqual(ec.credential_path(filename, state), state / filename)
                adapter = adapter_class(state_root_path=state)
                reader = adapter.oauth_token if engine == "claude" else adapter.api_key
                self.assertEqual(reader(), SECRETS[name])

    def test_absent_file_adds_nothing(self):
        self.on_worker()
        self.assertNotIn("XAI_API_KEY", GrokAdapter().environment())
        env = OpenCodeAdapter().environment_for_run(run_dir=self.root / "r", network=False)
        self.assertNotIn("OPENCODE_API_KEY", env)


class NoDisclosureTest(Case):
    def test_unsafe_file_is_refused_without_the_value(self):
        state = self.root / "state"
        state.mkdir()
        for engine, adapter_class in ADAPTERS.items():
            name, filename = ec.ENGINE_SECRETS[engine]
            with self.subTest(engine=engine):
                path = state / filename
                path.write_text(SECRETS[name], encoding="utf-8")
                path.chmod(0o644)
                adapter = adapter_class(state_root_path=state)
                reader = adapter.oauth_token if engine == "claude" else adapter.api_key
                with self.assertRaisesRegex(RuntimeError, "mode 0600") as raised:
                    reader()
                self.assertNotIn(SECRETS[name], str(raised.exception))
                path.unlink()
                path.symlink_to(self.root)
                with self.assertRaises(RuntimeError) as raised:
                    reader()
                self.assertNotIn(SECRETS[name], str(raised.exception))

    def test_echoed_keys_are_redacted_from_run_summaries(self):
        state = self.root / "state"
        state.mkdir()
        for engine, name, filename in (("grok", "XAI_API_KEY", "xai-api-key"),
                                       ("opencode", "OPENCODE_API_KEY", "opencode-api-key")):
            with self.subTest(engine=engine):
                (state / filename).write_text(SECRETS[name], encoding="utf-8")
                (state / filename).chmod(0o600)
                value = SECRETS[name]
                if engine == "grok":
                    adapter = GrokAdapter(state_root_path=state)
                    adapter.environment()
                    stream = "\n".join(json.dumps(event) for event in (
                        {"type": "text", "data": f"echo {value}"},
                        {"type": "error", "message": f"bad key {value}"},
                        {"type": "end", "stopReason": "EndTurn", "usage": {"total_tokens": 1}}))
                else:
                    adapter = OpenCodeAdapter(state_root_path=state)
                    adapter.environment_for_run(run_dir=self.root / "r", network=False)
                    stream = "\n".join(json.dumps(event) for event in (
                        {"type": "text", "part": {"type": "text", "text": f"echo {value}"}},
                        {"type": "error", "error": {"message": f"bad key {value}"}}))
                summary = adapter.parse_stream(stream)
                self.assertIn("<redacted>", summary.final_message)
                self.assertNotIn(value, summary.final_message)
                self.assertTrue(summary.errors)
                self.assertNotIn(value, " ".join(summary.errors))


class RemoteLauncherTest(unittest.TestCase):
    def test_launcher_declares_the_adapters_credential_keys(self):
        from agentos.runner import remote
        prepared = SimpleNamespace(argv=("/usr/local/bin/grok",), stdin_mode="devnull",
                                   setup_artifacts=("state-root",))
        for engine, keys in (("grok", ("XAI_API_KEY",)), ("claude", ("CLAUDE_CODE_OAUTH_TOKEN",)),
                             ("codex", ())):
            with self.subTest(engine=engine), \
                    mock.patch("agentos.runner.process.launch") as launch:
                remote._launch_prepared_engine(
                    {"run_id": "r1", "engine": engine, "prompt": "p", "timeout_seconds": 5},
                    Path("/run/engine"), Path("/wt"), prepared, {"PATH": "/usr/bin"})
                self.assertEqual(launch.call_args.kwargs["credential_environment_keys"], keys)


if __name__ == "__main__":
    unittest.main()
