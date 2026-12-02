"""Deterministic, base-bound static repository facts for Python projects."""

from __future__ import annotations

import ast
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import time
import tomllib
from typing import Any

from .cooccurrence import tokens_from_path
from .git_inspection import (
    READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError, capture, decode_text,
    require_object_id, require_revision,
)
from .ids import canonical_json, content_digest
from .paths import ensure_state_root


FORMAT = "agentos-repository-index"
SCHEMA_VERSION = 1
SCHEMA = f"{FORMAT}.v{SCHEMA_VERSION}"
REPOSITORY_INDEX_CACHE_BYTES = 4 * 1024 * 1024 * 1024
_CACHE_BYTES_ENV = "AGENTOS_REPOSITORY_INDEX_CACHE_BYTES"
_STAGE = "repository_index"
_BLOB_MODES = frozenset({"100644", "100755"})
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_VENDOR_PARTS = frozenset({
    "vendor", "vendored", "third_party", "third-party", "node_modules",
})
_GENERATED_PARTS = frozenset({"generated", "gen"})
_LANGUAGES = {
    ".js": "javascript", ".jsx": "javascript", ".ts": "typescript",
    ".tsx": "typescript", ".swift": "swift", ".sh": "shell",
    ".bash": "shell", ".zsh": "shell", ".java": "java",
    ".kt": "kotlin", ".rb": "ruby", ".rs": "rust", ".go": "go",
    ".c": "c", ".h": "c", ".cc": "cpp", ".cpp": "cpp",
    ".cs": "csharp", ".m": "objective-c", ".mm": "objective-cpp",
    ".scala": "scala", ".php": "php", ".lua": "lua", ".pl": "perl",
    ".ex": "elixir", ".exs": "elixir", ".dart": "dart", ".r": "r",
}
_UNSUPPORTED_BUILD_NAMES = frozenset({
    "Makefile", "CMakeLists.txt", "package.json", "Package.swift",
    "build.gradle", "build.gradle.kts", "Cargo.toml", "go.mod",
    "setup.py", "setup.cfg", "tox.ini", "requirements.txt", "Pipfile",
})


class RepositoryIndexError(RuntimeError):
    """A requested snapshot could not be proven against its Git base."""


def _git(
    repository: Path, args: list[str], *, ok_returncodes: tuple[int, ...] = (0,),
) -> bytes:
    return capture(
        args, cwd=repository, operation=f"repository_index.{args[0]}",
        stage=_STAGE, env=READ_ONLY_ENV, config=READ_ONLY_CONFIG,
        ok_returncodes=ok_returncodes,
    )


def _text(repository: Path, args: list[str]) -> str:
    return decode_text(
        _git(repository, args), operation=f"repository_index.{args[0]}",
        stage=_STAGE,
    )


def callable_fingerprints(tree: ast.Module) -> dict[str, str]:
    """Return stable AST fingerprints for module and class callables."""
    found: dict[str, str] = {}

    def visit(body: Iterable[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}.{node.name}" if prefix else node.name
                found[name] = ast.dump(node, include_attributes=False)
            elif isinstance(node, ast.ClassDef):
                name = f"{prefix}.{node.name}" if prefix else node.name
                surface = [item for item in node.body if not isinstance(
                    item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))]
                found[name] = repr((
                    [ast.dump(item, include_attributes=False) for item in node.bases],
                    [ast.dump(item, include_attributes=False) for item in node.keywords],
                    [ast.dump(item, include_attributes=False)
                     for item in node.decorator_list],
                    [ast.dump(item, include_attributes=False) for item in surface],
                ))
                visit(node.body, name)

    visit(tree.body)
    return found


def call_targets(tree: ast.AST, local_callables: set[str]) -> Counter[str]:
    """Return the deliberately bounded static call-target candidates."""
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            imported.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, ast.Import):
            imported.update(alias.asname or alias.name.split(".", 1)[0]
                            for alias in node.names)
    targets: Counter[str] = Counter()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            if (func.id.startswith("_") or func.id in local_callables
                    or func.id in imported):
                targets[func.id] += 1
        elif isinstance(func, ast.Attribute):
            root = func.value.id if isinstance(func.value, ast.Name) else ""
            if func.attr.startswith("_") or root in {"self", "cls"}:
                targets[func.attr] += 1
    return targets


