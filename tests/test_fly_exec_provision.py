"""tools/fly_exec_provision.py against a fake flyctl.

Hermetic: the runner is an in-memory Fly org, the token is a fixture file in
a temporary directory, and no process or network call is made.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
_SPEC = importlib.util.spec_from_file_location(
    "fly_exec_provision", ROOT / "tools" / "fly_exec_provision.py")
provision = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(provision)

TOKEN = "fixture-fly-token-3e9b1c"
IMAGE = "registry.fly.io/agentos-exec-claude:worker-20261008"
DIGEST = "a" * 64
PINNED = f"{IMAGE}@sha256:{DIGEST}"


class FakeFly:
    """flyctl for one org: apps, volumes and Machines by app."""

    def __init__(self, *, apps=(), echo_token=False, fail=None, deployed_image=PINNED):
        self.apps = set(apps)
        self.volumes: dict[str, list[dict]] = {}
        self.machines: dict[str, list[dict]] = {}
        self.calls: list[tuple[list[str], dict]] = []
        self.echo_token, self.fail, self.deployed_image = echo_token, fail, deployed_image

    def __call__(self, argv, *, env, cwd=None, **kwargs):
        self.calls.append((list(argv), dict(env)))
        command = argv[1:]
        if self.fail and command[0] == self.fail:
            return subprocess.CompletedProcess(argv, 1, "", f"denied for {env.get('FLY_API_TOKEN')}")
        app = command[command.index("--app") + 1] if "--app" in command else None
        output = []
        if command[:2] == ["apps", "list"]:
            output = [{"Name": name, "Organization": {"Slug": "personal"}} for name in self.apps]
        elif command[:2] == ["apps", "create"]:
            self.apps.add(command[2])
        elif command[:2] == ["volumes", "list"]:
            output = self.volumes.get(app, [])
        elif command[:2] == ["volumes", "create"]:
            index = sum(len(v) for v in self.volumes.values())
            self.volumes.setdefault(app, []).append(
                {"id": f"vol_fixture{index:04d}", "name": command[2], "state": "created",
                 "region": "lax"})
        elif command[0] == "deploy":
            machines = self.machines.setdefault(app, [])
            if not machines:
                machines.append({"id": f"m{len(self.machines):08d}", "state": "started",
                                 "config": {"image": self.deployed_image}})
            for row in machines:
                row["state"] = "started"
            text = f"deployed with {env.get('FLY_API_TOKEN')}" if self.echo_token else "deployed"
            return subprocess.CompletedProcess(argv, 0, text, "")
        elif command[:2] == ["machine", "list"]:
            output = self.machines.get(app, [])
        elif command[:2] == ["machine", "stop"]:
            for row in self.machines[app]:
                if row["id"] == command[2]:
                    row["state"] = "stopped"
        else:
            raise AssertionError(f"unexpected flyctl call {argv}")
        return subprocess.CompletedProcess(argv, 0, json.dumps(output), "")

    def mutations(self):
        return [argv[1:3] for argv, _ in self.calls
                if argv[1] in ("deploy",) or argv[2] in ("create", "stop")]


class ProvisionToolTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.token_path = self.tmp / "fly-api-token"
        self.token_path.write_text(TOKEN + "\n", encoding="utf-8")
        self.token_path.chmod(0o600)

    def main(self, *argv, runner, token_path=None):
        out, err = [], []
        code = provision.main(list(argv), runner=runner, token_path=token_path or self.token_path,
                              out=out.append, err=err.append)
        return code, "\n".join(out), "\n".join(err)

    def entries(self, text):
        return json.loads(text.split("hosts.json entries", 1)[1].split("\n", 1)[1])

    def test_dry_run_prints_commands_and_reads_no_token(self):
        fake = FakeFly()
        code, out, err = self.main("--image", IMAGE, "--all", "--dry-run", runner=fake,
                                   token_path=self.tmp / "absent")
        self.assertEqual((code, err, fake.calls), (0, "", []))
        for engine in provision.ENGINES:
            app = f"agentos-exec-{engine}"
            self.assertIn(f"+ fly apps create {app} --org personal  # if absent", out)
            self.assertIn(f"+ fly volumes create engine_home --app {app} --region lax --size 10 --yes",
                          out)
            self.assertIn(f"+ fly deploy --config fly.exec.toml --app {app} --image {IMAGE} "
                          f"--env AGENTOS_EXEC_ENGINE={engine} --ha=false --no-public-ips --yes", out)
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("hosts.json entries", out)

    def test_provisions_stops_and_prints_a_loadable_entry(self):
        fake = FakeFly()
        code, out, err = self.main("--image", IMAGE, "codex", runner=fake)
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(fake.mutations(), [["apps", "create"], ["volumes", "create"],
                                            ["deploy", "--config"], ["machine", "stop"]])
        self.assertEqual(fake.machines["agentos-exec-codex"][0]["state"], "stopped")
        [entry] = self.entries(out)
        self.assertEqual(entry["kind"], "fly")
        self.assertEqual(entry["engines"], ["codex"])
        self.assertEqual(entry["fly"], {
            "app": "agentos-exec-codex", "machine": "m00000001", "volume": "vol_fixture0000",
            "region": "lax", "image": PINNED,
            "size": {"cpu_kind": "performance", "cpus": 4, "memory_mb": 8192}})
        from agentos.runner.remote import RemoteHost
        self.assertEqual(RemoteHost.from_dict(entry).fly.app, "agentos-exec-codex")
        # The mirror, runs and worktrees live on the volume, not the root filesystem.
        self.assertEqual(entry["repository_path"], "/data/agentos/repository")

    def test_second_run_creates_nothing_and_prints_the_same_entries(self):
        fake = FakeFly()
        first = self.main("--image", IMAGE, "--all", runner=fake)
        creates = [m for m in fake.mutations() if m[1] == "create"]
        self.assertEqual(len(creates), 12)
        fake.calls.clear()
        second = self.main("--image", IMAGE, "--all", runner=fake)
        self.assertEqual((first[0], second[0]), (0, 0))
        self.assertFalse([m for m in fake.mutations() if m[1] == "create"])
        self.assertEqual(len([m for m in fake.mutations() if m[0] == "deploy"]), 6)
        self.assertEqual(self.entries(first[1]), self.entries(second[1]))
        self.assertEqual(len(self.entries(second[1])), 6)
        self.assertTrue(all(row["state"] == "stopped"
                            for rows in fake.machines.values() for row in rows))

    def test_refuses_any_other_app_before_running_anything(self):
        for target in ("agentos-exec-foo", "hermes", "agentos-core", "agentos-exec-"):
            with self.subTest(target=target):
                fake = FakeFly()
                code, out, err = self.main("--image", IMAGE, "codex", target, runner=fake)
                self.assertEqual((code, fake.calls), (2, []))
                self.assertIn("refused", err)
        self.assertEqual(provision.ALLOWED_APPS, {
            f"agentos-exec-{e}" for e in ("claude", "codex", "grok", "kimi", "opencode", "muse")})

    def test_token_is_only_in_the_child_environment(self):
        fake = FakeFly(echo_token=True)
        code, out, err = self.main("--image", IMAGE, "grok", runner=fake)
        self.assertEqual(code, 0)
        for argv, env in fake.calls:
            self.assertNotIn(TOKEN, " ".join(argv))
            self.assertEqual(env["FLY_API_TOKEN"], TOKEN)
            self.assertFalse(set(env) - {"PATH", "HOME", "FLY_API_TOKEN", "FLY_NO_UPDATE_CHECK"})
        self.assertNotIn(TOKEN, out + err)

    def test_failed_step_reports_without_the_token(self):
        fake = FakeFly(fail="deploy")
        code, out, err = self.main("--image", IMAGE, "claude", runner=fake)
        self.assertEqual(code, 2)
        self.assertIn("exited 1", err)
        self.assertIn("<redacted>", err)
        self.assertNotIn(TOKEN, out + err)
        self.assertFalse([m for m in fake.mutations() if m[0] == "machine"])

    def test_missing_token_and_unpinned_machine_image_are_refused(self):
        fake = FakeFly()
        code, _, err = self.main("--image", IMAGE, "kimi", runner=fake,
                                 token_path=self.tmp / "absent")
        self.assertEqual((code, fake.calls), (2, []))
        self.assertIn("no readable Fly API token", err)
        fake = FakeFly(deployed_image=IMAGE)
        code, out, err = self.main("--image", IMAGE, "kimi", runner=fake)
        self.assertEqual(code, 2)
        self.assertIn("not pinned by digest", err)
        self.assertNotIn("hosts.json entries", out)

    def test_requires_targets_or_all_and_a_plain_image(self):
        fake = FakeFly()
        self.assertEqual(self.main("--image", IMAGE, runner=fake)[0], 2)
        self.assertEqual(self.main("--image", IMAGE, "--all", "codex", runner=fake)[0], 2)
        self.assertEqual(self.main("--image=-x; rm", "codex", runner=fake)[0], 2)
        self.assertEqual(fake.calls, [])

    def test_machine_size_reads_both_fly_preset_shapes(self):
        config = self.tmp / "fly.exec.toml"
        for size, expected in (("shared-cpu-4x", ("shared", 4)), ("performance-4x", ("performance", 4))):
            config.write_text(f'[[vm]]\n  size = "{size}"\n  memory = "8gb"\n', encoding="utf-8")
            self.assertEqual(provision.machine_size(config),
                             {"cpu_kind": expected[0], "cpus": expected[1], "memory_mb": 8192})
        config.write_text('[[vm]]\n  size = "gpu-a100"\n  memory = "8gb"\n', encoding="utf-8")
        with self.assertRaises(provision.ProvisionError):
            provision.machine_size(config)


if __name__ == "__main__":
    unittest.main()
