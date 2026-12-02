from pathlib import Path
import json
import re
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.parse import urlsplit

from agentos import server
from agentos.repositories import RepositoryRegistry

ROOT = Path(__file__).resolve().parents[1]
HTML = (ROOT / "agentos/web/work.html").read_text()
CSS = (ROOT / "agentos/web/work.css").read_text()
JS = (ROOT / "agentos/web/work.js").read_text()
API = (ROOT / "agentos/web/work-api.js").read_text()
STATE = (ROOT / "agentos/web/work-state.js").read_text()
BUILDS = (ROOT / "agentos/web/work-builds.js").read_text()
LIBRARY = (ROOT / "agentos/web/work-library.js").read_text()
WORK_MODULES = {
    path.name: path.read_text()
    for path in sorted((ROOT / "agentos/web").glob("work*.js"))
}
PROOF = (ROOT / "tools/verify_work_browser.py").read_text()
LINEAGE_PROOF = (ROOT / "tools/verify_builds_lineage_browser.py").read_text()
SERVER = (ROOT / "agentos/server.py").read_text()
MANIFEST = json.loads(
    (ROOT / "agentos/web/manifest.webmanifest").read_text())


class WorkCalibrationContractTest(unittest.TestCase):
    def test_work_uses_its_consumer_route_and_installed_app_opens_there(self):
        for routes, page in (
            (("/", "/work", "/work/", "/work-preview"), "work.html"),
            (("/operator", "/operator/", "/index.html", "/brain"), "index.html"),
        ):
            for route in routes:
                with self.subTest(route=route):
                    request = Mock(command="GET")
                    self.assertTrue(server._dispatch_get_route(
                        request, None, urlsplit(route), server._AUTH_BROWSER))
                    request._send_file.assert_called_once_with(
                        page, "text/html; charset=utf-8")
        self.assertIn('type="module" src="/work.js"', HTML)
        self.assertEqual(HTML.count('href="/work"'), 3)
        self.assertIn('rel="manifest" href="/manifest.webmanifest"', HTML)
        self.assertIn("a.brand, a[data-product-nav='work']", JS)
        self.assertIn("`${location.pathname}${location.search}`", JS)
        self.assertEqual(MANIFEST["id"], "/work")
        self.assertEqual(MANIFEST["start_url"], "/work")
        self.assertEqual(MANIFEST["scope"], "/")
        self.assertEqual(MANIFEST["background_color"], "#faf9f7")
        self.assertEqual(MANIFEST["theme_color"], "#faf9f7")
        self.assertNotIn("calibration-label", HTML + CSS)
        self.assertNotIn("data-mode-label", HTML + JS)
        self.assertNotIn("fixture data", HTML + JS)
        self.assertNotIn('href="/work-preview"', (ROOT / "agentos/web/index.html").read_text())

    def test_work_api_contract(self):
        self.assertIn('request("/api/v1/work")', API)
        self.assertIn("encodeURIComponent(id)", API)
        self.assertIn('method: "POST"', API)
        self.assertIn('"X-Agentos-Csrf": csrf', API)
        self.assertIn("csrf: csrfToken()", JS)
        self.assertIn("JSON.stringify(body)", API)
        self.assertIn("repository_root", API)
        self.assertIn('request("/api/v1/repos")', API)
        for route in (
            "/revisions", "/suggestions/", "/accept", "/undo", "/handle",
        ):
            self.assertIn(route, API)
        for behavior in (
            "reviseWork", "acceptSuggestion", "undoWork", "handleWork",
        ):
            self.assertIn(behavior, API)
        self.assertIn("base_revision_digest", API)
        self.assertIn("revision_digest: revisionDigest", API)
        for old_endpoint in ("/api/v1/backlog",):
            self.assertNotIn(old_endpoint, JS + API)

    def test_repository_choices_collapse_duplicate_checkouts_by_slug(self):
        with tempfile.TemporaryDirectory() as temporary:
            registry = RepositoryRegistry(Path(temporary))
            discovered = [
                {"root": "/checkout/current", "slug": "Owner/Project"},
                {"root": "/checkout/stale", "slug": "owner/project"},
            ]
            with patch.object(
                registry, "_observed_github_slug",
                side_effect=["owner/project", "owner/project"],
            ):
                choices = registry.list(discovered=discovered)

        self.assertEqual(len(choices), 1)
        self.assertEqual(choices[0]["slug"], "owner/project")
        self.assertEqual(choices[0]["root"], "/checkout/current")
        self.assertEqual(choices[0]["path"], "/checkout/current")
        self.assertTrue(choices[0]["canonical"])
        self.assertEqual(choices[0]["aliases"], ["/checkout/stale"])

    def test_work_home_uses_shared_repository_choices_and_labels(self):
        self.assertIn("import {repositoryChoices} from './work-repositories.js';", JS)
        self.assertIn("homeRepositories = repositoryChoices(", JS)
        self.assertNotIn("canonicalHomeRepositories", JS)
        self.assertIn("const label = repository.label;", JS)
        label_function = JS[JS.index("function repositoryLabel("):
                            JS.index("function homeMarkup(")]
        self.assertIn("repository.roots.includes(root)", label_function)
        self.assertIn("linked?.label", label_function)
        self.assertIn("repositoryChoices([{root}])[0]?.label", label_function)
        self.assertIn(
            'const selected = root === selectedRepositoryRoot', JS)

    def test_work_home_progressively_reveals_bounded_older_pages(self):
        self.assertIn("const CONTINUE_VISIBLE = 3", JS)
        self.assertIn("items.slice(0, homeVisibleCount)", JS)
        self.assertIn(
            "homeVisibleCount + CONTINUE_VISIBLE, homeItems.length", JS)
        self.assertIn("items.length > homeVisibleCount", JS)
        self.assertIn("listWork({ limit: 3 })", JS)
        self.assertIn("listWork({ limit: 3, cursor })", JS)
        self.assertIn('id="older-work"', JS)
        self.assertIn("Load older Work", JS)
        self.assertIn("homeItems = [...homeItems", JS)
        self.assertIn('role="status">Loading older Work', JS)
        self.assertIn('role="alert">Older Work could not be loaded', JS)
        self.assertIn("sessionStorage.getItem(homeDraftKey)", JS)
        self.assertIn("olderWorkState = \"error\"", JS)
        self.assertIn("encodeURIComponent", API)
        self.assertIn("expectedRouteVersion !== routeVersion", JS)
        self.assertIn('restoreFocus ? "older-work"', JS)
        self.assertIn("selectedRepositoryRoot", JS)
        self.assertIn("const scroll = window.scrollY", JS)
        self.assertIn("restoreExpandedHome && homeItems.length", JS)
        self.assertIn(
            'if (olderWorkState === "loading") olderWorkState = "ready"', JS)

    def test_work_home_is_list_first_with_an_explicit_accessible_add_control(self):
        self.assertIn('class="home-title-row"', JS)
        self.assertIn('id="new-work"', JS)
        self.assertIn('aria-controls="home-composer"', JS)
        self.assertIn('aria-expanded="${composerExpanded}"', JS)
        self.assertIn('id="home-composer"${composerHidden}', JS)
        self.assertIn("let homeComposerOpen = false", JS)
        self.assertIn("const setComposerOpen = (open", JS)
        self.assertIn("composer.hidden = !open", JS)
        self.assertIn('newWork.classList.toggle("composer-open", open)', JS)
        self.assertIn('draft.focus()', JS)
        self.assertIn('newWork.focus()', JS)
        self.assertIn(".home-composer[hidden] { display: none; }", CSS)

    def test_work_home_rows_show_canonical_status_without_badge_slop(self):
        status_markup = JS[
            JS.index("const HOME_WORK_STATUS_CLASSES"):
            JS.index("function homeMarkup")
        ]
        expected_classes = {
            "planning": "work-row-status-progress",
            "building": "work-row-status-progress",
            "needs_you": "work-row-status-attention",
            "ready_to_review": "work-row-status-ready",
            "finished": "work-row-status-finished",
            "couldnt_finish": "work-row-status-failed",
            "stopped": "work-row-status-stopped",
        }
        for status, class_name in expected_classes.items():
            self.assertIn(f'{status}: "{class_name}"', status_markup)
        self.assertNotIn("note:", status_markup)
        self.assertIn("String(item.status_label || \"\")", status_markup)
        self.assertIn("if (!className || !label) return \"\";", status_markup)
        self.assertIn("${escapeHTML(label)}</span>", status_markup)
        self.assertIn('class="work-row-meta"', JS)
        for selector in (
            ".work-row-meta", ".work-row-status", ".work-row-status-dot",
            ".work-row-status-progress", ".work-row-status-attention",
            ".work-row-status-ready", ".work-row-status-finished",
            ".work-row-status-failed", ".work-row-status-stopped",
        ):
            self.assertIn(selector, CSS)
        self.assertRegex(
            CSS,
            r"\.work-view-switch button\s*\{[^}]*min-height:\s*44px",
        )
        compact = CSS[CSS.index("@media (max-width: 720px)"):]
        self.assertRegex(
            compact,
            r"\.work-row-meta\s*\{[^}]*grid-column:\s*1;"
            r"[^}]*justify-content:\s*flex-start;"
            r"[^}]*flex-wrap:\s*wrap;",
        )
        self.assertIn(
            ".work-row { min-height: 76px; padding-inline: 12px; }",
            compact,
        )
        for proof in (
            "work-statuses", "WORK_STATUS_SUMMARIES",
            "row renders redundant status",
            "compact metadata is not below copy",
            "home-statuses-",
        ):
            self.assertIn(proof, PROOF)

    def test_attention_uses_versioned_semantics_and_legal_verbs(self):
        source = (ROOT / "agentos/work_product.py").read_text()
        self.assertIn("build_notification_payload(", source)
        self.assertIn('"contract_version": CONTRACT_VERSION', (
            ROOT / "agentos/attention.py").read_text())
        for field in (
            "attention.action", "attention.reason", "attention.consequence",
            "attention.recommendation", "attention.affected_goal",
        ):
            self.assertIn(field, JS)
        for verb in ("Review", "Revise", "Defer", "Resume", "View result"):
            self.assertIn(f'"{verb}"', JS)
        self.assertIn("LEGAL_ATTENTION_VERBS.includes(verb)", JS)
        self.assertNotIn("data-decision-choice", JS[
            JS.index("function attentionMarkup"):
            JS.index("function homeMarkup")
        ])

    def test_closed_attention_episodes_are_not_projected(self):
        source = (ROOT / "agentos/work_product.py").read_text()
        projection = source[
            source.index("def _attention_payload"):
            source.index("def _idea_detail")
        ]
        resolver = source[
            source.index("def _resolved_open_decisions"):
            source.index("def _suggestions")
        ]
        self.assertIn("self.service.open_decisions()", resolver)
        self.assertIn('edge_type="supersedes"', resolver)
        self.assertIn("if decision is None:", projection)
        self.assertIn('episode_id=str(payload["decision_id"])', projection)
        self.assertNotIn('"answers", direction="in"', projection)
        self.assertNotIn('"supersedes", direction="in"', projection)
        # Closed episodes are absent from the shared live-Decision resolver.
        # Without that authority, SPEC_READY projects as Building and cannot
        # retain a stale attention card.
        self.assertIn("product_core.resolve_open_decisions(", resolver)
        self.assertIn("new Set(", JS)

    def test_attention_is_compact_keyboard_operable_and_amber_only(self):
        self.assertIn(".work-attention", CSS)
        self.assertIn("border-left: 3px solid var(--amber)", CSS)
        self.assertIn("overflow-wrap: anywhere", CSS)
        self.assertIn("flex-wrap: wrap", CSS)
        self.assertIn('button type="button" data-attention-build-id=', JS)
        self.assertIn("button:focus-visible", CSS)

    def test_unknown_status_cannot_resolve_through_the_prototype_chain(self):
        # Inherited Object.prototype names (e.g. "toString") are truthy on a
        # plain property lookup; the markup helper must use an own-property
        # check, and the browser proof must exercise a hostile fixture.
        status_markup = JS[
            JS.index("const HOME_WORK_STATUS_CLASSES"):
            JS.index("function homeMarkup")
        ]
        self.assertIn(
            "Object.prototype.hasOwnProperty.call(", status_markup)
        self.assertLess(
            status_markup.index("hasOwnProperty"),
            status_markup.index("if (!className || !label)"))
        self.assertIn('"toString", "Inherited"', PROOF)
        self.assertIn("CHIP_STATUSES", PROOF)
        self.assertIn('not in CHIP_STATUSES', PROOF)

    def test_status_rows_carry_explicit_compact_320_coverage(self):
        # The scout finding: 390px passing does not prove 320px. The proof
        # must open a dedicated 320x844 context, run the same status
        # observation, and gate the overall result on it.
        self.assertIn('{"width": 320, "height": 844}', PROOF)
        self.assertIn("work_statuses_compact", PROOF)
        self.assertIn("home-statuses-compact-320x844.png", PROOF)
        self.assertIn(
            '"work_statuses_compact": work_statuses_compact', PROOF)
        self.assertIn('and work_statuses_compact["passed"]', PROOF)

    def test_note_and_library_ignore_stale_route_responses(self):
        library_loader = JS[
            JS.index("async function loadLibrary"):
            JS.index("async function loadNote")
        ]
        note_loader = JS[
            JS.index("async function loadNote"):
            JS.index("function renderNotFound")
        ]
        self.assertIn(
            "loadLibrary(expectedRouteVersion = routeVersion)",
            library_loader,
        )
        self.assertIn(
            "loadNote(id, expectedRouteVersion = routeVersion)",
            note_loader,
        )
        self.assertEqual(
            library_loader.count(
                "if (expectedRouteVersion !== routeVersion) return;"),
            4,
        )
        self.assertEqual(
            note_loader.count(
                "if (expectedRouteVersion !== routeVersion) return;"),
            2,
        )
        self.assertLess(
            library_loader.index(
                "if (expectedRouteVersion !== routeVersion) return;"),
            library_loader.index("normalizeKnowledgePage(currentPayload)"),
        )
        self.assertLess(
            note_loader.index(
                "if (expectedRouteVersion !== routeVersion) return;"),
            note_loader.index("details.set(id, item)"),
        )
        self.assertIn(
            '"click", () => loadLibrary(routeVersion)',
            library_loader,
        )
        self.assertIn(
            "loadNote(decodeURIComponent(workMatch[1]), expectedRouteVersion)",
            JS,
        )
        self.assertIn("loadLibrary(expectedRouteVersion)", JS)

    def test_api_state_and_controller_are_separate(self):
        self.assertIn('from "./work-api.js"', JS)
        self.assertIn('from "./work-state.js"', JS)
        for behavior in ("normalizeList", "normalizeDetail", "normalizeSummary", "noteDraftKey"):
            self.assertIn(behavior, STATE)
        self.assertNotIn("document.", API + STATE)
        self.assertNotIn("fetch(", JS)

    def test_live_create_saved_revision_and_truthful_states(self):
        self.assertIn("repository_root: repositoryRoot", JS)
        self.assertIn("Promise.allSettled", JS)
        self.assertIn('repositoryState = "error"', JS)
        self.assertIn("Repositories could not be loaded.", JS)
        self.assertIn("No repository is linked.", JS)
        self.assertIn("sessionStorage.removeItem(homeDraftKey)", JS)
        for behavior in (
            "loadHome", "loadNote", "saveDraft", "renderNotFound",
            "Work could not be created", "No Work yet",
        ):
            self.assertIn(behavior, JS)
        self.assertIn("currentWork.revision.digest", JS)
        self.assertIn("sessionStorage.removeItem(draftKey)", JS)
        self.assertIn("Saved with this Work.", JS)
        self.assertIn("Unsaved · this tab", JS)

    def test_note_and_canvas_share_identity_and_revision_binding(self):
        for contract in (
            'data-work-view="note"', 'data-work-view="canvas"',
            "function canvasMarkup(item)", "function renderCanvas(item",
            'if (canvasState(item).view === "canvas") renderCanvas(item)',
            "sessionStorage.setItem(noteDraftKey(item.id), draftField.value)",
            "restored.setSelectionRange(selection.start, selection.end)",
            "const scroll = window.scrollY",
            "content: { canvas:",
            "base_revision_digest: lane.confirmed.revision.digest",
            "Changed elsewhere — reload to arrange",
        ):
            self.assertIn(contract, JS)
        for selector in (
            ".work-view-switch", ".work-canvas", ".canvas-item",
            ".canvas-item:focus-visible",
        ):
            self.assertIn(selector, CSS)
        compact = CSS[CSS.index("@media (max-width: 720px)"):]
        self.assertIn(".work-canvas {", compact)
        self.assertNotIn("amber", JS[JS.index("function canvasMarkup"):])

    def test_canvas_survives_normalization_and_planning_appends(self):
        """Two defects found by deployed-surface proof (2026-07-31): the
        client normalizer dropped content.canvas, so every arrangement
        round-tripped as an empty note view and the switch announced "saved"
        while persisting view: "note"; and a Work that had been planned 409'd
        on every switch because planning appends successor revisions."""
        state = (ROOT / "agentos/web/work-state.js").read_text()
        normalizer = state[
            state.index("export function normalizeDetail"):
            state.index("export function normalizeList")
        ]
        self.assertIn("canvas", normalizer)
        self.assertIn('record.content?.canvas?.view === "canvas"', normalizer)
        lane = JS[JS.index("const workRevisionLanes"):]
        lane = lane[:lane.index("async function saveCanvas")]
        self.assertIn("error.status !== 409", lane)
        self.assertIn("await getWork(lane.workId)", lane)
        self.assertIn('error.payload?.error === "work.read_only"', lane)
        producers = JS[JS.index("async function saveCanvas"):]
        producers = producers[:producers.index("function bindCanvas")]
        self.assertNotIn("reviseWork(", producers)
        self.assertNotIn("getWork(", producers)
        # reviseWork ignored its content argument, so canvas saves never
        # reached the server AND blanked the creator's draft question.
        api = (ROOT / "agentos/web/work-api.js").read_text()
        revise = api[api.index("export function reviseWork"):]
        revise = revise[:revise.index("export function acceptSuggestion")]
        self.assertIn("content = null", revise)
        self.assertIn(
            "content: content || { draft_question: String(draft) }", revise)
        # A read-only Work cannot store an arrangement; saying "changed
        # elsewhere" was untrue, and the view must still be viewable.
        switch = JS[JS.index("function bindViewSwitch"):]
        switch = switch[:switch.index("const workRevisionLanes")]
        self.assertLess(
            switch.index("workIsReadOnly(item)"),
            switch.index("saveCanvas({ view, items: [] }, false)"),
        )
        read_only = JS[JS.index("function workIsReadOnly"):
                       JS.index("function bindViewSwitch")]
        self.assertIn("item?.related_builds?.length", read_only)
        self.assertIn('item?.status === "planning"', read_only)
        self.assertIn("This Work is read-only, so the view is not saved",
                      read_only)
        self.assertIn('error.payload?.error === "work.read_only"', switch)

    def test_canvas_document_contract_is_bounded_and_append_only(self):
        source = (ROOT / "agentos/work_product.py").read_text()
        for contract in (
            '"canvas": {"view": "note", "items": []}',
            "document[\"canvas\"] = self._normalized_canvas(",
            '"canvas": dict(document.get("canvas")',
            "canvas items must be a bounded list",
            "canvas item ids must be unique",
        ):
            self.assertIn(contract, source)

    def test_note_contains_unbroken_identifiers_on_compact_screens(self):
        for selector in (".note-title", ".note-subtitle", ".note-section h2"):
            rules = re.findall(re.escape(selector) + r"\s*\{([^}]*)\}", CSS)
            self.assertTrue(
                any("overflow-wrap: anywhere" in rule for rule in rules),
                selector,
            )
        self.assertRegex(
            CSS,
            r"\.note-section p,\s*\.note-section li\s*\{"
            r"[^}]*overflow-wrap: anywhere",
        )

    def test_note_does_not_repeat_an_exact_title_as_its_overview(self):
        note = JS[JS.index("function workTextKey"):JS.index("function bindNote")]
        self.assertIn("function isRedundantWorkMetadata(item, section)", note)
        self.assertIn("function noteSections(item)", note)
        self.assertIn('heading === "what we\'re working on"', note)
        self.assertIn(
            "workTextKey(section.body) === workTextKey(item.title)", note)
        self.assertIn('const redundantLocation = heading === "where"', note)
        self.assertIn("[item.repository, item.repositoryRoot]", note)
        self.assertIn("suggestionMarkup(suggestions)", note)
        self.assertIn(
            ".filter(({ section }) => !isRedundantWorkMetadata(item, section))",
            JS)
        harness = (ROOT / "tools/verify_work_browser.py").read_text()
        self.assertIn("note_screenshot: Path, canvas_screenshot: Path", harness)
        self.assertIn(
            "page.screenshot(path=str(note_screenshot), full_page=False)",
            harness)
        self.assertIn(
            '"heading", name="Research/backfill quality mode", exact=True,',
            harness)
        self.assertIn('note = interaction.pop("note_layout")', harness)
        self.assertIn('canvas = interaction.pop("canvas_layout")', harness)

    def test_compact_canvas_is_a_readable_touch_layout(self):
        compact = CSS[CSS.index("@media (max-width: 720px)"):]
        self.assertRegex(
            compact,
            r"\.work-canvas\s*\{[^}]*display:\s*grid;[^}]*overflow:\s*visible",
        )
        self.assertRegex(
            compact,
            r"\.canvas-item\s*\{[^}]*position:\s*static;[^}]*width:\s*100%",
        )
        self.assertIn(".canvas-help-wide { display: none; }", compact)
        self.assertIn(".canvas-help-compact { display: block; }", compact)
        canvas = JS[JS.index("function canvasMarkup"):JS.index("function bindViewSwitch")]
        self.assertIn("Cards are shown in reading order", canvas)
        self.assertNotIn("Use arrow keys to move", canvas)
        binding = JS[JS.index("function bindCanvas"):]
        self.assertIn(
            'window.matchMedia("(max-width: 720px)").matches', binding)

    def test_compact_build_detail_keeps_outcome_and_back_target_visible(self):
        self.assertRegex(
            CSS,
            r"\.build-detail \.note-breadcrumbs \[aria-current=\"page\"\]"
            r"\s*\{[^}]*display:\s*none",
        )
        self.assertRegex(
            CSS,
            r"\.build-detail \.note-breadcrumbs button\s*\{"
            r"[^}]*min-width:\s*44px",
        )
        self.assertRegex(
            CSS,
            r"\.build-detail \.note-title\s*\{"
            r"[^}]*font-size:\s*clamp\(32px,\s*9vw,\s*36px\)",
        )

    def test_builds_routes_navigation_and_api_contract(self):
        self.assertIn('data-product-nav="builds" href="#/builds"', HTML)
        for route in ("/api/v1/builds", "/handle", "/api/v1/decisions/"):
            self.assertIn(route, API)
        for behavior in ("listBuilds", "getBuild", "handleWork", "answerDecision"):
            self.assertIn(behavior, API)
        self.assertIn('location.hash === "#/builds"', JS)
        self.assertIn("loadBuildDetail", JS)
        self.assertIn("csrfToken()", JS)
        for behavior in (
            "getPlanningJob", "getConversation", "replyToPlanning", "startBuild",
            "listPlanningJobs", "loadPlanningJob", "builds/planning",
            "expectedVersion !== routeVersion",
        ):
            self.assertIn(behavior, JS + API)

    def test_blockers_route_nav_and_ranking(self):
        # Both primary nav surfaces expose exactly Work, Builds, and
        # Library — matching native iOS — with no global Blockers tab.
        wide_nav = re.search(
            r'<nav class="wide-nav"[^>]*>(.*?)</nav>', HTML, re.S).group(1)
        compact_nav = re.search(
            r'<nav class="compact-nav"[^>]*>(.*?)</nav>', HTML, re.S).group(1)
        self.assertEqual(
            re.findall(r'data-product-nav="([^"]+)"', wide_nav),
            ["work", "builds", "library"],
        )
        self.assertEqual(
            re.findall(r'data-product-nav="([^"]+)"', compact_nav),
            ["work", "builds", "library"],
        )
        self.assertNotIn("blockers", HTML)
        self.assertNotIn('data-product-nav="blockers"', HTML)
        # The route itself is retained as a subordinate Builds projection.
        self.assertIn('location.hash === "#/blockers"', JS)
        self.assertIn("loadBlockers", JS)
        self.assertIn(
            'async function loadBlockers(expectedRouteVersion = routeVersion) {\n'
            '  setActiveNav("builds");',
            JS,
        )
        # Ranked needs_you subset feeds the shared build-list pipeline.
        self.assertIn("export function rankBlockerBuilds", BUILDS)
        self.assertIn("rankBlockerBuilds", JS)
        self.assertIn("item.needs_you === true", BUILDS)
        self.assertIn(
            "renderBuildList(blockers, \"ready\", listOptions)", JS,
        )
        self.assertIn("bindBuildList", JS)

    def test_planning_approval_and_start_recovery_contract(self):
        for copy in (
            "Planning needs your answer", "Your answer could not be sent",
            "Review the Build specification", "Approval digest",
            "Observed base commit", "Planned base commit",
            "Checks that must pass", "Network access",
            "Maximum diff lines", "Approved — ready to start",
            "Exact specification unavailable", "Approval unavailable",
            "without approving it again", "Start Build",
        ):
            # The approval/proof copy legitimately lives in work.js or the
            # work-builds.js module it delegates to; assert the product
            # surface as a whole, not one file's current split.
            self.assertIn(copy, JS + BUILDS)
        self.assertIn("JSON.stringify(command)", JS + BUILDS)
        self.assertIn('choice === "approve"', JS)
        self.assertIn("await startBuild(id, csrfToken())", JS)
        for contract in (
            "PLANNING_POLL_BASE_MS",
            "PLANNING_POLL_MAX_MS",
            "PLANNING_POLL_HIDDEN_MS",
            "PLANNING_ELAPSED_CEILING_SECONDS = 3900",
            "planningPollDelay(elapsedSeconds)",
            "elapsedSeconds > PLANNING_ELAPSED_CEILING_SECONDS",
            "expectedVersion === routeVersion",
            "{ showLoading: false }",
        ):
            self.assertIn(contract, JS)
        self.assertNotIn("pollCount", JS)
        self.assertIn("retryPlanningJob", JS + API)
        self.assertIn("retryBuild", JS + API)
        self.assertIn("planning/conversation", JS)

    def test_build_rows_render_server_owned_activity_truth(self):
        self.assertIn(
            'activityLabel: String(record.activity_label || record.state || "Building")',
            BUILDS,
        )
        build_rows = JS.split("function buildListMarkup", 1)[1].split(
            "const BUILD_RECOVERY_ACTIONS", 1)[0]
        build_detail = JS.split("function buildDetailMarkup", 1)[1].split(
            "function stageIcon", 1)[0]
        for renderer in (build_rows, build_detail):
            self.assertIn("${escapeHTML(build.activityLabel)}</span>", renderer)
            self.assertNotIn("${escapeHTML(build.state)}</span>", renderer)
        self.assertIn(".state-ready-to-start", CSS)
        self.assertIn(".state-waiting-to-start", CSS)
        self.assertIn(".state-text-ready-to-start", CSS)
        self.assertIn(".state-text-waiting-to-start", CSS)
        self.assertIn('"activity_label": (', PROOF)
        self.assertIn(
            'page.locator(".build-state", has_text="Waiting to start")',
            PROOF,
        )
        self.assertIn(r'queued:|engine .* capacity', PROOF)
        self.assertIn('state === "RUNNING"', JS)
        self.assertIn("retry_available === true", JS)
        self.assertIn("planning-action", CSS)
        self.assertIn("stage_progress: record.stage_progress || null", BUILDS)
        self.assertIn("function stageProgressMarkup", JS)
        self.assertIn("Usually ${escapeHTML(buildStageDuration", JS)
        self.assertIn("long tail", JS)
        self.assertIn("past Builds", JS)
        self.assertIn(".build-stage-progress", CSS)
        self.assertNotIn("sessionStorage.setItem(`build-start-recovery:", JS)
        self.assertNotIn("[object Object]", JS)

    def test_build_rows_fold_lineage_in_an_adjacent_disclosure(self):
        # The server folds earlier attempts; the list shows a count badge on
        # the successor and a collapsed native disclosure next to its button.
        self.assertIn("lineage: normalizeBuildLineage(record.lineage)", BUILDS)
        self.assertIn('"1 earlier attempt"', BUILDS)
        self.assertIn("`${count} earlier attempts`", BUILDS)
        self.assertIn('<details class="build-lineage"', BUILDS)
        self.assertIn("<summary>Show ${escapeBuildHTML(lineageBadgeCopy(lineage))}</summary>", BUILDS)
        self.assertIn('build-lineage-row" type="button" data-build-id=', BUILDS)
        build_rows = JS.split("function buildListMarkup", 1)[1].split(
            "const BUILD_RECOVERY_ACTIONS", 1)[0]
        self.assertIn(
            '<span class="build-lineage-badge">${escapeHTML(lineageBadgeCopy(build.lineage))}</span>',
            build_rows)
        self.assertIn(
            "</button>${buildLineageMarkup(build, buildStateClass)}</li>",
            build_rows)
        bind = JS.split("function bindBuildList", 1)[1].split(
            "function renderBuildList", 1)[0]
        self.assertIn('main.querySelectorAll("[data-build-id]")', bind)
        self.assertIn("setRoute(`#/builds/${encodeURIComponent(button.dataset.buildId)}`)", bind)
        for selector in (".build-lineage-badge", ".build-lineage > summary",
                         ".build-lineage-list", ".build-lineage-row"):
            self.assertIn(selector, CSS)
        for word in ("Mission", "mission", "CANCELLED", "FAILED", "husk"):
            self.assertNotIn(word, BUILDS.split("export function normalizeBuildLineage", 1)[1]
                             .split("function escapeBuildHTML", 1)[0])
        # The standalone lineage proof runner serves the production assets
        # through the existing Work proof handler, drives one landed
        # successor with two folded attempts, and is an operator handoff:
        # never a verification command, no browser during verification.
        self.assertIn("class Handler(WorkHandler):", LINEAGE_PROOF)
        self.assertIn("from verify_work_browser import CONTENT_TYPES, Handler as WorkHandler", LINEAGE_PROOF)
        self.assertIn('lineage={"count": 2, "builds": ATTEMPTS}', LINEAGE_PROOF)
        self.assertIn('"badge copy": inv["badge_copy"] == "2 earlier attempts"', LINEAGE_PROOF)
        self.assertIn('"disclosure not nested in button"', LINEAGE_PROOF)
        self.assertIn('"omissions": ["screen reader", "touch", "reduced motion"]', LINEAGE_PROOF)
        self.assertIn("never a\nverification command", LINEAGE_PROOF)
        self.assertNotIn("verify_builds_lineage_browser", PROOF)

    def test_build_explanation_is_lazy_read_only_and_keeps_unknowns(self):
        module = WORK_MODULES["work-build-explanation.js"]
        self.assertIn("${buildExplanationSection()}", JS)
        self.assertIn("mountBuildExplanation(main, () => getBuildExplanation(id), BUILD_RECOVERY_ACTIONS)", JS)
        self.assertIn("/api/v1/builds/${encodeURIComponent(missionId)}/explanation", API)
        self.assertIn('details.addEventListener("toggle"', module)
        self.assertIn('const NOT_RECORDED = "not recorded";', module)
        for forbidden in ("method:", "csrf", "product_state", "Mission"):
            self.assertNotIn(forbidden, module)
        self.assertIn('"server order kept"', (ROOT / "tools/verify_build_explanation_browser.py").read_text())

    def test_build_recovery_actions_are_allowlisted_and_human_labeled(self):
        for action, route, label in (
            ("retry_run", "retry-run", "Retry Build"),
            ("retry_pipeline", "retry-pipeline", "Resume verification"),
            ("retry_delivery", "retry-delivery", "Retry delivery"),
        ):
            with self.subTest(action=action):
                self.assertIn(f'{action}: "{route}"', API)
                self.assertIn(f"{action}: {{", JS)
                self.assertIn(f'label: "{label}"', JS)
        self.assertIn("Object.hasOwn(BUILD_RETRY_ROUTES, action)", API)
        self.assertNotIn(
            "${encodeURIComponent(missionId)}/${action}", API,
        )
        self.assertGreaterEqual(
            JS.count("Object.hasOwn(BUILD_RECOVERY_ACTIONS"), 2,
        )
        self.assertIn('id="build-recovery-action"', JS)
        self.assertIn("if (!copy) return;", JS)
        self.assertIn(
            "await retryBuild(id, action, csrfToken())", JS,
        )
        self.assertIn('id="retry-start">Start Build</button>', JS)
        self.assertIn("await startBuild(id, csrfToken())", JS)

    def test_revision_collects_direction_before_answering_or_running(self):
        for copy in (
            "What should change?", "Send revision",
            "Describe what should change before sending.",
            "Nothing was changed.",
        ):
            self.assertIn(copy, JS)
        revise_branch = JS.index('if (choice === "revise")')
        answer_call = JS.index(
            "await answerDecision(build.current_action.decision_id, choice",
            revise_branch,
        )
        self.assertLess(revise_branch, answer_call)
        self.assertIn(
            "build.planning_conversation_id, message, csrfToken()", JS,
        )

    def test_browser_proof_covers_planning_and_start_edges(self):
        for behavior in (
            "conversation_resume",
            "ambiguous_reply_reconciled",
            "answered_stale_safe",
            "stale_route_safe",
            "long_planning_completed",
            "over_ceiling_paused",
            "over_ceiling_check_again",
            "revision_direction_before_decision",
            "reply_failure_preserved",
            "queued_start_truth",
            "recovery_response_truth",
            "non_retryable_error",
            "send_height",
            "retry_height",
        ):
            self.assertIn(behavior, PROOF)

    def test_build_product_language_and_reading_order(self):
        for state in ("Building", "Needs you"):
            self.assertIn(state, BUILDS + JS)
        self.assertIn("build.needs_you", JS)
        for heading in ("The change", "Proof", "Recovery"):
            self.assertIn(heading, JS)
        self.assertIn('href="/operator">Open Operator diagnostics</a>', JS)
        self.assertNotIn("Current activity", JS)
        self.assertIn('name="Proof", exact=True).count() != 1', PROOF)
        self.assertIn(
            '"heading", name="Current activity", exact=True).count() != 0',
            PROOF,
        )
        self.assertNotIn("operator-details", JS + CSS)
        self.assertNotIn(">Accept<", JS)
        self.assertNotIn(">Mission<", JS)

    def test_build_intent_trace_keeps_missing_evidence_visible(self):
        self.assertIn("renderIntentTrace", JS)
        self.assertIn("export function renderIntentTrace", BUILDS)
        for copy in (
            "Intent trace", "Recorded interpretation",
            "No acceptance criteria recorded",
            "Mission-level evidence only",
            "No current criterion evidence is linked.",
            "Missing links remain missing; activity is not treated as proof.",
            "Affected files", "Trace gaps",
        ):
            self.assertIn(copy, BUILDS)
        self.assertIn(
            'acceptance ${criteria.length === 1 ? "criterion" : "criteria"}',
            BUILDS,
        )
        self.assertNotIn(" accepted criterion", BUILDS)
        self.assertIn("_intent_trace_observation", PROOF)
        self.assertIn("build-intent-trace-", PROOF)
        self.assertIn(".intent-criterion", CSS)

    def test_creator_build_surfaces_omit_vanity_operations_detail(self):
        build_rows = JS[
            JS.index("function buildListMarkup"):
            JS.index("const BUILD_RECOVERY_ACTIONS")
        ]
        build_detail = JS[
            JS.index("function buildDetailMarkup"):
            JS.index("function announceStartResult")
        ]
        for markup in (build_rows, build_detail):
            for marker in (
                "engine", "token", "burn", "fleet", "host",
                "mission_id",
            ):
                self.assertNotIn(marker, markup)
        self.assertNotIn(">${escapeHTML(build.id)}<", build_rows + build_detail)
        self.assertNotIn("escapeHTML(build.source_work.id)", build_detail)
        self.assertIn('href="#/work/${encodeURIComponent(build.source_work.id)}"', build_detail)
        self.assertNotIn("Object.entries(build.operator)", build_detail)
        self.assertIn("record.operator || {}", BUILDS)

    def test_library_knowledge_route_and_contract(self):
        self.assertIn('data-product-nav="library" href="#/library"', HTML)
        self.assertIn('request(`/api/v1/library/knowledge${suffix}`)', API)
        self.assertIn('location.hash === "#/library"', JS)
        self.assertIn("normalizeKnowledgePage", LIBRARY)
        for field in (
            "statement", "source_statement", "detail", "category",
            "repository", "recorded_at", "provenance",
        ):
            self.assertIn(field, LIBRARY)
        self.assertIn("sourceStatement", LIBRARY)
        self.assertIn("Original record", JS)
        self.assertNotIn("Full record", JS)
        self.assertIn('"Added manually"', LIBRARY)
        self.assertIn('"Agent OS"', LIBRARY)
        self.assertIn('content: "Hide"', CSS)
        # Owner ruling 2026-07-30 (supersedes the #214 Knowledge-only
        # guard): the Library shows accepted Visuals. The contract that
        # replaced the old assertNotIn("visual-card"): visuals render
        # only from acceptance-backed records with truthful provenance —
        # accepted marker + timestamp, source Work/Build named or
        # "Not recorded" (never fabricated), and an honest whole-Library
        # empty state. Empty categories do not outrank populated ones.
        self.assertIn('class="visual-card"', JS)
        self.assertIn('<summary class="visual-summary">', JS)
        self.assertIn('class="visual-detail"', JS)
        self.assertIn(".visual-card[open] .visual-hide", CSS)
        self.assertIn("-webkit-line-clamp: 2", CSS)
        self.assertIn("Nothing in Library yet", JS)
        self.assertIn('state === "ready" && visuals.length', JS)
        self.assertIn('state === "ready" && items.length', JS)
        self.assertNotIn("No accepted Visuals yet", JS)
        self.assertIn("visual-accepted", JS)
        self.assertIn('"Not recorded"', JS)
        self.assertIn('visualSourceMarkup("Work", work, "work")', JS)
        self.assertIn('visualSourceMarkup("Build", build, "builds")', JS)
        self.assertIn(".visual-sources a {", CSS)
        visual_source_links = CSS.split(".visual-sources a {", 1)[1].split(
            "}", 1)[0]
        self.assertIn("min-height: 44px", visual_source_links)
        self.assertIn('href="#/builds/${encodeURIComponent(', JS)
        self.assertIn('>View source Build</a>', JS)
        self.assertIn('["Source type", provenance.source_type]', JS)
        self.assertIn(".knowledge-provenance a {", CSS)
        knowledge_source_link = CSS.split(
            ".knowledge-provenance a {", 1)[1].split("}", 1)[0]
        self.assertIn("min-height: 44px", knowledge_source_link)
        self.assertIn(
            "_is_visual_acceptance",
            (ROOT / "agentos/library_product.py").read_text())
        # "Use in Work" remains undesigned: no such affordance may ship
        # until it is a recorded product decision of its own.
        self.assertNotIn("Use in Work", HTML + JS + LIBRARY)
        self.assertIn('id="older-knowledge"', JS)
        self.assertIn("listKnowledge({ limit: 100 })", JS)
        self.assertIn("Older Knowledge could not be loaded.", JS)
        self.assertIn('query.set("limit", String(limit))', API)

    def test_library_has_truthful_states_and_browser_proof(self):
        for state in (
            "Loading Knowledge", "Knowledge could not be loaded",
            "Nothing in Library yet",
        ):
            self.assertIn(state, JS)
        self.assertIn('f"library-{label}-{width}x{height}.png"', PROOF)
        self.assertIn('base + "/work-preview#/library/knowledge"', PROOF)
        self.assertIn("harness-state", PROOF)
        self.assertIn('"provenance"', PROOF)

    def test_authoritative_product_language_and_interactions(self):
        # Only a real tag opens a tag: `<` followed by a name, `/`, or
        # `!`. A JS comparison (`a < b`, `a <= b`) must not open a
        # pseudo-tag that swallows product copy up to the next `>` —
        # that fragility blocked two deploys on 2026-07-29/30.
        visible = re.sub(r"</?[a-zA-Z!][^>]*>", " ", HTML + JS)
        for term in ("Work", "Builds", "Library", "Handle it", "Keep working"):
            self.assertIn(term, visible)
        for forbidden in ("Mission", "Brain", "cockpit", "autonomous run"):
            self.assertNotIn(forbidden, visible)
        for behavior in (
            "hashchange", "acceptSuggestion", "undoWork",
            "dialog.showModal", "question.focus", "saveDraft",
        ):
            self.assertIn(behavior, JS)
        self.assertIn('aria-label="Add context to this Work"', JS)
        self.assertIn('aria-label="Save context to this Work"', JS)
        self.assertIn("Suggestion added to this Work.", JS)
        self.assertIn("Suggestion removed from this Work.", JS)
        self.assertIn("including its saved draft and accepted context", JS)
        self.assertIn('mode === "build"', JS)
        self.assertIn('mode === "plan"', JS)
        self.assertIn("record.build_id", BUILDS)
        self.assertIn("draft_reloaded", PROOF)
        self.assertIn("suggestion_used", PROOF)
        self.assertIn("suggestion_undone", PROOF)
        self.assertIn("handle_digest_bound", PROOF)
        self.assertIn("note_keep_working", PROOF)
        self.assertIn("state_matrix", PROOF)
        self.assertNotIn("Question kept with this Work.", JS)

    def test_browser_proof_records_are_isolated_from_production_modules(self):
        forbidden = (
            "proof=fixture",
            'params.get("proof")',
            "proofMode",
            "proofState",
            "fixtureDetail",
            "fixtureItems",
            "fixtureBuild",
            "fixtureKnowledge",
        )
        for name, source in WORK_MODULES.items():
            with self.subTest(module=name):
                for marker in forbidden:
                    self.assertNotIn(marker, source)
        self.assertNotIn("proof=fixture", PROOF)
        for route in (
            "/revisions",
            "/suggestions/([^/]+)/accept",
            "/undo",
            "/handle",
        ):
            self.assertIn(route, PROOF)
        self.assertIn("harness-state", PROOF)
        self.assertIn("time.sleep(0.8)", PROOF)
        self.assertIn("provided_digest", PROOF)
        self.assertIn("expected_digest", PROOF)

    def test_compact_layout_and_accessibility_contract(self):
        self.assertIn("@media (max-width: 720px)", CSS)
        self.assertIn("prefers-reduced-motion", CSS)
        self.assertIn('aria-live="polite"', HTML)
        self.assertIn('class="skip-link"', HTML)
        self.assertIn(":focus-visible", CSS)
        self.assertIn("min-width: 320px", CSS)
        self.assertIn(".compact-nav [aria-disabled] { opacity: .72; }", CSS)
        self.assertIn(".proof-stage > p > a", CSS)
        self.assertIn("min-height: 44px", CSS)
        self.assertNotIn('aria-label="Attach context"', HTML + JS)

    def test_primary_work_flow_uses_labels_not_placeholder_icon_art(self):
        source = HTML + CSS + "\n".join(WORK_MODULES.values())
        for retired_class in (
            "brand-mark", "nav-glyph", "doc-glyph", "new-work-icon",
            "agent-glyph", "handoff-glyph", "state-spinner",
            "vh-success-mark",
        ):
            self.assertNotIn(retired_class, source)
        for symbol in ("←", "↑", "◇", "▤", "✦", "✣", "◯", "♧", "✓"):
            self.assertNotIn(symbol, source)
        self.assertNotIn(">×</button>", source)
        self.assertNotIn('"●".repeat', source)
        for label in (
            ">Create</button>", ">Use</button>", ">Back to Work</button>",
            ">Back to Builds</button>", ">Close</button>",
        ):
            self.assertIn(label, source)

    def test_published_tokens_drive_the_surface(self):
        for value in ("#faf9f7", "#f2f4f7", "#1f2328", "#6b7280",
                      "#3a2d7c", "#4d7c59", "#b87400", "#c62828"):
            self.assertIn(value, CSS.lower())
        self.assertIn('"New York"', CSS)
        self.assertIn("Inter", CSS)

    def test_work_revision_lane_is_the_adopted_writer(self):
        lane = JS[JS.index("const workRevisionLanes"):]
        lane = lane[:lane.index("async function saveCanvas")]
        for contract in (
            "workRevisionLanes",
            "pumpWorkRevisionLane",
            "applyWorkRevisionResult",
            "captureWorkRevisionRoute",
            "workRevisionRouteMatches",
            "takeQueuedCanvasIntent",
            "observeWorkRevision(item)",
        ):
            self.assertIn(contract, lane)
        self.assertIn("pending.sequence < lane.appliedSequence", lane)
        self.assertIn("pending.sequence < lane.sequence", lane)
        self.assertIn("identity.routeVersion === routeVersion", lane)
        self.assertIn("retainFailedCanvasIntent", lane)
        moves = JS[JS.index("function bindCanvas"):]
        moves = moves[:moves.index("function renderCanvas")]
        self.assertIn(
            "items: [{ id: card.dataset.canvasId, x, y }]", moves)
        self.assertNotIn("positions.set(", moves)
        self.assertEqual(
            moves.count(
                "workRevisionResponseMatches("),
            2,
        )
        note = JS[JS.index("function bindNote"):JS.index("function canvasState")]
        self.assertEqual(
            note.count(
                "workRevisionResponseMatches("),
            4,
        )
        switch = JS[JS.index("function bindViewSwitch"):
                    JS.index("const workRevisionLanes")]
        self.assertEqual(
            switch.count(
                "workRevisionResponseMatches("),
            2,
        )
        self.assertIn("observeWorkRevision(item)", JS[
            JS.index("async function loadNote"):
            JS.index("function renderNotFound")
        ])


