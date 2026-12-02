import { materialMarkdown } from './work-materials.js';

const esc=value=>String(value??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const relations={overlap:'Overlaps part of this proposal',reference:'Reference only',same_scope:'Represents the same scope'};
const ref=item=>({id:item.id,project_id:item.project_id,digest:item.digest,relation:item.relation||'overlap'});

export async function openComparison(reader,{document,scope,saved,selected,request,live,back,onChange,persist,onLinked,onPromote,state}) {
  const url=`/api/v1/library/materials/${document.id}/idea-draft`;
  let draft=saved,items=state.items||[],cursor=state.cursor||null,chosen=selected.map(x=>({...x}));
  let query=state.query??'',kind=state.kind??'',message='',busy=false,saving=false,inspection=null,confirming=false,version=0;
  const active=()=>live()&&reader.isConnected;
  reader.closest('.materials-shell')?.classList.add('materials-reviewing');
  const params=new URLSearchParams(location.hash.split('?')[1]||'');params.set('compare','1');
  history.replaceState({},'',`#/library?${params}`);
  const keep=()=>{Object.assign(state,{query,kind,items,cursor});onChange(chosen.map(ref));};
  const detail=item=>`<h3>${esc(item.title)}</h3><p class="review-muted">${esc(item.kind)}${item.status?' · '+esc(item.status):''}</p>${item.sections?.length?item.sections.map(s=>`<h4>${esc(s.label)}</h4><article class="material-prose">${materialMarkdown(s.text)}</article>`).join(''):'<p>No scope description is stored on this record.</p>'}${item.truncated?'<p class="review-warning">This is a bounded excerpt. Some stored detail is not shown.</p>':''}`;
  const options=value=>Object.entries(relations).map(([key,label])=>`<option value="${key}" ${key===value?'selected':''}>${label}</option>`).join('');
  function render() {
    if(!active())return;
    if(inspection){renderInspection();return;}
    reader.innerHTML=`<section class="library-comparison"><div class="material-reader-toolbar"><button class="comparison-back" type="button">Back to draft</button>${chosen.length?`<button class="comparison-jump" type="button">Review ${chosen.length} selection${chosen.length===1?'':'s'}</button>`:'<span>No selections</span>'}</div><h2>Check existing work</h2><p>Search titles and IDs in ${esc(draft.project_name)}. Inspect the scope before deciding.</p><p class="material-eyebrow">Your Idea</p><h3>${esc(draft.fields.title||'Untitled draft')}</h3><p class="review-muted">${esc(draft.fields.outcome)}</p>
      <form class="review-link-search"><label class="sr-only" for="comparison-query">Search existing work</label><input id="comparison-query" name="q" type="search" maxlength="300" placeholder="Title keywords or record ID" value="${esc(query)}"><label class="sr-only" for="comparison-kind">Record type</label><select id="comparison-kind" name="kind"><option value="">All types</option>${['Idea','Work','Build'].map(k=>`<option ${kind===k?'selected':''}>${k}</option>`).join('')}</select><button type="submit">Search</button></form>
      ${message?`<p role="status" class="review-message">${esc(message)}</p>`:''}
      <p class="review-muted">${items.length?`${items.length} record${items.length===1?'':'s'} shown${cursor?' · More results available':''}`:'No matching titles found in this project. Try fewer or different words. This does not establish whether the work is implemented.'}</p>
      <div class="comparison-results">${items.map((item,i)=>`<section class="comparison-record"><p class="material-eyebrow">${esc(item.kind)}${item.status?' · '+esc(item.status):''}</p><h3>${esc(item.title)}</h3><label class="comparison-selection"><input type="checkbox" aria-label="Keep ${esc(item.title)} as related work" data-select="${i}" ${chosen.some(x=>x.id===item.id&&x.project_id===item.project_id)?'checked':''} ${item.status==='Superseded record'?'disabled':''}>Keep as related work</label><div class="comparison-actions"><button data-inspect="${i}" type="button">Inspect ${esc(item.kind)}</button>${item.status!=='Superseded record'?`<button data-link="${i}" type="button">${item.kind==='Idea'?'Link instead':'Attach to work'}</button>`:''}</div></section>`).join('')}</div>
      ${cursor?'<button class="comparison-more" type="button">More matching records</button>':''}
      <section class="comparison-selected"><h3 tabindex="-1">Selected related work</h3>${chosen.length?chosen.map((item,i)=>`<div class="comparison-record"><strong>${esc(item.title||item.id)}</strong><p class="review-muted">${esc(item.status||item.kind||'Related record')}${item.changed?' · Record changed':''}</p><label>Relationship<select data-relation="${i}">${options(item.relation)}</select></label><button data-remove="${i}" type="button">Remove</button></div>`).join(''):'<p>No records selected.</p>'}</section>
      <p class="review-muted">Related work does not prove this scope is complete. Only your selections will be retained.</p><button class="review-primary comparison-promote" type="button">Review for backlog</button><button class="comparison-save" type="button">Save comparison</button><p class="review-muted">The next screen previews the Idea and automation consequences. No Idea is created here.</p></section>`;
    reader.querySelector('.comparison-back').onclick=()=>{keep();back();};
    reader.querySelector('.comparison-jump')?.addEventListener('click',()=>{const heading=reader.querySelector('.comparison-selected h3');heading.scrollIntoView({block:'start'});heading.focus({preventScroll:true});});
    const form=reader.querySelector('form');
    form.onsubmit=e=>{e.preventDefault();query=form.elements.q.value;kind=form.elements.kind.value;state.scroll=0;search(false);};
    reader.querySelector('.comparison-more')?.addEventListener('click',()=>search(true));
    reader.querySelectorAll('[data-select]').forEach(control=>control.onchange=()=>{
      const item=items[Number(control.dataset.select)];
      if(control.checked&&chosen.length>=12){message='Keep up to 12 related records.';render();return;}
      chosen=chosen.filter(x=>x.id!==item.id||x.project_id!==item.project_id);
      if(control.checked)chosen.push({...item,relation:item.kind==='Idea'?'overlap':'reference'});
      keep();render();
    });
    reader.querySelectorAll('[data-remove]').forEach(button=>button.onclick=()=>{chosen.splice(Number(button.dataset.remove),1);keep();render();});
    reader.querySelectorAll('[data-relation]').forEach(select=>select.onchange=()=>{chosen[Number(select.dataset.relation)].relation=select.value;keep();});
    reader.querySelectorAll('[data-inspect]').forEach(button=>button.onclick=()=>inspect(items[Number(button.dataset.inspect)],false));
    reader.querySelectorAll('[data-link]').forEach(button=>button.onclick=()=>inspect(items[Number(button.dataset.link)],true));
    reader.querySelector('.comparison-save').onclick=saveSelection;
    reader.querySelector('.comparison-promote').onclick=async()=>{if(busy)return;keep();busy=true;saving=true;message='Saving the draft before confirmation…';render();try{draft=await persist(chosen.map(ref));if(active())await onPromote();}catch(_){message='The draft could not be saved. Your selections are retained; return to the draft to review changes.';}finally{busy=false;saving=false;if(active())render();}};
    disable();
  }
  const disable=()=>{if(busy)reader.querySelectorAll('button,input,select,textarea').forEach(el=>{if(saving||!el.matches('.comparison-back,.inspection-back'))el.disabled=true;});};
  async function search(append) {
    if(busy)return;const ticket=++version;busy=true;message='Searching…';render();
    const params=new URLSearchParams({scope,draft_revision:draft.id,q:query,kind});
    if(append&&cursor)params.set('cursor',cursor);
    try {
      const result=await request(`${url}/matches?${params}`);if(!active()||ticket!==version)return;
      items=append?[...items,...result.items]:result.items;cursor=result.next_cursor;message='';keep();
    } catch(error){if(active())message=error.message==='library.draft_changed'?'The saved draft changed. Return to the draft and reload before comparing. Your selections are retained.':'Search could not be completed. Your draft and selections are retained. Try Search again.';}
    finally{busy=false;if(active())render();}
  }
  async function inspect(item,link) {
    if(busy)return;state.scroll=reader.scrollTop;busy=true;message='Loading record…';render();
    try{
      const params=new URLSearchParams({scope,draft_revision:draft.id,record_id:item.id,digest:item.digest});
      const result=await request(`${url}/matches?${params}`);if(!active())return;
      inspection=result.record;confirming=link;message='';
      if(state.link?.target?.id!==item.id||state.link?.target?.digest!==item.digest){
        state.link={request_id:crypto.randomUUID(),target:{...ref(item),relation:chosen.find(x=>x.id===item.id)?.relation||'overlap'},note:''};
      }
      if(!state.link.submission&&state.link.draft_revision!==draft.id){state.link.request_id=crypto.randomUUID();state.link.draft_revision=draft.id;}
    }catch(error){if(active())message=error.message==='library.comparison_record_changed'?'This record changed. Search again before choosing it.':'This record cannot be inspected. Access or the saved draft may have changed. Return to the draft or search again.';}
    finally{busy=false;if(active()){render();reader.scrollTop=0;}}
  }
  function renderInspection() {
    reader.innerHTML=`<section class="library-comparison"><button class="inspection-back" type="button">Back to matches</button><h2>${confirming?'Attach this source to existing work?':'Inspect existing work'}</h2>${detail(inspection)}
      ${confirming?`<p>Attach the reviewed source and Idea draft to this record. Your draft is retained.</p><form class="comparison-confirm"><label>Relationship<select name="relation">${options(state.link.target.relation)}</select></label><label>Why attach this source?<textarea name="note" required maxlength="3000" rows="4">${esc(state.link.note)}</textarea></label><p class="review-muted">This adds a source reference. It does not change scope, start work, or grant approval.${inspection.status==='Retired'?' It remains retired.':''}</p><button class="review-primary" type="submit" ${inspection.superseded?'disabled':''}>Confirm link</button></form>`:!inspection.superseded?'<button class="inspection-link" type="button">Attach to this work</button>':''}
      ${message?`<p class="review-message" role="status">${esc(message)}</p>`:''}</section>`;
    reader.querySelector('.inspection-back').onclick=()=>{inspection=null;confirming=false;render();reader.scrollTop=state.scroll||0;};
    reader.querySelector('.inspection-link')?.addEventListener('click',()=>{confirming=true;render();});
    const form=reader.querySelector('form');
    if(form){
      form.oninput=form.onchange=()=>{
        if(state.link.note!==form.elements.note.value||state.link.target.relation!==form.elements.relation.value){state.link.request_id=crypto.randomUUID();delete state.link.submission;}
        state.link.note=form.elements.note.value;state.link.target.relation=form.elements.relation.value;keep();
      };
      form.onsubmit=confirmLink;
    }
    disable();
  }
  async function saveSelection() {
    if(busy)return;keep();busy=true;saving=true;message='Saving comparison…';render();
    try{draft=await persist(chosen.map(ref));if(active())message='Comparison saved. Your draft is retained; no Idea was created.';}
    catch(error){if(active())message=['library.comparison_record_changed','library.link_unavailable'].includes(error.message)?'A selected record changed or is unavailable. Remove it and search again before saving.':'The save could not be confirmed. Selections are retained. Retry safely, or return to the draft if another version was saved.';}
    finally{busy=false;saving=false;if(active())render();}
  }
  async function confirmLink(event) {
    event.preventDefault();if(busy)return;
    if(!state.link.note.trim()){message='Explain why this existing Idea represents the work.';render();return;}
    busy=true;saving=true;message='Saving link…';render();
    try{
      draft=await persist(chosen.map(ref));
      state.link.submission??={request_id:state.link.request_id,source_key:document.source_key,
        scope_id:scope,base_draft_id:draft.id,review_id:draft.review_id,target:{...state.link.target},note:state.link.note};
      keep();await request(`${url}/link-existing`,state.link.submission);
      if(active()){state.link=null;keep();onLinked();}
    }catch(error){if(active())message=['library.draft_changed','library.draft_review_stale','library.comparison_record_changed'].includes(error.message)?'The draft, review, or record changed. Your draft is retained. Return and review the current version before linking.':'The link could not be confirmed. The draft is retained. Retry safely; the existing Idea is not modified.';}
    finally{busy=false;saving=false;if(active())render();}
  }
  render();
  if(!items.length)await search(false);
}
