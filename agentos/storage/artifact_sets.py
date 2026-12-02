"""Atomic adoption of separately indexed legacy prompt collections."""

import hashlib
import json
import sqlite3

from .artifact_source import snapshot, read_file, decode
from .database import StorageError, require_project
from .journal import append, envelopes

SCHEMA = 'agentos.legacy-artifact-set-row.v1'
ROW_KIND = 'artifact_set.baseline'
SET_KIND = 'artifact_sets.imported'


def _stream(source, digest):
    return 'legacy_artifact_set:' + hashlib.sha256(source.encode()).hexdigest() + ':' + digest


def import_sets(conn, sources, scope, *, anchor_project, blobs):
    from psycopg.rows import dict_row
    sources = {name: {'root': value['root'], 'projects': dict(value['projects'])} for name, value in sources.items()}
    if not 1 <= len(sources) <= 1000 or any(not isinstance(name, str) or not 1 <= len(name) <= 1000 for name in sources):
        raise ValueError('storage.artifact_source_names_invalid')
    with conn.transaction():
        if not conn.execute("SELECT pg_has_role(current_user,nspowner,'MEMBER') FROM pg_namespace WHERE nspname='agentos'").fetchone()[0]:
            raise StorageError('storage.artifact_import_admin_required')
        conn.execute('SET LOCAL search_path TO agentos,pg_catalog')
        conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true)",
                     (str(scope.workspace), str(scope.principal)))
        with conn.cursor(row_factory=dict_row) as cursor:
            require_project(cursor, scope, anchor_project, write=True)
            if cursor.execute('SELECT 1 FROM journal WHERE workspace_id=%s AND kind=ANY(%s) LIMIT 1',
                    (scope.workspace, [ROW_KIND, SET_KIND, 'artifact.baseline', 'artifacts.imported'])).fetchone():
                raise StorageError('storage.artifact_import_target_not_empty')
            indexes = []
            for name, source in sorted(sources.items()):
                mappings = source['projects']
                for project in set(mappings.values()):
                    require_project(cursor, scope, project, write=True)
                with snapshot(source['root']) as (index, rows):
                    if set(mappings) != {row['digest'] for row in rows}:
                        raise StorageError('storage.artifact_import_mapping_mismatch')
                    for row in rows:
                        digest = row['digest'].removeprefix('sha256:')
                        compressed = read_file(source['root'], ('artifacts', digest[:2], digest))
                        decode(row, compressed)
                        reference = blobs.put_json({'schema': SCHEMA, 'source': name, 'project': str(mappings[row['digest']]),
                            'row': row, 'compressed_ref': blobs.put(compressed)})
                        append(cursor, scope, mappings[row['digest']], stream=_stream(name, row['digest']), version=0,
                            kind=ROW_KIND, payload={'source': name, 'digest': row['digest'], 'legacy_ref': reference})
                    indexes.append({'name': name, 'rows': len(rows), 'index_ref': blobs.put(index)})
            append(cursor, scope, anchor_project, stream='legacy:artifact_sets', version=0, kind=SET_KIND,
                   payload={'sources': indexes, 'run_links_inferred': False})
        return verify(conn, scope.workspace, blobs)


def verify(conn, workspace, blobs):
    expected, references = {}, 0
    for fact in envelopes(conn, workspace, ROW_KIND):
        payload = fact['payload']
        archive = blobs.read_json(payload['legacy_ref'])
        row = archive['row']
        key = (payload['source'], payload['digest'])
        if (archive.get('schema') != SCHEMA or archive.get('source') != key[0]
                or archive.get('project') != fact['project'] or row['digest'] != key[1]
                or fact['version'] != 0 or fact['stream'] != _stream(*key) or key in expected):
            raise StorageError('storage.artifact_set_archive_mismatch')
        decode(row, blobs.read(archive['compressed_ref']))
        expected[key] = row
        references += 2
    receipts = list(envelopes(conn, workspace, SET_KIND))
    if not receipts and not expected:
        return {'rows': 0, 'source_indexes': 0, 'references_verified': 0}
    if len(receipts) != 1 or receipts[0]['payload'].get('run_links_inferred') is not False:
        raise StorageError('storage.artifact_set_receipt_mismatch')
    indexes = receipts[0]['payload']['sources']
    actual, names = {}, set()
    for index in indexes:
        name = index['name']
        if name in names:
            raise StorageError('storage.artifact_set_receipt_mismatch')
        names.add(name)
        source = sqlite3.connect(':memory:')
        try:
            source.deserialize(blobs.read(index['index_ref']))
            source.execute('PRAGMA query_only=ON')
            source.row_factory = sqlite3.Row
            rows = [dict(row) for row in source.execute('SELECT * FROM artifacts')]
            if len(rows) != index['rows']:
                raise StorageError('storage.artifact_set_index_mismatch')
            actual.update({(name, row['digest']): row for row in rows})
            references += 1
        finally:
            source.close()
    if actual != expected:
        raise StorageError('storage.artifact_set_index_mismatch')
    return {'rows': len(expected), 'source_indexes': len(indexes), 'references_verified': references}


def load(conn, scope, project, digest, blobs):
    require_project(conn, scope, project)
    row = conn.execute("SELECT body FROM journal WHERE workspace_id=%s AND project_id=%s AND kind=%s "
        "AND convert_from(body,'UTF8')::jsonb #>> '{payload,digest}'=%s ORDER BY position LIMIT 1",
        (scope.workspace, project, ROW_KIND, digest)).fetchone()
    if row is None:
        return None
    archive = blobs.read_json(json.loads(bytes(row['body']))['payload']['legacy_ref'])
    if archive.get('schema') != SCHEMA or archive.get('project') != str(project) or archive['row']['digest'] != digest:
        raise StorageError('storage.artifact_set_archive_mismatch')
    return decode(archive['row'], blobs.read(archive['compressed_ref']))
