"""Read-only paired replay through an existing core and registered Claude worker.

The worker uses the native Oracle boundary and its existing subscription login.
Only frozen task files cross that boundary. Acceptance stays in a separate local,
network-free Docker container. This runner does not qualify writable missions.
"""
from __future__ import annotations

import sys
if __package__ in (None, ""):
    sys.path.pop(0)
import json
import hashlib
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import time
import uuid

COMMAND = "/usr/local/bin/agentos-readonly-oracle"
BOUNDARY = "agentos-native-readonly-oracle.v1"


class NativeRunner:
    def __init__(self, *, core_app, worker, verifier_image, execute=False):
        from agentos.instruction_experiments import DockerRunner, ExperimentError
        if not execute or not re.fullmatch(r"[a-z0-9-]{2,63}", core_app):
            raise ExperimentError("native execution requires opt-in and a core app")
        if not re.fullmatch(r"[^\s]+@sha256:[0-9a-f]{64}", verifier_image):
            raise ExperimentError("protected verifier image must be digest-pinned")
        self.core_app, self.worker, self.verifier_image = core_app, worker, verifier_image
        self.verifier = DockerRunner(execute=True)
        self.bridge_source = Path(__file__).read_bytes()
        self.source_digest = hashlib.sha256(self.bridge_source).hexdigest()

    def run(self, payload, root):
        from agentos import instruction_experiments as ie
        if payload["agent_command"] != [COMMAND] or payload["identity"]["tools"] != [
                BOUNDARY, "protected-verifier:" + self.verifier_image,
                "native-runner-source:" + self.source_digest]:
            raise ie.ExperimentError("native manifest must bind the read-only runner and verifier")
        files = {}
        for path in (root / "repo").rglob("*"):
            if path.is_file():
                name = str(path.relative_to(root / "repo"))
                if ".git" in Path(name).parts or path.suffix.lower() in {
                        ".png", ".pdf", ".jpg", ".zip", ".bin"} or b"\0" in path.read_bytes():
                    raise ie.ExperimentError("native read-only replay currently supports text files only")
                files[name] = {"contents": path.read_bytes().hex(), "mode": path.stat().st_mode & 0o777}
        request = {"worker": self.worker, "identity": payload["identity"], "files": files,
                   "task": payload["task"], "timeout": payload["timeout"],
                   "source_commit": payload["source_commit"]}
        request["digest"] = ie.digest(request)
        if len(json.dumps(request)) > 2_000_000:
            raise ie.ExperimentError("native pilot input exceeds 2 MB")
        prefix = "/tmp/agentos-instruction-pilot-" + uuid.uuid4().hex
        started = time.monotonic()
        with tempfile.TemporaryDirectory() as local:
            local = Path(local)
            (local / "request.json").write_text(json.dumps(request))
            (local / "bridge.py").write_bytes(self.bridge_source)
            try:
                self._command(["fly", "ssh", "sftp", "put", str(local / "bridge.py"), prefix + ".py",
                               "-a", self.core_app, "--mode", "0600"], 60)
                self._command(["fly", "ssh", "sftp", "put", str(local / "request.json"), prefix + ".input",
                               "-a", self.core_app, "--mode", "0600"], 60)
                self._command(["fly", "ssh", "console", "-a", self.core_app, "-C",
                    shlex.join(["python3", prefix + ".py", prefix + ".input", prefix + ".output"])],
                    payload["timeout"] + 180)
                self._command(["fly", "ssh", "sftp", "get", prefix + ".output", str(local / "result.json"),
                               "-a", self.core_app], 60)
                result = json.loads(ie.read_text(local / "result.json"))
            finally:
                cleanup = "from pathlib import Path; import sys; [Path(sys.argv[1]+s).unlink(missing_ok=True) for s in ('.py','.input','.output')]"
                self._command(["fly", "ssh", "console", "-a", self.core_app, "-C",
                    shlex.join(["python3", "-c", cleanup, prefix])], 60)
        if result.get("request_digest") != request["digest"]:
            raise ie.ExperimentError("native response identity drift")
        message = result.pop("message")
        (root / "repo" / ".native-response.txt").write_text(message)
        verification = self.verifier._invoke(
            {**payload, "identity": {**payload["identity"], "image": self.verifier_image}}, root, "verify")
        return {"agent": {"exit_code": 0, "runtime_seconds": time.monotonic() - started,
                          "stdout": message},
                "verification": verification, **result,
                "metrics_provenance": "native_cli_transcript; subscription_cost_unknown",
                "scope": "read_only_reply_replay"}

    @staticmethod
    def _command(argv, timeout):
        from agentos.instruction_experiments import _bounded_process, ExperimentError
        result = _bounded_process(argv, timeout)
        if result["exit_code"] != 0:
            raise ExperimentError("native transport refused: " + result["stderr"][-800:])
        return result


