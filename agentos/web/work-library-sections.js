import {libraryNavigation,materialMarkdown} from './work-materials.js';
import {sourceRequest} from './work-library-sources.js';

const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const day=v=>v?String(v).slice(0,10):'';
export const sectionStatus=s=>s.superseded?'Superseded':!s.verified?'Unverified source details':s.reverify_overdue?'Recheck due':s.corpus_status==='historical'?'Historical':'Current';
export const referenceStatus=r=>r.status==='changed'?'Attached copy is stale · the section changed':r.status==='unavailable'?'Attached copy kept · the section is no longer available':'Attached copy matches the current section';
const freshness=s=>[`Modified ${day(s.modified_at)}`,s.fetched?`Fetched ${s.fetched}`:'',s.reverify_due?`Recheck by ${s.reverify_due}`:''].filter(Boolean).join(' · ');

export async function loadSections(main,isCurrent){
  const params=new URLSearchParams(location.hash.split('?')[1]||'');
  let selected=params.get('section'),version=0,items=[],owner=false;
  main.innerHTML=`<section class="materials-shell" aria-labelledby="materials-title">
    <header class="materials-heading"><div><p class="material-eyebrow">Your working library</p><h1 id="materials-title">Library</h1>
    <p>Find the exact section of a plan, note, or research source, then cite it in Work.</p></div></header>
    ${libraryNavigation('sections')}
    <form class="material-tools" role="search"><label class="material-search"><span aria-hidden="true">⌕</span><span class="sr-only">Search sections</span><input type="search" name="q" maxlength="300" placeholder="Search sections by topic, heading, or path…" value="${esc(params.get('q')||'')}"></label>
    <label><span class="sr-only">Section status</span><select name="include"><option value="">Current sections</option><option value="superseded">Superseded and unverified</option><option value="all">All sections</option></select></label></form>
    <div class="material-layout"><div class="material-results"><div class="material-results-heading"><span role="status" aria-live="polite" class="material-count">Loading sections…</span><span>Status · Modified</span></div>
    <div class="material-list-wrap"><ul class="material-list" aria-label="Sections"></ul><div class="material-list-state"></div></div></div>
    <aside class="material-reader" aria-label="Section reader"><div class="material-reader-empty"><h2>Read an exact section</h2><p>Choose a result to see its source, freshness, and status.</p></div></aside></div></section>`;
  const shell=main.querySelector('.materials-shell'),form=shell.querySelector('form'),list=shell.querySelector('.material-list');
  const reader=shell.querySelector('.material-reader'),count=shell.querySelector('.material-count'),state=shell.querySelector('.material-list-state');
  const live=()=>isCurrent()&&shell.isConnected;
  form.elements.include.value=params.get('include')||'';
  owner=await sourceRequest('/organization').then(d=>d.can_edit).catch(()=>false);
  if(!live())return;
  const sync=()=>{const q=new URLSearchParams({view:'sections'});for(const k of ['q','include'])if(form.elements[k].value)q.set(k,form.elements[k].value);if(selected)q.set('section',selected);history.replaceState({},'',`#/library?${q}`);};
  const row=s=>`<li><button type="button" class="material-row" data-id="${s.id}" aria-pressed="${s.id===selected}"><span class="material-row-copy"><strong>${esc(s.heading)}</strong><small>${esc(s.excerpt)}</small><span>${esc(s.path)} · ${esc(s.source_name)}</span></span><span class="material-row-meta"><span>${esc(sectionStatus(s))}</span><time datetime="${esc(day(s.modified_at))}">${esc(day(s.modified_at))}</time></span></button></li>`;
  async function refresh(){
    const ticket=++version;count.textContent='Loading sections…';
    try{
      const q=new URLSearchParams();for(const k of ['q','include'])if(form.elements[k].value)q.set(k,form.elements[k].value);
      const page=await sourceRequest('/sections?'+q);if(!live()||ticket!==version)return;
      items=page.sections;list.innerHTML=items.map(row).join('');
      count.textContent=`${page.total} ${page.total===1?'section':'sections'}${!form.elements.include.value&&page.hidden_by_default?` · ${page.hidden_by_default} superseded or unverified hidden`:''}`;
      state.innerHTML=items.length?'':'<div class="material-empty"><h2>No matching sections</h2><p>Try other words, or include superseded sections.</p></div>';
    }catch(_){if(!live()||ticket!==version)return;count.textContent='Sections unavailable';
      state.innerHTML='<div class="material-empty" role="alert"><h2>Couldn’t load sections</h2><p>Your search is kept. Try again.</p><button type="button">Try again</button></div>';
      state.querySelector('button').onclick=refresh;}
  }
  async function open(ident){
    selected=ident;sync();shell.classList.add('material-reading');list.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.id===ident)));
    const back=()=>{selected=null;sync();shell.classList.remove('material-reading');reader.innerHTML='<div class="material-reader-empty"><h2>Choose a section to read</h2></div>';};
    reader.innerHTML='<p role="status">Loading section…</p>';
    let s;
    try{s=await sourceRequest('/sections/'+ident);}catch(e){if(!live())return;
      reader.innerHTML=`<button type="button" class="material-back">Back to sections</button><div class="material-reader-error" role="alert"><h2>Section unavailable</h2><p>${e.status===404?'The source changed or moved. Search again to find the current section.':'Try again in a moment.'}</p></div>`;
      reader.querySelector('.material-back').onclick=back;return;}
    if(!live()||selected!==ident)return;
    reader.innerHTML=`<div class="material-reader-toolbar"><button type="button" class="material-back">Back to sections</button><a href="#/library?id=${esc(s.material_id)}&digest=${esc(s.material_digest)}">Open full source</a></div>
      <div class="material-reader-heading"><p class="material-eyebrow">Section · ${esc(s.source_name)}</p><h2 tabindex="-1">${esc(s.heading)}</h2>
      <p class="material-source-path">${esc(s.path)}</p><p class="material-version">${esc(sectionStatus(s))} · ${esc(freshness(s))}</p></div>
      ${s.superseded?'<p class="review-warning" role="status">A newer source replaces this one. Check the current source before you rely on it.</p>':''}
      <article class="material-prose">${materialMarkdown(s.text)}</article>
      <details class="material-version-detail"><summary>Section version</summary><p>${esc(s.digest)}</p><p>Attaching saves this exact copy. If the section changes later, the Work shows that its copy is stale.</p></details>
      <section class="section-attach"><h3>Attach to Work</h3>${owner?`<form><label>Work<select name="target" required><option value="">Loading Work…</option></select></label><label>Why it matters (optional)<textarea name="note" maxlength="2000" rows="2"></textarea></label><button class="review-primary" type="submit">Attach to Work</button><p role="status" class="section-attach-status"></p></form>`:'<p>Only a project owner can attach sections to Work.</p>'}</section>`;
    reader.querySelector('.material-back').onclick=back;reader.querySelector('h2').focus({preventScroll:true});
    const attachForm=reader.querySelector('.section-attach form');if(!attachForm)return;
    const status=attachForm.querySelector('.section-attach-status'),button=attachForm.querySelector('button');let request=null;
    try{const work=()=>fetch('/api/v1/work?limit=50',{headers:{Accept:'application/json'}});
      let r=await work();if(r.status===503){await new Promise(done=>setTimeout(done,1500));r=await work();}const data=await r.json();if(!r.ok)throw new Error();
      attachForm.elements.target.innerHTML='<option value="">Choose Work</option>'+data.work.map(w=>`<option value="${esc(w.source_ref.id)}">${esc(w.title)} · ${esc(w.status_label)}</option>`).join('');}
    catch(_){attachForm.elements.target.innerHTML='<option value="">Work list unavailable</option>';button.disabled=true;status.textContent='Work could not be loaded. Refresh to try again.';}
    attachForm.oninput=()=>{request=null;};
    attachForm.onsubmit=async e=>{
      e.preventDefault();if(button.disabled)return;button.disabled=true;status.textContent='Attaching…';
      request??=crypto.randomUUID();
      try{const r=await sourceRequest('/sections/attach',{request_id:request,section_id:s.id,digest:s.digest,target:attachForm.elements.target.value,note:attachForm.elements.note.value});
        status.textContent=r.already_attached?'Already attached to this Work.':'Attached. The Work now cites this exact section.';}
      catch(err){status.textContent=err.message==='library.section_changed'?'This section changed since you opened it. Reopen it to attach the current version.':err.status===403?'Only a project owner can attach sections to Work.':'Attach could not be confirmed. Try again; a retry will not attach twice.';}
      finally{button.disabled=false;}
    };
  }
  list.onclick=e=>{const b=e.target.closest('[data-id]');if(b)open(b.dataset.id);};
  let debounce;
  form.onsubmit=e=>{e.preventDefault();sync();refresh();};
  form.elements.q.oninput=()=>{clearTimeout(debounce);debounce=setTimeout(()=>{if(live()){sync();refresh();}},220);};
  form.elements.include.onchange=()=>{sync();refresh();};
  await refresh();
  if(selected&&live())await open(selected);
}
