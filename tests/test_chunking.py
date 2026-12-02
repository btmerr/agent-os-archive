from __future__ import annotations

import base64
import copy
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from agentos.chunking import (ChunkingError, generate_chunks,
                              validate_chunk_index)
from agentos.manifest import generate_manifest


class ChunkingTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.repo = Path(self.temp.name)
        self.git("init", "-q")
        self.git("config", "user.name", "Chunk Test")
        self.git("config", "user.email", "chunk@example.invalid")

    def tearDown(self):
        self.temp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True,
                              capture_output=True).stdout.decode().strip()

    def write(self, path, body):
        target = self.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body if isinstance(body, bytes) else body.encode())

    def commit(self, message):
        self.git("add", "-A"); self.git("commit", "-qm", message)
        return self.git("rev-parse", "HEAD")

    def fixture(self):
        self.write("large.txt", b"old\n")
        self.write("delete.txt", b"delete me\n")
        self.write("rename.txt", b"rename me\n")
        self.write("mode.sh", b"#!/bin/sh\n")
        self.write(".gitattributes", b"binary.dat binary agentos-review=metadata-v1\n")
        base = self.commit("base")
        self.write("large.txt", b"\xff" + b"x" * 300 + b"\nend\n")
        (self.repo / "delete.txt").unlink()
        (self.repo / "rename.txt").rename(self.repo / "renamed.txt")
        self.write("binary.dat", b"a\0b")
        os.chmod(self.repo / "mode.sh", 0o755)
        self.git("add", "-A")
        self.git("update-index", "--add", "--cacheinfo", f"160000,{base},vendor/sub")
        self.git("commit", "-qm", "head")
        head = self.git("rev-parse", "HEAD")
        manifest = generate_manifest(self.repo, base, head)
        return base, head, manifest

    def test_real_git_is_deterministic_bounded_lossless_and_complete(self):
        base, head, manifest = self.fixture()
        first = generate_chunks(self.repo, base, head, manifest.to_dict(),
                                manifest.digest, 37)
        second = generate_chunks(self.repo, base, head, manifest.to_dict(),
                                 manifest.digest, 37)
        self.assertEqual(first, second)
        self.assertEqual(list(first.coverage), [record["entry_id"]
                         for record in first.index["entries"]])
        self.assertTrue(all(first.coverage.values()))
        self.assertTrue(all(chunk["body_size"] <= 37 for chunk in first.chunks))
        self.assertEqual(len(first.coverage), len(manifest.entries))
        text_by_entry = {}
        for chunk in first.chunks:
            if chunk["representation"] == "text-diff":
                text_by_entry.setdefault(chunk["entry_id"], bytearray()).extend(
                    base64.b64decode(chunk["body_base64"]))
        large_position = next(i for i, entry in enumerate(manifest.entries)
                              if entry.get("new_path") == "large.txt")
        large_id = first.index["entries"][large_position]["entry_id"]
        expected = subprocess.run(
            ["git", "diff", "--no-ext-diff", "--no-color", "--full-index",
             "--find-renames", "--find-copies", base, head, "--", "large.txt"],
            cwd=self.repo, check=True, capture_output=True).stdout
        self.assertEqual(bytes(text_by_entry[large_id]), expected)
        self.assertIn(b"\xff", text_by_entry[large_id])
        metadata_paths = {manifest.entries[c["entry_position"]].get("new_path")
                          or manifest.entries[c["entry_position"]].get("old_path")
                          for c in first.chunks if c["representation"] == "metadata"}
        self.assertTrue({"binary.dat", "mode.sh", "vendor/sub"} <= metadata_paths)
        validate_chunk_index(first.index, first.chunks,
                             manifest_digest=manifest.digest,
                             base_commit=base, head_commit=head)

    def test_index_rejects_tampering_order_duplicates_and_coverage(self):
        base, head, manifest = self.fixture()
        result = generate_chunks(self.repo, base, head, manifest.to_dict(),
                                 manifest.digest, 40)
        cases = []
        dropped = list(result.chunks); dropped.pop(); cases.append((result.index, dropped))
        reordered = list(result.chunks); reordered[0], reordered[1] = reordered[1], reordered[0]
        cases.append((result.index, reordered))
        duplicate = list(result.chunks); duplicate[1] = duplicate[0]
        cases.append((result.index, duplicate))
        body = copy.deepcopy(list(result.chunks)); body[0]["body_base64"] = "eA=="
        cases.append((result.index, body))
        coverage = copy.deepcopy(result.index); coverage["entries"][0]["chunk_ids"].pop()
        cases.append((coverage, result.chunks))
        digest = copy.deepcopy(result.index); digest["chunk_set_digest"] = "0" * 64
        cases.append((digest, result.chunks))
        for index, chunks in cases:
            with self.subTest(case=len(chunks)), self.assertRaises(ChunkingError):
                validate_chunk_index(index, chunks, manifest_digest=manifest.digest,
                                     base_commit=base, head_commit=head)

    def test_invalid_inputs_and_git_failures_are_closed(self):
        base, head, manifest = self.fixture()
        for bound in (0, -1, True, 1.5):
            with self.subTest(bound=bound), self.assertRaisesRegex(
                    ChunkingError, "chunking.invalid_bound"):
                generate_chunks(self.repo, base, head, manifest.to_dict(),
                                manifest.digest, bound)
        with self.assertRaisesRegex(ChunkingError, "chunking.invalid_manifest"):
            generate_chunks(self.repo, base, head, manifest.to_dict(),
                            "0" * 64, 10)
        with self.assertRaisesRegex(ChunkingError, "chunking.git_failed"):
            generate_chunks(self.repo / "missing", base, head, manifest.to_dict(),
                            manifest.digest, 10)
        from agentos.git_inspection import GitInspectionError
        with mock.patch("agentos.chunking.capture", side_effect=GitInspectionError("git.timeout")):
            with self.assertRaisesRegex(ChunkingError, "chunking.git_timeout"):
                generate_chunks(self.repo, base, head, manifest.to_dict(),
                                manifest.digest, 10, timeout_seconds=.01)


if __name__ == "__main__":
    unittest.main()
