"""Cross-client wire-shape parity for the bounded control-plane projections.

The fixture is deliberately a normalized description of JSON produced by the
live projection helpers.  It contains no hand-copied response keys: changing a
producer changes the derived description and therefore requires an explicit
fixture review in the same change.
"""

from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
import os
import re
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from agentos import policy as policy_api
from agentos.build_product import BuildProduct
from agentos.library_product import LibraryProduct
from agentos.oracle.jobs import Jobs
from agentos.server import (
    TS_LOGIN_HEADER, _raw_node, cockpit_fleet_projection, make_handler,
    policy_projection,
)
from agentos.service import MissionService
from agentos.storage.bearer import CredentialAdmin
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.runtime import http_authority
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.work_product import WorkProduct
from agentos.workflow import ObservedEvent, WorkflowCommand
from tests.native_case import NativeCase
from tools.postgres_rehearsal import scoped_identity


ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "agentos" / "web" / "app.js"
MODELS = ROOT / "apps" / "ios" / "AgentOS" / "Models" / "Models.swift"
PRODUCT_MODELS = (
    ROOT / "apps" / "ios" / "AgentOS" / "Models" / "ProductModels.swift")
STORE = ROOT / "apps" / "ios" / "AgentOS" / "Store" / "AppStore.swift"
FIXTURE = ROOT / "tests" / "fixtures" / "response_shape_contract.json"
REGENERATE_FIXTURE = "--regenerate-fixture" in sys.argv
PRODUCT_FIXTURE_DIGEST = (
    "dfdddb4858274dd81c0708ea7ddfe2bed6996719a61f2eea46621adeace98a8f")
if REGENERATE_FIXTURE:
    sys.argv.remove("--regenerate-fixture")


def json_round_trip(value):
    return json.loads(json.dumps(value, sort_keys=True))