VIEW_SWITCH_JS = JS[
    JS.index("function workIsReadOnly"):
    JS.index("const workRevisionLanes = new Map();")
]

LANE_JS = JS[
    JS.index("const workRevisionLanes = new Map();"):
    JS.index("function bindCanvas(")
]

CONTROL_JS = (
    JS[JS.index("function bindNote("):JS.index("function canvasState(")]
    + JS[JS.index("function bindCanvas("):JS.index("function renderCanvas(")]
)

# Real lane code from work.js, executed under node with deferred reviseWork
# and getWork so tests control settle order (same pattern as
# tests/test_settings_page.py).
LANE_PRELUDE = r"""
class WorkAPIError extends Error {
  constructor(message, status = 0, payload = null) {
    super(message);
    this.name = "WorkAPIError";
    this.status = status;
    this.payload = payload;
  }
}
const __deferred = () => {
  let resolve, reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return { promise, resolve, reject };
};
const __revises = [];
const __gets = [];
const renderLog = [];
const details = new Map();
let currentWork = null;
let activeWorkView = "note";
let routeVersion = 1;
let priorSuggestionState = null;
const __realSetTimeout = setTimeout;
const sessionStore = {};
const sessionStorage = {
  getItem: (key) => (Object.prototype.hasOwnProperty.call(sessionStore, key)
    ? sessionStore[key] : null),
  setItem: (key, value) => { sessionStore[key] = String(value); },
  removeItem: (key) => { delete sessionStore[key]; },
};
function makeElement() {
  const listeners = {};
  const values = new Map();
  return {
    listeners,
    dataset: {},
    style: {
      getPropertyValue: (key) => values.get(key) || "",
      setProperty: (key, value) => values.set(key, String(value)),
    },
    value: "",
    textContent: "",
    disabled: false,
    selectionStart: 0,
    selectionEnd: 0,
    scrollHeight: 24,
    addEventListener: (kind, listener) => { listeners[kind] = listener; },
    querySelector: () => null,
    focus: function () { this.focused = true; },
    setSelectionRange: () => {},
  };
}
const __els = {};
const __viewButtons = [];
const __canvasCards = [];
const main = {
  querySelector: (sel) => __els[sel] || (__els[sel] = makeElement()),
  querySelectorAll: (sel) => {
    if (sel === "[data-work-view]") return __viewButtons;
    if (sel === "[data-canvas-id]") return __canvasCards;
    return [];
  },
};
const announcement = { textContent: "" };
const statusLog = [];
const window = {
  scrollY: 0,
  matchMedia: () => ({ matches: false }),
};
const document = { title: "" };
const dialog = {
  opened: 0,
  querySelector: () => null,
  showModal: function () { this.opened += 1; },
};
function setActiveNav() {}
function setRoute() {}
function handoffMode() { return "none"; }
function configureHandoffDialog() {}
function bindVisualHistory() { return Promise.resolve(); }
function acceptSuggestion() { throw new Error("not used"); }
function undoWork() { throw new Error("not used"); }
function showNoteStatus(message) { statusLog.push(message); }
function makeViewButton(view) {
  const button = {
    dataset: { workView: view },
    listener: null,
    addEventListener: (_kind, listener) => { button.listener = listener; },
    focus: () => {},
  };
  __viewButtons.push(button);
  return button;
}
function csrfToken() { return "csrf"; }
function noteDraftKey(id) { return "draft:" + id; }
function canvasState(item, view = null) {
  const saved = item.content?.canvas || {};
  const positions = Array.isArray(saved.items) ? saved.items : [];
  return {
    view: view || (saved.view === "canvas" ? "canvas" : "note"),
    items: positions.map(({ id, x, y }) => ({
      id: String(id), x: Number(x) || 0, y: Number(y) || 0,
    })),
  };
}
function normalizeDetail(record) {
  return record && record.work ? record.work : record;
}
function reviseWork(workId, body) {
  const d = __deferred();
  __revises.push({ workId, body, ...d });
  return d.promise;
}
function getWork(id) {
  const d = __deferred();
  __gets.push({ id, ...d });
  return d.promise;
}
function renderCanvas(item) {
  renderLog.push({ type: "canvas", id: item.id, digest: item.revision.digest });
}
function renderNote(item) {
  renderLog.push({
    type: "note", id: item.id, digest: item.revision.digest, draft: item.draft,
  });
}
function makeWork(id, number, digest, extra = {}) {
  return {
    id,
    title: extra.title || "Work",
    repository: extra.repository || "repo",
    repositoryRoot: extra.repositoryRoot || "/repo",
    draft: extra.draft || "",
    suggestions: [],
    accepted_suggestions: [],
    related_builds: extra.related_builds || [],
    status: extra.status || "note",
    undo_available: false,
    sections: extra.sections || [],
    revision: { number, digest },
    content: {
      canvas: extra.canvas || { view: "note", items: [] },
    },
  };
}
function itemAt(body, id) {
  return (body.content.canvas.items || []).find((row) => row.id === id);
}
const settle = (p) => p.then(
  (value) => ({ ok: true, value }),
  (error) => ({ ok: false, error }),
);
const __flush = async () => {
  for (let i = 0; i < 40; i++) await new Promise((r) => __realSetTimeout(r, 0));
};
const __assert = (cond, msg) => {
  if (!cond) throw new Error("ASSERT: " + msg);
};
"""