def core_turn(input_path, output_path):
    """Core-side bridge. Never receives the acceptance program or credentials."""
    from agentos.runner.remote import load_hosts
    from agentos.runner.fly_exec import (FlyExecTransport, _IDLE_PROGRAM, _remote_state,
        ORACLE_TURN_PREFIX, TURN_LIVE_SECONDS, UNCOLLECTED_MAX_SECONDS)
    from agentos.oracle.remote_turn import FlyOracleTransport, _binary
    from agentos.oracle.transport import ClaudeOracleTransport
    from agentos.ids import content_digest
    import hashlib
    data = Path(input_path).read_bytes()
    if len(data) > 2_000_000:
        raise ValueError("native input exceeds limit")
    request = json.loads(data)
    declared_digest = request.pop("digest")
    actual = hashlib.sha256(json.dumps(request, sort_keys=True, separators=(",", ":"),
                                     allow_nan=False).encode()).hexdigest()
    if actual != declared_digest or not 1 <= request["timeout"] <= 1800:
        raise ValueError("native request identity or timeout invalid")
    state = Path("/data/agentos")
    host = next(h for h in load_hosts(state) if h.name == request["worker"]
                and h.kind == "fly" and h.engines == ("claude",))
    identity = request["identity"]
    source_digest = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    if identity["tools"][-1] != "native-runner-source:" + source_digest:
        raise ValueError("native runner source identity drift")
    if identity["image"] != host.fly.image or not identity["model"].startswith(("claude-opus-", "claude-fable-")):
        raise ValueError("worker image or qualified model mismatch")
    fly = FlyExecTransport(state_root=state)
    with fly.deadline(host, request["timeout"] + 120, "fly_exec.turn_timeout"):
        fly.placement_guard(host, repository_required=False)
        machine = fly.ensure_started(host, create=False, repository_required=False)
        busy = json.loads(fly._checked(host, machine, ["python3", "-c", _IDLE_PROGRAM,
            _remote_state(host), str(UNCOLLECTED_MAX_SECONDS), ORACLE_TURN_PREFIX,
            str(TURN_LIVE_SECONDS)])["stdout"])
        if busy.get("active") or busy.get("uncollected"):
            raise ValueError("worker is busy; preserve its existing work")
        version = fly._checked(host, machine, ["/usr/local/bin/claude", "--version"])["stdout"].strip()
        if version != identity["harness_version"]:
            raise ValueError("worker CLI version drift")
    with tempfile.TemporaryDirectory(prefix="agentos-instruction-source-") as temporary:
        repo = Path(temporary)
        for name, entry in request["files"].items():
            path = repo / name
            if path.is_absolute() and not path.resolve().is_relative_to(repo):
                raise ValueError("invalid source path")
            if ".git" in path.relative_to(repo).parts or ".." in Path(name).parts:
                raise ValueError("invalid source metadata path")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(bytes.fromhex(entry["contents"]))
            path.chmod(entry["mode"])
            if _binary(path):
                raise ValueError("native snapshot cannot preserve this binary file")
        git_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
        git_env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL="/dev/null", GIT_ATTR_NOSYSTEM="1")
        for argv in (["git", "-c", "init.templateDir=", "init", "-q", str(repo)],
                     ["git", "-C", str(repo), "add", "-f", "."]):
            subprocess.run(argv, check=True, capture_output=True, timeout=15, env=git_env)
        delegate = ClaudeOracleTransport(executable=Path("/usr/local/bin/claude"), model=identity["model"])
        transport = FlyOracleTransport(delegate, host, state_root=state, fly=fly)
        turn = transport.run_turn(workdir=repo,
            prompt="Apply the repository AGENTS.md instructions to this read-only task. Return the requested answer in your final message.\n\n" + request["task"],
            model=identity["model"], reasoning_effort=identity["effort"], timeout_seconds=request["timeout"])
    events = [json.loads(line) for line in turn.raw_stdout.splitlines() if line.strip().startswith("{")]
    init = next((event for event in events if event.get("type") == "system" and event.get("subtype") == "init"), {})
    end = next((event for event in reversed(events) if event.get("type") == "result"), {})
    usage = end.get("usage") or {}
    token_fields = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
    tokens = sum(usage[key] for key in token_fields) if all(type(usage.get(key)) is int for key in token_fields) else None
    observed = {**identity, "model": init.get("model"), "harness_version": version, "image": host.fly.image}
    result = {"request_digest": declared_digest, "source_commit": request["source_commit"],
        "message": turn.message, "observed_identity": observed,
        "identity_provenance": {"model": "CLI init event", "effort": "native request argv; provider computation unobserved",
                                "image": "registered digest checked by placement guard"},
        "worker": {"host": host.name, "machine": machine, "image": host.fly.image},
        "metrics": {"tokens": tokens, "cost_usd": None, "interventions": 0,
                    "tool_calls": sum(item.get("type") == "tool_use" for event in events
                        for item in (event.get("message") or {}).get("content", []) if isinstance(item, dict))},
        "transcript_digest": content_digest(events)}
    result["runner_source_digest"] = source_digest
    Path(output_path).write_text(json.dumps(result))
    Path(output_path).chmod(0o600)


if __name__ == "__main__":
    core_turn(*sys.argv[1:])
