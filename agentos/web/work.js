import {mountWorkReferences} from './work-library-organizer.js';
import {repositoryChoices} from './work-repositories.js';
import {renderProtectedAcceptance} from './work-protected-acceptance.js';
import {buildExplanationSection, mountBuildExplanation} from './work-build-explanation.js';
import {mountReviewThreads} from './work-review-threads.js';
import {
  acceptBuildResult,
  deliverBuild,
  acceptSuggestion,
  answerDecision,
  createWork,
  getConversation,
  getBuild,
  getBuildExplanation,
  getNotificationTarget,
  getPlanningJob,
  getWork,
  handleWork,
  listBuilds,
  listKnowledge,
  listPlanningJobs,
  listRepositories,
  brainStatus,
  listWork,
  reviseWork,
  replyToPlanning,
  retryBuild,
  retryPlanningJob,
  startBuild,
  undoWork,
  WorkAPIError,
} from "./work-api.js";
import {
  homeDraftKey,
  normalizeDetail,
  normalizeList,
  normalizeSummary,
  noteDraftKey,
} from "./work-state.js";
import {
  buildId,
  buildLineageMarkup,
  lineageBadgeCopy,
  normalizeBuildDetail,
  normalizeBuildSummary,
  rankBlockerBuilds,
  renderApprovalSpecification,
  renderBlockedExplanation,
  renderBuildMessage,
  renderBuildProof,
  renderBuildResult,
  buildDisplayTitle,
  renderIntentTrace,
} from "./work-builds.js";
import {
  normalizeKnowledgePage,
} from "./work-library.js";
import { libraryNavigation, loadMaterials } from "./work-materials.js";
import { loadNotifications } from "./work-notifications.js";
import { loadDelegations } from "./work-delegations.js";
import { loadToolInterrupts } from "./work-tool-interrupts.js";
import { loadDecisionGroups } from "./work-decision-groups.js";
import { loadReviewLoad, REVIEW_LOAD_LOADING } from "./work-review-load.js";
import {
  bindVisualHistory,
  visualHistoryMarkup,
} from "./work-visual-history.js";

const main = document.querySelector("#work-main");
const announcement = document.querySelector("#announcement");
const dialog = document.querySelector("#handoff-dialog");
const details = new Map();
let homeItems = [];
let homeNextCursor = null;
let olderWorkState = "ready";
const CONTINUE_VISIBLE = 3;
let homeVisibleCount = CONTINUE_VISIBLE;
let homeRepositories = [];
let repositoryState = "loading";
let selectedRepositoryRoot = "";
let homeComposerOpen = false;
let homeAutopilot = null;
let buildItems = [];
let buildNextCursor = null;
let olderBuildsState = "ready";
let reviewLoadSection = REVIEW_LOAD_LOADING;
let priorSuggestionState = null;
let returnScroll = 0;
let buildReturnScroll = 0;
let buildReturnFocusId = null;
let currentWork = null;
let activeWorkView = "note";
let routeVersion = 0;
let restoreExpandedHome = false;
let restoreExpandedBuilds = false;
const PLANNING_POLL_BASE_MS = 1000;
const PLANNING_POLL_MAX_MS = 5000;
const PLANNING_POLL_HIDDEN_MS = 15000;
const PLANNING_ELAPSED_CEILING_SECONDS = 3900;
const BUILD_PAGE_SIZE = 12;

