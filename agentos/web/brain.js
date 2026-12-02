"use strict";

window.BrainDashboardUI = (() => {
  function actionMarkup(action, esc, attr) {
    if (!action?.kind) return "";
    const label = esc(action.label || "Continue");
    if (action.kind === "review_decision") {
      return `<a class="brain-primary-action" href="#decision-${attr(action.target_id || "")}">${label}</a>`;
    }
    if (action.kind === "open_settings") {
      return `<a class="brain-primary-action" href="/settings">${label}</a>`;
    }
    if (action.kind === "set_goal") {
      return `<button class="brain-primary-action" type="button" data-brain-open-goal>${label}</button>`;
    }
    if (action.kind === "resume_goal") {
      return `<button class="brain-primary-action" type="button" data-brain-goal-action="resume">${label}</button>`;
    }
    return "";
  }

  function updatedLabel(value) {
    if (!value) return "";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "";
    return `Updated ${date.toLocaleTimeString([], {
      hour: "numeric", minute: "2-digit",
    })}`;
  }

  function quotaLine(quota) {
    if (!quota || !quota.transport) return "";
    const when = quota.reset_at
      ? ` · resets ${new Date(Number(quota.reset_at) * 1000).toLocaleString([], {
          month: "short", day: "numeric", hour: "numeric", minute: "2-digit",
        })}`
      : " · no reset time given";
    return `${quota.transport} is out of quota${when}`;
  }

  function nextItemMarkup(item, goalStatus, esc) {
    const goalActions = item.kind === "goal" && goalStatus !== "completed"
      ? `<span class="director-goal-actions">
           <button type="button" data-brain-goal-action="${goalStatus === "active" ? "pause" : "resume"}">${goalStatus === "active" ? "Pause" : "Resume"}</button>
           <button type="button" class="destructive" data-brain-goal-action="complete">Complete</button>
         </span>` : "";
    return `<div class="brain-next-row">
      <button type="button" class="brain-next-main" ${item.kind === "goal" ? "data-brain-open-goal" : "disabled"}>
        <span><strong>${esc(item.title || "Next")}</strong>
        ${item.detail ? `<small>${esc(item.detail)}</small>` : ""}</span>
        ${item.trailing ? `<span class="brain-next-trailing">${esc(item.trailing)}</span>` : ""}
      </button>
      ${goalActions}
    </div>`;
  }

  function repositoryMarkup(autopilot, esc) {
    if (!autopilot || !autopilot.repo_root) return "";
    const label = esc(autopilot.repository || autopilot.repo_root);
    return `<p class="director-meta brain-repository"><span class="badge">Repository</span> ${label} · to move the Brain, send <code>/repo &lt;name&gt;</code> as an Operator message.</p>`;
  }

  function autopilotMarkup(autopilot, esc) {
    if (!autopilot || !autopilot.repo_root) return "";
    const repo = esc(autopilot.repository || String(autopilot.repo_root).split("/").filter(Boolean).pop() || autopilot.repo_root);
    if (autopilot.grant === "authorized") {
      return `<p class="director-meta brain-autopilot"><span class="badge">Autopilot on · ${repo}</span> Every idea you add to ${repo} is planned, built, reviewed, and merged without another press.</p>`;
    }
    if (autopilot.grant === "awaiting_human") {
      return `<p class="director-meta brain-autopilot">Autopilot for ${repo} is waiting for your answer under <strong>Needs you</strong>.</p>`;
    }
    if (autopilot.grant === "paused") {
      return `<p class="director-meta brain-autopilot">Autopilot for ${repo} is paused. Press Resume to continue.</p>`;
    }
    if (autopilot.grant === "unavailable") {
      return `<p class="director-meta brain-autopilot">Autopilot state could not be read. Refresh to try again.</p>`;
    }
    const declined = autopilot.grant === "rejected" ? `You declined Autopilot for ${repo}. ` : "";
    return `<p class="director-meta brain-autopilot"><button type="button" data-brain-goal-action="autopilot">Autopilot</button> ${declined}Let the Operator plan, build, review, and merge every idea you add to ${repo}.</p>`;
  }

  function previousMarkup(previous, esc) {
    const entries = (previous?.entries || []).filter(
      (entry) => entry.summary || entry.text).slice(-20);
    if (!previous?.count) return "";
    return `<details class="brain-previous"><summary>Previous Brain history · ${esc(previous.count)}</summary>
      <p class="muted">Read-only history from before Assistant and Operator were separated.</p>
      ${entries.length ? `<div class="brain-previous-list">${entries.map((entry) =>
        `<div><strong>${entry.role === "owner" ? "You" : "Previous Brain"}</strong><span>${esc(entry.summary || entry.text)}</span></div>`
      ).join("")}</div>` : ""}
    </details>`;
  }

  function renderAssistant({ status, thread, esc, renderTurn }) {
    const assistant = status.roles?.assistant || {};
    const entries = (thread.roles?.assistant?.entries || []).filter(
      (entry) => entry.summary || entry.text);
    const model = [assistant.transport, assistant.model].filter(Boolean).join(" · ");
    const pending = Number(assistant.pending_turn_count || 0);
    return `<div class="brain-assistant">
      <div class="brain-agent-heading">
        <span><strong>Assistant</strong><small>Questions and explanations</small></span>
        <span class="brain-agent-state">${assistant.enabled ? "Ready" : "Off"}${model ? ` · ${esc(model)}` : ""}</span>
      </div>
      <div class="director-thread brain-assistant-thread" role="log" aria-label="Assistant conversation">
        ${entries.length ? entries.map(renderTurn).join("")
          : '<p class="brain-empty">Ask what Agent OS is doing, why it made a choice, or what needs your attention.</p>'}
        ${pending ? `<article class="director-turn brain-thinking"><strong>Assistant</strong><span>Thinking…</span></article>` : ""}
      </div>
      ${previousMarkup(thread.previous, esc)}
    </div>`;
  }

  function monitorRowMarkup(row, esc, attr) {
    const flags = row.flags || {};
    const flagLabels = [
      flags.proxy_only ? "proxy" : "",
      flags.no_run_proof ? "no run proof" : "",
      flags.missing_invisible ? "missing invisible" : "",
      flags.unbounded_authority ? "unbounded authority" : "",
    ].filter(Boolean);
    const ran = row.applies === false ? "n/a" : `ran ${row.age_label || "never"}`;
    return `<div class="brain-monitor-row brain-tone-${attr(row.tone || "danger")}">
      <span class="brain-monitor-head">
        <span class="brain-now-status">${esc(row.title || row.id)}</span>
        <span class="brain-monitor-ran">${esc(ran)}${row.stale ? " · stale" : ""}</span>
      </span>
      <small>Observes: ${esc(row.observes || "")}${flags.proxy_only ? " (proxy)" : ""}</small>
      <small>Run proof: ${esc(row.run_proof || "")}</small>
      <small>Missing reads as: ${esc(row.missing_reads_as || "")} · Authority: ${esc(row.authority || "")}, ${esc(row.authority_bound || "")}</small>
      <small>Latest: ${esc(row.result || "no result")}</small>
      ${flagLabels.length ? `<span class="brain-monitor-flags">${flagLabels.map((label) => `<span class="badge">${esc(label)}</span>`).join(" ")}</span>` : ""}
    </div>`;
  }

  function monitorsMarkup(monitors, esc, attr) {
    // Every registered monitor is always listed; a missing audit is red.
    if (!monitors || monitors.error || !Array.isArray(monitors.monitors)) {
      return `<section class="brain-dashboard-section">
        <p class="brain-section-label">Monitors</p>
        <article class="brain-now brain-tone-danger">
          <span class="brain-now-status">Audit unavailable</span>
          <p>${esc(monitors?.error || "The monitor audit did not load. Nothing here is known to be running.")}</p>
        </article>
      </section>`;
    }
    const summary = monitors.summary || {};
    const counts = `${summary.red || 0} red of ${summary.count || monitors.monitors.length}`
      + ` · ${summary.proxy_only || 0} proxy · ${summary.no_run_proof || 0} without run proof`
      + ` · ${summary.missing_invisible || 0} missing-invisible · ${summary.unbounded_authority || 0} unbounded`;
    return `<section class="brain-dashboard-section">
      <p class="brain-section-label">Monitors</p>
      <p class="director-meta brain-monitor-summary">${esc(counts)}</p>
      <div class="brain-monitor-list">${monitors.monitors.map((row) => monitorRowMarkup(row, esc, attr)).join("")}</div>
    </section>`;
  }

  function renderOperator({ status, thread, monitors, esc, attr, renderTurn }) {
    const operator = status.roles?.operator || {};
    const operatorThread = thread.roles?.operator || {};
    const dashboard = operator.dashboard || {};
    const now = dashboard.now || {};
    const goal = operator.goal || operator.standing_intent || operatorThread.goal;
    const goalStatus = goal?.status || "active";
    const next = dashboard.next || [];
    const recent = dashboard.recent || [];
    const target = now.target?.kind === "build" && now.target.id
      ? `<button type="button" class="brain-target" data-director-mission="${attr(now.target.id)}">${esc(now.target.label || "Current Build")} · ${esc(now.target.state || "Open")}</button>`
      : now.target?.label
        ? `<span class="brain-target">${esc(now.target.label)}</span>` : "";
    const shown = (operatorThread.entries || []).filter((entry) => entry.summary || entry.text);
    // The newest 12 by default; everything once the owner loaded older pages.
    const activity = operatorThread.older_loaded ? shown : shown.slice(-12);
    const updated = updatedLabel(now.updated_at);
    return `<div class="brain-dashboard brain-operator">
      <div class="brain-agent-heading">
        <span><strong>Operator</strong><small>Runs one assignment through Agent OS</small></span>
        <span class="brain-agent-state">${esc(now.label || (operator.enabled ? "Ready" : "Off"))}</span>
      </div>
      <section class="brain-dashboard-section">
        <p class="brain-section-label">Now</p>
        <article class="brain-now brain-tone-${attr(now.tone || "neutral")}">
          <span class="brain-now-status">${esc(now.label || "Unavailable")}</span>
          <h3>${esc(now.headline || "Brain status unavailable")}</h3>
          <p>${esc(now.summary || "Refresh to try again.")}</p>
          ${now.quota ? `<small class="brain-quota">${esc(quotaLine(now.quota))}</small>` : ""}
          ${target}
          ${now.detail ? `<details><summary>Technical detail</summary><p>${esc(now.detail)}</p></details>` : ""}
          ${actionMarkup(now.primary_action, esc, attr)}
          ${updated ? `<small>${esc(updated)}</small>` : ""}
        </article>
        ${repositoryMarkup(operator.autopilot, esc)}
        ${autopilotMarkup(operator.autopilot, esc)}
      </section>
      ${next.length ? `<section class="brain-dashboard-section">
        <p class="brain-section-label">Next</p>
        <div class="brain-next-list">${next.map(
          (item) => nextItemMarkup(item, goalStatus, esc)).join("")}</div>
      </section>` : ""}
      ${recent.length ? `<section class="brain-dashboard-section">
        <p class="brain-section-label">Recent</p>
        <div class="brain-recent-list">${recent.map((item) => `<div class="brain-recent-row">
          <span><strong>${esc(item.title || "Brain update")}</strong>
          ${item.detail ? `<small>${esc(item.detail)}</small>` : ""}</span>
          ${item.status ? `<span>${esc(item.status)}</span>` : ""}
        </div>`).join("")}</div>
      </section>` : ""}
      ${operatorThread.active_branch
        ? '<p class="director-meta"><span class="badge">Branched approach</span> Brain is using an append-only approach branch.</p>'
        : ""}
      ${monitorsMarkup(monitors, esc, attr)}
      <section class="brain-dashboard-section">
        <p class="brain-section-label">Activity</p>
        <div class="director-thread brain-operator-thread">${activity.length
          ? activity.map(renderTurn).join("")
          : '<p class="brain-empty">No activity for the current assignment.</p>'}</div>
      </section>
      ${previousMarkup(thread.previous, esc)}
    </div>`;
  }

  function renderRole(options) {
    return options.role === "operator"
      ? renderOperator(options) : renderAssistant(options);
  }

  function messageMode(role, message, selectedMode) {
    if (role === "assistant") return "message";
    // Explicit owner commands must reach the server's command parser.
    if (/^\s*\/(repo(?:sitory)?|autopilot|delegate-approvals|delegate-maintenance|revoke-maintenance|goal|intent|pause|resume|complete|supersede|follow-?up|steer)(?:\s|$)/i.test(message)) return "message";
    return selectedMode;
  }

  function sendReceipt(role, mode, hasActiveBuild) {
    if (role === "assistant") return "Assistant is thinking…";
    if (mode === "follow_up") return hasActiveBuild
      ? "Follow-up queued until the current Build finishes."
      : "Follow-up sent to Operator.";
    if (mode === "steer") return hasActiveBuild
      ? "Approach change queued until the current Build finishes."
      : "Approach change sent to Operator.";
    return "Operator received your message.";
  }

  return { renderRole, messageMode, sendReceipt };
})();
