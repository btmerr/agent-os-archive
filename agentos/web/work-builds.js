export function relativeBuildAge(value) {
  const time = Date.parse(value || "");
  if (!Number.isFinite(time)) return "";
  const minutes = Math.max(0, Math.round((Date.now() - time) / 60000));
  if (minutes < 60) return `${minutes}m`;
  if (minutes < 1440) return `${Math.round(minutes / 60)}h`;
  return `${Math.round(minutes / 1440)}d`;
}

export function repositoryLabel(repository) {
  if (repository?.slug) return String(repository.slug);
  const root = String(repository?.root || "");
  return root.replace(/\/+$/, "").split("/").pop() || "Repository";
}

export function buildId(record = {}) {
  const value = String(record.id || record.build_id || record.mission_id || "");
  return value.startsWith("build-") ? value.slice("build-".length) : value;
}

export function normalizeBuildSummary(record = {}) {
  return {
    ...record,
    id: buildId(record),
    title: String(record.title || record.goal || "Untitled Build"),
    repositoryLabel: repositoryLabel(record.repository),
    state: String(record.state || "Building"),
    activityLabel: String(record.activity_label || record.state || "Building"),
    needs_you: record.needs_you === true,
    age: relativeBuildAge(record.updated_at),
    lineage: normalizeBuildLineage(record.lineage),
  };
}

/** Earlier attempts folded under this Build by the server, or null. */
export function normalizeBuildLineage(lineage) {
  const builds = Array.isArray(lineage?.builds)
    ? lineage.builds.map((item) => normalizeBuildSummary({ ...item, lineage: null }))
      .filter((item) => item.id)
    : [];
  return builds.length ? { count: builds.length, builds } : null;
}

export function lineageBadgeCopy(lineage) {
  const count = lineage?.count || 0;
  if (!count) return "";
  return count === 1 ? "1 earlier attempt" : `${count} earlier attempts`;
}

/**
 * Collapsed disclosure listing the folded attempts. Rendered next to the
 * successor's row button, never inside it; each attempt row carries
 * data-build-id so the Builds list binds it to Build detail navigation.
 */
export function buildLineageMarkup(build, stateClass) {
  const lineage = build?.lineage;
  if (!lineage?.count) return "";
  const rows = lineage.builds.map((attempt) => `<li><button class="work-row build-row build-lineage-row" type="button" data-build-id="${escapeBuildHTML(attempt.id)}">
      <span class="build-state-dot state-${escapeBuildHTML(stateClass(attempt.activityLabel))}" aria-hidden="true"></span>
      <span><strong>${escapeBuildHTML(attempt.title)}</strong><small>${escapeBuildHTML(attempt.state_detail || attempt.repositoryLabel)}</small></span>
      <span class="build-row-meta"><span class="build-state state-text-${escapeBuildHTML(stateClass(attempt.activityLabel))}">${escapeBuildHTML(attempt.activityLabel)}</span><span class="work-age">${escapeBuildHTML(attempt.age)}</span></span>
    </button></li>`).join("");
  return `<details class="build-lineage" data-lineage-for="${escapeBuildHTML(build.id)}">
      <summary>Show ${escapeBuildHTML(lineageBadgeCopy(lineage))}</summary>
      <ul class="build-lineage-list">${rows}</ul>
    </details>`;
}

/** needs_you builds only, oldest first (by updated_at). */
export function rankBlockerBuilds(items = []) {
  return items
    .filter((item) => item.needs_you === true)
    .slice()
    .sort((a, b) => {
      const aTime = Date.parse(a.updated_at || "");
      const bTime = Date.parse(b.updated_at || "");
      const aRank = Number.isFinite(aTime) ? aTime : Number.POSITIVE_INFINITY;
      const bRank = Number.isFinite(bTime) ? bTime : Number.POSITIVE_INFINITY;
      return aRank - bRank;
    });
}

export function normalizeBuildDetail(record = {}) {
  return {
    ...normalizeBuildSummary(record),
    goal: String(record.goal || record.title || ""),
    source_work: record.source_work || null,
    delivery_action: record.delivery_action || null,
    current_action: record.current_action || null,
    chronology: Array.isArray(record.chronology) ? record.chronology : [],
    stage_progress: record.stage_progress || null,
    proof: record.proof || {},
    recovery: record.recovery || {},
    message: record.message || null,
    start_ready: record.start_ready === true,
    start_waiting: record.start_waiting === true,
    intent_trace: record.intent_trace || null,
    operator: record.operator || {},
  };
}

