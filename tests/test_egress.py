"""The executor egress cell: destination grammar, the policy decision, the
run manifest, the loopback allow-list proxy, the supervisor lifecycle, and,
where the host has sandbox-exec, the real loopback-only profile around a real
subprocess talking through the real proxy."""

import base64
import json
import os
import socket
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from agentos.runner import egress, sandbox
from agentos.runner.adapter import AdapterError, RunContext, executor_cell
from agentos.runner.claude import ClaudeAdapter
from agentos.runner.codex import CodexAdapter
from agentos.runner.hermes import HermesAdapter
from agentos.runner.process import ProcessError, launch
from tests.support import wait_until


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self):
        while True:
            data = self.request.recv(4096)
            if not data:
                return
            self.request.sendall(data)


class _EchoServer:
    """A loopback TCP echo the proxy can tunnel to: the upstream stand-in."""

    def __enter__(self):
        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), _EchoHandler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()


TOKEN = "run-token-for-tests"


def _credential(token: str) -> str:
    return base64.b64encode(f"{egress.PROXY_USER}:{token}".encode()).decode()


def _connect_through(proxy_port: int, target: str, payload: bytes = b"", *,
                     token: str | None = TOKEN) -> tuple[bytes, bytes]:
    """CONNECT to ``target`` through the proxy; return (status line, echoed bytes)."""
    auth = f"Proxy-Authorization: Basic {_credential(token)}\r\n" if token else ""
    with socket.create_connection(("127.0.0.1", proxy_port), timeout=5) as client:
        client.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n{auth}\r\n".encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = client.recv(4096)
            if not chunk:
                break
            head += chunk
        status = head.split(b"\r\n", 1)[0]
        if not status.startswith(b"HTTP/1.1 200") or not payload:
            return status, b""
        client.sendall(payload)
        echoed = b""
        while len(echoed) < len(payload):
            chunk = client.recv(4096)
            if not chunk:
                break
            echoed += chunk
        return status, echoed


def _log_entries(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line]


class TargetTest(unittest.TestCase):
    def test_hostnames_default_to_https(self):
        self.assertEqual(egress.normalize_target("API.OpenAI.com"), "api.openai.com:443")
        self.assertEqual(egress.normalize_target("chatgpt.com:443 "), "chatgpt.com:443")
        self.assertEqual(egress.normalize_target("example.org:*"), "example.org:*")

    def test_addresses_are_canonical(self):
        self.assertEqual(egress.normalize_target("198.51.100.7"), "198.51.100.7:443")
        self.assertEqual(egress.normalize_target("198.51.100.7:8443"), "198.51.100.7:8443")
        self.assertEqual(egress.normalize_target("2001:db8::7"), "[2001:db8::7]:443")
        self.assertEqual(egress.normalize_target("[2001:DB8:0::7]:443"), "[2001:db8::7]:443")

    def test_urls_paths_and_bad_ports_are_refused(self):
        for value in ("https://api.openai.com", "api.openai.com/v1", "", "host:0",
                      "host:70000", "host:abc", "[2001:db8::7", "[2001:db8::7]x",
                      "two words:443"):
            with self.subTest(value=value):
                with self.assertRaises(egress.EgressError) as raised:
                    egress.normalize_target(value)
                self.assertEqual(raised.exception.code, "egress.target_invalid")

    def test_loopback_detection(self):
        self.assertTrue(egress.is_loopback_target("localhost:8443"))
        self.assertTrue(egress.is_loopback_target("127.0.0.1:80"))
        self.assertTrue(egress.is_loopback_target("[::1]:443"))
        self.assertFalse(egress.is_loopback_target("api.openai.com:443"))
        self.assertFalse(egress.is_loopback_target("198.51.100.7:443"))


