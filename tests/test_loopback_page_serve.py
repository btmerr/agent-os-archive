"""Pages, the full asset closure and the collection APIs, served over
loopback HTTP by a native server.

tests/test_product_smoke.py stays hermetic: it is a deploy smoke check
and runs at landing. This module needs a disposable PostgreSQL cluster.
"""

from contextlib import ExitStack
import json
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from agentos.server import TS_LOGIN_HEADER, WEB_ROOT, make_handler
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.service_jobs import ServiceJobs
from tests.factories import make_service
from tests.native_case import NativeCase
from tests.support import wait_until
from tests.test_product_smoke import (
    MIME_PREFIXES, _AssetParser, _asset_closure, _local_url, _main_site_pages,
)
from tools.postgres_rehearsal import scoped_identity


class LoopbackPageServeTest(NativeCase):
    """Pages, assets and collection APIs from a native loopback server."""

    LOGIN = "smoke@example.test"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._serve()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def _serve(cls):
        cls._resources = ExitStack()
        state_root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        scope, _reader, project, _private = scoped_identity(cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        graph = ProjectGraph(database, scope, project)
        persistence = PostgresServicePersistence(
            graph, blobs=BlobStore(state_root / "blobs"),
            host=IdentityAdmin(cls.admin).host(scope.workspace, "page smoke fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        service = make_service(graph, state_root, persistence=persistence)
        jobs = ServiceJobs(service)
        cls._resources.callback(jobs.close)
        # The native browser owner is the one login the host links explicitly.
        graph.runtime_config = {"browser_login": cls.LOGIN}
        handler = make_handler(service, jobs, ts_identity=cls.LOGIN, **http_authority(graph))
        cls._resources.callback(handler.close_contexts)
        try:
            cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        except PermissionError:
            raise unittest.SkipTest("sandbox forbids loopback listener") from None
        cls.server.daemon_threads = True
        cls._resources.callback(cls.server.server_close)
        cls.thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls._resources.callback(cls.thread.join, 5)
        cls._resources.callback(cls.server.shutdown)
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    def _get(self, path: str):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", headers={TS_LOGIN_HEADER: self.LOGIN})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, response.headers.get("Content-Type", ""), response.read()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.headers.get("Content-Type", ""), error.read()

    def _settled(self, path: str):
        """Repeat a read while a cold native projection answers 503, as a
        client does, and return the first other response."""
        answer = {}

        def answered():
            answer["value"] = response = self._get(path)
            return response[0] != 503

        wait_until(answered, describe=f"{path} to answer")
        return answer["value"]

    def test_pages_and_full_asset_closure_serve(self):
        served_pages = {
            "/": WEB_ROOT / "work.html",
            "/operator": WEB_ROOT / "index.html",
            "/work": WEB_ROOT / "work.html",
            "/pulse": WEB_ROOT / "pulse.html",
            "/settings": WEB_ROOT / "settings.html",
            "/brain": WEB_ROOT / "index.html",
        }
        for url, source_path in served_pages.items():
            with self.subTest(url=url):
                status, content_type, body = self._get(url)
                self.assertEqual(status, 200)
                self.assertTrue(content_type.startswith("text/html"))
                self.assertTrue(body)
                source_parser = _AssetParser()
                source_parser.feed(source_path.read_text(encoding="utf-8"))
                served_parser = _AssetParser()
                served_parser.feed(body.decode("utf-8"))
                expected_scripts = {
                    _local_url(asset) for asset in source_parser.urls
                    if Path(_local_url(asset)).suffix == ".js"
                }
                served_scripts = {
                    _local_url(asset) for asset in served_parser.urls
                    if Path(_local_url(asset)).suffix == ".js"
                }
                self.assertTrue(served_scripts, f"Served page {url} has no script tags")
                self.assertEqual(served_scripts, expected_scripts)

        closure = _asset_closure(_main_site_pages())
        for url in sorted(closure):
            with self.subTest(asset=url):
                status, content_type, body = self._get(url)
                self.assertEqual(status, 200)
                expected = MIME_PREFIXES[Path(url).suffix]
                self.assertTrue(
                    content_type.startswith(expected),
                    f"Asset {url} served MIME {content_type}, expected {expected}",
                )
                self.assertTrue(body, f"Asset {url} served an empty body")

    def test_native_collection_api_responses(self):
        for path, key in (("/api/v1/work", "work"), ("/api/v1/builds", "builds")):
            with self.subTest(path=path):
                status, content_type, body = self._settled(path)
                self.assertEqual(status, 200)
                self.assertTrue(content_type.startswith("application/json"))
                payload = json.loads(body)
                self.assertIsInstance(payload[key], list)
                self.assertIsInstance(payload["pagination"], dict)


if __name__ == "__main__":
    unittest.main()
