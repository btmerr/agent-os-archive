#!/usr/bin/env python3
"""Inspect reviewed file purposes and their source bindings without running proofs.

Module meaning stays in architecture_modules.json; feature labels stay in the
feature registry. This tool only reads tracked files and compares the review's
bindings. Matching bytes do not establish semantic correctness or live proof.
The index selects reviewed shards; the original pilot remains an explicit input.
"""

from __future__ import annotations

import sys

# Direct scripts must not expose tools/operator.py as stdlib operator.
if __package__ in (None, "") and not sys.flags.safe_path:
    sys.path.pop(0)

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import subprocess

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agentos.feature_registry import FEATURES, claims  # noqa: E402
from agentos.impact_map import module_map  # noqa: E402

SCHEMA = "agentos.file-purpose-pilot.v1"
CATALOG = "corpus/research/repo-audit-pilot/file-purpose-catalog.v1.json"
INDEX = "corpus/research/repo-audit-pilot/batches/inventory.v1.json"
MODULES = "agentos/architecture_modules.json"
MAX_RECORDS = 100
MAX_PATHS = 10
MAX_REFERENCES = 100
MAX_TEXT_RELATIONSHIPS = 6
MAX_TEXT_LIMITS = 4
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_FILE_BYTES = 16 * 1024 * 1024
KINDS = {"module", "tool", "test", "data", "reference", "procedure", "asset"}
BASE_FIELDS = {"path", "kind", "lifecycle", "meaning_source", "supporting_role",
               "supporting_features", "relationships", "evidence", "limits", "review"}
MEANING_FIELDS = {"purpose", "owner", "proofs"}


class CatalogError(ValueError):
    """The catalog or inspection inputs cannot be interpreted safely."""


def _object(value, fields, label):
    if not isinstance(value, dict) or set(value) != set(fields):
        raise CatalogError(f"{label}: expected fields {', '.join(sorted(fields))}")


def _text(value, label):
    if not isinstance(value, str) or not value.strip() or len(value) > 4096:
        raise CatalogError(f"{label}: expected nonblank text of at most 4096 characters")


def _path(value, label):
    _text(value, label)
    parts = PurePosixPath(value).parts
    if (len(value) > 512 or "\\" in value or any(ord(c) < 32 for c in value)
            or not parts or value.startswith("/") or any(p in (".", "..", "") for p in value.split("/"))):
        raise CatalogError(f"{label}: expected a repository-relative path without traversal")
    return value


def _list(value, label, limit=MAX_REFERENCES):
    if not isinstance(value, list) or len(value) > limit:
        raise CatalogError(f"{label}: expected a list with at most {limit} entries")


def _digest(value, label):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise CatalogError(f"{label}: expected a lowercase SHA256 digest")


def _meaning(value):
    _object(value, MEANING_FIELDS, "meaning")
    for field in ("purpose", "owner"):
        _text(value[field], f"meaning.{field}")
        if value[field].strip().lower() in {"unknown", "unspecified", "tbd", "todo"}:
            raise CatalogError(f"meaning.{field}: unknown meaning is not a reviewed value")
    _list(value["proofs"], "meaning.proofs")
    if any(not isinstance(p, str) or not re.fullmatch(r"test_\w+", p) for p in value["proofs"]):
        raise CatalogError("meaning.proofs: expected test module names without tests. prefix")
    if len(set(value["proofs"])) != len(value["proofs"]):
        raise CatalogError("meaning.proofs: duplicate test module")
    return value


def meaning_sha256(meaning):
    """Fingerprint only resolved purpose, owner and sorted proof module names."""
    _meaning(meaning)
    value = {**meaning, "proofs": sorted(meaning["proofs"])}
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def _regular(path):
    """Refuse links in any path component without following their targets."""
    for component in reversed((path, *path.parents)):
        try:
            mode = component.lstat().st_mode
        except FileNotFoundError:
            return "missing"
        except OSError:
            return "unreadable"
        if stat.S_ISLNK(mode):
            return "symlink"
        if component == path and not stat.S_ISREG(mode):
            return "nonregular"
        if component != path and not stat.S_ISDIR(mode):
            return "nonregular"
    return "regular"


