"""iOS <-> server contract parity for the mission collection envelope.

The pagination change (PR #99) silently blanked the iOS Work tab: the agent
missions route switched from a bare array to `{missions, integrity,
pagination}` while the Swift models were excluded from the mission's scope.
These are textual parity gates in the style of test_ios_theme.py: the server
shape is read from a LIVE mission_summary_page(), the Swift side from the
committed sources — so the server shape cannot move again without iOS moving
in the same commit.
"""

from contextlib import ExitStack
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from agentos.server import compact_mission_page, lean_mission_page
from agentos.storage.blobs import BlobStore
from agentos.storage.database import Database
from agentos.storage.identity import IdentityAdmin
from agentos.storage.project_graph import ProjectGraph
from agentos.storage.service import PostgresServicePersistence
from agentos.storage.workflow import WorkflowStore
from agentos.workflow import ObservedEvent, WorkflowCommand
from tests.factories import make_service
from tests.native_case import NativeCase, refuse_sqlite_graph
from tools.postgres_rehearsal import scoped_identity

try:
    from tests.test_service_loop import StubEngine, StubOracle, proposal
except ModuleNotFoundError:
    from test_service_loop import StubEngine, StubOracle, proposal

REPO_ROOT = Path(__file__).resolve().parent.parent
IOS_ROOT = REPO_ROOT / "apps" / "ios" / "AgentOS"
TOOLS = REPO_ROOT / "tools"
if str(TOOLS) not in sys.path:
    sys.path.insert(0, str(TOOLS))
import verify_ios_contract as contract  # noqa: E402


def setUpModule():
    # A converted module never falls back to the SQLite graph.
    unittest.addModuleCleanup(refuse_sqlite_graph())


def snake_to_camel(name: str) -> str:
    head, *rest = name.split("_")
    return head + "".join(part.capitalize() for part in rest)


def swift_struct(source: str, name: str) -> str:
    match = re.search(rf"struct {re.escape(name)}\b.*?\n}}", source, re.DOTALL)
    if not match:
        raise AssertionError(f"struct {name} not found in Swift sources")
    return match.group(0)


