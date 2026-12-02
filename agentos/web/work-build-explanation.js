// "What happened": the server's read-only account of one Build.
// The client only formats recorded values; it never derives Build state.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const NOT_RECORDED = "not recorded";
const ENUMS = new Set(["outcome", "verdict", "disposition", "phase", "abandoned"]);
const FIELDS = [
  ["engine", "Engine"], ["model", "Model"], ["host", "Host"], ["duration_seconds", "Duration"],
  ["tokens", "Tokens"], ["cost_usd", "Cost"], ["outcome", "Outcome"], ["passed", "Checks"],
  ["verdict", "Verdict"], ["reviewer", "Reviewer"], ["disposition", "Result"], ["phase", "Phase"],
  ["abandoned", "Stopped because"], ["reason", "Reason"], ["commit", "Commit"], ["url", "Pull request"],
];

function shown(key, fact) {
  if (!fact || fact.status !== "recorded") return NOT_RECORDED;
  const value = fact.value;
  if (key === "cost_usd") return `$${Number(value).toFixed(2)}`;
  if (key === "duration_seconds") return `${Math.floor(value / 60)}m ${value % 60}s`;
  if (key === "tokens") return Number(value).toLocaleString("en-US");
  if (key === "passed") return value ? "passed" : "failed";
  return ENUMS.has(key) ? String(value).replaceAll("_", " ") : String(value);
}

function when(at) {
  if (!at) return NOT_RECORDED;
  const date = new Date(at);
  return Number.isNaN(date.getTime()) ? NOT_RECORDED : date.toISOString().slice(0, 16).replace("T", " ") + " UTC";
}

function nextAction(action, labels) {
  if (action?.kind === "decision") return `Answer the open decision: ${action.label || "Review decision"}.`;
  if (action?.kind === "recovery_action") {
    const step = labels[action.action]?.label || action.action;
    return `${step} (Recovery: ${step}, below).${action.detail ? ` ${action.detail}` : ""}`;
  }
  if (action?.kind === "owner_step" || action?.kind === "none") return action.detail;
  return "Not recorded. Agent OS has recorded no next action.";
}

function failureMarkup(failure) {
  const exit = failure.timed_out ? "timed out" : `exit ${failure.exit_code ?? NOT_RECORDED}`;
  const output = failure.output.length
    ? failure.output.map((item) => `<p class="quiet-copy">Last lines of ${esc(item.stream)}</p><pre class="failure-tail" tabindex="0">${esc(item.tail)}</pre>`).join("")
    : `<p class="quiet-copy">No output recorded.</p>`;
  return `<li data-category="${esc(failure.category)}"><p><strong>${esc(failure.category)}</strong>: ${esc(failure.reason)} · ${esc(exit)}</p><code class="failure-argv">${esc(failure.argv.join(" ") || NOT_RECORDED)}</code>${output}</li>`;
}

function stepMarkup(step) {
  const facts = FIELDS.filter(([key]) => key in step)
    .map(([key, label]) => `<div><dt>${label}</dt><dd>${esc(shown(key, step[key]))}</dd></div>`);
  if (step.failed_modules?.length) facts.push(`<div><dt>Failed modules</dt><dd>${step.failed_modules.map(esc).join(", ")}</dd></div>`);
  const failures = step.diagnosis?.failures?.length ? `<ol class="verification-failures" aria-label="Failed checks">${step.diagnosis.failures.map(failureMarkup).join("")}</ol>` : "";
  return `<li data-step="${esc(step.kind)}"><p><time>${esc(when(step.at))}</time> <strong>${esc(step.label)}</strong></p>${facts.length ? `<dl class="build-facts">${facts.join("")}</dl>` : ""}${failures}</li>`;
}

function costRow(name, bucket) {
  const known = bucket.records - bucket.unknown_cost_records;
  return `<tr><th scope="row">${esc(name)}</th><td>${esc(shown("tokens", bucket.tokens))}</td><td>${esc(shown("cost_usd", bucket.cost_usd))}</td><td>${known} of ${bucket.records}</td></tr>`;
}

