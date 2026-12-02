"""Explicit administrator enrollment; the web service only validates these facts."""

import json
import os
from pathlib import Path
import subprocess
from uuid import uuid4

from agentos.paths import state_root
from agentos.repo_identity import github_slug
from agentos.repositories import RepositoryError, RepositoryRegistry
from .database import StorageError, require_project
from .identity import IdentityAdmin


def github_repository_id(slug):
    return subprocess.check_output(['gh', 'api', 'repos/' + slug, '--jq', '.id'],
                                   text=True, timeout=30).strip()


def check_link(service, root, slug):
    graph = service.graph
    with graph.database.transaction(graph.scope) as conn:
        row = conn.execute('SELECT c.project_id,p.provider,p.provider_repository_id FROM checkouts c JOIN projects p '
            'ON p.workspace_id=c.workspace_id AND p.id=c.project_id WHERE c.workspace_id=%s AND c.host_id=%s AND c.root=%s',
            (graph.scope.workspace, graph.runtime_config['host'], str(Path(root).resolve()))).fetchone()
        if row is None:
            raise RepositoryError('repository.enrollment_required',
                'The clone is ready, but its native project and checkout must be enrolled by an administrator before Work can start.')
        require_project(conn, graph.scope, row['project_id'], write=True)
        selected = graph.runtime_config.get('worker_projects', [str(graph.project)])
        if str(row['project_id']) not in [str(value) for value in selected]:
            raise RepositoryError('repository.worker_enrollment_required',
                'The project is enrolled but not enabled in this host worker. Complete explicit enrollment and activate the updated configuration.')
    if row['provider'] != 'github' or row['provider_repository_id'] != github_repository_id(slug):
        raise RepositoryError('repository.catalog_identity_mismatch',
                              'The checkout catalog must identify this exact GitHub repository.')


def enroll(conn, *, workspace, host, principal, root, slug, repository_id, apply=False):
    """Called only with a separate admin connection and explicit owner selection."""
    from psycopg.rows import dict_row
    root = str(Path(root).resolve())
    origin = subprocess.check_output(['git', '-C', root, 'remote', 'get-url', 'origin'], text=True).strip()
    if github_slug(origin) != slug.lower() or not str(repository_id).isdigit():
        raise StorageError('storage.repository_identity_mismatch')
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE', (workspace,))
        actor = cursor.execute('SELECT 1 FROM agentos.principals p JOIN agentos.memberships m '
            'ON m.workspace_id=p.workspace_id AND m.principal_id=p.id WHERE p.workspace_id=%s AND p.id=%s '
            "AND NOT p.revoked AND m.role='owner' LIMIT 1", (workspace, principal)).fetchone()
        if not actor or not cursor.execute('SELECT 1 FROM agentos.hosts WHERE workspace_id=%s AND id=%s', (workspace, host)).fetchone():
            raise StorageError('storage.repository_owner_or_host_required')
        rows = cursor.execute("SELECT id FROM agentos.projects WHERE workspace_id=%s AND provider='github' AND provider_repository_id=%s",
                              (workspace, str(repository_id))).fetchall()
        if len(rows) > 1:
            raise StorageError('storage.repository_identity_ambiguous')
        project = rows[0]['id'] if rows else uuid4()
        checkout = cursor.execute('SELECT project_id FROM agentos.checkouts WHERE workspace_id=%s AND host_id=%s AND root=%s',
                                  (workspace, host, root)).fetchone()
        if checkout and checkout['project_id'] != project:
            raise StorageError('storage.repository_checkout_conflict')
        membership = cursor.execute('SELECT role FROM agentos.memberships WHERE workspace_id=%s AND project_id=%s AND principal_id=%s',
                                    (workspace, project, principal)).fetchone()
        if membership and membership['role'] != 'owner':
            raise StorageError('storage.repository_membership_conflict')
        # The agent API acts through legacy-agent-api principals; each active one
        # gets writer access so submissions for this checkout are not refused.
        agents = [entry['id'] for entry in cursor.execute('SELECT id FROM agentos.principals WHERE workspace_id=%s '
            "AND provider='legacy-agent-api' AND NOT revoked AND id<>%s ORDER BY id", (workspace, principal)).fetchall()]
        held = {entry['principal_id'] for entry in cursor.execute('SELECT principal_id FROM agentos.memberships '
            'WHERE workspace_id=%s AND project_id=%s AND principal_id=ANY(%s)', (workspace, project, agents)).fetchall()}
        pending = [agent for agent in agents if agent not in held]
        if apply:
            admin = IdentityAdmin(conn)
            if not rows:
                admin.project(workspace, slug, provider='github', provider_repository_id=str(repository_id), identity=project)
            if not membership:
                admin.membership(workspace, project, principal, 'owner')
            if not checkout:
                admin.bind_checkout(workspace, host, root, project)
            for agent in pending:
                admin.membership(workspace, project, agent, 'writer')
        return {'project': str(project), 'repository': slug, 'root': root, 'applied': apply,
                'created_project': not rows, 'created_membership': not membership, 'created_checkout': not checkout,
                'created_agent_memberships': [str(agent) for agent in pending]}


