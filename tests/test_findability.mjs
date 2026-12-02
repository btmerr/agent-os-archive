// Renders real search payloads written by tests/test_findability.py.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { loadSearch, rememberView, restoredView, searchPath, searchResults, searchState } from "../agentos/web/work-search.js";
import { libraryNavigation } from "../agentos/web/work-materials.js";
import { mountWorkReferences, workReferencesMarkup } from "../agentos/web/work-library-organizer.js";

assert.ok(process.env.FINDABILITY_PAYLOADS, "run through python3 -m unittest tests.test_findability");
const payloads = JSON.parse(readFileSync(process.env.FINDABILITY_PAYLOADS, "utf8"));

// Product wording each raw fixture value must show; option values and requests stay raw.
const PRODUCT_LABELS = { note: "Note", candidate: "Not yet retained", retained: "Retained", building: "Building", Building: "Building",
  stopped: "Stopped", Stopped: "Stopped", work: "Work", build: "Build", document: "Document", knowledge: "Knowledge" };
const groupsOf = (html) => Object.fromEntries([...html.matchAll(/<section class="material-search-group"[^>]*><h2[^>]*>([^<]+)<\/h2>(.*?)<\/section>/gs)].map((m) => [m[1], m[2]]));
const rowsOf = (html) => [...html.matchAll(/<li>(.*?)<\/li>/gs)].map((m) => ({
  html: m[1],
  title: m[1].match(/<strong>([^<]*)<\/strong>/)[1],
  href: m[1].match(/^<a [^>]*href="([^"]+)"/)?.[1] ?? null,
  shortId: m[1].match(/<code[^>]*>([^<]*)<\/code>/)[1],
  facts: m[1].match(/class="material-search-facts">([^<]*)</)[1],
}));

test("a known Work title beyond page one renders under Work with its metadata", () => {
  const groups = groupsOf(searchResults(payloads.known));
  assert.deepEqual(Object.keys(groups), ["Work"]);
  const row = rowsOf(groups.Work).find((r) => r.title === "Known Work beyond page one");
  const source = payloads.known.rows.find((r) => r.id === payloads.known_id);
  assert.ok(row && source);
  assert.equal(row.facts, `${source.repository.root} · ${PRODUCT_LABELS[source.state]} · ${PRODUCT_LABELS[source.type]}`);
  assert.equal(row.shortId, source.short_id);
  assert.match(row.html, new RegExp(`<time datetime="${source.recorded_at}">${source.recorded_at.slice(0, 10)}</time>`));
  assert.equal(row.href, `#/work/${encodeURIComponent(payloads.known_id)}`);
});

test("duplicate titles stay distinguishable and open different items", () => {
  const groups = groupsOf(searchResults(payloads.common));
  assert.deepEqual(Object.keys(groups).sort(), ["Builds", "Work"].filter((g) => payloads.common.groups[g].length).sort());
  const rows = Object.values(groups).flatMap(rowsOf).filter((r) => r.title === "Common title");
  assert.equal(rows.length, payloads.common.rows.filter((r) => r.title === "Common title").length);
  assert.ok(rows.length > 1);
  const [first, second] = rows;
  assert.ok(first.shortId !== second.shortId || first.facts.split(" · ")[0] !== second.facts.split(" · ")[0]);
  assert.ok(first.href && second.href && first.href !== second.href);
  assert.equal(new Set(rows.map((r) => r.href)).size, rows.length);
});

test("searchPath sends the query and every filter", () => {
  const url = new URL(searchPath({ q: "Common title", repository: "/repos/one", state: "note", type: "work" }), "http://agentos.invalid");
  assert.equal(url.pathname, "/api/v1/search");
  assert.deepEqual(Object.fromEntries(url.searchParams), { q: "Common title", repository: "/repos/one", state: "note", type: "work" });
  assert.equal(searchPath({ q: "", repository: "", state: "", type: "" }), "/api/v1/search");
});

test("filter selects list the payload's counts and keep the applied filters", () => {
  const options = (html, name) => [...html.match(new RegExp(`<select name="${name}">(.*?)</select>`, "s"))[1]
    .matchAll(/<option value="([^"]*)"( selected)?>([^<]*)<\/option>/g)].map((m) => ({ value: m[1], selected: !!m[2], label: m[3] }));
  const common = searchState(payloads.common).filters;
  for (const name of ["repository", "state", "type"]) {
    const counts = payloads.common.counts[name];
    const listed = options(common, name).slice(1);
    assert.deepEqual(listed.map((o) => o.value), Object.keys(counts).sort());
    for (const option of listed) {
      const label = name === "repository" ? option.value : PRODUCT_LABELS[option.value];
      assert.equal(option.label, `${label} (${counts[option.value]})`);
    }
  }
  const filtered = searchState(payloads.filtered).filters;
  for (const [name, value] of [["repository", "/repos/one"], ["state", "note"], ["type", "work"]]) {
    assert.deepEqual(options(filtered, name).filter((o) => o.selected).map((o) => o.value), [value]);
  }
  assert.ok(groupsOf(searchResults(payloads.filtered)).Work);
});

