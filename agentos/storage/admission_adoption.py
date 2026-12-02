"""Adopt occupancy only from a current native Run; never issue a dispatch token."""

import json
from uuid import uuid5

from agentos.mission_contract import mission_contract
from .database import StorageError
from .launch_reservations import epoch, record as record_launch
from .capacity_history import record as record_capacity


def observe(conn, scope, project, mission_id, mission):
    row = conn.execute("SELECT p.host_id,p.epoch,p.status,n.payload,n.provenance "
        "FROM process_registry p JOIN graph_nodes n ON n.workspace_id=p.workspace_id AND n.id=p.run_node_id "
        "LEFT JOIN process_registry_fences f ON f.workspace_id=p.workspace_id AND f.project_id=p.project_id "
        "WHERE p.workspace_id=%s AND p.project_id=%s AND p.run_node_id=%s "
        "AND p.epoch=COALESCE(f.epoch,0) AND p.status IN ('running','stopped','finished') AND n.type='Run' "
        "AND EXISTS(SELECT 1 FROM graph_edges e WHERE e.workspace_id=p.workspace_id AND e.project_id=p.project_id "
        "AND e.src=%s AND e.dst=p.run_node_id AND e.type='executed_as' AND e.kind='asserted')",
        (scope.workspace, project, mission['run_id'], mission_id)).fetchone()
    if (row is None or mission['version'] < 1
            or json.loads(bytes(row['provenance'])).get('mission') != mission_id
            or mission['state'] == 'RUNNING' and row['status'] != 'running'):
        return None
    payload = conn.execute("SELECT payload FROM graph_nodes WHERE workspace_id=%s AND project_id=%s AND id=%s",
                           (scope.workspace, project, mission_id)).fetchone()
    contract = mission_contract(json.loads(bytes(payload['payload'])))
    return {'run_id': mission['run_id'], 'host_id': str(row['host_id']),
            'engine_id': contract.engine or 'codex', 'writable_paths': list(contract.writable_paths)}


def apply(conn, scope, project, decision):
    from psycopg.types.json import Jsonb
    mission = decision['mission_id']
    bound = decision['native_run']
    prior = conn.execute("SELECT * FROM capacity_claims WHERE workspace_id=%s AND mission_id=%s AND status<>'released'",
                         (scope.workspace, mission)).fetchone()
    if prior:
        if (str(prior['host_id']) != bound['host_id'] or prior['engine_id'] != bound['engine_id']
                or prior['writable_paths'] != bound['writable_paths'] or prior['project_id'] != project):
            raise StorageError('storage.admission_native_claim_mismatch')
        return prior['reservation_id']
    reservation = conn.execute('SELECT * FROM launch_reservations WHERE workspace_id=%s AND run_id=%s',
                               (scope.workspace, bound['run_id'])).fetchone()
    current_epoch = epoch(conn, scope, project)
    if reservation is None:
        identity = str(uuid5(scope.workspace, 'admission-adoption:' + bound['run_id']))
        reservation = conn.execute("INSERT INTO launch_reservations VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,"
            "'resolved',0,clock_timestamp(),clock_timestamp(),(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *",
            (scope.workspace, project, bound['host_id'], identity, mission, decision['workflow_version'] - 1,
             str(scope.principal), bound['run_id'], current_epoch, scope.workspace)).fetchone()
        record_launch(conn, scope, project, reservation, 'launch.resolved')
    if (reservation['mission_id'] != mission or reservation['project_id'] != project
            or str(reservation['host_id']) != bound['host_id'] or reservation['epoch'] != current_epoch):
        raise StorageError('storage.admission_native_reservation_mismatch')
    claim = conn.execute("INSERT INTO capacity_claims VALUES(%s,%s,%s,%s,%s,%s,%s,%s,1,1,NULL,NULL,%s,"
        "'reconciliation_required',0,clock_timestamp(),(SELECT position FROM journal_heads WHERE workspace_id=%s)) RETURNING *",
        (scope.workspace, project, reservation['reservation_id'], mission, bound['host_id'], scope.principal,
         bound['engine_id'], Jsonb(bound['writable_paths']), current_epoch, scope.workspace)).fetchone()
    record_capacity(conn, scope, project, claim)
    return reservation['reservation_id']
