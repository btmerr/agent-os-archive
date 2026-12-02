"""Guarded verification on a disposable Fly Machine (owner decision 2026-10-11).

The hosted core holds the database and service credentials, so it never runs
a candidate's commands, and Linux has no local verification boundary
(``verify._containment_provider``). Instead each verification starts one
credential-free Machine in the check-cell app from the worker image, with
``AGENTOS_VERIFICATION_CONTAINMENT=machine-cell``. The core sends its
repository as a Git bundle over the private network; the Machine rebuilds the
repository and the candidate worktree at the core's own absolute paths, runs
the real ``VerificationRunner`` there for each command, and returns the
observation and its output files to the same paths on the core. The Machine
is destroyed when verification ends.

Trust boundary on the cell (self-repair plan section 3, 2026-10-18). Fly exec
runs as root. The core's start program claims one root-owned work directory
per command and launches this module from the pinned installed image, in
isolated Python with a sealed environment, as the trusted parent. That parent
owns the request, launch and terminal records (root, mode 0600), runs the
real ``VerificationRunner`` itself, and launches only the candidate command
as ``CELL_RUN_USER`` (uid 10001, cleared groups, no new privileges). The
candidate therefore cannot write a control record, replace an import, or
report its own success: the terminal record carries the exit status and
output digests the parent observed, and the core checks the fetched output
against them. A vanished parent without a terminal record is lost, never
running; a reused PID cannot count as alive.

Restart recovery reobserves the recorded operation and commands. It does not
submit a command that already has a durable dispatch claim.
"""

from __future__ import annotations

import base64
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import time
from types import SimpleNamespace
import uuid

from . import verify as verify_mod

APP_ENV = "AGENTOS_FLY_CHECK_APP"
IMAGE_ENV = "AGENTOS_FLY_CHECK_IMAGE"
CELL_REGION = "lax"
#: Dedicated CPUs: on shared CPUs the cell ran native test modules about ten
#: times slower than a Mac once Fly's burst allowance ran out (2026-11-21:
#: tests.test_brain_landing_native 18-25 min on the cell, 2 min on a Mac).
CELL_GUEST = {"cpu_kind": "performance", "cpus": 4, "memory_mb": 8192}
CELL_ENV = {verify_mod.VERIFICATION_CONTAINMENT_ENV: verify_mod.MACHINE_CELL_PROVIDER}
#: Root Python the core runs on a cell. ``-I`` ignores PYTHONDONTWRITEBYTECODE,
#: so without ``-B`` a root import after os.umask(0o077) left stdlib .pyc files
#: only root could read, and sandboxed checks then failed (2026-11-06).
ROOT_PYTHON = ["python3", "-I", "-B"]
#: Machine-side setup (bundle fetch, worktree) and each command run detached;
#: the core watches them in bounded exec calls.
SETUP_SECONDS = 600
RESULT_MARGIN_SECONDS = 120
#: Longest single bounded wait for the collector's terminal record.
FETCH_WAIT_SECONDS = 45
# Fly's exec endpoint sometimes loses its own child ("No child process", os
# error 10; ten times in the week to 2026-11-17), and its Machines API sometimes
# drops a request with a 5xx ("unavailable: unexpected EOF", twice on 2026-11-17).
# ``_ask_again`` repeats only calls that are safe to repeat: reads, a request
# staged in a new file, and a start (see ``_launch``). The named bundle file
# never repeats: its exclusive create refuses a second try.
POLL_EXEC_LOST_RETRIES = 3
_POLL_RETRYABLE = ("No child process", "Machines API 5")
# A read that answers late is also asked again. A status wait runs Fly's exec
# for at most FETCH_WAIT_SECONDS + 10 s, but the cell starts its 45 s wait
# only after Python starts and imports this module. On a busy shared-CPU
# cell that start can pass 10 s; Fly then ends the exec and answers 408
# (fly_exec.exec_timeout, four Builds stopped on 2026-11-17/18). A read
# changes nothing, so a late answer costs one more ask; a start or a stage
# that times out still fails, because its effect is unknown.
_READ_LATE = ("fly_exec.exec_timeout", "check_cell.observation_unavailable")
#: Output files returned to the core, each at most this size.
OUTPUT_MAX_BYTES = 8 * 1024 * 1024
READ_CHUNK_BYTES = 2 * 1024 * 1024
#: A started cell whose operation has had no verification Event this long,
#: and is not the current Run of a VERIFYING Mission whose advance may be
#: live, was left by a dead verification; housekeeping stops it.
ORPHAN_CELL_AGE_SECONDS = 6 * 3600

#: The cell protocol this core speaks. The start program refuses an installed
#: image whose verifier declares another value, so a new core launcher can
#: never run an older installed verifier as root. Moving this constant
#: requires releasing core and worker image together.
CELL_PROTOCOL = "check-cell-trusted-parent.v2"
CELL_LAUNCH_SCHEMA = "check-cell-launch.v1"
CELL_TERMINAL_SCHEMA = "check-cell-terminal.v1"
#: The worker image's unprivileged run user. Fly exec runs as root, and a
#: check run as root reads mode-000 files, so every permission test failed in
#: a cell that passes on a developer's machine (2026-10-14). The trusted
#: parent applies exactly this identity at the candidate command's launch.
CELL_RUN_UID = 10001
CELL_RUN_USER = {"uid": CELL_RUN_UID, "gid": CELL_RUN_UID, "groups": [], "no_new_privs": True}
#: One root-owned control directory per command, named by its command id.
WORK_ROOT = "/var/tmp/agentos-check-"
LAUNCH_RECORD = "launch.json"
TERMINAL_RECORD = "terminal.json"
CREDENTIAL_PROBE_RECORD = "credential-probe.json"
PROC_ROOT = Path("/proc")
_PR_SET_CHILD_SUBREAPER = 36
_COMMAND_ID = re.compile(r"^[0-9a-f]{32}$")
_COMMIT = re.compile(r"^[0-9a-f]{7,64}$")
_START_FAILURES = {
    64: "check_cell.start_arguments_invalid",
    70: "check_cell.image_protocol_unsupported",
    75: "check_cell.launch_already_claimed",
    77: "check_cell.exec_not_privileged",
    78: "check_cell.cell_environment_invalid",
    79: "check_cell.collector_start_failed",
    80: "check_cell.collector_start_pending",
}


class CheckCellError(RuntimeError):
    """The check cell could not be provisioned or did not report."""


def _enable_cell_descendant_reaping() -> None:
    if ctypes.CDLL(None, use_errno=True).prctl(_PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "PR_SET_CHILD_SUBREAPER refused")


def _wait_cell_descendants() -> int:
    reaped = 0
    while True:
        try:
            os.waitpid(-1, 0)
            reaped += 1
        except InterruptedError:
            continue
        except ChildProcessError:
            return reaped


def _stop_cell_run_user(run_user) -> None:
    """Signal only the cell UID, from a child that cannot signal root."""
    import signal
    if (sys.platform != "linux" or os.geteuid() != 0 or run_user != CELL_RUN_USER
            or os.environ.get(verify_mod.VERIFICATION_CONTAINMENT_ENV) != verify_mod.MACHINE_CELL_PROVIDER):
        raise CheckCellError("check_cell.descendant_cleanup_unavailable")
    drop = verify_mod._run_user_preexec(run_user, verify_mod._verification_lifecycle_policy())
    helper = os.fork()
    if helper == 0:
        try:
            drop()
            try:
                os.kill(-1, signal.SIGKILL)
            except ProcessLookupError:
                pass
        except BaseException:
            os._exit(1)
        os._exit(0)
    _, status = os.waitpid(helper, 0)
    if not os.WIFEXITED(status) or os.WEXITSTATUS(status) != 0:
        raise CheckCellError("check_cell.descendant_cleanup_failed")


