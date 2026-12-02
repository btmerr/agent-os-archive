from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentos.ids import content_digest
from agentos.mission import mission_digest
from agentos.roles import (RolePresetError, list_role_presets,
                           load_role_presets, mission_execution_role,
                           resolve_role, snapshot_role)
from agentos.service import MissionService


class RolesTest(unittest.TestCase):
    def test_packaged_presets_are_complete_unique_and_digested(self):
        presets = load_role_presets()
        self.assertEqual({p.id for p in presets}, {
            "implementer", "reviewer", "docs-upkeep", "infosec", "compliance"})
        self.assertEqual(len(presets), len({p.id for p in presets}))
        for preset in presets:
            raw = preset.to_dict(); digest = raw.pop("digest")
            self.assertEqual(digest, content_digest(raw))
            self.assertTrue(all(raw.values()))

    def test_selection_defaults_and_rejects_review_role(self):
        self.assertEqual(resolve_role().id, "implementer")
        self.assertEqual(resolve_role("docs-upkeep").phase, "execution")
        with self.assertRaisesRegex(RolePresetError, "roles.execution_forbidden"):
            resolve_role("reviewer")
        with self.assertRaisesRegex(RolePresetError, "roles.unknown"):
            resolve_role("missing")

    def test_listing_is_configuration_derived(self):
        self.assertEqual([item["id"] for item in list_role_presets(phase="execution")],
                         ["implementer", "docs-upkeep", "infosec", "compliance"])

    def test_loader_rejects_duplicate_ids(self):
        entries = []
        for item in list_role_presets():
            item = dict(item); item.pop("digest"); entries.append(item)
        entries.append(dict(entries[0]))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "roles.json"
            path.write_text(json.dumps({"schema_version": 1, "presets": entries}),
                            encoding="utf-8")
            with self.assertRaisesRegex(RolePresetError, "roles.id_duplicate"):
                load_role_presets(path)

    def test_snapshot_binds_digest_and_legacy_default_does_not_mutate(self):
        legacy = {"goal": "g"}
        specialized = {**legacy, "execution_role": snapshot_role("infosec")}
        self.assertNotEqual(mission_digest(legacy), mission_digest(specialized))
        self.assertEqual(mission_execution_role(legacy)["id"], "implementer")
        self.assertEqual(legacy, {"goal": "g"})

    def test_execution_prompt_uses_snapshot(self):
        service = object.__new__(MissionService)
        payload = {"goal": "goal", "outcome": "outcome",
                   "included_scope": ["in"], "excluded_scope": ["out"],
                   "writable_paths": ["docs"], "success_criteria": ["works"],
                   "verification_commands": [["python3", "-V"]],
                   "execution_role": snapshot_role("docs-upkeep")}
        execution = service._executor_prompt(payload, "branch")
        self.assertIn(payload["execution_role"]["instructions"], execution)


if __name__ == "__main__":
    unittest.main()
