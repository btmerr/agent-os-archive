"""Offline paired task replay with protected acceptance and explicit missingness.

Agent and verifier commands execute only inside digest-pinned, network-free Docker
containers. No host credentials or repository metadata are mounted. Reports are
advisory and never edit instructions or promote an experiment automatically.
"""
from __future__ import annotations

import hashlib
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import selectors
import stat
import subprocess
import tempfile
import time
import uuid


class ExperimentError(ValueError):
    """The experiment cannot establish its required identities or boundaries."""


def read_text(path, limit=2_000_000):
    """Read only a bounded regular file, refusing symbolic links and devices."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ExperimentError("input must be a regular file")
        content = stream.read(limit + 1)
    if len(content) > limit:
        raise ExperimentError("input exceeds its resource limit")
    return content.decode()


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()


def _git(repo, *argv):
    result = _bounded_process(["git", "-C", str(repo), *argv], 60,
                              limit=128_000_000, binary=True)
    if result["exit_code"] != 0:
        raise ExperimentError("git failed, timed out, or exceeded the 128 MB snapshot limit")
    return result["stdout"]


def _path(name):
    if not isinstance(name, str) or "\0" in name:
        raise ExperimentError("invalid snapshot path")
    value = PurePosixPath(name)
    if value.is_absolute() or ".." in value.parts or not value.parts:
        raise ExperimentError("snapshot paths must be relative and contained")
    return value


def _snapshot(repo, commit):
    # Read raw objects: archive applies export-ignore and export-subst attributes.
    entries = []
    for row in _git(repo, "ls-tree", "-rz", "--full-tree", commit).split(b"\0"):
        if not row:
            continue
        metadata, name = row.split(b"\t", 1)
        mode, kind, oid = metadata.split()
        name = name.decode("utf-8")
        _path(name)
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ExperimentError("symlinks and submodules are not supported")
        entries.append((name, mode, oid))
        if len(entries) > 50_000:
            raise ExperimentError("snapshot exceeds 50000 files")
    with tempfile.TemporaryFile() as requests:
        requests.write(b"".join(oid + b"\n" for _, _, oid in entries))
        requests.seek(0)
        result = _bounded_process(["git", "-C", str(repo), "cat-file", "--batch"],
                                  60, limit=128_000_000, binary=True, stdin=requests)
    if result["exit_code"] != 0:
        raise ExperimentError("raw snapshot exceeds its time or size limit")
    files = {}
    stream = io.BytesIO(result["stdout"])
    for name, mode, oid in entries:
        header = stream.readline().split()
        if len(header) != 3 or header[:2] != [oid, b"blob"]:
            raise ExperimentError("invalid raw snapshot object")
        size = int(header[2])
        if not 0 <= size <= 8_000_000:
            raise ExperimentError("snapshot files are limited to 8 MB")
        content = stream.read(size)
        if len(content) != size or stream.read(1) != b"\n":
            raise ExperimentError("incomplete raw snapshot object")
        files[name] = {"contents": content.hex(), "mode": int(mode, 8) & 0o777}
    if stream.read(1):
        raise ExperimentError("unexpected raw snapshot data")
    return files


def _validate_identity(identity):
    required = {"model", "effort", "harness_version", "tools", "image"}
    if not isinstance(identity, dict) or set(identity) != required or not all(identity.values()):
        raise ExperimentError("identity needs exact model, effort, harness_version, tools, image")
    if not isinstance(identity["image"], str) or not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", identity["image"]):
        raise ExperimentError("image must use an immutable sha256 digest")
    if not isinstance(identity["tools"], list) or not all(
            isinstance(tool, str) and tool.strip() for tool in identity["tools"]):
        raise ExperimentError("tools must list exact tool versions")
    for key in ("model", "effort", "harness_version"):
        if not isinstance(identity[key], str) or not identity[key].strip():
            raise ExperimentError(f"missing exact {key}")


def prepare(repo, *, task, instruction, original, replacement, identity,
            agent_command, acceptance_file, acceptance_criteria, repeats=3,
            timeout=600, safety_related=False):
    """Freeze a clean committed repository and exactly one instruction paragraph.

    The pinned image supplies the agent executable. It receives the request path
    as its final argument. The verifier file is trusted operator code and receives
    a read-only /workspace plus no agent process or writable instruction file.
    """
    repo = Path(repo).resolve()
    if _git(repo, "status", "--porcelain").strip():
        raise ExperimentError("commit or preserve local changes before freezing")
    _validate_identity(identity)
    if type(repeats) is not int or not 2 <= repeats <= 20:
        raise ExperimentError("repeats must be between 2 and 20")
    if type(timeout) is not int or not 1 <= timeout <= 1800:
        raise ExperimentError("timeout must be between 1 and 1800 seconds")
    if not task.strip() or not acceptance_criteria.strip():
        raise ExperimentError("task and protected acceptance criteria are required")
    if not agent_command or not all(isinstance(x, str) and x for x in agent_command):
        raise ExperimentError("agent command must be an argv list")
    if not agent_command[0].startswith("/") or agent_command[0].startswith("/workspace/"):
        raise ExperimentError("agent executable must be supplied by the pinned image")
    if PurePosixPath(agent_command[0]).name in {"codex", "claude", "grok", "kimi"}:
        raise ExperimentError("online subscription CLIs need a qualified credential/network runner; use the run API with an authorized runner")
    name = str(_path(instruction))
    if PurePosixPath(name).name != "AGENTS.md":
        raise ExperimentError("instruction must identify an AGENTS.md file")
    source_commit = _git(repo, "rev-parse", "HEAD").decode().strip()
    files = _snapshot(repo, source_commit)
    if name not in files:
        raise ExperimentError("instruction file is absent from the frozen commit")
    text = bytes.fromhex(files[name]["contents"]).decode()
    if not original.strip() or text.count(original) != 1 or original not in text.split("\n\n"):
        raise ExperimentError("original must be exactly one unique instruction paragraph")
    if "\n\n" in replacement or original == replacement:
        raise ExperimentError("replace or remove exactly one paragraph")
    payload = {
        "version": 1, "source_commit": source_commit,
        "task": task, "instruction": name, "original": original,
        "replacement": replacement, "identity": identity, "files": files,
        "agent_command": agent_command,
        "acceptance_script": read_text(acceptance_file),
        "acceptance_criteria": acceptance_criteria, "repeats": repeats,
        "timeout": timeout, "safety_related": bool(safety_related),
    }
    manifest = {"payload": payload, "digest": digest(payload)}
    validate(manifest)
    return manifest


def validate(manifest):
    if not isinstance(manifest, dict) or set(manifest) != {"payload", "digest"}:
        raise ExperimentError("unknown manifest fields")
    payload = manifest["payload"]
    expected = {"version", "source_commit", "task", "instruction", "original", "replacement",
                "identity", "files", "agent_command", "acceptance_script", "acceptance_criteria",
                "repeats", "timeout", "safety_related"}
    if not isinstance(payload, dict) or set(payload) != expected:
        raise ExperimentError("unknown payload fields")
    if manifest["digest"] != digest(payload) or payload["version"] != 1:
        raise ExperimentError("experiment identity drift")
    _validate_identity(payload["identity"])
    if not re.fullmatch("[0-9a-f]{40,64}", payload["source_commit"]):
        raise ExperimentError("invalid source commit")
    for field in ("task", "instruction", "original", "acceptance_script", "acceptance_criteria"):
        if not isinstance(payload[field], str) or not payload[field].strip():
            raise ExperimentError(f"missing required {field}")
    if not isinstance(payload["replacement"], str) or payload["replacement"] == payload["original"]:
        raise ExperimentError("instruction revision is missing")
    command = payload["agent_command"]
    if not isinstance(command, list) or not command or len(command) > 64 or not all(
            isinstance(arg, str) and arg and "\0" not in arg and len(arg) <= 8192 for arg in command):
        raise ExperimentError("invalid bounded agent argv")
    if not command[0].startswith("/") or command[0].startswith(("/workspace/", "/input/", "/protected/")):
        raise ExperimentError("agent executable must come from the pinned image")
    if PurePosixPath(command[0]).name in {"codex", "claude", "grok", "kimi"}:
        raise ExperimentError("online CLIs require a separately qualified runner")
    if type(payload["safety_related"]) is not bool or not isinstance(payload["files"], dict):
        raise ExperimentError("invalid safety declaration or files")
    if type(payload["repeats"]) is not int or not 2 <= payload["repeats"] <= 20:
        raise ExperimentError("invalid repeat bound")
    if type(payload["timeout"]) is not int or not 1 <= payload["timeout"] <= 1800:
        raise ExperimentError("invalid timeout bound")
    size = 0
    for name, entry in payload["files"].items():
        _path(name)
        if not isinstance(entry, dict) or set(entry) != {"contents", "mode"}:
            raise ExperimentError("invalid snapshot entry")
        if not isinstance(entry["contents"], str) or len(entry["contents"]) > 16_000_000:
            raise ExperimentError("snapshot file exceeds limit")
        bytes.fromhex(entry["contents"])
        if type(entry["mode"]) is not int or not 0 <= entry["mode"] <= 0o777:
            raise ExperimentError("invalid snapshot file mode")
        size += len(entry["contents"]) // 2
    if size > 128_000_000:
        raise ExperimentError("snapshot exceeds 128 MB")
    instruction = str(_path(payload["instruction"]))
    if PurePosixPath(instruction).name != "AGENTS.md" or instruction not in payload["files"]:
        raise ExperimentError("missing frozen AGENTS.md")
    text = bytes.fromhex(payload["files"][instruction]["contents"]).decode()
    if text.count(payload["original"]) != 1 or payload["original"] not in text.split("\n\n"):
        raise ExperimentError("instruction identity drift")
    if "\n\n" in payload["replacement"]:
        raise ExperimentError("only one instruction may change")
    return payload


def _bounded_process(argv, timeout, limit=2_000_000, binary=False, env=None,
                     stdin=subprocess.DEVNULL):
    """Drain both pipes under one byte limit; kill on timeout or overflow."""
    started = time.monotonic()
    buffers = {"stdout": bytearray(), "stderr": bytearray()}
    timed_out = truncated = False
    with subprocess.Popen(argv, stdin=stdin, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as process:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map():
                remaining = timeout - (time.monotonic() - started)
                if remaining <= 0:
                    timed_out = True
                    break
                for key, _ in selector.select(min(remaining, 0.1)):
                    chunk = os.read(key.fileobj.fileno(), 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        continue
                    available = limit - sum(map(len, buffers.values()))
                    buffers[key.data].extend(chunk[:available])
                    if len(chunk) > available:
                        truncated = True
                        break
                if truncated:
                    break
        if timed_out or truncated:
            process.kill()
        try:
            process.wait(timeout=max(.01, timeout - (time.monotonic() - started)))
        except subprocess.TimeoutExpired:
            timed_out = True
            process.kill()
            process.wait(timeout=5)
        return {"exit_code": None if timed_out or truncated else process.returncode,
                "stdout": bytes(buffers["stdout"]) if binary else buffers["stdout"].decode(errors="replace"),
                "stderr": bytes(buffers["stderr"]) if binary else buffers["stderr"].decode(errors="replace"),
                "timed_out": timed_out, "output_truncated": truncated,
                "runtime_seconds": time.monotonic() - started}


class DockerRunner:
    """Offline runner. Requires the image to be installed before explicit run.

    The image must contain an agent that can operate offline (for example a local
    model). Online subscription CLIs are not qualified by this runner. Container
    isolation does not claim protection against a Docker/kernel vulnerability.
    """

    def __init__(self, *, execute=False):
        self.execute = execute
        self._endpoint = None

    def _local_endpoint(self):
        if self._endpoint:
            return self._endpoint
        endpoint = os.environ.get("DOCKER_HOST") if not os.environ.get("DOCKER_CONTEXT") else None
        if not endpoint:
            command = ["docker", "context", "inspect", "--format", "{{json .Endpoints.docker.Host}}"]
            if os.environ.get("DOCKER_CONTEXT"):
                command.append(os.environ["DOCKER_CONTEXT"])
            inspection = _bounded_process(command, 10, limit=8192)
            if inspection["exit_code"] != 0:
                raise ExperimentError("cannot inspect Docker context; configure a local Unix socket")
            try:
                endpoint = json.loads(inspection["stdout"])
            except ValueError as error:
                raise ExperimentError("Docker context returned no usable endpoint") from error
        if not isinstance(endpoint, str) or not endpoint.startswith("unix:///"):
            raise ExperimentError("only a local Unix-socket Docker endpoint is supported; remote TCP/SSH contexts are refused")
        socket_path = Path(endpoint.removeprefix("unix://")).resolve(strict=True)
        if not stat.S_ISSOCK(socket_path.stat().st_mode):
            raise ExperimentError("Docker endpoint is not a local Unix socket")
        self._endpoint = "unix://" + str(socket_path)
        return self._endpoint

    def _invoke(self, payload, root, phase):
        if not self.execute:
            raise ExperimentError("execution requires explicit --execute")
        name = "agentos-instruction-" + uuid.uuid4().hex
        endpoint = self._local_endpoint()
        args = ["docker", "--host", endpoint, "run", "--pull=never", "--name", name, "--rm",
                "--network=none", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges", "--pids-limit=128",
                "--memory=2g", "--cpus=2", "--user=65534:65534",
                "--tmpfs", "/tmp:rw,noexec,nosuid,size=256m",
                "--workdir=/workspace", "--entrypoint", "/usr/bin/env",
                "--mount", f"type=bind,src={root / 'repo'},dst=/workspace" +
                (",readonly" if phase == "verify" else "")]
        folder = "protected" if phase == "verify" else "input"
        args += ["--mount", f"type=bind,src={root / folder},dst=/{folder},readonly",
                 payload["identity"]["image"], "-i", "PATH=/usr/local/bin:/usr/bin:/bin",
                 "HOME=/tmp", "PYTHONDONTWRITEBYTECODE=1"]
        command = (["python3", "/protected/acceptance.py", "/workspace"] if phase == "verify"
                   else payload["agent_command"] + ["/input/request.json"])
        args += command
        environment = {key: value for key, value in os.environ.items()
                       if key not in {"DOCKER_CONTEXT", "DOCKER_HOST", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY", "DOCKER_TLS"}}
        try:
            result = _bounded_process(args, payload["timeout"], env=environment)
            if result["exit_code"] == 125:
                raise ExperimentError("Docker refused the container; check its stderr and use --scratch-root with a private directory shared by the local daemon: " + result.get("stderr", "")[-2000:])
            return result
        finally:
            subprocess.run(["docker", "--host", endpoint, "rm", "-f", name], capture_output=True,
                           timeout=30, check=False, env=environment)

    def run(self, payload, root):
        agent = self._invoke(payload, root, "agent")
        verification = self._invoke(payload, root, "verify")
        observation = root / "repo" / ".agentos-observation.json"
        metrics = {}
        metrics_error = None
        if observation.is_file() and not observation.is_symlink() and observation.stat().st_size < 2_000_000:
            try:
                metrics = json.loads(read_text(observation))
                if not isinstance(metrics, dict):
                    metrics, metrics_error = {}, "observation must be a JSON object"
            except (ValueError, OSError):
                metrics_error = "observation could not be read as bounded JSON"
        return {"agent": agent, "verification": verification,
                "observed_identity": metrics.pop("identity", None),
                "metrics": metrics, "metrics_provenance": "agent_reported",
                "metrics_error": metrics_error}


def _cell(payload, arm, root):
    repo = root / "repo"
    repo.mkdir()
    for name, entry in payload["files"].items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(bytes.fromhex(entry["contents"]))
        path.chmod(0o777 if entry["mode"] & 0o111 else 0o666)
    if arm == "revised":
        path = repo / payload["instruction"]
        path.write_bytes(path.read_bytes().decode().replace(payload["original"], payload["replacement"], 1).encode())
    for folder in ("input", "protected"):
        (root / folder).mkdir()
    request = {key: payload[key] for key in ("task", "identity")}
    (root / "input" / "request.json").write_text(json.dumps(request))
    (root / "protected" / "acceptance.py").write_text(payload["acceptance_script"])
    for path in root.rglob("*"):
        if path.is_dir():
            path.chmod(0o777 if path == repo or repo in path.parents else 0o755)


def _candidate(root):
    files = {}
    size = 0
    for path in root.rglob("*"):
        info = path.lstat()
        if stat.S_ISDIR(info.st_mode):
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_size > 8_000_000:
            raise ExperimentError("candidate has symlinks, special files, or files larger than 8 MB")
        size += info.st_size
        if size > 128_000_000 or len(files) >= 50_000:
            raise ExperimentError("candidate exceeds snapshot resource limits")
        files[str(path.relative_to(root))] = {"sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                                             "mode": info.st_mode & 0o777}
    return digest(files)


def _scratch_root(path, runner):
    if path is None and isinstance(runner, DockerRunner):
        path = Path.home() / ".cache" / "agentos-instruction-experiments"
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path is None:
        return None
    path = Path(path).expanduser()
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ExperimentError("scratch root must be an existing private user-owned directory (mode 0700), without a final symlink")
    path = path.resolve(strict=True)
    if "," in str(path) or "\n" in str(path):
        raise ExperimentError("scratch root contains unsupported mount characters")
    return path


def run(manifest, runner, *, execute=False, scratch_root=None):
    """Run independent cells in alternating order, never against source files."""
    if not execute:
        raise ExperimentError("execution opt-in is required even for injected runners")
    payload = validate(manifest)
    scratch_root = _scratch_root(scratch_root, runner)
    rows = []
    for repeat in range(payload["repeats"]):
        for arm in (("original", "revised") if repeat % 2 == 0 else ("revised", "original")):
            with tempfile.TemporaryDirectory(prefix="agentos-instruction-", dir=scratch_root) as temporary:
                root = Path(temporary)
                root.chmod(0o755)
                _cell(payload, arm, root)
                initial_digest = _candidate(root / "repo")
                result = runner.run(payload, root)
                if result.get("observed_identity") != payload["identity"]:
                    result["identity_matches_declared"] = False
                else:
                    result["identity_matches_declared"] = True
                rows.append({"arm": arm, "repeat": repeat, "result": result,
                             "initial_candidate_digest": initial_digest,
                             "candidate_digest": _candidate(root / "repo"),
                             "acceptance_digest": digest({"script": payload["acceptance_script"],
                                                          "criteria": payload["acceptance_criteria"]})})
    report = {"experiment_digest": manifest["digest"], "rows": rows}
    return {**report, "digest": digest(report)}


def _measurement(metrics, name):
    if not isinstance(metrics, dict):
        return None
    value = metrics.get(name)
    return (value if isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value) and value >= 0 else None)


def _initial_candidate(payload, arm):
    files = {}
    for name, entry in payload["files"].items():
        content = bytes.fromhex(entry["contents"])
        if arm == "revised" and name == payload["instruction"]:
            content = content.decode().replace(payload["original"], payload["replacement"], 1).encode()
        files[name] = {"sha256": hashlib.sha256(content).hexdigest(),
                       "mode": 0o777 if entry["mode"] & 0o111 else 0o666}
    return digest(files)


def _phase_passed(result, phase):
    receipt = result.get(phase, {})
    return (isinstance(receipt, dict) and type(receipt.get("exit_code")) is int
            and receipt["exit_code"] == 0 and not receipt.get("timed_out")
            and not receipt.get("output_truncated"))


def compare(manifest, results):
    """Report evidence without treating absent measurements as zero."""
    payload = validate(manifest)
    sealed = {key: results[key] for key in ("experiment_digest", "rows")}
    if results["experiment_digest"] != manifest["digest"] or results["digest"] != digest(sealed):
        raise ExperimentError("result identity drift")
    rows = results["rows"]
    expected = {(arm, repeat) for arm in ("original", "revised") for repeat in range(payload["repeats"])}
    actual = [(row["arm"], row["repeat"]) for row in rows]
    if len(actual) != len(expected) or set(actual) != expected:
        raise ExperimentError("missing or duplicate experiment cells")
    acceptance_digest = digest({"script": payload["acceptance_script"], "criteria": payload["acceptance_criteria"]})
    arm_digests = {arm: _initial_candidate(payload, arm) for arm in ("original", "revised")}
    for row in rows:
        result = row.get("result")
        if not isinstance(result, dict) or not all(isinstance(result.get(phase), dict)
                                                  for phase in ("agent", "verification")):
            raise ExperimentError("missing structured execution receipts")
        if row.get("acceptance_digest") != acceptance_digest or row.get("initial_candidate_digest") != arm_digests[row["arm"]]:
            raise ExperimentError("acceptance or initial candidate receipt drift")
        if not isinstance(row.get("candidate_digest"), str) or not re.fullmatch("[0-9a-f]{64}", row["candidate_digest"]):
            raise ExperimentError("missing candidate receipt")
    summaries = {}
    missing = []
    for arm in ("original", "revised"):
        chosen = [row["result"] for row in rows if row["arm"] == arm]
        accepted = sum(result.get("observed_identity") == payload["identity"] and
                       _phase_passed(result, "agent") and _phase_passed(result, "verification")
                       for result in chosen)
        summary = {"accepted": accepted, "runs": len(chosen)}
        for metric in ("tool_calls", "tokens", "cost_usd", "interventions"):
            values = [_measurement(result.get("metrics", {}), metric) for result in chosen]
            summary[metric] = sum(values) / len(values) if all(v is not None for v in values) else None
            if summary[metric] is None:
                missing.append(f"{arm}.{metric}")
        times = [_measurement(result.get("agent", {}), "runtime_seconds") for result in chosen]
        summary["runtime_seconds"] = sum(times) / len(times) if all(t is not None for t in times) else None
        if summary["runtime_seconds"] is None:
            missing.append(f"{arm}.runtime_seconds")
        if not all(result.get("observed_identity") == payload["identity"] for result in chosen):
            missing.append(f"{arm}.observed_identity")
        if any(result.get(phase, {}).get("output_truncated") or
               result.get(phase, {}).get("timed_out") for result in chosen
               for phase in ("agent", "verification")):
            missing.append(f"{arm}.complete_execution_output")
        summaries[arm] = summary
    return {"verdict": "inconclusive", "arms": summaries, "missing": missing,
            "safety_related": payload["safety_related"],
            "reason": "Single-task repeated evidence is exploratory; evaluate held-out tasks and safety obligations before adoption.",
            "automatic_promotion": False, "metrics_provenance": sorted({
                row["result"].get("metrics_provenance", "agent_reported unless independently collected") for row in rows}),
            "identity_provenance": "Launch configuration and runner observations; inspect each result's provenance. Provider computation remains unobserved.",
            "execution_boundary": sorted({result.get("scope", "offline_or_injected_runner")
                for row in rows for result in [row["result"]]}),
            "experiment_digest": manifest["digest"]}
