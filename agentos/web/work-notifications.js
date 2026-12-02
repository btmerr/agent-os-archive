// Notifications: the server's delivery rules per tier, plus the four owner
// policies that shape them. The client explains recorded rules; the policy
// route stays the only writer and the only judge of a value.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const PREFERENCES_PATH = "/api/v1/notifications/preferences";
export const TIERS = Object.freeze(["BLOCKED", "NEEDS-YOU", "FYI"]);
export const NOTIFICATION_FIELDS = Object.freeze([
  { name: "quiet_hours", key: "notify.quiet_hours", label: "Quiet window", kind: "text", placeholder: "22:00-07:00",
    hint: "24-hour HH:MM-HH:MM, such as 22:00-07:00. Leave empty for no quiet hours.", read: (p) => p.quiet_hours?.window ?? "" },
  { name: "timezone", key: "notify.quiet_hours_timezone", label: "Timezone", kind: "text", placeholder: "America/New_York",
    hint: "The timezone the quiet window follows, such as America/New_York or UTC.", read: (p) => p.quiet_hours?.timezone ?? "UTC" },
  { name: "digest_count", key: "notify.digest_max_count", label: "Summary after this many events", kind: "number", min: 1, max: 100,
    hint: "FYI events are sent together once this many are waiting (1 to 100).", read: (p) => p.summaries?.max_count ?? "" },
  { name: "digest_age", key: "notify.digest_max_age_seconds", label: "Summary after this many seconds", kind: "number", min: 0, max: 86400,
    hint: "Or once the oldest waiting FYI event is this old (0 to 86400 seconds).", read: (p) => p.summaries?.max_age_seconds ?? "" },
]);

