# vendored: agent-os agent_os/worktrees.py (audited spine), signatures slimmed —
# WorkSpec/RunSummary/authority-lattice parameters removed; behavior preserved:
# pinned git binary + hardened env/config, .gitattributes filter-injection
# defense, branch hygiene, post-create verification with rollback.
"""Bounded Git worktree allocation and non-destructive cleanup."""

from __future__ import annotations

from collections.abc import Callable
import ast
from dataclasses import dataclass
from difflib import SequenceMatcher
from enum import Enum
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tempfile
import textwrap
from typing import Any

from ..mission_contract import mission_contract
from ..git_inspection import (
    NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError,
    capture, count_and_preview, hardened_config, parse_numstat_z,
    parse_status_z, remediation_for, require_object_id,
)
from ..graph import GraphError
from ..ids import utc_now
from .github_git import (
    GITHUB_CREDENTIAL_CONFIG,
    github_credential_environment,
)

_BRANCH = re.compile(r"^agentos/[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_GIT = Path("/usr/bin/git")
_GIT_ENV = {
    "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin:/usr/sbin:/sbin",
    "LC_ALL": "C",
    "GIT_ATTR_NOSYSTEM": "1",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_OPTIONAL_LOCKS": "0",
    "GIT_TERMINAL_PROMPT": "0",
    # DEVELOPER_DIR keeps nested /usr/bin/git shims on the receipt-bound
    # toolchain selection; sandboxed verification denies the Xcode.app
    # fallback that the bare xcode-select default would trigger.
    **({"DEVELOPER_DIR": os.environ["DEVELOPER_DIR"]}
       if os.environ.get("DEVELOPER_DIR") else {}),
}
_FILTER_ATTRIBUTE = re.compile(rb"(?:^|[ \t])filter=[^ \t\r\n]+")

_COMMIT_SUBJECT_LIMIT = 72
_SLOPCHECK_BASELINES_PATH = "tools/slopcheck_baselines.json"
_GATE_MANIFEST_PATH = "tests/gate_manifest.json"
_ARCHITECTURE_MODULES_PATH = "agentos/architecture_modules.json"
_FEATURE_REGISTRY_PATH = "agentos/feature_registry.py"
_FEATURE_DOC_PATH = "docs/FEATURES.md"
_REGISTRY_CONFLICT_PATHS = frozenset({
    _ARCHITECTURE_MODULES_PATH, _FEATURE_REGISTRY_PATH, _FEATURE_DOC_PATH})
_FEATURE_ID = re.compile(r"FEAT-\d{3}")
_RENDER_FEATURE_DOCUMENT = (
    "import importlib.util, sys\n"
    "spec = importlib.util.spec_from_file_location('agentos_redelivery_features', sys.argv[1])\n"
    "module = importlib.util.module_from_spec(spec)\n"
    "sys.modules[spec.name] = module\n"
    "spec.loader.exec_module(module)\n"
    "sys.stdout.write(module.render_document())\n")


def compose_gate_manifest(base: str, candidate: str, main: str) -> str:
    """Compose additive lanes, retaining base, main, then candidate order."""
    from tools.test_gate import _validate_gate_manifest

    original, ours, theirs = [json.loads(source) for source in (base, candidate, main)]
    try:
        registries = [_validate_gate_manifest(value, Path(_GATE_MANIFEST_PATH))
                      for value in (original, ours, theirs)]
    except RuntimeError as exc:
        raise ValueError(str(exc)) from exc
    metadata = [json.dumps({key: value for key, value in manifest.items()
                            if key != "canonical_lanes"}, sort_keys=True)
                for manifest in (original, ours, theirs)]
    if metadata[1:] != [metadata[0], metadata[0]]:
        raise ValueError("non-lane manifest changes require owner resolution")
    lanes = registries[0].canonical_lanes
    existing = {module for lane in lanes for module in lane}
    for registry in registries[1:]:
        if len(registry.canonical_lanes) != len(lanes):
            raise ValueError("lane creation requires owner resolution")
        for before, after in zip(lanes, registry.canonical_lanes):
            if tuple(module for module in after if module in existing) != before:
                raise ValueError("existing canonical modules must retain their lane and order")
    composed = [list(dict.fromkeys((*before, *(m for m in main_lane if m not in existing),
                                          *(m for m in candidate_lane if m not in existing))))
                for before, main_lane, candidate_lane in zip(
                    lanes, registries[2].canonical_lanes, registries[1].canonical_lanes)]
    return json.dumps({**original, "canonical_lanes": composed}, indent=2) + "\n"


def _compose_keyed_entries(versions: list, kind: str) -> str:
    """Compose base, main, then candidate additions anchored after kept entries.

    Each version is ``(head, [(separator, key, text)], tail)``. Both sides must
    keep the surrounding text and every base entry byte-for-byte and in order;
    any key either side adds must be new, and the two sides' keys disjoint.
    """
    (head, original, tail), *sides = versions
    if not original:
        raise ValueError(f"{kind} composition needs existing entries")
    if any((side_head, side_tail) != (head, tail) for side_head, _, side_tail in sides):
        raise ValueError(f"{kind} changes outside registry entries require owner resolution")
    existing = {key: (separator, text) for separator, key, text in original}
    if len(existing) != len(original):
        raise ValueError(f"duplicate {kind} identity in the common ancestor")
    additions = []
    for _, entries, _ in sides:
        if len({key for _, key, _ in entries}) != len(entries):
            raise ValueError(f"duplicate {kind} identity")
        kept = [(separator, key, text) for separator, key, text in entries if key in existing]
        if kept != original:
            raise ValueError(f"existing {kind} entries must be retained unchanged and in order")
        anchored, anchor = {}, None
        for separator, key, text in entries:
            if key in existing:
                anchor = key
            elif anchor is None:
                raise ValueError(f"{kind} additions before the first entry require owner resolution")
            else:
                anchored.setdefault(anchor, []).append((separator, key, text))
        additions.append(anchored)
    candidate, main = ({key for group in side.values() for _, key, _ in group} for side in additions)
    if candidate & main:
        raise ValueError(f"same {kind} identity added on both sides: " + ", ".join(sorted(candidate & main)))
    pieces = []
    for separator, key, text in original:
        pieces += [(separator, text), *((s, t) for s, _, t in additions[1].get(key, ())),
                   *((s, t) for s, _, t in additions[0].get(key, ()))]
    return head + "".join(separator + text for separator, text in pieces) + tail


def _architecture_entries(source: str) -> tuple:
    """Split the module map as ``regenerate_module_map`` does, keeping exact text."""
    document = json.loads(source)
    head, marker, body = source.partition('"modules": [')
    if not marker or not isinstance(document, dict) or not isinstance(document.get("modules"), list):
        raise ValueError("architecture module map has no modules list")
    decoder, entries, index, spacing = json.JSONDecoder(), [], 0, re.compile(r"[\s,]*")
    while True:
        start = spacing.match(body, index).end()
        if start >= len(body):
            raise ValueError("architecture module map is truncated")
        if body[start] == "]":
            break
        value, end = decoder.raw_decode(body, start)
        if not isinstance(value, dict) or not isinstance(value.get("path"), str):
            raise ValueError("architecture entry has no path")
        entries.append((body[index:start], value["path"], body[start:end]))
        index = end
    if [key for _, key, _ in entries] != [entry.get("path") for entry in document["modules"]
                                          if isinstance(entry, dict)]:
        raise ValueError("architecture module map entries are ambiguous")
    return head + marker, entries, body[index:]


def compose_architecture_modules(base: str, candidate: str, main: str) -> str:
    """Compose disjoint module-map additions; metadata and entries stay fixed."""
    versions = [_architecture_entries(source) for source in (base, candidate, main)]
    composed = _compose_keyed_entries(versions, "architecture")
    paths = [key for _, key, _ in _architecture_entries(composed)[1]]
    if len(paths) != len(set(paths)):
        raise ValueError("duplicate architecture identity")
    return composed


def _feature_entries(source: str, *, added: frozenset[str] | None = None) -> tuple:
    """Split ``FEATURES`` into whole-line ``Feature(...)`` entries keyed by id."""
    tree = ast.parse(source)
    compile(tree, _FEATURE_REGISTRY_PATH, "exec")
    found = [node for node in tree.body
             if (isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name)
                 and node.target.id == "FEATURES")
             or (isinstance(node, ast.Assign)
                 and any(isinstance(t, ast.Name) and t.id == "FEATURES" for t in node.targets))]
    if len(found) != 1 or not isinstance(found[0].value, ast.Tuple) or not found[0].value.elts:
        raise ValueError("feature registry needs one FEATURES tuple")
    lines = source.splitlines(keepends=True)
    elements = found[0].value.elts
    entries, previous = [], elements[0].lineno - 1
    for element in elements:
        if not (isinstance(element, ast.Call) and isinstance(element.func, ast.Name)
                and element.func.id == "Feature" and not element.args):
            raise ValueError("feature entries must be keyword Feature(...) calls")
        identity = [k.value for k in element.keywords if k.arg == "id"]
        if (len(identity) != 1 or not isinstance(identity[0], ast.Constant)
                or not isinstance(identity[0].value, str)):
            raise ValueError("feature entries need one literal id")
        if (element.lineno <= previous or lines[element.lineno - 1][:element.col_offset].strip()
                or lines[element.end_lineno - 1].encode()[element.end_col_offset:].decode().strip() != ","):
            raise ValueError("feature entries must occupy whole lines")
        key = identity[0].value
        if added is not None and key in added:
            if not _FEATURE_ID.fullmatch(key) or any(
                    k.arg is None for k in element.keywords):
                raise ValueError(f"feature addition {key!r} is malformed")
            for keyword in element.keywords:
                ast.literal_eval(keyword.value)
        entries.append(("".join(lines[previous:element.lineno - 1]), key,
                        "".join(lines[element.lineno - 1:element.end_lineno])))
        previous = element.end_lineno
    return "".join(lines[:elements[0].lineno - 1]), entries, "".join(lines[previous:])


