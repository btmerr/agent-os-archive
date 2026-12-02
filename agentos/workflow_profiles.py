"""Closed, digest-bound assurance profiles for mission execution.

Profiles select requirements inside the existing mission pipeline.  They do
not create a second workflow reducer or change historical approvals.  The
approval Answer records the exact profile binding so retries and resumes keep
the authority that Brian approved even when live policy later changes.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Mapping

from .ids import content_digest


FAST = "fast"
GUARDED = "guarded"
HIGH_ASSURANCE = "high_assurance"
WORKFLOW_MODES = (FAST, GUARDED, HIGH_ASSURANCE)
PROFILE_SCHEMA = "agentos.workflow-profile.v1"


@dataclass(frozen=True)
class WorkflowProfile:
    name: str
    version: int
    requires_verification: bool
    requires_binding_review: bool
    requires_cross_vendor_review: bool
    requires_protected_acceptance: bool
    requires_scoped_egress: bool
    allows_remote_execution: bool
    allows_same_vendor_review: bool
    allows_automatic_merge: bool
    required_execution_claims: tuple[str, ...]
    hard_runtime_limits: tuple[tuple[str, int], ...] = ()

    def binding(self) -> dict[str, object]:
        body = {"schema": PROFILE_SCHEMA, **asdict(self)}
        body["required_execution_claims"] = list(
            self.required_execution_claims)
        configured = body.pop("hard_runtime_limits")
        if configured:
            body["hard_runtime_limits"] = dict(configured)
        return {**body, "digest": content_digest(body)}


_FAST_PROFILE = WorkflowProfile(
    name=FAST, version=1, requires_verification=False,
    requires_binding_review=False, requires_cross_vendor_review=False,
    requires_protected_acceptance=False, requires_scoped_egress=False,
    allows_remote_execution=True, allows_same_vendor_review=True,
    allows_automatic_merge=True, required_execution_claims=("write-contained",))

_GUARDED_PROFILE = replace(
    _FAST_PROFILE, name=GUARDED, requires_verification=True,
    requires_binding_review=True)
_HIGH_ASSURANCE_V1 = replace(
    _FAST_PROFILE, name=HIGH_ASSURANCE, requires_verification=True,
    requires_binding_review=True, requires_cross_vendor_review=True,
    requires_protected_acceptance=True, requires_scoped_egress=True,
    # The SSH lane has no executor egress cell. Version 1 stops at a draft
    # until signed merge authority exists; explicit owner merge remains.
    allows_remote_execution=False, allows_same_vendor_review=False,
    allows_automatic_merge=False,
    required_execution_claims=("write-contained", "egress-contained"))
_HIGH_ASSURANCE_V2 = replace(
    _HIGH_ASSURANCE_V1, version=2,
    required_execution_claims=(
        "write-contained", "egress-contained", "runtime-bounded"),
    hard_runtime_limits=(
        ("cpu_seconds_max", 3600),
        ("max_processes", 64),
        ("max_open_files", 1024),
    ),
)

_PROFILE_VERSIONS = {
    FAST: {1: _FAST_PROFILE},
    GUARDED: {1: _GUARDED_PROFILE},
    HIGH_ASSURANCE: {1: _HIGH_ASSURANCE_V1, 2: _HIGH_ASSURANCE_V2},
}


def profile(mode: str, *, version: int | None = None) -> WorkflowProfile:
    try:
        versions = _PROFILE_VERSIONS[mode]
        selected = max(versions) if version is None else version
        return versions[selected]
    except (KeyError, ValueError) as exc:
        raise ValueError(f"workflow.profile_unknown:{mode}") from exc


def selected_mode(configured_mode: str, *, fast_path: bool) -> str:
    """Resolve live policy before approval; protected paths already make
    ``fast_path`` false, while high assurance always remains distinct."""
    if configured_mode == HIGH_ASSURANCE:
        return HIGH_ASSURANCE
    return FAST if fast_path else GUARDED


def recorded_binding(mode: str, raw: object) -> dict[str, object]:
    """Validate an approval's exact profile binding.

    Historical Fast and Guarded approvals predate this field and keep their
    old semantics.  High-assurance approvals have no legacy form and fail
    closed if the binding is absent or changed.
    """
    if isinstance(raw, Mapping):
        raw_version = raw.get("version")
        if type(raw_version) is not int:
            raise ValueError("workflow.profile_binding_invalid")
        try:
            expected = profile(mode, version=raw_version).binding()
        except ValueError as exc:
            raise ValueError("workflow.profile_binding_invalid") from exc
    else:
        expected = profile(mode).binding()
    if raw is None and mode in (FAST, GUARDED):
        return expected
    if not isinstance(raw, Mapping) or dict(raw) != expected:
        raise ValueError("workflow.profile_binding_invalid")
    return expected


def guarded(mode: str) -> bool:
    return profile(mode).requires_verification


def effective_egress_mode(mode: str, configured_mode: str) -> str:
    return "scoped" if profile(mode).requires_scoped_egress else configured_mode


def lane_profile(lane: Mapping[str, object]) -> WorkflowProfile:
    mode = str(lane["workflow_mode"])
    binding = recorded_binding(mode, lane.get("workflow_profile"))
    return profile(mode, version=int(binding["version"]))


def lane(
    mode: str, *, source: str, answer_id: str | None = None,
) -> dict[str, object]:
    provenance = {"source": source}
    if answer_id is not None:
        provenance["answer_id"] = answer_id
    return {
        "workflow_mode": mode,
        "workflow_profile": profile(mode).binding(),
        "provenance": provenance,
    }


def local_adapter_error(
    lane_value: Mapping[str, object], engine_id: str, adapter: object,
) -> str | None:
    if getattr(adapter, "remote_only", False):
        # No local CLI: only its Fly host may run this engine.
        return "run.remote_only_engine"
    if lane_profile(lane_value).name != HIGH_ASSURANCE:
        return None
    if engine_id != "codex" and not getattr(adapter, "needs_write_sandbox", False):
        return "run.high_assurance_engine_uncontained"
    if not tuple(getattr(adapter, "egress_hosts", ())):
        return "run.high_assurance_egress_unavailable"
    return None
