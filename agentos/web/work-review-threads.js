// Candidate review: pure renderers plus the draft save/submit and thread mark interactions.
const esc = (value) => String(value ?? '').replace(/[&<>"']/g,
  (character) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[character]);

export function selectReviewRange(selection, path, line) {
  if (!selection || selection.path !== path || selection.end !== null) {
    return {path, start: line, end: null};
  }
  return {path, start: Math.min(selection.start, line), end: Math.max(selection.start, line)};
}

export function renderReviewDiff(diff, selection = null) {
  if (diff?.error) return `<p role="alert">Could not read the candidate diff (${esc(diff.error)}). Reload to try again.</p>`;
  if (!diff) return '<p>No candidate diff is available.</p>';
  return `${diff.truncated ? '<p role="status">Only part of the candidate diff is shown.</p>' : ''}
    <p>Choose a start line, then an end line in the same file.</p>
    ${diff.files.length ? diff.files.map((file) => `<article class="review-file"><h3>${esc(file.path)}</h3>
      ${file.hunks.length ? file.hunks.map((hunk) => `<div class="review-hunk"><pre>${esc(hunk.header)}</pre>${hunk.lines.map((line) => {
        const selected = selection?.path === file.path && line.head >= selection.start
          && line.head <= (selection.end ?? selection.start);
        return `<div class="review-line review-${esc(line.kind)}">${line.head == null
          ? '<span class="review-line-number" aria-label="Removed line">−</span>'
          : `<button type="button" class="review-line-number" data-review-path="${esc(file.path)}" data-review-line="${line.head}" aria-label="Select ${esc(file.path)} line ${line.head}" aria-pressed="${Boolean(selected)}">${line.head}</button>`}<code>${esc(({added: '+', removed: '−', context: ' '})[line.kind])}${esc(line.text)}</code></div>`;
      }).join('')}</div>`).join('') : '<p class="quiet-copy">No text hunks for this file.</p>'}</article>`).join('') : '<p>The candidate changes no files.</p>'}`;
}

const rangeName = (row) => `${row.path}:${row.start}–${row.end}`;
const draftKey = (row) => JSON.stringify([row.path, row.start, row.end]);

export function renderReviewDraft(row) {
  const key = draftKey(row);
  return `<form class="review-draft" data-review-draft="${esc(key)}" aria-label="Draft for ${esc(rangeName(row))}">
    <h3>Draft for ${esc(rangeName(row))}</h3>
    <label>Comment<textarea name="body" rows="4" maxlength="2000" required${row.pending ? ' readonly' : ''}>${esc(row.body)}</textarea></label>
    <div class="review-draft-actions"><button class="planning-action" type="submit" value="save"${row.pending ? ' disabled' : ''}>Save draft</button>
    <button class="planning-action" type="submit" value="post"${row.pending ? ' disabled' : ''}>Post comment</button></div>
    <p role="status">${esc(row.message || (row.draft ? 'Draft saved on the server.' : 'Draft has not been saved.'))}</p>
  </form>`;
}

const THREAD_STATES = {open: 'Open', outdated: 'Outdated', addressed: 'Addressed', resolved: 'Resolved'};
const threadState = (row) => THREAD_STATES[row.state] ? row.state : 'open';
const shortHead = (head) => String(head ?? '').slice(0, 12);

function checkText(check) {
  const status = check.status || ({true: 'passed', false: 'failed'})[check.passed];
  return `${check.name || 'Verification'}${status ? ` ${status}` : ''}${check.summary ? ` — ${check.summary}` : ''}`;
}

function renderThreadChecks(row) {
  if (!row.checks_status) return '';
  if (!row.checks?.length) return `<p class="review-thread-checks quiet-copy">No checks ran at ${esc(shortHead(row.checked_at_head))}.</p>`;
  return `<div class="review-thread-checks"><h4>Checks at ${esc(shortHead(row.checked_at_head))}</h4>
    <ul>${row.checks.map((check) => `<li>${esc(checkText(check))}</li>`).join('')}</ul></div>`;
}

export function renderReviewThreads(rows) {
  return rows.map((row) => {
    const state = threadState(row);
    const [mark, action] = state === 'resolved' ? ['reopened', 'Reopen'] : ['resolved', 'Resolve'];
    return `<article class="review-thread review-thread-${state}" data-review-thread="${esc(row.thread)}">
      <div class="review-thread-head"><h3>${esc(rangeName(row))}</h3><strong class="review-thread-state">${THREAD_STATES[state]}</strong></div>
      <p>${esc(row.body)}</p>
      ${row.edit ? `<div class="review-thread-edit"><h4>Edit since the comment</h4><pre>${esc(row.edit)}</pre></div>` : ''}
      ${renderThreadChecks(row)}
      <button class="planning-action secondary" type="button" data-review-thread="${esc(row.thread)}" data-review-mark="${mark}" aria-label="${action} ${esc(rangeName(row))}"${row.pending ? ' disabled' : ''}>${action}</button>
    </article>`;
  }).join('');
}

const MARK_REFUSALS = {
  'review.owner_required': 'Only the owner can resolve or reopen review threads.',
  'review.mark_stale': 'The candidate changed since this review loaded. Reload to review the current candidate.',
  'review.thread_unknown': 'This thread is no longer on the candidate. Reload the review.',
};

function refusal(error, overrides = {}) {
  const messages = {
    'review.anchor_outside_file': 'This range is outside the candidate file. Choose lines from the diff.',
    'review.owner_required': 'Only the owner can save or post review comments.',
    'review.body_required': 'Enter a comment before saving.',
    'review.draft_unknown': 'This saved draft is unavailable. Save it again before posting.',
    ...overrides,
  };
  return `${messages[error.code] || 'Review could not be loaded or saved. Try again.'}${error.code ? ` (${error.code})` : ''}`;
}

export async function mountReviewThreads(root, buildId, csrf) {
  const section = root.querySelector('#build-review');
  if (!section) return;
  const diffBody = section.querySelector('#review-diff');
  const draftsBody = section.querySelector('#review-drafts');
  const threadsBody = section.querySelector('#review-threads');
  const status = section.querySelector('#review-status');
  const base = `/api/v1/builds/${encodeURIComponent(buildId)}`;
  const request = async (path, body) => {
    const response = await fetch(base + path, body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json', 'X-Agentos-Csrf': csrf},
      body: JSON.stringify(body),
    });
    const payload = await response.json();
    if (!response.ok) throw Object.assign(new Error('Review request failed'), {code: payload.error});
    return payload;
  };
  let diff, head, selection = null, drafts = [], threads = [];
  const renderDrafts = () => { draftsBody.innerHTML = drafts.map(renderReviewDraft).join(''); };
  const renderThreads = () => { threadsBody.innerHTML = renderReviewThreads(threads); };
  const markThread = async (button) => {
    const row = threads.find((thread) => thread.thread === button.dataset.reviewThread);
    if (!row || row.pending) return;
    const state = button.dataset.reviewMark;
    row.pending = true;
    renderThreads();
    status.textContent = `Saving ${rangeName(row)}…`;
    try {
      await request(`/review-threads/${encodeURIComponent(row.thread)}/mark`, {state, head});
      ({threads} = await request('/review-threads'));
      const marked = threads.find((thread) => thread.thread === row.thread);
      status.textContent = marked ? `${rangeName(marked)} is ${THREAD_STATES[threadState(marked)]}.` : '';
    } catch (error) {
      status.textContent = refusal(error, MARK_REFUSALS);
    } finally {
      row.pending = false;
      renderThreads();
    }
  };
  section.addEventListener('click', (event) => {
    const mark = event.target.closest('[data-review-mark]');
    if (mark) return markThread(mark);
    const button = event.target.closest('[data-review-line]');
    if (!button) return;
    selection = selectReviewRange(selection, button.dataset.reviewPath, Number(button.dataset.reviewLine));
    diffBody.innerHTML = renderReviewDiff(diff, selection);
    status.textContent = selection.end === null ? `Start line ${selection.start} selected. Choose an end line.` : `Selected ${rangeName(selection)}.`;
    if (selection.end === null) return;
    if (!drafts.some((row) => draftKey(row) === draftKey(selection))) {
      drafts.push({...selection, body: ''});
      renderDrafts();
    }
    const form = Array.from(draftsBody.querySelectorAll('[data-review-draft]'))
      .find((element) => element.dataset.reviewDraft === draftKey(selection));
    form?.querySelector('textarea')?.focus();
  });
  section.addEventListener('input', (event) => {
    const form = event.target.closest('[data-review-draft]');
    const row = drafts.find((draft) => draftKey(draft) === form?.dataset.reviewDraft);
    if (row) { row.body = event.target.value; row.dirty = true; }
  });
  section.addEventListener('submit', async (event) => {
    const form = event.target.closest('[data-review-draft]');
    if (!form) return;
    event.preventDefault();
    const row = drafts.find((draft) => draftKey(draft) === form.dataset.reviewDraft);
    if (!row || row.pending) return;
    row.body = form.querySelector('textarea').value;
    row.pending = true;
    row.message = 'Saving…';
    renderDrafts();
    try {
      if (!row.draft || row.dirty || event.submitter?.value !== 'post') {
        const {path, start, end, body} = row;
        Object.assign(row, await request('/review-drafts', {path, start, end, body}), {dirty: false});
      }
      row.message = 'Draft saved on the server.';
      if (event.submitter?.value === 'post') {
        const thread = await request(`/review-drafts/${encodeURIComponent(row.draft)}/submit`, {});
        threads.push(thread);
        drafts = drafts.filter((draft) => draft !== row);
        renderThreads();
        status.textContent = `Comment posted for ${rangeName(thread)}.`;
      }
    } catch (error) {
      row.message = refusal(error);
      status.textContent = row.message;
    } finally {
      row.pending = false;
      renderDrafts();
    }
  });
  status.textContent = 'Loading review…';
  try {
    const listing = await request('/review-threads');
    ({diff, head, threads} = listing);
    diffBody.innerHTML = renderReviewDiff(diff);
    renderThreads();
    const saved = await request('/review-drafts');
    drafts = saved.drafts.filter((row) => row.head === head);
    renderDrafts();
    status.textContent = '';
  } catch (error) {
    status.textContent = refusal(error);
  }
}
