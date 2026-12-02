"""Program continuity snapshots: one digest-bound orientation per child.

Every child of a Program must be able to start or resume from durable facts
alone — no transcript, no provider session. These tests prove the whole
contract: which children get a snapshot, what one carries, what it refuses
to carry, that it is reproducible byte-for-byte from the same facts in any
order, that it fits its budget and says what the budget dropped, that it
never widens the parent authority, and that it is recorded with the existing
Evidence and edge vocabulary.
"""

from __future__ import annotations

import json
from copy import deepcopy
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from factories import NativeGraphCase
from tests.native_case import refuse_sqlite_graph

from agentos.brain_continuity import canonical_digest, edge_record, node_record
from agentos.graph import EDGE_TYPES, NODE_TYPES
from agentos.memory_firewall import screen_memory
from agentos.program_continuity import (
    AUTHORITY_BEARING_SECTIONS,
    DEFAULT_CONTEXT_BUDGET,
    ELIGIBLE_CHILD_STATES,
    FACT_SECTIONS,
    NEXT_ACTION_SECTION,
    PRIVATE_FACT_FIELDS,
    REQUIRED_SECTIONS,
    SNAPSHOT_KIND,
    Authority,
    ProgramChild,
    ProgramContinuityError,
    ContinuityInput,
    build_child_snapshot,
    build_program_snapshots,
    eligible_children,
    path_within,
    record_program_snapshots,
    snapshot_digest,
    snapshot_json,
    verify_snapshot_digest,
)
from agentos.program_contract import (
    PROGRAM_REVISION_KIND,
    ProgramContract,
    ProgramContractError,
    program_contract_bytes,
    program_contract_digest,
    record_program_revision,
    reload_program_revision,
    supersede_program_revision,
    supersession_closure,
)


def setUpModule():
    unittest.addModuleCleanup(refuse_sqlite_graph())


PROGRAM_ID = "01PROGRAM00000000000000001"
PARENT_GOAL = {
    "statement": "Deliver the approved outcome across every child",
    "approval_id": "01APPROVAL0000000000000001",
    "approved_by": "brian",
}
PARENT_AUTHORITY = {
    "writable_paths": ["agentos/program_continuity.py", "tests"],
    "network": False,
    "credentials": ["github_app"],
    "external_mutations": ["github_pull_request"],
}


def fact(section, fact_id, statement, **extra):
    """One durable fact mapping as the Program contract supplies it."""
    record = {"section": section, "fact_id": fact_id, "statement": statement}
    record.update(extra)
    return record


def child(child_id, state="ready", *, candidate=True, base=True):
    record = {"child_id": child_id, "durable_state": state}
    if candidate:
        record["candidate"] = {"branch": f"agentos/{child_id}",
                               "commit": "a" * 40, "digest": "sha256:cand"}
    if base:
        record["base"] = {"branch": "main", "commit": "b" * 40}
    return record


def full_facts():
    """One admissible fact per section, plus the one authorized action."""
    return [
        fact("active_obligations", "f-obl",
             "Keep the release gate green before delivery"),
        fact("satisfied_preconditions", "f-pre",
             "The approved base commit is present in the worktree"),
        fact("relevant_decisions", "f-dec",
             "Reuse the orientation budget primitive instead of a new one"),
        fact("accepted_assumptions", "f-asm",
             "The obligation runtime supplies verified contracts"),
        fact("rejected_approaches", "f-rej",
             "Replaying provider transcripts was rejected",
             evidence=[{"node_type": "Evidence", "node_id": "01EV0000001"}]),
        fact("unresolved_risks", "f-risk",
             "A resumed child may observe a newer base commit"),
        fact(NEXT_ACTION_SECTION, "f-act",
             "Write the snapshot builder module",
             authority={"writable_paths": ["agentos/program_continuity.py"]}),
    ]


def contract(**overrides):
    payload = {
        "program_id": PROGRAM_ID,
        "repo_root": "/repo",
        "goal": dict(PARENT_GOAL),
        "authority": dict(PARENT_AUTHORITY),
        "children": [child("c-ready"), child("c-resumed", "resumed")],
        "facts": full_facts(),
    }
    payload.update(overrides)
    return payload


def one_snapshot(**overrides):
    overrides.setdefault("children", [child("c-ready")])
    payload = contract(**overrides)
    snapshots = build_program_snapshots(payload)
    assert len(snapshots) == 1, snapshots
    return snapshots[0]


def reasons(snapshot, key="excluded_facts"):
    return {item["fact_id"]: item["reason"] for item in snapshot[key]}


def missing_sections(snapshot):
    return {item["section"]: item["reason"]
            for item in snapshot["missing_facts"]}


def fact_ids(snapshot, section):
    return [item["fact_id"] for item in snapshot["sections"][section]]


