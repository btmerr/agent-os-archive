"""Preserve admission ready times and deduplicate exact assessment evidence."""

import json

from agentos.admission import canonical_admission_payload, admission_fingerprint
from .database import StorageError, require_project
from .graph import GraphStore
from .journal import append, envelopes


class AdmissionAssessmentStore:
    def __init__(self, graph):
        self.graph = graph

    def preview(self, mission_id, ready_candidate, fields):
        """Read a prospective assessment without creating evidence or authority."""
        if fields.get("kind") != "admission.assessment" or fields.get("mission_id") != mission_id:
            raise StorageError("storage.assessment_mission_mismatch")
        scope, project = self.graph.scope, self.graph.project
        from .read_batch import found, lookup
        # An open-Decision batch prefetched this row for every card's Mission.
        if found(row := lookup(self.graph, "assessment", mission_id)):
            return self._previewed(row, fields, ready_candidate)
        with self.graph.database.read_snapshot(scope) as conn:
            require_project(conn, scope, project)
            row = conn.execute("SELECT a.ready_since,EXISTS(SELECT 1 FROM admission_holds h "
                               "WHERE h.workspace_id=m.workspace_id AND h.project_id=m.project_id "
                               "AND h.mission_id=m.id AND h.kind='assessment') AS held "
                               "FROM missions m LEFT JOIN admission_assessments a ON a.workspace_id=m.workspace_id "
                               "AND a.project_id=m.project_id AND a.mission_id=m.id "
                               "WHERE m.workspace_id=%s AND m.project_id=%s AND m.id=%s",
                               (scope.workspace, project, mission_id)).fetchone()
            if row is None:
                raise StorageError("storage.mission_unavailable")
            return self._previewed(row, fields, ready_candidate)

    @staticmethod
    def _previewed(row, fields, ready_candidate):
        if row["held"]:
            raise StorageError("storage.assessment_reconciliation_required")
        return canonical_admission_payload(**dict(fields), ready_since=row["ready_since"] if row["ready_since"] is not None else ready_candidate)

    def record(self, mission_id, ready_candidate, fields):
        from psycopg.types.json import Jsonb

        if fields.get("kind") != "admission.assessment" or fields.get("mission_id") != mission_id:
            raise StorageError("storage.assessment_mission_mismatch")
        scope, project = self.graph.scope, self.graph.project
        with self.graph.database.transaction(scope) as conn:
            require_project(conn, scope, project, write=True)
            if conn.execute("SELECT 1 FROM missions WHERE workspace_id=%s AND project_id=%s AND id=%s",
                            (scope.workspace, project, mission_id)).fetchone() is None:
                raise StorageError("storage.mission_unavailable")
            if conn.execute("SELECT 1 FROM admission_holds WHERE workspace_id=%s AND project_id=%s AND mission_id=%s "
                            "AND kind='assessment' LIMIT 1", (scope.workspace, project, mission_id)).fetchone():
                raise StorageError("storage.assessment_reconciliation_required")
            prior = conn.execute("SELECT * FROM admission_assessments WHERE workspace_id=%s AND project_id=%s AND mission_id=%s",
                                 (scope.workspace, project, mission_id)).fetchone()
            canonical = canonical_admission_payload(**dict(fields), ready_since=prior["ready_since"] if prior else ready_candidate)
            fingerprint = admission_fingerprint(canonical)
            if prior and prior["fingerprint"] == fingerprint:
                return canonical
            graph = GraphStore(conn, scope, project, project_only=True)
            evidence = graph.put_node("Evidence", {**canonical, "fingerprint": fingerprint},
                                      {"creator": "agentos", "mission": mission_id, "principal": str(scope.principal)})
            version = prior["version"] + 1 if prior else 0
            body = {"project_id": str(project), "mission_id": mission_id, "ready_since": canonical["ready_since"],
                    "fingerprint": fingerprint, "evidence_id": evidence.id, "version": version}
            position = append(conn, scope, project, stream=f"admission-assessment:{mission_id}", version=version,
                              kind="admission.assessed", payload=body)
            conn.execute("INSERT INTO admission_assessments VALUES(%s,%s,%s,%s,%s,%s,%s,%s) "
                         "ON CONFLICT(workspace_id,mission_id) DO UPDATE SET fingerprint=EXCLUDED.fingerprint,"
                         "evidence_id=EXCLUDED.evidence_id,version=EXCLUDED.version,source_position=EXCLUDED.source_position",
                         (scope.workspace, project, mission_id, Jsonb(canonical["ready_since"]), fingerprint, evidence.id, version, position))
            return canonical


def comparison(conn, workspace):
    from psycopg.rows import dict_row

    expected = {}
    for event in envelopes(conn, workspace, "admission.assessed"):
        body = event["payload"]
        mission = body["mission_id"]
        prior = expected.get(mission)
        if (body["version"] != (prior["version"] + 1 if prior else 0) or body["version"] != event["version"]
                or body["project_id"] != event["project"] or event["stream"] != f"admission-assessment:{mission}"
                or prior and body["ready_since"] != prior["ready_since"]):
            raise StorageError("storage.assessment_history_invalid")
        record = conn.execute("SELECT payload,provenance FROM agentos.graph_nodes WHERE workspace_id=%s AND project_id=%s "
                              "AND id=%s AND type='Evidence'", (workspace, event["project"], body["evidence_id"])).fetchone()
        if record is None:
            raise StorageError("storage.assessment_evidence_missing")
        payload, provenance = [json.loads(bytes(value)) for value in record]
        if (payload.get("kind") != "admission.assessment" or payload.get("mission_id") != mission
                or payload.get("ready_since") != body["ready_since"] or payload.get("fingerprint") != body["fingerprint"]
                or admission_fingerprint(payload) != body["fingerprint"] or provenance.get("mission") != mission
                or provenance.get("creator") != "agentos"):
            raise StorageError("storage.assessment_evidence_mismatch")
        expected[mission] = {**body, "source_position": event["position"]}
    with conn.cursor(row_factory=dict_row) as cursor:
        actual = {row["mission_id"]: dict(row) for row in cursor.execute(
            "SELECT project_id::text,mission_id,ready_since,fingerprint,evidence_id,version,source_position "
            "FROM agentos.admission_assessments WHERE workspace_id=%s", (workspace,))}
    differences = sorted(key for key in actual.keys() | expected.keys() if actual.get(key) != expected.get(key))
    return {"equal": not differences, "rows": len(actual), "mismatched_rows": differences}
