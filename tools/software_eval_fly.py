"""Fly-native execution primitives for software_eval bench cells.

Owner decision 2026-08-31: bench cells run on Fly Machines built from each
task's own SWE-bench image, so the direct-Codex arm works inside the
environment the task's test suite was written for. (The Agent OS arm and
its in-machine cell driver were retired on 2026-11-22.) The laptop remains the orchestrator and
the only place hidden tests and the blinded judge ever run; machines never
see them.

This module carries the proven machine plumbing (M1-M3, 2026-08-31):

- Machines REST API for create/status/exec/destroy (flyctl's `machine run`
  rejects digest references and has no machine-readable output).
- Credentials ride machine-config file literals and are chmod'd 0600 in the
  first exec; they never appear in argv, logs, images, or this repository.
- The exec API caps one command at 600 seconds and truncates long argv, so
  long work runs detached behind a done-file and files ship base64-chunked.
- Engine CLIs must be reachable from the adapters' fixed host-policy paths
  (/usr/local/bin), and every exec needs HOME=/root spelled explicitly.

The runtime/provisioner adapters that plug these primitives into
software_eval's run seams land with the fly-native smoke rerun (M5).
"""

from __future__ import annotations

import base64
import json
import shlex
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from pathlib import Path

MACHINES_API_ROOT = "https://api.machines.dev/v1"
EXEC_TIMEOUT_CAP_SECONDS = 600
SHIP_CHUNK_CHARS = 6000
CELL_GUEST = {"cpu_kind": "shared", "cpus": 4, "memory_mb": 8192}
CELL_CONTAINMENT_ENV = {"AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell"}


class FlyCellError(RuntimeError):
    """A machine operation failed in a way the caller must see."""