function externalActionHref(value) {
  // Absolute http(s) only — mirrors server `_safe_external_href`.
  try {
    const url = new URL(String(value || ""));
    return ["https:", "http:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

function setRoute(next) {
  if (location.hash === next) route();
  else location.hash = next;
}

function setActiveNav(section) {
  document.querySelectorAll("[data-product-nav], [data-settings-nav]").forEach((link) => {
    const active = (link.dataset.productNav || link.dataset.settingsNav) === section;
    link.classList.toggle("active", active);
    if (active) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
}

function showNoteStatus(message) {
  const slot = main.querySelector("#undo-slot");
  if (!slot) return;
  slot.innerHTML = `<div class="note-status" role="alert">${escapeHTML(message)}</div>`;
}

const HOME_WORK_STATUS_CLASSES = Object.freeze({
  planning: "work-row-status-progress",
  building: "work-row-status-progress",
  needs_you: "work-row-status-attention",
  ready_to_review: "work-row-status-ready",
  finished: "work-row-status-finished",
  couldnt_finish: "work-row-status-failed",
  stopped: "work-row-status-stopped",
});
const LEGAL_ATTENTION_VERBS = Object.freeze([
  "Review", "Revise", "Defer", "Resume", "View result",
]);

function homeWorkStatusMarkup(item) {
  const status = String(item.status || "");
  const label = String(item.status_label || "");
  // Own-property lookup only: inherited names such as "toString" must not
  // resolve to a truthy value and render as a status.
  const className = Object.prototype.hasOwnProperty.call(
    HOME_WORK_STATUS_CLASSES, status)
    ? HOME_WORK_STATUS_CLASSES[status] : "";
  if (!className || !label) return "";
  return `<span class="work-row-status ${className}" data-work-status="${escapeHTML(status)}"><span class="work-row-status-dot" aria-hidden="true"></span>${escapeHTML(label)}</span>`;
}

function attentionMarkup(item) {
  const attention = item.attention;
  if (!attention || attention.contract_version !== 2) return "";
  const controls = [...new Set(
    (Array.isArray(attention.controls) ? attention.controls : [])
      .filter((verb) => LEGAL_ATTENTION_VERBS.includes(verb)),
  )];
  const buildId = String(attention.build_id || "");
  return `<aside class="work-attention" aria-labelledby="attention-${escapeHTML(attention.episode_id)}">
    <p class="eyebrow">Needs you</p>
    <h2 id="attention-${escapeHTML(attention.episode_id)}"><a href="#/open/build/${encodeURIComponent(buildId.replace(/^build-/, ""))}">${escapeHTML(attention.action)}</a></h2>
    <dl class="attention-semantics">
      <div><dt>Reason</dt><dd>${escapeHTML(attention.reason)}</dd></div>
      <div><dt>If you do nothing</dt><dd>${escapeHTML(attention.consequence)}</dd></div>
      <div><dt>Recommendation</dt><dd>${escapeHTML(attention.recommendation)}</dd></div>
      <div><dt>Affected goal</dt><dd>${escapeHTML(attention.affected_goal)}</dd></div>
    </dl>
    <div class="attention-controls">${controls.map((verb) => (
      `<button type="button" data-attention-build-id="${escapeHTML(buildId)}">${escapeHTML(verb)}</button>`
    )).join("")}</div>
  </aside>`;
}

function autopilotFor(repositoryRoot) {
  return Boolean(homeAutopilot && homeAutopilot.grant === "authorized"
    && homeAutopilot.repo_root && homeAutopilot.repo_root === repositoryRoot);
}

function repositoryLabel(root) {
  const linked = homeRepositories.find((repository) => repository.roots.includes(root));
  return linked?.label || repositoryChoices([{root}])[0]?.label || "the linked repository";
}

function homeMarkup(items, state = "ready") {
  const visibleItems = items.slice(0, homeVisibleCount);
  let continuation;
  if (state === "loading") {
    continuation = `<li class="work-state" role="status"><span><strong>Loading Work…</strong><small>Reading your Work.</small></span></li>`;
  } else if (state === "error") {
    continuation = `<li class="work-state work-state-error" role="alert"><span><strong>Work could not be loaded.</strong><small>Try again in a moment.</small></span><button type="button" id="retry-live">Try again</button></li>`;
  } else if (!visibleItems.length) {
    continuation = `<li class="work-state" role="status"><span><strong>No Work yet</strong><small>Start with what you want to change.</small></span></li>`;
  } else {
    continuation = visibleItems.map((item) => `
      <li class="work-row-item"><button class="work-row" type="button" data-work-id="${escapeHTML(item.id)}">
        <span><strong>${escapeHTML(item.title)}</strong><small>${escapeHTML(item.repository)}</small></span>
        <span class="work-row-meta">${homeWorkStatusMarkup(item)}<span class="work-age">${escapeHTML(item.age || "")}</span></span>
      </button>${attentionMarkup(item)}</li>`).join("");
  }
  const repositoryOptions = homeRepositories.length
    ? homeRepositories.map((repository) => {
        const root = String(repository.root || "");
        const label = repository.label;
        const selected = root === selectedRepositoryRoot ? " selected" : "";
        return `<option value="${escapeHTML(root)}"${selected}>${escapeHTML(label)}</option>`;
      }).join("")
    : `<option value="">${repositoryState === "error"
      ? "Repositories unavailable" : repositoryState === "loading"
        ? "Loading repositories…" : "No repository linked"}</option>`;
  const autopilotOn = autopilotFor(selectedRepositoryRoot);
  const repositoryStatus = repositoryState === "empty"
    ? '<p class="repository-status">No repository linked. <a href="/operator">Open Operator</a></p>'
    : repositoryState === "error"
      ? '<p class="repository-status repository-status-error" role="alert">Repositories could not be loaded. <button type="button" id="retry-repositories">Try again</button></p>'
      : autopilotOn
        ? '<p class="repository-status" id="autopilot-status" role="status">Autopilot is on for this repository. Describe the change and press Build. It will be planned, built, reviewed, and merged without another press.</p>'
        : homeAutopilot?.grant === "authorized"
          ? `<p class="repository-status" id="autopilot-status">Autopilot is on for ${escapeHTML(repositoryLabel(homeAutopilot.repo_root))}, not this repository. Work here still needs Handle it.</p>`
          : "";
  let olderWork = "";
  if (state === "ready"
      && (items.length > homeVisibleCount
        || homeNextCursor
        || olderWorkState !== "ready")) {
    const disabled = olderWorkState === "loading" ? " disabled" : "";
    const label = olderWorkState === "loading"
      ? "Loading older Work…"
      : olderWorkState === "error" ? "Try again loading older Work" : "Load older Work";
    const status = olderWorkState === "error"
      ? '<span role="alert">Older Work could not be loaded. Try again.</span>'
      : olderWorkState === "loading"
        ? '<span role="status">Loading older Work…</span>' : "";
    olderWork = `<div class="work-pagination">${status}<button class="new-work" id="older-work" type="button"${disabled}>${label}</button></div>`;
  }
  const composerHidden = homeComposerOpen ? "" : " hidden";
  const composerExpanded = homeComposerOpen ? "true" : "false";
  const composerButtonLabel = homeComposerOpen ? "Close" : "New Work";
  return `<section class="home-shell" aria-labelledby="work-title">
    <div class="home-title-row">
      <h1 class="page-title" id="work-title">Work</h1>
      <button class="new-work${homeComposerOpen ? " composer-open" : ""}" id="new-work" type="button" aria-controls="home-composer" aria-expanded="${composerExpanded}"><span class="new-work-label">${composerButtonLabel}</span></button>
    </div>
    <form class="home-composer" id="home-composer"${composerHidden}>
      <input id="home-draft" autocomplete="off" placeholder="What are we working on?" aria-label="Describe what we are working on">
      <select class="composer-repository" id="home-repository" aria-label="Repository for this Work"${homeRepositories.length ? "" : " disabled"}>${repositoryOptions}</select>
      <span class="composer-scope" aria-hidden="true">Note</span>
      ${autopilotOn
        ? `<button class="send-button" type="submit"${homeRepositories.length ? "" : " disabled"}>Build</button>`
        : `<button class="send-button" type="submit"${homeRepositories.length ? "" : " disabled"}>Create</button>`}
    </form>
    ${repositoryStatus}
    <h2 class="continue-heading">Continue</h2>
    <ul class="continue-list">${continuation}</ul>
    ${olderWork}
  </section>`;
}

function bindHome({
  focus = null,
  focusWorkId = null,
  scroll = returnScroll,
} = {}) {
  setActiveNav("work");
  document.title = "Work · Agent OS";
  const draft = main.querySelector("#home-draft");
  draft.value = sessionStorage.getItem(homeDraftKey) || "";
  if (draft.value) homeComposerOpen = true;
  const composer = main.querySelector("#home-composer");
  const newWork = main.querySelector("#new-work");
  const setComposerOpen = (open, { moveFocus = true } = {}) => {
    homeComposerOpen = open;
    composer.hidden = !open;
    newWork.setAttribute("aria-expanded", String(open));
    newWork.classList.toggle("composer-open", open);
    newWork.querySelector(".new-work-label").textContent = open ? "Close" : "New Work";
    if (open && moveFocus) {
      draft.focus();
      draft.select();
    } else if (!open && moveFocus) {
      newWork.focus();
    }
  };
  setComposerOpen(homeComposerOpen, { moveFocus: false });
  draft.addEventListener("input", () => sessionStorage.setItem(homeDraftKey, draft.value));
  const repository = main.querySelector("#home-repository");
  if (repository?.value) selectedRepositoryRoot = repository.value;
  repository?.addEventListener("change", () => {
    selectedRepositoryRoot = repository.value;
    renderHome(homeItems, "ready", { focus: "home-repository" });
  });
  main.querySelector("#home-composer").addEventListener("submit", async (event) => {
    event.preventDefault();
    const text = draft.value.trim();
    if (!text) {
      draft.focus();
      announcement.textContent = "Describe the work before creating it.";
      return;
    }
    const repositoryRoot = main.querySelector("#home-repository")?.value || "";
    if (!repositoryRoot) {
      announcement.textContent = "Link a repository before creating Work.";
      main.querySelector(".continue-list").innerHTML = `<li class="work-state work-state-error" role="alert"><span><strong>No repository is linked.</strong><small>Work needs a repository boundary.</small></span><a href="/operator">Open Operator</a></li>`;
      return;
    }
    const send = event.currentTarget.querySelector(".send-button");
    send.disabled = true;
    try {
      const detail = normalizeDetail(await createWork({
        text, repository_root: repositoryRoot, csrf: csrfToken(),
      }));
      if (!detail.id) throw new Error("Created Work has no identifier");
      details.set(detail.id, detail);
      homeItems = [normalizeSummary(detail), ...homeItems.filter((item) => item.id !== detail.id)];
      sessionStorage.removeItem(homeDraftKey);
      homeComposerOpen = false;
      returnScroll = window.scrollY;
      restoreExpandedHome = true;
      setRoute(`#/work/${encodeURIComponent(detail.id)}`);
    } catch (error) {
      send.disabled = false;
      announcement.textContent = "Work could not be created. Your draft is still here.";
      const reason = error.payload?.error === "project_forbidden" ? "This repository needs native project enrollment or access. Complete repository setup before retrying." : error.message || "Try again.";
      main.querySelector(".continue-list").innerHTML = `<li class="work-state work-state-error" role="alert"><span><strong>Work could not be created.</strong><small>${escapeHTML(reason)} Your draft is still here.</small></span></li>`;
    }
  });
  newWork.addEventListener("click", () => setComposerOpen(!homeComposerOpen));
  main.querySelectorAll("[data-work-id]").forEach((button) => button.addEventListener("click", () => {
    returnScroll = window.scrollY;
    restoreExpandedHome = true;
    setRoute(`#/work/${encodeURIComponent(button.dataset.workId)}`);
  }));
  main.querySelectorAll("[data-attention-build-id]").forEach((button) => (
    button.addEventListener("click", () => {
      const buildId = button.dataset.attentionBuildId.replace(/^build-/, "");
      if (buildId) setRoute(`#/open/build/${encodeURIComponent(buildId)}`);
    })
  ));
  main.querySelector("#retry-live")?.addEventListener(
    "click", () => loadHome(routeVersion),
  );
  main.querySelector("#retry-repositories")?.addEventListener(
    "click", () => loadHome(routeVersion),
  );
  main.querySelector("#older-work")?.addEventListener("click", loadOlderWork);
  requestAnimationFrame(() => {
    window.scrollTo({ top: scroll, behavior: "instant" });
    const focusTarget = focusWorkId
      ? [...main.querySelectorAll("[data-work-id]")].find(
          (button) => button.dataset.workId === focusWorkId,
        )
      : focus ? main.querySelector(`#${focus}`) : null;
    (focusTarget || (focusWorkId ? main.querySelector("#new-work") : null))
      ?.focus({ preventScroll: true });
  });
}

function renderHome(items = homeItems, state = "ready", options = {}) {
  const repository = main.querySelector("#home-repository");
  if (repository?.value) selectedRepositoryRoot = repository.value;
  main.innerHTML = homeMarkup(items, state);
  bindHome(options);
}

async function loadHome(expectedRouteVersion = routeVersion) {
  homeComposerOpen = Boolean(sessionStorage.getItem(homeDraftKey));
  repositoryState = "loading";
  olderWorkState = "ready";
  homeVisibleCount = CONTINUE_VISIBLE;
  homeNextCursor = null;
  renderHome([], "loading");
  const [workResult, repositoryResult, brainResult] = await Promise.allSettled([
    listWork({ limit: 3 }),
    listRepositories(),
    brainStatus(),
  ]);
  if (expectedRouteVersion !== routeVersion) return;
  homeAutopilot = brainResult.status === "fulfilled"
    ? (brainResult.value?.roles?.operator?.autopilot || null) : null;
  if (repositoryResult.status === "fulfilled") {
    homeRepositories = repositoryChoices(
      Array.isArray(repositoryResult.value) ? repositoryResult.value : [],
    );
    repositoryState = homeRepositories.length ? "ready" : "empty";
    if (!homeRepositories.some(
      (repository) => repository.root === selectedRepositoryRoot,
    )) {
      selectedRepositoryRoot = homeRepositories[0]?.root || "";
    }
  } else {
    homeRepositories = [];
    repositoryState = "error";
  }
  if (workResult.status === "rejected") {
    renderHome([], "error");
    return;
  }
  const page = normalizeList(workResult.value);
  homeItems = page.items;
  homeNextCursor = page.pagination.next_cursor || null;
  renderHome();
  announcement.textContent = `${homeItems.length} Work records loaded.`;
}

async function loadOlderWork() {
  if (olderWorkState === "loading") return;
  if (homeItems.length > homeVisibleCount) {
    const scroll = window.scrollY;
    const firstRevealedId = homeItems[homeVisibleCount]?.id;
    const revealCount = Math.min(
      CONTINUE_VISIBLE, homeItems.length - homeVisibleCount,
    );
    homeVisibleCount = Math.min(
      homeVisibleCount + CONTINUE_VISIBLE, homeItems.length,
    );
    const hasMore = homeItems.length > homeVisibleCount || homeNextCursor;
    renderHome(homeItems, "ready", {
      focus: hasMore ? "older-work" : null,
      focusWorkId: hasMore ? null : firstRevealedId,
      scroll,
    });
    announcement.textContent = `${revealCount} older Work records shown.`;
    return;
  }
  if (!homeNextCursor) return;
  const cursor = homeNextCursor;
  const expectedRouteVersion = routeVersion;
  const scroll = window.scrollY;
  const restoreFocus = document.activeElement?.id === "older-work";
  olderWorkState = "loading";
  renderHome(homeItems, "ready", {
    focus: restoreFocus ? "older-work" : null,
    scroll,
  });
  announcement.textContent = "Loading older Work.";
  try {
    const page = normalizeList(await listWork({ limit: 3, cursor }));
    if (expectedRouteVersion !== routeVersion
        || !["", "#/"].includes(location.hash)) return;
    const known = new Set(homeItems.map((item) => item.id));
    const appended = page.items.filter((item) => !known.has(item.id));
    homeItems = [...homeItems, ...appended];
    homeVisibleCount = Math.min(
      homeVisibleCount + CONTINUE_VISIBLE, homeItems.length,
    );
    homeNextCursor = page.pagination.next_cursor || null;
    olderWorkState = "ready";
    renderHome(homeItems, "ready", {
      focus: restoreFocus
        && (homeItems.length > homeVisibleCount || homeNextCursor)
        ? "older-work" : null,
      focusWorkId: restoreFocus
        && homeVisibleCount >= homeItems.length && !homeNextCursor
        ? appended[0]?.id : null,
      scroll,
    });
    announcement.textContent = page.items.length
      ? `${page.items.length} older Work records loaded.`
      : "All Work is shown.";
  } catch (_error) {
    if (expectedRouteVersion !== routeVersion
        || !["", "#/"].includes(location.hash)) return;
    olderWorkState = "error";
    renderHome(homeItems, "ready", {
      focus: restoreFocus ? "older-work" : null,
      scroll,
    });
    announcement.textContent = "Older Work could not be loaded. Try again.";
  }
}

function workTextKey(value) {
  return String(value || "").trim().replace(/\s+/g, " ").toLowerCase();
}

function isRedundantWorkMetadata(item, section) {
  const heading = workTextKey(section.heading).replaceAll("’", "'");
  const redundantOverview = heading === "what we're working on"
    && workTextKey(section.body) === workTextKey(item.title)
    && !section.items.length;
  const locations = new Set(
    [item.repository, item.repositoryRoot].map(workTextKey).filter(Boolean),
  );
  const redundantLocation = heading === "where"
    && locations.has(workTextKey(section.body))
    && !section.items.length;
  return redundantOverview || redundantLocation;
}

function noteSections(item) {
  const sections = item.sections.length ? item.sections : [
    { heading: "1. What’s happening", body: item.subtitle || "No note content is available.", items: [] },
  ];
  return sections.filter((section) => !isRedundantWorkMetadata(item, section));
}

function suggestionMarkup(suggestions) {
  return suggestions.slice(0, 1).map((suggestion) => `<span class="suggestion-anchor" aria-hidden="true"></span>
    <aside class="suggestion-card" data-suggestion-id="${escapeHTML(suggestion.id)}" aria-label="Contextual suggestion">
      <p class="suggestion-copy">${escapeHTML(suggestion.text)}</p>
      ${suggestion.detail ? `<p class="quiet-copy">${escapeHTML(suggestion.detail)}</p>` : ""}
      <div class="suggestion-actions"><button type="button" data-ask-suggestion="${escapeHTML(suggestion.id)}">Ask</button><button type="button" data-use-suggestion="${escapeHTML(suggestion.id)}">Use</button></div>
    </aside>`).join("");
}

function noteMarkup(item) {
  const sections = noteSections(item);
  const suggestions = item.suggestions || [];
  const accepted = item.accepted_suggestions || [];
  const mode = handoffMode(item);
  const handoff = mode === "build"
    ? {
        copy: `A Build already exists for this Work in ${escapeHTML(item.repository)}.`,
        primary: "Open Build",
      }
    : mode === "plan"
      ? {
          copy: `I’ll start a Build in ${escapeHTML(item.repository)} and bring the result back here.`,
          primary: "Handle it",
        }
      : mode === "autopilot"
        ? {
            copy: `Autopilot is on for ${escapeHTML(item.repository)}. This Work is queued; the Operator will plan, build, review, and merge it. Nothing more to press.`,
            primary: "",
          }
      : {
          copy: "Planning is already underway. Keep working here while Agent OS prepares the next step.",
          primary: "",
        };
  return `<section class="note-shell" aria-labelledby="note-title">
    <nav class="note-breadcrumbs" aria-label="Breadcrumb">
      <button type="button" id="back-to-work">Back to Work</button><span class="slash">/</span>
      <span>${escapeHTML(item.repository)}</span><span class="slash">/</span>
      <span aria-current="page">${escapeHTML(item.title)}</span>
    </nav>
    <div class="work-view-switch" role="group" aria-label="Work view">
      <button type="button" data-work-view="note" aria-pressed="true">Note</button>
      <button type="button" data-work-view="canvas" aria-pressed="false">Canvas</button>
    </div>
    <div class="note-layout"><article class="note-document">
      <h1 class="note-title" id="note-title">${escapeHTML(item.title)}</h1>
      ${item.subtitle ? `<p class="note-subtitle">${escapeHTML(item.subtitle)}</p>` : ""}
      ${!sections.length && suggestions.length ? suggestionMarkup(suggestions) : ""}
      ${sections.map((section, index) => `<section class="note-section" data-section="${index + 1}">
        <h2>${escapeHTML(section.heading)}</h2>
        ${section.body ? `<p>${escapeHTML(section.body)}</p>` : `<ul>${section.items.map((value) => `<li>${escapeHTML(value)}</li>`).join("")}</ul>`}
        ${index === Math.min(1, sections.length - 1) && suggestions.length
          ? suggestionMarkup(suggestions) : ""}
      </section>`).join("")}
      ${accepted.length ? `<section class="note-section accepted-context" aria-labelledby="accepted-context-title">
        <h2 id="accepted-context-title">Accepted context</h2>
        <ul>${accepted.map((suggestion) => `<li>${escapeHTML(suggestion.text)}</li>`).join("")}</ul>
      </section>` : ""}
      <div id="undo-slot"></div>
      <section class="handoff" aria-labelledby="handoff-heading">
        <div><h2 id="handoff-heading">Ready when you are</h2>
        <p>${handoff.copy}</p></div>
        ${mode === "build" ? `<a class="primary" href="#/builds/${encodeURIComponent(buildId(item.related_builds[0]))}">Open Build</a>` : handoff.primary ? `<button class="primary" id="handle-it" type="button">${handoff.primary}</button>` : ""}
        <button class="secondary" id="keep-working" type="button">Keep working</button>
      </section>
      <form class="note-composer" id="note-composer">
        <textarea id="note-question" rows="1" placeholder="Add context or a question…" aria-label="Add context to this Work" aria-describedby="draft-scope"></textarea>
        <span class="composer-scope" id="draft-scope">Revision ${escapeHTML(item.revision.number)}</span>
        <button class="send-button draft-button" type="submit" aria-label="Save context to this Work">Save</button>
      </form>
    </article></div>
  </section>`;
}

function bindNote(item) {
  setActiveNav("work");
  currentWork = item;
  document.title = `${item.title} · Work · Agent OS`;
  const mode = handoffMode(item);
  dialog?.querySelector("dd")?.replaceChildren(document.createTextNode(item.repository));
  if (mode === "plan") configureHandoffDialog(mode, item);
  const question = main.querySelector("#note-question");
  const scopedDraftKey = noteDraftKey(item.id);
  const localDraft = sessionStorage.getItem(scopedDraftKey);
  question.value = localDraft == null ? item.draft : localDraft;
  const scope = main.querySelector("#draft-scope");
  if (localDraft != null && localDraft !== item.draft) {
    scope.textContent = "Unsaved · this tab";
  }
  question.addEventListener("input", () => {
    sessionStorage.setItem(scopedDraftKey, question.value);
    scope.textContent = "Unsaved · this tab";
    question.style.height = "auto";
    question.style.height = `${Math.min(question.scrollHeight, 96)}px`;
  });
  bindViewSwitch(item, "note", question);
  main.querySelector("#back-to-work").addEventListener("click", () => setRoute("#/"));
  main.querySelector("#keep-working").addEventListener("click", () => question.focus());
  main.querySelector("#handle-it")?.addEventListener("click", async (event) => {
    const trigger = event.currentTarget;
    trigger.disabled = true;
    const workId = item.id;
    const lane = workRevisionLane(workId);
    const routeIdentity = captureWorkRevisionRoute(workId);
    let submittedSequence = null;
    try {
      if (question.value !== currentWork.draft) {
        const saving = saveDraft(question.value, { rerender: false });
        submittedSequence = lane.sequence;
        await saving;
      }
      if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
      configureHandoffDialog(mode, currentWork);
      dialog.showModal();
    } catch (error) {
      if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
      const message = error instanceof WorkAPIError && error.status === 409
        ? "This Work changed elsewhere. Your draft remains in this tab; reload before planning."
        : "This Work could not be saved. Planning was not requested.";
      scope.textContent = "Unsaved · this tab";
      showNoteStatus(message);
      announcement.textContent = message;
    } finally {
      trigger.disabled = false;
    }
  });
  main.querySelectorAll("[data-ask-suggestion]").forEach((button) => button.addEventListener("click", () => {
    const suggestion = item.suggestions.find(
      (candidate) => candidate.id === button.dataset.askSuggestion,
    );
    if (!suggestion) return;
    const questionText = suggestion.question
      || `How should this Work account for: ${suggestion.text}`;
    question.value = [question.value.trim(), questionText]
      .filter(Boolean).join("\n\n");
    question.dispatchEvent(new Event("input"));
    question.focus();
    announcement.textContent = "Question added to your unsaved draft.";
  }));
  main.querySelectorAll("[data-use-suggestion]").forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      const result = await acceptSuggestion(
        item.id,
        button.dataset.useSuggestion,
        currentWork.revision.digest,
        csrfToken(),
      );
      const updated = normalizeDetail(result.work || result);
      details.set(updated.id, updated);
      currentWork = updated;
      priorSuggestionState = {
        workId: updated.id,
        revisionDigest: updated.revision.digest,
      };
      renderNote(updated, { focus: "undo-suggestion", preserveScroll: true });
      announcement.textContent = "Suggestion added to this Work.";
    } catch (error) {
      button.disabled = false;
      const message = error instanceof WorkAPIError && error.status === 409
        ? "This Work changed elsewhere. Reload it before using the suggestion."
        : "The suggestion could not be added. Your Work is unchanged.";
      showNoteStatus(message);
      announcement.textContent = message;
    }
  }));
  main.querySelector("#note-composer").addEventListener("submit", async (event) => {
    event.preventDefault();
    const button = event.currentTarget.querySelector("button");
    button.disabled = true;
    const workId = item.id;
    const lane = workRevisionLane(workId);
    const routeIdentity = captureWorkRevisionRoute(workId);
    const priorSequence = lane.sequence;
    let submittedSequence = null;
    try {
      const saving = saveDraft(question.value, {
        rerender: true, focus: "note-question",
      });
      if (lane.sequence > priorSequence) submittedSequence = lane.sequence;
      await saving;
      if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
      announcement.textContent = "Saved with this Work.";
    } catch (error) {
      if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
      button.disabled = false;
      scope.textContent = "Unsaved · this tab";
      const message = error instanceof WorkAPIError && error.status === 409
        ? "This Work changed elsewhere. Your draft remains in this tab; reload to reconcile it."
        : "This draft could not be saved. It remains in this tab.";
      showNoteStatus(message);
      announcement.textContent = message;
    }
  });
  if (item.undo_available || (
      priorSuggestionState?.workId === item.id
      && priorSuggestionState.revisionDigest === item.revision.digest
  )) {
    main.querySelector("#undo-slot").innerHTML = `<div class="undo-bar" role="status"><span>Suggestion added to this Work.</span><button type="button" id="undo-suggestion">Undo suggestion</button></div>`;
    main.querySelector("#undo-suggestion").addEventListener("click", async (event) => {
      event.currentTarget.disabled = true;
      try {
        const result = await undoWork(
          item.id, currentWork.revision.digest, csrfToken(),
        );
        const updated = normalizeDetail(result.work || result);
        details.set(updated.id, updated);
        currentWork = updated;
        priorSuggestionState = null;
        renderNote(updated, { focus: "note-question", preserveScroll: true });
        announcement.textContent = "Suggestion removed from this Work.";
      } catch (error) {
        event.currentTarget.disabled = false;
        const message = error instanceof WorkAPIError && error.status === 409
          ? "This Work changed elsewhere. Reload it before undoing the suggestion."
          : "The suggestion could not be removed. Reload this Work and try again.";
        showNoteStatus(message);
        announcement.textContent = message;
      }
    });
  }
}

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

function canvasMarkup(item) {
  const state = canvasState(item, "canvas");
  const position = new Map(state.items.map((row) => [row.id, row]));
  const sections = item.sections.length ? [...item.sections] : [
    { heading: "What we’re working on", body: item.subtitle, items: [] },
  ];
  if (item.accepted_suggestions?.length) {
    sections.push({
      heading: "Accepted context",
      body: "",
      items: item.accepted_suggestions.map((suggestion) => suggestion.text),
    });
  }
  const cards = sections.map((section, index) => ({ section, index }))
    .filter(({ section }) => !isRedundantWorkMetadata(item, section))
    .map(({ section, index }) => {
      const id = `section-${index}`;
      const saved = position.get(id) || {
        x: (index % 2) * 340, y: Math.floor(index / 2) * 220,
      };
      const copy = section.body || section.items.join("\n");
      return `<article class="canvas-item" tabindex="0" data-canvas-id="${id}"
        style="--canvas-x:${saved.x}px;--canvas-y:${saved.y}px"
        aria-label="${escapeHTML(section.heading)}">
        <h2>${escapeHTML(section.heading)}</h2><p>${escapeHTML(copy)}</p>
      </article>`;
    }).join("");
  return `<section class="note-shell canvas-shell" aria-labelledby="canvas-title">
    <nav class="note-breadcrumbs" aria-label="Breadcrumb">
      <button type="button" id="back-to-work">Back to Work</button><span class="slash">/</span>
      <span>${escapeHTML(item.repository)}</span><span class="slash">/</span>
      <span aria-current="page">${escapeHTML(item.title)}</span>
    </nav>
    <div class="work-view-switch" role="group" aria-label="Work view">
      <button type="button" data-work-view="note" aria-pressed="false">Note</button>
      <button type="button" data-work-view="canvas" aria-pressed="true">Canvas</button>
    </div>
    <header class="canvas-header"><div><p>Canvas</p><h1 id="canvas-title">${escapeHTML(item.title)}</h1></div>
      <span id="canvas-save-state" role="status">Revision ${escapeHTML(item.revision.number)}</span></header>
    <div class="work-canvas" aria-label="Canvas items">${cards}</div>
    <p class="canvas-help canvas-help-wide">Select an item and use the arrow keys to arrange it. Hold Shift for larger steps.</p>
    <p class="canvas-help canvas-help-compact">Cards are shown in reading order. Arrange this Canvas on a larger screen.</p>
    ${visualHistoryMarkup()}
  </section>`;
}

function workIsReadOnly(item) {
  return !String(item?.id || "").startsWith("idea-")
    || Boolean(item?.readOnly)
    || item?.status === "planning"
    || Boolean(item?.related_builds?.length);
}

function showReadOnlyWorkView(item, view, scroll) {
  item.readOnly = true;
  if (currentWork?.id === item.id) currentWork.readOnly = true;
  if (view === "canvas") renderCanvas(currentWork, { scroll });
  else renderNote(currentWork, { preserveScroll: true });
  const message = "This Work is read-only, so the view is not saved with it.";
  showNoteStatus(message);
  announcement.textContent = message;
}

function bindViewSwitch(item, activeView, draftField = null) {
  main.querySelectorAll("[data-work-view]").forEach((button) => {
    button.addEventListener("click", async () => {
      const view = button.dataset.workView;
      if (view === activeView) return;
      const selection = draftField ? {
        start: draftField.selectionStart, end: draftField.selectionEnd,
      } : null;
      const scroll = window.scrollY;
      const workId = item.id;
      const routeIdentity = captureWorkRevisionRoute(workId);
      if (draftField) {
        sessionStorage.setItem(noteDraftKey(item.id), draftField.value);
      }
      if (workIsReadOnly(item)) {
        if (!workRevisionRouteMatches(routeIdentity)) return;
        showReadOnlyWorkView(item, view, scroll);
        return;
      }
      const lane = workRevisionLane(workId);
      let submittedSequence = null;
      try {
        const saving = saveCanvas({ view, items: [] }, false);
        submittedSequence = lane.sequence;
        await saving;
        if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
        if (view === "canvas") renderCanvas(currentWork, { scroll });
        else {
          renderNote(currentWork, { preserveScroll: true });
          const restored = main.querySelector("#note-question");
          if (selection && restored) {
            restored.focus({ preventScroll: true });
            restored.setSelectionRange(selection.start, selection.end);
          } else {
            main.querySelector('[data-work-view="note"]')
              ?.focus({ preventScroll: true });
          }
        }
        announcement.textContent = `${view === "canvas" ? "Canvas" : "Note"} view saved with this Work.`;
      } catch (error) {
        if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
        if (error instanceof WorkAPIError
            && error.payload?.error === "work.read_only") {
          showReadOnlyWorkView(item, view, scroll);
          return;
        }
        const message = error instanceof WorkAPIError && error.status === 409
          ? "This Work changed elsewhere. Your draft remains in this tab; reload to switch views."
          : "The view could not be saved. Your draft remains in this tab.";
        showNoteStatus(message);
        announcement.textContent = message;
      }
    });
  });
}

// One tab-local lane per Work. Canvas and draft mutations share it so a
// Work has at most one revision request in flight; different Works proceed
// independently. Queued card moves coalesce by id onto the last confirmed
// canvas instead of replacing it with an older whole-snapshot. A 409
// refreshes once, reapplies the queued intent, and retries once. Response
// DOM updates apply only when the mutation sequence and route still match
// the visible Work — an accepted write may finish after navigation.
const workRevisionLanes = new Map();

function workRevisionLane(workId) {
  const id = String(workId || "");
  let lane = workRevisionLanes.get(id);
  if (!lane) {
    lane = {
      workId: id,
      inFlight: false,
      sequence: 0,
      appliedSequence: 0,
      confirmed: null,
      pendingCanvas: null,
      failedCanvas: null,
      pendingDraft: null,
      activeDraft: null,
      pendingOrder: [],
    };
    workRevisionLanes.set(id, lane);
  }
  return lane;
}

function captureWorkRevisionRoute(workId) {
  return {
    workId: String(workId || ""),
    view: activeWorkView,
    routeVersion,
  };
}

function workRevisionRouteMatches(identity) {
  return identity.routeVersion === routeVersion
    && identity.view === activeWorkView
    && identity.workId === String(currentWork?.id || "");
}

function observeWorkRevision(item) {
  if (!item?.id) return;
  const lane = workRevisionLane(item.id);
  if (lane.inFlight || lane.pendingOrder.length) return;
  lane.confirmed = item;
}

function seedConfirmedWork(lane, workId) {
  if (lane.confirmed) return;
  if (currentWork?.id === workId) lane.confirmed = currentWork;
  else if (details.has(workId)) lane.confirmed = details.get(workId);
}

function rememberConfirmedWork(lane, item) {
  if (!item?.id) return;
  const existing = lane.confirmed;
  if (existing
      && Number(existing.revision.number) > Number(item.revision.number)) {
    return;
  }
  lane.confirmed = item;
  details.set(item.id, item);
  if (currentWork?.id === item.id
      && Number(currentWork.revision.number || 0)
        <= Number(item.revision.number || 0)) {
    currentWork = item;
  }
}

function revisionFromResponse(result) {
  return normalizeDetail(result.work || result);
}

function foldCanvasPending(target, extra) {
  if (!extra) return;
  if (extra.view != null) target.view = extra.view;
  extra.itemsById.forEach((pos, id) => target.itemsById.set(id, pos));
  target.waiters.push(...extra.waiters);
  if ((extra.sequence || 0) >= (target.sequence || 0)) {
    target.sequence = extra.sequence;
    target.routeIdentity = extra.routeIdentity;
    if (extra.apply) target.apply = extra.apply;
  }
}

function retainFailedCanvasIntent(lane, pending) {
  const retained = {
    kind: "canvas",
    view: pending.view,
    itemsById: new Map(pending.itemsById),
    waiters: [],
    apply: null,
    sequence: pending.sequence,
    routeIdentity: pending.routeIdentity,
  };
  const queued = lane.pendingCanvas;
  lane.pendingCanvas = null;
  const index = lane.pendingOrder.indexOf("canvas");
  if (index >= 0) lane.pendingOrder.splice(index, 1);
  const queuedWaiters = [...(queued?.waiters || [])];
  if (queued) {
    queued.waiters = [];
    foldCanvasPending(retained, queued);
  }
  lane.failedCanvas = retained;
  return queuedWaiters;
}

function buildCanvasPayload(confirmed, pending) {
  const base = canvasState(confirmed, pending.view || null);
  const itemsById = new Map(base.items.map((row) => [row.id, { ...row }]));
  pending.itemsById.forEach((pos, id) => {
    itemsById.set(id, { id, x: pos.x, y: pos.y });
  });
  return {
    view: pending.view || base.view,
    items: [...itemsById.values()],
  };
}

function takeQueuedCanvasIntent(lane, pending) {
  if (lane.pendingCanvas) {
    const extra = lane.pendingCanvas;
    lane.pendingCanvas = null;
    const index = lane.pendingOrder.indexOf("canvas");
    if (index >= 0) lane.pendingOrder.splice(index, 1);
    foldCanvasPending(pending, extra);
  }
  return buildCanvasPayload(lane.confirmed, pending);
}

function takeQueuedDraftIntent(lane, pending) {
  if (lane.pendingDraft) {
    const extra = lane.pendingDraft;
    lane.pendingDraft = null;
    const index = lane.pendingOrder.indexOf("draft");
    if (index >= 0) lane.pendingOrder.splice(index, 1);
    pending.value = extra.value;
    pending.waiters.push(...extra.waiters);
    pending.sequence = extra.sequence;
    pending.routeIdentity = extra.routeIdentity;
    if (extra.apply) pending.apply = extra.apply;
  }
  return pending.value;
}

function applyWorkRevisionResult(lane, pending, updated) {
  rememberConfirmedWork(lane, updated);
  if (pending.sequence < lane.sequence
      || pending.sequence < lane.appliedSequence) return;
  if (!workRevisionRouteMatches(pending.routeIdentity)) return;
  lane.appliedSequence = pending.sequence;
  if (typeof pending.apply === "function") pending.apply(updated);
}

function workRevisionSequenceMatches(lane, sequence) {
  return lane.sequence === sequence;
}

function workRevisionResponseMatches(lane, sequence, routeIdentity) {
  return workRevisionRouteMatches(routeIdentity)
    && (sequence == null || workRevisionSequenceMatches(lane, sequence));
}

async function writeWorkRevision(lane, buildBody) {
  const write = () => reviseWork(lane.workId, {
    ...buildBody(),
    base_revision_digest: lane.confirmed.revision.digest,
    csrf: csrfToken(),
  });
  try {
    return revisionFromResponse(await write());
  } catch (error) {
    if (!(error instanceof WorkAPIError) || error.status !== 409) throw error;
    if (error.payload?.error === "work.read_only") throw error;
    const fresh = normalizeDetail(await getWork(lane.workId));
    rememberConfirmedWork(lane, fresh);
    return revisionFromResponse(await write());
  }
}

function enqueueCanvasRevision(workId, { view, items, apply } = {}) {
  const lane = workRevisionLane(workId);
  seedConfirmedWork(lane, workId);
  return new Promise((resolve, reject) => {
    if (!lane.pendingCanvas) {
      lane.pendingCanvas = lane.failedCanvas || {
        kind: "canvas",
        view: null,
        itemsById: new Map(),
        waiters: [],
        apply: null,
        sequence: 0,
        routeIdentity: captureWorkRevisionRoute(workId),
      };
      lane.failedCanvas = null;
      lane.pendingOrder.push("canvas");
    }
    const pending = lane.pendingCanvas;
    if (view != null) pending.view = view;
    if (Array.isArray(items)) {
      items.forEach((row) => {
        if (!row || row.id == null) return;
        pending.itemsById.set(String(row.id), {
          id: String(row.id),
          x: Number(row.x) || 0,
          y: Number(row.y) || 0,
        });
      });
    }
    pending.waiters.push({ resolve, reject });
    pending.sequence = ++lane.sequence;
    pending.routeIdentity = captureWorkRevisionRoute(workId);
    if (apply) pending.apply = apply;
    pumpWorkRevisionLane(lane);
  });
}

function enqueueDraftRevision(workId, { value, apply } = {}) {
  const lane = workRevisionLane(workId);
  seedConfirmedWork(lane, workId);
  return new Promise((resolve, reject) => {
    if (!lane.pendingDraft) lane.pendingOrder.push("draft");
    const previous = lane.pendingDraft;
    lane.pendingDraft = {
      kind: "draft",
      value: String(value),
      waiters: [...(previous?.waiters || []), { resolve, reject }],
      apply: apply || previous?.apply || null,
      sequence: ++lane.sequence,
      routeIdentity: captureWorkRevisionRoute(workId),
    };
    pumpWorkRevisionLane(lane);
  });
}

async function commitCanvasRevision(lane) {
  const pending = lane.pendingCanvas;
  lane.pendingCanvas = null;
  if (!pending) return;
  try {
    const updated = await writeWorkRevision(lane, () => ({
      content: { canvas: takeQueuedCanvasIntent(lane, pending) },
    }));
    applyWorkRevisionResult(lane, pending, updated);
    pending.waiters.forEach((waiter) => waiter.resolve(updated));
  } catch (error) {
    const queuedWaiters = retainFailedCanvasIntent(lane, pending);
    [...pending.waiters, ...queuedWaiters]
      .forEach((waiter) => waiter.reject(error));
  }
}

async function commitDraftRevision(lane) {
  const pending = lane.pendingDraft;
  lane.pendingDraft = null;
  if (!pending) return;
  lane.activeDraft = pending;
  try {
    const updated = await writeWorkRevision(lane, () => ({
      draft: takeQueuedDraftIntent(lane, pending),
    }));
    priorSuggestionState = null;
    const draftKey = noteDraftKey(updated.id);
    if (!lane.pendingDraft
        && sessionStorage.getItem(draftKey) === pending.value) {
      sessionStorage.removeItem(draftKey);
    }
    applyWorkRevisionResult(lane, pending, updated);
    pending.waiters.forEach((waiter) => waiter.resolve(updated));
  } catch (error) {
    pending.waiters.forEach((waiter) => waiter.reject(error));
  } finally {
    lane.activeDraft = null;
  }
}

async function pumpWorkRevisionLane(lane) {
  if (lane.inFlight) return;
  lane.inFlight = true;
  try {
    while (lane.pendingOrder.length) {
      const kind = lane.pendingOrder.shift();
      if (kind === "canvas") await commitCanvasRevision(lane);
      else if (kind === "draft") await commitDraftRevision(lane);
    }
  } finally {
    lane.inFlight = false;
    if (lane.pendingOrder.length) pumpWorkRevisionLane(lane);
  }
}

async function saveCanvas(canvas, rerender = true) {
  return enqueueCanvasRevision(currentWork.id, {
    view: canvas.view,
    items: canvas.items,
    apply: rerender ? (updated) => renderCanvas(updated) : null,
  });
}

async function saveDraft(value, {
  rerender = true,
  focus = null,
} = {}) {
  const workId = currentWork.id;
  const lane = workRevisionLane(workId);
  seedConfirmedWork(lane, workId);
  const draft = String(value);
  const baseline = lane.confirmed || currentWork;
  if (draft === baseline.draft && !lane.pendingDraft && !lane.activeDraft) {
    sessionStorage.removeItem(noteDraftKey(workId));
    return baseline;
  }
  return enqueueDraftRevision(workId, {
    value: draft,
    apply: (updated) => {
      if (rerender) {
        renderNote(updated, { focus, preserveScroll: true });
      } else {
        const scope = main.querySelector("#draft-scope");
        if (scope) scope.textContent = `Revision ${updated.revision.number}`;
      }
    },
  });
}

function bindCanvas(item, focusId = null) {
  setActiveNav("work");
  currentWork = item;
  document.title = `${item.title} · Canvas · Agent OS`;
  main.querySelector("#back-to-work").addEventListener("click", () => setRoute("#/"));
  bindViewSwitch(item, "canvas");
  void bindVisualHistory({
    root: main,
    work: {
      id: item.id,
      title: item.title,
      repositoryRoot: item.repositoryRoot,
    },
    csrf: csrfToken(),
    announce: (message) => { announcement.textContent = message; },
    openBuild: (missionId) => {
      if (missionId) setRoute(`#/builds/${encodeURIComponent(missionId)}`);
    },
  });
  main.querySelectorAll("[data-canvas-id]").forEach((card) => {
    card.addEventListener("keydown", async (event) => {
      if (window.matchMedia("(max-width: 720px)").matches) return;
      const offsets = {
        ArrowLeft: [-1, 0], ArrowRight: [1, 0],
        ArrowUp: [0, -1], ArrowDown: [0, 1],
      };
      if (!offsets[event.key]) return;
      event.preventDefault();
      const step = event.shiftKey ? 40 : 10;
      const [dx, dy] = offsets[event.key];
      const x = Math.max(0, (parseInt(card.style.getPropertyValue("--canvas-x"), 10) || 0) + dx * step);
      const y = Math.max(0, (parseInt(card.style.getPropertyValue("--canvas-y"), 10) || 0) + dy * step);
      card.style.setProperty("--canvas-x", `${x}px`);
      card.style.setProperty("--canvas-y", `${y}px`);
      const workId = currentWork.id;
      const lane = workRevisionLane(workId);
      const submittedSequence = lane.sequence + 1;
      const routeIdentity = captureWorkRevisionRoute(workId);
      const saveState = main.querySelector("#canvas-save-state");
      if (saveState) saveState.textContent = "Saving position…";
      try {
        const updated = await saveCanvas({
          view: "canvas",
          items: [{ id: card.dataset.canvasId, x, y }],
        }, false);
        if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
        const slot = main.querySelector("#canvas-save-state");
        if (slot) slot.textContent = `Revision ${updated.revision.number}`;
        card.focus({ preventScroll: true });
      } catch (error) {
        if (!workRevisionResponseMatches(lane, submittedSequence, routeIdentity)) return;
        const slot = main.querySelector("#canvas-save-state");
        if (slot) {
          slot.textContent = error instanceof WorkAPIError && error.status === 409
            ? "Changed elsewhere — reload to arrange"
            : "Position not saved — try again";
        }
      }
    });
  });
  const focusTarget = focusId
    ? main.querySelector(`[data-canvas-id="${focusId}"]`)
    : main.querySelector('[data-work-view="canvas"]');
  focusTarget?.focus({ preventScroll: true });
}

function renderCanvas(item, { scroll = 0, focusId = null } = {}) {
  activeWorkView = "canvas";
  main.innerHTML = canvasMarkup(item);
  bindCanvas(item, focusId);
  window.scrollTo({ top: scroll, behavior: "instant" });
}

function renderNote(item, {
  focus = null,
  preserveScroll = false,
} = {}) {
  activeWorkView = "note";
  const scroll = preserveScroll ? window.scrollY : 0;
  main.innerHTML = noteMarkup(item);
  mountWorkReferences(main,item);
  bindNote(item);
  window.scrollTo({ top: scroll, behavior: "instant" });
  if (focus) main.querySelector(`#${focus}`)?.focus();
}

function handoffMode(item) {
  if (Array.isArray(item.related_builds) && item.related_builds.length) return "build";
  if (item.source_ref?.kind !== "idea") return "none";
  return autopilotFor(item.repositoryRoot) ? "autopilot" : "plan";
}

function configureHandoffDialog(mode, item) {
  dialog.querySelector("#handoff-eyebrow").textContent = "Build handoff";
  dialog.querySelector("#handoff-title").textContent = "Ready to plan this Build?";
  dialog.querySelector("#handoff-copy").textContent = `Planning will use Work revision ${item.revision.number}, including its saved draft and accepted context.`;
  dialog.querySelector("#handoff-source").textContent = `${item.revision.number} · ${item.revision.digest.slice(0, 10)}`;
  dialog.querySelector("#handoff-context").textContent = item.accepted_suggestions.length
    ? `${item.accepted_suggestions.length} accepted`
    : "None";
  dialog.querySelector("#handoff-next").textContent = "Planning";
  dialog.querySelector("#confirm-handoff").textContent = "Start planning";
}

function buildStateClass(activityLabel) {
  return String(activityLabel || "").toLowerCase().replaceAll(" ", "-").replace("’", "");
}

function buildListMarkup(items, state = "ready", { paginate = true, reviewLoad = true } = {}) {
  let rows = "";
  if (state === "loading") {
    rows = `<li class="work-state" role="status"><span><strong>Loading Builds…</strong><small>Reading recent changes.</small></span></li>`;
  } else if (state === "error") {
    rows = `<li class="work-state work-state-error" role="alert"><span><strong>Builds could not be loaded.</strong><small>Try again in a moment.</small></span><button type="button" id="retry-builds">Try again</button></li>`;
  } else if (!items.length) {
    rows = `<li class="work-state" role="status"><span><strong>No Builds yet</strong><small>Builds started from Work will appear here.</small></span></li>`;
  } else {
    rows = items.map((build) => `<li><button class="work-row build-row" type="button" data-build-id="${escapeHTML(build.id)}">
      <span class="build-state-dot state-${escapeHTML(buildStateClass(build.activityLabel))}" aria-hidden="true"></span>
      <span><strong>${escapeHTML(build.title)}</strong><small>${escapeHTML(build.repositoryLabel)}</small></span>
      <span class="build-row-meta">${build.lineage ? `<span class="build-lineage-badge">${escapeHTML(lineageBadgeCopy(build.lineage))}</span>` : ""}<span class="build-state state-text-${escapeHTML(buildStateClass(build.activityLabel))}${build.needs_you ? " needs-you" : ""}">${escapeHTML(build.activityLabel)}</span><span class="work-age">${escapeHTML(build.age)}</span></span>
    </button>${buildLineageMarkup(build, buildStateClass)}</li>`).join("");
  }
  let olderBuilds = "";
  if (paginate && state === "ready" && (buildNextCursor || olderBuildsState !== "ready")) {
    const disabled = olderBuildsState === "loading" ? " disabled" : "";
    const label = olderBuildsState === "loading"
      ? "Loading older Builds…"
      : olderBuildsState === "error"
        ? "Try again loading older Builds" : "Load older Builds";
    const status = olderBuildsState === "error"
      ? '<span role="alert">Older Builds could not be loaded. Try again.</span>'
      : olderBuildsState === "loading"
        ? '<span role="status">Loading older Builds…</span>' : "";
    olderBuilds = `<div class="work-pagination">${status}<button class="new-work" id="older-builds" type="button"${disabled}>${label}</button></div>`;
  }
  return `<section class="home-shell builds-shell" aria-labelledby="builds-title">
    <h1 class="page-title" id="builds-title">Builds</h1>
    <p class="section-intro">Changes Agent OS is carrying forward from your Work.</p>
    ${reviewLoad ? reviewLoadSection : ""}
    <ul class="continue-list builds-list">${rows}</ul>
    ${olderBuilds}
  </section>`;
}

const BUILD_RECOVERY_ACTIONS = {
  retry_run: {
    label: "Retry Build",
    pending: "Retrying Build…",
    success: "The Build is retrying.",
    failure: "The Build could not be retried. Try again.",
  },
  retry_pipeline: {
    label: "Resume verification",
    pending: "Resuming verification…",
    success: "Verification is resuming.",
    failure: "Verification could not resume. Try again.",
  },
  retry_delivery: {
    label: "Retry delivery",
    pending: "Retrying delivery…",
    success: "Delivery is retrying.",
    failure: "Delivery could not be retried. Try again.",
  },
};

function buildReviewSection() {
  return `<section class="build-section build-review" id="build-review" aria-labelledby="review-title">
    <h2 id="review-title">Review</h2><p id="review-status" role="status"></p>
    <div id="review-diff"></div><div id="review-drafts"></div><div id="review-threads"></div>
  </section>`;
}

function buildStageDuration(value) {
  const seconds = Number(value);
  if (!Number.isFinite(seconds) || seconds < 0) return "Not enough evidence";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(1)}h`;
  return `${(seconds / 86400).toFixed(1)}d`;
}

function stageProgressMarkup(progress) {
  if (!progress || typeof progress !== "object") return "";
  const labels = {
    APPROVED: "Waiting to start",
    RUNNING: "Building",
    VERIFYING: "Checking",
    REVIEWING: "Reviewing",
    DRAFT_READY: "Delivering",
  };
  const historical = progress.historical || {};
  const sampleSize = Number(historical.sample_size);
  if (!Number.isFinite(sampleSize) || sampleSize <= 0) return "";
  const label = labels[String(progress.stage || "").toUpperCase()] || "Current stage";
  return `<div class="build-stage-progress" role="status" aria-label="${escapeHTML(label)} duration reference">
    <strong>${escapeHTML(label)} for ${escapeHTML(buildStageDuration(progress.elapsed_seconds))}</strong>
    <span>Usually ${escapeHTML(buildStageDuration(historical.p50_seconds))} · long tail ${escapeHTML(buildStageDuration(historical.p90_seconds))} · ${escapeHTML(sampleSize)} past Builds</span>
  </div>`;
}

function buildDetailMarkup(build, { targetDecisionId = null } = {}) {
  const action = build.current_action;
  const actionDecisionId = action?.decision_id || "";
  const openMatchesTarget = Boolean(
    targetDecisionId && actionDecisionId && actionDecisionId === targetDecisionId,
  );
  // Linked decision is no longer this Build's open current_action.
  const targetResolved = Boolean(
    targetDecisionId && (!action || actionDecisionId !== targetDecisionId),
  );
  const resultActionHref = (
    build.result_action?.kind === "open_delivered_change"
      ? externalActionHref(build.result_action.url)
      : ""
  );
  const resultAction = resultActionHref ? build.result_action : null;
  const approvalUnavailable = Boolean(
    (action?.options || []).includes("approve")
    && build.approval_specification?.complete !== true,
  );
  const canRevise = Boolean(
    build.planning_conversation_id
    && (action?.options || []).includes("revise"),
  );
  const sourceTitle = build.source_work?.id ? build.source_work.title || "Source Work" : "No source Work recorded";
  const fullGoal = build.goal || build.title;
  const sourceAvailable = build.source_work?.id && build.source_work.available !== false;
  const startReady = build.start_ready === true;
  const startWaiting = build.start_waiting === true;
  const recoveryActionName = build.recovery?.action;
  const recoveryAction = Object.hasOwn(BUILD_RECOVERY_ACTIONS, recoveryActionName)
    ? BUILD_RECOVERY_ACTIONS[recoveryActionName]
    : null;
  const recovery = startReady || startWaiting || recoveryAction || build.recovery?.reason || build.recovery?.hint || build.recovery?.explanation;
  const blockedExplanation = !startReady && !startWaiting && build.recovery?.explanation
    ? renderBlockedExplanation(build, BUILD_RECOVERY_ACTIONS)
    : "";
  // Name the step on the heading so the What happened panel can point at it.
  const recoveryStep = recoveryAction?.label
    || build.message?.recovery?.next_action?.label
    || build.recovery?.explanation?.next_action?.label;
  const recoveryTitle = recoveryStep ? `Recovery: ${recoveryStep}` : "Recovery: no step recorded";
  const resolvedNotice = targetResolved
    ? `<section class="build-section build-action-resolved" id="decision-target" aria-labelledby="decision-resolved-title" role="status">
      <p class="eyebrow">Already resolved</p>
      <h2 id="decision-resolved-title">This decision was already answered</h2>
      <p>The linked decision is no longer open on this Build. It was answered or superseded after the notification was sent.</p>
      ${action ? `<p class="quiet-copy">A different decision is open below.</p>` : `<p class="quiet-copy">No decision is waiting on this Build right now.</p>`}
    </section>`
    : "";
  const actionSection = action
    ? `<section class="build-section build-action${openMatchesTarget ? " deeplinked" : ""}" ${openMatchesTarget ? 'id="decision-target" ' : ""}data-decision-id="${escapeHTML(actionDecisionId)}" aria-labelledby="current-action"><p class="eyebrow">Needs you</p><h2 id="current-action">${(action.options || []).includes("approve") ? "Review the Build specification" : escapeHTML(action.title || "Your direction is needed")}</h2>
      ${(action.options || []).includes("approve") ? `<p class="approval-outcome">${escapeHTML(build.approval_specification?.outcome || "Approve this exact specification to make the Build ready to start.")}</p>` : action.question ? `<p>${escapeHTML(action.question)}</p>` : ""}${action.why_now && !(action.options || []).includes("approve") ? `<p class="quiet-copy">${escapeHTML(action.why_now)}</p>` : ""}
      <p class="decision-instruction">${(action.options || []).includes("approve") ? "Review the exact specification before approving. Approval records your decision, then execution starts immediately." : "Choose one. Your answer is recorded immediately."}</p>
      ${(action.options || []).includes("approve") ? renderApprovalSpecification(build.approval_specification, build.proof) : ""}
      <div class="decision-options">${(action.options || []).map((choice) => {
        const disabled = choice === "approve" && approvalUnavailable;
        const label = action.option_labels?.[choice] || (choice === "approve"
          ? (disabled ? "Approval unavailable" : "Approve and start Build")
          : choice === "revise" ? "Request changes"
            : choice === "discard" ? "Discard Build"
              : choice === "resume" ? "Resume once"
                : choice === "defer" ? "Keep paused" : choice);
        return `<button type="button" data-decision-choice="${escapeHTML(choice)}"${disabled ? " disabled aria-disabled=\"true\"" : ""}><span><strong>${escapeHTML(label)}</strong>${action.option_effects?.[choice] && choice !== "approve" ? `<small>${escapeHTML(action.option_effects[choice])}</small>` : choice === "approve" ? (disabled ? "<small>Revise or discard this incomplete specification</small>" : "<small>Record approval, then start this exact specification</small>") : ""}</span><span class="decision-commit" aria-hidden="true">Choose</span></button>`;
      }).join("")}</div>
      ${canRevise ? `<div class="planning-answer" id="build-revision" hidden><label for="build-revision-answer">What should change?</label><textarea id="build-revision-answer" rows="6" placeholder="Describe the correction Agent OS should make…"></textarea><button class="planning-action" type="button" id="submit-build-revision">Send revision</button><p id="build-revision-error" role="alert"></p></div>` : ""}
    </section>`
    : "";
  return `<section class="build-detail" aria-labelledby="build-title">
    <nav class="note-breadcrumbs" aria-label="Breadcrumb"><button type="button" id="back-to-builds">Back to Builds</button><span class="slash">/</span><span aria-current="page" title="${escapeHTML(build.title)}">${escapeHTML(buildDisplayTitle(build.title))}</span></nav>
    <header class="build-heading">
      <p class="build-state-line"><span class="build-state state-text-${escapeHTML(build.activityLabel.toLowerCase().replaceAll(" ", "-").replace("’", ""))}${build.needs_you ? " needs-you" : ""}">${escapeHTML(build.activityLabel)}</span></p>
      <h1 class="note-title" id="build-title" title="${escapeHTML(fullGoal)}" aria-label="${escapeHTML(fullGoal)}">${escapeHTML(buildDisplayTitle(build.title))}</h1>
      ${buildDisplayTitle(build.title) !== fullGoal ? `<details class="build-request"><summary>Full Build goal</summary><p>${escapeHTML(fullGoal)}</p></details>` : ""}
      <p class="note-subtitle">${escapeHTML(build.recovery?.explanation?.what_happened || build.recovery?.reason || build.state_detail || "Agent OS is carrying this Build forward.")}</p>
      ${stageProgressMarkup(build.stage_progress)}
      ${resultAction ? `<p class="build-result-action"><a class="planning-action" href="${escapeHTML(resultActionHref)}" target="_blank" rel="noopener noreferrer">${escapeHTML(resultAction.label || "Open delivered change")}</a></p>` : ""}
    </header>
    <p id="build-decision-error" role="alert"></p>
    ${renderBuildResult(build)}
    <section class="build-section" aria-labelledby="build-next-action"><h2 id="build-next-action">Next action</h2>
      <p>${escapeHTML(action ? "Your decision is needed below." : build.delivery_action?.action ? build.delivery_action.description || build.delivery_action.label : recovery ? (blockedExplanation ? build.recovery.explanation.next_action?.label : build.recovery.reason) || build.message?.recovery?.text || recoveryTitle : build.intent_trace?.owner_acceptance?.eligible ? "Review the result and record owner acceptance below." : build.intent_trace?.verification_followup ? build.intent_trace.verification_followup.description : build.state_detail || "No action is needed from you right now.")}</p>
    </section>
    ${renderBuildMessage(build.message)}
    ${resolvedNotice}${actionSection}
    ${build.delivery_action ? `<section class="build-section"><h2>Delivery</h2><p>Requested endpoint: ${escapeHTML(build.delivery_action.endpoint)}</p><p>${escapeHTML(build.delivery_action.reason || (build.delivery_action.action ? build.delivery_action.description : build.delivery_action.remaining?.length ? "Delivery is still required." : "No delivery step remains."))}</p>${build.delivery_action.action ? `<button type="button" class="planning-action" id="deliver-build">${escapeHTML(build.delivery_action.label)}</button>` : ""}<p role="alert" id="deliver-build-error"></p></section>` : ""}
    ${recovery ? `<section class="build-section build-recovery" aria-labelledby="recovery-title"><h2 id="recovery-title">${startReady ? "Approved — ready to start" : startWaiting ? "Approved — waiting to start" : escapeHTML(recoveryTitle)}</h2>${startReady ? '<p>Your approval is recorded. Start this Build without approving it again.</p><button class="planning-action" type="button" id="retry-start">Start Build</button>' : startWaiting ? "<p>Your approval is recorded. Agent OS will start this Build when capacity is available.</p>" : blockedExplanation || (recoveryAction ? `<button class="planning-action" type="button" id="build-recovery-action" data-recovery-action="${escapeHTML(build.recovery.action)}">${escapeHTML(recoveryAction.label)}</button>` : "")}${!blockedExplanation && build.recovery.reason ? `<p>${escapeHTML(build.recovery.reason)}</p>` : ""}${!blockedExplanation && build.recovery.hint ? `<p>${escapeHTML(build.recovery.hint)}</p>` : ""}</section>` : ""}
    <section class="build-section build-context" aria-labelledby="build-context"><h2 id="build-context">The change</h2>
      <dl class="build-facts"><div><dt>Repository</dt><dd>${escapeHTML(build.repositoryLabel)}</dd></div><div><dt>Source Work</dt><dd>${sourceAvailable ? `<a href="#/work/${encodeURIComponent(build.source_work.id)}">${escapeHTML(sourceTitle)}</a>` : escapeHTML(build.source_work?.available === false ? `${sourceTitle} — unavailable` : sourceTitle)}${build.source_work?.id ? `<small>Submitted revision: ${escapeHTML(build.source_work.revision_digest || "Not recorded")}</small>` : ""}</dd></div></dl>
      <details class="build-request"><summary>Requested change</summary><p class="build-goal">${escapeHTML(build.goal)}</p></details>
    </section>
    ${renderIntentTrace(build.intent_trace)}
    ${renderProtectedAcceptance(build.protected_acceptance)}
    <details class="build-section proof-disclosure"><summary id="proof-title">Full proof and delivery history</summary>${renderBuildProof(build.proof_spine, build.proof)}</details>
    ${buildExplanationSection()}
    ${buildReviewSection()}
    <p class="operator-link"><a href="/operator">Open Operator diagnostics</a></p>
  </section>`;
}

function announceStartResult(result, { approved = false } = {}) {
  const state = String(result?.state || "").toUpperCase();
  if (state === "RUNNING") {
    announcement.textContent = approved
      ? "Approval recorded and execution started."
      : "Execution started.";
  } else if (state === "APPROVED") {
    announcement.textContent = approved
      ? "Approval recorded. This Build is waiting to start."
      : "Approval is recorded. This Build is waiting to start.";
  } else {
    announcement.textContent = approved
      ? "Approval recorded. This Build needs attention before it can start."
      : "This Build needs attention before it can start.";
  }
}

function bindBuildList({
  focus = null,
  focusBuildId = null,
  scroll = window.scrollY,
  onRetry = null,
} = {}) {
  main.querySelectorAll("[data-build-id]").forEach((button) => (
    button.addEventListener("click", () => {
      buildReturnScroll = window.scrollY;
      buildReturnFocusId = button.dataset.buildId;
      restoreExpandedBuilds = true;
      setRoute(`#/builds/${encodeURIComponent(button.dataset.buildId)}`);
    })
  ));
  main.querySelector("#retry-builds")?.addEventListener(
    "click", () => (onRetry || loadBuilds)(routeVersion),
  );
  main.querySelector("#older-builds")?.addEventListener(
    "click", loadOlderBuilds,
  );
  requestAnimationFrame(() => {
    window.scrollTo({ top: scroll, behavior: "instant" });
    const focusTarget = focusBuildId
      ? [...main.querySelectorAll("[data-build-id]")].find(
          (button) => button.dataset.buildId === focusBuildId,
        )
      : focus ? main.querySelector(`#${focus}`) : null;
    focusTarget?.focus({ preventScroll: true });
  });
}

