"""Product-front-door smoke tests over the real static-route contract.

Characterization: on checkout 1608491 (before #593), AssetClosureTest fails
with ``Unroutable asset /shared.js referenced by agentos/web/index.html``.
The same closure passes on current main.
"""

from __future__ import annotations

import json
import posixpath
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

from agentos.server import (
    WEB_ROOT,
    _AUTH_BROWSER,
    _GET_ROUTES,
    _match_route_pattern,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
#: Pages the isolated passkey server (agentos/governance_http.py) serves under
#: /auth with its own asset table; the main site never routes them, and
#: tests/test_governance_http.py proves their closure (8fb30795, 2026-09-30).
ISOLATED_PAGES = frozenset({"governance-auth.html"})


def _main_site_pages():
    return sorted(page for page in WEB_ROOT.glob("*.html")
                  if page.name not in ISOLATED_PAGES)


MIME_PREFIXES = {
    ".css": "text/css",
    ".html": "text/html",
    ".js": "text/javascript",
    ".png": "image/",
    ".webmanifest": "application/manifest+json",
    ".woff2": "font/",
}
CSS_FONT_URL = re.compile(
    r"url\(\s*(['\"]?)(/fonts/[^'\")\s]+)\1\s*\)")
MODULE_IMPORT = re.compile(
    r"^[ \t]*import\b(?:[^;]*?\bfrom[ \t\r\n]+)?"
    r"['\"](\./[^'\"]+\.js)['\"]",
    re.MULTILINE,
)


class _AssetParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.urls: set[str] = set()

    def handle_starttag(self, tag: str, attrs) -> None:
        values = dict(attrs)
        if tag == "script" and values.get("src"):
            self.urls.add(values["src"])
        if tag != "link" or not values.get("href"):
            return
        rels = set((values.get("rel") or "").lower().split())
        if rels & {"stylesheet", "manifest"} or any(
                rel == "icon" or rel.endswith("-icon") for rel in rels):
            self.urls.add(values["href"])


def _local_url(value: str) -> str:
    parsed = urlsplit(value)
    if parsed.scheme or parsed.netloc:
        return value
    return parsed.path


def _page_name(path: Path) -> str:
    return path.relative_to(REPO_ROOT).as_posix()


def _asset_closure(pages) -> dict[str, set[str]]:
    """Return asset URL -> referencing HTML names, including dependencies."""
    references: dict[str, set[str]] = {}

    def add(url: str, page_names: set[str]) -> bool:
        url = _local_url(url)
        previous = references.setdefault(url, set())
        changed = not page_names.issubset(previous)
        previous.update(page_names)
        return changed

    for page in pages:
        source = page.read_text(encoding="utf-8")
        parser = _AssetParser()
        parser.feed(source)
        page_names = {_page_name(page)}
        for url in parser.urls:
            add(url, page_names)
        for _quote, url in CSS_FONT_URL.findall(source):
            add(url, page_names)

    pending = list(references)
    while pending:
        asset = pending.pop()
        path = WEB_ROOT / asset.lstrip("/")
        if not path.is_file():
            continue
        discovered: set[str] = set()
        if path.suffix not in {".css", ".js", ".webmanifest"}:
            continue
        source = path.read_text(encoding="utf-8")
        if path.suffix == ".css":
            discovered.update(url for _quote, url in CSS_FONT_URL.findall(source))
        elif path.suffix == ".js":
            for relative in MODULE_IMPORT.findall(source):
                discovered.add(posixpath.normpath(posixpath.join(
                    posixpath.dirname(asset), relative)))
        elif path.suffix == ".webmanifest":
            manifest = json.loads(source)
            discovered.update(
                icon["src"] for icon in manifest.get("icons", ())
                if isinstance(icon, dict) and icon.get("src"))
        for url in discovered:
            if add(url, references[asset]):
                pending.append(_local_url(url))
    return references


def _route_matches(url: str, routes):
    matches = []
    for method, pattern, handler, auth in routes:
        if method != "GET" or auth != _AUTH_BROWSER:
            continue
        matched, match = _match_route_pattern(pattern, url)
        if matched:
            matches.append((handler, match))
    return matches


class _SendFileProbe:
    command = "GET"

    def __init__(self) -> None:
        self.calls = []

    def _send_file(self, name: str, content_type: str, **kwargs) -> None:
        self.calls.append((name, content_type))


class AssetClosureTest(unittest.TestCase):
    def _assert_routable(self, closure, routes=_GET_ROUTES) -> None:
        for url in sorted(closure):
            page = sorted(closure[url])[0]
            matches = _route_matches(url, routes)
            if not matches:
                self.fail(f"Unroutable asset {url} referenced by {page}")
            self.assertEqual(
                len(matches), 1,
                f"Asset {url} referenced by {page} matches {len(matches)} GET routes",
            )
            handler, match = matches[0]
            request = _SendFileProbe()
            handler(request, None, urlsplit(url), match)
            self.assertEqual(
                len(request.calls), 1,
                f"Asset route {url} referenced by {page} did not send one file",
            )
            name, content_type = request.calls[0]
            target = (WEB_ROOT / name).resolve()
            try:
                target.relative_to(WEB_ROOT.resolve())
            except ValueError:
                self.fail(f"Asset route {url} escapes the web root via {name}")
            self.assertTrue(
                target.is_file(),
                f"Asset {url} referenced by {page} targets missing file {name}",
            )
            expected = MIME_PREFIXES.get(Path(url).suffix)
            self.assertIsNotNone(expected, f"No sane MIME contract for asset {url}")
            self.assertTrue(
                content_type.startswith(expected),
                f"Asset {url} referenced by {page} has MIME {content_type}, expected {expected}",
            )

    def test_every_html_asset_resolves_through_real_get_routes(self):
        self._assert_routable(_asset_closure(_main_site_pages()))

    def test_missing_shared_route_names_asset_and_referencing_page(self):
        routes = []
        for method, pattern, handler, auth in _GET_ROUTES:
            if (getattr(pattern, "pattern", None)
                    == r"/(?:app|brain|graph-time-lapse|pulse|shared|work)\.js"):
                pattern = re.compile(
                    r"/(?:app|brain|graph-time-lapse|pulse|work)\.js")
            routes.append((method, pattern, handler, auth))
        closure = _asset_closure([WEB_ROOT / "index.html"])
        with self.assertRaisesRegex(
                AssertionError,
                r"Unroutable asset /shared\.js referenced by agentos/web/index\.html"):
            self._assert_routable(closure, routes)


if __name__ == "__main__":
    unittest.main()
