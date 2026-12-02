#!/usr/bin/env python3
"""Rank blocking checks by real catches and avoidable stalls over a time window.

Read-only and bounded. The graph is read with time-filtered queries: native
PostgreSQL in one read-only transaction, or a SQLite file opened read-only in
place. Nothing is copied and no temporary file is written. Retained deploy and
landing gate files are read one at a time.

Each refusal is classified by what cleared it, and names the rule it used:
- catch: the attempt that cleared it changed paths the check covers;
- stall: it cleared with no covered change (a rerun of the same candidate,
  the same content approved again, a later pass whose diff missed the check's
  covered paths), or the refusal judged no code (gate infrastructure,
  operational failure, a red module that was not the candidate's);
- unknown: it did not clear in the window, or the change is not recorded.

A check covers its own file, the files it imports directly, data files it
names, and the modules whose registry entry declares it a focused test.
"""
from __future__ import annotations

import os
import sys

# tools/operator.py must not shadow the standard library on direct execution.
if __name__ == "__main__" and sys.path and os.path.realpath(sys.path[0]) == os.path.dirname(
        os.path.realpath(__file__)):
    sys.path.pop(0)

import argparse
import ast
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
from itertools import islice
from pathlib import Path, PurePosixPath
import re
import sqlite3
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from agentos.brain_gate import _fixed_json, receipt_diagnostics_binding  # noqa: E402

SCHEMA = "agentos.check-ledger.v2"
EVENT_KINDS = ("oracle.readiness_correction", "delivery.gate_corrective_requested", "delivery.merged",
               "delivery.merge_observed")
DECISION_KINDS = ("auto_merge_blocked",)
# Composition-gate outcomes that say nothing about the candidate's code.
NO_VERDICT = frozenset({"operational_failure", "stale_inputs", "canonical_gate_wedged", "delivery_error"})
# Reviews and merges shortly before the window still describe its refusals.
LOOKBACK_SECONDS = 3 * 86400
MAX_RECORDS = 50_000
MAX_ARTIFACTS = 20_000
LINK_BATCH = 1000
HEX = re.compile(r"[0-9a-f]{40,64}\Z")
ATTRIBUTIONS = {"catch": "catches", "stall": "stalls", "unknown": "unknown"}


def timestamp(value):
    if type(value) in (int, float):
        return float(value) if math.isfinite(value) and value >= 0 else None
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return date.timestamp() if date.utcoffset() is not None else None
    except (ValueError, OverflowError):
        return None