function plural(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

export function durationText(seconds) {
  const value = Number(seconds) || 0;
  if (value < 60) return plural(value, "second");
  if (value % 3600 === 0) return plural(value / 3600, "hour");
  if (value % 60 === 0) return plural(value / 60, "minute");
  return `${plural(Math.floor(value / 60), "minute")} ${plural(value % 60, "second")}`;
}

function arrivalText(place, devices) {
  const phones = devices ? `to ${plural(devices, "device")}` : "(no devices registered)";
  if (place === "web_queue") return "Web queue";
  if (place === "push") return `Push ${phones}`;
  if (place === "push_digest") return `Push summary ${phones}`;
  return String(place);
}

function quietText(rule, quiet) {
  if (rule.quiet_hours === "bypass") return "Ignores quiet hours.";
  const window = quiet.window ? `quiet hours (${quiet.window} ${quiet.timezone})` : "quiet hours";
  const base = rule.quiet_hours === "defer" ? `Waits until ${window} end.` : `Quiet hours: ${rule.quiet_hours}.`;
  const owner = rule.owner_required_bypasses_quiet_hours ? " Owner-required decisions still interrupt." : "";
  return `${base}${owner}${quiet.window ? "" : " No quiet window is set."}`;
}

function deliveryText(rule, summaries) {
  if (rule.summarized) {
    const age = Number(summaries.max_age_seconds) ? durationText(summaries.max_age_seconds) : "as soon as one is waiting";
    return `Summarized: sent together after ${plural(Number(summaries.max_count) || 0, "event")} or ${age}, whichever comes first.`;
  }
  const wait = Number(rule.hold_down_seconds) ? `after waiting ${durationText(rule.hold_down_seconds)}, unless answered first` : "right away";
  return `Interrupts ${wait}.`;
}

// One row per tier: whether it interrupts, how quiet hours treat it, where it arrives.
export function tierRows(preferences) {
  const quiet = preferences.quiet_hours || {};
  const summaries = preferences.summaries || {};
  const devices = Number(preferences.delivery?.push_devices) || 0;
  return TIERS.map((tier) => {
    const rule = preferences.events?.[tier];
    if (!rule) return { tier, mode: "Not reported", delivery: "Agent OS did not report this tier.", quiet: "", arrives: "", always: [] };
    const always = [];
    if (tier === "BLOCKED" && rule.interrupt) always.push("Always interrupts. This cannot be turned off.");
    if (rule.owner_required_bypasses_quiet_hours) always.push("Owner-required decisions always interrupt, even in quiet hours. This cannot be turned off.");
    return {
      tier,
      mode: rule.interrupt ? "Interrupts" : "Summarized",
      delivery: deliveryText(rule, summaries),
      quiet: quietText(rule, quiet),
      arrives: (rule.arrives_in || []).map((place) => arrivalText(place, devices)).join(", "),
      always,
    };
  });
}

function tierMarkup(row) {
  const fact = (label, text) => text ? `<div><dt>${label}</dt><dd>${esc(text)}</dd></div>` : "";
  return `<li class="notify-tier" data-tier="${esc(row.tier)}">
    <p class="notify-tier-name"><strong>${esc(row.tier)}</strong><span class="notify-mode">${esc(row.mode)}</span></p>
    <dl class="notify-facts">${fact("Delivery", row.delivery)}${fact("Quiet hours", row.quiet)}${fact("Arrives in", row.arrives)}${row.always.map((text) => fact("Always on", text)).join("")}</dl>
  </li>`;
}

function quietStatus(quiet) {
  if (!quiet.window) return "Quiet hours are off. Nothing waits for a quiet window.";
  return quiet.active
    ? `Quiet hours are on now (${quiet.window} ${quiet.timezone}).`
    : `Quiet hours are not on now. The window is ${quiet.window} ${quiet.timezone}.`;
}

function controlMarkup(field, value, refusal, note) {
  const id = `notify-${field.name}`;
  const bounds = field.kind === "number" ? ` inputmode="numeric" min="${field.min}" max="${field.max}" step="1"` : ` autocomplete="off" spellcheck="false"`;
  const message = refusal
    ? `<p class="notify-refusal" id="${id}-message" role="alert">${esc(refusal)}</p>`
    : `<p class="notify-note" id="${id}-message">${esc(note || "")}</p>`;
  return `<div class="notify-control" data-field="${field.name}">
    <label for="${id}">${esc(field.label)}</label>
    <input id="${id}" name="${field.name}" type="${field.kind}" value="${esc(value)}" placeholder="${esc(field.placeholder || "")}"${bounds}${refusal ? ' aria-invalid="true"' : ""} aria-describedby="${id}-hint ${id}-message">
    <p class="notify-hint" id="${id}-hint">${esc(field.hint)}</p>
    ${message}
  </div>`;
}

// `entered` keeps what the owner typed for any refused field; `refusals`
// and `notes` are keyed by policy key.
export function notificationsMarkup(preferences, { entered = {}, refusals = {}, notes = {}, status = "" } = {}) {
  const quiet = preferences.quiet_hours || {};
  const controls = NOTIFICATION_FIELDS.map((field) => controlMarkup(
    field, field.name in entered ? entered[field.name] : field.read(preferences), refusals[field.key], notes[field.key])).join("");
  return `<section class="notify-shell" aria-labelledby="notify-title">
    <p class="eyebrow">Settings</p>
    <h1 class="page-title" id="notify-title">Notifications</h1>
    <p class="section-intro">Which events interrupt you, which wait for a summary, and when Agent OS stays quiet.</p>
    <h2 class="notify-heading">What reaches you</h2>
    <ul class="notify-tiers" aria-label="Notification tiers">${tierRows(preferences).map(tierMarkup).join("")}</ul>
    <form class="notify-form" novalidate>
      <h2 class="notify-heading">Quiet hours and summaries</h2>
      <p class="notify-quiet-status">${esc(quietStatus(quiet))}</p>
      ${controls}
      <div class="notify-actions"><button class="primary" type="submit">Save</button><p class="notify-saved" role="status">${esc(status)}</p></div>
    </form>
  </section>`;
}

function policyValue(field, raw) {
  const text = String(raw ?? "").trim();
  return field.kind === "number" && /^\d+$/.test(text) ? Number(text) : text;
}

// Exactly the four policy writes this screen owns, in form order.
export function policyWrites(entered) {
  return NOTIFICATION_FIELDS.map((field) => ({
    key: field.key, name: field.name, value: policyValue(field, entered[field.name]),
    path: `/api/v1/policy/${encodeURIComponent(field.key)}`,
  }));
}

export function changedWrites(writes, preferences) {
  return writes.filter((write) => {
    const field = NOTIFICATION_FIELDS.find((item) => item.key === write.key);
    return String(write.value) !== String(field.read(preferences));
  });
}

export function refusalText(payload, key) {
  const code = payload?.error;
  if (code === "policy.quiet_hours_value") {
    return key === "notify.quiet_hours_timezone"
      ? "Not saved. Use a timezone name such as America/New_York or UTC."
      : "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00.";
  }
  if (code === "policy.type_mismatch") return "Not saved. Enter a whole number.";
  if (code === "policy.safety_floor" || code === "policy.safety_ceiling") return "Not saved. That value is outside the allowed range.";
  if (!payload) return "Not saved. Agent OS could not be reached.";
  return "Not saved. Agent OS refused this value.";
}

// Posts each write in order; one refusal never stops the others.
export async function savePolicyWrites(writes, csrf, fetcher = fetch) {
  const refusals = {}, notes = {};
  for (const write of writes) {
    let response = null, payload = null;
    try {
      response = await fetcher(write.path, {
        method: "POST",
        headers: { Accept: "application/json", "Content-Type": "application/json", "X-Agentos-Csrf": csrf },
        body: JSON.stringify({ value: write.value }),
      });
      payload = await response.json().catch(() => null);
    } catch (_error) { response = null; }
    if (!response?.ok) refusals[write.key] = refusalText(response ? payload || {} : null, write.key);
    else if (payload && "value" in payload && String(payload.value) !== String(write.value)) notes[write.key] = `Saved as ${payload.value}, the nearest allowed value.`;
  }
  return { refusals, notes };
}

async function readPreferences(fetcher = fetch) {
  const response = await fetcher(PREFERENCES_PATH, { headers: { Accept: "application/json" } });
  if (!response.ok) throw new Error(`preferences ${response.status}`);
  return response.json();
}

export async function loadNotifications(main, isCurrent, { csrf = () => "", announce = () => {} } = {}) {
  main.innerHTML = `<section class="notify-shell"><div class="work-state" role="status"><span><strong>Loading notifications…</strong><small>Reading delivery rules.</small></span></div></section>`;
  let preferences;
  try {
    preferences = await readPreferences();
  } catch (_error) {
    if (!isCurrent()) return;
    main.innerHTML = `<section class="notify-shell"><div class="work-state work-state-error" role="alert"><span><strong>Notifications could not be loaded.</strong><small>Try again in a moment.</small></span><button type="button" id="retry-notifications">Try again</button></div></section>`;
    main.querySelector("#retry-notifications").addEventListener("click", () => loadNotifications(main, isCurrent, { csrf, announce }));
    return;
  }
  if (!isCurrent()) return;
  const render = (options) => {
    main.innerHTML = notificationsMarkup(preferences, options);
    main.querySelector(".notify-form").addEventListener("submit", submit);
  };
  async function submit(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const entered = Object.fromEntries(NOTIFICATION_FIELDS.map((field) => [field.name, form.elements[field.name].value]));
    const writes = changedWrites(policyWrites(entered), preferences);
    if (!writes.length) {
      form.querySelector(".notify-saved").textContent = "Nothing changed.";
      return;
    }
    form.querySelector("button[type=submit]").disabled = true;
    const { refusals, notes } = await savePolicyWrites(writes, csrf());
    try { preferences = await readPreferences(); } catch (_error) { /* keep the last read */ }
    if (!isCurrent()) return;
    const refused = NOTIFICATION_FIELDS.filter((field) => refusals[field.key]);
    const status = !refused.length ? "Saved."
      : refused.length === writes.length ? "Not saved." : `${plural(refused.length, "value")} not saved. The rest are saved.`;
    render({ entered: Object.fromEntries(refused.map((field) => [field.name, entered[field.name]])), refusals, notes, status });
    announce(status);
    if (refused.length) main.querySelector(`#notify-${refused[0].name}`).focus();
  }
  render({});
}
