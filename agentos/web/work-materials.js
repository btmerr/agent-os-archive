import { openReview, reviewLabels } from './work-reviews.js';
import {openLibrarySources,appendMaterialHistory} from './work-library-sources.js';
import {organizationFilters,organizeMaterials,candidateEvidence,bindCandidateEvidence} from './work-library-organizer.js';

const escape = (value) => String(value ?? "").replace(/[&<>"']/g, (c) => ({
  "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
}[c]));

export function libraryNavigation(active) {
  return `<nav class="material-navigation" aria-label="Library views">
    <a href="#/library" ${active === "materials" ? 'aria-current="page"' : ""}>Materials</a>
    <a href="#/library?view=search" ${active === "search" ? 'aria-current="page"' : ""}>Search</a>
    <a href="#/library?view=sections" ${active === "sections" ? 'aria-current="page"' : ""}>Sections</a>
    <a href="#/library?view=review" ${active === "review" ? 'aria-current="page"' : ""}>To review</a>
    <a href="#/library?view=sources" ${active === "sources" ? 'aria-current="page"' : ""}>Sources &amp; imports</a>
    <a href="#/library/knowledge" ${active === "knowledge" ? 'aria-current="page"' : ""}>Knowledge &amp; Visuals</a>
  </nav>`;
}

