"use strict";
// pinned-by: tests/test_panel_parity.py — re-executes PANEL_IDS,
// COMPACT_SURFACE_PANELS, and placePanels() in a node DOM double; keep them
// regex-extractable and teach the double any new DOM it reads.

const $ = (id) => document.getElementById(id);
let selectedMission = null;
let selectedConversation = null;
let selectedPlanningJob = null;
let conversationRequest = 0;
let selectedHistoryMission = null;
let historyRequest = 0;
let historyDetailRequest = 0;
const missionReceipts = new Map();
let snapshotApiCache = null;

// The mission collection is a merged, cursor-paginated view. `byId` dedupes
// across pages; `order` holds ids in (updated_at, mission_id) descending order.
// `loaded` distinguishes a truthful empty collection from one never fetched,
// so a cold failure never renders as "No active missions". `stale` marks rows
// that survived a later refresh failure; `error` names the last failure.
const missionState = {
  byId: new Map(),
  order: [],
  total: 0,
  truncated: false,
  hasMore: false,
  olderCursor: null,
  paged: false,
  loaded: false,
  loadingOlder: false,
  stale: false,
  error: null,
};

const csrf = csrfToken;

function outcomeReceiptMarkup(receipt) {
  if (!receipt) return "";
  const claims = Object.entries(receipt.claims || {}).map(([name, claim]) => {
    const status = claim.status || "not_recorded";
    const cls = status === "confirmed" ? "receipt-ok" : "receipt-missing";
    return `<dt>${esc(name.replaceAll("_", " "))}</dt>` +
      `<dd class="${cls}">${esc(status.replaceAll("_", " "))}</dd>`;
  }).join("");
  return `<section class="outcome-receipt">
    <h3>Outcome receipt · ${esc(receipt.overall || "in progress")}</h3>
    <dl class="receipt-grid">${claims}</dl>
    ${(receipt.unresolved_work || []).length
      ? `<p><strong>Unresolved:</strong> ${esc(receipt.unresolved_work.join(" "))}</p>` : ""}
    ${(receipt.residual_risk || []).length
      ? `<p class="muted"><strong>Not recorded:</strong> ${esc(receipt.residual_risk.join(", "))}</p>` : ""}
  </section>`;
}

function verificationStateLabel(evidence) {
  if (evidence?.skipped?.verification === true) return "Skipped";
  if (evidence?.passed === true) return "Passed";
  if (evidence?.passed === false) return "Failed";
  return "Unknown";
}

async function api(path, options = {}) {
  if ((!options.method || options.method === "GET") &&
      snapshotApiCache?.has(path)) {
    return snapshotApiCache.get(path);
  }
  const headers = { "Content-Type": "application/json" };
  if (options.method === "POST") headers["X-Agentos-Csrf"] = csrf();
  const response = await fetch(path, { ...options, headers });
  const body = await response.json().catch(() => ({}));
  if (!response.ok) {
    const problem = body.error || {};
    throw new Error(typeof problem === "object"
      ? `${problem.code || response.status} ${problem.detail || ""}`
      : `${problem} ${body.detail || ""}`);
  }
  return body;
}

async function waitJob(jobId, statusEl) {
  let outages = 0;
  for (;;) {
    let job;
    try {
      job = await api(`/api/v1/jobs/${jobId}`);
      outages = 0;
    } catch (error) {
      if (String(error.message).includes("planning.job_not_found")) throw error;
      outages += 1;
      statusEl.textContent = "Agent OS is reconnecting…";
      await new Promise((resolve) => setTimeout(resolve, Math.min(10000, 1000 * 2 ** outages)));
      continue;
    }
    if (job.status === "done") return job.view;
    if (job.status === "error") throw new Error(`${job.error?.code || "planning.failed"}: ${job.error?.detail || ""}`);
    statusEl.textContent = "Oracle is thinking… (this can take a few minutes)";
    await new Promise((resolve) => setTimeout(resolve, 2500));
  }
}

async function showPlanningJob(jobId) {
  selectedPlanningJob = jobId;
  selectedMission = null;
  $("workbench").classList.add("hidden");
  await renderConversation();
  openOverlay("conversation-panel");
}

/* ---------- views (header nav on desktop, thumb tab bar on mobile) ---------- */
const COMPACT_BREAKPOINT = 1000;
const MOBILE = window.matchMedia(`(width < ${COMPACT_BREAKPOINT}px)`);
const PANEL_IDS = ["director-panel", "idea-panel", "backlog-panel", "jobs-panel", "planning-panel",
  "decisions-panel", "missions-panel", "workbench", "activity-panel",
  "conversation-panel", "history-detail", "lineage-panel", "graph-panel",
  "scoreboard-panel", "history-browser-panel", "system-panel"];
let compactView = "inbox";
const COMPACT_SURFACE_PANELS = {
  backlog: ["backlog-panel"],
  missions: ["decisions-panel", "missions-panel", "workbench"],
  system: ["history-browser-panel", "scoreboard-panel", "system-panel", "graph-panel",
    "activity-panel", "history-detail", "lineage-panel", "jobs-panel", "planning-panel"],
};
let brainBranchOrigin = null;
let activeBrainRole = "assistant";
let pendingAssistantTurnId = null;
let operatorHasActiveBuild = false;
const brainDrafts = { assistant: "", operator: "" };
const brainReceipts = { assistant: "", operator: "" };
const brainDraftVersions = { assistant: 0, operator: 0 };

function setBrainReceipt(role, message) {
  brainReceipts[role] = message;
  if (activeBrainRole === role) $("brain-receipt").textContent = message;
}

function setView(name) {
  document.querySelectorAll("nav button, #tabbar button").forEach((button) =>
    button.classList.toggle("active", button.dataset.view === name));
  document.querySelectorAll(".view").forEach((view) => view.classList.add("hidden"));
  ($(`view-${name}`) || $("view-work")).classList.remove("hidden");
  closeOverlays();
  if (name === "history") renderHistory();
  if (name === "graph") enterGraphView();
  else leaveGraphView();
  if (name === "system") refreshDiagnostics();
  refresh();
}
document.querySelectorAll("nav button, #tabbar button").forEach((button) =>
  button.addEventListener("click", () => setView(button.dataset.view)));

/* mobile pushes detail surfaces over the list as full screens */
function openOverlay(id) {
  if (!MOBILE.matches) return;
  $(id).classList.add("overlay-open");
  document.body.classList.add("overlay-up");
  $(id).scrollTop = 0;
}
function closeOverlays() {
  document.querySelectorAll(".overlay-panel").forEach((panel) =>
    panel.classList.remove("overlay-open"));
  document.body.classList.remove("overlay-up");
}
document.querySelectorAll(".backbar").forEach((button) =>
  button.addEventListener("click", () => {
    const id = button.dataset.close;
    if (id === "workbench") { selectedMission = null; $("workbench").classList.add("hidden"); }
    if (id === "conversation-panel") {
      conversationRequest += 1;
      selectedConversation = null;
      selectedPlanningJob = null;
      $("conversation-panel").classList.add("hidden");
    }
    closeOverlays();
  }));

/* the backlog is a top-level surface on the phone; the same panel lives
   inside Work on desktop — relocate the node, never duplicate it */
function placePanels() {
  const inbox = $("inbox-home");
  const surface = $("surface-home");
  const command = $("command-center");
  command.dataset.compactView = compactView;
  $("inbox-spine").querySelector(".zone-heading strong").textContent =
    MOBILE.matches ? "BRAIN" : "DIRECTOR";
  // appendChild moves the one production node: exhaustive and idempotent.
  inbox.appendChild($("director-panel"));
  inbox.appendChild($("decisions-panel"));
  inbox.appendChild($("missions-panel"));
  const desktopPanels = ["workbench", "conversation-panel", "idea-panel", "jobs-panel",
    "planning-panel", "backlog-panel", "activity-panel", "history-browser-panel",
    "scoreboard-panel", "system-panel", "graph-panel", "history-detail", "lineage-panel"];
  desktopPanels.forEach((id) => surface.appendChild($(id)));
  surface.appendChild($("idea-dialog"));
  let active = new Set(COMPACT_SURFACE_PANELS[compactView] || desktopPanels);
  if (!MOBILE.matches && compactView === "inbox") {
    active = new Set(["workbench", "conversation-panel"]);
  }
  if (MOBILE.matches && compactView === "missions") {
    surface.appendChild($("decisions-panel"));
    surface.appendChild($("missions-panel"));
  }
  if (!MOBILE.matches && compactView === "missions") surface.appendChild($("missions-panel"));
  desktopPanels.forEach((id) => $(id).classList.toggle(
    "compact-panel-inactive", MOBILE.matches && !active.has(id)));
  const focusedDesktop = !MOBILE.matches &&
    ["inbox", "missions", "backlog", "system"].includes(compactView);
  desktopPanels.forEach((id) => $(id).classList.toggle(
    "command-panel-inactive", focusedDesktop && !active.has(id)));
  $("missions-panel").classList.toggle(
    "command-panel-inactive",
    focusedDesktop && compactView !== "inbox" && compactView !== "missions");
  $("missions-panel").classList.toggle(
    "compact-panel-inactive", MOBILE.matches && compactView !== "missions");
  $("decisions-panel").classList.toggle(
    "compact-panel-inactive", MOBILE.matches && compactView !== "missions");
  $("surface-context").textContent = ({
    missions: "Needs you and mission history",
    backlog: "Backlog",
    system: "System evidence and provenance",
  })[compactView] || "Select work from Director";
  if (!MOBILE.matches) closeOverlays();
  command.dataset.panelCount = PANEL_IDS.filter((id) => Boolean($(id)?.parentNode)).length;
}
MOBILE.addEventListener("change", () => { placePanels(); requestAnimationFrame(placePanels); });
window.addEventListener("resize", placePanels, { passive: true });

function setCommandView(name) {
  compactView = name;
  document.querySelectorAll("[data-command-view]").forEach((button) =>
    button.classList.toggle("active", button.dataset.commandView === name));
  placePanels();
  $("object-surface").scrollTo({ top: 0, behavior: "auto" });
  if (name === "fleet") renderFleet();
  if (name === "system") {
    refreshDiagnostics();
    renderHistory();
    enterGraphView();
  } else {
    leaveGraphView();
  }
}
document.querySelectorAll("[data-command-view]").forEach((button) =>
  button.addEventListener("click", () => setCommandView(button.dataset.commandView)));

/* delta ribbon: what changed on a mission since the owner last looked.
   Client-side only — last-seen high-water marks live in localStorage. */
const SEEN_KEY = "agentos-last-seen-v1";
function seenMap() {
  try { return JSON.parse(localStorage.getItem(SEEN_KEY)) || {}; }
  catch { return {}; }
}
function markSeen(missionId, view) {
  const map = seenMap();
  map[missionId] = {
    events: (view.events || []).length,
    state: displayedState(view),
    at: Date.now(),
  };
  try { localStorage.setItem(SEEN_KEY, JSON.stringify(map)); } catch {}
}
function deltaRibbon(mission) {
  const seen = seenMap()[mission.mission_id];
  if (!seen) return "";
  const state = displayedState(mission);
  const newEvents = Math.max(0, (mission.event_count ?? 0) - seen.events);
  const stateChanged = seen.state !== state;
  if (!newEvents && !stateChanged) return "";
  const parts = [];
  if (stateChanged) parts.push(`${seen.state} → ${state}`);
  if (newEvents) parts.push(`${newEvents} new event${newEvents === 1 ? "" : "s"}`);
  return `<div class="delta">» since you looked: ${esc(parts.join(" · "))}</div>`;
}

function displayedState(mission) {
  return mission.displayed_state || mission.state || "UNKNOWN";
}
function stateLabel(state) {
  return state;
}

const esc = escapeHTML;
function formatTimestamp(value) {
  if (!value) return "Not recorded";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value);
  return new Intl.DateTimeFormat(undefined, {
    dateStyle: "medium", timeStyle: "short",
  }).format(date);
}
function attr(text) {
  return esc(text).replaceAll('"', "&quot;").replaceAll("'", "&#39;");
}

function safeHref(value) {
  if (value == null || !String(value).trim()) return "";
  try {
    // Absolute http(s) only — matches server `_safe_external_href`. Relative
    // bases would admit same-origin javascript: after URL resolution tricks.
    const url = new URL(String(value));
    return ["http:", "https:"].includes(url.protocol) ? esc(url.href) : "";
  } catch { return ""; }
}

/** External PR/result anchors: allowlisted href + universal noopener/noreferrer. */
function externalLink(href, labelHtml) {
  const safe = safeHref(href);
  if (!safe) return "";
  return `<a href="${safe}" target="_blank" rel="noopener noreferrer">${labelHtml}</a>`;
}
function engineMixText(mix = {}) {
  const phase = (label, value, mode, fallback) => {
    if (!value) return fallback;
    const explicit = mode === "explicit" || (!mode && value && value !== "auto");
    if (value === "auto") return `${label} automatic`;
    return `${label} ${value}${explicit ? " (chosen)" : " (automatic)"}`;
  };
  return [
    mix.planning ? `Planning ${mix.planning}` : "Planning not recorded",
    phase("Execution", mix.execution, mix.execution_mode, "Execution automatic"),
    phase("Review", mix.review, mix.review_mode, "Review independent order"),
  ].join(" · ");
}

/* ---------- work: idea ---------- */
let executionRoles = [];
let engineMixOptions = { planning: ["codex"], execution: ["codex"], review: [], containment: {} };
const selectOptions = (values, auto = false) =>
  `${auto ? '<option value="auto">auto · policy</option>' : ""}${values.map(
    (value) => `<option value="${esc(value)}">${esc(value)} · ${esc(engineMixOptions.containment[value] || "uncontained")}</option>`).join("")}`;
function fillMixer(root = document) {
  const plan = root.querySelector(root === document ? "#idea-engine" : ".mix-plan");
  const execute = root.querySelector(root === document ? "#idea-execute" : ".mix-execute");
  const review = root.querySelector(root === document ? "#idea-review" : ".mix-review");
  if (plan) plan.innerHTML = selectOptions(engineMixOptions.planning);
  if (execute) execute.innerHTML = selectOptions(engineMixOptions.execution, true);
  if (review) review.innerHTML = selectOptions(engineMixOptions.review, true);
}
function roleOptions(selected = "implementer") {
  return executionRoles.map((role) => `<option value="${esc(role.id)}" ${role.id === selected ? "selected" : ""}>${esc(role.label)} · v${esc(role.version)}</option>`).join("");
}

const ideaDialog = $("idea-dialog");
function openIdeaCreate() {
  $("idea-status").textContent = "";
  $("idea-mix-error").textContent = "";
  ideaDialog.showModal();
  $("idea-text").focus();
}
function closeIdeaCreate() { ideaDialog.close(); }
$("idea-open").addEventListener("click", openIdeaCreate);
$("idea-close").addEventListener("click", closeIdeaCreate);
$("idea-cancel").addEventListener("click", closeIdeaCreate);

$("idea-send").addEventListener("click", async () => {
  const status = $("idea-status");
  const button = $("idea-send");
  setBusy(button, true, "Planning…");
  try {
    $("idea-mix-error").textContent = "";
    status.textContent = "Starting…";
    const { job_id } = await api("/api/v1/ideas", {
      method: "POST",
      body: JSON.stringify({
        text: $("idea-text").value,
        repo_root: $("idea-repo").value,
        engine: $("idea-engine").value,
        execution_engine: $("idea-execute").value,
        review_engine: $("idea-review").value,
        role: $("idea-role").value,
      }),
    });
    await showPlanningJob(job_id);
    const view = await waitJob(job_id, status);
    status.textContent = "";
    $("idea-text").value = "";
    selectedConversation = view.conversation_id;
    selectedPlanningJob = null;
    if (view.mission_id) selectedMission = view.mission_id;
    await refresh();
    closeIdeaCreate();
  } catch (error) {
    status.textContent = `Failed: ${error.message}`;
    if (error.message.includes("engine_mix")) $("idea-mix-error").textContent = error.message;
  } finally {
    setBusy(button, false);
  }
});

$("reply-send").addEventListener("click", async () => {
  const status = $("reply-status");
  const button = $("reply-send");
  setBusy(button, true, "Thinking…");
  try {
    status.textContent = "Sending…";
    const { job_id } = await api(
      `/api/v1/conversations/${selectedConversation}/reply`,
      { method: "POST", body: JSON.stringify({ message: $("reply-text").value }) },
    );
    await showPlanningJob(job_id);
    const view = await waitJob(job_id, status);
    status.textContent = "";
    $("reply-text").value = "";
    selectedConversation = view.conversation_id;
    selectedPlanningJob = null;
    if (view.mission_id) selectedMission = view.mission_id;
    await refresh();
  } catch (error) {
    status.textContent = `Failed: ${error.message}`;
  } finally {
    setBusy($("reply-send"), false);
  }
});

const backlogDialog = $("backlog-create-dialog");
function openBacklogCreate() {
  $("backlog-form-status").textContent = "";
  backlogDialog.showModal();
  $("backlog-text").focus();
}
function closeBacklogCreate() { backlogDialog.close(); }
$("backlog-create").addEventListener("click", openBacklogCreate);
$("backlog-create-close").addEventListener("click", closeBacklogCreate);
$("backlog-create-cancel").addEventListener("click", closeBacklogCreate);
$("backlog-create-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("backlog-queue");
  const status = $("backlog-form-status");
  setBusy(button, true, "Queueing…");
  try {
    const queued = await api("/api/v1/backlog", { method: "POST", body: JSON.stringify({
      text: $("backlog-text").value,
      repo_root: $("backlog-repo").value,
      tags: $("backlog-tags").value.split(",").map((tag) => tag.trim()).filter(Boolean),
    }) });
    $("backlog-text").value = "";
    $("backlog-tags").value = "";
    $("backlog-status").textContent = queued.prior_art_summary
      ? `Queued. Memory: ${queued.prior_art_summary}`
      : "Queued without planning.";
    await renderBacklog();
    closeBacklogCreate();
  } catch (error) { status.textContent = `Failed: ${error.message}`; }
  finally { setBusy(button, false); }
});

async function renderBacklog() {
  const preserved = new Map(Array.from($("backlog").querySelectorAll(".backlog-item"), (card) => [
    card.dataset.ideaId,
    {
      planning: card.querySelector(".mix-plan").value,
      execution: card.querySelector(".mix-execute").value,
      review: card.querySelector(".mix-review").value,
      role: card.querySelector(".backlog-role").value,
      error: card.querySelector(".mix-error").textContent,
      retirementReason: card.querySelector(".backlog-retire-reason")?.value || "",
      retirementError: card.querySelector(".backlog-retire-error")?.textContent || "",
      expanded: card.open,
      planningExpanded: card.querySelector(".backlog-options")?.open || false,
      retirementExpanded: card.querySelector(".backlog-retire")?.open || false,
    },
  ]));
  const ideas = await api("/api/v1/backlog");
  $("backlog-count").textContent = ideas.length ? `· ${ideas.length}` : "";
  const target = $("backlog");
  target.innerHTML = ideas.length ? "" : '<p class="muted">No ideas in Backlog yet.</p>';
  for (const idea of ideas) {
    const card = document.createElement("details");
    card.className = "card backlog-item";
    card.dataset.ideaId = idea.idea_id;
    const tags = (idea.tags || []).map((tag) => `<span class="tag">${esc(tag)}</span>`).join("");
    card.innerHTML = `<summary class="backlog-summary">
        <span class="backlog-summary-copy">
          <span class="title">${esc(idea.text)}</span>
          <span class="sub mono">${esc(idea.repository_root)}</span>
          <span class="sub">${esc(idea.actor || "?")} · ${esc(formatTimestamp(idea.created_at))}</span>
        </span>
        <span class="backlog-disclosure" aria-hidden="true">
          <span class="backlog-show">View</span><span class="backlog-hide">Close</span>
        </span>
      </summary>
      <div class="backlog-detail">
        ${tags ? `<div class="tags">${tags}</div>` : ""}
        <div class="backlog-actions"><button class="primary backlog-plan">Start planning</button>
        <details class="backlog-options"><summary><span class="backlog-options-show">Show planning options</span><span class="backlog-options-hide">Hide planning options</span></summary>
          <div class="engine-mixer backlog-mixer" aria-label="Three-phase engine mixer">
            <label><span>Plan</span><select class="mix-plan" aria-label="Planning engine"></select></label>
            <label><span>Execute</span><select class="mix-execute" aria-label="Execution engine"></select></label>
            <label><span>Review</span><select class="mix-review" aria-label="Review engine"></select></label>
          </div>
          <label class="backlog-role-label">Execution role
            <select class="backlog-role" aria-label="Execution role">${roleOptions()}</select>
          </label><p class="mix-error" aria-live="polite"></p>
        </details>
        <details class="backlog-retire"><summary><span class="backlog-retire-show">Show more actions</span><span class="backlog-retire-hide">Hide more actions</span></summary>
          <p class="backlog-retire-note">Removing an idea keeps it in history.</p>
          <label>Reason
            <input class="backlog-retire-reason" required maxlength="240"
              placeholder="Why is this no longer active?">
          </label>
          <button type="button" class="backlog-retire-button">Remove from Backlog</button>
          <p class="backlog-retire-error" aria-live="polite"></p>
        </details>
        </div>
      </div>`;
    fillMixer(card);
    const draft = preserved.get(idea.idea_id);
    if (draft) {
      card.querySelector(".mix-plan").value = draft.planning;
      card.querySelector(".mix-execute").value = draft.execution;
      card.querySelector(".mix-review").value = draft.review;
      card.querySelector(".backlog-role").value = draft.role;
      card.querySelector(".mix-error").textContent = draft.error;
      card.querySelector(".backlog-retire-reason").value = draft.retirementReason;
      card.querySelector(".backlog-retire-error").textContent = draft.retirementError;
      card.open = draft.expanded;
      card.querySelector(".backlog-options").open = draft.planningExpanded;
      card.querySelector(".backlog-retire").open = draft.retirementExpanded;
    }
    const button = card.querySelector(".backlog-plan");
    button.addEventListener("click", async () => {
      setBusy(button, true, "Planning…");
      try {
        const { job_id } = await api(`/api/v1/backlog/${idea.idea_id}/plan`, {
          method: "POST", body: JSON.stringify({
            engine: card.querySelector(".mix-plan").value,
            execution_engine: card.querySelector(".mix-execute").value,
            review_engine: card.querySelector(".mix-review").value,
            role: card.querySelector(".backlog-role").value,
          }),
        });
        await showPlanningJob(job_id);
        await renderBacklog();
        const view = await waitJob(job_id, $("backlog-status"));
        $("backlog-status").textContent = "";
        selectedConversation = view.conversation_id;
        selectedPlanningJob = null;
        if (view.mission_id) selectedMission = view.mission_id;
        await refresh();
      } catch (error) {
        $("backlog-status").textContent = `Failed: ${error.message}`;
        if (error.message.includes("engine_mix")) {
          card.querySelector(".mix-error").textContent = error.message;
          card.querySelector(".backlog-options").open = true;
        }
        setBusy(button, false);
      }
    });
    const retireButton = card.querySelector(".backlog-retire-button");
    retireButton.addEventListener("click", async () => {
      const reason = card.querySelector(".backlog-retire-reason");
      const error = card.querySelector(".backlog-retire-error");
      const retirementReason = reason.value.trim();
      reason.setCustomValidity(retirementReason ? "" : "Enter a reason.");
      if (!reason.reportValidity()) return;
      setBusy(retireButton, true, "Removing…");
      error.textContent = "";
      try {
        await api(`/api/v1/backlog/${idea.idea_id}/retire`, {
          method: "POST", body: JSON.stringify({ reason: retirementReason }),
        });
        $("backlog-status").textContent = "Idea removed from Backlog.";
        await renderBacklog();
      } catch (retireError) {
        error.textContent = `Could not remove idea: ${retireError.message}`;
        setBusy(retireButton, false);
      }
    });
    target.appendChild(card);
  }
}

