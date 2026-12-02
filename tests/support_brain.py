"""Shared Brain test doubles; no discoverable test cases."""

import hashlib
import json
import threading
from pathlib import Path

from agentos.brain import BATCH_SCHEMA
from agentos.oracle.transport import OracleError, OracleTurn


class ScriptedTransport:
    def __init__(self, *responses, engine_id="scripted"):
        self.engine_id = engine_id
        self.responses, self.calls = list(responses), []

    def run_turn(self, **kwargs):
        on_launch = kwargs.pop("on_launch", None)
        if callable(on_launch):
            on_launch()
        self.calls.append(kwargs)
        response = self.responses.pop(0)
        if (kwargs.get("schema") is BATCH_SCHEMA
                and not (isinstance(response, dict)
                         and set(response) == {
                             "world_digest", "mission_actions", "actions"})):
            context = next(json.loads(line) for line in kwargs['prompt'].splitlines()
                if line.startswith('{') and '"state_digest"' in line and '"state"' in line)
            state = context["state"]
            digest = context["state_digest"]
            mission_by_id = {
                row["mission_id"]: row for row in state.get("missions", [])}
            response = dict(response) if isinstance(response, dict) else response
            target = response.get("target") if isinstance(response, dict) else {}
            # A reply names its conversation, not its mission; `bind_mission`
            # lets a scripted turn still land as that mission's action.
            mission_id = response.pop("bind_mission", None) or (
                target.get("mission_id") if isinstance(target, dict) else None)
            mission_actions = []
            actions = []
            if response.get('action') == 'sense':
                actions.append(response)
            elif mission_id in mission_by_id:
                mission_actions.append({
                    **response, "mission_id": mission_id,
                    "mission_version": mission_by_id[mission_id]["version"],
                })
            elif response.get("action") == "report_only" and mission_by_id:
                mission_actions.extend({
                    **response, "mission_id": row["mission_id"],
                    "mission_version": row["version"],
                } for row in mission_by_id.values())
            else:
                actions.append(response)
            response = {"world_digest": digest,
                        "mission_actions": mission_actions, "actions": actions}
        return OracleTurn(self.engine_id, "brain-thread",
                          json.dumps(response), 1, "")

class SequencedFailureTransport(ScriptedTransport):
    """Raises each queued (code, detail) OracleError in order, then behaves
    like ScriptedTransport once the failure queue is empty."""

    def __init__(self, *responses, failures=(), engine_id="scripted"):
        super().__init__(*responses, engine_id=engine_id)
        self.failures = list(failures)

    def run_turn(self, **kwargs):
        if self.failures:
            on_launch = kwargs.get("on_launch")
            if callable(on_launch):
                on_launch()
            self.calls.append(kwargs)
            code, detail = self.failures.pop(0)
            raise OracleError(code, detail)
        return super().run_turn(**kwargs)

class Notifier:
    def __init__(self):
        self.nodes = []

    def notify(self, node):
        self.nodes.append(node)

