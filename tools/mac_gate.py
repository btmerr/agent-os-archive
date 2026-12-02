"""Run native gate groups on an SSH-connected Mac in a disposable checkout."""

from contextlib import contextmanager
import hashlib
import inspect
import json
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import tarfile
import tempfile
import time

from agentos.runner.fly_gate import ShardVerdict, validate_timing
from agentos.proof_stages import CONTAINED_VERIFICATION_CHECKS


COMMAND_LINE_TOOLS = "/Library/Developer/CommandLineTools"
# Waits between the three attempts of one ssh/scp operation that lost its connection.
CONNECTION_RETRY_SECONDS = (10, 30)


class MacGateError(RuntimeError):
    pass


class MacGateConnectionLost(MacGateError):
    """ssh or scp itself failed (exit 255); the remote command gave no verdict."""


def same_host(observed, configured):
    """One Mac name, with or without the Bonjour ".local" suffix.

    macOS reports "jammy.local" or "jammy" depending on the network it joined.
    On 2026-11-13 the same Mac switched names and every Mac gate shard was
    refused as unavailable for hours.
    """
    def name(value):
        value = str(value).strip().lower()
        return value[:-len(".local")] if value.endswith(".local") else value
    return bool(name(observed)) and name(observed) == name(configured)


def native_runtime_probe():
    """Standalone readiness probe, executed with the configured remote Python."""
    import importlib
    import platform
    from pathlib import Path
    import subprocess

    if platform.system() != 'Darwin':
        raise RuntimeError('Mac gate requires macOS')
    for dependency in ('cryptography', 'httpx', 'psycopg', 'psycopg_pool', 'duckdb'):
        try:
            importlib.import_module(dependency)
        except ImportError as exc:
            raise RuntimeError(f'Mac gate runtime is missing {dependency}') from exc
    binaries = next((Path(root) for root in (
        '/opt/homebrew/opt/postgresql@18/bin', '/usr/local/opt/postgresql@18/bin')
        if all((Path(root) / name).is_file() for name in ('postgres', 'initdb', 'pg_ctl'))), None)
    if binaries is None:
        raise RuntimeError('Mac gate requires PostgreSQL 18 binaries')
    version = subprocess.check_output([str(binaries / 'postgres'), '--version'], text=True)
    if not version.startswith('postgres (PostgreSQL) 18.'):
        raise RuntimeError('Mac gate requires PostgreSQL 18')
    return platform.node()


def load_config(path):
    path = Path(path)
    if not path.exists():
        return None
    metadata = path.stat()
    if metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise MacGateError("Mac gate configuration must be owner-only")
    value = json.loads(path.read_text())
    if (set(value) != {"host", "python", "hostname"}
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._@-]*", value["host"])
            or not Path(value["python"]).is_absolute()
            or not isinstance(value["hostname"], str) or not value["hostname"]):
        raise MacGateError("invalid Mac gate configuration")
    return value


def remote_shards(requests, system=None):
    """Alternate eligible groups; private native DB checks need the local runtime.

    A host that is not a Mac (the hosted Linux core) has no local macOS
    runtime at all, so every macOS-parity group goes to the remote Mac.
    """
    system = platform.system() if system is None else system
    if system != "Darwin":
        return frozenset(request.shard for request in requests
                         if request.reason == "macos_parity_module")
    native = sorted(request.shard for request in requests
                    if request.reason == "macos_parity_module"
                    and "test_protected_acceptance" not in request.modules)
    return frozenset(native[1::2])


def _run(argv, **kwargs):
    """Run one command; retry only ssh/scp's own exit-255 connection failures.

    This is the single retry layer for the Mac gate: preparation, transfer and
    group execution all reach the Mac through here, so attempts never multiply.
    """
    transport = Path(argv[0]).name in ("ssh", "scp")
    for attempt, wait in enumerate((*CONNECTION_RETRY_SECONDS, None), start=1):
        result = subprocess.run(argv, capture_output=True, check=False, **kwargs)
        if not result.returncode:
            return result.stdout
        detail = result.stderr.decode(errors="replace") if isinstance(result.stderr, bytes) else result.stderr
        message = f"Mac gate command failed ({result.returncode}): {(detail or '')[-2000:]}"
        if not (transport and result.returncode == 255):
            raise MacGateError(message)
        if wait is None:
            raise MacGateConnectionLost(f"{message} (after {attempt} attempts)")
        print(f"Mac gate: connection lost on attempt {attempt}, retrying in {wait}s: "
              f"{(detail or '').strip()[-200:]}", flush=True)
        time.sleep(wait)


