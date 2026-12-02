"""Shared read-only static facts for verification_preflight and spec_gate.

Both consumers independently re-read the same three advisory files -- the
simulator-proof manifest, the slopcheck structure-ratchet baselines, and the
deploy gate's test-module registry -- with near-duplicate, sometimes
divergent path-coverage logic. This module is their single source for the
raw catalog each file holds and the one normalized `covers` primitive both
project against it. Every finding's code, severity, message, and remedy
stays with its own consumer; this module only ever reads and parses, never
judges.

It also remembers a caller's pure classification of one source text, keyed
by the SHA-256 of those exact bytes. A later call with the same bytes reuses
that fact. Different bytes, including a same-length edit, are a miss. The
memory is bounded and holds no approval verdict, path, or Git commit.
"""

from __future__ import annotations

import ast
import hashlib
import json
import posixpath
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path

#: Simulator-proof manifest whose global source_digest pins every listed
#: source file byte-for-byte (tools/verify_ios_proof.py).
PROOF_MANIFEST = "docs/design/ios-proof/current/manifest.json"

#: Slopcheck structure-ratchet baselines.
SLOPCHECK_BASELINES = "tools/slopcheck_baselines.json"

#: Registry the deploy gate reads to know which test modules exist.
GATE_REGISTRY = "tools/test_gate.py"

#: Manifest-preferred source of the same registry, consulted before falling
#: back to AST-literal-parsing GATE_REGISTRY -- mirrors the manifest-
#: preferred/fallback pattern agentos/test_impact.py's committed-head
#: selector already uses for the same two files.
GATE_MANIFEST = "tests/gate_manifest.json"


def covers(writable: str, path: str) -> bool:
    """True when writable path `writable` grants write access to `path`."""
    writable = posixpath.normpath(str(writable))
    path = posixpath.normpath(str(path))
    return path == writable or path.startswith(writable.rstrip("/") + "/")


def proof_manifest_facts(repo_root: str) -> dict:
    """Read+parse PROOF_MANIFEST at `repo_root`.

    Raises OSError/ValueError exactly as reading+json.loads it would --
    callers keep their own fail-open or not-applicable handling for those.

    Returns the pinned source_files catalog, the raw captures (each with
    its own source_files), and the subset of source_files provenance-bound
    to a capture's exact commit (recapture-only; advancing the global
    digest cannot bless those).
    """
    manifest = json.loads((Path(repo_root) / PROOF_MANIFEST).read_text())
    source_files = [str(source) for source in manifest.get("source_files") or []]
    captures = [
        {"file": capture.get("file"),
         "source_files": [str(s) for s in capture.get("source_files") or []]}
        for capture in manifest.get("captures") or []
    ]
    provenance_bound = frozenset(
        source for capture in captures for source in capture["source_files"])
    return {
        "source_files": source_files,
        "captures": captures,
        "provenance_bound": provenance_bound,
    }


def load_slopcheck_baselines(repo_root: str) -> dict:
    """Read+parse SLOPCHECK_BASELINES at `repo_root`.

    Raises OSError/ValueError exactly as reading+json.loads it would.
    Returns the raw baselines payload; callers extract and validate
    "hotspots" themselves since they diverge on how strictly they do so.
    """
    return json.loads((Path(repo_root) / SLOPCHECK_BASELINES).read_text())


def _flatten_modules(value: object) -> list[str]:
    """Collect every string leaf of `value`, recursing into lists/tuples.

    Handles both the real gate's nested lane-of-modules shape and a flat
    list-of-modules shape, so callers need not agree on nesting depth.
    """
    modules: list[str] = []
    if not isinstance(value, (list, tuple)):
        return modules
    for item in value:
        if isinstance(item, str):
            modules.append(item)
        elif isinstance(item, (list, tuple)):
            modules.extend(_flatten_modules(item))
    return modules


def gate_registered_modules(repo_root: str) -> frozenset[str] | None:
    """Registered test-module names at `repo_root`.

    Prefers GATE_MANIFEST's canonical_lanes when present; falls back to an
    AST-literal parse of GATE_REGISTRY's CANONICAL_LANES only when the
    manifest is absent. Returns None when neither yields a usable set --
    a corrupt or absent advisory file fails open the same way a missing
    one always has, leaving "not linted"/"not applicable" to the caller.
    """
    try:
        raw = (Path(repo_root) / GATE_MANIFEST).read_text(encoding="utf-8")
    except OSError:
        raw = None
    if raw is not None:
        try:
            payload = json.loads(raw)
        except ValueError:
            return None
        lanes = payload.get("canonical_lanes") if isinstance(payload, dict) else None
        if not isinstance(lanes, list) or not lanes:
            return None
        return frozenset(_flatten_modules(lanes))
    try:
        text = (Path(repo_root) / GATE_REGISTRY).read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "CANONICAL_LANES"
                   for target in targets):
                try:
                    value = ast.literal_eval(node.value)
                except ValueError:
                    return None
                modules = _flatten_modules(value)
                return frozenset(modules) if modules else None
    return None