class Service:
    """A narrow public-seam double; lifecycle behavior remains graph-real."""

    def __init__(self, graph, transports):
        self.graph, self.transports = graph, transports
        self.notifier, self.calls = Notifier(), []
        self.missions, self.decisions = [], []
        self.list_mission_options = []
        self.deploy = {"status": "unavailable"}
        self.canonical_gate = {"status": "unknown"}
        self._claims, self._claims_lock = {}, threading.Lock()
        # Empty by default: no transport ever looks healthy, so failover and
        # auto-recovery are both inert unless a test opts in explicitly.
        self._capabilities = {}

    def engine_capabilities(self, *, now=None):
        return dict(self._capabilities)

    def record_memory(self, **kwargs):
        old = self.graph.get(kwargs.pop("supersedes", None))
        node = self.graph.put_node("Memory", {
            "scope": {"repo_root": kwargs["repo_root"], "slug": None},
            "kind": kwargs["kind"], "statement": kwargs["statement"],
            "detail": kwargs["detail"], "tags": kwargs["tags"],
            "source": {"node_id": "", "node_type": "manual", "mission_id": None},
        }, {"creator": kwargs["actor"]})
        if old:
            self.graph.put_edge(node.id, old.id, "supersedes")
        return {"id": node.id, "payload": dict(node.payload)}

    def mission_summary_row(self, mission_id):
        self.list_mission_options.append({"mission_id": mission_id})
        return next((dict(row) for row in self.missions
                     if row.get("mission_id") == mission_id), None)

    def list_missions(self, *, states=None, include_recovery_hint=True):
        self.list_mission_options.append({
            "states": states,
            "include_recovery_hint": include_recovery_hint})
        return [
            row for row in self.missions
            if states is None or row.get("state") in states
        ]
    def open_decisions(self):
        out = list(self.decisions)
        for node in self.graph.nodes_of_type("Decision", limit=100):
            if not self.graph.neighbors(node.id, edge_type="answers", direction="in"):
                out.append({"decision_id": node.id, **dict(node.payload)})
        return out

    @staticmethod
    def _version(row):
        encoded = json.dumps({
            "mission_id": row["mission_id"], "state": row.get("state"),
            "workflow_version": row.get("workflow_version", 0),
            "run_id": row.get("run_id"),
        }, sort_keys=True, separators=(",", ":")).encode()
        return "sha256:" + hashlib.sha256(encoded).hexdigest()

    def operator_board(self, *, repo_root, planning_jobs=(), mission_filter=lambda _row: True):
        rows = [dict(row) for row in self.missions]
        known = {row.get("mission_id") for row in rows}
        for node in self.graph.nodes_of_type("Mission", limit=1000):
            if node.id not in known:
                rows.append({"mission_id": node.id,
                             "state": node.payload.get("state", "SPEC_READY")})
        missions = [{**row, "version": self._version(row),
                     "attention_worthy": True} for row in filter(mission_filter, rows)
                    if row.get("state") in {
                        "SPEC_READY", "APPROVED", "RUNNING", "VERIFYING",
                        "REVIEWING", "DRAFT_READY", "FAILED",
                        "RECOVERY_REQUIRED", "RECOMPOSE_BLOCKED"}]
        decisions = []
        for entry in self.open_decisions():
            node = self.graph.get(entry.get("decision_id"))
            payload = dict(node.payload) if node else {}
            target = payload.get("target") or {}
            mission_id = entry.get("mission_id") or target.get("mission_id")
            decisions.append({
                "decision_id": entry.get("decision_id"),
                "mission_id": mission_id, "options": entry.get("options", []),
                "kind": payload.get("kind"), "action": payload.get("action"),
                "target": payload.get("target"),
            })
        queue_depth = sum(
            node.payload.get("status") == "queued"
            for node in self.graph.nodes_of_type("Idea", limit=1000))
        return {
            "repository_root": str(Path(repo_root).resolve()),
            "missions": missions, "open_decisions": decisions,
            "planning_jobs": list(planning_jobs),
            "queued_idea_depth": queue_depth,
            "deploy": dict(self.deploy),
            "canonical_gate": dict(self.canonical_gate),
            "recent_history": [],
        }

    def operator_mission_version(self, mission_id):
        row = next((row for row in self.missions
                    if row.get("mission_id") == mission_id), None)
        if row is None:
            node = self.graph.require(mission_id)
            row = {"mission_id": node.id,
                   "state": node.payload.get("state", "SPEC_READY")}
        return self._version(row)

    def claim_operator_brain_action(self, **binding):
        mission_id = binding["mission_id"]
        row = next((row for row in self.operator_board(
            repo_root=".")["missions"] if row["mission_id"] == mission_id), None)
        if row is None or row["version"] != binding["mission_version"]:
            return {"status": "stale", "effect": False}
        key = (mission_id, binding["mission_version"])
        with self._claims_lock:
            if key in self._claims:
                return {"status": "duplicate", "effect": False,
                        "claim_id": self._claims[key]}
            self._claims[key] = f"claim-{len(self._claims) + 1}"
        return {"status": "claimed", "effect": True,
                "claim_id": self._claims[key]}

    def new_idea(self, *, idea_text, repo_root, engine, actor):
        self.calls.append(("submit_idea", idea_text, engine)); return {"id": "idea-1"}

    def queue_idea(self, text, repo_root, actor, tags=None, *, import_digest=None):
        self.calls.append(("queue_gate_repair", text, import_digest))
        node = self.graph.put_node("Idea", {
            "text": text, "repository_root": str(Path(repo_root).resolve()),
            "tags": list(tags or []), "status": "queued",
        }, {"creator": actor, "import_digest": import_digest})
        return {"id": node.id, "payload": dict(node.payload)}

    def plan_queued_idea(self, idea_id, engine, *, actor, planning_goal=None):
        self.calls.append(("plan_queued", idea_id, engine))
        return {"state": "PLANNING"}

    def assert_idea_plannable(self, idea_id):
        idea = self.graph.require(idea_id)
        if idea.payload.get("status") != "queued":
            raise RuntimeError("idea is not queued")
        return idea

    def reply(self, *, conversation_id, message, actor):
        self.calls.append(("reply", conversation_id, message, actor))
        return {"conversation_id": conversation_id}

    def retry_run(self, mission_id):
        self.calls.append(("retry_run", mission_id)); return {"state": "RUNNING"}

    def retry_refusal(self, mission_id, action):
        return None

    def show(self, mission_id):
        row = next((row for row in self.missions
                    if row.get("mission_id") == mission_id), {})
        return {"mission_id": mission_id, "mission_digest": "digest",
                "mission": {"repository": {"base_commit": "base"}},
                "spec_readiness": row.get("spec_readiness")}

    def approve(self, *, mission_id, digest, base_commit, approver,
                goal_delegation=None):
        self.calls.append(("gate_spec", mission_id, digest, base_commit, approver))
        return {"state": "APPROVED"}

    def start_run(self, *, mission_id):
        self.calls.append(("start_run", mission_id))
        return {"state": "RUNNING"}

    def retry_pipeline(self, mission_id):
        self.calls.append(("retry_pipeline", mission_id))
        return {"state": "VERIFYING"}

    def merge_delivered(self, mission_id, *, delegated_by):
        self.calls.append(("land", mission_id, delegated_by))
        return {"merged": True}

    def cancel(self, mission_id, **supersession):
        # Records superseded_by and reason only when the Brain forwarded them.
        self.calls.append(("cancel", mission_id, *([supersession] if supersession else [])))
        return {"state": "CANCELLED"}

def proposal(action="report_only", target=None, ask_first=False, **extra):
    return {"action": action, "target": target or {"message": "All quiet."},
            "rationale": "This is the next safe action.",
            "ask_first": ask_first, **extra}