class IosMissionEnvelopeContractTest(NativeCase):
    """Every test only reads, so one native project serves the whole class."""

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
        # Resolved: a Build records its repository by resolved path, and a
        # macOS temporary directory sits behind the /var link.
        root = Path(cls._resources.enter_context(tempfile.TemporaryDirectory())).resolve()
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True,
                       capture_output=True)
        (repo / "README.md").write_text("x\n")
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                        "commit", "-qm", "base"], cwd=repo, check=True)
        scope, _reader, project, _private = scoped_identity(cls.admin, cls.__qualname__)
        database = Database(cls.runtime_dsn)
        cls._resources.callback(database.close)
        cls.graph = ProjectGraph(database, scope, project)
        cls.long_goals = [
            (
                f"Mission {index}: preserve the complete original prose while "
                f"delivering a distinct, carefully explained phone workflow "
                f"for scenario {index} with enough detail to stress the wire "
                "envelope."
            )
            for index in range(50)
        ]
        cls.blocked_reasons = [
            (
                f"Blocker {index}: a detailed external dependency explanation "
                f"that must remain available outside the lean collection for "
                f"operators investigating scenario {index}."
            )
            for index in range(50)
        ]
        identities = IdentityAdmin(cls.admin)
        persistence = PostgresServicePersistence(
            cls.graph, blobs=BlobStore(root / "blobs"),
            host=identities.host(scope.workspace, "ios contract fixture"),
            notification_channels=[])
        cls._resources.callback(persistence.notifier.close)
        cls.service = make_service(
            cls.graph, root / "state", persistence=persistence,
            oracle_transports={
                "stub": StubOracle(
                    "stub", [proposal(goal=goal) for goal in cls.long_goals])
            },
            engines={"stub": StubEngine("")})
        identities.bind_checkout(scope.workspace, cls.service.registry.host, repo.as_posix(), project)
        cls.mission_ids = []
        for index in range(50):
            view = cls.service.new_idea(
                idea_text=f"contract scenario {index}",
                repo_root=repo.as_posix(), engine="stub")
            cls.mission_ids.append(view["mission_id"])
        # The native store records a blocked reason only with a transition,
        # and no transition returns to SPEC_READY: block each Build at
        # launch, a state that also needs the owner.
        workflow = WorkflowStore(database)
        for mission_id, reason in zip(cls.mission_ids, cls.blocked_reasons):
            version = cls.graph.mission_rows(mission_id=mission_id)[0]["workflow_version"]
            for offset, (state, trigger, blocked) in enumerate((
                    ("APPROVED", "approve", None),
                    ("RECOVERY_REQUIRED", "launch_failed", reason))):
                request = WorkflowCommand if trigger == "approve" else ObservedEvent
                workflow.apply(scope, project, request(
                    mission_id=mission_id, to_state=state, trigger=trigger,
                    expected_version=version + offset, blocked=blocked),
                    key=f"{mission_id}:{version + offset}")
        cls.page = cls.service.mission_summary_page(limit=50)
        # AppStore always requests `projection=compact` (see
        # test_native_..._fetches_the_envelope below) — that bounded row
        # shape, not the raw summary row, is what MissionSummary must decode.
        cls.compact_page = compact_mission_page(cls.page)
        cls.models = (IOS_ROOT / "Models" / "Models.swift").read_text()
        cls.store = (IOS_ROOT / "Store" / "AppStore.swift").read_text()
        cls.history = (IOS_ROOT / "Screens" / "HistoryView.swift").read_text()
        cls.work = (IOS_ROOT / "Screens" / "WorkView.swift").read_text()
        cls.backlog_view = (
            IOS_ROOT / "Screens" / "BacklogView.swift").read_text()
        cls.root_tabs = (
            IOS_ROOT / "App" / "RootTabView.swift").read_text()
        cls.mission_detail = (
            IOS_ROOT / "Screens" / "MissionDetailView.swift").read_text()
        cls.settings = (
            IOS_ROOT / "Screens" / "SettingsView.swift").read_text()
        cls.brain = (
            IOS_ROOT / "Screens" / "BrainView.swift").read_text()

    def test_swift_declares_the_envelope(self):
        page_struct = swift_struct(self.models, "MissionPage")
        for key in self.page:  # missions / integrity / pagination
            self.assertIn(snake_to_camel(key), page_struct,
                          f"MissionPage lacks envelope key {key}")

    def test_brain_turns_render_shared_summary_and_disclosed_detail(self):
        entry = swift_struct(self.models, "BrainEntry")
        for field in (
            "summary", "reason", "actionLabel", "result", "stateLabel",
            "consequence", "detail", "branchID", "branchOriginID",
            "branchOriginSummary", "activeBranch", "proposalDigest",
            "stateDigest", "agentRole", "brainEpoch", "inReplyTo",
            "processing",
        ):
            self.assertIn(field, entry)
        for phrase in (
            "Text(primaryText)",
            "if showsResult, let result = entry.result", "entry.stateLabel",
            'DisclosureGroup("Full details")', ".textSelection(.enabled)",
            'Text("Review decision")',
        ):
            self.assertIn(phrase, self.brain)
        self.assertNotIn("actionLine", self.models)
        self.assertNotIn("entry.action?.string", self.brain)

    def test_every_summary_row_key_exists_on_the_swift_model(self):
        row = self.compact_page["missions"][0]
        summary_struct = swift_struct(self.models, "MissionSummary")
        for key in row:
            self.assertIn(
                snake_to_camel(key), summary_struct,
                f"server emits collection-row key '{key}' but MissionSummary "
                f"has no '{snake_to_camel(key)}' — the shapes have drifted")

    def test_mission_summary_and_detail_are_distinct_types(self):
        # The seam the three refresh/deep-link/approve bugs traced back to:
        # a summary-shaped row and a genuinely loaded detail were the same
        # Swift type. They must now be distinct, with an explicit ID-keyed
        # detail lifecycle in AppStore instead of nil-field inference.
        self.assertIn("struct MissionSummary", self.models)
        self.assertIn("struct MissionDetail", self.models)
        self.assertIn("var missions: [MissionSummary]", self.store)
        self.assertIn(
            "var missionDetails: [String: MissionDetailState]", self.store)
        state = re.search(
            r"enum MissionDetailState\b.*?\n}", self.store, re.DOTALL)
        self.assertIsNotNone(state)
        for case in ("notLoaded", "loading", "loaded(MissionDetail)", "failed(AppError)"):
            self.assertIn(f"case {case}", state.group(0))

    def test_lean_summary_projection_has_only_phone_list_fields(self):
        projected = lean_mission_page(self.page)
        self.assertEqual(
            set(projected["missions"][0]),
            {
                "mission_id", "mission_ref", "goal", "state",
                "displayed_state", "engine", "updated_at", "needs_you",
            },
        )
        self.assertEqual(
            set(projected), set(self.page),
            "fields=summary must retain the canonical page envelope",
        )
        self.assertTrue(projected["missions"][0]["needs_you"])

    def test_lean_projection_does_not_mutate_default_envelope(self):
        before = json.dumps(self.page, sort_keys=True, separators=(",", ":"))
        lean_mission_page(self.page)
        after = json.dumps(self.page, sort_keys=True, separators=(",", ":"))
        self.assertEqual(after, before)
        self.assertNotIn("needs_you", self.page["missions"][0])

    def test_fifty_lean_summary_rows_stay_under_twenty_kilobytes(self):
        self.assertEqual(len(self.page["missions"]), 50)
        source_by_id = {
            row["mission_id"]: row for row in self.page["missions"]
        }
        for mission_id, goal, blocker in zip(
                self.mission_ids, self.long_goals, self.blocked_reasons):
            self.assertEqual(source_by_id[mission_id]["goal"], goal)
            self.assertEqual(source_by_id[mission_id]["blocked_reason"], blocker)

        projected = lean_mission_page(self.page)
        for source, lean in zip(self.page["missions"], projected["missions"]):
            self.assertLessEqual(len(lean["goal"]), 40)
            self.assertLessEqual(len(lean["mission_ref"]["label"]), 40)
            self.assertEqual(lean["mission_ref"]["type"],
                             source["mission_ref"]["type"])
            self.assertEqual(lean["mission_ref"]["id"],
                             source["mission_ref"]["id"])
            self.assertNotIn("blocked_reason", lean)

        encoded = json.dumps(
            projected, separators=(",", ":")).encode()
        self.assertLess(len(encoded), 20_000)

    def test_every_pagination_key_exists_on_the_swift_model(self):
        pagination_struct = swift_struct(self.models, "MissionPagination")
        for key in self.page["pagination"]:
            self.assertIn(
                snake_to_camel(key), pagination_struct,
                f"pagination key '{key}' missing from MissionPagination")

    def test_store_fetches_the_envelope_not_a_bare_list(self):
        self.assertIn("fetchMissionPage", self.store)
        self.assertNotIn(
            'fetchList(client, "missions")', self.store,
            "AppStore still fetches missions as a bare list — that decode "
            "fails silently against the paginated envelope")

    def test_missions_failure_is_surfaced_not_swallowed(self):
        # The decode failure that hid this break must reach lastError.
        self.assertRegex(self.store, r"missionsFailure",
                         "missions fetch failures are not surfaced")
        self.assertIn("Mission list couldn’t be loaded.", self.store)
        self.assertIn("Current Brain status is still available below.", self.store)
        self.assertIn("Last-known Brain status remains below.", self.store)

    def test_operator_collections_do_not_turn_failed_reads_into_empty_states(self):
        for collection in ("Decisions", "Jobs", "Backlog"):
            self.assertIn(f"hasLoaded{collection}", self.store)
        for error in ("decisionsError", "jobsError", "backlogError"):
            self.assertIn(error, self.store)
        self.assertIn("fetchListResult", self.store)
        backlog = (IOS_ROOT / "Screens" / "BacklogView.swift").read_text("utf-8")
        self.assertIn('Label("Backlog unavailable"', backlog)
        self.assertIn('Text("Loading Backlog…")', backlog)
        self.assertIn("store.backlog.isEmpty, let error = store.backlogError", backlog)
        self.assertIn('Button("Try Again")', backlog)
        self.assertIn('Text("Loading decisions…")', self.work)
        self.assertIn("store.decisionsError", self.work)
        self.assertIn("store.jobsError", self.work)

    def test_backlog_receipts_wait_for_explicit_dismissal(self):
        self.assertIn('Button("Dismiss") { listNote = nil }', self.backlog_view)
        self.assertIn('Label(message, systemImage: "checkmark.circle.fill")',
                      self.backlog_view)
        self.assertNotIn("listNoteSeq", self.backlog_view)
        self.assertNotIn("Task.sleep(for: .seconds(3))", self.backlog_view)

    def test_failed_initial_mission_load_never_renders_as_empty(self):
        self.assertIn("var missionCollectionUnavailable", self.store)
        self.assertIn("missions.isEmpty && missionPagination == nil", self.store)
        self.assertIn("if store.missionCollectionUnavailable", self.history)
        self.assertIn('Label("History unavailable"', self.history)
        self.assertIn('Button("Try Again")', self.history)
        self.assertIn("if !store.missionCollectionUnavailable", self.work)
        self.assertIn('title: "Try Again"', self.work)

    def test_store_follows_cursor_and_exposes_loading_failure_and_retry(self):
        self.assertIn("loadMoreMissions", self.store)
        self.assertRegex(
            self.store, r'query\["cursor"\]\s*=\s*cursor',
            "next_cursor is not sent back to the collection route")
        self.assertIn("isLoadingMoreMissions", self.store)
        self.assertIn("missionPageError", self.store)
        self.assertIn("retryMissionPagination", self.store)
        self.assertIn("Retry loading older missions", self.history)
        self.assertIn('Text("Load older missions")', self.history)
        self.assertIn("store.loadedMissionCount", self.history)

    def test_refresh_and_load_more_use_one_stable_deduplicating_merge(self):
        self.assertIn(
            "mergeMissionRows(page.missions, missions)", self.store,
            "first-page refresh must win duplicates while preserving the tail")
        self.assertIn(
            "mergeMissionRows(missions, page.missions)", self.store,
            "load-more must preserve current ordering and append older rows")
        helper = re.search(
            r"func mergeMissionRows\b.*?\n}", self.models, re.DOTALL)
        self.assertIsNotNone(helper)
        self.assertIn("Set<String>", helper.group(0))

    def test_stale_load_more_cannot_replace_a_new_first_page(self):
        self.assertIn("missionRequestGeneration", self.store)
        self.assertRegex(
            self.store,
            r"generation == missionRequestGeneration",
            "load-more results are not bound to the active first-page generation")

    def test_native_project_focus_is_server_scoped_and_persistent(self):
        self.assertIn('query["repo_root"] = repositoryRoot', self.store)
        self.assertIn("func focusRepository", self.store)
        self.assertIn('"agentos.projectFocus"', self.store)
        self.assertIn("missionCollectionRepositoryRoot", self.store)
        self.assertIn("projectMenu", self.work)
        self.assertIn("store.selectedProjectLabel", self.history)
        self.assertIn("store.selectedRepositoryRoot", self.backlog_view)

    def test_operator_refresh_errors_do_not_mislabel_missing_routes_as_network(self):
        self.assertIn("if let missionsFailure", self.store)
        self.assertIn("if apiError.isMissingRoute", self.store)
        self.assertIn("Update the Agent OS server, then try again.", self.store)
        self.assertIn("Check the server address and your network.", self.store)
        refresh = self.store.split("func refreshAll()", 1)[1].split(
            "private nonisolated static func fetchList", 1)[0]
        self.assertNotIn("is Tailscale on?", refresh)

    def test_native_repository_choices_come_only_from_canonical_repos(self):
        known_repos = re.search(
            r"var knownRepos: \[String\].*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(known_repos)
        self.assertIn("repositories.compactMap", known_repos.group(0))
        self.assertNotIn("missions.compactMap", known_repos.group(0))
        self.assertNotIn("backlog.compactMap", known_repos.group(0))

    def test_native_repository_choices_group_registry_rows_by_slug(self):
        format_source = (IOS_ROOT / "Models" / "Format.swift").read_text()
        self.assertRegex(
            format_source,
            r"nonisolated struct RepositoryChoice\b[^{]*\{\s*"
            r"let label: String\s*let root: String\s*var roots: \[String\]")
        choices = re.search(
            r"static func repositoryChoices\(_ rows: \[JSONValue\]\)"
            r" -> \[RepositoryChoice\].*?\n    }",
            format_source, re.DOTALL)
        self.assertIsNotNone(choices)
        body = choices.group(0)
        self.assertIn('row["slug"]', body)
        self.assertIn("slug.lowercased()", body)
        self.assertIn('row["aliases"]', body)
        self.assertIn("label: slug.isEmpty ? repoName(root) : slug", body)
        self.assertIn("choices[index].roots.append(member)", body)
        decode_tests = (
            REPO_ROOT / "apps" / "ios" / "AgentOSContractTests"
            / "ContractDecodeTests.swift").read_text()
        self.assertIn(
            "func testRepositoryChoicesLabelNumberedCoreCheckoutsBySlug",
            decode_tests)
        self.assertIn(
            "func testRepositoryChoicesCollapseRootsSharingOneSlug",
            decode_tests)

    def test_native_repo_names_read_registry_slugs_on_every_screen(self):
        format_source = (IOS_ROOT / "Models" / "Format.swift").read_text()
        repo_name = re.search(
            r"static func repoName\(_ path: String\?\) -> String \{.*?\n    }",
            format_source, re.DOTALL)
        self.assertIsNotNone(repo_name)
        body = repo_name.group(0)
        lookup = body.index("repositorySlugIndex.slug(for: path)")
        fallback = body.index('path.split(separator: "/").last')
        self.assertLess(lookup, fallback)
        index = re.search(
            r"static func indexRepositorySlugs\(_ rows: \[JSONValue\]\) \{"
            r".*?\n    }",
            format_source, re.DOTALL)
        self.assertIsNotNone(index)
        self.assertIn('row["slug"]', index.group(0))
        self.assertIn(".trimmingCharacters(", index.group(0))
        self.assertIn('row["aliases"]', index.group(0))
        self.assertNotIn("on_this_host", index.group(0))
        self.assertIn("repositorySlugIndex.replace(slugs)", index.group(0))
        slug_index = re.search(
            r"final class RepositorySlugIndex: @unchecked Sendable \{.*?\n}",
            format_source, re.DOTALL)
        self.assertIsNotNone(slug_index)
        self.assertIn("private let lock = NSLock()", slug_index.group(0))
        self.assertEqual(slug_index.group(0).count("lock.lock()"), 2)

        stored = re.search(
            r"var repositories: \[JSONValue\] = \[\] \{.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(stored)
        self.assertIn(
            "didSet { Format.indexRepositorySlugs(repositories) }",
            stored.group(0))
        identity = re.search(
            r"private func canonicalRepositoryIdentity\(.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(identity)
        self.assertIn("for repository in repositories {", identity.group(0))
        self.assertNotIn("on_this_host", identity.group(0))

        decode_tests = (
            REPO_ROOT / "apps" / "ios" / "AgentOSContractTests"
            / "ContractDecodeTests.swift").read_text()
        for name in (
                "testRepoNameLabelsNumberedCoreCheckoutsBySlug",
                "testRepoNameFallsBackToLastSegmentWithoutASlug",
                "testRepositoryChoicesSkipOffHostRowsThatStillLabelBySlug"):
            self.assertIn(f"func {name}()", decode_tests)

    def test_native_project_picker_skips_rows_on_other_hosts(self):
        format_source = (IOS_ROOT / "Models" / "Format.swift").read_text()
        choices = re.search(
            r"static func repositoryChoices\(_ rows: \[JSONValue\]\)"
            r" -> \[RepositoryChoice\].*?\n    }",
            format_source, re.DOTALL)
        self.assertIsNotNone(choices)
        self.assertIn(
            'for row in rows where row["on_this_host"] != .bool(false) {',
            choices.group(0))

    def test_native_project_picker_renders_one_button_per_slug_choice(self):
        picker = re.search(
            r"private var projectChoices: some View.*?\n    }",
            self.work, re.DOTALL)
        self.assertIsNotNone(picker)
        self.assertIn(
            "ForEach(store.repositoryChoices, id: \\.root) { choice in",
            picker.group(0))
        self.assertIn("Button(choice.label)", picker.group(0))
        self.assertIn(
            "store.focusRepository(choice.root)", picker.group(0))
        self.assertNotIn("Format.repoName", picker.group(0))
        self.assertNotIn("store.knownRepos", picker.group(0))
        self.assertIn(
            "Format.repositoryChoices(repositories)", self.store)
        label = re.search(
            r"var selectedProjectLabel: String \{.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(label)
        self.assertIn("selectedRepositoryChoice?.label", label.group(0))
        self.assertNotIn("Format.repoName", label.group(0))

    def test_native_project_missions_keep_every_root_of_the_choice(self):
        filtered = re.search(
            r"var projectMissions: \[MissionSummary\] \{.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(filtered)
        self.assertIn("selectedRepositoryChoice?.roots", filtered.group(0))
        self.assertIn(
            "roots.contains(missionRepositoryRoot($0))", filtered.group(0))
        self.assertNotIn(
            "missionRepositoryRoot($0) == selectedRepositoryRoot",
            filtered.group(0))
        selected = re.search(
            r"var selectedRepositoryChoice: RepositoryChoice\? \{.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(selected)
        self.assertIn(
            "$0.roots.contains(selectedRepositoryRoot)", selected.group(0))

    def test_native_refresh_keeps_repository_and_mission_reads_concurrent(self):
        refresh = re.search(
            r"func refreshAll\(\) async.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(refresh)
        self.assertIn(
            "async let reposFetch = Self.fetchRepositoryList(client)",
            refresh.group(0))
        self.assertIn("refreshRequestedWhileBusy = true", refresh.group(0))
        self.assertIn("await refreshAll()", refresh.group(0))
        self.assertIn("async let missionsFetch = Self.fetchMissionPage",
                      refresh.group(0))
        await_all = refresh.group(0).index(" = await (")
        self.assertLess(refresh.group(0).index("async let reposFetch"), await_all)
        self.assertLess(refresh.group(0).index("async let missionsFetch"), await_all)
        self.assertGreater(
            refresh.group(0).index("repairRepositorySelection()"), await_all,
            "repository repair must not serialize the ordinary refresh fan-out")
        self.assertIn("missionsFailure", refresh.group(0))
        self.assertIn("Self.pageErrorMessage(error)", refresh.group(0))

    def test_native_repairs_stale_repository_focus(self):
        repair = re.search(
            r"func repairRepositorySelection\b.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(repair)
        self.assertIn("canonicalRepositoryIdentity", repair.group(0))
        self.assertIn("knownRepos.first", repair.group(0))
        self.assertIn("repairedRepositoryRoots", repair.group(0))
        self.assertIn("identity?.isAlias == true", repair.group(0))
        self.assertNotRegex(
            repair.group(0),
            r"if !repaired\\.isEmpty.*repairedRepositoryRoots",
            "unknown/custom roots must not become submission aliases")

    def test_native_maps_repository_aliases_before_fetch_and_submission(self):
        canonical = re.search(
            r"func canonicalRepositoryIdentity\b.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(canonical)
        self.assertIn('repository["aliases"]', canonical.group(0))
        self.assertIn("aliases.contains(normalized)", canonical.group(0))
        self.assertIn("return (root, true)", canonical.group(0))
        focus = re.search(
            r"func focusRepository\b.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(focus)
        self.assertIn("canonicalRepositoryRoot", focus.group(0))
        for action in ("queueIdea", "submitIdea"):
            method = re.search(
                rf"func {action}\b.*?\n    }}",
                self.store, re.DOTALL)
            self.assertIsNotNone(method)
            self.assertIn("repositoryRootForSubmission", method.group(0))
        submission = re.search(
            r"func repositoryRootForSubmission\b.*?\n    }",
            self.store, re.DOTALL)
        self.assertIsNotNone(submission)
        self.assertIn("repairedRepositoryRoots", submission.group(0))

    def test_deep_link_refresh_does_not_mutate_page_cursor(self):
        refresh = re.search(
            r"func refreshMission\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(refresh)
        body = refresh.group(0)
        self.assertNotIn("missionPagination", body)
        # An off-page (deep-linked) mission's detail fetch must populate only
        # the ID-keyed detail store, never insert into, reorder, or change
        # the count of the paginated summary array.
        self.assertIn("missionDetails[id] = .loaded(detail)", body)
        self.assertNotIn("missions.insert", body)
        self.assertNotIn("missions.firstIndex", body)
        self.assertNotIn("missions[index]", body)

    def test_pull_to_refresh_never_downgrades_a_loaded_detail(self):
        # The summary refresh/load-more paths must only ever touch the
        # paginated `missions` array — never the ID-keyed detail store —
        # so a pull-to-refresh can never overwrite or discard a mission's
        # already-loaded detail.
        refresh_all = re.search(
            r"func refreshAll\(\) async.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(refresh_all)
        self.assertNotIn("missionDetails", refresh_all.group(0))
        load_more = re.search(
            r"func loadMoreMissions\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(load_more)
        self.assertNotIn("missionDetails", load_more.group(0))

    def test_mission_detail_state_transitions_without_flashing_stale_data(self):
        refresh = re.search(
            r"func refreshMission\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(refresh)
        body = refresh.group(0)
        # An unseen mission starts loading; a background refetch of an
        # already-loaded mission must not regress to `.loading` and flash a
        # spinner over data already on screen.
        self.assertIn("missionDetails[id] = .loading", body)
        self.assertIn("case .loaded = missionDetails[id]", body)
        # A failed fetch only ever produces `.failed` when nothing was
        # loaded yet — it must never downgrade an existing `.loaded` state.
        self.assertIn("missionDetails[id] = .failed(", body)
        self.assertLess(
            body.index("guard let detail"),
            body.index("missionDetails[id] = .failed("),
            "the not-loaded failure path must be inside the fetch-failed branch")

    def test_approve_self_heals_the_missing_digest_binding(self):
        # Collection rows never carry mission_digest at all now — a fast
        # approve tap must fetch the detail once, not fail
        # (device bug 2026-07-25).
        approve = re.search(
            r"func approveMission\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(approve)
        self.assertIn("refreshMission(missionID)", approve.group(0))
        self.assertLess(
            approve.group(0).index("refreshMission"),
            approve.group(0).index("missing its digest binding"))

    def test_approve_requires_a_loaded_detail_not_a_nil_field_sentinel(self):
        approve = re.search(
            r"func approveMission\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(approve)
        body = approve.group(0)
        self.assertIn("case .loaded(let detail)", body)
        self.assertIn("detail.missionDigest", body)
        self.assertIn("detail.mission?.repository?.baseCommit", body)
        # Two distinct not-ready outcomes: detail never loaded vs. loaded but
        # genuinely missing its digest binding (not yet SPEC_READY).
        self.assertIn(
            "mission detail isn’t loaded yet — pull to refresh and try again",
            body)
        self.assertIn("mission is missing its digest binding", body)
        self.assertNotIn("mission.missionDigest == nil", body)
        self.assertNotIn("mission.mission?.repository?.baseCommit == nil", body)

    def test_detail_facts_render_truthfully(self):
        # ENGINE must show the engine, not just the execution-role label,
        # and an informational recovery hint must not be styled as an error.
        self.assertIn("m.engine ?? m.mission?.engine", self.mission_detail)
        self.assertIn(
            "hint.recommendedAction == nil", self.mission_detail)

    def test_verification_evidence_preserves_all_four_server_states(self):
        evidence = swift_struct(self.models, "EvidenceSummary")
        self.assertIn("var skipped: EvidenceSkipSummary?", evidence)
        self.assertLess(
            evidence.index("skipped?.verification == true"),
            evidence.index("switch passed"),
            "explicit fast-path skip truth must outrank the legacy pass sentinel",
        )
        for state in ("skipped", "passed", "failed", "unknown"):
            self.assertIn(f"case .{state}:", self.mission_detail)
        for label in ("Skipped", "Passed", "Failed", "Unknown"):
            self.assertIn(f'"{label}"', self.mission_detail)
        self.assertIn('("circle.dashed", "Skipped", DS.inkDim)', self.mission_detail)
        self.assertIn(
            '("checkmark.circle.fill", "Passed", DS.green)',
            self.mission_detail)
        self.assertIn(
            '("xmark.octagon.fill", "Failed", DS.red)', self.mission_detail)
        self.assertIn(
            '("questionmark.circle", "Unknown", DS.inkDim)',
            self.mission_detail)
        self.assertIn(
            'systemImage: presentation.systemImage', self.mission_detail)
        self.assertIn(
            '"Verification \\(presentation.label), \\(commands) commands"',
            self.mission_detail,
        )

    def test_waiting_mission_actions_follow_decision_or_recovery_truth(self):
        self.assertNotRegex(
            self.mission_detail,
            r'if state == "WAITING"\s*\{\s*ActionButton'
            r'\(title: "retry delivery"',
            "WAITING must not fabricate retry-delivery without a server hint")
        self.assertIn('ActionButton(title: "Review Decision"', self.mission_detail)
        self.assertIn(
            "store.arrival = .decision(decision.decisionId)",
            self.mission_detail)
        for action in ("retry_run", "retry_pipeline", "retry_delivery"):
            self.assertIn(
                f'case "{action}"', self.mission_detail,
                f"{action} must remain recommendation-bound")

    def test_draft_ready_remains_in_needs_you_until_settled(self):
        self.assertIn("var reviewMissions:", self.store)
        self.assertIn(
            '$0.renderedState == "DRAFT_READY"', self.store)
        history_filter = re.search(
            r"var historyMissions:.*?\n    \}",
            self.store, re.DOTALL)
        self.assertIsNotNone(history_filter)
        self.assertIn(
            '$0.renderedState != "DRAFT_READY"',
            history_filter.group(0),
            "draft-ready work must not be buried in settled History")
        self.assertIn("store.reviewMissions", self.work)
        self.assertIn("store.attentionCount", self.work)
        self.assertIn(".badge(store.attentionCount)", self.root_tabs)
        self.assertIn('Text("Review Draft")', self.mission_detail)
        self.assertIn("draftURL(m)", self.mission_detail)
        self.assertIn(
            "Draft-ready work remains in Needs You", self.history)

    def test_native_settings_exposes_the_same_focused_controls_as_web(self):
        throughput = {
            "workflow.mode",
            "verify.scope",
            "admission.max_concurrent_per_repo",
            "review.shadow_enabled",
            "github.automerge",
        }
        brain = {
            "brain.enabled",
            "brain.mode",
            "brain.transport",
            "brain.model",
            "brain.conversation_model",
            "brain.monitor_model",
            "brain.effort",
            "brain.autonomy",
        }
        for key in throughput | brain:
            self.assertIn(f'"{key}"', self.settings)
        self.assertIn("case connection, automation, brain", self.settings)
        self.assertIn(
            '.navigationTitle(isFirstRun ? "Connect to Agent OS" : "Settings")',
            self.settings)
        self.assertIn('.pickerStyle(.segmented)', self.settings)
        self.assertIn('.pickerStyle(.menu)', self.settings)
        self.assertIn('if typeSize.isAccessibilitySize', self.settings)
        self.assertIn('.accessibilityValue(section.title)', self.settings)
        self.assertIn('string(forKey: "agentos-settings")', self.settings)
        self.assertIn('.task(id: section)', self.settings)
        self.assertNotIn('.onChange(of: section) { _, next in', self.settings)
        self.assertIn('Toggle(', self.settings)
        self.assertIn('.frame(minHeight: 44)', self.settings)
        self.assertIn('typeSize.isAccessibilitySize', self.settings)
        self.assertIn(
            "Fast skips routine checks outside guarded paths. Guarded verifies and reviews. High assurance also requires protected acceptance, scoped network access, a different-provider reviewer, local contained execution, and manual merge.",
            self.settings)
        self.assertNotIn('Text("SETTINGS")', self.settings)
        self.assertNotIn('"safety.', self.settings)

    def test_repository_linking_belongs_to_connection_not_director(self):
        self.assertIn('SectionHeader(title: "repositories")', self.settings)
        self.assertIn("store.githubRepositories()", self.settings)
        self.assertIn("store.linkRepository(selectedGitHubRepo)", self.settings)
        self.assertNotIn("showRepositoryLinker", self.work)
        self.assertNotIn("githubRepositories()", self.work)

    def test_native_policy_edits_use_the_agent_api_without_full_refresh(self):
        self.assertIn('client.get("policy")', self.store)
        setter = re.search(
            r"func setPolicy\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(setter)
        self.assertIn('"policy/\\(key)"', setter.group(0))
        self.assertIn("policy[key] = entry", setter.group(0))
        self.assertNotIn("refreshAll", setter.group(0))

    def test_native_modified_policy_can_reset_to_server_default(self):
        policy_entry = swift_struct(self.models, "PolicyEntry")
        for field in ("defaultValue", "safetyFloor", "modified"):
            self.assertIn(field, policy_entry)
        self.assertIn("entry.modified == true", self.settings)
        self.assertIn("entry.safetyFloor != true", self.settings)
        self.assertIn('Button("Reset to Default")', self.settings)
        self.assertIn("applyPolicy(key, value: defaultValue)", self.settings)
        self.assertIn("Restores \\(policyLabel(key))", self.settings)

    def test_native_policy_load_failure_is_human_and_actionable(self):
        self.assertIn("policyLoadErrorMessage", self.store)
        self.assertIn("if error.isMissingRoute", self.store)
        self.assertIn(
            "Settings couldn’t be loaded. Update the Agent OS server, then try again.",
            self.store)
        self.assertIn("settings unavailable", self.settings)
        self.assertIn('Button("Try Again")', self.settings)
        self.assertNotIn('ActionButton(title: "retry")', self.settings)

    def test_native_connection_feedback_uses_human_copy_and_standard_status(self):
        settings_store = (
            IOS_ROOT / "Store" / "SettingsStore.swift").read_text()
        api_client = (IOS_ROOT / "API" / "APIClient.swift").read_text()
        for phrase in (
            "Enter an agent token.",
            "Enter a valid server URL.",
            "Agent OS couldn’t be reached. Check the server address and your network.",
            "The agent token wasn’t accepted.",
            "Connection check isn’t available.",
        ):
            self.assertIn(phrase, settings_store)
        self.assertNotIn("unreachable — is Tailscale on?", settings_store)
        self.assertIn('Label(message, systemImage: "checkmark.circle.fill")', self.settings)
        self.assertIn(
            'Label(message, systemImage: "exclamationmark.triangle.fill")',
            self.settings)
        self.assertIn('Label("Saved", systemImage: "checkmark.circle.fill")',
                      self.settings)
        self.assertIn("if !isFirstRun, connectionDraftMatchesSaved,",
                      self.settings)
        self.assertIn("address == savedAddress && tokenDraft == settings.token",
                      self.settings)
        self.assertNotIn("Task.sleep(for: .seconds(2))", self.settings)
        self.assertIn('title: "Test Connection"', self.settings)
        self.assertIn('forKey: "agentos-test-connection"', self.settings)
        self.assertNotIn("unreachable — is Tailscale on?", api_client)
        self.assertNotIn('"TLS failed"', api_client)
        self.assertNotIn('"http \\(httpStatus)"', api_client)
        self.assertIn("Agent OS took too long to respond. Try again.", api_client)
        self.assertIn("This feature isn’t available. Update the Agent OS server", api_client)
        self.assertIn("return apiError.detail", (
            IOS_ROOT / "Screens" / "ConsumerViews.swift").read_text())

    def test_native_brain_separates_assistant_from_operator(self):
        self.assertIn("BrainView()", self.work)
        self.assertNotIn('TextField("Ask Brain', self.work)
        self.assertIn("case assistant = \"Assistant\"", self.brain)
        self.assertIn("case `operator` = \"Operator\"", self.brain)
        self.assertIn("@State private var selectedRole: Role = .assistant", self.brain)
        self.assertIn('Picker("Brain role", selection: $selectedRole)', self.brain)
        self.assertIn("private func showSpeaker(in entries: [BrainEntry]", self.brain)
        self.assertIn(".listRowSeparator(.hidden)", self.brain)
        self.assertIn("private var bubbleFill: Color", self.brain)
        self.assertIn('Section("Conversation")', self.brain)
        self.assertEqual(self.brain.count("ScrollViewReader { proxy in"), 2)
        self.assertIn("proxy.scrollTo(turnID, anchor: .bottom)", self.brain)
        self.assertIn('Section("Current assignment")', self.brain)
        self.assertIn('Section("Needs you")', self.brain)
        self.assertIn('Section("Activity")', self.brain)
        self.assertIn('store.brainStatus?["roles"]?["operator"]', self.brain)
        self.assertIn('private var brainOperatorStatus: JSONValue?', self.work)
        self.assertIn('store.brainStatus?["roles"]?["operator"]', self.work)
        self.assertNotIn('store.brainStatus?["goal"]', self.work)
        self.assertNotIn('store.brainStatus?["transport"]', self.work)
        self.assertIn('DisclosureGroup("Previous Brain history', self.brain)
        self.assertIn("store.arrival = .mission(id)", self.brain)
        self.assertNotIn('store.brainStatus?["transport"]', self.brain)
        self.assertNotIn('store.brainStatus?["model"]', self.brain)
        self.assertIn('@SceneStorage("agentos.brainAssistantDraft")', self.brain)
        self.assertIn('@SceneStorage("agentos.brainOperatorDraft")', self.brain)
        self.assertNotIn('@SceneStorage("agentos.brainDraft")', self.brain)
        self.assertIn('Text("Follow up").tag("follow_up")', self.brain)
        self.assertIn('Text("Change approach").tag("steer")', self.brain)
        self.assertIn('Menu {', self.brain)
        self.assertIn('store.sendBrainMessage(\n            "/goal \\(statement)", agentRole: "operator")', self.brain)
        self.assertIn('store.sendBrainMessage(\n            "/\\(action)", agentRole: "operator")', self.brain)
        self.assertIn('let sentRole = selectedRole', self.brain)
        self.assertIn('let sentDraft = activeDraft', self.brain)
        self.assertIn(
            'let sentMode = sentRole == .assistant ? "message" : operatorMode',
            self.brain)
        self.assertIn(
            'sentRole == .operator && sentMode == "steer"',
            self.brain)
        self.assertIn('if role == .assistant { branchOrigin = nil }', self.brain)
        self.assertIn('goal?.status?.lowercased() == "active"', self.brain)
        self.assertIn(
            'selectedRole == .assistant || operatorHasActiveGoal', self.brain)
        self.assertIn('Set an active assignment first', self.brain)
        self.assertIn('agentRole: sentRole == .assistant ? "assistant" : "operator"',
                      self.brain)
        self.assertIn('sentDraft.wrappedValue = ""', self.brain)
        self.assertIn(
            'roleIsPending\n                            || (selectedRole == .operator',
            self.brain)
        self.assertIn('Button("Change approach from here"', self.brain)
        self.assertIn('Text("Starting from: \\(branchOrigin.summary ?? branchOrigin.text)")',
                      self.brain)
        self.assertIn('@Environment(\\.dynamicTypeSize) private var typeSize',
                      self.brain)
        self.assertIn('var mode: String', self.store)
        self.assertIn('var parentTurnID: String?', self.store)
        self.assertIn('var agentRole: String', self.store)
        self.assertIn('["follow_up", "steer"].contains', self.store)
        self.assertIn('"Approach change queued until the current Build finishes."', self.store)
        self.assertIn('.sheet(isPresented: $showGoalEditor)', self.brain)
        self.assertIn('axis: .vertical', self.brain)
        self.assertIn('.lineLimit(4...10)', self.brain)
        self.assertNotIn('.alert("Set standing goal"', self.brain)
        self.assertNotIn('StatusToken(state: stateStyle(enabled ? "RUNNING" : "FAILED"))', self.brain)
        self.assertNotIn('Text("Use /goal', self.brain)

    def test_native_brain_moves_large_text_composition_out_of_the_thread(self):
        self.assertIn("if enabled, typeSize.isAccessibilitySize", self.brain)
        self.assertIn("private var accessibleComposer: some View", self.brain)
        self.assertIn(
            ".sheet(isPresented: $showAccessibleComposer)", self.brain)
        self.assertIn("enabled, typeSize.isAccessibilitySize", self.brain)
        self.assertIn("ToolbarItem(placement: .primaryAction)", self.brain)
        self.assertIn('Image(systemName: "square.and.pencil")', self.brain)
        self.assertIn("enabled, !typeSize.isAccessibilitySize", self.brain)
        self.assertIn(
            '.accessibilityHint("Opens a full-screen message editor.")',
            self.brain)
        self.assertIn('.lineLimit(6...12)', self.brain)
        self.assertIn('Picker("Operator delivery", selection: $operatorMode)', self.brain)
        self.assertIn("await send()", self.brain)
        self.assertIn("if activeDraft.wrappedValue.isEmpty, !receiptIsError", self.brain)
        self.assertIn("showAccessibleComposer = false", self.brain)

    def test_native_brain_waits_for_reply_without_refreshing_every_surface(self):
        sender = re.search(
            r"func sendBrainMessage\b.*?\n    }", self.store, re.DOTALL)
        self.assertIsNotNone(sender)
        self.assertIn('"brain/message"', sender.group(0))
        self.assertIn('"brain/thread"', sender.group(0))
        self.assertIn('accepted["turn_id"]', sender.group(0))
        self.assertIn('accepted["acknowledgement_id"]', sender.group(0))
        self.assertIn("guard let ownerTurnID", sender.group(0))
        self.assertIn("fresh.assistant.entries.contains", sender.group(0))
        self.assertIn("$0.inReplyTo == ownerTurnID", sender.group(0))
        self.assertNotIn("refreshAll", sender.group(0))
        self.assertIn("Message recorded. Brain is still working.", sender.group(0))

    def test_native_proof_fixture_uses_the_role_separated_brain_contract(self):
        fixture = (REPO_ROOT / "tools" / "verify_work_browser.py").read_text(
            "utf-8")
        self.assertIn('"brain_epoch": 2', fixture)
        self.assertIn('"assistant": {', fixture)
        self.assertIn('"operator": BRAIN_OPERATOR_STATUS', fixture)
        self.assertIn('"roles": {', fixture)
        self.assertIn('"previous": {', fixture)
        self.assertIn('"agent_role": request.get("agent_role")', fixture)

    def test_native_brain_preserves_failed_drafts_and_surfaces_authorization(self):
        sender = re.search(
            r"private func send\(\) async \{.*?\n    \}",
            self.brain, re.DOTALL)
        self.assertIsNotNone(sender)
        failure_case = re.search(
            r"case \.needsOverride.*?setReceipt\(.*?error: true, for: sentRole\)",
            sender.group(0), re.DOTALL)
        self.assertIsNotNone(failure_case)
        self.assertNotIn(
            'draft = ""', failure_case.group(0),
            "failed sends must not clear the persistent draft")
        self.assertNotIn('sentDraft.wrappedValue = ""', failure_case.group(0))
        self.assertIn('entry.kind == "authorization"', self.brain)
        self.assertIn('Text("Review decision")', self.brain)
        self.assertIn("private var showsResult", self.brain)
        self.assertIn("private var showsStateLabel", self.brain)
        self.assertIn('Image(systemName: "ellipsis.circle")', self.brain)
        self.assertNotIn("Review decision in Director", self.brain)
        self.assertIn('replacingOccurrences(of: "\\\\n", with: "\\n")', self.brain)
        self.assertIn(".toolbarBackground(DS.bg, for: .navigationBar)", self.brain)
        self.assertIn("private var primaryText", self.brain)
        self.assertNotIn("entry.action?.string", self.brain)
        self.assertIn('accessibilityElement(children: .contain)', self.brain)
        self.assertIn("store.arrival = .decision(id)", self.brain)
        self.assertIn("dismiss()", self.brain)

    def test_operator_history_uses_standard_navigation_chrome(self):
        self.assertIn('.navigationTitle("History")', self.history)
        self.assertNotIn('ToolbarItem(placement: .principal)', self.history)
        self.assertIn('Text("Project · \\(store.selectedProjectLabel)")', self.history)


class ProjectPickerProofTest(unittest.TestCase):
    """The project picker proof: numbered checkouts named by slug."""

    ui_test = (REPO_ROOT / "apps" / "ios" / "AgentOSUITests"
               / "ProjectPickerUITests.swift")

    def served_rows(self):
        from tests import project_picker_fixture
        handler = project_picker_fixture.Handler.__new__(
            project_picker_fixture.Handler)
        handler.path = "/api/agent/v1/repos"
        served = []
        handler._json = lambda value, status=200: served.append(value)
        handler.do_GET()
        return served[0]

    def test_fixture_serves_numbered_checkouts_with_slugs(self):
        rows = {row["root"]: row for row in self.served_rows()}
        for index in range(8):
            row = rows[f"/data/agentos/repositories/{index}"]
            self.assertEqual(f"btmerr/agent-os-{index}", row.get("slug"))
            self.assertIsNot(False, row.get("on_this_host"))
        self.assertFalse(rows["/repos/scratch"].get("slug"))
        self.assertIsNot(False, rows["/repos/scratch"].get("on_this_host"))
        notes = rows["/Users/owner/src/notes"]
        self.assertEqual("btmerr/notes", notes.get("slug"))
        self.assertIs(False, notes.get("on_this_host"))
        self.assertEqual(10, len(rows))

    def test_print_repositories_prints_the_served_rows(self):
        completed = subprocess.run(
            [sys.executable, "-B", "-m", "tests.project_picker_fixture",
             "--print-repositories"],
            cwd=REPO_ROOT, capture_output=True, text=True, timeout=60)
        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertEqual(self.served_rows(), json.loads(completed.stdout))

    def test_ui_test_checks_slug_choices_off_host_absence_and_capture(self):
        source = self.ui_test.read_text("utf-8")
        self.assertIn("tests.project_picker_fixture", source)
        self.assertIn('app.buttons["Project focus, All projects"]', source)
        self.assertIn("projectFocus.tap()", source)
        self.assertRegex(source, r"for index in 0\.\.<8 \{")
        self.assertRegex(
            source,
            r'XCTAssertTrue\(\s*app\.buttons\["btmerr/agent-os-\\\(index\)"\]'
            r'\.waitForExistence')
        self.assertRegex(
            source, r'XCTAssertFalse\(\s*app\.buttons\["\\\(index\)"\]\.exists')
        self.assertIn('XCTAssertTrue(app.buttons["scratch"].exists)', source)
        self.assertIn(
            'XCTAssertFalse(app.buttons["btmerr/notes"].exists)', source)
        self.assertIn('try capture("project-picker-slugs")', source)
        self.assertIn('appendingPathComponent("\\(name).png")', source)


# --- tools/verify_ios_contract.py: the conditional Mac-native proof --------
#
# Two responsibilities live in tools/verify_ios_contract.py: (1) detect
# whether a mission's changed paths touch the iOS app sources, the XcodeGen
# project authority, or the Python modules that shape the agent
# mission/decision payloads, invoking xcodegen + xcodebuild only when they
# do; (2) capture the live /api/agent/v1/missions and /api/agent/v1/decisions
# payloads into the checked-in Swift-decode fixtures. The classes below prove
# the changed-surface decision logic never touches subprocess for an
# out-of-scope diff, does touch it (correctly) for an in-scope diff, and that
# the checked-in fixtures have not drifted from what the live projections
# currently emit.

PYTHON_ONLY_PATHS = [
    "agentos/graph.py", "tests/test_graph.py", "docs/OPERATIONS.md",
    "tools/hygiene_audit.py",
]
IOS_RELEVANT_PATH_SETS = (
    ["apps/ios/AgentOS/Models/Models.swift"],
    ["apps/ios/AgentOS/App/AgentOSApp.swift"],
    ["apps/ios/project.yml"],
    ["agentos/server.py"],
    ["agentos/service.py"],
)


class ChangedSurfaceDetectionTest(unittest.TestCase):
    """Pure path-classification logic — no subprocess, no git."""

    def test_python_only_paths_are_not_relevant(self):
        self.assertEqual(contract.relevant_paths(PYTHON_ONLY_PATHS), [])

    def test_ios_relevant_paths_are_each_detected(self):
        for paths in IOS_RELEVANT_PATH_SETS:
            with self.subTest(paths=paths):
                self.assertEqual(contract.relevant_paths(paths), paths)

    def test_mixed_diff_reports_only_the_relevant_subset(self):
        mixed = [*PYTHON_ONLY_PATHS, "apps/ios/project.yml"]
        self.assertEqual(
            contract.relevant_paths(mixed), ["apps/ios/project.yml"])

    def test_new_contract_test_target_files_do_not_trip_the_detector(self):
        # AgentOSContractTests/ sits beside AgentOS/, not under it, so a diff
        # touching only the new test target's own files (not app sources,
        # XcodeGen input, or a payload-shape source) must not self-trigger.
        self.assertEqual(
            contract.relevant_paths([
                "apps/ios/AgentOSContractTests/ContractDecodeTests.swift",
                "apps/ios/AgentOSContractTests/Fixtures/missions_valid.json",
            ]), [])


class EvaluateTest(unittest.TestCase):
    """evaluate() wires detection to the (injectable) native-proof runner."""

    def test_python_only_diff_never_invokes_native_tooling(self):
        runner = mock.Mock()
        result = contract.evaluate(PYTHON_ONLY_PATHS, runner=runner)
        runner.assert_not_called()
        self.assertEqual(result, 0)

    def test_ios_relevant_diff_invokes_native_tooling_exactly_once(self):
        runner = mock.Mock(return_value=0)
        result = contract.evaluate(
            [*PYTHON_ONLY_PATHS, "apps/ios/AgentOS/Models/Models.swift"],
            runner=runner)
        runner.assert_called_once_with()
        self.assertEqual(result, 0)

    def test_native_tooling_failure_propagates(self):
        runner = mock.Mock(return_value=1)
        result = contract.evaluate(["apps/ios/project.yml"], runner=runner)
        self.assertEqual(result, 1)


class RunNativeProofTest(unittest.TestCase):
    """run_native_proof() drives xcodegen + xcodebuild via subprocess."""

    def test_invokes_xcodegen_then_xcodebuild_test_against_the_contract_scheme(self):
        calls = []

        def fake_run(args, **kwargs):
            calls.append(args)
            return mock.Mock(returncode=0)

        with mock.patch.object(contract.subprocess, "run", side_effect=fake_run):
            result = contract.run_native_proof()
        self.assertEqual(result, 0)
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0], ["xcodegen", "generate"])
        self.assertIn("test", calls[1])
        self.assertIn("xcodebuild", calls[1])
        self.assertIn(contract.SCHEME, calls[1])

    def test_xcodegen_failure_skips_xcodebuild_and_propagates(self):
        def fake_run(args, **kwargs):
            if args == ["xcodegen", "generate"]:
                return mock.Mock(returncode=1)
            raise AssertionError("xcodebuild must not run when xcodegen fails")

        with mock.patch.object(contract.subprocess, "run", side_effect=fake_run):
            result = contract.run_native_proof()
        self.assertEqual(result, 1)


def _value_kind(value):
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


def _normalized_shape(value):
    """Sorted key paths and observed JSON kinds — never the exact values.

    A live capture carries a freshly generated ULID mission/decision id and
    a real wall-clock created_at on every run, so byte equality against a
    checked-in fixture can never hold. Shape (which keys exist, at which
    kind) is what actually drifting would mean here, mirroring
    tests/test_response_shape_parity.py's normalized_shape().
    """
    found: dict[str, set[str]] = {}

    def visit(item, path="$"):
        found.setdefault(path, set()).add(_value_kind(item))
        if isinstance(item, dict):
            for key, child in item.items():
                visit(child, f"{path}.{key}")
        elif isinstance(item, list):
            for child in item:
                visit(child, f"{path}[]")

    visit(value)
    return {path: sorted(kinds) for path, kinds in sorted(found.items())}


class FixtureStalenessTest(unittest.TestCase):
    """The checked-in fixtures' shape must match what the live projections
    currently emit; the shape-broken fixtures must stay a pure, deterministic
    derivation of the checked-in valid fixture."""

    @classmethod
    def setUpClass(cls):
        cls.missions, cls.decisions = contract.capture_live_payloads()

    def test_checked_in_missions_fixture_matches_the_live_projection_shape(self):
        checked_in = json.loads(
            (contract.FIXTURES / "missions_valid.json").read_text(
                encoding="utf-8"))
        self.assertEqual(
            _normalized_shape(checked_in), _normalized_shape(self.missions),
            "apps/ios/AgentOSContractTests/Fixtures/missions_valid.json is "
            "stale; regenerate with "
            "`python3 tools/verify_ios_contract.py --regenerate-fixtures`")

    def test_checked_in_decisions_fixture_matches_the_live_projection_shape(self):
        checked_in = json.loads(
            (contract.FIXTURES / "decisions_valid.json").read_text(
                encoding="utf-8"))
        self.assertEqual(
            _normalized_shape(checked_in), _normalized_shape(self.decisions),
            "apps/ios/AgentOSContractTests/Fixtures/decisions_valid.json is "
            "stale; regenerate with "
            "`python3 tools/verify_ios_contract.py --regenerate-fixtures`")

    def test_shape_broken_missions_fixture_is_the_valid_capture_minus_mission_id(self):
        valid = json.loads(
            (contract.FIXTURES / "missions_valid.json").read_text(
                encoding="utf-8"))
        checked_in_broken = json.loads(
            (contract.FIXTURES / "missions_shape_broken.json").read_text(
                encoding="utf-8"))
        self.assertEqual(
            checked_in_broken, contract.break_missions_payload(valid))
        self.assertNotIn(
            "mission_id", checked_in_broken["missions"][0],
            "the shape-broken fixture must drop the one required, "
            "non-optional field MissionDetail decodes")

    def test_shape_broken_decisions_fixture_is_the_valid_capture_minus_decision_id(self):
        valid = json.loads(
            (contract.FIXTURES / "decisions_valid.json").read_text(
                encoding="utf-8"))
        checked_in_broken = json.loads(
            (contract.FIXTURES / "decisions_shape_broken.json").read_text(
                encoding="utf-8"))
        self.assertEqual(
            checked_in_broken, contract.break_decisions_payload(valid),
            "apps/ios/AgentOSContractTests/Fixtures/decisions_shape_broken.json "
            "is stale; regenerate with "
            "`python3 tools/verify_ios_contract.py --regenerate-fixtures`")
        self.assertNotIn(
            "decision_id", checked_in_broken[0],
            "the shape-broken fixture must drop the one required, "
            "non-optional field Decision decodes")


def capture_review_payloads():
    """Exercise real browser routes without sockets, in a disposable repo/state."""
    import os
    from tests.test_review_threads import ReviewHTTPFixture

    with mock.patch.dict(os.environ, {
        "GIT_AUTHOR_DATE": "2026-11-14T00:00:00Z",
        "GIT_COMMITTER_DATE": "2026-11-14T00:00:00Z",
    }):
        # The native fixture opens its database once per class.
        ReviewHTTPFixture.setUpClass()
        fixture = ReviewHTTPFixture()
        try:
            fixture.setUp()
            comments = []
            for start, end in ((1, 2), (4, 5), (1, 1), (2, 2)):
                status, row = fixture.call("browser", body=fixture.comment_body(
                    start=start, end=end))
                fixture.assertEqual(status, 200)
                comments.append(row)
            revised = fixture.commit("def a():\n    return 1\n\ndef b():\n    return 4\n")
            fixture.view["proof"]["candidate_revision"] = revised
            for row, state in zip(comments[2:], ("addressed", "resolved")):
                status, _ = fixture.call("browser", suffix=f"/{row['thread']}/mark",
                                        body={"state": state, "head": revised})
                fixture.assertEqual(status, 200)
            status, listing = fixture.call("browser")
            fixture.assertEqual(status, 200)
            status, saved = fixture.call("browser", resource="review-drafts",
                                         body=fixture.comment_body(body="Saved on web"))
            fixture.assertEqual(status, 200)
            status, drafts = fixture.call("browser", resource="review-drafts")
            fixture.assertEqual(status, 200)
            return {"comments": comments, "listing": listing,
                    "saved_draft": saved, "drafts": drafts}
        finally:
            fixture.doCleanups()
            ReviewHTTPFixture.tearDownClass()


def stable_review_payload(value):
    """Remove only generated identities/times; retain every exact anchor value."""
    if isinstance(value, dict):
        return {key: stable_review_payload(child) for key, child in value.items()
                if key not in {"thread", "request_id", "at"}}
    if isinstance(value, list):
        return [stable_review_payload(child) for child in value]
    return value


class ReviewFixtureContractTest(unittest.TestCase):
    def test_review_fixture_matches_server_payloads_and_exact_anchors(self):
        checked = json.loads((contract.FIXTURES / "review_threads.json").read_text())
        live = capture_review_payloads()
        self.assertEqual(stable_review_payload(checked), stable_review_payload(live))
        self.assertEqual({row["state"] for row in live["listing"]["threads"]},
                         {"open", "outdated", "addressed", "resolved"})
        self.assertEqual(checked["saved_draft"], checked["drafts"]["drafts"][0])
        self.assertNotIn("anchor", checked["saved_draft"])
        for comment, thread in zip(checked["comments"], checked["listing"]["threads"]):
            for key in ("head", "path", "start", "end", "anchor"):
                self.assertEqual(comment[key], thread[key])


if __name__ == "__main__":
    unittest.main()
