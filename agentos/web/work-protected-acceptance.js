const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export function renderProtectedAcceptance(value){
  if(!value?.required)return '';
  const result=value.observation,passed=result?.passed===true&&value.binding==='current';
  const label=passed?'Protected checks passed':result?'Protected checks need attention':'Protected checks not run';
  return `<section class="build-section protected-acceptance" aria-labelledby="protected-acceptance-title"><p class="eyebrow">Owner-controlled evidence</p><h2 id="protected-acceptance-title">${label}</h2>
    <p>These checks are stored outside the candidate. Their results are separate from the candidate’s own tests.</p>
    ${value.binding!=='current'?'<p role="alert">The bound suite is unavailable or revoked. Select a current suite and obtain fresh approval before continuing.</p>':''}
    ${result?`<ul>${(result.checks||[]).map(c=>`<li>${esc(c.id)} — ${c.passed?'Passed':c.receipt_valid?'Expected behavior not observed':'Execution proof unavailable'}</li>`).join('')}</ul>${result.error?'<p role="status">The protected check could not complete. This is not a passing result.</p>':''}`:'<p>Ordinary tests alone cannot satisfy this requirement.</p>'}
    ${result?.test_mutations?.length?`<details><summary>Authoritative test changes requiring review · ${result.test_mutations.length}</summary><p>The existing reviewer must assess whether these changes weaken the checks. Missing confirmation blocks delivery.</p><ul>${result.test_mutations.map(t=>`<li>${esc(t)}</li>`).join('')}</ul></details>`:''}
    <details><summary>Evidence binding</summary><p>Suite ${esc(value.suite.suite_id)} · ${esc(value.suite.digest)}</p><p>Observed candidate ${esc(value.observed_head||'Not yet recorded')}</p></details></section>`;
}
