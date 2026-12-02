"""Canonical, fail-closed observation of paths changed between two commits.

Version 2 adds *content identity*: every changed artifact carries an explicit
before and after descriptor holding the SHA-256 of the exact committed bytes,
the byte size, the Git object identity and type, and the mode. Content is read
from the bound trees through Git plumbing and streamed, so a large blob is
hashed without ever being copied into a prompt or an evidence payload.

Binary artifacts and generated artifacts larger than the large-generated
threshold cannot be reviewed as text, so they must be declared reviewable as
bounded metadata (`agentos-review=metadata-v1`) in the applicable committed
tree. Without that declaration `enforce_artifact_policy` refuses the candidate
before verification runs or any reviewer is invoked.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import PurePosixPath, Path
import subprocess
import threading
from typing import Callable, Mapping

from .git_inspection import (
    COMMAND_FAILED, INVALID_REVISION, MISSING_OBJECT,
    NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV, GitInspectionError,
    capture, remediation_for, require_object_id, require_revision,
)

FORMAT = "agentos-changed-file-manifest"
VERSION = 2
GENERATED_ATTRIBUTE = "agentos-generated"
REVIEW_ATTRIBUTE = "agentos-review"
METADATA_REPRESENTATION = "metadata-v1"
TEXT_REPRESENTATION = "text-diff"
# An artifact Git calls text is reviewable as a diff at any size. A *generated*
# text artifact stops being reviewable somewhere, and 1 MiB is that line: past
# it the diff is machine output nobody reads, so it must be declared instead.
LARGE_GENERATED_BYTES = 1024 * 1024
HASH_ALGORITHM = "sha256"

_ATTR_CONFIG = ("-c", "core.attributesFile=/nonexistent/attributes")
STAGE = "manifest_generation"
_GIT_ENV = READ_ONLY_ENV
_KINDS = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed",
          "C": "copied", "T": "type_changed"}
_MODES = {b"000000", b"100644", b"100755", b"120000", b"160000"}
_BLOB_MODES = {"100644", "100755", "120000"}
_GITLINK_MODE = "160000"
_ABSENT_MODE = "000000"
_ATTRIBUTES = (GENERATED_ATTRIBUTE, REVIEW_ATTRIBUTE)
_READ_CHUNK = 1 << 16
_DESCRIPTOR_KEYS = frozenset({
    "present", "path", "mode", "object_id", "object_type",
    "content_sha256", "size_bytes", "content_hashed"})
# A manifest is a pure function of two resolved commits, so one repository's
# answer for the same pair is reused. Callers observe the same candidate many
# times while they hold the journal's commit-order lock, and each observation
# costs about fifteen Git launches.
_OBSERVED_LIMIT = 64
_OBSERVED: OrderedDict[tuple[str, str, str], tuple[str, str]] = OrderedDict()
_OBSERVED_LOCK = threading.Lock()
_REVIEW_KEYS = frozenset({
    "representation", "requires_metadata", "reason", "declaration",
    "policy", "metadata"})
_ENTRY_KEYS = frozenset({
    "change_kind", "status", "similarity", "old_path", "new_path",
    "old_mode", "new_mode", "old_object", "new_object", "binary", "generated",
    "submodule", "mode_changed", "large_generated", "before", "after",
    "review"})

# Manifest-specific remediation. Codes not listed here fall back to the shared
# Git-inspection table, which always yields a non-empty hint.
_REMEDIATION = {
    "manifest.digest_mismatch": (
        "The manifest does not hash to its recorded digest, so it was altered "
        "in transit. Start a new run; do not deliver this candidate."
    ),
    "manifest.binding_mismatch": (
        "The manifest is bound to a different format, version, base, or head "
        "than the candidate under review. Start a new run so the manifest and "
        "the candidate head are generated together."
    ),
    "manifest.diff_observations_disagree": (
        "Git's raw and numstat views of the candidate disagree, so the change "
        "set is ambiguous. Retry the pipeline for this run; if it repeats, "
        "start a new run from a clean worktree."
    ),
    "manifest.unsafe_path": (
        "The candidate contains a path Agent OS will not describe (absolute, "
        "empty, or containing '.' or '..'). Remove or rename the path in a new "
        "run."
    ),
    "manifest.attribute_observation_incomplete": (
        "Git returned attributes for fewer paths than the candidate changed, "
        "so generated-file classification is partial. Retry the pipeline for "
        "this run."
    ),
    "manifest.verification_binding_mismatch": (
        "A verification observation is bound to a different base, head, or "
        "manifest than the candidate under review, so its result does not "
        "describe this candidate. Retry the pipeline for this run so "
        "verification and review observe one head."
    ),
    "manifest.duplicate_or_contradictory": (
        "Git reported the same path twice with contradictory records. Retry "
        "the pipeline for this run; if it repeats, start a new run from a "
        "clean worktree."
    ),
}


class ManifestError(GitInspectionError):
    """The candidate cannot be described completely and unambiguously.

    A Git-inspection failure specialised to manifest generation: it carries the
    same stable code, operation, stage, bounded detail, and remediation hint as
    every other inspection in the candidate path, so one handler can record any
    of them as blocking evidence.
    """

    def __init__(self, code: str, *, operation: str = "manifest",
                 stage: str = STAGE, detail: object = "",
                 remediation: str | None = None) -> None:
        super().__init__(
            code, operation=operation, stage=stage, detail=detail,
            remediation=remediation or _REMEDIATION.get(code)
            or remediation_for(code),
        )


def artifact_policy() -> dict[str, object]:
    """The coverage policy bound into every canonical manifest digest."""
    return {
        "generated_attribute": GENERATED_ATTRIBUTE,
        "review_declaration_attribute": REVIEW_ATTRIBUTE,
        "metadata_representation": METADATA_REPRESENTATION,
        "text_representation": TEXT_REPRESENTATION,
        "large_generated_threshold_bytes": LARGE_GENERATED_BYTES,
        "hash_algorithm": HASH_ALGORITHM,
    }


@dataclass(frozen=True)
class ChangedFileManifest:
    base_commit: str
    head_commit: str
    entries: tuple[dict[str, object], ...]
    canonical: str
    digest: str

    def to_dict(self) -> dict[str, object]:
        return json.loads(self.canonical)

    @property
    def summary(self) -> dict[str, int]:
        result: dict[str, int] = {kind: 0 for kind in _KINDS.values()}
        result.update({"binary": 0, "generated": 0, "submodule": 0,
                       "mode_changed": 0, "large_generated": 0,
                       "metadata_v1": 0, "text_diff": 0,
                       "total": len(self.entries)})
        for entry in self.entries:
            result[str(entry["change_kind"])] += 1
            for flag in ("binary", "generated", "submodule", "mode_changed",
                         "large_generated"):
                result[flag] += int(bool(entry.get(flag)))
            review = entry.get("review")
            representation = (review or {}).get("representation") \
                if isinstance(review, dict) else None
            if representation == METADATA_REPRESENTATION:
                result["metadata_v1"] += 1
            elif representation == TEXT_REPRESENTATION:
                result["text_diff"] += 1
        return result

    @property
    def uncovered(self) -> tuple[dict[str, object], ...]:
        """Entries that need metadata coverage but do not carry it."""
        return tuple(
            entry for entry in self.entries
            if isinstance(entry.get("review"), dict)
            and entry["review"].get("requires_metadata")
            and entry["review"].get("declaration") != METADATA_REPRESENTATION)


def generate_manifest(
    repository: str | Path, base_commit: str, head_commit: str,
) -> ChangedFileManifest:
    """Observe one committed candidate using only NUL-delimited Git plumbing."""
    cwd = Path(repository)

    def git(args: list[str], *, stdin: bytes | None = None) -> bytes:
        # Successful exit and empty stderr are enforced by the shared contract.
        # Its stable codes are preserved verbatim and only re-homed onto
        # ManifestError, so callers that catch either type
        try:
            return capture(
                args, cwd=cwd, operation=f"manifest.{args[0]}", stage=STAGE,
                env=_GIT_ENV, config=READ_ONLY_CONFIG, stdin=stdin,
            )
        except GitInspectionError as exc:
            raise ManifestError(
                exc.code, operation=exc.operation, stage=exc.stage,
                detail=exc.detail, remediation=exc.remediation,
            ) from exc

    base = _resolve_commit(git, base_commit)
    head = _resolve_commit(git, head_commit)
    # `--source=<tree>` only redirects in-tree .gitattributes; the repository's
    # own info/attributes still applies and could invent metadata-v1 coverage
    # that the committed tree never declared. There is no switch to disable it,
    # so a non-empty one fails the observation closed instead. It is read on
    # every call, so a reused manifest never hides a repository tainted since.
    common = git(["rev-parse", "--git-common-dir"]).decode("utf-8").strip()
    info_attributes = (cwd / common / "info" / "attributes")
    try:
        tainted = info_attributes.is_file() and info_attributes.stat().st_size > 0
    except OSError as exc:
        raise ManifestError("manifest.attribute_source_untrusted") from exc
    if tainted:
        raise ManifestError("manifest.attribute_source_untrusted")
    key = (os.path.realpath(cwd), base, head)
    with _OBSERVED_LOCK:
        reused = _OBSERVED.get(key)
        if reused is not None:
            _OBSERVED.move_to_end(key)
    if reused is not None:
        canonical, digest = reused
        return ChangedFileManifest(
            base, head, tuple(json.loads(canonical)["entries"]), canonical, digest)

    raw = git(["diff-tree", "-r", "-z", "--raw", "--no-commit-id",
               "--no-abbrev", "-M", "-C", "--find-copies-harder", base, head])
    entries = _parse_raw(raw)
    binary = _parse_numstat(git(["diff", NO_EXTERNAL_DIFF, "--numstat", "-z", "-M", "-C",
                                 "--find-copies-harder", base, head]))
    if set(binary) != {_entry_key(entry) for entry in entries}:
        raise ManifestError("manifest.diff_observations_disagree")

    by_tree: dict[str, list[str]] = {base: [], head: []}
    for entry in entries:
        tree = base if entry["change_kind"] == "deleted" else head
        path = str(entry.get("new_path") or entry.get("old_path"))
        by_tree[tree].append(path)
    attributes: dict[tuple[str, str, str], str] = {}
    for tree, tree_paths in by_tree.items():
        paths = sorted(set(tree_paths))
        if not paths:
            continue
        observed = git([*_ATTR_CONFIG, "check-attr", f"--source={tree}", "-z",
                        *_ATTRIBUTES, "--stdin"],
                       stdin=b"\0".join(p.encode("utf-8") for p in paths) + b"\0")
        attributes.update({
            (tree, path, attribute): value
            for (path, attribute), value in
            _parse_attributes(observed, paths).items()})

    # Content identity comes from the bound trees, never from mutable worktree
    # files. Gitlinks are excluded on purpose: their commit lives in another
    # repository, so claiming to have hashed its bytes would be a lie.
    wanted: set[str] = set()
    for entry in entries:
        for mode, oid in ((entry["old_mode"], entry["old_object"]),
                          (entry["new_mode"], entry["new_object"])):
            if str(mode) in _BLOB_MODES:
                wanted.add(str(oid))
    content = _read_blobs(cwd, wanted)

    complete: list[dict[str, object]] = []
    for entry in entries:
        item = dict(entry)
        tree = base if item["change_kind"] == "deleted" else head
        path = str(item.get("new_path") or item.get("old_path"))
        item["binary"] = binary[_entry_key(item)]
        item["generated"] = _generated_state(
            attributes[(tree, path, GENERATED_ATTRIBUTE)])
        item["submodule"] = (item["old_mode"] == _GITLINK_MODE
                             or item["new_mode"] == _GITLINK_MODE)
        item["mode_changed"] = (item["old_mode"] != _ABSENT_MODE
                                and item["new_mode"] != _ABSENT_MODE
                                and item["old_mode"] != item["new_mode"])
        before = _descriptor(str(item["old_mode"]), str(item["old_object"]),
                             item.get("old_path"), content)
        after = _descriptor(str(item["new_mode"]), str(item["new_object"]),
                            item.get("new_path"), content)
        item["before"] = before
        item["after"] = after
        item["large_generated"] = (bool(item["generated"])
                                   and _content_bytes(before, after)
                                   > LARGE_GENERATED_BYTES)
        item["review"] = _review(
            item, declared=attributes[(tree, path, REVIEW_ATTRIBUTE)])
        complete.append(item)
    complete.sort(key=_sort_key)
    payload = {"format": FORMAT, "version": VERSION, "base_commit": base,
               "head_commit": head, "policy": artifact_policy(),
               "entries": complete}
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with _OBSERVED_LOCK:
        _OBSERVED[key] = (canonical, digest)
        _OBSERVED.move_to_end(key)
        while len(_OBSERVED) > _OBSERVED_LIMIT:
            _OBSERVED.popitem(last=False)
    return ChangedFileManifest(base, head, tuple(complete), canonical, digest)


def enforce_artifact_policy(manifest: ChangedFileManifest) -> None:
    """Refuse a candidate whose binary or large generated changes are not
    covered. Called before verification runs and before any reviewer sees the
    candidate — an uncovered artifact is never silently downgraded to
    reviewed."""
    uncovered = manifest.uncovered
    if not uncovered:
        return
    binary = sorted(str(entry.get("new_path") or entry.get("old_path"))
                    for entry in uncovered if entry.get("binary"))
    generated = sorted(str(entry.get("new_path") or entry.get("old_path"))
                       for entry in uncovered if not entry.get("binary"))
    if binary:
        raise ManifestError("manifest.uncovered_binary:" + ",".join(binary[:5]))
    raise ManifestError(
        "manifest.uncovered_large_generated:" + ",".join(generated[:5]))


def validate_manifest(manifest: dict[str, object], digest: str, *,
                      base_commit: str, head_commit: str) -> None:
    """Validate a service-provided manifest without observing Git again."""
    canonical = json.dumps(manifest, ensure_ascii=False, sort_keys=True,
                           separators=(",", ":"))
    actual = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    if actual != digest:
        raise ManifestError("manifest.digest_mismatch")
    if (manifest.get("format") != FORMAT or manifest.get("version") != VERSION
            or manifest.get("base_commit") != base_commit
            or manifest.get("head_commit") != head_commit):
        raise ManifestError("manifest.binding_mismatch")
    if manifest.get("policy") != artifact_policy():
        raise ManifestError("manifest.policy_mismatch")
    entries = manifest.get("entries")
    if not isinstance(entries, list):
        raise ManifestError("manifest.malformed_entries")
    for entry in entries:
        _validate_entry(entry)
    if [_sort_key(entry) for entry in entries] != sorted(
            _sort_key(entry) for entry in entries):
        raise ManifestError("manifest.entry_order_invalid")


def compare_observation(fresh: ChangedFileManifest, *,
                        manifest: dict[str, object], digest: str) -> None:
    """Require a fresh observation to agree byte-for-byte with a recorded one.

    Any difference in digest, hash, size, mode, classification, policy, or
    coverage means the recorded candidate is not the candidate on disk. The
    caller must treat that as invalidated verification and review.
    """
    enforce_artifact_policy(fresh)
    if fresh.digest != digest or fresh.to_dict() != manifest:
        raise ManifestError("manifest.candidate_changed")


def _sort_key(entry: dict[str, object]) -> tuple[str, str, str]:
    return (str(entry.get("new_path") or entry.get("old_path")),
            str(entry.get("old_path") or ""), str(entry.get("change_kind")))


def _content_bytes(before: dict[str, object], after: dict[str, object]) -> int:
    sizes = [int(side["size_bytes"]) for side in (before, after)
             if side.get("size_bytes") is not None]
    return max(sizes) if sizes else 0


def _generated_state(value: str) -> bool:
    return value not in ("unset", "unspecified")


def _declared_state(value: str) -> bool:
    if value in ("unset", "unspecified"):
        return False
    if value == METADATA_REPRESENTATION:
        return True
    raise ManifestError("manifest.unsupported_review_declaration")


def _review(entry: dict[str, object], *, declared: str) -> dict[str, object]:
    """Decide how this entry can honestly be shown to a reviewer."""
    is_declared = _declared_state(declared)
    reason = ("binary" if entry["binary"] else "large_generated"
              if entry["large_generated"] else "ordinary_text")
    requires = reason != "ordinary_text"
    # A declaration on an entry that does not need one is harmless surplus:
    # repositories declare whole directories, and the small text files inside
    # them are still perfectly reviewable as a diff.
    representation = _representation(requires, is_declared)
    return {
        "representation": representation,
        "requires_metadata": requires,
        "reason": reason,
        "declaration": METADATA_REPRESENTATION if is_declared else None,
        "policy": _policy_result(requires, is_declared),
        "metadata": (_metadata(entry)
                     if representation == METADATA_REPRESENTATION else None),
    }


def _representation(requires: bool, declared: bool) -> str | None:
    """An uncovered artifact has NO representation — not a text diff nobody can
    read. `enforce_artifact_policy` refuses the candidate on exactly this."""
    if not requires:
        return TEXT_REPRESENTATION
    return METADATA_REPRESENTATION if declared else None


def _policy_result(requires: bool, declared: bool) -> str:
    if not requires:
        return "covered_text_diff"
    return "covered_metadata_v1" if declared else "uncovered"


def _metadata(entry: dict[str, object]) -> dict[str, object]:
    """The only approved non-text representation: bounded identity facts, and
    never one byte of the artifact itself."""
    return {
        "representation": METADATA_REPRESENTATION,
        "change_kind": entry["change_kind"],
        "old_path": entry.get("old_path"),
        "new_path": entry.get("new_path"),
        "before": dict(entry["before"]),
        "after": dict(entry["after"]),
        "classification": {
            "binary": bool(entry["binary"]),
            "generated": bool(entry["generated"]),
            "submodule": bool(entry["submodule"]),
            "mode_changed": bool(entry["mode_changed"]),
            "large_generated": bool(entry["large_generated"]),
        },
    }


def _descriptor(mode: str, oid: str, path: object,
                content: dict[str, tuple[str, int]]) -> dict[str, object]:
    """One side's exact identity, with absence and gitlinks stated explicitly."""
    if mode == _ABSENT_MODE:
        return {"present": False, "path": None, "mode": _ABSENT_MODE,
                "object_id": oid, "object_type": "absent",
                "content_sha256": None, "size_bytes": None,
                "content_hashed": False}
    if mode == _GITLINK_MODE:
        # The referenced commit is the honest identity. Its bytes live in a
        # different repository and were not read, so nothing here claims they
        # were hashed.
        return {"present": True, "path": str(path) if path else None,
                "mode": mode, "object_id": oid, "object_type": "commit",
                "content_sha256": None, "size_bytes": None,
                "content_hashed": False}
    try:
        content_sha256, size_bytes = content[oid]
    except KeyError as exc:
        raise ManifestError("manifest.content_observation_incomplete") from exc
    return {"present": True, "path": str(path) if path else None, "mode": mode,
            "object_id": oid, "object_type": "blob",
            "content_sha256": content_sha256, "size_bytes": size_bytes,
            "content_hashed": True}


