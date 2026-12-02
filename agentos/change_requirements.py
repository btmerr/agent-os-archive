"""Bounded, advisory change requirements from reviewed file-purpose records.

Read the manifest's committed trees, never candidate Python or mutable files.
Relations expand one hop from changed files; they do not form another proof
selector. Base facts survive candidate removals. Stages describe future review
or live evidence only: this adapter neither runs proof nor closes obligations.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re

from .git_inspection import READ_ONLY_CONFIG, READ_ONLY_ENV, capture
from .proof_stages import placement

SCHEMA = "agentos.change-requirements.v1"
CATALOG = "corpus/research/repo-audit-pilot/file-purpose-catalog.v1.json"
INDEX = "corpus/research/repo-audit-pilot/batches/inventory.v1.json"
MODULE_MAP = "agentos/architecture_modules.json"
MAX_RECORDS = 100
MAX_REFERENCES = 100
MAX_RELATIONS = 512
MAX_REQUIREMENTS = 256
MAX_CHANGED_PATHS = 128
MAX_BLOBS = 256
MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_TOTAL_BYTES = 32 * 1024 * 1024

# Each tuple is (policy, reverse). Normalize to provider -> consumer. Broad
# navigation links deliberately carry no generator, schema or runtime meaning.
RELATIONS = {
    "imports": ("dependency", True), "direct_source_relationship": ("review", True),
    "calls": ("dependency", True), "called_by": ("dependency", False),
    "reads": ("dependency", True), "read_by": ("dependency", False),
    "loads": ("dependency", True), "loaded_by": ("dependency", False),
    "tests": ("proof", True), "tested_by": ("proof", False),
    "documents": ("documentation", True), "documented_by": ("documentation", False),
    "generates": ("generation", False), "generated_by": ("generation", True),
    "generation_input": ("generation", False),
    "schema": ("schema", False), "reads_schema": ("schema", True),
    "writes_schema": ("schema", True),
    "runtime_resource": ("runtime", False), "runtime_depends_on": ("runtime", True),
    "schedules": ("runtime", False), "scheduled_by": ("runtime", True),
    "uses": ("review", True), "used_by": ("review", False),
    "registered_by": ("reference", True), "registers": ("reference", False),
}
ACTIONS = {"dependency": "review_compatibility", "proof": "verify_behavior",
           "documentation": "review_documentation", "generation": "verify_generated_outputs",
           "schema": "verify_schema_compatibility", "runtime": "verify_runtime_operation",
           "review": "review_relation", "reference": "review_relation"}
COMPLETION = {
    "review_purpose": "Review the affected purpose and lifecycle; preserve wording when responsibility is unchanged.",
    "review_compatibility": "Review the direct consumer against the changed dependency and cite applicable existing proof or compatible unchanged behavior.",
    "verify_behavior": "Cite the existing proof result at its required stage, or reviewed replacement coverage; a listed test is not a pass.",
    "review_documentation": "Confirm the affected claims, links and executable examples against their sources; explanatory prose alone needs no runtime proof.",
    "verify_generated_outputs": "Show regenerated output and consumer compatibility, or demonstrate that the declared output remains correct unchanged.",
    "verify_schema_compatibility": "Review producers, readers and retained-data compatibility using named fixtures or an existing migration/restore proof.",
    "verify_runtime_operation": "Observe the declared placement, access, output and continuing health on the applicable deployed host; local metadata cannot close this advice.",
    "review_relation": "Confirm this direct relation and its affected references. Its prose does not authorize execution or imply a stronger contract.",
    "review_metadata_retirement": "Retain the base obligation until existing review confirms retirement, replacement coverage or compatible unchanged behavior.",
    "review_evidence": "Inspect the changed or stale evidence and record the actual review; updating hashes alone is not completion.",
}


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _path(value):
    if (not isinstance(value, str) or not value or len(value) > 512
            or PurePosixPath(value).is_absolute() or "\\" in value
            or any(part in ("", ".", "..") for part in value.split("/"))
            or any(ord(char) < 32 for char in value)):
        raise ValueError("expected a repository-relative file path")
    return value


def _diagnostic(rows, code, path, detail):
    row = {"code": code, "path": path, "detail": str(detail)[:500],
           "remedy": "Inspect or repair the named declaration and rerun this advisory observation; keep existing proof requirements."}
    if row not in rows:
        rows.append(row)


class _Trees:
    """Bounded blob reads through the existing read-only Git contract."""

    def __init__(self, root):
        self.root, self.cache, self.bytes_read = Path(root), {}, 0

    def git(self, *args):
        return capture(list(args), cwd=self.root, operation="change_requirements.read",
                       stage="change_requirements", env=READ_ONLY_ENV, config=READ_ONLY_CONFIG)

    def read(self, revision, path):
        key = (revision, _path(path))
        if key in self.cache:
            return self.cache[key]
        if len(self.cache) >= MAX_BLOBS:
            raise ValueError(f"blob bound {MAX_BLOBS} exceeded")
        listing = self.git("--literal-pathspecs", "ls-tree", "-l", "-z", "--full-tree", revision, "--", path)
        if not listing:
            self.cache[key] = None
            return None
        if not listing.endswith(b"\0") or listing.count(b"\0") != 1:
            raise ValueError("incomplete or ambiguous tree observation")
        header, observed_path = listing[:-1].split(b"\t", 1)
        mode, kind, oid, size = header.split()
        if observed_path != path.encode() or mode not in (b"100644", b"100755") or kind != b"blob":
            raise ValueError("snapshot path is not a regular file")
        count = int(size)
        if count > MAX_FILE_BYTES or self.bytes_read + count > MAX_TOTAL_BYTES:
            raise ValueError("committed file or total byte bound exceeded")
        value = self.git("cat-file", "blob", oid.decode("ascii"))
        if len(value) != count:
            raise ValueError("incomplete blob observation")
        self.bytes_read += count
        self.cache[key] = value
        return value

    def sha(self, revision, path):
        value = self.read(revision, path)
        return hashlib.sha256(value).hexdigest() if value is not None else None


def _relation(kind, path, name, target):
    # Historical aliases must remain readable in base commits after the catalog
    # uses registered_by/documented_by. Structural endpoints, never explanatory
    # notes, make those spellings equivalent.
    if name == "scheduled_by" and kind == "test" and target == "tests/gate_manifest.json":
        policy, reverse = "reference", True
    elif (path, name, target) == ("tools/infra_watchdog.py", "documents", "docs/runbooks/stale-factory-report.md"):
        policy, reverse = "documentation", False
    else:
        policy, reverse = RELATIONS.get(name, ("unknown:" + name, False))
    return policy, target if reverse else path, path if reverse else target


def _fact(row, modules):
    path = _path(row.get("path"))
    if row.get("kind") not in {"module", "tool", "test", "data", "reference", "procedure", "asset"}:
        raise ValueError("unknown file kind")
    source = row.get("meaning_source")
    if source == "architecture_modules":
        value = modules.get(path, {})
        meaning = {"purpose": value.get("purpose"), "owner": value.get("domain_owner"),
                   "proofs": value.get("focused_test_modules")}
    elif source == "catalog":
        if path in modules:
            raise ValueError("mapped modules must resolve their canonical meaning")
        meaning = {key: row.get(key) for key in ("purpose", "owner", "proofs")}
    else:
        raise ValueError("unknown meaning source")
    proofs = meaning["proofs"]
    valid_proofs = (isinstance(proofs, list)
                    and all(isinstance(name, str) and re.fullmatch(r"test_\w+", name) for name in proofs))
    known = (all(isinstance(meaning[key], str) and meaning[key].strip()
                 and meaning[key].strip().lower() not in {"unknown", "unspecified", "todo", "tbd"}
                 for key in ("purpose", "owner")) and valid_proofs)
    if valid_proofs:
        meaning["proofs"] = sorted(set(proofs))
    relations = row.get("relationships", [])
    if not isinstance(relations, list) or len(relations) > MAX_REFERENCES:
        raise ValueError("relationship list is malformed or exceeds its bound")
    edges = set()
    for relation in relations:
        name, target = relation.get("type"), _path(relation.get("path"))
        if not isinstance(name, str) or not name.strip():
            raise ValueError("relation type is missing")
        edges.add(_relation(row["kind"], path, name, target))
    review = row.get("review") or {}
    if not isinstance(review, dict) or not isinstance(review.get("evidence_sha256", {}), dict):
        raise ValueError("review binding is malformed")
    evidence = review.get("evidence_sha256", {})
    if len(evidence) > MAX_REFERENCES:
        raise ValueError("evidence list exceeds its bound")
    for target in evidence:
        _path(target)
    if source == "architecture_modules" and MODULE_MAP in evidence:
        raise ValueError("bind the selected module meaning, not the whole module map")
    descriptive = {key: row.get(key, "") for key in ("lifecycle", "supporting_role")}
    if any(not isinstance(value, str) for value in descriptive.values()):
        raise ValueError("lifecycle and supporting role must be text")
    descriptive = {key: " ".join(value.split()) for key, value in descriptive.items()}
    # This required catalog field is not a Mission payload's limits object.
    if "limits" not in row:
        raise ValueError("catalog record is missing its limits field")
    limits = row["limits"]
    if not isinstance(limits, list) or len(limits) > MAX_REFERENCES or any(not isinstance(value, str) for value in limits):
        raise ValueError("limits must be a bounded text list")
    descriptive["limits"] = sorted({" ".join(value.split()) for value in limits})
    return {"path": path, "kind": row.get("kind"), "meaning": meaning, "known": known,
            "meaning_source": source, "proofs": meaning["proofs"] if valid_proofs else [],
            "edges": sorted(edges), "review": review, "evidence": evidence,
            "descriptive": descriptive,
            "semantic": [row.get("kind"), meaning, sorted(edges), sorted(evidence), descriptive]}


def _catalog_rows(trees, revision, diagnostics):
    raw_index = trees.read(revision, INDEX)
    names, metadata = [CATALOG], {}
    index = json.loads(raw_index) if raw_index is not None else None
    legacy_index = (isinstance(index, dict) and index.get("schema") == "agentos.file-audit-inventory.v1"
                    and "lookup_mode" not in index)
    if raw_index is not None and not legacy_index:
        if (not isinstance(index, dict) or index.get("schema") != "agentos.file-audit-inventory.v1"
                or index.get("lookup_mode") != "indexed"):
            raise ValueError("unsupported purpose inventory schema")
        entries = index.get("files")
        if not isinstance(entries, list) or len(entries) > 10000:
            raise ValueError("purpose inventory file bound exceeded")
        names = sorted({_path(str(row["review_catalog"])) for row in entries
                        if isinstance(row, dict) and row.get("review_catalog")})
        if len(names) > 128 or any("/" in name for name in names):
            raise ValueError("invalid indexed catalog names or count")
        names = [str(PurePosixPath(INDEX).parent / name) for name in names]
        metadata = index.get("metadata_purposes", {})
        if not isinstance(metadata, dict) or len(metadata) > 1000:
            raise ValueError("invalid metadata purpose declarations")
        for path, purpose in metadata.items():
            _path(path)
            if path != "CLAUDE.md" and not (path.startswith(str(PurePosixPath(INDEX).parent) + "/")
                                           and PurePosixPath(path).suffix in {".json", ".md"}):
                raise ValueError("metadata declarations cannot replace implementation records")
            if not isinstance(purpose, str) or not purpose.strip() or len(purpose) > 4096:
                raise ValueError("invalid metadata purpose")
    rows, available = [], False
    for name in names:
        try:
            raw = trees.read(revision, name)
            if raw is None:
                _diagnostic(diagnostics, "catalog_missing", name, f"No catalog at {revision}.")
                continue
            data = json.loads(raw)
            if data.get("schema") != "agentos.file-purpose-pilot.v1":
                raise ValueError("unsupported catalog schema")
            selected = data.get("records")
            if not isinstance(selected, list) or len(selected) > MAX_RECORDS:
                raise ValueError(f"catalog record bound {MAX_RECORDS} exceeded or malformed records")
            rows.extend((row, name) for row in selected if not isinstance(row, dict) or row.get("path") not in metadata)
            available = True
        except (ValueError, TypeError, AttributeError) as exc:
            _diagnostic(diagnostics, "catalog_unavailable", name, f"{revision}: {exc}")
    return rows, metadata, "available" if available else "missing"


def _snapshot(trees, revision, diagnostics):
    facts, invalid = {}, set()
    try:
        rows, metadata, status = _catalog_rows(trees, revision, diagnostics)
        raw_map = trees.read(revision, MODULE_MAP)
        modules = {}
        if raw_map is not None:
            for item in json.loads(raw_map).get("modules", []):
                path = item.get("path")
                if path in modules:
                    invalid.add(path)
                modules[path] = item
        seen = set()
        for row, catalog in rows:
            path = row.get("path") if isinstance(row, dict) else None
            try:
                path = _path(path)
                if path in seen or path in invalid:
                    raise ValueError("duplicate or ambiguous record")
                seen.add(path)
                facts[path] = _fact(row, modules)
                facts[path]["catalog"] = catalog
                if not facts[path]["known"]:
                    _diagnostic(diagnostics, "meaning_unknown", path, f"{revision}: purpose, owner or focused proof is unknown.")
            except (ValueError, TypeError, AttributeError) as exc:
                if isinstance(path, str):
                    facts.pop(path, None)
                    invalid.add(path)
                _diagnostic(diagnostics, "record_unavailable", path or catalog, f"{revision}: {exc}")
        return facts, invalid, status, metadata
    except (ValueError, TypeError, AttributeError) as exc:
        _diagnostic(diagnostics, "catalog_unavailable", CATALOG, f"{revision}: {exc}")
        return {}, invalid, "unavailable", {}


def _binding(trees, revision, fact, diagnostics):
    if fact is None:
        return {"status": "absent", "source": None, "meaning": None, "evidence": {}}
    path, review = fact["path"], fact["review"]
    actual = {}
    for target in sorted({path, *fact["evidence"]} - (
            {MODULE_MAP} if fact["meaning_source"] == "architecture_modules" else set())):
        try:
            actual[target] = trees.sha(revision, target)
        except (ValueError, TypeError) as exc:
            actual[target] = None
            _diagnostic(diagnostics, "binding_unavailable", target, f"{revision}: {exc}")
    evidence = {target: actual.get(target) for target in fact["evidence"] if target != MODULE_MAP
                or fact["meaning_source"] != "architecture_modules"}
    meaning = _digest(fact["meaning"]) if fact["known"] else None
    current = (actual.get(path) is not None and actual.get(path) == review.get("content_sha256")
               and meaning is not None and meaning == review.get("meaning_sha256")
               and all(value is not None and value == fact["evidence"][target] for target, value in evidence.items()))
    return {"status": "current" if current else "stale", "source": actual.get(path),
            "meaning": meaning, "evidence": evidence}


def _sources(path, snapshots, revisions):
    result = []
    for facts, revision in zip(snapshots, revisions):
        if path not in facts:
            continue
        result.append({"revision": revision, "path": facts[path].get("catalog", CATALOG), "selector": f"records[path={path}]"})
        if facts[path]["meaning_source"] == "architecture_modules":
            result.append({"revision": revision, "path": MODULE_MAP, "selector": f"modules[path={path}]"})
    return result


def _proofs(paths, snapshots):
    return sorted({name for facts in snapshots for path in paths
                   for name in facts.get(path, {}).get("proofs", [])})


def _evidence_changes(trees, revisions, before, after, diagnostics):
    """Retain unchanged base evidence even if candidate metadata removes it."""
    affected, preserved = [], []
    for path in sorted(set((before or {}).get("evidence", {})) | set((after or {}).get("evidence", {}))):
        if path == MODULE_MAP and (after or before)["meaning_source"] == "architecture_modules":
            continue
        try:
            old, new = (trees.sha(revision, path) for revision in revisions)
        except (ValueError, TypeError) as exc:
            affected.append(path)
            _diagnostic(diagnostics, "binding_unavailable", path, exc)
            continue
        if old != new or old is None:
            affected.append(path)
        elif before and old == before["evidence"].get(path):
            preserved.append(path)
    return affected, preserved


def _expected_binding_changes(before, after):
    """A changed claim about review bytes is not itself a completed review."""
    old, new = (before or {}).get("review", {}), (after or {}).get("review", {})
    old_evidence, new_evidence = old.get("evidence_sha256", {}), new.get("evidence_sha256", {})
    changed = [name for name in ("content_sha256", "meaning_sha256") if old.get(name) != new.get(name)]
    changed.extend("evidence_sha256:" + path for path in sorted(set(old_evidence) | set(new_evidence))
                   if old_evidence.get(path) != new_evidence.get(path))
    return changed


def _retained_proofs(before):
    tests = set(before["proofs"])
    for policy, _, consumer in before["edges"]:
        if policy == "proof" and re.fullmatch(r"tests/test_\w+\.py", consumer):
            tests.add(PurePosixPath(consumer).stem)
    return sorted(tests)


def _changes(manifest, diagnostics):
    changed, identity = {}, set()
    for entry in manifest.entries:
        old, new, kind = entry.get("old_path"), entry.get("new_path"), entry.get("change_kind")
        for path in {old, new} - {None, ""}:
            _path(path)
            if path in (CATALOG, MODULE_MAP) or (kind == "copied" and path == old and old != new):
                continue
            changed[path] = {"operation": kind, "old_path": old, "new_path": new}
            if kind in ("renamed", "deleted", "type_changed"):
                identity.add(path)
    if len(changed) > MAX_CHANGED_PATHS:
        _diagnostic(diagnostics, "path_bound", CATALOG, f"{len(changed)} changed paths exceed {MAX_CHANGED_PATHS}; no change requirements enumerated.")
        return {}, identity
    return changed, identity


def _add(requirements, diagnostics, action, path, trigger, sources, proofs, edge=None):
    key = _digest([action, path, edge])
    if key not in requirements and len(requirements) >= MAX_REQUIREMENTS:
        _diagnostic(diagnostics, "requirement_bound", path, f"Requirement bound {MAX_REQUIREMENTS} reached; additional coverage is unknown.")
        return
    stage, environment = placement({"required_proof_type": "live" if action == "verify_runtime_operation" else "review"})
    row = requirements.setdefault(key, {"id": key, "trigger": trigger, "path": path, "action": action,
        "source": [], "proof_refs": [], "proof_status": "not_run", "stage": stage, "environment": environment,
        "completion_evidence": {"status": "not_observed", "required": COMPLETION[action]}})
    for source in sources:
        if source not in row["source"]:
            row["source"].append(source)
    row["proof_refs"] = sorted(set(row["proof_refs"]) | set(proofs))


def _relation_requirements(snapshots, revisions, changed, identity, requirements, diagnostics):
    edges = {}
    for facts, revision in zip(snapshots, revisions):
        for origin, fact in facts.items():
            for edge in fact["edges"]:
                edges.setdefault(tuple(edge), []).append({"revision": revision, "path": fact.get("catalog", CATALOG),
                    "selector": f"records[path={origin}].relationships"})
    ordered = sorted(edge for edge in edges if set(edge[1:]) & changed.keys())
    if len(ordered) > MAX_RELATIONS:
        _diagnostic(diagnostics, "relation_bound", CATALOG, f"{len(ordered)} relations exceed {MAX_RELATIONS}; remaining one-hop coverage is unknown.")
    for edge in ordered[:MAX_RELATIONS]:
        policy, provider, consumer = edge
        touched = {provider, consumer} & changed.keys()
        if not touched:
            continue
        if policy == "dependency" and provider not in changed:
            continue
        if policy == "reference" and not touched & identity:
            continue
        if policy.startswith("unknown:"):
            _diagnostic(diagnostics, "unknown_relation", provider, policy.removeprefix("unknown:"))
            action = "review_relation"
        else:
            action = ACTIONS[policy]
        subject = provider if policy == "proof" else consumer
        # Documentation and navigation are not commands. In particular a docs
        # edit never borrows a runtime source's entire proof list.
        proof_paths = [] if policy in ("documentation", "review", "reference") else [provider, consumer]
        proofs = _proofs(proof_paths, snapshots)
        if policy == "proof" and re.fullmatch(r"tests/test_\w+\.py", consumer):
            proofs = sorted(set(proofs) | {PurePosixPath(consumer).stem})
        trigger = {**changed[sorted(touched)[0]], "relation": {"type": policy, "provider": provider, "consumer": consumer}}
        _add(requirements, diagnostics, action, subject, trigger, edges[edge], proofs, edge)


def observe(root: Path, manifest) -> dict:
    """Describe one-hop requirements without changing proof selection or verdicts."""
    revisions = (manifest.base_commit, manifest.head_commit)
    if any(not isinstance(value, str) or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", value) for value in revisions):
        raise ValueError("change requirements need the manifest's exact commit ids")
    diagnostics, requirements, records = [], {}, []
    trees = _Trees(root)
    loaded = [_snapshot(trees, revision, diagnostics) for revision in revisions]
    snapshots = tuple(value[0] for value in loaded)
    changed, identity = _changes(manifest, diagnostics)
    known = set().union(*(facts.keys() for facts in snapshots))
    metadata_paths = set().union(*(value[3] for value in loaded))
    for path in sorted(changed.keys() - known - metadata_paths):
        _diagnostic(diagnostics, "outside_pilot", path, "No reviewed purpose record; existing impact selection remains authoritative.")
    for path in sorted(metadata_paths):
        old, new = (value[3].get(path) for value in loaded)
        if path in changed or old != new:
            _add(requirements, diagnostics, "review_documentation", path,
                 changed.get(path, {"operation": "metadata_changed", "old_path": path, "new_path": path}),
                 [{"revision": revision, "path": INDEX, "selector": f"metadata_purposes[{path}]"}
                  for revision, value in zip(revisions, loaded) if path in value[3]], [])
    relevant = []
    for path in sorted(known):
        before, after = (facts.get(path) for facts in snapshots)
        evidence = set((before or {}).get("evidence", {})) | set((after or {}).get("evidence", {}))
        if (path in changed or evidence & changed.keys() or
                (before or {}).get("semantic") != (after or {}).get("semantic") or
                _expected_binding_changes(before, after)):
            relevant.append(path)
    if len(relevant) > MAX_CHANGED_PATHS:
        _diagnostic(diagnostics, "record_bound", INDEX, f"{len(relevant)} affected records exceed {MAX_CHANGED_PATHS}; remaining binding coverage is unknown.")
    relevant.sort(key=lambda path: (path not in changed, path))
    for path in relevant[:MAX_CHANGED_PATHS]:
        before, after = (facts.get(path) for facts in snapshots)
        base, head = (_binding(trees, revision, fact, diagnostics) for revision, fact in zip(revisions, (before, after)))
        affected, preserved = _evidence_changes(trees, revisions, before, after, diagnostics)
        expected_changes = _expected_binding_changes(before, after)
        semantic = (before or {}).get("semantic") != (after or {}).get("semantic")
        records.append({"path": path, "status": "affected" if path in changed or semantic or affected or expected_changes or base["source"] != head["source"] else "preserved",
                        "baseline_stale": before is not None and base["status"] != "current",
                        "base_binding": base, "head_binding": head, "affected_evidence": affected,
                        "expected_binding_changes": expected_changes,
                        "preserved_evidence": preserved, "proof_status": "not_run"})
        sources, proofs = _sources(path, snapshots, revisions), _proofs([path], snapshots)
        documentary = (after or before).get("kind") in ("procedure", "reference")
        review_proofs = [] if documentary else proofs
        trigger = changed.get(path, {"operation": "metadata_changed", "old_path": path, "new_path": path})
        if path in changed or semantic:
            _add(requirements, diagnostics, "review_documentation" if documentary else "review_purpose",
                 path, trigger, sources, review_proofs)
        removed_edges = set(before["edges"]) - set((after or {}).get("edges", [])) if before else set()
        for edge in sorted(removed_edges):
            policy, provider, consumer = edge
            _add(requirements, diagnostics, "review_metadata_retirement", path,
                 {"operation": "relation_removed", "old_path": path, "new_path": path,
                  "relation": {"type": policy, "provider": provider, "consumer": consumer}},
                 sources, _retained_proofs(before), ("retired", *edge))
        retained_limits = after["descriptive"]["limits"] if after else []
        removed_limits = sorted(set(before["descriptive"]["limits"]) - set(retained_limits)) if before else []
        removed = before and (after is None
                    or set(before["proofs"]) - set(after["proofs"])
                    or set(before["evidence"]) - set(after["evidence"]) or removed_limits)
        if removed:
            _add(requirements, diagnostics, "review_metadata_retirement", path,
                 {"operation": "metadata_removed_or_unavailable", "old_path": path, "new_path": path,
                  "removed_proof_refs": sorted(set(before["proofs"]) - set((after or {}).get("proofs", []))),
                  "removed_evidence_refs": sorted(set(before["evidence"]) - set((after or {}).get("evidence", {}))),
                  "removed_limits": removed_limits}, sources, _retained_proofs(before))
        if affected or expected_changes or ((path in changed or semantic) and (base["status"] == "stale" or head["status"] == "stale")):
            evidence_trigger = {**trigger, "expected_binding_changes": expected_changes}
            _add(requirements, diagnostics, "review_evidence", path, evidence_trigger, sources, review_proofs)
            _diagnostic(diagnostics, "review_evidence_affected", path, "Affected or stale review evidence needs inspection; hashes do not close advice.")
    _relation_requirements(snapshots, revisions, changed, identity, requirements, diagnostics)
    available = any(value[2] == "available" for value in loaded)
    status = "unavailable" if not available else "partial" if diagnostics else "available"
    return {"schema": SCHEMA, "mode": "observation", "scope": "partial", "advisory_only": True, "status": status,
            "binding": {"base_commit": revisions[0], "head_commit": revisions[1], "manifest_digest": manifest.digest},
            "traversal": "one_hop", "scope_note": "Bounded reviewed-catalog advice. Direct relations do not claim transitive impact coverage or completed proof.",
            "complete": status == "available", "proof_status": "not_run",
            "requirements": sorted(requirements.values(), key=lambda row: (row["path"], row["action"], row["id"])),
            "records": records, "diagnostics": diagnostics}
