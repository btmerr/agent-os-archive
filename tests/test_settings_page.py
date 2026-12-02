"""Settings control panel page: route, CSRF, local assets, categories, fields.

M4 of corpus/notes/policy-registry-plan.md. The page is a pure view of
GET /api/v1/policy; these tests pin the delivery contract without driving
a browser (interaction proof is tools/verify_settings_page.py).
"""

from __future__ import annotations

from contextlib import ExitStack
import json
import os
import re
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos.policy import PolicyStore, REGISTRY, reset_store
from agentos.server import TS_LOGIN_HEADER, Jobs, make_handler, policy_projection
from agentos.service import MissionService
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from tests.native_case import NativeCase
from tools.postgres_rehearsal import scoped_identity

try:
    from tests.test_service_loop import APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal
except ModuleNotFoundError:
    from test_service_loop import APPROVE_REVIEW, StubEngine, StubOracle, _git, proposal

ROOT = Path(__file__).resolve().parents[1]
SETTINGS_HTML = ROOT / "agentos" / "web" / "settings.html"

# Fields the settings page JS reads off each GET /api/v1/policy entry.
# Keep in sync with settings.html renderControl / renderRow / applyConfirmed.
RENDER_FIELDS = (
    "value",
    "default",
    "type",
    "bounds",
    "category",
    "description",
    "risk_note",
    "requires_restart",
    "safety_floor",
    "modified",
    "last_changed",
)

# The page's inline script, executed for real by the write-queue tests below
# (same node-extraction pattern as tests/test_decision_card_web.py).
SETTINGS_SCRIPT = re.search(
    r"<script>\n(.*?)\n</script>",
    SETTINGS_HTML.read_text(encoding="utf-8"), re.S).group(1)

# DOM/fetch harness the real settings script runs under in node. fetch POSTs
# return manually-resolved deferreds so tests control settle order; GETs
# auto-resolve with the current __policyData projection.
NODE_PRELUDE = r"""
const __deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};
const __posts = [];
let __policyData = {};
const __realSetTimeout = setTimeout;
var setTimeout = () => 0;
var clearTimeout = () => {};
var setInterval = () => 0;
const __el = () => ({
  innerHTML: "", textContent: "", value: "", hidden: false, open: false,
  checked: false, options: [], parentElement: null,
  matches: () => false, addEventListener: () => {},
  querySelector: () => null, querySelectorAll: () => [],
  getAttribute: () => null, focus: () => {}, select: () => {},
  blur: () => {},
});
const __elements = {};
const __errEls = {};
var document = {
  getElementById: (id) => __elements[id] || (__elements[id] = __el()),
  querySelector: (sel) => {
    const m = /^\[data-err-for="(.*)"\]$/.exec(sel);
    return m ? (__errEls[m[1]] || (__errEls[m[1]] = __el())) : null;
  },
  querySelectorAll: () => [],
  addEventListener: () => {},
  activeElement: null,
};
var window = {
  matchMedia: () => ({ matches: false, addEventListener: () => {} }),
};
var CSS = { escape: (s) => String(s) };
var csrfToken = () => "csrf";
var escapeHTML = (s) => String(s);
var fetch = (url, opts) => {
  if (opts && opts.method === "POST") {
    const d = __deferred();
    __posts.push({ url, value: JSON.parse(opts.body).value, ...d });
    return d.promise;
  }
  return Promise.resolve({
    ok: true, status: 200,
    json: async () => JSON.parse(JSON.stringify(__policyData)),
  });
};
const __flush = async () => {
  for (let i = 0; i < 40; i++) await new Promise((r) => __realSetTimeout(r, 0));
};
const __assert = (cond, msg) => {
  if (!cond) throw new Error("ASSERT: " + msg);
};
const __entry = (value, def, type) => ({
  value, default: def, type: type || "int", bounds: null,
  category: "verification", description: "", risk_note: "",
  requires_restart: false, safety_floor: false,
  modified: !Object.is(value, def), last_changed: null,
});
const __ok = (value, def, type) => ({
  ok: true, status: 200, json: async () => __entry(value, def, type),
});
const __err = (code) => ({
  ok: false, status: 422, json: async () => ({ error: code }),
});
"""

NODE_DRIVER_TAIL = r"""
})().catch((err) => {
  console.error((err && err.stack) || String(err));
  process.exit(1);
});
"""


