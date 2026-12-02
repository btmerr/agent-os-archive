"""An explicit fast-lane approval and exact publication can replace a review."""

from pathlib import Path

from agentos.access_broker import AccessBroker, AccessGrant, CREATE_GITHUB_DRAFT
from agentos.ids import content_digest
from agentos.mission import check_approval, MissionError, mission_digest
from agentos.mission_contract import mission_contract
from agentos.graph import GraphError
from .delivery_settlement import binding, related


def authorized(tx, run, head):
    mission, current, pr = binding(tx, run.id)
    contract = mission_contract(mission.payload)
    if current.digest != run.digest or pr.payload['head_commit'] != head:
        return False
    for receipt in related(tx, run.id, 'receipt_of', 'in'):
        p = receipt.payload
        if (receipt.type != 'Receipt' or receipt.provenance.get('creator') != 'agentos-access-broker'
                or p.get('effect') != 'pull_request' or p.get('access_status') != 'success'
                or not isinstance(p.get('result'), dict)):
            continue
        try:
            grant = AccessGrant.from_payload(p['grant'])
            approval = tx.require(grant.approving_answer_id)
            decisions = related(tx, approval.id, 'answers')
            if (approval.type != 'Answer' or approval.payload.get('choice') != 'approve'
                    or approval.payload.get('workflow_mode') != 'fast' or len(decisions) != 1
                    or decisions[0].type != 'Decision'
                    or decisions[0].payload.get('mission_digest') != mission_digest(mission.payload)
                    or [node.id for node in related(tx, decisions[0].id, 'decides')] != [mission.id]):
                continue
            check_approval(dict(mission.payload), approved_digest=approval.payload.get('digest'),
                           approved_base_commit=approval.payload.get('base_commit'))
            if (grant.operation != CREATE_GITHUB_DRAFT or grant.run_id != run.id or grant.mission_id != mission.id
                    or grant.use_limit != 1 or grant.principal != 'agentos' or p.get('grant_id') != grant.id
                    or grant.workspace != str(Path(contract.repository.root).resolve())
                    or grant.repository != contract.repository.slug or grant.repository != pr.payload['repository']
                    or grant.reviewed_candidate_digest != content_digest({'head_commit': head})
                    or p.get('binding_digest') != content_digest(AccessBroker._binding(grant))
                    or grant.target.get('head_commit') != head
                    or grant.target.get('head_branch') != pr.payload['head_branch']
                    or p['result'].get('head_commit') != head or p['result'].get('number') != pr.payload['number']
                    or p['result'].get('url') != pr.payload['url']):
                continue
            from .query_documents import literal_clause
            revoked = tx.conn.execute("SELECT 1 FROM graph_nodes WHERE workspace_id=%s AND project_id=%s "
                "AND type='Receipt' " + literal_clause(tx.conn, tx.scope, tx.project, 'Receipt', 'effect', 'access_grant_revocation')
                + "AND convert_from(payload,'UTF8')::jsonb->>'effect'='access_grant_revocation' "
                "AND convert_from(payload,'UTF8')::jsonb->>'approving_answer_id'=%s LIMIT 1",
                (tx.scope.workspace, tx.project, approval.id)).fetchone()
            return revoked is None
        except (KeyError, TypeError, ValueError, MissionError, GraphError):
            continue
    return False
