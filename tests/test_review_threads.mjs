// Run through tests.test_review_threads: every response comes from real routes.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {mountReviewThreads, renderReviewDiff, renderReviewDraft,
  renderReviewThreads, selectReviewRange} from '../agentos/web/work-review-threads.js';

assert.ok(process.env.REVIEW_PAYLOADS, 'Run python3 -m unittest tests.test_review_threads');
const payloads = JSON.parse(readFileSync(process.env.REVIEW_PAYLOADS, 'utf8'));
const decode = (value) => value.replaceAll('&quot;', '"').replaceAll('&#39;', "'")
  .replaceAll('&lt;', '<').replaceAll('&gt;', '>').replaceAll('&amp;', '&');

// A small DOM adapter: all controls and forms are parsed from the shipped markup.
class Region {
  constructor() { this.innerHTML = ''; this.textContent = ''; }
  set innerHTML(value) {
    this.html = value;
    this.forms = [...value.matchAll(/<form[^>]*data-review-draft="([^"]*)"[^>]*>(.*?)<\/form>/gs)].map((match) => {
      const form = {dataset: {reviewDraft: decode(match[1])}};
      const textarea = {value: decode(match[2].match(/<textarea[^>]*>(.*?)<\/textarea>/s)[1]),
        focus() { this.focused = true; }, closest: () => form};
      form.querySelector = (selector) => selector === 'textarea' ? textarea : null;
      form.closest = () => form;
      return form;
    });
  }
  get innerHTML() { return this.html; }
  querySelectorAll(selector) { assert.equal(selector, '[data-review-draft]'); return this.forms; }
}

function page() {
  const regions = Object.fromEntries(['review-diff', 'review-drafts', 'review-threads', 'review-status']
    .map((id) => [id, new Region()]));
  const handlers = {};
  const section = {querySelector: (selector) => regions[selector.slice(1)],
    addEventListener: (event, handler) => { handlers[event] = handler; }};
  return {regions, handlers, root: {querySelector(selector) {
    assert.equal(selector, '#build-review'); return section;
  }}};
}

function fetchQueue(steps) {
  const calls = [];
  globalThis.fetch = async (url, options = {}) => {
    const next = steps.shift();
    assert.ok(next, `Unexpected request: ${url}`);
    const call = {url, method: options.method || 'GET',
      body: options.body ? JSON.parse(options.body) : undefined, headers: options.headers};
    calls.push(call);
    assert.equal(url, `/api/v1/builds/build%2F1/${next.path}`);
    assert.equal(call.method, next.method || 'GET');
    if (call.method === 'POST') {
      assert.equal(options.headers['X-Agentos-Csrf'], 'csrf-proof');
      assert.equal(options.headers['Content-Type'], 'application/json');
    }
    return {ok: (next.status || 200) === 200, status: next.status || 200,
      json: async () => structuredClone(next.payload)};
  };
  return {calls, done: () => assert.equal(steps.length, 0, 'Every expected request was made')};
}

async function mount(saved = payloads.empty, after = [], listing = payloads.listing) {
  const fetches = fetchQueue([
    {path: 'review-threads', payload: listing},
    {path: 'review-drafts', payload: saved}, ...after,
  ]);
  const view = page();
  await mountReviewThreads(view.root, 'build/1', 'csrf-proof');
  return {...view, ...fetches};
}

function choose(view, path, line) {
  const buttons = [...view.regions['review-diff'].innerHTML.matchAll(/<button[^>]*data-review-path="([^"]*)" data-review-line="(\d+)"[^>]*>/g)];
  const match = buttons.find((button) => decode(button[1]) === path && Number(button[2]) === line);
  assert.ok(match, `Native line button for ${path}:${line}`);
  const button = {dataset: {reviewPath: decode(match[1]), reviewLine: match[2]}};
  view.handlers.click({target: {closest: (selector) => selector === '[data-review-line]' ? button : null}});
}

function type(view, body) {
  const form = view.regions['review-drafts'].forms[0];
  assert.ok(form, 'Draft form exists');
  const textarea = form.querySelector('textarea');
  textarea.value = body;
  view.handlers.input({target: textarea});
}

