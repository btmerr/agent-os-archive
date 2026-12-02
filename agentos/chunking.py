"""Deterministic, lossless review chunks for a committed candidate manifest.

This module deliberately has no review-runner integration.  It turns an
already validated changed-file manifest into a portable, independently
verifiable chunk set; callers decide how (or whether) to transport it.
"""

from __future__ import annotations

from dataclasses import dataclass
import base64
import hashlib
import json
from pathlib import Path
from .git_inspection import (NO_EXTERNAL_DIFF, READ_ONLY_CONFIG, READ_ONLY_ENV,
                             GitInspectionError, capture)
from .manifest import ManifestError, TEXT_REPRESENTATION, validate_manifest

FORMAT = "agentos-review-chunk-index"
VERSION = 1
STAGE = "candidate_chunking"
HASH_ALGORITHM = "sha256"
_INDEX_KEYS = frozenset({"format", "version", "hash_algorithm",
                         "manifest_digest", "base_commit", "head_commit",
                         "chunk_byte_bound", "entries", "chunks",
                         "chunk_set_digest"})
_DESCRIPTOR_KEYS = frozenset({"manifest_digest", "base_commit", "head_commit",
                              "entry_id", "entry_position", "sequence",
                              "sequence_count", "representation", "body_digest",
                              "body_size", "chunk_id"})
_CHUNK_KEYS = _DESCRIPTOR_KEYS | {"body_base64"}
_COVERAGE_KEYS = frozenset({"entry_id", "position", "chunk_ids"})


class ChunkingError(RuntimeError):
    """A stable, fail-closed chunk generation or validation error."""

    def __init__(self, code: str, *, detail: object = "") -> None:
        self.code = code
        self.detail = " ".join(str(detail).split())[:500]
        super().__init__(code if not self.detail else f"{code}: {self.detail}")


@dataclass(frozen=True)
class ChunkSet:
    chunks: tuple[dict[str, object], ...]
    index: dict[str, object]
    canonical_index: str
    coverage: dict[str, tuple[str, ...]]
    digest: str

    @property
    def chunk_set_digest(self) -> str:
        return self.digest


def _canonical(value: object) -> bytes:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True,
                          separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ChunkingError("chunking.malformed_input", detail=exc) from exc


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _entry_id(manifest_digest: str, position: int,
              entry: dict[str, object]) -> str:
    return _sha(_canonical({"manifest_digest": manifest_digest,
                            "position": position, "entry": entry}))


def _git(repository: Path, args: list[str], timeout_seconds: float) -> bytes:
    try:
        return capture(args, cwd=repository, operation=f"chunking.{args[0]}",
                       stage=STAGE, env=READ_ONLY_ENV, config=READ_ONLY_CONFIG,
                       timeout_seconds=timeout_seconds)
    except GitInspectionError as exc:
        code = "chunking.git_timeout" if exc.code == "git.timeout" \
            else "chunking.git_failed"
        raise ChunkingError(code, detail=f"{exc.code} {exc.detail}") from exc


def _diff(repository: Path, base: str, head: str, entry: dict[str, object],
          timeout_seconds: float) -> bytes:
    paths = []
    for key in ("old_path", "new_path"):
        value = entry.get(key)
        if value is not None and value not in paths:
            if not isinstance(value, str) or not value:
                raise ChunkingError("chunking.unusable_entry")
            paths.append(value)
    if not paths:
        raise ChunkingError("chunking.unusable_entry")
    body = _git(repository, ["diff", NO_EXTERNAL_DIFF, "--no-color",
                             "--full-index", "--find-renames", "--find-copies",
                             base, head, "--", *paths], timeout_seconds)
    if not body:
        raise ChunkingError("chunking.ambiguous_observation",
                            detail="text entry produced an empty diff")
    return body


def _is_text(entry: dict[str, object]) -> bool:
    review = entry.get("review")
    return (isinstance(review, dict)
            and review.get("representation") == TEXT_REPRESENTATION
            and not entry.get("binary") and not entry.get("submodule")
            and not (entry.get("mode_changed")
                     and entry.get("old_object") == entry.get("new_object")))


def _metadata(entry: dict[str, object]) -> bytes:
    return _canonical({
        "representation": "entry-metadata-v1",
        "change_kind": entry.get("change_kind"),
        "old_path": entry.get("old_path"), "new_path": entry.get("new_path"),
        "old_mode": entry.get("old_mode"), "new_mode": entry.get("new_mode"),
        "old_object": entry.get("old_object"),
        "new_object": entry.get("new_object"),
        "classification": {key: bool(entry.get(key)) for key in
                           ("binary", "submodule", "mode_changed", "generated",
                            "large_generated")},
        "review": entry.get("review"),
    })