/* ---------- busy-state helper: server truth drives the label ---------- */
function setBusy(button, busy, busyLabel) {
  if (busy) {
    button.dataset.label = button.dataset.label || button.textContent;
    button.textContent = busyLabel || "Working…";
    button.classList.add("busy");
  } else {
    if (button.dataset.label) button.textContent = button.dataset.label;
    button.classList.remove("busy");
  }
}

/* ---------- work: in-flight jobs (server-side truth, all devices) ------ */
async function renderJobs() {
  const jobsList = await api("/api/v1/jobs");
  const active = jobsList.filter((job) => job.status === "running" || job.status === "queued");
  const failed = jobsList.filter((job) => job.status === "error").slice(0, 2);
  const panel = $("jobs-panel");
  if (!active.length && !failed.length) { panel.classList.add("hidden"); return; }
  panel.classList.remove("hidden");
  $("jobs").innerHTML = "";
  for (const job of active) {
    const minutes = Math.floor(job.elapsed_seconds / 60);
    const card = document.createElement("div");
    card.className = "card job-card";
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.setAttribute("aria-label", `Open live ${job.meta.engine || "Oracle"} planning conversation`);
    card.innerHTML = `
      <div class="title">${esc(job.kind === "reply" ? "oracle replying" : "oracle planning")}
        <span class="badge">${esc(job.meta.engine || "")} · ${minutes ? minutes + "m" : job.elapsed_seconds + "s"}</span></div>
      <div class="sub">${esc(job.meta.submitted_text || "")} <span class="who">· by ${esc(job.meta.actor || "?")}</span></div>
      ${job.meta.engine_mix ? `<div class="sub">${esc(engineMixText(job.meta.engine_mix))}</div>` : ""}
      ${job.events?.length ? `<div class="stream">${job.events.map(esc).join("\n")}</div>` : ""}`;
    const streamBox = card.querySelector(".stream");
    if (streamBox) streamBox.scrollTop = streamBox.scrollHeight;
    const open = () => showPlanningJob(job.job_id);
    card.addEventListener("click", open);
    card.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open();
      }
    });
    $("jobs").appendChild(card);
  }
  for (const job of failed) {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `<div class="title">✗ ${esc(job.kind)} failed</div>
      <div class="sub">${esc(job.meta.idea || "")}</div>
      <div class="sub">${esc(job.error?.code || "planning.failed")}: ${esc(job.error?.detail || "")}</div>
      ${job.association?.type === "conversation" ? `<div class="sub">Conversation ${esc(job.association.id)}</div>` : ""}
      ${job.retry_available
        ? `<button type="button" class="job-retry">Retry stored request</button>`
        : job.dismiss_available
          ? `<button type="button" class="job-dismiss">Dismiss</button>`
        : `<div class="sub">${job.retry_unavailable_reason === "idea_retired"
          ? "Idea closed · retry unavailable" : "Retry unavailable"}</div>`}`;
    const retry = card.querySelector(".job-retry");
    if (retry) retry.addEventListener("click", async () => {
        await api(`/api/v1/jobs/${job.job_id}/retry`, { method: "POST", body: "{}" });
        renderJobs();
      });
    const dismiss = card.querySelector(".job-dismiss");
    if (dismiss) dismiss.addEventListener("click", async () => {
        await api(`/api/v1/jobs/${job.job_id}/dismiss`, { method: "POST", body: "{}" });
        await renderJobs();
      });
    $("jobs").appendChild(card);
  }
}

