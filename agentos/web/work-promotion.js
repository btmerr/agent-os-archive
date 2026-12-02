const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const labels={outcome:'Outcome',success_criteria:'Success criteria',included_scope:'Included scope',excluded_scope:'Excluded scope',constraints:'Constraints',dependencies:'Dependencies'};

export async function openPromotion(reader,{document,scope,draft,namespace,request,live,back}) {
  const url=`/api/v1/library/materials/${document.id}/idea-draft/promotion`;
  const storageKey=`library-promotion:${namespace}:${draft.draft_id}:${draft.project_id}`;
  let data=null,pending=null,busy=false,message='',checkout='';
  const active=()=>live()&&reader.isConnected;
  const params=new URLSearchParams(location.hash.split('?')[1]||'');params.set('promotion','1');
  history.replaceState({},'',`#/library?${params}`);
  reader.closest('.materials-shell')?.classList.add('materials-reviewing');
  try{pending=JSON.parse(sessionStorage.getItem(storageKey)||'null');}catch(_){pending=null;}
  const forget=()=>{pending=null;try{sessionStorage.removeItem(storageKey);}catch(_){}};
  function receipt(result,changed=false) {
    forget();
    reader.innerHTML=`<section class="library-promotion"><button class="promotion-back" type="button">Back to draft</button><p class="material-eyebrow">Added to backlog</p><h2>${esc(result.idea_title)}</h2><p>Current Idea status: ${esc(result.status||'Unavailable')}</p><a class="review-primary" href="${esc(result.href)}">Open Idea</a><p>${changed?'This draft has changed since it was added. Use the existing Idea’s normal revision flow; this action will not create a duplicate.':'The Idea and source receipt are saved.'}</p><p class="review-muted">Source version ${esc(result.source_digest.slice(0,12))} · ${esc(new Date(result.saved_at).toLocaleString())}</p><p class="review-muted">Planning and execution follow existing permissions. No new permission was granted.</p></section>`;
    reader.querySelector('.promotion-back').onclick=back;
  }
  function render() {
    if(!active())return;
    if(data?.existing){receipt(data.existing,data.draft_changed);return;}
    if(!data){
      reader.innerHTML=`<section class="library-promotion"><button class="promotion-back" type="button">Back to draft</button><h2>Confirmation unavailable</h2><p role="alert">${esc(message||'The draft is retained. Try again when the source and permissions are available.')}</p><button class="promotion-retry" type="button">Refresh confirmation</button></section>`;
      reader.querySelector('.promotion-back').onclick=back;reader.querySelector('.promotion-retry').onclick=()=>load();return;
    }
    const d=data.draft;
    reader.innerHTML=`<section class="library-promotion"><button class="promotion-back" type="button">Back to draft</button><h2>Add to backlog</h2><p>Review the scope and what happens next.</p><h3>${esc(d.fields.title||'Untitled draft')}</h3><dl><dt>Project</dt><dd>${esc(d.project_name)}</dd><dt>Created by</dt><dd>You</dd></dl>
      <h4>Outcome</h4><p class="promotion-copy">${esc(d.fields.outcome)}</p><details><summary>Success criteria and scope</summary>${Object.entries(labels).filter(([key])=>key!=='outcome').map(([key,label])=>`<h4>${label}</h4><p class="promotion-copy">${esc(d.fields[key])||'Not specified'}</p>`).join('')}</details>
      <h3>Source & review</h3><p>${esc(d.source_title)} · ${esc(d.scope_title)}</p><p class="review-muted">Reviewed version ${esc(d.source_digest.slice(0,12))} is retained with the preparation draft. The original source stays in its current project.</p><details><summary>Read saved review</summary><p>${esc(d.review_note)}</p><p class="review-muted">${esc(d.reviewer===data.actor?'You':d.reviewer)} · ${esc(new Date(d.reviewed_at).toLocaleString())}</p></details>
      <h3>Related work</h3>${d.related_work?.length?d.related_work.map(r=>`<p>${esc(r.title)} · ${esc(r.relation.replaceAll('_',' '))}</p>`).join(''):'<p>No selected references.</p>'}
      ${data.linked_alternatives?.length?`<div class="review-warning"><strong>This draft was linked to existing work</strong>${data.linked_alternatives.map(link=>`<p>${esc(link.target.title)}</p>`).join('')}<p>Adding now creates a separate Idea. It will not revise the linked work.</p></div>`:''}
      <label class="promotion-repository">Repository checkout<select>${data.repositories.length!==1?'<option value="">Choose a registered checkout</option>':''}${data.repositories.map(r=>`<option value="${esc(r.id)}" ${r.id===data.repository?.id?'selected':''}>${esc(data.repositories.length===1?r.label:r.root)}</option>`).join('')}</select></label>${data.repository?`<details><summary>Repository location</summary><p class="promotion-copy">${esc(data.repository.root)}</p></details>`:''}
      ${!data.repositories.length?'<p role="alert">This project has no registered repository checkout on this host.</p>':''}
      ${data.automation?`<section class="promotion-consequence"><h3>What happens next</h3><p>A queued Idea will be created.</p><p>${esc(data.automation.planning)}</p><p>${esc(data.automation.execution)}</p><p class="review-muted">${esc(data.automation.note)}</p></section>`:''}
      ${data.errors.length?`<div class="review-warning" role="alert"><strong>Complete the draft first</strong>${data.errors.map(e=>`<p>${esc(labels[e.field]||e.field)}: ${esc(e.message)}</p>`).join('')}</div>`:''}
      ${message?`<p class="review-message" role="status">${esc(message)}</p>`:''}
      <button class="review-primary promotion-add" type="button" ${busy||!data.ready?'disabled':''}>${busy?'Adding…':pending?'Retry Add to backlog':data.linked_alternatives?.length?'Add separate Idea':'Add to backlog'}</button><button class="promotion-back" type="button">Keep as draft</button></section>`;
    reader.querySelectorAll('.promotion-back').forEach(el=>el.onclick=back);
    reader.querySelector('select').onchange=e=>{checkout=e.target.value;forget();load();};
    reader.querySelector('.promotion-add').onclick=add;
    if(busy)reader.querySelectorAll('button,select').forEach(el=>el.disabled=true);
  }
  async function load() {
    reader.innerHTML='<p role="status">Checking the draft, repository, and current permissions…</p>';
    try{
      const q=new URLSearchParams({scope,draft_revision:draft.id,checkout});
      const result=await request(`${url}?${q}`);if(!active())return;
      data=result;if(data.repository)checkout=data.repository.id;
    }catch(error){
      data=null;message=error.message==='library.candidate_sources_changed'?'A source behind this Idea changed. Return to the draft, open its source, and recheck the evidence. Your edits are retained.':error.message==='library.promotion_review_stale'?'The source or review changed. Return to the draft and reconcile its reviewed source before adding it.':error.message==='library.draft_changed'?'Another draft version was saved. Return to the draft and reload the current version.':['library.comparison_record_changed','library.link_unavailable'].includes(error.message)?'A selected reference changed or is unavailable. Return to the draft and check existing work before adding it.':'The repository or permission checks could not be completed. Your draft is retained.';
      if(error.message.startsWith('library.review_evidence_'))message='Implementation evidence changed or is unavailable. Return to the review and recheck it, then keep this draft with the updated review. Your scope and edits are retained.';
    }
    if(active())render();
  }
  async function add() {
    if(busy||!data?.ready)return;
    pending??={request_id:crypto.randomUUID(),source_key:document.source_key,scope_id:scope,
      draft_revision:draft.id,checkout:data.repository.id,preview_digest:data.preview_digest};
    try{sessionStorage.setItem(storageKey,JSON.stringify(pending));}catch(_){}
    busy=true;message='';render();
    try{
      const result=await request(url,pending);if(!active())return;
      receipt(result.result);
    }catch(error){
      if(!active())return;
      if(['library.promotion_context_changed','library.promotion_already_exists','library.promotion_incomplete'].includes(error.message)){
        forget();message='The confirmation changed. Review the current details before confirming again.';await load();
      }else if(error.message.startsWith('library.review_evidence_')){
        forget();data=null;message='Implementation evidence is no longer current. Return to the review and recheck it. Your draft is retained.';render();
      }else if(['library.draft_changed','library.promotion_review_stale'].includes(error.message)){
        forget();data=null;message='The draft or review changed. Return to the draft and review the latest version.';render();
      }else{message='The result could not be confirmed. Your draft is retained. Retry safely; the same request will not create a duplicate Idea.';render();}
    }finally{busy=false;if(active()&&reader.querySelector('.promotion-add')){reader.querySelectorAll('button,select').forEach(el=>el.disabled=false);reader.querySelector('.promotion-add').disabled=!data?.ready;reader.querySelector('.promotion-add').textContent=pending?'Retry Add to backlog':data.linked_alternatives?.length?'Add separate Idea':'Add to backlog';}}
  }
  await load();
}
