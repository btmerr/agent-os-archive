"""Append-only visual history for Work.

Visual Versions deliberately reuse the artifact graph's existing taxonomy:

* one ``Evidence`` node records an immutable visual/source snapshot;
* one ``Receipt`` chain records the owner's current Known Good designation;
* restore request/result ``Receipt`` nodes bind a Visual Version to the real
  owner-spec Mission that performs the recovery.

Preview bytes live in a content-addressed state-root store.  They are evidence,
not authority: a missing preview degrades to source/lineage facts and never
changes whether a Version is code-restorable.
"""

from __future__ import annotations
from .storage.node_reads import iter_select

import base64
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import tempfile
from typing import Mapping
import zlib

from .build_product import BuildProduct, BuildProductError
from .flight_recorder import redact
from .graph import Node
from .ids import content_digest
from .work_product import WorkProduct, WorkProductError


CONTRACT_VERSION = 1
PAGE_LIMIT = 200
MAX_PREVIEW_BYTES = 700_000
MAX_STRUCTURE_BYTES = 500_000
MAX_PATHS = 64
MAX_STEPS = 24
_SHA256 = re.compile(r"^sha256:([0-9a-f]{64})$")
_COMMIT = re.compile(r"^[0-9a-f]{40}$")
_TOKEN = re.compile(r"^[\x21-\x7e]{1,200}$")
_MIME_MAGIC = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
}
_REPLAY = {
    "visual_reference": (1, "Visual reference"),
    "code_restorable": (2, "Code-restorable"),
    "runtime_replayable": (3, "Runtime-replayable"),
    "visually_reproduced": (4, "Visually reproduced"),
}
_ATTRIBUTION_BASES = frozenset({"exact", "associated", "possible", "unknown"})


class VisualHistoryError(ValueError):
    def __init__(self, code: str, detail: object = None) -> None:
        self.code, self.detail = code, detail
        super().__init__(code + (f": {detail}" if detail is not None else ""))


def _text(value: object, limit: int, fallback: str = "") -> str:
    clean = str(value or "").strip()
    return (clean or fallback)[:limit]


def _path(value: object) -> str:
    clean = _text(value, 240)
    candidate = PurePosixPath(clean)
    if (not clean or candidate.is_absolute() or ".." in candidate.parts
            or clean.startswith(".git/") or clean == ".git"):
        raise VisualHistoryError(
            "visual_history.path_invalid",
            "source paths must be repository-relative and may not enter .git",
        )
    return candidate.as_posix()


def _commands(value: object, *, field: str) -> list[list[str]]:
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > 20:
        raise VisualHistoryError(
            "visual_history.runtime_invalid", f"{field} must be a bounded list")
    out: list[list[str]] = []
    for raw in value:
        if (not isinstance(raw, list) or not raw or len(raw) > 32
                or not all(isinstance(part, str) and part for part in raw)):
            raise VisualHistoryError(
                "visual_history.runtime_invalid",
                f"each {field} entry must be a non-empty argv array",
            )
        out.append([part[:500] for part in raw])
    return out


def _replay(payload: Mapping[str, object], *, reproduced: bool = False) -> dict:
    source = payload.get("source")
    source = source if isinstance(source, Mapping) else {}
    runtime = payload.get("runtime")
    runtime = runtime if isinstance(runtime, Mapping) else {}
    preview = payload.get("preview")
    preview = preview if isinstance(preview, Mapping) else {}
    if reproduced:
        key = "visually_reproduced"
        reason = "The restored source and recorded views were reproduced."
    elif (source.get("commit") and source.get("paths")
          and (runtime.get("replay_commands")
               or runtime.get("verification_commands"))):
        key = "runtime_replayable"
        reason = "Recorded source and runtime commands can relaunch this view."
    elif source.get("commit") and source.get("paths"):
        key = "code_restorable"
        reason = "Recorded source paths can be restored from an exact Git commit."
    else:
        key = "visual_reference"
        reason = (
            "The visual and provenance remain inspectable, but exact source "
            "restoration was not captured."
        )
    rank, label = _REPLAY[key]
    if not preview.get("digest") and key == "visual_reference":
        reason = "No preview survives; lineage facts remain inspectable."
    return {"key": key, "rank": rank, "label": label, "reason": reason}


