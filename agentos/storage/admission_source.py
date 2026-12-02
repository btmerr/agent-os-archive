"""Validate retained admission ledgers against their recorded graph bindings."""

import json

from agentos.admission import AdmissionController, admission_fingerprint, canonical_admission_payload
from .database import StorageError


TABLES = {
    "reservation": "mission_launch_reservations", "claim": "mission_launch_claims",
    "assessment": "admission_evidence_state", "claim_evidence": "admission_claim_evidence",
}
COLUMNS = {
    "reservation": "reservation_id mission_id workflow_version owner created_at resolved_at run_id".split(),
    "claim": "claim_id mission_id run_id owner engine_id execution_host repository_identity writable_paths created_at resolved_at released_at".split(),
    "assessment": "mission_id ready_since last_assessment_fingerprint".split(),
    "claim_evidence": "claim_id fingerprint evidence_id".split(),
}
KEYS = {"reservation": "reservation_id", "claim": "claim_id", "assessment": "mission_id", "claim_evidence": "claim_id"}


def validate_row(kind, row):
    if kind not in COLUMNS or set(row) != set(COLUMNS[kind]):
        raise StorageError("storage.admission_row_schema_mismatch")
    nullable = {"run_id", "resolved_at", "released_at", "last_assessment_fingerprint"}
    for key, value in row.items():
        if key == "workflow_version":
            valid = type(value) is int and 0 <= value < 2**63
        else:
            valid = isinstance(value, str) or key in nullable and value is None
        if not valid:
            raise StorageError("storage.admission_row_invalid")
    if not row[KEYS[kind]]:
        raise StorageError("storage.admission_identity_missing")
    if kind == "claim":
        try:
            paths = json.loads(row["writable_paths"])
        except ValueError as exc:
            raise StorageError("storage.admission_paths_invalid") from exc
        if not isinstance(paths, list) or any(not isinstance(path, str) for path in paths):
            raise StorageError("storage.admission_paths_invalid")


def current(kind, row, binding):
    validate_row(kind, row)
    return {"kind": kind, "source_id": row[KEYS[kind]], **binding,
            "recorded_run_id": row.get("run_id"), "workflow_version": row.get("workflow_version"),
            "status": "reconciliation_required"}


def source_rows(source):
    """Retain gaps before evidence recording; reject contradictions and lost bindings."""
    ledgers = {}
    for kind, table in TABLES.items():
        if {r["name"] for r in source.execute(f"PRAGMA table_info({table})")} != set(COLUMNS[kind]):
            raise StorageError("storage.admission_source_schema_mismatch")
        ledgers[kind] = {}
        for item in source.execute(f"SELECT * FROM {table} ORDER BY {KEYS[kind]}"):
            row = dict(item)
            validate_row(kind, row)
            ledgers[kind][row[KEYS[kind]]] = row
    assessments, facts = {}, {}
    for node in source.execute("SELECT id,payload,provenance FROM nodes WHERE type='Evidence' ORDER BY rowid"):
        payload, provenance = json.loads(node["payload"]), json.loads(node["provenance"])
        if payload.get("kind") not in {"admission.assessment", "admission.slot_claim"} or provenance.get("creator") != "agentos":
            continue
        mission = payload.get("mission_id")
        if provenance.get("mission") != mission or payload.get("fingerprint") != admission_fingerprint(payload):
            raise StorageError("storage.admission_evidence_fingerprint_mismatch")
        facts[node["id"]] = payload
        if payload["kind"] == "admission.assessment":
            assessments[mission] = (node["id"], payload)
        else:
            linked = ledgers["claim_evidence"].get(payload.get("claim_id"))
            if linked is None or linked["evidence_id"] != node["id"]:
                raise StorageError("storage.admission_claim_evidence_missing")
    if not assessments.keys() <= ledgers["assessment"].keys():
        raise StorageError("storage.admission_assessment_state_missing")
    result = []
    for kind, rows in ledgers.items():
        for row in rows.values():
            claim = ledgers["claim"].get(row.get("claim_id"))
            if kind == "claim_evidence" and claim is None:
                raise StorageError("storage.admission_orphan_claim_evidence")
            mission = AdmissionController._claim_mission_id(claim["mission_id"]) if claim else row["mission_id"]
            evidence = None
            if kind in {"claim", "claim_evidence"}:
                link = ledgers["claim_evidence"].get(row["claim_id"])
                if link is not None:
                    evidence = link["evidence_id"]
                    fact = facts.get(evidence, {})
                    placement = {"engine": claim["engine_id"], "host": claim["execution_host"], "slot_identity": claim["claim_id"]}
                    if (fact.get("kind") != "admission.slot_claim" or fact.get("claim_id") != claim["claim_id"]
                            or fact.get("mission_id") != mission or fact.get("fingerprint") != link["fingerprint"]
                            or fact.get("chosen_placement") != placement or fact.get("requested_engine") != claim["engine_id"]
                            or fact.get("repository_identity") != claim["repository_identity"]):
                        raise StorageError("storage.admission_claim_binding_mismatch")
            if kind == "assessment":
                try:
                    ready = canonical_admission_payload(ready_since=json.loads(row["ready_since"]))["ready_since"]
                except ValueError as exc:
                    raise StorageError("storage.admission_ready_since_invalid") from exc
                latest = assessments.get(mission)
                if latest is not None:
                    evidence, fact = latest
                    if fact["fingerprint"] != row["last_assessment_fingerprint"] or fact["ready_since"] != ready:
                        raise StorageError("storage.admission_assessment_binding_mismatch")
                elif row["last_assessment_fingerprint"] is not None:
                    raise StorageError("storage.admission_assessment_evidence_missing")
            run_id = row.get("run_id")
            run = source.execute("SELECT type,provenance FROM nodes WHERE id=?", (run_id,)).fetchone() if run_id else None
            if run is not None and (run["type"] != "Run" or json.loads(run["provenance"]).get("mission") != mission):
                raise StorageError("storage.admission_run_binding_mismatch")
            result.append((kind, row, {"mission_id": mission, "evidence_id": evidence,
                                      "run_evidence_present": None if run_id is None else run is not None}))
    return result