async function submit(view, action) {
  let prevented = false;
  await view.handlers.submit({target: view.regions['review-drafts'].forms[0],
    submitter: {value: action}, preventDefault() { prevented = true; }});
  assert.ok(prevented);
}

test('selection: one native button per head line and a start/end opens a named draft', async () => {
  const view = await mount();
  const expected = payloads.listing.diff.files.flatMap((file) => file.hunks.flatMap((hunk) =>
    hunk.lines.filter((line) => line.head !== null).map((line) => `${file.path}:${line.head}`)));
  const buttons = [...view.regions['review-diff'].innerHTML.matchAll(/<button[^>]*data-review-path="([^"]*)" data-review-line="(\d+)"/g)];
  assert.deepEqual(buttons.map((match) => `${decode(match[1])}:${match[2]}`), expected);
  assert.equal(view.regions['review-drafts'].forms.length, 0);
  choose(view, 'app.py', 4);
  assert.equal(view.regions['review-drafts'].forms.length, 0);
  assert.match(view.regions['review-status'].textContent, /Choose an end line/);
  choose(view, 'app.py', 5);
  assert.match(view.regions['review-drafts'].innerHTML, /Draft for app.py:4–5/);
  assert.equal(view.regions['review-drafts'].forms.length, 1);
  assert.equal((view.regions['review-diff'].innerHTML.match(/aria-pressed="true"/g) || []).length, 2);
  assert.ok(view.regions['review-drafts'].forms[0].querySelector('textarea').focused);
  assert.deepEqual(selectReviewRange({path: 'app.py', start: 5, end: null}, 'app.py', 4),
    {path: 'app.py', start: 4, end: 5});
  assert.deepEqual(selectReviewRange({path: 'other.py', start: 5, end: null}, 'app.py', 4),
    {path: 'app.py', start: 4, end: null});
  view.done();
});

test('save sends the path, range and body; a fresh mount restores the server draft', async () => {
  const view = await mount(payloads.empty, [
    {path: 'review-drafts', method: 'POST', payload: payloads.saved},
  ]);
  choose(view, 'app.py', 4);
  choose(view, 'app.py', 5);
  type(view, payloads.saved.body);
  await submit(view, 'save');
  assert.deepEqual(view.calls[2].body,
    {path: 'app.py', start: 4, end: 5, body: payloads.saved.body});
  assert.match(view.regions['review-drafts'].innerHTML, /Draft saved on the server/);
  view.done();
  const reloaded = await mount(payloads.restored);
  const form = reloaded.regions['review-drafts'].forms[0];
  assert.equal(form.querySelector('textarea').value, payloads.saved.body);
  assert.deepEqual(JSON.parse(form.dataset.reviewDraft), ['app.py', 4, 5]);
  assert.match(reloaded.regions['review-drafts'].innerHTML, /Draft for app.py:4–5/);
  reloaded.done();
});

test('post submits a saved draft and renders the returned thread path, range and body', async () => {
  const view = await mount(payloads.restored, [
    {path: `review-drafts/${payloads.saved.draft}/submit`, method: 'POST', payload: payloads.posted},
  ]);
  await submit(view, 'post');
  assert.deepEqual(view.calls[2].body, {});
  assert.match(view.regions['review-threads'].innerHTML, /app.py:4–5/);
  assert.ok(view.regions['review-threads'].innerHTML.includes(payloads.posted.body));
  assert.equal(view.regions['review-drafts'].forms.length, 0);
  view.done();
});

test('post saves edits before submitting the saved draft', async () => {
  const view = await mount(payloads.restored, [
    {path: 'review-drafts', method: 'POST', payload: payloads.saved},
    {path: `review-drafts/${payloads.saved.draft}/submit`, method: 'POST', payload: payloads.posted},
  ]);
  type(view, payloads.saved.body);
  await submit(view, 'post');
  assert.equal(view.calls[2].body.body, payloads.saved.body);
  assert.equal(view.calls.length, 4);
  view.done();
});

