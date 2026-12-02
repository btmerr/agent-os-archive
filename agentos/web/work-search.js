import {libraryNavigation} from './work-materials.js';

const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const FIELDS=['q','repository','state','type'];
const FILTERS=[['repository','Repository','All repositories'],['state','State','All states'],['type','Type','All types']];
const GROUPS=['Work','Builds','Library'];
const FRESHNESS={stale:'Stale · the source changed since it was indexed',unavailable:'Unavailable · the source cannot be read',revoked:'Revoked · access to this source was removed'};
// Product wording for raw state and type values; other values read in sentence case.
const LABELS={planning:'Getting ready',queued:'Waiting to start',couldnt_finish:'Couldn’t finish',candidate:'Not yet retained',assets:'Supporting assets',result:'Accepted result'};
function productLabel(value){
  const text=String(value??'').trim().replace(/[\s_]+/g,' ').toLowerCase();
  return LABELS[text.replace(/ /g,'_')]||text.charAt(0).toUpperCase()+text.slice(1);
}
const repoLabel=r=>r?.root||r?.slug||'Unknown repository';
const day=v=>v?String(v).slice(0,10):'Not recorded';
const loadedCount=value=>Number.isSafeInteger(Number(value))&&Number(value)>=0?Number(value):50;
let stopRemembering=()=>{};

export function rememberView(history,location,view,scrollY){
  const query=new URLSearchParams({view:'search'});
  for(const key of [...FIELDS,'selected'])query.set(key,view[key]??'');
  query.set('loaded',loadedCount(view.loaded));
  history.replaceState({...history.state,scrollY:Number.isFinite(scrollY)&&scrollY>=0?scrollY:null},'',`${location.pathname||''}${location.search||''}#/library?${query}`);
}

export function restoredView(hash,state){
  const query=new URLSearchParams(hash.split('?')[1]||'');
  return {...Object.fromEntries([...FIELDS,'selected'].map(key=>[key,query.get(key)||''])),
    loaded:query.has('loaded')?loadedCount(query.get('loaded')):50,
    scrollY:Number.isFinite(state?.scrollY)&&state.scrollY>=0?state.scrollY:null};
}

// The API search path for a view; empty filters are left out.
export function searchPath(view={}){
  const query=new URLSearchParams();
  for(const key of [...FIELDS,'offset','limit','selected'])if(view[key]!==undefined&&view[key]!==null&&view[key]!=='')query.set(key,view[key]);
  return `/api/v1/search${query.size?`?${query}`:''}`;
}

// Where a row opens. Revoked and unavailable rows have nothing safe to open.
export function searchHref(row){
  if(['revoked','unavailable'].includes(row.freshness))return null;
  if(row.group==='Work')return `#/work/${encodeURIComponent(row.id)}`;
  if(row.group==='Builds')return `#/builds/${encodeURIComponent(row.id)}`;
  if(row.type==='knowledge'||String(row.id).startsWith('result-'))return '#/library/knowledge';
  const material=row.type==='assets'?row.assets?.[0]:row;
  if(!material?.source_id)return null;
  return `#/library?${new URLSearchParams({q:material.title,source:material.source_id,id:material.id})}`;
}

function rowMarkup(row,selected,query){
  const href=searchHref(row),tag=href?'a':'div';
  const facts=[repoLabel(row.repository),productLabel(row.state),productLabel(row.type)].map(esc).join(' · ');
  const freshness=FRESHNESS[row.freshness]?`<span class="material-review-status" data-freshness="${esc(row.freshness)}">${esc(FRESHNESS[row.freshness])}</span>`:'';
  const assets=row.assets?.length?`<small>Includes ${row.assets.map(a=>esc(a.title)).join(', ')}</small>`:'';
  const sections=(row.sections||[]).map(s=>`<p><a href="${esc('#/library?'+new URLSearchParams({view:'sections',q:query||'',section:s.id}))}">Attach to Work · ${esc(s.heading)} · ${esc(s.path)}</a></p>`).join('');
  return `<li><${tag} class="material-row" data-id="${esc(row.id)}"${row.id===selected?' aria-current="true"':''}${href?` href="${esc(href)}"`:' aria-disabled="true"'}><span class="material-row-copy"><strong>${esc(row.title||'Untitled')}</strong>${assets}<span class="material-search-facts">${facts}</span>${freshness}</span><span class="material-row-meta"><span>${esc(productLabel(row.type))}</span><time datetime="${esc(row.recorded_at)}">${esc(day(row.recorded_at))}</time><code title="${esc(row.id)}">${esc(row.short_id)}</code></span></${tag}>${sections}</li>`;
}

