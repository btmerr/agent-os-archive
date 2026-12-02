"""Base-bound, read-only projection of existing architecture authorities.

This module declares no architecture of its own.  It gives planning and
review one JSON-shaped view over the declarations that already own policy,
invariants, dependency direction, temporary exceptions, artifact handling,
and static advisory catalogs.  Absence is represented as ``unknown`` and
dependency observations remain advisory; neither can enlarge a Mission.
"""

from __future__ import annotations

import ast
import datetime as _datetime
import json
import re
from pathlib import Path
import subprocess
from typing import Mapping, Sequence

from . import (
    architecture_half_life, invariants, manifest, mission, policy, static_facts,
)
from .admission import AdmissionController
from .ids import canonical_json, content_digest
from .repo_identity import github_slug


SCHEMA = "agentos-architecture-contract.v1"
AUTHORITY = "existing_repository_authority"
ADVISORY = "advisory"
UNKNOWN = "unknown"
MODULE_MAP_SCHEMA = "agentos-architecture-modules.v1"
MODULE_MAP_PATH = "agentos/architecture_modules.json"
MODULE_MAP_FIELDS = (
    "domain_owner", "purpose", "allowed_dependency_direction",
    "public_entry_points", "artifact_schemas_read",
    "artifact_schemas_written", "platform_constraints", "generated_files",
    "focused_test_modules",
)
_SCALAR_MODULE_FIELDS = frozenset({
    "domain_owner", "purpose", "allowed_dependency_direction",
})
_UNKNOWN_VALUE = {"status": UNKNOWN}
MODULE_MAP_REGENERATION = (
    "regenerate: python3 -m agentos.architecture_contract --write-module-map, then replace "
    "each added entry's unknown fields (the structure ratchet counts them)")


class ArchitectureContractError(ValueError):
    """The requested repository binding cannot yield a current contract."""

    def __init__(self, code: str, detail: object = "", remedy: str = "") -> None:
        self.code = code
        self.detail = detail
        message = f"{code}:{detail}" if detail else code
        super().__init__(f"{message}; {remedy}" if remedy else message)


class StaleArchitectureBinding(ArchitectureContractError):
    """Repository identity, commit, or tree differs from the requested view."""


# Contained verification runs the candidate's tests as an unprivileged
# sandbox user inside a worktree whose git directory the trusted cell parent
# owns. Git refuses another owner's repository unless safe.directory says
# otherwise, and this helper deliberately drops the harness environment, so
# it carries the same override the harness gives its own git commands
# (agentos/runner/verify.py). Found live 2026-10-27: every contained run of
# tests.test_architecture_contract errored in setUpClass on rev-parse HEAD.
_GIT_ENV = {
    "PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
    "GIT_CONFIG_VALUE_0": "*",
}


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["/usr/bin/git", *args], cwd=root, env=dict(_GIT_ENV),
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise ArchitectureContractError(
            "architecture_contract.repository_unavailable", args)
    return result.stdout.strip()


def observe_binding(repo_root: str | Path) -> dict[str, str]:
    """Observe the checkout identity used to bind a projection."""
    root = Path(repo_root).resolve()
    if not (root / ".git").exists():
        raise ArchitectureContractError(
            "architecture_contract.repository_unavailable", root.as_posix())
    remote = subprocess.run(
        ["/usr/bin/git", "remote", "get-url", "origin"], cwd=root,
        env=dict(_GIT_ENV), capture_output=True, text=True, check=False,
    )
    slug = github_slug(remote.stdout) if remote.returncode == 0 else None
    return {
        "repository_identity": slug or root.as_posix(),
        "base_commit": _git(root, "rev-parse", "HEAD"),
        "tree_digest": _git(root, "rev-parse", "HEAD^{tree}"),
    }


def _binding(value: Mapping[str, object]) -> dict[str, str]:
    identity = value.get("repository_identity") or value.get("slug") \
        or value.get("root")
    result = {
        "repository_identity": str(identity or ""),
        "base_commit": str(value.get("base_commit") or ""),
        "tree_digest": str(value.get("tree_digest") or ""),
    }
    missing = sorted(key for key, item in result.items() if not item)
    if missing:
        raise ArchitectureContractError(
            "architecture_contract.binding_incomplete", missing)
    return result