def snapshot_git(root, *arguments, timeout=60):
    return _run(["git", "-C", str(root), *arguments], text=True, timeout=timeout).strip()


class RemoteMac:
    def __init__(self, config, root, candidate):
        self.config, self.root, self.candidate = config, Path(root), candidate
        self.tree = snapshot_git(root, "rev-parse", f"{candidate}^{{tree}}")
        self.manifest = hashlib.sha256((self.root / "tests/gate_manifest.json").read_bytes()).hexdigest()
        self.directory = None
        self.options = ["-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                        "-o", "ForwardAgent=no",
                        "-o", "ConnectTimeout=10", "-o", "ServerAliveInterval=15",
                        "-o", "ServerAliveCountMax=3"]

    def ssh(self, argv, *, timeout=60):
        return _run(["ssh", *self.options, self.config["host"], shlex.join(argv)],
                    text=True, timeout=timeout)

    @contextmanager
    def prepared(self):
        """Copy committed history and a fresh checkout, never working state."""
        with tempfile.TemporaryDirectory(prefix="ag-mac-source-") as temporary:
            source = Path(temporary) / "candidate"
            source.mkdir()
            snapshot_git(source, "init", "-q")
            print(f"Mac gate: preparing snapshot {self.candidate[:12]}", flush=True)
            snapshot_git(source, "fetch", "-q", str(self.root), self.candidate,
                         timeout=None)
            snapshot_git(source, "checkout", "-q", "--detach", "FETCH_HEAD")
            snapshot_git(source, "remote", "add", "origin",
                         snapshot_git(self.root, "remote", "get-url", "origin"))
            archive = Path(temporary) / "candidate.tar.gz"
            with tarfile.open(archive, "w:gz") as output:
                output.add(source, arcname="candidate")
            directory = self.ssh(["mktemp", "-d", "/private/tmp/ag-mac-XXXXXXXX"]).strip()
            if not re.fullmatch(r"/private/tmp/ag-mac-[A-Za-z0-9]+", directory):
                raise MacGateError("unexpected remote scratch directory")
            self.directory = directory
            try:
                _run(["scp", "-q", *self.options, str(archive),
                      f"{self.config['host']}:{directory}/source.tar.gz"], text=True, timeout=900)
                self.ssh(["tar", "-xzf", directory + "/source.tar.gz", "-C", directory])
                observed = self.ssh([self.config["python"], "-B", "-c",
                    inspect.getsource(native_runtime_probe) + '\nprint(native_runtime_probe())']).strip()
                if not same_host(observed, self.config["hostname"]):
                    raise MacGateError("remote Mac hostname does not match configuration")
                print(f"Mac gate: {observed} prepared for {self.candidate[:12]}", flush=True)
                yield self
            finally:
                self.ssh([self.config["python"], "-c",
                          "import shutil,sys; shutil.rmtree(sys.argv[1])", directory])
                self.directory = None

    def execute_native_group(self, request):
        if self.directory is None:
            raise MacGateError("remote checkout is not prepared")
        argv = [self.config["python"], "-B", "-P",
                self.directory + "/candidate/tools/test_gate.py", "--mac-worker",
                self.candidate, self.tree, self.config["hostname"], str(request.shard),
                *request.modules]
        try:
            # A dropped connection is not a verdict: _run retries it; nothing else is retried.
            output = self.ssh(argv, timeout=3600)
            payload = json.loads(output)
            return decode_result(payload, request, candidate=self.candidate,
                                 tree=self.tree, manifest=self.manifest,
                                 hostname=self.config["hostname"])
        except (OSError, ValueError, MacGateError, subprocess.TimeoutExpired) as exc:
            return ShardVerdict(request.shard, request.modules, False, "remote_macos",
                                output=f"Mac gate on {self.config['host']} failed: {exc}", exit_code=1)