def _read_json(path):
    condition = _regular(path)
    if condition != "regular":
        raise CatalogError(f"{path}: {condition}; a regular JSON file is required")
    try:
        with path.open("rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            raise CatalogError(f"{path}: JSON exceeds {MAX_JSON_BYTES} bytes")
        return json.loads(raw)
    except (OSError, ValueError, UnicodeError) as exc:
        raise CatalogError(f"{path}: cannot read JSON: {exc}") from exc


def _catalog_path(root, catalog_path):
    root = Path(root).resolve()
    path = Path(catalog_path) if catalog_path is not None else Path(CATALOG)
    if not path.is_absolute():
        _path(path.as_posix(), "catalog path")
        return root / path
    if path.is_relative_to(root):
        return path
    # A diagnostic catalog can use a host alias such as macOS /tmp. Refuse
    # the catalog itself if it is a link; repository references stay bounded
    # beneath the canonical root and refuse links in every child component.
    return path.parent.resolve() / path.name


def load_catalog(root, catalog_path=None):
    """Read bounded top-level JSON; inspect collects record-local diagnostics."""
    path = _catalog_path(root, catalog_path)
    data = _read_json(path)
    _object(data, {"schema", "reviewed_base_commit", "scope_note", "records"}, "catalog")
    if data["schema"] != SCHEMA:
        raise CatalogError(f"catalog: unsupported schema {data['schema']!r}")
    if not isinstance(data["reviewed_base_commit"], str) or not re.fullmatch(
            r"(?:[0-9a-f]{40}|[0-9a-f]{64})", data["reviewed_base_commit"]):
        raise CatalogError("catalog.reviewed_base_commit: expected a full Git commit id")
    _text(data["scope_note"], "catalog.scope_note")
    _list(data["records"], "catalog.records", MAX_RECORDS)
    return data


def _validate_record(record):
    source = record.get("meaning_source") if isinstance(record, dict) else None
    if source not in ("architecture_modules", "catalog"):
        raise CatalogError("record.meaning_source: expected architecture_modules or catalog")
    _object(record, BASE_FIELDS | (MEANING_FIELDS if source == "catalog" else set()), "record")
    _path(record["path"], "record.path")
    if not isinstance(record["kind"], str) or record["kind"] not in KINDS:
        raise CatalogError(f"{record['path']}: unsupported kind")
    for field in ("lifecycle", "supporting_role"):
        _text(record[field], field)
    for field in ("supporting_features", "relationships", "evidence", "limits"):
        _list(record[field], field)
    for name in record["supporting_features"]:
        if not isinstance(name, str) or not re.fullmatch(r"FEAT-\d{3}", name):
            raise CatalogError("supporting_features: expected FEAT-NNN ids")
    if len(set(record["supporting_features"])) != len(record["supporting_features"]):
        raise CatalogError("supporting_features: duplicate feature id")
    for field, keys in (("relationships", {"type", "path", "note"}),
                        ("evidence", {"path", "symbol", "note"})):
        for reference in record[field]:
            _object(reference, keys, field)
            _path(reference["path"], f"{field}.path")
            for key in keys - {"path"}:
                _text(reference[key], f"{field}.{key}")
    for limit in record["limits"]:
        _text(limit, "limits")
    if source == "catalog":
        _meaning({key: record[key] for key in MEANING_FIELDS})
    review = record["review"]
    _object(review, {"content_sha256", "meaning_sha256", "evidence_sha256"}, "review")
    for field in ("content_sha256", "meaning_sha256"):
        _digest(review[field], f"review.{field}")
    hashes = review["evidence_sha256"]
    if not isinstance(hashes, dict) or len(hashes) > MAX_REFERENCES:
        raise CatalogError("review.evidence_sha256: expected a bounded path-to-digest object")
    evidence_paths = {ref["path"] for ref in record["evidence"]}
    covered = {record["path"]} | ({MODULES} if source == "architecture_modules" else set())
    if not evidence_paths - covered <= set(hashes) or set(hashes) - evidence_paths:
        raise CatalogError("review.evidence_sha256: bind every evidence path; no unrelated hash keys")
    if source == "architecture_modules" and MODULES in hashes:
        raise CatalogError("review.evidence_sha256: bind the selected module meaning, not the whole module map")
    for path, digest in hashes.items():
        _path(path, "review.evidence_sha256 path")
        _digest(digest, f"review.evidence_sha256[{path}]")


def _tracked(root):
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(root),
             "ls-files", "--cached", "-z"], stdin=subprocess.DEVNULL,
            capture_output=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise CatalogError(f"tracked inventory unavailable: {exc}") from exc
    return set(os.fsdecode(result.stdout).split("\0")) - {""}


