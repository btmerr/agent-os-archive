// Delegations: every authority the owner has given that is in force now, as
// the server lists it. Each row's Revoke sends that row's own revoke route;
// the client never decides what a delegation allows. Learned guidance is
// shown apart because it grants nothing.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const DELEGATIONS_PATH = "/api/v1/delegations";

const lastPart = (path) => String(path || "").split("/").filter(Boolean).pop() || "";

// Per kind: the label shown, a short name for messages, and the scope in words.
const KINDS = {
  autopilot_grant: {
    label: "Autopilot grant",
    name: (s) => `Autopilot grant for ${lastPart(s.repo_root) || "a repository"}`,
    scope: (s) => [`${s.decision_mode === "autonomous" ? "Autonomous" : "Supervised"} Autopilot in ${s.repo_root || "an unnamed repository"}`,
      (s.action_classes || []).length ? `Actions: ${s.action_classes.join(", ")}` : "",
      s.protected_paths ? "Includes protected paths" : "", s.goal_status === "paused" ? "Goal paused" : ""],
  },
  decision_mode: {
    label: "Decision mode",
    name: (s) => `Decision mode ${s.mode || ""}`.trim(),
    scope: (s) => [`${s.policy_key || "brain.decision_mode"} is ${s.mode || "set"}`],
  },
  merge_grant: {
    label: "Merge grant",
    name: (s) => (s.label ? `Merge grant “${s.label}”` : "Merge grant"),
    scope: (s) => [s.label || "", (s.repos || []).length ? `Repositories: ${s.repos.join(", ")}` : "All repositories",
      s.granted_by ? `Granted by ${s.granted_by}${s.granted_at ? ` at ${s.granted_at}` : ""}` : ""],
  },
  approve_and_remember_rule: {
    label: "Approve-and-remember rule",
    name: (s) => `Approve-and-remember rule for ${s.action_class || "an action"}`,
    scope: (s) => [`${s.action_class || "Action"} in ${s.repo_root || s.repository_identity || "an unnamed repository"}`],
  },
  brain_goal: {
    label: "Brain goal",
    name: (s) => `Brain goal for ${lastPart(s.repo_root) || "a repository"}`,
    scope: (s) => [s.statement || "", s.repo_root ? `In ${s.repo_root}` : "", s.status === "paused" ? "Paused" : ""],
  },
};

function describe(row) {
  const kind = KINDS[row.kind];
  const scope = row.scope && typeof row.scope === "object" ? row.scope : {};
  if (!kind) return { label: String(row.kind || "Delegation"), name: `${row.kind || "Delegation"} ${row.id || ""}`.trim(), scope: [] };
  return { label: kind.label, name: kind.name(scope), scope: kind.scope(scope).filter(Boolean) };
}

export function usesText(row) {
  const uses = Number(row.uses) || 0;
  return row.use_limit === undefined || row.use_limit === null ? String(uses) : `${uses} of ${row.use_limit}`;
}

// One display row per listed delegation, in server order.
export function delegationRows(listing) {
  return (listing?.delegations || []).map((row) => ({
    ...describe(row), kind: row.kind, id: row.id,
    expiry: row.expires_at ? `Expires ${row.expires_at}` : "No expiry",
    uses: usesText(row),
  }));
}

function rowMarkup(row, index, error) {
  const fact = (label, text) => `<div><dt>${label}</dt><dd>${esc(text)}</dd></div>`;
  return `<li class="notify-tier" data-delegation-kind="${esc(row.kind)}" data-delegation-id="${esc(row.id)}">
    <p class="notify-tier-name"><strong>${esc(row.label)}</strong><span class="notify-mode">In force</span></p>
    <dl class="notify-facts">${fact("Scope", row.scope.join(". ") || "Not reported")}${fact("Expiry", row.expiry)}${fact("Uses", row.uses)}</dl>
    <div class="notify-actions"><button class="secondary" type="button" data-revoke="${index}" aria-label="Revoke ${esc(row.name)}">Revoke</button></div>
    ${error ? `<p class="notify-refusal" role="alert">${esc(error)}</p>` : ""}
  </li>`;
}

