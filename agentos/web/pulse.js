"use strict";

const $ = (id) => document.getElementById(id);
const state = { report: null, builds: null, refreshing: false };

function escapeHTML(value) {
  const element = document.createElement("span");
  element.textContent = value == null ? "" : String(value);
  return element.innerHTML;
}

function number(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function compact(value) {
  const n = number(value);
  return n == null ? "—" : new Intl.NumberFormat("en-US", { maximumFractionDigits: 1 }).format(n);
}

function percent(value) {
  const n = number(value);
  return n == null ? "Not enough evidence" : `${(n * 100).toFixed(1)}%`;
}

function duration(value) {
  const seconds = number(value);
  if (seconds == null) return "Not enough evidence";
  if (seconds < 60) return `${Math.round(seconds)}s`;
  if (seconds < 3600) return `${(seconds / 60).toFixed(seconds < 600 ? 1 : 0)}m`;
  if (seconds < 86400) return `${(seconds / 3600).toFixed(seconds < 36000 ? 1 : 0)}h`;
  return `${(seconds / 86400).toFixed(1)}d`;
}

function age(value) {
  const seconds = number(value);
  if (seconds == null) return "unknown age";
  if (seconds < 90) return "just now";
  if (seconds < 5400) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 172800) return `${(seconds / 3600).toFixed(1)} h ago`;
  return `${(seconds / 86400).toFixed(1)} d ago`;
}

function humanKind(value) {
  return String(value || "unknown").replaceAll("_", " ").replaceAll(".", " · ");
}

async function request(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" }, cache: "no-store" });
  if (!response.ok) throw new Error(`${path} returned ${response.status}`);
  return response.json();
}

function banner(kind, text, retry = false) {
  const target = $("state-banner");
  target.className = `state-banner ${kind}`;
  target.innerHTML = `<span>${escapeHTML(text)}</span>${retry ? '<button class="retry-button" type="button">Try again</button>' : ""}`;
  target.querySelector("button")?.addEventListener("click", refresh);
}

function unavailableHero() {
  $("pulse-title").textContent = "Factory evidence is unavailable.";
  $("hero-value").textContent = "—";
  $("hero-window").textContent = "in the reporting window";
}

function renderLiveBuilds(payload, error) {
  const items = Array.isArray(payload?.builds) ? payload.builds : [];
  const live = items.filter((item) => item.state === "Building" || item.state === "Needs you");
  const needsYou = live.filter((item) => item.state === "Needs you").length;
  $("live-count").textContent = error ? "—" : String(live.length);
  $("live-count").style.background = needsYou > 0 ? "var(--amber)" : "var(--indigo)";
  const target = $("live-builds");
  if (error) {
    target.innerHTML = `<p class="quiet-state">Current Build state is unavailable. Historical measures remain visible.</p>`;
    return;
  }
  if (!live.length) {
    target.innerHTML = '<p class="quiet-state">No Builds are active and nothing needs your attention.</p>';
    return;
  }
  target.innerHTML = live.slice(0, 5).map((item) => {
    const attention = item.state === "Needs you";
    const stateClass = attention ? "needs-you" : "building";
    const repository = item.repository?.slug || "Agent OS";
    return `<article class="live-build ${stateClass}">
      <span class="live-build-dot" aria-hidden="true"></span>
      <div><strong>${escapeHTML(item.title || "Build")}</strong><small>${escapeHTML(repository)}</small></div>
      <span class="build-state">${escapeHTML(item.activity_label || item.state)}</span>
    </article>`;
  }).join("") + (live.length > 5 ? `<p class="quiet-state">${live.length - 5} more active Builds</p>` : "");
}