class SettingsPageTest(NativeCase):
    """The settings page over loopback HTTP on the native store. The tests
    share one project and one server, as they shared one SQLite graph before."""

    BROWSER_LOGIN = "brian@github"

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
        root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls.state = root / "state"
        cls.state.mkdir()
        cls.repo = root / "repo"
        cls.repo.mkdir()
        _git(cls.repo, "init", "-b", "main")
        (cls.repo / "README.md").write_text("hi\n")
        _git(cls.repo, "add", "-A")
        _git(cls.repo, "-c", "user.name=t", "-c", "user.email=t@t",
             "commit", "-qm", "init")

        cls._resources.enter_context(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(cls.state)}))
        reset_store()
        cls._resources.callback(reset_store)

        scope, _reader, project, _private = scoped_identity(
            cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, scope, project)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(root / "blobs"),
            host=IdentityAdmin(cls.admin).host(scope.workspace, "settings page fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = MissionService(
            cls.graph, state_root=cls.state, persistence=persistence,
            oracle_transports={
                "stub": StubOracle("stub", [proposal() for _ in range(2)]),
                "reviewer": StubOracle("reviewer", [APPROVE_REVIEW]),
            },
            engines={"stub": StubEngine("true")},
        )
        cls.jobs = Jobs()
        # The native browser owner is the one login the host links explicitly.
        cls.graph.runtime_config = {"browser_login": cls.BROWSER_LOGIN}
        handler = make_handler(
            cls.service, cls.jobs, ts_identity=cls.BROWSER_LOGIN,
            **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls._resources.callback(cls.server.server_close)
        cls.port = cls.server.server_address[1]
        thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        thread.start()
        cls._resources.callback(thread.join)
        cls._resources.callback(cls.server.shutdown)

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh project the server never sees.
        pass

    def _request(self, path, *, method="GET", body=None, headers=None):
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}", method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={TS_LOGIN_HEADER: self.BROWSER_LOGIN, **(headers or {})},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, dict(response.headers), response.read()
        except urllib.error.HTTPError as error:
            return error.code, dict(error.headers), error.read()

    def test_settings_route_serves_200_with_csrf_cookie(self):
        status, headers, body = self._request("/settings")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn("agentos_csrf=", headers.get("Set-Cookie", ""))
        self.assertIn(b"SETTINGS", body.upper())
        self.assertIn(b"/api/v1/policy", body)

    def test_html_references_only_local_assets(self):
        html = SETTINGS_HTML.read_text(encoding="utf-8")
        # Absolute external URLs in href/src (protocol-relative or http(s)).
        external = re.findall(
            r"""(?:href|src)\s*=\s*["']((?:https?:)?//[^"']+)["']""",
            html, flags=re.I)
        self.assertEqual(external, [], f"external assets: {external}")
        # Font + any other assets must be root-relative local paths.
        for kind, url in re.findall(
                r"""(href|src)\s*=\s*["']([^"']+)["']""", html, flags=re.I):
            if url.startswith("#") or url.startswith("data:"):
                continue
            self.assertTrue(
                url.startswith("/"),
                f"{kind} asset is not local root-relative: {url}")

    def test_every_registry_category_appears_in_html(self):
        html = SETTINGS_HTML.read_text(encoding="utf-8")
        categories = {entry.category for entry in REGISTRY.values()}
        self.assertEqual(REGISTRY["claude.tool_interrupt_mode"].category, "scope")
        self.assertTrue(categories, "registry has no categories")
        missing = sorted(cat for cat in categories if cat not in html)
        self.assertEqual(
            missing, [],
            f"settings.html must name every registry category: missing {missing}")
        # Labels table is the durable contract for group rendering
        # (quoted or bare object keys).
        for cat in categories:
            self.assertRegex(
                html,
                rf"""(?:['"]{re.escape(cat)}['"]|{re.escape(cat)})\s*:""",
                f"CATEGORY_LABELS missing entry for {cat}")

    def test_render_fields_exist_in_policy_projection(self):
        """Fields settings.html reads must be present on every projection row.

        Mirrors the spirit of tests/test_render_fields.py: the UI may only
        depend on keys the server actually emits.
        """
        html = SETTINGS_HTML.read_text(encoding="utf-8")
        for field in RENDER_FIELDS:
            # Any property access / identifier occurrence the page uses.
            self.assertRegex(
                html,
                rf"""\.{re.escape(field)}\b|['"]{re.escape(field)}['"]""",
                f"settings.html does not read field {field}",
            )

        status, _, raw = self._request("/api/v1/policy")
        self.assertEqual(status, 200)
        body = json.loads(raw)
        self.assertEqual(set(body), set(REGISTRY))
        for key, entry in body.items():
            for field in RENDER_FIELDS:
                self.assertIn(field, entry, f"{key} missing {field}")

        # Same shape from the pure projection helper (no HTTP).
        projection = policy_projection(self.service)
        sample = next(iter(projection.values()))
        for field in RENDER_FIELDS:
            self.assertIn(field, sample)

    def test_system_zone_links_settings(self):
        index = (ROOT / "agentos" / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn('href="/settings"', index)
        self.assertIn("Settings", index)

    def test_settings_page_has_responsive_discovery_and_exit_controls(self):
        html = SETTINGS_HTML.read_text(encoding="utf-8")
        self.assertIn('id="policy-search"', html)
        self.assertIn('id="category-filter"', html)
        self.assertIn('id="match-status"', html)
        self.assertIn('class="cockpit-link"', html)
        self.assertIn('aria-label="Back to cockpit"', html)
        self.assertIn("function applyFilters()", html)
        self.assertIn('event.key.toLowerCase() === "k"', html)
        self.assertIn("min-height:44px", html)
        self.assertIn('focused.matches("[data-key-input]")', html)
        self.assertIn("!anyKeyBusy() && !editingPolicy", html)
        self.assertIn('aria-label="${esc(key)}"', html)
        self.assertIn('role="status" aria-live="polite"', html)
        self.assertIn("settings available", html)
        self.assertIn("showSaved(key)", html)
        self.assertIn("}, 2200)", html)
        self.assertIn("Agent OS couldn’t be reached", html)
        self.assertNotIn("cockpit unreachable", html)
        self.assertIn('grid-template-areas:"meta control" "details control"',
                      html)
        self.assertIn('grid-template-areas:"meta" "control" "details"',
                      html)
        self.assertIn('class="row-details"', html)
        self.assertIn("About this setting", html)
        self.assertIn('window.matchMedia("(max-width: 560px)")', html)
        self.assertIn("details.open = !compactSettings.matches", html)

    def test_modified_settings_offer_reset_and_errors_restore_server_truth(self):
        html = SETTINGS_HTML.read_text(encoding="utf-8")
        self.assertIn('class="reset-default"', html)
        self.assertIn('data-reset-key="${esc(key)}"', html)
        self.assertIn("Reset to default", html)
        self.assertIn("Array.isArray(value) ? [...value] : value", html)
        # Per-key write queues replaced the old global pending Set: one
        # POST in flight per key, FIFO backlog, sequence-guarded settle.
        self.assertNotIn("pending", html)
        self.assertIn("const keyStates = {};", html)
        self.assertIn('if (state.phase === "active") return;', html)
        # A stale response is discarded for display; only the newest
        # desired write may update confirmed value, DOM, and status.
        self.assertIn("if (sequence !== state.sequence) continue;", html)
        # A failed write records the error only when it is still the
        # newest desired write, and the loop continues so a queued newer
        # write for the same key still goes out.
        error_branch = html.split("if (!response.ok) {", 1)[1].split(
            "continue;", 1)[0]
        self.assertIn("sequence === state.sequence", error_branch)
        self.assertIn("errorMessage = message;", error_branch)
        # After the queue drains, the settle phase applies the confirmed
        # body or re-fetches server truth and surfaces the failure.
        settle = html.rsplit('state.phase = "idle";', 1)[1]
        self.assertIn("applyConfirmed(key, confirmedBody);", settle)
        self.assertIn("showSaved(key);", settle)
        self.assertIn("await refresh(true);", settle)
        self.assertIn("setRowError(key, errorMessage);", settle)

    def test_shared_client_module_defines_escape_and_csrf(self):
        shared = ROOT / "agentos" / "web" / "shared.js"
        self.assertTrue(shared.is_file(), "agentos/web/shared.js must exist")
        text = shared.read_text(encoding="utf-8")
        self.assertRegex(text, r"function\s+escapeHTML\s*\(")
        self.assertRegex(text, r"function\s+csrfToken\s*\(")

    def test_migrated_pages_alias_shared_helpers(self):
        """Production entry surfaces must not re-implement escape/csrf."""
        local_impl = re.compile(r"function\s+(escapeHTML|esc|csrf)\s*\(")
        for rel in (
            "agentos/web/app.js",
            "agentos/web/settings.html",
        ):
            text = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIsNone(
                local_impl.search(text),
                f"{rel} still defines a local escapeHTML/esc/csrf body",
            )
            self.assertIn("escapeHTML", text)
            self.assertIn("csrfToken", text)

    def test_entry_surfaces_load_shared_js_before_own_script(self):
        cases = (
            ("agentos/web/index.html", 'src="/app.js"'),
            ("agentos/web/settings.html", None),
        )
        for rel, own_marker in cases:
            text = (ROOT / rel).read_text(encoding="utf-8")
            shared_idx = text.find("shared.js")
            self.assertGreaterEqual(
                shared_idx, 0, f"{rel} does not load shared.js")
            if own_marker is None:
                # Inline pages: shared script tag precedes the inline <script>.
                shared_tag = text.find('<script src="/shared.js">')
                inline_script = text.find("<script>", shared_tag)
                self.assertGreaterEqual(
                    shared_tag, 0, f"{rel} missing shared.js script tag")
                self.assertGreater(
                    inline_script, shared_tag,
                    f"{rel} must load shared.js before its inline script")
            else:
                own_idx = text.find(own_marker)
                self.assertGreaterEqual(
                    own_idx, 0, f"{rel} missing {own_marker}")
                self.assertLess(
                    shared_idx, own_idx,
                    f"{rel} must load shared.js before {own_marker}")


class SettingsWriteQueueJsTests(unittest.TestCase):
    """Per-key write-queue behavior, proven against the real settings.html
    script executed under node with fetch mocked (deferred POSTs)."""

    def _run(self, driver):
        source = (NODE_PRELUDE + SETTINGS_SCRIPT + "\n(async () => {\n"
                  "  await __flush();\n" + driver + NODE_DRIVER_TAIL)
        result = subprocess.run(
            ["node", "-e", source], text=True, capture_output=True, timeout=60)
        self.assertEqual(
            result.returncode, 0,
            f"node driver failed:\n{result.stderr}\n{result.stdout}")

    def test_paid_route_switch_metadata_and_rendered_control(self):
        with tempfile.TemporaryDirectory(dir=os.environ.get("AGENTOS_STATE_ROOT")) as root:
            store = PolicyStore(Path(root) / "policy.json")
            service = mock.Mock()
            # No change history: the native read returns no policy.changed events.
            with mock.patch("agentos.server.policy_api._store", return_value=store), \
                    mock.patch("agentos.storage.node_reads.latest_policy_changes", return_value=[]):
                entry = policy_projection(service)["routing.paid_route_switch_limit_usd"]
        self.assertEqual(entry["category"], "surfaces")
        self.assertEqual(entry["type"], "float")
        self.assertEqual(entry["value"], 0.0)
        self.assertEqual(entry["default"], 0.0)
        self.assertFalse(entry["modified"])
        self.assertFalse(entry["safety_floor"])
        self.assertIn("USD", entry["description"])
        self.assertIn("0 means never", entry["description"])
        self._run("const entry = " + json.dumps(entry, allow_nan=False) + r""";
  const key = "routing.paid_route_switch_limit_usd";
  const html = renderRow(key, entry);
  __assert(html.includes(key), "setting key is visible");
  __assert(html.includes("0 means never"), "zero semantics are visible");
  __assert(html.includes('type="number"'), "uses the existing numeric control");
  __assert(html.includes('value="0"'), "control starts at zero");
  __assert(html.includes('min="0"'), "control disallows negative amounts");
  __assert(html.includes('step="any"'), "control accepts fractional USD");
  __assert(html.includes('data-reset-key="' + key + '"'), "reset is available");
""")

    def test_rapid_same_key_writes_converge_to_last_input(self):
        self._run(r"""
  entries["t.flag"] = __entry(false, false, "bool");
  postValue("t.flag", true);
  postValue("t.flag", false);
  postValue("t.flag", true);
  __assert(__posts.length === 1,
    "exactly one POST in flight per key, saw " + __posts.length);
  __assert(__posts[0].value === true, "first POST carries the first value");
  __posts[0].resolve(__ok(true, false, "bool"));
  await __flush();
  __assert(__posts.length === 2, "queued writes drain FIFO after settle");
  __assert(__posts[1].value === false, "FIFO order preserved");
  __assert(entries["t.flag"].value === true,
    "stale response must not revert the newest desired value");
  __posts[1].resolve(__ok(false, false, "bool"));
  await __flush();
  __assert(__posts.length === 3, "third queued write went out");
  __assert(entries["t.flag"].value === true,
    "an intermediate response must not clobber the newest desired value");
  __posts[2].resolve(__ok(true, false, "bool"));
  await __flush();
  __assert(entries["t.flag"].value === true, "converged to the last input");
  __assert(keyStates["t.flag"].confirmed.value === true,
    "confirmed matches the last input");
  __assert(!keyBusy("t.flag"), "key is idle once the queue drains");
""")

    def test_reset_then_edit_converges_to_edited_value(self):
        self._run(r"""
  entries["t.limit"] = __entry(42, 10, "int");
  postValue("t.limit", 10);   // reset to default
  postValue("t.limit", 7);    // immediate edit afterwards
  __assert(__posts.length === 1, "reset fires immediately");
  __assert(__posts[0].value === 10, "reset POSTs the default");
  __posts[0].resolve(__ok(10, 10, "int"));
  await __flush();
  __assert(__posts.length === 2, "queued edit goes out after the reset");
  __assert(entries["t.limit"].value === 7,
    "stale reset response must not revert the edit");
  __posts[1].resolve(__ok(7, 10, "int"));
  await __flush();
  __assert(entries["t.limit"].value === 7, "converged to the edited value");
  __assert(keyStates["t.limit"].confirmed.value === 7,
    "confirmed matches the edited value");
""")

    def test_failed_write_never_drops_a_queued_write(self):
        self._run(r"""
  entries["t.mode"] = __entry("fast", "fast", "string");
  postValue("t.mode", "guarded");
  postValue("t.mode", "fast");
  __assert(__posts.length === 1, "one POST in flight");
  __posts[0].resolve(__err("policy.type_mismatch"));
  await __flush();
  __assert(__posts.length === 2,
    "a failed write must not block or drop the queued write");
  __assert(__posts[1].value === "fast", "the later value still goes out");
  __posts[1].resolve(__ok("fast", "fast", "string"));
  await __flush();
  __assert(entries["t.mode"].value === "fast",
    "the later queued value reached the server and confirmed");
  __assert(!keyBusy("t.mode"), "key is idle after recovery");
""")

    def test_failed_newest_write_restores_server_truth_and_surfaces_error(self):
        self._run(r"""
  entries["t.mode"] = __entry("fast", "fast", "string");
  __policyData = { "t.mode": __entry("guarded", "fast", "string") };
  postValue("t.mode", "broken");
  __assert(__posts.length === 1, "write fires");
  __posts[0].resolve(__err("policy.bounds"));
  await __flush();
  __assert(entries["t.mode"].value === "guarded",
    "a failed newest write restores server truth via the recovery refresh");
  __assert(__errEls["t.mode"].textContent === "policy.bounds",
    "the failure surfaces on the key's error line");
""")

    def test_refresh_mid_write_never_reverts_active_or_queued_key(self):
        self._run(r"""
  entries["t.r"] = __entry(1, 1, "int");
  entries["t.other"] = __entry(9, 9, "int");
  __policyData = {
    "t.r": __entry(1, 1, "int"),
    "t.other": __entry(5, 5, "int"),
  };
  postValue("t.r", 2);
  postValue("t.r", 3);
  await refresh(true);  // periodic refresh landing mid-write
  __assert(entries["t.r"].value === 3,
    "refresh must not revert a key with an active and queued write");
  __assert(entries["t.other"].value === 5,
    "idle keys still follow server truth");
  __posts[0].resolve(__ok(2, 1, "int"));
  await __flush();
  __assert(entries["t.r"].value === 3,
    "stale in-flight response must not revert the queued newest value");
  __posts[1].resolve(__ok(3, 1, "int"));
  await __flush();
  __assert(entries["t.r"].value === 3, "converged to the newest write");
""")

    def test_cross_key_writes_are_independent(self):
        self._run(r"""
  entries["t.a"] = __entry(false, false, "bool");
  entries["t.b"] = __entry(false, false, "bool");
  postValue("t.a", true);
  postValue("t.b", true);
  __assert(__posts.length === 2,
    "a second key writes immediately, never blocked by the first key");
  __assert(__posts[0].url === "/api/v1/policy/t.a", "first POST is t.a");
  __assert(__posts[1].url === "/api/v1/policy/t.b", "second POST is t.b");
  // Settling out of order across keys is fine: each key has its own queue.
  __posts[1].resolve(__ok(true, false, "bool"));
  await __flush();
  __assert(entries["t.b"].value === true, "t.b confirmed independently");
  __assert(keyBusy("t.a"), "t.a still in flight on its own queue");
  __posts[0].resolve(__ok(true, false, "bool"));
  await __flush();
  __assert(entries["t.a"].value === true, "t.a confirmed independently");
  __assert(!keyBusy("t.a") && !keyBusy("t.b"), "both keys idle");
""")


if __name__ == "__main__":
    unittest.main()