function renderBuildList(items = buildItems, state = "ready", options = {}) {
  main.innerHTML = buildListMarkup(items, state, options);
  bindBuildList(options);
}

async function loadBlockers(expectedRouteVersion = routeVersion) {
  setActiveNav("builds");
  document.title = "Blockers · Agent OS";
  const listOptions = {
    paginate: false,
    reviewLoad: false,
    onRetry: () => loadBlockers(routeVersion),
  };
  renderBuildList([], "loading", listOptions);
  try {
    const payload = await listBuilds({ limit: BUILD_PAGE_SIZE });
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/blockers") return;
    const items = (Array.isArray(payload.builds) ? payload.builds : [])
      .map(normalizeBuildSummary).filter((item) => item.id);
    const blockers = rankBlockerBuilds(items);
    renderBuildList(blockers, "ready", listOptions);
    announcement.textContent = blockers.length
      ? `${blockers.length} Blockers loaded.`
      : "No Blockers right now.";
  } catch (_error) {
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/blockers") return;
    renderBuildList([], "error", listOptions);
  }
}

async function loadBuilds(expectedRouteVersion = routeVersion) {
  setActiveNav("builds");
  document.title = "Builds · Agent OS";
  buildItems = [];
  buildNextCursor = null;
  olderBuildsState = "ready";
  reviewLoadSection = REVIEW_LOAD_LOADING;
  renderBuildList([], "loading");
  refreshReviewLoad(expectedRouteVersion);
  try {
    const payload = await listBuilds({ limit: BUILD_PAGE_SIZE });
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/builds") return;
    buildItems = (Array.isArray(payload.builds) ? payload.builds : [])
      .map(normalizeBuildSummary).filter((item) => item.id);
    buildNextCursor = payload.pagination?.next_cursor || null;
    renderBuildList();
    announcement.textContent = `${buildItems.length} Builds loaded.`;
  } catch (_error) {
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/builds") return;
    renderBuildList([], "error");
  }
}