LANE_DRIVER_TAIL = r"""
})().catch((err) => {
  console.error((err && err.stack) || String(err));
  process.exit(1);
});
"""


class WorkRevisionLaneJsTests(unittest.TestCase):
    """Serialized Work-revision lane, proven against the real work.js
    functions executed under node with deferred reviseWork/getWork.

    Post-delivery local-fixture browser checks (not run inside contained
    verification): concurrent edits on the same Canvas, 409 recovery,
    navigation during an in-flight write, stale responses after a view
    switch, and failure presentation for a second 409 and a non-409 error.
    """

    def _run(self, driver):
        source = (LANE_PRELUDE + VIEW_SWITCH_JS + LANE_JS + CONTROL_JS
                  + "\n(async () => {\n"
                  "  await __flush();\n" + driver + LANE_DRIVER_TAIL)
        result = subprocess.run(
            ["node", "-e", source], text=True, capture_output=True, timeout=60)
        self.assertEqual(
            result.returncode, 0,
            f"node driver failed:\n{result.stderr}\n{result.stdout}")

    def test_view_switch_preserves_read_only_and_terminal_failure_presentation(self):
        self._run(r"""
  currentWork = makeWork("idea-planning", 1, "p1", { status: "planning" });
  details.set(currentWork.id, currentWork);
  activeWorkView = "note";
  const planningButton = makeViewButton("canvas");
  bindViewSwitch(currentWork, "note");
  await planningButton.listener();
  __assert(__revises.length === 0,
    "an actively planning Work must switch views without a revision write");
  __assert(renderLog.at(-1).type === "canvas",
    "an actively planning Work still opens the selected view");

  __viewButtons.length = 0;
  currentWork = makeWork("idea-handed-off", 1, "d1");
  currentWork.related_builds = [{ id: "build-1" }];
  details.set(currentWork.id, currentWork);
  activeWorkView = "note";
  const readOnlyButton = makeViewButton("canvas");
  bindViewSwitch(currentWork, "note");
  await readOnlyButton.listener();
  __assert(__revises.length === 0,
    "a handed-off idea Work must switch views without a revision write");
  __assert(renderLog.at(-1).type === "canvas", "read-only view still opens");
  __assert(statusLog.at(-1).includes("read-only"),
    "read-only switch uses the existing presentation");

  __viewButtons.length = 0;
  currentWork = makeWork("idea-conflict", 1, "c1");
  details.set(currentWork.id, currentWork);
  activeWorkView = "note";
  const conflictButton = makeViewButton("canvas");
  bindViewSwitch(currentWork, "note");
  const conflictClick = conflictButton.listener();
  await __flush();
  __revises.at(-1).reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await __flush();
  __gets.at(-1).resolve(makeWork("idea-conflict", 2, "c2"));
  await __flush();
  __revises.at(-1).reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await conflictClick;
  __assert(statusLog.at(-1).includes("changed elsewhere"),
    "a repeated 409 reaches the view-switch failure presentation");
  __assert(announcement.textContent === statusLog.at(-1),
    "the terminal 409 is announced");

  __viewButtons.length = 0;
  currentWork = makeWork("idea-offline", 1, "o1");
  details.set(currentWork.id, currentWork);
  activeWorkView = "note";
  const offlineButton = makeViewButton("canvas");
  bindViewSwitch(currentWork, "note");
  const offlineClick = offlineButton.listener();
  await __flush();
  __revises.at(-1).reject(new WorkAPIError("failed", 500, {
    error: "unavailable",
  }));
  await offlineClick;
  __assert(statusLog.at(-1).includes("could not be saved"),
    "a non-409 reaches the view-switch failure presentation");
  __assert(announcement.textContent === statusLog.at(-1),
    "the terminal failure is announced");
""")

    def test_note_save_control_observes_success_and_failure(self):
        self._run(r"""
  const item = makeWork("idea-save", 1, "d1", { draft: "old" });
  details.set(item.id, item);
  const form = main.querySelector("#note-composer");
  const button = main.querySelector("#save-button");
  form.querySelector = () => button;
  bindNote(item);
  const question = main.querySelector("#note-question");
  question.value = "new";
  question.listeners.input();
  const saving = form.listeners.submit({
    preventDefault: () => {}, currentTarget: form,
  });
  await __flush();
  __assert(__revises.length === 1, "Save starts one lane revision");
  __revises[0].resolve(makeWork("idea-save", 2, "d2", { draft: "new" }));
  await saving;
  __assert(renderLog.at(-1).type === "note"
    && renderLog.at(-1).digest === "d2", "Save renders the confirmed revision");
  __assert(announcement.textContent === "Saved with this Work.",
    "Save announces its observed success");
  __assert(sessionStorage.getItem(noteDraftKey(item.id)) == null,
    "Save clears only the confirmed session draft");

  const failed = makeWork("idea-save-failed", 1, "f1", { draft: "old" });
  details.set(failed.id, failed);
  bindNote(failed);
  const failedQuestion = main.querySelector("#note-question");
  failedQuestion.value = "still local";
  failedQuestion.listeners.input();
  const failedForm = main.querySelector("#note-composer");
  failedForm.querySelector = () => button;
  const failedSave = failedForm.listeners.submit({
    preventDefault: () => {}, currentTarget: failedForm,
  });
  await __flush();
  __revises[1].reject(new WorkAPIError("failed", 500, { error: "unavailable" }));
  await failedSave;
  __assert(statusLog.at(-1).includes("draft could not be saved"),
    "Save uses the real failure presentation");
  __assert(sessionStorage.getItem(noteDraftKey(failed.id)) === "still local",
    "failed Save preserves the user's session draft");
""")

    def test_handle_control_waits_for_save_and_surfaces_terminal_conflict(self):
        self._run(r"""
  const item = makeWork("idea-handle", 1, "d1", { draft: "old" });
  details.set(item.id, item);
  bindNote(item);
  const question = main.querySelector("#note-question");
  question.value = "new planning context";
  const trigger = main.querySelector("#handle-it");
  const handling = trigger.listeners.click({ currentTarget: trigger });
  await __flush();
  __assert(__revises.length === 1, "Handle it waits on one lane save");
  __assert(dialog.opened === 0, "handoff stays closed before confirmation");
  __revises[0].resolve(makeWork("idea-handle", 2, "d2", {
    draft: "new planning context",
  }));
  await handling;
  __assert(dialog.opened === 1, "Handle it opens only after confirmed save");
  __assert(main.querySelector("#draft-scope").textContent === "Revision 2",
    "Handle it observes the confirmed revision without rerendering");

  const conflict = makeWork("idea-handle-conflict", 1, "c1", { draft: "old" });
  details.set(conflict.id, conflict);
  bindNote(conflict);
  main.querySelector("#note-question").value = "kept";
  const conflictTrigger = main.querySelector("#handle-it");
  const conflictHandling = conflictTrigger.listeners.click({
    currentTarget: conflictTrigger,
  });
  await __flush();
  __revises[1].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await __flush();
  __gets[0].resolve(makeWork("idea-handle-conflict", 2, "c2", { draft: "old" }));
  await __flush();
  __revises[2].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await conflictHandling;
  __assert(dialog.opened === 1, "terminal conflict does not open handoff");
  __assert(statusLog.at(-1).includes("reload before planning"),
    "Handle it uses the real terminal-conflict presentation");
""")

    def test_canvas_key_control_observes_confirmed_position_and_failure(self):
        self._run(r"""
  const item = makeWork("idea-canvas-key", 1, "d1", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set(item.id, item);
  const card = makeElement();
  card.dataset.canvasId = "section-0";
  __canvasCards.push(card);
  bindCanvas(item);
  let prevented = 0;
  const moving = card.listeners.keydown({
    key: "ArrowRight", shiftKey: false, preventDefault: () => { prevented += 1; },
  });
  await __flush();
  __assert(prevented === 1 && __revises.length === 1,
    "arrow control starts one contained position revision");
  __assert(itemAt(__revises[0].body, "section-0").x === 10,
    "arrow control sends its observed position");
  __revises[0].resolve(makeWork("idea-canvas-key", 2, "d2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }] },
  }));
  await moving;
  __assert(main.querySelector("#canvas-save-state").textContent === "Revision 2",
    "arrow control reports the confirmed revision");
  __assert(card.focused, "confirmed move restores card focus");

  const failing = card.listeners.keydown({
    key: "ArrowDown", shiftKey: false, preventDefault: () => {},
  });
  await __flush();
  __revises[1].reject(new WorkAPIError("failed", 500, { error: "unavailable" }));
  await failing;
  __assert(main.querySelector("#canvas-save-state").textContent
    === "Position not saved — try again",
    "arrow control uses the real terminal failure presentation");
  __assert(__revises.length === 2, "failed arrow control does not loop");
""")

    def test_rapid_same_card_moves_converge_to_latest_intent(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set("w1", currentWork);
  activeWorkView = "canvas";
  const p1 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }],
  }, false));
  const p2 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 40, y: 0 }],
  }, false));
  await __flush();
  __assert(!workRevisionSequenceMatches(workRevisionLane("w1"), 1),
    "older move sequence is stale while a newer move is queued");
  __assert(workRevisionSequenceMatches(workRevisionLane("w1"), 2),
    "latest move sequence owns response-side updates");
  __assert(__revises.length === 1, "one revision in flight, saw " + __revises.length);
  __assert(itemAt(__revises[0].body, "section-0").x === 10, "first send is first move");
  __assert(__revises[0].body.base_revision_digest === "d1", "first uses confirmed digest");
  __revises[0].resolve(makeWork("w1", 2, "d2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }] },
  }));
  await __flush();
  __assert(__revises.length === 2, "queued same-card move drains");
  __assert(itemAt(__revises[1].body, "section-0").x === 40, "coalesced to latest intent");
  __assert(__revises[1].body.base_revision_digest === "d2", "second uses confirmed digest");
  __revises[1].resolve(makeWork("w1", 3, "d3", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 40, y: 0 }] },
  }));
  const [first, second] = await Promise.all([p1, p2]);
  __assert(first.ok && second.ok, "both waiters confirm");
  __assert(currentWork.revision.digest === "d3", "confirmed latest revision");
  __assert(workRevisionLane("w1").pendingCanvas == null, "lane idle");