class PolicyTest(unittest.TestCase):
    def _envelope(self, destinations):
        from agentos.mission import (
            classified_network_destinations, default_authority_envelope)
        payload = {"network": True, "writable_paths": []}
        envelope = default_authority_envelope(payload)
        allowed = classified_network_destinations(destinations)
        envelope["network_destinations"] = {
            "granted": {"allowed": allowed},
            "enforced": all(item["enforced"] for item in allowed),
            "rationale": "declared",
        }
        return {**payload, "authority_envelope": envelope}

    def test_open_mode_never_scopes(self):
        self.assertEqual(egress.mission_egress({"network": True}, mode="open"), egress.OPEN)
        self.assertEqual(egress.mission_egress({"network": False}, mode="open").mode, "open")

    def test_network_false_scopes_to_the_engine_hosts_only(self):
        policy = egress.mission_egress({"network": False}, mode="scoped")
        self.assertEqual(policy.mode, "scoped")
        self.assertEqual(policy.destinations, ())
        self.assertEqual(policy.reason, "network=false")

    def test_legacy_network_true_without_declarations_stays_open(self):
        policy = egress.mission_egress({"network": True}, mode="scoped")
        self.assertEqual(policy.mode, "open")
        self.assertIn("without declared destinations", policy.reason)

    def test_declared_destinations_are_admitted_by_name(self):
        payload = self._envelope(["api.github.com", "198.51.100.7:8443", "localhost:8080"])
        policy = egress.mission_egress(payload, mode="scoped")
        self.assertEqual(policy.mode, "scoped")
        self.assertEqual(policy.destinations,
                         ("api.github.com:443", "198.51.100.7:8443", "localhost:8080"))

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(egress.EgressError) as raised:
            egress.mission_egress({}, mode="wide-open")
        self.assertEqual(raised.exception.code, "egress.mode_invalid")
        with self.assertRaises(egress.EgressError):
            egress.EgressPolicy("wide-open")

    def test_allowlist_merges_hosts_and_destinations_without_loopback(self):
        policy = egress.EgressPolicy("scoped", ("api.github.com:443", "localhost:8080"))
        self.assertEqual(
            egress.allowlist(("Chatgpt.com", "api.openai.com:443", "chatgpt.com:443"), policy),
            ("api.github.com:443", "api.openai.com:443", "chatgpt.com:443"))


class ManifestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip(self):
        cell = egress.ExecutorCell(
            "codex", ("chatgpt.com", "api.openai.com:443"),
            egress.EgressPolicy("scoped", ("api.github.com:443",), "network=true with declared destinations"))
        path = egress.write_manifest(self.run_dir, cell)
        self.assertEqual(path.name, egress.MANIFEST_NAME)
        manifest = egress.read_manifest(self.run_dir)
        self.assertEqual(manifest["schema"], egress.SCHEMA)
        self.assertEqual(manifest["engine"], "codex")
        self.assertEqual(manifest["engine_hosts"], ["chatgpt.com:443", "api.openai.com:443"])
        self.assertEqual(manifest["mission_destinations"], ["api.github.com:443"])
        self.assertEqual(manifest["allowlist"],
                         ["api.github.com:443", "api.openai.com:443", "chatgpt.com:443"])
        self.assertEqual(manifest["no_proxy"], egress.NO_PROXY_VALUE)

    def test_absent_manifest_means_no_cell(self):
        self.assertIsNone(egress.read_manifest(self.run_dir))

    def test_malformed_manifests_fail_closed(self):
        path = self.run_dir / egress.MANIFEST_NAME
        for text in ("{not json", json.dumps({"schema": "other", "mode": "scoped", "allowlist": []}),
                     json.dumps({"schema": egress.SCHEMA, "mode": "wide", "allowlist": []}),
                     json.dumps({"schema": egress.SCHEMA, "mode": "scoped", "allowlist": "x"}),
                     json.dumps({"schema": egress.SCHEMA, "mode": "scoped", "allowlist": ["https://x"]})):
            with self.subTest(text=text):
                path.write_text(text)
                with self.assertRaises(egress.EgressError) as raised:
                    egress.read_manifest(self.run_dir)
                self.assertEqual(raised.exception.code, "egress.manifest_invalid")


class ExecutorCellTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.context = dict(worktree=root, run_dir=root, prompt_path=root / "prompt")

    def tearDown(self):
        self.tmp.cleanup()

    def test_open_or_absent_policy_means_no_cell(self):
        self.assertIsNone(executor_cell(ClaudeAdapter(), RunContext(**self.context)))
        self.assertIsNone(executor_cell(
            ClaudeAdapter(), RunContext(**self.context, egress=egress.OPEN)))

    def test_scoped_policy_binds_the_adapter_hosts(self):
        policy = egress.EgressPolicy("scoped", ("api.github.com:443",))
        cell = executor_cell(CodexAdapter(), RunContext(**self.context, egress=policy))
        self.assertEqual(cell.engine, "codex")
        self.assertIn("chatgpt.com:443", cell.allowlist)
        self.assertIn("api.github.com:443", cell.allowlist)

    def test_an_adapter_without_hosts_fails_closed(self):
        policy = egress.EgressPolicy("scoped")
        with self.assertRaises(AdapterError) as raised:
            executor_cell(HermesAdapter(), RunContext(**self.context, egress=policy))
        self.assertEqual(raised.exception.code, "run.egress_hosts_missing")


class LogTest(unittest.TestCase):
    """The log descriptor belongs to the supervisor, never to a path the
    executor can redirect."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / egress.LOG_NAME

    def tearDown(self):
        self.tmp.cleanup()

    def test_creates_a_private_file_once(self):
        handle = egress.open_log(self.path)
        try:
            self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        finally:
            handle.close()
        with self.assertRaises(egress.EgressError) as raised:
            egress.open_log(self.path)
        self.assertEqual(raised.exception.code, "egress.log_unavailable")

    def test_refuses_a_symlink_in_its_place(self):
        outside = Path(self.tmp.name) / "outside.txt"
        outside.write_text("")
        self.path.symlink_to(outside)
        with self.assertRaises(egress.EgressError) as raised:
            egress.open_log(self.path)
        self.assertEqual(raised.exception.code, "egress.log_unavailable")
        self.assertEqual(outside.read_text(), "")


class AllowlistProxyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / egress.LOG_NAME
        self.handle = egress.open_log(self.log)
        self.echo = _EchoServer().__enter__()
        self.target = f"localhost:{self.echo.port}"
        self.proxy = egress.AllowlistProxy(
            [self.target, "closed.example:*"], log=self.handle, token=TOKEN)
        self.port = self.proxy.start()

    def tearDown(self):
        self.proxy.stop()
        self.handle.close()
        self.echo.__exit__(None, None, None)
        self.tmp.cleanup()

    def test_missing_or_wrong_credential_gets_407(self):
        for token in (None, "someone-elses-token"):
            with self.subTest(token=token):
                status, _ = _connect_through(self.port, self.target, token=token)
                self.assertTrue(status.startswith(b"HTTP/1.1 407"), status)
        entries = _log_entries(self.log)
        self.assertEqual([e["decision"] for e in entries], ["unauthenticated"] * 2)

    def test_allowed_target_is_tunnelled_and_logged(self):
        status, echoed = _connect_through(self.port, self.target, b"ping-through-the-cell")
        self.assertTrue(status.startswith(b"HTTP/1.1 200"), status)
        self.assertEqual(echoed, b"ping-through-the-cell")
        entry = wait_until(
            lambda: next((e for e in _log_entries(self.log) if e["decision"] == "allowed"), None),
            timeout=5.0, describe=lambda: "allowed entry not logged")
        self.assertEqual(entry["target"], self.target)
        self.assertEqual(entry["bytes_up"], len(b"ping-through-the-cell"))
        self.assertEqual(entry["bytes_down"], len(b"ping-through-the-cell"))

    def test_denied_target_gets_403(self):
        status, _ = _connect_through(self.port, "example.com:443")
        self.assertTrue(status.startswith(b"HTTP/1.1 403"), status)
        entries = _log_entries(self.log)
        self.assertEqual([(e["target"], e["decision"]) for e in entries],
                         [("example.com:443", "denied")])

    def test_wildcard_port_admits_any_port(self):
        self.assertTrue(self.proxy.permits("closed.example:8443"))
        self.assertFalse(self.proxy.permits("other.example:443"))

    def test_plain_requests_and_bad_targets_are_refused(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as client:
            client.sendall(
                b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n"
                + f"Proxy-Authorization: Basic {_credential(TOKEN)}\r\n\r\n".encode())
            self.assertTrue(client.recv(4096).startswith(b"HTTP/1.1 405"))
        status, _ = _connect_through(self.port, "https://example.com")
        self.assertTrue(status.startswith(b"HTTP/1.1 400"), status)
        self.assertEqual([e["decision"] for e in _log_entries(self.log)], ["refused", "refused"])

    def test_unreachable_allowed_target_gets_502(self):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            closed_port = probe.getsockname()[1]
        other_log = egress.open_log(Path(self.tmp.name) / "other.log")
        proxy = egress.AllowlistProxy(
            [f"localhost:{closed_port}"], log=other_log, token=TOKEN)
        port = proxy.start()
        try:
            status, _ = _connect_through(port, f"localhost:{closed_port}")
        finally:
            proxy.stop()
            other_log.close()
        self.assertTrue(status.startswith(b"HTTP/1.1 502"), status)
        self.assertEqual(
            _log_entries(Path(self.tmp.name) / "other.log")[-1]["decision"], "unreachable")

    def test_environment_points_every_proxy_variable_at_the_port(self):
        env = self.proxy.environment()
        for name in egress.PROXY_VARIABLES:
            self.assertEqual(env[name], f"http://agentos:{TOKEN}@127.0.0.1:{self.port}")
        self.assertEqual(env["NO_PROXY"], egress.NO_PROXY_VALUE)
        self.assertEqual(env["no_proxy"], egress.NO_PROXY_VALUE)

    def test_stop_closes_the_port(self):
        self.proxy.stop()
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", self.port), timeout=2).close()


_TUNNEL_SCRIPT = """
import base64, os, socket, sys
from urllib.parse import urlsplit
proxy = urlsplit(os.environ["HTTPS_PROXY"])
assert os.environ["https_proxy"] == os.environ["HTTPS_PROXY"]
assert os.environ["NO_PROXY"] == "localhost,127.0.0.1,::1"
assert proxy.username == "agentos" and proxy.password, proxy
target = sys.argv[1]
print("proxy=" + str(proxy.port))
credential = base64.b64encode(f"{proxy.username}:{proxy.password}".encode()).decode()
with socket.create_connection((proxy.hostname, proxy.port), timeout=5) as client:
    client.sendall((f"CONNECT {target} HTTP/1.1\\r\\nHost: {target}\\r\\n"
                    f"Proxy-Authorization: Basic {credential}\\r\\n\\r\\n").encode())
    head = b""
    while b"\\r\\n\\r\\n" not in head:
        head += client.recv(4096)
    print(head.split(b"\\r\\n", 1)[0].decode())
    if head.startswith(b"HTTP/1.1 200"):
        client.sendall(b"ping")
        print(client.recv(4).decode())
