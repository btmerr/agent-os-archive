"""Hermetic System-page usage panel: browser burn route and app.js contract."""

from pathlib import Path
import inspect
import json
import unittest
from unittest.mock import Mock, patch

from agentos import server as srv


ROOT = Path(__file__).resolve().parents[1]
JS = (ROOT / "agentos/web/app.js").read_text(encoding="utf-8")
SERVER = (ROOT / "agentos/server.py").read_text(encoding="utf-8")
MANIFEST = json.loads((ROOT / "tests/gate_manifest.json").read_text())


def _slice(source, start, stop):
    begin = source.index(start)
    end = source.index(stop, begin + len(start))
    return source[begin:end]


class BrowserBurnRouteTests(unittest.TestCase):
    def test_browser_route_uses_browser_auth_and_delegates_to_send_burn(self):
        matches = [entry for entry in srv._GET_ROUTES if entry[1] == "/api/v1/burn"]
        self.assertEqual(len(matches), 1)
        method, _pattern, handler, auth = matches[0]
        self.assertEqual(method, "GET")
        self.assertEqual(auth, srv._AUTH_BROWSER)
        self.assertIs(handler, srv._get_agent_burn)
        self.assertIn("send_burn", inspect.getsource(handler))
        request = Mock()
        service = Mock()
        with patch("agentos.storage.usage_observation.send_burn") as send:
            srv._get_agent_burn(request, service, None, None)
        send.assert_called_once_with(request, service.graph)

    def test_agent_route_is_unchanged(self):
        matches = [
            entry for entry in srv._GET_ROUTES
            if entry[1] == srv.AGENT_API_PREFIX + "/burn"
        ]
        self.assertEqual(len(matches), 1)
        method, _pattern, handler, auth = matches[0]
        self.assertEqual(method, "GET")
        self.assertEqual(auth, srv._AUTH_AGENT)
        self.assertIs(handler, srv._get_agent_burn)
        self.assertIn(
            '("GET", AGENT_API_PREFIX + "/burn", _get_agent_burn, _AUTH_AGENT)',
            SERVER,
        )
        post = SERVER.split("_POST_ROUTES = (", 1)[1].split("\n)\n", 1)[0]
        self.assertNotIn('"/api/v1/burn"', post)
        self.assertNotIn('"/burn"', post)


class UsagePanelSourceTests(unittest.TestCase):
    def test_panel_loads_burn_and_renders_hosts(self):
        doctor = _slice(JS, "async function renderDoctor()", "function renderHostHealth")
        self.assertIn('api("/api/v1/doctor")', doctor)
        self.assertIn("renderHostHealth(report.hosts)", doctor)
        self.assertIn("full doctor report", doctor)
        self.assertNotIn("burn-report", doctor)
        self.assertNotIn("renderBurnReport", doctor)
        self.assertNotIn("report.usage", doctor)
        loader = _slice(JS, "async function loadUsagePanel(", "function renderBurnReport")
        self.assertIn('fetch("/api/v1/burn"', loader)
        self.assertNotIn("/api/v1/doctor", loader)
        renderer = _slice(JS, "function renderBurnReport(value)", "async function renderFleet")
        self.assertIn("value.engines", renderer)
        self.assertIn("value.hosts", renderer)
        self.assertIn('table("host"', renderer)
        self.assertIn("observation.age_seconds", renderer)
        self.assertIn("Updated ${Math.round(age / 60)} min ago", renderer)
        self.assertIn("refresh_error", renderer)
        self.assertIn("loadUsagePanel()", JS)

    def test_render_burn_report_reads_models_through_shared_table(self):
        renderer = _slice(JS, "function renderBurnReport(value)", "async function renderFleet")
        self.assertIn("value.models", renderer)
        self.assertIn("value.models || {}", renderer)
        self.assertEqual(renderer.count("const table = (label, rows)"), 1)
        self.assertIn('table("engine"', renderer)
        self.assertIn('table("host"', renderer)
        self.assertIn('table("model"', renderer)
        self.assertIn('models.length ? table("model", models)', renderer)
        self.assertIn("if (!engines.length && !hosts.length)", renderer)
        self.assertNotIn("value.state", renderer)

    def test_warming_retries_once_and_failed_escapes_detail(self):
        loader = _slice(JS, "async function loadUsagePanel(", "function renderBurnReport")
        self.assertIn('value.state === "warming"', loader)
        self.assertIn("Preparing the usage report.", loader)
        self.assertIn("15000", loader)
        self.assertIn("target.isConnected", loader)
        self.assertIn("loadUsagePanel(true)", loader)
        self.assertIn("if (!retried)", loader)
        self.assertIn('value.state === "failed"', loader)
        self.assertIn("Usage report failed to refresh", loader)
        self.assertIn("esc((value.error && value.error.detail) || \"\")", loader)

    def test_registered_in_exactly_one_canonical_lane(self):
        self.assertEqual(
            sum(lane.count("test_usage_panel") for lane in MANIFEST["canonical_lanes"]),
            1,
        )


if __name__ == "__main__":
    unittest.main()