class _Files:
    def __init__(self, root, tracked):
        self.root, self.tracked, self.cache = root, tracked, {}
        self.hashed = set()

    def read(self, path, *, hash_content=True):
        if path not in self.cache:
            target = self.root / path
            condition = _regular(target)
            if condition == "regular" and path not in self.tracked:
                condition = "untracked"
            self.cache[path] = {"state": condition, "sha256": None}
        if hash_content and self.cache[path]["state"] == "regular" and path not in self.hashed:
            target, condition = self.root / path, "regular"
            digest = None
            try:
                if target.stat().st_size > MAX_FILE_BYTES:
                    condition = "oversized"
                else:
                    with target.open("rb") as handle:
                        digest = hashlib.file_digest(handle, "sha256").hexdigest()
            except OSError:
                condition = "unreadable"
            self.cache[path] = {"state": condition, "sha256": digest}
            self.hashed.add(path)
        return self.cache[path]


def _resolved(record, modules):
    if record["meaning_source"] == "catalog":
        if record["path"] in modules:
            raise CatalogError(f"{record['path']}: mapped modules must resolve meaning from architecture_modules")
        return {key: record[key] for key in MEANING_FIELDS}
    module = modules.get(record["path"], {})
    return {"purpose": module.get("purpose"), "owner": module.get("domain_owner"),
            "proofs": module.get("focused_test_modules")}


def _record_index(data, modules, feature_ids, catalog_reference):
    """Keep usable rows; every ambiguous or invalid named row stays unavailable."""
    records, unavailable, diagnostics, seen = {}, {}, [], set()
    for index, record in enumerate(data["records"], 1):
        path = None

        def diagnose(code, detail):
            diagnostic = {"code": code, "path": catalog_reference, "record_index": index,
                          "record_path": path, "detail": detail}
            diagnostics.append(diagnostic)
            if path is not None:
                unavailable.setdefault(path, []).append(diagnostic)
                records.pop(path, None)

        try:
            path = _path(record.get("path") if isinstance(record, dict) else None, f"record[{index}].path")
        except CatalogError as exc:
            diagnose("invalid_record", str(exc))
            continue
        if path in seen:
            diagnose("duplicate_record", f"Duplicate path {path}; no copy was selected.")
        seen.add(path)
        try:
            _validate_record(record)
            unknown = set(record["supporting_features"]) - feature_ids
            if unknown:
                raise CatalogError(f"unknown supporting features {sorted(unknown)}")
            if record["meaning_source"] == "catalog" and path in modules:
                raise CatalogError("mapped modules must resolve meaning from architecture_modules")
        except CatalogError as exc:
            diagnose("invalid_record", str(exc))
            continue
        if path not in unavailable:
            records[path] = record
    return records, unavailable, diagnostics


def _feature_links(record, features, catalog_reference):
    rows, path = [], record["path"]
    for feature in features:
        registry_ref = f"agentos/feature_registry.py:FEATURES[{feature.id}]"
        relations = []
        for field, matches in (
                ("modules", bool(claims(feature, [path]))),
                ("tests", path in {f"tests/{name}.py" for name in feature.tests}),
                ("docs", path in feature.docs), ("runbooks", path in feature.runbooks)):
            if matches:
                relations.append({"type": f"registry_{field}", "source": f"{registry_ref}.{field}"})
        if feature.id in record["supporting_features"]:
            relations.append({"type": "catalog_supporting_feature",
                              "source": f"{catalog_reference}:records[path={path}].supporting_features"})
        if relations:
            rows.append({"id": feature.id, "title": feature.title, "owner": feature.owner,
                         "label_source": registry_ref, "relationships": relations})
    return rows