function inline(text) {
  return text.split(/(`[^`]+`|\*\*[^*]+\*\*|!?\[[^\]]+\]\((?:<[^>]+>|[^\s)]+)\))/g).map((part) => {
    if (part.startsWith("`") && part.endsWith("`")) return `<code>${escape(part.slice(1, -1))}</code>`;
    if (part.startsWith("**") && part.endsWith("**")) return `<strong>${escape(part.slice(2, -2))}</strong>`;
    const link = part.match(/^(!?)\[([^\]]+)\]\((.+)\)$/);
    if (!link) return escape(part);
    const url = link[3].replace(/^<|>$/g, "");
    return !link[1] && /^https?:\/\//.test(url)
      ? `<a href="${escape(url)}" target="_blank" rel="noopener noreferrer">${escape(link[2])}</a>`
      : `<span title="Link in the original source: ${escape(url)}">${escape(link[2])}</span>`;
  }).join("");
}

function snippet(text) {
  return String(text).replace(/!?\[([^\]]+)\]\([^)]*\)/g, "$1")
    .replace(/`([^`]+)`/g, "$1").replace(/\*\*([^*]+)\*\*/g, "$1")
    .replace(/(^|\s)#{1,6}\s/g, "$1").replace(/\s+/g, " ").trim();
}

export function materialMarkdown(text) {
  const lines = text.replace(/\r/g, "").split("\n");
  let html = "", paragraph = [], list = "", code = null;
  const flush = () => {
    if (paragraph.length) html += `<p>${inline(paragraph.join(" "))}</p>`;
    paragraph = [];
    if (list) html += `</${list}>`;
    list = "";
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (/^\s*```/.test(line)) {
      flush();
      if (code !== null) { html += `<pre><code>${escape(code.join("\n"))}</code></pre>`; code = null; }
      else code = [];
    } else if (code !== null) code.push(line);
    else if (/^\s*\|/.test(line) && /^\s*\|?[\s:|-]+\|/.test(lines[i + 1] || "")) {
      flush();
      const cells = (row, tag) => row.trim().replace(/^\||\|$/g, "").split("|").map((cell) => `<${tag}>${inline(cell.trim())}</${tag}>`).join("");
      html += `<div class="material-table"><table><thead><tr>${cells(line, "th")}</tr></thead><tbody>`;
      i += 1;
      while (/^\s*\|/.test(lines[i + 1] || "")) html += `<tr>${cells(lines[++i], "td")}</tr>`;
      html += "</tbody></table></div>";
    } else if (/^#{1,6}\s/.test(line)) {
      flush(); const match = line.match(/^(#{1,6})\s+(.+)$/); const level = Math.min(4, match[1].length + 1);
      html += `<h${level}>${inline(match[2])}</h${level}>`;
    } else if (/^\s*([-*+] |\d+\. )/.test(line)) {
      const kind = /^\s*\d/.test(line) ? "ol" : "ul";
      if (list !== kind) { flush(); list = kind; html += `<${kind}>`; }
      html += `<li>${inline(line.replace(/^\s*([-*+] |\d+\. )/, ""))}</li>`;
    } else if (/^>\s?/.test(line)) { flush(); html += `<blockquote>${inline(line.replace(/^>\s?/, ""))}</blockquote>`; }
    else if (/^\s*([-*_])\1\1+\s*$/.test(line)) { flush(); html += "<hr>"; }
    else if (!line.trim()) flush();
    else { if (list) flush(); paragraph.push(line); }
  }
  flush();
  if (code !== null) html += `<pre><code>${escape(code.join("\n"))}</code></pre>`;
  return html;
}

async function getJSON(url) {
  const response = await fetch(url, { headers: { Accept: "application/json" } });
  const body = await response.json();
  if (!response.ok) { const error = new Error(body.error || "Request failed"); error.status = response.status; throw error; }
  return body;
}

let savedScroll = 0;
let filterMedia, filterMediaListener;

export async function loadMaterials(main, isCurrent) {
  const params = new URLSearchParams(location.hash.split("?")[1] || "");
  if (params.get("view") === "sections") return (await import("./work-library-sections.js")).loadSections(main, isCurrent);
  if (params.get("view") === "search") return (await import("./work-search.js")).loadSearch(main, isCurrent);
  let selected = params.get("id"), digest = params.get("digest"), offset = null;
  let listVersion = 0, detailVersion = 0, items = [], organizer=null;
  const filterFields=['q','category','source','state','work','collection'];
  main.innerHTML = `<section class="materials-shell" aria-labelledby="materials-title">
    <header class="materials-heading"><div><p class="material-eyebrow">Your working library</p><h1 id="materials-title">Library</h1>
    <p>Research, plans, and ideas. Ready to pick up where you left off.</p></div>
    <button type="button" class="material-refresh">Refresh list</button></header>
    ${libraryNavigation(['review','sources'].includes(params.get('view'))?params.get('view'):'materials')}
    <form class="material-tools" role="search"><label class="material-search"><span aria-hidden="true">⌕</span><span class="sr-only">Search materials</span><input type="search" name="q" placeholder="Search sources, saved reviews, and Idea drafts…" maxlength="300" value="${escape(params.get("q") || "")}"></label>
    <details class="material-filter-group" open><summary>Filters</summary><div class="material-filter-controls"><label><span class="sr-only">Source</span><select name="source"><option value="">All sources</option></select></label>
    <label><span class="sr-only">Material type</span><select name="category"><option value="">All types</option>${["Plan", "Research", "Review", "Note", "Design", "Document"].map((k) => `<option>${k}</option>`).join("")}</select></label>${organizationFilters()}</div></details></form>
    <div class="material-organization"></div>
    <div class="material-layout"><div class="material-results"><div class="material-results-heading"><span role="status" aria-live="polite" class="material-count">Loading materials…</span><span>Type · Date</span></div>
    <div class="material-list-wrap"><ul class="material-list" aria-label="Materials"></ul><div class="material-list-state"></div><button type="button" class="material-more" hidden>Load more</button></div>
    <details class="material-sources"><summary>Sources &amp; coverage</summary><div></div></details></div>
    <aside class="material-reader" aria-label="Source reader"><div class="material-reader-empty"><span aria-hidden="true">↗</span><h2>A place for the next idea</h2><p>Select a document to read its source, revisit a decision, or explore what comes next.</p></div></aside></div>
  </section>`;
  const shell = main.querySelector(".materials-shell");
  const live = () => isCurrent() && shell.isConnected;
  const form = shell.querySelector("form");
  if(filterMedia)filterMedia.removeEventListener('change',filterMediaListener);
  filterMedia=matchMedia('(max-width:800px)');
  form.querySelector('details').open=!filterMedia.matches;
  filterMediaListener=e=>{if(live()&&!e.matches)form.querySelector('details').open=true;};
  filterMedia.addEventListener('change',filterMediaListener);
  const list = shell.querySelector(".material-list");
  const listState = shell.querySelector(".material-list-state");
  const reader = shell.querySelector(".material-reader");
  const count = shell.querySelector(".material-count");
  const more = shell.querySelector(".material-more");
  form.elements.category.value = params.get("category") || "";
  for(const field of ['state','work'])form.elements[field].value=params.get(field)||'';
  const initialFilters=filterFields.filter(f=>f!=='q'&&params.get(f)).length;
  if(initialFilters)form.querySelector('summary').textContent='Filters · '+initialFilters+' active';
  const syncURL = (push = false) => {
    const query = new URLSearchParams();
    if (params.get("view") === "review") query.set("view", "review");
    for (const field of filterFields) if (form.elements[field].value) query.set(field, form.elements[field].value);
    const activeFilters=filterFields.filter(f=>f!=='q'&&form.elements[f].value).length;
    form.querySelector('summary').textContent=activeFilters?'Filters · '+activeFilters+' active':'Filters';
    if (selected) { query.set("id", selected); query.set("digest", digest); }
    const currentParams = new URLSearchParams(location.hash.split('?')[1] || '');
    if (currentParams.get('id') === selected) {
      for (const key of ['panel','scope','compare','promotion','agentReview']) if (currentParams.has(key)) query.set(key,currentParams.get(key));
    }
    history[push ? "pushState" : "replaceState"]({}, "", `#/library${query.size ? `?${query}` : ""}`);
  };
  const rowMarkup = (item) => `<li><button type="button" class="material-row" data-id="${item.id}" aria-pressed="${selected === item.id}"><svg class="material-file" aria-hidden="true" width="18" height="22" viewBox="0 0 18 22" fill="none" stroke="currentColor"><path d="M3 1h8l4 4v15H3zM11 1v5h4M6 10h6M6 14h6"/></svg><span class="material-row-copy"><strong>${escape(item.title)}</strong><small>${escape(snippet(item.description))}</small><span>${escape(item.source_name)}${item.local ? " · Local folder" : ""}</span><span class="material-review-status">${escape(reviewLabels[item.review?.status] || 'Not reviewed')}</span></span><span class="material-row-meta"><span>${escape(item.category)}</span><time datetime="${escape(item.date)}" title="${escape(item.date_label)}">${escape(item.date)}</time></span></button></li>`;
  const markSelection = () => list.querySelectorAll("button").forEach((b) => b.setAttribute("aria-pressed", String(b.dataset.id === selected)));
  const closeReader = () => {
    const previous = selected;
    selected = null; digest = null; detailVersion++; syncURL(); markSelection(); shell.classList.remove("material-reading","materials-reviewing","materials-review-mode");
    reader.innerHTML = `<div class="material-reader-empty"><h2>Choose something to read</h2><p>Your search and filters are right where you left them.</p></div>`;
    [...list.querySelectorAll("button")].find((button) => button.dataset.id === previous)?.focus();
  };
  async function open(ident, versionDigest, focus = false) {
    shell.classList.remove('materials-reviewing', 'materials-review-mode');
    selected = ident; digest = versionDigest; const version = ++detailVersion;
    markSelection(); shell.classList.add("material-reading");
    reader.innerHTML = `<button type="button" class="material-back">Back to materials</button><p role="status">Loading source…</p>`;
    reader.querySelector("button").onclick = closeReader;
    try {
      const url = `/api/v1/library/materials/${encodeURIComponent(ident)}?digest=${encodeURIComponent(versionDigest)}`;
      const doc = await getJSON(url);
      if (!live() || version !== detailVersion) return;
      const condition=doc.original_status==='unavailable'?'Original unavailable · retained version':doc.original_status==='changed'?'Historical version · original changed':doc.original_status==='retained'?'Retained original':doc.retained?'Current source · version retained':'Current source · not yet retained';
      reader.innerHTML = `<div class="material-reader-toolbar"><button type="button" class="material-back">Back to materials</button>${doc.snapshot_only?'':`<a href="/api/v1/library/materials/${doc.id}/original?digest=${encodeURIComponent(doc.digest)}">Download original</a>`}</div>
        <div class="material-reader-heading"><p class="material-eyebrow">${escape(doc.category)} · ${escape(doc.source_name)}</p><h2 tabindex="-1">${escape(doc.title)}</h2>
        <p class="material-source-path">${escape(doc.candidate_sources?'Idea evidence · '+doc.candidate_sources.length+' sources':doc.source_mode==='import'?doc.path.split('/').pop():doc.path)}</p><p class="material-version">${escape(condition)}</p><p class="material-version">${escape(doc.date_label)} ${escape(doc.date)}${doc.text?' · '+Math.max(1,Math.ceil(doc.text.split(/\s+/).length/220))+' min read':''}</p></div>
        ${doc.extraction_note?`<p class="review-warning" role="status">${escape(doc.extraction_note)}</p>`:''}
        ${candidateEvidence(doc)}
        ${doc.reviewable!==false?'<button type="button" class="review-primary material-open-review">Review this material</button>':`<p>Automatic text review is unavailable for this source. Inspect the original before recording your assessment.</p>${doc.original_available?'<button type="button" class="review-primary material-open-review">Review original</button>':''}`}
        <article class="material-prose">${materialMarkdown(doc.text.replace(/^#\s+[^\n]+\n/, ""))}</article>
        <details class="material-history"><summary>Retained versions</summary><p>Loading history…</p></details>
        <details class="material-version-detail"><summary>Source version</summary><p>${escape(doc.digest)}</p>${doc.repository_commit?`<p>Repository snapshot ${escape(doc.repository_commit)}</p>`:''}<p>${doc.source_mode==='import'?'A privately imported original.':doc.source_mode==='graph'?'An explicitly retained record snapshot.':doc.local?'An explicitly added local folder.':'A repository document.'} Reading a source does not approve or start its proposed work.</p></details>`;
      reader.querySelector("button").onclick = closeReader;
      bindCandidateEvidence(reader,doc,(id,next)=>{selected=id;digest=next;syncURL();refresh();open(id,next,true);});
      const review = (initialScope='document', initialPreparation=false) => openReview(reader, doc, {
        isCurrent: () => live() && selected === ident,
        showSource: (nextDigest=doc.digest) => { digest=nextDigest;syncURL();open(ident,nextDigest); },
        onSaved: (nextDigest) => {digest=nextDigest;syncURL();refresh();}, initialScope, initialPreparation,
      });
      reader.querySelector('.material-open-review')?.addEventListener('click',()=>review());
      appendMaterialHistory(reader,doc,{live:()=>live()&&version===detailVersion,openMaterial:(id,next)=>{selected=id;digest=next;syncURL();open(id,next,true);}});
      const reviewRoute = new URLSearchParams(location.hash.split('?')[1] || '');
      if (['review','prepare'].includes(reviewRoute.get('panel'))) await review(reviewRoute.get('scope') || 'document', reviewRoute.get('panel')==='prepare');
      if (focus) reader.querySelector("h2").focus({ preventScroll: true });
      reader.scrollTop = 0;
    } catch (error) {
      if (!live() || version !== detailVersion) return;
      reader.innerHTML = `<button type="button" class="material-back">Back to materials</button><div class="material-reader-error" role="alert"><h2>${error.status === 409 ? "This source has changed" : "Source unavailable"}</h2><p>${error.status === 409 ? "Refresh the list to read the current version." : "The file may have moved, or its folder may no longer be available."}</p><button type="button" class="material-reload">Refresh materials</button></div>`;
      reader.querySelector(".material-back").onclick = closeReader;
      reader.querySelector(".material-reload").onclick = () => { closeReader(); refresh(); };
    }
  }
  async function refresh(append = false) {
    const version = ++listVersion;
    count.textContent = "Loading materials…"; more.disabled = true;
    const query = new URLSearchParams(new FormData(form));
    if (params.get("view") === "review") query.set("review", "1");
    if (append && offset !== null) query.set("offset", offset);
    try {
      const payload = await getJSON(`/api/v1/library/materials?${query}`);
      if (!live() || version !== listVersion) return;
      items = append ? [...items, ...payload.materials] : payload.materials;
      offset = payload.next_offset;
      list.innerHTML = items.map(item=>rowMarkup(item).replace('<li>',`<li>${organizer?.editable?`<label class="material-pick"><input type="checkbox" data-pick="${item.id}" aria-label="Select ${escape(item.title)}" ${organizer.selected(item.id)?'checked':''}></label>`:''}`)).join("");
      organizer?.updateCollections(payload.collections||[]);
      list.querySelectorAll('[data-pick]').forEach(input=>input.onchange=()=>organizer.toggle(items.find(d=>d.id===input.dataset.pick),input.checked));
      const coverageProblem = payload.sources.some((s) => s.error || s.skipped);
      count.textContent = `${payload.total} ${payload.total === 1 ? "material" : "materials"}${coverageProblem ? " · Some sources need attention" : ""}`;
      const filtered = filterFields.some(key=>form.elements[key].value);
      const reviewQueue = params.get('view') === 'review';
      const emptyTitle = !payload.sources.length ? 'Your Library starts with a source' : filtered ? 'No matching materials' : reviewQueue ? 'Nothing to review' : 'No readable materials yet';
      const emptyCopy = !payload.sources.length ? 'Add approved folders in the workspace’s Library source configuration to browse them here.' : filtered ? 'Try a different search, type, or source.' : reviewQueue ? 'Saved reviews stay with their sources. Changed material will appear here.' : 'Check the configured folders and source coverage below.';
      listState.innerHTML = items.length ? '' : `<div class="material-empty"><h2>${emptyTitle}</h2><p>${emptyCopy}</p>${filtered?'<button type="button" class="material-clear">Clear filters</button>':reviewQueue?'<a href="#/library">Browse all materials</a>':''}</div>`;
      const sourceValue = form.elements.source.value || params.get("source") || "";
      form.elements.source.innerHTML = '<option value="">All sources</option>' + payload.sources.map((s) => `<option value="${escape(s.id)}">${escape(s.name)}</option>`).join("");
      form.elements.source.value = sourceValue;
      shell.querySelector(".material-sources div").innerHTML = payload.sources.map((s) => `<p><strong>${escape(s.name)}</strong><span>${s.visible_count??s.count} materials · ${s.retained_count||0} retained</span>${s.error ? `<span role="status">${escape(s.error)}</span>` : ""}${s.skipped ? `<span>${s.skipped} excluded entries. See Sources & imports for reasons.</span>` : ""}${s.unsupported?`<span>${s.unsupported} originals have incomplete or unavailable text extraction.</span>`:''}</p>`).join("") || "<p>No sources configured for this workspace.</p>";
      more.hidden = offset === null; more.disabled = false;
      listState.querySelector("button")?.addEventListener("click", () => {
        for (const field of filterFields) form.elements[field].value = "";
        params.delete("source"); savedScroll = 0; syncURL();
        form.elements.q.focus(); refresh();
      });
      if (!append) shell.querySelector(".material-list-wrap").scrollTop = savedScroll;
    } catch (_error) {
      if (!live() || version !== listVersion) return;
      count.textContent = "Materials unavailable";
      listState.innerHTML = '<div class="material-empty" role="alert"><h2>Couldn’t load materials</h2><p>Your search is preserved. Check the source connection and try again.</p><button type="button">Try again</button></div>';
      listState.querySelector("button").onclick = () => refresh(append);
      more.disabled = false;
    }
  }
  list.onclick = (event) => {
    const button = event.target.closest("[data-id]");
    const item = items.find((d) => d.id === button?.dataset.id);
    if (item) { selected = item.id; digest = item.digest; syncURL(true); open(item.id, item.digest, true); }
  };
  shell.querySelector(".material-list-wrap").onscroll = (event) => { savedScroll = event.target.scrollTop; };
  let debounce;
  form.onsubmit = (event) => { event.preventDefault(); clearTimeout(debounce); syncURL(); refresh(); };
  form.elements.q.oninput = () => { clearTimeout(debounce); debounce = setTimeout(() => { if (live()) { savedScroll = 0; syncURL(); refresh(); } }, 220); };
  for (const field of filterFields.filter(f=>f!=='q')) form.elements[field].onchange = () => { params.delete("source");params.delete('collection'); savedScroll = 0; syncURL(); refresh(); };
  more.onclick = () => refresh(true);
  shell.querySelector(".material-refresh").onclick = () => refresh();
  // Restore the source filter before the first request without needing a catalog fetch.
  if (params.get("source")) { form.elements.source.add(new Option(params.get("source"), params.get("source"))); form.elements.source.value = params.get("source"); }
  organizer=await organizeMaterials({shell,form,reader,live,refresh,back:closeReader,
    showReader:()=>{const version=++detailVersion;shell.classList.add('material-reading','materials-review-mode');shell.classList.remove('materials-reviewing');return ()=>live()&&detailVersion===version;},
    openDraft:(id,next)=>{selected=id;digest=next;syncURL();const route=new URLSearchParams(location.hash.split('?')[1]);route.set('panel','prepare');history.replaceState({},'',`#/library?${route}`);open(id,next,true);}});
  await refresh();
  if(params.get('view')==='sources'&&live()){
    shell.classList.add('material-reading');const ticket=++detailVersion;
    await openLibrarySources(reader,{live:()=>live()&&ticket===detailVersion,back:()=>{location.hash='#/library';},
      openMaterial:(id,next)=>{selected=id;digest=next;params.delete('view');shell.querySelector('.material-navigation').outerHTML=libraryNavigation('materials');syncURL();refresh();open(id,next,true);}});
    return;
  }
  // Search results link by id alone; open the listed current version.
  if (selected && !digest) digest = items.find((item) => item.id === selected)?.digest || null;
  if (selected && digest && live()) await open(selected, digest);
}
