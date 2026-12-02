"""The core release rebuilds and repins its Fly worker image (flag, off by default).

A release rebuilds only the core image, yet some programs the core sends a
Fly worker run under that worker image's own ``agentos``
(``agentos/runner/worker_contract.py``). With
``deploy.core_release_worker_images`` off, a candidate the pinned images
cannot serve parks with ``worker image refused``. On, the release builds the
worker image from the candidate before it builds the core image, and moves
the idle hosts to it (fail-less plan 2026-10-30, step D3):

1. Rebuild only when the guard has findings or code a worker executes, as
   ``worker_contract.drift`` derives it, changed since a pinned image's
   commit. A core-only change rebuilds nothing.
2. Reverse check first: the deployed core's worker programs must find every
   name in the candidate, so the deployed core, and a rollback to it, keeps
   working with the new workers.
3. Build ``fly.exec.toml`` from the candidate snapshot, tagged
   ``worker-<commit>``. Smoke it in the gate app; a manifest the registry
   does not serve within ``REGISTRY_WAIT_SECONDS`` is pushed once more.
4. Repin each idle host, canary first, holding its ``HostLease``: the
   stopped Machine's image only, then ``hosts.json`` by compare-and-swap and
   an atomic replace. The canary starts and must pass the launch
   containment probe and the engine canary; a failure restores it and stops
   the repin.

A worker failure never parks the core by itself: with findings the
candidate defers, and after ``BUILD_PARK_AFTER`` failures it parks with the
guard's refusal, exactly as with the flag off. Worker drift alone records
failures without holding the release. Check-cell verifier drift requires a
built and smoked candidate image, independently of host pins; an unavailable
update defers as ``check_image_update_failed``. Busy hosts keep their pins.
Only the guard's ``worker_findings``, such as a name the workers lack, create
a host hold, bounded by ``HOLD_MAX_SECONDS``.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import policy as policy_mod
from .deploy import DeployError

POLICY_KEY = "deploy.core_release_worker_images"
#: The core's check-cell image pin (runner/fly_verify.py). A check cell runs
#: the worker image under ``sleep infinity``, never its entrypoint.
CHECK_IMAGE_ENV = "AGENTOS_FLY_CHECK_IMAGE"
#: Attestation records: the built image per candidate, failures, the hold and
#: the pins each repin replaced.
BUILD_KEY = "worker_build"
FAILURES_KEY = "worker_image_failures"
HOLD_KEY = "worker_hold"
PINS_KEY = "worker_pins"
BUILD_PARK_AFTER = 3
REGISTRY_WAIT_SECONDS = 300.0
HOLD_MAX_SECONDS = 2 * 3600
UPDATE_WAIT_SECONDS = 120.0
UPDATE_POLL_SECONDS = 5.0
WORKER_CONFIG = "fly.exec.toml"
_PINS_KEPT = 10
_REPOSITORY = re.compile(r"^(registry\.fly\.io/([a-z0-9-]+)):worker-[0-9a-f]{7,40}@sha256:[0-9a-f]{64}$")
_PUSHED = r"registry\.fly\.io/{app}:worker-{label}@(sha256:[0-9a-f]{{64}})"


class WorkerImageFailed(Exception):
    """A worker build, smoke, reverse check or canary that refused the image."""


def enabled(state_root) -> bool:
    """The key from the driver's own state root, never ambient."""
    return policy_mod.PolicyStore(policy_mod.policy_path(state_root)).get_bool(POLICY_KEY)


def _check_drift(releaser, candidate):
    from .runner.worker_contract import check_image_findings
    return check_image_findings(candidate, os.environ.get(CHECK_IMAGE_ENV, "").strip(),
                                releaser._source_at)


def check_cell_env(releaser, candidate) -> dict:
    """Select the candidate's built and smoked image only for verifier drift.
    The watcher applies it with the core image and restores both on rollback.
    A required update must never silently fall back to the stale pin."""
    if not enabled(releaser.config.state_root) or not _check_drift(releaser, candidate):
        return {}
    record = releaser._attestation().get(BUILD_KEY) or {}
    image = record.get("image", "")
    if record.get("commit") != candidate or not _REPOSITORY.fullmatch(image):
        raise WorkerImageFailed("required check image has no successful candidate build and smoke")
    return {CHECK_IMAGE_ENV: image}


def check_image_deferral(candidate, error):
    return {"status": "deferred", "reason": "check_image_update_failed", "commit": candidate,
            "detail": str(error)[:600], "retry": "next_tick"}


