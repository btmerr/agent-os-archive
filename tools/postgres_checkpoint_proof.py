"""Export a coordinated recovery checkpoint through the real dump path on a disposable cluster."""

import json, os, sys  # noqa: E401
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.storage.recovery_checkpoint import CheckpointVerificationError, export, verify  # noqa: E402
from agentos.storage.blobs import BlobStore  # noqa: E402
from agentos.storage.identity import IdentityAdmin  # noqa: E402
# The disposable-cluster scaffolding (private files, refusal helper, fixture
# identity) is shared with the backup proof rather than copied.
from tools.postgres_backup_proof import private  # noqa: E402
from tools.postgres_core_proof import rejected  # noqa: E402
from tools.postgres_rehearsal import proof_cli, native_fixture, scoped_identity  # noqa: E402


def prove(binaries):
    from psycopg.conninfo import make_conninfo

    with TemporaryDirectory(prefix='aos-checkpoint-proof-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory).resolve()
        scope, _, project, _ = scoped_identity(admin, 'checkpoint fixture')
        host = IdentityAdmin(admin).host(scope.workspace, 'checkpoint fixture')
        state = root / 'state'
        private(state / 'continuous-deploy.json', json.dumps({'deployed_commit': 'a' * 40}))
        blobs = BlobStore(state / 'blobs')
        blobs.put(b'fixture checkpoint blob body')
        config = {
            'version': 1, 'workspace': str(scope.workspace), 'principal': str(scope.principal),
            'project': str(project), 'host': str(host),
            'dsn_file': str(private(state / 'runtime.dsn', make_conninfo(dsn, user='aos_runtime'))),
            'backup_dsn_file': str(private(state / 'backup.dsn', dsn)),
            'postgres_bin': str(binaries), 'blobs_dir': str(blobs.root),
        }
        config_path = private(state / 'postgres.json', json.dumps(config))
        destination = root / 'checkpoint'
        with patch.dict(os.environ, {'AGENTOS_POSTGRES_CONFIG': str(config_path)}, clear=False):
            manifest = export(state, destination)
            verify(destination)

            # Tamper one real member; verify must refuse, not silently pass.
            member = next(iter(manifest['members']))
            path = destination / member
            original = path.read_bytes()
            path.write_bytes(original + b'-tampered')
            rejected(CheckpointVerificationError, lambda: verify(destination))
            path.write_bytes(original)
            verify(destination)

        return dict(schema='agentos.recovery-checkpoint-proof.v1',
            real_dump_path_exported=True, journal_head_bound=True,
            tampered_member_refused=True, restored_member_verified_clean=True,
            production_connected=False)


if __name__ == '__main__':
    proof_cli(prove, __doc__)