def require_current_binding(
    repo_root: str | Path, expected: Mapping[str, object],
) -> dict[str, str]:
    """Return the observed binding or explicitly refuse any mismatch."""
    wanted = _binding(expected)
    observed = observe_binding(repo_root)
    mismatches = {
        key: {"expected": wanted[key], "observed": observed[key]}
        for key in wanted if wanted[key] != observed[key]
    }
    if mismatches:
        raise StaleArchitectureBinding(
            "architecture_contract.stale_binding", mismatches)
    return observed


def require_projection_binding(
    projection: Mapping[str, object], expected: Mapping[str, object],
) -> None:
    """Refuse a projection copied from another repository state."""
    actual = projection.get("binding")
    if not isinstance(actual, Mapping):
        raise StaleArchitectureBinding(
            "architecture_contract.stale_binding", "binding missing")
    wanted = _binding(expected)
    got = {key: str(actual.get(key) or "") for key in wanted}
    digest = actual.get("binding_digest")
    computed = content_digest(got)
    projection_digest = projection.get("projection_digest")
    contract_content = {
        key: value for key, value in projection.items()
        if key != "projection_digest"
    }
    if (got != wanted or digest != computed
            or projection_digest != content_digest(contract_content)
            or projection.get("schema") != SCHEMA):
        raise StaleArchitectureBinding(
            "architecture_contract.stale_binding",
            {"expected": wanted, "observed": got})


def _jsonable(value: object) -> object:
    if hasattr(value, "__dataclass_fields__"):
        return {
            name: _jsonable(getattr(value, name))
            for name in value.__dataclass_fields__
        }
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (set, frozenset, tuple, list)):
        values = [_jsonable(item) for item in value]
        return sorted(values, key=lambda item: json.dumps(
            item, sort_keys=True, separators=(",", ":")))
    return value


def _fact(
    fact_id: str, category: str, value: object, *, path: str, symbol: str,
    authority: str = AUTHORITY, status: str = "declared",
) -> dict[str, object]:
    return {
        "id": fact_id,
        "category": category,
        "status": status,
        "authority": authority,
        "source": {"path": path, "symbol": symbol},
        "value": _jsonable(value),
        "grants_mission_authority": False,
    }


def _unknown_fact(category: str) -> dict[str, object]:
    return {
        "id": category,
        "category": category,
        "status": UNKNOWN,
        "authority": None,
        "source": None,
        "value": None,
        "grants_mission_authority": False,
    }


def production_module_inventory(repo_root: str | Path) -> tuple[str, ...]:
    """Return the package modules covered by the repository's Python inventory."""
    package = Path(repo_root).resolve() / "agentos"
    if not package.is_dir():
        raise ArchitectureContractError(
            "architecture_contract.module_inventory_unavailable",
            package.as_posix())
    return tuple(sorted(
        path.relative_to(package.parent).as_posix()
        for path in package.rglob("*.py")
        if "__pycache__" not in path.parts
    ))


def _is_unknown_module_value(value: object) -> bool:
    return value == _UNKNOWN_VALUE


def _validate_module_field(name: str, value: object, path: str) -> None:
    if _is_unknown_module_value(value):
        return
    valid = (isinstance(value, str) and bool(value.strip())) if name in \
        _SCALAR_MODULE_FIELDS else (
            isinstance(value, list)
            and all(isinstance(item, str) and bool(item.strip())
                    for item in value)
            and len(value) == len(set(value))
        )
    if not valid:
        raise ArchitectureContractError(
            "architecture_contract.module_map_malformed", f"{path}:{name}")