def smoke_spec():
    from .core_release import SmokeSpec
    from .runner.worker_contract import CHECK_CELL_MODULES, WORKER_PROGRAM_MODULES
    # The check cell moves to this image too, so its verifier must import.
    modules = ", ".join(path[:-3].replace("/", ".")
                        for path in (*WORKER_PROGRAM_MODULES, *CHECK_CELL_MODULES))
    # The worker entrypoint refuses to start without an engine; no secret
    # exists in the gate app, so none moves.
    return SmokeSpec(cmd=("python3", "-I", "-c", f"import {modules}"), imports=modules,
                     label="worker", code="worker_image", env=(("AGENTOS_EXEC_ENGINE", "claude"),),
                     resolve_seconds=REGISTRY_WAIT_SECONDS)


def refresh(releaser, stage, hosts, findings, *, candidate, deployed, token):
    """None when the release may go on; a deferral to wait. Raises
    ``DeployError`` when the candidate must park."""
    from .runner.worker_contract import drift, reverse_findings
    drifted = drift(stage, hosts, releaser._source_at)
    check_drifted = _check_drift(releaser, candidate)
    if not findings + drifted + check_drifted:
        _forget(releaser, BUILD_KEY, FAILURES_KEY, HOLD_KEY)
        return None
    image = None
    try:
        reverse = reverse_findings(stage, deployed, releaser._source_at)
        if reverse:
            raise WorkerImageFailed("reverse check: " + "; ".join(reverse))
        image = _built(releaser, stage, candidate, hosts, token)
        moved = repin(releaser, hosts, image, token, candidate=candidate)
    except Exception as exc:
        # Host drift is optional; a required check image must build and smoke.
        if findings and not isinstance(exc, WorkerImageFailed):
            raise
        waiting = _failed(releaser, candidate, findings, exc, drifted)
        if check_drifted and image is None and not findings:
            return check_image_deferral(candidate, exc)
        return waiting
    from .runner.remote import load_hosts
    from .runner.worker_contract import worker_findings
    left = worker_findings(stage, load_hosts(releaser.config.state_root), releaser._source_at)
    if not left:
        _forget(releaser, FAILURES_KEY, HOLD_KEY)
        return None
    if not findings:
        # A repin for drift alone never creates a hold.
        return _failed(releaser, candidate, findings, WorkerImageFailed("after the repin: " + "; ".join(left)),
                       drifted)
    return _hold(releaser, candidate, left, moved)


def _built(releaser, stage, candidate, hosts, token) -> str:
    """The candidate's worker image: built once, then reused while hosts wait."""
    data = releaser._attestation()
    record = data.get(BUILD_KEY)
    if isinstance(record, dict) and record.get("commit") == candidate:
        return str(record["image"])
    repository, app = _repository(hosts)
    from .core_release import ImageUnresolvable
    image = _build(releaser, stage, candidate, repository, app, token)
    try:
        digest, _ = releaser._smoke_image(token, candidate, image, image.rsplit("@", 1)[1], smoke_spec())
    except ImageUnresolvable:
        # The registry served a re-push after 140 s on 2026-10-30.
        image = _build(releaser, stage, candidate, repository, app, token)
        try:
            digest, _ = releaser._smoke_image(token, candidate, image, image.rsplit("@", 1)[1], smoke_spec())
        except DeployError as exc:
            raise WorkerImageFailed(str(exc)) from None
    except DeployError as exc:
        raise WorkerImageFailed(str(exc)) from None
    image = image.rsplit("@", 1)[0] + "@" + digest
    data = releaser._attestation()
    data[BUILD_KEY] = {"commit": candidate, "image": image, "built_at": time.time()}
    releaser._write_attestation(data)
    return image


def _repository(hosts) -> tuple[str, str]:
    """The one registry repository and app every pinned worker image uses."""
    from .runner.worker_contract import pinned_images
    found = {match.group(1, 2) for match in map(_REPOSITORY.match, pinned_images(hosts)) if match}
    if len(found) != 1:
        raise WorkerImageFailed(f"pinned worker images name {len(found)} repositories, not one")
    return found.pop()