def _wait_contained_process(process, run_user) -> tuple[int, bool]:
    # The primary owns its duration. Only its actual exit permits cleanup.
    process.communicate()
    if run_user is None:
        return 0, False
    reaped, forced = 0, False
    while True:
        while True:
            try:
                child, _ = os.waitpid(-1, os.WNOHANG)
            except InterruptedError:
                continue
            except ChildProcessError:
                break
            if child == 0:
                break
            reaped += 1
        survivors = []
        for path in PROC_ROOT.iterdir():
            if path.name.isdecimal():
                try:
                    if path.stat().st_uid == CELL_RUN_UID:
                        survivors.append(path)
                except FileNotFoundError:
                    continue
        if not survivors:
            return reaped + _wait_cell_descendants(), forced
        _stop_cell_run_user(run_user)
        forced = True
        # Let killed parents exit and their descendants reach the subreaper.
        time.sleep(0.01)


def verification_runner(*, output_root: Path, worktree: str, repository_root: str | None,
                        state_root: Path | None = None, operation_factory=None):
    """The runner for this host: local containment, else a Fly check cell.

    A host with its own boundary (Seatbelt, or a Machine that is itself a
    cell) verifies locally. A host without one uses the check-cell app named
    by ``AGENTOS_FLY_CHECK_APP``; with neither, the local runner reports
    containment unavailable, as before.
    """
    if verify_mod._containment_provider()[1] or not os.environ.get(APP_ENV, "").strip():
        return verify_mod.VerificationRunner(output_root=output_root)
    root = Path(state_root or os.environ.get("AGENTOS_STATE_ROOT", ""))
    image = _worker_image(root)
    if not repository_root:
        raise CheckCellError("check_cell.repository_unknown")
    if operation_factory is None:
        raise CheckCellError("check_cell.operation_required")
    return FlyVerificationRunner(output_root=output_root, worktree=worktree,
                                 repository_root=repository_root, state_root=root,
                                 app=os.environ[APP_ENV].strip(), image=image,
                                 operation=operation_factory())


def _worker_image(state_root: Path) -> str:
    image = os.environ.get(IMAGE_ENV, "").strip()
    if not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", image):
        raise CheckCellError("check_cell.image_unavailable")
    return image


def _ask_again(call, step: str, *, read: bool = False):
    """Return ``call()``; ask again, a bounded number of times, when Fly loses the answer.

    A ``read`` is also asked again when its answer comes too late. The error
    that ends the tries names the step, the try, and how long it took.
    """
    import dataclasses
    from .remote import RemoteError
    for attempt in range(POLL_EXEC_LOST_RETRIES + 1):
        began = time.monotonic()
        try:
            return call()
        except RemoteError as exc:
            failure = exc.failure
            lost = failure.code == "fly_exec.api_failed" and any(
                mark in str(failure.detail) for mark in _POLL_RETRYABLE)
            if attempt == POLL_EXEC_LOST_RETRIES or not (lost or (read and failure.code in _READ_LATE)):
                raise RemoteError(dataclasses.replace(failure, detail=(
                    f"check cell {step}, try {attempt + 1}, {time.monotonic() - began:.1f}s"
                    + (f": {failure.detail}" if failure.detail else "")))) from exc


