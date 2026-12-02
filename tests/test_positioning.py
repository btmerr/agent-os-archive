"""Public copy must not claim unsupported security or certification."""

import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

BANNED = (
    "tamper-proof", "auditor-grade", "certified", "compliance-ready",
    "fully isolated", "unhackable",
)


class PositioningTest(unittest.TestCase):
    def test_public_copy_rejects_security_overclaims(self):
        for path in (
            "docs/POSITIONING.md", "README.md", "agentos/web/index.html",
            "agentos/web/manifest.webmanifest", "pyproject.toml",
        ):
            surface = (REPO_ROOT / path).read_text().lower()
            for term in BANNED:
                with self.subTest(path=path, term=term):
                    self.assertNotIn(term, surface)