def generate_chunks(repository: str | Path, base_commit: str, head_commit: str,
                    manifest: dict[str, object], manifest_digest: str,
                    chunk_byte_bound: int, *, timeout_seconds: float = 60) -> ChunkSet:
    """Generate a canonical chunk set for exactly one validated candidate."""
    if isinstance(chunk_byte_bound, bool) or not isinstance(chunk_byte_bound, int) \
            or chunk_byte_bound <= 0:
        raise ChunkingError("chunking.invalid_bound")
    if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) \
            or timeout_seconds <= 0:
        raise ChunkingError("chunking.invalid_timeout")
    if not isinstance(manifest, dict) or not isinstance(manifest_digest, str):
        raise ChunkingError("chunking.invalid_manifest")
    try:
        validate_manifest(manifest, manifest_digest, base_commit=base_commit,
                          head_commit=head_commit)
    except (ManifestError, TypeError, ValueError, UnicodeError) as exc:
        raise ChunkingError("chunking.invalid_manifest", detail=exc) from exc
    repository = Path(repository)
    # Exercise both bindings through Git before an empty manifest can be
    # accepted. A missing repository/revision is never interpreted as clean.
    _git(repository, ["rev-parse", "--verify", f"{base_commit}^{{commit}}"],
         float(timeout_seconds))
    _git(repository, ["rev-parse", "--verify", f"{head_commit}^{{commit}}"],
         float(timeout_seconds))

    chunks: list[dict[str, object]] = []
    coverage: dict[str, tuple[str, ...]] = {}
    entries = manifest["entries"]
    assert isinstance(entries, list)  # established by validate_manifest
    for position, raw_entry in enumerate(entries):
        if not isinstance(raw_entry, dict):
            raise ChunkingError("chunking.unusable_entry")
        entry_id = _entry_id(manifest_digest, position, raw_entry)
        representation = "text-diff" if _is_text(raw_entry) else "metadata"
        body = (_diff(repository, base_commit, head_commit, raw_entry,
                      float(timeout_seconds)) if representation == "text-diff"
                else _metadata(raw_entry))
        pieces = [body[offset:offset + chunk_byte_bound]
                  for offset in range(0, len(body), chunk_byte_bound)] or [b""]
        ids: list[str] = []
        for sequence, piece in enumerate(pieces):
            body_digest = _sha(piece)
            identity = {"manifest_digest": manifest_digest,
                        "base_commit": base_commit, "head_commit": head_commit,
                        "entry_id": entry_id, "entry_position": position,
                        "sequence": sequence, "sequence_count": len(pieces),
                        "representation": representation,
                        "body_digest": body_digest, "body_size": len(piece)}
            chunk_id = _sha(_canonical(identity))
            chunks.append({**identity, "chunk_id": chunk_id,
                           "body_base64": base64.b64encode(piece).decode("ascii")})
            ids.append(chunk_id)
        coverage[entry_id] = tuple(ids)

    descriptors = [{key: value for key, value in chunk.items()
                    if key != "body_base64"} for chunk in chunks]
    core: dict[str, object] = {
        "format": FORMAT, "version": VERSION, "hash_algorithm": HASH_ALGORITHM,
        "manifest_digest": manifest_digest, "base_commit": base_commit,
        "head_commit": head_commit, "chunk_byte_bound": chunk_byte_bound,
        "entries": [{"entry_id": _entry_id(manifest_digest, i, entry),
                     "position": i,
                     "chunk_ids": list(coverage[_entry_id(manifest_digest, i, entry)])}
                    for i, entry in enumerate(entries)],
        "chunks": descriptors,
    }
    digest = _sha(_canonical(core))
    index = {**core, "chunk_set_digest": digest}
    canonical = _canonical(index).decode("utf-8")
    result = ChunkSet(tuple(chunks), index, canonical, coverage, digest)
    validate_chunk_index(index, result.chunks, manifest_digest=manifest_digest,
                         base_commit=base_commit, head_commit=head_commit)
    return result