""")

    def test_rapid_different_card_moves_keep_independent_positions(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    canvas: { view: "canvas", items: [
      { id: "section-0", x: 0, y: 0 }, { id: "section-1", x: 0, y: 0 },
    ] },
  });
  details.set("w1", currentWork);
  activeWorkView = "canvas";
  const p1 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }],
  }, false));
  const p2 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-1", x: 0, y: 20 }],
  }, false));
  await __flush();
  __assert(__revises.length === 1, "serialized on one Work");
  __assert(itemAt(__revises[0].body, "section-0").x === 10, "first card in first send");
  __assert(!itemAt(__revises[0].body, "section-1") || itemAt(__revises[0].body, "section-1").y === 0,
    "second card is not yet the queued move");
  __revises[0].resolve(makeWork("w1", 2, "d2", {
    canvas: { view: "canvas", items: [
      { id: "section-0", x: 10, y: 0 }, { id: "section-1", x: 0, y: 0 },
    ] },
  }));
  await __flush();
  __assert(__revises.length === 2, "second card drains after confirm");
  __assert(itemAt(__revises[1].body, "section-0").x === 10, "must not drop the first card");
  __assert(itemAt(__revises[1].body, "section-1").y === 20, "second card's intent is kept");
  __assert(__revises[1].body.base_revision_digest === "d2", "uses last confirmed digest");
  __revises[1].resolve(makeWork("w1", 3, "d3", {
    canvas: { view: "canvas", items: [
      { id: "section-0", x: 10, y: 0 }, { id: "section-1", x: 0, y: 20 },
    ] },
  }));
  const [first, second] = await Promise.all([p1, p2]);
  __assert(first.ok && second.ok, "both cards confirmed");
""")

    def test_reversed_completion_does_not_apply_stale_sequence_or_work(self):
        self._run(r"""
  const workA = makeWork("wa", 1, "da", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  const workB = makeWork("wb", 1, "db", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  currentWork = workA;
  details.set("wa", workA);
  details.set("wb", workB);
  activeWorkView = "canvas";
  const pA = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }],
  }, true));
  currentWork = workB;
  const pB = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 30, y: 0 }],
  }, true));
  await __flush();
  __assert(__revises.length === 2, "different Works progress independently");
  __assert(__revises[0].workId === "wa" && __revises[1].workId === "wb", "one request each");
  __revises[1].resolve(makeWork("wb", 2, "db2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 30, y: 0 }] },
  }));
  await __flush();
  const bResult = await pB;
  __assert(bResult.ok, "B may complete first");
  __assert(currentWork.id === "wb", "visible Work stays B");
  __assert(workRevisionLane("wa").inFlight, "A still in flight");
  applyWorkRevisionResult(workRevisionLane("wb"), {
    kind: "canvas",
    sequence: 0,
    routeIdentity: captureWorkRevisionRoute("wb"),
    apply: () => { renderLog.push({ type: "stale" }); },
  }, makeWork("wb", 1, "old"));
  __assert(!renderLog.some((row) => row.type === "stale"),
    "older sequence must not apply after a newer confirm");
  currentWork = workB;
  __revises[0].resolve(makeWork("wa", 2, "da2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }] },
  }));
  const aResult = await pA;
  __assert(aResult.ok, "accepted A write still finishes");
  __assert(currentWork.id === "wb", "A's response must not become the visible Work");
  __assert(!renderLog.some((row) => row.id === "wa"),
    "A's response must not render over B");
  __assert(details.get("wa").revision.digest === "da2", "A's cache still advances");
""")

    def test_view_switch_during_a_move_keeps_the_move(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set("w1", currentWork);
  activeWorkView = "canvas";
  const pMove = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 12, y: 8 }],
  }, false));
  const pView = settle(saveCanvas({ view: "note", items: [] }, false));
  await __flush();
  __assert(__revises.length === 1, "view switch waits on the in-flight move");
  __assert(__revises[0].body.content.canvas.view === "canvas", "move sends canvas view");
  __revises[0].resolve(makeWork("w1", 2, "d2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 12, y: 8 }] },
  }));
  await __flush();
  __assert(__revises.length === 2, "view switch drains after the move");
  __assert(__revises[1].body.content.canvas.view === "note", "queued view is sent");
  __assert(itemAt(__revises[1].body, "section-0").x === 12,
    "view switch must not restore an older whole-canvas snapshot");
  __assert(__revises[1].body.base_revision_digest === "d2", "uses move's confirmed digest");
  __revises[1].resolve(makeWork("w1", 3, "d3", {
    canvas: { view: "note", items: [{ id: "section-0", x: 12, y: 8 }] },
  }));
  const [move, view] = await Promise.all([pMove, pView]);
  __assert(move.ok && view.ok, "move and view switch both confirm");
