"""Hermetic proofs for the Fly-native bench cell primitives.

Everything runs against fake HTTP and fake process-runner seams; no network,
no Docker, no credentials. The shapes pinned here are the ones the live
M1-M3 iteration proved against real Machines on 2026-08-31.
"""

import base64
import importlib.util
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

_SPEC = importlib.util.spec_from_file_location(
    "software_eval_fly",
    Path(__file__).resolve().parent.parent / "tools" / "software_eval_fly.py")
sef = importlib.util.module_from_spec(_SPEC)
sys.modules["software_eval_fly"] = sef
_SPEC.loader.exec_module(sef)


class FakeHttp:
    def __init__(self):
        self.requests = []
        self.responses = []
        self.files = {}

    def __call__(self, method, url, body, headers, timeout):
        self.requests.append((method, url, body, headers))
        if self.responses:
            return self.responses.pop(0)
        if "/exec" in url and body:
            command = json.loads(body)["command"][2]
            return 200, json.dumps(self._exec(command))
        return 200, "{}"

    def _exec(self, command: str) -> dict:
        if command.startswith("rm -f "):
            self.files.pop(command.split()[-1], None)
            return {"stdout": "", "exit_code": 0}
        if command.startswith("printf %s "):
            rest = command[len("printf %s "):]
            chunk, _, dest = rest.partition(" >> ")
            self.files[dest] = self.files.get(dest, "") + chunk
            return {"stdout": "", "exit_code": 0}
        if command.startswith("base64 -d "):
            source = command.split()[2]
            dest = command.split(" > ")[1].split(" && ")[0]
            decoded = base64.b64decode(self.files.get(source, ""))
            self.files[dest] = decoded
            return {"stdout": str(len(decoded)), "exit_code": 0}
        if command.startswith("base64 -w0 "):
            source = command.split()[-1]
            content = self.files.get(source, b"")
            if isinstance(content, str):
                content = content.encode()
            return {"stdout": base64.b64encode(content).decode(),
                    "exit_code": 0}
        if command.startswith("cat "):
            source = command.split()[1]
            content = self.files.get(source)
            if content is None:
                return {"stdout": "", "exit_code": 1}
            if isinstance(content, bytes):
                content = content.decode()
            return {"stdout": content, "exit_code": 0}
        return {"stdout": "detached", "exit_code": 0}


def machines(http):
    return sef.FlyCellMachines(
        app="bench-app", region="lax", token="FlyV1 secret-token",
        http=http, sleep=lambda _s: None)


class TransportTest(unittest.TestCase):
    def test_token_rides_only_the_authorization_header(self):
        http = FakeHttp()
        http.responses.append((200, json.dumps({"id": "m-1"})))
        client = machines(http)
        machine_id = client.create(
            name="cell-x", image="registry.fly.io/app@sha256:" + "ab" * 32,
            files=[{"guest_path": "/root/x", "raw_value": "eA=="}])
        self.assertEqual(machine_id, "m-1")
        method, url, body, headers = http.requests[0]
        self.assertEqual(method, "POST")
        self.assertIn("/apps/bench-app/machines", url)
        self.assertEqual(headers["Authorization"], "Bearer FlyV1 secret-token")
        self.assertNotIn("secret-token", body.decode())
        config = json.loads(body)["config"]
        self.assertEqual(config["restart"], {"policy": "no"})
        self.assertEqual(config["guest"], sef.CELL_GUEST)

    def test_create_without_id_and_api_error_both_raise_redacted(self):
        http = FakeHttp()
        http.responses.append((200, "{}"))
        with self.assertRaises(sef.FlyCellError):
            machines(http).create(name="x", image="i", files=[])
        http.responses.append((500, "boom FlyV1 secret-token boom"))
        with self.assertRaises(sef.FlyCellError) as ctx:
            machines(http).create(name="x", image="i", files=[])
        self.assertNotIn("secret-token", str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))

    def test_exec_timeout_is_capped_at_the_api_limit(self):
        http = FakeHttp()
        client = machines(http)
        client.exec("m-1", "echo hi", timeout=9999)
        _, _, body, _ = http.requests[-1]
        self.assertEqual(
            json.loads(body)["timeout"], sef.EXEC_TIMEOUT_CAP_SECONDS)

    def test_ship_and_pull_round_trip_chunked(self):
        http = FakeHttp()
        client = machines(http)
        payload = ("x" * 20000).encode()
        client.ship_bytes("m-1", payload, "/root/blob.bin")
        chunk_writes = [r for r in http.requests
                        if b"printf %s" in (r[2] or b"")]
        self.assertGreater(len(chunk_writes), 1)
        self.assertEqual(client.pull_file("m-1", "/root/blob.bin"), payload)

    def test_ship_size_mismatch_raises(self):
        http = FakeHttp()
        client = machines(http)
        original = FakeHttp._exec

        def corrupting(self_fake, command):
            result = original(self_fake, command)
            if command.startswith("base64 -d "):
                result = dict(result, stdout="1")
            return result

        http._exec = corrupting.__get__(http)
        with self.assertRaises(sef.FlyCellError):
            client.ship_bytes("m-1", b"abcdef", "/root/blob.bin")

    def test_detached_run_and_done_poll(self):
        http = FakeHttp()
        client = machines(http)
        client.run_detached(
            "m-1", "python3 /root/driver.py",
            log_path="/root/run.log", done_path="/root/done",
            timeout_seconds=3300)
        _, _, body, _ = http.requests[-1]
        command = json.loads(body)["command"][2]
        self.assertIn("nohup", command)
        self.assertIn("HOME=/root", command)
        self.assertIn("timeout 3300", command)
        http.files["/root/done"] = "0\n"
        self.assertEqual(
            client.poll_done("m-1", "/root/done", deadline_seconds=10), 0)

    def test_poll_deadline_raises(self):
        http = FakeHttp()
        with self.assertRaises(sef.FlyCellError):
            machines(http).poll_done(
                "m-1", "/root/never", deadline_seconds=0)


