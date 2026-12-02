import {
  listVisualVersions,
  markVisualVersionKnownGood,
  restoreVisualVersion,
  WorkAPIError,
} from "./work-api.js";

const FIXTURE_QUERY = "visual-history";
const escapeHTML = (value) => String(value ?? "")
  .replaceAll("&", "&amp;").replaceAll("<", "&lt;")
  .replaceAll(">", "&gt;").replaceAll('"', "&quot;")
  .replaceAll("'", "&#039;");

function svgPreview(title, accent, variant = 0) {
  const cards = variant % 2
    ? `<rect x="42" y="92" width="180" height="168" rx="14" fill="#fff"/><rect x="238" y="92" width="180" height="168" rx="14" fill="#fff"/><rect x="434" y="92" width="180" height="168" rx="14" fill="#fff"/>`
    : `<rect x="42" y="92" width="365" height="168" rx="14" fill="#fff"/><rect x="423" y="92" width="191" height="168" rx="14" fill="#fff"/>`;
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="656" height="328" viewBox="0 0 656 328"><rect width="656" height="328" rx="20" fill="#edf0f4"/><rect x="20" y="20" width="616" height="288" rx="16" fill="#f8f7f4"/><circle cx="48" cy="49" r="7" fill="${accent}"/><rect x="66" y="42" width="154" height="14" rx="7" fill="#24252a"/><rect x="42" y="68" width="230" height="8" rx="4" fill="#a6a9b2"/>${cards}<rect x="58" y="112" width="126" height="10" rx="5" fill="${accent}" opacity=".85"/><rect x="58" y="136" width="128" height="8" rx="4" fill="#c5c8cf"/><rect x="58" y="154" width="92" height="8" rx="4" fill="#d8dae0"/><rect x="58" y="224" width="116" height="20" rx="10" fill="${accent}" opacity=".16"/><text x="328" y="292" text-anchor="middle" font-family="system-ui" font-size="12" fill="#696c73">${escapeHTML(title)}</text></svg>`;
  return `data:image/svg+xml;charset=utf-8,${encodeURIComponent(svg)}`;
}

function fixturePage(work) {
  const rows = [
    ["fixture-v11", "First complete flow", "intermediate", "#7b6fc1", 1, "associated"],
    ["fixture-v12", "Mobile review passed", "known_good", "#3a2d7c", 0, "exact"],
    ["fixture-v13", "Navigation experiment", "intermediate", "#c77b4b", 1, "possible"],
    ["fixture-v14", "Responsive cleanup", "restored", "#5d7196", 0, "associated"],
    ["fixture-v15", "Current direction", "current", "#9a5368", 1, "exact"],
  ].map(([id, title, status, accent, variant, basis], index) => ({
    id,
    digest: `sha256:fixture-${index + 11}`,
    number: index + 11,
    label: `Version ${index + 11}`,
    status,
    is_current: status === "current",
    is_known_good: status === "known_good",
    was_restored: status === "restored",
    title,
    summary: index === 1
      ? "Saved after the first complete mobile and keyboard review."
      : "A recorded visual direction with source and lineage evidence.",
    created_at: `2026-07-31T14:${10 + index}:00Z`,
    preview: {
      digest: `sha256:fixture-${index + 11}`,
      mime_type: "image/svg+xml",
      bytes: 1,
      url: svgPreview(`Version ${index + 11}`, accent, variant),
    },
    source: {
      repository_root: work.repositoryRoot,
      commit: `${String(index + 1).repeat(40)}`,
      paths: ["agentos/web/work.js", "agentos/web/work.css"],
    },
    view: { route: "/work", viewport: { width: 1440, height: 900 }, zoom: 1, pan: { x: 0, y: 0 } },
    runtime: { replay_commands: [["python3", "-m", "agentos", "serve"]], verification_commands: [["python3", "tools/test_gate.py"]] },
    replay: index === 2
      ? { key: "visual_reference", rank: 1, label: "Visual reference", reason: "The visual survives, but this fixture demonstrates a missing exact source link." }
      : { key: "runtime_replayable", rank: 3, label: "Runtime-replayable", reason: "Recorded source and runtime commands can relaunch this view." },
    attribution: {
      basis,
      summary: {
        exact: "Exact prompt, run, review, and source identities link this change.",
        associated: "Recorded timing and lineage associate these causes with the change.",
        possible: "These are possible causes; the exact link was not recorded.",
      }[basis],
      steps: [
        { kind: "request", label: "Owner direction", detail: "Keep the interface calm, visual, and reversible.", source_refs: [] },
        { kind: "execution", label: "Codex change", detail: "Adjusted the responsive Canvas composition.", source_refs: [] },
        { kind: "review", label: "Independent review", detail: "Checked keyboard, compact, and wide layouts.", source_refs: [] },
      ],
    },
    restore: status === "restored" ? { build_id: "build-fixture-restored" } : null,
    actions: { compare: true, mark_known_good: status !== "known_good", restore: index !== 2, why: true },
  }));
  return {
    contract_version: 1,
    mode: "fixture",
    fixture_notice: "Prototype data — actions stay in this browser and create no Build.",
    work: { id: work.id, title: work.title, repository: { root: work.repositoryRoot } },
    versions: rows,
    selected_version_id: "fixture-v12",
    known_good_version_id: "fixture-v12",
    pagination: { limit: 200, returned: rows.length, total: rows.length, has_more: false },
  };
}

function timeLabel(value) {
  const date = new Date(value);
  if (Number.isNaN(date.valueOf())) return "Recorded";
  return new Intl.DateTimeFormat(undefined, {
    month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
  }).format(date);
}

function statusLabel(version) {
  if (version.is_current) return "Current";
  if (version.is_known_good) return "Known Good";
  if (version.was_restored) return "Restored";
  return "Saved";
}

function previewMarkup(version, className = "") {
  const url = version?.preview?.url;
  if (!url) {
    return `<div class="vh-preview-missing ${className}" role="img" aria-label="Preview unavailable"><span>Preview unavailable</span><small>Source and lineage may still survive.</small></div>`;
  }
  return `<img class="vh-preview ${className}" src="${escapeHTML(url)}" alt="${escapeHTML(version.label)} visual preview">`;
}

function versionCard(version, selected) {
  const replayRank = Math.max(1, Math.min(4, version.replay?.rank || 1));
  return `<li><button type="button" class="vh-version-card" data-vh-version="${escapeHTML(version.id)}" aria-pressed="${selected}" aria-label="${escapeHTML(version.label)}, ${escapeHTML(statusLabel(version))}">
    ${previewMarkup(version)}
    <span class="vh-card-copy"><span><strong>${escapeHTML(version.label)}</strong><small>${escapeHTML(timeLabel(version.created_at))}</small></span><span class="vh-status vh-status-${escapeHTML(version.status)}">${escapeHTML(statusLabel(version))}</span></span>
    <span class="vh-strength">${escapeHTML(version.replay?.label || "Visual reference")} · ${replayRank} of 4</span>
  </button></li>`;
}

function detailMarkup(version, mode) {
  if (!version) return "";
  const action = version.actions || {};
  return `<div class="vh-selected-visual">${previewMarkup(version, "vh-preview-large")}</div>
    <aside class="vh-inspector" aria-labelledby="vh-inspector-title">
      <p class="eyebrow">${escapeHTML(version.label)} · ${escapeHTML(statusLabel(version))}</p>
      <h3 id="vh-inspector-title">${escapeHTML(version.title || version.label)}</h3>
      <p>${escapeHTML(version.summary || "This visual state has no summary.")}</p>
      <div class="vh-replay"><span>${escapeHTML(version.replay?.label || "Visual reference")}</span><small>${escapeHTML(version.replay?.reason || "")}</small></div>
      <dl class="vh-capture-facts"><div><dt>Route</dt><dd>${escapeHTML(version.view?.route || "Unrecorded")}</dd></div><div><dt>Viewport</dt><dd>${escapeHTML(version.view?.viewport ? `${version.view.viewport.width} × ${version.view.viewport.height}` : "Unrecorded")}</dd></div></dl>
      <div class="vh-actions">
        <button type="button" class="primary" data-vh-action="compare" ${action.compare ? "" : "disabled"}>Compare with current</button>
        <button type="button" class="secondary" data-vh-action="restore" ${action.restore ? "" : "disabled"}>Restore</button>
        <button type="button" class="text-action" data-vh-action="why">Why did this change?</button>
        ${version.is_known_good ? `<span class="vh-known-good-label">Known Good</span>` : `<button type="button" class="text-action" data-vh-action="known-good">Mark as Known Good</button>`}
      </div>
      ${!action.restore ? `<p class="vh-degraded" role="note">Restore is unavailable because exact source paths were not captured. The visual evidence remains.</p>` : ""}
    </aside>`;
}

function compareMarkup(selected, current, mode) {
  const chosen = selected || current;
  const opacity = mode.overlayOpacity;
  return `<section class="vh-focus-view" aria-labelledby="vh-compare-title">
    <header class="vh-focus-header"><button type="button" class="text-action" data-vh-action="back">Back to visual history</button><div><p class="eyebrow">Exact operands</p><h3 id="vh-compare-title">Compare Versions</h3></div></header>
    <div class="vh-identity"><span>${escapeHTML(chosen?.label || "Saved version")} ${chosen?.is_known_good ? "· Known Good" : ""}</span><span>${escapeHTML(current?.label || "Current")} · Current</span><small>Route, viewport, zoom, and selected versions stay pinned.</small></div>
    <div class="vh-mode-control" role="group" aria-label="Comparison mode">${["split", "overlay", "difference"].map((key) => `<button type="button" data-vh-compare-mode="${key}" aria-pressed="${mode.compareMode === key}">${key[0].toUpperCase()}${key.slice(1)}</button>`).join("")}</div>
    <div class="vh-compare-stage vh-compare-${escapeHTML(mode.compareMode)}">
      <figure><figcaption>${escapeHTML(chosen?.label || "Saved")}</figcaption>${previewMarkup(chosen, "vh-compare-image vh-before")}</figure>
      <figure><figcaption>${escapeHTML(current?.label || "Current")}</figcaption>${previewMarkup(current, "vh-compare-image vh-after")}</figure>
    </div>
    ${mode.compareMode === "overlay" ? `<label class="vh-opacity">Current opacity <input type="range" min="0" max="100" value="${opacity}" data-vh-opacity><output>${opacity}%</output></label>` : ""}
    <footer class="vh-focus-actions"><button type="button" class="secondary" data-vh-action="why">Why did this change?</button><button type="button" class="primary" data-vh-action="restore" ${chosen?.actions?.restore ? "" : "disabled"}>Restore this version</button></footer>
  </section>`;
}

function blameMarkup(version) {
  const attribution = version?.attribution || {};
  const steps = attribution.steps || [];
  const basis = attribution.basis || "unknown";
  return `<section class="vh-focus-view" aria-labelledby="vh-blame-title">
    <header class="vh-focus-header"><button type="button" class="text-action" data-vh-action="back">Back to visual history</button><div><p class="eyebrow">Agent Blame · ${escapeHTML(basis)}</p><h3 id="vh-blame-title">Why did this change?</h3></div></header>
    <div class="vh-blame-layout"><div class="vh-blame-visual">${previewMarkup(version, "vh-preview-large")}</div><aside class="vh-blame-inspector"><div class="vh-attribution"><strong>${escapeHTML(basis === "exact" ? "Exact attribution" : basis === "associated" ? "Associated evidence" : basis === "possible" ? "Possible causes" : "Attribution unknown")}</strong><p>${escapeHTML(attribution.summary || "No reliable causal link was captured.")}</p></div>
      <ol class="vh-causal-list">${steps.length ? steps.map((step) => `<li><span aria-hidden="true"></span><div><small>${escapeHTML(step.kind)}</small><strong>${escapeHTML(step.label)}</strong><p>${escapeHTML(step.detail)}</p></div></li>`).join("") : `<li class="vh-causal-empty">No causal steps survive. Agent OS will not invent them.</li>`}</ol>
      <button type="button" class="primary" data-vh-action="compare">Compare before and after</button>
    </aside></div>
  </section>`;
}

function outcomeMarkup(result, fixture) {
  const build = result?.build || {};
  return `<section class="vh-restore-result" role="status"><div><p class="eyebrow">${fixture ? "Prototype complete" : "New Build created"}</p><h3>${escapeHTML(fixture ? "Restore flow completed in prototype mode" : build.title || "Restore Build is ready")}</h3><p>${escapeHTML(fixture ? "No source, graph record, or Build changed. Switch off prototype data to use the live append-only contract." : result.next_action || "Review the exact restore specification before it runs.")}</p>${fixture ? "" : `<button type="button" class="primary" data-vh-open-build="${escapeHTML(build.id || build.build_id || "")}">Open restored Build</button>`}</div></section>`;
}

function restoreDialog(version, fixture) {
  return `<dialog class="vh-restore-dialog" data-vh-dialog aria-labelledby="vh-restore-title"><form method="dialog"><button class="dialog-close" value="cancel">Close</button><p class="eyebrow">Restore consequence</p><h3 id="vh-restore-title">Restore ${escapeHTML(version.label)} as a new Build?</h3><p>Your current Version and later history stay available. Agent OS creates a new Build from the exact recorded source state; nothing is reset or deleted.</p><dl><div><dt>Source</dt><dd>${escapeHTML(version.source?.commit ? version.source.commit.slice(0, 12) : "Unavailable")}</dd></div><div><dt>Paths</dt><dd>${escapeHTML((version.source?.paths || []).join(", ") || "Unrecorded")}</dd></div><div><dt>Next</dt><dd>${fixture ? "Prototype result only" : "Review the digest-bound Build spec"}</dd></div></dl><div class="dialog-actions"><button class="secondary" value="cancel">Keep current</button><button type="button" class="primary" data-vh-confirm-restore>Restore as new Build</button></div><p class="vh-dialog-status" data-vh-dialog-status role="status"></p></form></dialog>`;
}

export function visualHistoryMarkup() {
  return `<section class="visual-history" aria-labelledby="visual-history-title"><header class="vh-section-header"><div><p class="eyebrow">Visual Time Machine</p><h2 id="visual-history-title">Visual history</h2><p>Recognize a good version, understand why it changed, and recover without losing later work.</p></div><span class="vh-data-mode" data-vh-mode>Loading history…</span></header><div id="visual-history-content" aria-live="polite"><div class="vh-loading" role="status">Loading visual history…</div></div></section>`;
}

export async function bindVisualHistory({
  root, work, csrf, announce = () => {}, openBuild = () => {},
} = {}) {
  const content = root?.querySelector("#visual-history-content");
  const modeLabel = root?.querySelector("[data-vh-mode]");
  if (!content || !modeLabel) return;
  const fixture = new URLSearchParams(location.search).get(FIXTURE_QUERY) === "fixture";
  const state = {
    page: null,
    selectedId: null,
    view: "history",
    compareMode: "split",
    overlayOpacity: 50,
    restoreResult: null,
    restoreTokens: new Map(),
    busy: false,
    focusSelector: null,
  };

  const selected = () => state.page?.versions.find((row) => row.id === state.selectedId)
    || state.page?.versions.at(-1) || null;
  const current = () => [...(state.page?.versions || [])].reverse()
    .find((row) => row.is_current) || state.page?.versions.at(-1) || null;

  function render() {
    const versions = state.page?.versions || [];
    modeLabel.textContent = fixture ? "Prototype data" : "Live history";
    modeLabel.classList.toggle("is-fixture", fixture);
    if (!versions.length) {
      content.innerHTML = `<div class="vh-empty"><h3>No visual Versions yet</h3><p>When an agent records a view with source identity, it will appear here. Agent OS will not fabricate history from chat logs.</p></div>`;
      return;
    }
    let focus;
    if (state.restoreResult) focus = outcomeMarkup(state.restoreResult, fixture);
    else if (state.view === "compare") focus = compareMarkup(selected(), current(), state);
    else if (state.view === "blame") focus = blameMarkup(selected());
    else focus = `<div class="vh-detail">${detailMarkup(selected(), fixture)}</div>`;
    content.innerHTML = `${fixture ? `<p class="vh-fixture-notice" role="note">${escapeHTML(state.page.fixture_notice)}</p>` : ""}${focus}<div class="vh-timeline"><div class="vh-timeline-line" aria-hidden="true"></div><ul aria-label="Saved visual Versions">${versions.map((version) => versionCard(version, version.id === state.selectedId)).join("")}</ul></div>`;
    bindEvents();
    if (state.focusSelector) {
      content.querySelector(state.focusSelector)?.focus({ preventScroll: true });
      state.focusSelector = null;
    }
  }

  function showRestore() {
    const version = selected();
    if (!version?.actions?.restore) return;
    root.querySelector("[data-vh-dialog]")?.remove();
    root.insertAdjacentHTML("beforeend", restoreDialog(version, fixture));
    const dialog = root.querySelector("[data-vh-dialog]");
    dialog.addEventListener("close", () => dialog.remove(), { once: true });
    dialog.querySelector("[data-vh-confirm-restore]").addEventListener("click", async (event) => {
      if (state.busy) return;
      state.busy = true;
      event.currentTarget.disabled = true;
      const status = dialog.querySelector("[data-vh-dialog-status]");
      status.textContent = fixture ? "Completing prototype flow…" : "Creating a digest-bound Build…";
      try {
        if (fixture) {
          await new Promise((resolve) => window.setTimeout(resolve, 180));
          state.restoreResult = {
            status: "prototype_complete",
            build: { id: "fixture-restored-build", title: "Restore Version 12" },
          };
        } else {
          let token = state.restoreTokens.get(version.id);
          if (!token) {
            token = `visual-restore-${version.id}-${globalThis.crypto?.randomUUID?.() || Date.now()}`;
            state.restoreTokens.set(version.id, token);
          }
          state.restoreResult = await restoreVisualVersion(
            work.id, version.id, token, csrf,
          );
          state.restoreTokens.delete(version.id);
        }
        dialog.close();
        state.view = "history";
        state.focusSelector = "[data-vh-open-build], .vh-restore-result";
        render();
        announce(fixture
          ? "Prototype restore completed. No Build was created."
          : "A new restore Build was created and is waiting for review.");
      } catch (error) {
        event.currentTarget.disabled = false;
        const code = error instanceof WorkAPIError ? error.payload?.error : "";
        status.textContent = code === "visual_history.source_unavailable"
          ? "The exact source commit is unavailable on this host. The visual evidence is still safe."
          : code === "visual_history.not_code_restorable"
            ? "This Version is visual evidence only and cannot be restored as code."
            : "The restore Build could not be created. No history was changed.";
      } finally {
        state.busy = false;
      }
    });
    dialog.showModal();
  }

  async function setKnownGood() {
    const version = selected();
    if (!version || state.busy) return;
    state.busy = true;
    try {
      if (fixture) {
        state.page.versions.forEach((row) => { row.is_known_good = row.id === version.id; });
        state.page.known_good_version_id = version.id;
      } else {
        state.page = await markVisualVersionKnownGood(work.id, version.id, csrf);
      }
      state.selectedId = version.id;
      state.focusSelector = `[data-vh-version="${CSS.escape(version.id)}"]`;
      render();
      announce(`${version.label} is now Known Good.`);
    } catch {
      announce("Known Good could not be changed. No history was modified.");
    } finally {
      state.busy = false;
    }
  }

  function bindEvents() {
    content.querySelectorAll("[data-vh-version]").forEach((button) => {
      button.addEventListener("click", () => {
        state.selectedId = button.dataset.vhVersion;
        state.view = "history";
        state.restoreResult = null;
        state.focusSelector = `[data-vh-version="${CSS.escape(state.selectedId)}"]`;
        render();
      });
    });
    content.querySelectorAll("[data-vh-action]").forEach((button) => {
      button.addEventListener("click", () => {
        const action = button.dataset.vhAction;
        if (action === "compare") state.view = "compare";
        else if (action === "why") state.view = "blame";
        else if (action === "back") state.view = "history";
        else if (action === "restore") return showRestore();
        else if (action === "known-good") return setKnownGood();
        state.restoreResult = null;
        state.focusSelector = action === "back"
          ? `[data-vh-version="${CSS.escape(state.selectedId)}"]`
          : "[data-vh-action=back]";
        render();
      });
    });
    content.querySelectorAll("[data-vh-compare-mode]").forEach((button) => {
      button.addEventListener("click", () => {
        state.compareMode = button.dataset.vhCompareMode;
        state.focusSelector = `[data-vh-compare-mode="${state.compareMode}"]`;
        render();
      });
    });
    content.querySelector("[data-vh-opacity]")?.addEventListener("input", (event) => {
      state.overlayOpacity = Number(event.currentTarget.value);
      content.style.setProperty("--vh-overlay-opacity", `${state.overlayOpacity / 100}`);
      event.currentTarget.nextElementSibling.textContent = `${state.overlayOpacity}%`;
    });
    content.querySelector("[data-vh-open-build]")?.addEventListener("click", (event) => {
      const raw = event.currentTarget.dataset.vhOpenBuild || "";
      openBuild(raw.startsWith("build-") ? raw.slice(6) : raw);
    });
  }

  try {
    state.page = fixture
      ? fixturePage(work)
      : await listVisualVersions(work.id);
    state.selectedId = state.page.selected_version_id
      || state.page.versions.at(-1)?.id || null;
    render();
  } catch {
    modeLabel.textContent = "History unavailable";
    content.innerHTML = `<div class="vh-error" role="alert"><h3>Visual history could not be loaded</h3><p>The Canvas is still usable. Reload to try this evidence view again.</p></div>`;
  }
}