def compose_feature_registry(base: str, candidate: str, main: str) -> str:
    """Compose disjoint literal ``Feature`` additions; other source stays fixed."""
    original = {key for _, key, _ in _feature_entries(base)[1]}
    versions = [_feature_entries(base)]
    for source in (candidate, main):
        keys = [key for _, key, _ in _feature_entries(source)[1]]
        versions.append(_feature_entries(source, added=frozenset(keys) - original))
    composed = _compose_keyed_entries(versions, "feature")
    keys = [key for _, key, _ in _feature_entries(composed)[1]]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate feature identity")
    return composed


def composable_test_path(path: str) -> bool:
    parts = PurePosixPath(path).parts
    return (len(parts) >= 2 and parts[0] == "tests"
            and all(p not in {".", "..", ".git"} for p in parts)
            and "\\" not in path and parts[-1].startswith("test_")
            and parts[-1].endswith(".py"))


def _test_definitions(source: str) -> dict:
    """Index definitions by Python scope, rejecting shadowed definitions."""
    tree = ast.parse(source)
    compile(tree, "<redelivery>", "exec")
    definitions = {}
    lines = source.splitlines(keepends=True)

    def visit(node, scope):
        for child in ast.iter_child_nodes(node):
            nested = scope
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                nested = (*scope, child.name)
                if nested in definitions:
                    raise ValueError("duplicate definition: " + ".".join(nested))
                if isinstance(child, ast.ClassDef):
                    body = child.body
                    child.body = []
                    definitions[nested] = ast.dump(child, include_attributes=False)
                    child.body = body
                else:
                    start = min([child.lineno] + [d.lineno for d in child.decorator_list])
                    definitions[nested] = "".join(lines[start - 1:child.end_lineno])
            visit(child, nested)

    visit(tree, ())
    return definitions


def _line_edits(base: list[str], side: list[str]) -> list:
    return [(start, end, side[left:right])
            for tag, start, end, left, right in
            SequenceMatcher(None, base, side, autojunk=False).get_opcodes()
            if tag != "equal"]


def _independent_insertions(left: list[str], right: list[str]) -> bool:
    """Only complete, separately named test definitions may share a boundary."""
    def names(lines):
        nodes = ast.parse(textwrap.dedent("".join(lines))).body
        if not nodes or any(not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                            or not n.name.startswith("test") for n in nodes):
            return None
        return {n.name for n in nodes}
    try:
        ours, theirs = names(left), names(right)
        return ours is not None and theirs is not None and ours.isdisjoint(theirs)
    except SyntaxError:
        return False


def compose_test_module(base: str, candidate: str, main: str) -> str:
    """Compose disjoint three-way line hunks; never combine competing tests."""
    original, ours, theirs = map(_test_definitions, (base, candidate, main))
    keys = set(original) | set(ours) | set(theirs)
    changed_ours = {k for k in keys if original.get(k) != ours.get(k)}
    changed_theirs = {k for k in keys if original.get(k) != theirs.get(k)}
    if changed_ours & changed_theirs:
        raise ValueError("competing definition edits")
    lines = base.splitlines(keepends=True)
    left = _line_edits(lines, candidate.splitlines(keepends=True))
    right = _line_edits(lines, main.splitlines(keepends=True))
    for start, end, replacement in left:
        for other_start, other_end, other in right:
            if start == end == other_start == other_end:
                if not _independent_insertions(replacement, other):
                    raise ValueError("competing insertions")
            elif (max(start, other_start) < min(end, other_end)
                  or start < other_start < end or other_start < start < other_end):
                raise ValueError("overlapping hunks")
    # Apply replacements before insertions at the same starting boundary.
    # Stable ordering preserves each side's own inserted lines verbatim.
    for start, end, replacement in sorted(left + right, key=lambda e: (e[0], e[1]), reverse=True):
        lines[start:end] = replacement
    composed = "".join(lines)
    _test_definitions(composed)
    return composed


def shape_subject(
    model_subject: str | None,
    fallback_title: str | None = None,
    *,
    limit: int = _COMMIT_SUBJECT_LIMIT,
) -> str:
    """Return a commit subject of at most `limit` chars, cut at a word boundary.

    - Return the model's subject unchanged when non-empty and already <= limit.
    - Otherwise cut at the last word boundary <= limit from the model subject
      when such a boundary exists.
    - Otherwise derive from the fallback title's words at a word boundary.
    - When even the fallback's first word exceeds the limit, return the
      constant 'mission' as the lossy-but-compliant last resort.
    Never returns an empty string and never cuts mid-word.
    """
    # Primary: model's own subject
    if isinstance(model_subject, str):
        primary = model_subject.strip()
    elif model_subject is not None:
        primary = str(model_subject).strip()
    else:
        primary = ""
    if primary:
        if len(primary) <= limit and primary:
            return primary
        # Over limit: try word-boundary cut from primary
        cut = primary[:limit]
        boundary = cut.rfind(" ")
        if boundary > 0:
            shaped = cut[:boundary].rstrip()
            if shaped:
                return shaped
        # No word boundary in primary -> fall through to fallback
    # Fallback: delivery title / goal / mission id words
    if isinstance(fallback_title, str):
        fallback = fallback_title.strip()
    elif fallback_title is not None:
        fallback = str(fallback_title).strip()
    else:
        fallback = ""
    if fallback:
        # Normalize whitespace for fallback
        fallback_norm = " ".join(fallback.split())
        if not fallback_norm:
            return "mission"
        if len(fallback_norm) <= limit:
            return fallback_norm
        cut = fallback_norm[:limit]
        boundary = cut.rfind(" ")
        if boundary > 0:
            shaped = cut[:boundary].rstrip()
            if shaped:
                return shaped
        # No boundary or first word too long -> last resort
        first_word = fallback_norm.split(" ", 1)[0]
        if len(first_word) > limit:
            return "mission"
        # Edge: fallback has space but boundary was 0 (should not happen)
        return "mission"
    return "mission"


# Aliases for test import flexibility
shaped_subject = shape_subject
shape_commit_subject = shape_subject
shape_subject_with_fallback = shape_subject


class AllocationStatus(str, Enum):
    ALLOCATED = "allocated"
    REMOVED = "removed"


class WorktreeError(RuntimeError):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(code if not detail else f"{code}: {detail}")


class WorktreeInspectionError(WorktreeError, GitInspectionError):
    """Read-side worktree evidence failed without changing mutation errors."""

    def __init__(self, code: str, detail: str = "", *, operation: str,
                 stage: str, remediation: str | None = None) -> None:
        self.code = code
        self.detail = detail
        self.operation = operation
        self.stage = stage
        self.remediation = remediation or remediation_for(code)
        RuntimeError.__init__(
            self, code if not detail else f"{code}: {detail}")

    def to_evidence(self) -> dict[str, str]:
        return {"code": self.code, "operation": self.operation,
                "stage": self.stage, "detail": self.detail[:2000],
                "remediation": self.remediation}

    def blocking_reason(self, prefix: str) -> str:
        return f"{prefix}: {self.code} — {self.remediation}"[:400]


@dataclass(frozen=True)
class LiveDiff:
    """A mid-run judgment observation of the live (uncommitted) worktree.

    Two strictly separated concerns live here, and they must NEVER be
    conflated (a prior run measured thresholds off the truncated prompt
    string and mis-fired):

    - ``line_delta`` is the REAL, untruncated size of the in-progress work
      — tracked adds+removes from ``git diff --numstat`` against the base
      commit, PLUS the full on-disk line count of every untracked file. It
      drives the checkpoint thresholds. It never passes through any
      character cap.
    - ``diff_text`` is a bounded PRESENTATION of the same changes for the
      model payload only. Truncating it cannot change ``line_delta``.
    """

    line_delta: int
    diff_text: str
    files: list[str]
    lines_added: int
    lines_removed: int
    untracked_lines: int

    def stats(self) -> dict[str, object]:
        return {
            "line_delta": self.line_delta,
            "lines_added": self.lines_added,
            "lines_removed": self.lines_removed,
            "untracked_lines": self.untracked_lines,
            "files": list(self.files),
        }