def iso(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def names(records, *keys):
    return {item for record in records for key in keys
            for item in (record.get(key) or []) if isinstance(item, str) and item}


# Graph sources ---------------------------------------------------------------

def _node_filter(kind, preflight, mark):
    events, decisions = ",".join([mark] * len(EVENT_KINDS)), ",".join([mark] * len(DECISION_KINDS))
    return (f"(type='Review' OR (type='Event' AND {kind} IN ({events})) OR "
            f"(type='Decision' AND ({kind} IN ({decisions}) OR {preflight})))")


class SQLiteGraph:
    """A legacy graph file opened read-only in place."""

    def __init__(self, path):
        path = Path(path)
        if not path.is_file():
            raise OSError(f"no graph at {path}")
        # Without a live WAL the file is opened immutable, so SQLite creates no sidecar files.
        wal = Path(str(path) + "-wal")
        live = wal.exists() and wal.stat().st_size > 0
        self.conn = sqlite3.connect(path.resolve().as_uri() + ("?mode=ro" if live else "?mode=ro&immutable=1"),
                                    uri=True, timeout=10)

    def nodes(self, low, high, limit):
        where = _node_filter("json_extract(payload,'$.kind')",
                             "json_extract(payload,'$.verification_preflight') IS NOT NULL", "?")
        return self.conn.execute(
            f"SELECT id,type,created_at,payload FROM nodes WHERE created_at>=? AND created_at<=? AND {where} "
            "ORDER BY created_at,id LIMIT ?", (low, high, *EVENT_KINDS, *DECISION_KINDS, limit))

    def unindexed(self, low, high):
        return 0

    def missions(self, ids):
        found = self.conn.execute(
            "SELECT e.dst,x.src FROM edges e JOIN edges x ON x.dst=e.src AND x.type='executed_as' "
            "WHERE e.type IN ('produced','reviewed_by') AND e.dst IN (SELECT value FROM json_each(?)) "
            "UNION ALL SELECT src,dst FROM edges WHERE type='decides' AND src IN (SELECT value FROM json_each(?))",
            (json.dumps(ids), json.dumps(ids)))
        return dict(found.fetchall())

    def close(self):
        self.conn.close()


class NativeGraph:
    """The configured PostgreSQL authority, read in one read-only snapshot."""

    def __init__(self, root):
        import psycopg
        from agentos.storage.runtime import private_text, read_config, selected_config
        config = read_config(selected_config(root))
        self.workspace = str(config["workspace"])
        self.conn = psycopg.connect(private_text(config["dsn_file"]).strip(), connect_timeout=10,
                                    options="-c search_path=agentos,pg_catalog -c default_transaction_read_only=on")
        self.conn.read_only = True
        self.conn.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
        self.conn.execute("SELECT set_config('agentos.workspace_id',%s,true),set_config('agentos.principal_id',%s,true),"
                          "set_config('statement_timeout','300s',true)", (self.workspace, str(config["principal"])))

    def nodes(self, low, high, limit):
        where = _node_filter("query_payload->>'kind'", "query_payload ? 'verification_preflight'", "%s")
        cursor = self.conn.cursor(name="check_ledger_window")
        cursor.itersize = 500
        cursor.execute(f"SELECT id,type,created_at,convert_from(payload,'UTF8') FROM graph_nodes WHERE workspace_id=%s "
                       f"AND created_at>=%s AND created_at<=%s AND {where} ORDER BY created_at,id LIMIT %s",
                       (self.workspace, low, high, *EVENT_KINDS, *DECISION_KINDS, limit))
        return cursor

    def unindexed(self, low, high):
        # Records whose query document is absent cannot be selected by kind.
        return self.conn.execute("SELECT count(*) FROM graph_nodes WHERE workspace_id=%s AND type IN "
                                 "('Event','Decision','Review') AND created_at>=%s AND created_at<=%s AND query_payload "
                                 "IS NULL", (self.workspace, low, high)).fetchone()[0]

    def missions(self, ids):
        found = self.conn.execute(
            "SELECT e.dst,x.src FROM graph_edges e JOIN graph_edges x ON x.workspace_id=e.workspace_id "
            "AND x.project_id=e.project_id AND x.dst=e.src AND x.type='executed_as' WHERE e.workspace_id=%s "
            "AND e.dst=ANY(%s) AND e.type IN ('produced','reviewed_by') UNION ALL SELECT src,dst FROM graph_edges "
            "WHERE workspace_id=%s AND src=ANY(%s) AND type='decides'", (self.workspace, ids, self.workspace, ids))
        return dict(found.fetchall())

    def close(self):
        self.conn.rollback()
        self.conn.close()


@contextmanager
def graph_source(root, graph_path):
    from agentos.storage.runtime import selected_config
    native = graph_path is None and selected_config(root) is not None
    source = NativeGraph(root) if native else SQLiteGraph(graph_path or Path(root) / "graph.sqlite3")
    try:
        yield source, "postgresql" if native else "sqlite"
    finally:
        source.close()


def manifest_content(payload):
    manifest = payload.get("manifest")
    if not isinstance(manifest, dict) or not isinstance(manifest.get("entries"), list):
        return None
    return {str(entry.get("new_path") or entry.get("old_path")):
            (entry.get("after") or {}).get("content_sha256") or (entry.get("after") or {}).get("object_id")
            for entry in rows(manifest["entries"])}


def composition_class(payload):
    diagnostic = str(payload.get("diagnostic") or "")
    if "CONFLICT" in diagnostic:
        return "merge_conflict"
    found = re.search(r"auto-merge: ([a-z_]+);", str(payload.get("why_now") or ""))
    if found:
        return found.group(1)
    return "delivery_error" if payload.get("blocker") == "composition_delivery_error" else str(
        payload.get("blocker") or "unrecorded")


def read_graph(source, low, high, coverage):
    """Slim, time-ordered records of the window; payloads are not retained."""
    found = {"reviews": [], "corrections": defaultdict(list), "reds": [], "blocks": [], "merges": [], "preflight": []}
    for index, (identity, kind, created, text) in enumerate(source.nodes(iso(low), iso(high), MAX_RECORDS + 1)):
        if index >= MAX_RECORDS:
            coverage["complete"] = False
            break
        coverage["records_read"] += 1
        at = timestamp(created)
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            payload = None
        if at is None or not isinstance(payload, dict):
            coverage["invalid"] += 1
            continue
        base = {"id": identity, "at": at}
        if kind == "Review":
            found["reviews"].append({**base, "head": payload.get("head_commit"), "approved": payload.get("approve") is True,
                                     "outcome": str(payload.get("outcome") or "unrecorded"),
                                     "content": manifest_content(payload)})
        elif payload.get("kind") == "oracle.readiness_correction":
            if payload.get("blocking") is not None:
                blocking = [row.get("id") for row in rows(payload["blocking"])
                            if row.get("severity", "blocking") in ("blocking", "error")]
            else:
                blocking = payload.get("blocking_check_ids") or []
            job = payload.get("planning_job_id") or payload.get("conversation_id") or identity
            found["corrections"][job].append({**base, "blocking": [b for b in blocking if isinstance(b, str)],
                "accepted": payload.get("accepted") is True,
                "changed": bool(payload.get("proof_changes") or payload.get("kept_additions"))})
        elif payload.get("kind") == "delivery.gate_corrective_requested":
            own = payload.get("own_red_modules")
            found["reds"].append({**base, "head": payload.get("reviewed_head"),
                                  "modules": sorted(names([payload], "red_modules")),
                                  "own": set(own) if isinstance(own, list) else None})
        elif payload.get("kind") in ("delivery.merged", "delivery.merge_observed"):
            found["merges"].append(base)
        elif payload.get("kind") == "auto_merge_blocked":
            found["blocks"].append({**base, "class": composition_class(payload)})
        else:
            codes = [row.get("code", row.get("rule")) for row in rows(payload.get("verification_preflight"))
                     if row.get("severity", "blocking") in ("blocking", "error")]
            if codes:
                found["preflight"].append({**base, "codes": [c for c in codes if isinstance(c, str)]})
    coverage["unindexed_records_not_read"] = source.unindexed(iso(low), iso(high))
    linked = [r["id"] for key in ("reviews", "reds", "merges", "blocks") for r in found[key]]
    missions = {}
    for offset in range(0, len(linked), LINK_BATCH):
        missions.update(source.missions(linked[offset:offset + LINK_BATCH]))
    for key in ("reviews", "reds", "merges", "blocks"):
        for record in found[key]:
            record["mission"] = missions.get(record["id"])
    return found


# Retained gate files ---------------------------------------------------------

def gate_run(candidate, verdict, at, date_source, ref, seconds, attempts_key="checks"):
    checks, rerun = rows(verdict.get(attempts_key)), rows((verdict.get("rerun") or {}).get("checks"))
    top = verdict.get("result") if isinstance(verdict.get("result"), dict) else verdict
    initial = names(checks, "failed_modules", "wedged_modules") | {
        row["check"] for check in checks for row in rows(check.get("module_results"))
        if row.get("passed") is False and isinstance(row.get("check"), str)}
    if not rerun:
        initial |= names([top], "failed_modules", "wedged_modules")
    rerun_ran, rerun_failed = names(rerun, "checks"), names(rerun, "failed_modules", "wedged_modules")
    executed = names([verdict], "executed_checks") | names([top], "covered_checks") | names(checks, "checks")
    blocked = names(rows(top.get("infrastructure_blockers")), "modules")
    final = names([top], "failed_modules", "wedged_modules") | (initial - (rerun_ran - rerun_failed))
    return {"candidate": candidate, "at": at, "date_source": date_source, "ref": ref, "seconds": seconds,
            "initial": initial, "rerun_cleared": rerun_ran - rerun_failed, "passed": executed - final - blocked,
            "infrastructure": sorted({str(row.get("reason") or "unrecorded")
                                      for row in rows(top.get("infrastructure_blockers"))})}


def deploy_runs(root, coverage):
    directory = Path("verification-evidence/deploy")
    if not (root / directory).is_dir():
        coverage["available"] = False
        return []
    found, dates = [], Counter()
    inventory = sorted(islice((root / directory).glob("*.verdict.json"), MAX_ARTIFACTS + 1))
    coverage["complete"] = len(inventory) <= MAX_ARTIFACTS
    for path in inventory[:MAX_ARTIFACTS]:
        candidate = path.name[:-len(".verdict.json")]
        if not HEX.fullmatch(candidate):
            continue
        try:
            verdict = _fixed_json(root, directory / path.name)
            receipt = _fixed_json(root, directory / (candidate + ".json"))
            binding, association = receipt["binding"], receipt["diagnostics_binding"]
            if (receipt.get("schema") != "agentos.deploy-gate-receipt.v1" or binding.get("head_commit") != candidate
                    or not association.get("repository_identity") or association != receipt_diagnostics_binding(
                        association["repository_identity"], candidate, verdict)):
                raise ValueError("invalid_binding")
            at = None
            if (root / directory / (candidate + ".release.json")).is_file():
                release = _fixed_json(root, directory / (candidate + ".release.json"))
                if release.get("commit") == candidate:
                    at, source = timestamp(release.get("recorded_at")), "release_record.recorded_at"
            if at is None:
                at, source = (root / directory / (candidate + ".json")).lstat().st_mtime, "receipt_mtime"
            dates[source] += 1
            found.append(gate_run(candidate, verdict, at, source, str(directory / path.name),
                                  (receipt.get("result") or {}).get("duration_seconds")))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            coverage["invalid"].append({"source_ref": str(directory / path.name), "reason": type(exc).__name__})
    coverage.update(runs=len(found), date_sources=dict(dates))
    return found


def landing_runs(root, coverage):
    directory = root / "verification-evidence/landing"
    if not directory.is_dir():
        coverage["available"] = False
        return []
    found, dates = [], Counter()
    inventory = sorted(islice(directory.glob("*/*/*.json"), MAX_ARTIFACTS + 1))
    coverage["complete"] = len(inventory) <= MAX_ARTIFACTS
    for path in inventory[:MAX_ARTIFACTS]:
        relative = path.relative_to(root)
        if path.parent.name not in ("attempts", "records"):
            continue
        try:
            record = _fixed_json(root, relative)
            candidate = path.parent.parent.name
            if (record.get("schema") not in ("agentos.landing-gate-receipt.v2", "agentos.release-record.v1")
                    or not HEX.fullmatch(candidate) or record["binding"].get("head_commit") != candidate
                    or not isinstance(record.get("result"), dict)):
                raise ValueError("invalid_landing_record")
            at, source = timestamp(record["result"].get("recorded_at")), "result.recorded_at"
            if at is None:
                at, source = path.lstat().st_mtime, "record_mtime"
            dates[source] += 1
            found.append(gate_run(candidate, record, at, source, str(relative), None, "attempts"))
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            coverage["invalid"].append({"source_ref": str(relative), "reason": type(exc).__name__})
    coverage.update(runs=len(found), date_sources=dict(dates))
    return found


# Coverage from Git objects ---------------------------------------------------

class Repository:
    """A local clone: changed paths from Git objects, declared coverage from its checked-out files.

    A check covers its own file, the repository files it imports directly, data
    files it names, and every module whose architecture-registry entry (or a
    direct importer's entry) lists it as a focused test, as agentos.impact_map
    reads them.
    """

    def __init__(self, path):
        from agentos import impact_map
        self.path, self.map = Path(path), impact_map
        self.commit = impact_map.head_commit(self.path)
        try:
            self.modules, self.importers = impact_map.module_map(self.path), impact_map.import_graph(self.path)
        except (OSError, ValueError, KeyError, TypeError):
            self.modules, self.importers = None, {}
        self.top = {entry.name for entry in self.path.iterdir()} if self.path.is_dir() else set()
        self.roots = {}

    def changed(self, before, after):
        if not all(isinstance(v, str) and HEX.fullmatch(v) for v in (before, after)):
            return None
        env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
        try:
            data = subprocess.run(["git", "--no-replace-objects", "-C", str(self.path), "diff", "--no-ext-diff",
                                   "--no-textconv", "--name-only", "-z", before, after, "--"], env=env,
                                  capture_output=True, timeout=60, check=True).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        return [p for p in data.decode("utf-8", "replace").split("\0") if p]

    def root(self, check):
        """The check's own file, its direct repository imports and the data file names it mentions."""
        if check not in self.roots:
            module = check.split(".")[0]  # a red test id names its module first
            file = check if check.endswith(".py") else f"tests/{module}.py" if module.startswith("test_") else None
            try:
                tree = ast.parse((self.path / file).read_text()) if file else None
            except (OSError, SyntaxError, ValueError, UnicodeDecodeError):
                tree = None
            if tree is None:
                self.roots[check] = None
                return None
            package, direct, data = PurePosixPath(file).parent.parts, set(), set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    base = ".".join(package[:len(package) - node.level + 1]) if node.level else ""
                    module = ".".join(part for part in (base, node.module or "") if part)
                    imported = [module, *(module + "." + alias.name for alias in node.names)]
                else:
                    imported = []
                    if (isinstance(node, ast.Constant) and isinstance(node.value, str) and "." in node.value
                            and 0 < len(node.value) <= 200 and not any(c.isspace() for c in node.value)):
                        data.add(PurePosixPath(node.value).name)
                for name in imported:
                    if name.split(".")[0] in self.top:
                        direct.update((name.replace(".", "/") + ".py", name.replace(".", "/") + "/__init__.py"))
            self.roots[check] = (file, direct, data)
        return self.roots[check]

    def covers(self, check, changed):
        root = self.root(check)
        if root is None or self.modules is None:
            return None
        file, direct, data = root
        for path in changed:
            if path == file or path in direct or (not path.endswith(".py") and PurePosixPath(path).name in data):
                return True
            name = self.map._module_name(path) if path.endswith(".py") else None
            owners = [path, *(other.replace(".", "/") + ".py" for other in self.importers.get(name, ()))]
            if any(PurePosixPath(file).stem in ((self.modules.get(owner) or {}).get("focused_test_modules") or [])
                   for owner in owners):
                return True
        return False


# Classification --------------------------------------------------------------

def episode(category, check, source, ref, at, date_source="graph.created_at", subject=None):
    return {"category": category, "check": check, "source": source, "ref": ref, "at": at,
            "date_source": date_source, "subject": subject}


def settle(event, attribution, rule, cleared_at=None):
    event.update(attribution=attribution, rule=rule, cleared_at=cleared_at)
    return event


def by_coverage(event, repository, changed, cleared_at):
    if changed is None:
        return settle(event, "unknown", "change_unavailable", cleared_at)
    if not changed:
        return settle(event, "stall", "same_content", cleared_at)
    covered = repository.covers(event["check"], changed) if repository else None
    if covered is None:
        return settle(event, "unknown", "coverage_unavailable", cleared_at)
    return settle(event, "catch" if covered else "stall",
                  "changed_covered_paths" if covered else "changed_outside_coverage", cleared_at)


def gate_episodes(runs, category, source, start, end, repository):
    runs = sorted(runs, key=lambda run: (run["at"], run["candidate"]))
    for index, run in enumerate(runs):
        if not start <= run["at"] <= end:
            continue
        for reason in run["infrastructure"]:
            yield settle(episode(category, "gate_infrastructure:" + reason, source, run["ref"], run["at"],
                                 run["date_source"], run["candidate"]), "stall", "no_code_verdict")
        for module in sorted(run["initial"]):
            event = episode(category, module, source, run["ref"], run["at"], run["date_source"], run["candidate"])
            event["gate_seconds"] = run["seconds"]
            later = next((r for r in runs[index + 1:] if r["at"] <= end and module in r["passed"]), None)
            if module in run["rerun_cleared"]:
                yield settle(event, "stall", "rerun_same_candidate_passed", run["at"])
            elif later is None:
                yield settle(event, "unknown", "not_cleared_in_window")
            elif later["candidate"] == run["candidate"]:
                yield settle(event, "stall", "rerun_same_candidate_passed", later["at"])
            else:
                changed = repository.changed(run["candidate"], later["candidate"]) if repository else None
                yield by_coverage(event, repository, changed, later["at"])


def readiness_episodes(corrections, start, end):
    for job, events in corrections.items():
        open_, previous = {}, None
        for event in sorted(events, key=lambda e: (e["at"], e["id"])):
            for rule in [r for r in open_ if r not in event["blocking"]]:
                yield close_readiness(open_.pop(rule), previous)
            for rule in event["blocking"]:
                if rule not in open_ and start <= event["at"] <= end:
                    open_[rule] = episode("readiness_rule", rule, "graph", "graph:" + event["id"], event["at"],
                                          subject=job)
            if event["accepted"]:
                for rule in list(open_):
                    yield close_readiness(open_.pop(rule), event)
            previous = event
        for event in open_.values():
            yield settle(event, "unknown", "not_cleared_in_window")


def close_readiness(event, correction):
    # The correction records verification-command changes, never a spec digest.
    if correction["changed"]:
        return settle(event, "catch", "correction_changed_proof", correction["at"])
    return settle(event, "unknown", "correction_change_unrecorded", correction["at"])


def candidate_at(reviews, at, head=None):
    found = [r for r in reviews if r["at"] <= at and (head is None or r["head"] == head)]
    return found[-1] if found else None


def content_change(before, after):
    if before is None or after is None or before["content"] is None or after["content"] is None:
        return None
    paths = set(before["content"]) | set(after["content"])
    return sorted(p for p in paths if before["content"].get(p) != after["content"].get(p))


def review_episodes(reviews, start, end):
    for mission, history in reviews.items():
        for index, review in enumerate(history):
            if review["approved"] or not start <= review["at"] <= end:
                continue
            event = episode("binding_review", "review:" + review["outcome"], "graph", "graph:" + review["id"],
                            review["at"], subject=mission)
            later = next((r for r in history[index + 1:] if r["approved"] and r["at"] <= end), None)
            changed = content_change(review, later)
            if mission is None:
                yield settle(event, "unknown", "no_mission_link")
            elif later is None:
                yield settle(event, "unknown", "not_cleared_in_window")
            elif changed is None:
                yield settle(event, "unknown", "content_unrecorded", later["at"])
            else:
                yield settle(event, "catch" if changed else "stall",
                             "content_changed_then_approved" if changed else "same_content_approved", later["at"])


def merge_episodes(found, reviews, start, end, repository):
    merges = defaultdict(list)
    for merge in sorted(found["merges"], key=lambda r: r["at"]):
        merges[merge["mission"]].append(merge["at"])

    def merged_after(record):
        return next((at for at in merges.get(record["mission"], []) if record["at"] < at <= end), None)

    for red in found["reds"]:
        if not start <= red["at"] <= end:
            continue
        history, cleared = reviews.get(red["mission"], []), merged_after(red)
        final = candidate_at(history, cleared) if cleared else None
        for module in red["modules"]:
            event = episode("merge_gate", module, "graph", "graph:" + red["id"], red["at"], subject=red["mission"])
            if red["own"] is not None and module not in red["own"]:
                yield settle(event, "stall", "red_on_base_not_candidate", cleared)
            elif cleared is None:
                yield settle(event, "unknown", "not_cleared_in_window")
            elif final is not None and final["head"] == red["head"]:
                yield settle(event, "stall", "merged_same_candidate", cleared)
            else:
                before = candidate_at(history, red["at"], red["head"])
                yield by_coverage(event, repository, content_change(before, final), cleared)
    for block in found["blocks"]:
        if not start <= block["at"] <= end:
            continue
        event = episode("merge_gate", "composition_gate:" + block["class"], "graph", "graph:" + block["id"],
                        block["at"], subject=block["mission"])
        history, cleared = reviews.get(block["mission"], []), merged_after(block)
        changed = content_change(candidate_at(history, block["at"]),
                                 candidate_at(history, cleared) if cleared else None)
        if block["class"] in NO_VERDICT:
            yield settle(event, "stall", "no_code_verdict", cleared)
        elif cleared is None:
            yield settle(event, "unknown", "not_cleared_in_window")
        elif changed is None:
            yield settle(event, "unknown", "candidate_unrecorded", cleared)
        else:
            yield settle(event, "catch" if changed else "stall",
                         "candidate_changed_then_merged" if changed else "merged_same_content", cleared)


def graph_episodes(found, start, end, repository):
    reviews = defaultdict(list)
    for review in sorted(found["reviews"], key=lambda r: (r["at"], r["id"])):
        reviews[review["mission"]].append(review)
    yield from readiness_episodes(found["corrections"], start, end)
    yield from review_episodes(reviews, start, end)
    yield from merge_episodes(found, reviews, start, end, repository)
    for card in found["preflight"]:
        if start <= card["at"] <= end:
            for code in card["codes"]:
                yield settle(episode("preflight_finding", code, "graph", "graph:" + card["id"], card["at"]),
                             "unknown", "spec_change_unrecorded")


# Report ----------------------------------------------------------------------

def summarize(events):
    groups, rules = {}, defaultdict(Counter)
    for event in events:
        key = (event["category"], event["check"])
        group = groups.setdefault(key, {"category": key[0], "check": key[1], "refusals": 0, "catches": 0,
            "stalls": 0, "unknown": 0, "blocked_hours": 0.0, "stall_blocked_hours": 0.0, "gate_hours": 0.0,
            "rules": Counter(), "events": []})
        group["refusals"] += 1
        group[ATTRIBUTIONS[event["attribution"]]] += 1
        group["rules"][event["rule"]] += 1
        rules[event["rule"]][event["attribution"]] += 1
        hours = (event["cleared_at"] - event["at"]) / 3600 if event["cleared_at"] is not None else None
        if hours is not None and hours >= 0:
            group["blocked_hours"] += hours
            group["stall_blocked_hours"] += hours if event["attribution"] == "stall" else 0
        seconds = event.get("gate_seconds")
        group["gate_hours"] += seconds / 3600 if type(seconds) in (int, float) and seconds >= 0 else 0
        group["events"].append({**{k: v for k, v in event.items() if k not in ("category", "check")},
                                "at": iso(event["at"]),
                                "cleared_at": iso(event["cleared_at"]) if event["cleared_at"] is not None else None,
                                "blocked_hours": round(hours, 3) if hours is not None else None})
    ranked = sorted(groups.values(), key=lambda g: (-g["stalls"], -g["stall_blocked_hours"], -g["refusals"],
                                                     g["category"], g["check"]))
    by_category = defaultdict(Counter)
    for group in ranked:
        group["rules"] = dict(group["rules"])
        for key in ("blocked_hours", "stall_blocked_hours", "gate_hours"):
            group[key] = round(group[key], 2)
        by_category[group["category"]].update({k: group[k] for k in ("refusals", "catches", "stalls", "unknown")})
    totals = {key: sum(g[key] for g in ranked) for key in ("refusals", "catches", "stalls", "unknown")}
    return ranked, totals, {k: dict(v) for k, v in sorted(by_category.items())}, {
        rule: dict(counts) for rule, counts in sorted(rules.items())}


NO_REPOSITORY = ("No --repository was given: changed paths are unknown, so most refusals read as unknown "
                 "rather than catches or stalls. Pass a local clone, such as the managed repository.")


def report(state_root, *, graph_path=None, days=30, as_of=None, repository=None):
    end = timestamp(as_of) if as_of is not None else datetime.now(timezone.utc).timestamp()
    if type(days) not in (int, float) or not math.isfinite(days) or days <= 0 or end is None:
        raise ValueError("positive finite --days and timezone-aware --as-of required")
    start, root = end - days * 86400, Path(state_root).absolute()
    graph = {"available": True, "complete": True, "records_read": 0, "invalid": 0, "backend": None}
    deploy = {"available": True, "complete": True, "invalid": [], "runs": 0}
    landing = {"available": True, "complete": True, "invalid": [], "runs": 0}
    repo = Repository(repository) if repository is not None else None
    events = []
    try:
        with graph_source(root, graph_path) as (source, backend):
            graph["backend"] = backend
            found = read_graph(source, start - LOOKBACK_SECONDS, end, graph)
        events.extend(graph_episodes(found, start, end, repo))
    except Exception as exc:  # noqa: BLE001 - a graph failure is reported, never fatal
        graph.update(available=False, complete=False, error=f"{type(exc).__name__}: {exc}"[:300])
    events.extend(gate_episodes(deploy_runs(root, deploy), "deploy_gate", "deploy_gate_file", start, end, repo))
    events.extend(gate_episodes(landing_runs(root, landing), "merge_gate", "landing_record", start, end, repo))
    checks, totals, categories, rules = summarize(events)
    return {"schema": SCHEMA, "read_only": True,
        "window": {"start": iso(start), "end": iso(end), "days": days, "bounds": "inclusive",
                   "graph_read_from": iso(start - LOOKBACK_SECONDS)},
        "sources": {"graph": graph, "deploy_gate": deploy, "landing": landing,
                    "coverage": {"repository": str(repository) if repository else None,
                                 "commit": repo.commit if repo else None}},
        "rules": rules, "categories": categories, "totals": totals, "checks": checks,
        "limitations": ([NO_REPOSITORY] if repo is None else []) + [
            "Readiness corrections record no spec digest, so a fix and a reword look the same unless "
            "verification commands changed.",
            "A deploy-gate run without a release record is dated by its receipt file time; a re-gated "
            "candidate keeps only its last run.",
            "Coverage is declared, not traced: a stall means no file the check names, imports directly, or "
            "declares as focused changed; an undeclared indirect fix reads as a stall.",
            "Review and merge-gate content comes from review manifests; a mission without one stays unknown.",
            "Refusals before the window are not counted; clearing after the window end is not seen."]}


def table(result, limit=25):
    lines = [f"Check ledger {result['window']['start'][:10]} to {result['window']['end'][:10]}: "
             + ", ".join(f"{k} {v}" for k, v in result["totals"].items()),
             *(["WARNING: " + NO_REPOSITORY] if result["sources"]["coverage"]["repository"] is None else []), "",
             f"{'#':>3}  {'check':<56} {'refusals':>8} {'catches':>7} {'stalls':>6} {'unknown':>7} {'stall h':>8}"]
    for rank, group in enumerate(result["checks"][:limit], 1):
        name = f"{group['category']}/{group['check']}"
        lines.append(f"{rank:>3}  {name[:56]:<56} {group['refusals']:>8} {group['catches']:>7} "
                     f"{group['stalls']:>6} {group['unknown']:>7} {group['stall_blocked_hours']:>8.1f}")
    return "\n".join(lines)


def main(argv=None):
    from agentos.paths import state_root
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--state-root", type=Path)
    parser.add_argument("--graph", type=Path, help="read this SQLite graph file instead of the configured graph")
    parser.add_argument("--days", type=float, default=30)
    parser.add_argument("--as-of", help="ISO-8601 time including UTC offset")
    parser.add_argument("--repository", type=Path, help="local Git clone for changed paths and coverage")
    parser.add_argument("--format", choices=("json", "table"), default="json")
    args = parser.parse_args(argv)
    if args.as_of is not None and timestamp(args.as_of) is None:
        parser.error("--as-of requires a timezone-aware ISO-8601 timestamp")
    try:
        result = report(args.state_root or state_root(), graph_path=args.graph, days=args.days, as_of=args.as_of,
                        repository=args.repository)
    except (ValueError, OverflowError) as exc:
        parser.error(str(exc))
    print(table(result) if args.format == "table" else json.dumps(result, indent=2, sort_keys=True, allow_nan=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
