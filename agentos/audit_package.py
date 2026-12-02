"""Portable signed audit packages and offline verification (roadmap E04, first slice).

``package`` writes one mission's evidence pack (canonical JSON plus the
Markdown rendering) beside a manifest of every file's SHA-256, and signs the
manifest with the installation's Ed25519 audit key through OpenSSH
(``ssh-keygen -Y sign``), so no new Python dependency is needed. ``share``
makes a separate redacted copy for people outside the trust boundary: the
original package is never changed, and the copy's manifest names the
original manifest's digest and how many values were redacted. ``verify``
checks a package on any machine under a public key the verifier supplies,
and reports four things separately: integrity (signature and every file
digest), completeness (no listed file omitted, no unlisted file added, every
required record present), attribution (the signer and the recorded
approver), and freshness (age against a supplied limit).
"""

from __future__ import annotations

import hashlib
import heapq
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import time

SCHEMA = "agentos.audit-package.v1"
NAMESPACE = "agentos-audit"
IDENTITY = "agentos-audit"
MANIFEST = "manifest.json"
SIGNATURE = "manifest.json.sig"
KEY_DIR = "audit"
#: Sections an evidence pack must carry for the package to be complete.
REQUIRED_RECORDS = ("mission", "approval", "runs")
INCIDENT_SCHEMA = "agentos.incident-record.v1"
INCIDENT_ITEM_CAP = 10000


def _incident_moment(value):
    from datetime import datetime, timezone
    moment = value if isinstance(value, datetime) else datetime.fromisoformat(value)
    return moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment.astimezone(timezone.utc)


def _incident_window(start, end):
    try:
        start, end = _incident_moment(start), _incident_moment(end)
        if start >= end:
            raise ValueError
    except (ValueError, TypeError, OverflowError):
        raise ValueError("incident.invalid_window") from None
    return start, end


def assemble_incident(rows, *, start, end, missions=()):
    """Pure, bounded selection of normalized source rows, chained in time order.

    Naive ISO timestamps mean UTC. Mission filters exclude unassociated events.
    The export chain binds source metadata and bodies; it is not a claim that
    the selected subset is a contiguous database journal.
    """
    start, end = _incident_window(start, end)
    missions = sorted(set(missions))
    eligible = (row for row in rows if start <= _incident_moment(row["recorded_at"]) < end
                and (not missions or row.get("mission_id") in missions))
    selected = heapq.nsmallest(INCIDENT_ITEM_CAP + 1, eligible,
                              key=lambda row: (_incident_moment(row["recorded_at"]), _canonical(row)))
    entries, previous = [], ""
    for row in selected[:INCIDENT_ITEM_CAP]:
        body = json.loads(_canonical(row))
        digest = _digest(previous.encode("ascii") + _canonical(body))
        entries.append({"previous_hash": previous, "body": body, "hash": digest})
        previous = digest
    return {"schema": INCIDENT_SCHEMA, "from": start.isoformat(), "to": end.isoformat(),
            "missions": missions, "item_cap": INCIDENT_ITEM_CAP, "truncated": len(selected) > INCIDENT_ITEM_CAP,
            "entries": entries, "count": len(entries), "head": previous}


