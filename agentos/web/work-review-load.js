// Review load: open decisions per consequence tier with the oldest wait, and
// how many of the last week's decisions were answered. Read-only; the
// server's /api/v1/review-load figures are shown as recorded.
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
export const REVIEW_LOAD_PATH = "/api/v1/review-load";
const TIERS = ["BLOCKED", "NEEDS-YOU", "FYI"];

function plural(count, word) {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

export function ageText(seconds) {
  if (seconds == null) return "None waiting";
  const value = Math.max(0, Math.floor(Number(seconds) || 0));
  if (value < 60) return plural(value, "second");
  if (value < 3600) return plural(Math.floor(value / 60), "minute");
  if (value < 86400) return plural(Math.floor(value / 3600), "hour");
  return plural(Math.floor(value / 86400), "day");
}

export function answerRateText(rate = {}) {
  const raised = Number(rate.raised) || 0;
  const days = Number(rate.window_days) || 7;
  if (!raised) return `No decisions raised in the last ${days} days`;
  const percent = rate.rate == null ? "" : ` (${Math.round(Number(rate.rate) * 100)}%)`;
  return `Answered ${Number(rate.answered) || 0} of ${plural(raised, "decision")} raised in the last ${days} days${percent}`;
}

function tierMarkup(tier, figures = {}) {
  const count = Number(figures.count) || 0;
  return `<li class="notify-tier" data-tier="${tier}">
    <p class="notify-tier-name"><strong>${tier}</strong><span class="notify-mode">${esc(count)} open</span></p>
    <dl class="notify-facts"><div><dt>Oldest</dt><dd>${esc(ageText(figures.oldest_age_seconds))}</dd></div></dl>
  </li>`;
}

export function reviewLoadMarkup(load) {
  const open = Number(load.open) || 0;
  const oldest = open ? `, oldest waiting ${ageText(load.oldest_age_seconds)}` : "";
  return `<section id="review-load" aria-labelledby="review-load-title">
    <h2 class="notify-heading" id="review-load-title">Review load</h2>
    <p class="notify-quiet-status">${esc(plural(open, "open decision"))}${esc(oldest)}</p>
    <ul class="notify-tiers" aria-label="Open decisions by consequence">${TIERS.map((tier) => tierMarkup(tier, load.by_consequence?.[tier])).join("")}</ul>
    <p class="notify-quiet-status">${esc(answerRateText(load.answer_rate_7d))}</p>
  </section>`;
}

export const REVIEW_LOAD_LOADING = `<section id="review-load"><p class="notify-quiet-status" role="status">Reading review load…</p></section>`;
export const REVIEW_LOAD_UNAVAILABLE = `<section id="review-load"><p class="notify-quiet-status" role="status">Review load is unavailable right now.</p></section>`;

// The section's markup: the figures, or the one unavailable line when the read fails.
export async function loadReviewLoad(fetcher = fetch) {
  try {
    const response = await fetcher(REVIEW_LOAD_PATH, { headers: { Accept: "application/json" } });
    if (!response.ok) throw new Error(`review load ${response.status}`);
    return reviewLoadMarkup(await response.json());
  } catch (_error) {
    return REVIEW_LOAD_UNAVAILABLE;
  }
}