function guidanceMarkup(item) {
  const fact = (label, text) => `<div><dt>${label}</dt><dd>${esc(text)}</dd></div>`;
  return `<li class="notify-tier" data-guidance-action="${esc(item.action_class)}">
    <p class="notify-tier-name"><strong>${esc(item.action_class)}</strong><span class="notify-mode">Grants no permission</span></p>
    <dl class="notify-facts">${fact("Repository", item.repository_identity)}${fact("Progress", item.ratification_progress || "Not reported")}</dl>
  </li>`;
}

// `errors` maps a delegation index to the refusal shown on that row.
export function delegationsMarkup(listing, { errors = {} } = {}) {
  const rows = delegationRows(listing);
  const guidance = listing?.learned_guidance || [];
  const list = rows.length
    ? `<ul class="notify-tiers" aria-label="Delegations in force">${rows.map((row, index) => rowMarkup(row, index, errors[index])).join("")}</ul>`
    : `<div class="work-state" role="status"><span><strong>Nothing is delegated right now.</strong><small>No grant, rule or goal lets Agent OS act for you.</small></span></div>`;
  const learned = guidance.length
    ? `<ul class="notify-tiers" aria-label="Learned guidance">${guidance.map(guidanceMarkup).join("")}</ul>`
    : `<div class="work-state" role="status"><span><strong>No learned guidance yet.</strong><small>Ratification streaks appear here as they build.</small></span></div>`;
  return `<section class="notify-shell" aria-labelledby="delegations-title">
    <p class="eyebrow">Settings</p>
    <h1 class="page-title" id="delegations-title">Delegations</h1>
    <p class="section-intro">What Agent OS may do without asking you, until when, and how often it has.</p>
    <h2 class="notify-heading">In force</h2>
    ${list}
    <section data-section="learned-guidance" aria-labelledby="guidance-title">
      <h2 class="notify-heading" id="guidance-title">Learned guidance</h2>
      <p class="notify-quiet-status">Learned guidance grants no permission. It only records how often you ratified an action; nothing here lets Agent OS act.</p>
      ${learned}
    </section>
  </section>`;
}

// Sends exactly the row's revoke request; resolves to the refusal text or "".
export async function revokeDelegation(row, csrf, fetcher = fetch) {
  const { method, route, body } = row.revoke || {};
  const name = describe(row).name;
  if (!method || !route) return `${name} was not revoked. Agent OS did not report how to revoke it.`;
  let response;
  try {
    response = await fetcher(route, {
      method,
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Agentos-Csrf": csrf },
      body: JSON.stringify(body ?? {}),
    });
  } catch (_error) {
    return `${name} was not revoked. Agent OS could not be reached.`;
  }
  return response.ok ? "" : `${name} was not revoked. Agent OS refused the request (${response.status}).`;
}

async function readDelegations() {
  const response = await fetch(DELEGATIONS_PATH, { headers: { Accept: "application/json" } });
  if (!response.ok) throw new Error(`delegations ${response.status}`);
  return response.json();
}

export async function loadDelegations(main, isCurrent, { csrf = () => "", announce = () => {} } = {}) {
  main.innerHTML = `<section class="notify-shell"><div class="work-state" role="status"><span><strong>Loading delegations…</strong><small>Reading what Agent OS may do without asking.</small></span></div></section>`;
  let listing;
  try {
    listing = await readDelegations();
  } catch (_error) {
    if (!isCurrent()) return;
    main.innerHTML = `<section class="notify-shell"><div class="work-state work-state-error" role="alert"><span><strong>Delegations could not be loaded.</strong><small>Try again in a moment.</small></span><button type="button" id="retry-delegations">Try again</button></div></section>`;
    main.querySelector("#retry-delegations").addEventListener("click", () => loadDelegations(main, isCurrent, { csrf, announce }));
    return;
  }
  if (!isCurrent()) return;
  const render = (options) => {
    main.innerHTML = delegationsMarkup(listing, options);
    main.querySelectorAll("[data-revoke]").forEach((button) => button.addEventListener("click", revoke));
  };
  async function revoke(event) {
    const button = event.currentTarget;
    const index = Number(button.dataset.revoke);
    const row = listing.delegations[index];
    button.disabled = true;
    const error = await revokeDelegation(row, csrf());
    if (!isCurrent()) return;
    if (error) {
      render({ errors: { [index]: error } });
      announce(error);
      return;
    }
    announce(`${describe(row).name} revoked.`);
    await loadDelegations(main, isCurrent, { csrf, announce });
  }
  render({});
}
