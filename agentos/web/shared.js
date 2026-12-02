"use strict";
// Shared browser helpers for classic (non-module) scripts.
// Loaded via <script src="/shared.js"> before app.js / settings / brain.

function escapeHTML(text) {
  const div = document.createElement("div");
  div.textContent = text == null ? "" : String(text);
  return div.innerHTML;
}

function csrfToken() {
  const match = document.cookie.match(/(?:^|; )agentos_csrf=([^;]+)/);
  return match ? match[1] : "";
}

// Decisions may be answered only while the browser is online and the last
// confirmed decisions read is at most this old.
const DECISIONS_STALE_AFTER_MS = 120000;

function dataAgeText(ageMs) {
  const seconds = Math.max(0, Math.floor(ageMs / 1000));
  if (seconds < 60) return `${seconds}s`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
  return `${Math.floor(seconds / 3600)}h ${Math.floor((seconds % 3600) / 60)}m`;
}

// Pure: online status, the time (ms) of the last confirmed decisions read
// (null when none) and now (ms) -> { state, label, answerable }.
function decisionsFreshness(online, confirmedAt, now) {
  const ageMs = confirmedAt == null ? null : now - confirmedAt;
  const state = !online ? "offline"
    : ageMs == null || ageMs > DECISIONS_STALE_AFTER_MS ? "stale" : "online";
  const name = { online: "Online", offline: "Offline", stale: "Stale" }[state];
  const age = ageMs == null ? "no confirmed data" : `data ${dataAgeText(ageMs)} old`;
  return { state, label: `${name} · ${age}`, answerable: state === "online" };
}

// Who pays for an approval card's planning, execution and review slots.
const PAYMENT_ROUTE_LABELS = {
  provider_allowance: "provider allowance",
  api_charges: "API charges, pay per use",
  agentos_charges: "Agent OS charges, pay per use",
  unknown: "not known",
};

function paymentSlotText(name, slot) {
  const known = (value) => value == null || value === "" ? "not known" : value;
  const route = PAYMENT_ROUTE_LABELS[slot?.route?.kind] || "not known";
  return `${name}: provider ${known(slot?.provider)} · engine ${known(slot?.engine)}`
    + ` · model ${known(slot?.model)} · route ${route}`;
}

// Pure: a card's payment_routes view -> its "who pays" row, plus an
// "auxiliary" row for slots paid differently from execution. Null -> "".
function paymentRoutesMarkup(view) {
  if (!view || !view.slots) return "";
  const auxiliary = new Set(view.auxiliary || []);
  const row = (key, names) => names.length ? `<div class="pack-row"><span class="pack-k">${escapeHTML(key)}</span>
          <span class="pack-v">${names.map((name) =>
            escapeHTML(paymentSlotText(name, view.slots[name]))).join("<br>")}</span></div>` : "";
  const names = Object.keys(view.slots);
  return row("who pays", names.filter((name) => !auxiliary.has(name)))
    + row("auxiliary", names.filter((name) => auxiliary.has(name)));
}