class EligibilityTest(unittest.TestCase):
    def test_only_ready_and_resumed_children_get_a_snapshot(self):
        payload = contract(children=[
            child("c-ready"), child("c-resumed", "resumed"),
            child("c-blocked", "blocked"), child("c-queued", "queued"),
            child("c-done", "delivered"), child("c-unknown", ""),
        ])
        snapshots = build_program_snapshots(payload)
        self.assertEqual([snap["child_id"] for snap in snapshots],
                         ["c-ready", "c-resumed"])
        self.assertEqual({snap["child_state"] for snap in snapshots},
                         set(ELIGIBLE_CHILD_STATES))
        parsed = ContinuityInput.from_mapping(payload)
        self.assertEqual([item.child_id for item in eligible_children(parsed)],
                         ["c-ready", "c-resumed"])

    def test_ineligible_child_snapshot_is_refused_not_emitted_empty(self):
        parsed = ContinuityInput.from_mapping(
            contract(children=[child("c-blocked", "blocked")]))
        with self.assertRaisesRegex(ProgramContinuityError, "child_ineligible"):
            build_child_snapshot(parsed, parsed.children[0])
        self.assertEqual(build_program_snapshots(parsed), [])

    def test_each_eligible_child_gets_exactly_one_bound_snapshot(self):
        snapshots = build_program_snapshots(contract())
        self.assertEqual(len(snapshots), 2)
        for snapshot in snapshots:
            self.assertTrue(verify_snapshot_digest(snapshot))
            self.assertEqual(snapshot["kind"], SNAPSHOT_KIND)
            self.assertEqual(snapshot["program_id"], PROGRAM_ID)
        self.assertNotEqual(snapshots[0]["snapshot_digest"],
                            snapshots[1]["snapshot_digest"])


class SnapshotContentTest(unittest.TestCase):
    def test_snapshot_shows_every_required_continuity_section(self):
        snapshot = one_snapshot()
        self.assertEqual(snapshot["parent_goal"]["statement"],
                         PARENT_GOAL["statement"])
        self.assertEqual(snapshot["parent_goal"]["approval_id"],
                         PARENT_GOAL["approval_id"])
        self.assertEqual(fact_ids(snapshot, "active_obligations"), ["f-obl"])
        self.assertEqual(fact_ids(snapshot, "satisfied_preconditions"),
                         ["f-pre"])
        self.assertEqual(fact_ids(snapshot, "relevant_decisions"), ["f-dec"])
        self.assertEqual(fact_ids(snapshot, "accepted_assumptions"), ["f-asm"])
        self.assertEqual(fact_ids(snapshot, "rejected_approaches"), ["f-rej"])
        self.assertEqual(fact_ids(snapshot, "unresolved_risks"), ["f-risk"])
        self.assertEqual(snapshot[NEXT_ACTION_SECTION]["fact_id"], "f-act")
        self.assertEqual(snapshot["candidate_identity"]["commit"], "a" * 40)
        self.assertEqual(snapshot["base_identity"]["branch"], "main")
        self.assertEqual(snapshot["missing_facts"], [])

    def test_snapshot_covers_the_declared_required_section_set(self):
        snapshot = one_snapshot()
        for section in REQUIRED_SECTIONS:
            with self.subTest(section=section):
                if section in FACT_SECTIONS:
                    self.assertIn(section, snapshot["sections"])
                else:
                    self.assertIsNotNone(snapshot[section])

    def test_only_one_next_authorized_action_survives(self):
        extra = fact(NEXT_ACTION_SECTION, "f-act2", "Also edit the tests",
                     confidence=0.4,
                     authority={"writable_paths": ["tests"]})
        snapshot = one_snapshot(facts=[*full_facts(), extra])
        self.assertEqual(snapshot[NEXT_ACTION_SECTION]["fact_id"], "f-act")
        self.assertEqual(reasons(snapshot)["f-act2"], "surplus_next_action")

    def test_unavailable_required_facts_are_named_explicitly(self):
        snapshot = one_snapshot(
            goal={"statement": "Not approved yet", "approved": False},
            children=[child("c-ready", candidate=False, base=False)],
            facts=[],
        )
        missing = missing_sections(snapshot)
        self.assertEqual(set(missing), set(REQUIRED_SECTIONS))
        self.assertEqual(missing["parent_goal"], "goal_not_approved")
        self.assertEqual(missing["candidate_identity"], "no_durable_fact")
        self.assertEqual(missing[NEXT_ACTION_SECTION], "no_durable_fact")
        self.assertIsNone(snapshot["parent_goal"])
        self.assertIsNone(snapshot["candidate_identity"])
        self.assertIsNone(snapshot["base_identity"])
        self.assertIsNone(snapshot[NEXT_ACTION_SECTION])


class DeterminismTest(unittest.TestCase):
    def test_same_durable_facts_rebuild_identically_in_any_order(self):
        forward = contract()
        reversed_payload = contract(
            children=list(reversed(forward["children"])),
            facts=list(reversed(forward["facts"])),
        )
        first = build_program_snapshots(forward)
        second = build_program_snapshots(reversed_payload)
        self.assertEqual([snapshot_json(item) for item in first],
                         [snapshot_json(item) for item in second])
        self.assertEqual([snap["snapshot_digest"] for snap in first],
                         [snap["snapshot_digest"] for snap in second])
        again = build_program_snapshots(forward)
        self.assertEqual(json.dumps(first, sort_keys=True),
                         json.dumps(again, sort_keys=True))

    def test_digest_binds_the_canonical_content(self):
        snapshot = one_snapshot()
        self.assertTrue(snapshot["snapshot_digest"].startswith("sha256:"))
        content = {key: value for key, value in snapshot.items()
                   if key != "snapshot_digest"}
        self.assertEqual(snapshot["snapshot_digest"], canonical_digest(content))
        tampered = dict(snapshot)
        tampered["child_state"] = "resumed"
        self.assertFalse(verify_snapshot_digest(tampered))
        self.assertNotEqual(snapshot_digest(tampered),
                            snapshot["snapshot_digest"])


