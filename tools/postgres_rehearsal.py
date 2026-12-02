#!/usr/bin/env python3
"""Shared fixtures for proofs on a disposable, socket-only PostgreSQL 18 cluster.

Run proofs with the worktree's postgres-extra Python. No existing cluster,
production DSN, global service, or launch configuration is used.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agentos.storage.disposable_cluster import disposable_postgres
from tools.query_shape_capture import install_from_environment

# Records statement shapes for tools/query_cost_guard.py; off unless its
# environment variable names a directory.
install_from_environment()


def ready_within_latency(read, attempts=3):
    """Readiness also enforces a 100 ms latency budget that a loaded gate
    host can miss. Retry only that cause; return any other result at once."""
    for _ in range(attempts):
        result = read()
        payload = result[1] if isinstance(result, tuple) else result
        if payload.get('status') == 'ready' or payload.get('latency_slo') != 'failed':
            break
    return result


@contextmanager
def stored_before_nul_replacement():
    """Write records as they were stored before ``put_node`` replaced U+0000.

    Records with a NUL character remain in live history. PostgreSQL JSON
    cannot read them, so readers keep their fallback for them.
    """
    with patch("agentos.storage.graph.without_nul", lambda value: value):
        yield


def proof_cli(prove, description):
    """Shared entry point for disposable proofs requiring PostgreSQL binaries."""
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--postgres-bin", type=Path, required=True)
    print(json.dumps(prove(parser.parse_args().postgres_bin), indent=2))


def command(argv):
    result = subprocess.run([str(item) for item in argv], capture_output=True,
                            text=True, timeout=45)
    if result.returncode:
        raise RuntimeError(f"{Path(argv[0]).name} exited {result.returncode}: "
                           f"{result.stderr[-1000:]}")


@contextmanager
def native_fixture(binaries: Path):
    """The common empty native-store fixture; never accepts an existing DSN."""
    import psycopg
    from agentos.storage.schema import install

    with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as admin:
        admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
        install(admin, runtime_role="aos_runtime")
        yield dsn, admin


@contextmanager
def prior_native_fixture(binaries: Path, next_schema):
    """Install a real schema prefix, stopping before its first successor."""
    from contextlib import ExitStack
    from agentos.storage import schema

    class PrefixComplete(Exception):
        pass

    upgrade = schema._upgrade_current
    def install_prefix(*args, **kwargs):
        with patch.object(next_schema, "install", side_effect=PrefixComplete):
            try:
                upgrade(*args, **kwargs)
            except PrefixComplete:
                pass

    with ExitStack() as stack:
        # Catch the boundary inside install's transaction so the actual
        # preceding DDL commits. Later migrations never run. Remove both
        # patches before yielding so the proof exercises the real upgrade.
        with patch.object(schema, "_upgrade_current", side_effect=install_prefix):
            fixture = stack.enter_context(native_fixture(binaries))
        yield fixture


def scoped_identity(admin, label, *, provider=None, provider_repository_id=None):
    """Two-project fixture with an owner and a reader of only the first project."""
    from agentos.storage.database import Scope
    from agentos.storage.identity import IdentityAdmin

    identity = IdentityAdmin(admin)
    workspace = identity.workspace(label)
    person = identity.person(workspace, "fixture")
    principal = identity.principal(workspace, person, provider="fixture", subject="owner")
    reader = identity.principal(workspace, person, provider="fixture", subject="reader")
    project = identity.project(workspace, "first", provider=provider, provider_repository_id=provider_repository_id)
    private = identity.project(workspace, "second")
    for target in (project, private):
        identity.membership(workspace, target, principal, "owner")
    identity.membership(workspace, project, reader, "reader")
    return Scope(workspace, principal), reader, project, private


def bound_approval(graph, body, *, approver="fixture-owner"):
    """Record the approval card and Answer that bind one mission body.

    Since 8716bdcd a mission launches only from the newest approval Answer
    that binds its exact digest and base commit (approval_binding.require_launch
    in MissionService._start_run_admitted). A fixture that seeds an APPROVED
    row passes the returned Decision id to WorkflowStore.create, so the row
    carries the same authority a real approve() records.
    """
    from agentos.mission import mission_digest
    digest = mission_digest(body)
    decision = graph.put_node("Decision", {"kind": "approve", "mission_digest": digest}, {"creator": "fixture"})
    answer = graph.put_node("Answer", {"choice": "approve", "approver": approver, "digest": digest,
                                       "base_commit": body["repository"]["base_commit"]}, {"creator": "fixture"})
    graph.put_edge(answer.id, decision.id, "answers")
    return decision.id


@contextmanager
def mission_services(database, scope, reader, project, host, root):
    """Close both scoped service notifiers even when a disposable proof fails."""
    from agentos.service import MissionService
    from agentos.storage.database import Scope
    from agentos.storage.project_graph import ProjectGraph
    from agentos.storage.service import PostgresServicePersistence

    services = []
    try:
        for identity in (scope, Scope(scope.workspace, reader)):
            graph = ProjectGraph(database, identity, project)
            services.append(MissionService(graph, state_root=root, engines={}, oracle_transports={},
                persistence=PostgresServicePersistence(graph, host=host, notification_channels=[])))
        yield tuple(services)
    finally:
        for service in services:
            service.notifier.close()


@contextmanager
def restored_native_fixture(binaries, source, workspace, root, blobs, references):
    """Restore a fixture and its selected bodies; require equal cold recovery."""
    import psycopg
    from agentos.storage import recovery
    from agentos.storage.blobs import BlobStore

    expected = recovery.verify(source, workspace, blobs)
    assert expected["healthy"]
    backup = root / "database.dump"
    command([binaries / "pg_dump", "--dbname", source.info.dsn, "--format=custom", "--file", backup])
    backup.chmod(0o600)
    restored_blobs = BlobStore(root / "restored-bodies")
    for reference in references:
        assert restored_blobs.put(blobs.read(reference)) == reference
    with disposable_postgres(binaries) as dsn, psycopg.connect(dsn, autocommit=True) as restored:
        restored.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
        command([binaries / "pg_restore", "--dbname", dsn, "--exit-on-error", backup])
        assert recovery.verify(restored, workspace, restored_blobs) == expected
        yield restored, restored_blobs