def read_incident(root, *, start, end, missions=(), connect=None):
    """Read four sources on the root's administration DSN in one cold snapshot.

    Effects use their source journal's recorded_at; Receipt nodes use created_at.
    Each query retains cap+1 matching rows so truncation remains observable.
    The connector seam keeps offline tests independent of the PostgreSQL driver.
    """
    from .storage.runtime import private_text, read_config
    start, end = _incident_window(start, end)
    config = read_config(Path(root) / "postgres.json")
    dsn = private_text(config["backup_dsn_file"]).strip()
    if connect is None:
        import psycopg
        connect = psycopg.connect
    node_mission = ("COALESCE(convert_from(n.payload,'UTF8')::jsonb->>'mission_id', "
                    "convert_from(n.payload,'UTF8')::jsonb->>'mission', "
                    "convert_from(n.provenance,'UTF8')::jsonb->>'mission', "
                    "(SELECT min(e.dst) FROM agentos.graph_edges e WHERE e.workspace_id=n.workspace_id "
                    "AND e.src=n.id AND e.type='receipt_of' AND e.kind='asserted'))")
    sources = {
        "journal": (
            "SELECT j.recorded_at, COALESCE(convert_from(j.body,'UTF8')::jsonb->'payload'->>'mission_id', "
            "convert_from(j.body,'UTF8')::jsonb->'payload'->>'mission', "
            "CASE WHEN j.stream LIKE 'mission:%%' THEN substring(j.stream from 9) END, "
            f"CASE WHEN n.type='Mission' THEN n.id ELSE {node_mission} END) AS mission_id, "
            "to_jsonb(j) || jsonb_build_object('body',convert_from(j.body,'UTF8')::jsonb) AS record "
            "FROM agentos.journal j LEFT JOIN agentos.graph_nodes n ON n.workspace_id=j.workspace_id "
            "AND n.id=convert_from(j.body,'UTF8')::jsonb->'payload'->>'node_id' WHERE j.workspace_id=%s"),
        "receipt": (
            f"SELECT n.created_at::timestamptz AS recorded_at, {node_mission} AS mission_id, "
            "to_jsonb(n) || jsonb_build_object('payload',convert_from(n.payload,'UTF8')::jsonb, "
            "'provenance',convert_from(n.provenance,'UTF8')::jsonb) AS record "
            "FROM agentos.graph_nodes n WHERE n.workspace_id=%s AND n.type='Receipt'"),
        "effect": (
            "SELECT j.recorded_at, e.mission_id, to_jsonb(e) AS record FROM agentos.effects e "
            "JOIN agentos.journal j ON j.workspace_id=e.workspace_id AND j.position=e.source_position "
            "WHERE e.workspace_id=%s"),
        "authentication": (
            "SELECT recorded_at, COALESCE(convert_from(body,'UTF8')::jsonb->>'mission_id', "
            "convert_from(body,'UTF8')::jsonb->>'mission') AS mission_id, "
            "to_jsonb(s) || jsonb_build_object('body',convert_from(body,'UTF8')::jsonb) AS record "
            "FROM agentos.installation_security_journal s WHERE "
            "convert_from(body,'UTF8')::jsonb->>'operation' LIKE 'auth.%%'")}
    rows = []
    with connect(dsn, autocommit=True) as conn:
        with conn.transaction():
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for source, query in sources.items():
                parameters = (() if source == "authentication" else (config["workspace"],))
                parameters += (start, end, list(missions), list(missions), INCIDENT_ITEM_CAP + 1)
                result = conn.execute(
                    f"WITH records AS ({query}) SELECT recorded_at,mission_id,record FROM records "
                    "WHERE recorded_at >= %s AND recorded_at < %s "
                    "AND (cardinality(%s::text[])=0 OR mission_id=ANY(%s::text[])) "
                    "ORDER BY recorded_at,record::text LIMIT %s", parameters)
                rows.extend({"source": source, "recorded_at": recorded_at.isoformat(),
                             "mission_id": mission_id, "record": record}
                            for recorded_at, mission_id, record in result.fetchall())
    return rows


def incident(rows, out_dir, *, start, end, missions=(), state_dir, created_at=None):
    record = assemble_incident(rows, start=start, end=end, missions=missions)
    return _write_package(out_dir, {"incident-record.json": _canonical(record)},
                          {"incident": True, "signer": os.environ.get("USER") or "owner",
                           "created_at": time.time() if created_at is None else created_at,
                           "required_records": ["incident"], "present_records": ["incident"],
                           "redacted": False}, signing_key(state_dir))


def check_incident(record):
    """Recompute every export link, including its final count and head."""
    try:
        if record["schema"] != INCIDENT_SCHEMA:
            raise ValueError
        _incident_window(record["from"], record["to"])
        entries, previous = record["entries"], ""
        if len(entries) > record["item_cap"] or record["item_cap"] != INCIDENT_ITEM_CAP:
            raise ValueError
        for entry in entries:
            computed = _digest(previous.encode("ascii") + _canonical(entry["body"]))
            if entry["previous_hash"] != previous or entry["hash"] != computed:
                raise ValueError
            previous = computed
        if record["head"] != previous or record["count"] != len(entries):
            raise ValueError
    except (KeyError, ValueError, TypeError, AttributeError):
        return {"ok": False, "errors": ["incident.invalid_record"]}
    return {"ok": True, "entries": len(entries)}


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value) -> bytes:
    return (json.dumps(value, indent=2, sort_keys=True, default=str) + "\n").encode()


def signing_key(state_dir) -> Path:
    """The installation's audit key (created once, owner-only)."""
    directory = Path(state_dir) / KEY_DIR
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    key = directory / "signing-key"
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", IDENTITY, "-f", str(key)],
                       check=True, capture_output=True, timeout=30)
    os.chmod(key, 0o600)
    return key


