"""Validated, packaged Agent OS role presets."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
from pathlib import Path

from .ids import content_digest

PRESETS_PATH = Path(__file__).with_name("role_presets.json")
EXECUTION_DEFAULT = "implementer"
REVIEW_DEFAULT = "reviewer"
_PHASES = frozenset({"execution", "review"})


class RolePresetError(ValueError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


@dataclass(frozen=True)
class RolePreset:
    id: str
    phase: str
    version: str
    label: str
    description: str
    instructions: str
    digest: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _validated(raw: object) -> tuple[RolePreset, ...]:
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise RolePresetError("roles.schema_invalid")
    entries = raw.get("presets")
    if not isinstance(entries, list):
        raise RolePresetError("roles.presets_invalid")
    presets: list[RolePreset] = []
    seen: set[str] = set()
    fields = ("id", "phase", "version", "label", "description", "instructions")
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != set(fields):
            raise RolePresetError("roles.preset_shape_invalid")
        if any(not isinstance(entry[key], str) or not entry[key].strip() for key in fields):
            raise RolePresetError("roles.preset_value_invalid", entry.get("id"))
        if entry["id"] in seen:
            raise RolePresetError("roles.id_duplicate", entry["id"])
        if entry["phase"] not in _PHASES:
            raise RolePresetError("roles.phase_invalid", entry["id"])
        seen.add(entry["id"])
        canonical = {key: entry[key] for key in fields}
        presets.append(RolePreset(**canonical, digest=content_digest(canonical)))
    by_id = {preset.id: preset for preset in presets}
    if by_id.get(EXECUTION_DEFAULT, None) is None or by_id[EXECUTION_DEFAULT].phase != "execution":
        raise RolePresetError("roles.default_execution_missing")
    if by_id.get(REVIEW_DEFAULT, None) is None or by_id[REVIEW_DEFAULT].phase != "review":
        raise RolePresetError("roles.default_review_missing")
    return tuple(presets)


def load_role_presets(path: str | Path | None = None) -> tuple[RolePreset, ...]:
    source = Path(path) if path is not None else PRESETS_PATH
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RolePresetError("roles.config_invalid", str(exc)) from exc
    return _validated(raw)


def list_role_presets(*, phase: str | None = None) -> list[dict[str, str]]:
    if phase is not None and phase not in _PHASES:
        raise RolePresetError("roles.phase_invalid", phase)
    return [preset.to_dict() for preset in load_role_presets()
            if phase is None or preset.phase == phase]


def resolve_role(role_id: str | None = None, *, phase: str = "execution") -> RolePreset:
    selected = role_id or (EXECUTION_DEFAULT if phase == "execution" else REVIEW_DEFAULT)
    preset = next((item for item in load_role_presets() if item.id == selected), None)
    if preset is None:
        raise RolePresetError("roles.unknown", selected)
    if preset.phase != phase:
        code = "roles.execution_forbidden" if phase == "execution" else "roles.phase_mismatch"
        raise RolePresetError(code, selected)
    return preset


def snapshot_role(role_id: str | None = None, *, phase: str = "execution") -> dict[str, str]:
    return resolve_role(role_id, phase=phase).to_dict()


def mission_execution_role(payload: dict) -> dict[str, str]:
    """Return a mission-bound snapshot, or a non-mutating legacy default."""
    snapshot = payload.get("execution_role") or payload.get("role_preset")
    if isinstance(snapshot, dict) and all(snapshot.get(key) for key in (
            "id", "phase", "version", "label", "description", "instructions", "digest")):
        return dict(snapshot)
    return snapshot_role(phase="execution")