class FlyVerificationRunner:
    """``VerificationRunner.run`` executed on one disposable check cell."""

    def __init__(self, *, output_root: Path, worktree: str, repository_root: str,
                 state_root: Path, app: str, operation, transport=None, image: str | None = None) -> None:
        from .fly_exec import FlyExecTransport
        output_root.mkdir(parents=True, exist_ok=True)
        self.output_root = output_root.resolve(strict=True)
        self.worktree = str(Path(worktree).resolve())
        self.repository_root = str(Path(repository_root).resolve())
        self.host = SimpleNamespace(name="fly-check-cell", fly=SimpleNamespace(app=app))
        self.transport = transport or FlyExecTransport(state_root=state_root)
        self.image = image or _worker_image(state_root)
        self.operation = operation
        prior = operation.lookup("verification.operation.intent")
        self.guest = prior.payload["data"]["guest"] if prior is not None else CELL_GUEST
        self.environment = prior.payload["data"]["environment"] if prior is not None else CELL_ENV
        self.machine: str | None = None
        self.head: str | None = None
        self._commands: list[str] = []

    # -- cell lifecycle ----------------------------------------------------

    def _declare(self, head_commit: str) -> None:
        if head_commit != self.operation.bound["head_commit"]:
            raise CheckCellError("check_cell.candidate_mismatch")
        prior = self.operation.lookup("verification.operation.intent")
        if prior is not None:
            self.image = prior.payload["data"]["image"]
        self.operation.record("verification.operation.intent", {
            "protocol": CELL_PROTOCOL, "app": self.host.fly.app, "image": self.image,
            "repository_root": self.repository_root, "worktree": self.worktree,
            "output_root": str(self.output_root), "guest": self.guest,
            "environment": CELL_ENV, "setup_expected_seconds": SETUP_SECONDS,
            "lifecycle": verify_mod._verification_lifecycle_policy(),
        })

    def _metadata(self) -> dict:
        from agentos.ids import content_digest
        return {"agentos_role": "check-cell", "agentos_verification": self.operation.operation_id,
                "agentos_verification_binding": content_digest(self.operation.bound),
                "agentos_verification_protocol": CELL_PROTOCOL}

    def _check_machine(self, row: dict) -> None:
        from .fly_exec import machine_image
        config = row.get("config") or {}
        if (machine_image(row) != self.image or config.get("mounts")
                or config.get("env") != self.environment
                or any((config.get("metadata") or {}).get(key) != value
                       for key, value in self._metadata().items())
                or any((config.get("guest") or {}).get(key) != value
                       for key, value in self.guest.items())
                or (config.get("init") or {}).get("exec") != ["/bin/sleep", "infinity"]):
            raise CheckCellError("check_cell.machine_binding_mismatch")

    def _find_machine(self) -> None:
        saved = self.operation.lookup("verification.operation.machine")
        if saved is not None:
            machine = saved.payload["data"]["machine_id"]
            row = self._machine_row(machine)
            if row is None:
                raise CheckCellError("check_cell.machine_lost")
        else:
            rows = self.transport._call(self.host, "GET", "/machines")
            if not isinstance(rows, list):
                raise CheckCellError("check_cell.census_unavailable")
            matches = [item for item in rows if (item.get("config", {}).get("metadata") or {}).get(
                "agentos_verification") == self.operation.operation_id]
            if len(matches) != 1:
                raise CheckCellError("check_cell.create_outcome_unknown")
            row = matches[0]
        self._check_machine(row)
        self.machine = row["id"]
        self.operation.record_machine({"machine_id": self.machine})

    def _machine_row(self, machine: str) -> dict | None:
        from .remote import RemoteError
        try:
            with self.transport.deadline(self.host, 60, "check_cell.observation_unavailable", "transfer"):
                status, body = self.transport._api(self.host).raw("GET", f"/machines/{machine}")
        except RemoteError:
            raise
        except RuntimeError as exc:
            raise CheckCellError("check_cell.machine_observation_unavailable") from exc
        if status == 404:
            return None
        if status != 200:
            raise CheckCellError(f"check_cell.machine_observation_unavailable: HTTP {status}")
        try:
            row = json.loads(body)
        except ValueError as exc:
            raise CheckCellError("check_cell.machine_observation_malformed") from exc
        if not isinstance(row, dict) or row.get("id") != machine:
            raise CheckCellError("check_cell.machine_observation_malformed")
        return None if row.get("state") == "destroyed" else row

    def _start(self, head_commit: str) -> None:
        from .fly_exec import repository_bundle
        transport, host = self.transport, self.host
        self._declare(head_commit)
        with transport.deadline(host, SETUP_SECONDS, "check_cell.start_timeout", "supervisor_boot"):
            _, owned = self.operation.claim_dispatch()
            if owned:
                self.operation.require_execution_authority()
                suffix = hashlib.sha256(self.operation.operation_id.encode()).hexdigest()[:16]
                row = transport._call(host, "POST", "/machines", {
                    "name": "check-" + suffix, "region": CELL_REGION,
                    "config": {"image": self.image, "guest": dict(self.guest), "env": dict(CELL_ENV),
                               "init": {"exec": ["/bin/sleep", "infinity"]},
                               "auto_destroy": True, "restart": {"policy": "no"},
                               "metadata": self._metadata()}}, leg="supervisor_boot")
                if not isinstance(row, dict) or not isinstance(row.get("id"), str):
                    raise CheckCellError("check_cell.create_failed")
                self.machine = row["id"]
                self.operation.record_machine({"machine_id": self.machine})
            self._find_machine()
            transport._wait_state(host, self.machine, "started")
        bundle = repository_bundle(self.repository_root, head_commit, host=host.name)
        staged = "/var/tmp/check-bundle-" + hashlib.sha256(self.operation.operation_id.encode()).hexdigest()
        self._detached("setup", {"repository": self.repository_root, "bundle": staged,
                                 "head_commit": head_commit, "worktree": self.worktree,
                                 "output_root": str(self.output_root)}, SETUP_SECONDS, bundle=bundle)
        self.head = head_commit

    def close(self, *, completed: bool = False) -> None:
        """Retain pending work; destroy only after every requested result is durable."""
        if not completed:
            return
        result = self.operation.lookup("verification.operation.result")
        if result is None:
            saved = self.operation.lookup("verification.operation.machine")
            if saved is None:
                return
            result = self.operation.record("verification.operation.result", {
                "command_keys": sorted(self._commands), "machine_id": saved.payload["data"]["machine_id"]})
        elif result.payload["data"]["command_keys"] != sorted(self._commands):
            raise CheckCellError("check_cell.completed_command_set_changed")
        self._cleanup()

    def _cleanup(self) -> None:
        if self.operation.lookup("verification.operation.cleanup") is not None:
            return
        result = self.operation.lookup("verification.operation.result")
        saved = self.operation.lookup("verification.operation.machine")
        if result is None or saved is None:
            raise CheckCellError("check_cell.cleanup_without_retained_result")
        machine = saved.payload["data"]["machine_id"]
        if result.payload["data"].get("machine_id") != machine:
            raise CheckCellError("check_cell.result_machine_mismatch")
        self.operation.require_collection_authority()
        observed = self._machine_row(machine)
        if observed is not None:
            self._check_machine(observed)
            self.transport._call(self.host, "DELETE", f"/machines/{machine}?force=true",
                                 allowed=frozenset({404}), leg="supervisor_boot")
            if self._machine_row(machine) is not None:
                raise CheckCellError("check_cell.cleanup_unconfirmed")
        self.operation.record_cleanup({"machine_id": machine, "confirmed_absent": True})
        self.machine = None

    # -- one command -------------------------------------------------------

    def run(self, *, argv: list[str], cwd: Path, base_commit: str, head_commit: str,
            manifest_digest: str, manifest: dict[str, object], timeout_seconds: float = 600,
            network: bool = False, extra_read_roots: tuple[Path, ...] = (),
            destinations: list[str] | None = None, tracked_ref_names: tuple[str, ...] = (),
            forbidden_read_roots: tuple[Path, ...] = ()) -> verify_mod.VerificationObservation:
        if extra_read_roots or forbidden_read_roots:
            # Core paths outside the candidate do not exist on the cell.
            raise CheckCellError("check_cell.read_roots_unsupported")
        if str(Path(cwd).resolve()) != self.worktree:
            raise CheckCellError("check_cell.worktree_mismatch")
        terminal = self._detached("run", {
            "output_root": str(self.output_root), "argv": list(argv), "cwd": self.worktree,
            "base_commit": base_commit, "head_commit": head_commit,
            "manifest_digest": manifest_digest, "manifest": manifest,
            "timeout_seconds": float(timeout_seconds), "network": bool(network),
            "lifecycle": verify_mod._verification_lifecycle_policy(),
            "destinations": list(destinations) if destinations is not None else None,
            "tracked_ref_names": list(tracked_ref_names)},
            float(timeout_seconds) + RESULT_MARGIN_SECONDS)
        observed = _trusted_observation(terminal, output_root=self.output_root)
        observed["argv"] = tuple(observed["argv"])
        return verify_mod.VerificationObservation(**observed)

    def run_isolated(self, *, argv: list[str], cwd: Path, base_commit: str, head_commit: str,
                     manifest_digest: str, manifest: dict[str, object], timeout_seconds: float = 600,
                     network: bool = False, extra_read_roots: tuple[Path, ...] = (),
                     destinations: list[str] | None = None, tracked_ref_names: tuple[str, ...] = (),
                     forbidden_read_roots: tuple[Path, ...] = ()) -> verify_mod.VerificationObservation:
        """Opt into a private command boundary; unavailable isolation refuses launch."""
        if extra_read_roots or forbidden_read_roots:
            raise CheckCellError("check_cell.read_roots_unsupported")
        if str(Path(cwd).resolve()) != self.worktree:
            raise CheckCellError("check_cell.worktree_mismatch")
        terminal = self._detached("run-isolated", {
            "output_root": str(self.output_root), "argv": list(argv), "cwd": self.worktree,
            "base_commit": base_commit, "head_commit": head_commit,
            "manifest_digest": manifest_digest, "manifest": manifest,
            "timeout_seconds": float(timeout_seconds), "network": bool(network),
            "lifecycle": verify_mod._verification_lifecycle_policy(),
            "destinations": list(destinations) if destinations is not None else None,
            "tracked_ref_names": list(tracked_ref_names)},
            float(timeout_seconds) + RESULT_MARGIN_SECONDS)
        observed = _trusted_observation(terminal, output_root=self.output_root)
        observed["argv"] = tuple(observed["argv"])
        return verify_mod.VerificationObservation(**observed)

    def _retain_outputs(self, terminal: dict) -> None:
        observed = _trusted_observation(terminal, output_root=self.output_root)
        for stream in ("stdout", "stderr"):
            path = Path(observed[f"{stream}_path"])
            record = terminal["output"][stream]
            data = path.read_bytes() if path.is_file() else None
            if data is not None and len(data) == record["size"] and hashlib.sha256(data).hexdigest() == record["sha256"]:
                continue
            if self.machine is None:
                self._find_machine()
            data = self._read_file(str(path))
            if len(data) != record["size"] or hashlib.sha256(data).hexdigest() != record["sha256"]:
                raise CheckCellError(f"check_cell.output_digest_mismatch: {stream}")
            path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, temporary = tempfile.mkstemp(prefix=".verification-", dir=path.parent)
            try:
                with os.fdopen(descriptor, "wb") as target:
                    target.write(data)
                    target.flush()
                    os.fsync(target.fileno())
                os.replace(temporary, path)
                directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
                try:
                    os.fsync(directory)
                finally:
                    os.close(directory)
            finally:
                Path(temporary).unlink(missing_ok=True)

    def _read_status(self, command_id: str, seconds: float) -> dict:
        with self.transport.deadline(self.host, seconds + 10,
                                         "check_cell.observation_unavailable", "transfer"):
            waited = self.transport._exec(self.host, self.machine, [
                    *ROOT_PYTHON, "-m", "agentos.runner.fly_verify", "wait", command_id,
                    str(seconds)], timeout=seconds + 10)
        if waited["exit_code"]:
            raise CheckCellError(f"check_cell.wait_failed: {waited['stderr'][-200:]}")
        try:
            return json.loads(waited["stdout"])
        except ValueError as exc:
            raise CheckCellError("check_cell.wait_malformed") from exc

    def _poll(self, command_id: str) -> dict:
        while True:
            status = _ask_again(lambda: self._read_status(command_id, FETCH_WAIT_SECONDS),
                                 "status wait", read=True)
            if not (isinstance(status, dict) and status.get("running") is True):
                return status
            # Every observation is bounded. Expected duration never ends a command.

    def _detached(self, action: str, request: dict, seconds: float, *, bundle: bytes | None = None) -> dict:
        """Reobserve a stable command; only a new durable dispatch owner submits it."""
        self._declare(request["head_commit"])
        key = "setup" if action == "setup" else ("isolated:" if action == "run-isolated" else "run:") + hashlib.sha256(
            json.dumps(request, sort_keys=True).encode()).hexdigest()
        command_id = hashlib.sha256(self.operation.command_id(key).encode()).hexdigest()[:32]
        payload = {"protocol": CELL_PROTOCOL, "operation_id": self.operation.operation_id,
                   "image": self.image, "command_id": command_id, "action": action, **request}
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        digest = hashlib.sha256(encoded).hexdigest()
        self.operation.record("verification.command.intent", {
            "request": payload, "request_sha256": digest, "cell_command_id": command_id,
            "expected_duration_seconds": request.get("timeout_seconds", SETUP_SECONDS)}, command_key=key)
        if action in ("run", "run-isolated") and key not in self._commands:
            self._commands.append(key)
        saved = self.operation.lookup("verification.command.result", command_key=key)
        if saved is not None:
            status = saved.payload["data"]["terminal"]
        else:
            if action in ("run", "run-isolated") and (self.machine is None or self.head != request["head_commit"]):
                self._start(request["head_commit"])
            _, owned = self.operation.claim_dispatch(command_key=key)
            if owned:
                self.operation.require_execution_authority()
                with self.transport.deadline(self.host, seconds, "check_cell.transfer_unavailable", "transfer"):
                    if bundle is not None:
                        self.transport.push_bytes(self.host, self.machine, bundle,
                                                  path=request["bundle"], timeout=self.transport.remaining(120))
                    # Each try stages a new file and checks its digest; only the
                    # returned one is ever started.
                    staged = _ask_again(lambda: self.transport.push_bytes(
                        self.host, self.machine, encoded, timeout=self.transport.remaining(120)), "stage")
                    self._launch(action, staged, command_id)
            status = self._poll(command_id)
        terminal = _trusted_terminal(status, action=action, command_id=command_id, request_sha256=digest,
                                     operation_id=self.operation.operation_id, image=self.image, allow_failure=True)
        if terminal["collector"]["exit_code"] == 0 and action in ("run", "run-isolated"):
            self._retain_outputs(terminal)
        if saved is None:
            self.operation.record("verification.command.result", {"terminal": terminal}, command_key=key)
        return _trusted_terminal(terminal, action=action, command_id=command_id, request_sha256=digest,
                                 operation_id=self.operation.operation_id, image=self.image)

    def _launch(self, action: str, staged: str, command_id: str) -> None:
        """Start the command once, even when Fly loses the start's answer.

        The start program first claims the command's work directory with an
        exclusive mkdir, and exits 75 when it already exists. So a start sent
        again after a lost answer launches only if the lost one never claimed
        the command. Its 75 means the lost one did, and the status wait then
        observes that command; one that never launched reads as lost.
        """
        tries = []

        def start() -> None:
            tries.append(None)
            started = self.transport._exec(self.host, self.machine, [
                *ROOT_PYTHON, "-c", _START_PROGRAM, action, staged, command_id, CELL_PROTOCOL])
            if started["exit_code"] and not (started["exit_code"] == 75 and len(tries) > 1):
                code = _START_FAILURES.get(started["exit_code"], "check_cell.start_failed")
                raise CheckCellError(f"{code}: {started['stderr'][-200:]}")
        _ask_again(start, "start")

    def _read_file(self, path: str) -> bytes:
        from .fly_exec import _READ_PROGRAM
        data = bytearray()
        while len(data) < OUTPUT_MAX_BYTES:
            chunk = _ask_again(lambda: self.transport._checked(self.host, self.machine, [
                *ROOT_PYTHON, "-c", _READ_PROGRAM, path, str(len(data)),
                str(min(READ_CHUNK_BYTES, OUTPUT_MAX_BYTES - len(data)))]), "output read", read=True)["stdout"]
            piece = base64.b64decode(chunk)
            data.extend(piece)
            if len(piece) < READ_CHUNK_BYTES:
                break
        return bytes(data)