// The review-load section sits above the Builds list; every list render
// reuses the last markup, and a failed read leaves one unavailable line.
async function refreshReviewLoad(expectedRouteVersion) {
  const markup = await loadReviewLoad();
  if (expectedRouteVersion !== routeVersion
      || location.hash !== "#/builds") return;
  reviewLoadSection = markup;
  const section = main.querySelector("#review-load");
  if (section) section.outerHTML = markup;
}

async function loadOlderBuilds() {
  if (!buildNextCursor || olderBuildsState === "loading") return;
  const cursor = buildNextCursor;
  const expectedRouteVersion = routeVersion;
  const scroll = window.scrollY;
  const restoreFocus = document.activeElement?.id === "older-builds";
  olderBuildsState = "loading";
  renderBuildList(buildItems, "ready", {
    focus: restoreFocus ? "older-builds" : null,
    scroll,
  });
  announcement.textContent = "Loading older Builds.";
  try {
    const payload = await listBuilds({ limit: BUILD_PAGE_SIZE, cursor });
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/builds") return;
    const page = (Array.isArray(payload.builds) ? payload.builds : [])
      .map(normalizeBuildSummary).filter((item) => item.id);
    const known = new Set(buildItems.map((item) => item.id));
    const appended = page.filter((item) => !known.has(item.id));
    buildItems = [...buildItems, ...appended];
    buildNextCursor = payload.pagination?.next_cursor || null;
    olderBuildsState = "ready";
    renderBuildList(buildItems, "ready", {
      focus: restoreFocus && buildNextCursor ? "older-builds" : null,
      focusBuildId: restoreFocus && !buildNextCursor ? appended[0]?.id : null,
      scroll,
    });
    announcement.textContent = page.length
      ? `${page.length} older Builds loaded.`
      : "All Builds are shown.";
  } catch (_error) {
    if (expectedRouteVersion !== routeVersion
        || location.hash !== "#/builds") return;
    olderBuildsState = "error";
    renderBuildList(buildItems, "ready", {
      focus: restoreFocus ? "older-builds" : null,
      scroll,
    });
    announcement.textContent = "Older Builds could not be loaded. Try again.";
  }
}