"""


class SupervisorCellTest(unittest.TestCase):
    """The supervisor owns the proxy for exactly the provider's lifetime."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.echo = _EchoServer().__enter__()
        self.target = f"localhost:{self.echo.port}"

    def tearDown(self):
        self.echo.__exit__(None, None, None)
        self.tmp.cleanup()

    def _run_dir(self, name: str, allowlist) -> Path:
        """A manifest naming a loopback upstream: the echo stands in for a
        provider, so the list is written directly (allowlist() would drop
        loopback, which the profile serves without the proxy)."""
        run_dir = self.root / name
        run_dir.mkdir()
        (run_dir / egress.MANIFEST_NAME).write_text(json.dumps({
            "schema": egress.SCHEMA, "mode": "scoped", "engine": "probe",
            "allowlist": list(allowlist)}))
        return run_dir

    def _launch(self, run_dir: Path, target: str):
        return launch(
            run_node_id=run_dir.name, run_dir=run_dir,
            argv=[sys.executable, "-c", _TUNNEL_SCRIPT, target], cwd=self.root,
            prompt="", timeout_seconds=60, poll_interval_seconds=0.01,
            environment={"PATH": "/usr/bin:/bin"}, stdin_mode="devnull",
        )

    def test_provider_reaches_the_allow_list_through_the_supervisor_proxy(self):
        run_dir = self._run_dir("cell", [self.target])
        handle = self._launch(run_dir, self.target)
        outcome = handle.wait()
        stdout = handle.paths.stdout.read_text()
        self.assertEqual(outcome["status"], "succeeded", stdout + handle.paths.stderr.read_text())
        self.assertIn("HTTP/1.1 200", stdout)
        self.assertEqual(stdout.splitlines()[-1], "ping")
        entries = _log_entries(run_dir / egress.LOG_NAME)
        self.assertEqual([e["decision"] for e in entries], ["allowed"])
        self.assertEqual(entries[0]["bytes_up"], 4)
        self.assertTrue(outcome["provider_group_dead"])
        self.assertEqual(stat.S_IMODE((run_dir / egress.LOG_NAME).stat().st_mode), 0o600)
        # The proxy died with the run: its port is closed once the outcome lands.
        proxy_port = int(stdout.split("proxy=", 1)[1].split()[0])
        with self.assertRaises(OSError):
            socket.create_connection(("127.0.0.1", proxy_port), timeout=2).close()

    def test_provider_is_denied_off_list_targets(self):
        run_dir = self._run_dir("denied", ["allowed.example:443"])
        handle = self._launch(run_dir, self.target)
        outcome = handle.wait()
        self.assertEqual(outcome["status"], "succeeded")
        self.assertIn("HTTP/1.1 403", handle.paths.stdout.read_text())
        self.assertEqual([e["decision"] for e in _log_entries(run_dir / egress.LOG_NAME)],
                         ["denied"])

    def test_malformed_manifest_never_launches_open(self):
        run_dir = self.root / "broken"
        run_dir.mkdir()
        (run_dir / egress.MANIFEST_NAME).write_text("{not json")
        handle = self._launch(run_dir, self.target)
        outcome = handle.wait()
        self.assertEqual(outcome["status"], "supervisor_failed")
        self.assertEqual(outcome["reasons"], ["egress.manifest_invalid"])
        self.assertIsNone(outcome["provider_pid"])

    def test_a_used_cell_directory_is_refused(self):
        run_dir = self._run_dir("used", [self.target])
        (run_dir / egress.LOG_NAME).write_text("")
        with self.assertRaises(ProcessError) as raised:
            self._launch(run_dir, self.target)
        self.assertEqual(raised.exception.code, "run_dir.already_used")