def gate_only_modules(repo_root: str) -> frozenset[str] | None:
    """Registered modules excluded from the manifest's hermetic allowlist.

    Returns None when GATE_MANIFEST is absent, corrupt, or malformed.  The
    registry fallback used by gate_registered_modules cannot supply the
    hermetic classification, so this fact is manifest-only.
    """
    try:
        raw = (Path(repo_root) / GATE_MANIFEST).read_text(encoding="utf-8")
        payload = json.loads(raw)
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    lanes = payload.get("canonical_lanes")
    hermetic = payload.get("hermetic_modules")
    if (not isinstance(lanes, list) or not lanes
            or not isinstance(hermetic, list)
            or any(not isinstance(module, str) for module in hermetic)):
        return None
    registered = frozenset(_flatten_modules(lanes))
    if not registered:
        return None
    return registered - frozenset(hermetic)


def gate_manifest_lane_count(repo_root: str) -> int | None:
    """Count of GATE_MANIFEST's top-level canonical_lanes entries.

    None when the manifest is absent, corrupt, or malformed -- same
    fail-open contract as gate_registered_modules, since a missing or
    unusable manifest is "not applicable" to callers, not a defect here.
    """
    try:
        raw = (Path(repo_root) / GATE_MANIFEST).read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        payload = json.loads(raw)
    except ValueError:
        return None
    lanes = payload.get("canonical_lanes") if isinstance(payload, dict) else None
    if not isinstance(lanes, list) or not lanes:
        return None
    return len(lanes)


# One operator board classified 337 test sources eight times. 1024 leaves
# room for that corpus plus a second disposable root without evicting a
# live file before its bytes change. Eviction only forces a fresh parse.
SOURCE_SCAN_CACHE_MAX = 1024

_source_scan_cache: OrderedDict[str, bool] = OrderedDict()
_source_scan_counters = {"parses": 0, "hits": 0}


def source_content_digest(text: str) -> str:
    """SHA-256 hex of `text`'s UTF-8 bytes. The same characters always match."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cached_source_classification(
    text: str, classify: Callable[[str], bool],
) -> bool:
    """Return `classify(text)`, reusing it only when the bytes are unchanged.

    `classify` runs on a cache miss and must be a pure function of `text`.
    The stored value is that boolean, not an approval verdict.
    """
    digest = source_content_digest(text)
    cached = _source_scan_cache.get(digest)
    if cached is not None:
        _source_scan_counters["hits"] += 1
        _source_scan_cache.move_to_end(digest)
        return cached
    value = bool(classify(text))
    _source_scan_counters["parses"] += 1
    _source_scan_cache[digest] = value
    _source_scan_cache.move_to_end(digest)
    overflow = len(_source_scan_cache) - SOURCE_SCAN_CACHE_MAX
    for _ in range(overflow):
        _source_scan_cache.popitem(last=False)
    return value


def source_scan_counters() -> dict[str, int]:
    """Parses (cache misses) and hits since the last reset. A copy."""
    return dict(_source_scan_counters)


def reset_source_scan_counters() -> None:
    _source_scan_counters["parses"] = 0
    _source_scan_counters["hits"] = 0


def clear_source_scan_cache() -> None:
    """Drop remembered source classifications. Counters stay put."""
    _source_scan_cache.clear()


def gate_shard_count(repo_root: str) -> int | None:
    """The gate's fixed SHARD_COUNT literal, read from GATE_REGISTRY.

    AST-literal parse, mirroring gate_registered_modules' CANONICAL_LANES
    fallback: a missing or unparsable tools/test_gate.py returns None
    rather than importing the module (which would drag in its own
    sys.path/argv-handling side effects).
    """
    try:
        text = (Path(repo_root) / GATE_REGISTRY).read_text(encoding="utf-8")
        tree = ast.parse(text)
    except (OSError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id == "SHARD_COUNT"
                   for target in targets):
                try:
                    value = ast.literal_eval(node.value)
                except ValueError:
                    return None
                return value if isinstance(value, int) else None
    return None