def value_kind(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "array"
    return "object"


def normalized_shape(value):
    """Return sorted key paths and observed JSON kinds, including containers."""
    found: dict[str, set[str]] = {}

    def visit(item, path="$"):
        found.setdefault(path, set()).add(value_kind(item))
        if isinstance(item, dict):
            for key, child in item.items():
                visit(child, f"{path}.{key}")
        elif isinstance(item, list):
            for child in item:
                visit(child, f"{path}[]")

    visit(json_round_trip(value))
    return {path: sorted(kinds) for path, kinds in sorted(found.items())}


def fixture_errors(live, fixture):
    errors = []
    for endpoint in sorted(set(live) | set(fixture)):
        actual = live.get(endpoint, {})
        expected = fixture.get(endpoint, {})
        for path in sorted(set(actual) | set(expected)):
            if actual.get(path) != expected.get(path):
                errors.append(
                    f"{endpoint}: stale fixture at {path}: "
                    f"live={actual.get(path)} fixture={expected.get(path)}")
    return errors


def product_fixture_digest(shapes):
    encoded = json.dumps(
        shapes, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def write_fixture(shapes):
    """Deterministically refresh the reviewed wire-shape snapshot."""
    FIXTURE.write_text(
        json.dumps(shapes, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8")


def snake_to_camel(name):
    head, *tail = name.split("_")
    return head + "".join(word.capitalize() for word in tail)


def json_key(swift_name):
    out = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", swift_name).lower()
    return out


def declaration(source, kind, name):
    start = re.search(
        rf"\b{kind}\s+{re.escape(name)}(?:\s*:[^{{]+)?\s*\{{", source)
    if not start:
        raise AssertionError(f"Swift {kind} {name} not found")
    depth = 0
    for index in range(start.end() - 1, len(source)):
        if source[index] == "{":
            depth += 1
        elif source[index] == "}":
            depth -= 1
            if depth == 0:
                return source[start.start():index + 1]
    raise AssertionError(f"unterminated Swift {kind} {name}")


def swift_fields(source, name):
    body = declaration(source, "struct", name)
    coding = {}
    keys = re.search(
        r"enum\s+CodingKeys\b.*?\{(.*?)\n\s*\}", body, re.DOTALL)
    if keys:
        for swift, explicit in re.findall(
                r"\bcase\s+(\w+)(?:\s*=\s*\"([^\"]+)\")?", keys.group(1)):
            coding[swift] = explicit or json_key(swift)
        for group in re.findall(r"\bcase\s+([\w,\s]+)(?=\n|case|$)", keys.group(1)):
            for swift in re.findall(r"\w+", group):
                coding.setdefault(swift, json_key(swift))
    fields = {}
    # Only top-level stored properties participate in this declaration's
    # synthesized decode. Nested declarations and computed conveniences do not.
    depth = 0
    for line in body.splitlines()[1:]:
        if depth == 0:
            match = re.match(r"\s*var\s+(\w+)\s*:\s*([^={]+?)(?:\s*\{)?$", line)
            if match and "{" not in line:
                swift, type_name = match.groups()
                if swift != "id":
                    fields[coding.get(swift, json_key(swift))] = type_name.strip()
        depth += line.count("{") - line.count("}")
    return fields


def function_source(source, name):
    match = re.search(rf"\n(?:async\s+)?function\s+{re.escape(name)}\s*\(", source)
    if not match:
        raise AssertionError(f"JavaScript function {name} not found")
    following = re.search(
        r"\n(?:async\s+)?function\s+\w+\s*\(", source[match.end():])
    end = match.end() + following.start() if following else len(source)
    return source[match.start():end]


def web_field_reads(source, functions, roots):
    text = "\n".join(function_source(source, name) for name in functions)
    aliases = dict(roots)
    assignment = re.compile(
        r"\b(?:const|let|var)\s+(\w+)\s*=\s*(\w+)"
        r"((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])*)")
    loops = re.compile(
        r"\b(?:for\s*\(\s*const|const)\s+(\w+)\s+of\s+"
        r"(?:\()?(\w+)((?:(?:\?\.)?\.\w+)*)")
    ternary = re.compile(
        r"\b(?:const|let|var)\s+(\w+)\s*=\s*(\w+)\s*\?\s*\2"
        r"((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])*)")
    changed = True
    while changed:
        changed = False
        for pattern, is_loop in (
                (ternary, False), (assignment, False), (loops, True)):
            for alias, parent, suffix in pattern.findall(text):
                if parent not in aliases or alias in aliases:
                    continue
                chain = suffix.replace("?.", ".")
                aliases[alias] = aliases[parent] + chain + ("[]" if is_loop else "")
                changed = True
    reads = set()
    ignored = {"length", "map", "filter", "forEach", "join", "slice",
               "some", "replace", "replaceAll", "toFixed",
               "toUpperCase", "toLocaleString"}
    for alias, prefix in aliases.items():
        pattern = re.compile(
            rf"\b{re.escape(alias)}((?:(?:\?\.)?\.\w+|\[['\"]\w+['\"]\])+)")
        for match in pattern.finditer(text):
            chain = re.sub(
                r"\[['\"](\w+)['\"]\]", r".\1", match.group(1)).replace("?.", ".")
            parts = chain.lstrip(".").split(".")
            while parts and parts[-1] in ignored:
                parts.pop()
            if parts:
                reads.add(prefix + "." + ".".join(parts))
    return reads


def web_contract_errors(source, shapes):
    contracts = (
        ("/api/v1/decisions", "browser_decisions",
         ("decisionDetail", "renderDecisions"),
         {"decision": "$[]", "routing": "$[].evidence_pack.routing"}),
        ("/api/v1/missions", "browser_missions",
         ("mergeMissionPage", "renderMissions", "loadOlderMissions"),
         {"page": "$", "mission": "$.missions[]",
          "pagination": "$.pagination"}),
        ("/api/v1/cockpit/fleet", "cockpit_fleet", ("renderFleet",),
         {"fleet": "$", "engine": "$.engines[]",
          "mission": "$.running_missions[]", "finding": "$.doctor.findings[]",
          "quota": "$.github_quota"}),
    )
    errors = []
    for endpoint, label, functions, roots in contracts:
        available = shapes[label]
        for path in sorted(web_field_reads(source, functions, roots)):
            if path not in available:
                errors.append(f"{endpoint}: web read {path} is absent")

    # Collection operations on the fetch roots are part of the wire contract,
    # not merely a property-read contract.
    decisions = function_source(source, "renderDecisions")
    if "$" not in shapes["browser_decisions"] or \
            "array" not in shapes["browser_decisions"]["$"]:
        errors.append("/api/v1/decisions: root must be an array")
    if re.search(r"\bdecisions\.(?:missions|pagination|integrity)\b", decisions):
        errors.append("/api/v1/decisions: array consumed as an object envelope")
    for function in ("mergeMissionPage", "renderMissions", "loadOlderMissions"):
        text = function_source(source, function)
        if re.search(r"\bpage\.(?:map|filter|forEach|length|slice)\b", text):
            errors.append(
                f"/api/v1/missions: invalid root collection operation in {function}")
    return errors


def swift_contract_errors(models, store, shapes):
    errors = []
    mappings = (
        ("/api/agent/v1/missions", "MissionPage", "$", "agent_missions"),
        ("/api/agent/v1/missions", "MissionPagination", "$.pagination",
         "agent_missions"),
        ("/api/agent/v1/missions", "MissionIntegrity", "$.integrity",
         "agent_missions"),
        # The collection row: what AppStore actually decodes for the list.
        ("/api/agent/v1/missions", "MissionSummary", "$.missions[]",
         "agent_missions"),
        # The detail route: the single-mission authoritative shape, checked
        # against its own live capture rather than the collection envelope.
        ("/api/agent/v1/missions/{id}", "MissionDetail", "$",
         "agent_mission_detail"),
        ("/api/agent/v1/decisions", "Decision", "$[]", "agent_decisions"),
    )
    for endpoint, model, prefix, shape_label in mappings:
        fields = swift_fields(models, model)
        available = shapes[shape_label]
        for key, type_name in fields.items():
            path = f"{prefix}.{key}"
            # Optional fields are allowed to be absent in a populated summary
            # variant. Required fields are an unconditional decode contract.
            if path not in available and not type_name.endswith("?"):
                errors.append(f"{endpoint}: required Swift field {path} is absent")
    expected_containers = (
        ("/api/agent/v1/missions", "agent_missions", "$", "object"),
        ("/api/agent/v1/missions", "agent_missions", "$.missions", "array"),
        ("/api/agent/v1/missions", "agent_missions", "$.missions[]", "object"),
        ("/api/agent/v1/missions", "agent_missions", "$.pagination", "object"),
        ("/api/agent/v1/missions", "agent_missions", "$.integrity", "object"),
        ("/api/agent/v1/decisions", "agent_decisions", "$", "array"),
        ("/api/agent/v1/decisions", "agent_decisions", "$[]", "object"),
    )
    for endpoint, label, path, kind in expected_containers:
        if kind not in shapes[label].get(path, ()):
            errors.append(f"{endpoint}: {path} must be {kind}")
    page = declaration(models, "struct", "MissionPage")
    if re.search(r"\bmissions\s*:\s*LossyArray\s*<", page):
        errors.append(
            "/api/agent/v1/missions: $.missions uses lossy mission-row decoding")
    if ".missions.elements" in store:
        errors.append(
            "/api/agent/v1/missions: AppStore discards malformed mission rows")

    # Detail-only nested fields do not occur in collection summaries, so bind
    # their Swift declarations explicitly to a real agent detail response.
    detail = shapes["agent_mission_detail"]
    nested = (
        ("MissionDetail", "story", "[StoryItem]?", "$.story", "array"),
        ("StoryItem", "text", "String", "$.story[].text", "string"),
        ("MissionDetail", "recovery_hint", "RecoveryHint?",
         "$.recovery_hint", "object"),
        ("RecoveryHint", "reason", "String",
         "$.recovery_hint.reason", "string"),
    )
    for model, key, type_name, path, kind in nested:
        fields = swift_fields(models, model)
        if fields.get(key) != type_name:
            errors.append(
                f"/api/agent/v1/missions/{{id}}: Swift "
                f"{model}.{key} must be {type_name}")
        if kind not in detail.get(path, ()):
            errors.append(
                f"/api/agent/v1/missions/{{id}}: {path} must be {kind}")
    return errors


def product_swift_contract_errors(models, shapes):
    """Bind required shared Product DTO fields to seeded live projections."""
    mappings = (
        ("/api/v1/work", "ProductWorkPage", "$", "work_page"),
        ("/api/v1/work", "ProductWork", "$.work[]", "work_page"),
        ("/api/v1/work", "ProductCursorPagination", "$.pagination", "work_page"),
        ("/api/v1/work/{id}", "ProductWorkDetail", "$", "work_detail"),
        ("/api/v1/work/{id}", "ProductWorkRevision", "$.revision", "work_detail"),
        ("/api/v1/work/{id}", "ProductWorkContent", "$.content", "work_detail"),
        ("/api/v1/work/{id}", "ProductWorkHandoff", "$.handoff", "work_detail"),
        ("/api/v1/builds", "ProductBuildPage", "$", "build_page"),
        ("/api/v1/builds", "ProductBuild", "$.builds[]", "build_page"),
        ("/api/v1/builds", "ProductCursorPagination", "$.pagination", "build_page"),
        ("/api/v1/builds/{id}", "ProductBuildDetail", "$", "build_detail"),
        ("/api/v1/library/knowledge", "ProductLibraryPage", "$", "library_page"),
        ("/api/v1/library/knowledge", "ProductKnowledge", "$.knowledge[]", "library_page"),
        ("/api/v1/library/knowledge", "ProductVisual", "$.visuals[]", "library_page"),
        ("/api/v1/library/knowledge", "ProductLibraryPagination", "$.pagination",
         "library_page"),
        ("/api/v1/library/knowledge", "ProductVisualProof", "$.visuals[].proof",
         "library_page"),
        ("/api/v1/library/knowledge", "ProductVisualProofLevel",
         "$.visuals[].proof.levels[]", "library_page"),
    )
    errors = []
    for endpoint, model, prefix, shape_label in mappings:
        fields = swift_fields(models, model)
        available = shapes[shape_label]
        for key, type_name in fields.items():
            path = f"{prefix}.{key}"
            if path not in available and not type_name.endswith("?"):
                errors.append(
                    f"{endpoint}: required Product field {model}.{key} "
                    f"is absent at {path}")
    return errors


class ResponseShapeParityTest(NativeCase):
    """Every test reads the projections captured once, so one native
    project and one server serve the whole class."""

    BROWSER_LOGIN = "contract-test@example.test"
    AGENT_TOKEN = "response-shape-test-token"

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        try:
            cls._build_fixture()
        except BaseException:
            cls.tearDownClass()
            raise

    @classmethod
    def tearDownClass(cls):
        resources = getattr(cls, "_resources", None)
        if resources is not None:
            resources.close()
        super().tearDownClass()

    def setUp(self):
        # NativeCase.setUp would provision a fresh, empty project per test.
        pass

    @classmethod
    def _build_fixture(cls):
        cls._resources = ExitStack()
        root = Path(cls._resources.enter_context(
            tempfile.TemporaryDirectory())).resolve()
        cls._resources.enter_context(mock.patch.dict(
            os.environ, {"AGENTOS_STATE_ROOT": str(root)}))
        policy_api.reset_store()
        cls._resources.callback(policy_api.reset_store)
        scope, _reader, project, private = scoped_identity(
            cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, scope, project)
        identities = IdentityAdmin(cls.admin)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(root / "blobs"),
            host=identities.host(scope.workspace, "response shape fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = MissionService(
            cls.graph, state_root=root, oracle_transports={},
            engines={"codex": object()}, engine_slots={"codex": 2},
            persistence=persistence)
        # The agent bearer is an explicitly enrolled owner, and the browser
        # owner the host's configured Tailscale login. Like the browser
        # owner, the agent is a member of every project: the integrity proof
        # covers the whole workspace, and a principal that cannot see all of
        # it gets "workspace_visibility_incomplete" instead of the proof.
        agent = identities.principal(
            scope.workspace, identities.person(scope.workspace, "agent"),
            provider="legacy-agent-api", subject="response-shape-agent")
        for member_of in (project, private):
            identities.membership(scope.workspace, member_of, agent, "owner")
        issuer = CredentialAdmin(cls.admin, scope.workspace)
        issuer.enroll("response-shape-agent", cls.AGENT_TOKEN)
        issuer.set_owner("response-shape-agent", True)
        cls.graph.runtime_config = {"browser_login": cls.BROWSER_LOGIN}

        mission_id = "mission-response-shape"
        workflow = WorkflowStore(database)
        workflow.create(scope, project, mission_id=mission_id,
                        goal="prove response shape", key=mission_id,
                        mission_payload={
            "goal": "prove response shape", "outcome": "clients agree",
            "expected_outcome": "parity", "engine": "codex",
            "repository": {"root": "/work/repo", "base_branch": "main",
                           "base_commit": "a" * 40, "slug": "acme/repo"},
            "writable_paths": ["agentos/web/app.js"],
            "verification_commands": [["python3", "-m", "unittest"]],
            "limits": {"timeout_seconds": 60, "max_files": 5,
                       "max_diff_lines": 500},
        })
        # The SQLite fixture wrote a RUNNING row directly; the native store
        # reaches RUNNING only through the workflow.
        for version, (state, trigger) in enumerate((
                ("APPROVED", "approve"), ("RUNNING", "launch"))):
            request = WorkflowCommand if version == 0 else ObservedEvent
            workflow.apply(scope, project, request(
                mission_id=mission_id, to_state=state, trigger=trigger,
                expected_version=version), key=f"{mission_id}:{version}")
        mission = cls.graph.require(mission_id)
        decision = cls.graph.put_node("Decision", {
            "kind": "approval", "title": "Approve parity",
            "question": "Ship it?", "rationale": "clients agree",
            "why_now": "before deploy", "options": ["approve", "reject"],
            "default": "reject", "consequence_if_ignored": "mission waits",
            "mission_goal": "prove response shape",
            "changed_files": ["agentos/web/app.js"],
            "original_limits": {"max_files": 4, "max_diff_lines": 400},
            "proposed_limits": {"max_files": 5, "max_diff_lines": 500},
            "stats": {"changed_files": 1, "diff_lines": 10},
            "original_digest": "old", "effective_digest": "new",
            "base_commit": "a" * 40, "run_id": "run-fixture",
            "head_commit": "b" * 40,
            "evidence_pack": {
                "goal": "prove response shape", "expected_outcome": "parity",
                "repository": "/work/repo",
                "writable_paths": ["agentos/web/app.js"],
                "max_files": 5, "max_diff_lines": 500,
                "engine": "codex", "size": "small",
                "containment": "bounded",
                "prior_art": [{"title": "prior fixture"}],
                "spec_shape": {
                    "advisory_only": True,
                    "may_gate": False,
                    "low_success_shape": False,
                    "success_criteria_count": {
                        "band": "1_to_2", "history": {
                            "settled_count": 0, "estimate_available": False,
                            "missing_reason": "insufficient_history",
                        },
                    },
                    "spec_size": {
                        "band": "under_1000_chars", "history": {
                            "settled_count": 0, "estimate_available": False,
                            "missing_reason": "insufficient_history",
                        },
                    },
                },
                "execution_role": {
                    "id": "implementer", "phase": "execute", "version": "1",
                    "label": "Implementer", "description": "implements",
                    "digest": "role-digest",
                },
                "routing": {
                    "risk_tier": "medium", "size": "small",
                    "selected": {"planning": "codex", "execution": "codex",
                                 "review": "reviewer"},
                    "recommended": {"planning": "codex", "execution": "codex",
                                    "review": "reviewer"},
                    "overrides": {},
                },
                "blast_radius": {"writable_paths": ["agentos/web/app.js"],
                                 "repository": "/work/repo", "engine": "codex",
                                 "max_files": 5, "max_diff_lines": 500,
                                 "network": False},
                "verification_commands": [["python3", "-m", "unittest"]],
                "risk_tier": "medium",
                "engine_mix": {"planning": "codex", "execution": "codex",
                               "review": "reviewer"},
            },
        }, {"creator": "contract-test"})
        cls.graph.put_edge(decision.id, mission.id, "decides")
        merge_decision = cls.graph.put_node("Decision", {
            "kind": "auto_merge_blocked",
            "title": "Auto-merge blocked: https://example.test/pr/1",
            "question": "Resolve delivery?", "options": ["acknowledge"],
            "pr_url": "https://example.test/pr/1", "pr_number": 1,
            "repository": "acme/repo", "blocker": "conflict",
            "conflicts": ["agentos/web/app.js"], "gate_command": "python3 -m unittest",
            "diagnostic": "content conflict",
        }, {"creator": "contract-test"})
        cls.graph.put_edge(merge_decision.id, mission.id, "decides")

        cls.jobs = Jobs()
        handler = make_handler(
            cls.service, cls.jobs, ts_identity=cls.BROWSER_LOGIN,
            **http_authority(cls.graph))
        cls._resources.callback(handler.close_contexts)
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        cls.server.daemon_threads = True
        cls._resources.callback(cls.server.server_close)
        cls.server_thread = threading.Thread(
            target=cls.server.serve_forever, daemon=True)
        cls.server_thread.start()
        cls._resources.callback(cls.server_thread.join, timeout=5)
        cls._resources.callback(cls.server.shutdown)
        port = cls.server.server_address[1]

        def route(path, *, agent=False):
            headers = ({"Authorization": f"Bearer {cls.AGENT_TOKEN}"}
                       if agent else {TS_LOGIN_HEADER: cls.BROWSER_LOGIN})
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}{path}", headers=headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                if response.status != 200:
                    raise AssertionError(f"{path} returned {response.status}")
                return json.loads(response.read())

        # Native reads report the background integrity observation. Record
        # one verified observation first, so both route twins describe the
        # same verified proof instead of racing the background walk.
        cls.graph.verify_integrity()
        browser_missions = route("/api/v1/missions")
        agent_missions = route("/api/agent/v1/missions", agent=True)
        browser_mission_detail = route(f"/api/v1/missions/{mission.id}")
        agent_mission_detail = route(
            f"/api/agent/v1/missions/{mission.id}", agent=True)
        browser_decisions = cls.service.open_decisions()
        agent_decisions = [
            {**row, "decision": _raw_node(cls.graph.require(row["decision_id"]))}
            for row in browser_decisions
        ]
        policy = policy_projection(cls.service)
        doctor = {
            "healthy": False,
            "findings": [{"code": "contract.fixture", "severity": "warning",
                          "detail": "fixture", "message": "fixture"}],
            "usage": {"observed_cost_usd": 1.25, "observed_tokens": 42},
            "github_quota": {
                "status": "healthy", "observed_at": 1_700_000_000,
                "freshness": "fresh", "deferred_delivery_count": 1,
                "next_retry_at": 1_700_000_100,
                "graphql": {"remaining": 4000, "limit": 5000,
                            "reset": 1_700_000_200},
                "core": {"remaining": 4500, "limit": 5000,
                         "reset": 1_700_000_200},
            },
        }
        with mock.patch(
                "agentos.server.fleet_doctor_projection",
                return_value=doctor), \
             mock.patch("agentos.engine_health.cached_canary_table",
                        return_value={}), \
             mock.patch("agentos.engine_health.latest_canary_result",
                        return_value=None):
            fleet = cockpit_fleet_projection(cls.service)
        projections = {
            "browser_missions": browser_missions,
            "agent_missions": agent_missions,
            "browser_mission_detail": browser_mission_detail,
            "agent_mission_detail": agent_mission_detail,
            "browser_decisions": browser_decisions,
            "agent_decisions": agent_decisions,
            "browser_policy": policy,
            "agent_policy": policy,
            "cockpit_fleet": fleet,
        }
        cls.shapes = {
            label: normalized_shape(value)
            for label, value in projections.items()
        }
        work_product = WorkProduct(cls.service)
        work_detail = work_product.create(
            text="Seed Product contract fixtures",
            repo_root="/work/repo", actor="contract-test", tags=["ios"])
        work_page = work_product.list(limit=25)
        build_product = BuildProduct(cls.service)
        build_page = build_product.list(limit=25)
        build_detail = build_product.get(mission.id)
        cls.service.record_memory(
            statement="Product responses retain one native model authority.",
            repo_root="/work/repo", kind="constraint", actor="contract-test",
            tags=["ios"])
        visual = cls.graph.put_node("Evidence", {
            "kind": "visual", "title": "Product contract proof",
            "description": "Deterministic accepted visual fixture.",
            "digest": "sha256:product-contract-visual",
            "source_build_id": mission.id,
        }, {"creator": "contract-test"})
        accepted = cls.graph.put_node("Event", {
            "kind": "visual.accepted", "visual_id": visual.id,
            "source_build_id": mission.id,
            "accepted_at": "2026-08-22T00:00:00Z",
        }, {"creator": "contract-test"})
        cls.graph.put_edge(accepted.id, visual.id, "receipt_of")
        library_page = LibraryProduct(cls.service).list_knowledge(limit=25)
        cls.product_fixtures = {
            "work_page": work_page,
            "work_detail": work_detail,
            "build_page": build_page,
            "build_detail": build_detail,
            "library_page": library_page,
        }
        cls.product_shapes = {
            label: normalized_shape(value)
            for label, value in cls.product_fixtures.items()
        }
        cls.models = MODELS.read_text(encoding="utf-8")
        cls.product_models = PRODUCT_MODELS.read_text(encoding="utf-8")
        cls.store = STORE.read_text(encoding="utf-8")
        cls.app = APP.read_text(encoding="utf-8")

    def test_live_json_shapes_match_checked_fixture(self):
        if REGENERATE_FIXTURE:
            write_fixture(self.shapes)
        expected = json.loads(FIXTURE.read_text(encoding="utf-8"))
        self.assertEqual(
            fixture_errors(self.shapes, expected), [],
            "response_shape_contract.json is stale; run "
            "`python3 tests/test_response_shape_parity.py "
            "--regenerate-fixture`, then review the wire-shape change")

    def test_mission_route_twins_share_the_complete_object_envelope(self):
        browser = self.shapes["browser_missions"]
        agent = self.shapes["agent_missions"]
        self.assertEqual(browser, agent)
        self.assertEqual(browser["$"], ["object"])
        for key in ("missions", "integrity", "pagination"):
            self.assertIn(f"$.{key}", browser, f"/api/v1/missions missing $.{key}")
            self.assertIn(
                f"$.{key}", agent, f"/api/agent/v1/missions missing $.{key}")
        browser_detail = self.shapes["browser_mission_detail"]
        agent_detail = self.shapes["agent_mission_detail"]
        for path, kinds in browser_detail.items():
            self.assertEqual(
                agent_detail.get(path), kinds,
                f"agent mission detail diverged from browser detail at {path}")

    def test_web_reads_and_collection_assumptions_match_served_shapes(self):
        self.assertEqual(web_contract_errors(self.app, self.shapes), [])

    def test_swift_decoded_fields_and_containers_match_agent_shapes(self):
        self.assertEqual(
            swift_contract_errors(self.models, self.store, self.shapes), [])

    def test_seeded_product_fixtures_match_shared_swift_models(self):
        self.assertEqual(
            product_swift_contract_errors(
                self.product_models, self.product_shapes), [])

    def test_seeded_product_fixture_digest_detects_response_drift(self):
        actual = product_fixture_digest(self.product_shapes)
        self.assertEqual(
            actual, PRODUCT_FIXTURE_DIGEST,
            "Product Work/Build/Library/visual fixtures are stale; review the "
            f"seeded projection drift and set PRODUCT_FIXTURE_DIGEST to {actual}")

    def test_product_drift_error_names_route_model_and_required_key(self):
        mutated = self.product_models.replace(
            "var title: String\n    var repository: ProductRepository",
            "var driftedTitle: String\n    var repository: ProductRepository", 1)
        errors = product_swift_contract_errors(mutated, self.product_shapes)
        self.assertIn(
            "/api/v1/work: required Product field "
            "ProductWork.drifted_title is absent at $.work[].drifted_title",
            errors)

    def test_invented_web_field_names_endpoint_and_path(self):
        mutated = self.app.replace(
            "const fleet = await api(\"/api/v1/cockpit/fleet\");",
            'const fleet = await api("/api/v1/cockpit/fleet"); fleet.invented;', 1)
        errors = web_contract_errors(mutated, self.shapes)
        self.assertIn(
            "/api/v1/cockpit/fleet: web read $.invented is absent", errors)

    def test_invalid_mission_root_collection_operation_names_endpoint(self):
        mutated = self.app.replace(
            "function mergeMissionPage(page) {",
            "function mergeMissionPage(page) { page.map(() => null);", 1)
        errors = web_contract_errors(mutated, self.shapes)
        self.assertTrue(any(
            error.startswith("/api/v1/missions: invalid root collection operation")
            for error in errors), errors)

    def test_invented_required_swift_field_names_endpoint_and_path(self):
        mutated = self.models.replace(
            "var chainHealthy: Bool?",
            "var inventedRequired: String\n    var chainHealthy: Bool?", 1)
        errors = swift_contract_errors(mutated, self.store, self.shapes)
        self.assertIn(
            "/api/agent/v1/missions: required Swift field "
            "$.integrity.invented_required is absent", errors)

    def test_nested_swift_story_and_recovery_names_are_wire_bound(self):
        mutations = (
            ("MissionDetail", "var story: [StoryItem]?",
             "var stories: [StoryItem]?"),
            ("StoryItem", "var text: String", "var prose: String"),
            ("MissionDetail", "var recoveryHint: RecoveryHint?",
             "var recoverySignal: RecoveryHint?"),
            ("RecoveryHint", "var reason: String", "var explanation: String"),
        )
        for model, before, after in mutations:
            with self.subTest(mutation=after):
                original = declaration(self.models, "struct", model)
                changed = original.replace(before, after, 1)
                self.assertNotEqual(changed, original)
                mutated = self.models.replace(original, changed, 1)
                self.assertNotEqual(mutated, self.models)
                errors = swift_contract_errors(
                    mutated, self.store, self.shapes)
                self.assertTrue(any(
                    "/api/agent/v1/missions/{id}: Swift" in error
                    for error in errors), errors)

    def test_lossy_mission_rows_are_rejected_and_visible_error_path_remains(self):
        mutated_models = self.models.replace(
            "var missions: [MissionSummary]",
            "var missions: LossyArray<MissionSummary>", 1)
        mutated_store = self.store.replace(
            "missions = page.missions", "missions = page.missions.elements", 1)
        errors = swift_contract_errors(
            mutated_models, mutated_store, self.shapes)
        self.assertTrue(any("lossy mission-row decoding" in e for e in errors))
        self.assertTrue(any("discards malformed mission rows" in e for e in errors))
        self.assertIn("case .failure(let error)", self.store)
        self.assertIn("missionsFailure", self.store)
        self.assertIn("lastError = AppError(message: missionsFailure)", self.store)

    def test_stale_fixture_mutation_is_rejected(self):
        stale = json.loads(json.dumps(self.shapes))
        path = next(
            path for path in stale["browser_policy"] if path != "$")
        stale["browser_policy"].pop(path)
        errors = fixture_errors(self.shapes, stale)
        self.assertEqual(len(errors), 1)
        self.assertIn(f"browser_policy: stale fixture at {path}", errors[0])


if __name__ == "__main__":
    unittest.main()
