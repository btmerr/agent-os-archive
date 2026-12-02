"""Native proof of the deploy driver's schema step on a disposable cluster.

A database left at schema version 29 receives versions 30 and 31 through the
driver's own migration path (the candidate entry point run as a subprocess),
and a driver one version behind still reads its deploy state afterwards.
A host without continuous deploy updates and rolls back by hand: version-N
state survives the migrate command run from the state root's own
postgres.json, and a checkpoint exported at version N restores for
version-N code after the update. No live state root, DSN, or cluster is used.
"""

from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from agentos.deploy import DeployConfig, Deployer
from agentos.storage import deploy_state, native_restore, recovery_checkpoint, recovery_restore, schema
from agentos.storage.database import Database, StorageError
from tests.native_case import postgres_binaries

ROOT = Path(__file__).resolve().parents[1]


def _private(path, text):
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


class DeployMigrationNativeTest(unittest.TestCase):
    def setUp(self):
        from psycopg.conninfo import make_conninfo
        from agentos.storage.identity import IdentityAdmin
        from tools.postgres_rehearsal import native_fixture, scoped_identity

        stack = ExitStack()
        self.addCleanup(stack.close)
        # Version 30 runs only once 29 is recorded: report it unrecorded so
        # the fixture stops at the schema the 2026-10-10 deploy started from.
        with mock.patch.object(schema, "_recorded", return_value=False):
            self.dsn, self.admin = stack.enter_context(native_fixture(postgres_binaries()))
        scope, _, project, _ = scoped_identity(self.admin, self.id())
        host = IdentityAdmin(self.admin).host(scope.workspace, "deploy migration fixture")
        temp = tempfile.TemporaryDirectory(prefix="aos-deploy-migration-")
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve() / "state"
        self.state.mkdir(mode=0o700)
        self.runtime_dsn = make_conninfo(self.dsn, user="aos_runtime")
        config = _private(self.state / "postgres.json", json.dumps({
            "version": 1, "workspace": str(scope.workspace), "principal": str(scope.principal),
            "project": str(project), "host": str(host),
            "dsn_file": str(_private(self.state / "runtime.dsn", self.runtime_dsn)),
            "backup_dsn_file": str(_private(self.state / "admin.dsn", self.dsn)),
            "blobs_dir": str(self.state / "blobs")}))
        environment = mock.patch.dict(os.environ, {"AGENTOS_POSTGRES_CONFIG": str(config)})
        environment.start()
        self.addCleanup(environment.stop)

    def versions(self):
        return self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()

    def deployer(self):
        """The real driver step; only the candidate stage is this checkout."""
        deployer = Deployer(DeployConfig(ROOT, Path(sys.executable), self.state))
        def git(*args, **_kwargs):
            if args[:2] == ("worktree", "add"):
                Path(args[-2]).symlink_to(ROOT)
            return subprocess.CompletedProcess(args, 0, "", "")
        deployer.git = git
        deployer._reclaim_worktree = lambda worktree, added: worktree.unlink()
        return deployer

    def test_driver_applies_versions_30_and_31_and_an_older_driver_still_reads(self):
        expected = schema.expected_versions()
        # Versions 30 and 31 stay at these positions; later versions apply too.
        self.assertEqual([row[0] for row in expected[29:31]], [30, 31])
        self.assertEqual(self.versions(), expected[:29])

        deployer = self.deployer()
        self.assertIsNone(deployer.migrate_candidate_schema("c" * 40))
        self.assertEqual(self.versions(), expected)
        # Applied versions are skipped, so a deferred cycle can rerun it.
        self.assertIsNone(deployer.migrate_candidate_schema("c" * 40))
        self.assertEqual(self.versions(), expected)
        self.assertEqual(list((self.state / "deploy-candidates").iterdir()), [])

        # A driver whose code stops at version 30 reads this version-31 database.
        with mock.patch.object(schema, "expected_versions", return_value=expected[:30]):
            self.assertEqual(deploy_state.planning(self.state), [])
            self.assertEqual(deploy_state.draining(self.state), {"live": [], "parked": [], "overrun": []})
            # The serve runtime's exact match is unchanged.
            with self.assertRaisesRegex(StorageError, "storage.schema_version_mismatch"):
                Database(self.runtime_dsn)

    def test_migration_waits_for_a_table_lock_and_tries_again(self):
        # 2026-11-10: readers held graph_edges past the old 30 s wait on every release.
        import psycopg
        holder = psycopg.connect(self.dsn)
        self.addCleanup(holder.close)
        holder.execute("LOCK TABLE agentos.schema_versions IN ACCESS EXCLUSIVE MODE")
        real, calls = schema.install, []
        def install(conn, **kwargs):
            calls.append(conn.execute("SHOW lock_timeout").fetchone()[0])
            return real(conn, **kwargs)
        with mock.patch.object(deploy_state, "MIGRATION_LOCK_WAIT", "1s"):
            with mock.patch.object(schema, "install", install), \
                    self.assertRaises(psycopg.errors.LockNotAvailable):
                deploy_state.migrate(self.state)
            self.assertEqual(calls, ["1s"] * deploy_state.MIGRATION_LOCK_ATTEMPTS)
            # The holder ends after the first refusal; the same call then succeeds.
            calls.clear()
            def refuse_once(conn, **kwargs):
                if not calls:
                    calls.append("refused")
                    holder.rollback()
                    raise psycopg.errors.LockNotAvailable()
                return install(conn, **kwargs)
            with mock.patch.object(schema, "install", refuse_once):
                versions = deploy_state.migrate(self.state)
        self.assertEqual(calls, ["refused", "1s"])
        self.assertEqual(versions, [row[0] for row in schema.expected_versions()])
        self.assertEqual((deploy_state.MIGRATION_LOCK_WAIT, deploy_state.MIGRATION_LOCK_ATTEMPTS), ("180s", 2))

    def test_version_36_waits_for_a_journal_writer_and_records_only_a_built_index(self):
        # Version 36 builds a journal index, which waits for every open writer of the journal.
        import psycopg
        expected, recorded = schema.expected_versions(), schema._recorded
        self.assertEqual(expected[35], (36, schema.V36_DIGEST))

        def index():
            row = self.admin.execute("SELECT indexdef FROM pg_indexes WHERE schemaname='agentos' "
                                     "AND indexname='journal_project_kind_stream'").fetchone()
            return row and row[0]

        def journal():
            return self.admin.execute("SELECT position,hash FROM agentos.journal ORDER BY workspace_id,position").fetchall()
        # The schema the release upgrades from: version 35 waits for nothing recorded.
        with mock.patch.object(schema, "_recorded", lambda conn, version: version != 35 and recorded(conn, version)):
            deploy_state.migrate(self.state)
        self.assertEqual(self.versions(), expected[:35])
        self.assertIsNone(index())
        rows = journal()
        self.assertTrue(rows)
        holder = psycopg.connect(self.dsn)
        self.addCleanup(holder.close)
        holder.execute("LOCK TABLE agentos.journal IN ROW EXCLUSIVE MODE")
        real, calls = schema.install, []
        def install(conn, **kwargs):
            calls.append(conn.execute("SHOW lock_timeout").fetchone()[0])
            return real(conn, **kwargs)
        with mock.patch.object(deploy_state, "MIGRATION_LOCK_WAIT", "1s"):
            with mock.patch.object(schema, "install", install), \
                    self.assertRaises(psycopg.errors.LockNotAvailable):
                deploy_state.migrate(self.state)
            self.assertEqual(calls, ["1s"] * deploy_state.MIGRATION_LOCK_ATTEMPTS)
            # Each refused attempt rolled back whole: no record without its index.
            self.assertEqual(self.versions(), expected[:35])
            self.assertIsNone(index())
            calls.clear()
            def refuse_once(conn, **kwargs):
                if not calls:
                    calls.append("refused")
                    holder.rollback()
                    raise psycopg.errors.LockNotAvailable()
                return install(conn, **kwargs)
            with mock.patch.object(schema, "install", refuse_once):
                versions = deploy_state.migrate(self.state)
        self.assertEqual(calls, ["refused", "1s"])
        self.assertEqual(versions, [row[0] for row in expected])
        self.assertEqual(self.versions(), expected)
        self.assertEqual(index(), "CREATE INDEX journal_project_kind_stream ON agentos.journal USING btree "
                                  "(workspace_id, project_id, kind, stream, version DESC)")
        self.assertEqual(journal(), rows)
        # A repeated release finds version 36 applied and keeps the rows.
        self.assertEqual(deploy_state.migrate(self.state), versions)
        self.assertEqual((self.versions(), journal()), (expected, rows))
        self.assertEqual((deploy_state.MIGRATION_LOCK_WAIT, deploy_state.MIGRATION_LOCK_ATTEMPTS), ("180s", 2))

    def test_release_creates_a_read_only_login_for_query_evidence(self):
        # Idea 01M5X3SSZ8: it reads every row despite row security and writes nothing.
        import psycopg
        deployer = self.deployer()
        self.assertIsNone(deployer.migrate_candidate_schema("c" * 40))
        dsn_file = self.state / "readonly.dsn"
        self.assertEqual(dsn_file.stat().st_mode & 0o777, 0o600)
        dsn = dsn_file.read_text().strip()
        self.assertNotIn("password", dsn)
        rows = self.admin.execute("SELECT count(*) FROM agentos.journal").fetchone()[0]
        self.assertGreater(rows, 0)
        with psycopg.connect(dsn, autocommit=True) as reader:
            self.assertEqual(reader.info.user, "aos_readonly")
            self.assertEqual(reader.execute("SELECT count(*) FROM agentos.journal").fetchone()[0], rows)
            self.assertEqual(reader.execute("SHOW statement_timeout").fetchone()[0], "15s")
            self.assertEqual(reader.execute("SHOW idle_in_transaction_session_timeout").fetchone()[0], "30s")
            self.assertTrue(reader.execute("SELECT pg_has_role('pg_read_all_stats','USAGE')").fetchone()[0])
            reader.execute("SELECT token_fingerprint FROM agentos.push_registrations")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                reader.execute("SELECT token FROM agentos.push_registrations")
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                reader.execute("INSERT INTO agentos.journal DEFAULT VALUES")
            # A session can lift its own read-only default; the grants still refuse.
            reader.execute("SET default_transaction_read_only = off")
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                reader.execute("INSERT INTO agentos.journal DEFAULT VALUES")
        # A later release repeats every step and keeps the same login.
        self.assertIsNone(deployer.migrate_candidate_schema("c" * 40))
        with psycopg.connect(dsn_file.read_text().strip()) as reader:
            self.assertEqual(reader.execute("SELECT count(*) FROM agentos.journal").fetchone()[0], rows)
        # The hosted core creates it at boot instead: its release is a new image.
        dsn_file.unlink()
        self.assertEqual(deploy_state.provision_readonly(self.state), dsn_file)
        self.assertEqual(dsn_file.stat().st_mode & 0o777, 0o600)


