"""Deterministic, read-only Orientation Map builder/resolver.

Repository-specific orientation entries (modules/ownership seams,
schemas/constants, verification commands, architectural boundaries,
hotspots, authority locations) with full provenance, a fixed-token
budget with deterministic eviction, and git-state-based staleness
invalidation.

Pure stdlib — no external tokenizer, no network, no LLM.
"""

from __future__ import annotations

import json
import subprocess
import hashlib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Callable, Iterable

SCHEMA_VERSION = 1

VALID_CATEGORIES = frozenset({
    "module-ownership-seam",
    "schema-or-constant",
    "verification-command",
    "architectural-boundary",
    "hotspot",
    "authority-location",
})

# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class OrientationEntry:
    """One orientation fact with full provenance.

    Every entry carries:
      category, summary, source_paths, source_commit, confidence,
      last_validated (commit + marker), invalidation_surface
    """
    category: str
    summary: str
    source_paths: tuple[str, ...]
    source_commit: str
    confidence: float
    last_validated: str
    invalidation_surface: tuple[str, ...]

    def to_dict(self) -> dict:
        # stable field ordering via explicit ordered dict literal sorted at
        # serialization time; Python 3.7+ preserves insertion order.
        return {
            "category": self.category,
            "confidence": self.confidence,
            "invalidation_surface": list(self.invalidation_surface),
            "last_validated": self.last_validated,
            "source_commit": self.source_commit,
            "source_paths": list(self.source_paths),
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "OrientationEntry":
        if not isinstance(raw, dict):
            raise ValueError("orientation.entry_not_dict")
        required = {"category", "summary", "source_paths", "source_commit",
                    "confidence", "last_validated", "invalidation_surface"}
        missing = required - set(raw.keys())
        if missing:
            raise ValueError(f"orientation.entry_missing:{sorted(missing)}")
        category = raw["category"]
        if category not in VALID_CATEGORIES:
            raise ValueError(f"orientation.category_invalid:{category}")
        summary = raw["summary"]
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("orientation.summary_invalid")
        source_paths = raw["source_paths"]
        if not isinstance(source_paths, (list, tuple)) or not source_paths:
            raise ValueError("orientation.source_paths_invalid")
        sp = tuple(str(p).strip() for p in source_paths)
        if any(not p for p in sp):
            raise ValueError("orientation.source_paths_invalid")
        source_commit = raw["source_commit"]
        if not isinstance(source_commit, str) or not source_commit.strip():
            raise ValueError("orientation.source_commit_invalid")
        confidence = raw["confidence"]
        if not isinstance(confidence, (int, float)) or not (0.0 <= float(confidence) <= 1.0):
            raise ValueError("orientation.confidence_invalid")
        last_validated = raw["last_validated"]
        # last_validated is commit + marker; accept string or dict with commit
        if isinstance(last_validated, dict):
            commit = last_validated.get("commit") or last_validated.get("source_commit") or ""
            marker = last_validated.get("marker") or ""
            if not isinstance(commit, str) or not commit.strip():
                raise ValueError("orientation.last_validated_invalid")
            # normalize to "commit:marker" or just commit
            last_validated_str = f"{commit.strip()}:{marker.strip()}" if marker else commit.strip()
        elif isinstance(last_validated, str):
            if not last_validated.strip():
                raise ValueError("orientation.last_validated_invalid")
            last_validated_str = last_validated.strip()
        else:
            raise ValueError("orientation.last_validated_invalid")
        inv = raw["invalidation_surface"]
        if not isinstance(inv, (list, tuple)) or not inv:
            raise ValueError("orientation.invalidation_surface_invalid")
        inv_t = tuple(str(p).strip() for p in inv)
        if any(not p for p in inv_t):
            raise ValueError("orientation.invalidation_surface_invalid")
        return cls(
            category=category,
            summary=summary.strip(),
            source_paths=sp,
            source_commit=source_commit.strip(),
            confidence=float(confidence),
            last_validated=last_validated_str,
            invalidation_surface=inv_t,
        )


@dataclass(frozen=True)
class OrientationMap:
    """A set of orientation entries with deterministic budget accounting."""
    entries: tuple[OrientationEntry, ...] = ()
    schema_version: int = SCHEMA_VERSION

    def to_dict(self) -> dict:
        # stable ordering: entries sorted by deterministic key for serialization
        sorted_entries = sorted(self.entries, key=_entry_sort_key)
        return {
            "schema_version": self.schema_version,
            "entries": [e.to_dict() for e in sorted_entries],
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "OrientationMap":
        if not isinstance(raw, dict):
            raise ValueError("orientation.map_not_dict")
        if raw.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"orientation.schema_invalid:{raw.get('schema_version')}")
        entries_raw = raw.get("entries")
        if not isinstance(entries_raw, list):
            raise ValueError("orientation.entries_invalid")
        entries = tuple(OrientationEntry.from_dict(e) for e in entries_raw)
        return cls(entries=entries, schema_version=SCHEMA_VERSION)


# ---------------------------------------------------------------------------
# Deterministic token-cost estimator (pure stdlib)
# ---------------------------------------------------------------------------

def _normalize_text(text: str) -> str:
    return " ".join(str(text).strip().split())


#: Structural token cost charged per path reference in a budgeted record.
PATH_TOKEN_COST = 2


def estimate_text_tokens(text: str) -> int:
    """Deterministic whitespace-token count for one prose field.

    The shared text half of the budget primitive: every budgeted record —
    an Orientation Map entry, a Program continuity fact — charges prose the
    same way, so one budget cannot drift from another.
    """
    return len(_normalize_text(text).split()) if text else 0


def estimate_path_tokens(paths: Iterable[str]) -> int:
    """Deterministic structural cost for a group of path references."""
    return PATH_TOKEN_COST * len(tuple(paths or ()))


def estimate_entry_tokens(entry: OrientationEntry) -> int:
    """Deterministic token cost for one entry.

    Pure stdlib heuristic: ~4 chars per token plus structural overhead.
    Counts summary words + path components + category overhead so longer
    summaries cost more and budget tests are intuitive.
    """
    # word-bound cost: each whitespace token ~1 token, plus path overhead
    summary_tokens = estimate_text_tokens(entry.summary)
    # path tokens: each source/invalidation path contributes at least 2 tokens
    path_tokens = (estimate_path_tokens(entry.source_paths)
                   + estimate_path_tokens(entry.invalidation_surface))
    # category overhead
    cat_tokens = max(1, len(entry.category.split("-")))
    # structural overhead (confidence, commit, marker fields)
    overhead = 3
    # ensure at least 1
    return max(1, summary_tokens + path_tokens + cat_tokens + overhead)


def estimate_map_tokens(orientation_map: OrientationMap) -> int:
    """Total deterministic token cost for a map."""
    return sum(estimate_entry_tokens(e) for e in orientation_map.entries)


# alias for spec wording
def token_cost(entry: OrientationEntry) -> int:
    return estimate_entry_tokens(entry)


def map_token_cost(orientation_map: OrientationMap) -> int:
    return estimate_map_tokens(orientation_map)


# ---------------------------------------------------------------------------
# Deterministic scoring / eviction (mirrors cooccurrence TOP_K discipline)
# ---------------------------------------------------------------------------

def _entry_sort_key(entry: OrientationEntry):
    """Order-independent, deterministic value key.

    Higher confidence is higher value; lower token cost is higher value.
    Stable tie-breaks: category, summary, source_commit, source_paths,
    invalidation_surface — so equal-score entries evict reproducibly
    regardless of input order.
    """
    cost = estimate_entry_tokens(entry)
    # negative confidence for ascending sort (highest first), cost ascending
    return (
        -float(entry.confidence),
        cost,
        entry.category,
        entry.summary,
        entry.source_commit,
        tuple(entry.source_paths),
        tuple(entry.invalidation_surface),
        entry.last_validated,
    )


def validate_budget(budget: int) -> int:
    """Reject a non-integer or negative token budget."""
    if budget is None or not isinstance(budget, int) or budget < 0:
        raise ValueError("orientation.budget_invalid")
    return budget


def pack_within_budget(
    items: Iterable,
    budget: int,
    *,
    cost: Callable[[object], int],
    key: Callable[[object], object],
) -> tuple[list, list]:
    """Greedy value-first packing under a fixed token budget.

    ``key`` is an order-independent value key (best first) and ``cost`` the
    token cost of one item. Items are visited in ``key`` order and kept when
    they still fit; an item that does not fit is evicted and scanning
    continues, so a smaller lower-value item can still use the remainder.
    Both returned lists are in ``key`` order, which makes eviction
    reproducible regardless of input arrival order.

    This is the one budget/eviction primitive: the Orientation Map and the
    Program continuity snapshot builder both call it rather than each
    carrying its own packing loop.
    """
    validate_budget(budget)
    ordered = sorted(items or (), key=key)
    kept: list = []
    evicted: list = []
    total = 0
    for item in ordered:
        item_cost = int(cost(item))
        if total + item_cost <= budget:
            kept.append(item)
            total += item_cost
        else:
            evicted.append(item)
    return kept, evicted


def _coerce_entry(raw) -> OrientationEntry:
    if isinstance(raw, OrientationEntry):
        return raw
    if isinstance(raw, dict):
        return OrientationEntry.from_dict(dict(raw))
    raise ValueError(f"orientation.entry_type_invalid:{type(raw)}")


# ---------------------------------------------------------------------------
# Build / apply-edits  (budget enforcement)
# ---------------------------------------------------------------------------

def build_map(
    existing: OrientationMap | dict | None,
    proposed: Iterable[OrientationEntry | dict],
    budget: int,
) -> OrientationMap:
    """Return a new map at or under ``budget`` tokens.

    Merges ``existing`` entries with ``proposed`` entries, deduplicates by
    stable identity (category, summary, source_paths), then evicts lowest-
    value entries via deterministic order-independent scoring with stable
    tie-breaks until total cost <= budget.

    Pure, deterministic, no I/O, no network.
    """
    validate_budget(budget)

    # normalize existing
    if existing is None:
        existing_entries: tuple[OrientationEntry, ...] = ()
    elif isinstance(existing, OrientationMap):
        existing_entries = existing.entries
    elif isinstance(existing, dict):
        existing_entries = OrientationMap.from_dict(existing).entries
    else:
        raise ValueError("orientation.existing_invalid")

    proposed_entries = [_coerce_entry(p) for p in (proposed or [])]

    # merge with dedup: identity = (category, summary, source_paths)
    # keep highest-confidence entry for duplicate identity
    merged: dict[tuple, OrientationEntry] = {}
    for e in list(existing_entries) + proposed_entries:
        key = (e.category, e.summary, tuple(e.source_paths))
        prev = merged.get(key)
        if prev is None or float(e.confidence) > float(prev.confidence):
            merged[key] = e
        elif float(e.confidence) == float(prev.confidence):
            # stable tie-break: prefer entry that sorts earlier (deterministic)
            if _entry_sort_key(e) < _entry_sort_key(prev):
                merged[key] = e

    # greedy pack highest-value first until budget would be exceeded, via the
    # shared packer. Value order is respected before size: a non-fitting
    # entry is evicted and scanning continues, so a smaller lower-value entry
    # can still use the remaining budget.
    kept, _evicted = pack_within_budget(
        merged.values(), budget,
        cost=estimate_entry_tokens, key=_entry_sort_key,
    )
    return OrientationMap(entries=tuple(kept), schema_version=SCHEMA_VERSION)


def apply_edits(
    existing: OrientationMap | dict | None,
    proposed: Iterable[OrientationEntry | dict],
    budget: int,
) -> OrientationMap:
    """Alias for build_map (spec says build/apply-edits)."""
    return build_map(existing, proposed, budget)


# legacy alias names for test convenience
def build_orientation_map(existing, proposed, budget):
    return build_map(existing, proposed, budget)


# ---------------------------------------------------------------------------
# Resolve / validate (git-state-based staleness)
# ---------------------------------------------------------------------------

def _base_commit_for_entry(entry: OrientationEntry) -> str:
    # last_validated may be "commit:marker" — extract commit part
    lv = entry.last_validated
    if ":" in lv:
        return lv.split(":", 1)[0].strip()
    return lv.strip() or entry.source_commit.strip()


def changed_paths_since(repo_path: str | Path, base_commit: str) -> set[str]:
    """Return set of repo-relative paths changed since base_commit.

    Includes changed, deleted, renamed (both old and new) paths via
    ``git diff --name-status --find-renames`` between base_commit and HEAD.
    Falls back to ``git log --name-only`` if diff unavailable. Empty set
    when base_commit missing or repo not a git repo.
    """
    repo_path = Path(repo_path)
    if not base_commit or not base_commit.strip():
        return set()
    # verify repo is git
    try:
        subprocess.run(
            ["/usr/bin/git", "rev-parse", "--is-inside-work-tree"],
            cwd=str(repo_path), capture_output=True, text=True, check=True,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
            timeout=5,
        )
    except Exception:
        return set()
    # verify base commit exists
    try:
        subprocess.run(
            ["/usr/bin/git", "cat-file", "-e", f"{base_commit}^{{commit}}"],
            cwd=str(repo_path), capture_output=True, text=True, check=True,
            env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
            timeout=5,
        )
    except Exception:
        # unknown base -> treat as no detectable changes (conservative)
        return set()

    # prefer diff base..HEAD with rename detection
    for args in (
        ["/usr/bin/git", "diff", "--name-status", "--find-renames", "-M",
         f"{base_commit}..HEAD"],
        ["/usr/bin/git", "diff", "--name-only", "--find-renames", "-M",
         f"{base_commit}..HEAD"],
        ["/usr/bin/git", "log", "--name-only", "--pretty=format:", "--find-renames", "-M",
         f"{base_commit}..HEAD"],
    ):
        try:
            proc = subprocess.run(
                args, cwd=str(repo_path), capture_output=True, text=True, check=True,
                env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1"},
                timeout=10,
            )
            out = proc.stdout.strip()
            if not out:
                return set()
            paths: set[str] = set()
            for line in out.splitlines():
                line = line.strip()
                if not line:
                    continue
                # name-status lines: "M\tpath" or "R100\told\tnew"
                if "\t" in line and "--name-status" in args:
                    parts = line.split("\t")
                    # first part is status (M, D, A, Rxxx, etc.)
                    for p in parts[1:]:
                        p = p.strip()
                        if p:
                            paths.add(p)
                else:
                    # name-only: one path per line
                    paths.add(line)
            return paths
        except Exception:
            continue
    return set()


def surface_is_stale(surface: Iterable[str], changed: set[str]) -> bool:
    """Whether any declared surface path was changed, deleted, or renamed.

    The one staleness predicate: a durable fact (Orientation Map entry or
    Program continuity fact) is stale when its invalidation surface
    intersects the changed set, by exact path or by directory containment
    in either direction.
    """
    # also consider prefix matches: if changed path is inside a directory
    # listed in surface, treat as stale
    for sp in {str(p).strip() for p in (surface or ()) if str(p).strip()}:
        if sp in changed:
            return True
        # directory prefix check
        prefix = sp.rstrip("/") + "/"
        for c in changed:
            if c == sp or c.startswith(prefix) or sp.startswith(c.rstrip("/") + "/"):
                return True
    # exact match already checked; also check basename? no — keep strict.
    return False


def _is_stale(entry: OrientationEntry, changed: set[str]) -> bool:
    # stale if any invalidation_surface path was changed/deleted/renamed,
    # or (fallback) any source_paths changed
    return surface_is_stale(
        set(entry.invalidation_surface) | set(entry.source_paths), changed)


# threshold below which stale entries are removed instead of downgraded
_STALE_REMOVAL_THRESHOLD = 0.25
_STALE_DOWNGRADE_DELTA = 0.35


def resolve_map(
    orientation_map: OrientationMap | dict,
    repo_path: str | Path,
) -> OrientationMap:
    """Validate map against live repo git state.

    For each entry, compare its invalidation_surface/source_paths against
    files changed since last_validated/source_commit. Stale entries are
    downgraded (confidence reduced) or removed (if confidence falls below
    threshold) — never returned unchanged when stale.
    Entries whose surfaces are untouched retain confidence unchanged.
    """
    if isinstance(orientation_map, dict):
        om = OrientationMap.from_dict(orientation_map)
    elif isinstance(orientation_map, OrientationMap):
        om = orientation_map
    else:
        raise ValueError("orientation.map_type_invalid")

    repo_path = Path(repo_path)
    result: list[OrientationEntry] = []
    for entry in om.entries:
        base = _base_commit_for_entry(entry)
        changed = changed_paths_since(repo_path, base)
        if not changed:
            # no evidence of change since base — keep unchanged
            result.append(entry)
            continue
        stale = _is_stale(entry, changed)
        if not stale:
            result.append(entry)
            continue
        # stale: downgrade or remove
        new_conf = max(0.0, float(entry.confidence) - _STALE_DOWNGRADE_DELTA)
        # also apply multiplicative decay to avoid staying high
        new_conf = min(new_conf, float(entry.confidence) * 0.5)
        if new_conf < _STALE_REMOVAL_THRESHOLD:
            # remove entry entirely
            continue
        # downgrade in place, keep other provenance but update confidence
        # last_validated stays as-is so next resolve can re-evaluate
        downgraded = replace(entry, confidence=round(new_conf, 4))
        result.append(downgraded)

    # preserve deterministic ordering
    result.sort(key=_entry_sort_key)
    return OrientationMap(entries=tuple(result), schema_version=SCHEMA_VERSION)


def validate_map(orientation_map, repo_path):
    return resolve_map(orientation_map, repo_path)


# alias matching spec wording "resolve/validate"
def resolve_orientation_map(orientation_map, repo_path):
    return resolve_map(orientation_map, repo_path)


# ---------------------------------------------------------------------------
# Deterministic JSON (de)serialization
# ---------------------------------------------------------------------------

def _canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def dumps(orientation_map: OrientationMap) -> str:
    """Deterministic JSON string (stable field ordering, sorted entries)."""
    if isinstance(orientation_map, dict):
        orientation_map = OrientationMap.from_dict(orientation_map)
    return _canonical_json(orientation_map.to_dict())


def loads(raw: str | bytes | dict) -> OrientationMap:
    """Parse deterministic JSON back to OrientationMap."""
    if isinstance(raw, dict):
        return OrientationMap.from_dict(raw)
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8")
    data = json.loads(raw)
    return OrientationMap.from_dict(data)


def dump(orientation_map: OrientationMap, path: str | Path) -> None:
    Path(path).write_text(dumps(orientation_map) + "\n", encoding="utf-8")


def load(path: str | Path) -> OrientationMap:
    return loads(Path(path).read_text(encoding="utf-8"))


def to_dict(orientation_map: OrientationMap) -> dict:
    if isinstance(orientation_map, dict):
        return OrientationMap.from_dict(orientation_map).to_dict()
    return orientation_map.to_dict()


def from_dict(raw: dict) -> OrientationMap:
    return OrientationMap.from_dict(raw)


def orientation_digest(orientation_map: OrientationMap | dict) -> str:
    if isinstance(orientation_map, dict):
        om = OrientationMap.from_dict(orientation_map)
    else:
        om = orientation_map
    return "sha256:" + hashlib.sha256(dumps(om).encode("utf-8")).hexdigest()
