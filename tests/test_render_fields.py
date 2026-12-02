"""Web render reads must exist in their specific MissionService projection.

This deliberately uses small regexes, not a JavaScript parser. The supported
forms are the literal payload-read forms used by app.js: dot/optional-chain,
string-key, nested chains, and local aliases rooted in decision/mission/view.
"""

import re
import unittest
from pathlib import Path

from tests.factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph
from tests.test_service_loop import StubEngine, StubOracle, proposal

APP = Path(__file__).parents[1] / "agentos" / "web" / "app.js"
IGNORED = {"length", "map", "some", "find", "filter", "join", "slice",
           "toFixed", "toLocaleString", "toLowerCase", "toUpperCase"}


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


def function_source(source, name):
    match = re.search(rf"(?:async\s+)?function\s+{re.escape(name)}\s*\([^)]*\)\s*\{{", source)
    if not match:
        raise AssertionError(f"render function {name} not found")
    following = re.search(r"\n(?:async\s+)?function\s+\w+\s*\(", source[match.end():])
    end = match.end() + following.start() if following else len(source)
    return source[match.start():end]


def field_reads(source, functions, roots):
    text = "\n".join(function_source(source, name) for name in functions)
    aliases = dict(roots)
    alias_re = re.compile(
        r"\b(?:const|let|var)\s+(\w+)\s*=\s*(\w+)"
        r"((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])*)")
    ternary_alias_re = re.compile(
        r"\b(?:const|let|var)\s+(\w+)\s*=\s*(\w+)\s*\?\s*\2"
        r"((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])*)")
    changed = True
    while changed:
        changed = False
        for alias, parent, suffix in alias_re.findall(text):
            if parent in aliases and alias not in aliases:
                aliases[alias] = aliases[parent] + _normalize(suffix)
                changed = True
        for alias, parent, suffix in ternary_alias_re.findall(text):
            if parent in aliases:
                value = aliases[parent] + _normalize(suffix)
                if aliases.get(alias) != value:
                    aliases[alias] = value
                    changed = True
    reads = set()
    for alias, prefix in aliases.items():
        pattern = re.compile(
            rf"\b{re.escape(alias)}((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])+)")
        for match in pattern.finditer(text):
            path = prefix + _normalize(match.group(1))
            parts = [part for part in path.split(".") if part]
            while parts and parts[-1] in IGNORED: parts.pop()
            if parts: reads.add(".".join(parts))
    return reads


def _normalize(chain):
    chain = re.sub(r"\[['\"](\w+)['\"]\]", r".\1", chain)
    return chain.replace("?.", ".")


def emitted_paths(value, prefix=""):
    paths = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            paths.update(emitted_paths(child, path))
    elif isinstance(value, list):
        for child in value: paths.update(emitted_paths(child, prefix))
    return paths


def missing_reads(source, functions, roots, fixtures, producer):
    emitted = set().union(*(emitted_paths(item) for item in fixtures))
    return [f"{field} absent from {producer}" for field in
            sorted(field_reads(source, functions, roots) - emitted)]