test("no matches and an unavailable source look different and offer next actions", () => {
  const empty = searchState(payloads.empty).notice;
  assert.match(empty, /<h2>No matches<\/h2>/);
  assert.match(empty, /data-action="clear">Clear filters<\/button>/);
  assert.ok(empty.includes(payloads.empty.next_action));
  assert.ok(!empty.includes("Source unavailable"));
  const unavailable = searchState(payloads.unavailable).notice;
  assert.match(unavailable, /role="alert"/);
  assert.match(unavailable, /<h2>Source unavailable<\/h2>/);
  assert.ok(unavailable.includes(payloads.unavailable.next_action));
  assert.match(unavailable, /<button type="button"[^>]*data-action="retry">Try again<\/button>/);
  assert.ok(!unavailable.includes("No matches"));
  assert.equal(searchState(payloads.known).notice, "");
});

test("stale, unavailable and revoked rows are labeled and only usable rows link", () => {
  const rows = rowsOf(groupsOf(searchResults(payloads.freshness)).Library);
  const [stale, unavailable, revoked, revokedAgain] = rows;
  assert.match(stale.html, /data-freshness="stale">Stale/);
  assert.ok(stale.href.startsWith("#/library?"));
  assert.match(unavailable.html, /data-freshness="unavailable">Unavailable/);
  for (const row of [revoked, revokedAgain]) assert.match(row.html, /data-freshness="revoked">Revoked/);
  for (const row of [unavailable, revoked, revokedAgain]) {
    assert.equal(row.href, null);
    assert.match(row.html, /^<div class="material-row"[^>]*aria-disabled="true"/);
  }
  assert.match(searchState(payloads.freshness).notice, /Source unavailable/);
});

test("Library navigation links to the Search view", () => {
  assert.match(libraryNavigation("search"), /<a href="#\/library\?view=search" aria-current="page">Search<\/a>/);
  assert.match(libraryNavigation("materials"), /<a href="#\/library\?view=search" >Search<\/a>/);
});

test("matching sections link to the reader after the row link without adding list items", () => {
  const payload = payloads.sections;
  const html = searchResults(payload), rows = rowsOf(html);
  assert.equal(rows.length, payload.rows.length);
  for (const [index, row] of rows.entries()) {
    const links = [...row.html.matchAll(/<p><a href="([^"]+)">Attach to Work · ([\s\S]*?)<\/a><\/p>/g)];
    assert.equal(links.length, payload.rows[index].sections.length);
    assert.ok(links[0].index > row.html.indexOf("</a>"));
    let insideLink = false;
    for (const tag of row.html.matchAll(/<\/?a\b[^>]*>/g)) {
      const opening = !tag[0].startsWith("</");
      assert.equal(insideLink, !opening, "anchors must never be nested");
      insideLink = opening;
    }
    assert.equal(insideLink, false);
    for (const [i, link] of links.entries()) {
      const section = payload.rows[index].sections[i];
      assert.equal(unescapeHtml(link[1]), `#/library?${new URLSearchParams({ view: "sections", q: payload.view_state.q, section: section.id })}`);
      assert.equal(unescapeHtml(link[2]), `${section.heading} · ${section.path}`);
    }
  }
  assert.ok(!searchResults(payloads.freshness).includes("Attach to Work"));
});

test("Work renders the attached search section and its exact version through mountWorkReferences", async (t) => {
  const { references, target, work_id } = payloads.work_references;
  const html = workReferencesMarkup(references);
  assert.match(html, /<h2>Library sources<\/h2>/);
  const versions = [...html.matchAll(/Section version <code>([^<]+)<\/code>/g)].map((m) => unescapeHtml(m[1]));
  assert.deepEqual(versions, references.map((r) => r.digest));
  assert.equal(versions[0], payloads.sections.rows[0].sections[0].digest);
  for (const reference of references) {
    assert.ok(unescapeHtml(html).includes(reference.title));
    assert.ok(unescapeHtml(html).includes(reference.path));
    assert.ok(unescapeHtml(html).includes(reference.note));
    assert.match(html, /Attached copy matches the current section/);
  }
  assert.ok(!html.includes('<& "'));
  const previous = globalThis.fetch;
  t.after(() => { globalThis.fetch = previous; });
  globalThis.fetch = async (path) => {
    assert.equal(path, `/api/v1/library/work-references?target=${encodeURIComponent(target)}`);
    return { ok: true, json: async () => ({ references }) };
  };
  let inserted = null;
  const host = {
    querySelector(selector) { assert.equal(selector, ".library-work-references"); return null; },
    insertAdjacentHTML(position, markup) { assert.equal(position, "beforeend"); inserted = markup; },
  };
  const main = {
    isConnected: true, firstElementChild: {},
    querySelector(selector) { assert.equal(selector, ".note-document"); return host; },
  };
  await mountWorkReferences(main, { id: work_id });
  assert.equal(inserted, html);
});