function escapeBuildHTML(value) {
  return String(value).replaceAll("&", "&amp;").replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;").replaceAll('"', "&quot;").replaceAll("'", "&#039;");
}

function specificationList(label, values) {
  if (!Array.isArray(values)) {
    return `<div><dt>${label}</dt><dd>Not recorded</dd></div>`;
  }
  return `<div><dt>${label}</dt><dd>${values.length ? `<ul>${values.map((value) => `<li>${escapeBuildHTML(value)}</li>`).join("")}</ul>` : "None recorded"}</dd></div>`;
}

const SPECIFICATION_PROBLEM_LABELS = Object.freeze({
  outcome: "outcome",
  included_scope: "included scope",
  excluded_scope: "excluded scope",
  success_criteria: "success criteria",
  writable_paths: "writable paths",
  verification_commands: "checks that must pass",
  protected_acceptance: "owner-controlled acceptance suite",
  network: "network access",
  approval_digest: "approval binding",
  "repository.base_commit": "planned base commit",
  limits: "execution bounds",
  "limits.timeout_seconds": "expected duration",
  "limits.max_files": "maximum files",
  "limits.max_diff_lines": "maximum diff lines",
});

function specificationProblemCopy(problems) {
  const values = Array.isArray(problems) && problems.length
    ? problems : ["canonical fields"];
  return [...new Set(values.map((value) => (
    SPECIFICATION_PROBLEM_LABELS[value] || "required specification details"
  )))].join(", ");
}

export function renderApprovalSpecification(
  specification,
  proof,
  { alert = true, collapsible = true } = {},
) {
  if (!specification) return "";
  const limits = specification.limits || {};
  const commands = Array.isArray(specification.verification_commands)
    ? specification.verification_commands : null;
  const recordedLimit = (value, suffix = "") => (
    typeof value === "number" && Number.isFinite(value) && value > 0
      ? `${escapeBuildHTML(value)}${suffix}` : "Not recorded"
  );
  const disclosureOpen = specification.complete !== true ? " open" : "";
  const contents = `
    ${specification.complete !== true ? `<div${alert ? ' role="alert"' : ""}><strong>Exact specification unavailable</strong><p>Approval is disabled because ${escapeBuildHTML(specificationProblemCopy(specification.problems))} could not be verified. Revise or discard this Build.</p></div>` : ""}
    <dl class="build-facts">
      <div><dt>Outcome</dt><dd>${escapeBuildHTML(specification.outcome || "Not recorded")}</dd></div>
      ${specificationList("Included scope", specification.included_scope)}
      ${specificationList("Excluded scope", specification.excluded_scope)}
      ${specificationList("Success criteria", specification.success_criteria)}
      ${specification.proof_requirements?.length ? `<div><dt>Proof required for each criterion</dt><dd><ol>${specification.proof_requirements.map((row) => `<li><strong>${escapeBuildHTML(row.criterion)}</strong><p>${escapeBuildHTML(row.label)}${row.required === false ? " · Optional" : ""}. ${escapeBuildHTML(row.instruction)}</p>${row.commands.map((command) => `<code>${escapeBuildHTML(JSON.stringify(command))}</code>`).join("<br>")}${row.deferred_to ? `<p>Deferred to: ${escapeBuildHTML(row.deferred_to)}</p>` : ""}</li>`).join("")}</ol></dd></div>` : ""}
      ${specificationList("Writable paths", specification.writable_paths)}
      ${specification.protected_acceptance?`<div><dt>Protected acceptance</dt><dd>Owner-controlled checks must pass independently of ordinary tests. Changes to named authoritative tests require reviewer confirmation.<p>Suite ${escapeBuildHTML(specification.protected_acceptance.suite_id)} · ${escapeBuildHTML(specification.protected_acceptance.digest)}</p></dd></div>`:''}
      <div><dt>Checks that must pass</dt><dd>${commands === null ? "Not recorded" : commands.length ? `<ol>${commands.map((command) => `<li><code>${escapeBuildHTML(JSON.stringify(command))}</code></li>`).join("")}</ol>` : "None recorded"}</dd></div>
      <div><dt>Network access</dt><dd>${specification.network === true ? "Allowed" : specification.network === false ? "Not allowed" : "Not recorded"}</dd></div>
      <div><dt>Expected duration</dt><dd>${recordedLimit(limits.timeout_seconds, " seconds")} · watchdog only in Fast and Guarded; hard deadline in High Assurance v2</dd></div>
      <div><dt>Maximum files</dt><dd>${recordedLimit(limits.max_files)}</dd></div>
      <div><dt>Maximum diff lines</dt><dd>${recordedLimit(limits.max_diff_lines)}</dd></div>
      <div><dt>Mission digest · Approval digest</dt><dd><code>${escapeBuildHTML(specification.approval_digest || "Not recorded")}</code></dd></div>
      <div><dt>Planned base commit</dt><dd><code>${escapeBuildHTML(specification.base_commit || "Not recorded")}</code></dd></div>
      ${proof?.base_commit ? `<div><dt>Observed base commit</dt><dd><code>${escapeBuildHTML(proof.base_commit)}</code></dd></div>` : ""}
    </dl>`;
  if (!collapsible) return `<div class="approval-specification">${contents}</div>`;
  return `<details class="approval-specification approval-specification-disclosure"${disclosureOpen}>
    <summary><span><strong>Review exact specification</strong><small>Scope, success criteria, paths, checks, limits, and approval binding</small></span></summary>
    <div class="approval-specification-body">${contents}</div>
  </details>`;
}

