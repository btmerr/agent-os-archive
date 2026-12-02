"""Authenticated webhook adoption scoped to an explicitly mapped GitHub project."""

from agentos.github_app import GitHubAppError, _repository
from .database import StorageError, require_project
from .journal import append
from .launch_reservations import epoch
from .process_registry import snapshot


def binding(graph, repository):
    with graph.database.transaction(graph.scope) as conn:
        require_project(conn, graph.scope, graph.project, write=True)
        row = conn.execute('SELECT b.* FROM github_bindings b JOIN projects p '
            'ON p.workspace_id=b.workspace_id AND p.id=b.project_id '
            "WHERE b.workspace_id=%s AND b.project_id=%s AND b.active AND p.provider='github' "
            'AND p.provider_repository_id=b.repository_id::text '
            'AND (b.full_name=%s OR b.repository_id::text=%s)',
            (graph.scope.workspace, graph.project, str(repository), str(repository))).fetchone()
        if row is None or row['epoch'] != epoch(conn, graph.scope, graph.project):
            raise GitHubAppError('github_app_repository_not_linked')
        return row['installation_id'], row['repository_id'], row['epoch'], row['version']


def _change(tx, delivery, event, payload, normalized, repository_id):
    old = tx.conn.execute('SELECT * FROM github_bindings WHERE workspace_id=%s AND project_id=%s',
                          (tx.scope.workspace, tx.project)).fetchone()
    installation = normalized['installation_id']
    if event == 'installation' and normalized['action'] in ('deleted', 'suspend'):
        return (old['full_name'], False) if old and old['installation_id'] == installation else None
    if event not in ('installation', 'installation_repositories'):
        return None
    added, removed = payload.get('repositories_added'), payload.get('repositories_removed')
    if event == 'installation':
        added, removed = payload.get('repositories', []), []
    if not isinstance(added, list) or not isinstance(removed, list):
        raise GitHubAppError('github_webhook_payload_invalid')
    changes = [(identity, name, active) for group, active in ((added, True), (removed, False))
               for identity, name in map(_repository, group) if identity == repository_id]
    if len(changes) > 1:
        raise GitHubAppError('github_webhook_payload_invalid')
    if not changes:
        return None
    _, name, active = changes[0]
    if not active and (old is None or old['installation_id'] != installation):
        return None
    return name, active


def accept(graph, *, delivery, event, raw, payload, normalized, received_at):
    from psycopg.types.json import Jsonb
    if graph.blobs is None:
        raise StorageError('storage.github_blob_store_required')
    with graph.transaction() as tx:
        # Serialize duplicate delivery checks and binding changes with graph
        # mutations. A replay never reactivates a fenced or suspended binding.
        tx._heads()
        prior = tx.conn.execute('SELECT event_id FROM github_deliveries WHERE workspace_id=%s AND project_id=%s AND delivery_id=%s '
            'UNION ALL SELECT graph_event_id AS event_id FROM github_webhook_deliveries '
            'WHERE workspace_id=%s AND project_id=%s AND delivery_id=%s',
            (tx.scope.workspace, tx.project, delivery) * 2).fetchone()
        if prior:
            return dict(accepted=True, ignored=False, duplicate=True, event_id=prior['event_id'])
        project = tx.conn.execute('SELECT provider,provider_repository_id FROM projects WHERE workspace_id=%s AND id=%s',
                                  (tx.scope.workspace, tx.project)).fetchone()
        if project['provider'] != 'github' or not project['provider_repository_id'].isdigit():
            raise GitHubAppError('github_webhook_project_not_mapped')
        repository_id = int(project['provider_repository_id'])
        if normalized['repository_id'] not in (None, repository_id):
            raise GitHubAppError('github_webhook_repository_scope_mismatch')
        change = _change(tx, delivery, event, payload, normalized, repository_id)
        audit = tx.put_node('Event', dict(kind='github.webhook', delivery_id=delivery, event=event,
            action=normalized['action'], installation_id=normalized['installation_id'],
            repository_id=normalized['repository_id'], repository=normalized['repository_full_name'],
            received_at=received_at), {'creator': 'github-webhook'})
        reference = graph.blobs.put(raw)
        body = dict(project_id=str(tx.project), delivery_id=delivery, event_id=audit.id, payload_ref=reference)
        position = append(tx.conn, tx.scope, tx.project, stream=f'github-delivery:{tx.project}:{delivery}',
            version=0, kind='github.delivery_received', payload=body)
        tx.conn.execute('INSERT INTO github_deliveries VALUES(%s,%s,%s,%s,%s,%s)',
            (tx.scope.workspace, tx.project, delivery, audit.id, Jsonb(reference), position))
        if change is not None:
            _record_binding(tx, delivery, repository_id, normalized['installation_id'], *change)
        return dict(accepted=True, ignored=False, duplicate=False, event_id=audit.id)


