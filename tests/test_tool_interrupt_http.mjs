import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { loadToolInterrupts, submitToolInterrupt, toolInterruptsMarkup } from "../agentos/web/work-tool-interrupts.js";

assert.ok(process.env.TOOL_INTERRUPTS_SCREEN_PAYLOAD, "run through tests.test_tool_interrupt_http");
// The native proof provides authenticated GET / POST bodies. The socket-free
// proof uses the same host catalog and projector with a fixed review read.
const { listing, refused, approved, replayed, after, catalog } = JSON.parse(readFileSync(process.env.TOOL_INTERRUPTS_SCREEN_PAYLOAD, "utf8"));
const calls = listing.tool_interrupts;
const css = readFileSync(new URL("../agentos/web/work.css", import.meta.url), "utf8");
const clone = (value) => JSON.parse(JSON.stringify(value));
const unescape = (text) => text.replace(/&(amp|lt|gt|quot|#39);/g, (_m, name) => ({ amp: "&", lt: "<", gt: ">", quot: '"', "#39": "'" }[name]));
const rowsOf = (html) => [...html.matchAll(/<li class="notify-tier" data-interrupt-id="([^"]+)"[^>]*>(.*?)<\/li>/gs)]
  .map((m) => ({ id: m[1], html: m[2] }));
const factsOf = (row) => Object.fromEntries([...row.html.matchAll(/<div><dt>([^<]+)<\/dt><dd>([^<]*)<\/dd><\/div>/g)].map((m) => [m[1], unescape(m[2])]));
const buttonsOf = (html) => [...html.matchAll(/<button\b([^>]*)>([^<]*)<\/button>/g)];
const componentOf = (call, id) => call.review_surface.components.find((item) => item.id === id);
const oneCall = (call) => ({ tool_interrupts: [call] });

// Markup-derived DOM stand-in: native buttons expose click handlers and focus;
// replacing innerHTML disconnects the old controls, as it does in the browser.
function fakeMain() {
  const main = { html: "", buttons: [], elements: [], active: null };
  Object.defineProperty(main, "innerHTML", {
    get() { return this.html; },
    set(value) {
      this.html = value;
      this.active = null;
      this.elements = [...value.matchAll(/<(button|p)\b([^>]*)>/g)].map((match) => {
        const attrs = Object.fromEntries([...match[2].matchAll(/([\w-]+)="([^"]*)"/g)].map((item) => [item[1], item[2]]));
        return {
          tag: match[1], id: attrs.id, attrs,
          dataset: { action: attrs["data-action"], call: attrs["data-call"] },
          disabled: /\sdisabled\b/.test(match[2]),
          addEventListener(type, handler) { assert.equal(type, "click"); this.handler = handler; },
          focus() { main.active = this; },
        };
      });
      this.buttons = this.elements.filter((item) => item.tag === "button");
    },
  });
  main.querySelector = (selector) => main.elements.find((item) => item.id === selector.slice(1));
  main.querySelectorAll = (selector) => {
    assert.equal(selector, "[data-action]");
    return main.buttons.filter((item) => item.dataset.action);
  };
  main.findButton = (action, index) => {
    const found = main.buttons.find((item) => item.dataset.action === action && item.dataset.call === String(index));
    assert.ok(found, `${action} button for row ${index}`);
    return found;
  };
  main.click = (action, index) => {
    const button = main.findButton(action, index);
    return button.handler({ currentTarget: button });
  };
  main.retry = () => main.querySelector("#retry-tool-interrupts").handler();
  return main;
}

const response = (status, body) => ({ ok: status < 400, status, json: async () => body });
function stubFetch(responses) {
  const sent = [];
  globalThis.fetch = async (path, init = {}) => {
    sent.push({ path, init });
    const next = responses.shift();
    assert.ok(next, `unexpected request ${path}`);
    if (next instanceof Error) throw next;
    if (typeof next === "function") return next();
    return response(next.status, next.body);
  };
  return sent;
}
const posts = (sent) => sent.filter((item) => item.init.method === "POST");
const bodyOf = (item) => JSON.parse(item.init.body);
const assertFocusedResult = (main, role = "status") => {
  assert.equal(main.active?.id, "tool-interrupt-result");
  assert.equal(main.active.attrs.role, role);
  assert.equal(main.active.attrs.tabindex, "-1");
};

test("the host catalog renders native controls, accessible labels and all bound review facts", () => {
  assert.equal(calls.length, 2);
  assert.deepEqual(catalog.map((item) => item.id), ["details", "arguments", "approve", "reject", "cancel"]);
  const rows = rowsOf(toolInterruptsMarkup(listing));
  assert.deepEqual(rows.map((row) => row.id), calls.map((call) => call.interrupt_id));
  calls.forEach((call, index) => {
    const facts = factsOf(rows[index]);
    assert.deepEqual(facts, {
      Digest: call.digest, Status: "Held",
      Expires: new Date(call.expires_at * 1000).toISOString().replace(/\.\d{3}Z$/, "Z"),
      Arguments: JSON.stringify(call.arguments),
    });
    assert.ok(rows[index].html.includes(`<strong>${call.operation}</strong>`));
    for (const spec of catalog) {
      const component = componentOf(call, spec.id);
      for (const key of ["type", "role", "accessible_label", "meaning"]) assert.equal(component[key], spec[key]);
      assert.ok(rows[index].html.includes(`aria-label="${spec.accessible_label}"`));
      if (spec.type !== "button") assert.ok(rows[index].html.includes(`role="${spec.role}"`));
    }
    const buttons = buttonsOf(rows[index].html);
    assert.equal(buttons.length, 3);
    for (const [_, attrs] of buttons) {
      assert.match(attrs, /type="button"/);
      assert.doesNotMatch(attrs, /tabindex|role=|on\w+=/);
    }
  });
});

test("surface component values are used and all untrusted text is escaped", () => {
  const call = clone(calls[0]);
  const hostile = '<img src=x onerror="oops"> & \'text\'';
  componentOf(call, "details").value = { operation: hostile, digest: hostile, expires_at: null, status: hostile };
  componentOf(call, "arguments").value = { nested: [hostile] };
  call.operation = "RAW VALUE MUST NOT OVERRIDE SURFACE";
  const html = toolInterruptsMarkup(oneCall(call), { feedback: { text: hostile, refused: true } });
  assert.doesNotMatch(html, /<img|RAW VALUE|<script/);
  assert.match(html, /&lt;img src=x onerror=&quot;oops&quot;&gt; &amp; &#39;text&#39;/);
  const facts = factsOf(rowsOf(html)[0]);
  assert.equal(facts.Digest, hostile);
  assert.equal(facts.Arguments, JSON.stringify({ nested: [hostile] }));
  assert.equal(facts.Expires, "Not reported");
  const normal = toolInterruptsMarkup(listing);
  assert.doesNotMatch(normal, /<b>|Ship & /);
  assert.match(normal, /&lt;b&gt;Ship &amp; \\&quot;go\\&quot;&lt;\/b&gt;/);
});

test("missing and unsupported surfaces have no synthesized legacy controls", () => {
  for (const surface of [undefined, null, {}, { ...calls[0].review_surface, protocol: "future" },
    { ...calls[0].review_surface, surface_id: "other" }, { ...calls[0].review_surface, interrupt_id: "other" },
    { ...calls[0].review_surface, components: null }, { ...calls[0].review_surface, actions: null }]) {
    const html = toolInterruptsMarkup(oneCall({ ...calls[0], review_surface: surface }));
    assert.match(html, /Review surface unavailable/);
    assert.doesNotMatch(html, /<button|data-answer|data-action/);
  }
});

test("only catalog components with matching metadata and offered bound messages become controls", () => {
  for (const patch of [{ id: "execute" }, { id: "__proto__" }, { type: "html" }, { role: "link" },
    { accessible_label: '<img src=x>' }, { message: { ...componentOf(calls[0], "approve").message, protocol: "future" } },
    { message: { ...componentOf(calls[0], "approve").message, interrupt_id: "other" } },
    { message: { ...componentOf(calls[0], "approve").message, action_id: "cancel" } },
    { message: { ...componentOf(calls[0], "approve").message, binding_token: "different" } }]) {
    const call = clone(calls[0]);
    call.review_surface.components = [{ ...componentOf(call, "approve"), ...patch }, null, { id: "script", type: "html", value: "<script>oops</script>" }];
    const html = toolInterruptsMarkup(oneCall(call));
    assert.doesNotMatch(html, /<button|<script|<img/);
  }
  const call = clone(calls[0]);
  call.review_surface.actions = ["cancel"];
  assert.deepEqual(buttonsOf(toolInterruptsMarkup(oneCall(call))).map((item) => item[2]), ["Cancel"]);
  call.review_surface.components = call.review_surface.components.filter((item) => item.type !== "button");
  assert.doesNotMatch(toolInterruptsMarkup(oneCall(call)), /<button/);
  const approvedCall = after.tool_interrupts.find((item) => item.interrupt_id === approved.interrupt_id);
  assert.deepEqual(buttonsOf(toolInterruptsMarkup(oneCall(approvedCall))).map((item) => item[2]), ["Reject", "Cancel"]);
  const paused = clone(approvedCall);
  componentOf(paused, "details").value.status = "paused";
  assert.equal(factsOf(rowsOf(toolInterruptsMarkup(oneCall(paused)))[0]).Status, "Paused");
});

test("markup uses shared styles and announces results without changing the normal tab order", () => {
  const html = toolInterruptsMarkup(listing, { feedback: { text: "Refused.", refused: true }, pending: new Set([calls[0].interrupt_id]) })
    + toolInterruptsMarkup({ tool_interrupts: [] }, { feedback: { text: "Recorded." } });
  assert.doesNotMatch(html, /\sstyle=/);
  const classes = new Set([...html.matchAll(/class="([^"]+)"/g)].flatMap((m) => m[1].split(/\s+/)));
  for (const name of classes) assert.ok(css.includes(`.${name}`), `.${name} is not a work.css class`);
  assert.match(html, /class="notify-refusal" role="alert" tabindex="-1"/);
  assert.match(html, /class="notify-quiet-status" role="status" tabindex="-1"/);
});

test("empty and failed listings give clear states and a working native retry button", async () => {
  stubFetch([{ status: 200, body: { tool_interrupts: [] } }]);
  const empty = fakeMain();
  await loadToolInterrupts(empty, () => true);
  assert.match(empty.innerHTML, /No tool calls are waiting/);
  assert.doesNotMatch(empty.innerHTML, /<button/);
  for (const failure of [{ status: 500, body: {} }, new Error("offline")]) {
    const sent = stubFetch([failure, { status: 200, body: listing }]);
    const main = fakeMain();
    await loadToolInterrupts(main, () => true);
    assert.match(main.innerHTML, /role="alert"/);
    assert.match(main.innerHTML, /Held calls could not be loaded/);
    assert.match(main.innerHTML, /<button type="button" id="retry-tool-interrupts">Try again<\/button>/);
    await main.retry();
    assert.deepEqual(sent.map((item) => item.path), ["/api/v1/tool-interrupts", "/api/v1/tool-interrupts"]);
    assert.equal(rowsOf(main.innerHTML).length, calls.length);
  }
});

for (const [action, status] of [["approve", "approved"], ["reject", "rejected"], ["cancel", "cancelled"]]) {
  test(`${action} sends exactly the offered message with CSRF, refreshes the surface and focuses the announced result`, async () => {
    const index = calls.findIndex((item) => item.interrupt_id === approved.interrupt_id);
    const call = calls[index];
    const refreshed = action === "approve" ? after : { tool_interrupts: [] };
    const sent = stubFetch([{ status: 200, body: listing }, { status: 200, body: { ...approved, status } }, { status: 200, body: refreshed }]);
    const main = fakeMain();
    const announced = [];
    await loadToolInterrupts(main, () => true, { csrf: () => "token-1", announce: (text) => announced.push(text) });
    await main.click(action, index);
    const [post] = posts(sent);
    assert.equal(posts(sent).length, 1);
    assert.equal(post.path, `/api/v1/tool-interrupts/${encodeURIComponent(call.interrupt_id)}/submit`);
    assert.equal(post.init.headers["X-Agentos-Csrf"], "token-1");
    assert.equal(post.init.headers["Content-Type"], "application/json");
    assert.deepEqual(bodyOf(post), componentOf(call, action).message);
    assert.deepEqual(sent.map((item) => item.path), ["/api/v1/tool-interrupts", post.path, "/api/v1/tool-interrupts"]);
    assert.deepEqual(rowsOf(main.innerHTML).map((row) => row.id), refreshed.tool_interrupts.map((row) => row.interrupt_id));
    assert.equal(announced.at(-1), `${call.operation}: recorded status ${status.charAt(0).toUpperCase() + status.slice(1)}.`);
    assert.ok(main.innerHTML.includes(announced.at(-1)));
    assertFocusedResult(main);
    if (action === "approve") assert.doesNotMatch(rowsOf(main.innerHTML).find((row) => row.id === call.interrupt_id).html, /data-action="approve"/);
  });
}

test("duplicate activation and competing actions for the pending call send only one message", async () => {
  let finish;
  const deferred = new Promise((resolve) => { finish = resolve; });
  const sent = stubFetch([{ status: 200, body: listing }, () => deferred, { status: 200, body: after }]);
  const main = fakeMain();
  await loadToolInterrupts(main, () => true);
  const original = main.findButton("approve", 0);
  const pending = original.handler({ currentTarget: original });
  assert.equal(posts(sent).length, 1);
  for (const action of ["approve", "reject", "cancel"]) assert.equal(main.findButton(action, 0).disabled, true);
  assert.equal(main.findButton("approve", 1).disabled, false);
  assert.match(rowsOf(main.innerHTML)[0].html, /disabled/);
  assert.match(main.innerHTML, /aria-busy="true"/);
  await original.handler({ currentTarget: original });
  await main.click("reject", 0); // Also guard synthetic activation of disabled controls.
  assert.equal(posts(sent).length, 1);
  finish(response(200, approved));
  await pending;
  assertFocusedResult(main);
  assert.equal(main.buttons.some((button) => button.disabled), false);
});

test("named binding and replay refusals stay visible, keep actions usable, and never claim success", async () => {
  assert.equal(refused.error, "review_surface.binding_mismatch");
  assert.equal(replayed.error, "review_surface.replay");
  const sent = stubFetch([{ status: 200, body: listing }, { status: 409, body: refused }, { status: 409, body: replayed }]);
  const main = fakeMain();
  const announced = [];
  await loadToolInterrupts(main, () => true, { announce: (text) => announced.push(text) });
  for (const reason of [refused.detail, replayed.detail]) {
    await main.click("approve", 0);
    assert.ok(main.innerHTML.includes(reason));
    assert.match(announced.at(-1), /Agent OS refused it/);
    assert.doesNotMatch(main.innerHTML, /recorded status/);
    assertFocusedResult(main, "alert");
    assert.equal(main.findButton("approve", 0).disabled, false);
  }
  assert.deepEqual(bodyOf(posts(sent)[0]), bodyOf(posts(sent)[1]));
  assert.equal(sent.length, 3, "refusals do not refresh or fabricate a binding");
});

test("transport, unreadable and unconfirmed responses show an announced failure with usable focus", async () => {
  for (const failure of [new Error("offline"), () => ({ ok: true, json: async () => { throw new Error("bad json"); } }), { status: 200, body: {} }]) {
    const sent = stubFetch([{ status: 200, body: listing }, failure]);
    const main = fakeMain();
    const announced = [];
    await loadToolInterrupts(main, () => true, { csrf: () => "csrf", announce: (text) => announced.push(text) });
    await main.click("cancel", 0);
    assert.match(main.innerHTML, /could not be reached or its response could not be read/);
    assert.match(announced.at(-1), /Reload to check the recorded state/);
    assert.equal(sent.length, 2);
    assertFocusedResult(main, "alert");
    assert.equal(main.findButton("cancel", 0).disabled, false);
  }
});

test("a successful answer survives a refresh failure without exposing the stale binding", async () => {
  stubFetch([{ status: 200, body: clone(listing) }, { status: 200, body: approved }, new Error("offline")]);
  const main = fakeMain();
  await loadToolInterrupts(main, () => true);
  await main.click("approve", 0);
  assert.match(main.innerHTML, /recorded status Approved/);
  assert.match(main.innerHTML, /Held calls could not be refreshed/);
  assert.doesNotMatch(rowsOf(main.innerHTML)[0].html, /<button/);
  assertFocusedResult(main);
});

test("messages including host-offered echoes are sent unchanged and ids are URL encoded", async () => {
  const call = { ...calls[0], interrupt_id: "call /?\"&" };
  const message = { ...componentOf(calls[0], "approve").message, interrupt_id: call.interrupt_id, actor: "echo", digest: "echo" };
  const sent = stubFetch([{ status: 200, body: approved }]);
  await submitToolInterrupt(call, message, "token");
  assert.equal(sent[0].path, `/api/v1/tool-interrupts/${encodeURIComponent(call.interrupt_id)}/submit`);
  assert.deepEqual(bodyOf(sent[0]), message);
});

test("late listing and submission results do not replace a newly selected view or announce", async () => {
  let finish;
  const deferred = new Promise((resolve) => { finish = resolve; });
  stubFetch([() => deferred]);
  const main = fakeMain();
  let current = true;
  const loading = loadToolInterrupts(main, () => current);
  current = false;
  main.innerHTML = "Other view";
  finish(response(200, listing));
  await loading;
  assert.equal(main.innerHTML, "Other view");
  let reply;
  const pending = new Promise((resolve) => { reply = resolve; });
  const sent = stubFetch([{ status: 200, body: listing }, () => pending]);
  const announced = [];
  current = true;
  await loadToolInterrupts(main, () => current, { announce: (text) => announced.push(text) });
  const answer = main.click("approve", 0);
  current = false;
  main.innerHTML = "Other view";
  reply(response(200, approved));
  await answer;
  assert.equal(main.innerHTML, "Other view");
  assert.deepEqual(announced, []);
  assert.equal(sent.length, 2);
});