@dataclass(frozen=True)
class WorktreeAllocation:
    """Identity only. Lifecycle is never stored — it is derived evidence-first
    by ``resolve_worktree_status`` from durable ``worktree.cleaned`` graph
    Event evidence, falling back to a bounded live check only when no such
    evidence is recorded. This keeps an allocated-but-missing-path or a
    cleaned-but-still-live-directory from ever being representable."""

    run_id: str
    repository_root: str
    base_commit: str
    branch_name: str
    worktree_path: str
    created_at: str

    def to_dict(self) -> dict[str, object]:
        return {
            "run_id": self.run_id,
            "repository_root": self.repository_root,
            "base_commit": self.base_commit,
            "branch_name": self.branch_name,
            "worktree_path": self.worktree_path,
            "created_at": self.created_at,
            "status": resolve_worktree_status(self).value,
        }

    @classmethod
    def from_dict(cls, value: dict[str, object]) -> "WorktreeAllocation":
        """Accept-both transition: legacy payloads may carry a ``status``
        of ``allocated``, ``removed``, ``unknown``, or nothing at all —
        every shape reconstructs identity without raising. The field is
        never restored as state; see ``historical_status`` for a bounded
        read of what a legacy payload once recorded."""
        return cls(
            run_id=str(value["run_id"]),
            repository_root=str(value["repository_root"]),
            base_commit=str(value["base_commit"]),
            branch_name=str(value["branch_name"]),
            worktree_path=str(value["worktree_path"]),
            created_at=str(value["created_at"]),
        )


def resolve_worktree_status(
    allocation: WorktreeAllocation,
    evidence: Any | Callable[[str], bool] | None = None,
) -> AllocationStatus:
    """Evidence-first worktree lifecycle derivation.

    ``evidence`` is either a graph handle (anything exposing ``.neighbors``
    the way ``agentos.graph.Graph`` does) or a narrow reader callable
    ``(run_id) -> bool``. A durable ``worktree.cleaned`` Event for the
    allocation's run wins outright, including over a live directory that
    now occupies the same path after cleanup and reuse — so a
    cleaned-and-reused path correctly reports cleaned rather than
    allocated. Only when no such evidence is recorded (or none is
    supplied) does the bounded live check — does the worktree path exist —
    decide.
    """
    if _cleaned_event_recorded(allocation.run_id, evidence):
        return AllocationStatus.REMOVED
    return (
        AllocationStatus.ALLOCATED
        if Path(allocation.worktree_path).is_dir()
        else AllocationStatus.REMOVED
    )


def _cleaned_event_recorded(run_id: str, evidence: Any) -> bool:
    if evidence is None:
        return False
    if callable(evidence):
        return bool(evidence(run_id))
    try:
        produced = evidence.neighbors(run_id, edge_type="produced", direction="out")
    except GraphError as exc:
        # A remote prepared candidate's allocation is keyed "prepared-<run>",
        # which is never a graph node; the native graph refuses to walk from
        # a missing node. No node means no cleaned event: the live path decides.
        if exc.code != "graph.node_missing":
            raise
        return False
    for _, node in produced:
        if (getattr(node, "type", None) == "Event"
                and node.payload.get("kind") == "worktree.cleaned"):
            return True
    return False


def historical_status(value: dict[str, object]) -> str | None:
    """Time-bounded read of a legacy payload's stored ``status`` field.

    WorktreeAllocation stopped storing lifecycle; sunset-pinned to the
    first graph epoch cut after this lands, once no pre-migration
    allocation payload with a stored status field remains
    (tests/test_sunsets.py).
    """
    raw = value.get("status")
    if raw is None:
        return None
    try:
        return AllocationStatus(str(raw)).value
    except ValueError:
        return None


def resolve_landing(root: Path | str, files: list[str]) -> dict[str, str | None]:
    """Map each changed path to where it really lands, symlinks resolved.

    The value is the landing location relative to the resolved root, so an
    escape reads as ``../...``; it is None when the path cannot be resolved
    (a symlink loop, an unreadable component). Missing trailing components
    (deleted files and directories) are kept lexically under their deepest
    existing ancestor, which is resolved strictly.
    """
    try:
        base = Path(root).resolve(strict=True)
    except (OSError, RuntimeError):
        return {name: None for name in files}
    landing: dict[str, str | None] = {}
    for name in files:
        try:
            existing, missing = base / name, []
            while True:
                try:
                    os.lstat(existing)
                    break
                except (FileNotFoundError, NotADirectoryError):
                    missing.insert(0, existing.name)
                    existing = existing.parent
            target = existing.resolve(strict=True).joinpath(*missing)
        except (OSError, RuntimeError):
            landing[name] = None
            continue
        landing[name] = Path(os.path.relpath(target, base)).as_posix()
    return landing