def public_key(state_dir) -> str:
    return Path(f"{signing_key(state_dir)}.pub").read_text().strip()


def _sign(key: Path, manifest: Path) -> None:
    subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", NAMESPACE, str(manifest)],
                   check=True, capture_output=True, timeout=30)


def _write_package(out_dir, files: dict, extra: dict, key: Path) -> dict:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=False)  # never overwrite an existing package
    for name, data in files.items():
        (out / name).write_bytes(data)
    manifest = {"schema": SCHEMA, **extra, "files": [
        {"path": name, "sha256": _digest(data), "bytes": len(data)} for name, data in sorted(files.items())]}
    (out / MANIFEST).write_bytes(_canonical(manifest))
    _sign(key, out / MANIFEST)
    return manifest


def package(pack: dict, markdown: str, out_dir, *, state_dir, signer="owner", created_at=None) -> dict:
    files = {"evidence.json": _canonical(pack), "evidence.md": markdown.encode()}
    present = [name for name in REQUIRED_RECORDS if pack.get(name)]
    answer = (pack.get("approval") or {}).get("answer") or {}
    extra = {"mission_id": (pack.get("mission") or {}).get("id"), "signer": signer,
             "created_at": time.time() if created_at is None else created_at,
             "required_records": list(REQUIRED_RECORDS), "present_records": present,
             "approver": (answer.get("payload") or {}).get("approver") or answer.get("creator"),
             "redacted": False}
    return _write_package(out_dir, files, extra, signing_key(state_dir))


def _secret_patterns():
    from .security_findings import SECRET_RULES
    return [pattern for _, pattern, _ in SECRET_RULES]


def redact(value, counter):
    """Every string with a credential shape or a labeled secret, redacted in place."""
    from .runner.remote import redact_secret_material
    if isinstance(value, dict):
        return {key: redact(item, counter) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item, counter) for item in value]
    if not isinstance(value, str):
        return value
    cleaned = redact_secret_material(value)
    for pattern in _secret_patterns():
        cleaned = pattern.sub("<redacted>", cleaned)
    if cleaned != value:
        counter[0] += 1
    return cleaned


def share(original_dir, out_dir, *, state_dir, trusted_key=None, created_at=None) -> dict:
    """A separate redacted sharing copy of a verified original package."""
    original = Path(original_dir)
    report = verify(original, trusted_key or public_key(state_dir))
    if not report["integrity"]["ok"]:
        raise ValueError("audit.original_integrity_failed")
    counter = [0]
    pack = redact(json.loads((original / "evidence.json").read_text()), counter)
    markdown = redact((original / "evidence.md").read_text(), counter)
    source = json.loads((original / MANIFEST).read_text())
    files = {"evidence.json": _canonical(pack), "evidence.md": markdown.encode()}
    extra = redact({key: source.get(key) for key in ("mission_id", "signer", "required_records",
                                                   "present_records", "approver")}, counter)
    extra.update({"created_at": time.time() if created_at is None else created_at, "redacted": True,
                  "redacted_values": counter[0],
                  "original_manifest_sha256": _digest((original / MANIFEST).read_bytes())})
    return _write_package(out_dir, files, extra, signing_key(state_dir))


def _signature_ok(directory: Path, trusted_key: str) -> tuple[bool, str]:
    if not (directory / SIGNATURE).exists():
        return False, "manifest signature missing"
    with tempfile.TemporaryDirectory() as scratch:
        signers = Path(scratch) / "allowed_signers"
        signers.write_text(f'{IDENTITY} namespaces="{NAMESPACE}" {trusted_key.strip()}\n')
        with open(directory / MANIFEST, "rb") as manifest:
            result = subprocess.run(["ssh-keygen", "-Y", "verify", "-f", str(signers), "-I", IDENTITY,
                                     "-n", NAMESPACE, "-s", str(directory / SIGNATURE)],
                                    stdin=manifest, capture_output=True, text=True, timeout=30)
    return result.returncode == 0, ("signed by the trusted key" if result.returncode == 0 else
                                    "signature does not match the trusted key")


