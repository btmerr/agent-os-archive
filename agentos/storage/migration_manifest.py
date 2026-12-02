"""Explicit reusable catalog and source bindings for a closed-data migration."""

import hashlib
import json
from pathlib import Path
from uuid import UUID

from .database import Scope, StorageError, require_project
from .identity import IdentityAdmin
from .runtime import private_text

MAPPINGS = frozenset(('node_projects', 'edge_projects', 'mission_projects', 'conversation_projects',
    'queue_projects', 'job_projects', 'deferral_projects', 'delivery_projects', 'repository_projects',
    'process_projects', 'admission_projects'))
SCHEMA = 'agentos.migration-manifest.v1'
CATALOG_FIELDS = {
    'people': ({'id', 'name'}, set()),
    'principals': ({'id', 'person', 'provider', 'subject'}, set()),
    'projects': ({'id', 'name'}, {'provider', 'provider_repository_id'}),
    'hosts': ({'id', 'name'}, set()),
    'memberships': ({'project', 'principal', 'role'}, set()),
    'checkouts': ({'host', 'root', 'project'}, set()),
}


def fingerprint(path):
    with Path(path).open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def pairs(values, *, tuple_key=False, integer_key=False, pull_key=False):
    if not isinstance(values, list):
        raise ValueError('mapping must contain explicit pairs')
    result = {}
    for pair in values:
        if not isinstance(pair, list) or len(pair) != 2:
            raise ValueError('invalid mapping pair')
        key, value = pair
        if pull_key:
            if (not isinstance(key, list) or len(key) != 2 or not isinstance(key[0], str)
                    or not key[0] or type(key[1]) is not int or key[1] < 1):
                raise ValueError('invalid pull request mapping key')
            key = tuple(key)
        elif tuple_key:
            if not isinstance(key, list) or len(key) != 2 or any(not isinstance(part, str) or not part for part in key):
                raise ValueError('invalid compound mapping key')
            key = tuple(key)
        elif integer_key:
            if type(key) is not int or key < 1:
                raise ValueError('invalid numeric mapping key')
        elif not isinstance(key, str) or not key:
            raise ValueError('invalid mapping key')
        if key in result:
            raise ValueError('duplicate mapping key')
        result[key] = UUID(value)
    return result


def read(path, sources):
    """Reject stale source bindings before any catalog or migration writes."""
    try:
        document = json.loads(private_text(path, max_bytes=64 * 1024 * 1024))
        required = {'schema', 'sources', 'catalog', 'runtime', 'mappings', 'credentials', 'replay', 'artifacts'}
        if (not required <= set(document) <= required | {'github_pulls', 'policy_staging'}
                or document['schema'] != SCHEMA or set(document['mappings']) != MAPPINGS):
            raise ValueError('invalid manifest schema')
        selected = {name: fingerprint(value) for name, value in sources.items() if value is not None}
        if document['sources'] != selected:
            raise StorageError('storage.migration_source_binding_mismatch')
        options = {name: pairs(rows, tuple_key=name == 'deferral_projects',
                              integer_key=name in ('edge_projects', 'repository_projects'))
                   for name, rows in document['mappings'].items()}
        document['parsed'] = dict(mappings=options, credentials=pairs(document['credentials']),
            replay=pairs(document['replay']), artifacts={name: pairs(rows) for name, rows in document['artifacts'].items()})
        for name in ('github_pulls', 'policy_staging'):
            if name in document:
                document['parsed'][name] = pairs(document[name], pull_key=name == 'github_pulls')
        credential, replay = document['parsed']['credentials'], document['parsed']['replay']
        if any(credential[key] != replay[key] for key in credential.keys() & replay.keys()):
            raise ValueError('conflicting principal mappings')
        return document
    except (ValueError, TypeError, KeyError, AttributeError):
        raise StorageError('storage.migration_manifest_invalid') from None


def catalog(conn, document):
    """Create exactly the declared identities, memberships and checkout bindings.

    No existing catalog is updated. Reusing this manifest against an occupied
    workspace refuses. Historical credential bindings do not activate tokens.
    """
    from psycopg.rows import dict_row
    try:
        selected, runtime = document['catalog'], document['runtime']
        if set(selected) != {'workspace', 'people', 'principals', 'projects', 'hosts', 'memberships', 'checkouts'}:
            raise ValueError('invalid catalog fields')
        if set(selected['workspace']) != {'id', 'name'}:
            raise ValueError('invalid workspace fields')
        for name, (required, optional) in CATALOG_FIELDS.items():
            rows = selected[name]
            if not isinstance(rows, list) or len(rows) > 100000:
                raise ValueError('invalid catalog collection')
            for row in rows:
                if not isinstance(row, dict) or not required <= set(row) <= required | optional:
                    raise ValueError('invalid catalog row fields')
            keys = ('project', 'principal') if name == 'memberships' else ('host', 'root') if name == 'checkouts' else ('id',)
            if len({tuple(row[key] for key in keys) for row in rows}) != len(rows):
                raise ValueError('duplicate catalog key')
        if set(runtime) not in ({'principal', 'project', 'host'}, {'principal', 'project', 'host', 'browser_login'}):
            raise ValueError('invalid runtime fields')
        workspace = UUID(selected['workspace']['id'])
        scope = Scope(workspace, UUID(runtime['principal']))
        project, host = UUID(runtime['project']), UUID(runtime['host'])
        with conn.transaction():
            if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
                raise StorageError('storage.migration_admin_required')
            if conn.execute('SELECT 1 FROM agentos.workspaces WHERE id=%s', (workspace,)).fetchone():
                raise StorageError('storage.migration_catalog_occupied')
            admin = IdentityAdmin(conn)
            admin.workspace(selected['workspace']['name'], identity=workspace)
            for row in selected['people']:
                admin.person(workspace, row['name'], identity=UUID(row['id']))
            for row in selected['principals']:
                admin.principal(workspace, UUID(row['person']), provider=row['provider'], subject=row['subject'], identity=UUID(row['id']))
            for row in selected['projects']:
                admin.project(workspace, row['name'], provider=row.get('provider'),
                    provider_repository_id=row.get('provider_repository_id'), identity=UUID(row['id']))
            for row in selected['hosts']:
                admin.host(workspace, row['name'], identity=UUID(row['id']))
            for row in selected['memberships']:
                admin.membership(workspace, UUID(row['project']), UUID(row['principal']), row['role'])
            for row in selected['checkouts']:
                if not Path(row['root']).is_absolute():
                    raise ValueError('absolute checkout root required')
                admin.bind_checkout(workspace, UUID(row['host']), row['root'], UUID(row['project']))
            mapped = {project}
            for values in document['parsed']['mappings'].values():
                mapped.update(values.values())
            for values in document['parsed']['artifacts'].values():
                mapped.update(values.values())
            for name in ('github_pulls', 'policy_staging'):
                mapped.update(document['parsed'].get(name, {}).values())
            conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                         (str(workspace), str(scope.principal)))
            with conn.cursor(row_factory=dict_row) as cursor:
                for target in mapped:
                    require_project(cursor, scope, target, write=True)
            if conn.execute('SELECT 1 FROM agentos.hosts WHERE workspace_id=%s AND id=%s', (workspace, host)).fetchone() is None:
                raise ValueError('runtime host is not declared')
            from .credential_history import bound_principal
            for legacy, identity in (document['parsed']['credentials'] | document['parsed']['replay']).items():
                bound_principal(conn, workspace, legacy, identity)
        return scope, project, host
    except (ValueError, TypeError, KeyError, AttributeError):
        raise StorageError('storage.migration_catalog_invalid') from None