def _inspect_record(record, modules, features, files, catalog_reference):
    path, review = record["path"], record["review"]
    meaning = _resolved(record, modules)
    reasons, bindings = [], {}
    source_ref = {"path": MODULES if record["meaning_source"] == "architecture_modules" else catalog_reference,
                  "symbol": f"modules[path={path}]" if record["meaning_source"] == "architecture_modules"
                  else f"records[path={path}]"}

    def bind(label, target, expected):
        observed = files.read(target)
        bindings[label] = {"path": target, "expected_sha256": expected, **observed}
        if observed["state"] != "regular":
            reasons.append({"code": f"{label.split(':')[0]}_{observed['state']}", "path": target,
                            "detail": f"Cannot inspect {target}: {observed['state']}."})
        elif observed["sha256"] != expected:
            reasons.append({"code": f"{label.split(':')[0]}_changed", "path": target,
                            "detail": "Content differs from the reviewed digest."})

    bind("source", path, review["content_sha256"])
    try:
        fingerprint = meaning_sha256(meaning)
    except CatalogError as exc:
        fingerprint = None
        reasons.append({"code": "meaning_unknown", "path": source_ref["path"], "detail": str(exc)})
    bindings["meaning"] = {"source": source_ref, "expected_sha256": review["meaning_sha256"],
                           "observed_sha256": fingerprint}
    if fingerprint is not None and fingerprint != review["meaning_sha256"]:
        reasons.append({"code": "meaning_changed", "path": source_ref["path"],
                        "detail": "Resolved purpose, owner or proof modules differ from the review."})
    for target, digest in review["evidence_sha256"].items():
        bind(f"evidence:{target}", target, digest)
    references = {ref["path"] for ref in record["relationships"] + record["evidence"]}
    if fingerprint is not None:
        references.update(f"tests/{name}.py" for name in meaning["proofs"])
    for target in sorted(references):
        observed = files.read(target, hash_content=False)
        if observed["state"] != "regular":
            reasons.append({"code": f"reference_{observed['state']}", "path": target,
                            "detail": "Relationship, evidence or proof reference is not an inspectable tracked file."})
    status = "stale" if reasons else "current"
    if files.read(path)["state"] != "regular" or fingerprint is None:
        status = "unavailable"
    if not reasons:
        reasons.append({"code": "review_bindings_match", "path": path,
                        "detail": "Reviewed source, meaning and evidence match; this is not semantic or live proof."})
    return {"path": path, "status": status, "kind": record["kind"], "lifecycle": record["lifecycle"],
            "meaning": meaning, "meaning_status": "available" if fingerprint is not None else "unavailable",
            "meaning_source": source_ref, "supporting_role": record["supporting_role"],
            "features": _feature_links(record, features, catalog_reference),
            "relationships": record["relationships"], "evidence": record["evidence"],
            "limits": record["limits"], "bindings": bindings, "reasons": reasons}


def _index_inputs(root):
    data = _read_json(root / INDEX)
    if (not isinstance(data, dict) or data.get("schema") != "agentos.file-audit-inventory.v1"
            or data.get("lookup_mode") != "indexed"):
        raise CatalogError("unsupported file-purpose inventory schema")
    _list(data.get("files"), "inventory.files", 10000)
    names = sorted({_path(str(row["review_catalog"]), "review_catalog") for row in data["files"]
                    if isinstance(row, dict) and row.get("review_catalog")})
    _list(names, "inventory catalogs", 128)
    if any("/" in name for name in names):
        raise CatalogError("inventory catalogs must be filenames beside the index")
    metadata = data.get("metadata_purposes", {})
    if not isinstance(metadata, dict) or len(metadata) > 1000:
        raise CatalogError("inventory metadata purposes must be a bounded mapping")
    for path, purpose in metadata.items():
        _path(path, "metadata path")
        if path != "CLAUDE.md" and not (path.startswith(str(PurePosixPath(INDEX).parent) + "/")
                                       and PurePosixPath(path).suffix in {".json", ".md"}):
            raise CatalogError("metadata declarations are limited to audit bookkeeping and CLAUDE.md")
        _text(purpose, "metadata purpose")
    return data, [str(PurePosixPath(INDEX).parent / name) for name in names], metadata


def _metadata_record(root, path, purpose, files):
    observed = files.read(path)
    status = "declared" if observed["state"] == "regular" else "unavailable"
    if path == "CLAUDE.md":
        try:
            target = os.readlink(root / path)
        except OSError:
            target = None
        alias = (path in files.tracked and observed["state"] == "symlink" and target == "AGENTS.md"
                 and files.read("AGENTS.md")["state"] == "regular")
        status = "alias" if alias else "unavailable"
    return {"path": path, "status": status, "kind": "reference", "lifecycle": "audit metadata or instruction alias",
            "meaning": {"purpose": purpose, "owner": "repository knowledge", "proofs": []},
            "meaning_status": "available", "meaning_source": {"path": INDEX, "symbol": f"metadata_purposes[{path}]"},
            "supporting_role": purpose, "features": [], "relationships": [], "evidence": [],
            "limits": ["Metadata purposes are explicit declarations, without circular self-hash review claims."],
            "bindings": {"observation": observed}, "reasons": [{"code": "metadata_declaration", "path": INDEX,
                "detail": "Purpose is declared by the inventory; this is not a reviewed-byte or behavioral verdict."}]}


