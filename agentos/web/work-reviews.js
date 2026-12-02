import { materialMarkdown } from './work-materials.js';
import { openIdeaDraft } from './work-idea-draft.js';
import { openAgentReview } from './work-agent-review.js';
import {evidenceNeedsReview,evidenceWarning} from './work-library-freshness.js';

const esc = (value) => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export const reviewLabels = {not_reviewed:'Not reviewed',partly_reviewed:'Some sections reviewed',source_changed:'Source changed',evidence_changed:'Implementation evidence changed',evidence_unavailable:'Implementation evidence unavailable',worth_pursuing:'Worth pursuing',deferred:'Deferred',already_covered:'Already covered',superseded:'Superseded',not_pursuing:'Not pursuing'};
const relations = {overlap:'Overlaps part of this proposal',reference:'Reference only',same_scope:'Represents the same scope'};

async function api(url, body) {
  const response = await fetch(url, body ? {method:'POST',headers:{'Content-Type':'application/json','X-Agentos-Csrf':csrfToken()},body:JSON.stringify(body)} : {headers:{Accept:'application/json'}});
  const data = await response.json();
  if (!response.ok) { const error = new Error(data.error || 'Request failed'); error.status=response.status; throw error; }
  return data;
}

export async function openReview(reader, document, {isCurrent, showSource, onSaved, initialScope='document', initialPreparation=false}) {
  reader.closest('.materials-shell')?.classList.add('materials-reviewing');
  reader.closest('.materials-shell')?.classList.add('materials-review-mode');
  const url = `/api/v1/library/materials/${document.id}/reviews`;
  let scope = initialScope, data = null, draft = null, editing = false, message = '', conflict = false, saving = false;
  let loadVersion = 0, pickerVersion = 0;
  let evidenceFailure=null;
  const live = () => isCurrent() && reader.isConnected;
  const draftKey = () => `library-review:${data.draft_namespace}:${document.source_key}:${document.id}:${scope}`;
  const currentScope = () => data.scopes.find(s => s.id === scope && !s.missing);
  const locationState = (review) => {
    const params=new URLSearchParams(location.hash.split('?')[1] || '');
    if(review){params.set('panel','review');params.set('scope',scope);}
    else {params.delete('panel');params.delete('scope');}
    if(!initialPreparation)params.delete('compare');
    if(!initialPreparation)params.delete('promotion');
    history.replaceState({},'',`#/library?${params}`);
  };
  const remember = () => {
    if (!draft) return;
    try { sessionStorage.setItem(draftKey(), JSON.stringify(draft)); }
    catch (_error) { message='This device could not retain the draft. Keep this tab open until you save.'; }
  };
  const forget = () => { try { sessionStorage.removeItem(draftKey()); } catch (_error) { /* Server save remains durable. */ } };
  const changed = () => draft && draft.source_digest !== data.source_digest;
  const edit = () => {
    const current = data.current;
    draft = {scope_id:scope,source_digest:current?.source_digest || document.digest,
      source_snapshot:current?.source_snapshot ?? (document.digest !== data.source_digest ? document.text : currentScope()?.text) ?? '',base_review_id:current?.id || null,
      disposition:current?.disposition || 'worth_pursuing',note:current?.note || '',
      links:current?.links?.map(x => ({...x})) || [],request_id:crypto.randomUUID(),
      original_reviewed:current?.review_basis==='original'&&!current.source_changed,
      ...(current?.agent_proposal?{proposal_job_id:current.agent_proposal.job_id,proposal_reconciled:current.agent_proposal.reconciled===true}:{})};
    editing=true; remember(); render();
  };
  const linkRows = (links, editable) => links.length ? links.map((link,i) => `<div class="review-link"><div><strong>${esc(link.title)}</strong><small>${esc(link.kind)}${link.status?' · '+esc(link.status):''}${link.unavailable ? ' · Unavailable' : ''}</small><small>${esc(relations[link.relation])}</small></div><div>${link.href && !link.unavailable ? `<a href="${esc(link.href)}" target="_blank" rel="noopener">View</a>`:''}${editable ? `<button type="button" data-remove="${i}">Remove</button>`:''}</div></div>`).join('') : '<p class="review-muted">No linked work.</p>';
  const stamp = (value) => new Date(value).toLocaleString(undefined,{dateStyle:'medium',timeStyle:'short'});
  const collect = () => {
    const form=reader.querySelector('form.review-form');
    if (!form || !draft) return;
    const note=form.elements.note.value, disposition=form.elements.disposition.value;
    if (note!==draft.note || disposition!==draft.disposition) draft.request_id=crypto.randomUUID();
    draft.note=note;draft.disposition=disposition;
    if(form.elements.original_reviewed){draft.original_reviewed=form.elements.original_reviewed.checked;form.querySelector('button[type=submit]').disabled=!draft.original_reviewed||changed()||conflict||saving;}
    remember();
  };
  async function load(nextScope=scope) {
    const ticket=++loadVersion; scope=nextScope;
    locationState(true);
    reader.innerHTML='<p role="status">Loading review…</p>';
    try {
      const result=await api(`${url}?scope=${encodeURIComponent(scope)}`);
      if (!live() || ticket!==loadVersion) return;
      data=result;draft=null;editing=false;conflict=false;evidenceFailure=null;
      try { draft=JSON.parse(sessionStorage.getItem(draftKey()) || 'null'); } catch (_error) { draft=null; }
      if (draft && data.history.some(h=>h.request_id===draft.request_id && h.reviewer===data.viewer)) {
        forget();draft=null;message='Your previous save was confirmed. Showing the latest saved review.';
      }
      if (draft && draft.scope_id===scope && typeof draft.note==='string' && Array.isArray(draft.links)) {
        editing=true; conflict=draft.base_review_id !== (data.current?.id || null);
        if(draft.proposal_job_id){
          try{const bound=await api(`/api/v1/library/materials/${document.id}/agent-review?scope=${encodeURIComponent(scope)}&job_id=${encodeURIComponent(draft.proposal_job_id)}`);draft.evidence_freshness=bound.job?.evidence_freshness;}
          catch(_error){draft.evidence_freshness={status:'unavailable',changes:[]};}
          if(!live()||ticket!==loadVersion)return;
        }
      } else draft=null;
      if (!data.can_review) {editing=false;if(draft)message='Your draft is retained on this device. Only a workspace owner can save it.';}
      render();
      if(initialPreparation){initialPreparation=false;await prepare();}
      else if(new URLSearchParams(location.hash.split('?')[1]||'').get('agentReview')==='1')await agentReview();
    } catch (_error) {
      if (!live() || ticket!==loadVersion) return;
      reader.innerHTML='<div role="alert"><h2>Review unavailable</h2><p>Your draft has not been discarded. The source may have moved or access may have changed.</p><button type="button" class="review-retry">Try again</button><button type="button" class="review-source">Back to source</button></div>';
      reader.querySelector('.review-retry').onclick=()=>load(scope);
      reader.querySelector('.review-source').onclick=()=>{locationState(false);showSource();};
    }
  }
  async function prepare() {
    const ticket=++loadVersion;pickerVersion++;
    await openIdeaDraft(reader,document,{scope,live:()=>live()&&ticket===loadVersion,
      back:()=>load(scope),request:api});
  }
  async function agentReview(inspect=false,keepEdits=false) {
    if(keepEdits&&!editing)edit();
    collect();const ticket=++loadVersion;pickerVersion++;
    await openAgentReview(reader,{...document,digest:data.source_digest},{scope,scopeTitle:currentScope()?.title||scope,
      namespace:data.draft_namespace,request:api,jobId:inspect?(draft?.proposal_job_id||data.current?.agent_proposal?.job_id):null,live:()=>live()&&ticket===loadVersion,
      keepEdits,back:()=>{loadVersion++;render();},useProposal:(editing&&!keepEdits)||inspect?null:(job,selected)=>{
        const result=job.result,bundle=result.bundle;
        const prior=keepEdits?draft:null;
        draft={scope_id:scope,source_digest:bundle.source_digest,source_snapshot:bundle.evidence[0].text,
          base_review_id:result.review_base,disposition:result.proposal.disposition,note:result.proposal.reason+(result.proposal.remaining_work?'\n\nRemaining work:\n'+result.proposal.remaining_work:''),
          links:bundle.related_work.filter(r=>selected.includes(r.id)).map(r=>({...r,relation:'reference'})),
          proposal_job_id:job.job_id,request_id:crypto.randomUUID()};
        draft.evidence_freshness=job.evidence_freshness;
        if(prior){draft.note=prior.note;draft.disposition=prior.disposition;draft.links=prior.links;}
        evidenceFailure=null;
        editing=true;conflict=draft.base_review_id!==(data.current?.id||null);loadVersion++;remember();render();
      }});
  }
  function render() {
    if (!live()) return;
    reader.closest('.materials-shell')?.classList.add('materials-reviewing');
    const current=data.current, available=currentScope();
    const scopeOptions=[...data.scopes];
    if (!scopeOptions.some(s=>s.id===scope)) scopeOptions.push({id:scope,title:current?.scope_title || 'Removed section'});
    reader.innerHTML=`<div class="review-workspace"><section class="review-original" aria-label="${data.source_condition==='unavailable'?'Retained source':'Current source'}" tabindex="0"><p class="material-eyebrow">${esc(document.title)}</p><h3>Source</h3><p class="review-muted">${data.source_condition==='unavailable'?'Original unavailable · retained version':'Current version'} · ${esc(data.source_digest.slice(0,12))}</p><article class="material-prose">${materialMarkdown(available?.text || 'This section is no longer present in the source.')}</article></section><section class="review-assessment"><div class="material-reader-toolbar"><button class="review-source" type="button">Back to source</button><span>${editing ? 'Unsaved review' : current ? 'Saved review' : 'Not reviewed'}</span></div>
      <div class="review-heading"><p class="material-eyebrow">${esc(document.source_name)} · ${scope==='document'?'Whole document':esc(document.title)}</p><h2>${esc(scope==='document'?document.title:(available?.title || current?.scope_title || 'Removed section'))}</h2></div>
      <label class="review-scope">Review scope<select>${scopeOptions.map(s=>`<option value="${s.id}" ${s.id===scope?'selected':''}>${esc(s.title)}</option>`).join('')}</select></label>
      <p class="review-muted">A section review leaves the rest of the document unchanged.</p>
      ${data.source_condition==='unavailable'?'<p class="review-warning">You are reviewing a retained version. The original source is unavailable.</p>':''}
      ${data.original_review_required?`<p class="review-warning">Text extraction is incomplete or unavailable. ${data.original_url?`<a href="${esc(data.original_url)}">Download the exact original</a> and inspect it before saving a review.`:'Original bytes were not retained; this recovered text is evidence only.'}</p>`:''}
      ${(data.can_agent_review??data.can_review)&&!editing?'<button class="review-agent" type="button">Review with agent</button>':''}
      ${scope==='document' && data.reviewed_scopes?.some(s=>s.id!=='document')?`<div class="review-scope-links"><strong>Section reviews</strong>${data.reviewed_scopes.filter(s=>s.id!=='document').map(s=>`<button type="button" data-review-scope="${s.id}">${esc(s.title)} · ${esc(reviewLabels[s.status])}</button>`).join('')}</div>`:''}
      ${message?`<p class="review-message" role="status">${esc(message)}</p>`:''}
      ${data.linked_ideas?.length?`<section class="review-existing-links"><h3>Linked work</h3>${data.linked_ideas.map(link=>`<section><strong>${esc(link.target.title)}</strong>${link.target.href?`<p><a href="${esc(link.target.href)}" target="_blank" rel="noopener">Open ${esc(link.target.kind)}</a></p>`:''}<p class="review-muted">${esc(relations[link.target.relation])}${link.target.status?' · '+esc(link.target.status):''}${link.review_id!==current?.id?' · Linked from an earlier review':''}</p><p>${esc(link.note)}</p><small>Linked ${esc(stamp(link.saved_at))}. Existing work was not changed.</small>${link.target.sections?.length?`<details><summary>Inspect linked scope</summary>${link.target.sections.map(s=>`<h4>${esc(s.label)}</h4><article class="material-prose">${materialMarkdown(s.text)}</article>`).join('')}${link.target.truncated?'<p>Some stored detail is not shown.</p>':''}</details>`:''}</section>`).join('')}<p class="review-muted">Showing the latest ${data.linked_ideas.length} link${data.linked_ideas.length===1?'':'s'}. Prepared drafts are retained.</p></section>`:''}
      ${editing ? editor() : current ? saved(current) : `<div class="review-start"><h3>What should happen next?</h3><p>Record your assessment and connect related work. Saving a review does not queue or start work.</p>${data.can_review?'<button class="review-primary review-edit" type="button">Write review</button>':'<p>Only a workspace owner can save a review.</p>'}</div>`}
      <details class="review-source-excerpt"><summary>Read this scope</summary><article class="material-prose">${materialMarkdown(available?.text || 'This section is no longer present in the current source.')}</article></details>
      ${data.history.length?`<details class="review-history"><summary>Review history · ${data.history.length}${data.history_truncated?'+':''}</summary>${data.history.map(h=>`<section><strong>${esc(reviewLabels[h.disposition])}</strong><small>${esc(h.reviewer===data.viewer?'you':h.reviewer)} · ${esc(stamp(h.saved_at))}</small><p>${esc(h.note)}</p><small>Source version ${esc(h.source_digest.slice(0,12))}</small></section>`).join('')}${data.history_truncated?'<p>Showing the latest 20 saved reviews.</p>':''}</details>`:''}</section></div>`;
    if(data.original_review_required&&!available?.text)reader.querySelectorAll('.review-original article,.review-source-excerpt article').forEach(article=>{article.textContent='No text preview is available. Download and inspect the exact original for this version.';});
    if(saving)reader.querySelectorAll('button,input,textarea,select').forEach(control=>control.disabled=true);
    reader.querySelector('.review-source').onclick=()=>{collect();loadVersion++;pickerVersion++;locationState(false);showSource(data.source_digest);};
    reader.querySelector('.review-scope select').onchange=(event)=>{collect();message='';load(event.target.value);};
    reader.querySelectorAll('[data-review-scope]').forEach(button=>button.onclick=()=>{collect();message='';load(button.dataset.reviewScope);});
    reader.querySelector('.review-edit')?.addEventListener('click',edit);
    reader.querySelector('.review-prepare')?.addEventListener('click',prepare);
    reader.querySelector('.review-agent')?.addEventListener('click',()=>agentReview());
    reader.querySelector('.review-proposal')?.addEventListener('click',()=>agentReview(true));
    reader.querySelector('.review-recheck')?.addEventListener('click',()=>agentReview(false,true));
    reader.querySelector('.review-form')?.addEventListener('input',collect);
    reader.querySelector('.review-form')?.addEventListener('submit',save);
    reader.querySelector('.review-link-add')?.addEventListener('click',()=>{collect();picker();});
    reader.querySelectorAll('[data-remove]').forEach(button=>button.onclick=()=>{collect();draft.links.splice(Number(button.dataset.remove),1);draft.request_id=crypto.randomUUID();remember();render();});
    reader.querySelector('.review-cancel')?.addEventListener('click',()=>{
      collect();reader.querySelector('.review-cancel-choice').hidden=false;
    });
    reader.querySelector('.review-keep')?.addEventListener('click',()=>{reader.querySelector('.review-cancel-choice').hidden=true;});
    reader.querySelector('.review-discard')?.addEventListener('click',()=>{forget();draft=null;editing=false;message='Draft discarded. Saved reviews are unchanged.';render();});
    reader.querySelector('.review-use-current')?.addEventListener('click',()=>{
      collect();draft.source_digest=data.source_digest;draft.source_snapshot=currentScope().text;
      if(data.original_review_required)draft.original_reviewed=false;
      if(draft.proposal_job_id)draft.proposal_reconciled=true;
      draft.base_review_id=data.current?.id || null;draft.request_id=crypto.randomUUID();conflict=false;
      message='Draft updated to the current source and saved-review version. Check it, then save.';remember();render();
    });
  }
  function saved(current) {
    return `<div class="review-saved"><p class="review-saved-stamp">Saved by ${esc(current.reviewer===data.viewer?'you':current.reviewer)} · ${esc(stamp(current.saved_at))}</p>${current.agent_proposal?'<p class="review-muted">Prepared with an agent proposal. This assessment was saved by the operator.</p><button type="button" class="review-proposal">View agent evidence</button>':''}<h3>${esc(reviewLabels[current.disposition])}</h3><p>${esc(current.note)}</p><h4>${data.linked_ideas?.length?'Other review references':'Related work'}</h4>${data.linked_ideas?.length&&!current.links.length?'<p class="review-muted">No other references.</p>':linkRows(current.links,false)}
      ${current.review_basis==='original'?'<p class="review-muted">Assessment based on the exact original file.</p>':''}
      ${current.source_changed?'<div class="review-warning"><strong>Source changed since your review</strong><p>Your saved assessment is preserved. Compare the changes before carrying it forward.</p></div>':''}
      ${evidenceWarning(current.evidence_freshness)}${evidenceNeedsReview(current.evidence_freshness)&&data.can_review?'<button type="button" class="review-recheck">Recheck implementation evidence</button>':''}
      ${data.can_review?`${data.has_idea_draft || (current.disposition==='worth_pursuing'&&!current.source_changed)?`<button class="review-primary review-prepare" type="button">${data.has_idea_draft?'Resume Idea draft':'Prepare an Idea'}</button>`:''}<button class="review-edit" type="button">${current.source_changed?'Review changes':'Edit review'}</button>`:'<p>Only a workspace owner can change the review.</p>'}<p class="review-muted">Review only. No work was queued or started.</p></div>`;
  }
  function editor() {
    const needsCheck=changed() || conflict;
    return `<form class="review-form">${draft.proposal_job_id?'<p class="review-muted">Prepared by agent · Your editable review</p><button type="button" class="review-proposal">View agent evidence</button>':''}${evidenceWarning(evidenceFailure||draft.evidence_freshness||data.current?.evidence_freshness)}${draft.proposal_job_id?'<button type="button" class="review-recheck">Recheck implementation evidence</button>':''}<label>Your assessment<select name="disposition">${Object.entries(reviewLabels).filter(([k])=>!['not_reviewed','partly_reviewed','source_changed','evidence_changed','evidence_unavailable'].includes(k)).map(([k,v])=>`<option value="${k}" ${draft.disposition===k?'selected':''}>${v}</option>`).join('')}</select></label>
      <label>Your review<textarea name="note" required maxlength="10000" rows="5" placeholder="What remains useful, what is missing, and why?">${esc(draft.note)}</textarea></label>
      <div class="review-links-heading"><h3>Related work</h3><button class="review-link-add" type="button">Link existing work</button></div>${linkRows(draft.links,true)}
      <p class="review-muted">Links are optional and describe scope, not completion. Explain the evidence for Already covered or Superseded in your note.</p>
      ${needsCheck?`<div class="review-warning" role="alert"><strong>${conflict?'Another review was saved':'The source has changed'}</strong><p>Your draft is preserved. Compare below before updating it.</p>
        ${conflict?`<h4>Latest saved review</h4><p>${esc(data.current?.note || 'No saved review')}</p>`:''}
        <details open><summary>Compare sources</summary><h4>Version used by your draft</h4><article class="material-prose" tabindex="0" aria-label="Previously reviewed source">${materialMarkdown(draft.source_snapshot || '')}</article><h4>Current source</h4><article class="material-prose" tabindex="0" aria-label="Changed source">${materialMarkdown(currentScope()?.text || 'This section was removed. Choose the correct scope before creating a new review.')}</article></details>
        ${currentScope()?'<button class="review-use-current" type="button">Use current version with my draft</button>':''}</div>`:''}
      ${data.original_review_required?`<label class="review-original-confirm"><input type="checkbox" name="original_reviewed" ${draft.original_reviewed?'checked':''}>I reviewed the exact original file for this version.</label>`:''}
      <p class="review-muted">Source version ${esc(draft.source_digest.slice(0,12))}</p><button class="review-primary" type="submit" ${saving||needsCheck||!currentScope()||(data.original_review_required&&!draft.original_reviewed)?'disabled':''}>${saving?'Saving…':'Save review'}</button>
      <p class="review-muted">Saves your assessment. No work is queued or started.</p><button class="review-cancel" type="button">Cancel</button>
      <div class="review-cancel-choice" hidden><p>Discard this unsaved review draft?</p><button class="review-keep" type="button">Keep editing</button><button class="review-discard" type="button">Discard draft</button></div></form>`;
  }
  async function save(event) {
    event.preventDefault();collect();if(saving)return;
    if(!draft.note.trim()){message='Add a short reason for this assessment.';render();reader.querySelector('textarea')?.focus();return;}
    const submitted={request_id:draft.request_id,source_key:document.source_key,source_digest:draft.source_digest,scope_id:scope,base_review_id:draft.base_review_id,disposition:draft.disposition,note:draft.note,links:draft.links.map(l=>({id:l.id,relation:l.relation}))};
    if(draft.proposal_job_id)submitted.proposal_job_id=draft.proposal_job_id;
    if(draft.proposal_reconciled)submitted.proposal_reconciled=true;
    if(data.original_review_required)submitted.original_reviewed=draft.original_reviewed===true;
    saving=true;message='';render();
    try {
      const receipt=await api(url,submitted);
      if(!live())return;
      forget();draft=null;editing=false;message='Review saved. No work was queued or started.';
      document.digest=receipt.review.source_digest;
      onSaved(document.digest);await load(scope);
    } catch(error) {
      if(!live())return;
      if(['library.source_changed','library.review_changed','library.scope_changed'].includes(error.message)) {
        try {data=await api(`${url}?scope=${encodeURIComponent(scope)}`);conflict=draft.base_review_id!==(data.current?.id||null);}
        catch(_error){message='Changes could not be loaded. Your draft is preserved; try again.';}
      } else if(error.message.startsWith('library.review_evidence_')){evidenceFailure={status:error.message.endsWith('changed')?'changed':'unavailable',changes:[]};message='Your edits are retained. Recheck implementation evidence, then keep your edits with the updated result.';}
      else message=error.message==='library.supporting_link_required'?'Add a supporting work link for this assessment.':error.message==='library.link_unavailable'?'A linked record is no longer available. Remove or replace it before saving.':'The save could not be confirmed. Your draft is preserved. Retry Save review safely.';
    } finally {saving=false;if(live())render();}
  }
  async function picker() {
    reader.closest('.materials-shell')?.classList.remove('materials-reviewing');
    const ticket=++pickerVersion;let selected=null,cursor=null,results=[],searchVersion=0;
    reader.innerHTML=`<div class="material-reader-toolbar"><button class="picker-back" type="button">Back to review</button></div><h2>Link existing work</h2><p class="review-muted">Choose a record and describe its relationship. This changes your draft only.</p><form class="review-link-search"><label class="sr-only" for="link-query">Search existing work</label><input id="link-query" name="q" type="search" placeholder="Search existing work…"><label class="sr-only" for="link-kind">Record type</label><select id="link-kind" name="kind"><option value="">All types</option><option>Idea</option><option>Work</option><option>Build</option></select><button type="submit">Search</button></form><p class="picker-status" role="status"></p><div class="picker-results"></div><button type="button" class="picker-more" hidden>Search older records</button><label class="review-relation">How does it relate?<select>${Object.entries(relations).map(([k,v])=>`<option value="${k}">${v}</option>`).join('')}</select></label><button type="button" class="review-primary picker-add" disabled>Add link to review</button>`;
    const form=reader.querySelector('form'),resultsArea=reader.querySelector('.picker-results'),status=reader.querySelector('.picker-status');
    const active=()=>live()&&ticket===pickerVersion&&form.isConnected;
    reader.querySelector('.picker-back').onclick=()=>{pickerVersion++;render();};
    async function search(append=false) {
      const searchTicket=++searchVersion;
      const params=new URLSearchParams(new FormData(form));if(append&&cursor)params.set('cursor',cursor);
      status.textContent='Finding records…';
      try {
        const found=await api(`/api/v1/library/links?${params}`);if(!active() || searchTicket!==searchVersion)return;
        results=append?[...results,...found.items]:found.items;cursor=found.next_cursor;
        status.textContent=results.length?`${results.length} matches in searched records.`:'No matches in this page. Try another term or search older records.';
        resultsArea.innerHTML=results.map((r,i)=>`<label class="picker-option"><input type="radio" name="work-target" value="${i}"><span><strong>${esc(r.title)}</strong><small>${esc(r.kind)}${r.status?' · '+esc(r.status):''}</small></span><a href="${esc(r.href)}" target="_blank" rel="noopener">Inspect</a></label>`).join('');
        reader.querySelector('.picker-more').hidden=!cursor;
        reader.querySelector('.picker-add').disabled=true;selected=null;
        resultsArea.onchange=e=>{selected=results[Number(e.target.value)];reader.querySelector('.picker-add').disabled=false;};
      } catch(_error){if(active())status.textContent='Existing work could not be loaded. Your review draft is preserved. Try Search again.';}
    }
    form.onsubmit=e=>{e.preventDefault();cursor=null;search();};form.elements.kind.onchange=()=>{cursor=null;search();};
    reader.querySelector('.picker-more').onclick=()=>search(true);
    reader.querySelector('.picker-add').onclick=()=>{
      if(selected){const relation=reader.querySelector('.review-relation select').value;draft.links=draft.links.filter(l=>l.id!==selected.id);draft.links.push({...selected,relation});draft.request_id=crypto.randomUUID();remember();pickerVersion++;render();}
    };
    await search();
  }
  await load();
}