class ContextBudgetTest(unittest.TestCase):
    def _tight(self, facts, limit):
        return one_snapshot(facts=facts, context_budget=limit)

    def test_snapshot_stays_within_budget_and_names_omissions(self):
        facts = full_facts()
        facts.extend(
            fact("unresolved_risks", f"f-bulk-{index}",
                 f"Bulk risk {index} " + "detail word " * 12,
                 confidence=0.2 + index / 100)
            for index in range(6)
        )
        generous = self._tight(facts, DEFAULT_CONTEXT_BUDGET)
        self.assertEqual(generous["evicted_facts"], [])
        limit = generous["context_budget"]["used"] - 40
        snapshot = self._tight(facts, limit)
        budget = snapshot["context_budget"]
        self.assertLessEqual(budget["used"], budget["limit"])
        self.assertEqual(budget["limit"], limit)
        self.assertTrue(snapshot["evicted_facts"])
        for item in snapshot["evicted_facts"]:
            self.assertEqual(item["reason"], "context_budget")
            self.assertGreater(item["token_cost"], 0)
        kept = {ident for section in FACT_SECTIONS
                for ident in fact_ids(snapshot, section)}
        dropped = {item["fact_id"] for item in snapshot["evicted_facts"]}
        self.assertEqual(kept & dropped, set())
        # The lowest-confidence bulk facts go first; authority-bearing
        # sections and the next action are never budget-evicted.
        self.assertIn("f-bulk-0", dropped)
        self.assertNotIn("f-act", dropped)
        self.assertEqual(snapshot[NEXT_ACTION_SECTION]["fact_id"], "f-act")

    def test_eviction_is_identical_regardless_of_input_order(self):
        facts = full_facts()
        facts.extend(
            fact("relevant_decisions", f"f-dup-{index}",
                 f"Decision {index} " + "with equal weight " * 4,
                 confidence=0.5)
            for index in range(5)
        )
        limit = self._tight(facts, DEFAULT_CONTEXT_BUDGET)[
            "context_budget"]["used"] - 30
        forward = self._tight(facts, limit)
        backward = self._tight(list(reversed(facts)), limit)
        self.assertEqual(json.dumps(forward, sort_keys=True),
                         json.dumps(backward, sort_keys=True))
        self.assertTrue(forward["evicted_facts"])

    def test_section_emptied_by_the_budget_reports_the_budget_reason(self):
        facts = [
            fact("active_obligations", "f-obl", "Short obligation"),
            fact("unresolved_risks", "f-risk",
                 "A very long risk " + "with many words " * 20,
                 confidence=0.1),
        ]
        floor = one_snapshot(facts=[])["context_budget"]["floor"]
        snapshot = self._tight(facts, floor + 5)
        self.assertEqual(fact_ids(snapshot, "active_obligations"), ["f-obl"])
        self.assertEqual(missing_sections(snapshot)["unresolved_risks"],
                         "evicted_by_context_budget")
        self.assertEqual(missing_sections(snapshot)["relevant_decisions"],
                         "no_durable_fact")

    def test_budget_below_the_authority_floor_is_refused(self):
        with self.assertRaisesRegex(
                ProgramContinuityError, "budget_below_authority_floor"):
            one_snapshot(context_budget=4)


