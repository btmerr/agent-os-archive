import {sourceRequest} from './work-library-sources.js';
import {referenceStatus} from './work-library-sections.js';

const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const member=d=>({id:d.id,source_id:d.source_id,source_key:d.source_key});
const read=key=>{try{return JSON.parse(sessionStorage.getItem(key)||'null');}catch(_){return null;}};
const write=(key,value)=>{try{sessionStorage.setItem(key,JSON.stringify(value));}catch(_){}};

export function candidateEvidence(doc){
  if(!doc.candidate_sources?.length)return '';
  const changed=doc.candidate_freshness?.some(r=>r.status!=='current');
  return `<section class="candidate-evidence"><h3>Sources behind this Idea</h3>${doc.candidate_sources.map(r=>`<p><a href="#/library?id=${r.id}&digest=${r.digest}">${esc(r.title)}</a> · ${esc(r.scope_title)}${doc.candidate_freshness?.find(f=>f.id===r.id)?.status==='changed'?' · Source changed':''}</p>`).join('')}
    ${changed?'<p class="review-warning" role="status">A source changed. Recheck its selected section before reviewing or promoting this Idea. Your saved draft stays intact.</p><button class="candidate-recheck" type="button">Recheck source evidence</button><p class="candidate-recheck-status" role="status"></p>':''}</section>`;
}

export function bindCandidateEvidence(reader,doc,onUpdated){
  const button=reader.querySelector('.candidate-recheck');if(!button)return;
  const request={id:doc.id,digest:doc.digest,request_id:crypto.randomUUID()};
  button.onclick=async()=>{
    button.disabled=true;const status=reader.querySelector('.candidate-recheck-status');status.textContent='Checking current source sections…';
    try{const result=await sourceRequest('/candidates/recheck',request);if(reader.contains(button))onUpdated(result.id,result.digest);}
    catch(e){status.textContent=e.message==='library.candidate_excerpt_changed'?'The exact passage or section changed. Inspect the source and prepare a new Idea with the updated passage. Your existing draft remains saved.':'Could not confirm the recheck. Your draft is unchanged; try again.';button.disabled=false;}
  };
}

export function organizationFilters(){
  return `<label><span class="sr-only">Review state</span><select name="state"><option value="">All review states</option><option value="not_reviewed">Not reviewed</option><option value="partly_reviewed">Partly reviewed</option><option value="needs_recheck">Needs recheck</option><option value="worth_pursuing">Worth pursuing</option><option value="already_covered">Already covered</option><option value="deferred">Deferred</option><option value="superseded">Superseded</option><option value="not_pursuing">Not pursuing</option></select></label>
    <label><span class="sr-only">Backlog links</span><select name="work"><option value="">All backlog states</option><option value="prepared">Idea prepared</option><option value="promoted">Added to backlog</option><option value="linked">Linked to work</option><option value="unlinked">No linked work</option></select></label>
    <label><span class="sr-only">Collection</span><select name="collection"><option value="">All collections</option></select></label>`;
}