const DELIVERY_LABELS = Object.freeze({
  candidate: "Candidate produced", verified: "Checks passed",
  merged: "Merged", deployed: "Deployment observed", accepted: "Owner acceptance",
  pull_request: "Pull request produced", reviewed: "Independent review passed",
});

export function buildDisplayTitle(title) {
  const text = String(title || "Untitled Build");
  const characters = Array.from(text);
  return characters.length > 110 ? `${characters.slice(0, 107).join("").trimEnd()}…` : text;
}

export function renderBuildResult(build) {
  const receipt = build.outcome_receipt || build.proof?.outcome_receipt || {};
  const levels = new Map((receipt.proof_levels || []).map((level) => [level.key, level.status]));
  const stages = new Map((build.proof_spine || []).map((stage) => [stage.key, stage]));
  // Legacy projections can record spine evidence without a receipt claim.
  const status = (key, stage) => [levels.get(key), stages.get(stage)?.status]
    .find((value) => ["failed", "confirmed", "not_applicable"].includes(value)) || "not_recorded";
  const delivery = [
    ["candidate", levels.get("candidate")],
    ["verified", status("verified", "verification")],
    ["merged", status("merged", "merge")],
    ["deployed", status("deployed", "deploy")],
    ["accepted", levels.get("accepted") ?? build.intent_trace?.owner_acceptance?.status],
  ];
  return `<section class="build-section build-result" aria-labelledby="build-result-title">
    <h2 id="build-result-title">Result</h2>
    <p>${escapeBuildHTML(receipt.delivered || build.state_detail || "No delivered result is recorded.")}</p>
    <ul class="outcome-proof-levels">${delivery.map(([key, value]) => `<li><span>${DELIVERY_LABELS[key]}</span><strong>${receiptStatusLabel(value)}</strong></li>`).join("")}</ul>
    <h3 id="build-check-summary">Checks</h3>
    <p>Checks: ${escapeBuildHTML(proofStatusLabel(status("verified", "verification"), "verification"))} · Independent review: ${escapeBuildHTML(proofStatusLabel(status("reviewed", "independent_review"), "independent_review"))}</p>
  </section>`;
}

function proofStatusLabel(status, key) {
  return {
    confirmed: {
      verification: "Checks passed", independent_review: "Independent review passed",
      delivery: "Pull request produced", merge: "Merged", deploy: "Deployment observed",
      specification: "Specification approved", execution_controls: "Execution controls passed",
      unresolved_risk: "No unresolved issue recorded",
    }[key] || "Evidence recorded",
    failed: "Failed",
    not_applicable: "Not applicable",
    not_recorded: "Not recorded yet",
  }[status] || "Not recorded yet";
}

function executionControlStatusLabel(status) {
  return {
    passed: "Passed",
    failed: "Failed",
    unavailable: "Unavailable",
    not_applicable: "Not applicable",
  }[status] || "Unavailable";
}

function receiptStatusLabel(status) {
  return status === "confirmed" ? "Reached"
    : status === "failed" ? "Not reached — failed"
    : status === "not_applicable" ? "Not reached — not applicable"
    : "Not reached — not recorded";
}