""")

    def test_draft_and_canvas_writes_serialize_on_one_work(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    draft: "old",
    canvas: { view: "note", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set("w1", currentWork);
  sessionStorage.setItem(noteDraftKey("w1"), "newer draft");
  const pDraft = settle(saveDraft("newer draft", { rerender: true }));
  const pCanvas = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 7, y: 0 }],
  }, true));
  await __flush();
  __assert(__revises.length === 1, "draft and canvas share the Work lane");
  __assert(__revises[0].body.draft === "newer draft", "draft goes first");
  __assert(__revises[0].body.base_revision_digest === "d1", "draft uses confirmed digest");
  __revises[0].resolve(makeWork("w1", 2, "d2", {
    draft: "newer draft",
    canvas: { view: "note", items: [{ id: "section-0", x: 0, y: 0 }] },
  }));
  await __flush();
  __assert(!renderLog.length,
    "an older draft response cannot render over newer Canvas intent");
  __assert(__revises.length === 2, "canvas waits for the draft confirm");
  __assert(__revises[1].body.content.canvas, "second request is the canvas write");
  __assert(itemAt(__revises[1].body, "section-0").x === 7, "canvas intent survives");
  __assert(__revises[1].body.base_revision_digest === "d2", "canvas uses draft's digest");
  __revises[1].resolve(makeWork("w1", 3, "d3", {
    draft: "newer draft",
    canvas: { view: "canvas", items: [{ id: "section-0", x: 7, y: 0 }] },
  }));
  const [draft, canvas] = await Promise.all([pDraft, pCanvas]);
  __assert(draft.ok && canvas.ok, "both writes confirm");
  __assert(renderLog.length === 1 && renderLog[0].type === "canvas",
    "only the latest cross-kind mutation may update the DOM");
  __assert(sessionStorage.getItem(noteDraftKey("w1")) == null,
    "confirmed draft clears the session copy");
""")

    def test_reverting_draft_while_another_draft_is_in_flight_is_not_dropped(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", { draft: "old" });
  details.set("w1", currentWork);
  const first = settle(saveDraft("new", { rerender: false }));
  await __flush();
  __assert(__revises.length === 1, "first draft is in flight");
  const reverted = settle(saveDraft("old", { rerender: false }));
  await __flush();
  __assert(__revises.length === 1, "revert waits behind the active draft");
  __assert(workRevisionLane("w1").pendingDraft.value === "old",
    "confirmed-text revert remains queued");
  __revises[0].resolve(makeWork("w1", 2, "d2", { draft: "new" }));
  await __flush();
  __assert(__revises.length === 2, "revert drains after the first confirm");
  __assert(__revises[1].body.draft === "old", "latest draft intent is sent");
  __assert(__revises[1].body.base_revision_digest === "d2",
    "revert uses the newest confirmed digest");
  __revises[1].resolve(makeWork("w1", 3, "d3", { draft: "old" }));
  const [initialResult, revertedResult] = await Promise.all([first, reverted]);
  __assert(initialResult.ok && revertedResult.ok, "both draft waiters settle");
  __assert(currentWork.draft === "old", "latest confirmed draft is the revert");
""")

    def test_first_409_refreshes_and_retries_queued_intent_once(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set("w1", currentWork);
  activeWorkView = "canvas";
  const p1 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 10, y: 0 }],
  }, false));
  const p2 = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 40, y: 0 }],
  }, false));
  await __flush();
  __revises[0].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await __flush();
  __assert(__gets.length === 1, "refresh the Work once");
  __gets[0].resolve(makeWork("w1", 4, "d4", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  }));
  await __flush();
  __assert(__revises.length === 2, "retry once after refresh");
  __assert(__revises[1].body.base_revision_digest === "d4", "retry uses refreshed digest");
  __assert(itemAt(__revises[1].body, "section-0").x === 40,
    "retry reapplies the latest queued positional intent");
  __revises[1].resolve(makeWork("w1", 5, "d5", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 40, y: 0 }] },
  }));
  const [first, second] = await Promise.all([p1, p2]);
  __assert(first.ok && second.ok, "one-time recovery confirms");
  __assert(__revises.length === 2, "must not loop");
  __assert(__gets.length === 1, "must not refresh again");
""")

    def test_navigation_during_409_recovery_does_not_update_visible_dom(self):
        self._run(r"""
  const workA = makeWork("wa", 1, "da", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  const workB = makeWork("wb", 1, "db");
  currentWork = workA;
  details.set("wa", workA);
  details.set("wb", workB);
  activeWorkView = "canvas";
  const p = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 15, y: 0 }],
  }, true));
  await __flush();
  __revises[0].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await __flush();
  __assert(__gets.length === 1, "recovery refresh started");
  routeVersion += 1;
  currentWork = workB;
  activeWorkView = "note";
  __gets[0].resolve(makeWork("wa", 2, "da2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  }));
  await __flush();
  __assert(__revises.length === 2, "accepted recovery retry still goes out");
  __assert(__revises[1].workId === "wa", "retry stays on the original Work");
  __revises[1].resolve(makeWork("wa", 3, "da3", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 15, y: 0 }] },
  }));
  const result = await p;
  __assert(result.ok, "accepted write may finish after navigation");
  __assert(currentWork.id === "wb", "visible Work stays the navigated Work");
  __assert(!renderLog.some((row) => row.id === "wa"),
    "recovery response must not render another Work or view");
  __assert(details.get("wa").revision.digest === "da3", "A's confirmed cache advances");
""")

    def test_repeated_409_and_other_failures_stop_without_applying(self):
        self._run(r"""
  currentWork = makeWork("w1", 1, "d1", {
    draft: "kept locally",
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  });
  details.set("w1", currentWork);
  activeWorkView = "canvas";
  sessionStorage.setItem(noteDraftKey("w1"), "kept locally");
  const conflict = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-0", x: 18, y: 0 }],
  }, true));
  await __flush();
  __revises[0].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  await __flush();
  __gets[0].resolve(makeWork("w1", 2, "d2", {
    canvas: { view: "canvas", items: [{ id: "section-0", x: 0, y: 0 }] },
  }));
  await __flush();
  const late = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-2", x: 30, y: 0 }],
  }, true));
  await __flush();
  __assert(__revises.length === 2,
    "intent queued after retry body waits behind the retry");
  __revises[1].reject(new WorkAPIError("conflict", 409, {
    error: "work.revision_conflict",
  }));
  const [conflictResult, lateResult] = await Promise.all([conflict, late]);
  __assert(!conflictResult.ok && !lateResult.ok,
    "second 409 rejects every waiter in the current positional intent");
  __assert(conflictResult.error.status === 409, "surface the 409");
  await __flush();
  __assert(__revises.length === 2, "must not retry again");
  __assert(!renderLog.length, "must not apply stale canvas state");
  __assert(sessionStorage.getItem(noteDraftKey("w1")) === "kept locally",
    "unsaved session drafts remain intact");

  const offline = settle(saveCanvas({
    view: "canvas", items: [{ id: "section-1", x: 22, y: 0 }],
  }, true));
  await __flush();
  __assert(itemAt(__revises[2].body, "section-0").x === 18,
    "the terminal conflict's local position survives the next mutation");
  __assert(itemAt(__revises[2].body, "section-1").x === 22,
    "the newer independent position is preserved with it");
  __assert(itemAt(__revises[2].body, "section-2").x === 30,
    "intent queued during the retry remains parked for a later user action");
  __revises[2].reject(new WorkAPIError("failed", 500, { error: "unavailable" }));
  const offlineResult = await offline;
  __assert(!offlineResult.ok, "non-409 failures stop");
  __assert(__gets.length === 1, "non-409 must not refresh-and-retry");
  __assert(__revises.length === 3, "no extra write after a 500");
  __assert(!renderLog.length, "failure must not apply");

""")