function renderFlow(rows) {
  const entries = Object.entries(rows || {}).filter(([, row]) => number(row?.p90_seconds) != null);
  const maximum = Math.max(1, ...entries.map(([, row]) => row.p90_seconds));
  $("flow-chart").innerHTML = entries.length ? entries.map(([name, row]) => {
    const median = number(row.median_seconds) || 0;
    const p90 = number(row.p90_seconds) || 0;
    return `<div class="flow-row">
      <span class="flow-label">${escapeHTML(humanKind(name))}</span>
      <div class="flow-track" role="img" aria-label="${escapeHTML(humanKind(name))}: median ${escapeHTML(duration(median))}, p90 ${escapeHTML(duration(p90))}">
        <span class="flow-p90" style="width:${Math.max(1.5, p90 / maximum * 100)}%"></span>
        <span class="flow-median" style="width:${Math.max(1.5, median / maximum * 100)}%"></span>
      </div>
      <span class="flow-value"><strong>${escapeHTML(duration(median))}</strong> · ${escapeHTML(duration(p90))}</span>
    </div>`;
  }).join("") : '<p class="quiet-state">No stage-duration evidence falls in this window.</p>';
}

function renderStages(rows) {
  const stages = Array.isArray(rows) ? rows.filter((row) => number(row?.missions) != null) : [];
  const maximum = Math.max(1, ...stages.map((row) => row.missions));
  $("stage-chart").innerHTML = stages.length ? stages.map((row) => `<div class="stage-row">
    <span class="stage-label">${escapeHTML(row.stage)}</span>
    <div class="stage-track" role="img" aria-label="${escapeHTML(row.stage)}: ${row.missions} missions"><div class="stage-fill" style="width:${Math.max(1.5, row.missions / maximum * 100)}%"></div></div>
    <span class="stage-value">${row.missions}</span>
  </div>`).join("") : '<p class="quiet-state">No mission-stage evidence falls in this window.</p>';
}

function renderAttention(attention, autonomy) {
  $("autonomy").innerHTML = `<strong>${escapeHTML(percent(autonomy?.index))}</strong><span>Post-approval autonomy</span>`;
  const summary = [
    ["Decisions raised", compact(attention?.decisions_raised)],
    ["Open in report", compact(attention?.decisions_open)],
    ["Median answer", duration(attention?.median_answer_seconds)],
    ["P90 answer", duration(attention?.p90_answer_seconds)],
  ];
  $("attention-summary").innerHTML = summary.map(([label, value]) => `<div><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd></div>`).join("");
  const kinds = Object.entries(attention?.by_kind || {}).sort((a, b) => (b[1]?.raised || 0) - (a[1]?.raised || 0)).slice(0, 5);
  $("attention-kinds").innerHTML = kinds.length ? `<h3>Most common decision kinds</h3>${kinds.map(([kind, row]) => `<div class="attention-kind"><span>${escapeHTML(humanKind(kind))}</span><span>${compact(row.raised)} raised · ${duration(row.median_answer_seconds)} median</span></div>`).join("")}` : "";
}

function renderEngines(rows) {
  const engines = Array.isArray(rows) ? rows.slice().sort((a, b) => (b.missions || 0) - (a.missions || 0)) : [];
  $("engine-rows").innerHTML = engines.length ? engines.map((row) => {
    const bounds = Array.isArray(row.merge_rate_wilson_95) ? row.merge_rate_wilson_95 : [];
    const interval = bounds.length === 2 ? `${percent(bounds[0])}–${percent(bounds[1])}` : "interval unavailable";
    const basis = humanKind(row.cost_basis || "unknown basis");
    const price = number(row.cost_per_merged_usd) == null
      ? `<span class="unknown">Not priced · ${escapeHTML(basis)}</span>`
      : `$${row.cost_per_merged_usd.toFixed(2)} · ${escapeHTML(basis)}`;
    return `<tr><td data-label="Engine">${escapeHTML(row.engine)}</td><td data-label="Missions">${compact(row.missions)}</td><td data-label="Merged">${compact(row.merged_missions)}</td><td data-label="Merge rate · 95% interval"><span class="metric-stack">${escapeHTML(percent(row.merge_rate))}<span class="interval">${escapeHTML(interval)}</span></span></td><td data-label="Cost per merge">${price}</td></tr>`;
  }).join("") : '<tr><td colspan="5" class="unknown">No engine evidence falls in this window.</td></tr>';
}