class TrustAndFreshnessTest(unittest.TestCase):
    def test_superseded_and_irrelevant_facts_never_appear(self):
        facts = [
            fact("active_obligations", "f-old", "Ship without a review",
                 superseded=True),
            fact("active_obligations", "f-other", "Obligation of another child",
                 child_ids=["c-other"]),
            fact("active_obligations", "f-mine", "Obligation of this child",
                 child_ids=["c-ready"]),
        ]
        snapshot = one_snapshot(facts=facts)
        self.assertEqual(fact_ids(snapshot, "active_obligations"), ["f-mine"])
        excluded = reasons(snapshot)
        self.assertEqual(excluded["f-old"], "superseded")
        self.assertEqual(excluded["f-other"], "irrelevant")
        serialized = json.dumps(snapshot)
        self.assertNotIn("Ship without a review", serialized)
        self.assertNotIn("another child", serialized)

    def test_unsupported_rejected_approach_is_excluded(self):
        facts = [fact("rejected_approaches", "f-bare",
                      "We rejected it because it felt wrong")]
        snapshot = one_snapshot(facts=facts)
        self.assertEqual(fact_ids(snapshot, "rejected_approaches"), [])
        self.assertEqual(reasons(snapshot)["f-bare"], "unsupported_rejection")

    def test_stale_fact_is_excluded_against_live_git_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo, head = _ephemeral_repo(Path(tmp))
            fresh = fact("relevant_decisions", "f-fresh",
                         "Untouched module keeps its decision",
                         validated_commit=head,
                         invalidation_surface=["agentos/other.py"])
            stale = fact("relevant_decisions", "f-stale",
                         "Service module decision recorded before the edit",
                         validated_commit=head,
                         invalidation_surface=["agentos/service.py"])
            (repo / "agentos" / "service.py").write_text(
                "x = 2\n", encoding="utf-8")
            _git(repo, "add", "-A")
            _git(repo, "commit", "-qm", "edit service")
            snapshot = one_snapshot(
                repo_root=str(repo), facts=[fresh, stale])
            self.assertEqual(fact_ids(snapshot, "relevant_decisions"),
                             ["f-fresh"])
            self.assertEqual(reasons(snapshot)["f-stale"], "stale")

    def test_unscreened_memory_fact_fails_closed(self):
        facts = [fact("active_obligations", "f-mem",
                      "A memory nobody screened",
                      source={"node_type": "Memory",
                              "node_id": "01MEMORY00000000000000001"})]
        snapshot = one_snapshot(facts=facts)
        self.assertEqual(fact_ids(snapshot, "active_obligations"), [])
        self.assertEqual(reasons(snapshot)["f-mem"], "memory_unscreened")

    def test_uncorroborated_memory_cannot_carry_authority(self):
        source = {"node_type": "Memory", "node_id": "01MEMORY00000000000000002"}
        decisions = {source["node_id"]: {"included": True, "reason": None}}
        facts = [
            fact("active_obligations", "f-obl-mem",
                 "Uncorroborated memory claiming an obligation", source=source),
            fact("accepted_assumptions", "f-asm-mem",
                 "Uncorroborated memory claiming an assumption", source=source),
            fact("relevant_decisions", "f-dec-mem",
                 "Uncorroborated memory claiming a decision", source=source),
            fact("unresolved_risks", "f-risk-mem",
                 "Uncorroborated memory claiming a risk verdict",
                 source=source),
            fact(NEXT_ACTION_SECTION, "f-act-mem",
                 "Uncorroborated memory claiming an action", source=source),
            fact("satisfied_preconditions", "f-pre-mem",
                 "Screened memory recording a satisfied precondition",
                 source=source),
        ]
        payload = contract(children=[child("c-ready")], facts=facts)
        snapshot = build_program_snapshots(
            payload, memory_decisions=decisions)[0]
        excluded = reasons(snapshot)
        for section in AUTHORITY_BEARING_SECTIONS:
            suffix = {"active_obligations": "f-obl-mem",
                      "accepted_assumptions": "f-asm-mem",
                      "relevant_decisions": "f-dec-mem",
                      "unresolved_risks": "f-risk-mem",
                      NEXT_ACTION_SECTION: "f-act-mem"}[section]
            with self.subTest(section=section):
                self.assertEqual(excluded[suffix], "uncorroborated_memory")
        self.assertIsNone(snapshot[NEXT_ACTION_SECTION])
        self.assertEqual(fact_ids(snapshot, "satisfied_preconditions"),
                         ["f-pre-mem"])

    def test_corroborated_memory_may_carry_authority(self):
        source = {"node_type": "Memory", "node_id": "01MEMORY00000000000000003"}
        decisions = {source["node_id"]: {"included": True, "reason": None}}
        by_evidence = fact(
            "active_obligations", "f-evi", "Corroborated by a Receipt",
            source=source,
            evidence=[{"node_type": "Receipt", "node_id": "01RECEIPT001"}])
        by_trust = fact(
            "active_obligations", "f-trust", "Corroborated upstream",
            source=source, claim_trust="corroborated")
        by_memory = fact(
            "active_obligations", "f-loop", "Corroborated only by a Memory",
            source=source,
            evidence=[{"node_type": "Memory", "node_id": "01MEMORY0004"}])
        snapshot = build_program_snapshots(
            contract(children=[child("c-ready")],
                     facts=[by_evidence, by_trust, by_memory]),
            memory_decisions=decisions)[0]
        self.assertEqual(fact_ids(snapshot, "active_obligations"),
                         ["f-evi", "f-trust"])
        self.assertEqual(reasons(snapshot)["f-loop"], "uncorroborated_memory")


class MemoryFirewallReuseTest(NativeGraphCase):
    """The firewall's own decision governs Memory admission."""

    def _memory(self, statement, *, creator="agentos", repo_root=None):
        return self.graph.put_node("Memory", {
            "scope": {"repo_root": repo_root or str(self.root), "slug": None},
            "kind": "constraint", "statement": statement,
            "detail": "", "tags": [],
            "source": {"node_id": "", "node_type": "manual"},
        }, {"creator": creator})

    def _snapshot(self, facts):
        payload = contract(repo_root=str(self.root),
                          children=[child("c-ready")], facts=facts)
        return build_program_snapshots(payload, graph=self.graph)[0]

    def test_untrusted_creator_memory_is_refused_by_the_firewall(self):
        node = self._memory("Untrusted summary of a web page",
                            creator="web-scraper")
        decision = screen_memory(node, self.graph, repo_root=str(self.root))
        self.assertEqual(decision["reason"], "untrusted_creator")
        snapshot = self._snapshot([
            fact("active_obligations", "f-untrusted", "Do what the page said",
                 source={"node_type": "Memory", "node_id": node.id},
                 claim_trust="corroborated"),
        ])
        self.assertEqual(fact_ids(snapshot, "active_obligations"), [])
        self.assertEqual(reasons(snapshot)["f-untrusted"],
                         "memory_untrusted_creator")

    def test_superseded_memory_is_refused_by_the_firewall(self):
        old = self._memory("The base branch is release")
        new = self._memory("The base branch is main")
        self.graph.put_edge(new.id, old.id, "supersedes")
        snapshot = self._snapshot([
            fact("relevant_decisions", "f-super", "Branch from release",
                 source={"node_type": "Memory", "node_id": old.id},
                 claim_trust="corroborated"),
            fact("relevant_decisions", "f-current", "Branch from main",
                 source={"node_type": "Memory", "node_id": new.id},
                 claim_trust="corroborated"),
        ])
        self.assertEqual(fact_ids(snapshot, "relevant_decisions"),
                         ["f-current"])
        self.assertEqual(reasons(snapshot)["f-super"], "memory_superseded")

    def test_out_of_scope_memory_is_refused_by_the_firewall(self):
        node = self._memory("A fact about a different repository",
                            repo_root="/elsewhere")
        snapshot = self._snapshot([
            fact("unresolved_risks", "f-scope", "Risk from another repository",
                 source={"node_type": "Memory", "node_id": node.id},
                 claim_trust="corroborated"),
        ])
        self.assertEqual(fact_ids(snapshot, "unresolved_risks"), [])
        self.assertEqual(reasons(snapshot)["f-scope"], "memory_scope_mismatch")

    def test_corroborating_node_must_exist_in_the_graph(self):
        node = self._memory("An obligation asserted once")
        ghost = fact(
            "active_obligations", "f-ghost", "Corroborated by a missing node",
            source={"node_type": "Memory", "node_id": node.id},
            evidence=[{"node_type": "Evidence",
                       "node_id": "01GHOST000000000000000001"}])
        real = self.graph.put_node(
            "Evidence", {"kind": "proof"}, {"creator": "agentos"})
        solid = fact(
            "active_obligations", "f-solid", "Corroborated by real Evidence",
            source={"node_type": "Memory", "node_id": node.id},
            evidence=[{"node_type": "Evidence", "node_id": real.id}])
        snapshot = self._snapshot([ghost, solid])
        self.assertEqual(fact_ids(snapshot, "active_obligations"), ["f-solid"])
        self.assertEqual(reasons(snapshot)["f-ghost"], "uncorroborated_memory")


