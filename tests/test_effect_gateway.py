"""Every consequential provider operation has a typed entry (roadmap E06, first slice)."""

import ast
from dataclasses import replace
from pathlib import Path
import unittest
from unittest.mock import patch

from agentos import effect_gateway as gateway
from agentos.access_broker import AccessBroker, AccessGrant, AccessReceipt

ROOT = Path(__file__).resolve().parents[1]
#: Pull request subcommands that change provider state.
MUTATING_PR = {"create", "merge", "close", "comment", "ready", "edit", "review", "reopen"}
PUSH_TARGETS = ("origin", "--atomic", "-u")


def _words(node: ast.Call) -> list[str]:
    words = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
    for literal in (arg for arg in node.args if isinstance(arg, ast.List)):
        words += [item.value for item in literal.elts
                  if isinstance(item, ast.Constant) and isinstance(item.value, str)]
    return words


def _mutates(words: list[str]) -> bool:
    if len(words) >= 2 and words[0] == "pr" and words[1] in MUTATING_PR:
        return True
    return "push" in words[:4] and any(word in PUSH_TARGETS for word in words)


def mutation_sites():
    """path:function for every call that starts a mutating provider command."""
    found = set()
    for path in sorted((ROOT / "agentos").rglob("*.py")):
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and any(
                    isinstance(node, ast.Call) and _mutates(_words(node)) for node in ast.walk(function)):
                found.add(f"{path.relative_to(ROOT)}:{function.name}")
    return found


class InventoryTest(unittest.TestCase):
    def test_every_mutation_in_the_code_has_a_typed_entry(self):
        undeclared = sorted(mutation_sites() - set(gateway.by_call_site()))
        self.assertEqual(undeclared, [], "add an effect_gateway.Operation for each new provider mutation")

    def test_every_entry_points_at_a_real_function(self):
        for operation in gateway.OPERATIONS:
            with self.subTest(operation=operation.id):
                path, name = operation.call_site.split(":")
                self.assertIn(f"def {name}(", (ROOT / path).read_text())
                self.assertIn(operation.gateway, (gateway.BROKERED, gateway.BOUND, gateway.MECHANICAL))
                for field in ("binds", "approval", "reconciliation"):
                    self.assertTrue(getattr(operation, field).strip())

    def test_the_broker_carries_acp_draft_delivery_exact_head_merge_and_both_bound_pushes(self):
        report = gateway.coverage()
        self.assertEqual(report["operations"], len(gateway.OPERATIONS))
        self.assertEqual(report["brokered"], 6)
        self.assertNotIn("acp.session.tool_call", report["not_yet_brokered"])
        acp = next(op for op in gateway.OPERATIONS if op.id == "acp.session.tool_call")
        self.assertEqual(acp.gateway, gateway.BROKERED)
        self.assertIn("interrupt id and digest", acp.binds)
        self.assertIn("AccessGrant", acp.approval)
        self.assertIn("expiring with the interrupt", acp.approval)
        self.assertNotIn("git.push.gated_main", report["not_yet_brokered"])
        gated = next(op for op in gateway.OPERATIONS if op.id == "git.push.gated_main")
        self.assertEqual(gated.gateway, gateway.BROKERED)
        self.assertNotIn("git.push.delivery_head", report["not_yet_brokered"])
        push = next(op for op in gateway.OPERATIONS if op.id == "git.push.delivery_head")
        self.assertEqual(push.gateway, gateway.BROKERED)
        self.assertNotIn("github.pull_request.merge", report["not_yet_brokered"])
        merge = next(op for op in gateway.OPERATIONS if op.id == "github.pull_request.merge")
        self.assertEqual(merge.gateway, gateway.BROKERED)
        from agentos.access_broker import CREATE_GITHUB_DRAFT
        self.assertIn(CREATE_GITHUB_DRAFT,
                      {op.id for op in gateway.OPERATIONS if op.gateway == gateway.BROKERED})

    def test_the_scan_finds_the_known_sites(self):
        sites = mutation_sites()
        for expected in ("agentos/runner/deliver.py:merge_exact_head",
                         "agentos/runner/deliver.py:close_superseded_pull_request",
                         "agentos/service.py:_gh_ready"):
            self.assertIn(expected, sites)

    def test_only_the_broker_adapter_calls_push_gated_main(self):
        sites = set()
        for path in (ROOT / "agentos").rglob("*.py"):
            tree = ast.parse(path.read_text())
            def scan(node, functions=()):
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    functions = (*functions, node.name)
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "push_gated_main"):
                    sites.add((str(path.relative_to(ROOT)), functions))
                for child in ast.iter_child_nodes(node):
                    scan(child, functions)
            scan(tree)
        self.assertEqual(sites, {("agentos/runner/deliver.py", ("brokered_push_gated_main", "mutate"))})


class ACPResultContractTest(unittest.TestCase):
    def test_success_requires_each_bound_id_and_sanitizes_the_result(self):
        target = {"request_id": "permission-1", "session_id": "session-1", "option_id": "once"}
        grant = AccessGrant.derive(
            workspace="workspace", repository="", mission_id="mission", run_id="run",
            principal="agentos-acp", operation="acp.session.tool_call", target=target,
            reviewed_candidate_digest="interrupt-digest", destination={"session_id": "session-1"},
            expires_at="2026-12-01T00:00:00+00:00", use_limit=1, approving_answer_id="approve")
        broker = AccessBroker(None)

        def record(value, status, code, result=None):
            return AccessReceipt(status, code, value.id, value.run_id, result)

        with patch.object(broker, "_record", side_effect=record):
            success = broker._success(grant, {**target, "token": "must not be persisted"})
            self.assertTrue(success.ok)
            self.assertEqual(success.result, target)
            for key in target:
                with self.subTest(key=key):
                    changed = {**target, key: "different"}
                    missing = {name: value for name, value in target.items() if name != key}
                    for value in (changed, missing, None):
                        failure = broker._success(grant, value)
                        self.assertEqual((failure.status, failure.code, failure.result),
                                         ("failure", "access.provider_target_mismatch", None))
                    unbound = replace(grant, target=missing)
                    self.assertFalse(broker._success(unbound, target).ok)
            numeric = replace(grant, target={**target, "request_id": 1})
            self.assertFalse(broker._success(numeric, {**target, "request_id": True}).ok)


if __name__ == "__main__":
    unittest.main()