function traceClaimLabel(status) {
  return status === "confirmed" ? "Evidence recorded"
    : status === "failed" ? "Failed"
    : status === "not_applicable" ? "Not applicable" : "Not recorded";
}

function traceCriterionLabel(status) {
  return status === "supported" ? "Criterion evidence recorded"
    : status === "mission_evidence_recorded" ? "Mission-level evidence only"
    : status === "failed" ? "Recorded evidence failed" : "Evidence missing";
}

function traceReference(reference) {
  return `<a href="${escapeBuildHTML(reference.href || "#")}">${escapeBuildHTML(reference.label || "Source evidence")}</a>`;
}

export function renderIntentTrace(trace) {
  if (!trace) return "";
  const delta = trace.interpretation_delta || {};
  const criteria = Array.isArray(trace.criteria) ? trace.criteria : [];
  const sources = Array.isArray(trace.source_refs) ? trace.source_refs : [];
  const gaps = Array.isArray(trace.missing_links) ? trace.missing_links : [];
  const status = trace.status === "complete" ? "Required evidence complete"
    : trace.status === "superseded" ? "Superseded" : "Incomplete";
  const deltaLabel = delta.status === "unchanged" ? "Recorded wording is unchanged"
    : delta.status === "changed" ? "Build wording differs from the approved source"
    : "Interpretation delta is not recorded";
  return `<section class="build-section intent-trace" aria-labelledby="intent-trace-title">
    <p class="eyebrow">Intent → evidence</p>
    <h2 id="intent-trace-title">Intent trace</h2>
    <p><strong>${escapeBuildHTML(status)}</strong> · ${criteria.length} acceptance ${criteria.length === 1 ? "criterion" : "criteria"}</p>
    <p>${escapeBuildHTML(deltaLabel)}. Missing links remain missing; activity is not treated as proof.</p>
    ${trace.verification_followup ? `<div class="verification-followup">
      <p>${escapeBuildHTML(trace.verification_followup.description)}</p>
      <button type="button" class="planning-action" id="create-verification-followup">${escapeBuildHTML(trace.verification_followup.label)}</button>
      <p id="verification-followup-error" role="alert"></p>
    </div>` : ""}
    ${trace.delivery ? `<dl class="build-facts">
      <div><dt>Merged</dt><dd>${escapeBuildHTML(receiptStatusLabel(trace.delivery.merged?.status))}</dd></div>
      <div><dt>Deployment observed</dt><dd>${escapeBuildHTML(receiptStatusLabel(trace.delivery.deployed?.status))}</dd></div>
    </dl>` : ""}
    ${trace.owner_acceptance ? `<div class="owner-acceptance">
      <p><strong>Owner acceptance</strong> · ${escapeBuildHTML(receiptStatusLabel(trace.owner_acceptance.status))}</p>
      <p>${escapeBuildHTML(trace.owner_acceptance.description)}</p>
      ${trace.owner_acceptance.eligible ? `<button type="button" class="planning-action" id="confirm-build-result">${escapeBuildHTML(trace.owner_acceptance.label)}</button><p id="confirm-build-result-error" role="alert"></p><button type="button" class="planning-action secondary" id="reload-build-result" hidden>Reload result</button>` : ""}
    </div>` : ""}
    <details class="proof-disclosure criterion-trace"><summary>Full acceptance-criterion trace</summary>
    <section aria-labelledby="recorded-interpretation-title">
    <h3 id="recorded-interpretation-title">Recorded interpretation</h3>
    <dl class="build-facts">
      <div><dt>Recorded source</dt><dd>${escapeBuildHTML(delta.source_text || "Not recorded")}</dd></div>
      <div><dt>Accepted Build goal</dt><dd>${escapeBuildHTML(delta.accepted_goal || "Not recorded")}</dd></div>
    </dl>
    ${sources.length ? `<p>${sources.map(traceReference).join(" · ")}</p>` : "<p>No source artifact is linked.</p>"}
    </section>
    ${criteria.length ? `<ol class="intent-criteria">${criteria.map((criterion) => {
      const affected = criterion.affected || {};
      const claims = criterion.claims || {};
      const refs = criterion.criterion_evidence_refs || [];
      const missing = criterion.missing_links || [];
      return `<li class="intent-criterion">
        <h3>Criterion ${escapeBuildHTML(criterion.number)}</h3>
        <p>${escapeBuildHTML(criterion.criterion)}</p>
        ${criterion.proof_requirement ? `<p><strong>Required proof: ${escapeBuildHTML(criterion.proof_requirement.label)}</strong>. ${escapeBuildHTML(criterion.proof_requirement.instruction)}</p>` : ""}
        <p><strong>${escapeBuildHTML(criterion.label || traceCriterionLabel(criterion.status))}</strong>${criterion.required === false ? " · Optional" : ""}</p>
        <p>${criterion.coverage_scope === "criterion" ? "Evidence names this exact criterion." : criterion.coverage_scope === "mission" ? "Only mission-level evidence is linked; this does not prove the criterion by itself." : "No current criterion evidence is linked."}</p>
        <dl class="build-facts">
          <div><dt>Verification</dt><dd>${escapeBuildHTML(traceClaimLabel(claims.verification?.status))}</dd></div>
          <div><dt>Review</dt><dd>${escapeBuildHTML(traceClaimLabel(claims.review?.status))}</dd></div>
          <div><dt>Criterion result</dt><dd>${escapeBuildHTML(traceClaimLabel(claims.outcome?.status))}</dd></div>
        </dl>
        <details><summary>Affected files</summary>
          ${specificationList("Planned paths", affected.planned_paths || [])}
          ${specificationList("Observed files", affected.observed_files || [])}
          ${affected.status === "recorded" && !affected.observed_files?.length ? "<p>No files changed.</p>" : ""}
        </details>
        ${refs.length ? `<p>${refs.map(traceReference).join(" · ")}</p>` : ""}
        ${missing.length ? `<details><summary>Missing links</summary><ul>${missing.map((item) => `<li>${escapeBuildHTML(item)}</li>`).join("")}</ul></details>` : ""}
      </li>`;
    }).join("")}</ol>` : '<div class="empty-inline"><strong>No acceptance criteria recorded</strong><p>This Build cannot prove criterion-level coverage without digest-bound success criteria.</p></div>'}
    ${gaps.length ? `<details><summary>Trace gaps</summary><ul>${gaps.map((gap) => `<li>${escapeBuildHTML(gap)}</li>`).join("")}</ul></details>` : ""}
    </details>
  </section>`;
}