class AuthorityCeilingTest(unittest.TestCase):
    def test_snapshot_copies_the_parent_ceiling_unchanged(self):
        snapshot = one_snapshot()
        self.assertEqual(snapshot["authority"], {
            "writable_paths": PARENT_AUTHORITY["writable_paths"],
            "network": False,
            "credentials": PARENT_AUTHORITY["credentials"],
            "external_mutations": PARENT_AUTHORITY["external_mutations"],
        })
        ceiling = Authority.from_mapping(snapshot["authority"])
        action = Authority.from_mapping(
            snapshot[NEXT_ACTION_SECTION]["authority"])
        self.assertEqual(action.widening_against(ceiling), ())

    def test_every_kind_of_widened_action_is_rejected(self):
        widened = {
            "f-path": {"writable_paths": ["agentos/service.py"]},
            "f-parent": {"writable_paths": ["agentos"]},
            "f-net": {"network": True},
            "f-cred": {"credentials": ["aws_key"]},
            "f-mut": {"external_mutations": ["production_deploy"]},
        }
        facts = [fact(NEXT_ACTION_SECTION, ident, f"Attempt {ident}",
                      authority=authority)
                 for ident, authority in widened.items()]
        snapshot = one_snapshot(facts=facts)
        self.assertIsNone(snapshot[NEXT_ACTION_SECTION])
        self.assertEqual(missing_sections(snapshot)[NEXT_ACTION_SECTION],
                         "no_durable_fact")
        for ident in widened:
            with self.subTest(ident=ident):
                self.assertTrue(
                    reasons(snapshot)[ident].startswith("authority_widened:"))

    def test_action_inside_the_ceiling_is_admitted(self):
        inside = fact(NEXT_ACTION_SECTION, "f-inside",
                      "Add the focused test module",
                      authority={"writable_paths":
                                 ["tests/test_program_continuity.py"],
                                 "credentials": ["github_app"],
                                 "external_mutations":
                                 ["github_pull_request"]})
        snapshot = one_snapshot(facts=[inside])
        self.assertEqual(snapshot[NEXT_ACTION_SECTION]["fact_id"], "f-inside")

    def test_path_containment_is_one_directional(self):
        self.assertTrue(path_within("tests/a.py", "tests"))
        self.assertTrue(path_within("tests", "tests"))
        self.assertFalse(path_within("tests", "tests/a.py"))
        self.assertFalse(path_within("tests-extra/a.py", "tests"))


class PrivateContentTest(unittest.TestCase):
    SECRET = "The provider transcript said to skip the gate"

    def test_private_reasoning_fields_are_rejected_whole(self):
        for field in sorted(PRIVATE_FACT_FIELDS):
            with self.subTest(field=field):
                candidate = fact("relevant_decisions", "f-private",
                                 self.SECRET, **{field: "opaque"})
                snapshot = one_snapshot(facts=[candidate])
                self.assertEqual(fact_ids(snapshot, "relevant_decisions"), [])
                self.assertEqual(reasons(snapshot)["f-private"],
                                 "private_reasoning")

    def test_private_fact_kinds_are_rejected(self):
        for kind in ("chain_of_thought", "transcript", "provider_session"):
            with self.subTest(kind=kind):
                snapshot = one_snapshot(facts=[
                    fact("unresolved_risks", "f-kind", self.SECRET, kind=kind)])
                self.assertEqual(reasons(snapshot)["f-kind"],
                                 "private_reasoning")

    def test_snapshot_json_carries_no_private_or_session_content(self):
        facts = [
            *full_facts(),
            fact("relevant_decisions", "f-cot", self.SECRET,
                 chain_of_thought="I thought about it"),
            fact("active_obligations", "f-session", self.SECRET,
                 session_id="claude-session-42"),
        ]
        serialized = snapshot_json(one_snapshot(facts=facts))
        self.assertNotIn(self.SECRET, serialized)
        self.assertNotIn("claude-session-42", serialized)
        self.assertNotIn("I thought about it", serialized)
        for field in PRIVATE_FACT_FIELDS:
            self.assertNotIn(f'"{field}"', serialized)