class WorktreeManager:
    def __init__(self, *, repository_root: Path | str, allocation_root: Path | str) -> None:
        self.repository_root = Path(repository_root).resolve()
        self.allocation_root = Path(allocation_root).resolve()
        if not self.repository_root.is_dir():
            raise WorktreeError("repository_root.missing")
        self.allocation_root.mkdir(parents=True, exist_ok=True)
        if (
            self.allocation_root == self.repository_root
            or self.repository_root in self.allocation_root.parents
        ):
            raise WorktreeError("allocation_root.inside_repository")
        self._repo_common_dir = self._common_dir(self.repository_root)

    def allocate(self, *, run_id: str, base_commit: str, branch_name: str) -> WorktreeAllocation:
        if not _valid_branch(branch_name):
            raise WorktreeError("branch.invalid", branch_name)
        base_commit = self._resolve_base_commit(base_commit)
        self._reject_executable_checkout_configuration(base_commit)
        worktree_path = (self.allocation_root / run_id).resolve()
        if worktree_path.parent != self.allocation_root:
            raise WorktreeError("worktree_path.outside_allocation_root")
        if worktree_path.exists():
            raise WorktreeError("worktree_path.exists")
        self._ensure_branch_absent(branch_name)

        result = self._run_git(
            self.repository_root, "worktree", "add", "-b", branch_name,
            worktree_path.as_posix(), base_commit,
        )
        if result.returncode != 0:
            raise WorktreeError("git.worktree_add_failed", _bounded(result.stderr))
        allocation = WorktreeAllocation(
            run_id=run_id,
            repository_root=self.repository_root.as_posix(),
            base_commit=base_commit,
            branch_name=branch_name,
            worktree_path=worktree_path.as_posix(),
            created_at=utc_now(),
        )
        try:
            self._verify_allocation(allocation, require_clean=True)
        except WorktreeError as exc:
            rollback = self._run_git(
                self.repository_root, "worktree", "remove", "--force",
                worktree_path.as_posix(),
            )
            if rollback.returncode != 0:
                raise WorktreeError(
                    "post_create.failed_partial_requires_manual_recovery",
                    f"{exc}; rollback: {_bounded(rollback.stderr)}",
                ) from exc
            raise WorktreeError("post_create.verification_failed_rolled_back", str(exc)) from exc
        return allocation

    def ensure_allocation(
        self, *, run_id: str, base_commit: str, branch_name: str,
    ) -> WorktreeAllocation:
        """Create an allocation or re-adopt its exact clean base identity."""
        path = (self.allocation_root / run_id).resolve()
        if not path.exists():
            return self.allocate(
                run_id=run_id, base_commit=base_commit,
                branch_name=branch_name)
        allocation = WorktreeAllocation(
            run_id=run_id,
            repository_root=self.repository_root.as_posix(),
            base_commit=self._resolve_base_commit(base_commit),
            branch_name=branch_name,
            worktree_path=path.as_posix(),
            created_at=utc_now(),
        )
        self._verify_allocation(allocation, require_clean=True)
        return allocation

    def is_exact_candidate(
        self, allocation: WorktreeAllocation, *, head_commit: str,
    ) -> bool:
        """Return whether this allocation already holds the exact clean head."""
        if not _COMMIT.fullmatch(head_commit):
            raise WorktreeError("candidate.head_invalid")
        try:
            self._verify_allocation(
                allocation, require_clean=True, expected_head=head_commit)
        except WorktreeError as exc:
            if exc.code == "allocation.head_mismatch":
                return False
            raise
        ancestor = self._run_git(
            self.repository_root, "merge-base", "--is-ancestor",
            allocation.base_commit, head_commit,
        )
        if ancestor.returncode != 0:
            raise WorktreeError("candidate.base_not_ancestor")
        return True

    def verify_allocation(
        self, allocation: WorktreeAllocation, *,
        expected_head: str | None = None,
    ) -> None:
        """Public identity check for a durable allocation record."""
        self._verify_allocation(
            allocation, require_clean=True, expected_head=expected_head)

    def materialize_exact_candidate(
        self, allocation: WorktreeAllocation, *, head_commit: str,
    ) -> WorktreeAllocation:
        """Bind an existing clean allocation to one fetched candidate head."""
        if not _COMMIT.fullmatch(head_commit):
            raise WorktreeError("candidate.head_invalid")
        try:
            if self.is_exact_candidate(
                    allocation, head_commit=head_commit):
                return allocation
            self._verify_allocation(allocation, require_clean=True)
            ancestor = self._run_git(
                self.repository_root, "merge-base", "--is-ancestor",
                allocation.base_commit, head_commit,
            )
            if ancestor.returncode != 0:
                raise WorktreeError("candidate.base_not_ancestor")
            self._git(Path(allocation.worktree_path), "reset", "--hard", head_commit)
            if self.observe_head(allocation) != head_commit or self.is_dirty(allocation):
                raise WorktreeError("candidate.materialization_mismatch")
        except Exception:
            try: self.cleanup(allocation, force=True)
            except Exception: pass
            raise
        return allocation

    def cleanup(
        self, allocation: WorktreeAllocation, *, force: bool = False,
        evidence: Any | Callable[[str], bool] | None = None,
    ) -> WorktreeAllocation:
        """Idempotent against evidence-first derivation: a repeat call
        against an allocation already reported cleaned (durable evidence,
        or a missing path when no evidence is recorded) is a no-op rather
        than raising — and, symmetrically, an allocation whose evidence
        says cleaned is never mutated further even if a live directory now
        occupies the same path (cleaned-and-reused)."""
        if resolve_worktree_status(allocation, evidence) is AllocationStatus.REMOVED:
            return allocation
        args = ["worktree", "remove"]
        if force:
            args.append("--force")
        args.append(allocation.worktree_path)
        result = self._run_git(self.repository_root, *args)
        if result.returncode != 0:
            raise WorktreeError("cleanup.git_remove_failed", _bounded(result.stderr))
        if Path(allocation.worktree_path).exists():
            raise WorktreeError("cleanup.path_still_exists")
        return allocation

    def observe_head(self, allocation: WorktreeAllocation) -> str:
        value = self._inspect_text(
            Path(allocation.worktree_path), "rev-parse", "HEAD",
            operation="worktree.rev-parse", stage="head_resolution")
        try:
            return require_object_id(
                value, operation="worktree.rev-parse", stage="head_resolution")
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc

    def is_dirty(self, allocation: WorktreeAllocation) -> bool:
        output = self._inspect_text(
            Path(allocation.worktree_path),
            "status", "--porcelain", "-z", "--untracked-files=all",
            operation="worktree.status", stage="cleanliness", strip=False,
        )
        try:
            paths, _ = parse_status_z(
                output, operation="worktree.status", stage="cleanliness")
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc
        return bool(paths)

    def commit_all(self, allocation: WorktreeAllocation, *, message: str) -> str:
        """Host-side commit of the executor's work. Sandboxed agents cannot
        write the shared object store (worktree .git is a pointer outside
        their writable root) — so the HARNESS commits, as the old spine did."""
        path = Path(allocation.worktree_path)
        # Shape the subject at the harness seam; preserve the full original
        # message as the body when shaping changed the subject.
        original_message = str(message) if message is not None else ""
        subject = original_message.splitlines()[0] if original_message else ""
        subject_stripped = subject.strip() if subject else ""
        shaped = shape_subject(subject_stripped if subject_stripped else "", None)
        # If shaped equals the stripped subject and is compliant, commit verbatim (byte-identical)
        if subject_stripped and shaped == subject_stripped:
            self._git(path, "add", "-A")
            result = self._run_git(
                path, "-c", "user.name=Agent OS", "-c", "user.email=agentos@local",
                "commit", "-m", original_message,
            )
            if result.returncode != 0:
                raise WorktreeError("commit.failed", _bounded(result.stderr))
            return self._git(path, "rev-parse", "HEAD")
        # Shaping changed the subject (or empty input) -> preserve full original as body
        self._git(path, "add", "-A")
        if original_message:
            result = self._run_git(
                path, "-c", "user.name=Agent OS", "-c", "user.email=agentos@local",
                "commit", "-m", shaped, "-m", original_message,
            )
        else:
            result = self._run_git(
                path, "-c", "user.name=Agent OS", "-c", "user.email=agentos@local",
                "commit", "-m", shaped,
            )
        if result.returncode != 0:
            raise WorktreeError("commit.failed", _bounded(result.stderr))
        return self._git(path, "rev-parse", "HEAD")

    def ensure_head_subject_compliant(
        self, allocation: WorktreeAllocation, fallback_title: str | None = None
    ) -> str:
        """Amend-once: shape the current HEAD's subject with the same rules.

        Returns the (possibly amended) HEAD. If the current subject is already
        compliant, no amend occurs.
        """
        path = Path(allocation.worktree_path)
        head = self._git(path, "rev-parse", "HEAD")
        # Full commit message (subject + body) as stored, without trailing newline stripping nuance
        full_msg_result = self._run_git(path, "log", "-1", "--format=%B")
        if full_msg_result.returncode != 0:
            raise WorktreeError("commit.amend_failed", _bounded(full_msg_result.stderr))
        full_msg = full_msg_result.stdout
        # git log --format=%B ends with a newline; strip only the final newline for comparison
        if full_msg.endswith("\n"):
            full_msg = full_msg[:-1]
        # Subject is first line of full message
        subject = full_msg.splitlines()[0] if full_msg else ""
        shaped = shape_subject(subject, fallback_title)
        if shaped == subject.strip():
            return head
        # Amend the commit: shaped subject as new subject, full original message as body
        # Preserve body exactly as `full_msg` via second -m paragraph
        result = self._run_git(
            path,
            "-c", "user.name=Agent OS",
            "-c", "user.email=agentos@local",
            "commit", "--amend", "-m", shaped, "-m", full_msg,
        )
        if result.returncode != 0:
            raise WorktreeError("commit.amend_failed", _bounded(result.stderr))
        return self._git(path, "rev-parse", "HEAD")

    def test_redelivery_gate(
        self, remote, record, *, base: str, candidate: str, payload: dict,
        output_root: Path, state_root: Path, protected_verifier=None, operation_factory=None,
    ) -> dict | None:
        """Compose eligible test conflicts in scratch, then check the exact head."""
        from contextlib import nullcontext
        try:
            ancestor = self._git(self.repository_root, "merge-base", candidate, base)
            changed = [set(self._git(self.repository_root, "diff", "--name-only", "-z",
                                     ancestor, revision).split("\0"))
                       for revision in (candidate, base)]
        except WorktreeError:
            return None
        shared_tests = any(composable_test_path(p) for p in changed[0] & changed[1])
        if not shared_tests and _GATE_MANIFEST_PATH not in changed[0] & changed[1]:
            return None  # Preserve the established baselines-only path.
        evidence = dict(base=base, candidate=candidate, prospective=None,
                        disposition="textual_conflicts", conflicts=[])
        prepared = None
        if operation_factory is not None:
            _, prepared = operation_factory.reserve()
        directory = (nullcontext(operation_factory.worktree.parent) if operation_factory is not None
                     else tempfile.TemporaryDirectory(prefix="agentos-test-redelivery-"))
        with directory as parent:
            scratch = operation_factory.worktree if operation_factory is not None else Path(parent) / "worktree"
            try:
                if prepared is not None:
                    head = prepared.payload["head_commit"]
                    if self._git(self.repository_root, "rev-parse", operation_factory.ref) != head:
                        raise WorktreeError("redelivery.retained_ref_changed")
                    if not scratch.exists():
                        self._git(self.repository_root, "worktree", "add", "--force", "--detach", str(scratch), head)
                    evidence = json.loads(json.dumps(prepared.payload["redelivery_evidence"]))
                else:
                    if operation_factory is not None and (scratch.exists() or self._run_git(
                            self.repository_root, "show-ref", "--verify", "--quiet", operation_factory.ref).returncode != 1):
                        raise WorktreeError("redelivery.preparation_already_exists")
                    self._git(self.repository_root, "worktree", "add", "--detach", str(scratch), candidate)
                    merge = self._run_git(scratch, "-c", "user.name=Agent OS", "-c",
                        "user.email=agentos@local", "merge", "--no-commit", "--no-ff", base)
                    conflicts = self._git(scratch, "diff", "--name-only", "-z", "--diff-filter=U")
                    paths = sorted(filter(None, conflicts.split("\0")))
                    evidence["conflicts"] = paths
                    if not shared_tests and _GATE_MANIFEST_PATH not in paths:
                        return None
                    if _GATE_MANIFEST_PATH in paths:
                        if paths != [_GATE_MANIFEST_PATH]:
                            return evidence
                        self._compose_redelivery_manifest(scratch, ancestor, candidate, base)
                        evidence["manifest_composition"] = {"path": _GATE_MANIFEST_PATH, "method": "additive_canonical_lanes"}
                    elif ((merge.returncode and not paths)
                            or any(p != _SLOPCHECK_BASELINES_PATH and not composable_test_path(p) for p in paths)):
                        return evidence
                    if _GATE_MANIFEST_PATH not in paths:
                        test_paths = sorted(p for p in changed[0] | changed[1] if composable_test_path(p))
                        for name in test_paths:
                            modes = [self._git(scratch, "ls-tree", revision, "--", name)
                                     for revision in (ancestor, candidate, base)]
                            if modes[0] and not all(modes):
                                raise ValueError("test deletion requires owner resolution")
                            versions = [self._redelivery_test_source(scratch, revision, name)
                                        for revision in (ancestor, candidate, base)]
                            content = compose_test_module(*versions)
                            target = scratch / name
                            if target.is_symlink():
                                raise ValueError("test symlink")
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_text(content, encoding="utf-8")
                            self._git(scratch, "add", "--", name)
                        evidence["test_composition"] = {"paths": test_paths, "method": "three_way_line_hunks"}
                        baseline_path = scratch / _SLOPCHECK_BASELINES_PATH
                        if baseline_path.is_symlink():
                            raise ValueError("baseline is not a regular file")
                        if baseline_path.exists():
                            from .deliver import regenerate_ratchet_baselines
                            resolution = regenerate_ratchet_baselines(self.repository_root, scratch, candidate=candidate, base=base)
                            if resolution is None:
                                raise ValueError("baseline regeneration unavailable")
                            baseline_path.write_text(resolution["content"], encoding="utf-8")
                            self._git(scratch, "add", "--", _SLOPCHECK_BASELINES_PATH)
                            evidence["baseline_regeneration"] = resolution["regenerated"]
                    if self._git(scratch, "diff", "--name-only", "--diff-filter=U"):
                        raise ValueError("unresolved conflicts")
                    self._git(scratch, "-c", "user.name=Agent OS", "-c", "user.email=agentos@local", "commit", "--no-edit")
                    head = self._git(scratch, "rev-parse", "HEAD")
                    evidence["prospective"] = head
                    if operation_factory is not None:
                        self._git(self.repository_root, "update-ref", operation_factory.ref, head, "0" * 40)
                if operation_factory is not None:
                    operation_factory.prepare(head, evidence)
                evidence.update(self._verify_test_redelivery(
                    scratch, base=base, head=head, payload=payload,
                    output_root=output_root, state_root=state_root, operation_factory=operation_factory))
                if evidence["disposition"] != "green":
                    return evidence
                if protected_verifier is not None:
                    protected = protected_verifier(scratch, head)
                    evidence["protected_acceptance"] = protected
                    if protected.get("passed") is not True:
                        evidence["disposition"] = "protected_acceptance_failed"
                        return evidence
                if (self._git(scratch, "rev-parse", "HEAD") != head
                        or self._git(scratch, "status", "--porcelain", "--untracked-files=all")):
                    evidence["disposition"] = "verification_changed_candidate"
                elif remote.resolve_merge_inputs(record) != {"base": base, "candidate": candidate}:
                    evidence["disposition"] = "stale_inputs"
                return evidence
            except (ValueError, SyntaxError, WorktreeError, OSError) as exc:
                evidence.update(disposition="textual_conflicts", output=_bounded(str(exc)))
                return evidence
            finally:
                if scratch.exists() and (operation_factory is None or operation_factory.result_retained()):
                    self._git(self.repository_root, "worktree", "remove", "--force", str(scratch))

    def _compose_redelivery_manifest(self, scratch, ancestor, candidate, base):
        from tools.test_gate import load_gate_registry, discover_modules, partition_modules
        from ..test_impact import _gate_manifest_registry

        for revision in (ancestor, candidate, base):
            _gate_manifest_registry(scratch, revision)
        content = compose_gate_manifest(*(self._redelivery_test_source(scratch, revision, _GATE_MANIFEST_PATH)
                                          for revision in (ancestor, candidate, base)))
        target = scratch / _GATE_MANIFEST_PATH
        if target.is_symlink():
            raise ValueError("manifest is not a regular file")
        target.write_text(content, encoding="utf-8")
        try:
            registry = load_gate_registry(target)
            partition_modules(discover_modules(scratch / "tests"), len(registry.canonical_lanes),
                              lane_map=registry.canonical_lanes)
        except RuntimeError as exc:
            raise ValueError(str(exc)) from exc
        self._git(scratch, "add", "--", _GATE_MANIFEST_PATH)

    def _redelivery_test_source(self, path: Path, revision: str, name: str) -> str:
        entry = self._git(path, "ls-tree", revision, "--", name)
        if not entry:
            return ""
        if entry.split()[0] not in {"100644", "100755"}:
            raise ValueError("test is not a regular file")
        result = self._run_git(path, "show", f"{revision}:{name}")
        if result.returncode:
            raise ValueError("test blob unavailable")
        return result.stdout

    def _verify_test_redelivery(
        self, scratch: Path, *, base: str, head: str, payload: dict,
        output_root: Path, state_root: Path, operation_factory=None,
    ) -> dict:
        from ..manifest import generate_manifest
        from ..mission import enforced_network_destinations
        from ..test_impact import execute_impacted_verification
        from .fly_verify import verification_runner
        if not mission_contract(payload).verification_commands:
            return {"disposition": "verification_unavailable"}
        manifest = generate_manifest(scratch, base, head)
        runner = verification_runner(
            output_root=output_root / head, worktree=str(scratch),
            repository_root=str(self.repository_root), state_root=state_root, operation_factory=operation_factory)
        completed = False
        try:
            execution = execute_impacted_verification(
                runner, repository=scratch, changed_manifest=manifest,
                manifest_payload=manifest.to_dict(), payload=payload,
                destinations=enforced_network_destinations(payload))
            completed = True
            return {"disposition": "green" if execution.ok else "verification_failed",
                    "verification_head": head, "verification_base": base,
                    "verification_observations": execution.observations,
                    "test_impact": execution.event, "output": execution.failure_evidence}
        finally:
            close = getattr(runner, "close", None)
            if close is not None:
                close(completed=completed)

    def mechanical_redelivery(
        self, allocation: WorktreeAllocation, *, expected_head: str,
        old_base: str, new_base: str, base_branch: str,
        canonical_argv: list[str], timeout: int = 300,
    ) -> dict[str, object]:
        """Rebase a reviewed contribution by a mechanical merge, fail closed.

        All mutation is confined to the allocated mission worktree.  Every
        unsuccessful return restores its exact prior HEAD and a clean index and
        working tree; callers may therefore record evidence and retry without
        accidentally reviewing or delivering the transient merge.
        """
        path = Path(allocation.worktree_path)
        evidence: dict[str, object] = {
            "old_base": old_base, "new_base": new_base,
            "old_head": expected_head, "new_head": None,
            "canonical_command": " ".join(canonical_argv),
            "canonical_result": {"exit_code": None, "output": ""},
            "disposition": "operational_failure",
        }
        mutated = False
        success = False
        mechanical_paths: set[str] = set()
        try:
            self._verify_redelivery_allocation(allocation, expected_head)
            fetch = self._run_git(
                path, "-c", "protocol.https.allow=always",
                "-c", "protocol.ssh.allow=always",
                "-c", "protocol.file.allow=always",
                "fetch", "--quiet", "origin", base_branch,
                github_credentials=True)
            if fetch.returncode:
                raise WorktreeError("redelivery.fetch_failed", _bounded(fetch.stderr))
            observed_base = self._git(path, "rev-parse", "--verify",
                                      f"origin/{base_branch}^{{commit}}")
            if observed_base != new_base:
                raise WorktreeError(
                    "redelivery.base_lease_changed",
                    f"expected {new_base}; observed {observed_base}")
            for value, label in ((old_base, "old_base"),
                                 (expected_head, "old_head"),
                                 (new_base, "new_base")):
                resolved = self._git(path, "rev-parse", "--verify",
                                     f"{value}^{{commit}}")
                if resolved != value:
                    raise WorktreeError(f"redelivery.{label}_invalid")
            before = self._contribution_evidence(path, old_base, expected_head)
            merge = self._run_git(
                path, "-c", "user.name=Agent OS",
                "-c", "user.email=agentos@local", "merge", "--no-edit", new_base)
            mutated = True
            if merge.returncode:
                conflicts = self._run_git(
                    path, "diff", "--name-only", "-z", "--diff-filter=U")
                if conflicts.returncode:
                    raise WorktreeError(
                        "redelivery.conflict_inspection_failed",
                        _bounded(conflicts.stderr))
                conflict_paths = sorted(set(filter(
                    None, conflicts.stdout.split("\0"))))
                evidence.update(
                    disposition="textual_conflicts",
                    conflicts=conflict_paths,
                    merge_output=_bounded(merge.stdout + merge.stderr))
                if (not conflict_paths or any(
                        p != _SLOPCHECK_BASELINES_PATH and p not in _REGISTRY_CONFLICT_PATHS
                        for p in conflict_paths)):
                    return evidence
                if conflict_paths != [_SLOPCHECK_BASELINES_PATH]:
                    try:
                        composition = self._compose_redelivery_registries(
                            path, expected_head, new_base, conflict_paths,
                            timeout=timeout)
                    except (ValueError, SyntaxError, OSError) as exc:
                        evidence["registry_composition"] = {
                            "refused": _bounded(str(exc))}
                        return evidence
                    evidence["registry_composition"] = composition
                    mechanical_paths.update(composition["paths"])
                if _SLOPCHECK_BASELINES_PATH in conflict_paths:
                    resolution = self._recompute_redelivery_baselines(
                        path, timeout=timeout)
                    evidence["conflict_resolution"] = resolution
                    mechanical_paths.add(_SLOPCHECK_BASELINES_PATH)
                finish = self._run_git(
                    path, "-c", "user.name=Agent OS",
                    "-c", "user.email=agentos@local",
                    "commit", "--no-edit")
                if finish.returncode:
                    evidence.update(
                        disposition="baseline_resolution_commit_failed",
                        resolution_output=_bounded(
                            finish.stdout + finish.stderr))
                    return evidence
                before = self._contribution_evidence(
                    path, old_base, expected_head,
                    excluded_paths=mechanical_paths)
            new_head = self._git(path, "rev-parse", "HEAD")
            evidence["new_head"] = new_head
            if "conflict_resolution" in evidence:
                evidence["conflict_resolution"]["resulting_head"] = new_head
            if "registry_composition" in evidence:
                evidence["registry_composition"]["resulting_head"] = new_head
            after = self._contribution_evidence(
                path, new_base, new_head,
                excluded_paths=mechanical_paths or None)
            changed = sorted(set(before["paths"]) | set(after["paths"]))
            changed = [p for p in changed
                       if before["paths"].get(p) != after["paths"].get(p)]
            comparison = {
                "before_digest": before["digest"],
                "after_digest": after["digest"],
                "equivalent": before["patch"] == after["patch"],
                "summary": {
                    "changed_paths": changed[:100],
                    "changed_paths_truncated": len(changed) > 100,
                    "before_added": before["added"],
                    "before_removed": before["removed"],
                    "after_added": after["added"],
                    "after_removed": after["removed"],
                },
            }
            if mechanical_paths:
                comparison["allowed_mechanical_changes"] = sorted(
                    mechanical_paths)
            evidence["diff_of_diffs"] = comparison
            if not comparison["equivalent"]:
                evidence["disposition"] = "content_delta"
                return evidence
            if not canonical_argv:
                evidence["disposition"] = "canonical_gate_unavailable"
                evidence["canonical_result"] = {
                    "exit_code": None,
                    "output": "repository has no observed canonical verification command",
                }
                return evidence
            try:
                gate = subprocess.run(
                    canonical_argv, cwd=path, env=_GIT_ENV, text=True,
                    capture_output=True, check=False, shell=False,
                    timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                evidence["disposition"] = "canonical_gate_timeout"
                evidence["canonical_result"] = {
                    "exit_code": None,
                    "output": _timeout_output(exc),
                }
                return evidence
            except (OSError, ValueError) as exc:
                evidence["disposition"] = "canonical_gate_error"
                evidence["canonical_result"] = {
                    "exit_code": None, "output": _bounded(str(exc))}
                return evidence
            evidence["canonical_result"] = {
                "exit_code": gate.returncode,
                "output": _bounded(gate.stdout + gate.stderr),
            }
            if gate.returncode:
                evidence["disposition"] = "canonical_gate_failed"
                return evidence
            if self._git(path, "status", "--porcelain", "--untracked-files=all"):
                evidence["disposition"] = "verification_dirtied_worktree"
                return evidence
            evidence["disposition"] = "ready_to_push"
            success = True
            return evidence
        except WorktreeError as exc:
            evidence.update(disposition=exc.code, error=str(exc)[:2000])
            return evidence
        finally:
            if mutated and not success:
                rollback = self._run_git(path, "reset", "--hard", expected_head)
                clean = self._run_git(path, "clean", "-fd")
                evidence["rollback"] = {
                    "head": (self._run_git(path, "rev-parse", "HEAD").stdout.strip()),
                    "clean": not bool(self._run_git(
                        path, "status", "--porcelain", "--untracked-files=all").stdout),
                    "ok": rollback.returncode == 0 and clean.returncode == 0,
                }

    def restore_redelivery_head(
        self, allocation: WorktreeAllocation, *, expected_head: str,
    ) -> dict[str, object]:
        """Restore a successful-but-unpushed local redelivery transaction."""
        path = Path(allocation.worktree_path)
        reset = self._run_git(path, "reset", "--hard", expected_head)
        clean = self._run_git(path, "clean", "-fd")
        head = self._run_git(path, "rev-parse", "HEAD").stdout.strip()
        dirty = self._run_git(
            path, "status", "--porcelain", "--untracked-files=all").stdout
        return {"head": head, "clean": not bool(dirty),
                "ok": reset.returncode == 0 and clean.returncode == 0
                and head == expected_head and not dirty}

    def _verify_redelivery_allocation(
        self, allocation: WorktreeAllocation, expected_head: str,
    ) -> None:
        path = Path(allocation.worktree_path).resolve()
        if path.parent != self.allocation_root or not path.is_dir():
            raise WorktreeError("redelivery.allocation_invalid")
        if self._common_dir(path) != self._repo_common_dir:
            raise WorktreeError("redelivery.git_common_dir_mismatch")
        if self._git(path, "symbolic-ref", "--short", "HEAD") != allocation.branch_name:
            raise WorktreeError("redelivery.branch_mismatch")
        if self._git(path, "rev-parse", "HEAD") != expected_head:
            raise WorktreeError("redelivery.head_mismatch")
        if self._git(path, "status", "--porcelain", "--untracked-files=all"):
            raise WorktreeError("redelivery.worktree_dirty")

    def _compose_redelivery_registries(
        self, path: Path, candidate: str, main: str, conflicts: list[str],
        *, timeout: int,
    ) -> dict[str, object]:
        """Resolve disjoint registry additions from the common ancestor, the
        reviewed candidate and current main; regenerate the feature document."""
        ancestors = self._git(path, "merge-base", "--all", candidate, main).split()
        if len(ancestors) != 1:
            raise ValueError("registry composition needs one common ancestor")
        revisions = (ancestors[0], candidate, main)
        composed = []
        for name, compose in ((_ARCHITECTURE_MODULES_PATH, compose_architecture_modules),
                              (_FEATURE_REGISTRY_PATH, compose_feature_registry)):
            if name in conflicts:
                self._write_composed(path, name, compose(*(
                    self._redelivery_test_source(path, revision, name)
                    for revision in revisions)))
                composed.append(name)
        target = path / _FEATURE_DOC_PATH
        if _FEATURE_DOC_PATH in conflicts or (
                composed and target.is_file() and (path / _FEATURE_REGISTRY_PATH).is_file()):
            documents = [self._redelivery_test_source(path, revision, _FEATURE_DOC_PATH)
                         for revision in revisions]
            for revision, document in zip(revisions[1:], documents[1:]):
                if document != documents[0] and document != self._render_feature_document(
                        *(self._redelivery_test_source(path, revision, name)
                          for name in (_FEATURE_REGISTRY_PATH, _ARCHITECTURE_MODULES_PATH)),
                        timeout=timeout):
                    raise ValueError("documentation edits are not explained by the registry output")
            sources = []
            for name in (_FEATURE_REGISTRY_PATH, _ARCHITECTURE_MODULES_PATH):
                if (path / name).is_symlink():
                    raise ValueError(f"{name} is not a regular file")
                sources.append((path / name).read_text(encoding="utf-8"))
            self._write_composed(path, _FEATURE_DOC_PATH,
                                 self._render_feature_document(*sources, timeout=timeout))
            composed.append(_FEATURE_DOC_PATH)
        return {"ancestor": ancestors[0], "paths": composed,
                "method": "disjoint_registry_additions",
                "documentation": ("agentos.feature_registry.render_document"
                                  if _FEATURE_DOC_PATH in composed else None),
                "resulting_head": None}

    def _write_composed(self, path: Path, name: str, content: str) -> None:
        target = path / name
        if target.is_symlink():
            raise ValueError(f"{name} is not a regular file")
        target.write_text(content, encoding="utf-8")
        self._git(path, "add", "--", name)

    def _render_feature_document(
        self, registry: str, modules: str, *, timeout: int,
    ) -> str:
        """Run the revision's own renderer outside the worktree."""
        if not registry or not modules:
            raise ValueError("feature registry or module map unavailable")
        env = {name: value for name, value in os.environ.items()
               if not name.startswith("AGENTOS_")}
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        with tempfile.TemporaryDirectory(prefix="agentos-feature-render-") as root:
            source = Path(root) / _FEATURE_REGISTRY_PATH
            source.parent.mkdir(parents=True)
            source.write_text(registry, encoding="utf-8")
            (Path(root) / _ARCHITECTURE_MODULES_PATH).write_text(modules, encoding="utf-8")
            try:
                completed = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", _RENDER_FEATURE_DOCUMENT, str(source)],
                    cwd=root, env=env, text=True, capture_output=True,
                    check=False, shell=False, timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                raise ValueError("feature document render timed out") from exc
        if completed.returncode:
            raise ValueError("feature document render failed: "
                             + _bounded(completed.stderr or completed.stdout))
        return completed.stdout

    def _recompute_redelivery_baselines(
        self, path: Path, *, timeout: int,
    ) -> dict[str, object]:
        """Resolve the one approved generated-file conflict mechanically."""
        checkout = self._run_git(
            path, "checkout", "--ours", "--", _SLOPCHECK_BASELINES_PATH)
        if checkout.returncode:
            raise WorktreeError(
                "redelivery.baseline_selection_failed",
                _bounded(checkout.stderr))

        argv = [
            sys.executable, "-B", "tools/slopcheck.py",
            "ratchet-baselines", "--write"]
        env = {
            name: value for name, value in os.environ.items()
            if not name.startswith("AGENTOS_")
        }
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        try:
            completed = subprocess.run(
                argv, cwd=path, env=env, text=True, capture_output=True,
                check=False, shell=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise WorktreeError(
                "redelivery.baseline_recompute_timeout",
                _timeout_output(exc)) from exc
        except (OSError, ValueError) as exc:
            raise WorktreeError(
                "redelivery.baseline_recompute_error", str(exc)) from exc
        if completed.returncode:
            raise WorktreeError(
                "redelivery.baseline_recompute_failed",
                _bounded(completed.stderr or completed.stdout))
        try:
            changes = json.loads(completed.stdout)
        except ValueError as exc:
            raise WorktreeError(
                "redelivery.baseline_recompute_invalid",
                f"invalid JSON output: {exc}") from exc
        if not isinstance(changes, list) or not all(
                isinstance(item, list) and len(item) == 3
                and isinstance(item[0], str) for item in changes):
            raise WorktreeError(
                "redelivery.baseline_recompute_invalid",
                "output is not a list of measure changes")

        unstaged = self._run_git(path, "diff", "--name-only", "-z")
        if unstaged.returncode:
            raise WorktreeError(
                "redelivery.baseline_recompute_inspection_failed",
                _bounded(unstaged.stderr))
        unstaged_paths = sorted(set(filter(
            None, unstaged.stdout.split("\0"))))
        if unstaged_paths != [_SLOPCHECK_BASELINES_PATH]:
            raise WorktreeError(
                "redelivery.baseline_recompute_touched_other_paths",
                ", ".join(unstaged_paths))
        stage = self._run_git(path, "add", "--", _SLOPCHECK_BASELINES_PATH)
        if stage.returncode:
            raise WorktreeError(
                "redelivery.baseline_recompute_stage_failed",
                _bounded(stage.stderr))
        remaining = self._run_git(
            path, "diff", "--name-only", "-z", "--diff-filter=U")
        if remaining.returncode or remaining.stdout:
            raise WorktreeError(
                "redelivery.baseline_recompute_unresolved",
                _bounded(remaining.stderr or remaining.stdout))
        return {
            "path": _SLOPCHECK_BASELINES_PATH,
            "method": "tools/slopcheck.py ratchet-baselines --write",
            "selected_side": "ours",
            "recomputed_measures": [
                {"measure": item[0], "old": item[1], "new": item[2]}
                for item in changes
            ],
            "resulting_head": None,
        }

    def _contribution_evidence(
        self, path: Path, base: str, head: str,
        *, excluded_paths: set[str] | None = None,
    ) -> dict[str, object]:
        pathspec = ()
        if excluded_paths:
            pathspec = (
                "--", ".", *(f":(exclude){name}"
                              for name in sorted(excluded_paths)))
        patch = self._run_git_bytes(
            path, "diff", "--no-ext-diff", "--no-color", "--binary",
            "--full-index", base, head, *pathspec)
        if patch.returncode:
            raise WorktreeError("redelivery.diff_failed", _bounded(
                patch.stderr.decode("utf-8", errors="replace")))
        stats = self._run_git(
            path, "diff", "--no-ext-diff", "--numstat", base, head,
            *pathspec)
        if stats.returncode:
            raise WorktreeError("redelivery.diff_stats_failed", _bounded(stats.stderr))
        paths: dict[str, tuple[str, str]] = {}
        added = removed = 0
        for line in stats.stdout.splitlines():
            parts = line.split("\t", 2)
            if len(parts) != 3:
                continue
            paths[parts[2]] = (parts[0], parts[1])
            if parts[0].isdigit():
                added += int(parts[0])
            if parts[1].isdigit():
                removed += int(parts[1])
        return {"patch": patch.stdout,
                "digest": hashlib.sha256(patch.stdout).hexdigest(),
                "paths": paths, "added": added, "removed": removed}

    def observe_diff_stats(self, allocation: WorktreeAllocation) -> dict[str, object]:
        """Live drift observation that fails on incomplete status or numstat."""
        path = Path(allocation.worktree_path)
        status = self._inspect_text(
            path, "status", "--porcelain", "-z", "--untracked-files=all",
            operation="worktree.status", stage="candidate_stats", strip=False)
        numstat = self._inspect_bytes(
            path, "diff", NO_EXTERNAL_DIFF, "--numstat", "-z",
            allocation.base_commit, "HEAD",
            operation="worktree.diff_numstat", stage="candidate_stats")
        try:
            paths, _ = parse_status_z(
                status, operation="worktree.status", stage="candidate_stats")
            observed = parse_numstat_z(
                numstat, operation="worktree.diff_numstat", stage="candidate_stats")
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc
        files = sorted(set(paths) | set(observed.paths))
        return {"files": files,
                "lines_added": observed.lines_added,
                "lines_removed": observed.lines_removed,
                "landing": resolve_landing(path, files)}

    def observe_candidate_stats(self, allocation: WorktreeAllocation) -> dict:
        """Count committed, dirty, and untracked work; every read fails closed."""
        path = Path(allocation.worktree_path)
        stage = "candidate_stats"
        stats = self.observe_diff_stats(allocation)
        numstat = self._inspect_bytes(  # same hardened git runner as observer
            path, "diff", NO_EXTERNAL_DIFF, "--numstat", "-z",
            allocation.base_commit,
            operation="worktree.diff_numstat", stage=stage)
        observed = parse_numstat_z(
            numstat, operation="worktree.diff_numstat", stage=stage)
        added, removed = observed.lines_added, observed.lines_removed
        status = self._inspect_text(
            path, "status", "--porcelain", "-z", "--untracked-files=all",
            operation="worktree.status", stage=stage, strip=False)
        _, untracked = parse_status_z(
            status, operation="worktree.status", stage=stage)
        for name in untracked:
            lines, _, _ = count_and_preview(
                path / name, 0, operation="worktree.untracked_scan", stage=stage)
            added += lines
        return {"files": list(stats["files"]),
                "lines_added": added, "lines_removed": removed,
                "landing": resolve_landing(path, stats["files"])}

    def observe_live_diff(
        self,
        allocation: WorktreeAllocation,
        *,
        max_untracked_bytes_per_file: int = 20_000,
        max_text_chars: int = 400_000,
    ) -> LiveDiff:
        """Observe the live (uncommitted) worktree for a mid-run checkpoint.

        The executor has not committed, so HEAD is still the base commit and
        all in-progress work lives in the working tree: tracked
        modifications (staged or not) diffed against the base, plus brand-new
        untracked files. This reads BOTH from the working tree — never the
        index — using the module's hardened git binary/env/config, and never
        mutates the index or the tree.

        ``line_delta`` is measured from real, untruncated counts; the two
        ``max_*`` caps bound ONLY ``diff_text`` (the model payload) and are
        applied strictly after measurement.
        """
        path = Path(allocation.worktree_path)
        # 1) Enumerate every touched path; isolate untracked new files. Use the
        #    NUL-delimited porcelain format: git emits paths verbatim there, so
        #    names containing quotes, tabs, newlines, backslashes or non-ASCII
        #    resolve to the right file on disk without decoding git's quoting.
        stage = "live_checkpoint"
        status = self._inspect_text(
            path, "status", "--porcelain", "-z", "--untracked-files=all",
            operation="worktree.status", stage=stage, strip=False)
        try:
            observed_paths, untracked = parse_status_z(
                status, operation="worktree.status", stage=stage)
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc
        files: set[str] = set(observed_paths)
        # 2) REAL tracked line delta vs the base commit (working tree, not the
        #    index): git diff --numstat <base> counts the uncommitted changes.
        numstat = self._inspect_bytes(
            path, "diff", NO_EXTERNAL_DIFF, "--numstat", "-z",
            allocation.base_commit,
            operation="worktree.diff_numstat", stage=stage)
        try:
            observed = parse_numstat_z(
                numstat, operation="worktree.diff_numstat", stage=stage)
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc
        files.update(observed.paths)
        added, removed = observed.lines_added, observed.lines_removed
        # 3) REAL untracked line counts, streamed from disk in fixed-size chunks
        #    so an arbitrarily large untracked file is never loaded whole into
        #    memory. The count is unbounded; only the payload preview below is
        #    capped (per file by ``max_untracked_bytes_per_file``).
        untracked_lines = 0
        untracked_blocks: list[str] = []
        for name in sorted(untracked):
            try:
                lines, preview, truncated = count_and_preview(
                    path / name, max_untracked_bytes_per_file,
                    operation="worktree.untracked_scan", stage=stage)
            except GitInspectionError as exc:
                raise self._inspection_error(exc) from exc
            untracked_lines += lines
            block = f"--- untracked: {name} ---\n" + preview
            if truncated:
                block += "\n[untracked file truncated]"
            untracked_blocks.append(block)
        # 4) Tracked unified diff text for the model payload only. This is the
        #    presentation concern; it does NOT feed line_delta.
        tracked_diff = self._inspect_text(
            path, "diff", NO_EXTERNAL_DIFF, allocation.base_commit,
            operation="worktree.diff_text", stage=stage, strip=False)
        line_delta = added + removed + untracked_lines
        diff_text = tracked_diff
        if untracked_blocks:
            joined = "\n".join(untracked_blocks)
            diff_text = f"{diff_text}\n{joined}" if diff_text else joined
        if len(diff_text) > max_text_chars:
            diff_text = diff_text[:max_text_chars] + "\n[diff text truncated]"
        return LiveDiff(
            line_delta=line_delta, diff_text=diff_text, files=sorted(files),
            lines_added=added, lines_removed=removed, untracked_lines=untracked_lines,
        )

    def _resolve_base_commit(self, base_commit: str) -> str:
        if not _COMMIT.fullmatch(base_commit):
            raise WorktreeError("base_commit.invalid", base_commit)
        result = self._run_git(
            self.repository_root, "rev-parse", "--verify", f"{base_commit}^{{commit}}",
        )
        if result.returncode != 0:
            raise WorktreeError("base_commit.unavailable", _bounded(result.stderr))
        resolved = result.stdout.strip()
        if resolved != base_commit:
            raise WorktreeError("base_commit.mismatch")
        return resolved

    def _ensure_branch_absent(self, branch_name: str) -> None:
        for ref in (f"refs/heads/{branch_name}", f"refs/remotes/origin/{branch_name}"):
            result = self._run_git(self.repository_root, "show-ref", "--verify", "--quiet", ref)
            if result.returncode == 0:
                raise WorktreeError("branch.exists", ref)
            if result.returncode != 1:
                raise WorktreeError("git.branch_check_failed", _bounded(result.stderr))

    def _verify_allocation(
        self, allocation: WorktreeAllocation, *, require_clean: bool,
        expected_head: str | None = None,
    ) -> None:
        path = Path(allocation.worktree_path).resolve()
        if path.parent != self.allocation_root:
            raise WorktreeError("allocation.path_outside_root")
        if not path.is_dir():
            raise WorktreeError("allocation.path_missing")
        if self._common_dir(path) != self._repo_common_dir:
            raise WorktreeError("allocation.git_common_dir_mismatch")
        if self._git(path, "symbolic-ref", "--short", "HEAD") != allocation.branch_name:
            raise WorktreeError("allocation.branch_mismatch")
        if self._git(path, "rev-parse", "HEAD") != (
                expected_head or allocation.base_commit):
            raise WorktreeError("allocation.head_mismatch")
        if require_clean and self._git(path, "status", "--porcelain", "--untracked-files=all"):
            raise WorktreeError("allocation.dirty")

    def _reject_executable_checkout_configuration(self, base_commit: str) -> None:
        """Reject checkout inputs that could execute repository-controlled code."""
        info_attributes = self._repo_common_dir / "info" / "attributes"
        try:
            if info_attributes.is_symlink() or (
                info_attributes.is_file() and info_attributes.stat().st_size
            ):
                raise WorktreeError("git.info_attributes_unsupported")
        except OSError as exc:
            raise WorktreeError("git.info_attributes_unreadable", type(exc).__name__) from exc
        result = self._run_git_bytes(
            self.repository_root, "ls-tree", "-r", "-z", "--name-only", base_commit,
        )
        if result.returncode != 0:
            raise WorktreeError(
                "git.attributes_scan_failed",
                _bounded(result.stderr.decode("utf-8", errors="replace")),
            )
        for raw in result.stdout.split(b"\0"):
            if not raw:
                continue
            path = raw.decode("utf-8", errors="replace")
            if PurePosixPath(path).name != ".gitattributes":
                continue
            blob = self._run_git_bytes(self.repository_root, "show", f"{base_commit}:{path}")
            if blob.returncode != 0:
                raise WorktreeError(
                    "git.attributes_scan_failed",
                    _bounded(blob.stderr.decode("utf-8", errors="replace")),
                )
            if _FILTER_ATTRIBUTE.search(blob.stdout):
                raise WorktreeError("git.executable_filter_attribute_unsupported", path)

    def _common_dir(self, cwd: Path) -> Path:
        value = self._git(cwd, "rev-parse", "--git-common-dir")
        path = Path(value)
        return (cwd / path).resolve() if not path.is_absolute() else path.resolve()

    @staticmethod
    def _inspection_error(exc: GitInspectionError) -> WorktreeInspectionError:
        return WorktreeInspectionError(
            exc.code, exc.detail, operation=exc.operation, stage=exc.stage,
            remediation=exc.remediation)

    def _inspect_text(self, cwd: Path, *args: str, operation: str,
                      stage: str, strip: bool = True) -> str:
        try:
            value = capture(
                list(args), cwd=cwd, operation=operation, stage=stage,
                env=READ_ONLY_ENV, config=READ_ONLY_CONFIG, text=True)
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc
        return value.strip() if strip else value

    def _inspect_bytes(self, cwd: Path, *args: str, operation: str,
                       stage: str) -> bytes:
        try:
            return capture(
                list(args), cwd=cwd, operation=operation, stage=stage,
                env=READ_ONLY_ENV, config=READ_ONLY_CONFIG)
        except GitInspectionError as exc:
            raise self._inspection_error(exc) from exc

    def _git(self, cwd: Path, *args: str) -> str:
        result = self._run_git(cwd, *args)
        if result.returncode != 0:
            raise WorktreeError("git.command_failed", _bounded(result.stderr))
        return result.stdout.strip()

    @staticmethod
    def _run_git(
        cwd: Path, *args: str, github_credentials: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        if not _GIT.is_file():
            raise WorktreeError("git.executable_missing")
        credential_config = (
            GITHUB_CREDENTIAL_CONFIG if github_credentials else ())
        environment = (
            github_credential_environment(_GIT_ENV)
            if github_credentials else _GIT_ENV)
        return subprocess.run(
            _hardened_git_argv(cwd, environment, credential_config, args),
            cwd=cwd, check=False, capture_output=True, text=True, shell=False,
            env=environment,
        )

    @staticmethod
    def _run_git_bytes(cwd: Path, *args: str) -> subprocess.CompletedProcess[bytes]:
        if not _GIT.is_file():
            raise WorktreeError("git.executable_missing")
        return subprocess.run(
            _hardened_git_argv(cwd, _GIT_ENV, (), args), cwd=cwd,
            check=False, capture_output=True, shell=False, env=_GIT_ENV,
        )


def _hardened_git_argv(
    cwd: Path, env: dict[str, str], config: tuple[str, ...],
    args: tuple[str, ...],
) -> list[str]:
    """Git argv whose config disarms every command ``cwd``'s config names."""
    try:
        hardened = hardened_config(
            cwd, env=env, git_path=_GIT, config=(*READ_ONLY_CONFIG, *config),
            operation="worktree.git", stage="candidate_tree")
    except GitInspectionError as exc:
        raise WorktreeError(exc.code, exc.detail) from exc
    return [_GIT.as_posix(), *hardened, *args]


def _valid_branch(value: str) -> bool:
    return bool(
        isinstance(value, str)
        and _BRANCH.fullmatch(value)
        and ".." not in PurePosixPath(value).parts
        and not value.endswith("/")
        and "//" not in value
    )


def _count_and_preview(file_path: Path, max_preview_bytes: int) -> tuple[int, str, bool]:
    """Count newlines in a file while streaming it, and capture a bounded preview.

    Returns ``(line_count, preview_text, truncated)``. The file is read in
    fixed-size chunks so memory stays bounded regardless of file size: the line
    count is exact and unbounded, but at most ``max_preview_bytes`` of decoded
    text are retained for the model payload.
    """
    line_count = 0
    preview_bytes = bytearray()
    saw_any = False
    ended_with_newline = True
    truncated = False
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(65_536)
            if not chunk:
                break
            saw_any = True
            line_count += chunk.count(b"\n")
            ended_with_newline = chunk.endswith(b"\n")
            remaining = max_preview_bytes - len(preview_bytes)
            if remaining > 0:
                preview_bytes += chunk[:remaining]
                if len(chunk) > remaining:
                    truncated = True
            else:
                truncated = True
    if saw_any and not ended_with_newline:
        line_count += 1
    preview = bytes(preview_bytes).decode("utf-8", errors="replace")
    return line_count, preview, truncated


def _bounded(value: str) -> str:
    return " ".join(value.split())[:500]


def _timeout_output(exc: subprocess.TimeoutExpired) -> str:
    """Bound captured timeout streams, which remain bytes under text=True."""
    chunks = []
    for value in (exc.stdout, exc.stderr):
        if isinstance(value, bytes):
            chunks.append(value.decode("utf-8", errors="replace"))
        elif value:
            chunks.append(value)
    return _bounded("".join(chunks))
