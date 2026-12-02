"""Every changed artifact has an exact, independently verifiable before/after
content identity, and binary or large generated content cannot be verified,
reviewed, or delivered without explicit bounded coverage."""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from types import MethodType, SimpleNamespace
from unittest import mock

from agentos.bundles import EXECUTOR_DECISION_LEDGER_SCHEMA
from agentos.evidence import evidence_pack, render_markdown
from agentos.manifest import (
    LARGE_GENERATED_BYTES, METADATA_REPRESENTATION, TEXT_REPRESENTATION,
    VERSION, ManifestError, artifact_policy, compare_observation,
    enforce_artifact_policy, generate_manifest, manifest_observation_payload,
    validate_manifest, _hash_blob,
)
from agentos.overseer import GateVerdict, assess_envelope, gate, _diff_text
from agentos.runner import verify
from agentos.service import MissionService
from tests.native_case import NativeCase, refuse_sqlite_graph
try:
    from support_scorer import FakeGradeScorer
except ImportError:  # imported as tests.test_artifact_identity by some gates
    from tests.support_scorer import FakeGradeScorer

DROP = object()  # Corruption-case marker: remove the field instead of setting it.


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


class ArtifactIdentityTestCase(unittest.TestCase):
    """A real temporary Git history per test — no synthetic plumbing output."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Artifact Test")
        self.git("config", "user.email", "artifact@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args, input=None):
        return subprocess.run(
            ["git", *args], cwd=self.repo, input=input, check=True,
            capture_output=True,
        ).stdout.decode().strip()

    def write(self, path, data, mode="w"):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, mode) as stream:
            stream.write(data)

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def change(self, path="a.txt", before="one\n", after="two\n"):
        """The minimal real history: one committed file, then one edit."""
        self.write(path, before)
        base = self.commit("base")
        self.write(path, after)
        return base, self.commit("head")

    def entries_by_path(self, manifest):
        return {entry.get("new_path") or entry.get("old_path"): entry
                for entry in manifest.entries}


class ContentIdentityTests(ArtifactIdentityTestCase):
    def test_real_histories_expose_exact_identity_for_every_side(self):
        self.write("modify.txt", "old content\n")
        self.write("delete.txt", "gone\n")
        self.write("rename.txt", "rename exact\n")
        self.write("copy-source.txt", "copy exact\n")
        self.write("mode.sh", "#!/bin/sh\n")
        self.write("generated/small.js", "small generated\n")
        self.write(".gitattributes",
                   "generated/small.js agentos-generated\n"
                   "binary.dat agentos-review=metadata-v1\n")
        base = self.commit("base")

        self.write("modify.txt", "new content\n")
        (self.repo / "delete.txt").unlink()
        (self.repo / "rename.txt").rename(self.repo / "renamed.txt")
        self.write("copy.txt", "copy exact\n")
        self.write("added.txt", "added\n")
        self.write("binary.dat", b"\x00\x01\x02binary\xff", mode="wb")
        os.chmod(self.repo / "mode.sh", 0o755)
        os.symlink("modify.txt", self.repo / "link")
        self.write("generated/small.js", "new small generated\n")
        self.git("add", "-A")
        self.git("update-index", "--add", "--cacheinfo",
                 f"160000,{base},vendor/sub")
        self.git("commit", "-qm", "head")
        head = self.git("rev-parse", "HEAD")

        manifest = generate_manifest(self.repo, base, head)
        enforce_artifact_policy(manifest)
        by_path = self.entries_by_path(manifest)

        # Every recorded hash is reproducible from the committed bytes alone.
        for entry in manifest.entries:
            for side, oid_key in (("before", "old_object"),
                                  ("after", "new_object")):
                descriptor = entry[side]
                if not descriptor["content_hashed"]:
                    continue
                committed = subprocess.run(
                    ["git", "cat-file", "blob", entry[oid_key]], cwd=self.repo,
                    check=True, capture_output=True).stdout
                self.assertEqual(descriptor["content_sha256"],
                                 hashlib.sha256(committed).hexdigest())
                self.assertEqual(descriptor["size_bytes"], len(committed))

        added = by_path["added.txt"]
        self.assertFalse(added["before"]["present"])
        self.assertIsNone(added["before"]["content_sha256"])
        self.assertIsNone(added["before"]["size_bytes"])
        self.assertEqual(added["before"]["object_type"], "absent")
        self.assertTrue(added["after"]["present"])
        self.assertEqual(added["after"]["object_type"], "blob")

        deleted = by_path["delete.txt"]
        self.assertTrue(deleted["before"]["present"])
        self.assertFalse(deleted["after"]["present"])
        self.assertEqual(deleted["after"]["object_type"], "absent")

        renamed = by_path["renamed.txt"]
        self.assertEqual(renamed["before"]["path"], "rename.txt")
        self.assertEqual(renamed["after"]["path"], "renamed.txt")
        # An exact rename keeps identical bytes on both sides.
        self.assertEqual(renamed["before"]["content_sha256"],
                         renamed["after"]["content_sha256"])

        copied = by_path["copy.txt"]
        self.assertEqual(copied["change_kind"], "copied")
        self.assertEqual(copied["after"]["content_sha256"],
                         copied["before"]["content_sha256"])

        # A symlink is hashed as its exact committed bytes: the target path.
        link = by_path["link"]
        self.assertEqual(link["after"]["mode"], "120000")
        self.assertTrue(link["after"]["content_hashed"])
        self.assertEqual(link["after"]["content_sha256"],
                         hashlib.sha256(b"modify.txt").hexdigest())
        self.assertEqual(link["after"]["size_bytes"], len("modify.txt"))

        mode_changed = by_path["mode.sh"]
        self.assertTrue(mode_changed["mode_changed"])
        self.assertEqual(mode_changed["before"]["mode"], "100644")
        self.assertEqual(mode_changed["after"]["mode"], "100755")
        self.assertEqual(mode_changed["before"]["content_sha256"],
                         mode_changed["after"]["content_sha256"])

        # A gitlink is honest: the exact referenced commit, a non-blob type,
        # and no claim that submodule bytes were ever hashed.
        gitlink = by_path["vendor/sub"]
        self.assertTrue(gitlink["submodule"])
        self.assertEqual(gitlink["after"]["object_type"], "commit")
        self.assertEqual(gitlink["after"]["object_id"], base)
        self.assertFalse(gitlink["after"]["content_hashed"])
        self.assertIsNone(gitlink["after"]["content_sha256"])
        self.assertIsNone(gitlink["after"]["size_bytes"])

    def test_observation_is_deterministic(self):
        self.write("a.txt", "one\n")
        self.write("b.bin", "x")
        base = self.commit("base")
        self.write("a.txt", "two\n")
        head = self.commit("head")
        first = generate_manifest(self.repo, base, head)
        second = generate_manifest(self.repo, base, head)
        self.assertEqual(first.canonical, second.canonical)
        self.assertEqual(first.digest, second.digest)

    def test_manifest_observation_binds_final_diff_line_count(self):
        base, head = self.change()
        manifest = generate_manifest(self.repo, base, head)

        payload = manifest_observation_payload(
            manifest,
            {"files": ["a.txt"], "lines_added": 4, "lines_removed": 2},
            stage="post_verification",
        )

        self.assertEqual(payload["manifest_digest"], manifest.digest)
        self.assertEqual(payload["head_commit"], manifest.head_commit)
        self.assertEqual(payload["candidate_stats"], {
            "files": 1,
            "lines_added": 4,
            "lines_removed": 2,
            "diff_lines": 6,
        })
        self.assertEqual(payload["stage"], "post_verification")

    def test_policy_and_content_descriptors_are_bound_into_the_digest(self):
        base, head = self.change()
        manifest = generate_manifest(self.repo, base, head)
        payload = manifest.to_dict()
        self.assertEqual(payload["version"], VERSION)
        self.assertEqual(payload["policy"], artifact_policy())
        recomputed = hashlib.sha256(json.dumps(
            payload, ensure_ascii=False, sort_keys=True,
            separators=(",", ":")).encode("utf-8")).hexdigest()
        self.assertEqual(recomputed, manifest.digest)
        for mutate in (
            lambda p: p["policy"].__setitem__(
                "large_generated_threshold_bytes", 1),
            lambda p: p["entries"][0]["after"].__setitem__(
                "content_sha256", "f" * 64),
            lambda p: p["entries"][0]["after"].__setitem__("size_bytes", 999),
        ):
            corrupted = copy.deepcopy(payload)
            mutate(corrupted)
            self.assertNotEqual(manifest.digest, hashlib.sha256(json.dumps(
                corrupted, ensure_ascii=False, sort_keys=True,
                separators=(",", ":")).encode("utf-8")).hexdigest())

    def test_empty_blobs_have_an_explicit_zero_length_identity(self):
        self.write("empty.txt", "")
        base = self.commit("base")
        self.write("empty.txt", "no longer empty\n")
        head = self.commit("head")
        entry = generate_manifest(self.repo, base, head).entries[0]
        self.assertTrue(entry["before"]["present"])
        self.assertEqual(entry["before"]["size_bytes"], 0)
        self.assertEqual(entry["before"]["content_sha256"],
                         hashlib.sha256(b"").hexdigest())

    def test_unreadable_content_fails_closed(self):
        base, head = self.change()
        # A content read that reports success but returns short/absent bytes
        # must never become a manifest with a plausible-looking hash.
        with mock.patch("agentos.manifest._hash_blob",
                        side_effect=ManifestError(
                            "manifest.content_observation_incomplete")):
            with self.assertRaisesRegex(
                    ManifestError, "manifest.content_observation_incomplete"):
                generate_manifest(self.repo, base, head)

    def test_content_is_read_from_the_bound_tree_not_the_worktree(self):
        base, head = self.change(after="committed head\n")
        expected = generate_manifest(self.repo, base, head)
        # Dirty the worktree with content that was never committed.
        self.write("a.txt", "uncommitted worktree noise\n")
        self.write("untracked.txt", "not in any tree\n")
        self.assertEqual(generate_manifest(self.repo, base, head).digest,
                         expected.digest)


class TamperingTests(ArtifactIdentityTestCase):
    def _manifest(self):
        self.write("a.txt", "one\n")
        self.write("mode.sh", "#!/bin/sh\n")
        base = self.commit("base")
        self.write("a.txt", "two\n")
        os.chmod(self.repo / "mode.sh", 0o755)
        head = self.commit("head")
        return base, head, generate_manifest(self.repo, base, head)

    def _reject(self, payload, base, head, expected):
        """Re-digest the corrupted payload so only semantics can catch it."""
        canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":"))
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        with self.assertRaises(ManifestError) as caught:
            validate_manifest(payload, digest, base_commit=base,
                              head_commit=head)
        self.assertEqual(str(caught.exception), expected)

    def test_corrupted_identity_classification_and_policy_are_rejected(self):
        base, head, manifest = self._manifest()
        payload = manifest.to_dict()
        validate_manifest(payload, manifest.digest, base_commit=base,
                          head_commit=head)
        index = next(i for i, entry in enumerate(payload["entries"])
                     if entry["new_path"] == "a.txt")

        invalid = "manifest.content_descriptor_invalid"
        mismatch = "manifest.content_descriptor_mismatch"
        malformed = "manifest.malformed_entry"
        # Each case sets one dotted field inside the a.txt entry to a corrupt
        # value (DROP removes it) and names the code that must catch it.
        cases = [
            # A descriptor must be well formed, then agree with the entry's
            # own Git facts.
            ("after.content_sha256", "NOTAHASH", invalid),
            ("after.size_bytes", -1, invalid),
            ("after.size_bytes", DROP, invalid),
            ("after.mode", "100755", mismatch),
            ("after.object_id", "b" * 40, mismatch),
            ("after.object_type", "commit", mismatch),
            ("after.content_hashed", False, mismatch),
            ("after.present", False, mismatch),
            # Classifications must follow from the recorded facts.
            ("submodule", True, "manifest.classification_mismatch"),
            ("mode_changed", True, "manifest.classification_mismatch"),
            ("large_generated", True, "manifest.classification_mismatch"),
            # Coverage must follow from the classifications.
            ("review.representation", METADATA_REPRESENTATION,
             "manifest.review_representation_invalid"),
            ("review.requires_metadata", True,
             "manifest.review_representation_invalid"),
            ("review.reason", "binary", "manifest.review_representation_invalid"),
            ("review.policy", "covered_metadata_v1",
             "manifest.coverage_declaration_invalid"),
            ("review.declaration", "render-v2",
             "manifest.coverage_declaration_invalid"),
            # Structure and status.
            ("extra", 1, malformed),
            ("status", "Z", "manifest.unsupported_status"),
            ("change_kind", "added", "manifest.unsupported_status"),
            ("new_mode", "100999", malformed),
            # Paths, similarity, and modes must cohere with the claimed status.
            ("old_path", None, malformed),
            ("new_path", "other.txt", malformed),
            ("similarity", 90, malformed),
            ("old_mode", "000000", malformed),
        ]
        for field, value, expected in cases:
            with self.subTest(field=field, expected=expected):
                corrupted = copy.deepcopy(payload)
                target = corrupted["entries"][index]
                *parents, leaf = field.split(".")
                for name in parents:
                    target = target[name]
                if value is DROP:
                    target.pop(leaf)
                else:
                    target[leaf] = value
                self._reject(corrupted, base, head, expected)

        # Policy, binding, and ordering live outside any single entry.
        for mutate, expected in [
            (lambda p: p["policy"].__setitem__(
                "large_generated_threshold_bytes", 1),
             "manifest.policy_mismatch"),
            (lambda p: p.__setitem__("version", 1), "manifest.binding_mismatch"),
            (lambda p: p["entries"].reverse(), "manifest.entry_order_invalid"),
        ]:
            with self.subTest(expected=expected):
                corrupted = copy.deepcopy(payload)
                mutate(corrupted)
                self._reject(corrupted, base, head, expected)

    def test_digest_mismatch_is_rejected_before_anything_else(self):
        base, head, manifest = self._manifest()
        with self.assertRaisesRegex(ManifestError, "manifest.digest_mismatch"):
            validate_manifest(manifest.to_dict(), "0" * 64, base_commit=base,
                              head_commit=head)

    def test_same_path_mode_and_size_with_different_bytes_is_caught(self):
        """Differing committed bytes at an identical path, mode, and byte size
        are exactly the swap a path/mode/size check misses and a content hash
        catches."""
        self.write("a.txt", "honest\n")
        base = self.commit("base")
        self.write("a.txt", "honest\n" * 2)
        honest_head = self.commit("head")
        recorded = generate_manifest(self.repo, base, honest_head)

        # Same byte length, same path, same mode: only the SHA-256 can tell.
        self.git("reset", "-q", "--hard", base)
        self.write("a.txt", "evil!!\nevil!!\n")
        swapped_head = self.commit("head")
        swapped = generate_manifest(self.repo, base, swapped_head)

        honest_after = recorded.entries[0]["after"]
        swapped_after = swapped.entries[0]["after"]
        self.assertEqual(swapped_after["path"], honest_after["path"])
        self.assertEqual(swapped_after["mode"], honest_after["mode"])
        self.assertEqual(swapped_after["size_bytes"], honest_after["size_bytes"])
        self.assertNotEqual(swapped_after["content_sha256"],
                            honest_after["content_sha256"])
        self.assertNotEqual(swapped.digest, recorded.digest)
        with self.assertRaisesRegex(ManifestError, "manifest.candidate_changed"):
            compare_observation(swapped, manifest=recorded.to_dict(),
                                digest=recorded.digest)


class BinaryAndGeneratedPolicyTests(ArtifactIdentityTestCase):
    def test_undeclared_binary_change_is_blocked(self):
        self.write(".keep", "x")
        base = self.commit("base")
        self.write("binary.dat", b"\x00\x01\x02", mode="wb")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        entry = self.entries_by_path(manifest)["binary.dat"]
        self.assertTrue(entry["binary"])
        self.assertTrue(entry["review"]["requires_metadata"])
        self.assertEqual(entry["review"]["reason"], "binary")
        self.assertEqual(entry["review"]["policy"], "uncovered")
        self.assertIsNone(entry["review"]["representation"])
        with self.assertRaisesRegex(ManifestError,
                                    "manifest.uncovered_binary:binary.dat"):
            enforce_artifact_policy(manifest)

    def test_declared_binary_gets_bounded_metadata_without_its_bytes(self):
        self.write(".keep", "x")
        base = self.commit("base")
        self.write(".gitattributes", "binary.dat agentos-review=metadata-v1\n")
        payload = b"\x00\x01SECRETBINARYPAYLOAD\xfe\xff"
        self.write("binary.dat", payload, mode="wb")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        enforce_artifact_policy(manifest)

        entry = self.entries_by_path(manifest)["binary.dat"]
        review = entry["review"]
        self.assertEqual(review["representation"], METADATA_REPRESENTATION)
        self.assertEqual(review["policy"], "covered_metadata_v1")
        self.assertEqual(review["declaration"], METADATA_REPRESENTATION)
        metadata = review["metadata"]
        self.assertEqual(metadata["after"]["content_sha256"],
                         hashlib.sha256(payload).hexdigest())
        self.assertEqual(metadata["after"]["size_bytes"], len(payload))
        self.assertEqual(metadata["classification"]["binary"], True)
        # The representation carries identity only — never the artifact.
        self.assertNotIn("SECRETBINARYPAYLOAD", manifest.canonical)
        self.assertNotIn("\x00", manifest.canonical)

    def test_local_info_attributes_cannot_supply_coverage(self):
        """Coverage must come from the tree, not from an untracked local file."""
        self.write(".keep", "x")
        base = self.commit("base")
        self.write("binary.dat", b"\x00\x01\x02", mode="wb")
        head = self.commit("head")
        info = self.repo / ".git" / "info"
        info.mkdir(parents=True, exist_ok=True)
        (info / "attributes").write_text(
            "binary.dat agentos-review=metadata-v1\n")
        with self.assertRaisesRegex(ManifestError,
                                    "manifest.attribute_source_untrusted"):
            generate_manifest(self.repo, base, head)

    def test_generated_text_at_or_below_the_threshold_is_covered_by_text_diff(self):
        self.write(".gitattributes", "generated/** agentos-generated\n")
        self.write("generated/out.js", "x")
        base = self.commit("base")
        self.write("generated/out.js", "y" * LARGE_GENERATED_BYTES)
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        enforce_artifact_policy(manifest)
        entry = self.entries_by_path(manifest)["generated/out.js"]
        self.assertTrue(entry["generated"])
        self.assertEqual(entry["after"]["size_bytes"], LARGE_GENERATED_BYTES)
        self.assertFalse(entry["large_generated"])
        self.assertEqual(entry["review"]["representation"], TEXT_REPRESENTATION)
        self.assertEqual(entry["review"]["policy"], "covered_text_diff")
        self.assertEqual(entry["review"]["reason"], "ordinary_text")

    def test_large_generated_text_is_blocked_until_declared(self):
        self.write(".gitattributes", "generated/** agentos-generated\n")
        self.write("generated/out.js", "x")
        base = self.commit("base")
        self.write("generated/out.js", "y" * (LARGE_GENERATED_BYTES + 1))
        head = self.commit("head")

        manifest = generate_manifest(self.repo, base, head)
        entry = self.entries_by_path(manifest)["generated/out.js"]
        self.assertTrue(entry["large_generated"])
        self.assertEqual(entry["review"]["reason"], "large_generated")
        self.assertEqual(entry["review"]["policy"], "uncovered")
        with self.assertRaisesRegex(
                ManifestError,
                "manifest.uncovered_large_generated:generated/out.js"):
            enforce_artifact_policy(manifest)

        self.write(".gitattributes",
                   "generated/** agentos-generated\n"
                   "generated/** agentos-review=metadata-v1\n")
        declared_head = self.commit("declared")
        declared = generate_manifest(self.repo, base, declared_head)
        enforce_artifact_policy(declared)
        covered = self.entries_by_path(declared)["generated/out.js"]
        self.assertEqual(covered["review"]["representation"],
                         METADATA_REPRESENTATION)
        self.assertEqual(covered["review"]["policy"], "covered_metadata_v1")

    def test_large_generated_uses_the_declaration_from_the_applicable_tree(self):
        """A deleted artifact is classified and covered from the base tree,
        which is the only tree that still contains it."""
        self.write(".gitattributes",
                   "generated/** agentos-generated\n"
                   "generated/** agentos-review=metadata-v1\n")
        self.write("generated/out.js", "y" * (LARGE_GENERATED_BYTES + 1))
        base = self.commit("base")
        (self.repo / "generated/out.js").unlink()
        head = self.commit("head")
        manifest = generate_manifest(self.repo, base, head)
        enforce_artifact_policy(manifest)
        entry = self.entries_by_path(manifest)["generated/out.js"]
        self.assertEqual(entry["change_kind"], "deleted")
        self.assertTrue(entry["large_generated"])
        self.assertEqual(entry["review"]["representation"],
                         METADATA_REPRESENTATION)
        self.assertFalse(entry["after"]["present"])

    def test_unsupported_review_declaration_is_rejected(self):
        self.write(".keep", "x")
        base = self.commit("base")
        self.write(".gitattributes", "binary.dat agentos-review=render-v2\n")
        self.write("binary.dat", b"\x00\x01", mode="wb")
        head = self.commit("head")
        with self.assertRaisesRegex(
                ManifestError, "manifest.unsupported_review_declaration"):
            generate_manifest(self.repo, base, head)

    def test_bare_review_declaration_without_a_representation_is_rejected(self):
        self.write(".keep", "x")
        base = self.commit("base")
        self.write(".gitattributes", "binary.dat agentos-review\n")
        self.write("binary.dat", b"\x00\x01", mode="wb")
        head = self.commit("head")
        with self.assertRaisesRegex(
                ManifestError, "manifest.unsupported_review_declaration"):
            generate_manifest(self.repo, base, head)


class ReviewerDiffBoundsTests(ArtifactIdentityTestCase):
    """The reviewer prompt must not carry bytes the manifest says are metadata."""

    def test_metadata_v1_bytes_never_reach_the_reviewer_diff(self):
        self.write(".gitattributes",
                   "big.js agentos-generated\n"
                   "big.js agentos-review=metadata-v1\n"
                   "blob.dat agentos-review=metadata-v1\n")
        self.write("readme.txt", "before\n")
        base = self.commit("base")

        self.write("readme.txt", "after\n")
        self.write("big.js", "GENERATED-SECRET-MARKER\n" * 60000)
        self.write("blob.dat", b"\x00BINARY-SECRET-MARKER\xff", mode="wb")
        head = self.commit("head")

        manifest = generate_manifest(self.repo, base, head)
        enforce_artifact_policy(manifest)
        by_path = self.entries_by_path(manifest)
        self.assertEqual(by_path["big.js"]["review"]["representation"],
                         METADATA_REPRESENTATION)
        self.assertEqual(by_path["blob.dat"]["review"]["representation"],
                         METADATA_REPRESENTATION)

        diff = _diff_text(str(self.repo), base, head, manifest.to_dict())
        self.assertIn("after", diff)
        self.assertIn("readme.txt", diff)
        self.assertNotIn("GENERATED-SECRET-MARKER", diff)
        self.assertNotIn("BINARY-SECRET-MARKER", diff)
        self.assertNotIn("big.js", diff)
        self.assertNotIn("blob.dat", diff)

    def test_repository_textconv_filters_do_not_run_for_the_reviewer_diff(self):
        self.write("rendered.txt", "before\n")
        base = self.commit("base")
        self.git("config", "diff.render.textconv", "/bin/echo TEXTCONV-RAN")
        self.write(".gitattributes", "rendered.txt diff=render\n")
        self.write("rendered.txt", "after\n")
        head = self.commit("head")

        manifest = generate_manifest(self.repo, base, head)
        diff = _diff_text(str(self.repo), base, head, manifest.to_dict())
        self.assertNotIn("TEXTCONV-RAN", diff)
        self.assertIn("after", diff)


class ContentReadWatchdogTests(ArtifactIdentityTestCase):
    def test_expired_legacy_deadline_does_not_fail_valid_bytes(self):
        self.write("payload.txt", "payload\n")
        self.commit("base")
        oid = self.git("rev-parse", "HEAD:payload.txt")
        self.assertEqual(
            _hash_blob(self.repo, oid, 8, deadline=-1.0),
            (hashlib.sha256(b"payload\n").hexdigest(), 8),
        )


class ReplacementObjectTests(ArtifactIdentityTestCase):
    """A local `refs/replace` mapping must not reach any recorded identity.

    Replacement objects substitute different bytes for an existing object name
    in every ordinary Git read, which would otherwise let a manifest attest a
    size and hash the committed history never contained, invalidate an honest
    candidate, and show a reviewer a change that was never committed.
    """

    ORIGINAL = b"changed committed bytes\n"
    SUBSTITUTE = b"SUBSTITUTED-REPLACEMENT-MARKER never committed anywhere\n"

    def _candidate_with_replacement(self):
        """Commit a real change, then map its head blob to different bytes."""
        self.write("artifact.txt", "original committed bytes\n")
        base = self.commit("base")
        self.write("artifact.txt", self.ORIGINAL.decode())
        head = self.commit("head")
        before = generate_manifest(self.repo, base, head)

        oid = self.git("rev-parse", f"{head}:artifact.txt")
        self.git("replace", oid,
                 self.git("hash-object", "-w", "--stdin", input=self.SUBSTITUTE))
        # Guard against a vacuous regression: unless plain Git really serves the
        # substitute here, the assertions below would pass without the defense.
        self.assertEqual(subprocess.run(
            ["git", "cat-file", "blob", oid], cwd=self.repo, check=True,
            capture_output=True).stdout, self.SUBSTITUTE)
        return base, head, oid, before

    def test_manifest_and_freshness_ignore_a_replacement_object(self):
        base, head, oid, before = self._candidate_with_replacement()
        digest = hashlib.sha256(self.ORIGINAL).hexdigest()

        fresh = generate_manifest(self.repo, base, head)
        descriptor = self.entries_by_path(fresh)["artifact.txt"]["after"]
        self.assertEqual(descriptor["object_id"], oid)
        self.assertEqual(descriptor["size_bytes"], len(self.ORIGINAL))
        self.assertEqual(descriptor["content_sha256"], digest)
        # The streaming hash is the read a replacement most easily diverts.
        self.assertEqual(
            _hash_blob(self.repo, oid, len(self.ORIGINAL)),
            (digest, len(self.ORIGINAL)))
        # Prior verification stays valid rather than being invalidated.
        self.assertEqual(fresh.canonical, before.canonical)
        compare_observation(fresh, manifest=before.to_dict(),
                            digest=before.digest)

    def test_reviewer_diff_shows_committed_bytes_not_replacement_bytes(self):
        base, head, _oid, _before = self._candidate_with_replacement()

        manifest = generate_manifest(self.repo, base, head)
        diff = _diff_text(str(self.repo), base, head, manifest.to_dict())
        self.assertIn("changed committed bytes", diff)
        self.assertNotIn("SUBSTITUTED-REPLACEMENT-MARKER", diff)


class ServiceFixtureTestCase(ArtifactIdentityTestCase, NativeCase):
    """Drive the real pipeline stages against a real committed candidate."""

    def setUp(self):
        ArtifactIdentityTestCase.setUp(self)
        NativeCase.setUp(self)
        # Harness state lives outside the candidate repository — otherwise
        # `git add -A` would commit run files into the diff.
        self.state = tempfile.TemporaryDirectory()
        self.addCleanup(self.state.cleanup)
        self.graph.state_root = Path(self.state.name).resolve()
        # Pin the guarded lane: these assertions describe verification and
        # review behavior, so an ambient workflow.mode=fast override must not
        # re-lane the stand-in service (the gate's state sandbox hides this;
        # a developer shell running against live policy does not).
        lane = mock.patch.object(
            MissionService, "_recorded_lane",
            return_value={"workflow_mode": "guarded",
                          "provenance": {"source": "test"}})
        lane.start()
        self.addCleanup(lane.stop)

    def _fixture(self, head):
        graph = self.graph
        mission = graph.put_node(
            "Mission", {"goal": "artifact identity", "engine": "codex",
                        "verification_commands": [["true"]],
                        "repository": {"base_branch": "main",
                                       "base_commit": "0" * 40}},
            {"creator": "test"})
        run = graph.put_node(
            "Run",
            {"engine": "codex", "run_dir": str(Path(self.state.name) / "run"),
             # Graph nodes are append-only, so the allocation the retry path
             # rehydrates has to be present at creation. Its `run_id` copy is
             # never read: delivery keys off the Run node's own id.
             "allocation": {
                 "run_id": "run-under-test", "repository_root": str(self.repo),
                 "base_commit": self.base, "branch_name": "agentos/test",
                 "worktree_path": str(self.repo),
                 "created_at": "2026-01-01T00:00:00Z", "status": "allocated"}},
            # The native ledger writer binds a Run to its Mission by provenance.
            {"creator": "test", "mission": mission.id})
        graph.put_edge(mission.id, run.id, "executed_as")
        # A finished run carries its executor decision ledger (6a442e35);
        # pre-recording it keeps these fixtures on the stage under test.
        ledger = graph.put_node(
            "Evidence",
            {"schema": EXECUTOR_DECISION_LEDGER_SCHEMA, "run": run.id,
             "entries": [], "no_decisions": True},
            {"creator": "test"})
        graph.put_edge(run.id, ledger.id, "produced")
        # one shared recorder: production writes states through the
        # reducer verbs (_observe/_command) since PR #64; the assertions
        # below read (mission_id, state) positionals + blocked kwarg, which
        # both the old and new verbs share.
        state_writer = mock.Mock()
        service = SimpleNamespace(
            graph=graph, notifier=mock.Mock(), _set_state=state_writer,
            _observe=state_writer, _command=state_writer,
            _cursor_for=mock.Mock(return_value=None),
            _cursor=mock.Mock(return_value=None),
            _event=mock.Mock(), _review_transports=mock.Mock(return_value=[]),
            _deliver=mock.Mock(), _fail_or_fix=mock.Mock(),
            _receipt_for=mock.Mock(return_value=None),
            # Without this the swallowed shadow-review AttributeError prints a
            # traceback into the gate's shard output — pure diagnostic noise
            # that has repeatedly been mistaken for the failing test.
            _shadow_review=mock.Mock(),
            # The scorer-derived gate (2639ca70) reads self.review_scorer at
            # the review seam; the shared fake keeps the stand-in on the real
            # mechanical path.
            review_scorer=FakeGradeScorer(),
            # A native graph hands the reviewer a prompt capture; the review
            # gate is mocked in these tests, so none is recorded.
            _prompt_capture_factory=mock.Mock(return_value=None),
        )
        # The verdict-mode seam reads these two policy helpers on the
        # service; the stand-in keeps the real scorer-derived path.
        service._gate_review_scorer = lambda: service.review_scorer
        service._preferred_review_engine = lambda: None
        # The real pre-delivery artifact check, on the stand-in service, and
        # the mission row read the native review journal binds to.
        for name in ("_artifacts_match_review", "_invalidate_artifacts", "_maybe_mission_row"):
            setattr(service, name,
                    MethodType(getattr(MissionService, name), service))
        manager = mock.Mock()
        manager.observe_head.return_value = head
        manager.is_dirty.return_value = False
        manager.observe_diff_stats.return_value = {}
        manager.observe_candidate_stats = manager.observe_diff_stats
        allocation = SimpleNamespace(
            worktree_path=str(self.repo), base_commit=self.base,
            branch_name="agentos/test")
        return graph, mission, run, service, manager, allocation

    def _candidate(self, *, binary=False, declared=False):
        self.write("a.txt", "one\n")
        if declared:
            self.write(".gitattributes",
                       "binary.dat agentos-review=metadata-v1\n")
        self.base = self.commit("base")
        self.write("a.txt", "two\n")
        if binary:
            self.write("binary.dat", b"\x00\x01\x02", mode="wb")
        return self.commit("head")


class UncoveredArtifactBlockingTests(ServiceFixtureTestCase):
    def test_uncovered_binary_blocks_before_verification_and_review(self):
        head = self._candidate(binary=True)
        graph, mission, run, service, manager, allocation = self._fixture(head)
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                    mock.patch("agentos.service.overseer_mod.gate") as review:
                MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager)
            verifier.assert_not_called()
            review.assert_not_called()
            service._deliver.assert_not_called()
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "FAILED")
            self.assertIn("manifest.uncovered_binary:binary.dat",
                          kwargs["blocked"])
        finally:
            graph.close()

    def test_declared_binary_reaches_verification_and_review(self):
        head = self._candidate(binary=True, declared=True)
        graph, mission, run, service, manager, allocation = self._fixture(head)
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                    mock.patch("agentos.service.overseer_mod.gate") as review:
                review.return_value = GateVerdict.reviewer_blocked(
                    blockers=["stop here"], notes="",
                    reviewer_engine="claude", fallback_from=[])
                verifier.return_value.run.return_value = SimpleNamespace(
                    ok=True, to_dict=lambda: {"argv": ["true"], "exit_code": 0})
                MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager)
            verifier.assert_called_once()
            review.assert_called_once()
            entry = next(
                item for item in review.call_args.kwargs["manifest"]["entries"]
                if item["new_path"] == "binary.dat")
            self.assertEqual(entry["review"]["representation"],
                             METADATA_REPRESENTATION)
        finally:
            graph.close()

    def test_overseer_refuses_an_uncovered_artifact_before_transport(self):
        head = self._candidate(binary=True)
        manifest = generate_manifest(self.repo, self.base, head)
        transport = mock.Mock()
        verdict = gate(
            mission={}, worktree_path=str(self.repo), base_commit=self.base,
            head_commit=head, stats={}, verification_observations=[],
            manifest=manifest.to_dict(), manifest_digest=manifest.digest,
            review_transports=[transport],
        )
        self.assertFalse(verdict.approve)
        self.assertEqual(verdict.blockers,
                         ["manifest.uncovered_artifact:binary.dat"])
        transport.run_turn.assert_not_called()


class InvalidationTests(ServiceFixtureTestCase):
    def _other_manifest(self, head):
        """A real, valid manifest describing a genuinely different candidate."""
        self.write("a.txt", "three\n")
        different = self.commit("different")
        return generate_manifest(self.repo, self.base, different), head

    def test_fresh_observation_difference_stops_the_reviewer(self):
        head = self._candidate()
        graph, mission, run, service, manager, allocation = self._fixture(head)
        verified = generate_manifest(self.repo, self.base, head)
        drifted, _ = self._other_manifest(head)
        try:
            with mock.patch("agentos.runner.verify.VerificationRunner") as verifier, \
                    mock.patch("agentos.service.overseer_mod.gate") as review, \
                    mock.patch("agentos.manifest.generate_manifest",
                               side_effect=[verified, drifted]):
                verifier.return_value.run.return_value = SimpleNamespace(
                    ok=True, to_dict=lambda: {"argv": ["true"], "exit_code": 0})
                MissionService._verify_and_review(
                    service, mission.id, run, allocation, manager)
            # Verification ran, but the candidate observed at review admission
            # is not the candidate that was verified.
            verifier.return_value.run.assert_called_once()
            review.assert_not_called()
            service._deliver.assert_not_called()
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "RECOVERY_REQUIRED")
            self.assertIn("manifest.candidate_changed", kwargs["blocked"])
        finally:
            graph.close()

    def _reviewed(self, graph, run, head, manifest, **extra):
        review = graph.put_node(
            "Review",
            {"approve": True, "blockers": [], "notes": "", "drift_reasons": [],
             "reviewer_engine": "claude", "base_commit": self.base,
             "head_commit": head, "manifest_digest": manifest.digest,
             "manifest": manifest.to_dict(), **extra},
            {"creator": "overseer"})
        graph.put_edge(run.id, review.id, "reviewed_by")
        return review

    def test_delivery_is_refused_when_artifacts_differ_from_the_review(self):
        head = self._candidate()
        graph, mission, run, service, manager, allocation = self._fixture(head)
        reviewed = generate_manifest(self.repo, self.base, head)
        drifted, _ = self._other_manifest(head)
        try:
            self._reviewed(graph, run, head, reviewed)
            payload = dict(graph.require(mission.id).payload)
            with mock.patch("agentos.manifest.generate_manifest",
                            return_value=drifted):
                MissionService._deliver(
                    service, mission.id, run, allocation, head, payload)
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "RECOVERY_REQUIRED")
            self.assertIn("manifest.candidate_changed", kwargs["blocked"])
            self.assertIn("new verification and review cycle", kwargs["blocked"])
        finally:
            graph.close()

    def test_delivery_proceeds_when_artifacts_still_match_the_review(self):
        head = self._candidate()
        graph, mission, run, service, manager, allocation = self._fixture(head)
        reviewed = generate_manifest(self.repo, self.base, head)
        try:
            self._reviewed(graph, run, head, reviewed)
            payload = dict(graph.require(mission.id).payload)
            MissionService._deliver(
                service, mission.id, run, allocation, head, payload)
            # No origin slug: delivery got past the artifact check and stopped
            # on the branch-is-local path, not on an invalidation.
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "WAITING")
            self.assertIn("no GitHub origin", kwargs["blocked"])
        finally:
            graph.close()

    def test_delivery_is_refused_without_a_review_bound_to_this_candidate(self):
        head = self._candidate()
        graph, mission, run, service, manager, allocation = self._fixture(head)
        reviewed = generate_manifest(self.repo, self.base, head)
        try:
            payload = dict(graph.require(mission.id).payload)
            # No approved review at all.
            MissionService._deliver(
                service, mission.id, run, allocation, head, payload)
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "RECOVERY_REQUIRED")
            self.assertIn("no approved review", kwargs["blocked"])

            # An approved review bound to a different head.
            self._reviewed(graph, run, "c" * 40, reviewed)
            MissionService._deliver(
                service, mission.id, run, allocation, head, payload)
            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "RECOVERY_REQUIRED")
            self.assertIn("manifest.review_binding_mismatch", kwargs["blocked"])
        finally:
            graph.close()

    def test_retried_delivery_is_refused_when_artifacts_differ(self):
        """A human-gated delivery answers a Decision, which calls
        retry_delivery. Retried delivery re-observes the artifacts too — the
        wait between approval and the operator's go is exactly the window in
        which the candidate can move."""
        head = self._candidate()
        graph, mission, run, service, manager, allocation = self._fixture(head)
        reviewed = generate_manifest(self.repo, self.base, head)
        drifted, _ = self._other_manifest(head)
        try:
            # Retry re-checks the size envelope first; bind the review to the
            # bounds it will observe so the artifact check is what decides.
            stats = MissionService._observe_candidate_stats(manager, allocation)
            self._reviewed(
                graph, run, head, reviewed,
                effective_envelope=assess_envelope(
                    mission=dict(graph.require(mission.id).payload),
                    stats=stats).to_dict())
            service._mission_row = mock.Mock(
                return_value={"state": "WAITING", "run_id": run.id})
            service._worktree_manager = mock.Mock(return_value=manager)
            service.show = mock.Mock(return_value={"state": "RECOVERY_REQUIRED"})
            for name in ("_deliver", "_artifacts_match_review",
                         "_invalidate_artifacts", "_approved_review_head"):
                setattr(service, name,
                        MethodType(getattr(MissionService, name), service))

            with mock.patch("agentos.manifest.generate_manifest",
                            return_value=drifted):
                MissionService.retry_delivery(service, mission.id)

            state, kwargs = service._set_state.call_args
            self.assertEqual(state[1], "RECOVERY_REQUIRED")
            self.assertIn("candidate bounds changed since review", kwargs["blocked"])
        finally:
            graph.close()


class ToolCacheSweepTests(ArtifactIdentityTestCase):
    """Known tool-cache droppings are swept, receipted, and then bind cleanly;
    every other stray content still dies on the exact-HEAD refusal."""

    def setUp(self):
        super().setUp()
        self.write("pkg/module.py", "value = 1\n")
        self.head = self.commit("base")

    def seed_droppings(self):
        self.write(".pytest_cache/v/cache/nodeids", '["tests/test_a.py"]\n')
        self.write(".mypy_cache/dep.data.json", "{}\n")
        self.write(".ruff_cache/blob", b"\x00\x01", mode="wb")
        self.write("pkg/__pycache__/module.cpython-313.pyc",
                   b"\x42\x0d\x0d\x0a", mode="wb")
        self.write("web/node_modules/left-pad/index.js", "module.exports = 1;\n")

    def test_listed_droppings_bind_cleanly_after_receipted_sweep(self):
        clean = verify._tracked_worktree_identity(self.repo, self.head)
        self.seed_droppings()
        with self.assertRaisesRegex(OSError, "outside exact HEAD"):
            verify._tracked_worktree_identity(self.repo, self.head)
        removed = verify.sweep_tool_cache_droppings(self.repo)
        self.assertEqual(removed, [
            ".mypy_cache", ".pytest_cache", ".ruff_cache", "pkg/__pycache__",
            "web/node_modules",
        ])
        for relative in removed:
            self.assertFalse((self.repo / relative).exists())
        self.assertEqual(
            verify._tracked_worktree_identity(self.repo, self.head), clean)

    def test_unlisted_stray_content_is_still_refused(self):
        self.write("scratch.txt", "notes\n")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])
        self.assertTrue((self.repo / "scratch.txt").exists())
        with self.assertRaisesRegex(OSError, "outside exact HEAD"):
            verify._tracked_worktree_identity(self.repo, self.head)

    def test_symlinked_cache_name_is_never_swept(self):
        (self.repo / "__pycache__").symlink_to("/usr/bin")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])
        self.assertTrue((self.repo / "__pycache__").is_symlink())
        with self.assertRaisesRegex(OSError, "outside exact HEAD"):
            verify._tracked_worktree_identity(self.repo, self.head)

    def test_sweep_never_touches_tracked_content(self):
        self.write("vendor/__pycache__/stub.py", "stub = 1\n")
        self.write(".ruff_cache", "tracked file named like a cache\n")
        head = self.commit("tracked cache-named content")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])
        self.assertTrue((self.repo / "vendor/__pycache__/stub.py").is_file())
        self.assertTrue((self.repo / ".ruff_cache").is_file())
        self.assertTrue(
            verify._tracked_worktree_identity(self.repo, head)
            .startswith("sha256:"))

    def test_tracked_vendored_node_modules_is_never_swept(self):
        self.write("vendor/node_modules/lib/index.js", "module.exports = 2;\n")
        head = self.commit("vendored dependency")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])
        self.assertTrue((self.repo / "vendor/node_modules/lib/index.js").is_file())
        self.assertTrue(
            verify._tracked_worktree_identity(self.repo, head).startswith("sha256:"))

    def test_build_output_is_swept_only_when_the_repository_ignores_it(self):
        self.write(".gitignore", "dist-preview/\n")
        head = self.commit("ignore preview output")
        self.write("web/dist-preview/preview.html", "<script></script>\n")
        self.write("web/dist/bundle.js", "bundle\n")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), ["web/dist-preview"])
        self.assertFalse((self.repo / "web/dist-preview").exists())
        self.assertTrue((self.repo / "web/dist/bundle.js").is_file())
        with self.assertRaisesRegex(OSError, "outside exact HEAD"):
            verify._tracked_worktree_identity(self.repo, head)

    def test_tracked_build_output_is_never_swept(self):
        self.write(".gitignore", "build/\n")
        self.write("docs/build/index.html", "<p>kept</p>\n")
        self.git("add", "-f", "docs/build/index.html")
        head = self.commit("tracked build output")
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])
        self.assertTrue((self.repo / "docs/build/index.html").is_file())
        self.assertTrue(
            verify._tracked_worktree_identity(self.repo, head).startswith("sha256:"))

    def test_clean_worktree_produces_an_empty_sweep_record(self):
        self.assertEqual(verify.sweep_tool_cache_droppings(self.repo), [])


class EvidenceExportTests(ServiceFixtureTestCase):
    def test_exports_carry_identities_classifications_and_coverage(self):
        self.write("a.txt", "one\n")
        self.write(".gitattributes",
                   "binary.dat agentos-review=metadata-v1\n"
                   "generated/** agentos-generated\n")
        self.base = self.commit("base")
        self.write("a.txt", "two\n")
        self.write("binary.dat", b"\x00\x01\x02", mode="wb")
        self.write("generated/out.js", "generated text\n")
        head = self.commit("head")
        manifest = generate_manifest(self.repo, self.base, head)
        enforce_artifact_policy(manifest)

        graph, mission, run, service, manager, allocation = self._fixture(head)
        try:
            evidence = graph.put_node(
                "Evidence",
                {"base_commit": self.base, "head_commit": head,
                 "manifest_digest": manifest.digest,
                 "manifest": manifest.to_dict(),
                 "manifest_summary": manifest.summary,
                 "observations": [], "passed": True},
                {"creator": "agentos"})
            graph.put_edge(run.id, evidence.id, "produced")
            review = graph.put_node(
                "Review",
                {"approve": True, "blockers": [], "notes": "",
                 "reviewer_engine": "claude", "base_commit": self.base,
                 "head_commit": head, "manifest_digest": manifest.digest,
                 "manifest": manifest.to_dict()},
                {"creator": "overseer"})
            graph.put_edge(run.id, review.id, "reviewed_by")

            pack = evidence_pack(graph, mission.id)
            exported = pack["runs"][0]["changed_file_manifest"]
            # Evidence, Review, and the export all carry the same manifest.
            self.assertEqual(exported["digest"], manifest.digest)
            self.assertEqual(exported["manifest"], manifest.to_dict())
            self.assertEqual(exported["manifest"], review.payload["manifest"])
            self.assertEqual(exported["policy"], artifact_policy())
            self.assertEqual(exported["summary"]["metadata_v1"], 1)

            binary_entry = next(e for e in exported["manifest"]["entries"]
                                if e["new_path"] == "binary.dat")
            self.assertEqual(binary_entry["review"]["representation"],
                             METADATA_REPRESENTATION)

            markdown = render_markdown(pack)
            self.assertIn(f"Changed-file manifest: `{manifest.digest}`", markdown)
            self.assertIn("large-generated threshold 1048576 bytes", markdown)
            self.assertIn("review: metadata-v1 (covered_metadata_v1", markdown)
            self.assertIn("review: text-diff (covered_text_diff", markdown)
            self.assertIn("before: absent", markdown)
            for entry in manifest.entries:
                after = entry["after"]
                if after["content_hashed"]:
                    self.assertIn(f"sha256 `{after['content_sha256']}`", markdown)
                    self.assertIn(f"{after['size_bytes']} bytes", markdown)
        finally:
            graph.close()


if __name__ == "__main__":
    unittest.main()