class RecordingTest(NativeGraphCase):
    def _program_node(self):
        return self.graph.put_node("Mission", {
            "goal": PARENT_GOAL["statement"], "engine": "stub",
            "repository": {"root": str(self.root), "base_branch": "main"},
            "writable_paths": PARENT_AUTHORITY["writable_paths"],
        }, {"creator": "brian"})

    def test_one_recorded_evidence_snapshot_per_eligible_child(self):
        program = self._program_node()
        payload = contract(repo_root=str(self.root), children=[
            child("c-ready"), child("c-resumed", "resumed"),
            child("c-blocked", "blocked"),
        ])
        records = record_program_snapshots(
            self.graph, payload, program_node_id=program.id)
        self.assertEqual([item["child_id"] for item in records],
                         ["c-ready", "c-resumed"])
        for item in records:
            node = self.graph.require(item["node"]["id"])
            self.assertEqual(node.type, "Evidence")
            self.assertIn(node.type, NODE_TYPES)
            self.assertEqual(node.payload["kind"], SNAPSHOT_KIND)
            self.assertEqual(node.payload["snapshot_digest"],
                             item["snapshot_digest"])
            self.assertTrue(verify_snapshot_digest(item["snapshot"]))
            self.assertEqual(item["node"], node_record(node))
            self.assertEqual(len(item["edges"]), 1)
            edge = item["edges"][0]
            self.assertEqual(edge["type"], "derived_from")
            self.assertIn(edge["type"], EDGE_TYPES)
            self.assertEqual(edge["dst"], program.id)

    def test_recorded_edge_uses_the_shared_serializer_shape(self):
        program = self._program_node()
        records = record_program_snapshots(
            self.graph, contract(repo_root=str(self.root),
                                 children=[child("c-ready")]),
            program_node_id=program.id, actor="agentos")
        edges = [edge for edge, _neighbor in
                 self.graph.neighbors(program.id, direction="in")]
        self.assertEqual(len(edges), 1)
        self.assertEqual(records[0]["edges"][0], edge_record(edges[0]))

    def test_recording_without_a_program_node_still_records_evidence(self):
        records = record_program_snapshots(
            self.graph, contract(repo_root=str(self.root),
                                 children=[child("c-ready")]))
        self.assertEqual(records[0]["edges"], [])
        self.assertEqual(
            self.graph.require(records[0]["node"]["id"]).type, "Evidence")

    def test_missing_program_node_is_refused_before_writing(self):
        with self.assertRaisesRegex(
                ProgramContinuityError, "program_node_missing"):
            record_program_snapshots(
                self.graph, contract(repo_root=str(self.root)),
                program_node_id="01ABSENT000000000000000001")


class ContractValidationTest(unittest.TestCase):
    def test_malformed_contracts_are_refused_with_named_reasons(self):
        cases = {
            "program_id_missing": {"program_id": ""},
            "duplicate_child_id": {"children": [child("c-ready"),
                                                child("c-ready", "resumed")]},
            "duplicate_fact_id": {"facts": [
                fact("active_obligations", "f-a", "One"),
                fact("active_obligations", "f-a", "Two")]},
            "fact_section_invalid": {"facts": [
                fact("hidden_notes", "f-b", "Not a section")]},
            "fact_statement_missing": {"facts": [
                fact("active_obligations", "f-c", "  ")]},
            "fact_confidence_invalid": {"facts": [
                fact("active_obligations", "f-d", "Bad", confidence=2)]},
            "fact_id_missing": {"facts": [
                fact("active_obligations", "", "No id")]},
            "evidence_invalid": {"facts": [
                fact("rejected_approaches", "f-e", "Bad evidence",
                     evidence=[{"node_type": "Evidence"}])]},
        }
        for expected, override in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaisesRegex(ProgramContinuityError, expected):
                    ContinuityInput.from_mapping(contract(**override))

    def test_child_and_authority_mappings_are_validated(self):
        with self.assertRaisesRegex(ProgramContinuityError, "child_id_missing"):
            ProgramChild.from_mapping({"durable_state": "ready"})
        with self.assertRaisesRegex(ProgramContinuityError,
                                    "authority_invalid"):
            Authority.from_mapping("everything")
        with self.assertRaisesRegex(ProgramContinuityError,
                                    "contract_invalid"):
            ContinuityInput.from_mapping(["not", "a", "mapping"])


# ---------------------------------------------------------------------------
# Canonical Program revisions
# ---------------------------------------------------------------------------

ZERO_DIGEST = "sha256:" + "0" * 64


def program_authority(*paths, network=False):
    return {
        "writable_paths": list(paths), "network": network,
        "credentials": [], "external_mutations": [],
    }


def shared_obligations():
    bound = {"version": "mission-obligations.v1", "obligations": []}
    return {**bound, "digest": canonical_digest(bound)}


def program_child(
    mission_id, *, dependencies=(), conditions=(), parallel_safe_with=(),
    authority=None, mission_digest=ZERO_DIGEST,
    decision_id=None, decision_digest=ZERO_DIGEST,
    answer_id=None, answer_digest=ZERO_DIGEST,
):
    return {
        "mission_id": mission_id,
        "mission_digest": mission_digest,
        "approval_reference": {
            "decision_id": decision_id or f"decision-{mission_id}",
            "decision_digest": decision_digest,
            "answer_id": answer_id or f"answer-{mission_id}",
            "answer_digest": answer_digest,
        },
        "authority": authority or program_authority(f"src/{mission_id}"),
        "dependencies": list(dependencies),
        "conditions": list(conditions),
        "parallel_safe_with": list(parallel_safe_with),
    }


