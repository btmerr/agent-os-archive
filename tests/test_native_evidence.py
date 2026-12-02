"""Every native storage module must be provable on PostgreSQL.

After the 2026-09-10 cutover the runtime is `agentos/storage`, but 141 test
modules still build the SQLite graph. A storage module whose only gate
evidence is such a test can change without any native proof running. This
contract closes that gap at the accounting level: each storage module needs
native evidence the focused planner can select, either declared or reached by
a registered disposable proof's imports.
"""

import json
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]
STORAGE = ROOT / "agentos" / "storage"
IMPORTS = re.compile(
    r"from \.(\w+) import|from \. import ([\w, ]+)|from agentos\.storage\.(\w+) import"
    r"|from agentos\.storage import ([\w, ]+)|agentos\.storage\.(\w+)\b")


def storage_imports(text, names):
    found = set()
    for match in IMPORTS.finditer(text):
        for group in match.groups():
            if group:
                found.update(part.strip() for part in group.split(",") if part.strip())
    return found & names


class NativeEvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from agentos.release_checks import SAFETY_CHECKS, SUPPORT_CHECKS

        cls.modules = json.loads((ROOT / "agentos/architecture_modules.json").read_text())["modules"]
        manifest = json.loads((ROOT / "tests/gate_manifest.json").read_text())
        cls.registered = set(manifest["disposable_command_proofs"])
        cls.declared = {}
        for entry in cls.modules:
            path = entry.get("path", "")
            focused = entry.get("focused_test_modules")
            checks = set(focused) if isinstance(focused, list) else set()
            checks |= set(SAFETY_CHECKS.get(path, ())) | set(SUPPORT_CHECKS.get(path, ()))
            cls.declared[path] = checks
        cls.native_tests = {p.stem for p in (ROOT / "tests").glob("test_*.py")
                            if "tests.native_case import" in p.read_text(encoding="utf-8")}
        names = {p.stem for p in STORAGE.glob("*.py")}
        cls.storage_deps = {p.stem: storage_imports(p.read_text(encoding="utf-8"), names)
                            for p in STORAGE.glob("*.py")}
        tools = {p: p.read_text(encoding="utf-8") for p in (ROOT / "tools").glob("postgres_*.py")}
        # A registered proof, or a checks/cases module a registered proof imports.
        proof_sources = {p for p in tools if f"tools/{p.name}" in cls.registered}
        for path in tools:
            if any(path.stem in tools[other] for other in list(proof_sources) if other != path):
                proof_sources.add(path)
        cls.reached = set()
        for path in proof_sources:
            cls.reached |= storage_imports(tools[path], names)
        cls.reached_one_hop = {name for name, deps in cls.storage_deps.items()
                               if any(user in cls.reached for user, d in cls.storage_deps.items() if name in d)}

    def native_check(self, check):
        if check.startswith("tools/postgres_"):
            return check in self.registered and (ROOT / check).is_file()
        return check.split(".")[0] in self.native_tests

    def test_every_storage_module_has_native_evidence(self):
        gaps = []
        for entry in self.modules:
            path = entry.get("path", "")
            if not path.startswith("agentos/storage/") or not path.endswith(".py"):
                continue
            name = Path(path).stem
            if any(self.native_check(check) for check in self.declared[path]):
                continue
            if name in self.reached or name in self.reached_one_hop:
                continue
            gaps.append(path)
        self.assertEqual(gaps, [], "storage modules without native evidence; declare a registered "
                         "tools/postgres_* proof or a tests/native_case.py module in SUPPORT_CHECKS "
                         "or focused_test_modules: " + ", ".join(gaps))

    def test_declared_native_checks_exist_and_are_registered(self):
        from agentos.release_checks import SAFETY_CHECKS, SUPPORT_CHECKS

        broken = []
        for table in (SAFETY_CHECKS, SUPPORT_CHECKS):
            for path, checks in table.items():
                for check in checks:
                    if check.startswith("tools/postgres_") and not self.native_check(check):
                        broken.append(f"{path} -> {check}")
        self.assertEqual(broken, [], "native checks must exist and be registered in "
                         "tests/gate_manifest.json disposable_command_proofs: " + ", ".join(broken))

    def test_native_unittest_modules_are_registered_lanes(self):
        lanes = json.loads((ROOT / "tests/gate_manifest.json").read_text())["canonical_lanes"]
        registered = {module for lane in lanes for module in lane}
        missing = sorted(self.native_tests - registered)
        self.assertEqual(missing, [], "native unittest modules must be registered in a canonical lane: "
                         + ", ".join(missing))


if __name__ == "__main__":
    unittest.main()
