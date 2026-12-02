"""A restore drill that measures recovery objectives (roadmap E24).

``agentos recover drill`` restores a sealed checkpoint into a new state root
with the ordinary restore path and reports, each on its own line:

- recovery point: the checkpoint's age against the chosen limit;
- recovery time: how long the restore took against the chosen limit;
- independent copy: the checkpoint is on a different device from the source;
- credentials fenced: withheld credential entries are absent from the restore;
- fencing: the restored root stays inactive, so a core started on it refuses
  to boot until ``agentos recover activate`` (old writers are fenced by the
  same activation, which requires the sole-writer declaration);
- uncertain effects: effects that were claimed or ambiguous at the
  checkpoint, which reconciliation must settle and nothing replays;
- audit evidence: the restored audit checkpoint chain and its tip's retained
  packages verify with the source's public key, and the chain is a prefix of
  the source chain holding every source checkpoint created by the export.

The report is written beside the restored root, never inside it, because the
restore seals the root's exact files and a new file would fail activation.
A host snapshot is not this drill: it proves nothing about the checkpoint.
Every attempt appends to the source root's hash-chained drill history, even
if restore raises. Existing per-drill reports are never replaced.
"""

from __future__ import annotations

from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import time

SCHEMA = "agentos.recovery-drill.v1"


def _exported(manifest: dict) -> datetime:
    text = str(manifest["exported_at"])
    stamp = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _device(path):
    return path.stat().st_dev


def _append_history(source_state_root, report):
    history = source_state_root / "backups" / "recovery-drills.jsonl"
    history.parent.mkdir(parents=True, exist_ok=True)
    with history.open("a+b") as stream:
        # Serialize the read-head/append pair across concurrent drills.
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        previous = None
        for line in stream:
            previous = hashlib.sha256(line).hexdigest()
        entry = {**report, "previous_sha256": previous}
        stream.write((json.dumps(entry, sort_keys=True, default=str) + "\n").encode("utf-8"))
        stream.flush()
        os.fsync(stream.fileno())


def drill(checkpoint, into, *, source_state_root, rpo_hours: float, rto_minutes: float,
          restore_fn, now: datetime | None = None, clock=time.monotonic,
          device_lookup=_device) -> dict:
    checkpoint, into, source_state_root = Path(checkpoint), Path(into), Path(source_state_root)
    now = now or datetime.now(timezone.utc)
    beside = into.parent / f"{into.name}-drill.json"
    report = {"schema": SCHEMA, "checkpoint": str(checkpoint), "restored_root": str(into),
              "source_state_root": str(source_state_root), "attempted_at": now.isoformat(),
              "report": str(beside), "ok": False}
    try:
        if beside.exists() or beside.is_symlink():
            raise FileExistsError(f"recovery drill report already exists: {beside}")
        report.update(_measure(checkpoint, into, source_state_root, rpo_hours=rpo_hours,
                               rto_minutes=rto_minutes, restore_fn=restore_fn, now=now,
                               clock=clock, device_lookup=device_lookup))
        with beside.open("x", encoding="utf-8") as output:
            output.write(json.dumps(report, indent=2, default=str) + "\n")
        return report
    except Exception as exc:
        report.update(ok=False, error={"type": type(exc).__name__})
        raise
    finally:
        _append_history(source_state_root, report)


