import {materialMarkdown} from './work-materials.js';
import {evidenceNeedsReview,evidenceWarning} from './work-library-freshness.js';

const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={worth_pursuing:'Worth pursuing',deferred:'Deferred',already_covered:'Already covered',superseded:'Superseded',not_pursuing:'Not pursuing'};

export async function openAgentReview(reader,document,{scope,scopeTitle,namespace,request,live,back,useProposal,jobId=null,keepEdits=false}) {
  const url=`/api/v1/library/materials/${document.id}/agent-review`;
  const key=`library-agent-review:${namespace}:${document.source_key}:${document.id}:${scope}`;
  let data=null,message='',busy=false,checkout='',pending=null,selected=new Set();
  try {pending=JSON.parse(sessionStorage.getItem(key)||'null');} catch(_error) {}
  const route=new URLSearchParams(location.hash.split('?')[1]||'');route.set('agentReview','1');
  history.replaceState({},'',`#/library?${route}`);
  const leave=()=>{const p=new URLSearchParams(location.hash.split('?')[1]||'');p.delete('agentReview');history.replaceState({},'',`#/library?${p}`);back();};
  const remember=()=>{try{pending?sessionStorage.setItem(key,JSON.stringify(pending)):sessionStorage.removeItem(key);}catch(_error){message='Keep this tab open: this device could not retain the request.';}};
  async function load(){
    try {data=await request(`${url}?scope=${encodeURIComponent(scope)}${jobId?'&job_id='+encodeURIComponent(jobId):''}`);if(!live())return;checkout=checkout||data.repositories[0]?.id||'';
      if(pending&&data.job?.request_id===pending.request_id){pending=null;remember();}render();
      if(['queued','running'].includes(data.job?.status))setTimeout(()=>{if(live())load();},2000);
    }catch(_error){if(live()){message='The review could not be loaded. Your saved work is unchanged.';render();}}
  }
  function evidence(bundle,ids){return ids.map(id=>{const e=bundle.evidence.find(x=>x.id===id);return e?`<details><summary>${esc(e.title)}</summary><p class="review-muted">${esc(e.kind)} · ${esc(e.commit?.slice(0,12)||e.digest?.slice(0,12))}</p><article class="material-prose">${materialMarkdown(e.text)}</article></details>`:'';}).join('');}
  function render(){
    if(!live())return;
    const job=data?.job,result=job?.result,p=result?.proposal,bundle=result?.bundle||job?.bundle;
    const active=['queued','running'].includes(job?.status);
    reader.innerHTML=`<section class="agent-review"><button type="button" class="agent-back">Back to review</button><h2>Agent review</h2><p>${esc(document.title)}</p>
      ${message?`<p role="alert">${esc(message)}</p>`:''}
      ${evidenceWarning(job?.evidence_freshness)}
      ${p?`<p class="review-muted">${useProposal?'Proposal · Not saved as your review':'Original agent proposal · Retained separately'}</p><section class="agent-recommendation"><h3>${esc(labels[p.disposition])}</h3><p>${esc(p.reason)}</p></section>
        <h3>Evidence</h3>${p.claims.map(c=>`<section><p>${esc(c.text)}</p>${evidence(bundle,c.evidence_ids)}</section>`).join('')}
        <h3>Remaining work</h3><p>${esc(p.remaining_work||'No remaining scope proposed. Check the evidence before accepting this assessment.')}</p>
        <h3>Suggested related work</h3>${p.related_ids.length?p.related_ids.map(id=>{const r=bundle.related_work.find(x=>x.id===id);return `<label class="picker-option"><input type="checkbox" data-related="${esc(id)}" ${selected.has(id)?'checked':''}><span>${esc(r.title)}<small>${esc(r.kind)} · Possible overlap</small></span></label><a href="${esc(r.href)}" target="_blank" rel="noopener">Inspect work</a>`;}).join(''):'<p>No matches proposed in the searched scope.</p>'}<p class="review-muted">Select only the references you want to keep. A match is not proof of completion.</p>
        <details><summary>Review coverage and limits</summary><p>Repository version ${esc(bundle.repository_commit?.slice(0,12)||'unavailable')}</p>${[...bundle.limits,...p.uncertainties].map(x=>`<p>${esc(x)}</p>`).join('')}<p>Prepared by ${esc(result.engine)} · ${esc(result.model)}</p></details>
        ${job.source_changed?'<p role="alert">The source changed. This proposal is retained. Review the current source and run a new review before using it.</p>':''}
        ${useProposal?`<button class="review-primary agent-use" type="button" ${job.source_changed||evidenceNeedsReview(job.evidence_freshness)?'disabled':''}>${keepEdits?'Keep my edits with updated evidence':'Use proposal'}</button><p class="review-muted">${keepEdits?'Keeps your assessment and selected links. Only its evidence binding is updated.':'Opens an editable review. Nothing is queued.'}</p>`:'<p class="review-muted">Your edits are preserved. Return to your review to continue editing.</p>'}
        <button class="agent-back" type="button">Review manually</button>`:
        active?`<p role="status">${job.status==='queued'?'Queued for review':'Reviewing source and evidence…'}</p><p>You can leave this page and return to the same review.</p><button class="agent-cancel" type="button">Cancel review</button>`:
        `<p>${job?'The previous review ended without a completed proposal. Its captured evidence is retained.':'Get a proposed assessment, cited evidence, and remaining scope.'}</p>${bundle?`<details><summary>Captured evidence</summary>${evidence(bundle,bundle.evidence.map(e=>e.id))}</details>`:''}`}
      ${!active&&useProposal?`<div class="agent-review-start"><p class="review-muted">Review scope: ${esc(bundle?.scope_title||scopeTitle)}</p>
        <label>Repository to check<select class="agent-checkout">${(data?.repositories||[]).map(r=>`<option value="${esc(r.id)}" ${checkout===r.id?'selected':''}>${esc(r.root)}</option>`).join('')}</select></label>
        <p>Uses Claude to review this source and a bounded sample of committed repository files. It saves a proposal only.</p>
        <button class="${p&&!evidenceNeedsReview(job?.evidence_freshness)?'':'review-primary '}agent-start" type="button" ${busy||!data?.available||!checkout?'disabled':''}>${busy?'Starting…':pending?'Retry unconfirmed request':job?'Recheck source and evidence':'Review with agent'}</button>
        ${!data?.available?'<p>Agent review needs the configured Claude provider and native storage.</p>':''}</div>`:''}
      ${!data?'<button class="agent-retry" type="button">Retry loading review</button>':''}</section>`;
    reader.querySelectorAll('.agent-back').forEach(b=>b.onclick=leave);
    reader.querySelector('.agent-retry')?.addEventListener('click',load);
    reader.querySelector('.agent-checkout')?.addEventListener('change',e=>{checkout=e.target.value;});
    reader.querySelectorAll('[data-related]').forEach(c=>c.onchange=()=>c.checked?selected.add(c.dataset.related):selected.delete(c.dataset.related));
    reader.querySelector('.agent-use')?.addEventListener('click',()=>{const q=new URLSearchParams(location.hash.split('?')[1]||'');q.delete('agentReview');history.replaceState({},'',`#/library?${q}`);useProposal(job,[...selected]);});
    reader.querySelector('.agent-start')?.addEventListener('click',start);
    reader.querySelector('.agent-cancel')?.addEventListener('click',async()=>{
      try{data=await request(url+'/cancel',{scope_id:scope,job_id:job.job_id});message='Review cancelled. No assessment was saved.';render();}
      catch(_error){message='Cancellation could not be confirmed. Reload the review to check its state.';render();}
    });
  }
  async function start(){
    if(busy)return;busy=true;message='';
    pending=pending||{request_id:crypto.randomUUID(),source_key:document.source_key,source_digest:document.digest,scope_id:scope,checkout};remember();render();
    try{data=await request(url,pending);pending=null;remember();selected.clear();await load();}
    catch(error){const messages={
      'library.source_changed':'The source changed. Return to the source and reopen its current version.',
      'library.review_already_running':'A review is already running in this project. Finish or cancel it before starting another.',
      'library.review_scope_too_large':'This document is too long for one review. Return and choose a named section.',
      'library.repository_unavailable':'That repository is no longer available. Reload the review to select a current checkout.',
      'library.review_provider_unavailable':'The configured Claude provider is unavailable. Your saved work is unchanged.'};
      message=messages[error.message]||(error.status===403?'You no longer have permission to start this review.':'The request could not be confirmed. Retry with the same request to recover it.');
      if(messages[error.message]||error.status===403){pending=null;remember();}}
    finally{busy=false;if(live())render();}
  }
  await load();
}
