const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const modes={folder:'Local folder',tracked:'Repository documents',worktree:'Registered worktree',git_snapshot:'Pinned snapshot',import:'Private imports',graph:'Record snapshots'};
export async function sourceRequest(path,body){
  const r=await fetch('/api/v1/library'+path,body===undefined?{headers:{Accept:'application/json'}}:{method:'POST',headers:{'Content-Type':'application/json','X-Agentos-Csrf':csrfToken()},body:JSON.stringify(body)});
  const v=await r.json();if(!r.ok){const e=new Error(v.error||'Request failed');e.status=r.status;throw e;}return v;
}

export async function openLibrarySources(reader,{live,back,openMaterial}){
  let data=null,message='',busy=false,pendingFile=null,pendingId=null,uploadStorageKey=null,snapshot={checkout:'',ref:'',name:''},record='';
  const active=()=>live()&&reader.isConnected;
  async function load(){try{data=await sourceRequest('/sources');if(active())render();}catch(_e){message='Sources could not be loaded. Your saved material is unchanged.';render();}}
  function render(){
    if(!active())return;
    reader.innerHTML=`<section class="library-sources-manager"><button class="sources-back" type="button">Back to materials</button><h2>Sources & imports</h2>
      <p>Keep original files and reviewed versions in your private Library.</p>${message?`<p role="status">${esc(message)}</p>`:''}
      ${data?.can_import?`<section><h3>Import a file</h3><p>Text, PDF and image originals are retained. Originals without text extraction can be downloaded and reviewed manually. Up to 16 MiB per file.</p>
        <label>Choose file<input class="source-file" type="file"></label><p class="selected-source-file">${pendingFile?'Selected: '+esc(pendingFile.name):''}</p><button class="review-primary source-upload" type="button" ${busy?'disabled':''}>${pendingId?'Resume import':'Import file'}</button>${pendingId?'<button class="source-cancel-import" type="button">Cancel import</button>':''}<p class="upload-progress" role="status"></p><p>After an interruption, choose the same file to resume its saved upload.</p></section>
        <section><h3>Save a repository snapshot</h3><p>Capture documents at a branch or commit from a registered repository. Later branch changes do not alter this snapshot.</p>
        <form class="source-snapshot"><label>Repository<select name="checkout">${data.repositories.map(r=>`<option value="${esc(r.id)}" ${snapshot.checkout===r.id?'selected':''}>${esc(r.root)}</option>`).join('')}</select></label>
        <label>Branch or commit<input name="ref" value="${esc(snapshot.ref)}" required placeholder="main" maxlength="200"></label><label>Source name<input name="name" value="${esc(snapshot.name)}" required maxlength="100" placeholder="Design review snapshot"></label><button type="submit" ${busy||!data.repositories.length?'disabled':''}>Save snapshot</button></form></section>
        <section><h3>Save a record snapshot</h3><p>Retain a Work conversation, Idea, Decision or Memory from this project. This copies the selected record, not its entire linked history.</p>
        <form class="source-record"><label>Record ID<input name="record_id" value="${esc(record)}" required maxlength="128"></label><button type="submit" ${busy?'disabled':''}>Save record snapshot</button></form></section>`:'<p>Only a project owner can import files or capture source versions.</p>'}
      <section><h3>Source coverage</h3>${(data?.sources||[]).map(s=>`<article><h4>${esc(s.name)}</h4><p>${s.visible_count??s.count} ${(s.visible_count??s.count)===1?'material':'materials'} · ${s.retained_count||0} retained · ${esc(modes[s.mode]||'Source')}</p>
        ${s.capture?`<p>Last checked ${esc(new Date(s.capture.observed_at).toLocaleString())} · ${s.capture.examined_total} entries examined</p><p>${s.capture.remaining?s.capture.remaining+' entries remain. Continue capture to retain the next page.':s.capture.unavailable?'Source unavailable; continuation is saved.':'Capture complete for this scan.'}${s.capture.excluded_total?' '+s.capture.excluded_total+' entries excluded across this scan.':''}</p>`:''}${s.error?`<p role="status">${esc(s.error)}</p>`:''}${s.unsupported?`<p>${s.unsupported} originals have unavailable or partial text extraction.</p>`:''}
        ${s.skipped?`<p>${s.skipped} entries excluded.</p><details><summary>Exclusion reasons</summary>${(s.exclusions||[]).map(x=>`<p>${esc(x.path)} — ${esc(x.reason)}</p>`).join('')}${s.exclusions_truncated?'<p>Additional exclusions are not shown.</p>':''}</details>`:''}
        ${s.mode==='git_snapshot'&&data.can_import?`<button data-remove-source="${esc(s.id)}" type="button">Remove snapshot access</button>`:''}</article>`).join('')||'<p>No sources connected.</p>'}</section>
      ${data?.can_import?`<button class="review-primary source-capture" type="button" ${busy?'disabled':''}>${data.sources.some(s=>s.capture?.remaining||s.capture?.unavailable)?'Continue source capture':'Capture current source versions'}</button><p>Preserves the currently readable originals from approved sources. It does not start agent work.</p>`:''}</section>`;
    reader.querySelector('.sources-back').onclick=back;
    reader.querySelector('.source-file')?.addEventListener('change',e=>{pendingFile=e.target.files[0]||null;pendingId=null;reader.querySelector('.selected-source-file').textContent=pendingFile?'Selected: '+pendingFile.name:'';});
    reader.querySelector('.source-upload')?.addEventListener('click',upload);
    reader.querySelector('.source-cancel-import')?.addEventListener('click',()=>mutate('/imports/cancel',{upload_id:pendingId},result=>{pendingId=null;try{sessionStorage.removeItem(uploadStorageKey);}catch(_e){}return result.status==='completed'?'This import already completed. Its original remains in Materials.':'Import cancelled. No material was created.';}));
    reader.querySelector('.source-capture')?.addEventListener('click',()=>mutate('/sources/refresh',stableRequest('refresh',{}),r=>`Captured ${r.captured} new ${r.captured===1?'version':'versions'}; ${r.unchanged} unchanged. ${r.complete?'Scan complete.':r.remaining+' entries remain; continue when ready.'}`));
    reader.querySelector('.source-snapshot')?.addEventListener('input',e=>{snapshot=Object.fromEntries(new FormData(e.currentTarget));});
    reader.querySelector('.source-record')?.addEventListener('input',e=>{record=new FormData(e.currentTarget).get('record_id');});
    reader.querySelector('.source-snapshot')?.addEventListener('submit',e=>{e.preventDefault();snapshot=Object.fromEntries(new FormData(e.target));mutate('/sources/snapshot',stableRequest('snapshot',snapshot),r=>`Saved ${r.captured} document ${r.captured===1?'version':'versions'} from ${r.source.name}.`);});
    reader.querySelector('.source-record')?.addEventListener('submit',e=>{e.preventDefault();record=new FormData(e.target).get('record_id');mutate('/sources/record',stableRequest('record',{record_id:record}),r=>`Saved ${r.materials.length} record snapshot.`);});
    reader.querySelectorAll('[data-remove-source]').forEach(b=>b.onclick=()=>{const name=b.closest('article').querySelector('h4').textContent;b.insertAdjacentHTML('afterend','<p class="source-remove-confirm">Remove access to this snapshot? Retained bytes and history are preserved. <button type="button">Remove access</button></p>');b.nextElementSibling.querySelector('button').onclick=()=>mutate('/sources/'+b.dataset.removeSource+'/remove',{},()=>`Access removed for ${name}.`);b.disabled=true;});
    if(busy)reader.querySelectorAll('button,input,select').forEach(x=>x.disabled=true);
  }
  function stableRequest(action,fields){
    const key='library-source-action:'+data.namespace+':'+action+':'+JSON.stringify(fields);
    let request_id;try{request_id=sessionStorage.getItem(key);}catch(_e){}
    request_id||=crypto.randomUUID();try{sessionStorage.setItem(key,request_id);}catch(_e){}
    return {...fields,request_id};
  }
  async function mutate(path,body,success){
    if(busy)return;busy=true;message='Saving source changes…';render();
    try{const result=await sourceRequest(path,body);message=success(result);
      if(body.request_id){const fields={...body};delete fields.request_id;try{sessionStorage.removeItem('library-source-action:'+data.namespace+':'+path.split('/').pop()+':'+JSON.stringify(fields));}catch(_e){}}
      await load();}
    catch(e){message=e.status===403?'You no longer have permission for this source action.':e.message==='library.source_limit_reached'?'This project has reached its source limit. Remove an unused snapshot before adding another.':'The action could not be confirmed. Existing material and your entered details are retained.';}
    finally{busy=false;if(active())render();}
  }
  async function upload(){
    if(busy)return;if(!pendingFile){message='Choose the original file to import.';render();return;}
    if(pendingFile.size>16*1024*1024||pendingFile.size===0){message='Choose a nonempty file up to 16 MiB.';render();return;}
    busy=true;const file=pendingFile;let progress=reader.querySelector('.upload-progress');
    reader.querySelectorAll('button,input,select').forEach(x=>x.disabled=true);
    try{
      const bytes=new Uint8Array(await file.arrayBuffer());const digest=[...new Uint8Array(await crypto.subtle.digest('SHA-256',bytes))].map(x=>x.toString(16).padStart(2,'0')).join('');
      const storageKey='library-import:'+data.namespace+':'+digest+':'+file.name;
      uploadStorageKey=storageKey;
      let saved;try{saved=JSON.parse(sessionStorage.getItem(storageKey)||'null');}catch(_e){}
      const request=saved?.request||{request_id:crypto.randomUUID(),name:file.name,size:file.size,digest};
      try{sessionStorage.setItem(storageKey,JSON.stringify({request}));}catch(_e){}
      let job=await sourceRequest('/imports/begin',request);pendingId=job.upload_id;
      if(job.status==='cancelled'){try{sessionStorage.removeItem(storageKey);}catch(_e){}pendingId=null;throw new Error('Import cancelled');}
      for(let start=0,index=0;start<bytes.length;start+=job.chunk_bytes,index++){
        if(job.received.includes(index))continue;
        const chunk=bytes.subarray(start,start+job.chunk_bytes);let binary='';for(let i=0;i<chunk.length;i+=8192)binary+=String.fromCharCode(...chunk.subarray(i,i+8192));
        job=await sourceRequest('/imports/chunk',{upload_id:pendingId,index,data_base64:btoa(binary)});
        if(active())progress.textContent=`Uploaded ${Math.min(start+chunk.length,bytes.length).toLocaleString()} of ${bytes.length.toLocaleString()} bytes`;
      }
      const done=await sourceRequest('/imports/complete',{upload_id:pendingId});
      try{sessionStorage.removeItem(storageKey);}catch(_e){}pendingId=null;pendingFile=null;
      if(active())openMaterial(done.material.id,done.material.digest);
    }catch(e){message=e.status===403?'You no longer have permission to import here.':'Import paused before confirmation. Choose the same file again to resume safely.';busy=false;if(active())render();}
    finally{busy=false;}
  }
  await load();
}

