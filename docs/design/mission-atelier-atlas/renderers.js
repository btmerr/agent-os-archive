// Agent OS UI Atlas specimen renderers. Data is static, but all copy is escaped.
(function () {
  "use strict";

  const escapeHTML = (value = "") => String(value)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#039;");

  const statusLabel = (state) => ({
    ready: "SPEC_READY",
    running: "RUNNING",
    recovery: "RECOVERY_REQUIRED",
    settled: "SETTLED",
  }[state] || String(state || "NEUTRAL").toUpperCase());

  function buttons(item) {
    const intent = item.preview?.intent || "approve";
    const label = intent === "retry" ? "Retry pipeline" : "Approve plan";
    return `<div class="sample-row">
      <span class="sample-button">${label}</span>
      <span class="sample-button secondary">Return</span>
      <span class="sample-button ${item.preview?.loading ? "loading" : "disabled"}">${item.preview?.loading ? "Working" : "Disabled"}</span>
    </div>`;
  }

  function iconButtons() {
    return `<div class="sample-row">
      <span class="sample-icon-button" aria-hidden="true">•••</span>
      <span class="sample-icon-button primary" aria-hidden="true">⌘</span>
      <span class="sample-icon-button focused" aria-hidden="true">↗</span>
    </div>`;
  }

  function statuses(item) {
    const single = item.preview?.state;
    if (single) return `<span class="sample-status ${escapeHTML(single)}">${escapeHTML(statusLabel(single))}</span>`;
    return `<div class="sample-row">
      <span class="sample-status">Ready</span>
      <span class="sample-status running">Running</span>
      <span class="sample-status recovery">Recovery</span>
      <span class="sample-status settled">Settled</span>
    </div>`;
  }

  function binding(item) {
    const state = item.preview?.state || "recovery";
    const labels = ["Base", "Plan", "Approval", "Run", "Review", "Delivery"];
    const activeAt = { ready: 2, running: 3, recovery: 3, settled: -1 }[state] ?? 3;
    const doneTo = { ready: 1, running: 2, recovery: 2, settled: -1 }[state] ?? 2;
    return `<div class="binding-sample">${labels.map((label, index) => {
      const cls = state === "settled" ? "" : index <= doneTo ? "done" : index === activeAt ? "active" : "";
      return `${index ? '<span class="binding-arrow">→</span>' : ""}<span class="binding-step ${cls}">${label}</span>`;
    }).join("")}</div>`;
  }

  function command() {
    return `<div class="command-sample"><span aria-hidden="true">⌕</span><span>Search missions or run a command</span><kbd>⌘ K</kbd></div>`;
  }

  function outline() {
    return `<div class="outline-sample">
      <div class="outline-row selected"><span>▤</span><strong>Activity</strong><span>5</span></div>
      <div class="outline-row"><span>◇</span><span>Proof</span><span>0</span></div>
      <div class="outline-row"><span>□</span><span>Delivery</span><span>—</span></div>
    </div>`;
  }

  function tabs() {
    return `<div class="tab-sample"><span>Overview</span><span class="active">Activity</span><span>Proof</span><span>Delivery</span><span>Trail</span></div>`;
  }

  function identity() {
    return `<div class="identity-sample"><span class="mini-brand"></span><div><strong>agent-os-v1</strong><small>main · UI Atlas</small></div></div>`;
  }

  function needsYou(item) {
    const empty = item.preview?.empty;
    return `<span class="needs-badge"><b>${empty ? "0" : "1"}</b> ${empty ? "Nothing needs you" : "Needs You"}</span>`;
  }

  function pathRow(item) {
    const compact = item.preview?.compact;
    return `<div class="sample-column">
      <div class="path-sample"><code>agentos/server.py</code>${compact ? "" : "<span>Phone data API paths</span>"}</div>
      <div class="path-sample"><code>apps/ios/AgentOS/Store/AppStore.swift</code>${compact ? "" : "<span>Mission transfer</span>"}</div>
    </div>`;
  }

  function banner(item) {
    const schema = item.preview?.schema;
    return `<div class="banner-sample"${schema ? ' style="border-color:var(--rule);background:var(--subtle);color:var(--secondary)"' : ""}>
      <span class="sample-symbol">${schema ? "i" : "!"}</span>
      <div><strong>${schema ? "No run receipt is available" : "Verification failed after repair 2 of 2"}</strong><p>${schema ? "This settled record is intentionally neutral until proof exists." : "The candidate was retained. Resume verification with retry_pipeline."}</p></div>
    </div>`;
  }

  function datum() {
    return `<div class="sample-column">
      <div class="datum-sample"><label>Base commit · locked</label><strong>bcb3b19315a</strong></div>
      <div class="datum-sample"><label>Plan digest · locked</label><strong>bbe36b51e081</strong></div>
    </div>`;
  }

  function event() {
    return `<div class="event-sample"><span class="event-dot">✓</span><div><strong>Repair run finished</strong><p>Verification failed. Candidate worktree retained for an operator retry.</p></div><time>17:07</time></div>`;
  }

  function shelf() {
    return `<div class="shelf-sample"><span aria-hidden="true">⌃</span><strong>Activity shelf</strong><span>Recovery required · candidate retained</span><i></i></div>`;
  }

  function push() {
    return `<div class="push-sample"><div class="push-top"><span class="mini-brand"></span><span>Agent OS</span><time>now</time></div><strong>Mission needs recovery</strong><p>Verification failed after repair 2 of 2. The candidate was retained.</p><div class="push-actions"><span>Retry pipeline</span><span>Open mission</span></div></div>`;
  }

  function decision(item) {
    const retry = item.preview?.intent !== "approve";
    return `<div class="decision-sample"><span>${retry ? "Candidate retained · retry resumes verification" : "Digest-bound approval · changes invalidate"}</span><span class="sample-button">${retry ? "Retry pipeline" : "Approve plan"}</span></div>`;
  }

  function header(item) {
    const state = item.preview?.state || "recovery";
    return `<div class="header-sample"><div class="header-line"><h3>Fix iOS phone data paths and graph renderer activation</h3><span class="sample-status ${escapeHTML(state)}">${escapeHTML(statusLabel(state))}</span></div><div class="header-meta"><span>01KY565JWN5K9PP0MYSQW1DE84</span><i></i><span>Codex</span><i></i><span>high effort</span></div></div>`;
  }

  function toolbar(item) {
    const mac = item.preview?.platform === "mac";
    return `<div class="toolbar-sample">${mac ? '<span class="traffic-lights"><i></i><i></i><i></i></span>' : ""}<strong>Mission Workbench</strong><span class="toolbar-spacer"></span><span class="sample-icon-button">⌕</span><span class="sample-icon-button">•••</span></div>`;
  }

  function sheet(item) {
    const approve = item.preview?.intent === "approve";
    return `<div class="sheet-sample"><div class="sheet-grabber"></div><strong>${approve ? "Approve this plan?" : "Retry verification?"}</strong><p>${approve ? "Approval binds the base and plan digest." : "The retained candidate resumes at verification."}</p><span class="sample-button">${approve ? "Approve plan" : "Retry pipeline"}</span></div>`;
  }

  function appleNav(item) {
    const large = item.preview?.mode === "large";
    return `<div class="apple-nav-sample"><span>‹ Missions</span><strong>${large ? "Mission Workbench" : "Activity"}</strong><span class="sample-icon-button">•••</span></div>`;
  }

  function schemaStatus() {
    return `<span class="sample-status settled">Status available · outcome not asserted</span>`;
  }

  function visualVersionCard() {
    return `<div class="vtm-version-sample">
      <div class="vtm-version-image"><img src="../visual-time-machine-agent-blame/figma-proof/desktop-visual-timeline.png" alt=""></div>
      <div class="vtm-version-meta"><strong>Version 12</strong><span>18m</span></div>
      <div class="vtm-version-state">Known Good</div>
      <p>Navigation still felt balanced</p>
    </div>`;
  }

  function visualTimelineMarker() {
    return `<div class="vtm-marker-sample">
      <span><i></i>Version 11</span>
      <span class="known"><i></i>Known Good</span>
      <span class="selected"><i></i>Current</span>
      <span class="restored"><i></i>Restored</span>
    </div>`;
  }

  function versionReplayStrength() {
    return `<div class="vtm-strength-sample">
      <span><strong>Visual reference</strong><small>Image survives</small></span>
      <span><strong>Code-restorable</strong><small>Exact source survives</small></span>
      <span class="reproduced"><strong>Visually reproduced</strong><small>Recorded states matched</small></span>
    </div>`;
  }

  function visualCompareMode() {
    return `<div class="vtm-compare-mode">
      <span class="active">Side by side</span><span>Overlay</span><span>Changes</span>
    </div>`;
  }

  function visualCompareIdentity() {
    return `<div class="vtm-compare-identity">
      <div><strong>Version 12 · Known Good</strong><code>mobile-home · 390 × 844</code><strong>Version 15 · Current</strong></div>
      <p>Exact Versions · matched capture context</p>
    </div>`;
  }

  function agentBlameAttribution() {
    return `<div class="vtm-attribution-sample">
      <small>WHY DID THIS CHANGE?</small>
      <strong>Mobile navigation</strong>
      <b>Exact</b>
      <p>Stable runtime and source identity link this component to Version 14.</p>
      <span>Compare before and after</span>
    </div>`;
  }

  function agentBlameCausalStep() {
    return `<div class="vtm-causal-sample">
      <div><i></i><span><strong>Intent</strong><small>Brian asked to simplify mobile navigation.</small></span></div>
      <div class="active"><i></i><span><strong>Build</strong><small>Claude produced the first responsive direction.</small></span></div>
      <div><i></i><span><strong>Correction</strong><small>Codex restored touch behavior.</small></span></div>
      <div class="complete"><i></i><span><strong>Review</strong><small>All four destinations verified.</small></span></div>
    </div>`;
  }

  function protectedQuality() {
    return `<div class="vtm-protection-sample">
      <div><strong>Screen</strong><b>Active</b></div>
      <p>Preserve the compact navigation structure on mobile.</p>
      <span>From Version 12 · Known Good</span>
    </div>`;
  }

  function visualRecoveryConsequence() {
    return `<div class="vtm-recovery-sample">
      <strong>Restore Version 12 as a new Build?</strong>
      <p>Your current Version and later history stay available.</p>
      <code>VERSION 12 · KNOWN GOOD</code>
      <div><span class="sample-button">Restore as new build</span><span class="sample-button secondary">Fork a direction</span></div>
    </div>`;
  }

  function foundation(item) {
    const colors = [
      ["Canvas", "#f3f4f6"], ["Ink", "#17181a"], ["Selection", "#2457e6"],
      ["Attention", "#fff3cd"], ["Proof", "#e7f7d2"], ["Recovery", "#ffe8ed"],
    ];
    return `<div class="sample-column">${colors.map(([name, color]) => `<div style="display:grid;grid-template-columns:20px 1fr auto;gap:8px;align-items:center;font-size:8px"><i style="width:20px;height:20px;border:1px solid var(--rule);border-radius:3px;background:${color}"></i><strong>${name}</strong><code style="color:var(--secondary);font-size:7px">${color}</code></div>`).join("")}</div>`;
  }

  function system(item) {
    const state = item.state?.[0] || item.preview?.state || "empty";
    const symbol = { loading: "↻", empty: "○", offline: "↯", "not-found": "?", permission: "⌁" }[state] || "○";
    return `<div class="system-sample" data-state="${escapeHTML(state)}"><span class="system-symbol">${symbol}</span><strong>${escapeHTML(item.name)}</strong><span>${escapeHTML(item.preview?.message || item.description)}</span></div>`;
  }

  function view(item) {
    if (item.preview?.type === "reference-image") {
      return `<figure class="reference-image-preview">
        <img src="${escapeHTML(item.preview.src)}" alt="${escapeHTML(item.preview.alt || item.name)}" loading="lazy">
      </figure>`;
    }
    if (item.preview?.type === "foreign-proof") {
      const proofState = item.mission?.state || item.preview?.state || "RUNNING";
      const delivered = proofState === "DRAFT_READY";
      return `<div class="foreign-proof-mini">
        <div class="foreign-proof-top">
          <span class="foreign-proof-mark">A</span>
          <strong>Agent OS</strong>
          <code>btmerr/agent-os</code>
          <span class="foreign-proof-state">${escapeHTML(proofState)}</span>
        </div>
        <div class="foreign-proof-body">
          <aside>
            <small>BRAIN · READ ONLY</small>
            <strong>System context</strong>
            <span>Repository writes stay in the guarded Agent API.</span>
            <i></i><i></i><i></i>
          </aside>
          <main>
            <small>WORK · CURRENT MISSION</small>
            <strong>Bounded foreign-repository console</strong>
            <div class="foreign-proof-flow">
              ${["Base", "Plan", "Approve", "Run", "Review", "Deliver"].map((label, index) => `<span class="${delivered || index < 3 ? "done" : index === 3 ? "active" : ""}">${label}</span>`).join("")}
            </div>
            <div class="foreign-proof-panel">
              <b>${delivered ? "Strict-reviewed draft ready." : "Real data. One legal next action."}</b>
              <span>${delivered ? "24 tests · 21 responsive checks · zero browser errors." : "Wide, compact, recovery, and fail-closed states."}</span>
            </div>
          </main>
        </div>
      </div>`;
    }
    if (item.preview?.type === "ios-authoritative-work") {
      return `<div class="ios-authoritative-mini">
        <div class="ios-device-status"><strong>9:41</strong><span>●⌁▰</span></div>
        <div class="ios-work-nav">
          <span class="ios-project">agent-os-v1⌄</span>
          <strong>Work</strong>
          <span class="ios-gear" aria-label="Settings">⚙</span>
        </div>
        <div class="ios-work-body">
          <section class="ios-brain-row">
            <div><span class="ios-state-dot"></span><small>BRAIN · CODEX · INTERACTIVE</small></div>
            <strong>Keep product delivery moving</strong>
            <span>Watch autonomous work and surface only decisions that need you.</span>
          </section>
          <section class="ios-attention-row">
            <header><strong>Needs You</strong><b>2</b></header>
            <div><span class="ios-state amber">DECISION</span><strong>Approve the recovery boundary</strong><small>ANOTHER-REPOSITORY · 4m</small></div>
            <div><span class="ios-state ink">DRAFT_READY</span><strong>Review the product change</strong><small>agent-os-v1 · 11m</small></div>
          </section>
          <section class="ios-mission-row">
            <header><strong>Missions</strong><small>3 active</small></header>
            <div><span class="ios-state green">RUNNING</span><strong>Improve research quality mode</strong></div>
          </section>
        </div>
        <div class="ios-native-tabs">
          <span class="active">▣<b>Work</b><i>2</i></span>
          <span>□<b>Backlog</b></span>
          <span>◷<b>History</b></span>
        </div>
      </div>`;
    }
    const platform = item.preview?.platform || "wide";
    const state = item.state?.[0] || "recovery";
    const compactClass = platform === "compact" ? "compact" : platform === "iphone" ? "compact iphone" : platform;
    return `<div class="view-mini ${escapeHTML(compactClass)}">
      <div class="vm-top"><span class="vm-logo"></span><span class="vm-title"></span><span class="vm-status" style="${state === "ready" ? "background:var(--attention)" : state === "running" ? "background:var(--proof)" : state === "settled" ? "background:var(--subtle)" : ""}"></span></div>
      <div class="vm-body"><div class="vm-left"><div class="vm-line strong"></div><div class="vm-line orange"></div><div class="vm-line short"></div><div class="vm-line"></div></div><div class="vm-main"><div class="vm-line strong"></div><div class="vm-line short"></div><div class="vm-panel" style="${state === "ready" ? "background:var(--attention);border-color:#dbb35b" : state === "running" ? "background:var(--proof);border-color:#80bbb2" : state === "settled" ? "background:var(--subtle);border-color:var(--rule)" : ""}"></div><div class="vm-line"></div><div class="vm-line"></div><div class="vm-line short"></div></div><div class="vm-right"><div class="vm-line strong"></div><div class="vm-line red"></div><div class="vm-line"></div><div class="vm-line short"></div></div></div>
      <div class="vm-binding"></div>
    </div>`;
  }

  function flow(item) {
    return `<div class="flow-preview">${(item.steps || []).map((step, index) => `<div class="flow-step ${escapeHTML(step.tone || "")}"><b>${String(index + 1).padStart(2, "0")}</b><strong>${escapeHTML(step.label)}</strong><span>${escapeHTML(step.note || "")}</span></div>`).join("")}</div>`;
  }

  const componentRenderers = {
    "action-button": buttons,
    "icon-button": iconButtons,
    "mission-status": statuses,
    "mission-binding": binding,
    "compact-mission-binding": binding,
    "pane-mission-binding": binding,
    "schema-binding-receipt": binding,
    "command-trigger": command,
    "mission-outline-row": outline,
    "compact-mission-tab": tabs,
    "project-identity": identity,
    "needs-you-badge": needsYou,
    "scoped-path-row": pathRow,
    "compact-scoped-path-row": pathRow,
    "mission-state-banner": banner,
    "compact-mission-state-banner": banner,
    "schema-state-banner": banner,
    "inspector-datum": datum,
    "activity-event": event,
    "activity-shelf": shelf,
    "push-decision-card": push,
    "sticky-decision-bar": decision,
    "mission-header": header,
    "workspace-toolbar": toolbar,
    "native-decision-sheet": sheet,
    "apple-navigation-bar": appleNav,
    "schema-status": schemaStatus,
    "visual-version-card": visualVersionCard,
    "visual-timeline-marker": visualTimelineMarker,
    "version-replay-strength": versionReplayStrength,
    "visual-compare-mode": visualCompareMode,
    "visual-compare-identity": visualCompareIdentity,
    "agent-blame-attribution": agentBlameAttribution,
    "agent-blame-causal-step": agentBlameCausalStep,
    "protected-quality": protectedQuality,
    "visual-recovery-consequence": visualRecoveryConsequence,
    "workbench-system-state": system,
    "foundation-tokens": foundation,
  };

  function preview(item) {
    if (item.kind === "view") return view(item);
    if (item.kind === "flow") return flow(item);
    if (item.kind === "system") return system(item);
    const renderer = componentRenderers[item.id] || (() => statuses(item));
    return renderer(item);
  }

  window.AtlasRenderers = { escapeHTML, preview, statusLabel };
})();
