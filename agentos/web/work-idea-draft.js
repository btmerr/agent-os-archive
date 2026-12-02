import { materialMarkdown } from './work-materials.js';
import { openComparison } from './work-comparison.js';
import { openPromotion } from './work-promotion.js';
import {evidenceWarning} from './work-library-freshness.js';

const escape = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fields = {title:'Title',outcome:'Outcome',success_criteria:'Success criteria',included_scope:'Included scope',excluded_scope:'Excluded scope',constraints:'Constraints',dependencies:'Dependencies'};

export async function openIdeaDraft(reader, document, {scope, live, back, request}) {
  const url=`/api/v1/library/materials/${document.id}/idea-draft`;
  const params=new URLSearchParams(location.hash.split('?')[1] || '');params.set('panel','prepare');params.set('scope',scope);
  history.replaceState({},'',`#/library?${params}`);
  let data, draft, busy=false, dirty=false, message='', conflict=null, showSource=false, retainedBinding=null, saveError=null;
  let comparisonState={},comparisonVersion=0;
  const rawRefs=items=>(items||[]).map(({id,project_id,digest,relation})=>({id,project_id,digest,relation}));
  const active=()=>live() && reader.isConnected;
  const syncSource=digest=>{
    if(!digest||document.digest===digest)return;
    document.digest=digest;
    const state=new URLSearchParams(location.hash.split('?')[1]||'');state.set('digest',digest);
    history.replaceState({},'',`#/library?${state}`);
  };
  const storageKey=()=>`library-idea-draft:${data.namespace}:${document.source_key}:${document.id}:${scope}`;
  const remember=()=>{try{sessionStorage.setItem(storageKey(),JSON.stringify({body:draft,binding:bound()}));}catch(_){message='This device cannot retain unsaved edits. Save the draft before leaving.';}};
  const forget=()=>{try{sessionStorage.removeItem(storageKey());}catch(_){/* Durable save still holds. */}};
  const bound=()=>retainedBinding || data.draft || data.review;
  const needsReview=()=>!data.draft && (data.review?.id!==draft?.review_id || data.review?.source_changed || data.review?.disposition!=='worth_pursuing');
  const fresh=()=>({request_id:crypto.randomUUID(),source_key:document.source_key,scope_id:scope,
    review_id:data.draft?.review_id || data.review.id,base_draft_id:data.draft?.id || null,
    project_id:data.draft?.project_id || data.source_project,
    related_work:rawRefs(data.draft?.related_work),
    fields:data.draft?{...data.draft.fields}:Object.fromEntries(Object.keys(fields).map(k=>[k,k==='title'?(scope==='document'?document.title:data.review.scope_title):k==='outcome'?data.review.note:'']))});
  function collect() {
    const form=reader.querySelector('.idea-draft-form');if(!form||!draft)return;
    const values=Object.fromEntries(Object.keys(fields).map(k=>[k,form.elements[k].value]));
    const project=form.elements.project_id.value;
    if(Object.keys(fields).some(key=>values[key]!==draft.fields[key])||project!==draft.project_id){
      message='';
      if(project!==draft.project_id){draft.related_work=[];comparisonState={};message='Project changed. Compare existing work again in the selected project.';}
      draft.fields=values;draft.project_id=project;draft.request_id=crypto.randomUUID();dirty=true;remember();
      reader.querySelector('.idea-draft-state').textContent='Unsaved changes';
      reader.querySelector('button[type=submit]').disabled=busy||!data.can_edit||Boolean(conflict)||needsReview();
      reader.querySelector('.draft-compare').textContent='Save & check existing work';
    }
  }
  async function load() {
    reader.innerHTML='<p role="status">Loading Idea draft…</p>';
    try {
      data=await request(`${url}?scope=${encodeURIComponent(scope)}`);if(!active())return;
      try{comparisonState=JSON.parse(sessionStorage.getItem(storageKey()+':comparison')||'{}');}catch(_){comparisonState={};}
      syncSource(data.current_source_digest);
      let local;try{local=JSON.parse(sessionStorage.getItem(storageKey())||'null');}catch(_){local=null;}
      const recovered=local?.body && local?.binding && Object.keys(fields).every(k=>typeof local.body.fields?.[k]==='string');
      if(!recovered && !data.draft && (!data.review || data.review.disposition!=='worth_pursuing' || data.review.source_changed)){
        reader.innerHTML='<h2>Review this scope first</h2><p>Save a current Worth pursuing review before preparing an Idea.</p><button type="button">Back to review</button>';
        reader.querySelector('button').onclick=back;return;
      }
      if(recovered && local.body.request_id!==data.draft?.request_id){
        draft=local.body;retainedBinding=local.binding;dirty=true;
        if(draft.base_draft_id!==(data.draft?.id||null))conflict=data.draft;
      } else {draft=fresh();if(recovered){forget();message='Your previous save was confirmed.';}}
      draft.related_work ??= rawRefs(data.draft?.related_work);
      render();
      if(params.get('promotion')==='1'&&data.draft&&!conflict&&!needsReview())await promote();
      else if(params.get('compare')==='1'&&data.draft&&!conflict&&!needsReview())await compare(true);
    } catch(_error) {
      if(!active())return;
      reader.innerHTML='<h2>Draft unavailable</h2><p role="alert">Your saved draft has not been removed. Check your connection or source access, then try again.</p><button class="draft-retry" type="button">Try again</button><button class="draft-back" type="button">Back to review</button>';
      reader.querySelector('.draft-retry').onclick=load;reader.querySelector('.draft-back').onclick=back;
    }
  }
  const field=(key,rows=3)=>`<label>${fields[key]}${key==='title'?`<input name="title" maxlength="300" value="${escape(draft.fields.title)}">`:`<textarea name="${key}" rows="${rows}" maxlength="10000">${escape(draft.fields[key])}</textarea>`}</label>`;
  function render() {
    if(!active())return;
    const saved=data.draft, binding=bound(), changed=binding.source_changed || binding.review_changed;
    reader.closest('.materials-shell')?.classList.add('materials-reviewing');
    const projectKnown=data.destinations.some(p=>p.id===draft.project_id);
    reader.innerHTML=`<div class="review-workspace idea-draft-workspace"><section class="review-original" aria-label="Reviewed source"><p class="material-eyebrow">${escape(document.title)}</p><h3>${escape(binding.scope_title)}</h3><p class="review-muted">Reviewed version · ${escape(binding.source_digest.slice(0,12))}</p><article class="material-prose">${materialMarkdown(binding.source_snapshot)}</article></section><section class="review-assessment">
      <div class="material-reader-toolbar"><button type="button" class="draft-back">Back to review</button><span class="idea-draft-state">${dirty?'Unsaved changes':saved?'Saved draft':'New draft'}</span></div>
      <h2>Prepare an Idea</h2><p class="review-muted">Turn the useful part into clear work.</p>
      <div class="idea-draft-provenance"><strong>${escape(document.title)} · ${escape(binding.scope_title)}</strong><button type="button" class="draft-source">${showSource?'Hide source':'View source'}</button><p class="review-muted">Worth pursuing · Saved review</p></div>
      ${showSource?`<article class="material-prose draft-source-text">${materialMarkdown(binding.source_snapshot)}</article>`:''}
      ${changed?'<p class="review-warning" role="status">The source or review has changed. This draft keeps its reviewed version. Review changes before adding it to the backlog.</p>':''}
      ${evidenceWarning(data.review?.evidence_freshness)}
      ${saved&&changed&&data.review?.disposition==='worth_pursuing'&&!data.review.source_changed?`<div class="review-warning"><details><summary>Compare the latest review and source</summary><p>${escape(data.review.note)}</p><article class="material-prose">${materialMarkdown(data.review.source_snapshot)}</article></details><button class="draft-reconcile" type="button">Keep draft with latest review</button></div>`:''}
      ${needsReview()?`<div class="review-warning" role="alert"><strong>The reviewed source changed before this draft was saved</strong><p>Your edits are retained. Compare the attached source with the latest review before updating this draft.</p><details><summary>Latest reviewed source</summary><p>${escape(data.review?.note||'No current review')}</p><article class="material-prose">${materialMarkdown(data.review?.source_snapshot||'Review this scope first.')}</article></details>${data.review?.disposition==='worth_pursuing'&&!data.review.source_changed?'<button class="draft-rebind" type="button">Keep my edits with the latest review</button>':'<p>Return to the review and save a current Worth pursuing assessment.</p>'}</div>`:''}
      ${message?`<p role="status" class="review-message">${escape(message)}</p>`:''}
      ${conflict?`<div class="review-warning" role="alert"><strong>Another draft version was saved</strong><p>Your edits are preserved. Compare the saved version before keeping your edits.</p><details open><summary>Latest saved version</summary>${Object.keys(fields).map(k=>`<strong>${fields[k]}</strong><p>${escape(conflict.fields[k])||'—'}</p>`).join('')}<p>Project: ${escape(conflict.project_name)}</p></details><button type="button" class="draft-rebase">Keep my edits on the latest version</button></div>`:''}
      ${conflict?`<div class="review-warning"><strong>Latest saved related work</strong><p>${(conflict.related_work||[]).map(item=>escape(item.title)+' · '+escape(item.relation.replaceAll('_',' '))).join('<br>')||'No selected records.'}</p></div>`:''}
      <form class="review-form idea-draft-form">${field('title')}
      <label>Project<select name="project_id">${!projectKnown?'<option value="">Choose an available project</option>':''}${data.destinations.map(p=>`<option value="${escape(p.id)}" ${p.id===draft.project_id?'selected':''}>${escape(p.name)}</option>`).join('')}</select></label>
      ${field('outcome')}${field('success_criteria',4)}
      <details class="idea-draft-details"><summary>Scope, constraints & dependencies</summary>${['included_scope','excluded_scope','constraints','dependencies'].map(k=>field(k)).join('')}</details>
      <p class="review-muted">${draft.related_work?.length||0} selected related record${draft.related_work?.length===1?'':'s'}.</p><button class="review-primary draft-compare" type="button" ${busy||!data.can_edit||conflict||needsReview()?'disabled':''}>${dirty||!saved?'Save & check existing work':'Check existing work'}</button>
      ${saved?'<button class="draft-promotion" type="button">Review for backlog</button>':''}
      <button class="draft-save" type="submit" ${busy||!data.can_edit||conflict||needsReview()||(!dirty&&saved)?'disabled':''}>${busy?'Saving…':saved?'Save changes':'Save draft'}</button>
      <p class="review-muted">A draft does not enter the backlog or start work. You can finish it later.</p>
      ${saved?`<p class="review-muted">Saved ${escape(new Date(saved.saved_at).toLocaleString())} · ${escape(saved.saved_by===data.viewer?'by you':saved.saved_by)}</p>`:''}
      ${!data.can_edit?'<p>Only a project owner can save this draft.</p>':''}</form>
      <details><summary>Attached review</summary><p>${escape(binding.review_note || binding.note)}</p><p class="review-muted">${escape(binding.reviewer)} · Source version ${escape(binding.source_digest.slice(0,12))}</p><p class="review-muted">${binding.links.length} related records retained from the review.</p></details></section></div>`;
    reader.querySelector('.draft-back').onclick=()=>{collect();back();};
    reader.querySelector('.draft-source').onclick=()=>{collect();showSource=!showSource;render();};
    reader.querySelector('form').oninput=collect;reader.querySelector('form').onchange=collect;
    reader.querySelector('form').onsubmit=save;
    reader.querySelector('.draft-compare').onclick=()=>compare(false);
    reader.querySelector('.draft-promotion')?.addEventListener('click',async()=>{collect();if(!dirty||await save({preventDefault(){}}))await promote();});
    reader.querySelector('.draft-rebase')?.addEventListener('click',()=>{collect();draft.base_draft_id=conflict.id;conflict=null;dirty=true;draft.request_id=crypto.randomUUID();remember();render();});
    reader.querySelector('.draft-rebind')?.addEventListener('click',()=>{collect();draft.review_id=data.review.id;retainedBinding=null;draft.request_id=crypto.randomUUID();dirty=true;remember();render();});
    reader.querySelector('.draft-reconcile')?.addEventListener('click',()=>{collect();draft.review_id=data.review.id;draft.rebind_review=true;retainedBinding=data.review;draft.request_id=crypto.randomUUID();dirty=true;message='Draft bound to the latest review. Save to confirm; your edited scope is unchanged.';remember();render();});
    if(busy)reader.querySelectorAll('button,input,textarea,select').forEach(el=>el.disabled=true);
    else if(!data.can_edit)reader.querySelectorAll('input,textarea,select').forEach(el=>el.disabled=true);
  }
  async function save(event) {
    event.preventDefault();collect();if(busy||conflict||needsReview())return;
    if(!draft.project_id){message='Choose an available destination project.';render();return;}
    remember();busy=true;message='';saveError=null;render();
    try {
      const result=await request(url,draft);if(!active())return;
      data.draft=result.draft;syncSource(result.current_source_digest);retainedBinding=null;forget();draft=fresh();dirty=false;
      message='Draft saved. Reopen this review on any device to continue. No work was queued.';
      return true;
    } catch(error) {
      if(!active())return;
      saveError=error.message;
      if(error.message==='library.draft_changed'){
        try{const latest=await request(`${url}?scope=${encodeURIComponent(scope)}`);conflict=latest.draft;}
        catch(_){message='The newer version could not be loaded. Your edits are retained; retry saving.';}
      } else if(error.message==='library.draft_review_stale'){
        retainedBinding=bound();try{data=await request(`${url}?scope=${encodeURIComponent(scope)}`);}catch(_){}
        message='The review changed before this draft was saved. Your edits are retained.';
      } else message=['library.comparison_record_changed','library.link_unavailable'].includes(error.message)?'A selected record changed. Use Check existing work to remove or reselect it; your edited scope is retained.':error.message==='library.draft_destination_unavailable'?'Project access changed. Your edits are retained. Return to the review and reopen this draft to choose an available project.':'The save could not be confirmed. Your edits are retained on this device. Retry Save safely.';
    } finally {busy=false;if(active())render();}
  }
  async function compare(resume) {
    collect();if(busy||conflict||needsReview()||!data.can_edit)return;
    if(!resume&&(dirty||!data.draft)&&!await save({preventDefault(){}})&&!['library.comparison_record_changed','library.link_unavailable'].includes(saveError))return;
    if(!data.draft)return;
    if(resume&&draft.project_id!==data.draft.project_id){message='Save the chosen project before comparing its work.';render();return;}
    if(comparisonState.project_id!==data.draft.project_id)comparisonState={project_id:data.draft.project_id};
    const ticket=++comparisonVersion;
    const changed=refs=>{
      if(JSON.stringify(refs)!==JSON.stringify(draft.related_work||[])){
        draft.related_work=refs;draft.request_id=crypto.randomUUID();dirty=true;message='';remember();
      }
      try{sessionStorage.setItem(storageKey()+':comparison',JSON.stringify(comparisonState));}catch(_){}
    };
    await openComparison(reader,{document,scope,saved:{...data.draft,fields:draft.fields},
      selected:(draft.related_work||[]).map(ref=>({...((data.draft.related_work||[]).find(x=>x.id===ref.id)||comparisonState.items?.find(x=>x.id===ref.id)||{}),...ref})),
      request,live:()=>active()&&ticket===comparisonVersion,state:comparisonState,onChange:changed,onPromote:promote,
      back:()=>{comparisonVersion++;const p=new URLSearchParams(location.hash.split('?')[1]||'');p.delete('compare');history.replaceState({},'',`#/library?${p}`);render();},
      persist:async refs=>{
        changed(refs);if(!dirty)return data.draft;
        remember();const result=await request(url,draft);data.draft=result.draft;
        syncSource(result.current_source_digest);forget();retainedBinding=null;draft=fresh();dirty=false;
        return data.draft;
      },onLinked:()=>{comparisonVersion++;back();}});
  }
  async function promote() {
    if(!data.draft||!data.can_edit)return;
    const ticket=++comparisonVersion;
    await openPromotion(reader,{document,scope,draft:data.draft,namespace:data.namespace,request,
      live:()=>active()&&ticket===comparisonVersion,
      back:()=>{comparisonVersion++;const p=new URLSearchParams(location.hash.split('?')[1]||'');p.delete('promotion');p.delete('compare');params.delete('promotion');params.delete('compare');history.replaceState({},'',`#/library?${p}`);load();}});
  }
  await load();
}
