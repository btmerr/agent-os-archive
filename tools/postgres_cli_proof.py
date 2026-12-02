"""Disposable CLI credential routing; no production DSN or credentials."""

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos import cli
from agentos.storage.bearer import PostgresPrincipalStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from tools.postgres_rehearsal import native_fixture, scoped_identity, proof_cli


def prove(binaries):
    from psycopg.conninfo import make_conninfo
    with TemporaryDirectory(prefix='aos-cli-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        scope, _, project, _ = scoped_identity(admin, 'CLI authority')
        catalog = IdentityAdmin(admin)
        person = catalog.person(scope.workspace, 'CLI person')
        catalog.principal(scope.workspace, person, provider='legacy-agent-api', subject='cli-reader')
        host = catalog.host(scope.workspace, 'CLI host')
        admin_file, runtime_file = root / 'admin-dsn', root / 'runtime-dsn'
        runtime_dsn = make_conninfo(dsn, user='aos_runtime')
        for path, value in ((admin_file, dsn), (runtime_file, runtime_dsn)):
            path.write_text(value); path.chmod(0o600)
        config = root / 'postgres.json'
        config.write_text(json.dumps({'version': 1, 'workspace': str(scope.workspace),
            'principal': str(scope.principal), 'project': str(project), 'host': str(host),
            'dsn_file': str(runtime_file), 'blobs_dir': str(root / 'blobs')}))
        config.chmod(0o600)

        def invoke(arguments, code=0, dsn_file=admin_file):
            output = io.StringIO()
            with patch.dict(os.environ, {'AGENTOS_STATE_ROOT': str(root),
                    'AGENTOS_POSTGRES_CONFIG': str(config)}), redirect_stdout(output):
                status = cli.main(['principal', '--admin-dsn-file', str(dsn_file), *arguments])
            result = json.loads(output.getvalue())
            assert status == code, result
            assert not (root / 'operational.db').exists()
            return result

        assert invoke(['list']) == []
        assert invoke(['create', 'unknown'], 1)['error'] == 'storage.bearer_explicit_identity_required'
        assert invoke(['create', 'cli-reader'], 1, runtime_file)['error'] == 'storage.bearer_administration_required'
        created = invoke(['create', 'cli-reader', '--scope', 'read-only'])
        database = Database(runtime_dsn)
        try:
            resolver = PostgresPrincipalStore(database, scope.workspace)
            assert resolver.resolve(created['token']).principal_id == 'cli-reader'
            listed = invoke(['list'])
            assert [p['principal_id'] for p in listed] == ['cli-reader']
            assert 'token' not in listed[0] and 'token_hash' not in listed[0]
            assert invoke(['owner', 'cli-reader'])['owner']
            rotated = invoke(['rotate', 'cli-reader'])
            assert rotated['token'] != created['token']
            assert resolver.resolve(rotated['token']).owner
            assert not invoke(['owner', 'cli-reader', '--clear'])['owner']
            assert invoke(['revoke', 'cli-reader'])['revoked_at']
            assert invoke(['rotate', 'cli-reader'], 1)['error'] == 'principal_revoked'
            from tools.postgres_cli_reads import exercise
            reads = exercise(root, scope, project, database)
            admin_file.chmod(0o644)
            assert invoke(['list'], 1)['error'] == 'storage.runtime_file_not_private'
        finally:
            database.close()
        return {**reads, 'native_cli_credentials': True, 'runtime_administration_denied': True,
                'private_admin_dsn_required': True, 'legacy_database_created': False,
                'production_connected': False}


if __name__ == '__main__':
    proof_cli(prove, __doc__)
