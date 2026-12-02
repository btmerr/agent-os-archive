/* Passkey-only entry. Secrets stay in HttpOnly cookies; no browser storage. */
'use strict';
const $=id=>document.getElementById(id);
let capability=location.hash.slice(1),state={csrf:{}},ceremony=null,codes=[],busy=false;
history.replaceState(null,'',location.pathname);
const ownerRecovery=location.pathname==='/auth/owner-recovery';
const enrollment=location.pathname==='/auth/enroll'||ownerRecovery;
const recovering=location.pathname==='/auth/recover';
function bytes(value){return Uint8Array.from(atob(value.replace(/-/g,'+').replace(/_/g,'/')),c=>c.charCodeAt(0));}
function base64(value){let text='';for(const b of new Uint8Array(value))text+=String.fromCharCode(b);return btoa(text).replace(/\+/g,'-').replace(/\//g,'_').replace(/=+$/,'');}
function options(value){const p=structuredClone(value);p.challenge=bytes(p.challenge);if(p.user)p.user.id=bytes(p.user.id);for(const list of ['allowCredentials','excludeCredentials'])for(const c of p[list]||[])c.id=bytes(c.id);return {publicKey:p};}
function response(credential){const r=credential.response,result={id:credential.id,rawId:base64(credential.rawId),type:credential.type,response:{clientDataJSON:base64(r.clientDataJSON)}};for(const name of ['attestationObject','authenticatorData','signature','userHandle'])if(r[name]!=null)result.response[name]=base64(r[name]);return result;}
async function api(path,data,context){const reply=await fetch(path,{method:'POST',credentials:'same-origin',cache:'no-store',headers:{'Content-Type':'application/json','X-AgentOS-Auth-CSRF':state.csrf[context]||''},body:JSON.stringify(data)});const result=await reply.json();if(!reply.ok)throw new Error(result.error||'request_refused');return result;}
function message(value,error=false){$('error').hidden=!error;$('notice').hidden=error||!value;(error?$('error'):$('notice')).textContent=value;}
function step(number){$('steps').hidden=!enrollment&&!codes.length;[...$('steps').children].forEach((item,i)=>{if(i+1===number)item.setAttribute('aria-current','step');else item.removeAttribute('aria-current');});}
function render(){
  $('actions').hidden=true;$('recovery-form').hidden=true;$('ready').hidden=true;$('codes').hidden=!codes.length;
  if(codes.length){step(2);$('title').textContent='Your passkey is saved';$('description').textContent='One more step: keep a way back into your account.';return;}
  if(state.signed_in&&!state.recovering){step(3);$('title').textContent='You’re signed in';$('description').textContent='Your account is protected by a passkey.';$('ready').hidden=false;$('account-actions').hidden=false;return;}
  if(state.owner_recovered){step(3);$('title').textContent='Owner passkey replaced';$('description').textContent='Your recovery enrollment is complete.';$('ready').hidden=false;$('account-actions').hidden=true;$('access-note').textContent='Workspace access remains paused until recovery checks are complete.';return;}
  if(recovering&&!state.recovering){$('eyebrow').textContent='Account recovery';$('title').textContent='Use a recovery code';$('description').textContent='A saved code lets you replace a lost passkey.';$('recovery-form').hidden=false;return;}
  const register=enrollment||state.recovering||ceremony&&ceremony.mode!=='login';step(1);
  $('title').textContent=ownerRecovery?'Replace the owner passkey':register?'Set up your passkey':'Sign in with a passkey';
  $('description').textContent=register?'Use this device or a security key. You’ll save recovery codes next.':'Use your fingerprint, face, device PIN, or a security key.';
  $('eyebrow').textContent=enrollment?'Owner setup':'Your account';$('actions').hidden=false;$('primary').textContent=register?'Create a passkey':'Sign in with a passkey';$('recovery-link').hidden=register;
  $('primary').disabled=busy||(enrollment&&!ceremony)||state.recovery_required&&!ownerRecovery;
}
async function load(){const reply=await fetch('/api/auth/session',{credentials:'same-origin',cache:'no-store'});if(!reply.ok)throw new Error('authentication_unavailable');state=await reply.json();ceremony=state.ceremony||null;render();}
async function work(task){if(busy)return;busy=true;for(const b of document.querySelectorAll('button'))b.disabled=true;message('Waiting for your device…');try{await task();message('');}catch(error){const cancelled=error.name==='NotAllowedError'||error.name==='AbortError';message(cancelled?'Passkey setup was cancelled. You can try again.':error.name==='InvalidStateError'?'This device already has a passkey. Sign in with it or use another device.':'This request could not be verified. Try signing in again, or request a new enrollment link.',true);}finally{busy=false;render();$('done').disabled=!$('saved').checked;for(const id of ['download','add','logout'])$(id).disabled=false;const submit=$('recovery-form').querySelector('button');submit.disabled=false;}}
async function begin(path,data,context){const result=await api(path,data,context);ceremony={mode:result.mode,options:result.options};state.csrf.ceremony=result.csrf;}
async function complete(){
  if(!window.PublicKeyCredential)throw new Error('passkeys_unavailable');
  if(!ceremony)await begin('/api/auth/login/options',{},'public');
  const login=ceremony.mode==='login';const credential=await navigator.credentials[login?'get':'create'](options(ceremony.options));
  const path=login?'/api/auth/login/complete':ceremony.mode==='owner_recovery'?'/api/auth/owner-recovery/complete':'/api/auth/enrollment/complete';
  const result=await api(path,{credential:response(credential)},'ceremony');
  codes=result.recovery_codes||[];ceremony=null;await load();state.owner_recovered=!!result.recovery_required;
  $('code-list').replaceChildren(...codes.map(value=>{const li=document.createElement('li');li.textContent=value;return li;}));$('saved').checked=false;render();
}
$('primary').addEventListener('click',()=>work(complete));
$('add').addEventListener('click',()=>work(async()=>{await begin('/api/auth/passkeys/options',{},'session');await complete();}));
$('logout').addEventListener('click',()=>work(async()=>{await api('/api/auth/logout',{},'session');codes=[];ceremony=null;$('code-list').replaceChildren();location.assign('/auth/sign-in');}));
$('recovery-form').addEventListener('submit',event=>{event.preventDefault();work(async()=>{const result=await api('/api/auth/recovery',{code:$('recovery-code').value.trim()},'public');$('recovery-code').value='';state.recovering=true;state.csrf.recovery=result.csrf;await begin('/api/auth/recovery/options',{},'recovery');render();});});
$('saved').addEventListener('change',()=>{$('done').disabled=!$('saved').checked;});
$('done').addEventListener('click',()=>{codes=[];$('code-list').replaceChildren();render();});
$('download').addEventListener('click',()=>{const url=URL.createObjectURL(new Blob(['Agent OS recovery codes\nEach code works once. Keep these offline.\n\n'+codes.join('\n')+'\n'],{type:'text/plain'}));const link=document.createElement('a');link.href=url;link.download='agent-os-recovery-codes.txt';link.click();setTimeout(()=>URL.revokeObjectURL(url),1000);});
(async()=>{try{await load();if(capability&&enrollment){await begin(ownerRecovery?'/api/auth/owner-recovery/exchange':'/api/auth/enrollment/exchange',{token:capability},'public');capability='';render();}message(enrollment&&!ceremony&&!state.signed_in?'Open the enrollment link supplied by your installation owner.':'');}catch(error){message('Account access is unavailable. The enrollment link may have expired or already been used.',true);$('primary').disabled=true;}})();