def load_architecture_module_map(
    repo_root: str | Path, *, map_path: str | Path | None = None,
    production_modules: Sequence[str] | None = None,
) -> dict[str, object]:
    """Load the deterministic module map and validate every live package path."""
    root = Path(repo_root).resolve()
    source = Path(map_path) if map_path is not None else root / MODULE_MAP_PATH
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ArchitectureContractError(
            "architecture_contract.module_map_unavailable", str(exc)) from exc
    if (not isinstance(payload, dict)
            or set(payload) != {"schema", "version", "modules"}
            or payload.get("schema") != MODULE_MAP_SCHEMA
            or isinstance(payload.get("version"), bool)
            or not isinstance(payload.get("version"), int)
            or payload["version"] < 1
            or not isinstance(payload.get("modules"), list)
            or not payload["modules"]):
        raise ArchitectureContractError(
            "architecture_contract.module_map_malformed", source.as_posix())

    expected_fields = {"path", *MODULE_MAP_FIELDS}
    by_path: dict[str, dict[str, object]] = {}
    for raw in payload["modules"]:
        if (not isinstance(raw, dict) or set(raw) != expected_fields
                or not isinstance(raw.get("path"), str)
                or not raw["path"].startswith("agentos/")
                or not raw["path"].endswith(".py")):
            raise ArchitectureContractError(
                "architecture_contract.module_map_malformed", raw)
        path = str(raw["path"])
        if path in by_path:
            raise ArchitectureContractError(
                "architecture_contract.module_map_malformed",
                f"duplicate:{path}")
        for field in MODULE_MAP_FIELDS:
            _validate_module_field(field, raw[field], path)
        focused = raw["focused_test_modules"]
        if (isinstance(focused, list) and any(
                not module.startswith("test_") or not module.isidentifier()
                for module in focused)):
            raise ArchitectureContractError(
                "architecture_contract.module_map_malformed",
                f"{path}:focused_test_modules")
        by_path[path] = raw

    inventory = set(production_modules or production_module_inventory(root))
    mapped = set(by_path)
    missing = sorted(inventory - mapped)
    stale = sorted(mapped - inventory)
    if missing:
        raise ArchitectureContractError(
            "architecture_contract.module_map_missing_modules", missing,
            MODULE_MAP_REGENERATION)
    if stale:
        raise ArchitectureContractError(
            "architecture_contract.module_map_stale_paths", stale,
            MODULE_MAP_REGENERATION)

    absent_tests = sorted({
        module for entry in by_path.values()
        if not _is_unknown_module_value(entry["focused_test_modules"])
        for module in entry["focused_test_modules"]
        if not (root / "tests" / f"{module}.py").is_file()
    })
    if absent_tests:
        raise ArchitectureContractError(
            "architecture_contract.module_map_absent_focused_tests",
            absent_tests)

    modules = [by_path[path] for path in sorted(by_path)]
    known_count = sum(
        not _is_unknown_module_value(entry[field])
        for entry in modules for field in MODULE_MAP_FIELDS)
    unknown_count = len(modules) * len(MODULE_MAP_FIELDS) - known_count
    canonical = {"schema": payload["schema"], "version": payload["version"],
                 "modules": modules}
    return {
        **canonical,
        "digest": content_digest(canonical),
        "module_count": len(modules),
        "known_count": known_count,
        "unknown_count": unknown_count,
    }


def regenerate_module_map(repo_root: str | Path) -> list[str]:
    """Make the module map's paths match the inventory; return what changed.

    A missing module gets an entry whose fields are all unknown, and a
    deleted module's entry is dropped. Every other entry keeps its exact
    text, so a rerun with nothing to change writes nothing.
    """
    source = Path(repo_root).resolve() / MODULE_MAP_PATH
    head, marker, body = source.read_text(encoding="utf-8").partition('"modules": [')
    decoder, entries, index = json.JSONDecoder(), [], 0
    while body[(index := re.compile(r"[\s,]*").match(body, index).end())] != "]":
        separator = body[entries[-1][2]:index] if entries else body[:index]
        value, end = decoder.raw_decode(body, index)
        entries.append((separator, value["path"], end, body[index:end]))
        index = end
    tail = body[entries[-1][2] if entries else 0:]
    inventory = production_module_inventory(repo_root)
    kept = [entry for entry in entries if entry[1] in inventory]
    mapped = {entry[1] for entry in kept}
    added = [path for path in inventory if path not in mapped]
    dropped = sorted({entry[1] for entry in entries} - set(inventory))
    if not added and not dropped:
        return []
    pieces = [(entry[0] if position else entries[0][0], entry[3])
              for position, entry in enumerate(kept)]
    pieces += [(",\n" if pieces else "\n", json.dumps(
        {"path": path, **{field: _UNKNOWN_VALUE for field in MODULE_MAP_FIELDS}}, indent=1))
        for path in added]
    source.write_text(head + marker + "".join(map("".join, pieces)) + tail, encoding="utf-8")
    return [*(f"added {path}" for path in added), *(f"removed {path}" for path in dropped)]