// Rows grouped under Work, Builds and Library, in the payload's order.
export function searchResults(payload,selected=payload.view_state?.selected||''){
  const rows=payload.rows||[],byId=new Map(rows.map(r=>[r.id,r]));
  return GROUPS.map(name=>{
    const ids=payload.groups?.[name]||rows.filter(r=>r.group===name).map(r=>r.id);
    const items=ids.map(id=>byId.get(id)).filter(Boolean);
    if(!items.length)return '';
    const heading=`search-group-${name.toLowerCase()}`;
    return `<section class="material-search-group" aria-labelledby="${heading}"><h2 id="${heading}">${name}</h2><ul class="material-list" aria-label="${name} results">${items.map(row=>rowMarkup(row,selected,payload.view_state?.q)).join('')}</ul></section>`;
  }).join('');
}

function filterMarkup(payload,[name,label,all]){
  const counts=payload.counts?.[name]||{},chosen=payload.view_state?.[name]||'';
  const values=Object.keys(counts).sort();
  if(chosen&&!values.includes(chosen))values.unshift(chosen);
  const options=values.map(v=>`<option value="${esc(v)}"${v===chosen?' selected':''}>${esc(name==='repository'?v:productLabel(v))} (${counts[v]??0})</option>`).join('');
  return `<label><span class="sr-only">${label}</span><select name="${name}"><option value="">${all}</option>${options}</select></label>`;
}

// Count, filter selects from payload.counts, and the empty or unavailable notice.
export function searchState(payload){
  const total=payload.total||0,shown=payload.rows?.length||0;
  const count=`${total} ${total===1?'result':'results'}${shown<total?` · showing ${shown}`:''}`;
  const filters=FILTERS.map(f=>filterMarkup(payload,f)).join('');
  const action=`<p>${esc(payload.next_action)}</p>`;
  let notice='';
  if(payload.status==='empty')notice=`<div class="material-empty" data-status="empty"><h2>No matches</h2>${action}<button type="button" class="material-clear" data-action="clear">Clear filters</button></div>`;
  else if(payload.status==='source_unavailable')notice=`<div class="material-empty" role="alert" data-status="source_unavailable"><h2>Source unavailable</h2>${action}<p>Results from sources that can be read are still listed.</p><button type="button" class="material-reload" data-action="retry">Try again</button> <a href="#/library?view=sources">Sources &amp; imports</a></div>`;
  return {count,filters,notice};
}

