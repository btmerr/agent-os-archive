"""Signed retained-package inventories and portable, offline audit exports.

A checkpoint authenticates an inventory, not the installation's entire history.
Its ancestor digests allow an auditor holding one checkpoint to detect an older
export or a fork without consulting this installation or any online service.
"""

from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
import shutil
import tempfile
import time

from . import audit_package as audit

SCHEMA = "agentos.audit-checkpoint.v1"
EXPORT_SCHEMA = "agentos.audit-export.v1"


def _safe_path(name):
    if (not isinstance(name, str) or not name or "\\" in name
            or PurePosixPath(name).is_absolute() or ".." in name.split("/")
            or str(PurePosixPath(name)) != name):
        raise ValueError("audit.unsafe_record_path")
    return name


def _read(path):
    data = Path(path).read_bytes()
    value = json.loads(data)
    if not isinstance(value, dict):
        raise ValueError("audit.invalid_document")
    return value, audit._digest(data)


def _checkpoint_signature(document, trusted_key=None, key=None):
    """Adapt the package signing primitives to a self-contained checkpoint."""
    payload = {name: value for name, value in document.items() if name != "signature"}
    with tempfile.TemporaryDirectory() as scratch:
        directory = Path(scratch)
        (directory / audit.MANIFEST).write_bytes(audit._canonical(payload))
        if key is not None:
            audit._sign(key, directory / audit.MANIFEST)
            return (directory / audit.SIGNATURE).read_text()
        (directory / audit.SIGNATURE).write_text(document["signature"])
        return audit._signature_ok(directory, trusted_key)[0]


def _inventory(document):
    if document.get("schema") != SCHEMA:
        raise ValueError("audit.invalid_checkpoint_schema")
    ancestors = document["ancestors"]
    if (not isinstance(ancestors, list) or document["sequence"] != len(ancestors) + 1
            or document["previous_sha256"] != (ancestors[-1] if ancestors else None)
            or any(not _is_digest(item) for item in ancestors)):
        raise ValueError("audit.invalid_checkpoint_ancestry")
    records = {}
    for row in document["records"]:
        name = _safe_path(row["path"])
        if name in records or not _is_digest(row["manifest_sha256"]):
            raise ValueError("audit.invalid_checkpoint_record")
        records[name] = row["manifest_sha256"]
    return records


