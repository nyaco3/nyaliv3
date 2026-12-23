// Offline UI regressions, no browser/network or package dependencies.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
require('../server/static/js/wb/usage.js');
const {hitRate, contextBar} = globalThis.NyaWorkbench.usage;
assert.equal(hitRate({}).text, '—');
assert.equal(hitRate({totalMiss: 100}).text, '0.0%');
assert.equal(hitRate({totalCacheUnknownTokens: 100}).text, '未知');
const mixed = hitRate({totalHit: 60, totalMiss: 40, totalCacheUnknownTokens: 900});
assert.equal(mixed.text, '60.0%*');
assert.match(mixed.title, /900/);
const bar = contextBar({cacheKnown:false, cacheUnknownTokens:100, completion:20}, 200);
assert.equal(bar.tokens, 120);
assert.match(bar.detailText, /缓存未知/);
assert.doesNotMatch(bar.valueText, /命中 0/);
assert.deepEqual(bar.segments.map(x => x.width), [0,50,10]);

// Exercise the actual settings renderer against an in-memory DOM and fake PATCH.
const source = fs.readFileSync(require.resolve('../server/static/js/app.js'), 'utf8');
const start = source.indexOf('  function renderSourceList()');
const end = source.indexOf('  async function loadSources(', start);
assert.ok(start >= 0 && end > start);
const boxes = [];
function element(tag) {
  const node = {append(){}, appendChild(){}, setAttribute(){},
    addEventListener(name, fn) { this[name] = fn; }};
  if (tag === 'input') boxes.push(node);
  return node;
}
const sources = ['chatgpt:demo:test', 'custom', 'custom'].map((provider,i) => ({
  id:i+1, provider, name:'test', api_type:i===2?'completion':'responses', cache_key_override:false,
}));
const requests = [];
const context = {state:{sources}, sourceUI:{list:element(),count:{}}, el:element,
  document:{createDocumentFragment:element}, sourceProtocolLabel:t=>t, setSourceStatus(){},
  async sourceRequest(url, options) {
    requests.push([url,options.method,JSON.parse(options.body)]);
    if (requests.length === 2) throw new Error('failed');
    return {source: JSON.parse(options.body)};
  }};
vm.runInNewContext(source.slice(start,end)+'\nrenderSourceList();',context);
(async () => {
  assert.equal(boxes.length, 2);
  assert.ok(boxes.every(b=>b.type==='checkbox' && !b.checked));
  for (const box of boxes) { box.checked=true; await box.change(); assert.equal(box.disabled,false); }
  assert.deepEqual(requests[0], ['/api/model-sources/1','PATCH',{cache_key_override:true}]);
  assert.equal(sources[0].cache_key_override, true);
  assert.equal(boxes[1].checked,false);
  assert.equal(sources[1].cache_key_override,false);
  console.log('Cache UI: rates, segments, source controls, PATCH and rollback OK');
})().catch(err => {console.error(err); process.exitCode=1;});