def enroll_fly_workers(conn, *, workspace, core_host, root, hosts, apply=False):
    """Bind every declared Fly worker's per-repository path to the project enrolled at ``root``.

    Called only with a separate admin connection, after ``enroll`` bound the
    core's own checkout. A worker host missing from the catalog is created;
    a path already bound to another project is refused, never reassigned.
    """
    from psycopg.rows import dict_row
    from .placement import worker_repository_path
    root = str(Path(root).resolve())
    origin = subprocess.check_output(['git', '-C', root, 'remote', 'get-url', 'origin'], text=True).strip()
    slug = github_slug(origin)
    with conn.transaction(), conn.cursor(row_factory=dict_row) as cursor:
        cursor.execute('SELECT position FROM agentos.journal_heads WHERE workspace_id=%s FOR UPDATE', (workspace,))
        row = cursor.execute('SELECT project_id FROM agentos.checkouts WHERE workspace_id=%s AND host_id=%s AND root=%s',
                             (workspace, core_host, root)).fetchone()
        if row is None:
            raise StorageError('storage.repository_enrollment_required')
        project, admin, bindings = row['project_id'], IdentityAdmin(conn), []
        for host in hosts:
            path = worker_repository_path(host, slug)
            if path is None:
                continue
            found = cursor.execute('SELECT id FROM agentos.hosts WHERE workspace_id=%s AND name=%s',
                                   (workspace, host.name)).fetchall()
            if len(found) > 1:
                raise StorageError('storage.placement_host_ambiguous')
            host_id = found[0]['id'] if found else None
            bound = host_id and cursor.execute('SELECT project_id FROM agentos.checkouts WHERE workspace_id=%s '
                                               'AND host_id=%s AND root=%s', (workspace, host_id, path)).fetchone()
            if bound and bound['project_id'] != project:
                raise StorageError('storage.repository_checkout_conflict')
            if apply and host_id is None:
                host_id = admin.host(workspace, host.name)
            if apply and not bound:
                admin.bind_checkout(workspace, host_id, path, project)
            bindings.append({'host': host.name, 'root': path, 'created_host': not found, 'created_checkout': not bound})
    return {'project': str(project), 'repository': slug, 'fly_workers': bindings, 'applied': apply}


def main():
    import argparse
    import psycopg
    from .runtime import read_config, private_text
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--admin-dsn-file', type=Path, required=True)
    parser.add_argument('--root', type=Path, required=True)
    parser.add_argument('--slug', required=True)
    parser.add_argument('--apply', action='store_true')
    parser.add_argument('--enable-worker', action='store_true')
    parser.add_argument('--state-root', type=Path, default=None,
                        help='Brain state root holding repositories.json (default: the configured state root)')
    parser.add_argument('--fly-workers', action='store_true',
                        help='also bind each Fly worker in hosts.json to its own folder for this repository')
    args = parser.parse_args()
    config = read_config(args.config)
    repository_id = github_repository_id(args.slug)
    with psycopg.connect(private_text(args.admin_dsn_file).strip(), autocommit=True) as conn:
        result = enroll(conn, workspace=config['workspace'], host=config['host'], principal=config['principal'],
                        root=args.root, slug=args.slug, repository_id=repository_id, apply=args.apply)
    registry = RepositoryRegistry(args.state_root if args.state_root is not None else state_root())
    result['created_registry_entry'] = registry.register(args.slug, args.root, apply=args.apply)
    if args.fly_workers:
        from agentos.runner.remote import load_hosts
        hosts = load_hosts(args.state_root if args.state_root is not None else state_root())
        with psycopg.connect(private_text(args.admin_dsn_file).strip(), autocommit=True) as conn:
            fly = enroll_fly_workers(conn, workspace=config['workspace'], core_host=config['host'],
                                     root=args.root, hosts=hosts, apply=args.apply)
        result['fly_workers'] = fly['fly_workers']
    if args.apply and args.enable_worker:
        raw = json.loads(private_text(args.config))
        projects = raw.setdefault('worker_projects', [str(config['project'])])
        if result['project'] not in projects:
            if len(projects) >= 64:
                raise StorageError('storage.worker_projects_invalid')
            projects.append(result['project'])
            from tempfile import NamedTemporaryFile
            with NamedTemporaryFile(mode='w', dir=args.config.parent, delete=False) as stream:
                json.dump(raw, stream, indent=2)
                stream.write('\n')
                stream.flush()
                os.fsync(stream.fileno())
                temporary = stream.name
            os.chmod(temporary, 0o600)
            os.replace(temporary, args.config)
        result['activation_required'] = True
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    main()