// A Decision this browser cannot act on, named by why. The panel carries no
// answer control, and nothing is queued or resent once the browser reconnects.
const CLOSED_DECISION_STATES = {
  answered: { eyebrow: "Answered", title: "This decision was already answered" },
  expired: { eyebrow: "Expired", title: "This decision expired" },
  revoked: { eyebrow: "Access revoked", title: "Your access to this decision was revoked" },
  offline: { eyebrow: "Offline", title: "This browser is offline" },
};

function browserOffline() {
  return globalThis.navigator?.onLine === false;
}

// The closed state an answer or target refusal names, or null for any other failure.
function closedDecisionState(error) {
  if (!(error instanceof WorkAPIError)) return browserOffline() || error instanceof TypeError ? "offline" : null;
  return {
    "decision.already_answered": "answered", "approval.expired": "expired",
    project_forbidden: "revoked", unauthorized: "revoked",
  }[error.code] || null;
}

function closedDecisionFacts(state, { answer = null, expiry = null } = {}) {
  if (state === "answered") {
    return answer
      ? `Answered by ${answer.approver || "an unknown approver"} via ${answer.channel || "an unrecorded channel"} at ${answer.answered_at || "an unrecorded time"}.`
      : "Another answer was recorded first. Reload this Build to see it.";
  }
  if (state === "expired") {
    if (expiry?.withdrawn_at) return `Agent OS withdrew it at ${expiry.withdrawn_at}: ${String(expiry.reason || "withdrawn").replaceAll("_", " ")}.`;
    return expiry?.expires_at ? `Its answer window closed at ${expiry.expires_at}.` : "Its answer window has closed.";
  }
  if (state === "revoked") return "This browser can no longer answer for this project.";
  return "Nothing was sent. Reconnect, then reload to check whether it still needs you.";
}