export async function loadSearch(main,isCurrent){
  stopRemembering();
  const restored=restoredView(location.hash,history.state);
  let version=0,rows=[],groups={},selected=restored.selected,ready=false;
  main.innerHTML=`<section class="materials-shell" aria-labelledby="materials-title">
    <header class="materials-heading"><div><p class="material-eyebrow">Your working library</p><h1 id="materials-title">Library</h1>
    <p>Find Work, Builds and Library records by title across every repository.</p></div></header>
    ${libraryNavigation('search')}
    <form class="material-tools" role="search"><label class="material-search"><span aria-hidden="true">⌕</span><span class="sr-only">Search Work, Builds and Library</span><input type="search" name="q" maxlength="300" placeholder="Search by title or id…" value="${esc(restored.q)}"></label>
    <details class="material-filter-group" open><summary>Filters</summary><div class="material-filter-controls"></div></details></form>
    <div class="material-results"><div class="material-results-heading"><span role="status" aria-live="polite" class="material-count">Searching…</span><span>Repository · State · Type</span></div>
    <div class="material-list-state"></div><div class="material-search-results"></div><button type="button" class="material-more" hidden>Load more</button></div></section>`;
  const shell=main.querySelector('.materials-shell'),form=shell.querySelector('form'),controls=form.querySelector('.material-filter-controls');
  const count=shell.querySelector('.material-count'),state=shell.querySelector('.material-list-state'),results=shell.querySelector('.material-search-results'),more=shell.querySelector('.material-more');
  const live=()=>isCurrent()&&shell.isConnected;
  const view=()=>({...Object.fromEntries(FIELDS.map(k=>[k,form.elements[k]?.value??restored[k]])),selected,loaded:rows.length});
  const sync=(scrollY=window.scrollY)=>rememberView(history,location,view(),scrollY);
  async function refresh(append=false,restore=null){
    const ticket=++version,current=view(),target=append?rows.length+50:restore?.loaded||50,before=append?rows.length:0;
    let fetched=append?[...rows]:[],pageGroups=append?{...groups}:{},payload;
    ready=false;count.textContent='Searching…';more.disabled=true;
    try{
      do{
        const response=await fetch(searchPath({...current,offset:fetched.length,limit:Math.min(100,target-fetched.length)}),{headers:{Accept:'application/json'}});
        payload=await response.json();if(!response.ok)throw new Error(payload.error||'search_failed');
        if(!live()||ticket!==version)return;
        fetched.push(...payload.rows);
        pageGroups=Object.fromEntries(GROUPS.map(g=>[g,[...(pageGroups[g]||[]),...(payload.groups?.[g]||[])]]));
      }while(payload.rows.length&&fetched.length<target&&fetched.length<payload.total);
      rows=fetched;groups=pageGroups;
      const merged={...payload,rows,groups,view_state:current},shown=searchState(merged);
      // A filter select is replaced on every render; keep keyboard focus on it.
      const kept=controls.contains(document.activeElement)&&document.activeElement.name;
      count.textContent=shown.count;controls.innerHTML=shown.filters;state.innerHTML=shown.notice;results.innerHTML=searchResults(merged);
      if(kept)controls.querySelector(`select[name="${kept}"]`)?.focus();
      const active=FILTERS.filter(([k])=>current[k]).length;
      form.querySelector('summary').textContent=active?`Filters · ${active} active`:'Filters';
      more.hidden=rows.length>=payload.total;more.disabled=false;
      if(append)focusAdded(rows.slice(before));
      if(restore){
        const chosen=results.querySelector('[aria-current="true"]');
        if(restore.scrollY!==null)window.scrollTo({top:restore.scrollY,behavior:'instant'});
        else chosen?.scrollIntoView({block:'center'});
        chosen?.focus({preventScroll:true});
      }
      ready=true;sync();
    }catch(_){
      if(!live()||ticket!==version)return;
      count.textContent='Search unavailable';more.disabled=false;
      state.innerHTML='<div class="material-empty" role="alert"><h2>Couldn’t search</h2><p>Your search is kept. Check the connection and try again.</p><button type="button" data-action="retry">Try again</button></div>';
    }
  }
  // After Load more, focus the first new row that opens, else Load more or the last row.
  function focusAdded(added){
    const ids=new Set(added.map(r=>r.id)),links=[...results.querySelectorAll('a.material-row')];
    (links.find(a=>ids.has(a.dataset.id))||(more.hidden?links.at(-1):more))?.focus();
  }
  controls.innerHTML=searchState({view_state:restored}).filters;
  function change(delayed=false){
    clearTimeout(debounce);++version;ready=false;selected='';rows=[];groups={};results.innerHTML='';more.hidden=true;sync();
    if(delayed)debounce=setTimeout(()=>{if(live())refresh();},220);
    else return refresh();
  }
  state.onclick=e=>{
    const action=e.target.closest('[data-action]')?.dataset.action;
    if(action==='clear'){for(const k of FIELDS)form.elements[k].value='';form.elements.q.focus();return change();}
    else if(action==='retry')refresh();
  };
  let debounce;
  form.onsubmit=e=>{e.preventDefault();return change();};
  form.elements.q.oninput=()=>change(true);
  controls.onchange=()=>change();
  more.onclick=()=>refresh(true);
  results.onclick=e=>{
    const row=e.target.closest('a.material-row[data-id]');
    if(!row||!live())return;
    selected=row.dataset.id;sync();
    for(const item of results.querySelectorAll('[aria-current="true"]'))item.removeAttribute('aria-current');
    row.setAttribute('aria-current','true');
  };
  const onScroll=()=>{if(!live())stopRemembering();else if(ready)sync();};
  window.addEventListener('scroll',onScroll,{passive:true});
  stopRemembering=()=>{window.removeEventListener('scroll',onScroll);clearTimeout(debounce);};
  await refresh(false,restored);
}
