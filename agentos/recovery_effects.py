"""Inspect restored uncertainty; only read-only, exact-head merge proof settles it.

The observer is a callable taking a PullRequestRecord and returning a
PullRequestObservation. It has no replay or mutation callback. Workflow
effects have no generic observable completion contract and remain uncertain.
"""

from pathlib import Path

from agentos.runner.deliver import GitHubDraftRemote, PullRequestOutcome, PullRequestRecord
from agentos.storage import cooccurrence_recovery, delivery_attempts, delivery_settlement
from agentos.storage.database import Database, Scope, StorageError, require_project
from agentos.storage.graph import GraphStore
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.query_pages import complete_rows
from agentos.storage.runtime import private_text, read_config


def _uncertain(graph):
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        merges = []
        for row in complete_rows(conn, "SELECT mission_id FROM delivery_attempt_heads "
                "WHERE workspace_id=%s AND project_id=%s AND phase='issued' ORDER BY mission_id",
                (graph.scope.workspace, graph.project)):
            fact = delivery_attempts.latest(tx, row['mission_id'])
            if fact is None or fact['payload']['phase'] != 'issued':
                raise StorageError('recovery_effects.attempt_history_mismatch')
            merges.append(fact)
        # Reuse the canonical resolution predicate, but do not inherit the
        # diagnostics helper's 100-item display cap.
        known = {str(row['id']) for row in cooccurrence_recovery.unresolved(conn, graph.scope, graph.project)}
        effects = []
        for row in complete_rows(conn, "SELECT * FROM effects WHERE workspace_id=%s AND project_id=%s "
                "AND (state='ambiguous' OR state='claimed' AND lease_until<=clock_timestamp()) "
                "ORDER BY source_position,ordinal", (graph.scope.workspace, graph.project)):
            if str(row['id']) in known or cooccurrence_recovery.resolved(tx, row) is None:
                effects.append({'id': str(row['id']), 'kind': row['effect'], 'mission': row['mission_id'],
                    'reason': 'workflow_ambiguous' if row['state'] == 'ambiguous' else 'workflow_lease_expired'})
        return merges, effects


def _record(graph, fact):
    body = fact['payload']
    with graph.database.read_snapshot(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project)
        tx = GraphStore(conn, graph.scope, graph.project, project_only=True)
        mission, _, pr = delivery_settlement.binding(tx, body['run_id'])
        if (mission.id != body['mission_id'] or pr.id != body['pr_id'] or pr.digest != body['pr_digest']
                or pr.payload['head_commit'] != body['reviewed_head']):
            raise StorageError('recovery_effects.binding_mismatch')
        repository = mission.payload['repository']
        return PullRequestRecord(number=pr.payload['number'], url=pr.payload['url'],
            repository=pr.payload['repository'], base_branch=repository.get('base_branch', 'main'),
            head_branch=pr.payload['head_branch'], head_commit=body['reviewed_head'], is_draft=True)


def _settle(graph, fact, observer):
    if observer is None:
        return 'observer_unavailable'
    try:
        record = _record(graph, fact)
    except Exception:
        return 'binding_invalid'
    try:
        observed = observer(record)
        state = str(observed.state or 'UNKNOWN').upper()
        if (observed.repository != record.repository or observed.number != record.number
                or observed.reviewed_head != record.head_commit or observed.base_branch != record.base_branch):
            return 'observation_binding_mismatch'
        if observed.head_commit != record.head_commit:
            return 'observation_head_mismatch'
        if state != 'MERGED':
            return {'OPEN': 'observation_open', 'CLOSED': 'observation_closed'}.get(state, 'observation_unknown')
        if observed.outcome != PullRequestOutcome.MERGED:
            return 'observation_unknown'
    except Exception:
        return 'observation_failed'
    try:
        body = fact['payload']
        # A provider read runs outside the writer transaction. Recheck the
        # exact attempt under the same commit lock as the Receipt publication.
        with graph.transaction() as tx:
            if delivery_attempts.latest(tx, body['mission_id']) != fact:
                return 'attempt_changed'
            delivery_settlement.record_completion(graph, body['run_id'], record,
                {'effect': 'merge', 'run': body['run_id'], 'repository': record.repository,
                 'number': record.number, 'url': record.url, 'head_commit': record.head_commit,
                 'sha': observed.merge_commit, 'read_only': True,
                 'provenance': 'github_read_only_observation'},
                event=('delivery.merge_observed', {'repository': record.repository,
                    'url': record.url, 'sha': observed.merge_commit, 'read_only': True}))
    except Exception:
        return 'settlement_failed'
    return None


def inspect(graph, *, settle=False, observer=None):
    """Return every unresolved item; never execute an uncertain effect."""
    merges, effects = _uncertain(graph)
    settled, uncertain = [], []
    for fact in merges:
        body = fact['payload']
        item = {'id': body['attempt_id'], 'kind': 'merge', 'mission': body['mission_id']}
        reason = _settle(graph, fact, observer) if settle else 'merge_issued'
        if reason is None:
            settled.append(item)
        else:
            uncertain.append({**item, 'reason': reason})
    return {'ok': True, 'uncertain': uncertain + effects, 'settled': settled}


def recover(state_root, *, settle=False, observer=None):
    """Open only this root's explicit native configuration, without workers.

    Environment-selected runtime configuration must never redirect recovery
    to a different root. Missing credentials/read failures leave items listed.
    """
    root = Path(state_root)
    selected = root / 'postgres.json'
    if not (selected.exists() or selected.is_symlink()):
        raise StorageError('recovery_effects.root_unconfigured')
    config = read_config(selected)
    database = Database(private_text(config['dsn_file']).strip())
    try:
        graph = ProjectGraph(database, Scope(config['workspace'], config['principal']), config['project'])
        if settle and observer is None:
            observer = GitHubDraftRemote(root).observe_pull_request_completion
        return inspect(graph, settle=settle, observer=observer)
    finally:
        database.close()