def _cell_deleted(observer, runner) -> bool:
    """The provider answers that this operation's recorded cell no longer exists."""
    saved = observer.lookup("verification.operation.machine")
    return saved is not None and runner._machine_row(saved.payload["data"]["machine_id"]) is None


def reconcile_verifications(service, *, transport=None, run_id=None) -> list[dict]:
    """Collect existing cell evidence before any pipeline-restart claim.

    This never creates a Machine, submits a command, advances workflow, or
    settles an overall pipeline claim. A completed operation permits cleanup
    of its exact disposable cell, including after original authority is revoked.
    A dispatched command whose cell is deleted can never report: once its
    Build has left the pipeline, the operation result records it as lost and
    the cleanup is confirmed, so a later resume verifies afresh instead of
    refusing for ever. ``run_id`` limits the pass to one Run.
    """
    from agentos.errors import ServiceError
    from agentos.storage.pipeline_choice_service import unresolved_verification_operations
    try:
        inventory = unresolved_verification_operations(service, run_id)
    except ServiceError as exc:
        return [{"action": "verification_observation_blocked", "reason": str(exc)[:300]}]
    return [_observe_operation(service, row, transport=transport) for row in inventory]


def _observe_operation(service, row, *, transport=None, interrupted=False) -> dict:
    """Collect one inventoried operation's evidence; settle it once its Build has left the pipeline.

    ``interrupted`` is ``sweep_orphan_cells``'s proof that the Run's
    VERIFYING advance stopped and the operation's cell is old and no longer
    listed; it settles the operation as a left Build would be.
    """
    from agentos.errors import ServiceError
    from agentos.storage.pipeline_choice_service import LOST_COMMANDS, VerificationObservation
    from .remote import RemoteError
    finding = {"run": row["run_id"], "operation_id": row["operation_id"]}
    try:
        observer = VerificationObservation(service, row["run_id"], row["operation_id"])
        observer.require_collection_authority()
        data = observer.intent.payload["data"]
        if data.get("protocol") != CELL_PROTOCOL:
            raise CheckCellError("check_cell.historical_protocol_unavailable")
        runner = FlyVerificationRunner(
            output_root=Path(data["output_root"]), worktree=data["worktree"],
            repository_root=data["repository_root"], state_root=service.state_root,
            app=data["app"], image=data["image"], operation=observer, transport=transport)
        if row["cleanup_only"]:
            runner._cleanup()
            finding["action"] = "verification_cleanup_confirmed"
        elif observer.lookup("verification.operation.dispatch") is None:
            finding["action"] = "verification_not_dispatched"
        else:
            if observer.lookup("verification.operation.machine") is None:
                runner._find_machine()
            commands, failed = [], False
            for intent in service.graph.produced_events(row["run_id"], kind="verification.command.intent"):
                if (intent.payload.get("operation_id") != row["operation_id"]
                        or intent.payload.get("binding") != observer.bound):
                    continue
                key = intent.payload["command_key"]
                if observer.lookup("verification.command.dispatch", command_key=key) is None:
                    continue
                command = intent.payload["data"]
                request = command["request"]
                expected_id = hashlib.sha256(observer.command_id(key).encode()).hexdigest()[:32]
                digest = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()
                if (command["cell_command_id"] != expected_id or command["request_sha256"] != digest
                        or request.get("operation_id") != row["operation_id"]
                        or request.get("image") != runner.image):
                    raise CheckCellError("check_cell.command_binding_mismatch")
                saved = observer.lookup("verification.command.result", command_key=key)
                if saved is not None:
                    status = saved.payload["data"]["terminal"]
                elif runner.machine is None and _cell_deleted(observer, runner):
                    commands.append({"command_key": key, "state": "lost"})
                    continue
                else:
                    if runner.machine is None:
                        runner._find_machine()
                    status = runner._read_status(expected_id, 0)
                if isinstance(status, dict) and status.get("running") is True:
                    started = status.get("started_at")
                    commands.append({"command_key": key, "state": "running", "overrun": (
                        isinstance(started, (int, float)) and time.time() - started
                        > command["expected_duration_seconds"])})
                    continue
                terminal = _trusted_terminal(status, action=request["action"], command_id=expected_id,
                    request_sha256=digest, operation_id=row["operation_id"], image=runner.image, allow_failure=True)
                if terminal["collector"]["exit_code"] == 0 and request["action"] in ("run", "run-isolated"):
                    runner._retain_outputs(terminal)
                if saved is None:
                    observer.record_result({"terminal": terminal}, command_key=key)
                failed = failed or terminal["collector"]["exit_code"] != 0
                commands.append({"command_key": key, "state": "collected"})
            finding.update(action="verification_observed", commands=commands)
            current = service._mission_row(observer.bound["mission"])
            inactive = interrupted or (not current or current.get("run_id") != row["run_id"]
                                       or current.get("state") not in {"VERIFYING", "REVIEWING"})
            lost = sorted(command["command_key"] for command in commands if command["state"] == "lost")
            if commands and all(command["state"] == "collected" for command in commands) and (failed or inactive):
                machine = observer.lookup("verification.operation.machine").payload["data"]["machine_id"]
                observer.record_result({"command_keys": sorted(command["command_key"] for command in commands
                                                              if command["command_key"] != "setup"),
                                        "machine_id": machine})
                runner._cleanup()
                finding["action"] = "verification_cleanup_confirmed"
            elif lost and inactive and all(command["state"] in {"collected", "lost"} for command in commands):
                machine = observer.lookup("verification.operation.machine").payload["data"]["machine_id"]
                observer.record_result({"command_keys": sorted(
                    command["command_key"] for command in commands
                    if command["state"] == "collected" and command["command_key"] != "setup"),
                    "machine_id": machine, LOST_COMMANDS: lost})
                runner._cleanup()
                finding["action"] = "verification_cell_lost"
    except (CheckCellError, RemoteError, ServiceError, OSError, ValueError, KeyError, TypeError) as exc:
        finding.update(action="verification_observation_blocked", reason=str(exc)[:300])
    return finding


