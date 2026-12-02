"""Approval-time warning for deploy-context proofs a spec cannot update.

tools/*_proof.py and tools/*_checks.py run only at the deploy-context gate,
outside the mission sandbox. verification_preflight names each such proof
whose own source directly imports a writable agentos/ module, so the author
can put the proof in writable_paths instead of failing the pre-landing
gate. These tests use a small fixture repository per case: no git, no state
root, no network — the check is pure static source inspection.
"""

import tempfile
import unittest
from pathlib import Path

from agentos.verification_preflight import preflight_verification

MODULE = "agentos/widget.py"
PROOF = "tools/widget_proof.py"
CHECKS = "tools/widget_checks.py"


def codes(findings, severity=None):
    return [finding["code"] for finding in findings
            if severity is None or finding["severity"] == severity]


class DeployContextProofScopeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Path(self.tmp.name)
        (self.repo / "agentos").mkdir()
        (self.repo / "agentos" / "widget.py").write_text("VALUE = 1\n")
        (self.repo / "agentos" / "other.py").write_text("OTHER = 2\n")
        (self.repo / "tools").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def _write(self, path, text):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)

    def _findings(self, paths):
        return preflight_verification(
            [], writable_paths=paths, repo_root=self.repo.as_posix())

    def test_importing_proof_warns_and_names_proof_and_module(self):
        self._write(PROOF, "from agentos.widget import VALUE\n")
        findings = self._findings([MODULE])
        self.assertEqual(codes(findings), ["deploy_context_proof_out_of_scope"])
        self.assertEqual(findings[0]["severity"], "warning")
        self.assertEqual(codes(findings, "blocking"), [])
        self.assertIn(f"`{PROOF}`", findings[0]["message"])
        self.assertIn(f"`{MODULE}`", findings[0]["message"])
        self.assertIn("writable_paths", findings[0]["message"])

    def test_import_forms_all_match(self):
        self._write(PROOF, "import agentos.widget\n")
        self.assertEqual(
            codes(self._findings([MODULE])),
            ["deploy_context_proof_out_of_scope"])
        self._write(PROOF, "from agentos import widget\n")
        self.assertEqual(
            codes(self._findings([MODULE])),
            ["deploy_context_proof_out_of_scope"])

    def test_checks_file_is_a_deploy_context_proof(self):
        self._write(CHECKS, "import agentos.widget\n")
        findings = self._findings([MODULE])
        self.assertEqual(codes(findings), ["deploy_context_proof_out_of_scope"])
        self.assertIn(f"`{CHECKS}`", findings[0]["message"])

    def test_writable_proof_produces_no_warning(self):
        self._write(PROOF, "import agentos.widget\n")
        self.assertEqual(self._findings([MODULE, PROOF]), [])

    def test_unrelated_proof_and_module_produce_no_warning(self):
        self._write(PROOF, "import agentos.other\n")
        self.assertEqual(self._findings([MODULE]), [])
        self._write(PROOF, "VALUE = 'agentos.widget'  # mention, not import\n")
        self.assertEqual(self._findings([MODULE]), [])

    def test_no_tools_proofs_produces_no_warning(self):
        self.assertEqual(self._findings([MODULE]), [])

    def test_non_module_writable_paths_produce_no_warning(self):
        self._write(PROOF, "import agentos.widget\n")
        self.assertEqual(self._findings(["agentos/", "docs/note.md"]), [])

    def test_uninspectable_repository_produces_no_warning(self):
        # Selection must never block submission: a tools path that is not a
        # directory (or any other inspection failure) yields silence.
        (self.repo / "tools").rmdir()
        self._write("tools", "not a directory\n")
        self.assertEqual(self._findings([MODULE]), [])

    def test_missing_repository_produces_no_warning(self):
        findings = preflight_verification(
            [], writable_paths=[MODULE],
            repo_root=(self.repo / "absent").as_posix())
        self.assertEqual(findings, [])


if __name__ == "__main__":
    unittest.main()