def call_target_scopes(
    tree: ast.Module, local_callables: set[str],
) -> dict[str, Counter[str]]:
    """Return call-target candidates grouped by callable scope."""
    found: dict[str, Counter[str]] = {}

    def visit(body: Iterable[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}.{node.name}" if prefix else node.name
                found[name] = call_targets(node, local_callables)
            elif isinstance(node, ast.ClassDef):
                name = f"{prefix}.{node.name}" if prefix else node.name
                visit(node.body, name)

    visit(tree.body)
    return found


def referenced_symbols(source: str, symbols: Sequence[str]) -> list[str]:
    """Return symbol names statically referenced outside Python docstrings."""
    tree = ast.parse(source)
    references = set()
    docstrings = set()
    for parent in ast.walk(tree):
        body = getattr(parent, "body", None)
        if (isinstance(body, list) and body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            references.add(node.id)
        elif isinstance(node, ast.Attribute):
            references.add(node.attr)
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and id(node) not in docstrings):
            references.update(_IDENTIFIER.findall(node.value))
    return sorted(set(symbols) & references)


def _location(path: str, node: ast.AST) -> dict[str, Any]:
    return {
        "path": path, "line": getattr(node, "lineno", 1),
        "column": getattr(node, "col_offset", 0),
        "end_line": getattr(node, "end_lineno", getattr(node, "lineno", 1)),
        "end_column": getattr(node, "end_col_offset", 0),
    }


def _module_name(path: str) -> str:
    # This conversion picks a dotted Python identity; path/module search tokens
    # themselves always come from cooccurrence.tokens_from_path below.
    parts = list(PurePosixPath(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _literal_all(tree: ast.Module) -> set[str] | None:
    for node in tree.body:
        if (isinstance(node, (ast.Assign, ast.AnnAssign))
                and any(isinstance(target, ast.Name) and target.id == "__all__"
                        for target in (node.targets if isinstance(node, ast.Assign)
                                       else [node.target]))):
            try:
                value = ast.literal_eval(node.value)
            except (ValueError, TypeError):
                return None
            if isinstance(value, (list, tuple)) and all(
                    isinstance(item, str) for item in value):
                return set(value)
            return None
    return None


def _imports(path: str, module: str, tree: ast.Module) -> list[dict[str, Any]]:
    facts = []
    package = module.split(".")[:-1]
    if PurePosixPath(path).name == "__init__.py":
        package = module.split(".")
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                facts.append({
                    "consumer_module": module, "module": alias.name,
                    "name": None, "alias": alias.asname, "level": 0,
                    "location": _location(path, node),
                })
        elif isinstance(node, ast.ImportFrom):
            prefix = (package[:max(0, len(package) - max(0, node.level - 1))]
                      if node.level else [])
            imported = ".".join(prefix + ([node.module] if node.module else []))
            for alias in node.names:
                facts.append({
                    "consumer_module": module, "module": imported,
                    "name": alias.name, "alias": alias.asname,
                    "level": node.level, "location": _location(path, node),
                })
    return sorted(facts, key=lambda item: (
        item["location"]["line"], item["module"], item["name"] or ""))


def _symbols(path: str, module: str, tree: ast.Module) -> list[dict[str, Any]]:
    explicit = _literal_all(tree)
    facts = []

    def visit(body: Iterable[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qualified = f"{prefix}.{node.name}" if prefix else node.name
                kind = ("class" if isinstance(node, ast.ClassDef) else
                        "async_function" if isinstance(node, ast.AsyncFunctionDef)
                        else "function")
                public = (not prefix and
                          (node.name in explicit if explicit is not None
                           else not node.name.startswith("_")))
                facts.append({
                    "module": module, "name": node.name,
                    "qualified_name": f"{module}.{qualified}" if module else qualified,
                    "scope": prefix or None, "kind": kind, "public": public,
                    "location": _location(path, node),
                })
                if isinstance(node, ast.ClassDef):
                    visit(node.body, qualified)
            elif not prefix and isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and target.id != "__all__":
                        facts.append({
                            "module": module, "name": target.id,
                            "qualified_name": f"{module}.{target.id}",
                            "scope": None, "kind": "variable",
                            "public": (target.id in explicit if explicit is not None
                                       else not target.id.startswith("_")),
                            "location": _location(path, node),
                        })

    visit(tree.body)
    return sorted(facts, key=lambda item: item["qualified_name"])


def _python_entry(path: str, oid: str, source: str) -> dict[str, Any]:
    tree = ast.parse(source, filename=path)
    module = _module_name(path)
    symbols = _symbols(path, module, tree)
    locals_ = {item["name"] for item in symbols
               if item["kind"] in {"function", "async_function", "class"}}
    calls = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        target = None
        expression = None
        if isinstance(node.func, ast.Name):
            target = node.func.id
            expression = node.func.id
        elif isinstance(node.func, ast.Attribute):
            target = node.func.attr
            try:
                expression = ast.unparse(node.func)
            except AttributeError:  # pragma: no cover - Python < 3.9
                expression = target
        if target:
            calls.append({
                "caller_module": module, "target": target,
                "expression": expression, "location": _location(path, node),
                "candidate_kind": "local_or_import" if target in locals_ else "static_name",
            })
    docstrings = set()
    for parent in ast.walk(tree):
        body = getattr(parent, "body", None)
        if (isinstance(body, list) and body and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)):
            docstrings.add(id(body[0].value))
    references = []
    for node in ast.walk(tree):
        names: Iterable[str] = ()
        kind = "name"
        if isinstance(node, ast.Name):
            names = (node.id,)
        elif isinstance(node, ast.Attribute):
            names = (node.attr,)
            kind = "attribute"
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and id(node) not in docstrings):
            names = _IDENTIFIER.findall(node.value)
            kind = "string"
        for name in names:
            references.append({
                "module": module, "name": name, "kind": kind,
                "location": _location(path, node),
            })
    return {
        "path": path, "oid": oid, "content_digest": _source_digest(source),
        "module": module, "path_tokens": sorted(tokens_from_path(path)),
        "imports": _imports(path, module, tree), "symbols": symbols,
        "calls": sorted(calls, key=lambda item: (
            item["location"]["line"], item["target"], item["expression"])),
        "references": sorted(references, key=lambda item: (
            item["location"]["line"], item["name"], item["kind"])),
    }


def _source_digest(source: str) -> str:
    return "sha256:" + hashlib.sha256(source.encode("utf-8")).hexdigest()


def _tree_entries(repository: Path, commit: str) -> list[dict[str, str]]:
    raw = _text(repository, ["ls-tree", "-r", "-z", "--full-tree", commit])
    entries = []
    for record in raw.split("\0"):
        if not record:
            continue
        try:
            header, path = record.split("\t", 1)
            mode, kind, oid = header.split(" ", 2)
        except ValueError as exc:
            raise RepositoryIndexError(f"malformed ls-tree record: {record!r}") from exc
        require_object_id(oid, operation="repository_index.ls_tree", stage=_STAGE)
        entries.append({"path": path, "mode": mode, "type": kind, "oid": oid})
    return sorted(entries, key=lambda item: item["path"])


def _show(repository: Path, commit: str, path: str) -> str:
    return _text(repository, ["show", f"{commit}:{path}"])


def _boundary(path: str, source: str | None = None) -> str | None:
    parts = {part.lower() for part in PurePosixPath(path).parts}
    if parts & _VENDOR_PARTS:
        return "vendored"
    name = PurePosixPath(path).name.lower()
    if (parts & _GENERATED_PARTS or ".generated." in name
            or name.endswith(("_generated.py", "-generated.py"))
            or source is not None and "generated" in source[:300].lower()
            and ("do not edit" in source[:300].lower()
                 or "autogenerated" in source[:300].lower())):
        return "generated"
    return None


def _cache_root(state_root: Path | str | None) -> Path:
    root = ensure_state_root(Path(state_root) if state_root is not None else None)
    selected = root / "repository-index"
    selected.mkdir(parents=True, exist_ok=True, mode=0o700)
    return selected


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _write_json(path: Path, value: Mapping[str, Any]) -> None:
    """Write atomically through a temporary file unique to this call.

    The name once used only the process id, so two threads of one core
    writing the same entry shared it: the first rename moved it away and the
    second failed with ENOENT, which failed a Build's test-impact closure
    (Build 01M80JT8GH, 2026-11-22).
    """
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, raw = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(raw)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(canonical_json(value))
        os.chmod(temporary, 0o600)
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _touch(path: Path) -> None:
    """Refresh modification-time recency for a validated cache hit."""
    try:
        os.utime(path, None)
    except OSError:
        pass


def _effective_cache_byte_ceiling() -> int:
    raw = os.environ.get(_CACHE_BYTES_ENV)
    if raw is not None:
        try:
            parsed = int(raw)
        except ValueError:
            parsed = 0
        if parsed > 0:
            return parsed
    return REPOSITORY_INDEX_CACHE_BYTES


def _evict_lru(cache: Path, written: Path) -> None:
    """Evict least-recently-used cache entries until at or below the ceiling."""
    ceiling = _effective_cache_byte_ceiling()
    candidates: list[tuple[float, Path, int]] = []
    total = 0
    for subdirectory in ("files", "snapshots"):
        directory = cache / subdirectory
        if not directory.is_dir():
            continue
        for entry in directory.glob("*.json"):
            try:
                stat = entry.stat()
            except OSError:
                continue
            total += stat.st_size
            if entry != written:
                candidates.append((stat.st_mtime, entry, stat.st_size))
    if total <= ceiling:
        return
    candidates.sort(key=lambda item: item[0])
    evicted_count = 0
    evicted_bytes = 0
    for _, entry, size in candidates:
        if total <= ceiling:
            break
        try:
            entry.unlink()
        except OSError:
            continue
        total -= size
        evicted_count += 1
        evicted_bytes += size
    if evicted_count:
        record_path = cache / "evictions.json"
        previous = _read_json(record_path) or {}
        _write_json(record_path, {
            "count": int(previous.get("count") or 0) + evicted_count,
            "bytes": int(previous.get("bytes") or 0) + evicted_bytes,
            "last_at": time.time(),
        })


def _cached_python(
    cache: Path, path: str, oid: str, source: str,
) -> dict[str, Any]:
    source_digest = _source_digest(source)
    content_key = content_digest({
        "schema_version": SCHEMA_VERSION, "path": path, "oid": oid,
        "content_digest": source_digest,
    })
    target = cache / "files" / f"{content_key.split(':', 1)[1]}.json"
    cached = _read_json(target)
    expected = {
        "schema_version": SCHEMA_VERSION, "content_key": content_key,
        "path": path, "oid": oid, "content_digest": source_digest,
    }
    if cached and all(cached.get(key) == value for key, value in expected.items()):
        entry = cached.get("facts")
        if isinstance(entry, dict) and content_digest(entry) == cached.get("facts_digest"):
            _touch(target)
            return entry
    facts = _python_entry(path, oid, source)
    _write_json(target, {**expected, "facts": facts,
                         "facts_digest": content_digest(facts)})
    _evict_lru(cache, target)
    return facts


def _registry_facts(
    repository: Path, commit: str, paths: set[str],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    registries: dict[str, Any] = {"packaging": None, "build": None, "tests": None}
    unsupported: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    if "pyproject.toml" in paths:
        try:
            pyproject = tomllib.loads(_show(repository, commit, "pyproject.toml"))
        except (tomllib.TOMLDecodeError, UnicodeError) as exc:
            ambiguous.append({"kind": "invalid_pyproject", "path": "pyproject.toml",
                              "detail": str(exc)})
        else:
            project = pyproject.get("project") if isinstance(pyproject.get("project"), dict) else {}
            build = pyproject.get("build-system") if isinstance(
                pyproject.get("build-system"), dict) else {}
            setuptools = (pyproject.get("tool", {}).get("setuptools", {})
                          if isinstance(pyproject.get("tool"), dict) else {})
            registries["packaging"] = {
                "path": "pyproject.toml", "name": project.get("name"),
                "version": project.get("version"),
                "requires_python": project.get("requires-python"),
                "dependencies": sorted(project.get("dependencies", [])),
                "optional_dependencies": project.get("optional-dependencies", {}),
                "scripts": project.get("scripts", {}), "setuptools": setuptools,
            }
            registries["build"] = {
                "path": "pyproject.toml", "backend": build.get("build-backend"),
                "requires": sorted(build.get("requires", [])),
            }
            if build.get("build-backend") not in (None, "setuptools.build_meta"):
                unsupported.append({
                    "kind": "unsupported_build_declaration", "path": "pyproject.toml",
                    "declaration": str(build.get("build-backend")),
                    "reason": "only this repository's setuptools pyproject contract is supported",
                })
    else:
        unsupported.append({"kind": "unknown_build_registry", "path": "pyproject.toml",
                            "reason": "supported packaging registry is absent"})
    manifest_path = "tests/gate_manifest.json"
    if manifest_path in paths:
        try:
            manifest = json.loads(_show(repository, commit, manifest_path))
        except (json.JSONDecodeError, UnicodeError) as exc:
            ambiguous.append({"kind": "invalid_test_registry", "path": manifest_path,
                              "detail": str(exc)})
        else:
            lanes = manifest.get("canonical_lanes") if isinstance(manifest, dict) else None
            hermetic = manifest.get("hermetic_modules", []) if isinstance(manifest, dict) else []
            if (not isinstance(lanes, list) or any(not isinstance(lane, list)
                                                  for lane in lanes)):
                ambiguous.append({"kind": "ambiguous_test_registry", "path": manifest_path,
                                  "reason": "canonical_lanes is not a list of lists"})
            else:
                registries["tests"] = {
                    "path": manifest_path, "canonical_lanes": lanes,
                    "registered_modules": sorted({str(item) for lane in lanes
                                                  for item in lane}),
                    "hermetic_modules": sorted(str(item) for item in hermetic),
                }
    else:
        unsupported.append({"kind": "unknown_test_registry", "path": manifest_path,
                            "reason": "supported test-lane registry is absent"})
    return registries, unsupported, ambiguous


def _cycles(edges: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    graph: dict[str, set[str]] = defaultdict(set)
    for edge in edges:
        graph[str(edge["consumer_module"])].add(str(edge["dependency_module"]))
    index = 0
    indices: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    found: list[list[str]] = []

    def connect(node: str) -> None:
        nonlocal index
        indices[node] = low[node] = index
        index += 1
        stack.append(node)
        on_stack.add(node)
        for target in sorted(graph.get(node, ())):
            if target not in indices:
                connect(target)
                low[node] = min(low[node], low[target])
            elif target in on_stack:
                low[node] = min(low[node], indices[target])
        if low[node] == indices[node]:
            component = []
            while stack:
                target = stack.pop()
                on_stack.remove(target)
                component.append(target)
                if target == node:
                    break
            component.sort()
            if len(component) > 1 or node in graph.get(node, ()):
                found.append(component)

    for node in sorted(set(graph) | {item for values in graph.values() for item in values}):
        if node not in indices:
            connect(node)
    return sorted(found)


def validate_repository_index(index: Mapping[str, Any]) -> None:
    """Reject a malformed, foreign-schema, or content-tampered snapshot."""
    if index.get("format") != FORMAT or index.get("schema_version") != SCHEMA_VERSION:
        raise RepositoryIndexError("repository index schema is unsupported")
    stored = index.get("digest")
    body = {key: value for key, value in index.items() if key != "digest"}
    if stored != content_digest(body):
        raise RepositoryIndexError("repository index digest does not match its facts")
    binding = index.get("binding")
    if not isinstance(binding, Mapping) or any(
            not binding.get(key) for key in
            ("repository_identity", "base_commit", "tree_digest")):
        raise RepositoryIndexError("repository index binding is incomplete")


def _snapshot_matches_tree(
    snapshot: Mapping[str, Any], entries: Sequence[Mapping[str, str]],
) -> bool:
    """Check the cached Python manifest against the observed immutable tree."""
    expected = {
        item["path"]: item["oid"] for item in entries
        if PurePosixPath(item["path"]).suffix.lower() == ".py"
        and PurePosixPath(item["path"]).name not in _UNSUPPORTED_BUILD_NAMES
        and item["type"] == "blob" and item["mode"] in _BLOB_MODES
    }
    observed: dict[str, str] = {}
    for item in snapshot.get("files") or ():
        if isinstance(item, Mapping):
            observed[str(item.get("path") or "")] = str(item.get("oid") or "")
    for item in snapshot.get("boundaries") or ():
        if (isinstance(item, Mapping)
                and PurePosixPath(str(item.get("path") or "")).suffix == ".py"):
            observed[str(item.get("path") or "")] = str(item.get("oid") or "")
    for item in snapshot.get("ambiguous_facts") or ():
        if isinstance(item, Mapping) and item.get("kind") == "python_parse_error":
            observed[str(item.get("path") or "")] = str(item.get("oid") or "")
    return observed == expected


def build_repository_index(
    repository: str | Path, base_commit: str, *,
    repository_identity: str | None = None,
    state_root: str | Path | None = None,
    tree_digest: str | None = None,
    reference_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Build canonical facts, or project the file facts needed by verification.

    A reference projection reuses the same validated per-file cache. It keeps
    imports, calls, definitions, string references and the requested names. It does not
    construct or load the larger derived impact dossier.
    """
    wanted = None if reference_names is None else frozenset(reference_names)
    root = Path(repository).resolve()
    commit = require_revision(
        base_commit, operation="repository_index.base", stage=_STAGE)
    commit_oid = require_object_id(
        _text(root, ["rev-parse", "--verify", f"{commit}^{{commit}}"]),
        operation="repository_index.base", stage=_STAGE)
    tree_oid = require_object_id(
        _text(root, ["rev-parse", "--verify", f"{commit_oid}^{{tree}}"]),
        operation="repository_index.tree", stage=_STAGE)
    if tree_digest is not None and tree_digest != tree_oid:
        raise RepositoryIndexError(
            f"approved tree {tree_digest} does not match observed tree {tree_oid}")
    identity = str(repository_identity or root.as_posix())
    if not identity.strip():
        raise RepositoryIndexError("repository identity is required")
    binding = {
        "repository_identity": identity, "base_commit": commit_oid,
        "tree_digest": tree_oid, "schema_version": SCHEMA_VERSION,
    }
    cache = _cache_root(state_root)
    snapshot_key = content_digest(binding).split(":", 1)[1]
    snapshot_path = cache / "snapshots" / f"{snapshot_key}.json"
    entries = _tree_entries(root, commit_oid)
    cached = _read_json(snapshot_path) if wanted is None else None
    if (cached and cached.get("binding") == binding
            and _snapshot_matches_tree(cached, entries)):
        try:
            validate_repository_index(cached)
        except RepositoryIndexError:
            pass
        else:
            _touch(snapshot_path)
            return cached

    paths = {entry["path"] for entry in entries}
    python_files = []
    boundaries = []
    unsupported = []
    ambiguous = []
    for entry in entries:
        path = entry["path"]
        if entry["type"] != "blob" or entry["mode"] not in _BLOB_MODES:
            unsupported.append({"kind": "unsupported_git_entry", "path": path,
                                "mode": entry["mode"], "git_type": entry["type"]})
            continue
        suffix = PurePosixPath(path).suffix.lower()
        if PurePosixPath(path).name in _UNSUPPORTED_BUILD_NAMES:
            unsupported.append({
                "kind": "unsupported_build_declaration", "path": path,
                "reason": "build registries beyond pyproject.toml are unsupported",
            })
            continue
        if suffix == ".py":
            source = _show(root, commit_oid, path)
            boundary = _boundary(path, source)
            if boundary:
                boundaries.append({"kind": boundary, "path": path, "oid": entry["oid"],
                                   "reason": f"{boundary} Python is excluded from source facts"})
                continue
            try:
                facts = _cached_python(cache, path, entry["oid"], source)
                if wanted is not None:
                    aliases = {fact["alias"] for fact in facts["imports"]
                               if fact["name"] in wanted and fact["alias"]}
                    facts = {"path": facts["path"], "module": facts["module"],
                             "imports": facts["imports"], "calls": facts["calls"],
                             "symbols": [fact for fact in facts["symbols"]
                                         if fact["name"] in wanted],
                             "references": [fact for fact in facts["references"]
                                 if fact["kind"] == "string"
                                 or fact["name"] in wanted | aliases]}
                python_files.append(facts)
            except SyntaxError as exc:
                ambiguous.append({
                    "kind": "python_parse_error", "path": path,
                    "oid": entry["oid"],
                    "line": exc.lineno, "column": exc.offset,
                    "detail": str(exc),
                })
            continue
        boundary = _boundary(path)
        if boundary:
            boundaries.append({"kind": boundary, "path": path, "oid": entry["oid"],
                               "reason": f"{boundary} content is excluded from source facts"})
            continue
        if path in {"pyproject.toml", "tests/gate_manifest.json"}:
            continue
        if suffix in _LANGUAGES:
            unsupported.append({
                "kind": "unsupported_language", "path": path,
                "language": _LANGUAGES[suffix],
                "reason": "only Python static extraction is supported",
            })

    if wanted is not None:
        return {"projection": "test-reference-files", "binding": binding,
                "files": sorted(python_files, key=lambda item: item["path"])}

    registries, registry_unsupported, registry_ambiguous = _registry_facts(
        root, commit_oid, paths)
    unsupported.extend(registry_unsupported)
    ambiguous.extend(registry_ambiguous)
    modules = sorted({entry["module"] for entry in python_files})
    module_paths = {entry["module"]: entry["path"] for entry in python_files}
    imports = [fact for entry in python_files for fact in entry["imports"]]
    symbols = [fact for entry in python_files for fact in entry["symbols"]]
    calls = [fact for entry in python_files for fact in entry["calls"]]
    references = [fact for entry in python_files for fact in entry["references"]]
    dependencies = []
    for fact in imports:
        candidates = []
        imported = fact["module"]
        if imported in module_paths:
            candidates.append(imported)
        if fact["name"] and f"{imported}.{fact['name']}" in module_paths:
            candidates.append(f"{imported}.{fact['name']}")
        candidates = sorted(set(candidates))
        if len(candidates) == 1:
            dependency_module = candidates[0]
            dependencies.append({
                "consumer_module": fact["consumer_module"],
                "consumer": module_paths[fact["consumer_module"]],
                "dependency_module": dependency_module,
                "dependency": module_paths[dependency_module], "kind": "import",
                "confidence": 1.0, "resolved": True,
                "location": fact["location"],
                "evidence": (f"{fact['location']['path']}:"
                             f"{fact['location']['line']}: import {imported}"),
            })
        elif len(candidates) > 1:
            ambiguous.append({
                "kind": "ambiguous_import", "path": fact["location"]["path"],
                "line": fact["location"]["line"], "module": imported,
                "candidates": candidates,
            })
    symbol_modules: dict[str, set[str]] = defaultdict(set)
    for symbol in symbols:
        symbol_modules[symbol["name"]].add(symbol["module"])
    for call in calls:
        candidates = sorted(symbol_modules.get(call["target"], ()))
        call["candidates"] = [f"{module}.{call['target']}" for module in candidates]
        if len(candidates) > 1:
            ambiguous.append({
                "kind": "ambiguous_call_target", "path": call["location"]["path"],
                "line": call["location"]["line"], "target": call["target"],
                "candidates": call["candidates"],
            })
        if call["target"] in {
                "eval", "exec", "getattr", "setattr", "__import__",
                "import_module"}:
            ambiguous.append({
                "kind": "dynamic_reference", "path": call["location"]["path"],
                "line": call["location"]["line"], "expression": call["expression"],
                "reason": "dynamic dispatch is outside static index support",
            })
    for reference in references:
        candidates = sorted(symbol_modules.get(reference["name"], ()))
        reference["candidates"] = [f"{module}.{reference['name']}"
                                   for module in candidates]
    registered = set((registries.get("tests") or {}).get("registered_modules", []))
    test_consumers = []
    for edge in dependencies:
        test_module = PurePosixPath(edge["consumer"]).stem
        if edge["consumer"].startswith("tests/") and (
                not registered or test_module in registered):
            test_consumers.append({
                "test": edge["consumer"], "test_module": test_module,
                "source": edge["dependency"], "source_module": edge["dependency_module"],
                "kind": "static_import", "confidence": 1.0,
                "evidence": edge["evidence"], "location": edge["location"],
            })
    dependency_keys = {(item["consumer"], item["dependency"])
                       for item in dependencies}
    for entry in python_files:
        if not entry["path"].startswith("tests/"):
            continue
        test_module = PurePosixPath(entry["path"]).stem
        if registered and test_module not in registered:
            continue
        by_source: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for reference in entry["references"]:
            for candidate in reference["candidates"]:
                source_module = candidate.rsplit(".", 1)[0]
                source_path = module_paths.get(source_module)
                if source_path and (entry["path"], source_path) not in dependency_keys:
                    by_source[source_path].append(reference)
        for source_path, evidence in sorted(by_source.items()):
            test_consumers.append({
                "test": entry["path"], "test_module": test_module,
                "source": source_path,
                "source_module": next(key for key, value in module_paths.items()
                                      if value == source_path),
                "kind": "static_reference_candidate", "confidence": 0.5,
                "evidence": f"{entry['path']} references indexed symbol names",
                "locations": [item["location"] for item in evidence],
            })
    body: dict[str, Any] = {
        "format": FORMAT, "schema": SCHEMA, "schema_version": SCHEMA_VERSION,
        "binding": binding,
        "files": sorted(python_files, key=lambda item: item["path"]),
        "modules": [{"module": entry["module"], "path": entry["path"],
                     "oid": entry["oid"], "content_digest": entry["content_digest"],
                     "path_tokens": entry["path_tokens"]}
                    for entry in sorted(python_files, key=lambda item: item["module"])],
        "imports": sorted(imports, key=content_digest),
        "symbols": sorted(symbols, key=lambda item: item["qualified_name"]),
        "public_interfaces": sorted(
            (item for item in symbols if item["public"]),
            key=lambda item: item["qualified_name"]),
        "call_candidates": sorted(calls, key=content_digest),
        "reference_candidates": sorted(references, key=content_digest),
        "dependencies": sorted(dependencies, key=content_digest),
        "dependency_cycles": _cycles(dependencies),
        "test_consumers": sorted(test_consumers, key=content_digest),
        "registries": registries,
        "boundaries": sorted(boundaries, key=content_digest),
        "unsupported_regions": sorted(unsupported, key=content_digest),
        "ambiguous_facts": sorted(ambiguous, key=content_digest),
    }
    snapshot = {**body, "digest": content_digest(body)}
    _write_json(snapshot_path, snapshot)
    _evict_lru(cache, snapshot_path)
    return snapshot


# Concise aliases for callers that already name the artifact in their method.
build_index = build_repository_index
repository_index = build_repository_index


__all__ = [
    "FORMAT", "SCHEMA", "SCHEMA_VERSION", "REPOSITORY_INDEX_CACHE_BYTES",
    "RepositoryIndexError",
    "build_index", "build_repository_index", "repository_index",
    "validate_repository_index", "callable_fingerprints", "call_targets",
    "call_target_scopes", "referenced_symbols",
]