for (const name of ['outside', 'forbidden']) {
  for (const action of ['save', 'post']) {
    test(`${action} keeps the typed body on named ${payloads[name][1].error} refusal`, async () => {
      const [status, payload] = payloads[name];
      const after = action === 'save'
        ? [{path: 'review-drafts', method: 'POST', status, payload}]
        : [{path: 'review-drafts', method: 'POST', payload: payloads.saved},
          {path: `review-drafts/${payloads.saved.draft}/submit`, method: 'POST', status, payload}];
      const view = await mount(payloads.empty, after);
      choose(view, 'app.py', 4);
      choose(view, 'app.py', 5);
      type(view, payloads.saved.body);
      await submit(view, action);
      assert.ok(view.regions['review-drafts'].innerHTML.includes(payload.error));
      assert.equal(view.regions['review-drafts'].forms[0].querySelector('textarea').value, payloads.saved.body);
      assert.equal(view.regions['review-threads'].innerHTML, '');
      assert.match(view.regions['review-status'].textContent,
        name === 'outside' ? /outside the candidate file/ : /Only the owner/);
      view.done();
    });
  }
}

test('unreadable diff shows review.diff_unavailable instead of an empty change', () => {
  const markup = renderReviewDiff({files: [], truncated: false, error: 'review.diff_unavailable'});
  assert.match(markup, /Could not read the candidate diff \(review.diff_unavailable\)/);
  assert.ok(!markup.includes('The candidate changes no files.'));
  assert.match(renderReviewDiff({files: [], truncated: false}), /The candidate changes no files/);
  assert.match(renderReviewDiff({...payloads.listing.diff, truncated: true}), /Only part/);
});

test('markup escapes candidate paths, code and comment bodies', () => {
  const row = {path: '<bad>".py', start: 1, end: 2, body: '<script>&"'};
  for (const markup of [renderReviewDraft(row), renderReviewThreads([row]), renderReviewDiff({
    files: [{path: row.path, hunks: [{header: '<hunk>', lines: [{kind: 'added', head: 1, text: row.body}]}]}],
    truncated: false,
  })]) {
    assert.ok(!markup.includes('<script>'));
    assert.ok(!markup.includes('<bad>'));
    assert.ok(markup.includes('&lt;'));
  }
});

test('reload restores only drafts for the candidate head', async () => {
  const view = await mount({drafts: [...payloads.restored.drafts, {...payloads.saved, head: 'older', body: 'old draft'}]});
  assert.equal(view.regions['review-drafts'].forms.length, 1);
  assert.ok(!view.regions['review-drafts'].innerHTML.includes('old draft'));
  view.done();
});

