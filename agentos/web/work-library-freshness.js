const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export const evidenceNeedsReview=status=>status&&status.status!=='current';
export function evidenceWarning(status){
  if(!evidenceNeedsReview(status))return '';
  return `<section class="review-warning" role="alert"><strong>${status.status==='changed'?'Implementation evidence changed':'Implementation evidence is unavailable'}</strong><p>The original proposal and your edits are retained. Recheck the cited evidence before saving or adding this work to the backlog.</p>${status.changes?.length?`<details><summary>Changed references · ${status.changes.length}</summary>${status.changes.map(x=>`<p>${esc(x.title)} · ${esc(x.status)}</p>`).join('')}</details>`:''}</section>`;
}