_MAP_PROJECTION_FIELDS = {
    "module_ownership": ("domain_owner", "purpose"),
    "public_interfaces": ("public_entry_points",),
    "data_and_migration_ownership": (
        "artifact_schemas_read", "artifact_schemas_written"),
    "platform_boundaries": ("platform_constraints",),
    "generated_sources": ("generated_files",),
    "approved_extension_points": (
        "allowed_dependency_direction", "public_entry_points",
        "focused_test_modules"),
}


def _module_map_facts(module_map: Mapping[str, object]) -> list[dict[str, object]]:
    facts = []
    for category, fields in _MAP_PROJECTION_FIELDS.items():
        evidence = [{
            "path": entry["path"],
            "fields": {field: entry[field] for field in fields},
            "unknown_fields": [
                field for field in fields
                if _is_unknown_module_value(entry[field])],
            "grants_mission_authority": False,
        } for entry in module_map["modules"]]
        facts.append(_fact(
            category, category, evidence,
            path=MODULE_MAP_PATH, symbol=f"modules[*].{','.join(fields)}",
            authority=ADVISORY))
    return facts


def _require_string_sequence(value: object, source: str) -> None:
    if (not isinstance(value, (list, tuple)) or not value
            or any(not isinstance(item, str) or not item for item in value)):
        raise ArchitectureContractError(
            "architecture_contract.authority_drift", source)


def _validate_authority_shapes(guarded: object, proof: object) -> None:
    """Fail when a reader seam changes shape instead of guessing its meaning."""
    for source, value in (
        ("agentos/policy.py:FLOOR_MODULES", policy.FLOOR_MODULES),
        ("agentos/policy.py:AGENT_INSTRUCTION_PATHS",
         policy.AGENT_INSTRUCTION_PATHS),
        ('agentos/policy.py:REGISTRY["workflow.guarded_paths"].default',
         guarded),
        ("agentos/admission.py:AdmissionController."
         "PROTECTED_ADMISSION_PREFIXES",
         AdmissionController.PROTECTED_ADMISSION_PREFIXES),
    ):
        _require_string_sequence(value, source)
    invariant_fields = {
        "id", "title", "statement", "codes", "components",
        "positive_tests", "negative_tests", "limitation",
    }
    if (not isinstance(invariants.INVARIANTS, tuple)
            or not invariants.INVARIANTS
            or any(set(getattr(item, "__dataclass_fields__", ()))
                   != invariant_fields for item in invariants.INVARIANTS)):
        raise ArchitectureContractError(
            "architecture_contract.authority_drift",
            "agentos/invariants.py:INVARIANTS")
    if not isinstance(mission.CURRENT_GRAPH_EPOCH, int):
        raise ArchitectureContractError(
            "architecture_contract.authority_drift",
            "agentos/mission.py:CURRENT_GRAPH_EPOCH")
    promise = architecture_half_life.PROMISE
    if (not isinstance(promise, Mapping)
            or not isinstance(promise.get("target_module"), str)
            or not isinstance(promise.get("principle"), str)):
        raise ArchitectureContractError(
            "architecture_contract.authority_drift",
            "agentos/architecture_half_life.py:PROMISE")
    _require_string_sequence(
        promise.get("forbidden_prefixes"),
        "agentos/architecture_half_life.py:PROMISE.forbidden_prefixes")
    if (not isinstance(proof, Mapping)
            or not isinstance(proof.get("source_files"), list)
            or not isinstance(proof.get("captures"), list)
            or not isinstance(proof.get("provenance_bound"), frozenset)):
        raise ArchitectureContractError(
            "architecture_contract.authority_drift",
            f"{static_facts.PROOF_MANIFEST}:catalog")