EXPLANATION_HARNESS = """
const chunks = [];
for await (const chunk of process.stdin) chunks.push(chunk);
const { renderBuildExplanation } = await import(process.argv[1]);
const views = JSON.parse(Buffer.concat(chunks).toString("utf8"));
process.stdout.write(JSON.stringify(views.map((view) => renderBuildExplanation(view))));
"""
EXPLANATION_VIEW = {
    "state": "Finished", "now": {}, "timeline": [{"kind": "run", "label": "Build ran", "at": None}],
    "cost": {"phases": [], "engines": [], "complete": True,
             "total": {"records": 0, "unknown_cost_records": 0}},
}
RECONCILIATION = {
    "approved": {"source_node_id": "mission", "goal": "<script>alert(1)</script>",
                 "base_commit": "a" * 40, "writable_paths": ["src/", "docs/"],
                 "success_criteria": ["Command passes", "Owner observed"]},
    "observed": {"pull_requests": [
        {"source_node_id": "pr-safe", "url": "https://example.test/pull/7"},
        {"source_node_id": "pr-bad", "url": "javascript:alert(2)"}]},
    "criteria": [
        {"criterion": "Command passes", "classification": "verified", "source_node_id": "checks"},
        {"criterion": "Owner observed", "classification": "unobserved", "source_node_id": "mission"}],
    "deviations": [
        {"kind": "outside_writable_paths", "path": "outside.py", "source_node_id": "manifest"},
        {"kind": "limit_overage", "limit": "max_files", "approved": 2, "observed": 3,
         "source_node_id": "manifest"},
        {"kind": "criterion_not_supported", "criterion": "Owner observed",
         "classification": "unobserved", "message": "Criterion 2: owner confirmation is not recorded.",
         "source_node_id": "mission"},
        {"kind": "review_blocker", "blockers": ["The behavior is incorrect"], "source_node_id": "review"}],
    "unresolved_effects": [
        {"kind": "open_pull_request", "source_node_id": "pr-safe", "state": "not_recorded",
         "message": "Pull request opened; closure or merge is not recorded."},
        {"kind": "open_pull_request", "source_node_id": "pr-bad", "state": "OPEN",
         "message": "Pull request opened; closure or merge is not recorded."},
        {"kind": "merge_attempt_not_merged", "phase": "issued",
         "source": {"kind": "delivery_attempt", "attempt_id": "attempt-1"}},
        {"kind": "deployment_evidence_not_recorded", "source_node_id": "mission",
         "status": "not_recorded"},
        {"kind": "open_decision", "source_node_id": "decision", "title": "Repair",
         "question": "Approve a repair?"}],
    "return_to_work": {"changed": "Recorded changed paths: src/main.py", "verified": "not_recorded",
                       "stopped": "Binding review blocked the result.",
                       "next_decision": "Approve a repair?"},
    "links": [
        {"kind": "graph_node", "node_id": "checks", "node_type": "Evidence"},
        {"kind": "graph_node", "node_id": "pr-safe", "node_type": "PullRequest"},
        {"kind": "graph_node", "node_id": "pr-bad", "node_type": "PullRequest"},
        {"kind": "delivery_attempt", "attempt_id": "attempt-1", "recorded_at": "1"}],
    "version": "sha256:" + "c" * 64,
}


