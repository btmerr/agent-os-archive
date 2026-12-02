"""Pure compilation of approved authority into placement capabilities."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import json

from .ids import canonical_json
from .mission import AUTHORITY_ENVELOPE_DIMENSIONS, classify_network_destination


CAPABILITY_MANIFEST_SCHEMA = "agentos.capability-manifest.v1"
PROCESS_RESOURCE_DIMENSION = "process_resources"
CAPABILITY_DIMENSIONS = (*AUTHORITY_ENVELOPE_DIMENSIONS,
                         PROCESS_RESOURCE_DIMENSION)
PLACEMENTS = (
    "macos_seatbelt_local",
    "fly_linux_machine",
    "owned_linux_host",
    "owned_macos_xcode_host",
)

_SEATBELT_WRITE = "Seatbelt file-write allowlist generated from writable roots"
_SEATBELT_READ = "Seatbelt file-read allowlist generated from readable roots"
_SEATBELT_NETWORK = "Seatbelt literal-IP network rules"
_NAMESPACE_WRITE = "Linux mount namespace with writable bind mounts"
_NAMESPACE_READ = "Linux mount namespace with read-only bind mounts"
_NAMESPACE_NETWORK = "Linux network namespace with nftables literal-IP rules"


def _entry(enforcement_class: str, mechanism: str | None,
           rationale: str) -> dict[str, str | None]:
    return {
        "enforcement_class": enforcement_class,
        "enforcing_mechanism": mechanism,
        "rationale": rationale,
    }


_ADVISORY = {
    "package_channels": _entry(
        "advisory", None,
        "the placement has no package-source allowlist at install time"),
    "external_mutations": _entry(
        "advisory", None,
        "the placement has no external-operation broker or mutation allowlist"),
    "data_flows": _entry(
        "advisory", None,
        "the placement has no runtime information-flow label enforcement"),
    "irreversible_consequences": _entry(
        "advisory", None,
        "the placement has no irreversible-action approval gate"),
}


PLACEMENT_ENFORCEMENT_TABLE = {
    "macos_seatbelt_local": {
        "writable_data": _entry("mechanical", _SEATBELT_WRITE,
                                "Seatbelt confines file writes"),
        "readable_data": _entry("mechanical", _SEATBELT_READ,
                                "Seatbelt confines file reads"),
        "network_destinations": _entry(
            "mechanical", _SEATBELT_NETWORK,
            "Seatbelt can confine literal IP and loopback destinations"),
        "credentials_identity": _entry(
            "mechanical", "reference-scoped credential injection at launch",
            "only declared credential references are injected"),
        "process_resources": _entry(
            "mechanical", "setrlimit process limits plus launch timeout",
            "the local launcher applies declared process limits"),
        **_ADVISORY,
    },
    "fly_linux_machine": {
        "writable_data": _entry("mechanical", _NAMESPACE_WRITE,
                                "mounts confine writable paths"),
        "readable_data": _entry("mechanical", _NAMESPACE_READ,
                                "mounts confine readable paths"),
        "network_destinations": _entry(
            "mechanical", _NAMESPACE_NETWORK,
            "the machine namespace confines literal IP egress"),
        "credentials_identity": _entry(
            "mechanical", "Fly secret reference injection into the machine",
            "only declared Fly secret references are injected"),
        "process_resources": _entry(
            "mechanical", "Fly machine cgroup v2 limits plus launch timeout",
            "the machine applies declared process limits"),
        **_ADVISORY,
    },
    "owned_linux_host": {
        "writable_data": _entry("mechanical", _NAMESPACE_WRITE,
                                "mounts confine writable paths"),
        "readable_data": _entry("mechanical", _NAMESPACE_READ,
                                "mounts confine readable paths"),
        "network_destinations": _entry(
            "mechanical", _NAMESPACE_NETWORK,
            "the host namespace confines literal IP egress"),
        "credentials_identity": _entry(
            "mechanical", "systemd LoadCredential reference allowlist",
            "only declared credential references are loaded"),
        "process_resources": _entry(
            "mechanical", "cgroup v2 and systemd resource limits",
            "the host applies declared process limits"),
        **_ADVISORY,
    },
    "owned_macos_xcode_host": {
        "writable_data": _entry("mechanical", _SEATBELT_WRITE,
                                "Seatbelt confines file writes"),
        "readable_data": _entry(
            "advisory", None,
            "no readable-root mechanism covers Xcode child processes"),
        "network_destinations": _entry(
            "mechanical", _SEATBELT_NETWORK,
            "Seatbelt can confine literal IP and loopback destinations"),
        "credentials_identity": _entry(
            "mechanical", "Keychain persistent-reference injection at launch",
            "only declared Keychain references are injected"),
        "process_resources": _entry(
            "mechanical", "setrlimit process limits plus launch timeout",
            "the host launcher applies declared process limits"),
        **_ADVISORY,
    },
}

_PLACEMENT_ALIASES = {
    "macOS Seatbelt local": "macos_seatbelt_local",
    "Fly Linux machine": "fly_linux_machine",
    "owned Linux host": "owned_linux_host",
    "owned macOS/Xcode host": "owned_macos_xcode_host",
}
_RESOURCE_FIELDS = (
    "timeout_seconds", "cpu_seconds", "memory_bytes", "max_processes",
    "max_open_files", "max_files", "max_diff_lines", "disk_bytes",
)


def _canonical(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _canonical(value[key])
                for key in sorted(value, key=str)}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_canonical(item) for item in value]
        return sorted(items, key=canonical_json)
    return value


def _placement_id(placement: str | Mapping[str, object]) -> str:
    if isinstance(placement, Mapping):
        value = placement.get("placement", placement.get("kind"))
    else:
        value = placement
    canonical = _PLACEMENT_ALIASES.get(str(value), str(value))
    if canonical not in PLACEMENT_ENFORCEMENT_TABLE:
        raise ValueError(f"unsupported dispatch placement: {value}")
    return canonical


def _guarantee(entry: Mapping[str, object]) -> str:
    return "hard" if entry.get("enforced") is True else "advisory"


def _capability(dimension: str, granted: object, guarantee: str,
                placement: str) -> dict[str, object]:
    declared = PLACEMENT_ENFORCEMENT_TABLE[placement][dimension]
    return {
        "dimension": dimension,
        "granted_scope": _canonical(granted),
        "requested_guarantee": guarantee,
        "enforcement_class": declared["enforcement_class"],
        "enforcing_mechanism": declared["enforcing_mechanism"],
        "rationale": declared["rationale"],
    }


def _network_capability(entry: Mapping[str, object], placement: str,
                        network_enabled: bool) -> dict[str, object]:
    granted = entry.get("granted")
    allowed = granted.get("allowed") if isinstance(granted, Mapping) else None
    guarantee = _guarantee(entry)
    if not network_enabled:
        allowed = []
    if allowed is None:
        capability = _capability(
            "network_destinations", {"allowed": None}, guarantee, placement)
        capability.update({
            "enforcement_class": "unsupported",
            "enforcing_mechanism": None,
            "rationale": "an unrestricted network grant has no destination mechanism",
        })
        return capability
    if not isinstance(allowed, list):
        raise ValueError("network_destinations.granted.allowed must be a list or null")
    classified = []
    for item in allowed:
        destination = item.get("destination") if isinstance(item, Mapping) else item
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("network destinations must be non-empty strings")
        classified.append(classify_network_destination(destination))
    capability = _capability(
        "network_destinations", {"allowed": classified}, guarantee, placement)
    if any(item["enforced"] is not True for item in classified):
        capability.update({
            "enforcement_class": "advisory",
            "enforcing_mechanism": None,
            "rationale": (
                "hostname destinations cannot be enforced without DNS resolution; "
                "classification is advisory"
            ),
        })
    return capability


def _credential_capability(entry: Mapping[str, object],
                           placement: str) -> dict[str, object]:
    granted = entry.get("granted")
    references = granted.get("references") if isinstance(granted, Mapping) else None
    explicit = (isinstance(references, list)
                and all(isinstance(item, str) and item.strip()
                        for item in references))
    capability = _capability(
        "credentials_identity",
        {"references": references if explicit else []},
        _guarantee(entry), placement)
    if not explicit:
        capability.update({
            "enforcement_class": "unsupported",
            "enforcing_mechanism": None,
            "rationale": (
                "ambient or unscoped acting identity is not a credential reference"
            ),
        })
    return capability


def _network_enabled(profile: bool | Mapping[str, object]) -> bool:
    if type(profile) is bool:
        return profile
    if isinstance(profile, Mapping):
        value = profile.get("enabled", profile.get("network"))
        if type(value) is bool:
            return value
    raise ValueError("network profile must declare a boolean enabled value")


def _resource_capability(profile: Mapping[str, object],
                         placement: str) -> dict[str, object]:
    source = raw if isinstance((raw := profile.get("limits")), Mapping) else profile
    scope = {key: source[key] for key in _RESOURCE_FIELDS if key in source}
    guarantee_value = profile.get("requested_guarantee")
    if guarantee_value not in (None, "hard", "advisory"):
        raise ValueError("resource requested_guarantee must be hard or advisory")
    guarantee = guarantee_value or (
        "hard" if profile.get("enforced", True) is True else "advisory")
    return _capability(PROCESS_RESOURCE_DIMENSION, scope, guarantee, placement)


def _apply_observed_enforcement(
    capabilities: list[dict[str, object]],
    observations: Mapping[str, Mapping[str, object]],
) -> None:
    unknown = set(observations) - set(CAPABILITY_DIMENSIONS)
    missing = set(CAPABILITY_DIMENSIONS) - set(observations)
    if unknown:
        raise ValueError(
            f"observed enforcement has unknown dimensions: {sorted(unknown)}")
    if missing:
        raise ValueError(f"observed enforcement is incomplete: {sorted(missing)}")
    by_dimension = {str(item["dimension"]): item for item in capabilities}
    for dimension, observation in observations.items():
        enforcement = observation.get("enforcement_class")
        mechanism = observation.get("enforcing_mechanism")
        rationale = observation.get("rationale")
        if enforcement not in ("mechanical", "advisory", "unsupported"):
            raise ValueError(f"invalid observed enforcement class: {dimension}")
        if not isinstance(rationale, str) or not rationale.strip():
            raise ValueError(
                f"observed enforcement needs a rationale: {dimension}")
        if mechanism is not None and not isinstance(mechanism, str):
            raise ValueError(
                f"observed enforcement mechanism must be text: {dimension}")
        by_dimension[dimension].update({
            "enforcement_class": enforcement,
            "enforcing_mechanism": mechanism,
            "rationale": rationale,
        })


def compile_capability_manifest(
    authority_envelope: Mapping[str, object],
    placement: str | Mapping[str, object],
    network_profile: bool | Mapping[str, object],
    resource_profile: Mapping[str, object],
    *,
    observed_enforcement: Mapping[str, Mapping[str, object]] | None = None,
) -> dict[str, object]:
    """Compile authority with either declared or observed enforcement facts.

    The placement table states what a correctly configured placement can do.
    A launch caller must pass ``observed_enforcement`` when the result will be
    used as an admission decision. This prevents a platform capability from
    being mistaken for evidence that one particular process received it.
    """
    missing = [item for item in AUTHORITY_ENVELOPE_DIMENSIONS
               if item not in authority_envelope]
    if missing:
        raise ValueError(f"authority envelope missing dimensions: {missing}")
    placement_id = _placement_id(placement)
    network_enabled = _network_enabled(network_profile)
    capabilities = []
    for dimension in AUTHORITY_ENVELOPE_DIMENSIONS:
        raw = authority_envelope[dimension]
        if not isinstance(raw, Mapping):
            raise ValueError(f"authority dimension must be an object: {dimension}")
        if dimension == "network_destinations":
            capability = _network_capability(raw, placement_id, network_enabled)
        elif dimension == "credentials_identity":
            capability = _credential_capability(raw, placement_id)
        else:
            capability = _capability(
                dimension, raw.get("granted"), _guarantee(raw), placement_id)
        capabilities.append(capability)
    capabilities.append(_resource_capability(resource_profile, placement_id))
    if observed_enforcement is not None:
        _apply_observed_enforcement(capabilities, observed_enforcement)
    body = {
        "schema": CAPABILITY_MANIFEST_SCHEMA,
        "observation": (
            "runtime" if observed_enforcement is not None else "declared"),
        "placement": placement_id,
        "network_profile": {"enabled": network_enabled},
        "resource_profile": capabilities[-1]["granted_scope"],
        "capabilities": capabilities,
    }
    encoded = canonical_json(body)
    digest = "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    return {**body, "canonical_json": encoded, "manifest_digest": digest}


def _refusal(
    capability: Mapping[str, object], *, placement: str,
    required: set[str] | None,
) -> dict[str, object] | None:
    dimension = str(capability.get("dimension"))
    enforcement = capability.get("enforcement_class")
    guarantee = capability.get("requested_guarantee")
    in_scope = required is None or dimension in required
    refused = in_scope and (
        enforcement == "unsupported"
        or (required is not None and enforcement != "mechanical")
        or (guarantee == "hard" and enforcement != "mechanical"))
    if not refused:
        return None
    return {
        "dimension": dimension,
        "placement": placement,
        "requested_guarantee": guarantee,
        "enforcement_class": enforcement,
        "missing_mechanism": capability.get("enforcing_mechanism")
        or f"mechanical {dimension} enforcement",
        "reason": capability.get("rationale"),
    }


def evaluate_launch(
    manifest: Mapping[str, object],
    *,
    required_dimensions: tuple[str, ...] | None = None,
    require_runtime: bool = False,
) -> dict[str, object]:
    """Return the plain admission payload; callers decide how to persist it."""
    placement = str(manifest.get("placement"))
    refusals = []
    advisories = []
    required = (
        set(required_dimensions) if required_dimensions is not None else None)
    if require_runtime and manifest.get("observation") != "runtime":
        refusals.append({
            "dimension": "runtime_observation",
            "placement": placement,
            "requested_guarantee": "hard",
            "enforcement_class": "unsupported",
            "missing_mechanism": "launch-specific enforcement observation",
            "reason": "declared placement capabilities are not launch evidence",
        })
    for capability in manifest.get("capabilities", []):
        if not isinstance(capability, Mapping):
            continue
        dimension = str(capability.get("dimension"))
        enforcement = capability.get("enforcement_class")
        if enforcement == "advisory":
            advisories.append(dimension)
        refusal = _refusal(capability, placement=placement, required=required)
        if refusal is not None:
            refusals.append(refusal)
    admitted = not refusals
    return {
        "verdict": "admitted" if admitted else "refused",
        "admitted": admitted,
        "placement": placement,
        "manifest_digest": manifest.get("manifest_digest"),
        "refusals": refusals,
        "advisory_dimensions": advisories,
    }