def _record_binding(tx, delivery, repository_id, installation_id, name, active):
    old = tx.conn.execute('SELECT version FROM github_bindings WHERE workspace_id=%s AND project_id=%s',
                          (tx.scope.workspace, tx.project)).fetchone()
    body = dict(project_id=str(tx.project), repository_id=repository_id, installation_id=installation_id,
        full_name=name, active=active, delivery_id=delivery, epoch=epoch(tx.conn, tx.scope, tx.project),
        version=old['version'] + 1 if old else 0)
    position = append(tx.conn, tx.scope, tx.project, stream=f'github-binding:{tx.project}', version=body['version'],
                      kind='github.binding_changed', payload=body)
    tx.conn.execute('INSERT INTO github_bindings VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) '
        'ON CONFLICT(workspace_id,project_id) DO UPDATE SET repository_id=EXCLUDED.repository_id,'
        'installation_id=EXCLUDED.installation_id,full_name=EXCLUDED.full_name,active=EXCLUDED.active,'
        'delivery_id=EXCLUDED.delivery_id,epoch=EXCLUDED.epoch,version=EXCLUDED.version,source_position=EXCLUDED.source_position',
        (tx.scope.workspace, tx.project, repository_id, installation_id, name, active, delivery,
         body['epoch'], body['version'], position))


def verify(conn, workspace, blobs):
    from psycopg.rows import dict_row
    from .journal import envelopes
    reports = {}
    for kind, table, field in (('delivery_received', 'github_deliveries', 'delivery_id'),
                                ('binding_changed', 'github_bindings', 'project_id')):
        expected = {}
        for fact in envelopes(conn, workspace, 'github.' + kind):
            body = fact['payload']
            key = (fact['project'], body[field])
            prior = expected.get(key)
            version = body.get('version', 0)
            stream = (f"github-delivery:{fact['project']}:{body[field]}" if field == 'delivery_id'
                      else f"github-binding:{fact['project']}")
            if (body['project_id'] != fact['project'] or fact['stream'] != stream or fact['version'] != version
                    or version != (prior.get('version', 0) + 1 if prior else 0)):
                raise StorageError('storage.github_runtime_history_invalid')
            if field == 'delivery_id':
                blobs.read(body['payload_ref'])
            expected[key] = {**body, 'source_position': fact['position']}
        with conn.cursor(row_factory=dict_row) as cursor:
            actual = {(str(row['project_id']), str(row[field])): snapshot(row) | {'source_position': row['source_position']}
                      for row in cursor.execute(f'SELECT * FROM agentos.{table} WHERE workspace_id=%s', (workspace,))}
        differences = sorted(key for key in expected.keys() | actual.keys() if expected.get(key) != actual.get(key))
        reports[table] = dict(equal=not differences, rows=len(actual), difference_count=len(differences), differences=differences[:100])
    return dict(equal=all(row['equal'] for row in reports.values()), **reports)