// Plan versus result: the server's reconciliation, formatted without inference.
const text = (v) => (Array.isArray(v) ? (v.length ? v.map(text).join(", ") : "none")
  : v == null || v === "" || v === "not_recorded" ? NOT_RECORDED : String(v));
const prLink = (url) => (/^https?:\/\//i.test(url || "") ? `<a href="${esc(url)}" rel="noopener noreferrer">${esc(url)}</a>` : esc(text(url)));
const source = (row) => ` <span class="quiet-copy">(${esc(text(row.source_node_id ?? row.source?.attempt_id))})</span>`;
const facts = (rows) => `<dl class="build-facts reconciliation-facts">${rows.map(([label, value]) => `<div><dt>${label}</dt><dd>${value}</dd></div>`).join("")}</dl>`;
const listOf = (label, rows, empty) => (rows.length
  ? `<ul class="reconciliation-list" aria-label="${label}">${rows.map((row) => `<li>${row}</li>`).join("")}</ul>`
  : `<p class="quiet-copy">${empty}</p>`);
const items = (v) => (Array.isArray(v) ? v : []);

const DEVIATIONS = {
  outside_writable_paths: (row) => `Changed outside the writable paths: <code>${esc(text(row.path))}</code>`,
  limit_overage: (row) => `Exceeded ${esc(text(row.limit).replaceAll("_", " "))}: approved ${esc(text(row.approved))}, observed ${esc(text(row.observed))}`,
  criterion_not_supported: (row) => `Criterion not supported: ${esc(text(row.criterion))} (${esc(text(row.classification))}). ${esc(text(row.message))}`,
  review_blocker: (row) => `Binding review blocked: ${esc(text(row.blockers))}`,
};
const EFFECTS = {
  open_pull_request: (row, prs) => `Pull request open (state ${esc(text(row.state))}): ${prLink(prs[row.source_node_id])}. ${esc(text(row.message))}`,
  merge_attempt_not_merged: (row) => `Merge attempt ${esc(text(row.source?.attempt_id))} not merged (phase ${esc(text(row.phase))})`,
  deployment_evidence_not_recorded: () => "Deployment evidence: not recorded",
  open_decision: (row) => `Open decision: ${esc(text(row.question))} (${esc(text(row.title))})`,
};

function evidenceRow(link, prs) {
  if (link.kind === "delivery_attempt") return `Delivery attempt <code>${esc(text(link.attempt_id))}</code> · recorded ${esc(text(link.recorded_at))}`;
  const url = prs[link.node_id];
  return `${esc(text(link.node_type))} <code>${esc(text(link.node_id))}</code>${url ? ` · ${prLink(url)}` : ""}`;
}

function reconciliationMarkup(record) {
  const ret = record.return_to_work || {};
  const approved = record.approved || {};
  const prs = Object.fromEntries(items(record.observed?.pull_requests).map((pr) => [pr.source_node_id, pr.url]));
  const kindRow = (table) => (row) => `${table[row.kind] ? table[row.kind](row, prs) : esc(text(row.kind))}${source(row)}`;
  return `<h3>Return to work</h3>${facts([["What changed", esc(text(ret.changed))], ["What was verified", esc(text(ret.verified))],
      ["Why work stopped", esc(text(ret.stopped))], ["Next decision", esc(text(ret.next_decision))]])}
    <h3>Approved work</h3>${facts([["Goal", esc(text(approved.goal))], ["Base commit", `<code>${esc(text(approved.base_commit))}</code>`],
      ["Writable paths", esc(text(approved.writable_paths))],
      ["Success criteria", Array.isArray(approved.success_criteria) ? listOf("Success criteria", approved.success_criteria.map((c) => esc(text(c))), "none") : NOT_RECORDED]])}
    <h3>Criteria</h3>${listOf("Criteria", items(record.criteria).map((row) => `${esc(text(row.criterion))}: <strong>${esc(text(row.classification))}</strong>${source(row)}`), "No criteria recorded.")}
    <h3>Deviations</h3>${listOf("Deviations", items(record.deviations).map(kindRow(DEVIATIONS)), "No deviations recorded.")}
    <h3>Unresolved effects</h3>${listOf("Unresolved effects", items(record.unresolved_effects).map(kindRow(EFFECTS)), "No unresolved effects recorded.")}
    <h3>Evidence</h3>${listOf("Evidence", items(record.links).map((link) => evidenceRow(link, prs)), "No evidence linked.")}
    <p class="quiet-copy reconciliation-version">Record version <code>${esc(text(record.version))}</code></p>`;
}

export function renderBuildExplanation(view, labels = {}) {
  const now = view.now || {};
  const cost = view.cost || { phases: [], engines: [], total: { records: 0, unknown_cost_records: 0 } };
  const modules = now.failed_modules?.length ? `<div><dt>Failed modules</dt><dd>${now.failed_modules.map(esc).join(", ")}</dd></div>` : "";
  const checks = now.verification ? `<div><dt>Why checks failed</dt><dd>${esc(now.verification.summary)}</dd></div><div><dt>What fits this failure</dt><dd>${esc(now.verification.next_step)}</dd></div>` : "";
  return `<h3>Now</h3><dl class="build-facts explanation-now">
      <div><dt>State</dt><dd>${esc(view.activity_label || view.state)}</dd></div>
      <div><dt>Last confirmed effect</dt><dd>${now.last_effect ? `${esc(now.last_effect.label)} · ${esc(when(now.last_effect.at))}` : NOT_RECORDED}</dd></div>
      <div><dt>Waiting on</dt><dd>${esc(now.waiting_on || "Nothing")}</dd></div>${modules}${checks}
      <div><dt>Next action</dt><dd>${esc(nextAction(now.next_action, labels))}</dd></div></dl>
    <h3>Timeline</h3><ol class="explanation-timeline">${(view.timeline || []).map(stepMarkup).join("")}</ol>
    <h3>Cost</h3><div class="explanation-cost"><table><thead><tr><th scope="col">Phase or engine</th><th scope="col">Tokens</th><th scope="col">Cost</th><th scope="col">Records with cost</th></tr></thead>
      <tbody>${cost.phases.map((row) => costRow(row.phase, row)).join("")}${cost.engines.map((row) => costRow(row.engine, row)).join("")}${costRow("Total", cost.total)}</tbody></table></div>
    <p class="quiet-copy">${cost.complete ? "Every usage record reports cost." : `${cost.total.unknown_cost_records} of ${cost.total.records} usage records do not report cost. Totals include reported values only.`}</p>${view.reconciliation ? reconciliationMarkup(view.reconciliation) : ""}`;
}

export const buildExplanationSection = () => `<section class="build-section build-explanation" aria-labelledby="explanation-title">
    <details id="build-explanation"><summary><h2 id="explanation-title">What happened</h2></summary><div id="build-explanation-body"></div></details></section>`;

export function mountBuildExplanation(root, load, labels) {
  const details = root.querySelector("#build-explanation");
  const body = root.querySelector("#build-explanation-body");
  if (!details || !body) return;
  let loaded = false;
  let pending = false;
  const fetchView = async () => {
    if (pending) return;
    pending = true;
    body.innerHTML = '<p role="status">Loading what happened…</p>';
    try {
      body.innerHTML = renderBuildExplanation(await load(), labels);
      loaded = true;
    } catch (_error) {
      body.innerHTML = '<p role="alert">The account of this Build could not be loaded. Nothing was changed.</p><button type="button" class="planning-action" id="retry-explanation">Try again</button>';
      body.querySelector("#retry-explanation").addEventListener("click", fetchView);
    } finally {
      pending = false;
    }
  };
  details.addEventListener("toggle", () => { if (details.open && !loaded) fetchView(); });
}
