'use strict';
// node --test tests/test_tool_output_ui.cjs
// 离线执行纯模块和真实 app.js Alert / hydrate；不启动服务、不使用浏览器或网络。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.join(__dirname, '..');
const app = fs.readFileSync(path.join(root, 'server/static/js/app.js'), 'utf8');
const moduleSource = fs.readFileSync(path.join(root, 'server/static/js/wb/tool-output.js'), 'utf8');
const template = fs.readFileSync(path.join(root, 'server/templates/index.html'), 'utf8');
const truncated = '[结果已截断：达到预算或搜索上限，请缩小范围或调整参数。]';
const longLine = '[部分长行已截断：需要完整原文时请用 read_file 定位读取。]';
function section(start, end) {
  const a = app.indexOf(start), b = app.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing source boundary: ${start}`);
  return app.slice(a, b);
}
function loadModule() {
  const ctx = { window: {} };
  vm.createContext(ctx);
  vm.runInContext(moduleSource, ctx);
  return ctx.window.NyaWorkbench.toolOutput;
}
const output = loadModule();
const raw = (matches, extra = {}) => JSON.stringify({ ok: true, matches, ...extra });
const source = (matches, extra) => output.sourceView('grep', raw(matches, extra));

test('new file-grouped format preserves indentation, blank lines and file order', () => {
  assert.equal(source([
    { path: 'b.py', content: '7 \tif ready:\n8     x = 1  \n9 \n...\n15 done()' },
    { path: 'a.py', content: '1 # 中文\n2   pass' },
  ]), 'b.py\n7 \tif ready:\n8     x = 1  \n9 \n...\n15 done()\na.py\n1 # 中文\n2   pass');
});

test('legacy hit windows merge overlap and adjacent lines; gaps alone use ...', () => {
  assert.equal(source([
    { path: 'one.py', content: '12-  context\n13:  HIT\n14-\n' },
    { path: 'two.py', content: '3:second' },
    { path: 'one.py', content: '13-  obsolete context\n14:\n15-\ttail\n' },
    { path: 'one.py', content: '20:last\n' },
    { path: 'one.py', content: '10-head\n11:join\n12-  context\n' },
  ]), 'one.py\n10 head\n11 join\n12   context\n13   HIT\n14 \n15 \ttail\n...\n20 last\ntwo.py\n3 second');
});

test('number sort is numeric, equal hits prefer the latest hit, raw legacy text is preserved', () => {
  assert.equal(source([
    { path: '__proto__', content: '10-old\n2:first\n2:latest' },
    { path: '__proto__', content: 'legacy text\n  unchanged\n' },
  ]), '__proto__\n2 latest\n...\n10 old\nlegacy text\n  unchanged\n');
  assert.equal(source([{ path: 'large', content: '9007199254740993 a\n9007199254740994 b' }]),
    'large\n9007199254740993 a\n9007199254740994 b');
});

test('empty matches and truncation notices match the Python formatter', () => {
  assert.equal(source([]), '无匹配。');
  assert.equal(source([], { count: 0, returned: 0, truncated: false, line_truncated: false }), '无匹配。');
  assert.equal(source([], { truncated: true }), truncated);
  assert.equal(source([], { line_truncated: true }), '无匹配。\n' + longLine);
  assert.equal(source([{ path: 'x', content: '1 cut' }], { truncated: true, line_truncated: true }),
    'x\n1 cut\n' + truncated + '\n' + longLine);
});

test('additional grep metadata is retained rather than silently dropped', () => {
  assert.equal(source([], { count: 0, returned: 0, count_is_lower_bound: false,
    message: 'notice', warning: { ok: false, rows: [] }, output: '{"ok":false}' }),
  '无匹配。\nnotice\nwarning:\n  ok: false\n  rows:\n    （空列表）\noutput:\n{"ok":false}');
});

test('failure, malformed structures, invalid JSON and non-grep fall back safely', () => {
  const values = [null, undefined, {}, '', '{', 'null', 'true', '[]',
    '{"ok":false,"matches":[]}', '{"ok":"true","matches":[]}', '{"matches":[]}',
    '{"ok":true,"matches":{}}',
    raw([null]), raw([[]]), raw([{ path: 'x' }]), raw([{ path: 1, content: '1 x' }]),
    raw([{ path: 'x', content: 1 }]), raw([{ path: 'x', content: '1 x', unknown: true }])];
  for (const value of values) assert.equal(output.sourceView('grep', value), null, String(value));
  for (const name of ['read_file', 'shell_exec', 'unknown', 'Grep']) {
    assert.equal(output.sourceView(name, raw([])), null, name);
  }
});

test('the pure projection never rewrites the raw JSON or interprets markup', () => {
  const original = ' { "ok": true, "matches": [{"path":"<svg onload=alert(1)>","content":"1 <img src=x onerror=alert(1)>"}], "count":1 }\n';
  const saved = original;
  assert.equal(output.sourceView('grep', original), '<svg onload=alert(1)>\n1 <img src=x onerror=alert(1)>');
  assert.equal(original, saved);
  assert.deepEqual(JSON.parse(original), JSON.parse(saved));
});

// 最小 DOM 桩：所有 innerHTML 写入立即失败，确保被测真实函数只能写 textContent。
class Element {
  constructor(tag = 'div', cls = '', text = '') {
    this.tagName = tag.toUpperCase();
    this.children = [];
    this.dataset = {};
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.isConnected = true;
    this.style = { setProperty() {} };
    const classes = new Set(cls.split(/\s+/).filter(Boolean));
    this.classList = {
      add: (...names) => names.forEach((name) => classes.add(name)),
      remove: (...names) => names.forEach((name) => classes.delete(name)),
      contains: (name) => classes.has(name),
    };
    this.textContent = text;
  }
  set textContent(value) { this.text = String(value); this.children = []; }
  get textContent() { return this.text; }
  set innerHTML(_) { throw new Error('tool output must never enter innerHTML'); }
  appendChild(child) { this.children.push(child); return child; }
  setAttribute(key, value) { this.attributes[key] = String(value); }
  getAttribute(key) { return this.attributes[key]; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  click() { for (const fn of this.listeners.click || []) fn({ target: this }); }
  closest() { return null; }
  focus() {}
  querySelector(selector) {
    for (const child of this.children) {
      if (selector.startsWith('.') && child.classList.contains(selector.slice(1))) return child;
      const found = child.querySelector(selector);
      if (found) return found;
    }
    return null;
  }
  querySelectorAll(selector) {
    const matches = [];
    for (const child of this.children) {
      if (selector.startsWith('.') && child.classList.contains(selector.slice(1))) matches.push(child);
      matches.push(...child.querySelectorAll(selector));
    }
    return matches;
  }
  get childElementCount() { return this.children.length; }
  getBoundingClientRect() { return { left: 0, top: 0, width: 80, height: 30 }; }
}
function setup() {
  const ids = ['Dialog', 'Panel', 'Close', 'Title', 'Meta', 'Status', 'Params', 'Summary',
    'Json', 'JsonSize', 'JsonTitle', 'ViewToggle'];
  const nodes = Object.fromEntries(ids.map((id) => [id, new Element(id === 'ViewToggle' ? 'button' : 'div')]));
  nodes.Dialog.hidden = true;
  const chips = [];
  const ctx = {
    window: { innerWidth: 900, innerHeight: 700, addEventListener() {} },
    document: { addEventListener() {}, querySelectorAll: () => chips },
    TextEncoder, clearTimeout, setTimeout,
    $: (selector) => nodes[selector.replace('#toolDetail', '')],
    el: (tag, cls, text) => new Element(tag, cls || '', text || ''),
    prefersReducedMotion: true, announce() {}, requestAnimationFrame: (fn) => fn(),
    mountAppBlock() {}, followBottom() {}, queueVisual: (_, fn) => fn(),
  };
  vm.createContext(ctx);
  vm.runInContext(moduleSource, ctx);
  ctx.WB = ctx.window.NyaWorkbench;
  vm.runInContext(section('  function makeToolDetailAlert()', '  const APP_BLOCK_RESIZE_MESSAGE')
    + section('  function replayHistory(', '  /* 历史回放')
    + section('  function formatToolResult(', '  /* 流结束后')
    + section('  function hydrateVisibleToolRaw(', '  /* 与数据库对齐消息历史')
    + section('  function onRetry(', '  function clearRunRetryWaits(')
    + section('  function onTool(', '  function onImageGeneration(')
    + section('  function onToolResult(', '  /* ---------- 子代理卡片')
    + section('  function settleChips(', '  /* Web 挂起式提问')
    + '\nthis.api = { toolDetailAlert, makeToolChip, appendToolResult, hydrateVisibleToolRaw, onTool, onToolResult, onRetry, settleChips, replayHistory };', ctx);
  const api = ctx.api;
  const chip = (seed = {}) => {
    const value = api.makeToolChip({ id: 'call-1', name: 'grep', displayName: '搜索', ...seed });
    chips.push(value);
    return value;
  };
  return { api, nodes, chip, ctx };
}

test('actual Alert defaults to source, toggles exact raw, and isolates choices per call', () => {
  const { api, nodes, chip } = setup();
  const original = '  {"ok":true,"matches":[{"path":"x","content":"1 中文"}]}\n';
  const first = chip({ rawResult: original, resolved: true, ok: true });
  first.click();
  assert.equal(nodes.Json.textContent, 'x\n1 中文');
  assert.equal(nodes.JsonTitle.textContent, '结果源码');
  assert.equal(nodes.ViewToggle.hidden, false);
  assert.equal(nodes.ViewToggle.getAttribute('aria-pressed'), 'false');
  assert.equal(nodes.JsonSize.textContent, '原始结果：' + Buffer.byteLength(original, 'utf8') + ' B');
  assert.match(nodes.JsonSize.getAttribute('aria-label'), /^原始结果字节数：/);
  nodes.ViewToggle.click();
  assert.equal(nodes.Json.textContent, original);
  assert.equal(nodes.JsonTitle.textContent, '结果原始 JSON');
  assert.equal(nodes.ViewToggle.getAttribute('aria-pressed'), 'true');
  assert.equal(nodes.ViewToggle.textContent, '源码');
  const second = chip({ id: 'call-2', rawResult: raw([]), resolved: true, ok: true });
  second.click();
  assert.equal(nodes.Json.textContent, '无匹配。');
  first.click();
  assert.equal(nodes.Json.textContent, original);
  api.toolDetailAlert.close();
  first.click();
  assert.equal(nodes.Json.textContent, original);
  nodes.ViewToggle.click();
  assert.equal(nodes.Json.textContent, 'x\n1 中文');
});

test('actual streaming result, input update and later hydrate preserve raw-view selection', () => {
  const { api, nodes, chip } = setup();
  const first = chip({ live: true });
  first.click();
  assert.equal(nodes.Json.textContent, '等待工具返回结果…');
  assert.equal(nodes.ViewToggle.hidden, true);
  const original = raw([{ path: 'stream.py', content: '1 live' }]);
  api.onToolResult({ lastPhase: { chips: { first } } },
    { tool_call_id: 'call-1', content: 'found', ok: true, raw_json: original });
  assert.equal(nodes.Json.textContent, 'stream.py\n1 live');
  nodes.ViewToggle.click();
  api.toolDetailAlert.appendInput(first, '{"pattern":"live"}', true);
  assert.equal(nodes.Json.textContent, original);
  const updated = raw([{ path: 'stream.py', content: '1 live\n2 hydrated' }]);
  api.hydrateVisibleToolRaw([{ role: 'tool', tool_call_id: 'call-1', content: updated }]);
  assert.equal(nodes.Json.textContent, updated);
  nodes.ViewToggle.click();
  assert.equal(nodes.Json.textContent, 'stream.py\n1 live\n2 hydrated');
  const newer = raw([{ path: 'stream.py', content: '3 newest' }]);
  api.toolDetailAlert.addResult(first, { content: 'updated', ok: true, rawResult: newer });
  assert.equal(nodes.Json.textContent, 'stream.py\n3 newest');
});

test('actual subagent hydrate uses the same Alert and never changes another call', () => {
  const { api, nodes, chip } = setup();
  const mainRaw = raw([{ path: 'main', content: '1 main' }]);
  const main = chip({ rawResult: mainRaw, resolved: true });
  const sub = chip({ id: 'sub-1', resolved: true });
  sub.click();
  const subRaw = raw([{ path: 'sub', content: '2 child' }]);
  api.hydrateVisibleToolRaw([{ role: 'subagent', content: JSON.stringify({ events: [
    { type: 'tool_result', tool_call_id: 'sub-1', raw_json: subRaw },
  ] }) }]);
  assert.equal(nodes.Json.textContent, 'sub\n2 child');
  nodes.ViewToggle.click();
  main.click();
  assert.equal(nodes.Json.textContent, 'main\n1 main');
  sub.click();
  assert.equal(nodes.Json.textContent, subRaw);
});

test('actual Alert retains raw fallbacks and read_file business JSON is opaque text', () => {
  const { api, nodes, chip } = setup();
  for (const [name, value, ok, expected] of [
    ['grep', '{"ok":false,"matches":[]}', false, '{\n  "ok": false,\n  "matches": []\n}'],
    ['grep', raw([{ path: 'x', extra: 1 }]), true, JSON.stringify(JSON.parse(raw([{ path: 'x', extra: 1 }])), null, 2)],
    ['grep', '<img onerror=alert(1)>', true, '<img onerror=alert(1)>'],
    ['grep', raw([]), false, JSON.stringify(JSON.parse(raw([])), null, 2)],
    ['shell_exec', raw([]), true, JSON.stringify(JSON.parse(raw([])), null, 2)],
    ['read_file', '  {"ok":true,"matches":[],"content":"<script>alert(1)</script>"}\n', true,
      '  {"ok":true,"matches":[],"content":"<script>alert(1)</script>"}\n'],
  ]) {
    chip({ name, rawResult: value, resolved: true, ok }).click();
    assert.equal(nodes.ViewToggle.hidden, true, name);
    assert.equal(nodes.Json.textContent, expected, name);
  }
  const first = chip({ rawResult: raw([]), resolved: true });
  first.click();
  nodes.ViewToggle.click();
  api.toolDetailAlert.setRawResult(first, 'broken');
  assert.equal(nodes.ViewToggle.hidden, true);
  assert.equal(nodes.Json.textContent, 'broken');
  const restored = raw([{ path: 'restored', content: '1 raw choice retained' }]);
  api.toolDetailAlert.setRawResult(first, restored);
  assert.equal(nodes.Json.textContent, restored);
});

test('actual Alert renders XSS payload as text in both views with zero DOM children', () => {
  const { nodes, chip } = setup();
  const payload = raw([{ path: '<svg onload=alert(1)>', content: '1 <img src=x onerror=alert(1)>' }]);
  chip({ rawResult: payload, resolved: true, ok: true }).click();
  assert.equal(nodes.Json.textContent, '<svg onload=alert(1)>\n1 <img src=x onerror=alert(1)>');
  assert.equal(nodes.Json.children.length, 0);
  nodes.ViewToggle.click();
  assert.equal(nodes.Json.textContent, payload);
  assert.equal(nodes.Json.children.length, 0);
});

test('PRiSM verdicts follow live results and retain existing details and accessible names', () => {
  const { api, nodes, chip } = setup();
  const first = chip({ live: true });
  const badge = first.querySelector('.prism-tool-verdict');
  assert.equal(first.dataset.prismVerdict, 'pending');
  assert.equal(badge.getAttribute('aria-hidden'), 'true');
  assert.equal(badge.dataset.label, undefined);
  assert.equal(first.getAttribute('aria-label'), '查看搜索调用详情');
  first.click();
  assert.equal(nodes.Status.dataset.state, 'pending');
  assert.equal(nodes.Status.textContent, '执行中');
  assert.equal(nodes.Dialog.getAttribute('aria-describedby'), 'toolDetailStatus toolDetailSummary');
  assert.equal(nodes.Status.getAttribute('aria-live'), 'polite');
  api.onToolResult({ lastPhase: { chips: { first } } },
    { tool_call_id: 'call-1', content: 'found', ok: true, raw_json: raw([]) });
  assert.equal(first.dataset.prismVerdict, 'success');
  assert.equal(badge.dataset.label, 'CRITICAL PERFECT');
  assert.equal(first.getAttribute('aria-label'), '查看搜索调用详情，执行成功');
  assert.equal(nodes.Status.dataset.state, 'success');
  assert.equal(nodes.Status.textContent, '执行完成');
  assert.equal(nodes.Summary.textContent, 'found');
  assert.equal(nodes.Json.textContent, '无匹配。');
  api.onToolResult({ lastPhase: { chips: { first } } },
    { tool_call_id: 'call-1', content: 'failed', ok: false, raw_json: raw([]) });
  assert.equal(first.dataset.prismVerdict, 'fail');
  assert.equal(badge.dataset.label, 'MISS');
  assert.equal(first.getAttribute('aria-label'), '查看搜索调用详情，执行失败');
  assert.equal(nodes.Status.dataset.state, 'fail');
  assert.equal(nodes.Status.textContent, '执行失败');
  assert.equal(nodes.Summary.textContent, 'found\nfailed');
  api.appendToolResult(first, 'later success', true, raw([]));
  assert.equal(first.dataset.prismVerdict, 'fail');
  assert.equal(nodes.Status.dataset.state, 'fail');
  assert.deepEqual(first.querySelectorAll('.tool-result-mark').map(mark => mark.textContent), ['✓', '✕', '✓']);
  assert.equal(nodes.Summary.textContent, 'found\nfailed\nlater success');
});

test('PRiSM verdict reads real structured status rather than a friendly-string success fallback', () => {
  const { api, nodes, chip } = setup();
  const cases = [
    ['grep', false, raw([]), 'fail'],
    ['grep', true, '{"ok":false,"msg":"bad"}', 'fail'],
    ['grep', undefined, '{"error":"tool exception"}', 'fail'],
    ['grep', true, '{"ok":false,"msg":"cut ...', 'fail'],
    ['shell_exec', true, '{"ok":true,"output":"bad","exit_code":2}', 'fail'],
    ['shell_exec', true, '{"ok":true,"output":"cut ... "exit_code": 2}', 'fail'],
    ['shell_exec', undefined, '{"ok":true,"exit_code":0}', 'success'],
    ['grep', true, '{"ok":true,"matches":[],"warning":{"error":"business"}}', 'success'],
    ['grep', undefined, 'ordinary unstructured output', 'unknown'],
    ['grep', undefined, '{"output":"no status"}', 'unknown'],
    ['read_file', true, '{"ok":false,"error":"file content"}', 'success'],
    ['read_file', undefined, '{"ok":false,"error":"file content"}', 'unknown'],
    ['unknown_extension', undefined, '{"ok":false,"error":"business"}', 'unknown'],
  ];
  for (const [name, ok, rawResult, expected] of cases) {
    const item = chip({ name });
    api.appendToolResult(item, 'summary', ok, rawResult);
    assert.equal(item.dataset.prismVerdict, expected, `${name} ${rawResult}`);
    assert.equal(item.querySelector('.prism-tool-verdict').dataset.label,
      expected === 'fail' ? 'MISS' : expected === 'success' ? 'CRITICAL PERFECT' : '');
    assert.equal(item.querySelector('.tool-result-mark').textContent,
      expected === 'fail' ? '✕' : expected === 'success' ? '✓' : '');
    item.click();
    assert.equal(nodes.Status.dataset.state, expected, `${name} ${rawResult}`);
    assert.equal(nodes.Status.textContent,
      expected === 'fail' ? '执行失败' : expected === 'success' ? '执行完成' : '执行结果未知');
    assert.equal(nodes.Summary.textContent, 'summary');
  }
});

test('missing and interrupted calls do not receive a PRiSM result verdict', () => {
  const { api, nodes, chip, ctx } = setup();
  const pending = chip();
  pending.click();
  assert.equal(nodes.Status.dataset.state, 'pending');
  assert.equal(nodes.Status.textContent, '执行中');
  assert.equal(nodes.Json.textContent, '等待工具返回结果…');
  const missing = chip();
  missing.click();
  api.settleChips({ chips: { missing } }, {});
  assert.equal(missing.dataset.prismVerdict, 'unknown');
  assert.equal(missing.querySelector('.prism-tool-verdict').dataset.label, '');
  assert.match(missing.getAttribute('aria-label'), /执行结果未知/);
  assert.equal(nodes.Status.dataset.state, 'unknown');
  assert.equal(nodes.Status.textContent, '执行结果未知');
  assert.equal(nodes.Summary.textContent, '未收到执行结果');
  assert.equal(nodes.Json.textContent, '未收到工具原始结果。');
  assert.equal(missing.querySelector('.tool-result-mark'), null);
  assert.equal(missing.dataset.detailError, undefined);
  const interrupted = chip();
  interrupted.click();
  ctx.finalizePhase = () => {};
  api.onRetry({ phase: { chips: { interrupted } } }, { partial: true });
  assert.equal(interrupted.dataset.prismVerdict, 'unknown');
  assert.equal(interrupted.querySelector('.prism-tool-verdict').dataset.label, '');
  assert.match(interrupted.getAttribute('aria-label'), /执行结果未知/);
  assert.equal(nodes.Status.dataset.state, 'unknown');
  assert.equal(nodes.Status.textContent, '执行结果未知');
  assert.equal(nodes.Summary.textContent, '未执行 · 输出中断');
  assert.equal(nodes.Json.textContent, '未收到工具原始结果。');
  assert.equal(interrupted.querySelector('.tool-result-mark').textContent, '');
  assert.equal(interrupted.dataset.detailError, undefined);
});

test('a later real result can resolve an unknown placeholder without rewriting its record', () => {
  const { api, nodes, chip } = setup();
  const first = chip();
  first.click();
  api.settleChips({ chips: { first } }, {});
  api.onToolResult({ lastPhase: { chips: { first } } },
    { tool_call_id: 'call-1', content: 'found', ok: true, raw_json: raw([]) });
  assert.equal(first.dataset.prismVerdict, 'success');
  assert.equal(nodes.Status.dataset.state, 'success');
  assert.equal(nodes.Summary.textContent, '未收到执行结果\nfound');
  assert.equal(nodes.Json.textContent, '无匹配。');
  assert.equal(first.children[1].querySelector('.tool-result-text').textContent, '未收到执行结果');
  assert.equal(first.children[2].querySelector('.tool-result-mark').textContent, '✓');
});

test('direct detail updates use the same verdict as the label', () => {
  const { api, nodes, chip } = setup();
  const first = chip();
  first.click();
  api.toolDetailAlert.addResult(first, { content: 'failed', ok: true, rawResult: '{"ok":false}' });
  assert.equal(first.dataset.prismVerdict, 'fail');
  assert.equal(first.getAttribute('aria-label'), '查看搜索调用详情，执行失败');
  assert.equal(nodes.Status.dataset.state, 'fail');
  assert.equal(nodes.Summary.textContent, 'failed');
  const unknown = chip();
  unknown.click();
  api.toolDetailAlert.addResult(unknown, { content: 'opaque result' });
  assert.equal(unknown.dataset.prismVerdict, 'unknown');
  assert.equal(nodes.Status.dataset.state, 'unknown');
});

test('late raw hydrate can reveal failure without rewriting result details', () => {
  const { api, nodes, chip } = setup();
  const first = chip();
  api.onToolResult({ lastPhase: { chips: { first } } },
    { tool_call_id: 'call-1', content: '已执行', ok: true });
  assert.equal(first.dataset.prismVerdict, 'success');
  assert.equal(first.querySelector('.tool-result-mark').textContent, '✓');
  first.click();
  const failedRaw = '{"ok":false,"msg":"failure"}';
  api.hydrateVisibleToolRaw([{ role: 'tool', tool_call_id: 'call-1', content: failedRaw }]);
  assert.equal(first.dataset.prismVerdict, 'fail');
  assert.equal(first.querySelector('.prism-tool-verdict').dataset.label, 'MISS');
  assert.equal(first.getAttribute('aria-label'), '查看搜索调用详情，执行失败');
  assert.equal(first.querySelector('.tool-result-mark').textContent, '✕');
  assert.equal(first.querySelector('.tool-result').classList.contains('fail'), true);
  assert.equal(first.dataset.detailError, 'true');
  assert.equal(nodes.Status.dataset.state, 'fail');
  assert.equal(nodes.Status.textContent, '执行失败');
  assert.equal(nodes.Summary.textContent, '已执行');
  assert.equal(nodes.Json.textContent, JSON.stringify(JSON.parse(failedRaw), null, 2));
  const recovered = chip({ id: 'recovered' });
  assert.equal(recovered.dataset.prismVerdict, 'pending');
  api.hydrateVisibleToolRaw([{ role: 'tool', tool_call_id: 'recovered', content: failedRaw }]);
  assert.equal(recovered.dataset.prismVerdict, 'fail');
  recovered.click();
  assert.equal(nodes.Status.dataset.state, 'fail');
  assert.equal(nodes.Summary.textContent, '未提供结果简述。');
});

test('history replay classifies original result, not truncated display fallback', () => {
  const { api, ctx, nodes } = setup();
  const turns = [];
  Object.assign(ctx, {
    state: {}, SEGMENT_INITIAL: 5,
    els: { thread: { querySelectorAll: () => [], scrollHeight: 1, clientHeight: 0 },
      emptyState: { classList: { add() {} } } },
    resetAppBlocks() {}, mountSegment() {}, mountResponseActions() {}, scrollToBottom() {},
    finalizePhase() {}, endTurn() {}, toolDisplayName: name => name, buildTimingEl: () => null,
    makeTurn() { const turn = { wrap: new Element(), inner: new Element(), phase: null }; turns.push(turn); return turn; },
    ensurePhase(turn) { return turn.phase ||= { index: 0, chips: {} }; },
  });
  const calls = ['failed', 'unknown', 'success'].map(id => ({ id, function: { name: 'grep', arguments: '{}' } }));
  api.replayHistory([
    { role: 'assistant', tool_calls: calls },
    { role: 'tool', tool_call_id: 'failed', content: '{"ok":false,"msg":"' + 'x'.repeat(300) + '"}' },
    { role: 'tool', tool_call_id: 'unknown', content: 'plain text without status' },
    { role: 'tool', tool_call_id: 'success', content: raw([]), tool_results: [{ content: 'found', ok: true }] },
  ]);
  const items = turns[0].inner.children;
  assert.deepEqual(items.map(item => item.dataset.prismVerdict), ['fail', 'unknown', 'success']);
  assert.equal(items[0].querySelector('.prism-tool-verdict').dataset.label, 'MISS');
  assert.ok(items[0].children[1].children[1].textContent.endsWith(' …'));
  assert.equal(items[0].querySelector('.tool-result-mark').textContent, '✕');
  assert.equal(items[1].querySelector('.tool-result-mark').textContent, '');
  assert.equal(items[2].querySelector('.tool-result-mark').textContent, '✓');
  items[0].click();
  assert.equal(JSON.parse(nodes.Json.textContent).msg, 'x'.repeat(300));
  for (const [item, state] of [[items[0], 'fail'], [items[1], 'unknown'], [items[2], 'success']]) {
    item.click();
    assert.equal(nodes.Status.dataset.state, state);
  }
});

test('pre-resolved main chips and opaque unknown results use the same detail state', () => {
  const { api, nodes, chip } = setup();
  for (const [seed, state] of [
    [{ name: 'shell_exec', ok: true, rawResult: '{"ok":true,"exit_code":2}' }, 'fail'],
    [{ name: 'read_file', rawResult: '{"ok":false}' }, 'unknown'],
    [{ name: 'grep', ok: true, rawResult: raw([]) }, 'success'],
  ]) {
    const item = chip({ ...seed, resolved: true });
    item.click();
    assert.equal(item.dataset.prismVerdict, state);
    assert.equal(nodes.Status.dataset.state, state);
  }
  const unknown = chip();
  api.onToolResult({ lastPhase: { chips: { unknown } } },
    { tool_call_id: 'call-1', content: '', raw_json: 'opaque' });
  unknown.click();
  assert.equal(nodes.Status.dataset.state, 'unknown');
  assert.equal(nodes.Summary.textContent, '未提供结果简述');
  assert.equal(unknown.querySelector('.tool-result-mark').textContent, '');
});

test('nested tool calls show their own verdict from the child result', () => {
  const { api, ctx, nodes } = setup();
  ctx.ensurePhase = turn => turn.phase ||= { index: 0, chips: {} };
  ctx.endSummary = () => {};
  ctx.toolDisplayName = name => name;
  const sub = { parentTurn: {}, inner: new Element() };
  api.onTool(sub, { new: true, id: 'child', name: 'grep' });
  const child = sub.inner.children[0];
  assert.equal(child.dataset.prismVerdict, 'pending');
  api.onToolResult(sub, { tool_call_id: 'child', content: 'done', ok: true, raw_json: raw([]) });
  assert.equal(child.dataset.prismVerdict, 'success');
  assert.equal(child.querySelector('.prism-tool-verdict').dataset.label, 'CRITICAL PERFECT');
  child.click();
  assert.equal(nodes.Status.dataset.state, 'success');
  assert.equal(child.querySelector('.tool-result-mark').textContent, '✓');
});

test('static contract: live/history/subagent/hydrate share the Alert and dependency/cache are explicit', () => {
  const alert = section('  function makeToolDetailAlert()', '  const toolDetailAlert =');
  assert.doesNotMatch(alert, /\.innerHTML\s*=/);
  assert.match(section('  function makeToolChip(', '  const APP_BLOCK_RESIZE_MESSAGE'), /toolDetailAlert\.register\(chip, seed\)/);
  assert.match(section('  function appendToolResult(', '  const APP_BLOCK_RESIZE_MESSAGE'), /toolDetailAlert\.addResult\(chip, payload\)/);
  const history = section('  function replayHistory(', '  function mountSubagentReplay(');
  assert.match(history, /makeToolChip\(/);
  assert.match(history, /appendToolResult\(chip,.*m\.content/);
  assert.match(history, /toolDetailAlert\.setRawResult\(chip, m\.content/);
  const live = section('  function onTool(', '  function onImage(');
  assert.match(live, /makeToolChip\(/);
  assert.match(section('  function onToolResult(', '  const SUBAGENT_TYPES'), /seg\.raw_json[\s\S]*appendToolResult\(/);
  assert.match(section('  function onSubagent(', '  function questionTurn('), /case "tool_result": onToolResult\(st, ev\)/);
  assert.match(section('  function mountSubagentReplay(', '  function loadOlderSegments('), /onSubagent\(turn, \{ id, sub: event \}\)/);
  assert.match(section('  function hydrateVisibleToolRaw(', '  async function syncMessages('), /toolDetailAlert\.setRawResult\(chip, rawResult\)/);
  assert.match(template, /<button type="button" class="wb-mini-btn" id="toolDetailViewToggle"[\s\S]*?aria-controls="toolDetailJson" aria-pressed="false" hidden>/);
  assert.ok(template.indexOf("filename='js/wb/tool-output.js'") < template.indexOf("filename='js/app.js'"));
  assert.match(template, /filename='js\/wb\/tool-output\.js'\) }}\?v=1/);
  assert.match(template, /filename='js\/app\.js'\) }}\?v=\d+/);
});