function renderEvidenceList(targetId, rows) {
  const target = $(targetId);
  const values = Array.isArray(rows) ? rows : [];
  target.innerHTML = values.length
    ? values.map(([label, value, note]) => `<div><dt>${escapeHTML(label)}</dt><dd>${escapeHTML(value)}</dd>${note ? `<small>${escapeHTML(note)}</small>` : ""}</div>`).join("")
    : '<div><dt>Evidence</dt><dd>Not enough evidence</dd></div>';
}

function renderNewInsights(report) {
  const operations = report.operations || {};
  const concurrency = operations.concurrency || {};
  const reasoning = report.reasoning_efficiency?.coverage || {};
  renderEvidenceList("throughput-summary", [
    ["Finished", compact(operations.merge_count), "Distinct merge receipts in this window"],
    ["Observed active peak", compact(concurrency.observed_peak), "Historical capacity was not recorded"],
    ["Diff-line coverage", `${compact(reasoning.final_diff_line_record_count)}/${compact(reasoning.usage_record_count)}`, "Older runs remain unattributed"],
  ]);

  const efficacy = report.knowledge?.selection_efficacy || {};
  const memory = efficacy.memory || {};
  renderEvidenceList("memory-summary", [
    ["Instrumented plans", `${compact(efficacy.coverage?.instrumented)}/${compact(efficacy.coverage?.eligible)}`, "Exact selected Memory IDs"],
    ["Selected-Memory success", percent(memory.selected_any?.successful_rate), `${compact(memory.selected_any?.sample_n)} settled Builds`],
    ["No-Memory success", percent(memory.selected_none?.successful_rate), `${compact(memory.selected_none?.sample_n)} settled Builds`],
  ]);

  const lifecycle = report.notifications?.lifecycle || {};
  renderEvidenceList("notification-summary", [
    ["Scheduled", compact(lifecycle.scheduled?.decision_count), "Decision-linked"],
    ["Delivery confirmed", compact(lifecycle.delivery_confirmed?.decision_count), "Provider-confirmed"],
    ["Ambiguous", compact(lifecycle.ambiguous?.decision_count), "No delivery claim inferred"],
    ["Failed", compact(lifecycle.failed?.decision_count), "Observed provider outcome"],
  ]);

  const gates = report.gate_interventions?.categories || {};
  renderEvidenceList("gate-summary", [
    ["Preflight findings", compact(gates.approval_preflight?.blocking_finding_count), "Observed on approval answers"],
    ["Review blocks", compact(gates.independent_review?.blocked_review_count), `${compact(gates.independent_review?.observed_review_count)} reviews observed`],
    ["Checkpoint blocks", compact(gates.checkpoint_review?.blocked_review_count), `${compact(gates.checkpoint_review?.observed_review_count)} checkpoints observed`],
    ["Non-green merge gates", compact(gates.prospective_merge_gate?.non_green_receipt_count), "Interventions, not adjudicated defects"],
  ]);

  const shipped = Array.isArray(report.ship_log?.rows) ? report.ship_log.rows.slice(0, 8) : [];
  $("ship-log").innerHTML = shipped.length ? shipped.map((row) => `<article class="ship-row">
    <div><strong>${escapeHTML(row.statement || "Shipped change")}</strong><p>${escapeHTML(row.mission_goal || "Build source unavailable")}</p></div>
    <div class="ship-meta"><span>${escapeHTML(row.created_at || "Unknown time")}</span><code>${escapeHTML(row.sha || "Commit unavailable")}</code></div>
  </article>`).join("") : '<p class="quiet-state">No merge Memories fall in the available history.</p>';

  const cohorts = Array.isArray(report.approval_risk?.cohorts)
    ? report.approval_risk.cohorts.filter((row) => row.estimate_available).slice(0, 6) : [];
  $("risk-cohorts").innerHTML = cohorts.length ? cohorts.map((row) => `<div><span>${escapeHTML(humanKind(row.feature))} · ${escapeHTML(humanKind(row.value))}</span><strong>${escapeHTML(percent(row.success_rate))}</strong><small>${compact(row.known_terminal_count)} known outcomes</small></div>`).join("") : '<p class="quiet-state">No cohort has five known outcomes yet.</p>';

  const estimates = Array.isArray(report.stage_eta?.estimates)
    ? report.stage_eta.estimates.filter((row) => row.estimate_available).slice(0, 6) : [];
  $("stage-eta").innerHTML = estimates.length ? estimates.map((row) => `<div><span>${escapeHTML(humanKind(row.mission_class))} · ${escapeHTML(humanKind(row.stage))}</span><strong>${escapeHTML(duration(row.p50_seconds))} usual</strong><small>${escapeHTML(duration(row.p90_seconds))} long tail · ${compact(row.sample_count)} samples</small></div>`).join("") : '<p class="quiet-state">No class-and-stage cohort has five samples yet.</p>';
}