class ImageBuildTest(unittest.TestCase):
    def test_build_returns_digest_reference(self):
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            meta = Path(tmp) / "buildmeta.json"

            def run(argv, **kwargs):
                meta.write_text(json.dumps(
                    {"containerimage.digest": "sha256:" + "cd" * 32}))
                self.assertIn("--push", argv)
                self.assertIn("--platform", argv)
                return SimpleNamespace(returncode=0, stdout="", stderr="")

            ref = sef.build_cell_image(
                task_image="starryzhang/task:x",
                tag="registry.fly.io/app:cell-x",
                dockerfile_dir=Path(tmp),
                repo_archive=Path(tmp) / "repo.tar.gz", run=run)
        self.assertEqual(ref, "registry.fly.io/app@sha256:" + "cd" * 32)

    def test_build_failure_raises(self):
        import tempfile

        def run(argv, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="no daemon")

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(sef.FlyCellError):
                sef.build_cell_image(
                    task_image="t", tag="r:x", dockerfile_dir=Path(tmp),
                    repo_archive=Path(tmp) / "r.tar.gz", run=run)




class DirectCellBackendTest(unittest.TestCase):
    def _backend(self, http):
        from types import SimpleNamespace

        def env_factory(**kw):
            return SimpleNamespace(**kw)

        def outcome_factory(status, reason=None, quota=None):
            return SimpleNamespace(status=status, reason=reason, quota=quota)

        return sef.FlyDirectCellBackend(
            machines=machines(http),
            cell_images={"task-1": {"image": "reg/app@sha256:" + "ab" * 32,
                                    "rootfs_size_mb": 20480}},
            credential_files=[{"guest_path": "/root/x", "raw_value": "eA=="}],
            environment_factory=env_factory,
            outcome_factory=outcome_factory,
            quota_pause_states=frozenset({"exhausted"}),
            quota_classifier=lambda *a, **k: None,
            run_timeout_seconds=60)

    def test_provision_run_patch_lifecycle(self):
        import tempfile

        http = FakeHttp()
        http.responses.append((200, json.dumps({"id": "m-9"})))
        http.responses.append((200, json.dumps({"state": "started"})))
        backend = self._backend(http)
        with tempfile.TemporaryDirectory() as tmp:
            env = backend.provision(
                root=Path(tmp), cell_id="task-1::fixed_spec::direct_codex",
                task={"task_id": "task-1", "base_commit": "c" * 40})
            self.assertEqual(env.repo_root, "/testbed")
            create_body = json.loads(http.requests[0][2])
            self.assertEqual(create_body["config"]["rootfs_size_mb"], 20480)
            self.assertEqual(
                create_body["config"]["env"],
                {"AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell"})
            http.files["/root/cell-done"] = "0\n"
            http.files["/root/cell-run.log"] = "done"
            outcome = backend.run(env=env, prompt="fix it", model=None,
                                  resume_session_id=None)
            self.assertEqual(outcome.status, "succeeded")
            detached = [json.loads(r[2])["command"][2]
                        for r in http.requests
                        if r[2] and b"nohup" in r[2]]
            self.assertTrue(any("network_access=true" in c for c in detached))
            import base64 as b64mod
            patch_cmd_responses = []
            original = FakeHttp._exec

            def with_patch(self_fake, command):
                if "git diff --cached" in command:
                    return {"stdout": b64mod.b64encode(
                        b"diff --git a b").decode(), "exit_code": 0}
                return original(self_fake, command)

            http._exec = with_patch.__get__(http)
            patch = backend.patch_of(env)
            self.assertEqual(patch, "diff --git a b")
            destroys = [r for r in http.requests
                        if r[0] == "DELETE" and "machines/m-9" in r[1]]
            self.assertEqual(len(destroys), 1)

    def test_unknown_task_image_refuses(self):
        http = FakeHttp()
        backend = self._backend(http)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(sef.FlyCellError):
                backend.provision(root=Path(tmp), cell_id="x",
                                  task={"task_id": "unknown",
                                        "base_commit": "c" * 40})




if __name__ == "__main__":
    unittest.main()