export async function organizeMaterials({shell,form,reader,live,refresh,openDraft,showReader,back}){
  const bar=shell.querySelector('.material-organization');
  let data,chosen=[],storageKey='',message='';
  try{data=await sourceRequest('/organization');}catch(_){bar.textContent='Collections unavailable. Refresh to try again.';return null;}
  if(!live())return null;
  storageKey='library-selection:'+data.namespace;chosen=read(storageKey)||[];
  const save=()=>write(storageKey,chosen);
  const updateCollections=rows=>{
    data.collections=rows;
    const value=form.elements.collection.value||new URLSearchParams(location.hash.split('?')[1]||'').get('collection')||'';
    form.elements.collection.innerHTML='<option value="">All collections</option>'+rows.map(c=>`<option value="${esc(c.id)}">${esc(c.name)} · ${c.members.length}</option>`).join('');
    form.elements.collection.value=value;
  };
  function render(){
    if(!live())return;
    updateCollections(data.collections);
    bar.innerHTML=`<span role="status">${chosen.length?chosen.length+' selected':'Select materials to collect or prepare an Idea'}</span>${data.can_edit?`<div><button class="library-collect" type="button">Collections</button><button class="library-prepare" type="button" ${chosen.length&&chosen.length<=12?'':'disabled'}>Prepare Idea${chosen.length?' · '+chosen.length:''}</button>${chosen.length?'<button class="library-clear" type="button">Clear selection</button>':''}</div>`:''}${chosen.length>12?'<p>Select up to 12 sources for one Idea. Collections can hold larger selections.</p>':''}${message?`<p role="status">${esc(message)}</p>`:''}`;
    bar.querySelector('.library-clear')?.addEventListener('click',()=>{chosen=[];save();render();refresh();});
    bar.querySelector('.library-collect')?.addEventListener('click',()=>collectionsPanel());
    bar.querySelector('.library-prepare')?.addEventListener('click',()=>candidatePanel());
  }
  async function collectionsPanel(){
    const panelLive=showReader();let busy=false,notice='',editing=data.collections.find(c=>c.id===form.elements.collection.value),name=editing?.name||'';
    const id=editing?.id||crypto.randomUUID();let request=null;
    function draw(){
      if(!panelLive())return;
      reader.innerHTML=`<section class="library-organizer"><button class="organizer-back" type="button">Back to materials</button><p class="material-eyebrow">Keep related thinking together</p><h2>${editing?'Edit collection':'New collection'}</h2><p>${chosen.length} selected materials. Collections organize sources without changing their reviews.</p>
        <form><label>Collection name<input name="name" maxlength="100" required value="${esc(name)}" placeholder="Next quarter"></label><button class="review-primary" type="submit">${editing?'Save name and add selection':'Create collection'}</button></form>
        ${editing?`<p>${editing.members.length} materials in this collection.</p><button class="collection-remove" type="button" ${chosen.length?'':'disabled'}>Remove selected materials</button><details><summary>Archive collection</summary><p>Removes this collection from your list. Its history and all source materials remain retained.</p><button class="collection-archive" type="button">Archive collection</button></details>`:''}
        <h3>Saved collections</h3>${data.collections.map(c=>`<button class="collection-open" data-id="${esc(c.id)}" type="button">${esc(c.name)} · ${c.members.length}</button>`).join('')||'<p>No collections yet.</p>'}
        ${notice?`<p role="status">${esc(notice)}</p>`:''}</section>`;
      reader.querySelector('.organizer-back').onclick=back;
      reader.querySelector('input').oninput=e=>{name=e.target.value;request=null;};
      reader.querySelector('form').onsubmit=e=>{e.preventDefault();mutate('add');};
      reader.querySelector('.collection-remove')?.addEventListener('click',()=>mutate('remove'));
      reader.querySelector('.collection-archive')?.addEventListener('click',()=>mutate('archive'));
      reader.querySelectorAll('.collection-open').forEach(b=>b.onclick=()=>{form.elements.collection.value=b.dataset.id;form.elements.collection.dispatchEvent(new Event('change'));back();});
      if(busy)reader.querySelectorAll('button,input').forEach(x=>x.disabled=true);
    }
    async function mutate(action){
      if(busy)return;busy=true;notice='Saving collection…';draw();
      const members=new Map((editing?.members||[]).map(m=>[m.id,m]));
      chosen.forEach(d=>action==='remove'?members.delete(d.id):members.set(d.id,member(d)));
      const fields={id,base_revision:editing?.revision||null,name,members:[...members.values()],archived:action==='archive'};
      if(!request||JSON.stringify(request.fields)!==JSON.stringify(fields))request={fields,request_id:crypto.randomUUID()};
      try{await sourceRequest('/collections',{...fields,request_id:request.request_id});data=await sourceRequest('/organization');
        editing=data.collections.find(c=>c.id===id);request=null;notice=action==='archive'?'Collection archived. Materials are unchanged.':'Collection saved.';
        if(action==='archive')form.elements.collection.value='';render();refresh();}
      catch(e){notice=e.message==='library.collection_changed'?'This collection changed in another window. Reopen Collections before saving. Your material selection is retained.':'Save could not be confirmed. Your selection and name are retained. Try again.';}
      finally{busy=false;if(live())draw();}
    }
    draw();
  }
  async function candidatePanel(){
    const panelLive=showReader();reader.innerHTML='<p role="status">Loading selected sources…</p>';
    const selected=chosen.map(d=>({...d}));
    let sources=[],notice='',busy=false;
    const key='library-candidate:'+data.namespace,signature=JSON.stringify(selected.map(d=>[d.id,d.digest]));
    let draft=read(key)||{signature,title:'',note:'',choices:{},request_id:crypto.randomUUID()};
    if(draft.signature!==signature){draft.signature=signature;draft.request_id=crypto.randomUUID();Object.values(draft.choices).forEach(c=>c.original_reviewed=false);}
    const keep=()=>write(key,draft);
    try{
      sources=await Promise.all(selected.map(async d=>({doc:d,review:await sourceRequest('/materials/'+d.id+'/reviews')})));
      sources.forEach(({doc,review})=>{draft.choices[doc.id]??={scope_id:'document',excerpt:'',original_reviewed:false};if(review.source_digest!==doc.digest)notice='A selected source changed. Return to materials, refresh, and select its current version.';});
    }catch(_){notice='Some selected sources are unavailable. Return to materials and update your selection.';}
    function draw(){
      if(!panelLive())return;
      reader.innerHTML=`<section class="library-organizer"><button class="organizer-back" type="button">Back to materials</button><p class="material-eyebrow">From evidence to an Idea</p><h2>Prepare one outcome</h2><p>Combine documents or exact passages. Save your assessment and an editable Idea draft; nothing enters the backlog yet.</p>
        <form><label>Idea title<input name="title" required maxlength="160" value="${esc(draft.title)}" placeholder="What should improve?"></label><label>Why is this worth pursuing?<textarea name="note" required maxlength="10000" rows="4" placeholder="Describe the outcome and why these sources support it.">${esc(draft.note)}</textarea></label>
        <h3>Source evidence · ${sources.length}</h3>${sources.map(({doc,review},i)=>`<fieldset><legend>${i+1}. ${esc(doc.title)}</legend>${review.original_review_required?`<p>This original has incomplete or unavailable text extraction.</p><a href="${esc(review.original_url)}">Download original</a><label class="review-original-confirm"><input type="checkbox" data-original="${esc(doc.id)}" ${draft.choices[doc.id].original_reviewed?'checked':''} required>I inspected this original and want to use it as supporting evidence.</label>`:''}<label>Include<select data-scope="${esc(doc.id)}">${review.scopes.filter(s=>!s.missing).map(s=>`<option value="${esc(s.id)}" ${draft.choices[doc.id].scope_id===s.id?'selected':''}>${esc(s.title)}</option>`).join('')}</select></label><details><summary>Use an exact excerpt instead</summary><p>Paste a passage from the selected section. Leave blank to include the entire section.</p><textarea aria-label="Excerpt from ${esc(doc.title)}" data-excerpt="${esc(doc.id)}" rows="3">${esc(draft.choices[doc.id].excerpt)}</textarea></details><a href="#/library?id=${doc.id}&digest=${doc.digest}" target="_blank" rel="noopener">Read source</a></fieldset>`).join('')}
        ${notice?`<p role="status" class="review-warning">${esc(notice)}</p>`:''}<button type="submit" class="review-primary" ${sources.length!==chosen.length||chosen.length>12?'disabled':''}>Save Idea draft</button><p class="review-muted">Next: refine the scope, check existing work, then choose Add to backlog or Attach to work.</p></form></section>`;
      reader.querySelector('.organizer-back').onclick=()=>{keep();back();};
      reader.querySelector('form').oninput=e=>{
        const el=e.target;if(el.name)draft[el.name]=el.value;
        if(el.dataset.scope){draft.choices[el.dataset.scope].scope_id=el.value;draft.choices[el.dataset.scope].excerpt='';}
        if(el.dataset.excerpt)draft.choices[el.dataset.excerpt].excerpt=el.value;
        if(el.dataset.original)draft.choices[el.dataset.original].original_reviewed=el.checked;
        draft.request_id=crypto.randomUUID();keep();
      };
      reader.querySelector('form').onsubmit=submit;
      if(busy)reader.querySelectorAll('button,input,select,textarea').forEach(x=>x.disabled=true);
    }
    async function submit(e){
      e.preventDefault();if(busy)return;busy=true;notice='Saving your Idea draft…';keep();draw();
      try{
        const result=await sourceRequest('/candidates',{request_id:draft.request_id,title:draft.title,note:draft.note,
          sources:selected.map(d=>({id:d.id,digest:d.digest,...draft.choices[d.id]}))});
        chosen=chosen.filter(d=>!selected.some(s=>s.id===d.id));save();write(key,null);render();refresh();if(panelLive())openDraft(result.id,result.digest);
      }catch(e){notice=e.message==='library.candidate_original_review_required'?'Inspect the original and confirm its use before saving.':e.message==='library.candidate_text_required'?'Choose extracted text sources. Review download-only originals separately before using them.':e.message==='library.candidate_excerpt_changed'?'An excerpt does not match its selected source section. Check the passage before saving.':e.message==='library.candidate_too_large'?'The selected text is too long. Choose sections or exact excerpts (up to 200 KB total).':e.message==='library.source_changed'?'A source changed. Your writing is retained. Return to materials and select its current version.':'Save could not be confirmed. Your writing and selections are retained. Retry safely.';busy=false;draw();}
    }
    draw();
  }
  render();
  return {selected:id=>chosen.some(d=>d.id===id),editable:data.can_edit,
    toggle(doc,checked){chosen=chosen.filter(d=>d.id!==doc.id);if(checked)chosen.push(doc);save();render();},
    updateCollections};
}

