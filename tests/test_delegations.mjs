import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { delegationsMarkup, loadDelegations } from "../agentos/web/work-delegations.js";

assert.ok(process.env.DELEGATIONS_SCREEN_PAYLOAD, "run through python3 -m unittest tests.test_delegations");
const listing = JSON.parse(readFileSync(process.env.DELEGATIONS_SCREEN_PAYLOAD, "utf8"));
const css = readFileSync(new URL("../agentos/web/work.css", import.meta.url), "utf8");

const rowsOf = (html) => [...html.matchAll(/<li class="notify-tier" data-delegation-kind="([^"]+)"[^>]*>(.*?)<\/li>/gs)]
  .map((m) => ({ kind: m[1], html: m[2] }));
const factsOf = (row) => Object.fromEntries([...row.matchAll(/<div><dt>([^<]+)<\/dt><dd>([^<]*)<\/dd><\/div>/g)].map((m) => [m[1], m[2]]));
const guidanceOf = (html) => html.slice(html.indexOf('data-section="learned-guidance"'));

// A stand-in for <main>: enough of the DOM for loadDelegations to render
// markup and bind its buttons.
function fakeMain() {
  const main = { html: "", buttons: [] };
  const button = (attrs) => ({ dataset: attrs, disabled: false, addEventListener(_type, fn) { this.handler = fn; } });
  Object.defineProperty(main, "innerHTML", {
    get() { return this.html; },
    set(value) { this.html = value; this.buttons = []; },
  });
  main.querySelector = (selector) => {
    const id = selector.slice(1);
    if (!main.html.includes(`id="${id}"`)) return null;
    const found = button({});
    main.buttons.push(found);
    return found;
  };
  main.querySelectorAll = () => [...main.html.matchAll(/data-revoke="(\d+)"/g)].map((m) => {
    const found = button({ revoke: m[1] });
    main.buttons.push(found);
    return found;
  });
  main.click = (index) => {
    const found = main.buttons.find((item) => item.dataset.revoke === String(index));
    return found.handler({ currentTarget: found });
  };
  return main;
}

function stubFetch(responses) {
  const calls = [];
  globalThis.fetch = async (path, init = {}) => {
    calls.push({ path, init });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return { ok: next.status < 400, status: next.status, json: async () => next.body };
  };
  return calls;
}

test("each listed delegation is one row with its kind, scope, expiry, uses and a Revoke button", () => {
  const html = delegationsMarkup(listing);
  const rows = rowsOf(html);
  assert.equal(rows.length, listing.delegations.length);
  assert.deepEqual(rows.map((row) => row.kind), listing.delegations.map((row) => row.kind));
  listing.delegations.forEach((source, index) => {
    const facts = factsOf(rows[index].html);
    assert.deepEqual(Object.keys(facts), ["Scope", "Expiry", "Uses"], source.kind);
    assert.notEqual(facts.Scope, "Not reported", source.kind);
    assert.equal(facts.Expiry, source.expires_at === null ? "No expiry" : `Expires ${source.expires_at}`);
    assert.equal(facts.Uses, "use_limit" in source ? `${source.uses} of ${source.use_limit}` : String(source.uses));
    assert.match(rows[index].html, new RegExp(`<button class="secondary" type="button" data-revoke="${index}"[^>]*>Revoke</button>`));
  });
  const rule = listing.delegations.find((row) => row.kind === "approve_and_remember_rule");
  assert.ok(rule.expires_at && rule.use_limit, "the fixture rule carries an expiry and a use limit");
  const merge = rowsOf(html).find((row) => row.kind === "merge_grant");
  assert.equal(factsOf(merge.html).Expiry, "No expiry");
  assert.match(factsOf(merge.html).Scope, /owner\/repo/);
});