def _is_digest(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _chain(directory, trusted_key):
    chain, digests, retained = [], [], {}
    for path in sorted(Path(directory).glob("*.json")):
        document, digest = _read(path)
        records = _inventory(document)
        if not _checkpoint_signature(document, trusted_key):
            raise ValueError(f"audit.checkpoint_signature_failed: {path.name}")
        if document["ancestors"] != digests:
            raise ValueError("audit.checkpoint_chain_diverged")
        if any(records.get(name) != value for name, value in retained.items()):
            raise ValueError("audit.checkpoint_records_changed")
        chain.append((path, document, digest))
        digests.append(digest)
        retained = records
    return chain


def _package_manifest(directory):
    """Reject paths outside the package before calling the package verifier."""
    if directory.is_symlink() or any(p.is_symlink() for p in directory.rglob("*")):
        raise ValueError("audit.package_symlink")
    manifest, digest = _read(directory / audit.MANIFEST)
    for row in manifest["files"]:
        name = _safe_path(row["path"])
        if PurePosixPath(name).name != name:
            raise ValueError("audit.nested_package_file")
    return manifest, digest


def _retained(root, trusted_key):
    root = Path(root)
    if not root.is_dir() or root.is_symlink() or any(p.is_symlink() for p in root.rglob("*")):
        raise ValueError("audit.invalid_retained_root")
    records = {}
    for path in sorted(root.rglob(audit.MANIFEST)):
        directory = path.parent
        name = _safe_path(directory.relative_to(root).as_posix())
        manifest, digest = _package_manifest(directory)
        if manifest.get("redacted") is not False:
            raise ValueError(f"audit.redacted_original: {name}")
        report = audit.verify(directory, trusted_key)
        if not report["integrity"]["ok"] or not report["completeness"]["ok"]:
            raise ValueError(f"audit.original_integrity_failed: {name}")
        records[name] = digest
    return records


def checkpoint(root, *, state_dir):
    """Append a signed inventory, refusing removal or modification of prior records."""
    trusted_key = audit.public_key(state_dir)
    directory = Path(state_dir) / "audit" / "checkpoints"
    chain = _chain(directory, trusted_key)
    records = _retained(root, trusted_key)
    previous = _inventory(chain[-1][1]) if chain else {}
    for name, digest in previous.items():
        if records.get(name) != digest:
            raise ValueError(f"audit.retained_record_missing_or_changed: {name}")
    document = {"schema": SCHEMA, "sequence": len(chain) + 1, "created_at": time.time(),
                "previous_sha256": chain[-1][2] if chain else None,
                "ancestors": [item[2] for item in chain],
                "records": [{"path": name, "manifest_sha256": digest}
                            for name, digest in sorted(records.items())]}
    document["signature"] = _checkpoint_signature(document, key=audit.signing_key(state_dir))
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{document['sequence']:020d}.json"
    with path.open("xb") as stream:
        stream.write(audit._canonical(document))
    return path


def export(root, out_dir, *, state_dir, redacted=False):
    """Copy the latest checkpoint's packages and entire signed chain to a new directory."""
    root, out = Path(root), Path(out_dir)
    trusted_key = audit.public_key(state_dir)
    chain = _chain(Path(state_dir) / "audit" / "checkpoints", trusted_key)
    if not chain:
        raise ValueError("audit.checkpoint_required")
    records = _retained(root, trusted_key)
    expected = _inventory(chain[-1][1])
    for name, digest in expected.items():
        if records.get(name) != digest:
            raise ValueError(f"audit.retained_record_missing_or_changed: {name}")
    if out.resolve().is_relative_to(root.resolve()):
        raise ValueError("audit.export_inside_retained_root")
    out.mkdir(parents=True, exist_ok=False)
    (out / "packages").mkdir()
    (out / "checkpoints").mkdir()
    for name in expected:
        target = out / "packages" / name
        if redacted:
            audit.share(root / name, target, state_dir=state_dir, trusted_key=trusted_key)
        else:
            shutil.copytree(root / name, target)
    for path, _, _ in chain:
        shutil.copyfile(path, out / "checkpoints" / path.name)
    return {"export": str(out), "checkpoint": chain[-1][0].name,
            "records": len(expected), "redacted": redacted}


def _record_report(directory, expected, trusted_key, max_age_days):
    if not (directory / audit.MANIFEST).exists():
        return None
    manifest, digest = _package_manifest(directory)
    report = audit.verify(directory, trusted_key, max_age_days=max_age_days)
    bound = expected is None or digest == expected or (manifest.get("redacted") is True
                                    and manifest.get("original_manifest_sha256") == expected)
    report["integrity"]["ok"] = report["integrity"]["ok"] and bound
    report["integrity"]["checkpoint_match"] = bound
    return report


def _dimension(values):
    return False if False in values else (None if None in values else True)


def verify(directory, trusted_key, checkpoint_path, *, max_age_days=None):
    """Verify an export relative to the auditor's independently retained checkpoint."""
    directory = Path(directory)
    report = {"schema": EXPORT_SCHEMA,
              "integrity": {"ok": False, "modified": [], "errors": []},
              "completeness": {"ok": None, "omitted": [], "beyond_checkpoint": []},
              "attribution": {"ok": False, "records": {}},
              "freshness": {"ok": None, "stale": [], "beyond_checkpoint": []}, "records": {}}
    try:
        if any(path.is_symlink() for path in directory.rglob("*")):
            raise ValueError("audit.export_symlink")
        trusted, trusted_digest = _read(checkpoint_path)
        known = _inventory(trusted)
        if not _checkpoint_signature(trusted, trusted_key):
            raise ValueError("audit.trusted_checkpoint_signature_failed")
        chain = _chain(directory / "checkpoints", trusted_key)
        if not chain:
            raise ValueError("audit.export_checkpoint_chain_missing")
        tip = _inventory(chain[-1][1])
        supplied = [item[2] for item in chain]
        anchored = trusted["ancestors"] + [trusted_digest]
        common = min(len(supplied), len(anchored))
        if supplied[:common] != anchored[:common]:
            raise ValueError("audit.checkpoint_chain_diverged")
        older = len(supplied) < len(anchored)
        if older and any(known.get(name) != digest for name, digest in tip.items()):
            raise ValueError("audit.checkpoint_records_changed")
        beyond = sorted(set(tip) - set(known))
        stale = sorted(set(known) - set(tip) or set(known)) if older else []
        expected = {**tip, **known}
        observed = {p.parent.relative_to(directory / "packages").as_posix()
                    for p in (directory / "packages").rglob(audit.MANIFEST)}
        beyond = sorted(set(beyond) | (observed - set(expected)))
        report["completeness"]["beyond_checkpoint"] = beyond
        report["freshness"].update(stale=stale, beyond_checkpoint=beyond, checkpoint_stale=older)
        _verify_records(directory, expected, beyond, trusted_key, max_age_days, report)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        report["integrity"]["ok"] = False
        report["integrity"]["errors"].append(str(exc))
    report["ok"] = all(report[name]["ok"] is not False for name in
                       ("integrity", "completeness", "attribution", "freshness"))
    return report


def _verify_records(directory, expected, beyond, trusted_key, max_age_days, report):
    dimensions = {name: [] for name in ("integrity", "completeness", "attribution", "freshness")}
    for name in sorted(set(expected) | set(beyond)):
        try:
            item = _record_report(directory / "packages" / _safe_path(name), expected.get(name),
                                  trusted_key, max_age_days)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            report["integrity"]["modified"].append(name)
            report["integrity"]["errors"].append(f"{name}: {exc}")
            dimensions["integrity"].append(False)
            continue
        if item is None:
            report["completeness"]["omitted"].append(name)
            dimensions["completeness"].append(False)
            continue
        if name in beyond:
            item["completeness"]["ok"] = item["freshness"]["ok"] = None
        report["records"][name] = item
        report["attribution"]["records"][name] = item["attribution"]
        if not item["integrity"]["ok"]:
            report["integrity"]["modified"].append(name)
        if not item["completeness"]["ok"] and name not in beyond:
            report["completeness"]["omitted"].append(name)
        for dimension in dimensions:
            dimensions[dimension].append(item[dimension]["ok"])
    dimensions["completeness"].extend([None] if beyond else [])
    dimensions["freshness"].extend([False] if report["freshness"]["checkpoint_stale"] else [None] if beyond else [True])
    for name, values in dimensions.items():
        # With no age limit, checkpoint membership still establishes relative freshness.
        if name == "freshness" and max_age_days is None and not beyond:
            values = [False] if report["freshness"]["checkpoint_stale"] else [True]
        report[name]["ok"] = _dimension(values)