def verify(directory, trusted_key: str, *, max_age_days=None, now=None) -> dict:
    """Integrity, completeness, attribution and freshness, each reported on its own."""
    directory, now = Path(directory), time.time() if now is None else now
    try:
        manifest = json.loads((directory / MANIFEST).read_text())
    except (OSError, ValueError):
        missing = {"ok": False, "detail": "manifest missing or unreadable"}
        return {"schema": SCHEMA, "integrity": missing, "completeness": missing,
                "attribution": missing, "freshness": missing, "ok": False}
    signed, detail = _signature_ok(directory, trusted_key)
    listed = {row["path"]: row for row in manifest.get("files", [])}
    modified, omitted = [], []
    for name, row in sorted(listed.items()):
        path = directory / name
        if not path.exists():
            omitted.append(name)
        elif _digest(path.read_bytes()) != row["sha256"]:
            modified.append(name)
    on_disk = {p.name for p in directory.iterdir() if p.is_file()} - {MANIFEST, SIGNATURE}
    added = sorted(on_disk - set(listed))
    missing_records = [name for name in manifest.get("required_records", [])
                       if name not in manifest.get("present_records", [])]
    integrity = {"ok": signed and not modified, "signature": detail, "modified": modified}
    completeness = {"ok": not omitted and not added and not missing_records,
                    "omitted": omitted, "unlisted": added, "missing_records": missing_records}
    control_package = "controls" in manifest and "control-evidence.json" in listed and manifest.get("mission_id") is None
    incident_package = manifest.get("incident") is True and "incident-record.json" in listed
    attribution = {"ok": signed and (bool(manifest.get("approver")) or control_package or incident_package),
                   "signer": manifest.get("signer") if signed else None,
                   "approver": manifest.get("approver")}
    age = now - float(manifest.get("created_at") or 0)
    freshness = ({"ok": None, "detail": "no age limit supplied", "age_days": round(age / 86400, 2)}
                 if max_age_days is None else
                 {"ok": age <= max_age_days * 86400, "age_days": round(age / 86400, 2),
                  "limit_days": max_age_days})
    report = {"schema": SCHEMA, "mission_id": manifest.get("mission_id"), "redacted": manifest.get("redacted"),
            "integrity": integrity, "completeness": completeness, "attribution": attribution,
            "freshness": freshness,
            "ok": all(part["ok"] is not False for part in (integrity, completeness, attribution, freshness))}
    if "control-evidence.json" in listed or (directory / "control-evidence.json").exists():
        from .control_evidence import verify_scope
        try:
            report["scope"] = verify_scope(json.loads((directory / "control-evidence.json").read_text()))
        except (OSError, ValueError):
            report["scope"] = {"ok": False, "errors": ["control-evidence.json missing or unreadable"]}
        report["ok"] = report["ok"] and report["scope"]["ok"]
    if "incident-record.json" in listed or (directory / "incident-record.json").exists():
        try:
            report["incident"] = check_incident(json.loads((directory / "incident-record.json").read_text()))
        except (OSError, ValueError):
            report["incident"] = {"ok": False, "errors": ["incident.invalid_record"]}
        report["ok"] = report["ok"] and report["incident"]["ok"]
    return report


def add_cli(sub):
    audit = sub.add_parser("audit", help="signed audit packages and control evidence")
    actions = audit.add_subparsers(dest="audit_action", required=True)
    made = actions.add_parser("package", help="sign one mission's evidence into a new directory")
    made.add_argument("mission_id")
    made.add_argument("--out", type=Path, required=True)
    recorded = actions.add_parser("incident", help="sign a bounded incident record from a read-only snapshot")
    recorded.add_argument("--from", dest="start", required=True, help="inclusive ISO timestamp (UTC if naive)")
    recorded.add_argument("--to", dest="end", required=True, help="exclusive ISO timestamp (UTC if naive)")
    recorded.add_argument("--mission", dest="missions", action="append", default=[])
    recorded.add_argument("--out", type=Path, required=True)
    recorded.add_argument("--root", type=Path, help="installation state root (default: AGENTOS_STATE_ROOT)")
    shared = actions.add_parser("share", help="a separate redacted copy of a package")
    shared.add_argument("package", type=Path)
    shared.add_argument("--out", type=Path, required=True)
    checked = actions.add_parser("verify", help="verify a package offline under a trusted key")
    checked.add_argument("package", type=Path)
    checked.add_argument("--trust", type=Path, required=True, help="the signer's public key file")
    checked.add_argument("--max-age-days", type=float)
    checked.add_argument("--checkpoint", type=Path, help="independently retained checkpoint for an export")
    retained = actions.add_parser("checkpoint", help="sign an append-only inventory of retained packages")
    retained.add_argument("root", type=Path)
    exported = actions.add_parser("export", help="copy checkpointed packages and their signed checkpoint chain")
    exported.add_argument("root", type=Path)
    exported.add_argument("--out", type=Path, required=True)
    exported.add_argument("--redacted", action="store_true", help="export separate redacted sharing copies")
    actions.add_parser("trust", help="print this installation's audit public key")
    controls = actions.add_parser("controls", help="trace customer controls to evidence for a period")
    controls.add_argument("--controls", type=Path, required=True, help="JSON list of {id, title, rule}")
    controls.add_argument("--from", dest="start", required=True, help="ISO date, inclusive")
    controls.add_argument("--to", dest="end", required=True, help="ISO date, exclusive")
    controls.add_argument("--repo", type=Path, default=Path.cwd(), help="repository root (default: current directory)")
    controls.add_argument("--out", type=Path, help="also write a signed package here")
    searched = actions.add_parser("search", help="find control citations in a package or result JSON offline")
    searched.add_argument("path", type=Path)
    searched.add_argument("term")