def inspect_index(root, paths, features):
    index, catalogs, metadata = _index_inputs(root)
    rows, selected, diagnostics, baselines = {}, set(metadata), [], []
    for catalog in catalogs:
        try:
            result = inspect(root, paths, features=features, catalog_path=catalog)
        except CatalogError as exc:
            diagnostics.append({"code": "catalog_unavailable", "path": catalog, "record_index": 0,
                                "record_path": None, "detail": str(exc)})
            continue
        if not paths or set(paths) & set(result["selected_paths"]):
            baselines.append({"path": catalog, "commit": result["reviewed_base_commit"]})
        selected.update(result["selected_paths"])
        diagnostics.extend(result["catalog_diagnostics"])
        for row in result["records"]:
            if row["path"] in metadata:
                continue
            if row["status"] == "out_of_scope":
                continue
            if row["path"] in rows:
                diagnostic = {"code": "duplicate_record", "path": catalog, "record_index": 0,
                              "record_path": row["path"], "detail": "Path appears in more than one indexed shard."}
                diagnostics.append(diagnostic)
                row = {"path": row["path"], "status": "unavailable", "reasons": [diagnostic]}
            rows[row["path"]] = row
    requested = sorted(selected) if paths is None else list(dict.fromkeys(paths))
    visible_paths = sorted(selected) if not paths else sorted(selected & set(paths))
    files = _Files(root, _tracked(root))
    uncovered = files.tracked - selected
    if uncovered:
        diagnostics.append({"code": "coverage_gap", "path": INDEX, "record_index": 0,
                            "record_path": None, "detail": f"{len(uncovered)} tracked files have no indexed purpose; inspect uncovered_paths."})
    for path in requested:
        if path in metadata and path not in rows:
            rows[path] = _metadata_record(root, path, metadata[path], files)
    output = [rows.get(path, {"path": path, "status": "out_of_scope", "reasons": [{"code": "not_selected",
              "path": INDEX, "detail": "No usable purpose record was found; inspect catalog diagnostics."}]}) for path in requested]
    return {"schema": SCHEMA, "scope": "indexed", "scope_note": "Reviewed shards plus explicit metadata declarations; each shard retains its own review baseline.",
            "catalog": INDEX, "inspection_root": str(root), "observation": "working_tree",
            "observation_note": "Current working-tree bindings; metadata declarations do not claim reviewed content hashes.",
            "reviewed_base_commit": index.get("baseline_commit"), "reviewed_catalogs": baselines,
            "catalog_count": len(selected), "selected_count": len(visible_paths), "selected_paths": visible_paths, "records": output,
            "tracked_count": len(files.tracked), "uncovered_count": len(uncovered),
            "uncovered_paths": sorted(uncovered if not paths else uncovered & set(paths)),
            "catalog_diagnostics": diagnostics, "proof_status": "not_run; purpose coverage is not behavioral proof"}


def inspect(root, paths=None, *, features, catalog_path=None):
    """Inspect selected records. Explicit roots/features support disposable tests.

    None selects the bounded catalog; [] lists its scope without hashing its
    records. No registry Python is imported from the supplied root.
    """
    root = Path(root).resolve()
    if catalog_path is None and (root / INDEX).exists():
        index = _read_json(root / INDEX)
        if (isinstance(index, dict) and index.get("schema") == "agentos.file-audit-inventory.v1"
                and "lookup_mode" not in index):
            return inspect(root, paths, features=features, catalog_path=CATALOG)
        if paths is not None:
            _list(paths, "requested paths", MAX_PATHS)
            for path in paths:
                _path(path, "requested path")
        return inspect_index(root, paths, tuple(features))
    data = load_catalog(root, catalog_path)
    catalog_file = _catalog_path(root, catalog_path)
    catalog_reference = str(catalog_file.relative_to(root)) if catalog_file.is_relative_to(root) else str(catalog_file)
    if paths is not None:
        _list(paths, "requested paths", MAX_PATHS)
        for path in paths:
            _path(path, "requested path")
    features = tuple(features)
    ids = {feature.id for feature in features}
    if len(ids) != len(features):
        raise CatalogError("feature registry: duplicate ids")
    files = _Files(root, _tracked(root))
    if files.read(MODULES)["state"] != "regular":
        raise CatalogError(f"{MODULES}: canonical module map is {files.read(MODULES)['state']}")
    try:
        modules = module_map(root)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise CatalogError(f"canonical module map is invalid: {exc}") from exc
    records, unavailable, diagnostics = _record_index(data, modules, ids, catalog_reference)
    selected_paths = sorted(records.keys() | unavailable.keys())
    requested = selected_paths if paths is None else list(dict.fromkeys(paths))
    rows = []
    for path in requested:
        if path in unavailable:
            rows.append({"path": path, "status": "unavailable", "reasons": unavailable[path]})
        elif path in records:
            rows.append(_inspect_record(records[path], modules, features, files, catalog_reference))
        else:
            rows.append({"path": path, "status": "out_of_scope", "reasons": [{"code": "not_selected",
                         "path": catalog_reference, "detail": "This partial pilot has no reviewed record for this path; repository existence is not assessed."}]})
    return {"schema": SCHEMA, "scope": "partial", "scope_note": data["scope_note"], "catalog": catalog_reference,
            "inspection_root": str(root), "observation": "working_tree",
            "observation_note": "Local working-tree files are read during inspection; reviewed_base_commit identifies the review baseline.",
            "reviewed_base_commit": data["reviewed_base_commit"], "selected_count": len(selected_paths),
            "selected_paths": selected_paths, "records": rows, "catalog_diagnostics": diagnostics,
            "proof_status": "not_run; digests and reference existence do not establish semantic correctness"}