def _event_seconds(node) -> float:
    from datetime import datetime
    return datetime.fromisoformat(str(node.created_at).replace("Z", "+00:00")).timestamp()


#: Evidence that the advance of a VERIFYING Mission's current Run stopped.
INTERRUPTION_EVIDENCE = ("recovery_card", "no_live_advance")


def _advance_interrupted(service, mission) -> str:
    """Why an old cell of a VERIFYING Mission's current Run may go, else why it stays.

    A live advance in this process, or a hand-off waiting for this worker's
    Driver, keeps the cell even beside an open recovery card: that card is
    stale. A registry that cannot answer for the Run's supervisor keeps it
    too. Otherwise the Run's open recovery card, which startup offers only
    for a pipeline it found interrupted, or the registry's answer that no
    supervisor is live for the Run shows the advance stopped.
    """
    from agentos.storage.failed_pipeline import pending_handoff
    from agentos.storage.pipeline_choice_service import _supervisor_state, open_recovery_card
    from agentos.storage.pipeline_restart import advance_live
    if advance_live(mission["run_id"]) or pending_handoff(service, mission["mission_id"]) is not None:
        return "advance_live"
    owner = _supervisor_state(service, mission["run_id"])
    if owner is None:
        return "ownership_unknown"
    if open_recovery_card(service, mission) is not None:
        return "recovery_card"
    return "verifying" if owner else "no_live_advance"


def _newest_event(service, run_id, operation_id) -> float | None:
    from agentos.storage.pipeline_choice_service import VERIFICATION_OPERATION_EVENTS
    return max((_event_seconds(node) for kind in sorted(VERIFICATION_OPERATION_EVENTS)
                for node in service.graph.produced_events(run_id, kind=kind)
                if node.payload.get("operation_id") == operation_id), default=None)


def _cell_metadata(row) -> dict:
    return ((row.get("config") or {}).get("metadata") or {}) if isinstance(row, dict) else {}


def sweep_orphan_cells(service, *, transport=None, now=None) -> dict:
    """Housekeeping: stop started check cells a dead verification left behind.

    A cell is kept while its operation is unknown to the graph, has a
    verification Event under ``ORPHAN_CELL_AGE_SECONDS`` old, or belongs to
    the current Run of a VERIFYING Mission whose advance may be live (see
    ``_advance_interrupted``). Every read happens before any stop, so a
    failed or malformed read stops nothing. Stopping relies on the cell's
    ``auto_destroy``; this never deletes a Machine.

    An old operation of an interrupted VERIFYING Run whose cell the census
    no longer lists is then settled by ``_settle_interrupted``, so the
    Build's resume can verify afresh instead of refusing for ever.
    """
    from .fly_exec import FlyExecTransport
    app = os.environ.get(APP_ENV, "").strip()
    if not app:
        return {"status": "disabled", "stopped": [], "kept": []}
    host = SimpleNamespace(name="fly-check-cell", fly=SimpleNamespace(app=app))
    try:
        transport = transport or FlyExecTransport(state_root=service.state_root)
        rows = transport._call(host, "GET", "/machines")
    except Exception as exc:
        return {"status": "blocked", "reason": f"check_cell.census_unavailable: {str(exc)[:200]}",
                "stopped": [], "kept": []}
    if not isinstance(rows, list):
        return {"status": "blocked", "reason": "check_cell.census_malformed", "stopped": [], "kept": []}
    cells = [row for row in rows if isinstance(row, dict) and row.get("state") == "started"
             and _cell_metadata(row).get("agentos_role") == "check-cell"]
    listed = {_cell_metadata(row).get("agentos_verification") for row in rows
              if _cell_metadata(row).get("agentos_role") == "check-cell" and row.get("state") != "destroyed"}
    clock = time.time() if now is None else now
    kept, orphans = [], []
    try:
        intents = {}
        if cells:
            for intent in service.graph.iter_events(kind="verification.operation.intent"):
                intents.setdefault(intent.payload.get("operation_id"), []).append(intent)
        for row in cells:
            machine = row["id"]
            if not isinstance(machine, str) or not machine:
                raise ValueError("check_cell.machine_id_malformed")
            operation_id = row["config"]["metadata"].get("agentos_verification")
            matches = intents.get(operation_id, []) if isinstance(operation_id, str) else []
            if len(matches) != 1:
                kept.append({"machine_id": machine, "operation_id": operation_id, "reason": "operation_unknown"})
                continue
            bound = matches[0].payload["binding"]
            run_id, mission_id = bound["run"], bound["mission"]
            if not isinstance(run_id, str) or not isinstance(mission_id, str):
                raise ValueError("check_cell.binding_malformed")
            newest = _newest_event(service, run_id, operation_id)
            if newest is None:
                kept.append({"machine_id": machine, "operation_id": operation_id, "reason": "operation_unknown"})
                continue
            age = int(clock - newest)
            finding = {"machine_id": machine, "operation_id": operation_id, "run": run_id, "age_seconds": age}
            if clock - newest < ORPHAN_CELL_AGE_SECONDS:
                kept.append({**finding, "reason": "recent_event"})
                continue
            mission = service._maybe_mission_row(mission_id)
            if mission is not None and not isinstance(mission, dict):
                raise ValueError("check_cell.mission_malformed")
            if mission and mission.get("state") == "VERIFYING" and mission.get("run_id") == run_id:
                reason = _advance_interrupted(service, {**mission, "mission_id": mission_id})
                if reason not in INTERRUPTION_EVIDENCE:
                    kept.append({**finding, "reason": reason})
                    continue
                finding["interrupted"] = reason
            orphans.append(finding)
    except Exception as exc:
        return {"status": "blocked", "reason": f"check_cell.graph_unavailable: {str(exc)[:200]}",
                "stopped": [], "kept": []}
    stopped = []
    for finding in orphans:
        try:
            transport._call(host, "POST", f"/machines/{finding['machine_id']}/stop", {}, leg="supervisor_boot")
        except Exception as exc:
            kept.append({**finding, "reason": f"stop_failed: {str(exc)[:200]}"})
            continue
        detail = {key: finding[key] for key in ("machine_id", "operation_id", "age_seconds", "interrupted")
                  if key in finding}
        try:
            service._event(finding["run"], "check_cell.orphan_stopped", detail)
        except Exception as exc:
            finding = {**finding, "event_error": str(exc)[:200]}
        stopped.append(finding)
    try:
        settled = _settle_interrupted(service, transport, listed, clock)
    except Exception as exc:
        settled = [{"action": "verification_observation_blocked",
                    "reason": f"check_cell.graph_unavailable: {str(exc)[:200]}"}]
    return {"status": "ok", "stopped": stopped, "kept": kept, "settled": settled}


