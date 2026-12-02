"""Rehearse a closed development graph in a disposable PostgreSQL cluster.

The single-project mapping is explicit fixture authority, never a production
identity proposal. This runner does not start a service or execute old work.
"""

import argparse
from contextlib import closing
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agentos.graph import Graph
from agentos.storage.admission_source import source_rows as admission_rows
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.job_import import MissingStream
from agentos.storage.migration import import_snapshot
from agentos.storage.project_graph import ProjectGraph
from tools.postgres_rehearsal import native_fixture, restored_native_fixture


def mappings(source, project):
    def keyed(query):
        return {row[0]: project for row in source.execute(query)}
    return dict(
        node_projects=keyed('SELECT id FROM nodes'), edge_projects=keyed('SELECT id FROM edges'),
        mission_projects=keyed('SELECT mission_id FROM mission_workflow'),
        conversation_projects=keyed('SELECT conversation_root FROM conversations'),
        queue_projects=keyed('SELECT mission_id FROM mission_queue'),
        job_projects=keyed('SELECT job_id FROM planning_jobs'),
        deferral_projects={(row[0], row[1]): project for row in source.execute('SELECT run_id,stage FROM github_deferrals')},
        delivery_projects=keyed('SELECT delivery_id FROM github_webhook_deliveries'),
        repository_projects=keyed('SELECT repository_id FROM github_repository_links'),
        process_projects=keyed('SELECT run_node_id FROM processes UNION SELECT run_node_id FROM wedged_idle_samples'),
        admission_projects={binding['mission_id']: project for _, _, binding in admission_rows(source)})


def stream_inventory(source, state_root, captured_root=None):
    streams = {}
    for row in source.execute('SELECT job_id,current_attempt,stream_path FROM planning_jobs WHERE stream_path IS NOT NULL'):
        identity, attempt, name = row
        if not name:
            continue
        path = Path(name)
        if not path.is_absolute() or not path.resolve().is_relative_to(state_root):
            streams[(identity, attempt)] = MissingStream('Recorded path is outside the explicitly selected development artifact root.')
            continue
        if captured_root is not None:
            path = captured_root / path.relative_to(state_root)
        try:
            before = path.stat()
            body = path.read_bytes()
            after = path.stat()
            if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                raise RuntimeError('rehearsal.stream_changed_during_capture')
            streams[(identity, attempt)] = body
        except FileNotFoundError:
            streams[(identity, attempt)] = MissingStream('Recorded current transcript is absent from the selected development artifact root.')
    return streams


