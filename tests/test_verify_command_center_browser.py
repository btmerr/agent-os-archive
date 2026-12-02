import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest import mock

from tools import verify_command_center_browser as proof


class _PlaywrightContext:
    def __init__(self, playwright):
        self.playwright = playwright

    def __enter__(self):
        return self.playwright

    def __exit__(self, *_):
        return False


class BrowserProofTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.out = Path(self.temp.name) / "published"
        self.preflight_patcher = mock.patch.object(
            proof, "static_preflight",
            return_value=({"static": True}, "css", "js"))
        self.patches = (
            mock.patch.object(proof, "OUT", self.out),
            self.preflight_patcher,
            mock.patch.object(proof, "discover_browser",
                              return_value=Path("/browser")),
            mock.patch.object(proof, "load_playwright",
                              return_value=object()),
        )
        for patcher in self.patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def _runtime():
        return [{"viewport": "1440x900"}, {"viewport": "390x844"}]

    def _complete_capture(self, output_dir, *_):
        runtime = self._runtime()
        for name in proof.DECLARED_SCREENSHOTS:
            (output_dir / name).write_bytes(b"current playwright screenshot")
        observations = {
            "capture_mode": "playwright",
            "runtime": runtime,
            "screenshots": list(proof.DECLARED_SCREENSHOTS),
        }
        (output_dir / "observations.json").write_text(json.dumps(observations))
        return runtime

    def test_complete_current_playwright_run_is_the_only_success(self):
        with mock.patch.object(proof, "run_playwright_proof",
                               side_effect=self._complete_capture):
            self.assertEqual(proof.main(), 0)
        self.assertEqual(
            sorted(path.name for path in self.out.iterdir()),
            sorted((*proof.DECLARED_SCREENSHOTS, "observations.json")),
        )

    def test_discovery_and_import_fail_closed(self):
        for target in ("discover_browser", "load_playwright"):
            with self.subTest(target=target), mock.patch.object(
                    proof, target, side_effect=RuntimeError(target)):
                with self.assertRaises(RuntimeError):
                    proof.main()
                self.assertFalse(self.out.exists())

    def test_launch_failure_produces_no_evidence(self):
        playwright = mock.Mock()
        playwright.chromium.launch.side_effect = RuntimeError("launch failed")
        server = mock.Mock(server_port=4747)
        with mock.patch.object(proof, "ThreadingHTTPServer", return_value=server):
            with self.assertRaisesRegex(RuntimeError, "launch failed"):
                proof.run_playwright_proof(
                    Path(self.temp.name) / "launch", Path("/browser"),
                    lambda: _PlaywrightContext(playwright), {}, "", "")
        self.assertFalse((Path(self.temp.name) / "launch" / "observations.json").exists())

    def test_page_execution_failure_produces_no_evidence(self):
        page = mock.Mock()
        page.goto.side_effect = RuntimeError("page execution failed")
        context = mock.Mock()
        context.new_page.return_value = page
        browser = mock.Mock()
        browser.new_context.return_value = context
        playwright = mock.Mock()
        playwright.chromium.launch.return_value = browser
        server = mock.Mock(server_port=4747)
        with mock.patch.object(proof, "ThreadingHTTPServer", return_value=server):
            with self.assertRaisesRegex(RuntimeError, "page execution failed"):
                proof.run_playwright_proof(
                    Path(self.temp.name) / "execution", Path("/browser"),
                    lambda: _PlaywrightContext(playwright), {}, "", "")
        self.assertFalse((Path(self.temp.name) / "execution" / "observations.json").exists())

    def test_stale_published_output_cannot_satisfy_failed_run(self):
        self.out.mkdir()
        for name in (*proof.DECLARED_SCREENSHOTS, "observations.json"):
            (self.out / name).write_bytes(b"stale")
        with mock.patch.object(proof, "run_playwright_proof",
                               side_effect=RuntimeError("execution failed")):
            with self.assertRaisesRegex(RuntimeError, "execution failed"):
                proof.main()
        self.assertTrue(all((self.out / name).read_bytes() == b"stale"
                            for name in (*proof.DECLARED_SCREENSHOTS,
                                         "observations.json")))

    def test_empty_runtime_and_missing_artifact_fail(self):
        def empty_runtime(output_dir, *_):
            for name in proof.DECLARED_SCREENSHOTS:
                (output_dir / name).write_bytes(b"screenshot")
            return []

        with mock.patch.object(proof, "run_playwright_proof",
                               side_effect=empty_runtime):
            with self.assertRaisesRegex(RuntimeError, "observations"):
                proof.main()
        original = proof.DECLARED_SCREENSHOTS

        def missing_capture(output_dir, *_):
            runtime = self._runtime()
            for name in original:
                (output_dir / name).write_bytes(b"screenshot")
            return runtime

        with mock.patch.object(proof, "run_playwright_proof",
                               side_effect=missing_capture):
            with mock.patch.object(
                    proof, "DECLARED_SCREENSHOTS", original + ("missing.png",)):
                with self.assertRaisesRegex(RuntimeError, "screenshot set"):
                    proof.main()
        self.assertFalse(self.out.exists())

    def test_static_preflight_fails_before_browser_discovery(self):
        source_root = proof.ROOT
        fixture_root = Path(self.temp.name) / "static"
        fixture_web = fixture_root / "agentos" / "web"
        fixture_web.mkdir(parents=True)
        for name in ("style.css", "app.js", "graph-time-lapse.js", "index.html"):
            shutil.copyfile(source_root / "agentos" / "web" / name,
                            fixture_web / name)
        shutil.copyfile(source_root / "agentos" / "server.py",
                        fixture_root / "agentos" / "server.py")
        app = fixture_web / "app.js"
        app.write_text(app.read_text().replace("COMPACT_BREAKPOINT = 1000",
                                               "COMPACT_BREAKPOINT = 999"))
        self.preflight_patcher.stop()
        with mock.patch.object(proof, "ROOT", fixture_root), \
                mock.patch.object(proof, "WEB", fixture_web), \
                mock.patch.object(proof, "discover_browser") as discover:
            with self.assertRaisesRegex(RuntimeError, "preflight failed"):
                proof.main()
            discover.assert_not_called()

    def test_no_non_playwright_capture_authority_remains(self):
        source = Path(proof.__file__).read_text()
        self.assertNotIn("from PIL", source)
        self.assertNotIn("chromium-cli", source)
        self.assertNotIn("source_proof", source)
        manifest = json.loads(
            (Path(proof.__file__).resolve().parents[1] / "tests"
             / "gate_manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(
            sum(name == "test_verify_command_center_browser"
                for lane in manifest["canonical_lanes"] for name in lane),
            1,
        )


class InterruptionsInlineFixturesTest(unittest.TestCase):
    """The four inline scoreboard fixtures: no separate fixture file, no
    live clock, and internally consistent with agentos.scoreboard's
    interruptions_summary() contract."""

    def test_four_required_states_are_present(self):
        self.assertEqual(
            set(proof.INTERRUPTIONS_STATES),
            {"empty", "unclassified", "delivery-failure", "populated"})

    def test_every_fixture_carries_fourteen_complete_utc_days(self):
        for state, block in proof.INTERRUPTIONS_STATES.items():
            with self.subTest(state=state):
                self.assertEqual(block["window_days"], 14)
                self.assertEqual(len(block["days"]), 14)
                self.assertEqual(
                    len({day["date"] for day in block["days"]}), 14)
                self.assertTrue(
                    all(day["blocked_reference"] == 2 for day in block["days"]))

    def test_empty_fixture_has_no_activity(self):
        self.assertTrue(proof.INTERRUPTIONS_EMPTY["empty"])
        totals = proof.INTERRUPTIONS_EMPTY["totals"]
        self.assertEqual(totals["blocked_episodes"], 0)
        self.assertEqual(totals["needs_you_episodes"], 0)
        self.assertEqual(totals["delivery_failures"], 0)
        self.assertEqual(totals["unclassified_successes"], 0)

    def test_unclassified_fixture_never_inflates_an_episode(self):
        totals = proof.INTERRUPTIONS_UNCLASSIFIED["totals"]
        self.assertFalse(proof.INTERRUPTIONS_UNCLASSIFIED["empty"])
        self.assertGreater(totals["unclassified_successes"], 0)
        self.assertEqual(totals["blocked_episodes"], 0)
        self.assertEqual(totals["needs_you_episodes"], 0)

    def test_delivery_failure_fixture_never_counts_as_an_episode(self):
        totals = proof.INTERRUPTIONS_DELIVERY_FAILURE["totals"]
        self.assertFalse(proof.INTERRUPTIONS_DELIVERY_FAILURE["empty"])
        self.assertGreater(totals["delivery_failures"], 0)
        self.assertEqual(totals["blocked_episodes"], 0)
        self.assertEqual(totals["needs_you_episodes"], 0)

    def test_populated_fixture_has_both_delivery_phases(self):
        block = proof.INTERRUPTIONS_POPULATED
        self.assertFalse(block["empty"])
        self.assertIn("immediate", block["by_phase"])
        self.assertIn("batch", block["by_phase"])
        self.assertGreater(block["totals"]["blocked_episodes"], 0)
        self.assertGreater(block["totals"]["needs_you_episodes"], 0)
        self.assertGreater(block["totals"]["delivery_failures"], 0)
        self.assertGreater(block["totals"]["unclassified_successes"], 0)


class InterruptionsViewportContractTest(unittest.TestCase):
    def test_three_required_viewports(self):
        self.assertEqual(
            proof.INTERRUPTIONS_VIEWPORTS,
            ((1440, 1024), (768, 1024), (390, 844)))


class InterruptionsProductionAssetTest(unittest.TestCase):
    """Bind the inline fixtures and viewport proof to the real production
    app.js/style.css assets — never a separate snapshot or fixture file."""

    def test_app_js_and_style_css_carry_the_interruptions_projection(self):
        js = (proof.WEB / "app.js").read_text()
        css = (proof.WEB / "style.css").read_text()
        for marker in ("renderInterruptions", "score-interruptions",
                       "score-interruptions-heading", "interruptions-table",
                       "score-interruptions-totals", "score-interruptions-phase"):
            self.assertIn(marker, js)
        for marker in (".score-interruptions", ".interruptions-table"):
            self.assertIn(marker, css)

    def test_app_js_and_style_css_carry_the_autonomy_block(self):
        js = (proof.WEB / "app.js").read_text()
        css = (proof.WEB / "style.css").read_text()
        for marker in ("renderAutonomy", "score-autonomy", "score-autonomy-heading",
                       "autonomy-table", "score-autonomy-notes",
                       "missions_merged_zero_touch", "idea_to_live", "nightly_full_gate",
                       "automatic_merge_rearms", "exec_machine_minutes", "estimated_usd"):
            self.assertIn(marker, js)
        for marker in (".score-autonomy", ".autonomy-table"):
            self.assertIn(marker, css)
        # The block renders beside the engine table and on the empty page.
        self.assertEqual(js.count("renderAutonomy(report.autonomy)"), 2)

    def test_static_preflight_checks_the_autonomy_block(self):
        source = Path(proof.__file__).read_text()
        self.assertIn('"autonomy_projection"', source)

    def test_static_preflight_checks_the_interruptions_projection(self):
        source = Path(proof.__file__).read_text()
        self.assertIn('"interruptions_projection"', source)

    def test_observations_bind_the_interruptions_runtime(self):
        source = Path(proof.__file__).read_text()
        self.assertIn(
            "interruptions_runtime = run_interruptions_proof(browser, url)",
            source)
        self.assertIn('"interruptions_runtime": interruptions_runtime', source)
        self.assertIn('"interruptions_viewports"', source)
        self.assertIn(
            '"interruptions_states": list(INTERRUPTIONS_STATES)', source)


def _interruptions_totals_text(block: dict) -> str:
    """Mirror app.js's renderInterruptions() totals line, in Python, so the
    fake page's rendered text matches what the real DOM would show."""
    totals = block["totals"]
    sends = totals["sends_per_episode"]
    ratio = lambda value: "—" if value is None else str(value)
    return (
        f"Totals: BLOCKED {totals['blocked_episodes']} episodes against a "
        f"reference of {totals['blocked_reference_window']} "
        f"({totals['blocked_reference_per_day']}/day) · "
        f"NEEDS-YOU {totals['needs_you_episodes']} episodes · "
        f"sends per episode — BLOCKED {ratio(sends['blocked'])} · "
        f"NEEDS-YOU {ratio(sends['needs_you'])} · "
        f"overall {ratio(sends['overall'])} · "
        f"delivery failures {totals['delivery_failures']} · "
        f"unclassified successes {totals['unclassified_successes']}"
    )


class _FakeLocator:
    def __init__(self, *, count=0, text="", overflow_ok=True):
        self._count = count
        self._text = text
        self._overflow_ok = overflow_ok

    def count(self):
        return self._count

    def wait_for(self, timeout=None):
        if self._count == 0:
            raise TimeoutError("locator did not attach")

    def click(self):
        return None

    def inner_text(self):
        return self._text

    def evaluate(self, script):
        return self._overflow_ok


class _FakePage:
    """A minimal DOM double driven by whatever fixture block
    ``run_interruptions_proof`` routes through ``page.route`` — the block
    is recovered from the route handler's own bound defaults, exactly as
    Playwright would recover it from a real fetch, so this stays a
    behavioral proof of the production selectors/text rather than a stub."""

    def __init__(self, width):
        self.width = width
        self.route_patterns = []
        self.clicked_selectors = []
        self.block = None
        self.loading = False

    def on(self, event, handler):
        pass

    def route(self, pattern, handler):
        self.route_patterns.append(pattern)
        self.block = handler.__defaults__[-1]

    def goto(self, url, wait_until=None):
        pass

    def locator(self, selector, has_text=None):
        if selector in ('nav [data-view="system"]:visible',
                        '[data-command-view="system"]:visible'):
            self.clicked_selectors.append(selector)
            return _FakeLocator(count=1)
        if selector == "#scoreboard" and has_text == "Loading scoreboard":
            return _FakeLocator(count=1 if self.loading else 0)
        if selector == "#scoreboard .score-interruptions":
            return _FakeLocator(count=1)
        if selector == "#score-interruptions-heading":
            return _FakeLocator(count=1 if has_text == "Interruptions" else 0)
        if selector == "#scoreboard .interruptions-table tbody tr":
            return _FakeLocator(count=len(self.block["days"]))
        if selector == "#scoreboard .burn-state":
            return _FakeLocator(count=1 if self.block["empty"] else 0)
        if selector == "#scoreboard .score-interruptions-totals":
            return _FakeLocator(
                count=1, text=_interruptions_totals_text(self.block))
        if selector == "#scoreboard .score-interruptions-phase":
            return _FakeLocator(count=1 if self.block["by_phase"] else 0)
        if selector == "#scoreboard":
            return _FakeLocator(count=1, overflow_ok=True)
        raise AssertionError(
            f"unexpected locator: {selector!r} has_text={has_text!r}")


class _FakeContext:
    def __init__(self, page):
        self.page = page
        self.closed = False

    def new_page(self):
        return self.page

    def close(self):
        self.closed = True


class _FakeBrowser:
    page_class = _FakePage

    def __init__(self):
        self.contexts = []

    def new_context(self, viewport=None, reduced_motion=None):
        context = _FakeContext(self.page_class(viewport["width"]))
        self.contexts.append(context)
        return context


class _BrokenDayCountPage(_FakePage):
    def locator(self, selector, has_text=None):
        if selector == "#scoreboard .interruptions-table tbody tr":
            return _FakeLocator(count=13)
        return super().locator(selector, has_text=has_text)


class _BrokenBrowser(_FakeBrowser):
    page_class = _BrokenDayCountPage


class RunInterruptionsProofTest(unittest.TestCase):
    def test_exercises_every_viewport_and_state_combination(self):
        browser = _FakeBrowser()
        results = proof.run_interruptions_proof(browser, "http://fixture/")
        expected = len(proof.INTERRUPTIONS_VIEWPORTS) * len(proof.INTERRUPTIONS_STATES)
        self.assertEqual(len(results), expected)
        self.assertEqual(len(browser.contexts), expected)
        self.assertTrue(all(context.closed for context in browser.contexts))
        self.assertTrue(all(
            context.page.route_patterns == ["**/api/v1/scoreboard"]
            for context in browser.contexts))

    def test_every_viewport_uses_the_current_system_destination(self):
        browser = _FakeBrowser()
        proof.run_interruptions_proof(browser, "http://fixture/")
        states = len(proof.INTERRUPTIONS_STATES)
        desktop_page = browser.contexts[0].page
        self.assertEqual(desktop_page.width, 1440)
        self.assertEqual(
            desktop_page.clicked_selectors,
            ['[data-command-view="system"]:visible'])
        compact_page = browser.contexts[states].page
        self.assertEqual(compact_page.width, 768)
        self.assertEqual(
            compact_page.clicked_selectors,
            ['[data-command-view="system"]:visible'])

    def test_fails_closed_when_a_day_bucket_is_missing(self):
        browser = _BrokenBrowser()
        with self.assertRaisesRegex(
                RuntimeError, "interruptions runtime proof failed"):
            proof.run_interruptions_proof(browser, "http://fixture/")


if __name__ == "__main__":
    unittest.main()