export function renderOutcomeReceipt(receipt) {
  if (!receipt) return "";
  const levels = Array.isArray(receipt.proof_levels) ? receipt.proof_levels : [];
  return `<section class="outcome-receipt" aria-labelledby="outcome-receipt-title">
    <p class="eyebrow">Build close-out</p>
    <h2 id="outcome-receipt-title">Outcome Receipt</h2>
    <dl class="outcome-receipt-summary">
      <div><dt>What was asked</dt><dd>${escapeBuildHTML(receipt.asked || "Not recorded")}</dd></div>
      <div><dt>What was delivered</dt><dd>${escapeBuildHTML(receipt.delivered || "No delivered result is recorded.")}${receipt.delivery_url ? ` <a href="${escapeBuildHTML(receipt.delivery_url)}">Open pull request</a>` : ""}</dd></div>
    </dl>
    <h3>Proof reached</h3>
    <ul class="outcome-proof-levels">${levels.map((level) => {
      const reached = level.status === "confirmed";
      return `<li class="${reached ? "is-reached" : "is-not-reached"}"><span>${escapeBuildHTML(DELIVERY_LABELS[level.key] || level.label)}</span><strong>${escapeBuildHTML(receiptStatusLabel(level.status))}</strong></li>`;
    }).join("")}</ul>
  </section>`;
}