function closedDecisionMarkup(state, facts = {}, buildRoute = "") {
  const copy = CLOSED_DECISION_STATES[state];
  return `<section class="build-section build-action-resolved work-state" data-closed-state="${state}" role="status">
    <p class="eyebrow">${copy.eyebrow}</p><h2>${escapeHTML(copy.title)}</h2>
    <p>${escapeHTML(closedDecisionFacts(state, facts))}</p>
    <p class="quiet-copy">This decision cannot be answered here.</p>
    ${buildRoute ? `<a href="${escapeHTML(buildRoute)}">Open Build</a> ` : ""}<a href="/work">Back to Work</a>
  </section>`;
}

// Close every answer control on this Build for good; the caller sends nothing more.
function closeBuildDecision(state) {
  main.querySelectorAll("[data-decision-choice]").forEach((button) => {
    button.disabled = true;
    button.setAttribute("aria-disabled", "true");
  });
  main.querySelector(".build-action")?.insertAdjacentHTML("afterbegin", closedDecisionMarkup(state));
  announcement.textContent = `${CLOSED_DECISION_STATES[state].title}. ${closedDecisionFacts(state)}`;
}

async function answerBuildDecision(button, build, id, expectedVersion) {
  const choice = button.dataset.decisionChoice;
  if (choice === "revise") {
    const revision = main.querySelector("#build-revision");
    const answer = main.querySelector("#build-revision-answer");
    if (!revision || !answer || !build.planning_conversation_id) {
      announcement.textContent = "Revision context is unavailable. Nothing was changed.";
      return;
    }
    revision.hidden = false;
    answer.focus();
    return;
  }
  if (button.disabled) return;
  if (browserOffline()) return closeBuildDecision("offline");
  button.disabled = true;
  try {
    await answerDecision(build.current_action.decision_id, choice, csrfToken());
    if (expectedVersion !== routeVersion) return;
    if (choice === "approve") {
      try {
        const result = await startBuild(id, csrfToken());
        if (expectedVersion !== routeVersion) return;
        announceStartResult(result, { approved: true });
      } catch (_error) {
        if (expectedVersion !== routeVersion) return;
        announcement.textContent = "Approval recorded. Checking whether execution started.";
        await loadBuildDetail(id, expectedVersion);
        return;
      }
    }
    if (choice !== "approve") announcement.textContent = "Your choice was recorded.";
    await loadBuildDetail(id, expectedVersion);
  } catch (error) {
    if (expectedVersion !== routeVersion) return;
    const closed = closedDecisionState(error);
    if (closed) return closeBuildDecision(closed);
    await loadBuildDetail(id, expectedVersion);
    if (expectedVersion !== routeVersion) return;
    announcement.textContent = "The response failed. Your choice may already be recorded. Check the current Build state before trying again.";
    main.querySelector("#build-decision-error")?.replaceChildren(document.createTextNode(announcement.textContent));
  }
}

async function loadBuildDetail(id, expectedVersion = routeVersion, targetDecisionId = null) {
  setActiveNav("builds");
  main.innerHTML = `<section class="home-shell"><div class="work-state" role="status"><span><strong>Loading Build…</strong></span></div></section>`;
  try {
    const build = normalizeBuildDetail(await getBuild(id));
    if (expectedVersion !== routeVersion) return;
    document.title = `${build.title} · Builds · Agent OS`;
    main.innerHTML = buildDetailMarkup(build, { targetDecisionId });
    const decisionTarget = main.querySelector("#decision-target");
    if (decisionTarget) {
      decisionTarget.scrollIntoView({ block: "center" });
      if (decisionTarget.classList.contains("deeplinked")) {
        window.setTimeout(() => decisionTarget.classList.remove("deeplinked"), 4000);
      }
    }
    main.querySelector("#back-to-builds").addEventListener("click", () => setRoute("#/builds"));
    mountBuildExplanation(main, () => getBuildExplanation(id), BUILD_RECOVERY_ACTIONS);
    mountReviewThreads(main, id, csrfToken());
    main.querySelector("#deliver-build")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        await deliverBuild(id, build.delivery_action.binding_digest, csrfToken());
        if (expectedVersion === routeVersion) await loadBuildDetail(id, expectedVersion);
      } catch (error) {
        if (expectedVersion !== routeVersion) return;
        button.disabled = false;
        main.querySelector("#deliver-build-error").textContent = `${error.message} Reload this Build before trying again.`;
      }
    });
    main.querySelector("#retry-start")?.addEventListener("click", async (event) => {
      event.currentTarget.disabled = true;
      try {
        const result = await startBuild(id, csrfToken());
        if (expectedVersion !== routeVersion) return;
        announceStartResult(result);
        await loadBuildDetail(id, expectedVersion);
      } catch (_error) {
        event.currentTarget.disabled = false;
        announcement.textContent = "Execution could not be started. Your approval remains recorded.";
      }
    });
    main.querySelector("#create-verification-followup")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      const followup = build.intent_trace.verification_followup;
      button.disabled = true;
      try {
        const created = normalizeDetail(await createWork({
          text: followup.text, repository_root: followup.repo_root, csrf: csrfToken(),
        }));
        if (!created.id) throw new Error("Created Work has no identifier");
        if (expectedVersion !== routeVersion) return;
        details.set(created.id, created);
        announcement.textContent = "Verification follow-up created. Review the Work before planning.";
        setRoute(`#/work/${encodeURIComponent(created.id)}`);
      } catch (error) {
        if (expectedVersion !== routeVersion) return;
        button.disabled = false;
        main.querySelector("#verification-followup-error").textContent = error.message;
      }
    });
    main.querySelector("#confirm-build-result")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      try {
        await acceptBuildResult(id, build.intent_trace.owner_acceptance.result_digest, csrfToken());
        if (expectedVersion !== routeVersion) return;
        announcement.textContent = "Your confirmation is recorded.";
        await loadBuildDetail(id, expectedVersion);
      } catch (error) {
        button.disabled = false;
        main.querySelector("#confirm-build-result-error").textContent = error.message;
        main.querySelector("#reload-build-result").hidden = false;
      }
    });
    main.querySelector("#reload-build-result")?.addEventListener("click", () => loadBuildDetail(id, expectedVersion));
    main.querySelector("#build-recovery-action")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      const action = button.dataset.recoveryAction;
      const copy = Object.hasOwn(BUILD_RECOVERY_ACTIONS, action)
        ? BUILD_RECOVERY_ACTIONS[action]
        : null;
      if (!copy) return;
      button.disabled = true;
      button.textContent = copy.pending;
      try {
        await retryBuild(id, action, csrfToken());
        if (expectedVersion !== routeVersion) return;
        announcement.textContent = copy.success;
        await loadBuildDetail(id, expectedVersion);
      } catch (_error) {
        if (expectedVersion !== routeVersion) return;
        button.disabled = false;
        button.textContent = copy.label;
        announcement.textContent = copy.failure;
      }
    });
    main.querySelectorAll("[data-decision-choice]").forEach((button) => button.addEventListener(
      "click", () => answerBuildDecision(button, build, id, expectedVersion)));
    const revisionAnswer = main.querySelector("#build-revision-answer");
    const revisionKey = build.planning_conversation_id
      ? planningDraftKey("conversation", build.planning_conversation_id)
      : null;
    if (revisionAnswer && revisionKey) {
      revisionAnswer.value = sessionStorage.getItem(revisionKey) || "";
      revisionAnswer.addEventListener("input", () => {
        sessionStorage.setItem(revisionKey, revisionAnswer.value);
      });
    }
    main.querySelector("#submit-build-revision")?.addEventListener("click", async (event) => {
      const message = revisionAnswer?.value.trim() || "";
      if (!message) {
        main.querySelector("#build-revision-error").textContent = "Describe what should change before sending.";
        revisionAnswer?.focus();
        return;
      }
      const submittedAt = Date.now() / 1000;
      const submitButton = event.currentTarget;
      submitButton.disabled = true;
      try {
        const reply = await replyToPlanning(
          build.planning_conversation_id, message, csrfToken(),
        );
        if (expectedVersion !== routeVersion) return;
        sessionStorage.removeItem(revisionKey);
        setRoute(`#/builds/planning/job/${encodeURIComponent(reply.job_id)}`);
      } catch (error) {
        if (expectedVersion !== routeVersion) return;
        if (error.status === 0 || error.status >= 500) {
          try {
            const accepted = await reconcilePlanningReply(
              build.planning_conversation_id, message, submittedAt,
            );
            if (accepted && expectedVersion === routeVersion) {
              sessionStorage.removeItem(revisionKey);
              setRoute(`#/builds/planning/job/${encodeURIComponent(accepted.job_id)}`);
              return;
            }
          } catch (_readError) {
            // Preserve the revision direction for an explicit retry.
          }
        }
        submitButton.disabled = false;
        main.querySelector("#build-revision-error").textContent = "The revision could not be sent. Your direction remains here so you can retry.";
      }
    });
  } catch (error) {
    renderNotFound(error instanceof WorkAPIError && error.status === 404, "Build");
  }
}

function planningQuestionMarkup(question, draft = "") {
  const formatted = escapeHTML(question).replaceAll("\n", "<br>");
  return `<div class="build-section"><p class="planning-questions">${formatted}</p><div class="planning-answer"><label for="planning-answer">Your answer</label><textarea id="planning-answer" rows="6">${escapeHTML(draft)}</textarea><button class="planning-action" type="button" id="submit-planning-answer">Send answer</button><p id="planning-reply-error" role="alert"></p></div></div>`;
}

function planningDraftKey(kind, id) {
  return `agentos:planning:${kind}:${id}:draft`;
}

function onPlanningJobRoute(jobId) {
  const encoded = encodeURIComponent(jobId);
  return location.hash === `#/builds/planning/job/${encoded}`
    || location.hash === `#/builds/planning/${encoded}`;
}

async function reconcilePlanningReply(conversationId, message, submittedAt) {
  const jobs = await listPlanningJobs();
  const rows = Array.isArray(jobs) ? jobs : [];
  return rows.find((job) => (
    job.kind === "reply"
    && job.association?.type === "conversation"
    && job.association?.id === conversationId
    && job.meta?.submitted_text === message
    && Number(job.accepted_at || 0) >= submittedAt - 5
  )) || null;
}

function planningMarkup(
  job, conversation = null, { paused = false, draft = "" } = {},
) {
  const result = job.result || {};
  const status = job.status;
  const question = result.message || conversation?.payload?.planning_interview?.question_batch;
  if (status === "error") {
    const detail = job.error?.detail || "Planning could not be completed.";
    const action = job.retry_available === true
      ? '<button class="planning-action secondary" type="button" id="retry-planning">Try planning again</button>'
      : '<button class="planning-action secondary" type="button" id="planning-back-builds">Back to Builds</button>';
    return `<section class="build-detail"><p class="eyebrow">Planning</p><h1 class="note-title">Planning could not finish</h1><p role="alert">${escapeHTML(detail)}</p>${action}</section>`;
  }
  if (status === "done" && question && result.conversation_id && !result.mission_id) {
    return `<section class="build-detail" aria-labelledby="planning-title"><p class="eyebrow">Needs you</p><h1 class="note-title" id="planning-title">Planning needs your answer</h1>${planningQuestionMarkup(question, draft)}</section>`;
  }
  if (status === "done") {
    return '<section class="build-detail"><p class="eyebrow">Planning</p><h1 class="note-title">Planning finished without a Build</h1><p role="alert">No Build specification was recorded.</p><button class="planning-action secondary" type="button" id="planning-back-builds">Back to Builds</button></section>';
  }
  const label = status === "queued" ? "Planning is queued" : "Planning your Build";
  return `<section class="build-detail" aria-labelledby="planning-title"><p class="eyebrow">Planning</p><h1 class="note-title" id="planning-title">${label}</h1><p role="status">${status === "queued" ? "Waiting for planning to begin." : "Turning your Work into a complete Build specification."}</p>${paused ? '<p>Automatic checks paused to avoid an endless background loop.</p><button class="planning-action secondary" type="button" id="check-planning">Check again</button>' : ""}</section>`;
}