class HistoryStack {
  constructor(location) {
    this.location = location;
    this.entries = [{ url: location.href, state: null }];
    this.index = 0;
  }
  get state() { return this.entries[this.index].state; }
  replaceState(state, _, url) {
    this.location.href = new URL(url, this.location).href;
    this.entries[this.index] = { url: this.location.href, state: structuredClone(state) };
  }
  pushState(state, _, url) {
    this.entries.splice(++this.index);
    this.replaceState(state, _, url);
  }
  go(delta) {
    this.index += delta;
    this.location.href = this.entries[this.index].url;
  }
  back() { this.go(-1); }
  forward() { this.go(1); }
}

test("history helpers round trip every view field without adding history entries", () => {
  const location = new URL("https://agentos.invalid/work?mode=local#/library?view=search");
  const history = new HistoryStack(location);
  history.replaceState({ unrelated: "retained" }, "", location.href);
  const view = { q: "notes & plans + #?", repository: "/repos/one", state: "note", type: "work", selected: 'item-"&', loaded: 123 };
  rememberView(history, location, view, 721.5);
  assert.equal(history.entries.length, 1);
  assert.equal(location.pathname + location.search, "/work?mode=local");
  const query = Object.fromEntries(new URLSearchParams(location.hash.split("?")[1]));
  assert.deepEqual(query, { view: "search", ...view, loaded: "123" });
  assert.deepEqual(history.state, { unrelated: "retained", scrollY: 721.5 });
  assert.deepEqual(restoredView(location.hash, history.state), { ...view, scrollY: 721.5 });
  assert.equal(restoredView(location.hash, null).scrollY, null);
  rememberView(history, location, { ...view, selected: "", loaded: 0 }, 0);
  assert.deepEqual(restoredView(location.hash, history.state), { ...view, selected: "", loaded: 0, scrollY: 0 });
  for (const loaded of ["-1", "NaN", "1.5", "9007199254740992"]) {
    assert.equal(restoredView(`#/library?view=search&loaded=${loaded}`, { scrollY: -1 }).loaded, 50);
  }
});