def rehearse(snapshot, state_root, binaries, *, operational_snapshot=None, replay_snapshot=None, artifact_snapshots=None,
             captured_artifact_root=None, manifest_path=None):
    from psycopg.conninfo import make_conninfo
    started = time.monotonic()
    manifest = None
    if manifest_path is not None:
        from agentos.storage.migration_manifest import read
        manifest = read(manifest_path, dict(graph=snapshot, operational=operational_snapshot, replay=replay_snapshot))
    with TemporaryDirectory(prefix='aos-development-import-') as directory, native_fixture(binaries) as (dsn, admin):
        root = Path(directory)
        security_counts = None
        if operational_snapshot is not None:
            from tools.postgres_development_sources import bundle
            combined = root / 'combined.sqlite3'
            security_counts = bundle(snapshot, operational_snapshot, combined)
            snapshot = combined
        if manifest is not None:
            from agentos.storage.migration_manifest import catalog as bind_catalog
            scope, project, host = bind_catalog(admin, manifest)
            workspace = scope.workspace
        else:
            catalog = IdentityAdmin(admin)
            workspace = catalog.workspace('disposable development rehearsal')
            person = catalog.person(workspace, 'fixture owner')
            principal = catalog.principal(workspace, person, provider='rehearsal', subject='fixture')
            project = catalog.project(workspace, 'explicit whole-graph fixture project')
            catalog.membership(workspace, project, principal, 'owner')
            host = catalog.host(workspace, 'offline rehearsal host')
            scope = Scope(workspace, principal)
        blobs = BlobStore(root / 'bodies')
        with closing(Graph.open_readonly(snapshot)) as source:
            options = manifest['parsed']['mappings'] if manifest else mappings(source.operational(), project)
            streams = stream_inventory(source.operational(), state_root, captured_artifact_root)
            counts = {name: len(value) for name, value in options.items()}
            from tools.postgres_development_sources import principal_bindings
            if manifest:
                credential_mapping, replay_mapping = manifest['parsed']['credentials'], manifest['parsed']['replay']
            else:
                credential_mapping, replay_mapping = principal_bindings(catalog, workspace, person, source.operational(), replay_snapshot)
        print(json.dumps({'phase': 'importing', 'source_rows': counts}), flush=True)
        artifacts = None
        if artifact_snapshots is not None:
            from tools.postgres_development_artifacts import mappings as artifact_mappings
            artifacts = {'sources': artifact_mappings(artifact_snapshots, project)}
            if manifest:
                declared = manifest['parsed']['artifacts']
                if set(declared) != set(artifacts['sources']):
                    raise ValueError('rehearsal.artifact_manifest_mismatch')
                for name, item in artifacts['sources'].items():
                    if set(item['projects']) != set(declared[name]):
                        raise ValueError('rehearsal.artifact_manifest_mismatch')
                    item['projects'] = declared[name]
        observations = None
        staging = None
        if manifest and 'github_pulls' in manifest['parsed']:
            observations = {'pull_projects': manifest['parsed']['github_pulls']}
        if manifest and 'policy_staging' in manifest['parsed']:
            if captured_artifact_root is None:
                raise ValueError('rehearsal.captured_policy_directory_required')
            staging = dict(stage_root=captured_artifact_root, legacy_stage_root=str(state_root),
                           policy_path=str(state_root / 'policy.json'), projects=manifest['parsed']['policy_staging'])
        report = import_snapshot(admin, snapshot, scope, **options, streams=streams,
                                 anchor_project=project, blobs=blobs, bookkeeping=True,
                                 credential_mapping=credential_mapping if operational_snapshot is not None else None,
                                 security=operational_snapshot is not None, artifacts=artifacts, remote_health=True,
                                 github_observations=observations, policy_staging=staging)
        replay_report = None
        if replay_snapshot is not None:
            from agentos.storage.replay_import import import_replay
            replay_report = import_replay(admin, workspace, replay_snapshot, replay_mapping)
        print(json.dumps({'phase': 'import_verified', 'seconds': round(time.monotonic() - started, 1)}), flush=True)
        database = Database(make_conninfo(dsn, user='aos_runtime'))
        try:
            graph = ProjectGraph(database, scope, project)
            assert graph.verify_integrity()['healthy']
            expected_missions = sum(value == project for value in options['mission_projects'].values())
            assert graph.mission_count() == expected_missions
            from agentos.storage.mission_rows import PostgresMissionRows
            missions = PostgresMissionRows(database, scope, project).all_current()
            assert len(missions) == len({row['mission_id'] for row in missions}) == expected_missions
            for mapped in set(options['mission_projects'].values()) - {project}:
                page = PostgresMissionRows(database, scope, mapped).all_current()
                assert len(page) == len({row['mission_id'] for row in page}) == sum(value == mapped for value in options['mission_projects'].values())
            from agentos.service import MissionService
            from agentos.storage.service import PostgresServicePersistence
            from agentos.storage.service_launch import close_bound_service
            from agentos.work_product import WorkProduct
            service = MissionService(graph, state_root=root / 'offline-state', engines={}, oracle_transports={},
                persistence=PostgresServicePersistence(graph, host=host, notification_channels=[], blobs=blobs))
            try:
                work = WorkProduct(service).list(limit=20)
                assert work['work'] or not counts['node_projects']
                if work['pagination'].get('next_cursor'):
                    following = WorkProduct(service).list(limit=20, cursor=work['pagination']['next_cursor'])
                    assert not ({row['work_id'] for row in work['work']} & {row['work_id'] for row in following['work']})
            finally:
                close_bound_service(service)
        finally:
            database.close()
        references = [dict(sha256=path.name, bytes=path.stat().st_size)
                      for path in blobs.root.iterdir() if path.is_file()]
        with restored_native_fixture(binaries, admin, workspace, root, blobs, references):
            pass
        return dict(schema='agentos.development-rehearsal.v1', graph_and_supported_ledgers_equal=True,
            cold_restore=True, source_rows=counts, unimported_tables=report['unimported_tables'],
            complete_mission_pagination=True, work_pages_on_real_data=True,
            current_streams_captured=sum(isinstance(body, bytes) for body in streams.values()),
            current_streams_missing=sum(isinstance(body, MissingStream) for body in streams.values()),
            seconds=round(time.monotonic() - started, 1), mapping_is_fixture_only=manifest is None,
            explicit_manifest_verified=manifest is not None,
            mapped_projects=len(set(options['node_projects'].values())),
            full_artifact_inventory=False, security_tables=security_counts,
            indexed_prompt_artifacts=report['domains'].get('artifacts'),
            separate_security_databases_imported=operational_snapshot is not None,
            replay_ledger_imported=replay_report is not None,
            service_started=False, production_connected=False, complete_migration=False)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--snapshot', type=Path, required=True)
    parser.add_argument('--artifact-root', type=Path, required=True)
    parser.add_argument('--postgres-bin', type=Path, required=True)
    parser.add_argument('--operational-snapshot', type=Path)
    parser.add_argument('--replay-snapshot', type=Path)
    parser.add_argument('--artifact-snapshots', type=Path)
    parser.add_argument('--captured-artifact-root', type=Path)
    parser.add_argument('--manifest', type=Path)
    args = parser.parse_args()
    print(json.dumps(rehearse(args.snapshot.resolve(), args.artifact_root.resolve(), args.postgres_bin,
        operational_snapshot=args.operational_snapshot, replay_snapshot=args.replay_snapshot,
        artifact_snapshots=args.artifact_snapshots, captured_artifact_root=args.captured_artifact_root,
        manifest_path=args.manifest), indent=2))