def main(argv=None, *, root=ROOT, features=FEATURES):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("paths", nargs="*", help="up to ten repository-relative paths")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--list", action="store_true", help="list the selected partial scope")
    modes.add_argument("--check", action="store_true", help="inspect all selected bindings; stale records still exit zero")
    parser.add_argument("--json", action="store_true", help="emit structured reasons and source references")
    parser.add_argument("--catalog", type=Path, help="read an alternate JSON catalog for diagnostics")
    args = parser.parse_args(argv)
    if len(args.paths) > MAX_PATHS or ((args.list or args.check) and args.paths):
        parser.error("use up to ten paths, or --list, or --check")
    if not args.paths and not args.list and not args.check:
        parser.error("provide paths, --list or --check")
    try:
        result = inspect(root, [] if args.list else None if args.check else args.paths,
                         features=features, catalog_path=args.catalog)
    except CatalogError as exc:
        if args.json:
            print(json.dumps({"schema": SCHEMA, "scope": "partial", "error": str(exc)}))
        else:
            print(f"file-purpose inspection unavailable: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"Working-tree observation: {result['inspection_root']}")
        print(f"File-purpose scope {result['scope']}: {result['selected_count']} selected files. Review baseline: {result['reviewed_base_commit']}. Proofs were not run.")
        if result["catalog_diagnostics"]:
            print(f"Catalog diagnostics: {len(result['catalog_diagnostics'])}. Unaffected records remain available.")
            for diagnostic in result["catalog_diagnostics"]:
                location = diagnostic["record_path"] or f"record {diagnostic['record_index']} (no valid path)"
                print(f"  {diagnostic['code']}: {location}: {diagnostic['detail']} [{diagnostic['path']}]")
        if args.list:
            print("\n".join(result["selected_paths"]))
        for row in result["records"]:
            print(f"{row['path']}: {row['status']}")
            if "meaning" in row and not args.check:
                print(f"  Purpose: {row['meaning']['purpose']}")
                print(f"  Owner: {row['meaning']['owner']}; meaning: {row['meaning_source']['path']}:{row['meaning_source']['symbol']}")
                print(f"  Role: {row['supporting_role']}")
                proofs = (", ".join(row["meaning"]["proofs"]) or "none recorded"
                          if row["meaning_status"] == "available" else "unavailable")
                print(f"  Proof references (not run): {proofs}")
                for feature in row["features"]:
                    associations = ", ".join(link["type"] for link in feature["relationships"])
                    print(f"  Feature: {feature['id']} {feature['title']} ({associations}) [{feature['label_source']}]")
                for relation in row["relationships"][:MAX_TEXT_RELATIONSHIPS]:
                    print(f"  Relationship: {relation['type']} {relation['path']} — {relation['note']}")
                omitted = len(row["relationships"]) - MAX_TEXT_RELATIONSHIPS
                if omitted > 0:
                    print(f"  {omitted} relationships omitted; use --json to see all relationships.")
                for limit in row["limits"][:MAX_TEXT_LIMITS]:
                    print(f"  Limit: {limit}")
                omitted = len(row["limits"]) - MAX_TEXT_LIMITS
                if omitted > 0:
                    print(f"  {omitted} limits omitted; use --json to see all limits.")
            for reason in row["reasons"]:
                print(f"  {reason['code']}: {reason['detail']} [{reason['path']}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