class BuildReconciliationPanelTest(unittest.TestCase):
    """renderBuildExplanation, imported as a module under node, with
    synthetic explanation payloads with and without a reconciliation."""

    @classmethod
    def setUpClass(cls):
        views = [EXPLANATION_VIEW, {**EXPLANATION_VIEW, "reconciliation": RECONCILIATION}]
        result = subprocess.run(
            ["node", "--input-type=module", "-e", EXPLANATION_HARNESS,
             (ROOT / "agentos/web/work-build-explanation.js").as_uri()],
            input=json.dumps(views), text=True, capture_output=True, timeout=60)
        if result.returncode:
            raise AssertionError(f"node harness failed:\n{result.stderr}")
        cls.plain, cls.full = json.loads(result.stdout)

    def section(self, title):
        start = self.full.index(f"<h3>{title}</h3>")
        end = self.full.find("<h3>", start + 1)
        return self.full[start:end if end > 0 else None]

    def test_payload_without_reconciliation_renders_only_existing_sections(self):
        for title in ("Now", "Timeline", "Cost"):
            self.assertIn(f"<h3>{title}</h3>", self.plain)
        self.assertIn("Build ran", self.plain)
        self.assertNotIn("Return to work", self.plain)
        self.assertNotIn("Record version", self.plain)
        self.assertTrue(self.full.startswith(self.plain))

    def test_return_to_work_follows_cost_and_shows_unknowns_as_not_recorded(self):
        titles = re.findall(r"<h3>(.*?)</h3>", self.full)
        self.assertEqual(titles, ["Now", "Timeline", "Cost", "Return to work", "Approved work",
                                  "Criteria", "Deviations", "Unresolved effects", "Evidence"])
        section = self.section("Return to work")
        for label, value in (("What changed", "Recorded changed paths: src/main.py"),
                             ("What was verified", "not recorded"),
                             ("Why work stopped", "Binding review blocked the result."),
                             ("Next decision", "Approve a repair?")):
            self.assertIn(f"<dt>{label}</dt><dd>{value}</dd>", section)
        self.assertNotIn("not_recorded", self.full)

    def test_approved_work_and_criteria_list_the_plan_and_classifications(self):
        approved = self.section("Approved work")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", approved)
        self.assertIn(f"<code>{'a' * 40}</code>", approved)
        self.assertIn("<dd>src/, docs/</dd>", approved)
        self.assertIn("<li>Command passes</li><li>Owner observed</li>", approved)
        criteria = self.section("Criteria")
        self.assertIn("Command passes: <strong>verified</strong>", criteria)
        self.assertIn("Owner observed: <strong>unobserved</strong>", criteria)
        self.assertEqual(criteria.count("<li>"), 2)

    def test_deviations_and_unresolved_effects_have_one_row_each(self):
        deviations = self.section("Deviations")
        self.assertEqual(deviations.count("<li>"), 4)
        for copy in ("Changed outside the writable paths: <code>outside.py</code>",
                     "Exceeded max files: approved 2, observed 3",
                     "Criterion not supported: Owner observed (unobserved)",
                     "Binding review blocked: The behavior is incorrect"):
            self.assertIn(copy, deviations)
        effects = self.section("Unresolved effects")
        self.assertEqual(effects.count("<li>"), 5)
        for copy in ("Pull request open (state not recorded)", "Pull request open (state OPEN)",
                     "Merge attempt attempt-1 not merged (phase issued)",
                     "Deployment evidence: not recorded",
                     "Open decision: Approve a repair? (Repair)"):
            self.assertIn(copy, effects)

    def test_evidence_links_version_and_only_http_urls_become_anchors(self):
        evidence = self.section("Evidence")
        self.assertEqual(evidence.count("<li>"), 4)
        for copy in ("Evidence <code>checks</code>", "PullRequest <code>pr-safe</code>",
                     "Delivery attempt <code>attempt-1</code>"):
            self.assertIn(copy, evidence)
        self.assertIn(f"Record version <code>sha256:{'c' * 64}</code>", self.full)
        anchors = re.findall(r'<a href="([^"]*)"', self.full)
        self.assertEqual(set(anchors), {"https://example.test/pull/7"})
        self.assertIn("javascript:alert(2)", self.full)
        self.assertNotIn("<script>", self.full)


if __name__ == "__main__":
    unittest.main()