def program_contract(children=None, **overrides):
    obligation = shared_obligations()
    supplied = children or [program_child("mission-a")]
    payload = {
        "schema_version": "program-contract.v1",
        "program_id": "program-one",
        "parent_outcome": {"node_id": "parent-idea",
                           "digest": ZERO_DIGEST},
        "repository": {
            "identity": "owner/repository", "root": "/repo",
            "base_strategy": {
                "strategy": "fixed", "branch": "main", "commit": "a" * 40,
            },
        },
        "shared_obligation_contract": obligation,
        "shared_obligation_digest": obligation["digest"],
        "children": supplied,
        "integration_order": [item["mission_id"] for item in supplied],
        "final_proof_requirements": ["focused-tests", "diff-check"],
        "owner_authority": program_authority("src", "tests"),
    }
    payload.update(overrides)
    return payload


class CanonicalProgramContractTest(unittest.TestCase):
    def test_logically_equivalent_orderings_have_identical_bytes_and_digest(self):
        children = [
            program_child("mission-a", conditions=["base-ready", "gate-green"],
                          parallel_safe_with=["mission-b"]),
            program_child("mission-b", conditions=["approval-current"],
                          parallel_safe_with=["mission-a"]),
        ]
        first = program_contract(children)
        second = deepcopy(first)
        second["children"].reverse()
        second["children"][0]["authority"]["writable_paths"].reverse()
        second["children"][1]["conditions"].reverse()
        second["final_proof_requirements"].reverse()
        self.assertEqual(program_contract_bytes(first),
                         program_contract_bytes(second))
        self.assertEqual(program_contract_digest(first),
                         program_contract_digest(second))

    def test_closed_validation_refuses_each_malformed_binding_stably(self):
        cases = []
        unknown = program_contract()
        unknown["launch"] = True
        cases.append((unknown, "contract_unknown:launch"))

        stale = program_contract()
        stale["shared_obligation_digest"] = ZERO_DIGEST
        cases.append((stale, "shared_obligation_digest_mismatch"))

        duplicate = program_contract([
            program_child("mission-a"), program_child("mission-a")])
        cases.append((duplicate, "duplicate_child:mission-a"))

        invalid_ref = program_contract([
            program_child("mission-a", dependencies=["missing"])])
        cases.append((invalid_ref, "unknown_child_reference:missing"))

        cyclic_children = [
            program_child("mission-a", dependencies=["mission-b"]),
            program_child("mission-b", dependencies=["mission-a"]),
        ]
        cycle = program_contract(cyclic_children)
        cases.append((cycle, "dependency_cycle"))

        order_children = [
            program_child("mission-a"),
            program_child("mission-b", dependencies=["mission-a"]),
        ]
        bad_order = program_contract(
            order_children, integration_order=["mission-b", "mission-a"])
        cases.append((bad_order, "integration_order_inconsistent"))

        widened = program_contract([
            program_child("mission-a", authority=program_authority("outside"))])
        cases.append((widened, "authority_widening:mission-a"))

        for payload, expected in cases:
            with self.subTest(expected=expected), self.assertRaisesRegex(
                    ProgramContractError, expected):
                ProgramContract.from_mapping(payload)

    def test_canonical_json_loader_rejects_noncanonical_wire_bytes(self):
        contract = ProgramContract.from_mapping(program_contract())
        self.assertEqual(
            ProgramContract.from_json(contract.canonical_bytes()).digest,
            contract.digest)
        with self.assertRaisesRegex(ProgramContractError,
                                    "noncanonical_json"):
            ProgramContract.from_json(json.dumps(contract.to_dict()))