export async function appendMaterialHistory(reader,doc,{live,openMaterial}){
  const target=reader.querySelector('.material-history');if(!target)return;
  try{
    const result=await sourceRequest(`/materials/${doc.id}/history`);if(!live()||!target.isConnected)return;
    target.innerHTML=`<summary>Retained versions · ${result.versions.length}</summary>${result.versions.map(v=>`<p><button type="button" data-digest="${esc(v.digest)}">${v.snapshot_only?'Recovered review · ':''}${esc(new Date(v.review_saved_at||v.captured_at).toLocaleString())}</button><small>${esc(doc.source_mode==='import'?v.path.split('/').pop():v.path)} · ${esc(v.digest.slice(0,12))}</small></p>`).join('')||'<p>This version has not been captured yet. Use Capture current source versions to retain it.</p>'}
      ${result.aliases?.length>1?`<details><summary>Known source locations</summary>${result.aliases.map(a=>`<p>${esc(a.path)}</p>`).join('')}</details>`:''}
      ${(result.reviews||[]).length?`<details><summary>Saved review excerpts</summary>${result.reviews.map(r=>`<section><h4>${esc(r.scope_title)}</h4><p>Review snapshot only · ${esc(r.source_digest.slice(0,12))}</p><pre>${esc(r.source_snapshot)}</pre></section>`).join('')}</details>`:''}`;
    target.querySelectorAll('[data-digest]').forEach(b=>b.onclick=()=>openMaterial(doc.id,b.dataset.digest));
  }catch(_e){if(target.isConnected)target.innerHTML='<summary>Retained versions unavailable</summary><p>Try reopening the material. Existing history is unchanged.</p>';}
}