export function renderBuildProof(stages, proof) {
  return `<ol class="build-timeline proof-spine">${(stages || []).map((stage) => {
    const unresolved = (stage.unresolved_work || []).map((text) => `<p><strong>Unresolved work:</strong> ${escapeBuildHTML(text)}</p>`);
    const risks = (stage.residual_risk || []).map((text) => `<p><strong>Residual risk:</strong> ${escapeBuildHTML(text)}</p>`);
    const missing = (stage.missing_evidence || []).map((text) => `<p><strong>Missing evidence:</strong> ${escapeBuildHTML(text)} is not recorded yet.</p>`);
    const controls = (stage.controls || []).map((control) => `<li>
      <strong>${escapeBuildHTML(control.label)}</strong>: ${escapeBuildHTML(executionControlStatusLabel(control.status))}${control.required ? " · required" : " · observed"}
      ${control.reason ? `<span>${escapeBuildHTML(control.reason)}</span>` : ""}
    </li>`).join("");
    return `<li class="proof-stage" data-proof-stage="${escapeBuildHTML(stage.key)}">
      <div class="proof-stage-head"><h3>${escapeBuildHTML(stage.title)}</h3>
      <p class="proof-stage-status"><strong>Status:</strong> ${escapeBuildHTML(proofStatusLabel(stage.status, stage.key))}${stage.timestamp ? ` · <time datetime="${escapeBuildHTML(stage.timestamp)}">${escapeBuildHTML(stage.timestamp)}</time>` : ""}</p></div>
      ${stage.summary ? `<p>${escapeBuildHTML(stage.summary)}</p>` : ""}
      ${controls ? `<ul class="execution-controls">${controls}</ul>` : ""}
      ${stage.specification ? `<details class="proof-disclosure"><summary>Exact Build specification</summary>${renderApprovalSpecification(stage.specification, proof, { alert: false, collapsible: false })}</details>` : ""}
      ${stage.url ? `<p><a href="${escapeBuildHTML(stage.url)}">Open delivered change</a></p>` : ""}
      ${[...unresolved, ...risks, ...missing].join("")}
    </li>`;
  }).join("")}</ol>${renderOutcomeReceipt(proof?.outcome_receipt)}`;
}

/**
 * The server's message for this Build: what its state means, how far it got,
 * who is billed, and what recovers it. Texts are shown as served.
 */
export function renderBuildMessage(message) {
  if (!message) return "";
  const fact = (label, value) => `<div><dt>${label}</dt><dd>${escapeBuildHTML(value || "Not recorded")}</dd></div>`;
  return `<section class="build-section" aria-labelledby="build-message-title">
    <h2 id="build-message-title">What this means</h2>
    <dl class="build-facts">
      ${fact("Consequence", message.consequence)}
      ${fact("Completion level", message.completion_level?.text)}
      ${fact("Billed party", message.billed_party?.text)}
      ${fact("Recovery step", message.recovery?.text)}
    </dl>
  </section>`;
}

/**
 * Plain-language blocked Build explanation projected by the server. The
 * repeat button appears only for the server's eligible recovery action and
 * never for an uncertain effect; the recorded reason and code stay in a
 * native disclosure for support.
 */
export function renderBlockedExplanation(build, recoveryActions = {}) {
  const explanation = build?.recovery?.explanation;
  if (!explanation) return "";
  const next = explanation.next_action || {};
  const diagnostic = explanation.diagnostic || {};
  const action = build.recovery.action;
  const button = next.kind === "recovery_action" && next.action === action
    && Object.hasOwn(recoveryActions, action)
    ? `<button class="planning-action" type="button" id="build-recovery-action" data-recovery-action="${escapeBuildHTML(action)}">${escapeBuildHTML(recoveryActions[action].label)}</button>`
    : "";
  const evidence = (Array.isArray(diagnostic.evidence) ? diagnostic.evidence : []).map((item) => {
    const url = String(item?.url || "");
    if (/^(https?:\/\/|\/api\/v1\/)/i.test(url)) return `<li><a href="${escapeBuildHTML(url)}">${escapeBuildHTML(item.label || url)}</a></li>`;
    return item?.reference ? `<li>${escapeBuildHTML(item.label || "Recorded evidence")}: <code>${escapeBuildHTML(item.reference)}</code></li>` : "";
  }).join("");
  const fact = (label, value) => `<div><dt>${label}</dt><dd>${escapeBuildHTML(value || "Not recorded")}</dd></div>`;
  return `<div class="build-blocked-explanation" data-blocked-category="${escapeBuildHTML(explanation.category || "unknown")}">
    <dl class="build-facts">
      ${fact("What happened", explanation.what_happened)}
      ${fact("What is safe", explanation.safe_work)}
      ${fact("Needs attention", explanation.needs_attention)}
      ${fact("Next action", next.label)}
    </dl>
    ${button}
    ${evidence ? `<ul class="build-blocked-evidence">${evidence}</ul>` : ""}
    <details class="build-blocked-diagnostic"><summary>Details for support</summary>
      <dl class="build-facts">
        ${fact("Code", diagnostic.code)}
        ${fact("Recorded reason", diagnostic.recorded_reason)}
        ${build.recovery.hint ? fact("Recorded guidance", build.recovery.hint) : ""}
      </dl>
    </details>
  </div>`;
}
