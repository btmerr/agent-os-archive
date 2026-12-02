"""Host-only planning-interview proof: the real Seatbelt dry-run cases.

These cases execute the planning verification dry run under the real
macOS Seatbelt containment profile, which cannot run inside contained
verification (a nested sandbox_apply is refused). The PR1208 classifier
predeclares this module in NON_HERMETIC_MODULES and refuses contained
scheduling, so the deploy gate carries it uncontained through the
canonical host lane. Every portable planning case stays in
tests/test_planning_interview.py.
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


# `python3 -m unittest tests.<module>` does not put tests/ on the path
# the way discovery does; sibling helpers must import either way.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from agentos.oracle.verification_dry_run import verification_dry_run
from tests.support import git
from tests.test_planning_interview import toy_repo


class PlanningInterviewHostTest(unittest.TestCase):
    """The real-Seatbelt verification-dry-run cases, host execution only."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def _toy_repo(self, passing=True):
        """A committed toy repo with a README-declared verification command."""
        return toy_repo(Path(self.tmp.name), passing=passing)

    @unittest.skipUnless(sys.platform == 'darwin', 'Apple developer tools')
    def test_dry_run_supports_make_without_allowing_candidate_writes_or_network(self):
        root, repository = self._toy_repo()
        (root / 'Makefile').write_text(
            'verify:\n\t/usr/bin/git --version\n\t/usr/bin/make --version\n'
            '\tif touch forbidden-write; then exit 1; fi\n')
        git(root, 'add', 'Makefile')
        git(root, '-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'make proof')
        repository['canonical_verification'] = {'argv': ['make', 'verify']}
        observed_profiles = []
        from agentos.runner.verify import _containment_profile
        def profile(**kwargs):
            observed_profiles.append(kwargs)
            return _containment_profile(**kwargs)
        with mock.patch('agentos.runner.verify._containment_profile', side_effect=profile):
            result = verification_dry_run(root, repository)
        self.assertEqual(result['verdict'], 'pass', result)
        self.assertFalse(observed_profiles[0]['network'])
        self.assertTrue(observed_profiles[0]['runtime_read_roots'])
        self.assertFalse((root / 'forbidden-write').exists())
        self.assertEqual(git(root, 'status', '--porcelain'), '')

    @unittest.skipUnless(
        sys.platform == "darwin" and Path("/usr/bin/sandbox-exec").is_file(),
        "seatbelt containment is a macOS host fact")
    def test_dry_run_really_runs_under_seatbelt_on_this_host(self):
        root, repository = self._toy_repo(passing=True)
        passed = verification_dry_run(root, repository)
        self.assertEqual((passed["verdict"], passed["exit_code"]), ("pass", 0),
                         passed)
        root, repository = self._toy_repo(passing=False)
        failed = verification_dry_run(root, repository)
        self.assertEqual(failed["verdict"], "fail", failed)
        self.assertIn("test_it", failed["tail"])


if __name__ == "__main__":
    unittest.main()