@unittest.skipUnless(
    sys.platform == "darwin" and os.path.exists(sandbox.SANDBOX_EXEC),
    "requires macOS sandbox-exec",
)
class ExecutorCellIntegrationTest(unittest.TestCase):
    """The real loopback-only profile around a real subprocess: loopback
    works, every other socket dies at the kernel, and the proxy outside the
    cell is the only way through — and only to the allow-list."""

    _PROBE = """
import base64, errno, os, socket, sys
srv = socket.socket(); srv.bind(("127.0.0.1", 0)); srv.listen(1)
client = socket.socket(); client.connect(srv.getsockname()); client.close(); srv.close()
outbound = socket.socket(); outbound.settimeout(3)
try:
    outbound.connect(("192.0.2.1", 9))
except OSError as exc:
    assert exc.errno in (errno.EPERM, errno.EACCES), exc
else:
    sys.exit(3)
own_port, peer_port, token, target, denied = (
    int(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4], sys.argv[5])
credential = base64.b64encode(f"agentos:{token}".encode()).decode()
def connect(port, name):
    with socket.create_connection(("127.0.0.1", port), timeout=5) as c:
        c.sendall((f"CONNECT {name} HTTP/1.1\\r\\nHost: {name}\\r\\n"
                   f"Proxy-Authorization: Basic {credential}\\r\\n\\r\\n").encode())
        head = b""
        while b"\\r\\n\\r\\n" not in head:
            head += c.recv(4096)
        status = head.split(b"\\r\\n", 1)[0]
        if status.startswith(b"HTTP/1.1 200"):
            c.sendall(b"ping"); assert c.recv(4) == b"ping"
        return status.decode()
print(connect(own_port, target)); print(connect(own_port, denied)); print(connect(peer_port, target))
"""

    _EVIDENCE_PROBE = """
import errno, os, sys
run_dir = sys.argv[1]
def denied(action):
    try:
        action()
    except PermissionError:
        return "denied"
    return "ALLOWED"
log, manifest, elsewhere = (os.path.join(run_dir, n) for n in ("egress.log", "egress.json", "elsewhere.txt"))
open(elsewhere, "w").close()
print("append", denied(lambda: open(log, "a").write("forged")))
print("truncate", denied(lambda: open(log, "w")))
print("unlink", denied(lambda: os.unlink(log)))
print("replace", denied(lambda: os.replace(elsewhere, log)))
print("manifest", denied(lambda: open(manifest, "w")))
open(elsewhere, "a").write("still fine")
"""

    def setUp(self):
        probe = subprocess.run(
            [sandbox.SANDBOX_EXEC, "-p", "(version 1)(allow default)", "/usr/bin/true"],
            capture_output=True, text=True,
        )
        if probe.returncode != 0:
            self.skipTest(f"sandbox-exec unusable here: {probe.stderr.strip()}")
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.worktree = self.root / "wt"
        self.worktree.mkdir()
        self.run_dir = self.root / "run"
        self.run_dir.mkdir()
        self.echo = _EchoServer().__enter__()

    def tearDown(self):
        self.echo.__exit__(None, None, None)
        self.tmp.cleanup()

    def _profile(self) -> Path:
        profile = self.run_dir / "sandbox.sbpl"
        profile.write_text(sandbox.build_profile(
            worktree=self.worktree, run_dir=self.run_dir, network=False,
            egress_contained=True))
        return profile

    def test_real_profile_reaches_only_the_allow_list(self):
        target = f"localhost:{self.echo.port}"
        log = egress.open_log(self.run_dir / egress.LOG_NAME)
        own = egress.AllowlistProxy([target], log=log, token=TOKEN)
        # A concurrent run's proxy: wider list, different credential.
        peer_log = egress.open_log(self.root / "peer.log")
        peer = egress.AllowlistProxy([target, "example.com:443"], log=peer_log,
                                     token="peer-run-token")
        own_port, peer_port = own.start(), peer.start()
        try:
            result = subprocess.run(
                sandbox.wrap_argv(
                    [sys.executable, "-c", self._PROBE, str(own_port), str(peer_port),
                     TOKEN, target, "example.com:443"],
                    profile_path=self._profile()),
                capture_output=True, text=True, timeout=60, cwd=self.worktree,
            )
        finally:
            own.stop(); peer.stop(); log.close(); peer_log.close()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.splitlines(), [
            "HTTP/1.1 200 Connection Established",
            "HTTP/1.1 403 Forbidden",
            "HTTP/1.1 407 Proxy Authentication Required",
        ])
        # An allowed tunnel is logged when it closes, so order is not fixed.
        self.assertEqual(
            sorted((e["target"], e["decision"]) for e in _log_entries(self.run_dir / egress.LOG_NAME)),
            sorted([(target, "allowed"), ("example.com:443", "denied")]))
        self.assertEqual([e["decision"] for e in _log_entries(self.root / "peer.log")],
                         ["unauthenticated"])

    def test_real_profile_protects_the_evidence(self):
        log = egress.open_log(self.run_dir / egress.LOG_NAME)
        log.write("supervisor line\n"); log.flush()
        (self.run_dir / egress.MANIFEST_NAME).write_text("{}")
        try:
            result = subprocess.run(
                sandbox.wrap_argv(
                    [sys.executable, "-c", self._EVIDENCE_PROBE, str(self.run_dir)],
                    profile_path=self._profile()),
                capture_output=True, text=True, timeout=60, cwd=self.worktree,
            )
        finally:
            log.close()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stdout.split(), [
            "append", "denied", "truncate", "denied", "unlink", "denied",
            "replace", "denied", "manifest", "denied"])
        self.assertEqual((self.run_dir / egress.LOG_NAME).read_text(), "supervisor line\n")
        self.assertEqual((self.run_dir / egress.MANIFEST_NAME).read_text(), "{}")
        self.assertEqual((self.run_dir / "elsewhere.txt").read_text(), "still fine")


if __name__ == "__main__":
    unittest.main()
