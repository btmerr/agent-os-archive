import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import {
  changedWrites, notificationsMarkup, policyWrites, refusalText, savePolicyWrites, tierRows,
} from "../agentos/web/work-notifications.js";

assert.ok(process.env.NOTIFICATION_SCREEN_PAYLOADS, "run through python3 -m unittest tests.test_attention");
const payloads = JSON.parse(readFileSync(process.env.NOTIFICATION_SCREEN_PAYLOADS, "utf8"));
const { before, saved, refusal, refused_value: refusedValue } = payloads;

const tiersOf = (html) => Object.fromEntries([...html.matchAll(/<li class="notify-tier" data-tier="([^"]+)">(.*?)<\/li>/gs)].map((m) => [m[1], m[2]]));
const factsOf = (row) => Object.fromEntries([...row.matchAll(/<div><dt>([^<]+)<\/dt><dd>([^<]*)<\/dd><\/div>/g)].map((m) => [m[1], m[2]]).filter(([label]) => label !== "Always on"));
const alwaysOf = (row) => [...row.matchAll(/<dt>Always on<\/dt><dd>([^<]*)<\/dd>/g)].map((m) => m[1]);
const controlOf = (html, name) => html.match(new RegExp(`<div class="notify-control" data-field="${name}">(.*?)</div>`, "s"))[1];
const inputValue = (html, name) => controlOf(html, name).match(/<input [^>]*value="([^"]*)"/)[1];
const controls = (html) => [...html.matchAll(/<(input|button|select|textarea)\b[^>]*>/g)].map((m) => m[0]);
const WRITE_KEYS = ["notify.quiet_hours", "notify.quiet_hours_timezone", "notify.digest_max_count", "notify.digest_max_age_seconds"];

test("each tier says whether it interrupts, how quiet hours treat it, and where it arrives", () => {
  const html = notificationsMarkup(saved);
  const tiers = tiersOf(html);
  assert.deepEqual(Object.keys(tiers), ["BLOCKED", "NEEDS-YOU", "FYI"]);
  const facts = Object.fromEntries(Object.entries(tiers).map(([tier, row]) => [tier, factsOf(row)]));
  for (const [tier, row] of Object.entries(facts)) assert.deepEqual(Object.keys(row), ["Delivery", "Quiet hours", "Arrives in"], tier);
  assert.match(tiers.BLOCKED, /class="notify-mode">Interrupts</);
  assert.match(tiers["NEEDS-YOU"], /class="notify-mode">Interrupts</);
  assert.match(tiers.FYI, /class="notify-mode">Summarized</);
  assert.equal(facts.BLOCKED.Delivery, "Interrupts right away.");
  assert.equal(facts["NEEDS-YOU"].Delivery, "Interrupts after waiting 3 minutes, unless answered first.");
  assert.equal(facts.FYI.Delivery, "Summarized: sent together after 8 events or 15 minutes, whichever comes first.");
  assert.equal(facts.BLOCKED["Quiet hours"], "Ignores quiet hours.");
  assert.equal(facts["NEEDS-YOU"]["Quiet hours"], "Waits until quiet hours (22:00-07:00 America/New_York) end. Owner-required decisions still interrupt.");
  assert.equal(facts.FYI["Quiet hours"], "Waits until quiet hours (22:00-07:00 America/New_York) end.");
  assert.equal(facts.BLOCKED["Arrives in"], "Web queue, Push (no devices registered)");
  assert.equal(facts.FYI["Arrives in"], "Web queue, Push summary (no devices registered)");
  const withPhone = tierRows({ ...saved, delivery: { web_queue: true, push_devices: 1 } });
  assert.equal(withPhone[1].arrives, "Web queue, Push to 1 device");
});

test("the form shows the saved window, timezone, digest count and age", () => {
  const html = notificationsMarkup(saved);
  assert.equal(inputValue(html, "quiet_hours"), "22:00-07:00");
  assert.equal(inputValue(html, "timezone"), "America/New_York");
  assert.equal(inputValue(html, "digest_count"), "8");
  assert.equal(inputValue(html, "digest_age"), "900");
  assert.match(html, /class="notify-quiet-status">Quiet hours are (on|not on) now/);
  const empty = notificationsMarkup(before);
  assert.equal(inputValue(empty, "quiet_hours"), "");
  assert.equal(inputValue(empty, "timezone"), "UTC");
  assert.match(empty, /Quiet hours are off\./);
  assert.match(factsOf(tiersOf(empty)["NEEDS-YOU"])["Quiet hours"], /No quiet window is set\.$/);
});

test("BLOCKED and owner-required NEEDS-YOU always interrupt with no control to turn them off", () => {
  const html = notificationsMarkup(saved);
  const tiers = tiersOf(html);
  assert.deepEqual(alwaysOf(tiers.BLOCKED), ["Always interrupts. This cannot be turned off."]);
  assert.deepEqual(alwaysOf(tiers["NEEDS-YOU"]), ["Owner-required decisions always interrupt, even in quiet hours. This cannot be turned off."]);
  assert.deepEqual(alwaysOf(tiers.FYI), []);
  const list = html.match(/<ul class="notify-tiers"[^>]*>(.*?)<\/ul>/s)[1];
  assert.deepEqual(controls(list), []);
});