def _build(releaser, stage, candidate, repository, app, token) -> str:
    from .core_release import _output_tail
    label = candidate[:12]
    argv = ["flyctl", "deploy", "--app", app, "--config", WORKER_CONFIG, "--build-only",
            "--push", "--remote-only", "--yes", "--image-label", f"worker-{label}"]
    try:
        built = releaser._run(argv, cwd=str(stage), text=True, capture_output=True,
                              check=False, env=releaser._flyctl_env(token))
    except OSError as exc:
        raise WorkerImageFailed(f"worker image build could not run: {type(exc).__name__}") from None
    if built.returncode != 0:
        raise WorkerImageFailed(f"worker image build exited {built.returncode}: "
                                + _output_tail(built, token))
    match = re.search(_PUSHED.format(app=re.escape(app), label=label),
                      (built.stdout or "") + (built.stderr or ""))
    if match is None:
        raise WorkerImageFailed("worker image digest is unavailable")
    return f"{repository}:worker-{label}@{match.group(1)}"


def repin(releaser, hosts, image, token, *, candidate) -> list[dict]:
    """Move each idle Fly host to ``image``, canary first; the hosts moved."""
    from .runner.host_lease import HostLease
    targets = [host for host in hosts if host.kind == "fly" and host.fly is not None
               and host.fly.machine and host.fly.image != image]
    proved = any(host.kind == "fly" and host.fly is not None and host.fly.image == image
                 for host in hosts)
    moved = []
    for host in targets:
        lease = HostLease(releaser.config.state_root, host.name)
        if not lease.acquire(0.0):
            continue  # a run or turn holds it; it keeps its pin
        try:
            if _move(releaser, host, image, token, canary=not proved):
                moved.append({"host": host.name, "previous": host.fly.image, "image": image})
                proved = True
        finally:
            lease.release()
    if moved:
        _record_pins(releaser, candidate, moved)
    return moved


def _move(releaser, host, image, token, *, canary) -> bool:
    """Repin one leased host; False when its Machine is not stopped."""
    api = releaser._machines_api(host.fly.app, token)
    try:
        row = api.call("GET", f"/machines/{host.fly.machine}")
    except RuntimeError as exc:
        raise WorkerImageFailed(f"{host.name}: {exc}") from None
    if not isinstance(row, dict) or row.get("state") != "stopped":
        return False
    previous = host.fly.image
    pinned = _set_image(releaser, api, host, row, image)
    _write_pin(releaser.config.state_root, host.name, previous, pinned)
    if not canary:
        return True
    try:
        _prove(releaser, host.name, token)
    except Exception as exc:
        restored = _set_image(releaser, api, host, row, previous)
        _write_pin(releaser.config.state_root, host.name, pinned, restored)
        raise WorkerImageFailed(f"canary {host.name} refused {image}: {exc}") from None
    return True


def _set_image(releaser, api, host, row, image) -> str:
    """Point the stopped Machine at ``image`` and return the pin it reports."""
    from .runner.fly_exec import machine_image
    config = dict(row.get("config") or {})
    try:
        api.call("POST", f"/machines/{host.fly.machine}",
                 {"config": {**config, "image": image}, "skip_launch": True})
    except RuntimeError as exc:
        raise WorkerImageFailed(f"{host.name}: update refused: {exc}") from None
    digest = image.rsplit("@", 1)[1]
    deadline = releaser._monotonic() + UPDATE_WAIT_SECONDS
    while True:
        try:
            observed = api.call("GET", f"/machines/{host.fly.machine}")
        except RuntimeError:
            observed = None
        pinned = machine_image(observed) if isinstance(observed, dict) else ""
        if pinned.endswith("@" + digest) and observed.get("state") == "stopped":
            return pinned
        if releaser._monotonic() >= deadline:
            raise WorkerImageFailed(f"{host.name}: the Machine did not report {digest} stopped")
        releaser._sleep(UPDATE_POLL_SECONDS)