def decode_result(payload, request, *, candidate, tree, manifest, hostname):
    expected = {"candidate": candidate, "tree": tree, "hostname": hostname,
                "modules": list(request.modules), "shard": request.shard}
    if (not isinstance(payload, dict) or payload.get("schema") != "agentos.mac-gate.v1"
            or any(payload.get(key) != value for key, value in expected.items())
            or type(payload.get("passed")) is not bool
            or type(payload.get("exit_code")) is not int
            or payload["passed"] != (payload["exit_code"] == 0)):
        raise MacGateError("remote Mac result binding mismatch")
    timing = validate_timing(payload.get("timing"), modules=request.modules,
                            source="remote_macos", candidate=candidate, tree=tree,
                            manifest_digest=manifest)
    if not timing.get("complete"):
        raise MacGateError("remote Mac timing identity is incomplete")
    if (not isinstance(payload.get("output"), str)
            or not isinstance(payload.get("evidence"), list)
            or any(not isinstance(item, str) for item in payload["evidence"])):
        raise MacGateError("invalid remote Mac diagnostic evidence")
    return ShardVerdict(request.shard, request.modules, payload["passed"], "remote_macos",
                        output=payload["output"], evidence=tuple(payload["evidence"]),
                        timing=timing, exit_code=payload["exit_code"])


def _execute_proof_group(modules, shard, gate):
    from tools import release_gate
    measurement = gate.UnittestTiming(gate.timing_identity(modules, "remote_macos"))
    rows = []
    with tempfile.TemporaryFile(mode="w+") as output:
        for name in modules:
            with measurement.interval("tests." + name, "execution"):
                rows.append(release_gate.isolated_check(
                    [name], release_gate.item_budget([name]), output=output))
        measurement.complete = True
        output.seek(0)
        diagnostics = output.read()
    code = next((row["exit_code"] for row in rows if row["exit_code"]), 0)
    return ShardVerdict(shard, tuple(modules), code == 0, "remote_macos",
                        output=diagnostics, evidence=(), timing=measurement.snapshot(), exit_code=code)


def _worker_module_allowed(name):
    return re.fullmatch(r"test_[A-Za-z0-9_]+", name) or name in CONTAINED_VERIFICATION_CHECKS


def _execute_worker_group(modules, shard, gate):
    if any(name in CONTAINED_VERIFICATION_CHECKS for name in modules):
        return _execute_proof_group(modules, shard, gate)
    return gate._execute_module_group(tuple(modules), python=gate.sys.executable,
                                      shard=shard, source="remote_macos")


def worker(arguments, gate):
    candidate, tree, hostname, shard, *modules = arguments
    root = gate.ROOT
    environment = {key: os.environ[key] for key in
                   ("HOME", "LANG", "LC_ALL", "DEVELOPER_DIR") if key in os.environ}
    environment["PATH"] = str(Path(gate.sys.executable).parent) + ":/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
    environment["PYTHONDONTWRITEBYTECODE"] = "1"
    environment["PYTHONSAFEPATH"] = "1"
    # Over SSH nothing sets DEVELOPER_DIR and xcode-select names Xcode, where each
    # `otool -L` in the containment profile walk costs ~0.9 s instead of ~0.02 s:
    # the unpark proof ran out its 300 s this way (2026-11-01). The deploy
    # LaunchAgent pins the Command Line Tools the same way.
    if "DEVELOPER_DIR" not in environment and Path(COMMAND_LINE_TOOLS, "usr/bin/otool").is_file():
        environment["DEVELOPER_DIR"] = COMMAND_LINE_TOOLS
    os.environ.clear()
    os.environ.update(environment)
    if (platform.system() != "Darwin" or not same_host(platform.node(), hostname)
            or not Path("/usr/bin/sandbox-exec").is_file()
            or not modules or any(not _worker_module_allowed(m) for m in modules)):
        raise MacGateError("native worker host or modules do not match")
    def check_source():
        if (snapshot_git(root, "rev-parse", "HEAD") != candidate
                or snapshot_git(root, "rev-parse", "HEAD^{tree}") != tree
                or snapshot_git(root, "status", "--porcelain", "--untracked-files=all")):
            raise MacGateError("remote candidate changed or is dirty")
    check_source()
    result = _execute_worker_group(modules, int(shard), gate)
    check_source()
    print(json.dumps({"schema": "agentos.mac-gate.v1", "candidate": candidate,
        "tree": tree, "hostname": hostname, "modules": modules, "shard": int(shard),
        "passed": result.passed, "exit_code": result.exit_code,
        "timing": result.timing, "evidence": list(result.evidence),
        "output": result.output[-64000:]}))
    return 0  # Transport succeeded; the bound report carries the test verdict.