test("the screen offers no channel, Slack or recipient control", () => {
  const html = notificationsMarkup(saved);
  assert.doesNotMatch(html, /slack|recipient|channel/i);
  const found = controls(html);
  assert.deepEqual(found.filter((tag) => tag.startsWith("<input")).map((tag) => tag.match(/name="([^"]+)"/)[1]),
    ["quiet_hours", "timezone", "digest_count", "digest_age"]);
  assert.deepEqual(found.filter((tag) => !tag.startsWith("<input")), ['<button class="primary" type="submit">']);
});

test("the write list posts exactly the four notification policies", async () => {
  const writes = policyWrites({ quiet_hours: " 22:00-07:00 ", timezone: "America/New_York", digest_count: "8", digest_age: "900" });
  assert.deepEqual(writes.map((write) => write.key), WRITE_KEYS);
  assert.deepEqual(writes.map((write) => write.path), WRITE_KEYS.map((key) => `/api/v1/policy/${key}`));
  assert.deepEqual(writes.map((write) => write.value), ["22:00-07:00", "America/New_York", 8, 900]);
  assert.equal(policyWrites({ digest_count: "eight" })[2].value, "eight");
  assert.deepEqual(changedWrites(writes, saved), []);
  assert.deepEqual(changedWrites(policyWrites({ quiet_hours: "22:00-07:00", timezone: "America/New_York", digest_count: "9", digest_age: "900" }), saved)
    .map((write) => write.key), ["notify.digest_max_count"]);
  const calls = [];
  const fetcher = async (path, init) => {
    calls.push({ path, init });
    const { value } = JSON.parse(init.body);
    return { ok: true, status: 200, json: async () => ({ value }) };
  };
  assert.deepEqual(await savePolicyWrites(writes, "token", fetcher), { refusals: {}, notes: {} });
  assert.deepEqual(calls.map((call) => call.path), WRITE_KEYS.map((key) => `/api/v1/policy/${key}`));
  for (const call of calls) {
    assert.equal(call.init.method, "POST");
    assert.equal(call.init.headers["X-Agentos-Csrf"], "token");
  }
  assert.deepEqual(calls.map((call) => JSON.parse(call.init.body)), writes.map((write) => ({ value: write.value })));
});

test("the real refusal renders as plain text at the quiet-hours field and keeps the entered value", async () => {
  assert.equal(refusal.error, "policy.quiet_hours_value");
  const entered = { quiet_hours: refusedValue, timezone: "America/New_York", digest_count: "8", digest_age: "900" };
  const fetcher = async (path) => path.endsWith("/notify.quiet_hours")
    ? { ok: false, status: 400, json: async () => refusal }
    : { ok: true, status: 200, json: async () => ({}) };
  const { refusals, notes } = await savePolicyWrites(policyWrites(entered), "token", fetcher);
  assert.deepEqual(Object.keys(refusals), ["notify.quiet_hours"]);
  assert.deepEqual(notes, {});
  const text = refusals["notify.quiet_hours"];
  assert.equal(text, refusalText(refusal, "notify.quiet_hours"));
  assert.equal(text, "Not saved. Use 24-hour HH:MM-HH:MM with a different start and end, such as 22:00-07:00.");
  assert.doesNotMatch(text, /policy\.|[<>{}]/);
  const html = notificationsMarkup(saved, { entered: { quiet_hours: refusedValue }, refusals, status: "Not saved." });
  const field = controlOf(html, "quiet_hours");
  assert.equal(inputValue(html, "quiet_hours"), "25:00-07:00");
  assert.match(field, /aria-invalid="true"/);
  assert.match(field, new RegExp(`<p class="notify-refusal" id="notify-quiet_hours-message" role="alert">${text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}</p>`));
  for (const name of ["timezone", "digest_count", "digest_age"]) assert.doesNotMatch(controlOf(html, name), /notify-refusal|aria-invalid/, name);
  assert.equal(refusalText({ error: "policy.quiet_hours_value" }, "notify.quiet_hours_timezone"),
    "Not saved. Use a timezone name such as America/New_York or UTC.");
});

test("an unreachable server and a clamped number are said plainly", async () => {
  const offline = await savePolicyWrites(policyWrites({ quiet_hours: "22:00-07:00" }).slice(0, 1), "token", async () => { throw new TypeError("offline"); });
  assert.equal(offline.refusals["notify.quiet_hours"], "Not saved. Agent OS could not be reached.");
  const clamped = await savePolicyWrites(policyWrites({ digest_count: "500" }).slice(2, 3), "token",
    async () => ({ ok: true, status: 200, json: async () => ({ value: 100 }) }));
  assert.deepEqual(clamped, { refusals: {}, notes: { "notify.digest_max_count": "Saved as 100, the nearest allowed value." } });
  assert.match(notificationsMarkup(saved, { notes: clamped.notes }), /<p class="notify-note" id="notify-digest_count-message">Saved as 100, the nearest allowed value\.<\/p>/);
});