def _write_pin(state_root, name, expected, image) -> None:
    """Replace one host's pin in hosts.json, only if it still reads ``expected``."""
    from .runner.remote import RemoteHost
    path = Path(state_root) / "hosts.json"
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw["hosts"] if isinstance(raw, dict) else raw
    entry = next((item for item in entries if item.get("name") == name), None)
    if entry is None or (entry.get("fly") or {}).get("image") != expected:
        raise WorkerImageFailed(f"{name}: hosts.json changed while the repin ran")
    entry["fly"]["image"] = image
    RemoteHost.from_dict(entry)
    temporary = path.with_name(f".hosts.json.{os.getpid()}.tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, path.stat().st_mode & 0o777)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(raw, indent=2) + "\n")
    os.replace(temporary, path)


def _prove(releaser, name, token) -> None:
    """Start the repinned canary, prove its cell and engine, then stop it."""
    from .runner import linux_sandbox
    from .runner.fly_exec import FlyExecTransport, version_canary
    from .runner.remote import load_hosts
    host = next(item for item in load_hosts(releaser.config.state_root) if item.name == name)
    transport = FlyExecTransport(state_root=releaser.config.state_root, token=token,
                                 http=releaser._http)
    machine_id = transport.ensure_started(host, create=False, repository_required=False)
    try:
        profile = json.dumps({"user": linux_sandbox.WORKER_USER})
        result = transport.run(host, ["python3", "-I", "-B", "-c", linux_sandbox._CONTAINMENT_PROBE,
                                      profile], timeout=45, leg="containment_establishment")
        try:
            facts = json.loads(result["stdout"])
        except ValueError:
            facts = None
        detail = linux_sandbox._unproven_fact(facts, hashlib.sha256(profile.encode()).hexdigest())
        if detail is not None:
            raise WorkerImageFailed(detail)
        version_canary(transport, host, machine_id)
    finally:
        transport.stop(host)


def _record_pins(releaser, candidate, moved) -> None:
    data = releaser._attestation()
    history = data.get(PINS_KEY) if isinstance(data.get(PINS_KEY), list) else []
    data[PINS_KEY] = (history + [{"commit": candidate, "at": time.time(), "moved": moved}])[-_PINS_KEPT:]
    releaser._write_attestation(data)


def _failed(releaser, candidate, findings, error, drifted=()):
    data = releaser._attestation()
    prior = data.get(FAILURES_KEY)
    count = 1 + (int(prior.get("count") or 0)
                 if isinstance(prior, dict) and prior.get("commit") == candidate else 0)
    if not findings:
        # Drift only: the pinned images still serve this core, so the failure
        # is recorded as a finding and the release goes on.
        detail = str(error) if isinstance(error, WorkerImageFailed) else f"{type(error).__name__}: {error}"
        data[FAILURES_KEY] = {"commit": candidate, "count": count, "detail": detail[:600],
                              "drift": [item[:300] for item in drifted[:5]], "failed_at": time.time()}
        releaser._write_attestation(data)
        return None
    if count >= BUILD_PARK_AFTER:
        data.pop(FAILURES_KEY, None)
        data.pop(HOLD_KEY, None)
        releaser._write_attestation(data)
        raise DeployError("worker image refused: " + "; ".join(findings)[:600]
                          + f"; the automatic rebuild failed {count} times: {str(error)[:300]}")
    data[FAILURES_KEY] = {"commit": candidate, "count": count, "detail": str(error)[:600],
                          "failed_at": time.time()}
    data[HOLD_KEY] = _hold_record(data.get(HOLD_KEY), candidate, "worker_image_failed")
    releaser._write_attestation(data)
    return {"status": "deferred", "reason": "worker_image_failed", "commit": candidate,
            "detail": str(error)[:600], "failures": count, "park_after": BUILD_PARK_AFTER,
            "retry": "next_tick"}


def _hold(releaser, candidate, left, moved):
    """Wait for busy hosts, bounded; then park with the guard's refusal."""
    data = releaser._attestation()
    hold = _hold_record(data.get(HOLD_KEY), candidate, "worker_hosts_busy")
    held = time.time() - float(hold["since"])
    if held >= HOLD_MAX_SECONDS:
        data.pop(HOLD_KEY, None)
        releaser._write_attestation(data)
        raise DeployError("worker image refused: " + "; ".join(left)[:600]
                          + f"; busy hosts kept the old image for {int(held)} s")
    data[HOLD_KEY] = hold
    releaser._write_attestation(data)
    return {"status": "deferred", "reason": "worker_hosts_busy", "commit": candidate,
            "pending": left[:5], "moved": [item["host"] for item in moved],
            "held_seconds": int(held), "hold_max_seconds": HOLD_MAX_SECONDS, "retry": "next_tick"}


def _hold_record(prior, candidate, reason) -> dict:
    kept = isinstance(prior, dict) and prior.get("commit") == candidate
    return {"commit": candidate, "reason": reason,
            "since": float(prior["since"]) if kept else time.time()}


def _forget(releaser, *keys) -> None:
    data = releaser._attestation()
    if any(key in data for key in keys):
        for key in keys:
            data.pop(key, None)
        releaser._write_attestation(data)