function planningLoadingMarkup() {
  return '<section class="build-detail" aria-labelledby="planning-title"><p class="eyebrow">Planning</p><h1 class="note-title" id="planning-title">Opening planning…</h1><p role="status">Loading the durable planning record.</p></section>';
}

function planningPollDelay(elapsedSeconds) {
  const elapsed = Math.max(0, Number(elapsedSeconds) || 0);
  const backoffStep = Math.min(3, Math.floor(elapsed / 15));
  const activeDelay = Math.min(
    PLANNING_POLL_MAX_MS,
    PLANNING_POLL_BASE_MS * (2 ** backoffStep),
  );
  return document.hidden
    ? Math.max(activeDelay, PLANNING_POLL_HIDDEN_MS)
    : activeDelay;
}

function bindPlanningRetry(jobId) {
  main.querySelector("#retry-planning")?.addEventListener("click", async (event) => {
    const submittedAtVersion = routeVersion;
    event.currentTarget.disabled = true;
    try {
      const retried = await retryPlanningJob(jobId, csrfToken());
      if (submittedAtVersion !== routeVersion) return;
      setRoute(`#/builds/planning/job/${encodeURIComponent(retried.job_id || jobId)}`);
    } catch (error) {
      if (submittedAtVersion !== routeVersion) return;
      event.currentTarget.disabled = false;
      announcement.textContent = error.message || "Planning could not be retried.";
    }
  });
}

async function checkPlanningConversation(conversation, button, expectedVersion) {
  const binding = conversation?.payload?.work_binding || {};
  button.disabled = true;
  try {
    const result = await handleWork(
      binding.work_id, csrfToken(), binding.revision_digest,
    );
    if (expectedVersion !== routeVersion) return;
    const id = buildId(result.build || result.existing_build || result);
    if (id) setRoute(`#/builds/${encodeURIComponent(id)}`);
    else if (result.job_id) {
      setRoute(`#/builds/planning/job/${encodeURIComponent(result.job_id)}`);
    } else {
      button.disabled = false;
      announcement.textContent = "Planning is still continuing.";
    }
  } catch (_error) {
    button.disabled = false;
    announcement.textContent = "Planning status could not be checked.";
  }
}

async function loadPlanningJob(
  jobId,
  expectedVersion = routeVersion,
  { showLoading = true } = {},
) {
  setActiveNav("builds");
  document.title = "Planning · Builds · Agent OS";
  if (showLoading) main.innerHTML = planningLoadingMarkup();
  let job;
  try {
    job = await getPlanningJob(jobId);
  } catch (error) {
    if (expectedVersion !== routeVersion) return;
    main.innerHTML = `<section class="build-detail"><p class="eyebrow">Planning</p><h1 class="note-title">Planning could not be loaded</h1><p role="alert">${escapeHTML(error.message || "Try again in a moment.")}</p><button class="planning-action secondary" type="button" id="check-planning">Check again</button></section>`;
    main.querySelector("#check-planning")?.addEventListener("click", () => loadPlanningJob(jobId, expectedVersion));
    return;
  }
  if (expectedVersion !== routeVersion) return;
  const result = job.result || {};
  if (result.mission_id) {
    location.replace(`${location.pathname}${location.search}#/builds/${encodeURIComponent(result.mission_id)}`);
    return;
  }
  let conversation = null;
  if (job.status === "done" && result.conversation_id) {
    try {
      conversation = await getConversation(result.conversation_id);
    } catch (error) {
      if (expectedVersion !== routeVersion) return;
      main.innerHTML = `<section class="build-detail"><p class="eyebrow">Planning</p><h1 class="note-title">The saved question could not be loaded</h1><p role="alert">${escapeHTML(error.message || "Try again in a moment.")}</p><button class="planning-action secondary" type="button" id="check-planning">Check again</button></section>`;
      main.querySelector("#check-planning")?.addEventListener("click", () => loadPlanningJob(jobId, expectedVersion));
      return;
    }
  }
  if (expectedVersion !== routeVersion) return;
  const elapsedSeconds = Math.max(0, Number(job.elapsed_seconds) || 0);
  const paused = (
    (job.status === "queued" || job.status === "running")
    && elapsedSeconds > PLANNING_ELAPSED_CEILING_SECONDS
  );
  const draftKey = planningDraftKey("job", jobId);
  const draft = sessionStorage.getItem(draftKey) || "";
  const answerRecorded = Boolean(
    conversation?.payload?.planning_interview?.owner_answer,
  );
  main.innerHTML = answerRecorded
    ? planningConversationMarkup(conversation, draft)
    : planningMarkup(job, conversation, { paused, draft });
  bindPlanningRetry(jobId);
  main.querySelector("#planning-back-builds")?.addEventListener("click", () => setRoute("#/builds"));
  main.querySelector("#check-planning")?.addEventListener("click", () => loadPlanningJob(jobId, expectedVersion));
  main.querySelector("#check-conversation")?.addEventListener("click", (event) => (
    checkPlanningConversation(conversation, event.currentTarget, expectedVersion)
  ));
  const answer = main.querySelector("#planning-answer");
  answer?.addEventListener("input", () => {
    sessionStorage.setItem(draftKey, answer.value);
  });
  main.querySelector("#submit-planning-answer")?.addEventListener("click", async (event) => {
    if (!answer.value.trim()) {
      main.querySelector("#planning-reply-error").textContent = "Add an answer before sending.";
      answer.focus();
      return;
    }
    sessionStorage.setItem(draftKey, answer.value);
    const submittedAt = Date.now() / 1000;
    event.currentTarget.disabled = true;
    try {
      const reply = await replyToPlanning(result.conversation_id, answer.value, csrfToken());
      if (!onPlanningJobRoute(jobId)) return;
      sessionStorage.removeItem(draftKey);
      setRoute(`#/builds/planning/job/${encodeURIComponent(reply.job_id)}`);
    } catch (error) {
      if (!onPlanningJobRoute(jobId)) return;
      if (error.status === 0 || error.status >= 500) {
        try {
          const accepted = await reconcilePlanningReply(
            result.conversation_id, answer.value, submittedAt,
          );
          if (accepted && onPlanningJobRoute(jobId)) {
            sessionStorage.removeItem(draftKey);
            setRoute(`#/builds/planning/job/${encodeURIComponent(accepted.job_id)}`);
            return;
          }
        } catch (_readError) {
          // Keep the answer and expose a safe retry below.
        }
      }
      const liveAnswer = main.querySelector("#planning-answer");
      if (!liveAnswer) return;
      liveAnswer.value = sessionStorage.getItem(draftKey) || answer.value;
      liveAnswer.disabled = false;
      main.querySelector("#submit-planning-answer").disabled = false;
      main.querySelector("#planning-reply-error").textContent = "Your answer could not be sent. It remains here so you can correct or retry it.";
    }
  });
  if ((job.status === "queued" || job.status === "running") && !paused) {
    setTimeout(() => {
      if (expectedVersion === routeVersion) {
        loadPlanningJob(jobId, expectedVersion, { showLoading: false });
      }
    }, planningPollDelay(elapsedSeconds));
  }
}

function planningConversationMarkup(conversation, draft = "") {
  const interview = conversation?.payload?.planning_interview || {};
  if (interview.question_batch && !interview.owner_answer) {
    return `<section class="build-detail" aria-labelledby="planning-title"><p class="eyebrow">Needs you</p><h1 class="note-title" id="planning-title">Planning needs your answer</h1>${planningQuestionMarkup(interview.question_batch, draft)}</section>`;
  }
  return '<section class="build-detail" aria-labelledby="planning-title"><p class="eyebrow">Planning</p><h1 class="note-title" id="planning-title">Your answer is recorded</h1><p role="status">Planning is continuing from the saved conversation.</p><button class="planning-action secondary" type="button" id="check-conversation">Check for Build</button></section>';
}

async function loadPlanningConversation(conversationId, expectedVersion = routeVersion) {
  setActiveNav("builds");
  document.title = "Planning · Builds · Agent OS";
  main.innerHTML = planningLoadingMarkup();
  try {
    const conversation = await getConversation(conversationId);
    if (expectedVersion !== routeVersion) return;
    const draftKey = planningDraftKey("conversation", conversationId);
    main.innerHTML = planningConversationMarkup(
      conversation, sessionStorage.getItem(draftKey) || "",
    );
    const answer = main.querySelector("#planning-answer");
    answer?.addEventListener("input", () => {
      sessionStorage.setItem(draftKey, answer.value);
    });
    main.querySelector("#submit-planning-answer")?.addEventListener("click", async (event) => {
      if (!answer.value.trim()) {
        main.querySelector("#planning-reply-error").textContent = "Add an answer before sending.";
        answer.focus();
        return;
      }
      sessionStorage.setItem(draftKey, answer.value);
      const submittedAt = Date.now() / 1000;
      event.currentTarget.disabled = true;
      try {
        const reply = await replyToPlanning(conversationId, answer.value, csrfToken());
        if (location.hash !== `#/builds/planning/conversation/${encodeURIComponent(conversationId)}`) return;
        sessionStorage.removeItem(draftKey);
        setRoute(`#/builds/planning/job/${encodeURIComponent(reply.job_id)}`);
      } catch (error) {
        if (location.hash !== `#/builds/planning/conversation/${encodeURIComponent(conversationId)}`) return;
        if (error.status === 0 || error.status >= 500) {
          try {
            const accepted = await reconcilePlanningReply(
              conversationId, answer.value, submittedAt,
            );
            if (accepted && location.hash === `#/builds/planning/conversation/${encodeURIComponent(conversationId)}`) {
              sessionStorage.removeItem(draftKey);
              setRoute(`#/builds/planning/job/${encodeURIComponent(accepted.job_id)}`);
              return;
            }
          } catch (_readError) {
            // Keep the answer and expose a safe retry below.
          }
        }
        const liveAnswer = main.querySelector("#planning-answer");
        if (!liveAnswer) return;
        liveAnswer.value = sessionStorage.getItem(draftKey) || answer.value;
        liveAnswer.disabled = false;
        main.querySelector("#submit-planning-answer").disabled = false;
        main.querySelector("#planning-reply-error").textContent = "Your answer could not be sent. It remains here so you can correct or retry it.";
      }
    });
    main.querySelector("#check-conversation")?.addEventListener("click", (event) => (
      checkPlanningConversation(conversation, event.currentTarget, expectedVersion)
    ));
  } catch (error) {
    if (expectedVersion !== routeVersion) return;
    main.innerHTML = `<section class="build-detail"><p class="eyebrow">Planning</p><h1 class="note-title">Planning could not be loaded</h1><p role="alert">${escapeHTML(error.message || "Try again in a moment.")}</p><button class="planning-action secondary" type="button" id="check-planning">Check again</button></section>`;
    main.querySelector("#check-planning")?.addEventListener("click", () => loadPlanningConversation(conversationId, expectedVersion));
  }
}

function provenanceMarkup(provenance) {
  const facts = [];
  if (provenance.creator) facts.push(["Recorded by", provenance.creator]);
  if (provenance.source_type) facts.push(["Source type", provenance.source_type]);
  if (provenance.source_id) facts.push(["Source record", provenance.source_id]);
  const build = provenance.source_build_id
    ? `<div><dt>Source Build</dt><dd><a href="#/builds/${encodeURIComponent(provenance.source_build_id)}">View source Build</a></dd></div>`
    : "";
  if (!facts.length && !build) return '<p class="quiet-copy">No source was recorded.</p>';
  return `<dl>${facts.map(([label, value]) => `<div><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`).join("")}${build}</dl>`;
}

function libraryDate(value) {
  const date = new Date(value || "");
  if (!Number.isFinite(date.getTime())) return "Acceptance time not recorded";
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium", timeStyle: "short",
  }).format(date);
}

function visualProofMarkup(proof = {}) {
  const levels = Array.isArray(proof.levels) ? proof.levels : [];
  return `<ul class="visual-proof" aria-label="Proof reached">${levels.map((level) => {
    const reached = level.status === "confirmed";
    return `<li class="${reached ? "is-reached" : "is-unreached"}"><span>${escapeHTML(level.label)}<small>${reached ? "Reached" : "Not reached"}</small></span></li>`;
  }).join("")}</ul>`;
}

function visualSourceMarkup(label, source = {}, route = "") {
  const value = source.title || source.id || "Not recorded";
  const destination = source.id
    ? `#/${route}/${encodeURIComponent(source.id)}` : "";
  return `<div><dt>${escapeHTML(label)}</dt><dd>${destination
    ? `<a href="${escapeHTML(destination)}">${escapeHTML(value)}</a>`
    : escapeHTML(value)}</dd></div>`;
}

function visualMarkup(visuals) {
  return `<ul class="visual-list">${visuals.map((item) => {
    const work = item.source_work || {};
    const build = item.source_build || {};
    return `<li><details class="visual-card">
      <summary class="visual-summary">
        <span class="visual-card-heading"><span class="visual-accepted">Accepted</span><time datetime="${escapeHTML(item.accepted_at || "")}">${escapeHTML(libraryDate(item.accepted_at))}</time></span>
        <span class="visual-title">${escapeHTML(item.title || "Accepted visual")}</span>
        ${item.description ? `<span class="visual-description">${escapeHTML(item.description)}</span>` : ""}
        <span class="visual-view"><span class="visual-show">View details</span><span class="visual-hide">Hide details</span></span>
      </summary>
      <div class="visual-detail">
        <dl class="visual-sources">
          ${visualSourceMarkup("Work", work, "work")}
          ${visualSourceMarkup("Build", build, "builds")}
        </dl>
        ${visualProofMarkup(item.proof)}
        <details class="visual-provenance"><summary>Technical provenance</summary><dl>
          <div><dt>Visual</dt><dd>${escapeHTML(item.id || "Not recorded")}</dd></div>
          <div><dt>Digest</dt><dd>${escapeHTML(item.digest || "Not recorded")}</dd></div>
          <div><dt>Work ID</dt><dd>${escapeHTML(work.id || "Not recorded")}</dd></div>
          <div><dt>Build ID</dt><dd>${escapeHTML(build.id || "Not recorded")}</dd></div>
        </dl></details>
      </div>
    </details></li>`;
  }).join("")}</ul>`;
}

