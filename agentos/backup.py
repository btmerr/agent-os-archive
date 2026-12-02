"""Recovery backups, mirror resolution, and restore-drill records.

``create_backup`` takes one PostgreSQL recovery set through
``agentos.storage.native_backup``. ``BackupScheduler`` repeats it, but the
server starts the scheduler only when ``AGENTOS_BACKUP_INTERVAL_SECONDS``
names a positive interval (owner decision 2026-09-12: the automatic hourly
sets and their iCloud mirror consumed 120 GiB and helped fill the disk).
The mirror is ``AGENTOS_BACKUP_MIRROR`` when set, otherwise the iCloud Drive
folder when it is available on this machine.

The restore drill lives in ``agentos.storage.native_restore``; a successful
drill is recorded here so diagnostics can report its age.
``inspect_backup_set`` still reads older graph-snapshot sets for the doctor.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import secrets
import sqlite3
import threading
import traceback
from typing import Mapping


BACKUP_INTERVAL_SECONDS = 60 * 60
BACKUP_INTERVAL_ENV = "AGENTOS_BACKUP_INTERVAL_SECONDS"


def scheduled_backup_interval(env: Mapping[str, str] | None = None) -> float | None:
    """The automatic backup interval, or None: automatic backups are off.

    Owner decision 2026-09-12. A positive number of seconds in
    AGENTOS_BACKUP_INTERVAL_SECONDS (forwarded to serve like every other
    AGENTOS_* posture variable) turns the startup-and-periodic scheduler
    back on; anything else, including unset, keeps it off.
    """
    raw = (os.environ if env is None else env).get(BACKUP_INTERVAL_ENV, "")
    try:
        interval = float(str(raw).strip())
    except ValueError:
        return None
    return interval if interval > 0 else None
BACKUP_RETAIN = 8
MIRROR_ENV = "AGENTOS_BACKUP_MIRROR"
ICLOUD_DRIVE_FOLDER = "Library/Mobile Documents/com~apple~CloudDocs"
DEFAULT_MIRROR_NAME = "agentos-backups"
DRILL_RECORD_NAME = "restore-drill.json"
DRILL_FRESH_SECONDS = 7 * 24 * 60 * 60
BACKUP_SET_SCHEMA = "agentos-backup-set.v1"
RUNS_MANIFEST_SCHEMA = "agentos-runs-artifact-manifest.v1"
ARTIFACT_FINDING_SAMPLE = 25

_SET_MEMBER_KINDS = ("graph", "policy", "operational", "runs_manifest")


def _stamp_from_snapshot(snapshot: Path) -> str | None:
    name = Path(snapshot).name
    if not name.startswith("graph-") or not name.endswith(".sqlite3"):
        return None
    stamp = name[len("graph-"):-len(".sqlite3")]
    return stamp if stamp else None


def backup_set_paths(snapshot: Path) -> dict[str, Path]:
    """Return the companion paths for one graph snapshot.

    Companion names intentionally do not begin with ``graph-``. The legacy
    glob remains the completed-set/rotation index and cannot accidentally
    count or unlink a companion as an independent snapshot.
    """
    snapshot = Path(snapshot)
    stamp = _stamp_from_snapshot(snapshot)
    if stamp is None:
        return {"graph": snapshot}
    return {
        "graph": snapshot,
        "policy": snapshot.parent / f"policy-{stamp}.json",
        "operational": snapshot.parent / f"operational-{stamp}.sqlite3",
        "runs_manifest": snapshot.parent / f"runs-manifest-{stamp}.json",
        "set_manifest": snapshot.parent / f"backup-set-{stamp}.json",
    }


@dataclass(frozen=True)
class MirrorResolution:
    """Where mirrored snapshots go, and why.

    ``source`` is ``environment`` (explicit ``AGENTOS_BACKUP_MIRROR``),
    ``default`` (the iCloud Drive folder), or ``unavailable`` (no usable
    mirror; ``path`` is None and ``warning`` explains the gap).
    """

    path: Path | None
    source: str
    warning: str | None = None


def resolve_mirror(
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> MirrorResolution:
    """Resolve the backup mirror without creating anything.

    An explicit ``AGENTOS_BACKUP_MIRROR`` always wins. Otherwise the iCloud
    Drive default is used only when its parent folder actually exists, so
    machines without iCloud simply report no mirror instead of creating a
    local lookalike directory tree.
    """
    env = os.environ if env is None else env
    home = Path.home() if home is None else Path(home)
    explicit = (env.get(MIRROR_ENV) or "").strip()
    if explicit:
        return MirrorResolution(Path(explicit).expanduser(), "environment")
    icloud = home / ICLOUD_DRIVE_FOLDER
    if icloud.is_dir():
        return MirrorResolution(icloud / DEFAULT_MIRROR_NAME, "default")
    return MirrorResolution(
        None, "unavailable",
        warning=f"no off-volume mirror: {MIRROR_ENV} is unset and the default "
                "iCloud Drive folder is unavailable on this machine",
    )


def completed_backups(state_root: Path) -> list[Path]:
    """Completed snapshots, oldest first. Temporary files are excluded."""
    directory = Path(state_root) / "backups"
    if not directory.is_dir():
        return []
    return sorted(directory.glob("graph-*.sqlite3"), key=lambda path: path.name)


def completed_mirrored(mirror_dir: Path | None) -> list[Path]:
    """Completed mirrored snapshots, oldest first. Temporaries are excluded."""
    if mirror_dir is None:
        return []
    directory = Path(mirror_dir)
    if not directory.is_dir():
        return []
    return sorted(directory.glob("graph-*.sqlite3"), key=lambda path: path.name)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_backup(
    graph,
    state_root: Path,
    *,
    retain: int = BACKUP_RETAIN,
    mirror: MirrorResolution | None = None,
) -> Path:
    """Create one PostgreSQL recovery set and return its directory."""
    from .storage.native_backup import create
    return create(graph, state_root, retain=retain, mirror=mirror if mirror is not None else resolve_mirror())


def record_drill(state_root: Path, record: dict) -> Path:
    """Atomically record a successful restore drill under the state root."""
    directory = Path(state_root) / "backups"
    directory.mkdir(parents=True, exist_ok=True)
    final = directory / DRILL_RECORD_NAME
    temporary = directory / f".{DRILL_RECORD_NAME}-{secrets.token_hex(4)}.tmp"
    try:
        temporary.write_text(json.dumps(record, indent=2), encoding="utf-8")
        os.replace(temporary, final)
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return final


def last_drill(state_root: Path) -> dict | None:
    """The last recorded successful drill, or None when missing/unreadable."""
    path = Path(state_root) / "backups" / DRILL_RECORD_NAME
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict) or "verified_at" not in record:
        return None
    return record


def _finding(code: str, detail: str, **extra: object) -> dict[str, object]:
    return {"code": code, "severity": "error", "detail": detail, **extra}


def inspect_backup_set(
    snapshot: Path,
    *,
    state_root: Path,
    check_artifacts: bool = True,
) -> dict:
    """Validate set membership and the external runs-artifact expectation."""
    snapshot = Path(snapshot)
    paths = backup_set_paths(snapshot)
    set_path = paths.get("set_manifest")
    findings: list[dict[str, object]] = []
    if set_path is None or not set_path.is_file():
        findings.extend([
            _finding(
                "incomplete_set",
                "legacy graph-only snapshot has no backup-set manifest",
                snapshot=snapshot.name,
            ),
            _finding(
                "backup_set_manifest_missing",
                "the backup-set manifest is absent",
                path=set_path.name if set_path else None,
            ),
        ])
        return {
            "complete": False,
            "legacy": True,
            "schema": None,
            "members": {},
            "findings": findings,
        }
    try:
        descriptor = json.loads(set_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError) as exc:
        findings.extend([
            _finding("incomplete_set", "backup-set manifest is unreadable"),
            _finding(
                "backup_set_manifest_unreadable", str(exc), path=set_path.name),
        ])
        return {
            "complete": False,
            "legacy": False,
            "schema": None,
            "members": {},
            "findings": findings,
        }
    if (not isinstance(descriptor, dict)
            or descriptor.get("schema") != BACKUP_SET_SCHEMA
            or not isinstance(descriptor.get("members"), dict)):
        findings.extend([
            _finding("incomplete_set", "backup-set manifest schema is invalid"),
            _finding(
                "backup_set_manifest_unreadable",
                f"expected schema {BACKUP_SET_SCHEMA}", path=set_path.name,
            ),
        ])
        return {
            "complete": False,
            "legacy": False,
            "schema": descriptor.get("schema") if isinstance(descriptor, dict)
            else None,
            "members": {},
            "findings": findings,
        }

    member_report: dict[str, dict[str, object]] = {}
    records = descriptor["members"]
    for kind in _SET_MEMBER_KINDS:
        expected_path = paths[kind]
        record = records.get(kind)
        status: dict[str, object] = {
            "path": expected_path.as_posix(), "present": expected_path.is_file(),
        }
        member_report[kind] = status
        if not expected_path.is_file():
            findings.append(_finding(
                "backup_set_member_missing",
                f"backup-set member {kind} is absent",
                member=kind, path=expected_path.name,
            ))
            if kind == "policy":
                findings.append(_finding(
                    "policy_missing", "policy.json backup member is absent",
                    path=expected_path.name))
            elif kind == "operational":
                findings.append(_finding(
                    "operational_db_missing",
                    "operational.db backup member is absent",
                    path=expected_path.name))
            elif kind == "runs_manifest":
                findings.append(_finding(
                    "runs_manifest_missing",
                    "runs artifact manifest is absent", path=expected_path.name))
            continue
        if (not isinstance(record, dict)
                or record.get("name") != expected_path.name
                or not isinstance(record.get("sha256"), str)
                or not isinstance(record.get("size"), int)):
            findings.append(_finding(
                "backup_set_member_invalid",
                f"backup-set member record for {kind} is invalid", member=kind,
                path=expected_path.name,
            ))
            continue
        try:
            actual_size = expected_path.stat().st_size
            actual_digest = _sha256_file(expected_path)
        except OSError as exc:
            findings.append(_finding(
                "backup_set_member_invalid", str(exc), member=kind,
                path=expected_path.name,
            ))
            continue
        status.update({"size": actual_size, "sha256": actual_digest})
        if (actual_size != record["size"]
                or actual_digest != record["sha256"]):
            findings.append(_finding(
                "backup_set_member_invalid",
                f"backup-set member {kind} does not match its digest and size",
                member=kind, path=expected_path.name,
            ))

    policy_path = paths["policy"]
    if policy_path.is_file():
        try:
            policy = json.loads(policy_path.read_text(encoding="utf-8"))
            if not isinstance(policy, dict):
                raise ValueError("policy backup is not a JSON object")
        except (OSError, UnicodeError, ValueError) as exc:
            findings.append(_finding(
                "policy_unreadable", str(exc), path=policy_path.name))

    operational_path = paths["operational"]
    if operational_path.is_file():
        try:
            uri = operational_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(uri, uri=True)
            try:
                integrity = connection.execute("PRAGMA integrity_check").fetchone()
            finally:
                connection.close()
            if integrity is None or integrity[0] != "ok":
                raise sqlite3.DatabaseError(
                    integrity[0] if integrity else "no integrity result")
        except (OSError, sqlite3.DatabaseError) as exc:
            findings.append(_finding(
                "operational_db_unreadable", str(exc),
                path=operational_path.name))

    runs_manifest: dict | None = None
    runs_path = paths["runs_manifest"]
    if runs_path.is_file():
        try:
            parsed = json.loads(runs_path.read_text(encoding="utf-8"))
            if (not isinstance(parsed, dict)
                    or parsed.get("schema") != RUNS_MANIFEST_SCHEMA
                    or not isinstance(parsed.get("artifacts"), list)
                    or not all(
                        isinstance(entry, dict)
                        and isinstance(entry.get("path"), str)
                        and isinstance(entry.get("sha256"), str)
                        and isinstance(entry.get("size"), int)
                        for entry in parsed.get("artifacts", []))
                    or not isinstance(
                        parsed.get("missing_reference_count"), int)
                    or int(parsed.get("missing_reference_count", -1)) < 0
                    or not isinstance(
                        parsed.get("missing_references_sample"), list)
                    or not all(isinstance(entry, dict) for entry in
                               parsed.get("missing_references_sample", []))):
                raise ValueError("runs artifact manifest schema is invalid")
            runs_manifest = parsed
        except (OSError, UnicodeError, ValueError) as exc:
            findings.append(_finding(
                "runs_manifest_unreadable", str(exc), path=runs_path.name))
    if runs_manifest is not None:
        missing: list[dict[str, object]] = list(
            runs_manifest.get("missing_references_sample") or [])
        missing_count = int(runs_manifest.get("missing_reference_count") or 0)
        changed: list[dict[str, object]] = []
        changed_count = 0
        if check_artifacts:
            root = Path(state_root).resolve()
            runs_root = root / "runs"
            for entry in runs_manifest["artifacts"]:
                if not isinstance(entry, dict) or not isinstance(
                        entry.get("path"), str):
                    changed_count += 1
                    changed.append({"path": None, "detail": "invalid entry"})
                    continue
                relative = Path(entry["path"])
                path = root / relative
                try:
                    resolved = path.resolve(strict=True)
                    if (relative.is_absolute() or ".." in relative.parts
                            or not resolved.is_relative_to(runs_root)
                            or not resolved.is_file() or path.is_symlink()):
                        raise OSError("artifact is missing or outside runs")
                    size = resolved.stat().st_size
                    digest = _sha256_file(resolved)
                except OSError as exc:
                    missing_count += 1
                    if len(missing) < ARTIFACT_FINDING_SAMPLE:
                        missing.append({
                            "path": entry.get("path"), "detail": str(exc),
                            "referenced_by": entry.get("referenced_by", []),
                        })
                    continue
                if size != entry.get("size") or digest != entry.get("sha256"):
                    changed_count += 1
                    if len(changed) < ARTIFACT_FINDING_SAMPLE:
                        changed.append({
                            "path": entry.get("path"), "size": size,
                            "sha256": digest,
                        })
        if missing_count:
            findings.append(_finding(
                "referenced_evidence_artifact_missing",
                f"{missing_count} run artifact(s) referenced by Evidence/Receipt "
                "nodes are missing from disk",
                count=missing_count, sample=missing[:ARTIFACT_FINDING_SAMPLE],
                sample_limit=ARTIFACT_FINDING_SAMPLE,
            ))
        if changed_count:
            findings.append(_finding(
                "referenced_evidence_artifact_changed",
                f"{changed_count} manifested run artifact(s) changed on disk",
                count=changed_count, sample=changed[:ARTIFACT_FINDING_SAMPLE],
                sample_limit=ARTIFACT_FINDING_SAMPLE,
            ))

    if findings and not any(row["code"] == "incomplete_set" for row in findings):
        findings.insert(0, _finding(
            "incomplete_set",
            "the recovery backup set or its external artifact expectation is incomplete",
        ))
    return {
        "complete": not findings,
        "legacy": False,
        "schema": descriptor["schema"],
        "members": member_report,
        "findings": findings,
        "recovery_notes": descriptor.get("recovery_notes", []),
    }


def start_backup_scheduler(graph, state_root: Path) -> "BackupScheduler":
    """Start the periodic scheduler only when the owner enabled it.

    Disabled (the default) returns an unstarted scheduler: stop() is a no-op
    on it and its ident stays None, so serve's shutdown path is the same
    either way.
    """
    interval = scheduled_backup_interval()
    scheduler = BackupScheduler(graph, state_root, interval=interval or BACKUP_INTERVAL_SECONDS)
    if interval:
        scheduler.start()
    return scheduler


class BackupScheduler(threading.Thread):
    """Best-effort startup and periodic backups, isolated from service work."""

    def __init__(self, graph, state_root: Path,
                 interval: float = BACKUP_INTERVAL_SECONDS) -> None:
        super().__init__(daemon=True)
        self.graph = graph
        self.state_root = state_root
        self.interval = interval
        self._stopped = threading.Event()

    def run(self) -> None:
        while not self._stopped.is_set():
            try:
                create_backup(self.graph, self.state_root)
            except Exception:
                traceback.print_exc()
            self._stopped.wait(self.interval)

    def stop(self) -> None:
        self._stopped.set()
