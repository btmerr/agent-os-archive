"""Hermetic, fixture-driven capability-manifest compiler proof."""

from copy import deepcopy
import json
from pathlib import Path
import unittest

from agentos.capability_manifest import (
    CAPABILITY_DIMENSIONS,
    PLACEMENTS,
    compile_capability_manifest,
    evaluate_launch,
)
from agentos.ids import canonical_json
from agentos.mission import AUTHORITY_ENVELOPE_DIMENSIONS


FIXTURES = json.loads((
    Path(__file__).parent / "fixtures" / "capability_manifest" / "cases.json"
).read_text())
EXPECTED_CASE_IDS = {
    "seatbelt_no_network", "seatbelt_hostname",
    "fly_hostname_package_install", "owned_linux_hostname",
    "xcode_hostname", "owned_linux_explicit_credentials",
    "fly_external_mutation", "ambient_identity_refused",
    "xcode_hard_read_scope_refused",
}


def _envelope(case):
    envelope = deepcopy(FIXTURES["base_envelope"])
    envelope.update(deepcopy(case.get("authority", {})))
    return envelope


def _compile(case, envelope=None):
    return compile_capability_manifest(
        envelope or _envelope(case), case["placement"], case["network"],
        FIXTURES["resource_profile"])


def _capability(manifest, dimension):
    return next(item for item in manifest["capabilities"]
                if item["dimension"] == dimension)


def _reverse_mappings(value):
    if isinstance(value, dict):
        return {key: _reverse_mappings(item)
                for key, item in reversed(list(value.items()))}
    if isinstance(value, list):
        return [_reverse_mappings(item) for item in value]
    return value


class CapabilityManifestFixtureTest(unittest.TestCase):
    def test_every_fixture_reports_its_expected_capability_and_launch_verdict(self):
        seen = set()
        for case in FIXTURES["cases"]:
            with self.subTest(case=case["id"]):
                seen.add(case["id"])
                manifest = _compile(case)
                expected = case["expect"]
                capability = _capability(manifest, expected["dimension"])
                verdict = evaluate_launch(manifest)
                self.assertEqual(capability["enforcement_class"],
                                 expected["enforcement_class"])
                self.assertEqual(verdict["verdict"], expected["verdict"])
                if expected.get("mechanism_contains"):
                    self.assertIn(expected["mechanism_contains"],
                                  capability["enforcing_mechanism"])
                if expected.get("advisory"):
                    self.assertIn(expected["advisory"],
                                  verdict["advisory_dimensions"])
                if expected.get("refusal"):
                    refusal = next(item for item in verdict["refusals"]
                                   if item["dimension"] == expected["refusal"])
                    self.assertEqual(refusal["placement"], case["placement"])
                    self.assertTrue(refusal["missing_mechanism"])
        self.assertEqual(seen, EXPECTED_CASE_IDS)

    def test_manifest_has_exactly_one_record_for_every_authority_dimension(self):
        case = FIXTURES["cases"][0]
        dimensions = [item["dimension"] for item in _compile(case)["capabilities"]]
        self.assertEqual(tuple(dimensions), CAPABILITY_DIMENSIONS)
        self.assertEqual(tuple(dimensions[:-1]), AUTHORITY_ENVELOPE_DIMENSIONS)
        self.assertEqual(len(dimensions), len(set(dimensions)))
        for capability in _compile(case)["capabilities"]:
            self.assertEqual(
                set(capability),
                {"dimension", "granted_scope", "requested_guarantee",
                 "enforcement_class", "enforcing_mechanism", "rationale"})

    def test_key_order_does_not_change_canonical_json_or_digest(self):
        case = FIXTURES["cases"][5]
        envelope = _envelope(case)
        first = _compile(case, envelope)
        second = _compile(case, _reverse_mappings(envelope))
        self.assertEqual(first["canonical_json"].encode("utf-8"),
                         second["canonical_json"].encode("utf-8"))
        self.assertEqual(first["manifest_digest"], second["manifest_digest"])
        self.assertEqual(canonical_json({
            key: value for key, value in first.items()
            if key not in ("canonical_json", "manifest_digest")
        }), first["canonical_json"])

    def test_hostname_is_advisory_and_literals_are_mechanical_everywhere(self):
        for placement in PLACEMENTS:
            for destination, expected, mechanism in (
                    ("api.example.test:443", "advisory", None),
                    ("192.0.2.9:443", "mechanical", "rules"),
                    ("localhost:8080", "mechanical", "rules")):
                with self.subTest(placement=placement, destination=destination):
                    envelope = deepcopy(FIXTURES["base_envelope"])
                    envelope["network_destinations"] = {
                        "granted": {"allowed": [destination]},
                        "enforced": expected == "mechanical",
                        "rationale": "test destination",
                    }
                    capability = _capability(compile_capability_manifest(
                        envelope, placement, True, FIXTURES["resource_profile"]),
                        "network_destinations")
                    self.assertEqual(capability["enforcement_class"], expected)
                    if mechanism:
                        self.assertIn(mechanism,
                                      capability["enforcing_mechanism"])
                    else:
                        self.assertIsNone(capability["enforcing_mechanism"])

    def test_hard_guarantees_are_never_rewritten_as_advisory_requests(self):
        for case in FIXTURES["cases"]:
            envelope = _envelope(case)
            capabilities = {
                item["dimension"]: item for item in _compile(case)["capabilities"]}
            for dimension, entry in envelope.items():
                if entry["enforced"] is True:
                    self.assertEqual(capabilities[dimension]["requested_guarantee"],
                                     "hard", (case["id"], dimension))

    def test_ambient_identity_is_not_emitted_as_a_credential_reference(self):
        case = next(item for item in FIXTURES["cases"]
                    if item["id"] == "ambient_identity_refused")
        manifest = _compile(case)
        credential = _capability(manifest, "credentials_identity")
        self.assertEqual(credential["granted_scope"], {"references": []})
        self.assertEqual(credential["enforcement_class"], "unsupported")
        self.assertFalse(evaluate_launch(manifest)["admitted"])

    def test_hard_read_scope_names_xcode_placement_and_missing_mechanism(self):
        case = next(item for item in FIXTURES["cases"]
                    if item["id"] == "xcode_hard_read_scope_refused")
        manifest = _compile(case)
        readable = _capability(manifest, "readable_data")
        refusal = next(item for item in evaluate_launch(manifest)["refusals"]
                       if item["dimension"] == "readable_data")
        self.assertEqual(readable["requested_guarantee"], "hard")
        self.assertEqual(readable["enforcement_class"], "advisory")
        self.assertIsNone(readable["enforcing_mechanism"])
        self.assertEqual(refusal["placement"], "owned_macos_xcode_host")
        self.assertEqual(refusal["missing_mechanism"],
                         "mechanical readable_data enforcement")

    def test_goal_and_outcome_prose_are_not_compiler_inputs(self):
        case = FIXTURES["cases"][0]
        payload = {
            "goal": "first goal", "outcome": "first outcome",
            "authority_envelope": _envelope(case), "network": case["network"],
            "limits": FIXTURES["resource_profile"],
        }
        first = compile_capability_manifest(
            payload["authority_envelope"], case["placement"],
            payload["network"], payload["limits"])
        payload["goal"] = "completely different words"
        payload["outcome"] = "also different"
        second = compile_capability_manifest(
            payload["authority_envelope"], case["placement"],
            payload["network"], payload["limits"])
        self.assertEqual(first["manifest_digest"], second["manifest_digest"])


if __name__ == "__main__":
    unittest.main()