def _default_http(
    method: str, url: str, body: bytes | None, headers: dict[str, str],
    timeout: float,
) -> tuple[int, str]:
    request = urllib.request.Request(
        url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


class FlyCellMachines:
    """Minimal Machines-API client for one bench app.

    The token travels only as the Authorization header. Exec output is the
    only channel that could echo it, and nothing this module runs prints
    credentials; callers must keep it that way.
    """

    def __init__(
        self, *, app: str, region: str, token: str,
        http: Callable[..., tuple[int, str]] = _default_http,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not token:
            raise FlyCellError("fly API token is required")
        self.app = app
        self.region = region
        self.__token = token
        self._http = http
        self._sleep = sleep

    def _api(self, method: str, path: str, payload: object = None,
             timeout: float = 120.0) -> Mapping[str, object]:
        body = None
        headers = {"Authorization": f"Bearer {self.__token}"}
        if payload is not None:
            body = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        status, text = self._http(
            method, f"{MACHINES_API_ROOT}/apps/{self.app}{path}",
            body, headers, timeout)
        if status >= 300:
            raise FlyCellError(
                f"machines API {status}: "
                + text[:400].replace(self.__token, "[REDACTED]"))
        try:
            decoded = json.loads(text) if text else {}
        except json.JSONDecodeError:
            decoded = {}
        return decoded if isinstance(decoded, Mapping) else {}

    def create(self, *, name: str, image: str,
               files: list[Mapping[str, str]],
               env: Mapping[str, str] | None = None,
               metadata: Mapping[str, str] | None = None,
               rootfs_size_mb: int | None = None) -> str:
        config: dict[str, object] = {
            "image": image,
            "auto_destroy": False,
            "restart": {"policy": "no"},
            "guest": dict(CELL_GUEST),
            "files": list(files),
            "env": dict(env or {}),
            "metadata": dict(metadata or {}),
        }
        if rootfs_size_mb:
            config["rootfs_size_mb"] = int(rootfs_size_mb)
        payload = self._api("POST", "/machines", {
            "name": name, "region": self.region, "config": config,
        })
        machine_id = payload.get("id")
        if not isinstance(machine_id, str) or not machine_id:
            raise FlyCellError("machine create returned no id")
        return machine_id

    def wait_started(self, machine_id: str, *, attempts: int = 60) -> None:
        for _ in range(attempts):
            state = self._api("GET", f"/machines/{machine_id}").get("state")
            if state == "started":
                return
            self._sleep(3.0)
        raise FlyCellError(f"machine {machine_id} never reached started")

    def exec(self, machine_id: str, command: str, *,
             timeout: int = 120) -> Mapping[str, object]:
        bounded = min(int(timeout), EXEC_TIMEOUT_CAP_SECONDS)
        return self._api(
            "POST", f"/machines/{machine_id}/exec",
            {"command": ["/bin/sh", "-c", command], "timeout": bounded},
            timeout=bounded + 60.0)

    def ship_bytes(self, machine_id: str, data: bytes, dest: str) -> None:
        """Chunked base64 upload: the exec argv cannot carry large files."""
        encoded = base64.b64encode(data).decode("ascii")
        staging = "/tmp/agentos-ship.b64"
        self.exec(machine_id, f"rm -f {shlex.quote(staging)}")
        for start in range(0, len(encoded), SHIP_CHUNK_CHARS):
            chunk = encoded[start:start + SHIP_CHUNK_CHARS]
            self.exec(
                machine_id,
                f"printf %s {chunk} >> {shlex.quote(staging)}")
        landed = self.exec(
            machine_id,
            f"base64 -d {shlex.quote(staging)} > {shlex.quote(dest)}"
            f" && rm -f {shlex.quote(staging)} && wc -c < {shlex.quote(dest)}")
        observed = str(landed.get("stdout", "")).strip()
        if observed != str(len(data)):
            raise FlyCellError(
                f"ship to {dest} landed {observed or 'nothing'} bytes,"
                f" expected {len(data)}")

    def pull_file(self, machine_id: str, source: str,
                  *, timeout: int = 180) -> bytes:
        result = self.exec(
            machine_id,
            f"base64 -w0 {shlex.quote(source)}", timeout=timeout)
        encoded = str(result.get("stdout", "")).strip()
        if not encoded:
            raise FlyCellError(f"pull of {source} returned no content")
        return base64.b64decode(encoded)

    def run_detached(self, machine_id: str, command: str, *,
                     log_path: str, done_path: str,
                     timeout_seconds: int) -> None:
        """Launch long work behind nohup; exec sessions cap at 600s."""
        inner = (f"HOME=/root timeout {int(timeout_seconds)} {command}"
                 f" > {shlex.quote(log_path)} 2>&1;"
                 f" echo $? > {shlex.quote(done_path)}")
        self.exec(
            machine_id,
            "nohup /bin/sh -c " + shlex.quote(inner)
            + " >/dev/null 2>&1 & echo detached")

    def poll_done(self, machine_id: str, done_path: str, *,
                  deadline_seconds: int,
                  interval_seconds: float = 60.0) -> int:
        deadline = time.monotonic() + deadline_seconds
        while time.monotonic() < deadline:
            result = self.exec(
                machine_id, f"cat {shlex.quote(done_path)} 2>/dev/null")
            text = str(result.get("stdout", "")).strip()
            if text:
                try:
                    return int(text.splitlines()[0])
                except ValueError as exc:
                    raise FlyCellError(
                        f"done file {done_path} held {text[:40]!r}") from exc
            self._sleep(interval_seconds)
        raise FlyCellError(
            f"detached work never finished within {deadline_seconds}s")

    def destroy(self, machine_id: str) -> None:
        self._api("DELETE", f"/machines/{machine_id}?force=true")


def credential_files(state_root: Path, codex_home: Path) -> list[dict[str, str]]:
    """Machine-config file literals for a cell's engine credentials.

    Contents come straight from the operator host's own files; they are
    base64 for the Machines API transport, never logged, and the first
    exec on a new machine must chmod them 0600 (file literals land 0644,
    and the review-scorer loader refuses anything but 0600).
    """
    def literal(path: Path, guest_path: str) -> dict[str, str]:
        return {"guest_path": guest_path,
                "raw_value": base64.b64encode(path.read_bytes()).decode()}

    scorer = json.loads((state_root / "review_scorer.json").read_text())
    scorer["credential_path"] = (
        "/root/.local/state/agent-os-v1/secrets/review-scorer-token")
    config_toml = (
        'model = "gpt-6.1-sol"\nmodel_reasoning_effort = "high"\n'
        'preferred_auth_method = "chatgpt"\n')
    return [
        literal(codex_home / "auth.json", "/root/.codex/auth.json"),
        {"guest_path": "/root/.codex/config.toml",
         "raw_value": base64.b64encode(config_toml.encode()).decode()},
        literal(state_root / "claude-oauth-token", "/root/.claude-oauth-token"),
        {"guest_path": "/root/.local/state/agent-os-v1/review_scorer.json",
         "raw_value": base64.b64encode(json.dumps(scorer).encode()).decode()},
        literal(state_root / "secrets" / "review-scorer-token",
                "/root/.local/state/agent-os-v1/secrets/review-scorer-token"),
    ]


CREDENTIAL_CHMOD_COMMAND = (
    "chmod 600 /root/.codex/auth.json /root/.claude-oauth-token "
    "/root/.local/state/agent-os-v1/secrets/review-scorer-token")


def build_cell_image(
    *, task_image: str, tag: str, dockerfile_dir: Path,
    repo_archive: Path,
    run: Callable[..., subprocess.CompletedProcess] = subprocess.run,
) -> str:
    """Build and push one task's cell overlay image; returns the digest ref.

    The overlay Dockerfile adds git/python3/node, the pinned engine CLIs
    symlinked onto the adapters' fixed host-policy paths, and the Agent OS
    repository snapshot bound to a synthetic commit. The caller supplies
    the repo archive (git archive of the exact orchestrator tip) so the
    image records which harness version each cell ran.
    """
    metadata_path = dockerfile_dir / "buildmeta.json"
    completed = run(
        ["docker", "buildx", "build", "--platform", "linux/amd64",
         "--build-arg", f"TASK_IMAGE={task_image}",
         "--tag", tag,
         "--metadata-file", str(metadata_path),
         "--push", str(dockerfile_dir)],
        text=True, capture_output=True, check=False)
    if completed.returncode != 0:
        raise FlyCellError(
            "cell image build failed: "
            + (completed.stderr or completed.stdout or "")[-400:])
    metadata = json.loads(metadata_path.read_text())
    digest = str(metadata.get("containerimage.digest", ""))
    if not digest.startswith("sha256:"):
        raise FlyCellError("cell image build produced no digest")
    repository = tag.rsplit(":", 1)[0]
    return f"{repository}@{digest}"


class FlyDirectCellBackend:
    """Direct-arm cell execution on Fly Machines.

    One instance serves both the environment-provisioner and the
    direct-runtime seams of ``software_eval.run``: ``provision`` boots a
    machine from the task's flattened cell image, ``run`` executes one
    detached codex turn against /testbed, and ``patch_of`` pulls the staged
    diff and destroys the machine. Local record directories still exist per
    cell (the experiment file and scratch live on the orchestrator), while
    repo_root/worktree_path name the machine's /testbed; the machine handle
    is tracked per cell id, never inside the CellEnvironment.
    """

    def __init__(self, *, machines: FlyCellMachines,
                 cell_images: Mapping[str, Mapping[str, object]],
                 credential_files: list[Mapping[str, str]],
                 environment_factory: Callable[..., object],
                 outcome_factory: Callable[..., object],
                 quota_pause_states: frozenset[str] = frozenset(),
                 quota_classifier: Callable[..., Mapping | None] | None = None,
                 run_timeout_seconds: int = 1800) -> None:
        self._machines = machines
        self._images = cell_images
        self._files = credential_files
        self._environment_factory = environment_factory
        self._outcome_factory = outcome_factory
        self._quota_pause_states = quota_pause_states
        self._quota_classifier = quota_classifier
        self._timeout = run_timeout_seconds
        self._cells: dict[str, str] = {}
        self._envs: dict[str, str] = {}

    @staticmethod
    def _sanitize(cell_id: str) -> str:
        return "".join(
            ch if ch.isalnum() or ch == "-" else "-" for ch in cell_id
        ).strip("-")[:60].lower()

    def provision(self, *, root, cell_id: str, task: Mapping[str, object]):
        task_id = str(task["task_id"])
        entry = self._images.get(task_id)
        if not isinstance(entry, Mapping) or not entry.get("image"):
            raise FlyCellError(f"no cell image recorded for {task_id}")
        cell_dir = Path(root) / "cells" / self._sanitize(cell_id)
        state_root = cell_dir / "state"
        state_root.mkdir(parents=True, exist_ok=True)
        machine_id = self._machines.create(
            name=f"cell-{self._sanitize(cell_id)}"[:60],
            image=str(entry["image"]),
            files=list(self._files),
            env={"AGENTOS_VERIFICATION_CONTAINMENT": "machine-cell"},
            metadata={"purpose": "bench-cell", "cell_id": cell_id[:60]},
            rootfs_size_mb=(int(entry["rootfs_size_mb"])
                            if entry.get("rootfs_size_mb") else None),
        )
        self._machines.wait_started(machine_id)
        self._machines.exec(machine_id, CREDENTIAL_CHMOD_COMMAND)
        self._machines.exec(
            machine_id,
            "cd /testbed && git checkout -q . && git clean -qfd")
        self._cells[cell_id] = machine_id
        env = self._environment_factory(
            repo_root="/testbed",
            state_root=str(state_root),
            worktree_path="/testbed",
            base_commit=str(task["base_commit"]),
            branch_name=f"agentos/software-eval-{self._sanitize(cell_id)}",
        )
        self._envs[str(state_root)] = cell_id
        return env

    def _machine_for(self, env) -> str:
        cell_id = self._envs.get(str(env.state_root))
        machine_id = self._cells.get(cell_id or "")
        if not machine_id:
            raise FlyCellError(f"no machine for cell env {env.state_root}")
        return machine_id

    def run(self, *, env, prompt: str, model: str | None,
            resume_session_id: str | None):
        machine_id = self._machine_for(env)
        self._machines.ship_bytes(
            machine_id, prompt.encode("utf-8"), "/root/cell-prompt.txt")
        command = (
            "cd /testbed && codex exec --skip-git-repo-check "
            "--sandbox workspace-write "
            "-c sandbox_workspace_write.network_access=true "
            "\"$(cat /root/cell-prompt.txt)\"")
        self._machines.exec(
            machine_id, "rm -f /root/cell-done /root/cell-run.log")
        self._machines.run_detached(
            machine_id, command, log_path="/root/cell-run.log",
            done_path="/root/cell-done", timeout_seconds=self._timeout)
        exit_code = self._machines.poll_done(
            machine_id, "/root/cell-done",
            deadline_seconds=self._timeout + 300)
        tail = ""
        try:
            tail = self._machines.pull_file(
                machine_id, "/root/cell-run.log").decode(
                "utf-8", "replace")[-4000:]
        except FlyCellError:
            pass
        quota = None
        if self._quota_classifier is not None:
            quota = self._quota_classifier(
                "codex", succeeded=exit_code == 0, exit_code=exit_code,
                stderr_tail=tail, error_fields=[], source="execution")
        if quota and quota.get("state") in self._quota_pause_states:
            return self._outcome_factory(
                status="quota_paused", reason=quota.get("family"),
                quota=quota)
        return self._outcome_factory(
            status="succeeded" if exit_code == 0 else "failed",
            reason=None if exit_code == 0 else f"exit_code={exit_code}")


    def patch_of(self, env) -> str:
        machine_id = self._machine_for(env)
        try:
            result = self._machines.exec(
                machine_id,
                "cd /testbed && git add -A && "
                f"git diff --cached {env.base_commit} | base64 -w0",
                timeout=300)
            encoded = str(result.get("stdout", "")).strip()
            import base64 as _b64
            patch = (_b64.b64decode(encoded).decode("utf-8", "replace")
                     if encoded else "")
        finally:
            self._machines.destroy(machine_id)
        return patch


def load_cell_images(path: Path) -> dict[str, dict[str, object]]:
    """The per-task cell image registry the image-build step writes."""
    loaded = json.loads(Path(path).read_text())
    if not isinstance(loaded, dict):
        raise FlyCellError("cell image registry must be an object")
    return loaded
