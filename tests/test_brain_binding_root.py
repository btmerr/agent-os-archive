"""The resident Brain starts on an enrolled checkout, never on an unenrolled deploy checkout."""

import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import uuid4

from agentos.storage import brain_binding


class _Graph:
    pass


def _service(rows, project):
    conn = SimpleNamespace(execute=lambda *_args: SimpleNamespace(fetchall=lambda: rows))

    @contextmanager
    def transaction(_scope):
        yield conn

    graph = _Graph()
    graph.project = project
    graph.database = SimpleNamespace(transaction=transaction)
    registry = SimpleNamespace(host=uuid4())
    reconcile = SimpleNamespace(registry=registry)
    return SimpleNamespace(graph=graph, _native_reconcile=SimpleNamespace(__self__=reconcile))


class ResidentRepoRootTest(unittest.TestCase):
    def setUp(self):
        self.scope = SimpleNamespace(workspace=uuid4())
        self.project = uuid4()

    def test_enrolled_preferred_root_is_kept(self):
        rows = [{"root": "/srv/repo", "project_id": self.project}]
        service = _service(rows, self.project)
        self.assertEqual(brain_binding.resident_repo_root(service, self.scope, "/srv/repo"), "/srv/repo")

    def test_unenrolled_preferred_root_falls_back_to_the_base_project_checkout(self):
        import tempfile
        present = tempfile.mkdtemp()
        self.addCleanup(lambda: __import__("shutil").rmtree(present, ignore_errors=True))
        rows = [{"root": "/srv/other", "project_id": uuid4()},
                {"root": "/Users/elsewhere/agent-os-v1", "project_id": self.project},
                {"root": present, "project_id": self.project}]
        service = _service(rows, self.project)
        self.assertEqual(brain_binding.resident_repo_root(service, self.scope, "/srv/deploy-checkout"), present)

    def test_registered_checkout_wins_among_present_directories(self):
        import tempfile
        first, second = tempfile.mkdtemp(), tempfile.mkdtemp()
        for path in (first, second):
            self.addCleanup(lambda p=path: __import__("shutil").rmtree(p, ignore_errors=True))
        rows = [{"root": first, "project_id": self.project}, {"root": second, "project_id": self.project}]
        service = _service(rows, self.project)
        service.known_repositories = lambda: [{"slug": "btmerr/agent-os-v1", "root": second}]
        self.assertEqual(brain_binding.resident_repo_root(service, self.scope, "/srv/deploy-checkout"), second)

    def test_no_enrolled_checkout_returns_the_preferred_root(self):
        service = _service([{"root": "/srv/other", "project_id": uuid4()}], self.project)
        self.assertEqual(brain_binding.resident_repo_root(service, self.scope, "/srv/deploy-checkout"),
                         "/srv/deploy-checkout")


if __name__ == "__main__":
    unittest.main()