const unescapeHtml = (value) => value.replace(/&(amp|lt|gt|quot|#39);/g, (_, name) => ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" })[name]);
const journeyView = () => {
  const { q, repository, state, type } = payloads.journey_pages[0].view_state;
  return { q, repository, state, type };
};

// A socket-free DOM adapter parses the actual rendered input, selects and rows.
// Unsupported selectors fail so an event cannot silently use a missing node.
// document.activeElement follows focus() and is lost when its node is replaced.
function searchBrowser(t) {
  const previous = Object.fromEntries(["location", "history", "window", "fetch", "document"].map((key) => [key, Object.getOwnPropertyDescriptor(globalThis, key)]));
  const location = new URL("https://agentos.invalid/work#/library?view=search");
  const history = new HistoryStack(location), requests = [], scrolls = [], listeners = new Set(), stubs = new Map();
  const document = { activeElement: null };
  const window = {
    scrollY: 0,
    scrollTo(options) { this.scrollY = options.top; scrolls.push({ ...options, rows: screen.results.rows.length }); },
    addEventListener(type, handler) { assert.equal(type, "scroll"); listeners.add(handler); },
    removeEventListener(type, handler) { assert.equal(type, "scroll"); listeners.delete(handler); },
  };
  const fixtures = [...payloads.journey_pages, payloads.journey_query, payloads.initial, payloads.unknown_filter,
    payloads.keyboard_query, ...payloads.keyboard_pages];
  const fetch = async (path) => {
    const url = new URL(path, location);
    assert.equal(url.pathname, "/api/v1/search");
    const query = Object.fromEntries(url.searchParams);
    requests.push(query);
    assert.ok(Number(query.limit) > 0 && Number(query.limit) <= 100);
    const payload = fixtures.find((p) => ["q", "repository", "state", "type", "offset", "limit"].every((key) => String(p.view_state[key]) === (query[key] ?? "")));
    assert.ok(payload, `no fixture for ${path}`);
    return { ok: true, json: async () => structuredClone(payload) };
  };
  for (const [key, value] of Object.entries({ location, history, window, fetch, document })) {
    Object.defineProperty(globalThis, key, { configurable: true, writable: true, value });
  }
  const focusable = (node) => Object.assign(node, { focus() { document.activeElement = node; } });
  const replaced = (nodes) => { if (nodes.includes(document.activeElement)) document.activeElement = null; };
  let screen;
  t.after(() => {
    if (screen) screen.shell.isConnected = false;
    for (const listener of listeners) listener();
    for (const [key, descriptor] of Object.entries(previous)) {
      if (descriptor) Object.defineProperty(globalThis, key, descriptor);
      else delete globalThis[key];
    }
  });
  function mount() {
    if (screen) screen.shell.isConnected = false;
    document.activeElement = null;
    const elements = {}, summary = focusable({}), count = {}, state = {}, more = focusable({});
    const controls = {
      selects: [],
      set innerHTML(html) {
        this.html = html;
        const old = this.selects;
        this.selects = [...html.matchAll(/<select name="([^"]+)">(.*?)<\/select>/gs)].map(([, name, body]) => {
          const options = [...body.matchAll(/<option value="([^"]*)"( selected)?>([^<]*)<\/option>/g)]
            .map((o) => ({ value: unescapeHtml(o[1]), selected: !!o[2], label: unescapeHtml(o[3]) }));
          elements[name] = focusable({ name, options, value: (options.find((o) => o.selected) || options[0]).value });
          return elements[name];
        });
        replaced(old);
      },
      contains: (node) => controls.selects.includes(node),
      querySelector(selector) {
        const name = selector.match(/^select\[name="([^"]+)"\]$/)?.[1];
        assert.ok(name, `unsupported selector: ${selector}`);
        return this.selects.find((s) => s.name === name) ?? null;
      },
    };
    const results = {
      rows: [],
      set innerHTML(html) {
        this.html = html;
        const old = this.rows;
        this.rows = [...html.matchAll(/<(a|div) class="material-row"([^>]*)>/g)].map((match, index) => {
          const attrs = new Map([...match[2].matchAll(/([\w-]+)="([^"]*)"/g)].map((m) => [m[1], unescapeHtml(m[2])]));
          const row = {
            tag: match[1],
            dataset: { id: attrs.get("data-id") },
            getAttribute: (name) => attrs.get(name) ?? null,
            setAttribute: (name, value) => attrs.set(name, value),
            removeAttribute: (name) => attrs.delete(name),
            closest(selector) { assert.equal(selector, "a.material-row[data-id]"); return match[1] === "a" ? this : null; },
            scrollIntoView(options) {
              window.scrollY = index * 44;
              scrolls.push({ id: this.dataset.id, ...options, rows: results.rows.length });
            },
          };
          // A div without tabindex ignores focus(), as in a browser.
          return match[1] === "a" ? focusable(row) : Object.assign(row, { focus() {} });
        });
        replaced(old);
      },
      querySelectorAll(selector) {
        if (selector === "a.material-row") return this.rows.filter((r) => r.tag === "a");
        assert.equal(selector, '[aria-current="true"]');
        return this.rows.filter((r) => r.getAttribute("aria-current") === "true");
      },
      querySelector(selector) { return this.querySelectorAll(selector)[0] ?? null; },
    };
    const lookup = (map, selector) => {
      assert.ok(Object.hasOwn(map, selector), `unsupported selector: ${selector}`);
      return map[selector];
    };
    const form = { elements, querySelector: (s) => lookup({ ".material-filter-controls": controls, summary }, s) };
    const shell = { isConnected: true, querySelector: (s) => lookup({ form, ".material-count": count, ".material-list-state": state, ".material-search-results": results, ".material-more": more }, s) };
    const main = {
      set innerHTML(html) {
        this.html = html;
        elements.q = focusable({ name: "q", value: unescapeHtml(html.match(/<input type="search"[^>]*value="([^"]*)"/)[1]) });
      },
      querySelector: (s) => lookup({ ".materials-shell": shell }, s),
    };
    screen = { main, shell, form, controls, results, more, count, state, summary };
    return screen;
  }
  // The page as rendered now, with each container's current markup in place.
  function page() {
    const parts = [
      ['<div class="material-filter-controls"></div>', `<div class="material-filter-controls">${screen.controls.html}</div>`],
      ['<div class="material-list-state"></div>', `<div class="material-list-state">${screen.state.innerHTML ?? ""}</div>`],
      ['<div class="material-search-results"></div>', `<div class="material-search-results">${screen.results.html ?? ""}</div>`],
      ['<button type="button" class="material-more" hidden>',
        `<button type="button" class="material-more"${(screen.more.hidden ?? true) ? " hidden" : ""}${screen.more.disabled ? " disabled" : ""}>`],
    ];
    return parts.reduce((html, [from, to]) => {
      assert.ok(html.includes(from), `rendered page lost ${from}`);
      return html.replace(from, () => to);
    }, screen.main.html);
  }
  // Tab stops in document order: links with href, and controls not hidden or disabled.
  function tabStops() {
    const seen = new Map();
    return [...page().matchAll(/<(a|button|input|select|summary)\b([^>]*)>/g)].flatMap(([, tag, raw]) => {
      const attrs = new Map([...raw.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map((m) => [m[1], unescapeHtml(m[2] ?? "")]));
      if ((tag === "a" && !attrs.has("href")) || attrs.has("hidden") || attrs.has("disabled")) return [];
      if (tag === "input") return [{ label: "search", node: screen.form.elements.q }];
      if (tag === "summary") return [{ label: "Filters", node: screen.summary }];
      if (tag === "select") return [{ label: `select:${attrs.get("name")}`, node: screen.form.elements[attrs.get("name")] }];
      if (attrs.get("class") === "material-more") return [{ label: "Load more", node: screen.more }];
      if (attrs.get("class") === "material-row") {
        return [{ label: `row:${attrs.get("data-id")}`, node: screen.results.rows.find((r) => r.dataset.id === attrs.get("data-id")) }];
      }
      const section = new URLSearchParams(attrs.get("href")?.split("?")[1]).get("section");
      const label = section ? `section:${section}` : tag === "button" ? `button:${attrs.get("data-action")}` : `link:${attrs.get("href")}`;
      // Repeated links (Sources in the navigation and the notice) stay distinct stops.
      const key = `${label}#${seen.set(label, (seen.get(label) ?? 0) + 1).get(label)}`;
      if (!stubs.has(key)) stubs.set(key, focusable({ label }));
      return [{ label, node: stubs.get(key) }];
    });
  }
  return {
    history, location, requests, scrolls,
    get screen() { return screen; },
    get active() { return document.activeElement; },
    stops: () => tabStops().map((s) => s.label),
    async load() { const next = mount(); await loadSearch(next.main, () => next.shell.isConnected); return next; },
    scroll(top) { window.scrollY = top; for (const listener of listeners) listener(); },
    async reload() { window.scrollY = 0; return this.load(); },
    open(row) {
      screen.results.onclick({ target: row });
      history.pushState(null, "", row.getAttribute("href"));
      screen.shell.isConnected = false;
      window.scrollY = 0;
    },
    // Tab moves to the next stop after the focused one; from the body it starts at the first.
    tab(times = 1) {
      return Array.from({ length: times }, () => {
        const stops = tabStops(), next = stops[stops.findIndex((s) => s.node === document.activeElement) + 1];
        assert.ok(next, "Tab moved past the last stop");
        next.node.focus();
        return next.label;
      });
    },
    // A select changed with the arrow keys fires change on the filter controls.
    choose(label) {
      const select = document.activeElement;
      assert.ok(screen.controls.contains(select), "a filter select must have focus");
      select.value = select.options.find((o) => o.label.startsWith(`${label} (`)).value;
      return screen.controls.onchange();
    },
    // Enter submits the search form, activates a link (click, then follow) or presses a button.
    enter() {
      const node = document.activeElement;
      if (node === screen.form.elements.q) return screen.form.onsubmit({ preventDefault() {} });
      if (node === screen.more) return screen.more.onclick();
      if (screen.results.rows.includes(node)) return this.open(node);
      const action = node?.label?.match(/^button:(.+)$/)?.[1];
      assert.ok(action, `Enter has no action on ${node?.label}`);
      return screen.state.onclick({ target: { closest(selector) { assert.equal(selector, "[data-action]"); return { dataset: { action } }; } } });
    },
  };
}

const currentIds = (screen) => screen.results.querySelectorAll('[aria-current="true"]').map((r) => r.dataset.id);
const assertView = (browser, expected) => {
  assert.deepEqual(restoredView(browser.location.hash, browser.history.state), expected);
  for (const key of ["q", "repository", "state", "type"]) assert.equal(browser.screen.form.elements[key].value, expected[key]);
  assert.equal(browser.screen.results.rows.length, expected.loaded);
  assert.deepEqual(currentIds(browser.screen), [expected.selected]);
  assert.equal(browser.active?.dataset.id, expected.selected, "focus returns to the restored selected row");
};

test("filtered search, Load more, open, Back, Reload and Forward retain the same view", async (t) => {
  const browser = searchBrowser(t), view = journeyView();
  browser.history.replaceState(null, "", "#/");
  browser.history.pushState(null, "", "#/library?view=search");
  await browser.load();
  browser.screen.form.elements.q.value = view.q;
  browser.screen.form.elements.q.oninput();
  assert.equal(restoredView(browser.location.hash, browser.history.state).q, view.q, "typing is saved before the debounce fires");
  await browser.screen.form.onsubmit({ preventDefault() {} });
  assert.equal(restoredView(browser.location.hash, browser.history.state).q, view.q);
  for (const key of ["repository", "state", "type"]) browser.screen.form.elements[key].value = view[key];
  await browser.screen.controls.onchange();
  assert.equal(browser.screen.results.rows.length, 50);
  await browser.screen.more.onclick();
  assert.equal(browser.screen.results.rows.length, 100);
  const row = browser.screen.results.rows[87];
  browser.scroll(1876);
  browser.open(row);
  assert.equal(browser.history.entries.length, 3, "search edits replace the current entry");
  assert.equal(browser.location.hash, row.getAttribute("href"));
  const expected = { ...view, selected: row.dataset.id, loaded: 100, scrollY: 1876 };
  browser.history.back();
  await browser.load();
  assertView(browser, expected);
  assert.deepEqual(browser.scrolls.at(-1), { top: 1876, behavior: "instant", rows: 100 });
  await browser.reload();
  assertView(browser, expected);
  browser.history.back();
  browser.history.forward();
  await browser.load();
  assertView(browser, expected);
  browser.history.forward();
  assert.equal(browser.location.hash, row.getAttribute("href"));
  browser.history.back();
  await browser.load();
  assertView(browser, expected);
  browser.scroll(2012);
  await browser.reload();
  assertView(browser, { ...expected, scrollY: 2012 });
});

test("restoring over 100 rows fetches consecutive bounded pages with every filter", async (t) => {
  const browser = searchBrowser(t), view = journeyView();
  const selected = payloads.journey_pages.find((p) => p.view_state.offset === 100).rows[22].id;
  rememberView(browser.history, browser.location, { ...view, selected, loaded: 123 }, 0);
  await browser.load();
  assertView(browser, { ...view, selected, loaded: 123, scrollY: 0 });
  assert.deepEqual(browser.requests, [
    { ...view, offset: "0", limit: "100", selected },
    { ...view, offset: "100", limit: "23", selected },
  ]);
  assert.deepEqual(browser.scrolls, [{ top: 0, behavior: "instant", rows: 123 }]);
  assert.equal(new Set(browser.screen.results.rows.map((r) => r.dataset.id)).size, 123);
});

test("a selected row without a saved offset scrolls into place after all pages load", async (t) => {
  const browser = searchBrowser(t), view = journeyView();
  const selected = payloads.journey_pages.find((p) => p.view_state.offset === 100).rows[34].id;
  rememberView(browser.history, browser.location, { ...view, selected, loaded: 135 }, null);
  await browser.load();
  assert.deepEqual(currentIds(browser.screen), [selected]);
  assert.deepEqual(browser.scrolls, [{ id: selected, block: "center", rows: 135 }]);
});

test("a missing selected id and an unknown filter keep the saved query and filters", async (t) => {
  const browser = searchBrowser(t), view = journeyView();
  rememberView(browser.history, browser.location, { ...view, selected: "missing-id", loaded: 100 }, null);
  await browser.load();
  assert.deepEqual(currentIds(browser.screen), []);
  assert.equal(browser.screen.results.rows.length, 100);
  assert.deepEqual(browser.scrolls, []);
  const unknown = { ...view, state: "unknown state", selected: payloads.journey_pages[0].rows[0].id, loaded: 100 };
  rememberView(browser.history, browser.location, unknown, null);
  await browser.load();
  assert.deepEqual(restoredView(browser.location.hash, browser.history.state), { ...unknown, loaded: 0, scrollY: 0 });
  for (const key of ["q", "repository", "state", "type"]) assert.equal(browser.screen.form.elements[key].value, unknown[key]);
  assert.deepEqual(currentIds(browser.screen), []);
  assert.match(browser.screen.controls.html, /value="unknown state" selected>Unknown state \(0\)/);
  assert.match(browser.screen.state.innerHTML, /No matches/);
});

test("a shortened result set stops restoration at the available rows", async (t) => {
  const browser = searchBrowser(t), view = journeyView();
  rememberView(browser.history, browser.location, { ...view, selected: "gone", loaded: 200 }, 500);
  await browser.load();
  assert.equal(browser.screen.results.rows.length, 135);
  assert.equal(browser.requests.length, 2);
  assert.deepEqual(browser.requests.map(({ offset, limit }) => [offset, limit]), [["0", "100"], ["100", "100"]]);
  assert.equal(browser.screen.more.hidden, true);
  assert.deepEqual(currentIds(browser.screen), []);
});

test("the current search result uses the established selected row background", () => {
  const css = readFileSync(new URL("../agentos/web/work-materials.css", import.meta.url), "utf8");
  assert.match(css, /\.material-row\[aria-pressed="true"\], \.material-row\[aria-current="true"\] \{ background: #eaeae7; \}/);
});

const navStops = () => [...libraryNavigation("search").matchAll(/href="([^"]+)"/g)].map((m) => `link:${unescapeHtml(m[1])}`);
// Expected stops for a page, from payload data: openable rows, then their section links.
const rowStops = (payload) => {
  const byId = new Map(payload.rows.map((r) => [r.id, r]));
  return ["Work", "Builds", "Library"].flatMap((g) => payload.groups[g].map((id) => byId.get(id))).flatMap((row) => [
    ...(["revoked", "unavailable"].includes(row.freshness) ? [] : [`row:${row.id}`]),
    ...row.sections.map((s) => `section:${s.id}`),
  ]);
};
const FILTER_STOPS = ["search", "Filters", "select:repository", "select:state", "select:type"];

test("keyboard alone searches, filters, reaches each openable row and Load more in order, and selects on Enter", async (t) => {
  const browser = searchBrowser(t), [first, second] = payloads.keyboard_pages, q = first.view_state.q;
  for (const freshness of ["stale", "unavailable", "revoked"]) assert.ok(first.rows.some((r) => r.freshness === freshness), freshness);
  await browser.load();
  assert.deepEqual(browser.tab(navStops().length + 1), [...navStops(), "search"]);
  browser.active.value = q;
  await browser.enter();
  assert.deepEqual(browser.requests.at(-1), { q, offset: "0", limit: "50" }, "Enter in the search box searches");
  assert.equal(browser.active, browser.screen.form.elements.q);
  assert.deepEqual(browser.tab(4), FILTER_STOPS.slice(1));
  await browser.choose("Document");
  assert.deepEqual(browser.requests.at(-1), { q, type: "document", offset: "0", limit: "50" }, "the product label sends the raw value");
  assert.equal(browser.active, browser.screen.form.elements.type, "the re-rendered select keeps focus");
  const notice = ["button:retry", "link:#/library?view=sources"];
  const expected = [...notice, ...rowStops(first), "Load more"];
  assert.deepEqual(browser.tab(expected.length), expected);
  const skipped = first.rows.filter((r) => ["revoked", "unavailable"].includes(r.freshness)).map((r) => `row:${r.id}`);
  assert.ok(skipped.length > 1 && skipped.every((label) => !expected.includes(label)));
  await browser.enter();
  assert.deepEqual(browser.requests.at(-1), { q, type: "document", offset: "50", limit: "50" });
  assert.equal(browser.screen.results.rows.length, 100);
  const firstNew = rowStops(second)[0];
  assert.equal(`row:${browser.active.dataset.id}`, firstNew, "Load more moves focus to the first new row");
  assert.deepEqual(browser.tab(2), rowStops(second).slice(1, 3));
  browser.screen.results.rows.find((r) => `row:${r.dataset.id}` === firstNew).focus();
  const row = browser.active;
  browser.enter();
  assert.equal(browser.location.hash, row.getAttribute("href"), "Enter opens the row");
  browser.history.back();
  await browser.load();
  assertView(browser, { q, repository: "", state: "", type: "document", selected: row.dataset.id, loaded: 100, scrollY: 0 });
  await browser.reload();
  assertView(browser, { q, repository: "", state: "", type: "document", selected: row.dataset.id, loaded: 100, scrollY: 0 });
});

test("Clear filters returns focus to the search box", async (t) => {
  const browser = searchBrowser(t);
  rememberView(browser.history, browser.location, { ...journeyView(), state: "unknown state", selected: "", loaded: 100 }, null);
  await browser.load();
  assert.equal(browser.active, null, "nothing to restore leaves focus alone");
  const stops = [...navStops(), ...FILTER_STOPS, "button:clear"];
  assert.deepEqual(browser.tab(stops.length), stops);
  assert.throws(() => browser.tab(), /past the last stop/, "Load more is hidden when nothing is left");
  await browser.enter();
  assert.equal(browser.active, browser.screen.form.elements.q);
  assert.deepEqual(browser.requests.at(-1), { offset: "0", limit: "50" });
  for (const key of ["q", "repository", "state", "type"]) assert.equal(browser.screen.form.elements[key].value, "");
  assert.ok(browser.screen.results.rows.length > 0);
});

test("rows and filter options show product labels while option values stay raw", () => {
  const rows = Object.values(groupsOf(searchResults(payloads.common))).flatMap(rowsOf);
  for (const [index, row] of rows.entries()) {
    const source = payloads.common.rows.find((r) => row.html.includes(`data-id="${r.id}"`));
    assert.ok(source, `row ${index}`);
    assert.equal(row.facts, `${source.repository.root} · ${PRODUCT_LABELS[source.state]} · ${PRODUCT_LABELS[source.type]}`);
    assert.match(row.html, new RegExp(`<span class="material-row-meta"><span>${PRODUCT_LABELS[source.type]}</span>`));
  }
  const raw = [["queued", "Waiting to start"], ["planning", "Getting ready"], ["ready_to_review", "Ready to review"],
    ["couldnt_finish", "Couldn’t finish"], ["NEEDS_YOU", "Needs you"], ["AWAITING_REVIEW", "Awaiting review"], ["accepted", "Accepted"]];
  const types = [["assets", "Supporting assets"], ["result", "Accepted result"], ["image", "Image"], ["knowledge", "Knowledge"],
    ["document", "Document"], ["build", "Build"], ["work", "Work"]];
  const base = payloads.known.rows[0];
  const synthetic = raw.map(([state], i) => ({ ...base, id: `${base.id}-${i}`, state, type: types[i][0] }));
  const payload = { ...payloads.known, rows: synthetic, groups: { Work: synthetic.map((r) => r.id) },
    counts: { repository: {}, state: Object.fromEntries(raw.map(([v]) => [v, 1])), type: Object.fromEntries(types.map(([v]) => [v, 2])) },
    view_state: { ...payloads.known.view_state, state: "NEEDS_YOU", type: "assets" } };
  const html = searchResults(payload), filters = searchState(payload).filters;
  for (const [i, row] of rowsOf(html).entries()) assert.equal(row.facts, `${base.repository.root} · ${raw[i][1]} · ${types[i][1]}`);
  for (const [value, label] of raw) assert.ok(filters.includes(`<option value="${value}"${value === "NEEDS_YOU" ? " selected" : ""}>${label} (1)</option>`), value);
  for (const [value, label] of types) assert.ok(filters.includes(`<option value="${value}"${value === "assets" ? " selected" : ""}>${label} (2)</option>`), value);
  const visible = (html + filters).replace(/<[^>]+>/g, " ");
  assert.doesNotMatch(visible, /\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b|_/);
  assert.doesNotMatch(visible, /mission|brain|cockpit|queue/i);
  assert.deepEqual(Object.fromEntries(new URL(searchPath(payload.view_state), "http://agentos.invalid").searchParams),
    { q: payload.view_state.q, state: "NEEDS_YOU", type: "assets", offset: String(payload.view_state.offset), limit: String(payload.view_state.limit) });
});

test("rendered fixture markup uses product words and only classes the stylesheets define", async (t) => {
  const browser = searchBrowser(t);
  await browser.load();
  const listed = Object.values(payloads).flatMap((p) => (Array.isArray(p) ? p : [p])).filter((p) => Array.isArray(p?.rows));
  assert.ok(listed.length > 15);
  const markup = [browser.screen.main.html, ...listed.flatMap((p) => {
    const { filters, notice } = searchState(p);
    return [searchResults(p), filters, notice];
  })].join("\n");
  assert.doesNotMatch(markup, /\b[A-Z][A-Z0-9]*_[A-Z0-9_]+\b/);
  assert.doesNotMatch(markup, /mission|brain|cockpit|queue/i);
  const css = ["work.css", "work-materials.css"].map((f) => readFileSync(new URL(`../agentos/web/${f}`, import.meta.url), "utf8")).join("\n");
  const classes = new Set([...markup.matchAll(/class="([^"]+)"/g)].flatMap((m) => m[1].split(/\s+/)));
  assert.ok(classes.has("material-search-group") && classes.has("material-search-facts"));
  assert.deepEqual([...classes].filter((name) => !new RegExp(`\\.${name}(?![\\w-])`).test(css)), []);
});