function renderReport(snapshot) {
  const report = snapshot?.report;
  if (!report) {
    unavailableHero();
    $("observed").textContent = "No report available";
    $("hero-context").textContent = "Run the graph-mart refresh to create the first private factory report.";
    banner("error", snapshot?.reason === "report_invalid" ? "The newest factory report is malformed. No older report was substituted." : "No factory report exists yet.", true);
    return;
  }
  const dora = report.dora || {};
  const days = number(report.window?.days);
  const merged = number(dora.merged_missions);
  $("pulse-title").textContent = merged == null
    ? "Factory evidence is incomplete."
    : merged === 0 ? "No finished work in this window." : "The work is moving.";
  $("observed").textContent = `Snapshot ${age(snapshot.age_seconds)}`;
  $("hero-value").textContent = compact(dora.merged_missions);
  $("hero-window").textContent = days == null ? "in the reporting window" : `in the last ${days} days`;
  const autonomy = report.autonomy || {};
  $("hero-context").textContent = number(autonomy.index) == null
    ? "Post-approval autonomy has no complete cohort in this window."
    : `${percent(autonomy.index)} moved from approval to merge with no further owner action (${compact(autonomy.untouched_after_approval)} of ${compact(autonomy.merged_missions)}).`;
  $("deployments").textContent = compact(dora.deployments);
  $("deployment-window").textContent = days == null ? "Reporting window" : `Last ${days} days`;
  $("lead-time").textContent = duration(dora.median_idea_to_merge_seconds);
  $("recovery-time").textContent = duration(dora.median_time_to_recovery_seconds);
  $("failure-rate").textContent = percent(dora.observed_change_failure_rate);
  $("failure-note").textContent = dora.change_failure_rate_status === "provisional_until_cohort_is_30_days_old" ? "Provisional · cohort still maturing" : "30-day observation";
  renderFlow(report.time?.stage_durations);
  renderStages(report.funnel?.stages);
  renderAttention(report.attention, autonomy);
  renderEngines(report.engines);
  renderNewInsights(report);
  if (snapshot.status === "stale") {
    banner("stale", `Factory report is ${age(snapshot.age_seconds)}. Historical values may miss recent work.`);
  } else {
    banner("ready", `Factory report is current · ${compact(dora.merged_missions)} finished, ${compact(dora.deployments)} deployed in this window.`);
  }
}

async function refresh() {
  if (state.refreshing) return;
  state.refreshing = true;
  const [reportResult, buildsResult] = await Promise.allSettled([
    request("/api/v1/pulse"), request("/api/v1/builds?limit=100"),
  ]);
  if (reportResult.status === "fulfilled") {
    state.report = reportResult.value;
    renderReport(state.report);
  } else if (!state.report) {
    unavailableHero();
    banner("error", "The factory report endpoint is unreachable. No historical values are being shown.", true);
  } else {
    banner("stale", "The latest refresh failed. The previous factory snapshot remains visible.", true);
  }
  if (buildsResult.status === "fulfilled") state.builds = buildsResult.value;
  renderLiveBuilds(state.builds, buildsResult.status === "rejected" && !state.builds);
  state.refreshing = false;
}

refresh();
setInterval(refresh, 60000);