def _settle_interrupted(service, transport, listed, clock) -> list[dict]:
    """Settle old unresolved operations of interrupted VERIFYING Runs whose cell is unlisted.

    Only ``_observe_operation`` settles one: it names a command lost only
    when the provider answers that the operation's recorded cell is gone,
    and confirms cleanup the same way. A listed cell, even stopping, or a
    failed or inconclusive observation records nothing, so a resume keeps
    refusing and nothing dispatches again. A settled operation leaves the
    inventory, so a later pass repeats nothing.
    """
    from agentos.storage.pipeline_choice_service import unresolved_verification_operations
    from agentos.storage.startup_reconcile import pending
    findings = []
    for mission in pending(service, pipelines_only=True):
        run_id = mission.get("run_id")
        if mission.get("state") != "VERIFYING" or not run_id:
            continue
        try:
            old = [row for row in unresolved_verification_operations(service, run_id)
                   if row["operation_id"] not in listed
                   and (newest := _newest_event(service, run_id, row["operation_id"])) is not None
                   and clock - newest >= ORPHAN_CELL_AGE_SECONDS]
            evidence = _advance_interrupted(service, mission) if old else None
        except Exception as exc:
            findings.append({"run": run_id, "action": "verification_observation_blocked", "reason": str(exc)[:300]})
            continue
        if evidence in INTERRUPTION_EVIDENCE:
            findings.extend({**_observe_operation(service, row, transport=transport, interrupted=True),
                             "interrupted": evidence} for row in old)
    return findings


def _trusted_terminal(status: object, *, action: str, command_id: str, request_sha256: str,
                      operation_id: str, image: str, allow_failure: bool = False) -> dict:
    """Accept a collector's terminal record only when it binds this exact request.

    A lost collector (parent gone without a record, reused PID, missing
    launch record) is infrastructure unavailable, never a verdict. A
    collector failure names the step; the candidate command's own exit is
    inside the record and is not an error here.
    """
    if not isinstance(status, dict):
        raise CheckCellError("check_cell.terminal_malformed")
    if status.get("lost") is True:
        raise CheckCellError(f"check_cell.collector_lost: {str(status.get('reason'))[:120]}")
    collector = status.get("collector")
    if (status.get("schema") != CELL_TERMINAL_SCHEMA or status.get("protocol") != CELL_PROTOCOL
            or status.get("command_id") != command_id or status.get("action") != action
            or status.get("operation_id") != operation_id or status.get("image") != image
            or status.get("request_sha256") != request_sha256
            or status.get("descendants_collected") is not True
            or not isinstance(status.get("parent"), dict)
            or not isinstance(collector, dict) or type(collector.get("exit_code")) is not int):
        raise CheckCellError("check_cell.terminal_malformed")
    if collector["exit_code"] != 0 and not allow_failure:
        raise CheckCellError(f"check_cell.{action}_failed: {str(collector.get('error'))[:300]}")
    return status


