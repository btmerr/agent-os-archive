import assert from "node:assert/strict";
import { test } from "node:test";
import { materialMarkdown } from "../agentos/web/work-materials.js";
import { getWork } from "../agentos/web/work-api.js";

test("source HTML and script links stay inert", () => {
  const html = materialMarkdown('<script>alert(1)</script>\n\n[unsafe](javascript:alert)\n\n![image](https://example.com/tracker.png)');
  assert.ok(!html.includes("<script"));
  assert.ok(!html.includes("<img"));
  assert.ok(!html.includes('href="javascript:'));
  assert.match(html, /&lt;script&gt;/);
});

test("readable structure preserves code, tables, and safe source links", () => {
  const html = materialMarkdown('## Outcome\n\n**Keep** `source_id`.\n\n- First\n- Second\n\n| Fact | State |\n| --- | --- |\n| Source | Present |\n\n[Official source](https://example.com/docs)\n\n[Local study](</a path/study.md>)\n\n```py\nprint("<safe>")\n```');
  assert.match(html, /<h3>Outcome<\/h3>/);
  assert.match(html, /<code>source_id<\/code>/);
  assert.match(html, /<ul><li>First<\/li><li>Second<\/li><\/ul>/);
  assert.match(html, /<th>Fact<\/th>/);
  assert.match(html, /<td>Present<\/td>/);
  assert.match(html, /rel="noopener noreferrer"/);
  assert.match(html, />Local study<\/span>/);
  assert.match(html, /&lt;safe&gt;/);
});

test("new Work retries only temporary read materialization and stays bounded", async () => {
  const original=globalThis.fetch;
  let calls=0;
  try {
    globalThis.fetch=async()=>{calls++;return {ok:calls>1,status:calls>1?200:503,json:async()=>calls>1?{id:'idea-fixture'}:{error:'read_unavailable'}};};
    assert.deepEqual(await getWork('idea-fixture'),{id:'idea-fixture'});
    assert.equal(calls,2);
    calls=0;
    globalThis.fetch=async()=>{calls++;return {ok:false,status:404,json:async()=>({error:'not_found'})};};
    await assert.rejects(getWork('missing'),error=>error.status===404);
    assert.equal(calls,1);
    calls=0;
    globalThis.fetch=async()=>{calls++;return {ok:false,status:503,json:async()=>({error:'read_unavailable'})};};
    await assert.rejects(getWork('unavailable'),error=>error.status===503);
    assert.equal(calls,3);
  } finally {globalThis.fetch=original;}
});