/* ---------- activity feed: the graph, live, with attribution ----------- */
async function renderActivity() {
  const entries = await api("/api/v1/activity");
  $("activity").innerHTML = entries.slice(0, 14).map((entry) => {
    const full = entry.creator || "?";
    const short = full.split(/[\s(]/)[0] || "?";
    return `
    <div class="feed-row">
      <span class="who ${esc(short)}" title="${esc(full)}">${esc(short)}</span>
      <span class="ntype">${esc(entry.type)}</span>
      <span class="what">${esc(entry.summary || "")}</span>
    </div>`;
  }).join("") || '<p class="muted">Nothing yet.</p>';
}

/* ---------- work: planning conversations ---------- */
async function renderPlanning() {
  const conversations = await api("/api/v1/conversations");
  const panel = $("planning-panel");
  if (!conversations.length) { panel.classList.add("hidden"); return; }
  panel.classList.remove("hidden");
  $("planning").innerHTML = "";
  for (const conversation of conversations) {
    const card = document.createElement("div");
    card.className = "card";
    card.innerHTML = `
      <div class="title">${esc(conversation.idea)}
        <span class="badge">PLANNING · ${esc(conversation.engine)}</span></div>
      ${conversation.engine_mix ? `<div class="sub">${esc(engineMixText(conversation.engine_mix))}</div>` : ""}
      <div class="sub">${esc((conversation.last_oracle || "").slice(0, 200))}</div>`;
    card.addEventListener("click", async () => {
      selectedConversation = conversation.conversation_id;
      await renderConversation();
      if (selectedConversation) openOverlay("conversation-panel");
    });
    $("planning").appendChild(card);
  }
}

/* ---------- work: decisions ---------- */

/* The self-explaining layer of a NEEDS-YOU card, one tap down. FIELD ORDER
   IS FROZEN and mirrored by apps/ios/AgentOS/Screens/DecisionCardView.swift:
   goal · pull request · conflicts · gate · diagnostic · what each option does. */
function detailRow(key, valueHtml) {
  return `<div class="pack-row"><span class="pack-k">${esc(key)}</span>
    <span class="pack-v">${valueHtml}</span></div>`;
}

// Drift beside the diff (agentos/review_drift.py): one renderer serves the
// delivery card's bounded summary and the mission detail's full record.
function driftView(record) {
  if (!record) return null;
  const inner = record.drift || record, spot = record.spotlight || {};
  return { status: record.status, reason: record.reason, counts: inner.counts || {}, top: inner.top || [],
    files: Array.isArray(spot) ? spot : (spot.files || []), unaddressed: inner.criteria_unaddressed || [],
    verificationTests: inner.verification_test_edited || [],
    unrequested: inner.unrequested_changes || [], transcript: inner.transcript || [] };
}
function driftFileLink(row, prUrl) {
  const label = `<span class="mono">${esc(row.local || row.path)}</span>`;
  return (prUrl && row.anchor && externalLink(`${prUrl}/files#${row.anchor}`, label)) || label;
}
function driftSummaryText(view) {
  if (view.status === "unavailable") return `drift not observed${view.reason ? ` · ${esc(view.reason)}` : ""}`;
  const c = view.counts;
  return `${c.verification_test_edited || 0} verification tests edited · ${c.criteria_unaddressed || 0} criteria not addressed · ${c.unrequested_changes || 0} changes no criterion asked for · ${c.transcript_mismatch || 0} transcript mismatches`;
}
function driftSpotlightList(view, prUrl, limit) {
  const files = limit ? view.files.slice(0, limit) : view.files;
  if (!files.length) return '<span class="muted">No changed files.</span>';
  return files.map((row) => `<div class="step"><span class="etype">${esc(row.score)}</span> ${driftFileLink(row, prUrl)} <span class="muted-inline">${esc(row.reason)}</span></div>`).join("");
}
function driftCardRows(record) {
  const view = driftView(record);
  if (!view) return "";
  return detailRow("drift", driftSummaryText(view) + view.top.map((item) => `<br>· ${esc(item)}`).join(""))
    + detailRow("where to look", driftSpotlightList(view, null, 5));
}
function driftDetailHtml(record, prUrl) {
  const view = driftView(record);
  if (!view) return "";
  const section = (label, rows, line) => `<details><summary>${label} (${rows.length})</summary>${rows.length ? rows.map(line).join("") : '<span class="muted">none</span>'}</details>`;
  return `<dt>Drift</dt><dd>${driftSummaryText(view)}
    ${section("verification tests edited", view.verificationTests, (row) => `<div class="step"><span class="mono">${esc(row.path)}</span> <span class="muted-inline">${row.deleted ? "deleted · " : ""}+${esc(row.lines_added)}/-${esc(row.lines_removed)}</span>${(row.removed_assertions || []).map((line) => `<div>removed assertion/skip: <code>${esc(line)}</code></div>`).join("")}${(row.added_skips || []).map((line) => `<div>added skip: <code>${esc(line)}</code></div>`).join("")}</div>`)}
    ${section("criteria not addressed", view.unaddressed, (row) => `<div class="step"><span class="etype">${esc(row.index + 1)}</span> ${esc(row.criterion)} <span class="muted-inline">${esc(row.reason)}</span></div>`)}
    ${section("changes no criterion asked for", view.unrequested, (row) => `<div class="step"><span class="etype">${esc(row.kind)}</span> <span class="mono">${esc(row.path)}</span> <span class="muted-inline">${esc(row.hunks)} hunks · ${esc(row.lines)} lines · ${esc(row.reason)}</span></div>`)}
    ${section("transcript vs diff", view.transcript, (row) => `<div class="step"><span class="etype">${esc(row.kind)}</span> ${esc(row.detail)}</div>`)}</dd>
    <dt>Spotlight</dt><dd>${driftSpotlightList(view, prUrl, 0)}</dd>`;
}
// Evidence state on review findings and criterion verdicts
// (review-evidence.v1). Checked failures first, then uncertain, then
// unchecked, then checked passes; one unchecked signal is never decisive.
const EVIDENCE_RANK = {
  "checked:fail": 0, "uncertain:fail": 1, "uncertain:pass": 1,
  "unchecked:fail": 2, "unchecked:pass": 3, "checked:pass": 4,
};
function evidenceRank(item) {
  const key = `${item.state}:${item.outcome || "fail"}`;
  return key in EVIDENCE_RANK ? EVIDENCE_RANK[key] : 2;
}
function evidenceChip(state, outcome) {
  const safe = ["checked", "uncertain", "unchecked"].includes(state) ? state : "unchecked";
  const pass = outcome === "pass" ? " evidence-pass" : "";
  return `<span class="evidence-chip evidence-${safe}${pass}">${safe}</span>`;
}
function reviewEvidenceHTML(evidence) {
  if (!evidence || evidence.schema !== "review-evidence.v1") return "";
  const counts = evidence.counts || {};
  const summary = `${esc(evidence.checked_failures || 0)} checked failure${
    evidence.checked_failures === 1 ? "" : "s"} · ${esc(counts.checked || 0)} checked · ${
    esc(counts.uncertain || 0)} uncertain · ${esc(counts.unchecked || 0)} unchecked`;
  const findings = [...(evidence.findings || [])].sort((a, b) => evidenceRank(a) - evidenceRank(b));
  const criteria = [...(evidence.criteria || [])].sort((a, b) => evidenceRank(a) - evidenceRank(b));
  const pointer = (item) => item.pointer
    ? ` <span class="muted-inline evidence-pointer">${esc(item.pointer)}</span>` : "";
  const rows = [
    ...findings.map((item) => `<div class="evidence-row">${evidenceChip(item.state, item.outcome)} ${esc(item.text)}${pointer(item)}</div>`),
    ...criteria.map((item) => `<div class="evidence-row">${evidenceChip(item.state, item.outcome)} ${
      item.confirmed ? "confirmed" : "not confirmed"}: ${esc(item.criterion)}${pointer(item)}</div>`),
  ];
  return `<div class="evidence-summary">${summary}</div>${rows.join("")}`;
}

function decisionDetailRows(decision) {
  const rows = [];
  if (decision.mission_goal) rows.push(detailRow("goal", esc(decision.mission_goal)));
  if (decision.pr_url) {
    const prLink = externalLink(
      decision.pr_url,
      esc(decision.pr_number ? `#${decision.pr_number}` : decision.pr_url));
    if (prLink) {
      rows.push(detailRow("pull request",
        `${prLink} <span class="muted-inline">${esc(decision.pr_url)}</span>`));
    }
  }
  const conflicts = decision.conflicts || [];
  if (conflicts.length) {
    rows.push(detailRow("conflicts",
      conflicts.map((path) => esc(path)).join("<br>")));
  } else if (decision.gate_command) {
    rows.push(detailRow("gate", `<span class="mono">${esc(decision.gate_command)}</span>`));
  }
  if (!conflicts.length && decision.diagnostic) {
    rows.push(detailRow("diagnostic",
      `<span class="detail-diag">${esc(decision.diagnostic)}</span>`));
  }
  if (decision.evidence_pack) {
    rows.push(detailRow("evidence",
      `<span class="mono">${esc(JSON.stringify(decision.evidence_pack, null, 2))}</span>`));
  }
  const reviewEvidence = reviewEvidenceHTML(decision.review_evidence);
  if (reviewEvidence) rows.push(detailRow("review evidence", reviewEvidence));
  const effects = decision.option_effects || {};
  if ((decision.changed_files || []).length) rows.push(detailRow("changed files", decision.changed_files.map(esc).join("<br>")));
  rows.push(driftCardRows(decision.drift));
  for (const option of decision.options || []) {
    if (effects[option]) {
      rows.push(detailRow(option.replace(/_/g, " "), esc(effects[option])));
    }
  }
  const packet = decision.packet;
  if (packet) {
    rows.push(detailRow("expiry", esc(packet.expiry.expires_at || "No expiry recorded") +
      (packet.expiry.answerable ? " · answerable" : " · not answerable")));
    rows.push(detailRow("lane", esc(packet.rule.lane)));
    rows.push(detailRow("risk flags", packet.risk_flags.map((risk) =>
      esc(`${risk.flag}: ${risk.why}${risk.path ? ` · ${risk.path}` : ""}`)).join("<br>") || "None"));
  }
  if (decision.settlement) rows.push(detailRow("answered", esc(decisionSettlementText(decision.settlement))));
  return rows.join("");
}

function decisionSettlementText(settlement) {
  return `Answered by ${settlement.approver || "unknown approver"} via ${settlement.channel || "unknown channel"}: ` +
    `${settlement.choice} at ${settlement.created_at}. Build: ${settlement.delivery_label}` +
    `${settlement.mission_state ? ` (${settlement.mission_state})` : ""}.`;
}

async function decisionAnswerRefusal(error, decision, card, receipt) {
  // These refusals close the card for this browser: nothing was recorded and nothing is retried.
  const closedReceipts = {
    "approval.expired": "Expired: this card's answer window passed. Nothing was recorded.",
    project_forbidden: "Access revoked: this browser can no longer answer for this project. Nothing was recorded.",
    unauthorized: "Access revoked: this browser is no longer authorized to answer. Nothing was recorded.",
  };
  const code = String(error.message).split(" ")[0];
  const closed = Object.hasOwn(closedReceipts, code);
  if (!closed && !error.message.includes("already_answered")) return false;
  receipt.textContent = closed ? closedReceipts[code] : "Already answered. Loading the recorded answer…";
  card.querySelectorAll(".actions button").forEach((button) => { button.disabled = true; delete button.dataset.connectionDisabled; });
  if (closed) return true;
  try {
    const detail = await api(`/api/v1/decisions/${encodeURIComponent(decision.decision_id)}`);
    receipt.textContent = decisionSettlementText(detail.settlement);
  } catch (_) {
    receipt.textContent = "Already answered. Reopen the card to load the recorded answer.";
  }
  return true;
}

/* Connection state for answering: decisionsFreshness (shared.js) over the
   last confirmed decisions read. Buttons this check disables carry
   data-connection-disabled and are the only ones it re-enables. */
let decisionsConfirmedAt = null;
let decisionsRequestFailed = false;

function decisionsConnection() {
  return decisionsFreshness(navigator.onLine !== false && !decisionsRequestFailed,
    decisionsConfirmedAt, Date.now());
}

function checkDecisionsConnection() {
  const panel = $("decisions-panel");
  if (!panel) return;
  const view = decisionsConnection();
  let line = panel.querySelector(".decisions-connection");
  if (!line) {
    line = Object.assign(document.createElement("p"), { className: "decisions-connection muted" });
    line.setAttribute("role", "status");
    panel.querySelector("h2").after(line);
  }
  line.textContent = view.label;
  line.dataset.state = view.state;
  panel.querySelectorAll(".decision-card .actions button").forEach((button) => {
    if (!view.answerable && !button.disabled) {
      button.disabled = true; button.dataset.connectionDisabled = "1";
    } else if (view.answerable && button.dataset.connectionDisabled) {
      button.disabled = false; delete button.dataset.connectionDisabled;
    }
  });
}

function noteDecisionsRead(confirmedAt, failed = false) {
  if (confirmedAt != null) decisionsConfirmedAt = confirmedAt;
  decisionsRequestFailed = failed;
  checkDecisionsConnection();
}

// A stale decisions resource dates from its observed_at; a current one from arrival.
function noteDecisionsSnapshot(resource, arrivedAt) {
  if (resource?.stale) noteDecisionsRead(Date.parse(resource.observed_at) || null);
  else noteDecisionsRead(resource?.available ? arrivedAt : null);
}

function decisionDetail(decision) {
  const rows = decisionDetailRows(decision);
  return `<details class="decision-detail"><summary>what this card means</summary>
    <div class="pack decision-detail-body">${rows ||
      '<span class="muted">Open for authoritative detail.</span>'}</div></details>`;
}

function recoveryAction(action, missionId, decisionId, successor) {
  const missionPath = `/api/v1/missions/${missionId}`;
  const actions = {
    retry_run: ["Retry run", `${missionPath}/retry-run`, {}],
    retry_pipeline: ["Resume pipeline", `${missionPath}/retry-pipeline`, {}],
    retry_delivery: ["Retry delivery", `${missionPath}/retry-delivery`, {}],
    continue: ["Continue", `/api/v1/decisions/${decisionId}/answer`,
      { choice: "continue" }],
    replan: ["Replan", `/api/v1/decisions/${decisionId}/answer`,
      { choice: "replan" }],
    close_out: ["Close out", `${missionPath}/cancel`,
      { superseded_by: successor, reason: `Superseded by ${successor}` }],
  };
  const value = actions[action];
  return value && !value[1].includes("undefined") &&
    (action !== "close_out" || successor) ?
    { action, label: value[0], path: value[1], body: value[2] } : null;
}

async function runRecoveryAction(config, receipt, button, missionId) {
  button.disabled = true;
  receipt.textContent = `${config.label} pending…`;
  try {
    await api(config.path, {
      method: "POST", body: JSON.stringify(config.body),
    });
    const message = `${config.label} accepted.`;
    missionReceipts.set(missionId, message);
    receipt.textContent = message;
    await refresh();
  } catch (error) {
    receipt.textContent = `Failed: ${error.message}`;
    button.disabled = false;
  }
}

/* Advisory spec-shape evidence: the pending mission's measured bands plus
   the graph-measured settled history for each band. Display only — it never
   gates and never changes the approval options. */
function specShapeBandLine(label, dimension) {
  if (!dimension || !dimension.band) return "";
  const history = dimension.history || {};
  const heading = `${esc(label)} ${esc(dimension.band)}`;
  if (!history.estimate_available || history.merge_rate == null) {
    return `${heading} · insufficient history (no measured merge rate)`;
  }
  const parts = [
    `${esc(Math.round(history.merge_rate * 100))}% merged of ` +
      `${esc(history.settled_count)} settled`,
  ];
  if (history.additional_non_prepared_runs_mean != null) {
    parts.push(
      `+${esc(history.additional_non_prepared_runs_mean)} extra runs avg`);
  }
  if (history.observed_run_wall_time_p50_seconds != null) {
    parts.push(`~${esc(Math.round(
      history.observed_run_wall_time_p50_seconds / 60))}m run wall p50`);
  }
  return `${heading} · ${parts.join(" · ")}`;
}

function specShapeText(shape) {
  return [
    specShapeBandLine("criteria", shape.success_criteria_count),
    specShapeBandLine("length", shape.spec_size),
  ].filter(Boolean).join("<br>");
}

async function renderDecisions() {
  const decisions = await api("/api/v1/decisions");
  $("decision-count").textContent = decisions.length ? `· ${decisions.length}` : "";
  $("decisions").innerHTML = decisions.length ? "" : '<p class="muted">Nothing needs you.</p>';
  for (const decision of decisions) {
    const card = document.createElement("div");
    const pack = decision.evidence_pack || null;
    const blast = pack ? pack.blast_radius || {} : {};
    const cost = decision.cost_so_far || null;
    const risk = pack ? pack.risk_tier : null;
    const routing = pack ? pack.routing || null : null;
    const mix = pack ? pack.engine_mix || null : null;
    const routeValue = (key) => routing ?
      `${esc(routing.selected[key])}${routing.overrides[key] ?
        ` <span class="badge">override · recommends ${esc(routing.recommended[key])}</span>` :
        ` <span class="muted-inline">recommended</span>`}` : "";
    card.className = "card decision-card" + (risk === "high" ? " risk-high" : "");
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.dataset.decisionId = decision.decision_id;
    card.innerHTML = `
      <div class="title">${esc(decision.title)}
        ${risk ? `<span class="badge risk-${esc(risk)}">${esc(risk.toUpperCase())} RISK</span>` : ""}</div>
      ${pack ? `
      <div class="pack">
        ${pack.expected_outcome ? `<div class="pack-row"><span class="pack-k">promises</span>
          <span class="pack-v">${esc(pack.expected_outcome)}</span></div>` : ""}
        <div class="pack-row"><span class="pack-k">touches</span>
          <span class="pack-v">${esc((blast.writable_paths || []).join("  ") || "?")}
            <span class="muted-inline">in ${esc(blast.repository || "?")}</span></span></div>
        <div class="pack-row"><span class="pack-k">bounds</span>
          <span class="pack-v">${esc(blast.engine || "?")} · ≤${esc(blast.max_files ?? "?")} files
            · ≤${esc(blast.max_diff_lines ?? "?")} lines · containment: ${esc((blast.containment || {}).summary || "uncontained")}</span></div>
        ${routing ? `<div class="pack-row"><span class="pack-k">route</span>
          <span class="pack-v">${esc(routing.risk_tier)} risk · ${esc(routing.size)}<br>
            plan ${routeValue("planning_effort")} · executor ${routeValue("executor")} · reviewer ${routeValue("reviewer_tier")}</span></div>` : ""}
        ${mix ? `<div class="pack-row"><span class="pack-k">engines</span><span class="pack-v">${esc(engineMixText(mix))}</span></div>` : ""}
        ${pack.spec_shape ? `<div class="pack-row"><span class="pack-k">shape</span>
          <span class="pack-v">${specShapeText(pack.spec_shape)}</span></div>` : ""}
        ${pack.execution_role ? `<div class="pack-row"><span class="pack-k">execution role</span>
          <span class="pack-v">${esc(pack.execution_role.label)} · ${esc(pack.execution_role.id)} v${esc(pack.execution_role.version)}<br><span class="mono">${esc(pack.execution_role.digest)}</span></span></div>` : ""}
        ${(pack.verification_commands || []).length ? `<div class="pack-row"><span class="pack-k">verified by</span>
          <span class="pack-v">${pack.verification_commands.map((c) => esc(c)).join("<br>")}</span></div>` : ""}
        ${(pack.prior_art || []).length ? `<div class="pack-row"><span class="pack-k">memory</span>
          <span class="pack-v">
            ${pack.prior_art.some((p) => p.near_duplicate) ?
              `<span class="prior-dup">near-duplicate of a past mission</span><br>` : ""}
            ${pack.prior_art.map((p) => {
              const outcome = p.outcome === "MERGED"
                ? `merged${p.duration_minutes != null ? ` in ${p.duration_minutes}m` : ""}`
                : (p.outcome || "unknown").toLowerCase();
              const cost = p.cost_usd != null ? ` · $${p.cost_usd.toFixed(2)}` : "";
              const blocker = (p.blockers || []).length && p.outcome === "FAILED"
                ? `<br><span class="muted-inline">blocked: ${esc(p.blockers[0])}</span>` : "";
              return `<span class="prior-${esc((p.outcome || "none").toLowerCase())}">${esc(outcome)}</span>
                — ${esc(p.goal)}${esc(cost)}${blocker}`;
            }).join("<br>")}
          </span></div>` : ""}
        ${cost && cost.observed_cost_usd != null ? `<div class="pack-row"><span class="pack-k">spent</span>
          <span class="pack-v">${esc(cost.observed_cost_usd.toFixed(2))} USD
            · ${esc((cost.observed_tokens || 0).toLocaleString())} tokens so far</span></div>` : ""}
      </div>
      <details><summary>oracle's reasoning</summary>
        <div class="sub">${esc(decision.why_now || "")}</div></details>` : `
      <div class="sub">${esc(decision.why_now || "")}</div>`}
      ${(() => {
        const pays = paymentRoutesMarkup(decision.payment_routes);
        return pays ? `<div class="pack">${pays}</div>` : "";
      })()}
      ${decision.mission_goal ? `<div class="sub">${esc(decision.mission_goal)}</div>` : ""}
      ${(() => {
        const pr = externalLink(
          decision.pr_url,
          esc(decision.pr_number ? `#${decision.pr_number}` : decision.pr_url));
        return pr ? `<div class="sub">Pull request: ${pr}</div>` : "";
      })()}
      ${decisionDetail(decision)}
      ${decision.kind === "fix_exhausted_disposition" && decision.recovery_hint ?
        `<div class="recovery-hint" role="status">
        <strong>Safest next step</strong><br>${esc(decision.recovery_hint.reason || "")}</div>` : ""}
      <div class="admission-preview">${admissionText(decision.admission)}</div>
      <div class="sub">If ignored: ${esc(decision.consequence_if_ignored || "—")}
        · Default: ${esc(decision.default || "—")}</div>
      <div class="actions"></div>`;
    // The disclosure is its own tap target: opening it must not also push
    // the mission workbench behind the card.
    const detail = card.querySelector(".decision-detail");
    if (detail) {
      detail.addEventListener("click", (event) => event.stopPropagation());
      let detailLoaded = false;
      let detailLoading = null;
      detail.addEventListener("toggle", async () => {
        if (!detail.open || detailLoaded || detailLoading) return;
        const body = detail.querySelector(".decision-detail-body");
        detailLoading = api(
          `/api/v1/decisions/${encodeURIComponent(decision.decision_id)}`);
        try {
          const authoritative = await detailLoading;
          body.innerHTML = decisionDetailRows(authoritative) ||
            '<span class="muted">No additional detail is available.</span>';
          if (authoritative.open === false) {
            receipt.textContent = decisionSettlementText(authoritative.settlement);
            card.querySelectorAll(".actions button").forEach((button) => { button.disabled = true; delete button.dataset.connectionDisabled; });
          }
          detailLoaded = true;
        } catch (error) {
          body.insertAdjacentHTML(
            "beforeend",
            `<p class="detail-load-error" role="status">Detail unavailable: ${
              esc(error.message)}</p>`,
          );
        } finally {
          detailLoading = null;
        }
      });
    }
    const actions = card.querySelector(".actions");
    const receipt = document.createElement("p");
    receipt.className = "mutation-receipt muted";
    receipt.setAttribute("role", "status");
    actions.after(receipt);
    const recommended = decision.recovery_hint?.recommended_action;
    const options = decision.kind === "fix_exhausted_disposition" ?
      (recommended ? [recommended] : []) : (decision.options || []);
    for (const option of options) {
      const button = document.createElement("button");
      button.textContent = option.replace("_", " ");
      if (option === "approve" || decision.kind === "fix_exhausted_disposition")
        button.classList.add("primary");
      button.addEventListener("click", async (event) => {
        event.stopPropagation();
        if (!decisionsConnection().answerable) {
          receipt.textContent = "Not sent: reconnect or wait for fresh decisions.";
          return checkDecisionsConnection();
        }
        button.disabled = true;
        receipt.textContent = `${option.replaceAll("_", " ")} pending…`;
        const answer = (body) => api(`/api/v1/decisions/${decision.decision_id}/answer`,
          { method: "POST", body: JSON.stringify(body) });
        try {
          await answer({ choice: option });
          receipt.textContent = `${option.replaceAll("_", " ")} recorded.`;
          await refresh();
        } catch (error) {
          if (await decisionAnswerRefusal(error, decision, card, receipt)) return;
          if (error.message.includes("verification_preflight_failed")) {
            const disclosure = document.createElement("div");
            disclosure.className = "preflight-override";
            disclosure.setAttribute("role", "group");
            disclosure.innerHTML = `<p class="error-state">${esc(error.message)}</p>
              <label>Reason for overriding these findings
                <input type="text" maxlength="240" autocomplete="off" required
                  placeholder="One line, recorded permanently"></label>
              <div class="actions"><button type="button" class="override-cancel">Cancel</button>
                <button type="button" class="destructive override-submit">Override and approve</button></div>
              <p class="action-receipt" role="status" aria-live="polite"></p>`;
            actions.appendChild(disclosure);
            const input = disclosure.querySelector("input");
            const overrideReceipt = disclosure.querySelector(".action-receipt");
            disclosure.querySelector(".override-cancel").addEventListener("click", () => {
              disclosure.remove(); button.disabled = false; button.focus();
            });
            disclosure.querySelector(".override-submit").addEventListener("click", async (submitEvent) => {
              const submit = submitEvent.currentTarget;
              const reason = input.value;
              if (!reason.trim() || reason !== reason.trim() || /[\r\n]/.test(reason)) {
                overrideReceipt.textContent = "Enter one trimmed line explaining the override.";
                input.focus(); return;
              }
              if (!decisionsConnection().answerable) return checkDecisionsConnection();
              submit.disabled = true; overrideReceipt.textContent = "Recording override…";
              try {
                await answer({ choice: option, override_preflight: true,
                  preflight_override_reason: reason });
                if (decision.mission_id) missionReceipts.set(
                  decision.mission_id, "Override recorded. Approval accepted.");
                await refresh();
              } catch (retryError) {
                if (await decisionAnswerRefusal(retryError, decision, card, receipt)) return;
                overrideReceipt.textContent = `Failed: ${retryError.message}`;
                submit.disabled = false;
              }
            });
            input.focus();
          } else { receipt.textContent = `Failed: ${error.message}`; }
          button.disabled = false;
        }
      });
      actions.appendChild(button);
    }
    if (decision.mission_id) {
      card.addEventListener("click", () => selectMission(decision.mission_id));
      card.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); selectMission(decision.mission_id); }
      });
    }
    activateNodeRefs(card);
    $("decisions").appendChild(card);
  }
  checkDecisionsConnection();
}

/* ---------- work: missions ---------- */
// A failed mission remains actionable work until the server parks it or the
// operator closes it out; do not hide its authorized recovery in history.
const TERMINAL = new Set(["DRAFT_READY", "MERGED", "CANCELLED"]);

function nodeRefChip(ref) {
  if (!ref) return "";
  return `<button type="button" class="node-ref" data-node-id="${esc(ref.id)}" data-node-type="${esc(ref.type)}">${esc(ref.label || ref.id)}</button>`;
}
function activateNodeRefs(root) {
  root.querySelectorAll(".node-ref").forEach((button) => button.addEventListener("click", (event) => {
    event.stopPropagation();
    const id = button.dataset.nodeId, type = button.dataset.nodeType;
    if (type === "Mission") selectMission(id);
    else location.hash = `${type === "Decision" ? "decision" : "node"}-${id}`;
  }));
}
function admissionText(value) {
  if (!value || value.status === "immediate") return "Starts immediately";
  return `Queues behind ${value.holder_ref ? nodeRefChip(value.holder_ref) : "queued work"} (position ${esc(value.position)})`;
}
function waitAge(seconds) {
  const value = Math.max(0, Number(seconds) || 0);
  return value < 60 ? `${Math.floor(value)}s` : value < 3600 ? `${Math.floor(value / 60)}m` : `${Math.floor(value / 3600)}h`;
}

function missionOrderKey(mission) {
  return `${mission.updated_at || ""}\u0000${mission.mission_id || ""}`;
}
function mergeMissionPage(page) {
  for (const mission of page.missions || []) missionState.byId.set(mission.mission_id, mission);
  missionState.order = [...missionState.byId.values()]
    .sort((a, b) => (missionOrderKey(a) < missionOrderKey(b) ? 1 : -1))
    .map((mission) => mission.mission_id);
  const pagination = page.pagination || {};
  missionState.total = pagination.total ?? missionState.byId.size;
  missionState.truncated = missionState.byId.size < missionState.total;
}

// The periodic reader: refresh the freshest page in place. A failure here is
// contained — it updates the reader's own error/stale state and re-renders,
// but never rejects, so Fleet and the other refresh readers still settle.
async function renderMissions() {
  try {
    const page = await api("/api/v1/missions");
    mergeMissionPage(page);
    // Only (re)seat the load-older cursor from the head while the operator has
    // not paged deeper — paging keeps its own, older, boundary.
    if (!missionState.paged) {
      missionState.olderCursor = page.pagination?.next_cursor || null;
      missionState.hasMore = Boolean(page.pagination?.has_more);
    }
    missionState.loaded = true;
    missionState.stale = false;
    missionState.error = null;
  } catch (error) {
    // Cold failure keeps `loaded` false so the view shows a named, retryable
    // error rather than a truthful-looking empty state. A failure after rows
    // have loaded marks them stale but preserves them (and the selection).
    missionState.error = error.message;
    if (missionState.loaded) missionState.stale = true;
  }
  renderMissionsView();
}

async function loadOlderMissions() {
  if (!missionState.olderCursor || missionState.loadingOlder) return;
  missionState.loadingOlder = true;
  renderMissionsView();
  try {
    const page = await api(`/api/v1/missions?cursor=${encodeURIComponent(missionState.olderCursor)}`);
    mergeMissionPage(page);
    missionState.olderCursor = page.pagination?.next_cursor || null;
    missionState.hasMore = Boolean(page.pagination?.has_more);
    missionState.paged = true;
    missionState.error = null;
  } catch (error) {
    missionState.error = error.message;
  } finally {
    missionState.loadingOlder = false;
    renderMissionsView();
  }
}

function retryMissions() {
  // A retry is just a fresh head fetch; a cold retry should read as a first
  // load, so drop any half-open paging cursor.
  if (!missionState.loaded) { missionState.paged = false; missionState.olderCursor = null; }
  renderMissions();
}

function missionStatusLine(text, level) {
  const line = document.createElement("p");
  line.className = `mission-status${level ? " " + level : ""}`;
  line.setAttribute("role", "status");
  line.setAttribute("aria-live", level === "error" ? "assertive" : "polite");
  line.textContent = text;
  return line;
}
function missionRetryButton() {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "mission-retry";
  button.textContent = "Retry";
  button.addEventListener("click", retryMissions);
  return button;
}

function renderMissionsView() {
  const target = $("missions");
  target.innerHTML = "";
  // Cold failure: never any rows, so name the failure and offer retry. This
  // must not read as an empty collection.
  if (!missionState.loaded) {
    if (missionState.error) {
      target.appendChild(missionStatusLine(
        `Missions unavailable: ${missionState.error}`, "error"));
      target.appendChild(missionRetryButton());
    } else {
      target.appendChild(missionStatusLine("Loading missions…"));
    }
    return;
  }
  const missions = missionState.order.map((id) => missionState.byId.get(id));
  const active = missions.filter((mission) => !TERMINAL.has(mission.state));
  // A later refresh failure: keep the last-good rows, label them, keep retry.
  if (missionState.stale && missionState.error) {
    target.appendChild(missionStatusLine(
      `Showing last-known missions — refresh failed: ${missionState.error}`, "stale"));
    target.appendChild(missionRetryButton());
  } else if (missionState.error) {
    // Rows are current, but the most recent load-older failed.
    target.appendChild(missionStatusLine(
      `Could not load older missions: ${missionState.error}`, "error"));
  } else if (missionState.truncated) {
    target.appendChild(missionStatusLine(
      `Showing ${missionState.byId.size} of ${missionState.total} missions`));
  }
  if (!active.length && !missionState.stale) {
    // Only a fully-traversed collection can be truthfully "empty". While the
    // server still reports more beyond our tail (has_more) or the loaded set
    // is a truncated window (byId.size < total), older pages may hold active
    // missions we have not examined — say so rather than claim none exist.
    if (missionState.hasMore || missionState.truncated) {
      target.appendChild(missionStatusLine(
        "No active missions in the loaded pages — older missions remain unexamined.", "muted"));
    } else {
      target.appendChild(missionStatusLine("No active missions.", "muted"));
    }
  }
  const queued = active.filter((mission) => mission.admission?.status === "queued");
  for (const mission of active.filter((mission) => mission.admission?.status !== "queued")) target.appendChild(missionCard(mission));
  if (queued.length) {
    const heading = document.createElement("h3"); heading.className = "queue-heading";
    heading.textContent = "Queue lane"; target.appendChild(heading);
    for (const mission of queued.sort((a, b) => a.admission.position - b.admission.position)) target.appendChild(missionCard(mission));
  }
  // Load-older is available whenever the server reports more beyond our tail.
  if (missionState.hasMore) {
    const older = document.createElement("button");
    older.type = "button";
    older.className = "load-older";
    older.textContent = missionState.loadingOlder ? "Loading…" : "Load older missions";
    older.disabled = missionState.loadingOlder;
    older.addEventListener("click", loadOlderMissions);
    target.appendChild(older);
  }
}

function missionCard(mission, isHistory = false) {
  const card = document.createElement("div");
  card.className = "card";
  const state = displayedState(mission);
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.innerHTML = `
    <div class="title">${nodeRefChip(mission.mission_ref)}
      <span class="badge ${esc(state)}">${esc(stateLabel(state))}</span></div>
    ${deltaRibbon(mission)}
    ${mission.admission?.status === "queued" ? `<div class="queue-meta"><b>#${esc(mission.admission.position)}</b> · waiting ${esc(waitAge(mission.admission.wait_age_seconds))} · ${esc(mission.admission.reason || "repository queue")}${mission.admission.holder_ref ? ` · holder ${nodeRefChip(mission.admission.holder_ref)}` : ""}</div>` : ""}
    <div class="sub">${esc(mission.blocked_reason || "")}</div>
    ${mission.recovery_hint ? `<div class="recovery-hint" role="status">${esc(
      mission.recovery_hint.reason || "")}</div>` : ""}
    <div class="actions recovery-actions"></div>
    <p class="mutation-receipt muted" role="status" aria-live="polite">${esc(
      missionReceipts.get(mission.mission_id) || "")}</p>`;
  const config = recoveryAction(
    mission.recovery_hint?.recommended_action, mission.mission_id,
    mission.decision_id, mission.superseded_by);
  if (config) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "primary";
    button.textContent = config.label;
    button.addEventListener("click", (event) => {
      event.stopPropagation();
      runRecoveryAction(
        config, card.querySelector(".mutation-receipt"), button,
        mission.mission_id);
    });
    card.querySelector(".recovery-actions").appendChild(button);
  }
  const choose = () => selectMission(mission.mission_id, isHistory);
  card.addEventListener("click", choose);
  card.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); choose(); } });
  activateNodeRefs(card);
  return card;
}

async function selectMission(missionId, showLineage = false) {
  selectedMission = missionId;
  await renderWorkbench();
  if (showLineage) await renderLineage(missionId);
  if (selectedMission) openOverlay("workbench");
}

/* ---------- history: settled mission investigation ---------- */
async function renderHistory() {
  const request = ++historyRequest;
  const query = $("history-search").value;
  $("history-status").textContent = "Searching mission history…";
  try {
    const data = await api(`/api/v1/history?q=${encodeURIComponent(query)}`);
    if (request !== historyRequest) return;
    const results = data.results || [];
    $("history-count").textContent = `${data.match_count} result${data.match_count === 1 ? "" : "s"}${data.capped ? ` · showing ${results.length}` : ""}`;
    $("history-status").textContent = results.length ?
      (data.capped ? `Showing the newest ${results.length} of ${data.match_count} matches.` : "") :
      (query.trim() ? `No settled missions match “${query.trim()}”.` : "No settled missions yet. Completed, failed, and cancelled missions will appear here.");
    const target = $("history");
    target.innerHTML = "";
    for (const mission of results) target.appendChild(historyCard(mission));
    if (selectedHistoryMission && results.some((item) => item.mission_id === selectedHistoryMission)) {
      markHistorySelection();
    } else if (selectedHistoryMission) {
      selectedHistoryMission = null;
      $("history-detail").classList.add("hidden");
      $("lineage-panel").classList.add("hidden");
    }
  } catch (error) {
    if (request !== historyRequest) return;
    $("history-count").textContent = "unavailable";
    $("history-status").textContent = `History could not be loaded: ${error.message}`;
    $("history").innerHTML = "";
  }
}

function historyCard(mission) {
  const card = document.createElement("div");
  card.className = "card history-card";
  card.tabIndex = 0;
  card.setAttribute("role", "button");
  card.dataset.missionId = mission.mission_id;
  card.setAttribute("aria-pressed", "false");
  const state = displayedState(mission);
  const title = mission.mission_ref?.label || mission.goal || mission.mission_id;
  card.innerHTML = `<div class="title"><span>${esc(title)}</span>
    <span class="badge ${esc(state)}">${esc(stateLabel(state))}</span></div>
    <div class="history-card-meta"><span class="sub">${esc(mission.repository_slug || mission.repository_root || "Repository unavailable")} · ${esc(formatTimestamp(mission.updated_at))}</span><span class="history-view" aria-hidden="true">View</span></div>
    ${mission.outcome ? `<div class="history-outcome">${esc(mission.outcome)}</div>` : ""}`;
  const choose = () => selectHistoryMission(mission.mission_id);
  card.addEventListener("click", choose);
  card.addEventListener("keydown", (event) => {
    if (event.key === "Enter" || event.key === " ") { event.preventDefault(); choose(); }
  });
  return card;
}

function markHistorySelection() {
  $("history").querySelectorAll(".history-card").forEach((card) => {
    const selected = card.dataset.missionId === selectedHistoryMission;
    card.classList.toggle("selected", selected);
    card.setAttribute("aria-pressed", String(selected));
  });
}

function missionStory(story) {
  const entries = Array.isArray(story) ? story : [];
  return `<section class="mission-story" aria-label="Mission story">
    ${entries.map((entry) => `<p><time class="mono"${entry.at ? ` datetime="${attr(entry.at)}"` : ""}>${esc(entry.at ? formatTimestamp(entry.at) : "Unknown time")}</time> ${esc(entry.text || "")}</p>`).join("")}
  </section>`;
}

async function selectHistoryMission(missionId) {
  selectedHistoryMission = missionId;
  lineageFocusId = null;
  markHistorySelection();
  openOverlay("history-detail");
  await renderHistoryDetail(missionId);
}

async function renderHistoryDetail(missionId) {
  const request = ++historyDetailRequest;
  const panel = $("history-detail");
  panel.classList.remove("hidden");
  $("history-detail-body").innerHTML = '<p class="muted">Loading mission overview…</p>';
  try {
    const view = await api(`/api/v1/missions/${encodeURIComponent(missionId)}`);
    if (request !== historyDetailRequest || missionId !== selectedHistoryMission) return;
    const mission = view.mission || {};
    const repo = mission.repository || {};
    const state = displayedState(view);
    const pr = safeHref(view.pull_request_url);
    const failureEvent = [...(view.events || [])].reverse().find((event) =>
      /fail|error|cancel/i.test(String(event.kind || "")));
    const failureContext = view.blocked_reason || (failureEvent ?
      Object.entries(failureEvent).filter(([key]) => !["at", "kind"].includes(key))
        .map(([key, value]) => `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`).join(" · ") : "");
    $("history-detail-body").innerHTML = `${missionStory(view.story)}
    <div class="kv history-kv">
      <dt>State</dt><dd><span class="badge ${esc(state)}">${esc(stateLabel(state))}</span></dd>
      <dt>Goal</dt><dd>${nodeRefChip(view.mission_ref)}</dd>
      <dt>Outcome</dt><dd>${esc(mission.outcome || "Not recorded")}</dd>
      <dt>Engines</dt><dd>${esc(engineMixText(view.engine_mix || mission.engine_mix || {}))}</dd>
      <dt>Repository</dt><dd class="mono">${esc(repo.root || "Not recorded")}</dd>
      <dt>Base</dt><dd class="mono">${esc(repo.base_branch || "Not recorded")}${repo.base_commit ? ` · ${esc(String(repo.base_commit).slice(0, 12))}` : ""}</dd>
      <dt>Created</dt><dd>${esc(formatTimestamp(view.created_at || mission.created_at))}</dd>
      <dt>Updated</dt><dd>${esc(formatTimestamp(view.updated_at))}</dd>
      ${failureContext ? `<dt>${view.blocked_reason ? "Blocked" : "Failure"}</dt><dd>${esc(failureContext)}</dd>` : ""}
      ${pr ? `<dt>Draft PR</dt><dd>${externalLink(view.pull_request_url, esc(view.pull_request_url))}</dd>` : ""}
      ${view.superseded_by ? `<dt>Superseded by</dt><dd class="mono">${esc(view.superseded_by)}</dd>` : ""}
      <dt>Mission ID</dt><dd class="mono">${esc(view.mission_id)}</dd>
    </div>
    <details class="mission-operational">
      <summary>Operational evidence</summary>
      <div class="kv">
        ${view.evidence ? `<dt>Verification</dt><dd>${verificationStateLabel(view.evidence)} · ${esc(view.evidence.commands)} command${view.evidence.commands === 1 ? "" : "s"}</dd>` : ""}
        ${view.review ? `<dt>Review</dt><dd>${view.review.approve ? "Approved" : "Blocked"} · requested ${esc(view.review.requested_reviewer_engine || "automatic order")} · actual ${esc(view.review.reviewer_engine || "none")}${view.review.fallback_from?.length ? ` · fallback ${esc(JSON.stringify(view.review.fallback_from))}` : ""}${view.review.notes ? ` · ${esc(view.review.notes)}` : ""}${(view.review.blockers || []).map((item) => `<br>· ${esc(item)}`).join("")}</dd>` : ""}
        ${driftDetailHtml(view.review && view.review.drift, view.pull_request_url)}
        ${reviewEvidenceHTML(view.review?.evidence) ? `<dt>Review evidence</dt><dd>${reviewEvidenceHTML(view.review.evidence)}</dd>` : ""}
        <dt>Evidence</dt><dd><a class="evidence-link"
          href="/api/v1/missions/${esc(view.mission_id)}/evidence-pack?format=markdown"
          target="_blank" rel="noopener">evidence pack</a></dd>
        ${view.events?.length ? `<dt>Raw events</dt><dd>${view.events.map((event) =>
          `<div class="step"><span class="etype">${esc(event.kind)}</span> <span>${esc(JSON.stringify(event))}</span></div>`).join("")}</dd>` : ""}
      </div>
    </details>`;
    activateNodeRefs($("history-detail-body"));
    await renderLineage(missionId, request);
  } catch (error) {
    if (request !== historyDetailRequest) return;
    $("history-detail-body").innerHTML = `<p class="error-state">Mission overview could not be loaded: ${esc(error.message)}</p>`;
    $("lineage-panel").classList.add("hidden");
  }
}

let historySearchTimer;
function syncHistoryClear() {
  const clear = $("history-clear");
  const hasQuery = Boolean($("history-search").value);
  clear.hidden = !hasQuery;
  clear.disabled = !hasQuery;
}
$("history-search").addEventListener("input", () => {
  syncHistoryClear();
  clearTimeout(historySearchTimer);
  historySearchTimer = setTimeout(renderHistory, 150);
});
$("history-clear").addEventListener("click", () => {
  $("history-search").value = "";
  syncHistoryClear();
  $("history-search").focus();
  renderHistory();
});

async function renderWorkbench() {
  const panel = $("workbench");
  if (!selectedMission) { panel.classList.add("hidden"); return; }
  let view;
  try { view = await api(`/api/v1/missions/${selectedMission}`); }
  catch { panel.classList.add("hidden"); return; }
  panel.classList.remove("hidden");
  const state = displayedState(view);
  $("wb-title").innerHTML =
    `Mission <span class="badge ${esc(state)}">${esc(stateLabel(state))}</span>`;
  markSeen(selectedMission, view);
  const mission = view.mission || {};
  const list = (items) => (items || []).map((item) => `<li>${esc(item)}</li>`).join("") || "<li>—</li>";
  const usage = view.usage || {};
  const usageValue = (value, unknown, unit) => value == null ? "unknown" :
    `${value.toLocaleString()}${unit}${unknown ? ` observed · ${unknown} unknown` : ""}`;
  let html = `${missionStory(view.story)}
    <div class="kv">
      <dt>Goal</dt><dd>${nodeRefChip(view.mission_ref)}</dd>
      <dt>Outcome</dt><dd>${esc(mission.outcome || "")}</dd>
      <dt>Repository</dt><dd class="mono">${esc((mission.repository || {}).root || "")}</dd>
      <dt>Base</dt><dd class="mono">${esc(((mission.repository || {}).base_commit || "").slice(0, 12))}
        on ${esc((mission.repository || {}).base_branch || "")}</dd>
      <dt>Engine</dt><dd>${esc(mission.engine || "")} · containment: ${esc((view.containment || {}).summary || "uncontained")}</dd>
      ${mission.model ? `<dt>Model</dt><dd class="mono">${esc(mission.model)}</dd>` : ""}
      <dt>Execution host</dt><dd><span class="execution-host">${esc(view.execution_host || "local")}</span>${view.host_context?.parked ? ` · parked: ${esc(view.host_context.failure)}` : ""}</dd>
      <dt>Evidence</dt><dd>${esc((view.evidence_claim || {}).level || "locally-integrity-checked")} · graph chain ${view.evidence_claim?.chain_healthy === true ? "HEALTHY" : view.evidence_claim?.chain_healthy === false ? "BROKEN" : "NOT CURRENTLY VERIFIED"}</dd>
      <dt>Engines</dt><dd>${esc(engineMixText(view.engine_mix || mission.engine_mix || {}))}</dd>
      ${mission.routing ? `<dt>Routing</dt><dd>${esc(mission.routing.risk_tier)} risk · ${esc(mission.routing.size)} · plan ${esc(mission.routing.selected.planning_effort)} · executor ${esc(mission.routing.selected.executor)} · reviewer ${esc(mission.routing.selected.reviewer_tier)}</dd>` : ""}
      <dt>Execution role</dt><dd>${esc((view.execution_role || mission.execution_role || {}).label || "Implementer")} · v${esc((view.execution_role || mission.execution_role || {}).version || "1")}<br><span class="mono">${esc((view.execution_role || mission.execution_role || {}).digest || "legacy default")}</span></dd>
      <dt>Usage tokens</dt><dd>${esc(usageValue(usage.observed_tokens,
        usage.unknown_token_records, " tokens"))}</dd>
      <dt>Usage cost</dt><dd>${esc(usageValue(usage.observed_cost_usd,
        usage.unknown_cost_records, " USD"))}</dd>
      <dt>Digest</dt><dd class="mono">${esc((view.mission_digest || "").slice(0, 23))}…</dd>
      ${view.blocked_reason ? `<dt>Blocked</dt><dd>${esc(view.blocked_reason)}</dd>` : ""}
      <dt>Admission</dt><dd>${admissionText(view.admission)}</dd>
      ${(() => {
        const pr = externalLink(view.pull_request_url, esc(view.pull_request_url));
        return pr ? `<dt>Draft PR</dt><dd>${pr}</dd>` : "";
      })()}
      ${view.superseded_by ? `<dt>Superseded by</dt><dd class="mono">${esc(view.superseded_by)}</dd>` : ""}
    </div>
    ${outcomeReceiptMarkup(view.outcome_receipt)}
    ${(view.related_missions || []).length ? `
    <div class="related" id="wb-related">
      <div class="related-label muted">Related</div>
      ${view.related_missions.map((rel) => `
        <div class="feed-row related-row" data-mission-id="${esc(rel.id)}" role="button" tabindex="0">
          <span class="who">${esc(rel.weight == null ? "—" :
            (typeof rel.weight === "number" ? rel.weight.toFixed(2) : rel.weight))}</span>
          <span class="ntype">${esc(rel.state || "—")}</span>
          <span class="what">${esc((rel.goal || rel.id || "").slice(0, 90))}</span>
        </div>`).join("")}
    </div>` : ""}
    ${(view.preflight || []).length ? `
    <div class="preflight" id="wb-preflight">
      <div class="related-label muted">Verification preflight</div>
      ${view.preflight.map((finding) => `
        <div class="step preflight-${esc(finding.severity)}">
          <span class="etype">${esc(finding.severity)} · ${esc(finding.code)}</span>
          <span>${esc(finding.message)}</span>
        </div>`).join("")}
      ${view.preflight.some((finding) => finding.severity === "blocking") ? `
      <p class="muted">Approval is refused while a blocking finding stands. Revise the
        mission's verification commands, or approve with an explicit override
        (recorded on the Answer).</p>` : ""}
    </div>` : ""}
    <details><summary class="muted">Scope, limits, verification</summary>
      <div class="kv">
        <dt>Included</dt><dd><ul class="plain">${list(mission.included_scope)}</ul></dd>
        <dt>Excluded</dt><dd><ul class="plain">${list(mission.excluded_scope)}</ul></dd>
        <dt>Writable</dt><dd><ul class="plain">${list(mission.writable_paths)}</ul></dd>
        <dt>Success</dt><dd><ul class="plain">${list(mission.success_criteria)}</ul></dd>
        <dt>Verification</dt><dd><ul class="plain">${list(
          (mission.verification_commands || []).map((argv) => argv.join(" ")))}</ul></dd>
        <dt>Limits</dt><dd class="mono">${esc(JSON.stringify(mission.limits || {}))}</dd>
      </div></details>
    <div class="actions" id="wb-actions" style="display:flex;gap:6px;margin-top:10px;flex-wrap:wrap"></div>
    ${view.recovery_hint ? `<div class="recovery-hint" role="status">
      <strong>Safest next step</strong><br>${esc(view.recovery_hint.reason || "")}</div>` : ""}
    <p class="action-receipt" id="wb-receipt" role="status" aria-live="polite">${esc(
      missionReceipts.get(view.mission_id) || "")}</p>
    <details class="mission-operational" id="wb-operational">
      <summary>Operational evidence</summary>
      <div class="kv">
        ${view.evidence ? `<dt>Verification</dt><dd>${verificationStateLabel(view.evidence)}
          (${view.evidence.commands} commands)</dd>` : ""}
        ${view.review ? `<dt>Overseer</dt><dd>${view.review.approve ? "approved" : "BLOCKED"}
          · requested ${esc(view.review.requested_reviewer_engine || "automatic order")} · actual ${esc(view.review.reviewer_engine || "none")}${view.review.fallback_from?.length ? ` · fallback ${esc(JSON.stringify(view.review.fallback_from))}` : ""} — ${esc(view.review.notes || "")}
          ${(view.review.blockers || []).map((blocker) => `<br>· ${esc(blocker)}`).join("")}</dd>` : ""}
        ${driftDetailHtml(view.review && view.review.drift, view.pull_request_url)}
        ${reviewEvidenceHTML(view.review?.evidence) ? `<dt>Review evidence</dt><dd>${reviewEvidenceHTML(view.review.evidence)}</dd>` : ""}
        <dt>Evidence</dt><dd><a class="evidence-link"
          href="/api/v1/missions/${esc(view.mission_id)}/evidence-pack?format=markdown"
          target="_blank" rel="noopener">evidence pack</a></dd>
      </div>
      ${view.events?.length ? `<div style="margin-top:8px"><div class="muted">Raw events</div>
      ${view.events.map((event) => `<div class="step"><span class="etype">${esc(event.kind)}</span>
        <span>${esc(JSON.stringify(Object.fromEntries(
          Object.entries(event).filter(([key]) => !["kind", "at"].includes(key)))))}</span></div>`).join("")}
      </div>` : ""}
    </details>`;
  $("wb-body").innerHTML = html;
  activateNodeRefs($("wb-body"));

  $("wb-body").querySelectorAll(".related-row").forEach((row) => {
    const missionId = row.dataset.missionId;
    if (!missionId) return;
    row.addEventListener("click", () => selectMission(missionId));
    row.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        selectMission(missionId);
      }
    });
  });

  const actions = $("wb-actions");
  const addAction = (label, path, primary = false, body = {}) => {
    const button = document.createElement("button");
    button.textContent = label;
    if (primary) button.classList.add("primary");
    button.addEventListener("click", async (event) => {
      event.stopPropagation();
      button.disabled = true;
      const receipt = $("wb-receipt");
      receipt.textContent = `${label} pending…`;
      try {
        await api(path, { method: "POST", body: JSON.stringify(body) });
        missionReceipts.set(view.mission_id, `${label} accepted.`);
        receipt.textContent = `${label} accepted.`;
        await refresh();
      } catch (error) {
        receipt.textContent = `Failed: ${error.message}`;
        button.disabled = false;
      }
    });
    actions.appendChild(button);
  };
  if (view.state === "APPROVED") addAction("Start run", `/api/v1/missions/${view.mission_id}/run`, true);
  if (view.state === "RUNNING") addAction("Cancel run", `/api/v1/missions/${view.mission_id}/cancel`);
  if (view.state === "WAITING")
    addAction("Retry delivery", `/api/v1/missions/${view.mission_id}/retry-delivery`, true);
  const recovery = recoveryAction(
    view.recovery_hint?.recommended_action, view.mission_id,
    view.recovery_decision_id, view.recovery_successor);
  if (recovery)
    addAction(recovery.label, recovery.path, true, recovery.body);

  if (view.run_id) {
    try {
      const events = await api(`/api/v1/missions/${view.mission_id}/stream`);
      if (events.length) {
        const stream = document.createElement("div");
        stream.className = "stream";
        stream.textContent = events.join("\n");
        $("wb-operational").appendChild(stream);
        stream.scrollTop = stream.scrollHeight;
      }
    } catch { /* stream view is best-effort */ }
  }

  if (view.conversation_id) {
    selectedConversation = view.conversation_id;
    await renderConversation();
  }
}

async function renderConversation() {
  const request = ++conversationRequest;
  const panel = $("conversation-panel");
  let job = null;
  const planningJobId = selectedPlanningJob;
  if (planningJobId) {
    try { job = await api(`/api/v1/jobs/${planningJobId}`); }
    catch { if (request === conversationRequest && selectedPlanningJob === planningJobId) selectedPlanningJob = null; }
    if (request !== conversationRequest) return;
    if (job?.status === "done" && job.result) {
      selectedConversation = job.result.conversation_id || selectedConversation;
      if (job.result.mission_id) selectedMission = job.result.mission_id;
      selectedPlanningJob = null;
      job = null;
    }
  }
  const conversationId = job ? (job.meta.conversation_id || null) : selectedConversation;
  if (!conversationId && !job) { panel.classList.add("hidden"); return; }
  let data = null;
  if (conversationId) {
    try { data = await api(`/api/v1/conversations/${conversationId}`); }
    catch { data = null; }
    if (request !== conversationRequest) return;
  }
  panel.classList.remove("hidden");
  if (data) selectedConversation = data.conversation_id;
  const turns = [...(data?.payload.turns || [])];
  if (job?.meta.submitted_text) {
    const last = turns[turns.length - 1];
    if (!last || last.role !== "human" || last.text !== job.meta.submitted_text) {
      turns.push({role: "human", text: job.meta.submitted_text});
    }
  }
  $("conversation").innerHTML = turns.map((turn) => `
    <div class="turn ${esc(turn.role)}">
      <span class="who">${esc(turn.role)}</span>
      <p>${esc(turn.text)}</p>
    </div>`).join("");

  const live = $("oracle-planning-stream");
  if (!job) {
    live.classList.add("hidden");
    $("reply-send").disabled = false;
    return;
  }
  live.classList.remove("hidden");
  const engine = job.meta.engine || "Oracle";
  const state = job.display_status || job.status;
  $("oracle-stream-heading").textContent = `${engine} Oracle · ${state}`;
  const events = $("oracle-stream-events");
  const atTail = events.scrollHeight - events.scrollTop - events.clientHeight < 32;
  const content = (job.events || []).join("\n");
  if (events.textContent !== content) {
    events.textContent = content || (job.status === "running" ? "Waiting for Oracle activity…" : "");
    if (atTail) events.scrollTop = events.scrollHeight;
  }
  $("oracle-stream-status").textContent = job.status === "error" ?
    `Failed after ${job.elapsed_seconds}s: ${job.error}` :
    `${state[0].toUpperCase() + state.slice(1)} · ${engine} · ${job.elapsed_seconds}s elapsed`;
  $("reply-send").disabled = job.status === "running";
}

/* ---------- provenance: graph|list dispatcher --------------------------- */
const EDGE_LABELS = { derived_from: "derived from", supersedes: "supersedes", proposes: "proposed",
  decides: "decided", answers: "answered", executed_as: "executed as", produced: "produced",
  reviewed_by: "reviewed by", delivered_as: "delivered as", receipt_of: "receipt for" };
const LINEAGE_MODE_KEY = "agentos-lineage-mode";
let lineageFocusId = null; // click-to-focus target inside the graph view

function lineageMode() {
  try { return localStorage.getItem(LINEAGE_MODE_KEY) || "graph"; }
  catch { return "graph"; }
}
function setLineageMode(mode) {
  try { localStorage.setItem(LINEAGE_MODE_KEY, mode); } catch {}
  if (selectedHistoryMission) renderLineage(selectedHistoryMission);
}
$("lineage-mode-graph").addEventListener("click", () => setLineageMode("graph"));
$("lineage-mode-list").addEventListener("click", () => setLineageMode("list"));

async function renderLineage(nodeId, detailRequest = historyDetailRequest) {
  const panel = $("lineage-panel");
  panel.classList.remove("hidden");
  const graphMode = lineageMode() === "graph";
  $("lineage-mode-graph").setAttribute("aria-pressed", String(graphMode));
  $("lineage-mode-list").setAttribute("aria-pressed", String(!graphMode));
  $("lineage-graph-wrap").classList.toggle("hidden", !graphMode);
  $("lineage").classList.toggle("hidden", graphMode);
  if (graphMode) return renderLineageGraph(nodeId, detailRequest);
  return renderLineageList(nodeId, detailRequest);
}

async function renderLineageList(nodeId, detailRequest = historyDetailRequest) {
  $("lineage").innerHTML = '<p class="muted">Loading asserted provenance…</p>';
  try {
    const steps = await api(`/api/v1/lineage/${encodeURIComponent(nodeId)}`);
    if (detailRequest !== historyDetailRequest || nodeId !== selectedHistoryMission) return;
    const labels = EDGE_LABELS;
    $("lineage").innerHTML = steps.length ? `<div class="lineage-root"><span class="lineage-mark">ROOT</span>${nodeRefChip({id: nodeId, type: "Mission", label: nodeId})}</div>${steps.map((step) => `
      <div class="lineage-step" style="--depth:${Math.max(1, Number(step.depth) || 1)}">
        <span class="lineage-mark">${esc(step.direction === "outgoing" ? "↘" : "↖")} ${esc(labels[step.edge] || step.edge)}</span>
        <div><strong>${esc(step.node_type)}</strong> <span class="muted">${esc(formatTimestamp(step.created_at))}</span><br>
          ${esc(step.summary || "No summary recorded")}<br>
          ${nodeRefChip({id: step.node_id, type: step.node_type, label: step.node_id})} <span class="mono lineage-id">via ${esc(step.connected_through)}</span></div>
      </div>`).join("")}` : '<p class="muted empty-lineage">No asserted provenance is connected to this mission. This is distinct from a loading or request failure.</p>';
    activateNodeRefs($("lineage"));
  } catch (error) {
    if (detailRequest !== historyDetailRequest) return;
    $("lineage").innerHTML = `<p class="error-state">Provenance could not be loaded: ${esc(error.message)}</p>`;
  }
}

/* ---------- provenance graph: hand-rolled layered SVG ------------------- */
async function renderLineageGraph(missionId, detailRequest = historyDetailRequest) {
  const svg = $("lineage-svg");
  svg.replaceChildren();
  $("lineage-detail").classList.add("hidden");
  const focusId = lineageFocusId || missionId;
  let data;
  try { data = await api(`/api/v1/subgraph/${encodeURIComponent(focusId)}`); }
  catch (error) {
    if (detailRequest !== historyDetailRequest) return;
    $("lineage").classList.remove("hidden");
    $("lineage").innerHTML = `<p class="error-state">Provenance could not be loaded: ${esc(error.message)}</p>`;
    return;
  }
  if (detailRequest !== historyDetailRequest || missionId !== selectedHistoryMission) return;
  renderCrumb(missionId);
  const { nodes, edges } = collapseSubgraph(data);
  drawProvenanceSvg(svg, nodes, edges, data.root.id, missionId, detailRequest);
}

function renderCrumb(missionId) {
  const crumb = $("lineage-crumb");
  crumb.replaceChildren();
  if (!lineageFocusId || lineageFocusId === missionId) {
    crumb.classList.add("hidden");
    return;
  }
  crumb.classList.remove("hidden");
  const back = document.createElement("button");
  back.type = "button";
  back.textContent = "‹ back to mission";
  back.addEventListener("click", () => {
    lineageFocusId = null;
    renderLineage(selectedHistoryMission);
  });
  crumb.appendChild(back);
}

function collapseSubgraph(data) {
  const nodes = new Map(data.nodes.map((node) => [node.id, { ...node }]));
  const alias = new Map();
  const follow = (id) => {
    let current = id, guard = 0;
    while (alias.has(current) && guard++ < 64) current = alias.get(current);
    return current;
  };
  // supersedes chains fold into their head (edge: new --supersedes--> old)
  const headOf = new Map();
  for (const edge of data.edges) {
    if (edge.type === "supersedes" && nodes.has(edge.src) && nodes.has(edge.dst)) {
      headOf.set(edge.dst, edge.src);
    }
  }
  for (const oldId of headOf.keys()) {
    let head = oldId, guard = 0;
    while (headOf.has(head) && guard++ < 64) head = headOf.get(head);
    alias.set(oldId, head);
    nodes.delete(oldId);
    const target = nodes.get(head);
    if (target) target.chained = (target.chained || 0) + 1;
  }
  // dozens of Events per Run stay one box: group when more than three
  const producedEvents = new Map();
  for (const edge of data.edges) {
    if (edge.type !== "produced") continue;
    const target = nodes.get(edge.dst);
    if (target && target.type === "Event") {
      producedEvents.set(edge.src,
        [...(producedEvents.get(edge.src) || []), target]);
    }
  }
  for (const [producer, events] of producedEvents) {
    if (events.length <= 3) continue;
    const groupId = `events:${producer}`;
    nodes.set(groupId, {
      id: groupId, type: "EventGroup",
      summary: `events ×${events.length}`,
      created_at: events[0].created_at,
      depth: Math.min(...events.map((event) => event.depth)),
      items: events.map((event) => ({
        kind: event.event_kind, summary: event.summary,
        created_at: event.created_at,
      })),
    });
    for (const event of events) {
      alias.set(event.id, groupId);
      nodes.delete(event.id);
    }
  }
  const seen = new Set();
  const edges = [];
  for (const edge of data.edges) {
    const src = follow(edge.src);
    const dst = follow(edge.dst);
    if (src === dst || !nodes.has(src) || !nodes.has(dst)) continue;
    const key = `${src}|${dst}|${edge.type}`;
    if (seen.has(key)) continue;
    seen.add(key);
    edges.push({ src, dst, type: edge.type });
  }
  return { nodes, edges };
}

function drawProvenanceSvg(svg, nodes, edges, rootId, missionId, detailRequest) {
  const SVG_NS = "http://www.w3.org/2000/svg";
  const mobile = MOBILE.matches;
  const boxW = mobile ? 128 : 168;
  const boxH = mobile ? 44 : 36;
  const gapX = mobile ? 14 : 22;
  const rowH = boxH + (mobile ? 46 : 52);
  const margin = 48; // room for edge captions that land near the canvas edge

  // layers from BFS depth; one barycenter pass over the previous layer
  const adjacency = new Map();
  for (const edge of edges) {
    adjacency.set(edge.src, [...(adjacency.get(edge.src) || []), edge.dst]);
    adjacency.set(edge.dst, [...(adjacency.get(edge.dst) || []), edge.src]);
  }
  const layers = new Map();
  for (const node of nodes.values()) {
    layers.set(node.depth, [...(layers.get(node.depth) || []), node]);
  }
  const depthsSorted = [...layers.keys()].sort((a, b) => a - b);
  const slot = new Map();
  depthsSorted.forEach((depth, layerIndex) => {
    const layer = layers.get(depth);
    const tiebreak = (a, b) =>
      `${a.created_at}${a.id}`.localeCompare(`${b.created_at}${b.id}`);
    if (layerIndex === 0) layer.sort(tiebreak);
    else {
      const bary = (node) => {
        const placed = (adjacency.get(node.id) || [])
          .map((id) => slot.get(id)).filter((value) => value !== undefined);
        return placed.length
          ? placed.reduce((sum, value) => sum + value, 0) / placed.length
          : Number.MAX_SAFE_INTEGER;
      };
      layer.sort((a, b) => bary(a) - bary(b) || tiebreak(a, b));
    }
    layer.forEach((node, index) => slot.set(node.id, index));
  });
  const widest = Math.max(...depthsSorted.map((d) => layers.get(d).length));
  const fullWidth = margin * 2 + widest * (boxW + gapX) - gapX;
  const fullHeight = margin * 2 + depthsSorted.length * rowH - (rowH - boxH);
  svg.setAttribute("width", String(fullWidth));
  svg.setAttribute("height", String(fullHeight));
  svg.setAttribute("viewBox", `0 0 ${fullWidth} ${fullHeight}`);
  if (edges.length > 12) svg.dataset.dense = "1";
  else delete svg.dataset.dense;

  const center = new Map();
  depthsSorted.forEach((depth, layerIndex) => {
    const layer = layers.get(depth);
    const layerWidth = layer.length * (boxW + gapX) - gapX;
    const offsetX = margin + (fullWidth - margin * 2 - layerWidth) / 2;
    layer.forEach((node, index) => {
      center.set(node.id, {
        x: offsetX + index * (boxW + gapX) + boxW / 2,
        y: margin + layerIndex * rowH + boxH / 2,
      });
    });
  });

  // spread edge anchors across each box edge instead of pinching every
  // edge into the box center — the "bird's nest" the first cut produced
  const bottomGroups = new Map();
  const topGroups = new Map();
  const oriented = [];
  for (const edge of edges) {
    const from = center.get(edge.src);
    const to = center.get(edge.dst);
    if (!from || !to) continue;
    const flip = from.y > to.y;
    const upperId = flip ? edge.dst : edge.src;
    const lowerId = flip ? edge.src : edge.dst;
    const item = { edge, upperId, lowerId };
    oriented.push(item);
    bottomGroups.set(upperId, [...(bottomGroups.get(upperId) || []), item]);
    topGroups.set(lowerId, [...(topGroups.get(lowerId) || []), item]);
  }
  const anchorX = (groups, nodeId, item, otherKey) => {
    const group = groups.get(nodeId);
    group.sort((a, b) =>
      center.get(a[otherKey]).x - center.get(b[otherKey]).x);
    const index = group.indexOf(item);
    const nodeX = center.get(nodeId).x;
    const usable = boxW * 0.76;
    return nodeX - usable / 2 + usable * (index + 1) / (group.length + 1);
  };
  const bez = (t, a, b, c, d) => {
    const u = 1 - t;
    return u * u * u * a + 3 * u * u * t * b + 3 * u * t * t * c + t * t * t * d;
  };
  const edgeLayer = document.createElementNS(SVG_NS, "g");
  edgeLayer.setAttribute("class", "gedges");
  for (const item of oriented) {
    const upper = center.get(item.upperId);
    const lower = center.get(item.lowerId);
    const sameLayer = upper.y === lower.y;
    const x1 = sameLayer ? upper.x : anchorX(bottomGroups, item.upperId, item, "lowerId");
    const x2 = sameLayer ? lower.x : anchorX(topGroups, item.lowerId, item, "upperId");
    const startY = upper.y + boxH / 2;
    const endY = lower.y - boxH / 2;
    const bend = Math.max(14, (endY - startY) / 2);
    const path = document.createElementNS(SVG_NS, "path");
    path.setAttribute("d", sameLayer
      ? `M ${upper.x} ${upper.y - boxH / 2} C ${upper.x} ${upper.y - boxH * 1.2}, ${lower.x} ${lower.y - boxH * 1.2}, ${lower.x} ${lower.y - boxH / 2}`
      : `M ${x1} ${startY} C ${x1} ${startY + bend}, ${x2} ${endY - bend}, ${x2} ${endY}`);
    path.setAttribute("class", `gedge gedge-${item.edge.type}`);
    edgeLayer.appendChild(path);
    const label = document.createElementNS(SVG_NS, "text");
    label.setAttribute("class", "glabel");
    if (sameLayer) {
      label.setAttribute("x", String((upper.x + lower.x) / 2));
      label.setAttribute("y", String(upper.y - boxH * 1.05));
    } else {
      // sit the label on its own curve, close to the child end, so long
      // shallow edges don't leave the caption floating in dead space
      const t = 0.78;
      label.setAttribute("x", String(bez(t, x1, x1, x2, x2)));
      label.setAttribute("y", String(
        bez(t, startY, startY + bend, endY - bend, endY) - 4));
    }
    label.textContent = EDGE_LABELS[item.edge.type] || item.edge.type;
    edgeLayer.appendChild(label);
  }
  svg.appendChild(edgeLayer);

  const nodeLayer = document.createElementNS(SVG_NS, "g");
  for (const node of nodes.values()) {
    const at = center.get(node.id);
    if (!at) continue;
    const group = document.createElementNS(SVG_NS, "g");
    group.setAttribute("class",
      `gnode gnode-${node.type}${node.id === rootId ? " gnode-root" : ""}`);
    group.setAttribute("transform",
      `translate(${at.x - boxW / 2}, ${at.y - boxH / 2})`);
    group.setAttribute("tabindex", "0");
    group.setAttribute("role", "button");
    const rect = document.createElementNS(SVG_NS, "rect");
    rect.setAttribute("width", String(boxW));
    rect.setAttribute("height", String(boxH));
    rect.setAttribute("rx", "4");
    group.appendChild(rect);
    const kind = document.createElementNS(SVG_NS, "text");
    kind.setAttribute("class", "gkind");
    kind.setAttribute("x", "6");
    kind.setAttribute("y", mobile ? "16" : "14");
    kind.textContent = node.type.toUpperCase()
      + (node.chained ? ` ·${node.chained + 1}v` : "");
    group.appendChild(kind);
    const text = document.createElementNS(SVG_NS, "text");
    text.setAttribute("class", "gsummary");
    text.setAttribute("x", "6");
    text.setAttribute("y", mobile ? "34" : "28");
    // budget from geometry: ~7px per glyph at 11px mono, 6px inset each side
    const budget = Math.floor((boxW - 12) / 7);
    const summary = String(node.summary || "");
    text.textContent = summary.length > budget
      ? `${summary.slice(0, budget - 1)}…` : summary;
    group.appendChild(text);
    const title = document.createElementNS(SVG_NS, "title");
    title.textContent = `${node.type} · ${summary}`;
    group.appendChild(title);
    const open = () => showLineageNodeDetail(node, missionId, detailRequest);
    group.addEventListener("click", open);
    group.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        open();
      }
    });
    nodeLayer.appendChild(group);
  }
  svg.appendChild(nodeLayer);

  // open with the root in view instead of whatever the canvas's left edge
  // happens to hold — wide graphs otherwise greet you with empty space.
  // Deferred a frame: scrollLeft clamps against pre-layout geometry.
  const rootAt = center.get(rootId);
  if (rootAt) {
    requestAnimationFrame(() => {
      const scroll = $("lineage-scroll");
      if (scroll) {
        scroll.scrollLeft = Math.max(0, rootAt.x - scroll.clientWidth / 2);
        scroll.scrollTop = 0;
      }
    });
  }
}

function showLineageNodeDetail(node, missionId, detailRequest) {
  const detail = $("lineage-detail");
  detail.replaceChildren();
  detail.classList.remove("hidden");
  const heading = document.createElement("div");
  heading.className = "gdetail-title";
  heading.textContent = `${node.type} · ${node.summary || ""}`;
  detail.appendChild(heading);
  const meta = document.createElement("div");
  meta.className = "mono gdetail-meta";
  meta.textContent = `${node.id} · ${formatTimestamp(node.created_at)}`;
  detail.appendChild(meta);
  if (node.type === "EventGroup") {
    for (const item of node.items || []) {
      const row = document.createElement("div");
      row.className = "gdetail-event";
      row.textContent = `${item.kind || "event"} · ${item.summary || ""}`;
      detail.appendChild(row);
    }
    return;
  }
  const focus = document.createElement("button");
  focus.type = "button";
  focus.textContent = "focus here";
  focus.addEventListener("click", () => {
    lineageFocusId = node.id === missionId ? null : node.id;
    renderLineageGraph(missionId, detailRequest);
  });
  detail.appendChild(focus);
}

/* ---------- system: engine scoreboard (the cutover report) -------------- */
let scoreboardRetry;
let usageRetry;
async function renderScoreboard() {
  const target = $("scoreboard");
  if (!target.children.length) {
    target.innerHTML = '<p class="burn-state">Loading scoreboard…</p>';
  }
  let report;
  try { report = await api("/api/v1/scoreboard"); }
  catch (error) {
    if (String(error.message).startsWith("scoreboard_pending")) {
      // No report yet: say whether the first refresh failed, never show zeros.
      target.innerHTML = String(error.message).includes("failed")
        ? '<p class="burn-state">The scoreboard refresh failed. Retrying.</p>'
        : '<p class="burn-state">Preparing the scoreboard. This takes about a minute.</p>';
      clearTimeout(scoreboardRetry);
      scoreboardRetry = setTimeout(() => { if (target.isConnected) renderScoreboard(); }, 15000);
    } else {
      target.innerHTML = '<p class="burn-state">Scoreboard unavailable.</p>';
    }
    return;
  }
  const observed = report.observation?.age_seconds;
  const freshness = observed == null ? "" : `<p class="muted score-freshness">Updated ${
    observed < 90 ? "just now" : `${Math.round(observed / 60)} min ago`}${
    report.observation.refreshing ? " · refreshing" : ""}${
    report.observation.stale ? " · stale" : ""}${
    report.observation.error ? " · last refresh failed" : ""}</p>`;
  const engines = Object.entries(report.engines || {});
  const pct = (value) => value == null ? "—" : `${Math.round(value * 100)}%`;
  if (!engines.length) {
    target.innerHTML = freshness + '<p class="burn-state">No missions scored yet.</p>'
      + shadowPanel(report.shadow_review, pct)
      + renderAutonomy(report.autonomy)
      + renderInterruptions(report.interruptions);
    return;
  }
  const money = (value) => value == null ? "—" : `$${value.toFixed(2)}`;
  const latency = (seconds) => {
    if (seconds == null) return "—";
    if (seconds < 90) return `${Math.round(seconds)}s`;
    if (seconds < 5400) return `${Math.round(seconds / 60)}m`;
    return `${(seconds / 3600).toFixed(1)}h`;
  };
  const rows = engines.map(([engine, stats]) => {
    const m = stats.missions, r = stats.runs, rv = stats.review;
    return `<tr><th scope="row">${esc(engine)}</th>
      <td>${m.merged}/${m.total}</td>
      <td>${m.failed + m.recovery_required}</td>
      <td>${pct(rv.block_rate)}</td>
      <td>${pct(r.fix_rate)}</td>
      <td>${pct(stats.verification.pass_rate)}</td>
      <td>${latency(stats.approval_latency_seconds.p50)}</td>
      <td>${money(stats.cost.cost_per_merged_pr_usd)}</td></tr>`;
  }).join("");
  const reviewers = Object.entries(report.reviewers || {});
  const flaky = report.flaky_commands || [];
  const banned = report.banned_fixed_commands || [];
  const commandWindow = report.command_window || {};
  const missionLinks = (item) => (item.failure_mission_ids || []).map((id) =>
    `<a href="#mission-${esc(id)}" title="Open mission ${esc(id)}">${esc(id)}</a>`
  ).join(" · ");
  const commandRows = (items) => items.map((item) => `<div class="feed-row">
    <span class="who">${pct(item.failure_rate)}</span>
    <span class="what" style="white-space:normal;overflow:visible"><span class="mono">${esc(item.command)}</span><br>
      <span class="muted">failed in ${missionLinks(item)}</span></span>
    <span class="ntype">${item.failures}/${item.runs}</span></div>`).join("");
  target.innerHTML = `${freshness}<div class="burn-scroll"><table class="burn-table score-table">
    <thead><tr><th scope="col">engine</th><th scope="col">merged</th>
      <th scope="col">failed</th><th scope="col">blocked</th>
      <th scope="col">fix rate</th><th scope="col">verify pass</th>
      <th scope="col">approve p50</th><th scope="col">$/merged PR</th></tr></thead>
    <tbody>${rows}</tbody></table></div>
    ${reviewers.length ? `<div class="score-reviewers muted">reviewers: ${reviewers.map(
      ([name, stats]) => `${esc(name)} blocked ${pct(stats.block_rate)} of ${stats.reviews}`)
      .join(" · ")}</div>` : ""}
    <div class="score-flaky">
      <div class="related-label muted">Flakiest verification commands</div>
      <p class="muted">Trailing ${commandWindow.trailing_days || 7} days · newest
        ${commandWindow.mission_limit || 50} non-cancelled missions at most ·
        ${commandWindow.mission_count || 0} missions observed</p>
      ${flaky.length ? commandRows(flaky.slice(0, 5)) :
        '<p class="burn-state">No current commands failed in this window.</p>'}
      ${banned.length ? `<details>
        <summary>Banned-fixed command history (${banned.length})</summary>
        <p class="muted">These failed commands are still current, but verification
          preflight now blocks them. They are not actionable flakiness.</p>
        ${commandRows(banned)}
      </details>` : ""}
    </div>
    ${shadowPanel(report.shadow_review, pct)}
    ${renderAutonomy(report.autonomy)}
    ${renderInterruptions(report.interruptions)}`;
}

/* The autonomy block: the same rows for the last 24 h and the last 7 days,
   so the owner judges a week from one page. The dollar figure is an estimate
   from a dated price table; the exec ledger keeps two days, so the 7-day
   minutes are a lower bound and say so. */
function renderAutonomy(block) {
  if (!block || !block.windows) return "";
  const windows = Object.entries(block.windows);
  const span = (seconds) => {
    if (seconds == null) return "n/a";
    if (seconds < 90) return `${Math.round(seconds)}s`;
    if (seconds < 5400) return `${Math.round(seconds / 60)}m`;
    return `${(seconds / 3600).toFixed(1)}h`;
  };
  const cell = (fill) => windows.map(([, w]) => `<td>${fill(w)}</td>`).join("");
  const rows = [
    ["missions started", (w) => w.missions_started],
    ["missions merged", (w) => w.missions_merged],
    ["merged with zero owner touches", (w) => w.missions_merged_zero_touch],
    ["idea to merge, median / p90", (w) => `${span(w.idea_to_merge.median_seconds)} / ${span(w.idea_to_merge.p90_seconds)}`],
    ["idea to live, median / p90", (w) => `${span(w.idea_to_live.median_seconds)} / ${span(w.idea_to_live.p90_seconds)}`],
    ["nightly full gate green / red", (w) => `${w.nightly_full_gate.green} / ${w.nightly_full_gate.red}`],
    ["automatic-merge re-arms", (w) => w.automatic_merge_rearms],
    ["Fly exec Machine minutes", (w) => w.fly.exec_machine_minutes == null ? "n/a"
      : `${Math.round(w.fly.exec_machine_minutes)}${w.fly.exec_ledger_coverage === "partial" ? " (ledger keeps 2 days)" : ""}`],
    ["Fly core Machine minutes", (w) => Math.round(w.fly.core_machine_minutes)],
    ["estimated Fly cost", (w) => `~$${w.fly.estimated_usd.toFixed(2)}`],
  ].map(([label, fill]) => `<tr><th scope="row">${esc(label)}</th>${cell(fill)}</tr>`).join("");
  const latest = block.nightly_full_gate_latest;
  const pricing = block.fly_pricing || {};
  return `<section class="score-autonomy" aria-labelledby="score-autonomy-heading">
    <h3 id="score-autonomy-heading">Autonomy</h3>
    <p class="muted">${block.missions_considered} most recent missions considered (cap ${block.mission_cap}) ·
      a touch is any owner action on a mission after approval</p>
    <div class="burn-scroll"><table class="burn-table autonomy-table">
      <thead><tr><th scope="col">row</th>${windows.map(([label]) => `<th scope="col">last ${esc(label)}</th>`).join("")}</tr></thead>
      <tbody>${rows}</tbody></table></div>
    <div class="score-autonomy-notes muted">
      ${latest ? `Latest nightly full gate: ${latest.passed ? "green" : "red"} on ${esc(String(latest.commit || "").slice(0, 12))}${
        latest.verdict_path ? ` · verdict <span class="mono">${esc(latest.verdict_path)}</span>` : ""}` : "No nightly full gate has run yet"} ·
      Fly cost is an estimate from prices read on ${esc(pricing.read_on || "")} (${esc(pricing.region_priced || "")} rates); gate shards and check cells are not metered
    </div>
  </section>`;
}

/* Receipt-derived advisory interruption projection: fourteen complete UTC
   day buckets of BLOCKED/NEEDS-YOU episodes, compared against the explicit
   two-pages-per-day BLOCKED reference. Never a verdict surface — a delivery
   failure and a successful send this projection cannot durably classify are
   both reported plainly rather than folded into an episode count. */
function renderInterruptions(block) {
  if (!block || !Array.isArray(block.days)) return "";
  const totals = block.totals || {};
  const sends = totals.sends_per_episode || {};
  const ratio = (value) => value == null ? "—" : String(value);
  const dayRows = block.days.map((day) => `<tr><th scope="row">${esc(day.date)}</th>
    <td>${day.blocked_episodes} of ${day.blocked_reference} reference</td>
    <td>${day.needs_you_episodes}</td>
    <td>${day.provider_sends}</td>
    <td>${day.delivery_failures}</td>
    <td>${day.unclassified_successes}</td></tr>`).join("");
  const phaseRows = Object.entries(block.by_phase || {}).map(([phase, counts]) =>
    `<div class="feed-row"><span class="who">${esc(phase)}</span>
      <span class="what">BLOCKED ${counts.blocked_episodes} · NEEDS-YOU ${counts.needs_you_episodes}</span>
      <span class="ntype">${counts.provider_sends} sends</span></div>`).join("");
  return `<section class="score-interruptions" aria-labelledby="score-interruptions-heading">
    <h3 id="score-interruptions-heading">Interruptions</h3>
    <p class="muted">Last ${block.window_days} UTC days · ${esc(block.start_date)} through ${esc(block.end_date)}</p>
    ${block.empty ? '<p class="burn-state">No interruption episodes were recorded in this window.</p>' : ""}
    <div class="burn-scroll"><table class="burn-table interruptions-table">
      <thead><tr><th scope="col">day (UTC)</th>
        <th scope="col">BLOCKED episodes</th>
        <th scope="col">NEEDS-YOU episodes</th>
        <th scope="col">provider sends</th>
        <th scope="col">delivery failures</th>
        <th scope="col">unclassified successes</th></tr></thead>
      <tbody>${dayRows}</tbody></table></div>
    <div class="score-interruptions-totals muted">
      Totals: BLOCKED ${totals.blocked_episodes ?? 0} episodes against a reference of
      ${totals.blocked_reference_window ?? 0} (${totals.blocked_reference_per_day ?? 2}/day) ·
      NEEDS-YOU ${totals.needs_you_episodes ?? 0} episodes ·
      sends per episode — BLOCKED ${ratio(sends.blocked)} · NEEDS-YOU ${ratio(sends.needs_you)} ·
      overall ${ratio(sends.overall)} · delivery failures ${totals.delivery_failures ?? 0} ·
      unclassified successes ${totals.unclassified_successes ?? 0}
    </div>
    ${phaseRows ? `<div class="score-interruptions-phase">
      <div class="related-label muted">By delivery phase</div>${phaseRows}</div>` : ""}
  </section>`;
}

/* Shadow reviewer precision. This panel must never read as a verdict surface:
   the reviewer blocks nothing, so its numbers are labelled non-binding and an
   empty run of data says so outright rather than showing 0% agreement. */
function shadowPanel(shadow, pct) {
  if (!shadow) return "";
  const model = esc(shadow.reviewer_model || shadow.reviewer_engine || "—");
  const closedAuditions = (shadow.retired_shadow_candidates || []).map(candidate =>
    `<div class="muted">Closed audition · ${esc(candidate.model || "—")}: `
      + `${esc(candidate.verdict || "No verdict recorded")}</div>`).join("");
  const header = `<div class="related-label muted">Shadow reviewer precision
    <span class="shadow-tag">non-binding</span></div>
    <div class="shadow-model mono">${model}</div>`;
  if (!shadow.verdicts) {
    return `<div class="score-shadow">${header}
      <p class="burn-state">No shadow verdicts recorded yet — this reviewer
      has decided nothing, and cannot.</p>${closedAuditions}</div>`;
  }
  const remaining = shadow.missions_remaining;
  const progress = shadow.promotion_due
    ? "evaluation threshold reached — promotion decision raised"
    : `${remaining} more mission${remaining === 1 ? "" : "s"} before a `
      + "promotion decision is due";
  return `<div class="score-shadow">${header}
    <div class="feed-row"><span class="who">${pct(shadow.agreement_rate)}</span>
      <span class="what">agreed with the binding verdict</span>
      <span class="ntype">${shadow.agreements}/${shadow.paired_comparisons}</span></div>
    <div class="feed-row"><span class="who">${shadow.shadow_blocked_binding_approved}</span>
      <span class="what">blocked what the gate approved</span>
      <span class="ntype">would-be false blocks</span></div>
    <div class="feed-row"><span class="who">${shadow.shadow_approved_binding_blocked}</span>
      <span class="what">approved what the gate blocked</span>
      <span class="ntype">would-be misses</span></div>
    <div class="muted">${shadow.verdicts} verdicts over ${shadow.missions}
      missions · ${esc(progress)}</div>${closedAuditions}</div>`;
}

async function renderDoctor() {
  try {
    const report = await api("/api/v1/doctor");
    $("doctor").innerHTML = renderHostHealth(report.hosts) +
      `<details><summary>full doctor report</summary><pre>${esc(JSON.stringify(report, null, 2))}</pre></details>`;
  } catch (error) {
    $("doctor").textContent = String(error);
  }
}

function renderHostHealth(block) {
  if (!block?.configured) return '<section class="host-health"><h3>execution hosts</h3><p class="muted">Local only · hosts.json not configured.</p></section>';
  if (!block.valid) return `<section class="host-health"><h3>execution hosts</h3><p class="error-state">Configuration invalid · ${esc(block.error)}</p></section>`;
  return `<section class="host-health"><h3>execution hosts</h3>${(block.hosts || []).map((host) =>
    `<div class="host-health-row"><strong>${esc(host.name)}</strong><span>${esc(host.status)}</span><span>${host.clock_skew_seconds == null ? "clock not probed" : `${Math.round(host.clock_skew_seconds)}s skew`}</span><span>${(host.engines || []).map((e) => `${esc(e.engine)}: ${esc(e.status)}`).join(" · ")}</span></div>`).join("")}</section>`;
}

// System usage is loaded from /api/v1/burn, not renderBurnReport(report.usage).
async function loadUsagePanel(retried) {
  const target = $("burn-report");
  if (!target) return;
  let value;
  try {
    const response = await fetch("/api/v1/burn", { headers: { "Content-Type": "application/json" } });
    value = await response.json().catch(() => ({}));
    if (response.status === 503 && value.state === "warming") {
      target.innerHTML = '<p class="burn-state">Preparing the usage report.</p>';
      if (!retried) {
        clearTimeout(usageRetry);
        usageRetry = setTimeout(() => { if (target.isConnected) loadUsagePanel(true); }, 15000);
      }
      return;
    }
    if (value.state === "failed") {
      target.innerHTML = `<p class="burn-state">Usage report failed to refresh ${esc((value.error && value.error.detail) || "")}</p>`;
      return;
    }
    if (!response.ok) throw new Error((value.error && value.error.detail) || String(response.status));
  } catch (error) {
    target.innerHTML = `<p class="burn-state">Usage report failed to refresh ${esc(error.message || "")}</p>`;
    return;
  }
  renderBurnReport(value);
}

function renderBurnReport(value) {
  const target = $("burn-report");
  if (!value || typeof value.engines !== "object") {
    target.innerHTML = '<p class="burn-state">Usage report failed to refresh</p>';
    return;
  }
  const engines = Object.entries(value.engines);
  const hosts = Object.entries(value.hosts || {});
  const models = Object.entries(value.models || {});
  if (!engines.length && !hosts.length) {
    target.innerHTML = '<p class="burn-state">No run usage has been recorded.</p>';
    return;
  }
  const windows = [
    ["all_time", "all time"], ["last_5_hours", "5 hours"], ["last_7_days", "7 days"],
  ];
  const number = (item) => Number.isFinite(item) ? item.toLocaleString() : "0";
  const cost = (item) => {
    const unmetered = Number(item.unknown_cost_records || 0);
    const meteredRuns = Math.max(0, Number(item.record_count || 0) - unmetered);
    if (!meteredRuns && unmetered) return `n/a (${unmetered} unmetered runs)`;
    const dollars = Number.isFinite(item.observed_cost_usd) ? `$${item.observed_cost_usd.toFixed(4)}` : "n/a";
    return unmetered ? `${dollars} + ${unmetered} unmetered runs` : dollars;
  };
  const table = (label, rows) => `<div class="burn-scroll"><table class="burn-table">
    <thead><tr><th rowspan="2" scope="col">${label}</th>${windows.map(([, name]) =>
      `<th colspan="4" scope="colgroup">${name}</th>`).join("")}</tr>
      <tr>${windows.map(() => "<th scope=\"col\">runs</th><th scope=\"col\">tokens</th><th scope=\"col\">USD</th><th scope=\"col\">cost ?</th>").join("")}</tr></thead>
    <tbody>${rows.map(([name, values]) => `<tr><th scope="row">${esc(name)}</th>${windows.map(([key]) => {
      const item = values[key] || {};
      return `<td>${number(item.record_count)}</td><td>${number(item.observed_tokens)}</td><td>${cost(item)}</td><td>${number(item.unknown_cost_records)}</td>`;
    }).join("")}</tr>`).join("")}</tbody></table></div>`;
  const observation = value.observation || {};
  const age = observation.age_seconds;
  const freshness = age == null ? "" : `<p class="muted">Updated ${Math.round(age / 60)} min ago${
    observation.stale ? " · stale" : ""}${
    observation.refresh_error && observation.refresh_error.code
      ? ` · last refresh failed: ${esc(observation.refresh_error.code)}` : ""}</p>`;
  target.innerHTML = freshness + table("engine", engines) + table("host", hosts)
    + (models.length ? table("model", models) : "");
}

async function renderFleet() {
  const target = $("fleet");
  try {
    const fleet = await api("/api/v1/cockpit/fleet");
    $("fleet-autonomy").textContent = fleet.autonomy || "unknown";
    const stages = fleet.stages || ["RUN", "VERIFY", "REVIEW", "DELIVER"];
    const engines = (fleet.engines || []).map((engine) => `<section class="fleet-engine">
      <div class="fleet-engine-head"><strong class="fleet-engine-name">${esc(engine.engine)}</strong><span>${esc(engine.health)}</span></div>
      <div class="fleet-slots"><span>${esc(engine.used_slots)} used</span><span>${esc(engine.available_slots)} free / ${esc(engine.capacity)}</span></div>
    </section>`).join("") || '<p class="muted">No configured engines.</p>';
    const missions = (fleet.running_missions || []).map((mission) => `<div class="fleet-mission">
      <strong>${esc(mission.engine)}</strong> · ${esc(mission.goal || mission.mission_id)}
      <div class="fleet-stage">${stages.map((stage) => `<span class="${stage === mission.stage ? "active" : ""}">${esc(stage)}</span>`).join("")}</div>
    </div>`).join("") || '<p class="muted">No slot-consuming missions.</p>';
    const findings = ((fleet.doctor || {}).findings || []).map((finding) => `<div class="fleet-finding">${esc(finding.code || finding.severity || "finding")} · ${esc(finding.detail || finding.message || "")}</div>`).join("");
    const quota = fleet.github_quota || {};
    const pool = (name, value) => value ? `${name} ${esc(value.remaining)}/${esc(value.limit)} · resets ${new Date(Number(value.reset) * 1000).toLocaleString()}` : `${name} unknown`;
    const observed = quota.observed_at ? `last observed ${new Date(Number(quota.observed_at) * 1000).toLocaleString()} · ${esc(quota.freshness || "unknown")}` : "no observation · unknown";
    const watchdog = quota.next_retry_at ? ` · watchdog check ${new Date(Number(quota.next_retry_at) * 1000).toLocaleString()}` : "";
    const quotaSummary = `<section class="fleet-engine" aria-label="Last-observed GitHub quota"><div class="fleet-engine-head"><strong>GITHUB QUOTA</strong><span>${esc(quota.status || "unknown")}</span></div><div>${pool("GraphQL", quota.graphql)}</div><div>${pool("REST", quota.core)}</div><div class="muted">${observed}</div><div>${esc(quota.deferred_delivery_count || 0)} paused${watchdog}</div></section>`;
    target.innerHTML = `<div class="fleet-total">${esc(fleet.used_slots)} used · ${esc(fleet.available_slots)} free</div>${quotaSummary}${engines}${missions}<h3>DOCTOR</h3>${findings || '<p class="muted">No doctor findings.</p>'}`;
  } catch (error) { target.innerHTML = `<p class="error">Fleet unavailable: ${esc(error.message)}</p>`; }
}

document.addEventListener("keydown", (event) => {
  if (event.target.matches("input, textarea, select, [contenteditable=true]")) return;
  if (MOBILE.matches && compactView !== "missions") return;
  const cards = [...document.querySelectorAll("#decisions .decision-card, #missions .card")];
  if (!cards.length || !["j", "k", "a", "d"].includes(event.key)) return;
  event.preventDefault();
  let index = Math.max(0, cards.findIndex((card) => card.classList.contains("inbox-selected")));
  if (event.key === "j") index = Math.min(cards.length - 1, index + 1);
  if (event.key === "k") index = Math.max(0, index - 1);
  cards.forEach((card, at) => card.classList.toggle("inbox-selected", at === index));
  const selected = cards[index]; selected.scrollIntoView({ block: "nearest" });
  if (event.key === "a") selected.querySelector(".actions .primary")?.click();
  if (event.key === "d") selected.click();
});

/* ---------- refresh loop (GET only — the server drives state) ---------- */
/* ---------- graph explorer (view-graph) --------------------------------
   The whole graph as a live instrument: windowed slice from /api/v1/graph,
   rendered by vendored force-graph (canvas). Self-contained view — nothing
   here relocates between form factors, so placePanels() stays untouched. */
const FORCE_GRAPH_SRC = "/vendor/force-graph.min.js?v=1.51.4";
let forceGraphLoading = null;
function ensureForceGraph() {
  if (window.ForceGraph) return Promise.resolve();
  if (!forceGraphLoading) {
    forceGraphLoading = new Promise((resolve, reject) => {
      const script = document.createElement("script");
      script.src = FORCE_GRAPH_SRC;
      script.onload = resolve;
      script.onerror = () => {
        forceGraphLoading = null;
        reject(new Error("force-graph failed to load"));
      };
      document.head.appendChild(script);
    });
  }
  return forceGraphLoading;
}

const graphX = {
  fg: null, nodes: new Map(), links: [], linkKeys: new Set(),
  adjacency: new Map(), linkIndex: new Map(),
  typesOff: new Set(), range: "24h", derived: false, q: "", live: true,
  timeAxis: false, focusRoot: null, selected: null, hover: null,
  hoverSet: null, lastId: "", typeCounts: {}, totalNodes: 0,
  colors: null, sprites: new Map(), generation: 0, entered: false,
  pendingFit: false, mode: "canvas", truncated: false,
  reducedMotion: window.matchMedia("(prefers-reduced-motion: reduce)").matches,
};
const GRAPH_MODE_KEY = "agentos-graph-mode";
const graphTimeline = window.GraphTimeLapse.create({
  nodes: () => [...graphX.nodes.values()],
  links: () => graphX.links,
  formatTimestamp,
  applyData: (data) => {
    rebuildGraphIndexes(data.links);
    if (graphX.fg) graphX.fg.graphData(data);
    renderGraphList(data.nodes);
  },
  selectedId: () => graphX.selected?.id,
  windowInfo: () => ({ truncated: graphX.truncated, totalNodes: graphX.totalNodes }),
  refreshLive: () => renderGraphLive(),
  isLive: () => graphX.live,
  reducedMotion: graphX.reducedMotion,
});

const GRAPH_TYPE_ORDER = [
  "Mission", "Decision", "Answer", "Idea", "Conversation", "Run",
  "Event", "Evidence", "Review", "PullRequest", "Receipt", "Memory",
];

function graphColors() {
  const style = getComputedStyle(document.documentElement);
  const read = (name) => style.getPropertyValue(name).trim();
  return {
    acc: read("--acc"), amber: read("--amber"), red: read("--red"),
    ink: read("--ink"), ink2: read("--ink2"), ink3: read("--ink3"),
    rule: read("--rule"), line: read("--line"), well: read("--well"),
    surface: read("--surface"),
  };
}

function graphTypeColor(type) {
  const c = graphX.colors;
  if (["Mission", "PullRequest", "Receipt"].includes(type)) return c.acc;
  if (["Decision", "Answer", "Review", "Evidence"].includes(type)) return c.amber;
  if (["Idea", "Conversation", "Memory"].includes(type)) return c.ink2;
  return c.ink3; // Run, Event, anything future
}

/* Bloom is reserved for transitions/selection per the design system: the
   sprite is only painted for arrivals, hover emphasis, and the selection
   ring — base nodes stay crisp discs. Prerendered because per-node
   shadowBlur is a slideshow at 1.5k nodes. */
function graphSprite(color) {
  if (graphX.sprites.has(color)) return graphX.sprites.get(color);
  const size = 64;
  const sprite = document.createElement("canvas");
  sprite.width = sprite.height = size;
  const ctx = sprite.getContext("2d");
  const gradient = ctx.createRadialGradient(
    size / 2, size / 2, 2, size / 2, size / 2, size / 2);
  gradient.addColorStop(0, color);
  gradient.addColorStop(0.35, color + "55");
  gradient.addColorStop(1, color + "00");
  ctx.fillStyle = gradient;
  ctx.fillRect(0, 0, size, size);
  graphX.sprites.set(color, sprite);
  return sprite;
}

function graphNodeRadius(node) {
  const degree = (graphX.adjacency.get(node.id) || new Set()).size;
  const base = node.type === "Mission" ? 4.5 : 3;
  return base + Math.min(3, Math.sqrt(degree));
}

function paintGraphNode(node, ctx, scale) {
  const c = graphX.colors;
  const color = graphTypeColor(node.type);
  const radius = graphNodeRadius(node);
  const highlightActive = graphX.hover || graphX.selected;
  const inHighlight = !highlightActive
    || node === graphX.hover || node === graphX.selected
    || (graphX.hoverSet && graphX.hoverSet.has(node.id));
  ctx.globalAlpha = inHighlight ? 1 : 0.18;

  const freshness = !graphX.reducedMotion && node.arrivedAt
    ? Math.max(0, 1 - (Date.now() - node.arrivedAt) / 8000) : 0;
  if (freshness > 0 || node === graphX.selected || node === graphX.hover) {
    const bloom = radius * (5 + freshness * 5);
    ctx.globalAlpha *= (node === graphX.selected || node === graphX.hover)
      ? 0.9 : freshness;
    ctx.drawImage(graphSprite(color), node.x - bloom / 2,
                  node.y - bloom / 2, bloom, bloom);
    ctx.globalAlpha = inHighlight ? 1 : 0.18;
  }

  ctx.beginPath();
  ctx.arc(node.x, node.y, radius, 0, 2 * Math.PI);
  ctx.fillStyle = color;
  ctx.fill();
  if (node === graphX.selected || node.id === graphX.focusRoot) {
    ctx.lineWidth = 1.5 / scale;
    ctx.strokeStyle = c.acc;
    ctx.beginPath();
    ctx.arc(node.x, node.y, radius + 3 / scale, 0, 2 * Math.PI);
    ctx.stroke();
  }

  const labelled = scale > 2.1 || node === graphX.selected
    || node === graphX.hover
    || (graphX.hover && graphX.hoverSet && graphX.hoverSet.has(node.id));
  if (labelled) {
    if (node.__label === undefined) {
      const text = String(node.summary || "");
      node.__label = text.length > 34 ? `${text.slice(0, 33)}…` : text;
    }
    ctx.font = `${Math.max(2.5, 11 / scale)}px "Commit Mono", ui-monospace, Menlo, monospace`;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    ctx.fillStyle = c.ink;
    ctx.fillText(node.__label, node.x, node.y + radius + 2 / scale);
  }
  ctx.globalAlpha = 1;
}

function graphLinkOnPath(link) {
  if (!graphX.selected) return false;
  const set = graphX.linkIndex.get(graphX.selected.id);
  return Boolean(set && set.has(link));
}

function initGraphInstance() {
  const element = $("graph-canvas");
  const fg = ForceGraph()(element);
  fg.backgroundColor("rgba(0,0,0,0)")
    .width(element.clientWidth)
    .height(element.clientHeight)
    .cooldownTicks(250)
    .d3AlphaDecay(0.032)
    .d3VelocityDecay(0.35)
    .nodeId("id")
    .nodeLabel(null)
    .nodeCanvasObject(paintGraphNode)
    .nodePointerAreaPaint((node, color, ctx) => {
      ctx.beginPath();
      ctx.arc(node.x, node.y, graphNodeRadius(node) + 5, 0, 2 * Math.PI);
      ctx.fillStyle = color;
      ctx.fill();
    })
    .linkColor((link) => {
      const c = graphX.colors;
      if (link.kind === "derived") return c.ink3 + "44";
      if (graphLinkOnPath(link)) return c.acc + "99";
      const highlightActive = graphX.hover || graphX.selected;
      if (highlightActive && !graphLinkOnPath(link)) {
        const set = graphX.hover && graphX.linkIndex.get(graphX.hover.id);
        if (!set || !set.has(link)) return c.rule + "33";
      }
      return c.rule;
    })
    .linkLineDash((link) => link.kind === "derived" ? [2, 3] : null)
    .linkWidth((link) => graphLinkOnPath(link) ? 1.5 : 1)
    .linkDirectionalParticles((link) =>
      !graphX.reducedMotion && graphLinkOnPath(link) ? 2 : 0)
    .linkDirectionalParticleSpeed(0.006)
    .linkDirectionalParticleWidth(2.5)
    .linkDirectionalParticleColor(() => graphX.colors.acc)
    .onNodeHover((node) => {
      graphX.hover = node || null;
      graphX.hoverSet = node ? graphX.adjacency.get(node.id) || new Set() : null;
      element.style.cursor = node ? "pointer" : "";
    })
    .onNodeClick((node) => selectGraphNode(node))
    .onBackgroundClick(() => {
      graphX.selected = null;
      $("graph-detail").classList.add("hidden");
      graphTimeline.renderSelection();
    })
    .onEngineStop(() => {
      // fit once the layout settles — fitting at data-arrival time frames
      // the pre-layout cluster huddled at the origin. The second pass
      // covers the slight contraction that continues past engine stop.
      if (graphX.pendingFit) {
        graphX.pendingFit = false;
        fg.zoomToFit(graphX.reducedMotion ? 0 : 400, 60);
        // rAF throttling can stretch the tail of the simulation past the
        // stop event; late passes re-frame the final contraction
        setTimeout(() => fg.zoomToFit(300, 60), 800);
        setTimeout(() => fg.zoomToFit(300, 60), 2000);
      }
    });
  window.addEventListener("resize", () => {
    if (!$("view-graph").classList.contains("hidden")) {
      fg.width(element.clientWidth).height(element.clientHeight);
    }
  });
  return fg;
}

function applyGraphMode() {
  const canvas = graphX.mode === "canvas";
  $("graph-mode-canvas").setAttribute("aria-pressed", String(canvas));
  $("graph-mode-list").setAttribute("aria-pressed", String(!canvas));
  $("graph-canvas").classList.toggle("hidden", !canvas);
  $("graph-list").classList.toggle("hidden", canvas);
  $("graph-timeaxis").disabled = !canvas;
  $("graph-fit").disabled = !canvas;
  if (canvas && graphX.fg) graphX.fg.resumeAnimation();
  if (!canvas && graphX.fg) graphX.fg.pauseAnimation();
}

async function ensureGraphRenderer() {
  if (graphX.fg) return true;
  const status = $("graph-status");
  try {
    status.textContent = "Loading renderer…";
    await ensureForceGraph();
    graphX.colors = graphColors();
    graphX.sprites.clear();
    graphX.fg = initGraphInstance();
    if (graphX.nodes.size) {
      const data = graphTimeline.visibleData();
      graphX.pendingFit = true;
      graphX.fg.graphData({ nodes: data.nodes, links: data.links });
    }
    return true;
  } catch (error) {
    status.textContent = `Canvas unavailable: ${error.message}. List view remains available.`;
    return false;
  }
}

async function setGraphMode(mode, { persist = true } = {}) {
  graphX.mode = mode === "list" ? "list" : "canvas";
  if (persist) {
    try { localStorage.setItem(GRAPH_MODE_KEY, graphX.mode); } catch {}
  }
  applyGraphMode();
  if (graphX.mode === "canvas") {
    const ready = await ensureGraphRenderer();
    if (ready && graphX.nodes.size) {
      graphX.fg.width($("graph-canvas").clientWidth)
        .height($("graph-canvas").clientHeight);
      graphX.fg.resumeAnimation();
    }
  } else {
    renderGraphList(graphTimeline.visibleData().nodes);
  }
}

async function enterGraphView() {
  if (!graphX.entered) {
    graphX.entered = true;
    initGraphControls();
    graphX.mode = graphTimeline.savedMode(GRAPH_MODE_KEY);
  }
  applyGraphMode();
  if (graphX.mode === "canvas") await ensureGraphRenderer();
  await fetchGraphWindow({ full: true });
}

function leaveGraphView() {
  graphTimeline.stop();
  if (graphX.fg) graphX.fg.pauseAnimation();
}

function initGraphControls() {
  $("graph-mode-canvas").addEventListener("click", () => setGraphMode("canvas"));
  $("graph-mode-list").addEventListener("click", () => setGraphMode("list"));
  $("graph-range").addEventListener("change", (event) => {
    graphX.range = event.target.value;
    fetchGraphWindow({ full: true });
  });
  let searchTimer;
  $("graph-search").addEventListener("input", (event) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      graphX.q = event.target.value.trim();
      fetchGraphWindow({ full: true });
    }, 300);
  });
  graphTimeline.bind();
  const toggle = (id, apply) => {
    $(id).addEventListener("click", () => {
      const button = $(id);
      const on = button.getAttribute("aria-pressed") !== "true";
      button.setAttribute("aria-pressed", String(on));
      apply(on);
    });
  };
  toggle("graph-derived", (on) => {
    graphX.derived = on;
    fetchGraphWindow({ full: true });
  });
  toggle("graph-timeaxis", (on) => {
    graphX.timeAxis = on;
    applyTimeAxis();
  });
  toggle("graph-live", (on) => {
    graphX.live = on;
    if (on && !graphTimeline.inspecting) renderGraphLive();
  });
  $("graph-fit").addEventListener("click", () => {
    if (graphX.fg) graphX.fg.zoomToFit(400, 60);
  });
  document.addEventListener("visibilitychange", () => {
    if (!graphX.fg) return;
    if (document.hidden) graphX.fg.pauseAnimation();
    else if (!$("view-graph").classList.contains("hidden")) {
      graphX.fg.resumeAnimation();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && !$("view-graph").classList.contains("hidden")) {
      graphX.selected = null;
      $("graph-detail").classList.add("hidden");
      graphTimeline.renderSelection();
    }
  });
  const scheme = window.matchMedia("(prefers-color-scheme: dark)");
  scheme.addEventListener("change", () => {
    graphX.colors = graphColors();
    graphX.sprites.clear();
  });
  const motion = window.matchMedia("(prefers-reduced-motion: reduce)");
  motion.addEventListener("change", (event) => {
    graphX.reducedMotion = event.matches;
    graphTimeline.setReducedMotion(event.matches);
    if (graphX.fg) graphX.fg.refresh();
  });
}

async function fetchGraphWindow({ full }) {
  const generation = ++graphX.generation;
  const params = new URLSearchParams();
  if (full) {
    const since = graphTimeline.since(graphX.range);
    if (since) params.set("since", since);
    if (graphX.q) params.set("q", graphX.q);
  } else {
    if (!graphX.lastId) return;
    params.set("since", graphX.lastId);
    params.set("edges", "touching");
  }
  if (graphX.typesOff.size) {
    const kept = GRAPH_TYPE_ORDER.filter((t) => !graphX.typesOff.has(t));
    params.set("types", kept.join(","));
  }
  params.set("kinds", graphX.derived ? "all" : "asserted");
  let payload;
  try { payload = await api(`/api/v1/graph?${params}`); }
  catch (error) {
    $("graph-status").textContent = `Graph unavailable: ${error.message}`;
    return;
  }
  if (generation !== graphX.generation || graphX.focusRoot) return;
  mergeGraphWindow(payload, { replace: full });
}

function mergeGraphWindow(payload, { replace }) {
  const selectedId = graphX.selected && graphX.selected.id;
  if (replace) {
    graphTimeline.reset();
    graphX.nodes.clear();
    graphX.links = [];
    graphX.linkKeys.clear();
  }
  let added = 0;
  let addedLinks = 0;
  for (const view of payload.nodes) {
    if (graphX.nodes.has(view.id)) continue;
    graphX.nodes.set(view.id, { ...view, arrivedAt: replace ? 0 : Date.now() });
    added += 1;
  }
  for (const edge of payload.edges) {
    const key = `${edge.src}|${edge.dst}|${edge.type}|${edge.kind}`;
    if (graphX.linkKeys.has(key)) continue;
    if (!graphX.nodes.has(edge.src) || !graphX.nodes.has(edge.dst)) continue;
    graphX.linkKeys.add(key);
    graphX.links.push({ source: edge.src, target: edge.dst,
                        type: edge.type, kind: edge.kind,
                        weight: edge.weight });
    addedLinks += 1;
  }
  // a quiet live poll must not touch graphData(): re-assigning it reheats
  // the simulation, which would jiggle the layout every 4 seconds forever
  if (!replace && !added && !addedLinks) {
    if (payload.latest_id) graphX.lastId = payload.latest_id;
    return;
  }
  // incremental arrivals spawn beside a linked neighbor, not at the origin
  if (!replace && added) {
    for (const link of graphX.links) {
      const source = typeof link.source === "object"
        ? link.source : graphX.nodes.get(link.source);
      const target = typeof link.target === "object"
        ? link.target : graphX.nodes.get(link.target);
      if (!source || !target) continue;
      if (source.arrivedAt && !target.arrivedAt
          && source.x === undefined && target.x !== undefined) {
        source.x = target.x + 8; source.y = target.y + 8;
      } else if (target.arrivedAt && !source.arrivedAt
          && target.x === undefined && source.x !== undefined) {
        target.x = source.x + 8; target.y = source.y + 8;
      }
    }
  }
  graphX.selected = selectedId ? graphX.nodes.get(selectedId) || null : null;
  if (selectedId && !graphX.selected) $("graph-detail").classList.add("hidden");
  if (payload.latest_id) graphX.lastId = payload.latest_id;
  if (replace) {
    graphX.typeCounts = payload.type_counts || {};
    graphX.totalNodes = payload.total_nodes || 0;
    graphX.truncated = Boolean(payload.truncated);
    renderGraphChips();
  }
  const nodes = [...graphX.nodes.values()];
  if (replace && nodes.length) graphX.pendingFit = true;
  graphTimeline.render({ force: true });
  if (graphX.fg && added && !replace) graphX.fg.d3ReheatSimulation();
  if (graphX.timeAxis) applyTimeAxis();
  if (graphX.selected) renderGraphDetail(graphX.selected);
}

function renderGraphList(visibleNodes = [...graphX.nodes.values()]) {
  const list = $("graph-list");
  list.replaceChildren();
  const nodes = [...visibleNodes].sort((a, b) =>
    `${b.created_at || ""}${b.id}`.localeCompare(`${a.created_at || ""}${a.id}`));
  if (!nodes.length) {
    const empty = document.createElement("p");
    empty.className = "graph-list-empty muted";
    empty.textContent = "No artifacts match this window and its filters.";
    list.appendChild(empty);
    return;
  }
  const fragment = document.createDocumentFragment();
  for (const node of nodes) {
    const row = document.createElement("button");
    row.type = "button";
    row.className = "graph-list-row";
    row.dataset.nodeId = node.id;
    row.setAttribute("aria-current", String(Boolean(
      graphX.selected && graphX.selected.id === node.id)));
    row.setAttribute("aria-label", `${node.type}: ${node.summary || "Untitled artifact"}`);
    const type = document.createElement("span");
    type.className = "graph-list-type";
    type.textContent = node.type;
    const summary = document.createElement("span");
    summary.className = "graph-list-summary";
    summary.textContent = node.summary || "Untitled artifact";
    const meta = document.createElement("span");
    meta.className = "graph-list-meta";
    meta.textContent = `${node.creator || "Unknown creator"} · ${formatTimestamp(node.created_at)}`;
    row.append(type, summary, meta);
    row.addEventListener("click", () => selectGraphNode(node));
    fragment.appendChild(row);
  }
  list.appendChild(fragment);
}

function rebuildGraphIndexes(links = graphX.links) {
  graphX.adjacency = new Map();
  graphX.linkIndex = new Map();
  for (const link of links) {
    const src = typeof link.source === "object" ? link.source.id : link.source;
    const dst = typeof link.target === "object" ? link.target.id : link.target;
    if (!graphX.adjacency.has(src)) graphX.adjacency.set(src, new Set());
    if (!graphX.adjacency.has(dst)) graphX.adjacency.set(dst, new Set());
    graphX.adjacency.get(src).add(dst);
    graphX.adjacency.get(dst).add(src);
    if (!graphX.linkIndex.has(src)) graphX.linkIndex.set(src, new Set());
    if (!graphX.linkIndex.has(dst)) graphX.linkIndex.set(dst, new Set());
    graphX.linkIndex.get(src).add(link);
    graphX.linkIndex.get(dst).add(link);
  }
}

function renderGraphChips() {
  const wrap = $("graph-type-chips");
  wrap.replaceChildren();
  const known = new Set(GRAPH_TYPE_ORDER);
  const types = [...GRAPH_TYPE_ORDER.filter((t) => t in graphX.typeCounts),
                 ...Object.keys(graphX.typeCounts)
                   .filter((t) => !known.has(t)).sort()];
  for (const type of types) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "graph-chip";
    chip.setAttribute("aria-pressed", String(!graphX.typesOff.has(type)));
    const label = document.createElement("span");
    label.textContent = `${type.toLowerCase()} `;
    const count = document.createElement("span");
    count.className = "chip-count";
    count.textContent = String(graphX.typeCounts[type] || 0);
    chip.append(label, count);
    chip.addEventListener("click", () => {
      if (graphX.typesOff.has(type)) graphX.typesOff.delete(type);
      else graphX.typesOff.add(type);
      fetchGraphWindow({ full: true });
    });
    wrap.appendChild(chip);
  }
}

function applyTimeAxis() {
  const nodes = [...graphX.nodes.values()];
  if (!graphX.timeAxis) {
    for (const node of nodes) delete node.fy;
  } else if (nodes.length > 1) {
    const stamps = nodes.map((node) => Date.parse(node.created_at) || 0);
    const min = Math.min(...stamps);
    const span = Math.max(1, Math.max(...stamps) - min);
    const height = 600;
    nodes.forEach((node, index) => {
      const t = (stamps[index] - min) / span; // 0 oldest → 1 newest
      node.fy = (0.5 - t) * height;           // newest at the top
    });
  }
  if (graphX.fg) graphX.fg.d3ReheatSimulation();
}

function selectGraphNode(node) {
  graphX.selected = node;
  graphTimeline.renderSelection();
  renderGraphDetail(node);
}

function renderGraphDetail(node) {
  const detail = $("graph-detail");
  detail.replaceChildren();
  detail.classList.remove("hidden");
  const badge = document.createElement("span");
  badge.className = "badge";
  badge.textContent = node.type.toUpperCase();
  detail.appendChild(badge);
  const summary = document.createElement("div");
  summary.className = "gd-summary";
  summary.textContent = node.summary || "";
  detail.appendChild(summary);
  const meta = document.createElement("div");
  meta.className = "gd-meta mono";
  meta.textContent =
    `${node.creator || "?"} · ${formatTimestamp(node.created_at)}\n${node.id}`;
  detail.appendChild(meta);
  const actions = document.createElement("div");
  actions.className = "gd-actions";
  const focus = document.createElement("button");
  focus.type = "button";
  focus.textContent = "focus";
  focus.addEventListener("click", () => focusGraphOn(node.id));
  actions.appendChild(focus);
  if (node.type === "Mission") {
    const open = document.createElement("button");
    open.type = "button";
    open.textContent = "open mission";
    open.addEventListener("click", () => {
      setView("work");
      selectMission(node.id);
    });
    actions.appendChild(open);
    const evidence = document.createElement("a");
    evidence.href = `/api/v1/missions/${encodeURIComponent(node.id)}/evidence-pack?format=markdown`;
    evidence.target = "_blank";
    evidence.rel = "noopener";
    evidence.textContent = "evidence pack";
    actions.appendChild(evidence);
  }
  const copy = document.createElement("button");
  copy.type = "button";
  copy.textContent = "copy id";
  copy.addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(node.id); copy.textContent = "copied"; }
    catch { copy.textContent = "copy failed"; }
    setTimeout(() => { copy.textContent = "copy id"; }, 1500);
  });
  actions.appendChild(copy);
  detail.appendChild(actions);
  graphTimeline.discloseSelection();
}

async function focusGraphOn(nodeId) {
  let payload;
  try { payload = await api(`/api/v1/subgraph/${encodeURIComponent(nodeId)}`); }
  catch (error) {
    $("graph-status").textContent = `Focus failed: ${error.message}`;
    return;
  }
  graphX.focusRoot = nodeId;
  const normalized = {
    nodes: payload.nodes,
    edges: payload.edges.map((edge) =>
      ({ ...edge, kind: "asserted", weight: null })),
    type_counts: graphX.typeCounts, total_nodes: graphX.totalNodes,
    truncated: payload.truncated, latest_id: "",
  };
  mergeGraphWindow(normalized, { replace: true });
  const crumb = $("graph-crumb");
  crumb.replaceChildren();
  crumb.classList.remove("hidden");
  const back = document.createElement("button");
  back.type = "button";
  back.textContent = "‹ back to window";
  back.addEventListener("click", async () => {
    graphX.focusRoot = null;
    crumb.classList.add("hidden");
    await fetchGraphWindow({ full: true });
  });
  crumb.appendChild(back);
}

async function renderGraphLive() {
  if (!graphX.fg || !graphX.live || graphX.focusRoot || document.hidden
      || graphTimeline.inspecting) return;
  await fetchGraphWindow({ full: false });
}

const SNAPSHOT_ENDPOINTS = {
  director: ["/api/v1/brain/status", "/api/v1/brain/thread"],
  jobs: ["/api/v1/jobs"],
  backlog: ["/api/v1/backlog"],
  conversations: ["/api/v1/conversations"],
  decisions: ["/api/v1/decisions"],
  missions: ["/api/v1/missions"],
  activity: ["/api/v1/activity"],
  fleet: ["/api/v1/cockpit/fleet"],
};
const SNAPSHOT_RENDERERS = {
  jobs: renderJobs, backlog: renderBacklog,
  conversations: renderPlanning, decisions: renderDecisions,
  missions: renderMissions, activity: renderActivity, fleet: renderFleet,
  // Director summarizes the current mission and Needs You count rendered
  // above, so it must consume those projections after they are current.
  director: renderDirector,
};
const SNAPSHOT_PANELS = {
  director: "director-panel", jobs: "jobs-panel", backlog: "backlog-panel",
  conversations: "planning-panel", decisions: "decisions-panel",
  missions: "missions-panel", activity: "activity-panel", fleet: "fleet",
};
let snapshotCursor = "";
let snapshotInFlight = null;
let snapshotAbort = null;
let refreshPending = false;
let changesAbort = null;
let changesInFlight = null;
let safetyTimer = null;
let diagnosticsInFlight = null;

function snapshotStatus(name, resource) {
  const target = $(SNAPSHOT_PANELS[name]);
  if (!target) return;
  target.querySelector(".snapshot-resource-state")?.remove();
  if (!resource.error && !resource.stale) return;
  const line = document.createElement("p");
  line.className = "snapshot-resource-state error-state";
  line.setAttribute("role", "status");
  const observed = resource.observed_at
    ? ` Last successful observation ${new Date(resource.observed_at).toLocaleString()}.`
    : " No successful observation is available.";
  line.textContent = `${name} refresh failed: ${
    resource.error?.detail || "unavailable"}.${observed}`;
  target.prepend(line);
}

function cacheSnapshotResource(name, resource) {
  if (!resource.available) return;
  const endpoints = SNAPSHOT_ENDPOINTS[name] || [];
  if (name === "director") {
    snapshotApiCache.set(endpoints[0], resource.value.status);
    snapshotApiCache.set(endpoints[1], resource.value.thread);
  } else if (endpoints[0]) {
    snapshotApiCache.set(endpoints[0], resource.value);
  }
}

async function applySnapshot(snapshot) {
  const arrivedAt = Date.now();
  snapshotCursor = snapshot.cursor || snapshotCursor;
  snapshotApiCache = new Map();
  for (const [name, resource] of Object.entries(snapshot.resources || {})) {
    cacheSnapshotResource(name, resource);
  }
  try {
    for (const [name, renderer] of Object.entries(SNAPSHOT_RENDERERS)) {
      const resource = snapshot.resources?.[name];
      if (!resource) continue;
      if (resource.available) await renderer();
      snapshotStatus(name, resource);
    }
  } finally {
    snapshotApiCache = null;
  }
  noteDecisionsSnapshot(snapshot.resources?.decisions, arrivedAt);
  if (!$("view-history").classList.contains("hidden")) renderHistory();
  if (!$("view-graph").classList.contains("hidden")) renderGraphLive();
}

function scheduleSafetyRefresh() {
  clearTimeout(safetyTimer);
  if (!document.hidden) safetyTimer = setTimeout(refresh, 90000);
}

async function runSnapshotRefresh() {
  snapshotAbort = new AbortController();
  try {
    const snapshot = await api("/api/v1/cockpit/snapshot", {
      signal: snapshotAbort.signal,
    }).catch((error) => { if (error.name !== "AbortError") noteDecisionsRead(null, true); throw error; });
    if (!document.hidden) await applySnapshot(snapshot);
  } catch (error) {
    if (error.name !== "AbortError") console.error(error);
  } finally {
    snapshotAbort = null;
    scheduleSafetyRefresh();
  }
}

async function refresh() {
  if (document.hidden) return;
  if (snapshotInFlight) {
    refreshPending = true;
    return snapshotInFlight;
  }
  snapshotInFlight = runSnapshotRefresh();
  try {
    await snapshotInFlight;
  } finally {
    snapshotInFlight = null;
    if (refreshPending && !document.hidden) {
      refreshPending = false;
      return refresh();
    }
    startChanges();
  }
}

async function startChanges() {
  if (document.hidden || changesInFlight || !snapshotCursor) return;
  changesAbort = new AbortController();
  changesInFlight = api(
    `/api/v1/cockpit/changes?cursor=${encodeURIComponent(snapshotCursor)}&wait=25`,
    { signal: changesAbort.signal },
  );
  try {
    const changes = await changesInFlight;
    noteDecisionsRead(Date.now());
    snapshotCursor = changes.cursor || snapshotCursor;
    if ((changes.invalidated || []).length) await refresh();
  } catch (error) {
    if (error.name !== "AbortError") { console.error(error); noteDecisionsRead(null, true); }
  } finally {
    changesAbort = null;
    changesInFlight = null;
    if (!document.hidden) setTimeout(startChanges, 0);
  }
}

async function refreshDiagnostics() {
  if (document.hidden) return;
  const systemOpen = (
    !$("view-system").classList.contains("hidden") ||
    compactView === "system"
  );
  if (!systemOpen) return;
  if (diagnosticsInFlight) return diagnosticsInFlight;
  diagnosticsInFlight = Promise.allSettled([renderDoctor(), renderScoreboard(), loadUsagePanel()]);
  try { await diagnosticsInFlight; }
  finally { diagnosticsInFlight = null; }
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    clearTimeout(safetyTimer);
    snapshotAbort?.abort();
    changesAbort?.abort();
    refreshPending = false;
    return;
  }
  refresh();
  refreshDiagnostics();
});

// Older Brain thread pages fetched on demand; each poll re-renders the newest page.
const BRAIN_THREAD_PAGE = 60;
const brainOlderEntries = { assistant: [], operator: [] };

function mergeOlderBrainEntries(thread) {
  for (const role of ["assistant", "operator"]) {
    const page = thread.roles?.[role];
    if (!page || !brainOlderEntries[role].length) continue;
    const seen = new Set((page.entries || []).map((entry) => entry.id));
    page.entries = [...brainOlderEntries[role].filter((entry) => !seen.has(entry.id)), ...(page.entries || [])];
    page.older_loaded = true;  // the view shows every merged entry, not only the newest few
  }
  return thread;
}

function attachLoadOlder(target, thread) {
  const list = target.querySelector(".director-thread");
  const entries = thread.roles?.[activeBrainRole]?.entries || [];
  if (!list || entries.length < BRAIN_THREAD_PAGE || !entries[0]?.id) return;
  const button = document.createElement("button");
  button.type = "button";
  button.className = "director-load-older";
  button.textContent = "Load older messages";
  button.addEventListener("click", async () => {
    button.disabled = true;
    const role = activeBrainRole;
    const query = `role=${role}&limit=${BRAIN_THREAD_PAGE}&before=${encodeURIComponent(entries[0].id)}`;
    try {
      const older = await api(`/api/v1/brain/thread?${query}`);
      brainOlderEntries[role] = [...(older.roles?.[role]?.entries || []), ...brainOlderEntries[role]];
      await renderDirector();
    } catch (error) {
      button.disabled = false;
      button.textContent = `Could not load older messages: ${error.message}`;
    }
  });
  list.prepend(button);
}

async function renderDirector() {
  const target = $("director-summary");
  if (!target) return;
  try {
    const [status, thread, monitors] = await Promise.all([
      api("/api/v1/brain/status"), api("/api/v1/brain/thread").then(mergeOlderBrainEntries),
      // A failed audit read is itself shown red; it never hides the section.
      api("/api/v1/monitors").catch((error) => ({ error: String(error?.message || error) }))]);
    const assistant = status.roles?.assistant || {};
    const operator = status.roles?.operator || {};
    const operatorThread = thread.roles?.operator || {};
    const assistantEntries = thread.roles?.assistant?.entries || [];
    const assistantReplied = pendingAssistantTurnId && assistantEntries.some(
      (entry) => entry.in_reply_to === pendingAssistantTurnId);
    if (assistantReplied) {
      pendingAssistantTurnId = null;
      setBrainReceipt("assistant", "Assistant replied.");
    }
    const operatorNow = operator.dashboard?.now || {};
    $("brain-state").textContent = activeBrainRole === "assistant"
      ? `· ${assistant.enabled ? (pendingAssistantTurnId ? "Thinking" : "Ready") : "Off"}`
      : `· ${operatorNow.label || "Unavailable"}`;
    const goal = operator.goal || operator.standing_intent || operatorThread.goal;
    const delivery = $("brain-delivery");
    const operatorHasBuild = Boolean(operator.has_active_mission);
    const operatorHasActiveGoal = Boolean(goal && goal.status === "active");
    operatorHasActiveBuild = operatorHasBuild;
    delivery.classList.toggle("hidden",
      activeBrainRole !== "operator" || !operatorHasBuild);
    $("brain-delivery-now").disabled = activeBrainRole === "operator";
    if (activeBrainRole === "assistant") $("brain-message-mode").value = "message";
    else if (operatorHasActiveGoal && $("brain-message-mode").value === "message") {
      $("brain-message-mode").value = "follow_up";
    }
    const goalButton = $("brain-goal-open");
    if (goalButton) {
      goalButton.textContent = goal ? "Change assignment" : "Set assignment";
      goalButton.dataset.goal = goal?.statement || "";
      goalButton.classList.toggle("hidden", activeBrainRole !== "operator");
    }
    const composeLabel = $("brain-compose-label");
    const composeHelp = $("brain-compose-help");
    const input = $("brain-message");
    composeLabel.textContent = activeBrainRole === "assistant"
      ? "Ask Assistant" : "Message Operator";
    composeHelp.textContent = activeBrainRole === "assistant"
      ? "Ask questions or send work to Operator."
      : !operatorHasActiveGoal
      ? "Set an assignment before steering the Operator."
      : operatorHasBuild
      ? "Queue a follow-up or change the approach after the current Build."
      : "Give the Operator a follow-up for its active assignment.";
    input.placeholder = activeBrainRole === "assistant"
      ? "Ask about Agent OS" : operatorHasBuild
      ? "What should the Operator do next?" : operatorHasActiveGoal
      ? "What should the Operator do next?" : "Set an assignment to begin";
    input.disabled = !status.enabled || (
      activeBrainRole === "operator" && !operatorHasActiveGoal);
    target.innerHTML = window.BrainDashboardUI.renderRole({
      role: activeBrainRole, status, thread, monitors, esc, attr,
      renderTurn: renderDirectorTurn,
    });
    const attention = $("brain-operator-attention");
    const needsYou = operatorNow.state === "needs_you";
    attention.textContent = needsYou ? "Needs you" : "";
    attention.classList.toggle("hidden", !needsYou);
    target.querySelectorAll("[data-director-mission]").forEach((button) =>
      button.addEventListener("click", () => selectMission(button.dataset.directorMission)));
    target.querySelectorAll("[data-brain-open-goal]").forEach((button) =>
      button.addEventListener("click", openBrainGoal));
    target.querySelectorAll("[data-brain-goal-action]").forEach((button) =>
      button.addEventListener("click", () => updateBrainGoal(button.dataset.brainGoalAction)));
    target.querySelectorAll("[data-brain-branch-from]").forEach((button) =>
      button.addEventListener("click", () => {
        brainBranchOrigin = {
          id: button.dataset.brainBranchFrom,
          summary: button.dataset.brainBranchSummary || "Earlier turn",
        };
        $("brain-message-mode").value = "steer";
        renderBrainBranchOrigin();
        $("brain-message").focus();
      }));
    attachLoadOlder(target, thread);
    const directorThread = target.querySelector(".director-thread");
    if (directorThread) directorThread.scrollTop = directorThread.scrollHeight;
  } catch (error) {
    target.innerHTML = `<p class="error-state">Brain unavailable: ${esc(error.message)}</p>`;
  }
}

async function updateBrainGoal(action) {
  const label = { pause: "Pausing goal…", resume: "Resuming goal…",
    complete: "Completing goal…", autopilot: "Turning on Autopilot…" }[action];
  setBrainReceipt("operator", label || "Updating goal…");
  try {
    await api("/api/v1/brain/message", {
      method: "POST", body: JSON.stringify({
        message: `/${action}`, agent_role: "operator" })});
    setBrainReceipt("operator", { pause: "Goal paused.", resume: "Goal resumed.",
      complete: "Goal completed.", autopilot: "Autopilot requested. Answer the card under Needs you." }[action]);
    await renderDirector();
  } catch (error) {
    setBrainReceipt("operator", `Goal not updated: ${error.message}`);
  }
}

function renderDirectorTurn(entry) {
  const speaker = entry.role === "owner" ? "You"
    : entry.agent_role === "assistant" ? "Assistant" : "Operator";
  const reason = entry.reason && entry.reason !== entry.summary
    ? `<span class="director-turn-reason">${esc(entry.reason)}</span>` : "";
  const result = entry.result && entry.result !== entry.summary
    ? `<span class="director-turn-result">${esc(entry.result)}</span>` : "";
  const facts = [
    hasDistinctTurnAction(entry) ? `Action: ${entry.action_label}` : "",
    entry.kind === "authorization" && entry.answered === false
      ? "" : hasDistinctTurnState(entry) ? entry.state_label : "",
    entry.consequence || "",
    entry.branch_origin_summary
      ? `Starting from: ${entry.branch_origin_summary}` : "",
  ].filter(Boolean);
  const detail = entry.detail
    ? `<details><summary>Full details</summary><p>${esc(entry.detail)}</p></details>` : "";
  const branchDetails = entry.proposal_digest
    ? `<details><summary>Branch details</summary><p><strong>Proposal digest</strong><br><code>${esc(entry.proposal_digest)}</code></p></details>`
    : "";
  const review = entry.kind === "authorization" && entry.answered === false
    ? `<a class="director-turn-review" href="#decision-${esc(entry.id)}">Review decision</a>`
    : "";
  const branchable = ["intent", "chat", "follow_up", "steer", "decision",
    "chat_reply", "authorization"].includes(entry.kind)
    && activeBrainRole === "operator";
  const branch = branchable
    ? `<button type="button" class="director-turn-branch"
         data-brain-branch-from="${attr(entry.id)}"
         data-brain-branch-summary="${attr(entry.summary || entry.text || "Earlier turn")}">Change approach from here</button>`
    : "";
  return `<article class="director-turn ${entry.role === "owner" ? "owner" : "agent"}"><strong>${speaker}</strong>
    <span>${esc(entry.summary || entry.text || "Update recorded")}</span>
    ${reason}${result}${facts.length ? `<span class="director-turn-facts">${facts.map(esc).join(" · ")}</span>` : ""}
    ${review}${branch}${branchDetails}${detail}</article>`;
}

function hasDistinctTurnAction(entry) {
  const action = String(entry.action_label || "").trim();
  const summary = String(entry.summary || entry.text || "");
  return Boolean(action) && !summary.toLocaleLowerCase().includes(action.toLocaleLowerCase());
}

function hasDistinctTurnState(entry) {
  const state = String(entry.state_label || "").trim();
  const summary = String(entry.summary || entry.text || "");
  return Boolean(state) && !summary.toLocaleLowerCase().includes(state.toLocaleLowerCase());
}

function renderBrainBranchOrigin() {
  const origin = $("brain-branch-origin");
  if (!origin) return;
  const active = $("brain-message-mode").value === "steer" && brainBranchOrigin;
  origin.classList.toggle("hidden", !active);
  $("brain-branch-origin-text").textContent = active ? brainBranchOrigin.summary : "";
}

$("brain-message-mode").addEventListener("change", () => {
  if ($("brain-message-mode").value !== "steer") brainBranchOrigin = null;
  renderBrainBranchOrigin();
});
$("brain-branch-origin-clear").addEventListener("click", () => {
  brainBranchOrigin = null;
  renderBrainBranchOrigin();
  $("brain-message").focus();
});
$("brain-message").addEventListener("input", (event) => {
  brainDrafts[activeBrainRole] = event.target.value;
  brainDraftVersions[activeBrainRole] += 1;
});

$("brain-compose").addEventListener("submit", async (event) => {
  event.preventDefault();
  const input = $("brain-message");
  const message = input.value.trim();
  const sentRole = activeBrainRole;
    const mode = window.BrainDashboardUI.messageMode(
      sentRole, message, $("brain-message-mode").value);
  const parentTurnId = sentRole === "operator" && mode === "steer"
    ? brainBranchOrigin?.id : null;
  const sentDraftVersion = brainDraftVersions[sentRole];
  if (!message) return;
  brainDrafts[sentRole] = message;
  setBrainReceipt(sentRole, "Sending…");
  try {
    const accepted = await api("/api/v1/brain/message", {
      method: "POST", body: JSON.stringify({
        message, mode, agent_role: sentRole,
        ...(parentTurnId ? { parent_turn_id: parentTurnId } : {}),
      })});
    const draftUnchanged =
      brainDraftVersions[sentRole] === sentDraftVersion;
    if (draftUnchanged) brainDrafts[sentRole] = "";
    if (sentRole === "assistant") {
      pendingAssistantTurnId = accepted.turn_id || null;
    }
    setBrainReceipt(sentRole, window.BrainDashboardUI.sendReceipt(
      sentRole, mode, operatorHasActiveBuild));
    if (activeBrainRole === sentRole && draftUnchanged) {
      input.value = "";
      $("brain-message-mode").value = sentRole === "operator"
        ? "follow_up" : "message";
      brainBranchOrigin = null;
      renderBrainBranchOrigin();
    }
    setTimeout(renderDirector, 750);
  } catch (error) {
    setBrainReceipt(sentRole, `Failed: ${error.message}`);
  }
});

document.querySelectorAll("[data-brain-role]").forEach((button) =>
  button.addEventListener("click", async () => {
    brainDrafts[activeBrainRole] = $("brain-message").value;
    activeBrainRole = button.dataset.brainRole;
    document.querySelectorAll("[data-brain-role]").forEach((candidate) =>
      candidate.setAttribute("aria-pressed",
        String(candidate.dataset.brainRole === activeBrainRole)));
    brainBranchOrigin = null;
    renderBrainBranchOrigin();
    $("brain-message").value = brainDrafts[activeBrainRole];
    $("brain-receipt").textContent = brainReceipts[activeBrainRole];
    await renderDirector();
  }));

const brainGoalDialog = $("brain-goal-dialog");
function openBrainGoal() {
  $("brain-goal-status").textContent = "";
  $("brain-goal-text").value = $("brain-goal-open").dataset.goal || "";
  brainGoalDialog.showModal();
  $("brain-goal-text").focus();
}
function closeBrainGoal() { brainGoalDialog.close(); }
$("brain-goal-open").addEventListener("click", openBrainGoal);
$("brain-goal-close").addEventListener("click", closeBrainGoal);
$("brain-goal-cancel").addEventListener("click", closeBrainGoal);
$("brain-goal-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("brain-goal-save");
  const status = $("brain-goal-status");
  const goal = $("brain-goal-text").value.trim();
  if (!goal) return;
  setBusy(button, true, "Saving…");
  status.textContent = "";
  try {
    const accepted = await api("/api/v1/brain/message", {
      method: "POST", body: JSON.stringify({
        message: `/goal ${goal}`, agent_role: "operator" })});
    closeBrainGoal();
    setBrainReceipt("operator", accepted.delegation_decision_id
      ? "Standing goal saved. Answer its Delegate card once under Needs you and the Brain stops asking per action."
      : "Standing goal saved.");
    await renderDirector();
  } catch (error) {
    status.textContent = `Goal not changed: ${error.message}`;
  } finally {
    setBusy(button, false);
  }
});

async function loadGitHubRepositories() {
  const receipt = $("repo-link-receipt");
  receipt.textContent = "Loading repositories…";
  try {
    const rows = await api("/api/v1/repos/github");
    $("github-repo").innerHTML = rows.map((row) =>
      `<option value="${esc(row.slug)}">${esc(row.slug)}${row.private ? " · private" : ""}</option>`
    ).join("") || '<option value="">No repositories found</option>';
    receipt.textContent = `${rows.length} repositories available.`;
  } catch (error) {
    receipt.textContent = `GitHub unavailable: ${error.message}`;
  }
}

$("github-refresh").addEventListener("click", loadGitHubRepositories);
$("repo-linker").addEventListener("toggle", () => {
  if ($("repo-linker").open && !$("github-repo").value) loadGitHubRepositories();
});
$("github-link").addEventListener("click", async () => {
  const slug = $("github-repo").value;
  if (!slug) return;
  const receipt = $("repo-link-receipt");
  receipt.textContent = `Linking ${slug}…`;
  try {
    let job = await api("/api/v1/repos/link", {
      method: "POST", body: JSON.stringify({ slug })});
    while (["queued", "cloning"].includes(job.status)) {
      await new Promise((resolve) => setTimeout(resolve, 600));
      job = await api(`/api/v1/repo-jobs/${encodeURIComponent(job.id)}`);
    }
    if (job.status !== "linked") {
      throw new Error(`${job.error?.code || "repository.link_failed"}: ${
        job.error?.detail || ""}`);
    }
    receipt.textContent = `Linked ${slug} at ${job.repository.root}.`;
    await loadRepos();
  } catch (error) {
    receipt.textContent = `Link failed: ${error.message}`;
  }
});

/* repo picker: the graph knows every repository ever used — offer them,
   newest first, and prefill the latest so the common case is zero typing */
async function loadRepos() {
  try {
    const repos = await api("/api/v1/repos");
    $("repo-list").innerHTML = repos.map((r) =>
      `<option value="${esc(r.root)}">${esc(r.slug || r.root)}</option>`).join("");
    for (const id of ["idea-repo", "backlog-repo"]) {
      const input = $(id);
      if (input && !input.value && repos.length) input.value = repos[0].root;
    }
  } catch {}
}

async function loadRoles() {
  try {
    const roles = await api("/api/v1/roles");
    executionRoles = roles.filter((role) => role.phase === "execution");
    $("idea-role").innerHTML = roleOptions();
  } catch {}
}

async function loadEngineMix() {
  try { engineMixOptions = await api("/api/v1/engine-mix"); } catch {}
  fillMixer();
}

/* deep links (#decision-<id> / #mission-<id>): push notifications land on
   the exact card, not the home screen. The hash is consumed after use so
   the 4s refresh never re-triggers the jump. */
async function followHash() {
  // Legacy literal retained for contract probes: #(decision|mission)-
  const match = location.hash.match(/^#(decision|mission|node)-([0-9A-Za-z]+)$/);
  if (!match) return;
  history.replaceState(null, "", location.pathname + location.search);
  setView("work");
  if (match[1] === "mission") { await selectMission(match[2]); return; }
  if (match[1] === "node") {
    setView("graph");
    if (typeof focusGraphOn === "function") focusGraphOn(match[2]);
    return;
  }
  // On the phone the card lives on the Missions tab: switch before scrolling.
  if (MOBILE.matches && compactView !== "missions") setCommandView("missions");
  const card = document.querySelector(`[data-decision-id="${match[2]}"]`);
  if (card) {
    card.scrollIntoView({ block: "center" });
    card.classList.add("deeplinked"); setTimeout(() => card.classList.remove("deeplinked"), 4000);
  }
}
window.addEventListener("hashchange", followHash);
window.addEventListener("online", checkDecisionsConnection);
window.addEventListener("offline", () => noteDecisionsRead(null, true));
setInterval(checkDecisionsConnection, 5000);

placePanels();
loadRepos();
loadEngineMix().then(renderBacklog);
loadRoles().then(renderBacklog);
refresh().then(followHash);
