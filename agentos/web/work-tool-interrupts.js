// Held calls render the host's fixed A2UI catalog. Only an offered button's
// message is returned; the host decides whether it can record an answer.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const TOOL_INTERRUPTS_PATH = "/api/v1/tool-interrupts";
const PROTOCOL = "agentos.review.a2ui.v1";
// Match agentos.review_surface.CATALOG; unknown components are never controls.
const CATALOG = {
  details: ["text", "status", "Tool interrupt details"],
  arguments: ["argument_list", "list", "Tool arguments"],
  approve: ["button", "button", "Approve tool call"],
  reject: ["button", "button", "Reject tool call"],
  cancel: ["button", "button", "Cancel tool call"],
};

const statusText = (status) => {
  const text = String(status || "unknown").replace(/_/g, " ");
  return text.charAt(0).toUpperCase() + text.slice(1);
};

export function expiryText(seconds) {
  const value = Number(seconds);
  if (seconds === null || seconds === undefined || !Number.isFinite(value)) return "Not reported";
  const date = new Date(value * 1000);
  return Number.isNaN(date.getTime()) ? "Not reported" : date.toISOString().replace(/\.\d{3}Z$/, "Z");
}

export function argumentsText(args) {
  if (args === undefined || args === null) return "None";
  return JSON.stringify(args);
}

function componentsFor(call) {
  const surface = call.review_surface;
  if (surface?.protocol !== PROTOCOL || surface.surface_id !== call.interrupt_id
      || surface.interrupt_id !== call.interrupt_id || !Array.isArray(surface.components)
      || !Array.isArray(surface.actions)) return [];
  return surface.components.filter((component) => {
    const spec = Object.hasOwn(CATALOG, component?.id) && CATALOG[component.id];
    if (!spec || spec[0] !== component.type || spec[1] !== component.role
        || spec[2] !== component.accessible_label) return false;
    if (component.type !== "button") return true;
    const message = component.message;
    return surface.actions.includes(component.id) && message?.protocol === PROTOCOL
      && message.interrupt_id === call.interrupt_id && message.action_id === component.id
      && typeof message.binding_token === "string" && message.binding_token === surface.binding_token;
  });
}

const fact = (label, text) => `<div><dt>${label}</dt><dd>${esc(text)}</dd></div>`;
function componentMarkup(component, callIndex, pending) {
  const label = esc(component.accessible_label);
  if (component.type === "text") {
    const value = component.value || {};
    return `<div role="status" aria-label="${label}"><p class="notify-tier-name"><strong>${esc(value.operation)}</strong><span class="notify-mode">${esc(statusText(value.status))}</span></p>
      <dl class="notify-facts">${fact("Digest", value.digest)}${fact("Status", statusText(value.status))}${fact("Expires", expiryText(value.expires_at))}</dl></div>`;
  }
  if (component.type === "argument_list") {
    return `<div role="list" aria-label="${label}"><dl class="notify-facts" role="listitem">${fact("Arguments", argumentsText(component.value))}</dl></div>`;
  }
  return `<button class="${component.id === "approve" ? "primary" : "secondary"}" type="button" data-action="${component.id}" data-call="${callIndex}" aria-label="${label}"${pending ? " disabled" : ""}>${esc(component.id.charAt(0).toUpperCase() + component.id.slice(1))}</button>`;
}

function callMarkup(call, index, pending) {
  const components = componentsFor(call);
  const content = components.filter((component) => component.type !== "button")
    .map((component) => componentMarkup(component, index, pending)).join("");
  const buttons = components.filter((component) => component.type === "button")
    .map((component) => componentMarkup(component, index, pending)).join("");
  return `<li class="notify-tier" data-interrupt-id="${esc(call.interrupt_id)}" aria-busy="${pending}">
    ${content || '<p class="notify-quiet-status" role="status">Review surface unavailable. Reload this view to check again.</p>'}
    ${buttons ? `<div class="notify-actions">${buttons}</div>` : ""}
  </li>`;
}