test("the screen uses only existing work.css classes and no inline styles", () => {
  const html = delegationsMarkup(listing, { errors: { 0: "Refused." } }) + delegationsMarkup({ delegations: [], learned_guidance: [] });
  assert.doesNotMatch(html, /\sstyle=/);
  const classes = new Set([...html.matchAll(/class="([^"]+)"/g)].flatMap((m) => m[1].split(/\s+/)));
  for (const name of classes) {
    assert.ok(css.includes(`.${name}`), `.${name} is not a work.css class`);
  }
  assert.match(html, /Nothing is delegated right now\./);
});

test("learned guidance has its own section, says it grants no permission and offers no Revoke", () => {
  assert.equal(listing.learned_guidance.length, 1);
  const html = delegationsMarkup(listing);
  const guidance = guidanceOf(html);
  assert.match(guidance, /<h2 class="notify-heading" id="guidance-title">Learned guidance<\/h2>/);
  assert.match(guidance, /Learned guidance grants no permission\./);
  assert.match(guidance, /data-guidance-action="retry"/);
  assert.match(guidance, /<dd>1\/3 ratifications<\/dd>/);
  assert.doesNotMatch(guidance, /<button|data-revoke|data-delegation-kind/);
  assert.equal(rowsOf(html.slice(0, html.indexOf('data-section="learned-guidance"'))).length, listing.delegations.length);
});

test("Revoke sends the row's own method, route and body with the CSRF header, then reloads", async () => {
  const index = listing.delegations.findIndex((row) => row.kind === "merge_grant");
  const target = listing.delegations[index];
  const after = { ...listing, delegations: listing.delegations.filter((_row, at) => at !== index) };
  const calls = stubFetch([{ status: 200, body: listing }, { status: 200, body: { active: false } }, { status: 200, body: after }]);
  const main = fakeMain();
  const announced = [];
  await loadDelegations(main, () => true, { csrf: () => "token-1", announce: (text) => announced.push(text) });
  assert.equal(rowsOf(main.innerHTML).length, listing.delegations.length);
  await main.click(index);
  assert.equal(calls.length, 3);
  assert.equal(calls[0].path, "/api/v1/delegations");
  const { path, init } = calls[1];
  assert.equal(path, target.revoke.route);
  assert.equal(init.method, target.revoke.method);
  assert.deepEqual(JSON.parse(init.body), target.revoke.body);
  assert.equal(init.headers["X-Agentos-Csrf"], "token-1");
  assert.equal(calls[2].path, "/api/v1/delegations");
  assert.deepEqual(rowsOf(main.innerHTML).map((row) => row.kind), after.delegations.map((row) => row.kind));
  assert.match(announced.at(-1), /^Merge grant .* revoked\.$/);
});

test("every row revokes through its own route", async () => {
  for (const [index, row] of listing.delegations.entries()) {
    const calls = stubFetch([{ status: 200, body: listing }, { status: 200, body: {} }, { status: 200, body: listing }]);
    const main = fakeMain();
    await loadDelegations(main, () => true, { csrf: () => "token-2" });
    await main.click(index);
    assert.deepEqual([calls[1].path, calls[1].init.method, JSON.parse(calls[1].init.body)],
      [row.revoke.route, row.revoke.method, row.revoke.body], row.kind);
  }
});

test("a refused or failed revoke keeps the row and names the delegation", async () => {
  const index = listing.delegations.findIndex((row) => row.kind === "approve_and_remember_rule");
  for (const failure of [{ status: 403, body: { error: "csrf" } }, new Error("offline")]) {
    const calls = stubFetch([{ status: 200, body: listing }, failure]);
    const main = fakeMain();
    const announced = [];
    await loadDelegations(main, () => true, { csrf: () => "token-3", announce: (text) => announced.push(text) });
    await main.click(index);
    assert.equal(calls.length, 2, "no reload after a failed revoke");
    const rows = rowsOf(main.innerHTML);
    assert.equal(rows.length, listing.delegations.length);
    const kept = rows[index];
    assert.equal(kept.kind, "approve_and_remember_rule");
    assert.match(kept.html, /<p class="notify-refusal" role="alert">Approve-and-remember rule for retry was not revoked\./);
    assert.match(announced.at(-1), /^Approve-and-remember rule for retry was not revoked\./);
    assert.match(kept.html, />Revoke<\/button>/);
  }
});

test("a listing that cannot be read shows the work-state error with a retry", async () => {
  stubFetch([{ status: 500, body: {} }]);
  const main = fakeMain();
  await loadDelegations(main, () => true);
  assert.match(main.innerHTML, /class="work-state work-state-error" role="alert"/);
  assert.match(main.innerHTML, /Delegations could not be loaded\./);
});
