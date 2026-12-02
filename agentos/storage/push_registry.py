"""Principal-private APNs tokens; registration and revocation evidence are atomic."""

from contextlib import contextmanager
from datetime import datetime, timezone
from uuid import uuid4

from agentos import push
from .database import StorageError, require_project
from .graph import GraphStore
from .launch_reservations import epoch
from . import push_history as history


def current(row):
    return push.CurrentDevice(**{key: row[key] for key in push.CurrentDevice.__dataclass_fields__ if key != 'platform'}, platform='ios')


class PushRegistry:
    def __init__(self, graph):
        self.graph = graph
        # token fingerprint -> (project id, epoch) of a device borrowed from the
        # principal's registration in another project (see current_devices).
        self._borrowed = {}
        with graph.database.transaction(graph.scope) as conn:
            require_project(conn, graph.scope, graph.project)
            self.epoch = epoch(conn, graph.scope, graph.project)

    @contextmanager
    def access(self, *, write=False):
        with self.graph.database.transaction(self.graph.scope) as conn:
            require_project(conn, self.graph.scope, self.graph.project, write=write)
            if epoch(conn, self.graph.scope, self.graph.project) != self.epoch:
                raise StorageError('storage.push_worker_fenced')
            yield GraphStore(conn, self.graph.scope, self.graph.project, project_only=True)

    def register(self, body):
        registration = push.validate_registration(body)
        with self.access(write=True) as tx:
            scope = (tx.scope.workspace, tx.project, tx.scope.principal)
            old = tx.conn.execute('SELECT * FROM push_registrations WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
                'AND device_id=%s AND bundle_id=%s AND environment=%s', scope + registration.identity).fetchone()
            if old and not old['removed'] and old['epoch'] == self.epoch and old['token_fingerprint'] == registration.token_fingerprint:
                return push._response(old['graph_event_id'], registration, created=False)
            duplicate = tx.conn.execute('SELECT id FROM push_registrations WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
                'AND token_fingerprint=%s AND NOT removed', scope + (registration.token_fingerprint,)).fetchone()
            if duplicate and (old is None or duplicate['id'] != old['id']):
                raise push.PushRegistrationError('token is registered to another device identity')
            now = datetime.now(timezone.utc).isoformat()
            node = tx.put_node('Event', dict(kind=push.EVENT_KIND, token_fingerprint=registration.token_fingerprint,
                platform='ios', registered_at=now), {'creator': str(tx.scope.principal)})
            if old:
                tx.put_edge(node.id, old['graph_event_id'], 'supersedes')
            row = tx.conn.execute('INSERT INTO push_registrations(workspace_id,project_id,principal_id,id,device_id,bundle_id,environment,'
                'token,token_fingerprint,graph_event_id,registered_at,epoch,version,removed,source_position) '
                'VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,false,(SELECT position FROM journal_heads WHERE workspace_id=%s)) '
                'ON CONFLICT(workspace_id,project_id,principal_id,device_id,bundle_id,environment) DO UPDATE SET '
                'token=EXCLUDED.token,token_fingerprint=EXCLUDED.token_fingerprint,graph_event_id=EXCLUDED.graph_event_id,'
                'registered_at=EXCLUDED.registered_at,epoch=EXCLUDED.epoch,version=EXCLUDED.version,removed=false RETURNING *',
                scope + (old['id'] if old else uuid4(),) + registration.identity +
                (registration.token, registration.token_fingerprint, node.id, now, self.epoch,
                 old['version'] + 1 if old else 0, tx.scope.workspace)).fetchone()
            history.record(tx, row, 'device')
            return push._response(node.id, registration, created=True, supersedes=old['graph_event_id'] if old else None)

    def current_devices(self):
        from .query_pages import complete_rows
        with self.access() as tx:
            rows = list(complete_rows(tx.conn, 'SELECT * FROM push_registrations WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
                'AND epoch=%s AND NOT removed ORDER BY registered_at,id',
                (tx.scope.workspace, tx.project, tx.scope.principal, self.epoch)))
            self._borrowed = {}
            if rows:
                return [current(row) for row in rows]
            return [current(row) for row in self._borrow(tx)]

    def _borrow(self, tx):
        """An owner's devices registered in another project of the workspace.

        A project without its own registration would push to nobody: on
        2026-11-03 the owner's iPhone, registered in agent-os-v1 only, missed
        every card of a new trial project. Only the project's owner borrows,
        only their own current registrations, newest per device; a project
        with any registration of its own never borrows.
        """
        from .query_pages import complete_rows
        owner = tx.conn.execute('SELECT 1 FROM memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
            "AND role='owner'", (tx.scope.workspace, tx.project, tx.scope.principal)).fetchone()
        if owner is None:
            return []
        rows = complete_rows(tx.conn, 'SELECT DISTINCT ON (device_id,bundle_id,environment) * FROM push_registrations '
            'WHERE workspace_id=%s AND principal_id=%s AND project_id<>%s AND NOT removed '
            'ORDER BY device_id,bundle_id,environment,registered_at DESC,id',
            (tx.scope.workspace, tx.scope.principal, tx.project))
        borrowed = []
        for row in rows:
            source = epoch(tx.conn, tx.scope, row['project_id'])
            if row['epoch'] == source:
                self._borrowed[row['token_fingerprint']] = (row['project_id'], source)
                borrowed.append(row)
        return borrowed

    def matching(self, tx, device):
        project, current_epoch = self._borrowed.get(device.token_fingerprint, (tx.project, self.epoch))
        return tx.conn.execute('SELECT * FROM push_registrations WHERE workspace_id=%s AND project_id=%s AND principal_id=%s '
            'AND token_fingerprint=%s AND graph_event_id=%s AND epoch=%s AND NOT removed',
            (tx.scope.workspace, project, tx.scope.principal, device.token_fingerprint, device.graph_event_id, current_epoch)).fetchone()

    def require_current(self, device):
        with self.access() as tx:
            row = self.matching(tx, device)
            if row is None or current(row) != device:
                raise StorageError('storage.push_registration_changed')

    def prune(self, device):
        if device.token_fingerprint in self._borrowed:
            # A borrowed device belongs to its own project; that project's
            # sends prune it, never a project that only borrowed it.
            return False
        with self.access(write=True) as tx:
            row = self.matching(tx, device)
            if row is None:
                return False
            event = tx.put_node('Event', dict(kind='push.device_unregistered', token_fingerprint=device.token_fingerprint,
                platform='ios', reason='apns_unregistered', unregistered_at=datetime.now(timezone.utc).isoformat()), {'creator': 'agentos'})
            tx.put_edge(event.id, row['graph_event_id'], 'derived_from')
            updated = tx.conn.execute('UPDATE push_registrations SET removed=true,token=NULL,version=version+1 '
                'WHERE workspace_id=%s AND id=%s RETURNING *', (tx.scope.workspace, row['id'])).fetchone()
            history.record(tx, updated, 'device')
            return True

    def record_send_summary(self, summary):
        from .push_summary import record
        with self.access(write=True) as tx:
            record(tx, summary)

    def health(self):
        from .push_summary import health
        with self.access() as tx:
            return health(tx, self.epoch)