class VisualHistory:
    """Read/write facade over immutable graph records and preview CAS blobs."""

    def __init__(self, service) -> None:
        self.service, self.graph = service, service.graph
        self.artifact_root = (
            Path(service.state_root) / "artifacts" / "visual-versions")

    # -- public projection -------------------------------------------------

    def list(self, work_id: str) -> dict:
        from . import policy
        page_limit = policy.get_int('limits.visual_history_versions')
        work = self._work(work_id)
        ids, total = self._version_ids(work_id, limit=page_limit)
        nodes = [self.graph.require(node_id) for node_id in reversed(ids)]
        known_good = self._known_good_marker(work_id)
        restores = self._restore_rows(work_id)
        restored_by_version: dict[str, dict] = {}
        reproduced = set()
        for receipt in restores:
            version_id = str(receipt.payload.get("version_id") or "")
            if receipt.payload.get("effect") == "visual_version_restore_started":
                restored_by_version[version_id] = {
                    "receipt_id": receipt.id,
                    "mission_id": receipt.payload.get("mission_id"),
                    "build_id": (
                        f"build-{receipt.payload.get('mission_id')}"
                        if receipt.payload.get("mission_id") else None),
                    "created_at": receipt.created_at,
                }
            elif receipt.payload.get("effect") == "visual_version_reproduced":
                reproduced.add(version_id)
        offset = max(0, total - len(nodes))
        versions = [
            self._project(
                node,
                number=offset + index + 1,
                is_current=index == len(nodes) - 1,
                is_known_good=(known_good is not None
                               and known_good.payload.get("version_id") == node.id),
                restore=restored_by_version.get(node.id),
                reproduced=node.id in reproduced,
            )
            for index, node in enumerate(nodes)
        ]
        selected = next(
            (row["id"] for row in reversed(versions) if row["is_known_good"]),
            versions[-1]["id"] if versions else None,
        )
        return {
            "contract_version": CONTRACT_VERSION,
            "mode": "live",
            "work": {
                "id": work_id, "title": work.get("title"),
                "repository": work.get("repository"),
            },
            "versions": versions,
            "selected_version_id": selected,
            "known_good_version_id": (
                known_good.payload.get("version_id") if known_good else None),
            "pagination": {
                "limit": page_limit, "returned": len(versions), "total": total,
                "has_more": total > len(versions),
            },
        }

    def capture(
        self, work_id: str, *, title: object = None, summary: object = None,
        source: object = None, view: object = None, preview: object = None,
        runtime: object = None, attribution: object = None,
        structure: object = None, capture_identity: object = None,
        actor: str = "brian",
    ) -> dict:
        work = self._work(work_id)
        normalized_source = self._source(work, source)
        normalized_view = self._view(view)
        normalized_runtime = self._runtime(runtime)
        normalized_attribution = self._attribution(attribution)
        normalized_preview = self._preview(preview)
        normalized_structure = self._structure(structure)
        normalized_capture = self._capture_identity(capture_identity)
        source_ref = work.get("revision") or work.get("source_ref") or {}
        payload = {
            "kind": "visual_version",
            "contract_version": CONTRACT_VERSION,
            "work_id": work_id,
            "title": _text(title, 160, str(work.get("title") or "Saved view")),
            "summary": _text(summary, 1000),
            "source": normalized_source,
            "view": normalized_view,
            "preview": normalized_preview,
            "runtime": normalized_runtime,
            "attribution": normalized_attribution,
            "structure": normalized_structure,
            "work_source": {
                "id": source_ref.get("id"),
                "digest": source_ref.get("digest"),
                "number": source_ref.get("number"),
            },
            **({"capture": normalized_capture} if normalized_capture else {}),
        }
        payload["replay"] = _replay(payload)
        source_id = str(source_ref.get("id") or "")
        with self.graph.transaction() as tx:
            node = tx.put_node(
                "Evidence", payload,
                {"creator": actor, "visual_history_contract": CONTRACT_VERSION},
            )
            if source_id and self.graph.get(source_id) is not None:
                tx.put_edge(node.id, source_id, "derived_from")
            if normalized_capture:
                for causal_id in (
                        normalized_capture["mission_id"],
                        normalized_capture["run_id"]):
                    if self.graph.get(str(causal_id)) is not None:
                        tx.put_edge(node.id, str(causal_id), "derived_from")
        return next(row for row in self.list(work_id)["versions"]
                    if row["id"] == node.id)

    def capture_automatic(
        self, work_id: str, *, capture_identity: Mapping[str, object],
        actor: str = "agentos", **capture: object,
    ) -> dict:
        """Append one Build-bound Visual Version exactly once per capture key."""
        identity = self._capture_identity(capture_identity)
        assert identity is not None
        with self.graph.transaction() if hasattr(self.graph, 'database') else self.graph.lock:
            existing = self._version_by_capture_key(
                work_id, str(identity["key"]))
            if existing is not None:
                return {
                    "id": existing.id, "digest": existing.digest,
                    "idempotent": True,
                }
            created = self.capture(
                work_id, capture_identity=identity, actor=actor, **capture)
        return {**created, "idempotent": False}

    def mark_known_good(
        self, work_id: str, version_id: str, *, actor: str = "brian",
    ) -> dict:
        version = self._version(work_id, version_id)
        payload = {
            "effect": "visual_version_known_good",
            "contract_version": CONTRACT_VERSION,
            "work_id": work_id,
            "version_id": version.id,
            "version_digest": version.digest,
            "designation": "Known Good",
        }
        with self.graph.transaction() as tx:
            previous = self._known_good_marker(work_id)
            if (previous is not None
                    and previous.payload.get("version_id") == version.id):
                return self.list(work_id)
            marker = tx.put_node("Receipt", payload, {"creator": actor})
            tx.put_edge(marker.id, version.id, "receipt_of")
            if previous is not None:
                tx.put_edge(marker.id, previous.id, "supersedes")
        return self.list(work_id)

    def restore(
        self, work_id: str, version_id: str, *, restore_token: object,
        actor: str = "brian",
    ) -> dict:
        token = str(restore_token or "")
        if not _TOKEN.fullmatch(token):
            raise VisualHistoryError(
                "visual_history.restore_token_invalid",
                "restore_token must be 1-200 visible ASCII characters",
            )
        version = self._version(work_id, version_id)
        replay = _replay(version.payload)
        if replay["rank"] < _REPLAY["code_restorable"][0]:
            raise VisualHistoryError(
                "visual_history.not_code_restorable", replay["reason"])
        prior = self._restore_by_token(work_id, token)
        if prior is not None:
            return self._existing_restore(version, prior)
        source = version.payload.get("source") or {}
        repo_root = Path(str(source.get("repository_root") or ""))
        commit = str(source.get("commit") or "")
        self._require_commit(repo_root, commit)
        spec = self._restore_spec(version)
        prior, requested = self._claim_restore_request(
            work_id, version, token, spec, actor)
        if prior is not None:
            return self._existing_restore(version, prior)
        assert requested is not None
        try:
            result = self.service.submit_spec(
                spec=spec, repo_root=str(repo_root), actor=actor)
            mission_id = str(result["mission_id"])
            mission = self.graph.require(mission_id)
            started = self.graph.put_node("Receipt", {
                "effect": "visual_version_restore_started",
                "contract_version": CONTRACT_VERSION,
                "work_id": work_id,
                "version_id": version.id,
                "version_digest": version.digest,
                "restore_token": token,
                "request_receipt_id": requested.id,
                "mission_id": mission_id,
                "mission_digest": mission.digest,
                "source_commit": commit,
            }, {"creator": "agentos", "requested_by": actor})
            self.graph.put_edge(started.id, version.id, "receipt_of")
            self.graph.put_edge(started.id, mission_id, "receipt_of")
            return self._restore_result(version, mission_id, started.id)
        except Exception as exc:
            failed = self.graph.put_node("Receipt", {
                "effect": "visual_version_restore_failed",
                "contract_version": CONTRACT_VERSION,
                "work_id": work_id,
                "version_id": version.id,
                "version_digest": version.digest,
                "restore_token": token,
                "request_receipt_id": requested.id,
                "error": getattr(exc, "code", type(exc).__name__),
                "detail": _text(getattr(exc, "detail", str(exc)), 1000),
            }, {"creator": "agentos", "requested_by": actor})
            self.graph.put_edge(failed.id, version.id, "receipt_of")
            raise VisualHistoryError(
                "visual_history.restore_failed",
                {"error": failed.payload["error"],
                 "detail": failed.payload["detail"],
                 "receipt_id": failed.id},
            ) from exc

    def artifact(self, digest: str) -> tuple[bytes, str]:
        match = _SHA256.fullmatch(str(digest))
        if match is None:
            raise VisualHistoryError(
                "visual_history.artifact_not_found", "Preview does not exist")
        path = self._artifact_path(match.group(1))
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            raise VisualHistoryError(
                "visual_history.artifact_not_found", "Preview does not exist") from None
        if hashlib.sha256(body).hexdigest() != match.group(1):
            raise VisualHistoryError(
                "visual_history.artifact_corrupt", "Preview digest does not match")
        return body, self._mime(body)

    # -- validation and storage -------------------------------------------

    def _work(self, work_id: str) -> dict:
        try:
            return WorkProduct(self.service).get(work_id)
        except WorkProductError as exc:
            raise VisualHistoryError(
                "visual_history.work_not_found", "Work does not exist") from exc

    def _source(self, work: dict, value: object) -> dict:
        raw = value if isinstance(value, dict) else {}
        repository = work.get("repository") or {}
        root = str(repository.get("root") or "")
        supplied_root = _text(raw.get("repository_root"), 1000)
        if supplied_root and Path(supplied_root).expanduser().resolve() != Path(root).expanduser().resolve():
            raise VisualHistoryError(
                "visual_history.repository_mismatch",
                "Visual source must belong to this Work repository",
            )
        commit = _text(raw.get("commit"), 40).lower()
        if commit and not _COMMIT.fullmatch(commit):
            raise VisualHistoryError(
                "visual_history.commit_invalid", "commit must be 40 lowercase hex")
        raw_paths = raw.get("paths") or []
        if (not isinstance(raw_paths, list) or len(raw_paths) > MAX_PATHS):
            raise VisualHistoryError(
                "visual_history.paths_invalid", "paths must be a bounded list")
        paths = []
        for raw_path in raw_paths:
            clean = _path(raw_path)
            if clean not in paths:
                paths.append(clean)
        if commit:
            repo_root = Path(root)
            self._require_commit(repo_root, commit)
            self._require_paths_at_commit(repo_root, commit, paths)
        return {
            "repository_root": root,
            "commit": commit or None,
            "paths": paths,
        }

    @staticmethod
    def _view(value: object) -> dict:
        raw = value if isinstance(value, dict) else {}
        viewport = raw.get("viewport") if isinstance(raw.get("viewport"), dict) else {}
        try:
            width = int(viewport.get("width") or 1440)
            height = int(viewport.get("height") or 900)
            zoom = float(raw.get("zoom") or 1)
            pan_x = float((raw.get("pan") or {}).get("x") or 0)
            pan_y = float((raw.get("pan") or {}).get("y") or 0)
        except (TypeError, ValueError, AttributeError):
            raise VisualHistoryError(
                "visual_history.view_invalid", "view geometry must be numeric") from None
        if not (200 <= width <= 8192 and 200 <= height <= 8192
                and 0.1 <= zoom <= 8 and abs(pan_x) <= 100_000
                and abs(pan_y) <= 100_000):
            raise VisualHistoryError(
                "visual_history.view_invalid", "view geometry is out of bounds")
        return {
            "route": _text(raw.get("route"), 1000, "/"),
            "viewport": {"width": width, "height": height},
            "zoom": zoom, "pan": {"x": pan_x, "y": pan_y},
        }

    @staticmethod
    def _runtime(value: object) -> dict:
        raw = value if isinstance(value, dict) else {}
        return {
            "replay_commands": _commands(
                raw.get("replay_commands"), field="replay_commands"),
            "verification_commands": _commands(
                raw.get("verification_commands"),
                field="verification_commands"),
            "notes": _text(raw.get("notes"), 2000),
        }

    def _attribution(self, value: object) -> dict:
        raw = value if isinstance(value, dict) else {}
        basis = _text(raw.get("basis"), 20, "unknown").lower()
        if basis not in _ATTRIBUTION_BASES:
            raise VisualHistoryError(
                "visual_history.attribution_invalid",
                "basis must be exact, associated, possible, or unknown",
            )
        raw_steps = raw.get("steps") or []
        if not isinstance(raw_steps, list) or len(raw_steps) > MAX_STEPS:
            raise VisualHistoryError(
                "visual_history.attribution_invalid", "steps must be bounded")
        steps = []
        for raw_step in raw_steps:
            if not isinstance(raw_step, dict):
                raise VisualHistoryError(
                    "visual_history.attribution_invalid", "each step must be an object")
            refs = []
            for node_id in raw_step.get("source_refs") or []:
                node_id = _text(node_id, 64)
                if node_id and self.graph.get(node_id) is not None:
                    refs.append(node_id)
            steps.append({
                "kind": _text(raw_step.get("kind"), 40, "event"),
                "label": _text(raw_step.get("label"), 160, "Recorded step"),
                "detail": _text(raw_step.get("detail"), 1000),
                "source_refs": refs[:12],
            })
        summary = _text(raw.get("summary"), 1000)
        if not summary:
            summary = {
                "exact": "Exact recorded identities link this visual change to its causes.",
                "associated": "Recorded timing and lineage associate these causes with the change.",
                "possible": "These are possible causes; the exact link was not recorded.",
                "unknown": "No reliable causal attribution was captured for this change.",
            }[basis]
        return {"basis": basis, "summary": summary, "steps": steps}

    @staticmethod
    def _capture_identity(value: object) -> dict | None:
        if value in (None, {}):
            return None
        if not isinstance(value, Mapping):
            raise VisualHistoryError(
                "visual_history.capture_identity_invalid")
        key = _text(value.get("key"), 80)
        head = _text(value.get("head_commit"), 40).lower()
        mission_id = _text(value.get("mission_id"), 64)
        run_id = _text(value.get("run_id"), 64)
        target_id = _text(value.get("target_id"), 80)
        if (not _SHA256.fullmatch(key) or not _COMMIT.fullmatch(head)
                or not mission_id or not run_id or not target_id):
            raise VisualHistoryError(
                "visual_history.capture_identity_invalid")
        return {
            "key": key, "mission_id": mission_id, "run_id": run_id,
            "target_id": target_id, "head_commit": head,
        }

    def _structure(self, value: object) -> dict:
        if value in (None, {}):
            return {"dom": None, "accessibility": None, "console": None}
        if not isinstance(value, Mapping):
            raise VisualHistoryError(
                "visual_history.structure_invalid", "structure must be an object")
        descriptors: dict[str, dict | None] = {}
        mime_types = {
            "dom": "text/html; charset=utf-8",
            "accessibility": "text/yaml; charset=utf-8",
            "console": "application/json; charset=utf-8",
        }
        for kind, mime_type in mime_types.items():
            raw = value.get(kind)
            if raw is None:
                descriptors[kind] = None
                continue
            if isinstance(raw, str):
                text = raw
            elif kind == "console" and isinstance(raw, (list, dict)):
                text = json.dumps(
                    raw, sort_keys=True, separators=(",", ":"))
            else:
                raise VisualHistoryError(
                    "visual_history.structure_invalid",
                    f"{kind} must be text",
                )
            clean = redact(text)
            encoded = clean.encode("utf-8")
            truncated = len(encoded) > MAX_STRUCTURE_BYTES
            if truncated:
                encoded = encoded[:MAX_STRUCTURE_BYTES].decode(
                    "utf-8", errors="ignore").encode("utf-8")
            descriptors[kind] = self._store_structure(
                kind, encoded, mime_type=mime_type, truncated=truncated)
        return descriptors

    def _store_structure(
        self, kind: str, body: bytes, *, mime_type: str, truncated: bool,
    ) -> dict:
        digest_hex = hashlib.sha256(body).hexdigest()
        digest = f"sha256:{digest_hex}"
        target = (
            self.artifact_root / "structure" / digest_hex[:2]
            / f"{digest_hex}.zlib")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        compressed = zlib.compress(body, 6)
        if target.exists():
            if zlib.decompress(target.read_bytes()) != body:
                raise VisualHistoryError(
                    "visual_history.artifact_collision", digest)
        else:
            descriptor, temporary = tempfile.mkstemp(
                prefix=".visual-structure-", dir=target.parent)
            try:
                os.fchmod(descriptor, 0o600)
                with os.fdopen(descriptor, "wb") as stream:
                    stream.write(compressed)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, target)
            finally:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass
        return {
            "kind": kind, "digest": digest, "mime_type": mime_type,
            "bytes": len(body), "stored_bytes": len(compressed),
            "compression": "zlib", "truncated": truncated,
        }

    def _preview(self, value: object) -> dict:
        if value in (None, {}):
            return {"digest": None, "mime_type": None, "bytes": 0, "url": None}
        if not isinstance(value, dict):
            raise VisualHistoryError(
                "visual_history.preview_invalid", "preview must be an object")
        existing = _text(value.get("digest"), 80)
        if existing:
            body, mime = self.artifact(existing)
            return {
                "digest": existing, "mime_type": mime, "bytes": len(body),
                "url": f"/api/v1/visual-artifacts/{existing}",
            }
        mime = _text(value.get("mime_type"), 40)
        encoded = value.get("base64")
        if mime not in _MIME_MAGIC or not isinstance(encoded, str):
            raise VisualHistoryError(
                "visual_history.preview_invalid",
                "preview requires png, jpeg, or webp base64 bytes",
            )
        try:
            body = base64.b64decode(encoded, validate=True)
        except (ValueError, TypeError):
            raise VisualHistoryError(
                "visual_history.preview_invalid", "preview base64 is invalid") from None
        if not body or len(body) > MAX_PREVIEW_BYTES:
            raise VisualHistoryError(
                "visual_history.preview_invalid",
                f"preview must be 1..{MAX_PREVIEW_BYTES} bytes",
            )
        if not body.startswith(_MIME_MAGIC[mime]):
            raise VisualHistoryError(
                "visual_history.preview_invalid", "preview bytes do not match mime_type")
        if mime == "image/webp" and body[8:12] != b"WEBP":
            raise VisualHistoryError(
                "visual_history.preview_invalid", "preview bytes are not WebP")
        digest = "sha256:" + hashlib.sha256(body).hexdigest()
        self._store_artifact(digest, body)
        return {
            "digest": digest, "mime_type": mime, "bytes": len(body),
            "url": f"/api/v1/visual-artifacts/{digest}",
        }

    def _artifact_path(self, hex_digest: str) -> Path:
        return self.artifact_root / hex_digest[:2] / hex_digest

    def _store_artifact(self, digest: str, body: bytes) -> None:
        match = _SHA256.fullmatch(digest)
        if match is None:
            raise VisualHistoryError("visual_history.preview_invalid")
        target = self._artifact_path(match.group(1))
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if target.exists():
            if target.read_bytes() != body:
                raise VisualHistoryError(
                    "visual_history.artifact_collision", digest)
            return
        descriptor, temporary = tempfile.mkstemp(
            prefix=".visual-version-", dir=target.parent)
        try:
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(body)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
        finally:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass

    @staticmethod
    def _mime(body: bytes) -> str:
        if body.startswith(_MIME_MAGIC["image/png"]):
            return "image/png"
        if body.startswith(_MIME_MAGIC["image/jpeg"]):
            return "image/jpeg"
        if body.startswith(b"RIFF") and body[8:12] == b"WEBP":
            return "image/webp"
        raise VisualHistoryError(
            "visual_history.artifact_corrupt", "Preview type is unknown")

    # -- graph queries -----------------------------------------------------

    def _version_ids(self, work_id: str, *, limit=PAGE_LIMIT) -> tuple[list[str], int]:
        # This product query is intentionally SQL-bounded.  Materializing all
        # Evidence nodes made an old Work page proportional to the whole graph.
        if hasattr(self.graph, 'database'):
            from .storage.query_documents import read_scope
            from .storage.node_reads import select
            with read_scope(self.graph) as conn:
                total = conn.execute("SELECT count(*) AS n FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                    "AND type='Evidence' AND convert_from(payload,'UTF8')::jsonb->>'kind'='visual_version' "
                    "AND convert_from(payload,'UTF8')::jsonb->>'work_id'=%s",
                    (self.graph.scope.workspace, self.graph.project, work_id)).fetchone()['n']
                nodes = select(self.graph, 'Evidence', payload={'kind': 'visual_version', 'work_id': work_id}, limit=limit)
                return [node.id for node in nodes], total
        with self.graph.lock:
            total = int(self.graph._conn.execute(  # noqa: SLF001
                "SELECT COUNT(*) FROM nodes WHERE type='Evidence' "
                "AND json_extract(payload,'$.kind')='visual_version' "
                "AND json_extract(payload,'$.work_id')=?", (work_id,),
            ).fetchone()[0])
            rows = self.graph._conn.execute(  # noqa: SLF001
                "SELECT id FROM nodes WHERE type='Evidence' "
                "AND json_extract(payload,'$.kind')='visual_version' "
                "AND json_extract(payload,'$.work_id')=? "
                "ORDER BY id DESC LIMIT ?", (work_id, limit),
            ).fetchall()
        return [str(row[0]) for row in rows], total

    def _version_by_capture_key(
        self, work_id: str, capture_key: str,
    ) -> Node | None:
        from .storage.node_reads import select
        return next(iter(select(self.graph, 'Evidence', payload={'kind': 'visual_version',
            'work_id': work_id, 'capture.key': capture_key}, limit=1)), None)

    def _version(self, work_id: str, version_id: str) -> Node:
        node = self.graph.get(str(version_id))
        if (node is None or node.type != "Evidence"
                or node.payload.get("kind") != "visual_version"
                or node.payload.get("work_id") != work_id):
            raise VisualHistoryError(
                "visual_history.version_not_found", "Visual Version does not exist")
        return node

    def _known_good_marker(self, work_id: str) -> Node | None:
        from .storage.node_reads import select
        return next(iter(select(self.graph, 'Receipt', payload={'effect': 'visual_version_known_good',
            'work_id': work_id}, limit=1)), None)

    def _restore_rows(self, work_id: str) -> list[Node]:
        from .storage.node_reads import select
        return sorted((node for effect in ('visual_version_restore_started', 'visual_version_reproduced')
            for node in iter_select(self.graph, 'Receipt', payload={'effect': effect, 'work_id': work_id})), key=lambda node: node.id)

    def _restore_by_token(self, work_id: str, token: str) -> Node | None:
        from .storage.node_reads import select
        return max((node for effect in ('visual_version_restore_requested', 'visual_version_restore_started',
            'visual_version_restore_failed') for node in select(self.graph, 'Receipt',
                payload={'effect': effect, 'work_id': work_id, 'restore_token': token}, limit=1)),
            key=lambda node: node.id, default=None)

    # -- restore -----------------------------------------------------------

    def _claim_restore_request(
        self, work_id: str, version: Node, token: str,
        spec: Mapping[str, object], actor: str,
    ) -> tuple[Node | None, Node | None]:
        """Atomically reserve one retry token before any Build is created."""
        prior_id: str | None = None
        requested: Node | None = None
        with self.graph.transaction() as tx:
            row = self._restore_by_token(work_id, token)
            if row:
                prior_id = row.id
            else:
                requested = tx.put_node("Receipt", {
                    "effect": "visual_version_restore_requested",
                    "contract_version": CONTRACT_VERSION,
                    "work_id": work_id,
                    "version_id": version.id,
                    "version_digest": version.digest,
                    "restore_token": token,
                    "spec_digest": content_digest(spec),
                }, {"creator": actor})
                tx.put_edge(requested.id, version.id, "receipt_of")
        return (
            self.graph.require(prior_id) if prior_id is not None else None,
            requested,
        )

    def _existing_restore(self, version: Node, receipt: Node) -> dict:
        mission_id = str(receipt.payload.get("mission_id") or "")
        if mission_id:
            return self._restore_result(
                version, mission_id, receipt.id, idempotent=True)
        raise VisualHistoryError(
            "visual_history.restore_already_recorded",
            "This restore token already records an unfinished or failed attempt",
        )

    @staticmethod
    def _require_commit(root: Path, commit: str) -> None:
        if not root.is_dir() or not _COMMIT.fullmatch(commit):
            raise VisualHistoryError(
                "visual_history.source_unavailable",
                "The recorded repository or commit is unavailable on this host",
            )
        result = subprocess.run(
            ["/usr/bin/git", "cat-file", "-e", f"{commit}^{{commit}}"],
            cwd=root, capture_output=True, text=True,
            env={"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
        )
        if result.returncode:
            raise VisualHistoryError(
                "visual_history.source_unavailable",
                "The exact recorded commit is not available on this host",
            )

    @staticmethod
    def _require_paths_at_commit(
        root: Path, commit: str, paths: list[str],
    ) -> None:
        for path in paths:
            result = subprocess.run(
                ["/usr/bin/git", "cat-file", "-e", f"{commit}:{path}"],
                cwd=root, capture_output=True, text=True,
                env={"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
            )
            if result.returncode:
                raise VisualHistoryError(
                    "visual_history.source_unavailable",
                    f"The recorded path does not exist at the exact commit: {path}",
                )

    @staticmethod
    def _restore_spec(version: Node) -> dict:
        source = dict(version.payload.get("source") or {})
        runtime = dict(version.payload.get("runtime") or {})
        paths = list(source.get("paths") or [])
        commit = str(source.get("commit"))
        label = _text(version.payload.get("title"), 100, "saved view")
        verification = list(runtime.get("verification_commands") or [])
        if not verification:
            verification = [["git", "diff", "--check"]]
        return {
            "goal": f"Restore {label} from Visual Version {version.id}",
            "outcome": (
                f"The recorded paths are restored from commit {commit}; later "
                "history remains available, and saved views are reproduced where "
                "the capture includes a runtime recipe."
            ),
            "why": (
                "The owner selected a known visual state without authorizing a "
                "destructive Git rewind."
            ),
            "included_scope": [
                f"Restore only {', '.join(paths)} from commit {commit}.",
                "Preserve current and later Git history as separate lineage.",
                "Use the recorded view and runtime facts as comparison evidence.",
            ],
            "excluded_scope": [
                "No reset, rebase, force-push, or deletion of later history.",
                "No changes outside the recorded writable paths.",
                "No claim of visual reproduction without comparison evidence.",
            ],
            "writable_paths": paths,
            "verification_commands": verification,
            "network": False,
            "limits": {
                "timeout_seconds": 1800,
                "max_files": max(2, min(64, len(paths) * 2)),
                "max_diff_lines": 3000,
            },
            "delivery": {"title": f"Restore {label}"[:100]},
            "success_criteria": [
                f"Every recorded path matches its state at {commit}.",
                "Current and later history remain reachable and unchanged.",
                "Verification runs from the current repository base.",
                "Any failed runtime reproduction is reported as degraded, not hidden.",
            ],
            "risks": [
                "An old source state may no longer reproduce under current dependencies.",
                "A broad recorded path could restore more source than the visual change needs.",
            ],
            "size_judgment": "small-code",
            "executor": None,
            "planning_effort": None,
            "reviewer_tier": None,
        }

    def _restore_result(
        self, version: Node, mission_id: str, receipt_id: str, *,
        idempotent: bool = False,
    ) -> dict:
        try:
            build = BuildProduct(self.service).get(mission_id)
        except BuildProductError:
            build = {
                "id": mission_id,
                "build_id": f"build-{mission_id}",
                "title": self.graph.require(mission_id).payload.get("goal"),
                "state": "Needs you",
                "state_detail": "Review the exact restore specification.",
            }
        return {
            "status": "build_created",
            "contract_version": CONTRACT_VERSION,
            "version_id": version.id,
            "receipt_id": receipt_id,
            "idempotent": idempotent,
            "build": build,
            "next_action": "Review the new Build specification before it runs.",
        }

    def _project(
        self, node: Node, *, number: int, is_current: bool,
        is_known_good: bool, restore: dict | None, reproduced: bool,
    ) -> dict:
        payload = dict(node.payload)
        preview = dict(payload.get("preview") or {})
        if preview.get("digest"):
            preview["url"] = f"/api/v1/visual-artifacts/{preview['digest']}"
        replay = _replay(payload, reproduced=reproduced)
        status = (
            "current" if is_current else
            "known_good" if is_known_good else
            "restored" if restore else "intermediate"
        )
        return {
            "id": node.id, "digest": node.digest, "number": number,
            "label": f"Version {number}", "status": status,
            "is_current": is_current, "is_known_good": is_known_good,
            "was_restored": restore is not None,
            "title": payload.get("title"), "summary": payload.get("summary"),
            "created_at": node.created_at,
            "preview": preview, "source": payload.get("source"),
            "view": payload.get("view"), "runtime": payload.get("runtime"),
            "replay": replay, "attribution": payload.get("attribution"),
            "structure": payload.get("structure") or {},
            "capture": payload.get("capture") or {},
            "restore": restore,
            "actions": {
                "compare": bool(preview.get("digest")),
                "mark_known_good": not is_known_good,
                "restore": replay["rank"] >= _REPLAY["code_restorable"][0],
                "why": True,
            },
        }