def _trusted_observation(terminal: dict, *, output_root: Path) -> dict:
    """The observation a run's terminal record carries, cross-checked against
    the facts the trusted parent recorded itself: the applied run user, the
    command's actual exit status, and the output files it will be read from."""
    _require_credential_probe(terminal.get("credential_probe"))
    observed, command, output = terminal.get("result"), terminal.get("command"), terminal.get("output")
    if not all(isinstance(item, dict) for item in (observed, command, output)):
        raise CheckCellError("check_cell.terminal_malformed")
    if terminal.get("run_user") != CELL_RUN_USER:
        containment = observed.get("containment")
        if (terminal.get("run_user") is None and isinstance(containment, dict)
                and containment.get("applied") is False):
            # The parent refused the command before launch, so no run user
            # applied: name its reason, not a privilege failure (2026-11-04).
            raise CheckCellError("check_cell.command_not_launched: "
                                 + str(observed.get("stderr_tail") or "")[-300:])
        raise CheckCellError("check_cell.run_user_unenforced")
    network = terminal.get("network_enforcement")
    parent = terminal["parent"]
    if terminal.get("action") == "run-isolated":
        from .check_cell_isolation import isolated_parent
        parent = isolated_parent(terminal)
    if (not isinstance(network, dict) or network.get("mechanism") != "nftables-uid"
            or network.get("scope") != "outbound-ip" or network.get("retired") is not True
            or network.get("generation") != [parent.get("pid"), parent.get("starttime")]
            or not isinstance(network.get("rules_sha256"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", network["rules_sha256"])):
        raise CheckCellError("check_cell.network_unenforced")
    if (type(command.get("exit_code")) is not int or type(command.get("timed_out")) is not bool
            or observed.get("exit_code") != command["exit_code"]
            or observed.get("timed_out") is not command["timed_out"]):
        raise CheckCellError("check_cell.terminal_inconsistent")
    for stream in ("stdout", "stderr"):
        record = output.get(stream)
        path = Path(str(observed.get(f"{stream}_path")))
        if (not path.is_absolute() or not path.resolve().is_relative_to(output_root)
                or not isinstance(record, dict) or record.get("path") != str(path)
                or not isinstance(record.get("sha256"), str) or type(record.get("size")) is not int):
            raise CheckCellError("check_cell.output_path_invalid")
    return dict(observed)


def validate_cell_receipt(receipt, *, cwd: Path, argv: list[str], base_commit: str, head_commit: str,
                          network: bool = False, timeout_seconds: float = 600) -> bool:
    """Accept a receipt a check cell produced: tamper-evidence and candidate binding.

    The cell ran the real ``VerificationRunner`` against this candidate at
    this host's own paths, but its executable, platform and profile
    identities are the cell's and cannot be re-derived here. This checks
    the receipt's structure and digest, the passed result, the binding to
    this candidate (paths, commits, manifest, network, budget), that the
    candidate is still clean, that the cell's boundary was enforced, and
    that the trusted parent launched the command as the unprivileged run
    user: a receipt from an unprivileged helper, or one claiming any other
    identity, is refused even with a recomputed binding digest.
    """
    try:
        binding = receipt["binding"]
        root = Path(cwd).resolve(strict=True)
        expected = {
            "cwd": root.as_posix(), "argv": list(argv), "base_commit": base_commit, "head_commit": head_commit,
            "clean_before": True, "clean_after": True, "timeout_seconds": float(timeout_seconds),
            "network": "explicitly-approved" if network else "denied",
            "manifest_digest": verify_mod._generated_manifest_digest(root, base_commit, head_commit)}
        boundary = {"provider": verify_mod.MACHINE_CELL_PROVIDER, "applied": True, "os_enforced": True,
                    "boundary": "machine", "candidate_unchanged": True, "git_metadata_unchanged": True,
                    "network": expected["network"], "run_user": dict(CELL_RUN_USER)}
        return (receipt["schema"] == verify_mod.VERIFICATION_RECEIPT_SCHEMA
                and set(receipt) == {"schema", "binding", "binding_digest", "result", "output"}
                and receipt["binding_digest"] == verify_mod._receipt_digest(binding)
                and receipt["result"]["passed"] is True and receipt["result"]["exit_code"] == 0
                and receipt["result"]["timed_out"] is False
                and verify_mod._receipt_binding_matches(binding, expected)
                and all(binding["containment"].get(key) == value for key, value in boundary.items())
                and verify_mod._worktree_clean(root))
    except (KeyError, TypeError, ValueError, OSError, AttributeError):
        return False


#: Root-side start program the core sends over exec (``python3 -I -c``), with
#: ``<action> <request> <command_id> <protocol>``. It refuses an installed
#: verifier of another protocol (exit 70), a second launch of the same
#: command (exit 75: the work directory is the atomic claim), an
#: unprivileged exec session (77) and a Machine without the cell marker (78).
#: Then it starts this module from the installed image as the trusted parent:
#: isolated Python, a sealed environment, HOME in the root-only work
#: directory. It hands nothing to the run user; the parent does that itself
#: at the candidate command's launch.
_START_PROGRAM = (
    "import importlib,os,re,subprocess,sys,time\n"
    "action,request,command_id,protocol=sys.argv[1:5]\n"
    "if action not in ('setup','run','run-isolated') or not re.fullmatch('[0-9a-f]{32}',command_id): sys.exit(64)\n"
    "if os.geteuid()!=0: sys.exit(77)\n"
    "if os.environ.get('AGENTOS_VERIFICATION_CONTAINMENT')!='machine-cell': sys.exit(78)\n"
    "module=importlib.import_module('agentos.runner.fly_verify')\n"
    "installed=getattr(module,'CELL_PROTOCOL',None)\n"
    "if installed!=protocol:\n"
    "    sys.stderr.write('installed verifier protocol %r, core expects %r\\n'%(installed,protocol)); sys.exit(70)\n"
    "if action=='run-isolated' and not callable(getattr(module,'run_isolated_cell',None)): sys.exit(70)\n"
    "os.umask(0o077)\n"
    "work=" + repr(WORK_ROOT) + "+command_id\n"
    "try:\n"
    "    os.mkdir(work,0o700)\n"
    "except FileExistsError:\n"
    "    sys.exit(75)\n"
    "env={'PATH':'/usr/local/bin:/usr/bin:/bin','HOME':work,'LC_ALL':'C','PYTHONDONTWRITEBYTECODE':'1',"
    "'AGENTOS_VERIFICATION_CONTAINMENT':'machine-cell'}\n"
    "entry=([sys.executable,'-I','-B','-c','from agentos.runner.fly_verify import run_isolated_cell; raise SystemExit(run_isolated_cell())'] "
    "if action=='run-isolated' else [sys.executable,'-I','-B','-m','agentos.runner.fly_verify'])\n"
    "parent=subprocess.Popen([*entry,action,request,command_id],"
    "stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=open(os.path.join(work,'stderr'),'wb'),"
    "env=env,start_new_session=True)\n"
    "deadline=time.monotonic()+15\n"
    "while True:\n"
    "    launch=module._read_record(module.Path(work)/module.LAUNCH_RECORD)\n"
    "    if launch is not None and launch.get('parent',{}).get('pid')==parent.pid: break\n"
    "    if parent.poll() is not None: sys.exit(79)\n"
    "    if time.monotonic()>=deadline: sys.exit(80)\n"
    "    time.sleep(0.05)\n"
)


# -- Machine side --------------------------------------------------------

_REQUEST_KEYS = {
    "setup": {"repository", "bundle", "head_commit", "worktree", "output_root"},
    "run": {"output_root", "argv", "cwd", "base_commit", "head_commit", "manifest_digest",
            "manifest", "timeout_seconds", "network", "destinations", "tracked_ref_names", "lifecycle"},
}


def _credential_probe_targets(*, state_root: Path | None = None,
                              proc_environ: Path = Path("/proc/1/environ")) -> tuple[dict, tuple]:
    from . import engine_credentials, fly_exec, linux_sandbox
    root = state_root if state_root is not None else (
        Path(linux_sandbox.WORKER_HOME) / ".local/state/agent-os-v1")
    filenames = [filename for _, filename in engine_credentials.ENGINE_SECRETS.values()]
    filenames.append(fly_exec.TOKEN_FILENAME)
    paths = {name: root / name for name in filenames}
    paths["/proc/1/environ"] = proc_environ
    return paths, (*engine_credentials.SECRET_NAMES, "FLY_API_TOKEN")


def _read_as_cell_run_user(paths) -> list[int]:
    """One dropped child opens paths without reading or returning their contents."""
    import subprocess
    program = (
        "import json,os,sys\n"
        "readable=[]\n"
        "for index,path in enumerate(sys.argv[1:]):\n"
        " try: descriptor=os.open(path,os.O_RDONLY|os.O_NONBLOCK)\n"
        " except OSError: continue\n"
        " os.close(descriptor)\n"
        " readable.append(index)\n"
        "print(json.dumps(readable))\n"
    )
    try:
        result = subprocess.run([sys.executable, "-I", "-B", "-c", program, *map(str, paths)],
            cwd="/", env={}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=10,
            preexec_fn=verify_mod._run_user_preexec(CELL_RUN_USER, verify_mod._verification_lifecycle_policy()))
        return json.loads(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise CheckCellError("check_cell.credential_probe_failed") from None


def _probe_credentials(*, work: Path, paths=None, environ=None, reader=None) -> None:
    """Refuse credentials accessible to the candidate; persist names only."""
    expected_paths, variables = _credential_probe_targets()
    paths = expected_paths if paths is None else paths
    environ = os.environ if environ is None else environ
    for name in variables:
        if name in environ:
            raise CheckCellError(f"check_cell.credential_readable:{name}")
    readable = (reader or _read_as_cell_run_user)(list(paths.values()))
    if (not isinstance(readable, list) or any(
            type(index) is not int or not 0 <= index < len(paths) for index in readable)):
        raise CheckCellError("check_cell.credential_probe_failed")
    names = list(paths)
    if readable:
        raise CheckCellError(f"check_cell.credential_readable:{names[readable[0]]}")
    checked = dict.fromkeys((*names, *variables), "unreadable")
    _write_record(work / CREDENTIAL_PROBE_RECORD, {"passed": True, "checked": checked})


def _require_credential_probe(probe) -> None:
    paths, variables = _credential_probe_targets()
    if (not isinstance(probe, dict) or probe.get("passed") is not True
            or not isinstance(probe.get("checked"), dict)
            or any(probe["checked"].get(name) != "unreadable" for name in (*paths, *variables))):
        raise CheckCellError("check_cell.credential_probe_missing")


def _trusted_request(payload: object, *, action: str, command_id: str) -> dict:
    """The request exactly as the core bound it to this command, or ValueError.

    The run user is never a request field: it is this module's constant.
    """
    def invalid(field: str) -> ValueError:
        return ValueError(f"check_cell.request_invalid: {field}")
    if not isinstance(payload, dict) or set(payload) != {"protocol", "operation_id", "image", "command_id", "action"} | _REQUEST_KEYS[action]:
        raise invalid("keys")
    if (payload["protocol"], payload["command_id"], payload["action"]) != (CELL_PROTOCOL, command_id, action):
        raise invalid("binding")
    if (not isinstance(payload["operation_id"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", payload["operation_id"])
            or not isinstance(payload["image"], str) or not re.fullmatch(r"\S+@sha256:[0-9a-f]{64}", payload["image"])):
        raise invalid("operation")
    paths = ("repository", "bundle", "worktree", "output_root") if action == "setup" else ("output_root", "cwd")
    for key in paths:
        if not isinstance(payload[key], str) or not payload[key].startswith("/"):
            raise invalid(key)
    for key in ("head_commit",) if action == "setup" else ("base_commit", "head_commit"):
        if not isinstance(payload[key], str) or not _COMMIT.fullmatch(payload[key]):
            raise invalid(key)
    if action == "run":
        argv, destinations, refs = payload["argv"], payload["destinations"], payload["tracked_ref_names"]
        if not isinstance(argv, list) or not argv or not all(isinstance(item, str) for item in argv):
            raise invalid("argv")
        if (not isinstance(payload["manifest"], dict) or not isinstance(payload["manifest_digest"], str)
                or type(payload["network"]) is not bool
                or type(payload["timeout_seconds"]) not in (int, float)):
            raise invalid("facts")
        if not all(isinstance(item, str) for item in refs) or not isinstance(refs, list):
            raise invalid("tracked_ref_names")
        if destinations is not None and (
                not isinstance(destinations, list) or not all(isinstance(item, str) for item in destinations)):
            raise invalid("destinations")
        _probe_credentials(work=Path(WORK_ROOT + command_id))
    return payload


def _process_identity(pid: int, proc_root: Path | None = None, *, require_alive=False) -> dict[str, object]:
    """Boot id plus the kernel's process start time: a PID alone can be reused."""
    root = proc_root if proc_root is not None else PROC_ROOT
    boot_id = (root / "sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
    stat = (root / str(int(pid)) / "stat").read_text(encoding="ascii")
    fields = stat[stat.rindex(")") + 2:].split()
    if require_alive and fields[0] in {"Z", "X", "x"}:
        raise OSError("collector process has exited")
    return {"pid": int(pid), "starttime": int(fields[19]), "boot_id": boot_id}


def _process_alive(identity: object, proc_root: Path | None = None) -> bool:
    try:
        wanted = {"pid": int(identity["pid"]), "starttime": int(identity["starttime"]),
                  "boot_id": str(identity["boot_id"])}
        return _process_identity(wanted["pid"], proc_root, require_alive=True) == wanted
    except (OSError, ValueError, IndexError, KeyError, TypeError):
        return False


def _read_record(path: Path) -> dict | None:
    try:
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    try:
        metadata = os.fstat(directory)
        if metadata.st_uid != 0 or not stat.S_ISDIR(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o700:
            raise PermissionError("collector control directory is not root-only")
        try:
            descriptor = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "r", encoding="utf-8") as handle:
            metadata = os.fstat(handle.fileno())
            if metadata.st_uid != 0 or not stat.S_ISREG(metadata.st_mode) or stat.S_IMODE(metadata.st_mode) != 0o600:
                raise PermissionError("collector record is not a root-only regular file")
            payload = json.load(handle)
    finally:
        os.close(directory)
    if not isinstance(payload, dict):
        raise ValueError("record is not an object")
    return payload


def _write_record(path: Path, payload: dict) -> None:
    """Write one root-only record atomically; an existing record is never replaced."""
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, path)
    finally:
        os.unlink(temporary)


def _credential_probed_terminal(work: Path) -> dict | None:
    terminal = _read_record(work / TERMINAL_RECORD)
    if terminal is not None:
        probe = _read_record(work / CREDENTIAL_PROBE_RECORD)
        if probe is not None:
            terminal["credential_probe"] = probe
    return terminal


def collector_state(command_id: str, limit: float, proc_root: Path | None = None) -> dict:
    """Wait up to ``limit`` seconds for a command's terminal record.

    Returns the record; ``{"running": True}`` while the recorded trusted
    parent is alive; or ``{"lost": True, "reason": ...}`` when the parent is
    gone, replaced (same PID, another start time or boot), or never
    recorded. Absence of a record alone never means running.
    """
    def lost(reason: str, **facts) -> dict:
        return {"running": False, "lost": True, "reason": reason, **facts}
    if not _COMMAND_ID.fullmatch(command_id):
        return lost("command_id_invalid")
    work = Path(WORK_ROOT + command_id)
    deadline = time.monotonic() + max(0.0, float(limit))
    while True:
        try:
            terminal = _credential_probed_terminal(work)
            if terminal is not None:
                return terminal
            launch = _read_record(work / LAUNCH_RECORD)
        except OSError:
            return lost("record_untrusted")
        except ValueError:
            return lost("record_malformed")
        if launch is None:
            return lost("launch_record_missing")
        parent = launch.get("parent")
        if not _process_alive(parent, proc_root):
            # The parent may have ended right after writing its record.
            try:
                terminal = _credential_probed_terminal(work)
            except OSError:
                return lost("record_untrusted")
            except ValueError:
                return lost("record_malformed")
            return terminal if terminal is not None else lost("collector_parent_gone", parent=parent)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return {"running": True, "parent": parent, "started_at": launch.get("started_at")}
        time.sleep(min(0.5, remaining))


def _setup(request: dict) -> tuple[dict, dict]:
    import subprocess

    if sys.platform == "linux" and any(Path(request[key]).is_relative_to("/data")
            for key in ("repository", "worktree", "output_root")):
        if not stat.S_ISDIR(Path('/data').lstat().st_mode):
            raise ValueError('check_cell.data_directory_invalid')
        os.chown('/data', 0, 0)
        os.chmod('/data', 0o755)

    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
                       check=True, capture_output=True, timeout=SETUP_SECONDS)
    repository, worktree = request["repository"], request["worktree"]
    os.makedirs(repository, exist_ok=True)
    git("init", "-q", repository)
    git("-C", repository, "fetch", "-q", "--no-tags", request["bundle"], "+refs/*:refs/agentos/core/*")
    os.unlink(request["bundle"])
    os.makedirs(os.path.dirname(worktree), exist_ok=True)
    git("-C", repository, "worktree", "add", "-q", "--detach", worktree, request["head_commit"])
    os.makedirs(request["output_root"], exist_ok=True)
    return {"worktree": worktree}, {}


def _output_record(path: Path) -> dict[str, object]:
    data = path.read_bytes()
    return {"path": str(path), "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}


def _run(request: dict) -> tuple[dict, dict]:
    if request["lifecycle"] != verify_mod._verification_lifecycle_policy():
        raise CheckCellError("check_cell.lifecycle_policy_unavailable")
    cwd = Path(request["cwd"])
    from .linux_sandbox import EgressIdentity, verification_network
    parent = _process_identity(os.getpid())
    runner = verify_mod.VerificationRunner(output_root=Path(request["output_root"]),
                                           run_user=dict(CELL_RUN_USER))
    with verification_network(EgressIdentity(CELL_RUN_UID, CELL_RUN_UID),
            network=request["network"], destinations=request["destinations"],
            generation=(parent["pid"], parent["starttime"])) as rules:
        try:
            observation = runner.run(
                argv=list(request["argv"]), cwd=cwd,
                base_commit=request["base_commit"], head_commit=request["head_commit"],
                manifest_digest=request["manifest_digest"], manifest=request["manifest"],
                timeout_seconds=float(request["timeout_seconds"]), network=bool(request["network"]),
                destinations=request["destinations"],
                tracked_ref_names=tuple(request["tracked_ref_names"]))
        finally:
            _wait_cell_descendants()
    facts = {
        "run_user": observation.containment.get("run_user"),
        "network_enforcement": {"mechanism": "nftables-uid", "scope": "outbound-ip",
            "generation": [parent["pid"], parent["starttime"]],
            "rules_sha256": hashlib.sha256(rules.encode()).hexdigest(), "retired": True},
        "command": {"exit_code": observation.exit_code, "timed_out": observation.timed_out,
                    "duration_ms": observation.duration_ms,
                    "expected_duration_seconds": float(request["timeout_seconds"]),
                    "duration_policy": "observed-never-killed",
                    "lifecycle": observation.containment.get("lifecycle")},
        "output": {"stdout": _output_record(Path(observation.stdout_path)),
                   "stderr": _output_record(Path(observation.stderr_path))},
    }
    return observation.to_dict(), facts


def run_isolated_cell(argv=None) -> int:
    """Trusted opt-in collector, separate from the serial CLI."""
    from .check_cell_isolation import collect
    return collect(argv)


def main(argv=None) -> int:
    """Trusted parent: ``<setup|run> <request> <command_id>``, or ``wait <command_id> <seconds>``."""
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) == 3 and args[0] == "wait":
        print(json.dumps(collector_state(args[1], float(args[2]))))
        return 0
    if len(args) != 3 or args[0] not in _REQUEST_KEYS or not _COMMAND_ID.fullmatch(args[2]):
        return 64
    action, request_path, command_id = args
    work = Path(WORK_ROOT + command_id)
    os.umask(0o022)  # the rebuilt repository is readable by the run user
    request_bytes = Path(request_path).read_bytes()
    os.unlink(request_path)
    try:
        payload = json.loads(request_bytes)
    except ValueError:
        payload = None
    record = {"protocol": CELL_PROTOCOL, "command_id": command_id, "action": action,
              "operation_id": payload.get("operation_id") if isinstance(payload, dict) else None,
              "image": payload.get("image") if isinstance(payload, dict) else None,
              "request_sha256": hashlib.sha256(request_bytes).hexdigest(),
              "parent": _process_identity(os.getpid()), "started_at": time.time()}
    _write_record(work / LAUNCH_RECORD, {"schema": CELL_LAUNCH_SCHEMA, **record})
    terminal: dict = {"schema": CELL_TERMINAL_SCHEMA, **record, "run_user": None,
                      "command": None, "result": None, "output": None}
    try:
        request = _trusted_request(payload, action=action, command_id=command_id)
        _enable_cell_descendant_reaping()
        result, facts = {"setup": _setup, "run": _run}[action](request)
        terminal.update(facts, result=result, collector={"exit_code": 0, "error": None})
    except Exception as exc:
        terminal["collector"] = {"exit_code": 1, "error": f"{type(exc).__name__}: {exc}"[:400]}
    _wait_cell_descendants()
    terminal["descendants_collected"] = True
    terminal["ended_at"] = time.time()
    _write_record(work / TERMINAL_RECORD, terminal)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