export function workReferencesMarkup(references){
  return `<section class="library-work-references"><h2>Library sources</h2>${references.map(r=>r.kind==='section'?`<p><a href="${esc(r.href)}">${esc(r.title)}</a> · ${esc(r.path)}<br><small class="${r.status==='current'?'':'section-reference-stale'}">${esc(referenceStatus(r))}</small><br><small>Section version <code>${esc(r.digest)}</code></small>${r.note?`<br><small>${esc(r.note)}</small>`:''}</p>`:`<p>${r.same_project?`<a href="${esc(r.href)}">${esc(r.title)}</a>`:esc(r.title)+' · Source project '+esc(r.source_project_id)}${r.note?`<br><small>${esc(r.note)}</small>`:''}</p>`).join('')}</section>`;
}

export async function mountWorkReferences(main,item){
  const target=item.id?.replace(/^(idea|conversation|build)-/,'')||item.source_ref?.id;
  if(!target)return;
  const surface=main.firstElementChild;
  try{
    const data=await sourceRequest('/work-references?target='+encodeURIComponent(target));
    if(!main.isConnected||surface!==main.firstElementChild||!data.references.length)return;
    const host=main.querySelector('.note-document')||main.querySelector('.work-note')||main;
    host.querySelector('.library-work-references')?.remove();
    host.insertAdjacentHTML('beforeend',workReferencesMarkup(data.references));
  }catch(_){/* Work remains usable if optional reference discovery is unavailable. */}
}