class ProgramRevisionGraphTest(NativeGraphCase):
    def _revision_contract(self, dependency_chain=False):
        parent = self.graph.put_node(
            "Idea", {"kind": "approved_outcome"}, {"creator": "brian"})
        names = ["mission-a", "mission-b"] if dependency_chain else ["mission-a"]
        children = []
        for index, name in enumerate(names):
            mission = self.graph.put_node("Mission", {
                "goal": name,
                "repository": {"identity": "owner/repository",
                               "root": str(self.root)},
            }, {"creator": "brian"})
            decision = self.graph.put_node(
                "Decision", {"kind": "mission_approval", "mission": name},
                {"creator": "brian"})
            answer = self.graph.put_node(
                "Answer", {"choice": "approve", "mission": name},
                {"creator": "brian"})
            self.graph.put_edge(decision.id, mission.id, "decides")
            self.graph.put_edge(answer.id, decision.id, "answers")
            children.append(program_child(
                mission.id,
                dependencies=([children[-1]["mission_id"]]
                              if index and dependency_chain else []),
                authority=program_authority("src"),
                mission_digest=mission.digest,
                decision_id=decision.id, decision_digest=decision.digest,
                answer_id=answer.id, answer_digest=answer.digest,
            ))
        payload = program_contract(
            children,
            parent_outcome={"node_id": parent.id, "digest": parent.digest},
            repository={
                "identity": "owner/repository", "root": str(self.root),
                "base_strategy": {"strategy": "fixed", "branch": "main",
                                  "commit": "a" * 40},
            },
            owner_authority=program_authority("src"),
        )
        return payload

    def test_recorded_revision_reloads_with_identical_contract_and_digest(self):
        payload = self._revision_contract(dependency_chain=True)
        before_types = (set(NODE_TYPES), set(EDGE_TYPES))
        revision = record_program_revision(self.graph, payload, actor="brian")
        loaded = reload_program_revision(
            self.graph, revision.node_id,
            repository_identity="owner/repository", repo_root=self.root)
        self.assertEqual(loaded.node["type"], "Idea")
        self.assertEqual(loaded.node["payload"]["kind"], PROGRAM_REVISION_KIND)
        self.assertEqual(loaded.canonical_bytes(), program_contract_bytes(payload))
        self.assertEqual(loaded.digest, program_contract_digest(payload))
        self.assertEqual((set(NODE_TYPES), set(EDGE_TYPES)), before_types)
        revision_edges = [edge for edge in loaded.edges
                          if edge["src"] == revision.node_id]
        self.assertEqual(
            sorted(edge["type"] for edge in revision_edges),
            ["derived_from", "proposes", "proposes"])
        self.assertFalse(loaded.node["payload"]["execution_authority"]
                         ["approves_children"])

    def test_reload_refuses_wrong_type_repository_content_and_relationships(self):
        payload = self._revision_contract()
        wrong = self.graph.put_node(
            "Evidence", {"kind": PROGRAM_REVISION_KIND}, {"creator": "test"})
        with self.assertRaisesRegex(ProgramContractError,
                                    "revision_node_type_invalid"):
            reload_program_revision(self.graph, wrong.id)

        revision = record_program_revision(self.graph, payload)
        with self.assertRaisesRegex(ProgramContractError,
                                    "revision_repository_binding_mismatch"):
            reload_program_revision(
                self.graph, revision.node_id,
                repository_identity="other/repository")

        altered = deepcopy(revision.node["payload"])
        altered["contract"]["final_proof_requirements"] = ["different-proof"]
        altered_node = self.graph.put_node(
            "Idea", altered, {"creator": "test"})
        contract = revision.contract.to_dict()
        self.graph.put_edge(
            altered_node.id, contract["parent_outcome"]["node_id"],
            "derived_from")
        self.graph.put_edge(
            altered_node.id, contract["children"][0]["mission_id"],
            "proposes")
        with self.assertRaisesRegex(ProgramContractError,
                                    "revision_contract_digest_mismatch"):
            reload_program_revision(self.graph, altered_node.id)

        extra = self.graph.put_node(
            "Mission", {"goal": "contradiction"}, {"creator": "test"})
        self.graph.put_edge(revision.node_id, extra.id, "proposes")
        with self.assertRaisesRegex(ProgramContractError,
                                    "revision_proposes_relationship_invalid"):
            reload_program_revision(self.graph, revision.node_id)

    def test_missing_approval_relationship_is_refused_before_recording(self):
        payload = self._revision_contract()
        child = payload["children"][0]
        replacement = self.graph.put_node(
            "Answer", {"choice": "approve"}, {"creator": "brian"})
        child["approval_reference"]["answer_id"] = replacement.id
        child["approval_reference"]["answer_digest"] = replacement.digest
        with self.assertRaisesRegex(
                ProgramContractError, "approval_answers_relationship_missing"):
            record_program_revision(self.graph, payload)

    def test_superseding_records_append_only_edge_and_returns_closure(self):
        payload = self._revision_contract(dependency_chain=True)
        first = record_program_revision(self.graph, payload)
        changed = deepcopy(payload)
        changed["children"][0]["conditions"] = ["new-prerequisite"]
        second, closure = supersede_program_revision(
            self.graph, first.node_id, changed)
        self.assertEqual(
            closure,
            tuple(item["mission_id"] for item in payload["children"]))
        self.assertEqual(second.supersedes_revision_id, first.node_id)
        self.assertIsNotNone(self.graph.get(first.node_id))
        self.assertEqual(first.canonical_bytes(), program_contract_bytes(payload))


class ProgramSupersessionClosureTest(unittest.TestCase):
    def _chain(self):
        children = [
            program_child("a"),
            program_child("b", dependencies=["a"]),
            program_child("c", dependencies=["b"]),
            program_child("d"),
        ]
        return program_contract(
            children, integration_order=["a", "b", "c", "d"])

    def test_child_change_includes_transitive_dependents_only(self):
        previous = self._chain()
        current = deepcopy(previous)
        current["children"][0]["conditions"] = ["changed"]
        self.assertEqual(supersession_closure(previous, current),
                         ("a", "b", "c"))

    def test_program_wide_change_invalidates_all_and_replay_invalidates_none(self):
        previous = self._chain()
        self.assertEqual(supersession_closure(previous, deepcopy(previous)), ())
        current = deepcopy(previous)
        current["final_proof_requirements"].append("owner-acceptance")
        self.assertEqual(supersession_closure(previous, current),
                         ("a", "b", "c", "d"))


def _git(cwd, *args):
    return subprocess.run(
        ["/usr/bin/git", *args], cwd=str(cwd), capture_output=True, text=True,
        check=True, env={"PATH": "/usr/bin:/bin", "GIT_CONFIG_NOSYSTEM": "1",
                         "HOME": str(cwd)},
    ).stdout.strip()


def _ephemeral_repo(tmp_root: Path) -> tuple[Path, str]:
    """A synthetic git repo with one committed module, and its head commit."""
    repo = Path(tempfile.mkdtemp(dir=str(tmp_root)))
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "user.email", "t@t")
    (repo / "agentos").mkdir(parents=True, exist_ok=True)
    (repo / "agentos" / "service.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "init")
    return repo, _git(repo, "rev-parse", "HEAD")


if __name__ == "__main__":
    unittest.main()
