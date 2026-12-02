"""Launch-specific capability inspection and admission receipts.

This module never trusts a placement label as proof. It inspects the prepared
process wrapper and its immutable-at-admission artifacts, then records which
controls were actually present before the executor process starts.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
import hashlib
from pathlib import Path

from .capability_manifest import (
    CAPABILITY_DIMENSIONS, compile_capability_manifest, evaluate_launch,
)
from .errors import ServiceError
from .ids import canonical_json, utc_now
from .mission import mission_authority_envelope, mission_digest
from .runner import egress as egress_mod
from .runner import credentials as credentials_mod
from .runner import resources as resources_mod
from .runner.sandbox import SANDBOX_EXEC
from .workflow_profiles import HIGH_ASSURANCE


EXECUTION_ADMISSION_SCHEMA = "agentos.execution-admission.v1"
_REQUIRED_HIGH_ASSURANCE = ("writable_data", "network_destinations")


def _digest(value: object) -> str:
    encoded = value if isinstance(value, str) else canonical_json(value)
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def runtime_resource_request(
    workflow_profile: Mapping[str, object], limits: Mapping[str, object],
) -> dict[str, object] | None:
    configured = workflow_profile.get("hard_runtime_limits")
    if not isinstance(configured, Mapping) or not configured:
        return None
    try:
        return resources_mod.requested_limits(
            configured, timeout_seconds=float(
                limits.get("timeout_seconds", 3600)))
    except (TypeError, ValueError, resources_mod.ResourceLimitError) as exc:
        raise ServiceError(
            "run.high_assurance_resources_unavailable",
            str(getattr(exc, "code", type(exc).__name__))) from exc


def _observation(
    enforcement_class: str, mechanism: str | None, rationale: str,
) -> dict[str, object]:
    return {
        "enforcement_class": enforcement_class,
        "enforcing_mechanism": mechanism,
        "rationale": rationale,
    }


def _control(
    key: str, label: str, *, required: bool, passed: bool,
    mechanism: str | None, reason: str,
) -> dict[str, object]:
    return {
        "key": key,
        "label": label,
        "required": required,
        "status": "passed" if passed else "failed" if required else "unavailable",
        "mechanism": mechanism if passed else None,
        "reason": reason,
    }


def _regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _inspect_profile(
    run_dir: Path, worktree: Path, argv: Sequence[str],
) -> tuple[str, bool]:
    profile_path = run_dir / "sandbox.sbpl"
    wrapper_ok = (
        len(argv) >= 4
        and argv[0] == SANDBOX_EXEC
        and argv[1] == "-f"
        and Path(argv[2]).resolve() == profile_path.resolve()
        and _regular_file(profile_path)
    )
    profile = profile_path.read_text(encoding="utf-8") if wrapper_ok else ""
    write_ok = (
        wrapper_ok
        and "(deny file-write*)" in profile
        and worktree.resolve().as_posix() in profile
        and run_dir.resolve().as_posix() in profile
    )
    return profile, bool(write_ok)


def _inspect_egress(
    *, run_dir: Path, engine: str, engine_hosts: Sequence[str],
    policy: egress_mod.EgressPolicy | None, profile: str, write_ok: bool,
) -> tuple[dict[str, object] | None, tuple[str, ...], str | None, bool]:
    manifest_path = run_dir / egress_mod.MANIFEST_NAME
    try:
        manifest = egress_mod.read_manifest(run_dir)
        error = None
    except egress_mod.EgressError as exc:
        manifest, error = None, exc.code
    expected = (
        egress_mod.allowlist(engine_hosts, policy)
        if policy is not None and policy.mode == "scoped" else ())
    manifest_ok = _egress_manifest_matches(
        manifest, path=manifest_path, engine=engine, expected=expected)
    profile_ok = _profile_has_egress_boundary(
        profile, run_dir=run_dir, manifest_path=manifest_path)
    return manifest, expected, error, bool(write_ok and manifest_ok and profile_ok)


def _egress_manifest_matches(
    manifest: Mapping[str, object] | None, *, path: Path, engine: str,
    expected: tuple[str, ...],
) -> bool:
    return bool(
        manifest is not None
        and _regular_file(path)
        and manifest.get("mode") == "scoped"
        and manifest.get("engine") == engine
        and tuple(manifest.get("allowlist") or ()) == expected
    )


def _profile_has_egress_boundary(
    profile: str, *, run_dir: Path, manifest_path: Path,
) -> bool:
    return bool(
        "(deny network*)" in profile
        and '(allow network-outbound (remote ip "localhost:*"))' in profile
        and manifest_path.resolve().as_posix() in profile
        and (run_dir / egress_mod.LOG_NAME).resolve().as_posix() in profile
    )


def _launch_controls(
    *, high: bool, write_ok: bool, egress_ok: bool,
    egress_error: str | None, resources_required: bool, resources_ok: bool,
    resource_error: str | None,
    credential_manifest: Mapping[str, object],
    credential_error: str | None,
) -> list[dict[str, object]]:
    return [
        _control(
            "write_containment", "Write containment", required=high,
            passed=write_ok, mechanism="macOS Seatbelt profile" if write_ok else None,
            reason=("Prepared argv uses the inspected Seatbelt profile."
                    if write_ok else "The prepared launch has no valid Seatbelt write boundary."),
        ),
        _control(
            "egress_containment", "Egress containment", required=high,
            passed=egress_ok,
            mechanism="Seatbelt loopback boundary plus allowlist proxy"
            if egress_ok else None,
            reason=("The inspected profile and manifest bind scoped egress."
                    if egress_ok else egress_error
                    or "The scoped egress profile or manifest does not match the launch."),
        ),
        _control(
            "read_containment", "Read containment", required=False,
            passed=False, mechanism=None,
            reason="Executor reads remain ambient on the local macOS placement.",
        ),
        _control(
            "credential_isolation", "Credential isolation", required=False,
            passed=False, mechanism=None,
            reason=_credential_reason(credential_manifest, credential_error),
        ),
        _control(
            "process_resources", "Process resource limits",
            required=resources_required,
            passed=resources_ok,
            mechanism=("Supervisor hard deadline plus POSIX CPU, process, and "
                       "open-file limits" if resources_ok else None),
            reason=(
                "The launch request binds a hard deadline and fail-closed "
                "CPU, process-count, and open-file limits; reliable macOS "
                "resident-memory enforcement remains unavailable."
                if resources_ok else
                resource_error
                or "The local launcher has no applied hard runtime limit plan."),
        ),
    ]


def _credential_reason(
    manifest: Mapping[str, object], error: str | None,
) -> str:
    if error:
        return error
    if manifest.get("transported_environment_keys"):
        return (
            "Declared credential values use a one-run pipe and stay out of "
            "argv, request files, graph records, and receipts. The provider "
            "process and its descendants can still read them.")
    return (
        "No credential-shaped environment value entered this run; provider "
        "files or Keychain identity may remain ambient.")


def _credential_observation(
    environment: Mapping[str, str], keys: Sequence[str],
) -> tuple[dict[str, object], str | None]:
    try:
        return credentials_mod.inspect_environment(environment, keys), None
    except credentials_mod.CredentialTransportError as exc:
        return {
            "schema": credentials_mod.SCHEMA,
            "transport": "refused",
            "declared_environment_keys": sorted(set(keys)),
            "transported_environment_keys": [],
            "provider_process_can_read": False,
            "provider_descendants_can_inherit": False,
        }, exc.code


def _resource_observation(
    workflow_profile: Mapping[str, object], limits: Mapping[str, object],
) -> tuple[dict[str, object] | None, str | None]:
    try:
        requested = runtime_resource_request(workflow_profile, limits)
    except ServiceError as exc:
        return None, exc.code
    if requested is None:
        return None, None
    try:
        return resources_mod.validate(requested), None
    except resources_mod.ResourceLimitError as exc:
        return None, exc.code


def _apply_credential_refusal(
    decision: dict[str, object], error: str | None,
) -> None:
    if error is None:
        return
    decision["admitted"] = False
    decision["verdict"] = "refused"
    decision["refusals"].append({
        "dimension": "credentials_identity",
        "placement": "macos_seatbelt_local",
        "requested_guarantee": "transport_hygiene",
        "enforcement_class": "unsupported",
        "missing_mechanism": "declared one-run credential transport",
        "reason": error,
    })


def _runtime_observations(
    controls: Sequence[Mapping[str, object]], *, write_ok: bool,
    egress_ok: bool, resources_ok: bool,
) -> dict[str, dict[str, object]]:
    observations = {
        dimension: _observation(
            "advisory", None,
            "No launch-specific mechanical enforcement was observed.")
        for dimension in CAPABILITY_DIMENSIONS
    }
    observations.update({
        "writable_data": _observation(
            "mechanical" if write_ok else "unsupported",
            "macOS Seatbelt profile" if write_ok else None,
            str(controls[0]["reason"])),
        "network_destinations": _observation(
            "mechanical" if egress_ok else "unsupported",
            "Seatbelt loopback boundary plus allowlist proxy" if egress_ok else None,
            str(controls[1]["reason"])),
        "readable_data": _observation(
            "advisory", None, str(controls[2]["reason"])),
        "credentials_identity": _observation(
            "advisory", None, str(controls[3]["reason"])),
        "process_resources": _observation(
            "mechanical" if resources_ok else "advisory",
            ("Supervisor hard deadline plus POSIX setrlimit"
             if resources_ok else None),
            str(controls[4]["reason"])),
    })
    return observations


def inspect_launch(
    *,
    mission_id: str,
    payload: Mapping[str, object],
    workflow_mode: str,
    workflow_profile: Mapping[str, object],
    run_id: str,
    engine: str,
    run_dir: Path,
    worktree: Path,
    argv: Sequence[str],
    environment: Mapping[str, str],
    engine_hosts: Sequence[str],
    egress_policy: egress_mod.EgressPolicy | None,
    limits: Mapping[str, object],
    credential_environment_keys: Sequence[str] = (),
) -> dict[str, object]:
    """Inspect one prepared launch and return a digest-bound receipt."""
    high = workflow_mode == HIGH_ASSURANCE
    profile, write_ok = _inspect_profile(run_dir, worktree, argv)
    egress_manifest, expected_allowlist, egress_error, egress_ok = (
        _inspect_egress(
            run_dir=run_dir, engine=engine, engine_hosts=engine_hosts,
            policy=egress_policy, profile=profile, write_ok=write_ok))
    resources_required = bool(workflow_profile.get("hard_runtime_limits"))
    normalized_resources, resource_error = _resource_observation(
        workflow_profile, limits)
    resources_ok = normalized_resources is not None
    credential_manifest, credential_error = _credential_observation(
        environment, credential_environment_keys)
    controls = _launch_controls(
        high=high, write_ok=write_ok, egress_ok=egress_ok,
        egress_error=egress_error, resources_required=resources_required,
        resources_ok=resources_ok, resource_error=resource_error,
        credential_manifest=credential_manifest,
        credential_error=credential_error)
    controls[3]["status"] = "failed" if credential_error else "unavailable"
    capability_manifest = compile_capability_manifest(
        mission_authority_envelope(dict(payload)),
        "macos_seatbelt_local",
        bool(payload.get("network")),
        dict(limits),
        observed_enforcement=_runtime_observations(
            controls, write_ok=write_ok, egress_ok=egress_ok,
            resources_ok=resources_ok),
    )
    required = (
        (*_REQUIRED_HIGH_ASSURANCE, "process_resources")
        if high and resources_required else
        _REQUIRED_HIGH_ASSURANCE if high else ())
    decision = evaluate_launch(
        capability_manifest,
        required_dimensions=required,
        require_runtime=high,
    )
    _apply_credential_refusal(decision, credential_error)
    body: dict[str, object] = {
        "schema": EXECUTION_ADMISSION_SCHEMA,
        "observed_at": utc_now(),
        "mission_id": mission_id,
        "mission_digest": mission_digest(dict(payload)),
        "run_id": run_id,
        "engine": engine,
        "workflow_mode": workflow_mode,
        "workflow_profile_digest": workflow_profile.get("digest"),
        "placement": "macos_seatbelt_local",
        "enforced": high,
        "argv_digest": _digest(list(argv)),
        "environment_keys": sorted(str(key) for key in environment),
        "worktree": worktree.resolve().as_posix(),
        "sandbox_profile_digest": _digest(profile) if profile else None,
        "egress_manifest_digest": (
            _digest(egress_manifest) if egress_manifest is not None else None),
        "egress_allowlist": list(expected_allowlist),
        "requested_resource_limits": normalized_resources,
        "resource_limit_error": resource_error,
        "credential_transport": credential_manifest,
        "credential_transport_error": credential_error,
        "controls": controls,
        "capability_manifest": capability_manifest,
        "decision": decision,
    }
    return {**body, "receipt_digest": _digest(body)}


def with_runtime_observation(
    receipt: Mapping[str, object], event: Mapping[str, object] | None,
) -> dict[str, object]:
    """Project applied limits without rewriting the immutable admission."""
    result = copy.deepcopy(dict(receipt))
    if not isinstance(event, Mapping):
        return result
    observed = event.get("resource_limits")
    controls = result.get("controls")
    if not isinstance(controls, list):
        return result
    control = _required_resource_control(controls)
    if control is None or control.get("required") is not True:
        return result
    _apply_resource_observation(
        result, control, observed=observed, status=event.get("status"))
    return result


def with_runtime_events(
    receipt: Mapping[str, object] | None,
    events: Sequence[Mapping[str, object]],
) -> dict[str, object] | None:
    if receipt is None:
        return None
    finished = [event for event in events
                if event.get("kind") == "run.finished"]
    latest = max(
        finished, key=lambda event: str(event.get("at") or ""), default=None)
    return with_runtime_observation(receipt, latest)


def _required_resource_control(
    controls: Sequence[object],
) -> dict[str, object] | None:
    return next((item for item in controls if isinstance(item, dict)
                 and item.get("key") == "process_resources"), None)


def _apply_resource_observation(
    receipt: dict[str, object], control: dict[str, object], *,
    observed: object, status: object,
) -> None:
    if isinstance(observed, Mapping) and isinstance(observed.get("applied"), Mapping):
        receipt["applied_resource_limits"] = copy.deepcopy(observed["applied"])
        control["status"] = "passed"
        control["reason"] = (
            "The supervisor observed the trusted launcher apply the hard "
            "deadline and POSIX CPU, process-count, and open-file limits.")
    elif status not in (None, "running"):
        control["status"] = "failed"
        control["reason"] = (
            "The run ended without an applied runtime-limit acknowledgment.")