def validate_chunk_index(index: dict[str, object], chunks: object, *,
                         manifest_digest: str, base_commit: str,
                         head_commit: str) -> None:
    """Independently validate ordering, bodies, bindings and exact coverage."""
    if not isinstance(index, dict) or not isinstance(chunks, (list, tuple)):
        raise ChunkingError("chunking.index_malformed")
    try:
        if (index.get("format") != FORMAT or index.get("version") != VERSION
                or index.get("hash_algorithm") != HASH_ALGORITHM
                or set(index) != _INDEX_KEYS):
            raise ChunkingError("chunking.index_malformed")
        if (index.get("manifest_digest") != manifest_digest
                or index.get("base_commit") != base_commit
                or index.get("head_commit") != head_commit):
            raise ChunkingError("chunking.binding_mismatch")
        bound = index.get("chunk_byte_bound")
        if isinstance(bound, bool) or not isinstance(bound, int) or bound <= 0:
            raise ChunkingError("chunking.index_malformed")
        descriptors = index.get("chunks")
        entries = index.get("entries")
        if not isinstance(descriptors, list) or not isinstance(entries, list) \
                or len(descriptors) != len(chunks):
            raise ChunkingError("chunking.coverage_invalid")
        seen: set[str] = set()
        actual_ids: list[str] = []
        by_entry: dict[str, list[str]] = {}
        for position, (descriptor, chunk) in enumerate(zip(descriptors, chunks)):
            if not isinstance(descriptor, dict) or not isinstance(chunk, dict):
                raise ChunkingError("chunking.index_malformed")
            if set(descriptor) != _DESCRIPTOR_KEYS or set(chunk) != _CHUNK_KEYS:
                raise ChunkingError("chunking.index_malformed")
            if {k: v for k, v in chunk.items() if k != "body_base64"} != descriptor:
                raise ChunkingError("chunking.descriptor_mismatch")
            encoded = chunk.get("body_base64")
            if not isinstance(encoded, str):
                raise ChunkingError("chunking.body_invalid")
            try:
                body = base64.b64decode(encoded, validate=True)
            except Exception as exc:
                raise ChunkingError("chunking.body_invalid") from exc
            if len(body) != descriptor.get("body_size") or len(body) > bound \
                    or _sha(body) != descriptor.get("body_digest"):
                raise ChunkingError("chunking.body_digest_mismatch")
            identity = {k: v for k, v in descriptor.items() if k != "chunk_id"}
            chunk_id = descriptor.get("chunk_id")
            if not isinstance(chunk_id, str) or _sha(_canonical(identity)) != chunk_id:
                raise ChunkingError("chunking.chunk_id_mismatch")
            if chunk_id in seen:
                raise ChunkingError("chunking.duplicate_chunk")
            seen.add(chunk_id); actual_ids.append(chunk_id)
            entry_id = descriptor.get("entry_id")
            if not isinstance(entry_id, str):
                raise ChunkingError("chunking.coverage_invalid")
            by_entry.setdefault(entry_id, []).append(chunk_id)
        claimed: list[str] = []
        for position, record in enumerate(entries):
            if (not isinstance(record, dict) or set(record) != _COVERAGE_KEYS
                    or record.get("position") != position):
                raise ChunkingError("chunking.coverage_invalid")
            entry_id = record.get("entry_id"); ids = record.get("chunk_ids")
            if not isinstance(entry_id, str) or not isinstance(ids, list) or not ids \
                    or ids != by_entry.get(entry_id):
                raise ChunkingError("chunking.coverage_invalid")
            for sequence, chunk_id in enumerate(ids):
                descriptor = descriptors[actual_ids.index(chunk_id)]
                if (descriptor.get("sequence") != sequence
                        or descriptor.get("sequence_count") != len(ids)
                        or descriptor.get("entry_position") != position):
                    raise ChunkingError("chunking.coverage_invalid")
            claimed.extend(ids)
        if claimed != actual_ids or len(claimed) != len(set(claimed)):
            raise ChunkingError("chunking.coverage_invalid")
        core = {k: v for k, v in index.items() if k != "chunk_set_digest"}
        if set(index) != set(core) | {"chunk_set_digest"} \
                or _sha(_canonical(core)) != index.get("chunk_set_digest"):
            raise ChunkingError("chunking.chunk_set_digest_mismatch")
    except ChunkingError:
        raise
    except (KeyError, TypeError, ValueError, UnicodeError) as exc:
        raise ChunkingError("chunking.index_malformed", detail=exc) from exc


# Explicit, readable aliases for callers that name the artifact rather than
# the operation.
chunk_candidate = generate_chunks
validate_index = validate_chunk_index