def _measure(checkpoint, into, source_state_root, *, rpo_hours, rto_minutes,
             restore_fn, now, clock, device_lookup):
    from .core_supervisor import boot_decision
    from .storage.recovery_checkpoint import EXCLUDED_CREDENTIALS
    from .storage.recovery_restore import RECEIPT
    manifest = json.loads((checkpoint / "manifest.json").read_text())
    checkpoint_device, source_device = device_lookup(checkpoint), device_lookup(source_state_root)
    exported = _exported(manifest)
    age_hours = (now - exported).total_seconds() / 3600
    started = clock()
    restored = restore_fn(checkpoint, into)
    minutes = (clock() - started) / 60
    receipt = json.loads((into / RECEIPT).read_text())
    decision = boot_decision(into)
    fenced = decision.startswith("refuse:") and restored.get("active") is False
    credentials = sorted(name for name in EXCLUDED_CREDENTIALS
                         if (into / name).exists() or (into / name).is_symlink())
    uncertain = dict((receipt.get("verification") or {}).get("uncertain_effects") or {})
    report = {
        "journal_head": manifest.get("journal_head"),
        "independent_copy": {"ok": checkpoint_device != source_device,
                             "checkpoint_device": checkpoint_device, "source_device": source_device},
        "credentials_fenced": {"ok": not credentials, "present": credentials},
        "recovery_point": {"ok": age_hours <= rpo_hours, "age_hours": round(age_hours, 2),
                           "limit_hours": rpo_hours},
        "recovery_time": {"ok": minutes <= rto_minutes, "minutes": round(minutes, 2),
                          "limit_minutes": rto_minutes},
        "fenced": {"ok": fenced, "boot_decision": decision},
        "uncertain_effects": {"ok": fenced, "counts": uncertain,
                              "action": ("reconcile each before activation; nothing replays them"
                                         if uncertain else "none")},
        "audit_evidence": _audit_evidence(source_state_root, into, exported),
        "credentials_to_reseed": restored.get("credentials_to_reseed"),
        "activation_command": restored.get("activation_command"),
    }
    report["ok"] = all(report[key]["ok"] for key in (
        "recovery_point", "recovery_time", "independent_copy", "credentials_fenced",
        "fenced", "uncertain_effects", "audit_evidence"))
    return report


def _audit_evidence(source_state_root, into, exported):
    """Prove the restored audit chain and retained packages match the source.

    The source's public key is read, never created. Every source checkpoint
    created at or before the export must be in the restored chain, which may
    hold nothing the source chain does not. Each record of the restored tip
    must verify under ``audit/packages`` against its checkpointed digest.
    """
    from . import audit_checkpoint as audit
    errors = (OSError, ValueError, KeyError, TypeError, AttributeError)
    source, restored = source_state_root / "audit", into / "audit"
    result = {"ok": False, "checkpoints": 0, "packages": 0, "source_checkpoints": 0,
              "required_checkpoints": 0, "missing_checkpoints": [], "diverged_checkpoints": [],
              "failed_packages": [], "errors": []}
    if not any((source / "checkpoints").glob("*.json")) and not any((restored / "checkpoints").glob("*.json")):
        result["ok"] = True
        return result
    try:
        key = (source / "signing-key.pub").read_text().strip()
        source_chain = audit._chain(source / "checkpoints", key)
        required = [path.name for path, document, _ in source_chain
                    if float(document["created_at"]) <= exported.timestamp()]
    except errors as exc:
        result["errors"].append(f"source: {exc}")
        return result
    result.update(source_checkpoints=len(source_chain), required_checkpoints=len(required),
                  missing_checkpoints=[name for name in required
                                       if not (restored / "checkpoints" / name).is_file()])
    try:
        chain = audit._chain(restored / "checkpoints", key)
    except errors as exc:
        result["errors"].append(f"restored: {exc}")
        return result
    result["checkpoints"] = len(chain)
    expected = [digest for _, _, digest in source_chain]
    result["diverged_checkpoints"] = [path.name for index, (path, _, digest) in enumerate(chain)
                                      if index >= len(expected) or expected[index] != digest]
    if len(chain) < len(required):
        result["missing_checkpoints"] = sorted(set(result["missing_checkpoints"])
                                               | set(required[len(chain):]))
    records = audit._inventory(chain[-1][1]) if chain else {}
    for name, digest in sorted(records.items()):
        try:
            report = audit._record_report(restored / "packages" / audit._safe_path(name),
                                          digest, key, None)
            if report is None:
                reason = "missing"
            elif not report["integrity"]["ok"] or not report["completeness"]["ok"]:
                reason = {"integrity": report["integrity"], "completeness": report["completeness"]}
            else:
                result["packages"] += 1
                continue
        except errors as exc:
            reason = str(exc)
        result["failed_packages"].append({"package": name, "reason": reason})
    result["ok"] = not (result["missing_checkpoints"] or result["diverged_checkpoints"]
                        or result["failed_packages"] or result["errors"])
    return result
