"""Disposable PostgreSQL fixtures for unittest modules on the native backend.

One private cluster per test process: initdb and pg_ctl in a temporary
directory on first use, stopped and removed when the process exits. Each test
class gets its own database with a freshly installed schema, dropped with the
class. Each test gets a fresh workspace,
principal and project, so tests never see each other's rows. Roles are
cluster-wide, so the classes of one process share them. Nothing here reads a
DSN, an existing data directory, or the live state root.

Requires PostgreSQL 18 binaries, the same requirement the release gate's
disposable proofs already have; a missing installation is an error, never a
skip, so the gate cannot pass on silently absent native coverage. A check
cell has them in /usr/lib/postgresql/18/bin (containers/worker/Dockerfile).
"""

import atexit
from contextlib import ExitStack, contextmanager
import os
from pathlib import Path
import shutil
import subprocess
import unittest
from uuid import uuid4

from agentos.storage.database import Database, Scope
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand
from tools.query_shape_capture import install_from_environment

# Records statement shapes for tools/query_cost_guard.py; off unless its
# environment variable names a directory.
install_from_environment()

_BINARY_CANDIDATES = (Path("/opt/homebrew/opt/postgresql@18/bin"),
                      Path("/usr/local/opt/postgresql@18/bin"), Path("/usr/lib/postgresql/18/bin"))


def postgres_binaries() -> Path:
    """Installed PostgreSQL 18 tools, matching tools/release_gate.postgres_binaries."""
    candidates = list(_BINARY_CANDIDATES)
    located = shutil.which("initdb")
    if located:
        candidates.append(Path(located).parent)
    for directory in candidates:
        if all((directory / name).is_file() for name in ("initdb", "pg_ctl", "pg_dump", "pg_restore")):
            version = subprocess.check_output([str(directory / "initdb"), "--version"], text=True)
            if "(PostgreSQL) 18." in version:
                return directory
    raise RuntimeError("PostgreSQL 18 binaries are required for native unittest coverage")


class _Cluster:
    """This process's disposable cluster and a superuser connection to its
    postgres database, which creates and drops the per-class databases."""

    def __init__(self):
        import psycopg
        from agentos.storage.disposable_cluster import disposable_postgres

        self.pid = os.getpid()
        self.resources = ExitStack()
        try:
            self.dsn = self.resources.enter_context(disposable_postgres(postgres_binaries()))
            self.admin = self.resources.enter_context(psycopg.connect(self.dsn, autocommit=True))
            self.admin.execute("CREATE ROLE aos_runtime LOGIN NOSUPERUSER NOBYPASSRLS")
        except BaseException:
            self.resources.close()
            raise

    def stop(self):
        # A forked child inherits this exit handler. Only the process that
        # started the cluster stops it.
        if os.getpid() == self.pid:
            self.resources.close()


_cluster = None


def shared_cluster():
    """(dsn, superuser connection) of this process's cluster: started on
    first use, stopped and removed when the process exits."""
    global _cluster
    if _cluster is None or _cluster.pid != os.getpid():
        _cluster = _Cluster()
        atexit.register(_cluster.stop)
    return _cluster.dsn, _cluster.admin


def refuse_sqlite_graph():
    """Make constructing agentos.graph.Graph raise AssertionError, so a native
    module that reaches for the retired SQLite store fails as a test failure.
    The constructor already refuses with graph.sqlite_store_retired; this keeps
    the louder failure for callers that catch GraphError. Returns the patch's
    stop callable, for unittest.addModuleCleanup."""
    from unittest import mock
    from agentos.graph import Graph

    def refused(*_args, **_kwargs):
        raise AssertionError("agentos.graph.Graph is refused in a native test module")

    patcher = mock.patch.object(Graph, "__init__", refused)
    patcher.start()
    return patcher.stop


@contextmanager
def native_database():
    """A fresh database on this process's cluster with the schema installed:
    (dsn, superuser connection). Dropped on exit, with any session still in it."""
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo
    from agentos.storage.schema import install

    cluster_dsn, maintenance = shared_cluster()
    name = f"native_{uuid4().hex}"
    maintenance.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        dsn = make_conninfo(cluster_dsn, dbname=name)
        with psycopg.connect(dsn, autocommit=True) as admin:
            install(admin, runtime_role="aos_runtime")
            yield dsn, admin
    finally:
        maintenance.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))


class NativeCase(unittest.TestCase):
    """A ProjectGraph and WorkflowStore on a database of its own, isolated per test."""

    @classmethod
    def setUpClass(cls):
        from psycopg.conninfo import make_conninfo

        # The name predates the shared cluster. Proof harnesses close it to
        # release the class's resources; the cluster stops at process exit.
        cls._cluster = ExitStack()
        cls.dsn, cls.admin = cls._cluster.enter_context(native_database())
        cls.runtime_dsn = make_conninfo(cls.dsn, user="aos_runtime")

    @classmethod
    def tearDownClass(cls):
        cls._cluster.close()

    def setUp(self):
        from tools.postgres_rehearsal import scoped_identity

        # scoped_identity provisions an owner principal, a reader of the first
        # project only, and a second private project the reader cannot see.
        self.scope, self.reader, self.project, self.private = scoped_identity(self.admin, self.id())
        self.identities = IdentityAdmin(self.admin)
        self.database = Database(self.runtime_dsn)
        self.addCleanup(self.database.close)
        self.graph = ProjectGraph(self.database, self.scope, self.project)
        self.workflow = WorkflowStore(self.database)

    def reader_graph(self, project=None) -> ProjectGraph:
        """The same project (or another) as the reader-only principal."""
        return ProjectGraph(self.database, Scope(self.scope.workspace, self.reader), project or self.project)

    def mission(self, mission_id: str, *, goal: str = "useful work", payload=None, graph=None):
        """Create a mission at SPEC_READY through the workflow store."""
        graph = graph or self.graph
        self.workflow.create(graph.scope, graph.project, mission_id=mission_id, goal=goal, key=mission_id,
                             mission_payload={"goal": goal, **(payload or {})})
        return graph.require(mission_id)

    def advance(self, mission_id: str, *steps, graph=None, run_id=None):
        """Apply (to_state, trigger[, blocked]) steps in order; the first is the command."""
        graph = graph or self.graph
        version = self._version(mission_id, graph)
        for step in steps:
            state, trigger = step[0], step[1]
            blocked = step[2] if len(step) > 2 else None
            request = WorkflowCommand if version == 0 else ObservedEvent
            self.workflow.apply(graph.scope, graph.project, request(
                mission_id=mission_id, to_state=state, trigger=trigger, expected_version=version,
                run_id=run_id, blocked=blocked), key=f"{mission_id}:{version}")
            version += 1

    def _version(self, mission_id, graph):
        rows = graph.mission_rows(mission_id=mission_id)
        return int(rows[0]["workflow_version"]) if rows else 0
