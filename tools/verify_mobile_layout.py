#!/usr/bin/env python3
"""Rendered containment proof: python3 tools/verify_mobile_layout.py.

Uses the same Playwright dependency as verify_work_browser.py. No service,
credentials, screenshots, or network access is needed.
"""

from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1]
CSS = (ROOT / "agentos/web/style.css").read_text()
CONTENT = """
<div><main><section class="card">
<div class="title">{long}</div>
<div class="engine-mixer">
 <label>Planning<select><option>{long}</option></select></label>
 <label>Execution<select><option>{long}</option></select></label>
 <label>Review<select><option>{long}</option></select></label>
</div>
<div class="mix-error">{long}</div>
</section></main></div>
""".format(long="A-long-provider-model-and-repository-name-" * 12)


def assert_contained(page, css):
    page.set_content('<meta name="viewport" content="width=device-width">'
                     + "<style>" + css + "</style>" + CONTENT)
    layout = page.evaluate("""() => ({
        width: document.documentElement.clientWidth,
        scroll: document.documentElement.scrollWidth,
        boxes: [...document.querySelectorAll('.engine-mixer, .engine-mixer select')]
          .map(node => {
            const box = node.getBoundingClientRect();
            return {left: box.left, right: box.right, height: box.height};
          })
    })""")
    if layout["scroll"] > layout["width"] + 1:
        raise AssertionError(f"horizontal overflow: {layout}")
    for box in layout["boxes"]:
        if box["left"] < -1 or box["right"] > layout["width"] + 1:
            raise AssertionError(f"control outside viewport: {layout}")
        minimum = 44 if layout["width"] <= 640 else 36
        if box["height"] < minimum:
            raise AssertionError(f"touch target below {minimum}px: {box}")


class MobileLayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright
        cls.runtime = sync_playwright().start()
        cls.browser = cls.runtime.chromium.launch()
        cls.addClassCleanup(cls.runtime.stop)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        self.page = self.browser.new_page(viewport={"width": 390, "height": 844})
        self.page.route("**/*", lambda route: route.abort())
        self.addCleanup(self.page.close)

    def test_long_content_is_contained_at_compact_and_desktop_widths(self):
        for width in (320, 390, 1440):
            with self.subTest(width=width):
                self.page.set_viewport_size({"width": width, "height": 844})
                assert_contained(self.page, CSS)

    def test_equivalent_css_formatting_is_accepted(self):
        assert_contained(self.page, CSS.replace(
            "grid-template-columns:1fr", "grid-template-columns: 1fr"))

    def test_later_rule_that_breaks_containment_is_detected(self):
        with self.assertRaisesRegex(AssertionError, "overflow|outside"):
            assert_contained(self.page, CSS +
                             ".engine-mixer { min-width: 2000px !important; }")


if __name__ == "__main__":
    unittest.main()