def cli(args, *, graph_opener=None, out=None):
    import sys
    from . import paths
    out = out or sys.stdout
    if args.audit_action == "search":
        from .control_evidence import search
        source = args.path / "control-evidence.json" if args.path.is_dir() else args.path
        try:
            matches = search(json.loads(source.read_text()), args.term)
        except (OSError, ValueError, KeyError, TypeError):
            print(json.dumps({"error": "audit.control_evidence_unreadable", "path": str(source)}), file=out)
            return 1
        print(json.dumps({"term": args.term, "controls": matches}, indent=2), file=out)
        return 0 if matches else 1
    state_dir = paths.state_root()
    if args.audit_action == "incident":
        try:
            start, end = _incident_window(args.start, args.end)
            root = args.root if args.root is not None else state_dir
            rows = read_incident(root, start=start, end=end, missions=args.missions)
            manifest = incident(rows, args.out, start=start, end=end, missions=args.missions, state_dir=root)
        except (OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
            print(json.dumps({"error": str(exc)}), file=out)
            return 1
        print(json.dumps({"package": str(args.out), "files": len(manifest["files"])}), file=out)
        return 0
    if args.audit_action == "trust":
        print(public_key(state_dir), file=out)
        return 0
    if args.audit_action == "verify":
        if getattr(args, "checkpoint", None):
            from . import audit_checkpoint
            report = audit_checkpoint.verify(args.package, args.trust.read_text(), args.checkpoint,
                                             max_age_days=args.max_age_days)
        else:
            report = verify(args.package, args.trust.read_text(), max_age_days=args.max_age_days)
        print(json.dumps(report, indent=2), file=out)
        return 0 if report["ok"] else 1
    if args.audit_action in {"checkpoint", "export"}:
        from . import audit_checkpoint
        try:
            if args.audit_action == "checkpoint":
                result = {"checkpoint": str(audit_checkpoint.checkpoint(args.root, state_dir=state_dir))}
            else:
                result = audit_checkpoint.export(args.root, args.out, state_dir=state_dir, redacted=args.redacted)
        except (OSError, ValueError, KeyError, TypeError) as exc:
            print(json.dumps({"error": str(exc)}), file=out)
            return 1
        print(json.dumps(result, indent=2), file=out)
        return 0
    if args.audit_action == "controls":
        from datetime import datetime, timezone
        from .control_evidence import evaluate, export, load_controls, packs_for_period

        def moment(text):
            value = datetime.fromisoformat(text)
            return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        start, end = moment(args.start), moment(args.end)
        if start >= end:
            raise ValueError("controls.invalid_period: --from must precede --to")
        repository_root = str(args.repo.expanduser().resolve())
        packs, truncated = packs_for_period(graph_opener(), start, end, repository_root=repository_root)
        result = evaluate(load_controls(args.controls), packs, start=start, end=end, state_dir=state_dir,
                          repository_root=repository_root, truncated=truncated)
        if args.out:
            export(result, args.out, state_dir=state_dir)
        print(json.dumps(result, indent=2), file=out)
        return 0 if not result["not_met"] else 1
    if args.audit_action == "share":
        manifest = share(args.package, args.out, state_dir=state_dir)
    else:
        from .evidence import evidence_pack, render_markdown
        pack = evidence_pack(graph_opener(), args.mission_id)
        manifest = package(pack, render_markdown(pack), args.out, state_dir=state_dir,
                           signer=os.environ.get("USER") or "owner")
    print(json.dumps({"package": str(args.out), "files": len(manifest["files"]),
                      "redacted": manifest["redacted"]}, indent=2), file=out)
    return 0