export function toolInterruptsMarkup(listing, { feedback, pending = new Set() } = {}) {
  const calls = listing?.tool_interrupts || [];
  const result = feedback ? `<p id="tool-interrupt-result" class="${feedback.refused ? "notify-refusal" : "notify-quiet-status"}" role="${feedback.refused ? "alert" : "status"}" tabindex="-1">${esc(feedback.text)}</p>` : "";
  const list = calls.length
    ? `<ul class="notify-tiers" aria-label="Held calls">${calls.map((call, index) => callMarkup(call, index, pending.has(call.interrupt_id))).join("")}</ul>`
    : `<div class="work-state" role="status"><span><strong>No tool calls are waiting.</strong><small>A call an agent holds for your answer appears here.</small></span></div>`;
  return `<section class="notify-shell" aria-labelledby="tool-calls-title">
    <p class="eyebrow">Agents</p>
    <h1 class="page-title" id="tool-calls-title">Held calls</h1>
    <p class="section-intro">Review the host's offered actions for each held tool call. Only Agent OS can record your answer.</p>
    ${result}${list}
  </section>`;
}

export async function submitToolInterrupt(call, message, csrf, fetcher = fetch) {
  const label = `${call.operation || "The call"}: review answer was not confirmed.`;
  try {
    const response = await fetcher(`${TOOL_INTERRUPTS_PATH}/${encodeURIComponent(call.interrupt_id)}/submit`, {
      method: "POST",
      headers: { Accept: "application/json", "Content-Type": "application/json", "X-Agentos-Csrf": csrf },
      body: JSON.stringify(message),
    });
    const payload = await response.json();
    if (!response.ok || payload?.refused) {
      const reason = payload?.detail || payload?.error || payload?.refused || `status ${response.status}`;
      return { refusal: `${label} Agent OS refused it: ${reason}` };
    }
    if (typeof payload?.status !== "string") throw new Error("Missing recorded status");
    return { result: payload };
  } catch (_error) {
    return { refusal: `${label} Agent OS could not be reached or its response could not be read. Reload to check the recorded state before retrying.` };
  }
}

async function fetchListing() {
  const response = await fetch(TOOL_INTERRUPTS_PATH, { headers: { Accept: "application/json" } });
  if (!response.ok) throw new Error(`tool interrupts ${response.status}`);
  return response.json();
}

export async function loadToolInterrupts(main, isCurrent, { csrf = () => "", announce = () => {} } = {}) {
  const reload = () => loadToolInterrupts(main, isCurrent, { csrf, announce });
  main.innerHTML = `<section class="notify-shell"><div class="work-state" role="status"><span><strong>Loading held calls…</strong><small>Reading which tool calls wait for you.</small></span></div></section>`;
  let listing;
  try {
    listing = await fetchListing();
  } catch (_error) {
    if (!isCurrent()) return;
    main.innerHTML = `<section class="notify-shell"><div class="work-state work-state-error" role="alert"><span><strong>Held calls could not be loaded.</strong><small>Agent OS did not answer. Try again in a moment.</small></span><button type="button" id="retry-tool-interrupts">Try again</button></div></section>`;
    main.querySelector("#retry-tool-interrupts").addEventListener("click", reload);
    return;
  }
  if (!isCurrent()) return;
  const pending = new Set();
  let feedback;
  const draw = (focusResult = false) => {
    main.innerHTML = toolInterruptsMarkup(listing, { feedback, pending });
    main.querySelectorAll("[data-action]").forEach((button) => button.addEventListener("click", onAnswer));
    if (focusResult) main.querySelector("#tool-interrupt-result")?.focus();
  };
  async function onAnswer(event) {
    const button = event.currentTarget;
    const call = listing.tool_interrupts[Number(button.dataset.call)];
    if (!call || pending.has(call.interrupt_id) || !isCurrent()) return;
    const component = componentsFor(call).find((item) => item.type === "button" && item.id === button.dataset.action);
    if (!component) return;
    pending.add(call.interrupt_id);
    feedback = { text: `${call.operation}: submitting review answer…` };
    draw(true);
    const { refusal, result } = await submitToolInterrupt(call, component.message, csrf());
    if (!isCurrent()) return;
    if (refusal) {
      feedback = { text: refusal, refused: true };
    } else {
      feedback = { text: `${call.operation}: recorded status ${statusText(result.status)}.` };
      try {
        listing = await fetchListing();
      } catch (_error) {
        // The answer was recorded, but the old binding is now stale.
        call.review_surface = null;
        feedback.text += " Held calls could not be refreshed. Reload this view to check again.";
      }
    }
    if (!isCurrent()) return;
    pending.delete(call.interrupt_id);
    draw(true);
    announce(feedback.text);
  }
  draw();
}
