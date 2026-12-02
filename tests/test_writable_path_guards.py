"""writable_paths glob rejection: an authoring error caught at approval.

overseer.path_allowed only ever does an exact match or a directory-prefix
match; it never expands `*` or `?`. A spec whose writable_paths entry
contains a glob character therefore can never be matched by anything the
mission writes — that is an authoring error, not a runtime one, and
preflight_verification refuses it mechanically before a run is ever spent.

check_live's landing check (LandingCheckTest) judges where each changed
path really lands, from synthetic stats carrying a `landing` map.

Hermetic: exercises preflight_verification with no `repo_root`, so none of
the Git- or filesystem-backed checks run and there is no
agentos.runner.process import anywhere in this module's closure.
"""

from __future__ import annotations

import unittest

from agentos import overseer
from agentos.verification_preflight import preflight_verification


def codes(findings, severity=None):
    return [f["code"] for f in findings
            if severity is None or f["severity"] == severity]


class GlobWritablePathTest(unittest.TestCase):
    def test_star_glob_blocks_and_names_the_entry(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web/*"])
        self.assertEqual(codes(findings, "blocking"), ["glob_writable_path"])
        self.assertIn("agentos/web/*", findings[0]["message"])

    def test_question_mark_glob_blocks(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web/file?.js"])
        self.assertEqual(codes(findings, "blocking"), ["glob_writable_path"])
        self.assertIn("agentos/web/file?.js", findings[0]["message"])

    def test_finding_names_the_exact_or_prefix_contract(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web/*"])
        message = findings[0]["message"]
        self.assertIn("exact", message)
        self.assertIn("directory prefix", message)
        self.assertIn("glob", message)

    def test_trailing_slash_directory_prefix_passes(self):
        # Trailing "/" is the conventional bare-directory-prefix spelling
        # used throughout this repository's specs (e.g. "apps/ios/") and
        # overseer.path_allowed strips it before matching, so it is not
        # a glob hazard on its own.
        findings = preflight_verification(
            [], writable_paths=["agentos/web/"])
        self.assertEqual(codes(findings, "blocking"), [])

    def test_exact_file_path_passes(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web/app.js"])
        self.assertEqual(findings, [])

    def test_bare_directory_prefix_passes(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web"])
        self.assertEqual(findings, [])

    def test_only_the_glob_entry_among_several_is_named(self):
        findings = preflight_verification(
            [], writable_paths=["agentos/web/app.js", "tests/test_feature.py",
                                 "agentos/web/*.js"])
        self.assertEqual(codes(findings, "blocking"), ["glob_writable_path"])
        self.assertIn("agentos/web/*.js", findings[0]["message"])


if __name__ == "__main__":
    unittest.main()


class WholeRepoGrantTest(unittest.TestCase):
    """A spec-declared "." writable path grants the whole repository —
    benchmark cells (Software Quality Bench) rely on it because a foreign
    repo's fix may land anywhere and regression protection comes from the
    hidden tests, not path fences."""

    def test_dot_grants_any_path(self):
        self.assertTrue(overseer.path_allowed("config/blocking.go", ["."]))
        self.assertTrue(overseer.path_allowed("deep/nested/file.rs", ["./"]))

    def test_dot_does_not_leak_into_ordinary_prefixes(self):
        self.assertFalse(overseer.path_allowed("config/blocking.go", ["docs"]))
        self.assertFalse(overseer.path_allowed("config.go", ["config"]))


class LandingCheckTest(unittest.TestCase):
    """check_live judges where each changed path really lands when the stats
    carry a `landing` map; stats without one keep the lexical check."""

    MISSION = {"writable_paths": ["agentos/web"]}

    def live(self, files, landing=None, writable=None):
        stats = {"files": list(files), "lines_added": 1, "lines_removed": 0}
        if landing is not None:
            stats["landing"] = landing
        mission = (self.MISSION if writable is None
                   else {"writable_paths": writable})
        return overseer.check_live(mission=mission, stats=stats)

    def assert_denied(self, check, reason):
        self.assertFalse(check.ok)
        self.assertTrue(check.hard_violation)
        self.assertEqual(check.reasons, [reason])

    def test_in_scope_landing_passes(self):
        check = self.live(["agentos/web/app.js"],
                          {"agentos/web/app.js": "agentos/web/app.js"})
        self.assertTrue(check.ok)
        self.assertFalse(check.hard_violation)

    def test_landing_on_a_repository_file_outside_scope_is_an_escape(self):
        self.assert_denied(
            self.live(["agentos/web/app.js"],
                      {"agentos/web/app.js": "agentos/service.py"}),
            "writable_paths.escape:agentos/web/app.js")

    def test_landing_outside_the_root_is_an_escape(self):
        for target in ("../outside.py", "/outside/absolute.py"):
            for writable in (["agentos/web"], ["."]):
                with self.subTest(target=target, writable=writable):
                    self.assert_denied(
                        self.live(["agentos/web/app.js"],
                                  {"agentos/web/app.js": target}, writable),
                        "writable_paths.escape:agentos/web/app.js")

    def test_null_landing_is_unresolved(self):
        self.assert_denied(
            self.live(["agentos/web/app.js"], {"agentos/web/app.js": None}),
            "writable_paths.unresolved:agentos/web/app.js")

    def test_missing_landing_entry_is_unresolved(self):
        self.assert_denied(
            self.live(["agentos/web/app.js", "agentos/web/new.js"],
                      {"agentos/web/app.js": "agentos/web/app.js"}),
            "writable_paths.unresolved:agentos/web/new.js")

    def test_tool_pollution_landing_follows_the_existing_rule(self):
        check = self.live(["agentos/web/uv.lock"],
                          {"agentos/web/uv.lock": "uv.lock"})
        self.assertTrue(check.ok)

    def test_stats_without_landing_keep_the_lexical_check(self):
        self.assertTrue(self.live(["agentos/web/app.js"]).ok)
        self.assert_denied(
            self.live(["agentos/service.py"]),
            "writable_paths.violation:agentos/service.py")