def _literal_catalog(path: Path) -> dict[str, object]:
    """Read maintenance reminders from the candidate tree without executing it."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, SyntaxError):
        return {}
    result: dict[str, object] = {}
    for node in tree.body:
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        name = next((target.id for target in targets
                     if isinstance(target, ast.Name)), None)
        if name not in {"SUNSETS", "EPOCH_SUNSETS"}:
            continue
        try:
            result[name] = ast.literal_eval(node.value)
        except (ValueError, TypeError):
            continue
    return result


def _sunset_projection(root: Path, *, today: _datetime.date,
                       current_epoch: int) -> dict[str, object]:
    catalogs = _literal_catalog(root / "agentos/sunsets.py")
    if set(catalogs) != {"SUNSETS", "EPOCH_SUNSETS"}:
        raise ArchitectureContractError(
            "architecture_contract.authority_drift",
            "agentos/sunsets.py:SUNSETS,EPOCH_SUNSETS")
    projected: list[dict[str, object]] = []
    for entry in catalogs.get("SUNSETS", ()):
        slug, file, pattern, expires_iso, successor, why = entry
        present = _probe(root / file, pattern)
        evaluated = evaluate_sunset(entry, today=today, present=present)
        projected.append({
            "id": slug, "kind": "date", "file": file,
            "expires": expires_iso, "successor": successor, **evaluated,
        })
    for entry in catalogs.get("EPOCH_SUNSETS", ()):
        slug, file, pattern, introduced, successor, why = entry
        present = _probe(root / file, pattern)
        evaluated = evaluate_epoch_sunset(
            entry, current_epoch=current_epoch, present=present)
        projected.append({
            "id": slug, "kind": "epoch", "file": file,
            "introducing_epoch": introduced,
            "current_epoch": current_epoch, "successor": successor,
            **evaluated,
        })
    return {
        "catalog_digest": content_digest(_jsonable(catalogs)),
        "entries": sorted(projected, key=lambda item: str(item["id"])),
    }


def _probe(path: Path, pattern: str) -> bool:
    try:
        return pattern in path.read_text(encoding="utf-8")
    except OSError:
        return False


def evaluate_sunset(
    entry: Sequence[object], *, today: _datetime.date, present: bool,
) -> dict[str, str]:
    """Project the existing calendar sunset rule with an injectable clock."""
    expires = _datetime.date.fromisoformat(str(entry[3]))
    if not present:
        return {"status": "removed", "mechanical_result": "remove_entry"}
    if today > expires:
        return {"status": "expired",
                "mechanical_result": "mechanical_expiry"}
    return {"status": "active", "mechanical_result": "pending"}


def evaluate_epoch_sunset(
    entry: Sequence[object], *, current_epoch: int, present: bool,
) -> dict[str, str]:
    """Project the existing one-epoch grace rule."""
    introduced = int(entry[3])
    if not present:
        return {"status": "removed", "mechanical_result": "remove_entry"}
    if current_epoch > introduced:
        return {"status": "expired",
                "mechanical_result": "mechanical_expiry"}
    return {"status": "active", "mechanical_result": "pending"}


def classify_dependency(source: str, dependency: str) -> dict[str, object]:
    """Classify only the relationship declared by the half-life promise.

    The inverse view-to-artifact direction is explicitly allowed by the
    promise.  Everything else is undeclared and therefore unknown, never an
    implicit permission.  A forbidden observation is advisory evidence; the
    architecture contract is not a Mission gate.
    """
    target = architecture_half_life.TARGET_MODULE.removesuffix(".py") \
        .replace("/", ".")
    forbidden = tuple(architecture_half_life.FORBIDDEN_PREFIXES)
    relation = UNKNOWN
    if source == target and any(
            dependency == prefix or dependency.startswith(prefix + ".")
            for prefix in forbidden):
        relation = "forbidden"
    elif dependency == target and any(
            source == prefix or source.startswith(prefix + ".")
            for prefix in forbidden):
        relation = "allowed"
    return {
        "source": source,
        "dependency": dependency,
        "classification": relation,
        "authority": ADVISORY,
        "source_authority": {
            "path": "agentos/architecture_half_life.py", "symbol": "PROMISE"},
        "grants_mission_authority": False,
    }


def _dependency_findings(root: Path) -> list[dict[str, object]]:
    target = root / architecture_half_life.TARGET_MODULE
    try:
        evaluated = architecture_half_life.evaluate_promise(
            target.read_text(encoding="utf-8"))
    except OSError:
        return []
    return [{
        **dict(item), "classification": "forbidden",
        "authority": ADVISORY, "grants_mission_authority": False,
    } for item in evaluated.get("violations", [])]


def _invariant_projection() -> dict[str, object]:
    return {
        "registry_digest": content_digest(_jsonable(invariants.INVARIANTS)),
        "entries": [{
            "id": item.id, "title": item.title,
            "components": list(item.components),
        } for item in invariants.INVARIANTS],
    }


def build_architecture_projection(
    repo_root: str | Path, binding: Mapping[str, object], *,
    today: _datetime.date | None = None, current_epoch: int | None = None,
) -> dict[str, object]:
    """Build the current contract after exact repository-binding validation."""
    root = Path(repo_root).resolve()
    observed = require_current_binding(root, binding)
    bound = {**observed, "binding_digest": content_digest(observed)}
    guarded = policy.REGISTRY["workflow.guarded_paths"].default
    proof = static_facts.proof_manifest_facts(root.as_posix())
    _validate_authority_shapes(guarded, proof)
    module_map = load_architecture_module_map(root)
    facts = [
        _fact("policy.floor_modules", "protected_surfaces",
              policy.FLOOR_MODULES, path="agentos/policy.py",
              symbol="FLOOR_MODULES"),
        _fact("policy.agent_instruction_paths", "protected_surfaces",
              policy.AGENT_INSTRUCTION_PATHS, path="agentos/policy.py",
              symbol="AGENT_INSTRUCTION_PATHS"),
        _fact("policy.workflow_guarded_paths", "protected_surfaces",
              guarded, path="agentos/policy.py",
              symbol='REGISTRY["workflow.guarded_paths"].default'),
        _fact("admission.protected_prefixes", "protected_surfaces",
              AdmissionController.PROTECTED_ADMISSION_PREFIXES,
              path="agentos/admission.py",
              symbol="AdmissionController.PROTECTED_ADMISSION_PREFIXES"),
        _fact("invariants.registry", "protected_surfaces",
              _invariant_projection(), path="agentos/invariants.py",
              symbol="INVARIANTS"),
        _fact("architecture.dependency_direction", "dependency_rules",
              architecture_half_life.PROMISE,
              path="agentos/architecture_half_life.py", symbol="PROMISE",
              authority=ADVISORY),
        _fact("architecture.sunsets", "exception_mechanism",
              _sunset_projection(
                  root, today=today or _datetime.date.today(),
                  current_epoch=(mission.CURRENT_GRAPH_EPOCH
                                 if current_epoch is None else current_epoch)),
              path="agentos/sunsets.py", symbol="SUNSETS,EPOCH_SUNSETS",
              authority=ADVISORY),
        _fact("manifest.artifact_policy", "generated_source_policy",
              manifest.artifact_policy(), path="agentos/manifest.py",
              symbol="artifact_policy"),
        _fact("static.proof_sources", "static_fact_catalogs",
              {"source_files": proof["source_files"],
               "provenance_bound": proof["provenance_bound"]},
              path=static_facts.PROOF_MANIFEST, symbol="source_files,captures",
              authority=ADVISORY),
        _fact("static.gate_modules", "static_fact_catalogs", {
            "registered_catalog_digest": content_digest(_jsonable(
                static_facts.gate_registered_modules(root.as_posix()))),
            "registered_module_count": len(
                static_facts.gate_registered_modules(root.as_posix()) or ()),
            "gate_only_catalog_digest": content_digest(_jsonable(
                static_facts.gate_only_modules(root.as_posix()))),
            "gate_only_module_count": len(
                static_facts.gate_only_modules(root.as_posix()) or ()),
            "canonical_lane_count": static_facts.gate_manifest_lane_count(
                root.as_posix()),
            "shard_count": static_facts.gate_shard_count(root.as_posix()),
        }, path=static_facts.GATE_MANIFEST,
            symbol="canonical_lanes,hermetic_modules", authority=ADVISORY),
        _fact("static.structure_ratchet", "static_fact_catalogs", {
            "catalog_digest": content_digest(
                static_facts.load_slopcheck_baselines(root.as_posix())),
            "catalog_path": static_facts.SLOPCHECK_BASELINES,
        },
              path=static_facts.SLOPCHECK_BASELINES, symbol="catalog",
              authority=ADVISORY),
        *_module_map_facts(module_map),
    ]
    projection: dict[str, object] = {
        "schema": SCHEMA,
        "binding": bound,
        "facts": sorted(facts, key=lambda item: str(item["id"])),
        "dependency_findings": _dependency_findings(root),
        "module_map": {
            "schema": module_map["schema"],
            "version": module_map["version"],
            "digest": module_map["digest"],
            "module_count": module_map["module_count"],
            "known_count": module_map["known_count"],
            "unknown_count": module_map["unknown_count"],
        },
        "semantics": {
            "undeclared_relationship": UNKNOWN,
            "inferred_dependency_authority": ADVISORY,
            "unknown_grants_permission": False,
            "projection_grants_mission_authority": False,
        },
    }
    projection["projection_digest"] = content_digest(projection)
    return projection


# Clear aliases for callers that use contract/projection terminology.
architecture_projection = build_architecture_projection
load_architecture_contract = build_architecture_projection


PROJECTION_EVIDENCE_KIND = "architecture_projection"


def _projection_digest(projection: Mapping[str, object]) -> str:
    digest = projection.get("projection_digest")
    return str(digest) if digest else content_digest(dict(projection))


def _find_stored_projection(graph, digest: str):
    filters = {"kind": PROJECTION_EVIDENCE_KIND, "projection_digest": digest}
    try:
        from .storage.node_reads import select
        found = select(graph, "Evidence", payload=filters, limit=1)
    except Exception:
        found = [node for node in graph.iter_type("Evidence")
                 if all(node.payload.get(key) == value
                        for key, value in filters.items())]
    return found[0] if found else None


def store_projection(graph, projection: Mapping[str, object] | None) -> dict | None:
    """Record one projection per digest and return the small reference.

    A projection is ~578 KB and identical for every mission planned on the
    same repository state; copying it into each Mission and Conversation
    payload made 152 Missions carry 35.6 MB (2026-09-15). The Evidence node
    holds the full document once; payloads carry the digest and the node id.
    """
    if (not isinstance(projection, Mapping) or graph is None
            or not callable(getattr(graph, "put_node", None))):
        return None
    digest = _projection_digest(projection)
    node = _find_stored_projection(graph, digest)
    if node is None:
        node = graph.put_node("Evidence", {
            "kind": PROJECTION_EVIDENCE_KIND, "projection_digest": digest,
            "schema": projection.get("schema"),
            # The stored copy must be the digested content: _jsonable sorts
            # every list, which reordered the id-sorted facts, so each
            # resolved projection failed require_projection_binding and the
            # evidence pack omitted every review lens (2026-11-25).
            "projection": json.loads(canonical_json(dict(projection))),
        }, {"creator": "agentos"})
    return {"stored": "by_digest", "projection_digest": digest,
            "evidence_id": node.id, "schema": projection.get("schema")}


def resolve_projection(graph, value: object) -> dict | None:
    """The full projection behind a stored reference; a full projection passes
    through unchanged so payloads written before the reference still read."""
    if not isinstance(value, Mapping):
        return None
    if value.get("stored") != "by_digest":
        return dict(value)
    if graph is None:
        return None
    node = graph.get(str(value.get("evidence_id") or ""))
    if node is None or node.type != "Evidence":
        return None
    projection = node.payload.get("projection")
    if (not isinstance(projection, Mapping)
            or node.payload.get("projection_digest") != value.get("projection_digest")):
        return None
    return dict(projection)


if __name__ == "__main__":
    import sys
    if sys.argv[1:] != ["--write-module-map"]:
        print("usage: python3 -m agentos.architecture_contract --write-module-map")
        raise SystemExit(64)
    for line in regenerate_module_map(Path(__file__).resolve().parent.parent):
        print(line + (": replace its unknown fields" if line.startswith("added") else ""))