class RenderFieldContractTest(NativeGraphCase):
    def setUp(self):
        super().setUp()
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        repo = self.root.resolve() / "repo"
        repo.mkdir()
        # new_idea only needs a real repository HEAD.
        import subprocess
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True,
                       capture_output=True)
        (repo / "README.md").write_text("x\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "base"], cwd=repo, check=True)
        self.service = self.make_service(
            oracle_transports={"stub": StubOracle("stub", [proposal()])},
            engines={"stub": StubEngine("")})
        self.identities.bind_checkout(
            self.scope.workspace, self.service.registry.host, repo.as_posix(), self.project)
        self.view = self.service.new_idea(
            idea_text="contract", repo_root=repo.as_posix(), engine="stub")
        self.source = APP.read_text()

    def test_current_reads_exist_in_context_specific_live_projections(self):
        ordinary = self.service.open_decisions()
        merge = self.graph.put_node("Decision", {
            "kind": "auto_merge_blocked", "title": "Auto-merge blocked: x",
            "options": ["acknowledge"], "pr_url": "https://example.test/1",
            "pr_number": 1, "conflicts": ["x.py"], "gate_command": "test",
            "diagnostic": "conflict",
        }, {"creator": "test"})
        self.graph.put_edge(merge.id, self.view["mission_id"], "decides")
        decisions = self.service.open_decisions()
        active = self.service.list_missions()
        run = self.graph.put_node("Run", {"engine": "stub"}, {"creator": "test"})
        evidence = self.graph.put_node("Evidence", {
            "passed": True, "observations": [{}]}, {"creator": "test"})
        review = self.graph.put_node("Review", {
            "approve": True, "reviewer_engine": "reviewer",
            "requested_reviewer_engine": "reviewer", "fallback_from": [],
            "notes": "ok", "blockers": [], "binding": True, "drift": None, "evidence": None,
        }, {"creator": "test"})
        self.graph.put_edge(run.id, evidence.id, "produced")
        self.graph.put_edge(run.id, review.id, "reviewed_by")
        self.advance(self.view["mission_id"], ("APPROVED", "approve"))
        self.advance(self.view["mission_id"], ("RUNNING", "launch"), run_id=run.id)
        full = [self.service.show(self.view["mission_id"])]
        historical_payload = dict(self.view["mission"])
        historical_payload["created_at"] = "2026-01-01T00:00:00Z"
        self.workflow.create(self.scope, self.project, mission_id="historical-fixture",
                             goal=historical_payload["goal"], key="historical-fixture",
                             mission_payload=historical_payload)
        self.advance("historical-fixture", ("APPROVED", "approve"), ("RUNNING", "launch"),
                     ("FAILED", "provider_failed"))
        full.append(self.service.show("historical-fixture"))
        self.advance(self.view["mission_id"], ("FAILED", "provider_failed"))
        history = self.service.history()["results"]

        contracts = [
            (("decisionDetail", "renderDecisions"), {"decision": ""}, decisions,
             "MissionService.open_decisions() decision projection"),
            (("renderMissions", "missionCard"), {"mission": ""}, active,
             "MissionService.list_missions() active-list projection"),
            (("renderHistory", "historyCard"), {"mission": ""}, history,
             "MissionService.history() history-list projection"),
            (("renderWorkbench", "renderHistoryDetail"),
             {"view": "", "mission": "mission"}, full,
             "MissionService.show() full-mission projection"),
        ]
        for functions, roots, fixtures, producer in contracts:
            with self.subTest(producer=producer):
                self.assertEqual(
                    missing_reads(self.source, functions, roots, fixtures, producer), [])

    def test_synthetic_decision_read_names_field_and_producer(self):
        mutated = self.source.replace(
            "function decisionDetail(decision) {",
            "function decisionDetail(decision) { decision.original_bounds;", 1)
        errors = missing_reads(
            mutated, ("decisionDetail",), {"decision": ""},
            self.service.open_decisions(),
            "MissionService.open_decisions() decision projection")
        error = next(item for item in errors if "original_bounds" in item)
        self.assertIn("open_decisions", error)

    def test_missions_fetch_consumes_the_paginated_envelope(self):
        """The collection is `{missions, integrity, pagination}`, not a bare
        array, and every pagination field read by the client is emitted."""
        page = self.service.mission_summary_page()
        merge_source = function_source(self.source, "mergeMissionPage")
        for key in ("missions", "pagination"):
            self.assertIn(key, page)
            self.assertRegex(merge_source, rf"page(?:\?)?\.{key}\b")
        pagination_keys = set(page["pagination"])
        for match in re.finditer(r"pagination(?:\?\.|\.)(\w+)", self.source):
            self.assertIn(match.group(1), pagination_keys)

    def test_invented_active_field_cannot_borrow_from_another_endpoint(self):
        mutated = self.source.replace(
            "function missionCard(mission, isHistory = false) {",
            "function missionCard(mission, isHistory = false) { mission.outcome;", 1)
        # show/history emit outcome, but list_missions intentionally does not.
        errors = missing_reads(
            mutated, ("missionCard",), {"mission": ""}, self.service.list_missions(),
            "MissionService.list_missions() active-list projection")
        self.assertEqual(errors,
                         ["outcome absent from MissionService.list_missions() active-list projection"])


if __name__ == "__main__":
    unittest.main()