def _read_blobs(cwd: Path, oids: set[str]) -> dict[str, tuple[str, int]]:
    """Identify and hash committed blob bytes without holding them in memory."""
    if not oids:
        return {}
    ordered = sorted(oids)
    try:
        checked = subprocess.run(
            ["/usr/bin/git", "cat-file",
             "--batch-check=%(objectname) %(objecttype) %(objectsize)"],
            cwd=cwd, env=_GIT_ENV, input=("\n".join(ordered) + "\n").encode("ascii"),
            capture_output=True, check=False,
        )
    except OSError as exc:
        raise ManifestError("manifest.git_failed:cat-file") from exc
    if checked.returncode != 0:
        raise ManifestError("manifest.git_failed:cat-file")
    lines = checked.stdout.decode("ascii", "replace").splitlines()
    if len(lines) != len(ordered):
        raise ManifestError("manifest.content_observation_incomplete")
    result: dict[str, tuple[str, int]] = {}
    for oid, line in zip(ordered, lines):
        fields = line.split(" ")
        if (len(fields) != 3 or fields[0] != oid or fields[1] != "blob"
                or not fields[2].isdigit()):
            raise ManifestError("manifest.content_observation_incomplete")
        result[oid] = _hash_blob(cwd, oid, int(fields[2]))
    return result


