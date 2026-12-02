"""Frozen offline evaluator contract against a disposable analytical snapshot."""

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch


# Report-format snapshot tables read by tools/closed_loop_eval.py.
SNAPSHOT_TABLES = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE nodes (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    payload TEXT NOT NULL,
    provenance TEXT NOT NULL,
    digest TEXT NOT NULL,
    chain_hash TEXT,
    envelope_commitment TEXT,
    envelope_chain_hash TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    src TEXT NOT NULL REFERENCES nodes(id),
    dst TEXT NOT NULL REFERENCES nodes(id),
    type TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'asserted',
    weight REAL,
    method TEXT,
    created_at TEXT NOT NULL,
    commitment TEXT,
    chain_hash TEXT
);
CREATE TABLE missions (
    mission_id TEXT PRIMARY KEY,
    state TEXT,
    run_id TEXT,
    updated_at TEXT,
    decision_id TEXT,
    blocked_reason TEXT
);
"""


class ClosedLoopEvalTest(unittest.TestCase):
    def test_frozen_corpus(self):
        from tools import closed_loop_eval as tool
        with tempfile.TemporaryDirectory() as tmp:
            root, at, secret = Path(tmp).resolve(), "2026-01-01T00:00:00Z", "credential-transcript-DO-NOT-EMIT"
            source = root / "snapshot.sqlite3"
            with sqlite3.connect(source) as db:
                db.executescript(SNAPSHOT_TABLES)
                db.execute("INSERT INTO meta VALUES ('schema_version','2')")
                for key, kind, payload in [("failed", "Mission", {"goal": secret, "work_binding": {"work_id": "idea-intent"}}), ("cancelled", "Mission", {"work_binding": {"work_id": "idea-intent"}}), ("intent", "Idea", {}), ("unknown", "Mission", {}), ("retry", "Mission", {}), ("run", "Run", {}), ("usage", "Event", {"kind": "run.usage", "tokens": 0})]:
                    db.execute("INSERT INTO nodes(id,type,schema_version,payload,provenance,digest,created_at) VALUES (?,?,1,?,?,?,?)", (key, kind, json.dumps(payload), json.dumps({"creator": secret}), "sha256:" + "0" * 64, at))
                db.executemany("INSERT INTO missions VALUES (?,?,NULL,?,NULL,NULL)", [("failed", "FAILED", at), ("cancelled", "CANCELLED", at)])
                for src, dst, rel, kind in [("retry", "failed", "supersedes", "asserted"), ("failed", "run", "executed_as", "asserted"), ("run", "usage", "produced", "asserted"), ("outside", "failed", "derived_from", "derived")]:
                    db.execute("INSERT INTO edges(src,dst,type,kind,created_at) VALUES (?,?,?,?,?)", (src, dst, rel, kind, at))
            db.close()
            original = source.read_bytes()
            with patch.object(tool.sqlite3, "connect", wraps=sqlite3.connect) as connect:
                tool.build(source, root / "a", at)
                self.assertIn("mode=ro", connect.call_args.args[0])
            tool.build(source, root / "b", at)
            self.assertEqual(source.read_bytes(), original)
            for name in ("corpus.jsonl", "baseline.json", "manifest.json"):
                self.assertEqual((root / "a" / name).read_bytes(), (root / "b" / name).read_bytes())
                self.assertNotIn(secret, (root / "a" / name).read_text())
            tool.verify(root / "a")
            report = json.loads((root / "a/baseline.json").read_text())
            self.assertEqual(report["lifecycle_counts"], {"FAILED": 1, "CANCELLED": 1, "unknown": 2})
            self.assertTrue(all(row["value"] is None and row["reason"] for row in report["unknown_measures"].values()))
            self.assertEqual(report["recorded_usage"]["tokens"]["value"], 0)
            self.assertIsNone(report["recorded_usage"]["cost_usd"]["value"])
            records = [json.loads(line) for line in (root / "a/corpus.jsonl").read_text().splitlines()]
            nodes = {n["id"]: n for n in records if n["record"] == "node"}
            self.assertEqual(len({nodes[tool.safe_id(key)]["family_id"] for key in ("failed", "retry", "cancelled", "intent")}), 1)
            with self.assertRaises(ValueError): tool.build(source, root / "a", at)
            (root / "link").symlink_to(source)
            with self.assertRaises(ValueError): tool.build(root / "link", root / "c", at)
            (root / "snapshot.sqlite3-wal").write_bytes(b"active")
            with self.assertRaises(ValueError): tool.build(source, root / "c", at)
            (root / "snapshot.sqlite3-wal").unlink()
            with self.assertRaises(ValueError): tool.parse_json('{"tokens":NaN}')
            (root / "a/corpus.jsonl").write_text("{}\n")
            with self.assertRaises(ValueError): tool.verify(root / "a")
            manifest = json.loads((root / "b/manifest.json").read_text())
            manifest["record_counts"]["nodes"] += 1
            (root / "b/manifest.json").write_text(json.dumps(manifest))
            with self.assertRaises(ValueError): tool.verify(root / "b")


if __name__ == "__main__":
    unittest.main()