function libraryMarkup(items, state = "ready", visuals = [], pagination = {}) {
  let content;
  if (state === "loading") {
    content = `<div class="work-state library-state" role="status"><span><strong>Loading Knowledge…</strong><small>Reading durable records.</small></span></div>`;
  } else if (state === "error") {
    content = `<div class="work-state work-state-error library-state" role="alert"><span><strong>Knowledge could not be loaded.</strong><small>Try again in a moment.</small></span><button type="button" id="retry-library">Try again</button></div>`;
  } else if (!items.length && !visuals.length) {
    content = `<div class="work-state library-state" role="status"><span><strong>Nothing in Library yet</strong><small>Accepted Visuals and durable Knowledge will appear here.</small></span></div>`;
  } else {
    content = `<ul class="knowledge-list">${items.map((item) => `<li class="knowledge-card">
      <div class="knowledge-meta"><span class="knowledge-category">${escapeHTML(item.category)}</span><span>${escapeHTML(item.repositoryLabel)}</span><span>Recorded ${escapeHTML(item.recordedLabel)}</span></div>
      <h2>${escapeHTML(item.statement)}</h2>
      ${item.detail ? `<p>${escapeHTML(item.detail)}</p>` : ""}
      ${item.sourceStatement && item.sourceStatement !== item.statement ? `<details class="knowledge-provenance"><summary>Original record</summary><p>${escapeHTML(item.sourceStatement)}</p></details>` : ""}
      <details class="knowledge-provenance"><summary>Provenance</summary>${provenanceMarkup(item.provenance)}</details>
    </li>`).join("")}</ul>`;
  }
  const visualSection = state === "ready" && visuals.length
    ? `<div class="library-section-label"><h2>Visuals</h2><span>Accepted results</span></div>${visualMarkup(visuals)}`
    : "";
  const knowledgeSection = state === "ready" && items.length
    ? `<div class="library-section-label"><h2>Knowledge</h2><span>Durable records</span></div>${content}`
    : "";
  const libraryBody = state === "ready"
    ? visualSection + knowledgeSection || content
    : content;
  const limit = Number(pagination.limit || 0);
  const returned = Number(pagination.returned || items.length);
  const recordNoun = returned === 1 ? "record" : "records";
  const libraryPagination = state === "ready" && pagination.truncated
    ? `<div class="work-pagination library-pagination">
        <span>Showing the ${escapeHTML(returned)} most recent Knowledge ${recordNoun}.</span>
        ${limit < 100 ? '<button class="new-work" id="older-knowledge" type="button">Load older Knowledge</button>' : ""}
        <small id="older-knowledge-error" role="alert"></small>
      </div>`
    : "";
  return `<section class="library-shell" aria-labelledby="library-title">
    <h1 class="page-title" id="library-title">Library</h1>
    <p class="section-intro">Accepted Visuals and durable Knowledge, with their sources intact.</p>
    ${libraryNavigation("knowledge")}
    ${libraryBody}
    ${libraryPagination}
  </section>`;
}

async function loadLibrary(expectedRouteVersion = routeVersion) {
  setActiveNav("library");
  document.title = "Library · Agent OS";
  main.innerHTML = libraryMarkup([], "loading");
  try {
    const payload = await listKnowledge();
    if (expectedRouteVersion !== routeVersion) return;
    const render = (currentPayload) => {
      const page = normalizeKnowledgePage(currentPayload);
      main.innerHTML = libraryMarkup(
        page.knowledge, "ready",
        Array.isArray(currentPayload.visuals) ? currentPayload.visuals : [],
        page.pagination,
      );
      const button = main.querySelector("#older-knowledge");
      button?.addEventListener("click", async () => {
        button.disabled = true;
        button.textContent = "Loading older Knowledge…";
        try {
          const expanded = await listKnowledge({ limit: 100 });
          if (expectedRouteVersion !== routeVersion) return;
          render(expanded);
        } catch (_error) {
          if (expectedRouteVersion !== routeVersion) return;
          button.disabled = false;
          button.textContent = "Try loading older Knowledge again";
          const error = main.querySelector("#older-knowledge-error");
          if (error) error.textContent = "Older Knowledge could not be loaded.";
        }
      });
    };
    render(payload);
  } catch (_error) {
    if (expectedRouteVersion !== routeVersion) return;
    main.innerHTML = libraryMarkup([], "error");
    main.querySelector("#retry-library")?.addEventListener(
      "click", () => loadLibrary(routeVersion),
    );
  }
}

async function loadNote(id, expectedRouteVersion = routeVersion) {
  let item = details.get(id);
  if (!item) {
    main.innerHTML = `<section class="home-shell"><div class="work-state" role="status"><span><strong>Loading Work…</strong></span></div></section>`;
  }
  try {
    const [payload, status] = await Promise.all([
      getWork(id),
      homeAutopilot === null ? brainStatus().catch(() => null) : null,
    ]);
    if (expectedRouteVersion !== routeVersion) return;
    if (status) homeAutopilot = status.roles?.operator?.autopilot || null;
    item = normalizeDetail(payload);
    details.set(id, item);
  } catch (error) {
    if (expectedRouteVersion !== routeVersion) return;
    if (!item) {
      renderNotFound(error instanceof WorkAPIError && error.status === 404);
      return;
    }
    announcement.textContent = "This Work could not be refreshed. Showing the last loaded revision.";
  }
  if (!item) {
    renderNotFound(true);
    return;
  }
  observeWorkRevision(item);
  if (canvasState(item).view === "canvas") renderCanvas(item);
  else renderNote(item);
  window.scrollTo({ top: 0, behavior: "instant" });
}

function renderNotFound(notFound = true, objectName = "Work") {
  document.title = `${objectName} not found · Agent OS`;
  main.innerHTML = `<section class="home-shell work-not-found" aria-labelledby="not-found-title">
    <p class="eyebrow">${objectName}</p><h1 class="page-title" id="not-found-title">${notFound ? `This ${objectName} could not be found.` : `This ${objectName} could not be loaded.`}</h1>
    <p>${notFound ? "It may have moved, or the link may no longer be available." : "Try again in a moment."}</p>
    <button class="new-work" id="back-from-not-found" type="button">Back to Work</button>
  </section>`;
  main.querySelector("#back-from-not-found").addEventListener("click", () => setRoute("#/"));
  main.querySelector("#back-from-not-found").focus();
}

async function openNotificationTarget(kind, id, expectedRouteVersion) {
  document.title = "Opening notification · Agent OS";
  const renderClosed = (state, target = {}) => {
    document.title = `${CLOSED_DECISION_STATES[state].eyebrow} · Agent OS`;
    const buildRoute = target.build_id ? `/work#/builds/${encodeURIComponent(target.build_id)}` : "";
    main.innerHTML = `<section class="home-shell">${closedDecisionMarkup(state, target, buildRoute)}</section>`;
  };
  if (browserOffline()) return renderClosed("offline");
  main.innerHTML = `<section class="work-state" role="status">Checking notification target…</section>`;
  let target;
  try {
    target = await getNotificationTarget(kind, id);
  } catch (error) {
    if (expectedRouteVersion !== routeVersion) return;
    const closed = closedDecisionState(error);
    if (closed === "revoked" || closed === "offline") return renderClosed(closed);
    const messages = {
      "notification_target.unknown": "Unknown notification target.",
      "notification_target.unbound": "This Decision has no Build.",
      identity_required: "Sign-in required to open this notification.",
    };
    const message = Object.hasOwn(messages, error.code)
      ? messages[error.code] : "This notification target could not be loaded.";
    document.title = "Notification unavailable · Agent OS";
    main.innerHTML = `<section class="work-state" role="alert"><h1>${escapeHTML(message)}</h1>
      <p>${escapeHTML(error.code || "")}</p><a href="/work">Back to Work</a></section>`;
    return;
  }
  if (expectedRouteVersion !== routeVersion) return;
  if (target.state === "answered" || target.state === "expired") return renderClosed(target.state, target);
  history.replaceState(null, "", target.route);
  await route();
}

async function route() {
  const expectedRouteVersion = ++routeVersion;
  const openMatch = location.hash.match(/^#\/open\/(decision|build)\/([^/]+)$/);
  const workMatch = location.hash.match(/^#\/work\/([^/]+)$/);
  const planningConversationMatch = location.hash.match(/^#\/builds\/planning\/conversation\/([^/]+)$/);
  const planningMatch = location.hash.match(/^#\/builds\/planning\/(?:job\/)?([^/]+)$/);
  // Decision deep-link from a notification payload (before bare build).
  const buildDecisionMatch = location.hash.match(
    /^#\/builds\/([^/]+)\/decision\/([^/]+)$/,
  );
  const buildMatch = location.hash.match(/^#\/builds\/([^/]+)$/);
  if (openMatch) {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    await openNotificationTarget(openMatch[1], decodeURIComponent(openMatch[2]), expectedRouteVersion);
  } else if (workMatch) {
    restoreExpandedBuilds = false;
    if (olderWorkState === "loading") olderWorkState = "ready";
    await loadNote(decodeURIComponent(workMatch[1]), expectedRouteVersion);
  }
  else if (planningConversationMatch) {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    await loadPlanningConversation(
      decodeURIComponent(planningConversationMatch[1]), expectedRouteVersion,
    );
  } else if (planningMatch) {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    await loadPlanningJob(decodeURIComponent(planningMatch[1]), expectedRouteVersion);
  } else if (buildDecisionMatch) {
    restoreExpandedHome = false;
    if (olderBuildsState === "loading") olderBuildsState = "ready";
    await loadBuildDetail(
      decodeURIComponent(buildDecisionMatch[1]),
      expectedRouteVersion,
      decodeURIComponent(buildDecisionMatch[2]),
    );
  } else if (buildMatch) {
    restoreExpandedHome = false;
    if (olderBuildsState === "loading") olderBuildsState = "ready";
    await loadBuildDetail(decodeURIComponent(buildMatch[1]), expectedRouteVersion);
  } else if (location.hash === "#/builds") {
    restoreExpandedHome = false;
    if (restoreExpandedBuilds && buildItems.length) {
      restoreExpandedBuilds = false;
      setActiveNav("builds");
      document.title = "Builds · Agent OS";
      renderBuildList(buildItems, "ready", {
        focusBuildId: buildReturnFocusId,
        scroll: buildReturnScroll,
      });
      announcement.textContent = `${buildItems.length} Builds shown.`;
    } else {
      await loadBuilds(expectedRouteVersion);
    }
  } else if (location.hash === "#/blockers") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    await loadBlockers(expectedRouteVersion);
  } else if (location.hash === "#/library/knowledge") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    await loadLibrary(expectedRouteVersion);
  } else if (location.hash === "#/library" || location.hash.startsWith("#/library?")) {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    setActiveNav("library");
    document.title = "Library · Agent OS";
    await loadMaterials(main, () => expectedRouteVersion === routeVersion);
  } else if (location.hash === "#/notifications") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    setActiveNav("notifications");
    document.title = "Notifications · Agent OS";
    await loadNotifications(main, () => expectedRouteVersion === routeVersion, {
      csrf: csrfToken,
      announce: (message) => { announcement.textContent = message; },
    });
  } else if (location.hash === "#/delegations") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    setActiveNav("delegations");
    document.title = "Delegations · Agent OS";
    await loadDelegations(main, () => expectedRouteVersion === routeVersion, {
      csrf: csrfToken,
      announce: (message) => { announcement.textContent = message; },
    });
  } else if (location.hash === "#/decision-groups") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    setActiveNav("decision-groups");
    document.title = "Review together · Agent OS";
    await loadDecisionGroups(main, () => expectedRouteVersion === routeVersion, {
      csrf: csrfToken,
      announce: (message) => { announcement.textContent = message; },
    });
  } else if (location.hash === "#/tool-calls") {
    restoreExpandedHome = false;
    restoreExpandedBuilds = false;
    setActiveNav("tool-calls");
    document.title = "Held calls · Agent OS";
    await loadToolInterrupts(main, () => expectedRouteVersion === routeVersion, {
      csrf: csrfToken,
      announce: (message) => { announcement.textContent = message; },
    });
  } else if (restoreExpandedHome && homeItems.length) {
    restoreExpandedHome = false;
    renderHome(homeItems, "ready", { scroll: returnScroll });
    announcement.textContent = `${homeItems.length} Work records shown.`;
  } else {
    restoreExpandedBuilds = false;
    await loadHome(expectedRouteVersion);
  }
}

dialog?.addEventListener("cancel", (event) => {
  event.preventDefault();
  dialog.close("cancel");
});
dialog?.querySelector("#confirm-handoff")?.addEventListener("click", async (event) => {
  if (!currentWork) return;
  const work = currentWork;
  event.currentTarget.disabled = true;
  try {
    const result = await handleWork(
      work.id, csrfToken(), work.revision.digest,
    );
    dialog.close("accepted");
    const id = buildId(result.build || result.existing_build || result);
    if (id) setRoute(`#/builds/${encodeURIComponent(id)}`);
    else if (result.job_id) setRoute(`#/builds/planning/job/${encodeURIComponent(result.job_id)}`);
    else if (result.conversation_id) setRoute(`#/builds/planning/conversation/${encodeURIComponent(result.conversation_id)}`);
    else announcement.textContent = "Planning could not be opened.";
  } catch (_error) {
    announcement.textContent = "Planning could not be requested. Your Work is unchanged.";
  } finally {
    event.currentTarget.disabled = false;
  }
});
document.querySelectorAll(
  "a.brand, a[data-product-nav='work']",
).forEach((link) => {
  link.href = `${location.pathname}${location.search}`;
});
window.addEventListener("hashchange", route);
route();