// Thread rows and their mark controls, parsed from the shipped markup.
function threadRows(markup) {
  return Object.fromEntries(markup.split('<article').slice(1)
    .map((article) => [decode(article.match(/data-review-thread="([^"]*)"/)[1]), article]));
}
const stateLabel = (article) => article.match(/<strong class="review-thread-state">([^<]*)<\/strong>/)[1];
const markButton = (article) => article.match(/<button[^>]*data-review-mark="(\w+)"[^>]*>([^<]*)<\/button>/);
const byState = (listing, state) => listing.threads.find((row) => row.state === state);
const LABELS = {open: 'Open', outdated: 'Outdated', addressed: 'Addressed', resolved: 'Resolved'};

async function markThread(view, thread) {
  const [tag, mark] = markButton(threadRows(view.regions['review-threads'].innerHTML)[thread]);
  assert.ok(!tag.includes(' disabled'));
  const button = {dataset: {reviewThread: thread, reviewMark: mark}};
  await view.handlers.click({target: {closest: (selector) => selector === '[data-review-mark]' ? button : null}});
}

function assertControls(listing) {
  const rows = threadRows(renderReviewThreads(listing.threads));
  for (const row of listing.threads) {
    const article = rows[row.thread];
    assert.equal(stateLabel(article), LABELS[row.state]);
    assert.deepEqual(markButton(article).slice(1),
      row.state === 'resolved' ? ['reopened', 'Reopen'] : ['resolved', 'Resolve']);
    assert.equal(row.checked_at_head, listing.head);
    assert.ok(decode(article).includes(row.body));
    assert.equal(article.includes('Edit since the comment'), Boolean(row.edit));
    if (row.edit) assert.ok(decode(article).includes(row.edit));
  }
  return rows;
}

test('threads: one real listing shows each state, its edit and the checks for exactly its head, escaped', () => {
  const listing = payloads.threads;
  assert.deepEqual(listing.threads.map((row) => row.state).sort(), ['open', 'outdated', 'resolved']);
  const rows = assertControls(listing);
  for (const row of listing.threads) {
    const article = rows[row.thread];
    assert.equal(row.checks_status, 'fresh');
    assert.ok(article.includes(`Checks at ${listing.head.slice(0, 12)}`));
    assert.ok(decode(article).includes(row.checks[0].summary));
    assert.ok(!/<(a|named|ok)>/.test(article), 'body, edit and check text are escaped');
  }
  assert.equal(byState(listing, 'open').edit, null);
  assert.ok(byState(listing, 'outdated').edit.includes('+    return 4  # <named> & "x"'));
  assert.ok(byState(listing, 'resolved').edit);
  assert.ok(rows[byState(listing, 'open').thread].includes('keep &lt;a&gt; &amp; &quot;1&quot;'));
  assert.ok(rows[byState(listing, 'outdated').thread].includes('# &lt;named&gt; &amp; &quot;x&quot;'));
  assert.ok(rows[byState(listing, 'resolved').thread].includes('unit &lt;ok&gt; &amp; &quot;1&quot;'));
});

test('threads: a head with no checks says so, and addressed threads offer Resolve', () => {
  const listing = payloads.unchecked;
  assert.deepEqual(listing.threads.map((row) => row.state).sort(), ['addressed', 'outdated', 'resolved']);
  const rows = assertControls(listing);
  for (const row of listing.threads) {
    assert.deepEqual([row.checks, row.checks_status], [[], 'missing']);
    assert.ok(rows[row.thread].includes(`No checks ran at ${listing.head.slice(0, 12)}.`));
    assert.ok(!rows[row.thread].includes('Checks at'));
  }
});

test('an outdated thread shows the visible label Outdated and a Resolve control that is not hidden', () => {
  const markup = renderReviewThreads([byState(payloads.threads, 'outdated')]);
  assert.equal(stateLabel(markup), 'Outdated');
  assert.deepEqual(markButton(markup).slice(1), ['resolved', 'Resolve']);
  assert.ok(!/\b(hidden|disabled)\b|aria-hidden/.test(markup));
});

test('resolve and reopen post state and head with CSRF, reload the listing and redraw', async () => {
  const {thread} = byState(payloads.threads, 'outdated');
  const path = `review-threads/${thread}/mark`;
  const view = await mount(payloads.empty, [
    {path, method: 'POST', payload: payloads.resolve}, {path: 'review-threads', payload: payloads.resolved},
    {path, method: 'POST', payload: payloads.reopen}, {path: 'review-threads', payload: payloads.reopened},
  ], payloads.threads);
  for (const [index, state, label] of [[2, 'resolved', 'Resolved'], [4, 'reopened', 'Outdated']]) {
    await markThread(view, thread);
    assert.deepEqual(view.calls[index].body, {state, head: payloads.threads.head});
    assert.equal(view.calls[index].headers['X-Agentos-Csrf'], 'csrf-proof');
    assert.equal(view.calls[index + 1].method, 'GET');
    assert.equal(stateLabel(threadRows(view.regions['review-threads'].innerHTML)[thread]), label);
    assert.match(view.regions['review-status'].textContent, new RegExp(`is ${label}\\.$`));
  }
  assert.deepEqual([payloads.resolve.event, payloads.reopen.event], ['resolved', 'reopened']);
  view.done();
});

for (const [name, code] of [['denied', 403], ['stale', 409]]) {
  test(`a mark refused with ${payloads[name][1].error} leaves the thread row unchanged and names it`, async () => {
    const [status, payload] = payloads[name];
    assert.equal(status, code);
    const {thread} = byState(payloads.threads, 'open');
    const view = await mount(payloads.empty, [
      {path: `review-threads/${thread}/mark`, method: 'POST', status, payload},
    ], payloads.threads);
    const before = view.regions['review-threads'].innerHTML;
    await markThread(view, thread);
    assert.equal(view.regions['review-threads'].innerHTML, before);
    const message = view.regions['review-status'].textContent;
    assert.ok(message.endsWith(`(${payload.error})`));
    assert.match(message, name === 'denied' ? /Only the owner can resolve or reopen/ : /candidate changed/);
    view.done();
  });
}