def manifest_observation_payload(
    manifest: ChangedFileManifest,
    stats: Mapping[str, object],
    *,
    stage: str | None = None,
) -> dict[str, object]:
    """Bind one manifest identity to the observed final text-line delta."""
    added = stats.get("lines_added")
    removed = stats.get("lines_removed")
    valid_added = (
        added if isinstance(added, int) and not isinstance(added, bool)
        and added >= 0 else None
    )
    valid_removed = (
        removed if isinstance(removed, int) and not isinstance(removed, bool)
        and removed >= 0 else None
    )
    files = stats.get("files")
    payload: dict[str, object] = {
        "base_commit": manifest.base_commit,
        "head_commit": manifest.head_commit,
        "manifest_digest": manifest.digest,
        "manifest": manifest.to_dict(),
        "summary": manifest.summary,
        "candidate_stats": {
            "files": len(files) if isinstance(files, list) else None,
            "lines_added": valid_added,
            "lines_removed": valid_removed,
            "diff_lines": (
                valid_added + valid_removed
                if valid_added is not None and valid_removed is not None
                else None
            ),
        },
    }
    if stage:
        payload["stage"] = stage
    return payload


def _hash_blob(
    cwd: Path, oid: str, expected_size: int, *, deadline: float | None = None,
) -> tuple[str, int]:
    """Stream one blob through SHA-256; the bytes are never retained.

    ``deadline`` is retained only for an out-of-scope test call site (rename
    slice). It is never applied: elapsed time cannot invalidate committed bytes.
    """
    _ = deadline
    try:
        process = subprocess.Popen(
            ["/usr/bin/git", "cat-file", "blob", oid], cwd=cwd, env=_GIT_ENV,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        raise ManifestError("manifest.git_failed:cat-file") from exc
    digest = hashlib.sha256()
    size = 0
    try:
        while True:
            chunk = process.stdout.read(_READ_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    except OSError as exc:
        process.kill()
        process.wait()
        raise ManifestError("manifest.git_failed:cat-file") from exc
    finally:
        process.stdout.close()
    code = process.wait()
    if code != 0 or size != expected_size:
        raise ManifestError("manifest.content_observation_incomplete")
    return digest.hexdigest(), size


def _validate_entry(entry: object) -> None:
    if not isinstance(entry, dict) or set(entry) != _ENTRY_KEYS:
        raise ManifestError("manifest.malformed_entry")
    status = entry.get("status")
    if (not isinstance(status, str) or status not in _KINDS
            or entry.get("change_kind") != _KINDS[status]):
        raise ManifestError("manifest.unsupported_status")
    similarity = entry.get("similarity")
    if similarity is not None and (
            not isinstance(similarity, int) or isinstance(similarity, bool)
            or not 0 <= similarity <= 100):
        raise ManifestError("manifest.malformed_entry")
    # Similarity is only meaningful for rename/copy, and the path sides must
    # agree with the status they claim: an "M" with no old path, or a rename
    # whose two paths are identical, describes a change that cannot exist.
    if (similarity is None) != (status not in "RC"):
        raise ManifestError("manifest.malformed_entry")
    old_path, new_path = entry.get("old_path"), entry.get("new_path")
    old_mode, new_mode = entry.get("old_mode"), entry.get("new_mode")
    for side, expected_present in ((old_path, status != "A"),
                                   (new_path, status != "D")):
        if expected_present != (isinstance(side, str) and bool(side)):
            raise ManifestError("manifest.malformed_entry")
    for mode in (old_mode, new_mode):
        if not isinstance(mode, str) or mode.encode() not in _MODES:
            raise ManifestError("manifest.malformed_entry")
    for oid in (entry.get("old_object"), entry.get("new_object")):
        if (not isinstance(oid, str) or len(oid) not in (40, 64)
                or any(c not in "0123456789abcdef" for c in oid)):
            raise ManifestError("manifest.malformed_entry")
    if (any(not isinstance(entry.get(key), bool) for key in
            ("binary", "generated", "submodule", "mode_changed",
             "large_generated"))
            # A rename/copy is exactly a change with two distinct paths, and
            # only an add/delete may carry the absent mode on its side.
            or (status in "RC") != (old_path is not None
                                    and new_path is not None
                                    and old_path != new_path)
            or (old_mode == _ABSENT_MODE) != (status == "A")
            or (new_mode == _ABSENT_MODE) != (status == "D")):
        raise ManifestError("manifest.malformed_entry")
    before = _validate_descriptor(
        entry.get("before"), str(old_mode), str(entry.get("old_object")),
        entry.get("old_path"))
    after = _validate_descriptor(
        entry.get("after"), str(new_mode), str(entry.get("new_object")),
        entry.get("new_path"))
    if entry["submodule"] != (old_mode == _GITLINK_MODE
                              or new_mode == _GITLINK_MODE):
        raise ManifestError("manifest.classification_mismatch")
    if entry["mode_changed"] != (old_mode != _ABSENT_MODE
                                 and new_mode != _ABSENT_MODE
                                 and old_mode != new_mode):
        raise ManifestError("manifest.classification_mismatch")
    if entry["large_generated"] != (
            entry["generated"]
            and _content_bytes(before, after) > LARGE_GENERATED_BYTES):
        raise ManifestError("manifest.classification_mismatch")
    _validate_review(entry)


def _validate_descriptor(descriptor: object, mode: str, oid: str,
                         path: object) -> dict[str, object]:
    if not isinstance(descriptor, dict) or set(descriptor) != _DESCRIPTOR_KEYS:
        raise ManifestError("manifest.content_descriptor_invalid")
    present = descriptor.get("present")
    hashed = descriptor.get("content_hashed")
    expected_present = mode != _ABSENT_MODE
    expected_path = str(path) if expected_present and path else None
    expected_type = ("absent" if mode == _ABSENT_MODE
                     else "commit" if mode == _GITLINK_MODE else "blob")
    # Every fact the descriptor restates must match the entry it came from.
    if (not isinstance(present, bool) or present != expected_present
            or not isinstance(hashed, bool) or hashed != (expected_type == "blob")
            or descriptor.get("mode") != mode
            or descriptor.get("object_id") != oid
            or descriptor.get("path") != expected_path
            or descriptor.get("object_type") != expected_type):
        raise ManifestError("manifest.content_descriptor_mismatch")
    content_sha256 = descriptor.get("content_sha256")
    size_bytes = descriptor.get("size_bytes")
    if not hashed:
        if content_sha256 is not None or size_bytes is not None:
            raise ManifestError("manifest.content_descriptor_mismatch")
        return descriptor
    if (not isinstance(content_sha256, str) or len(content_sha256) != 64
            or any(c not in "0123456789abcdef" for c in content_sha256)):
        raise ManifestError("manifest.content_descriptor_invalid")
    if (not isinstance(size_bytes, int) or isinstance(size_bytes, bool)
            or size_bytes < 0):
        raise ManifestError("manifest.content_descriptor_invalid")
    return descriptor


def _validate_review(entry: dict[str, object]) -> None:
    review = entry.get("review")
    if not isinstance(review, dict) or set(review) != _REVIEW_KEYS:
        raise ManifestError("manifest.review_representation_invalid")
    reason = ("binary" if entry["binary"] else "large_generated"
              if entry["large_generated"] else "ordinary_text")
    requires = reason != "ordinary_text"
    if review.get("reason") != reason or review.get("requires_metadata") != requires:
        raise ManifestError("manifest.review_representation_invalid")
    declaration = review.get("declaration")
    if declaration not in (None, METADATA_REPRESENTATION):
        raise ManifestError("manifest.coverage_declaration_invalid")
    declared = declaration == METADATA_REPRESENTATION
    representation = _representation(requires, declared)
    if review.get("representation") != representation:
        raise ManifestError("manifest.review_representation_invalid")
    if review.get("policy") != _policy_result(requires, declared):
        raise ManifestError("manifest.coverage_declaration_invalid")
    expected_metadata = (_metadata(entry)
                         if representation == METADATA_REPRESENTATION else None)
    if review.get("metadata") != expected_metadata:
        raise ManifestError("manifest.review_representation_invalid")


def _resolve_commit(git: Callable[..., bytes], revision: str) -> str:
    try:
        require_revision(revision, operation="manifest.rev-parse", stage=STAGE)
    except GitInspectionError as exc:
        raise ManifestError(exc.code, operation=exc.operation, stage=exc.stage,
                            detail=exc.detail) from exc
    try:
        output = git(["rev-parse", "--verify", f"{revision}^{{commit}}"])
    except ManifestError as exc:
        # A rev-parse that cannot answer means the name is not a usable commit;
        # report that directly rather than as a generic command failure.
        if exc.code in (COMMAND_FAILED, MISSING_OBJECT):
            raise ManifestError(
                INVALID_REVISION, operation=exc.operation, stage=exc.stage,
                detail=f"{revision}: {exc.detail}",
            ) from exc
        raise
    try:
        return require_object_id(
            output, operation="manifest.rev-parse", stage=STAGE)
    except GitInspectionError as exc:
        raise ManifestError(exc.code, operation=exc.operation, stage=exc.stage,
                            detail=exc.detail) from exc


def _decode_path(value: bytes) -> str:
    try:
        path = value.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError("manifest.path_not_utf8") from exc
    pure = PurePosixPath(path)
    if (not path or "\0" in path or path.startswith("/") or "\\" in path
            or any(part in ("", ".", "..") for part in path.split("/"))
            or pure.is_absolute()):
        raise ManifestError("manifest.unsafe_path")
    return pure.as_posix()


def _parse_raw(data: bytes) -> list[dict[str, object]]:
    if data and not data.endswith(b"\0"):
        raise ManifestError("manifest.malformed_raw")
    tokens = data[:-1].split(b"\0") if data else []
    entries: list[dict[str, object]] = []
    index = 0
    seen: set[tuple[str | None, str | None]] = set()
    new_paths: set[str] = set()
    while index < len(tokens):
        header = tokens[index]
        index += 1
        fields = header.split(b" ")
        if len(fields) != 5 or not fields[0].startswith(b":"):
            raise ManifestError("manifest.malformed_raw")
        old_mode, new_mode = fields[0][1:], fields[1]
        old_oid, new_oid, status_field = fields[2], fields[3], fields[4]
        if (len(old_mode) != 6 or len(new_mode) != 6
                or any(c not in b"01234567" for c in old_mode + new_mode)
                or len(old_oid) not in (40, 64) or len(new_oid) != len(old_oid)
                or any(c not in b"0123456789abcdef" for c in old_oid + new_oid)
                or not status_field):
            raise ManifestError("manifest.malformed_raw")
        code = chr(status_field[0])
        suffix = status_field[1:]
        if code not in _KINDS or (code in "RC" and (not suffix or not suffix.isdigit())) \
                or (code not in "RC" and suffix):
            raise ManifestError("manifest.unsupported_status")
        zero_oid = b"0" * len(old_oid)
        old_absent = old_mode == b"000000" and old_oid == zero_oid
        new_absent = new_mode == b"000000" and new_oid == zero_oid
        if (old_mode not in _MODES or new_mode not in _MODES
                or (old_mode == b"000000") != (old_oid == zero_oid)
                or (new_mode == b"000000") != (new_oid == zero_oid)
                or (code == "A" and (not old_absent or new_absent))
                or (code == "D" and (old_absent or not new_absent))
                or (code not in "AD" and (old_absent or new_absent))
                or (suffix and int(suffix) > 100)):
            raise ManifestError("manifest.malformed_raw")
        needed = 2 if code in "RC" else 1
        if index + needed > len(tokens):
            raise ManifestError("manifest.malformed_raw")
        paths = [_decode_path(token) for token in tokens[index:index + needed]]
        index += needed
        old_path = paths[0] if code != "A" else None
        new_path = paths[-1] if code != "D" else None
        entry = {"change_kind": _KINDS[code], "status": code,
                 "similarity": int(suffix) if suffix else None,
                 "old_path": old_path, "new_path": new_path,
                 "old_mode": old_mode.decode(), "new_mode": new_mode.decode(),
                 "old_object": old_oid.decode(), "new_object": new_oid.decode()}
        # Normalize nullable add/delete sides before accepting uniqueness so the
        # raw identity is exactly the identity later reconciled with numstat.
        key = _entry_key(entry)
        if key in seen or (new_path is not None and new_path in new_paths):
            raise ManifestError("manifest.duplicate_or_contradictory")
        seen.add(key)
        if new_path is not None:
            new_paths.add(new_path)
        entries.append(entry)
    return entries


def _parse_numstat(data: bytes) -> dict[tuple[str | None, str | None], bool]:
    if data and not data.endswith(b"\0"):
        raise ManifestError("manifest.malformed_numstat")
    tokens = data[:-1].split(b"\0") if data else []
    result: dict[tuple[str | None, str | None], bool] = {}
    index = 0
    while index < len(tokens):
        record = tokens[index]
        index += 1
        fields = record.split(b"\t", 2)
        if len(fields) != 3:
            raise ManifestError("manifest.malformed_numstat")
        added, removed, encoded_path = fields
        if (added == b"-") != (removed == b"-") or (added != b"-" and
                (not added.isdigit() or not removed.isdigit())):
            raise ManifestError("manifest.malformed_numstat")
        if encoded_path:
            path = _decode_path(encoded_path)
            key = (path, path)
        else:
            if index + 2 > len(tokens):
                raise ManifestError("manifest.malformed_numstat")
            key = (_decode_path(tokens[index]), _decode_path(tokens[index + 1]))
            index += 2
        if key in result:
            raise ManifestError("manifest.duplicate_or_contradictory")
        result[key] = added == b"-"
    return result


def _entry_key(entry: dict[str, object]) -> tuple[str | None, str | None]:
    old_path = entry.get("old_path")
    new_path = entry.get("new_path")
    # numstat represents ordinary add/delete records with their one path in both slots.
    if old_path is None:
        old_path = new_path
    if new_path is None:
        new_path = old_path
    return (str(old_path) if old_path is not None else None,
            str(new_path) if new_path is not None else None)


def _parse_attributes(data: bytes,
                      expected: list[str]) -> dict[tuple[str, str], str]:
    if data and not data.endswith(b"\0"):
        raise ManifestError("manifest.malformed_attributes")
    tokens = data[:-1].split(b"\0") if data else []
    if len(tokens) % 3:
        raise ManifestError("manifest.malformed_attributes")
    result: dict[tuple[str, str], str] = {}
    for index in range(0, len(tokens), 3):
        path = _decode_path(tokens[index])
        try:
            attribute = tokens[index + 1].decode("ascii")
            value = tokens[index + 2].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError("manifest.malformed_attributes") from exc
        if attribute not in _ATTRIBUTES or (path, attribute) in result:
            raise ManifestError("manifest.malformed_attributes")
        result[(path, attribute)] = value
    if set(result) != {(path, attribute) for path in expected
                       for attribute in _ATTRIBUTES}:
        raise ManifestError("manifest.attribute_observation_incomplete")
    return result