GOAL = "Keep this mission across an update"
BODY = b"state kept across the update\x00\xff"


class ManualUpdateRollbackNativeTest(unittest.TestCase):
    """docs/INSTALL.md's Update and Roll back on a host without the driver."""

    def setUp(self):
        from psycopg.conninfo import make_conninfo
        from agentos.storage.blobs import BlobStore
        from agentos.storage.graph import GraphStore
        from agentos.storage.identity import IdentityAdmin
        from agentos.storage.workflow import WorkflowStore
        from tools.postgres_rehearsal import native_fixture, scoped_identity

        # Only the state root's postgres.json selects a database, here and in
        # the migrate subprocess; a host's own selection is never read.
        environment = mock.patch.dict(os.environ)
        environment.start()
        self.addCleanup(environment.stop)
        os.environ.pop("AGENTOS_POSTGRES_CONFIG", None)
        self.binaries = postgres_binaries()
        self.expected = schema.expected_versions()
        self.previous = self.expected[:-1]
        last, recorded = self.expected[-1][0], schema._recorded
        stack = ExitStack()
        self.addCleanup(stack.close)
        # The last version runs only once its predecessor is recorded: report
        # that one unrecorded so the fixture stops at version N.
        with mock.patch.object(schema, "_recorded", lambda conn, version: version != last - 1
                               and recorded(conn, version)):
            self.dsn, self.admin = stack.enter_context(native_fixture(self.binaries))
        self.assertEqual(self.versions(), self.previous)
        self.scope, _, self.project, _ = scoped_identity(self.admin, self.id())
        host = IdentityAdmin(self.admin).host(self.scope.workspace, "manual update fixture")
        # A short path: a restored cluster's socket lives under this root.
        temp = tempfile.TemporaryDirectory(prefix="aos-update-", dir="/tmp")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir(mode=0o700)
        self.runtime_dsn = make_conninfo(self.dsn, user="aos_runtime")
        self.body = BlobStore(self.state / "blobs").put(BODY)
        with self.version_n():
            database = Database(self.runtime_dsn)
            try:
                WorkflowStore(database).create(self.scope, self.project, mission_id="update-mission",
                                               goal=GOAL, key="create")
                with database.transaction(self.scope) as conn:
                    graph = GraphStore(conn, self.scope, self.project)
                    self.node = graph.put_node("Event", {"body": self.body}, {"creator": "fixture"}).id
                    graph.put_edge("update-mission", self.node, "produced")
            finally:
                database.close()
        # Export reads the running commit from this file and refuses without
        # it; today only the deploy driver writes it.
        _private(self.state / "continuous-deploy.json", json.dumps({"deployed_commit": "a" * 40}))
        _private(self.state / "postgres.json", json.dumps({
            "version": 1, "workspace": str(self.scope.workspace), "principal": str(self.scope.principal),
            "project": str(self.project), "host": str(host), "postgres_bin": str(self.binaries),
            "dsn_file": str(_private(self.state / "runtime.dsn", self.runtime_dsn)),
            "backup_dsn_file": str(_private(self.state / "admin.dsn", self.dsn)),
            "blobs_dir": str(self.state / "blobs")}))

    def versions(self):
        return self.admin.execute("SELECT version,digest FROM agentos.schema_versions ORDER BY version").fetchall()

    @contextmanager
    def version_n(self):
        """This checkout's code as it was before the last schema version."""
        with mock.patch.object(schema, "expected_versions", return_value=self.previous), \
                mock.patch.object(native_restore, "expected_versions", return_value=self.previous):
            yield

    def update(self):
        """The documented command, with nothing but the state root to go on."""
        environment = {key: value for key, value in os.environ.items()
                       if not key.startswith("PG") and key != "AGENTOS_POSTGRES_CONFIG"}
        result = subprocess.run([sys.executable, "-m", "agentos.storage.deploy_state", "--state-root", str(self.state)],
                                cwd=ROOT, env=environment, capture_output=True, text=True, timeout=180)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(json.loads(result.stdout), {"schema": deploy_state.MIGRATION_SCHEMA,
                                                     "versions": [version for version, _ in self.expected]})
        self.assertEqual(self.versions(), self.expected)

    def assert_state(self, dsn, blobs):
        from agentos.storage.blobs import BlobStore
        from agentos.storage.graph import GraphStore
        from agentos.storage.workflow import WorkflowStore
        database = Database(dsn)
        try:
            self.assertEqual(WorkflowStore(database).get(self.scope, self.project, "update-mission")["id"],
                             "update-mission")
            with database.transaction(self.scope) as conn:
                graph = GraphStore(conn, self.scope, self.project)
                mission = graph.get("update-mission")
                self.assertEqual((mission.type, mission.payload["goal"]), ("Mission", GOAL))
                node = graph.get(self.node)
                self.assertEqual((node.type, node.payload), ("Event", {"body": self.body}))
                self.assertEqual([(edge.type, target.id) for edge, target in graph.neighbors("update-mission")],
                                 [("produced", self.node)])
        finally:
            database.close()
        self.assertEqual(BlobStore(blobs).read(self.body), BODY)

    def test_update_from_version_n_keeps_the_state_readable(self):
        self.update()
        self.assert_state(self.runtime_dsn, self.state / "blobs")

    def test_rollback_restores_the_version_n_checkpoint_for_version_n_code(self):
        from agentos.storage.disposable_cluster import disposable_postgres
        checkpoint = self.root / "pre-update"
        with self.version_n():
            manifest = recovery_checkpoint.export(self.state, checkpoint)
        self.assertEqual(manifest["schema_version"], str(self.previous[-1][0]))
        self.update()
        with self.version_n():
            # The older code refuses the updated database outright.
            with self.assertRaisesRegex(StorageError, "storage.schema_version_mismatch"):
                Database(self.runtime_dsn)
            target = self.root / "restored"
            target.mkdir(mode=0o700)
            outcome = recovery_restore.restore(checkpoint, target, binaries=self.binaries)
            self.assertEqual((outcome["ok"], outcome["active"]), (True, False))
            self.assertEqual(recovery_restore.activate(target, i_am_the_only_writer=True)["active"], True)
            config = json.loads((target / "postgres.json").read_text())
            username = json.loads((target / recovery_restore.RECEIPT).read_text())["username"]
            with disposable_postgres(self.binaries, root=target / "cluster", username=username, resume=True):
                self.assert_state(Path(config["dsn_file"]).read_text().strip(), Path(config["blobs_dir"]))


if __name__ == "__main__":
    unittest.main()
