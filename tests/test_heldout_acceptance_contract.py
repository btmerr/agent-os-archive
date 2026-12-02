"""Hermetic approval contract for references to private acceptance bundles,
and the planner's private store for the bundles those references name."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agentos.mission import (
    HELDOUT_ACCEPTANCE_FAILURE_POLICY, MissionError, check_approval,
    compile_mission_obligations, mission_digest, validate_mission_payload,
)
from agentos.mission_contract import (
    MissionRejection, ParsedMission, parse_mission_payload,
    serialize_mission_payload,
)
from agentos.oracle.planner import Planner
from agentos.oracle.transport import OracleError
from agentos.paths import STATE_ROOT_ENV
from agentos.protected_acceptance import (
    HELDOUT_STORE, HeldoutBundleError, HeldoutBundleStore,
)


def mission():
    """An in-memory Mission with no role files or repository lookup needed."""
    choice = {"executor": "codex", "planning_effort": "medium",
              "reviewer_tier": "standard"}
    payload = {
        "goal": "validate private acceptance references",
        "outcome": "approval binds the declared references",
        "included_scope": ["Mission contract"], "excluded_scope": [],
        "writable_paths": ["tests/test_example.py"],
        "repository": {"root": "/nonexistent/repository", "base_branch": "main",
                       "base_commit": "a" * 40},
        "verification_commands": [["python3", "-m", "unittest", "tests.test_example"]],
        "network": False, "engine": "codex",
        "limits": {"timeout_seconds": 60, "max_files": 1, "max_diff_lines": 20},
        "delivery": {"title": "Acceptance contract", "base_branch": "main"},
        "success_criteria": ["references are bound"],
        "routing": {"risk_tier": "low", "size": "small-code",
                    "recommended": dict(choice), "selected": dict(choice),
                    "overrides": {key: False for key in choice}},
        "engine_mix": {"planning": "codex", "execution": "codex",
                       "execution_mode": "auto", "execution_fallback_reason": None,
                       "review": None, "review_mode": "auto"},
    }
    compile_mission_obligations(payload)
    return payload


def declaration():
    return {"id": "private-regression", "bundle_digest": "sha256:" + "b" * 64,
            "commands": [["python3", "-m", "unittest", "private_tests.test_acceptance"]]}


class HeldoutAcceptanceContractTest(unittest.TestCase):
    def assert_rejected(self, declarations, problem="invalid:heldout_acceptance"):
        payload = mission()
        payload["heldout_acceptance"] = declarations
        before = copy.deepcopy(payload)
        self.assertIn(problem, validate_mission_payload(payload))
        self.assertEqual(payload, before)
        parsed = parse_mission_payload(payload)
        self.assertIsInstance(parsed, MissionRejection)
        self.assertIn(problem, parsed.problems)

    def test_valid_references_survive_validation_and_contract_round_trip(self):
        first = declaration()
        first["commands"].append(["private-check", "--case", "edge case"])
        second = {**declaration(), "id": "another-case", "failure_policy": "advisory"}
        payload = mission()
        payload["heldout_acceptance"] = [first, second]
        before = copy.deepcopy(payload)
        digest = mission_digest(payload)
        self.assertEqual(validate_mission_payload(payload), [])
        parsed = parse_mission_payload(payload)
        self.assertIsInstance(parsed, ParsedMission)
        self.assertEqual(serialize_mission_payload(parsed), before)
        self.assertEqual(parsed.contract.values["heldout_acceptance"][0]["id"], first["id"])
        self.assertEqual(parsed.contract.mission_digest, digest)
        self.assertEqual(payload, before)
        check_approval(payload, approved_digest=digest, approved_base_commit="a" * 40)

    def test_reference_changes_invalidate_approval(self):
        payload = mission()
        payload["heldout_acceptance"] = [declaration()]
        approved = mission_digest(payload)
        changes = {
            "id": "different-case", "bundle_digest": "sha256:" + "c" * 64,
            "commands": [["python3", "-m", "unittest", "private_tests.test_other"]],
        }
        for field, value in changes.items():
            with self.subTest(field=field):
                changed = copy.deepcopy(payload)
                changed["heldout_acceptance"][0][field] = value
                self.assertEqual(validate_mission_payload(changed), [])
                self.assertNotEqual(mission_digest(changed), approved)
                with self.assertRaises(MissionError) as caught:
                    check_approval(changed, approved_digest=approved,
                                   approved_base_commit="a" * 40)
                self.assertEqual(caught.exception.code, "approval.digest_mismatch")
        removed = copy.deepcopy(payload)
        removed.pop("heldout_acceptance")
        self.assertNotEqual(mission_digest(removed), approved)

    def test_malformed_declaration_shapes_are_rejected(self):
        entry = declaration()
        cases = [None, False, 1, "private", {}, [None], [[]], ["private"]]
        cases += [[{key: value for key, value in entry.items() if key != missing}]
                  for missing in entry]
        cases += [[{**entry, "id": value}]
                  for value in (None, False, 3, [], {}, "", "  ", " padded", "bad\0id")]
        for value in cases:
            with self.subTest(value=value):
                self.assert_rejected(value)
        # The typed reader accepts frozen tuple views by converting to JSON
        # lists; the raw payload validator requires an actual list.
        payload = mission()
        payload["heldout_acceptance"] = ()
        self.assertIn("invalid:heldout_acceptance", validate_mission_payload(payload))

    def test_bundle_digest_must_be_canonical_sha256(self):
        for value in (None, False, 42, [], {}, "", "b" * 64,
                      "sha256:" + "B" * 64, "sha256:" + "g" * 64,
                      "sha256:" + "b" * 63, "sha256:" + "b" * 65,
                      "sha512:" + "b" * 64, "sha256:" + "b" * 64 + "\n"):
            with self.subTest(digest=value):
                self.assert_rejected([{**declaration(), "bundle_digest": value}])

    def test_commands_must_be_nonempty_lists_of_argv_strings(self):
        for value in (None, False, {}, (), [], "python3 private.py", [None],
                      [[]], [()], ["python3 private.py"], [[None]], [[False]],
                      [[42]], [[{}]], [[[]]], [[""]], [["  "]], [["bad\0arg"]],
                      [["python3"], []], [["python3", {"body": "assert False"}]]):
            with self.subTest(commands=value):
                self.assert_rejected([{**declaration(), "commands": value}])

    def test_duplicate_ids_rejected_even_when_bundle_and_commands_differ(self):
        first = declaration()
        second = {**first, "bundle_digest": "sha256:" + "d" * 64,
                  "commands": [["another-private-check"]]}
        for entries in ([first, first], [first, second]):
            with self.subTest(entries=entries):
                self.assert_rejected(entries, "duplicate:heldout_acceptance")

    def test_only_references_and_advisory_failure_policy_are_allowed(self):
        self.assertEqual(HELDOUT_ACCEPTANCE_FAILURE_POLICY, "advisory")
        for field in ("body", "test_body", "tests", "source", "bundle", "contents",
                      "bundle_path", "bundle_url", "blocking", "required", "on_failure"):
            with self.subTest(field=field):
                self.assert_rejected([{**declaration(), field: "assert False"}])
        for value in (None, True, False, {}, [], "", "blocking", "block", "required"):
            with self.subTest(policy=value):
                self.assert_rejected([{**declaration(), "failure_policy": value}])

    def test_omitted_and_empty_declarations_preserve_existing_payload_and_digest(self):
        for empty in (False, True):
            with self.subTest(empty=empty):
                payload = mission()
                if empty:
                    payload["heldout_acceptance"] = []
                before = copy.deepcopy(payload)
                canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"),
                                       ensure_ascii=False).encode("utf-8")
                expected = "sha256:" + hashlib.sha256(canonical).hexdigest()
                self.assertEqual(validate_mission_payload(payload), [])
                self.assertEqual(payload, before)
                self.assertEqual(mission_digest(payload), expected)
                parsed = parse_mission_payload(payload)
                self.assertIsInstance(parsed, ParsedMission)
                self.assertEqual(serialize_mission_payload(parsed), before)
                self.assertEqual(parsed.contract.mission_digest, expected)

    def test_validation_never_reads_or_runs_private_bundles(self):
        payload = mission()
        payload["heldout_acceptance"] = [declaration()]
        before = copy.deepcopy(payload)
        # No bundle exists. File, network and process access fail immediately;
        # the real Mission validation and obligation checks still run.
        for target in ("builtins.open", "io.open", "socket.socket", "subprocess.Popen"):
            self.enterContext(mock.patch(target, side_effect=AssertionError(target)))
        self.assertEqual(validate_mission_payload(payload), [])
        self.assertEqual(payload, before)



SECRET_BODY = "def test_hidden_edge():\n    assert parse('  x ') == 'x'  # held-out-marker\n"
OTHER_BODY = "HELPER_SENTINEL = 'held-out-helper'\n"


def heldout_files():
    return [{"path": "private_tests/test_acceptance.py", "body": SECRET_BODY},
            {"path": "private_tests/helpers.py", "body": OTHER_BODY}]


def heldout_entry(**changes):
    return {"id": "private-regression", "files": heldout_files(),
            "commands": [["python3", "-m", "unittest", "private_tests.test_acceptance"]],
            **changes}


class HeldoutStoreFixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        base = Path(temporary.name).resolve()
        self.state_root, self.repository = base / "state", base / "repository"
        self.state_root.mkdir()
        self.repository.mkdir()
        self.enterContext(mock.patch.dict(os.environ, {STATE_ROOT_ENV: str(self.state_root)}))
        self.store_root = self.state_root / HELDOUT_STORE

    def store(self):
        return HeldoutBundleStore(self.state_root, repository=self.repository)

    def conversation(self):
        return SimpleNamespace(payload={
            "engine": "claude",
            "repository": {"root": str(self.repository), "slug": "foreign/repo",
                           "base_branch": "main", "base_commit": "a" * 40},
            "available_execution_engines": ["claude", "codex"],
        })

    def proposal(self, **mission_changes):
        mission_body = {
            "goal": "fix parsing", "outcome": "parsing trims input",
            "included_scope": ["parser"], "excluded_scope": ["other"],
            "writable_paths": ["agentos/parser.py"],
            "verification_commands": [["python3", "-m", "unittest", "tests.test_parser"]],
            "network": False,
            "limits": {"timeout_seconds": 900, "max_files": 2, "max_diff_lines": 100},
            "delivery": {"title": "fix parsing"}, "success_criteria": ["parser trims"],
            "size_judgment": "small-code", "executor": None,
            "planning_effort": None, "reviewer_tier": None,
            **mission_changes,
        }
        return {"kind": "proposal", "text": "ready", "mission": mission_body}

    def plan(self, **mission_changes):
        return Planner._canonical_mission(
            None, self.conversation(), self.proposal(**mission_changes))

    def stored_names(self):
        return sorted(p.name for p in self.store_root.iterdir()) if self.store_root.exists() else []


class PlannerHeldoutAcceptanceTest(HeldoutStoreFixture):
    def test_planning_stores_bundles_and_keeps_only_declarations(self):
        second = heldout_entry(id="second-case", files=[
            {"path": "private_tests/test_second.py", "body": "assert 'second-marker'\n"}],
            commands=[["python3", "private_tests/test_second.py"]])
        proposal = self.proposal(heldout_acceptance=[heldout_entry(), second])
        before = copy.deepcopy(proposal)
        mission = Planner._canonical_mission(None, self.conversation(), proposal)
        self.assertEqual(proposal, before)
        declarations = mission["heldout_acceptance"]
        self.assertEqual([d["id"] for d in declarations], ["private-regression", "second-case"])
        for declaration in declarations:
            self.assertEqual(set(declaration), {"id", "bundle_digest", "commands"})
        self.assertEqual(declarations[0]["commands"], heldout_entry()["commands"])
        self.assertEqual(validate_mission_payload(mission), [])
        text = json.dumps(mission, ensure_ascii=False)
        for marker in ("held-out-marker", "held-out-helper", "second-marker", "def test_hidden_edge"):
            self.assertNotIn(marker, text)
        store = self.store()
        self.assertEqual(store.load(declarations[0]), heldout_files())
        self.assertEqual(store.load(declarations[1]), second["files"])
        self.assertEqual(self.stored_names(), sorted(
            d["bundle_digest"].removeprefix("sha256:") + ".json" for d in declarations))

    def test_null_heldout_acceptance_matches_an_omitted_field(self):
        omitted = self.plan()
        null = self.plan(heldout_acceptance=None)
        self.assertNotIn("heldout_acceptance", null)
        self.assertEqual(null, omitted)
        self.assertEqual(mission_digest(null), mission_digest(omitted))
        self.assertEqual(self.stored_names(), [])

    def test_unsafe_entries_are_refused_before_any_mission(self):
        cases = {
            "absolute path": ([heldout_entry(files=[{"path": "/etc/test_x.py", "body": SECRET_BODY}])],
                              "heldout_acceptance.invalid_path"),
            "parent segment": ([heldout_entry(files=[{"path": "tests/../../x.py", "body": SECRET_BODY}])],
                               "heldout_acceptance.invalid_path"),
            "git segment": ([heldout_entry(files=[{"path": ".git/hooks/pre-commit", "body": SECRET_BODY}])],
                            "heldout_acceptance.invalid_path"),
            "nested git segment": ([heldout_entry(files=[{"path": "sub/.GIT/config", "body": SECRET_BODY}])],
                                   "heldout_acceptance.invalid_path"),
            "empty body": ([heldout_entry(files=[{"path": "private_tests/test_x.py", "body": ""}])],
                           "heldout_acceptance.empty_body"),
            "blank body": ([heldout_entry(files=[{"path": "private_tests/test_x.py", "body": " \n"}])],
                           "heldout_acceptance.empty_body"),
            "duplicate id": ([heldout_entry(), heldout_entry(files=[
                {"path": "private_tests/test_y.py", "body": "assert True\n"}])],
                "heldout_acceptance.duplicate_id"),
            "empty commands": ([heldout_entry(commands=[])], "heldout_acceptance.empty_commands"),
            "empty argv": ([heldout_entry(commands=[[]])], "heldout_acceptance.invalid_entry"),
            "no files": ([heldout_entry(files=[])], "heldout_acceptance.empty_bundle"),
            "duplicate path": ([heldout_entry(files=heldout_files() + heldout_files()[:1])],
                               "heldout_acceptance.duplicate_path"),
            "extra key": ([heldout_entry(blocking=True)], "heldout_acceptance.invalid_entry"),
            "not a list": (heldout_entry(), "heldout_acceptance.invalid_entry"),
        }
        for name, (entries, code) in cases.items():
            with self.subTest(case=name):
                # A valid bundle earlier in the list is not stored either.
                prefix = [heldout_entry(id="valid-first")] if isinstance(entries, list) else []
                with self.assertRaises(OracleError) as caught:
                    self.plan(heldout_acceptance=prefix + entries if prefix else entries)
                self.assertEqual(caught.exception.code, "oracle.proposal_incomplete")
                self.assertTrue(any(str(p).startswith(code) for p in caught.exception.detail),
                                caught.exception.detail)
                self.assertEqual(self.stored_names(), [])

    def test_store_inside_the_repository_is_refused(self):
        self.repository = self.state_root
        with self.assertRaises(OracleError) as caught:
            self.plan(heldout_acceptance=[heldout_entry()])
        self.assertEqual(caught.exception.code, "heldout_acceptance.store_exposed")
        self.assertEqual(self.stored_names(), [])

    def test_recorded_declarations_pass_through_only_when_retained(self):
        mission = self.plan(heldout_acceptance=[heldout_entry()])
        declarations = mission["heldout_acceptance"]
        again = self.plan(heldout_acceptance=copy.deepcopy(declarations))
        self.assertEqual(again["heldout_acceptance"], declarations)
        unknown = [{**declarations[0], "bundle_digest": "sha256:" + "e" * 64}]
        with self.assertRaises(OracleError) as caught:
            self.plan(heldout_acceptance=unknown)
        self.assertEqual(caught.exception.code, "heldout_acceptance.bundle_missing")


class HeldoutBundleStoreTest(HeldoutStoreFixture):
    def retained(self):
        digest = self.store().retain(heldout_files())
        return digest, self.store_root / (digest.removeprefix("sha256:") + ".json")

    def assert_refused(self, code, declaration):
        with self.assertRaises(HeldoutBundleError) as caught:
            self.store().load(declaration)
        self.assertEqual(caught.exception.code, code)

    def test_bundle_is_a_private_digest_named_file_outside_the_repository(self):
        digest, path = self.retained()
        self.assertRegex(digest, r"^sha256:[0-9a-f]{64}$")
        self.assertEqual(path.parent, self.state_root / HELDOUT_STORE)
        self.assertFalse(path.resolve().is_relative_to(self.repository))
        observed = os.lstat(path)
        self.assertTrue(stat.S_ISREG(observed.st_mode))
        self.assertEqual(stat.S_IMODE(observed.st_mode), 0o600)
        self.assertEqual("sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(), digest)
        mtime = observed.st_mtime_ns
        self.assertEqual(self.store().retain(copy.deepcopy(heldout_files())), digest)
        self.assertEqual(os.lstat(path).st_mtime_ns, mtime)
        self.assertEqual(self.stored_names(), [path.name])
        self.assertNotEqual(self.store().retain(heldout_files()[:1]), digest)

    def test_load_returns_the_exact_files(self):
        digest, _ = self.retained()
        self.assertEqual(self.store().load({**declaration(), "bundle_digest": digest}),
                         heldout_files())

    def test_modified_missing_symlinked_or_wrong_mode_bundles_are_refused(self):
        digest, path = self.retained()
        reference = {**declaration(), "bundle_digest": digest}
        original = path.read_bytes()

        path.write_bytes(original.replace(b"held-out-marker", b"weakened-check!"))
        self.assert_refused("heldout_acceptance.bundle_modified", reference)
        path.write_bytes(original)
        self.assertEqual(self.store().load(reference), heldout_files())

        os.chmod(path, 0o644)
        self.assert_refused("heldout_acceptance.bundle_mode", reference)
        os.chmod(path, 0o600)

        target = path.with_name("elsewhere.json")
        path.rename(target)
        self.assert_refused("heldout_acceptance.bundle_missing", reference)
        path.symlink_to(target)
        self.assert_refused("heldout_acceptance.bundle_symlink", reference)
        path.unlink()
        target.rename(path)
        self.assertEqual(self.store().load(reference), heldout_files())

        self.assert_refused("heldout_acceptance.invalid_reference",
                            {**reference, "bundle_digest": "../" + digest})

    def test_store_rooted_inside_the_repository_is_refused(self):
        with self.assertRaises(HeldoutBundleError) as caught:
            HeldoutBundleStore(self.repository / "state", repository=self.repository)
        self.assertEqual(caught.exception.code, "heldout_acceptance.store_exposed")


if __name__ == "__main__":
    unittest.main()
