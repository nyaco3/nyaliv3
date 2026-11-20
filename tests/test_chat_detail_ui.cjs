'use strict';
// node --test tests/test_chat_detail_ui.cjs
// 离线执行真实 app.js 投影模块；不访问网络、不重建工具/iframe/交互 DOM。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const app = fs.readFileSync(path.join(__dirname, '../server/static/js/app.js'), 'utf8');
const css = fs.readFileSync(path.join(__dirname, '../server/static/css/chat-detail.css'), 'utf8');
function section(start, end) {
  const a = app.indexOf(start), b = app.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing boundary: ${start}`);
  return app.slice(a, b);
}
class Element {
  constructor(tag = 'div', cls = '', text = '') {
    this.tag = tag; this.cls = cls; this.textContent = text;
    this.children = []; this.dataset = {}; this.attrs = {}; this.listeners = {};
    this.parentElement = null; this.scrollWidth = 900; this.scrollLeft = 0;
    const classes = new Set(cls.split(/\s+/));
    this.classList = {
      contains: name => classes.has(name),
      toggle(name, force) {
        const on = force === undefined ? !classes.has(name) : force;
        if (on) classes.add(name); else classes.delete(name);
        return on;
      },
    };
  }
  setAttribute(name, value) { this.attrs[name] = value; }
  addEventListener(name, listener) { this.listeners[name] = listener; }
  click() { this.listeners.click?.(); }
  append(...items) { items.forEach(item => this.appendChild(item)); }
  appendChild(item) {
    item.remove(); item.parentElement = this; this.children.push(item); return item;
  }
  remove() {
    if (this.parentElement) this.parentElement.children = this.parentElement.children.filter(item => item !== this);
    this.parentElement = null;
  }
  get lastElementChild() { return this.children.at(-1) || null; }
}
function setup(initial = 'concise', withMarkdown = false, random = () => 0.2, labels = ['正在思考中……']) {
  let mode = initial, nextTimer = 0, renders = 0, randomCalls = 0;
  const timers = new Map(), listeners = {}, observers = [], parsed = [], sanitized = [];
  const window = {
    NyaliPersonalization: { detail: () => mode, thinkingLabels: () => labels },
    addEventListener: (name, handler) => { listeners[name] = handler; },
    setTimeout: fn => { const id = ++nextTimer; timers.set(id, fn); return id; },
    clearTimeout: id => timers.delete(id),
  };
  if (initial === null) delete window.NyaliPersonalization;
  if (withMarkdown) {
    window.marked = { parseInline(value) { parsed.push(value); renders++; return '<strong>' + value + '</strong>'; } };
    window.DOMPurify = { sanitize(value, config) { sanitized.push(config); return value; } };
  }
  const ctx = {
    window, el: (tag, cls, text) => new Element(tag, cls, text), followBottom() {},
    Math: Object.assign(Object.create(Math), { random: () => { randomCalls++; return random(); } }),
    state: { models: [{ id: 'astra', display_name: 'GPT 6.2 Astra' }, { id: 'other', display_name: 'Other Model' }] },
    MutationObserver: class {
      constructor(fn) { this.fn = fn; observers.push(this); }
      observe(target) { this.target = target; }
      disconnect() { this.disconnected = true; }
    },
  };
  vm.createContext(ctx);
  vm.runInContext(section('  function modelDisplayName(id)', '  /* 子代理控制只对')
    + section('  function makeChatDetailProjection()', '  const chatDetailProjection =')
    + '\nthis.projection = makeChatDetailProjection();', ctx);
  const turn = { inner: new Element(), questions: {} };
  const view = ctx.projection.bind(turn);
  return {
    turn, view, timers, observers, parsed, sanitized,
    get renders() { return renders; },
    get randomCalls() { return randomCalls; },
    flush() {
      let count = 0;
      while (timers.size) {
        assert.ok(++count < 10, 'timers must settle');
        const entries = [...timers]; timers.clear(); entries.forEach(([, fn]) => fn());
      }
    },
    mode(value) { mode = value; listeners['nyali:personalization']({ detail: { detail: value } }); },
    line() { return turn.inner.children.find(item => item.cls === 'chat-detail-status'); },
    text() { return this.line()?.children[1].children[0]; },
    toggle() { return this.line()?.children.find(item => item.cls === 'chat-detail-subagent-toggle'); },
    list() { return this.line()?.children.find(item => item.cls === 'chat-detail-subagent-list'); },
  };
}

test('starts thinking, renders only current newline/explicit segment, prefers summary per round', () => {
  const h = setup();
  assert.equal(h.text().textContent, '正在思考中……');
  h.view.event({ type: 'reasoning', content: 'first' }); h.flush();
  assert.equal(h.text().textContent, 'first');
  h.view.event({ type: 'reasoning', content: '\nsecond\r\nthird' }); h.flush();
  assert.equal(h.text().textContent, 'third');
  h.view.event({ type: 'reasoning_summary', item_id: 'a', summary_index: 0, content: '**摘要**' }); h.flush();
  assert.equal(h.text().textContent, '**摘要**');
  h.view.event({ type: 'reasoning', content: 'ignored raw' }); h.flush();
  assert.equal(h.text().textContent, '**摘要**');
  h.view.event({ type: 'reasoning_summary', item_id: 'a', summary_index: 1, content: 'new part' }); h.flush();
  assert.equal(h.text().textContent, 'new part');
  h.view.event({ type: 'reasoning_summary', item_id: 'a', summary_index: 1, new: true, content: 'restart' }); h.flush();
  assert.equal(h.text().textContent, 'restart');
  h.view.event({ type: 'round_start', round: 2 }); h.flush();
  assert.equal(h.text().textContent, '正在思考中……');
  h.view.event({ type: 'reasoning', content: 'raw again' }); h.flush();
  assert.equal(h.text().textContent, 'raw again');
  h.view.event({ type: 'reasoning_summary', item_id: 'empty', new: true, content: '' }); h.flush();
  assert.equal(h.text().textContent, '正在思考中……');
  h.view.event({ type: 'reasoning_summary', item_id: 'empty', content: 'fresh' }); h.flush();
  assert.equal(h.text().textContent, 'fresh');
});

test('tool/wait/retry/body transitions preserve one tail line and fade existing text', () => {
  const h = setup();
  const line = h.line();
  for (const [event, expected] of [
    [{ type: 'tool', content: '{' }, '正在执行工具……'],
    [{ type: 'confirm' }, '等待你的操作'],
    [{ type: 'retry' }, '重试中……'],
    [{ type: 'retry_start' }, '正在思考中……'],
    [{ type: 'tool_result' }, '正在执行工具……'],
  ]) {
    h.view.event(event); h.flush(); assert.equal(h.text().textContent, expected);
    assert.equal(h.line(), line);
  }
  const body = new Element('div', 'content', 'body');
  h.turn.inner.appendChild(body);
  h.view.event({ type: 'content', content: 'body' }); h.flush();
  assert.equal(h.turn.inner.lastElementChild, line);
  assert.equal(line.classList.contains('is-fading'), true);
  assert.equal(h.text().textContent, '正在执行工具……');
  h.view.event({ type: 'tool' }); h.flush();
  assert.equal(line.classList.contains('is-fading'), false);
  assert.ok(h.turn.inner.children.includes(body));
});

test('pending child questions keep waiting through unrelated events until answered', () => {
  const h = setup();
  h.turn.questions.child = { answered: false, enabled: false }; // also while POSTing answer
  h.view.event({ type: 'subagent', sub: { type: 'question' } }); h.flush();
  h.view.event({ type: 'tool_result' }); h.flush();
  assert.equal(h.text().textContent, '等待你的操作');
  h.turn.questions.child.answered = true;
  h.view.resume(); h.flush();
  assert.equal(h.text().textContent, '正在执行工具……');
});

test('detail changes keep exact body, approval input and iframe nodes; latest trace survives detailed mode', () => {
  const h = setup('detailed');
  assert.equal(h.line(), undefined);
  const body = new Element('div', 'content');
  const approval = new Element('input', 'question-input', 'unfinished answer');
  const frame = new Element('iframe', 'app-block-card');
  h.turn.inner.append(body, approval, frame);
  h.view.event({ type: 'reasoning', content: 'latest' }); h.flush();
  h.mode('concise');
  assert.equal(h.text().textContent, 'latest');
  const line = h.line();
  h.mode('standard');
  assert.equal(h.text().textContent, 'latest');
  h.view.event({ type: 'reasoning_summary', content: 'first\ncurrent summary' }); h.flush();
  assert.equal(h.text().textContent, 'current summary');
  h.view.event({ type: 'reasoning', content: 'ignored raw' }); h.flush();
  assert.equal(h.text().textContent, 'current summary');
  h.mode('detailed');
  assert.deepEqual(h.turn.inner.children, [body, approval, frame]);
  h.mode('concise');
  assert.equal(h.line(), line);
  assert.equal(h.text().textContent, 'current summary');
  h.mode('standard');
  h.view.event({ type: 'tool' }); h.flush();
  assert.equal(h.line().classList.contains('is-fading'), true);
  assert.deepEqual(h.turn.inner.children.slice(0, 3), [body, approval, frame]);
  assert.equal(approval.textContent, 'unfinished answer');
});

test('unknown preferences and missing personalization module default to standard', () => {
  for (const value of ['invalid', null]) {
    const h = setup(value);
    assert.equal(h.text().textContent, '正在思考中……');
    h.view.event({ type: 'tool' }); h.flush();
    assert.ok(h.line().classList.contains('is-fading'));
    h.mode('detailed'); assert.equal(h.line(), undefined);
    h.mode(undefined); assert.ok(h.line());
  }
});

test('Markdown is escaped, allowlist-sanitized, render-throttled and bounded; follows horizontal tail', () => {
  const h = setup('concise', true);
  const initial = h.renders;
  for (let i = 0; i < 100; i++) h.view.event({ type: 'reasoning', content: '**a**' });
  assert.equal(h.renders, initial);
  assert.equal(h.timers.size, 1);
  h.flush(); assert.equal(h.renders, initial + 1);
  h.view.event({ type: 'reasoning', content: '\n<img src=x onerror=alert(1)><script>bad()</script> **safe**' }); h.flush();
  assert.ok(h.parsed.at(-1).includes('&lt;script&gt;'));
  assert.ok(!h.parsed.at(-1).includes('<img'));
  assert.deepEqual(Array.from(h.sanitized.at(-1).ALLOWED_ATTR), []);
  assert.ok(!h.sanitized.at(-1).ALLOWED_TAGS.includes('img'));
  h.view.event({ type: 'reasoning', content: '\n' + 'x'.repeat(10000) }); h.flush();
  assert.equal(h.parsed.at(-1).length, 4096);
  assert.equal(h.line().children[1].scrollLeft, h.line().children[1].scrollWidth);
});

test('later queued DOM stays intact and status follows it; end cancels timers and leaves no trace', () => {
  const h = setup();
  const question = new Element('div', 'question-card');
  h.turn.inner.appendChild(question);
  h.observers[0].fn(); h.flush();
  assert.equal(h.turn.inner.lastElementChild, h.line());
  h.view.event({ type: 'tool' });
  h.view.event({ type: 'run_end' });
  assert.equal(h.timers.size, 0);
  assert.equal(h.observers[0].disconnected, true);
  assert.deepEqual(h.turn.inner.children, [question]);
  h.mode('concise'); h.view.event({ type: 'reasoning', content: 'late' }); h.flush();
  assert.equal(h.line(), undefined);
});

test('tool labels use only allowlisted names, survive unnamed results and clear each round', () => {
  const h = setup('concise', true);
  const send = (event, expected) => {
    h.view.event(event); h.flush(); assert.equal(h.text().textContent, expected);
    assert.ok(!h.text().textContent.includes('SECRET'));
  };
  send({ type: 'tool', index: 0, name: 'read_file', content: 'SECRET' }, '正在读取文件……');
  send({ type: 'tool_result', tool_call_id: 'a', content: 'SECRET', ok: false }, '正在读取文件……');
  send({ type: 'tool', index: 1, name: 'shell_exec' }, '正在执行命令……');
  send({ type: 'tool_result', tool_call_id: 'a' }, '正在执行命令……');
  send({ type: 'tool', index: 0, content: 'SECRET' }, '正在读取文件……');
  send({ type: 'tool', index: 2, content: 'SECRET' }, '正在执行工具……');
  send({ type: 'tool', index: 3, name: '<SECRET **custom**>' }, '正在执行工具……');
  send({ type: 'confirm', tool: 'http_request', auto: true, question: 'SECRET' }, '正在发送请求……');
  send({ type: 'confirm', tool: 'edit_file', auto: false }, '等待你的操作');
  h.view.resume(); h.flush(); assert.equal(h.text().textContent, '正在编辑文件……');
  send({ type: 'round_start' }, '正在思考中……');
  send({ type: 'tool_result' }, '正在执行工具……');
  send({ type: 'tool', index: 0 }, '正在执行工具……');
  assert.equal(h.renders, 0, 'all fixed labels are plain text');
});

test('generic thinking draws exactly once per phase, never on tokens, repaint or preference changes', () => {
  for (const mode of ['concise', 'standard']) {
    let n = 0;
    const labels = ['自定义 A', '自定义 B', '自定义 C', '自定义 D'];
    const h = setup(mode, false, () => ((n++ % 4) + 0.1) / 4, labels);
    assert.equal(h.text().textContent, labels[0]);
    for (let i = 0; i < 20; i++) h.view.event({ type: 'reasoning', content: 'private' });
    h.flush(); h.view.refresh(); h.mode('detailed'); h.mode(mode);
    assert.equal(h.randomCalls, 1);
    assert.equal(h.text().textContent, 'private'.repeat(20));
    h.view.event({ type: 'tool', name: 'read_file' }); h.flush();
    h.view.event({ type: 'reasoning_summary', new: true, content: '' }); h.flush();
    assert.equal(h.randomCalls, 2);
    assert.equal(h.text().textContent, labels[1]);
    h.view.event({ type: 'retry' }); h.view.event({ type: 'retry_start' }); h.flush();
    assert.equal(h.randomCalls, 3);
    assert.equal(h.text().textContent, labels[2]);
    h.view.event({ type: 'round_start' }); h.flush();
    assert.equal(h.randomCalls, 4);
    assert.equal(h.text().textContent, labels[3]);
  }
});

test('concise keeps the single-agent line and switches to a stable parallel disclosure', () => {
  const h = setup('concise', true);
  const sub = (id, data, expected) => {
    h.view.event({ type: 'subagent', id, ...data }); h.flush();
    if (expected !== undefined) assert.equal(h.text().textContent, expected);
  };
  sub('a', { state: 'start', model: 'astra' }, 'GPT 6.2 Astra 子代理正在思考……');
  sub('a', { sub: { type: 'reasoning', content: 'SECRET reasoning' } }, 'GPT 6.2 Astra 子代理正在思考……');
  sub('a', { sub: { type: 'tool', name: 'read_file', index: 0 } }, 'GPT 6.2 Astra 子代理正在读取文件……');
  sub('a', { sub: { type: 'tool_result' } }, 'GPT 6.2 Astra 子代理正在读取文件……');
  assert.equal(h.toggle(), undefined);
  sub('b', { state: 'start', model: 'other' }, '2 个子代理正在工作');
  const toggle = h.toggle(), list = h.list();
  assert.equal(toggle.tag, 'button');
  assert.equal(toggle.type, 'button');
  assert.equal(toggle.attrs['aria-expanded'], 'false');
  assert.equal(toggle.attrs['aria-controls'], list.id);
  assert.equal(list.hidden, true);
  toggle.click();
  assert.equal(toggle.attrs['aria-expanded'], 'true');
  assert.equal(list.hidden, false);
  const [a, b] = list.children;
  assert.deepEqual(list.children.map(row => row.textContent), ['GPT 6.2 Astra 正在读取文件……', 'Other Model 正在思考……']);
  sub('a', { sub: { type: 'confirm', id: 'q', tool: 'shell_exec' } }, '2 个子代理正在工作');
  sub('b', { sub: { type: 'reasoning', content: 'SECRET' } }, '2 个子代理正在工作');
  assert.equal(a.textContent, 'GPT 6.2 Astra 等待你的操作');
  sub('a', { sub: { type: 'question_answered', id: 'q' } });
  assert.equal(a.textContent, 'GPT 6.2 Astra 正在执行命令……');
  sub('a', { sub: { type: 'retry' } });
  assert.equal(a.textContent, 'GPT 6.2 Astra 重试中……');
  sub('a', { state: 'model_changed', model: '**<img src=x>**' });
  assert.equal(a.textContent, '**<img src=x>** 正在思考……');
  assert.equal(h.renders, 0, 'untrusted model names never enter Markdown');
  sub('a', { sub: { type: 'retry_start' } });
  sub('a', { sub: { type: 'content', content: 'SECRET result' } });
  assert.equal(a.textContent, '**<img src=x>** 正在生成回复……');
  sub('a', { state: 'done', model: 'astra' }, '1 个子代理正在工作');
  assert.equal(a.textContent, 'GPT 6.2 Astra 已完工');
  sub('a', { state: 'model_changed', model: 'other' }, '1 个子代理正在工作');
  assert.equal(a.textContent, 'GPT 6.2 Astra 已完工');
  assert.deepEqual(list.children, [a, b]);
  toggle.click();
  assert.equal(list.hidden, true);
  assert.equal(toggle.attrs['aria-expanded'], 'false');
  toggle.click();
  assert.deepEqual(list.children, [a, b]);
  sub('b', { state: 'done' });
  assert.doesNotMatch(h.text().textContent, /子代理/);
  assert.equal(toggle.hidden, true);
  assert.equal(list.hidden, true);
  sub('c', { sub: { type: 'tool', name: 'grep' } }, '子代理正在搜索内容……');
  sub('c', { sub: { type: 'round_start' } }, '子代理正在思考……');
  sub('c', { sub: { type: 'tool_result' } }, '子代理正在执行工具……');
  assert.equal(toggle.hidden, true);
  sub('d', { state: 'start', model: 'other' }, '2 个子代理正在工作');
  assert.equal(h.toggle(), toggle);
  assert.equal(toggle.attrs['aria-expanded'], 'false');
  toggle.click();
  assert.deepEqual(list.children.map(row => row.textContent), ['子代理 正在执行工具……', 'Other Model 正在思考……']);
  h.view.event({ type: 'run_end' }); assert.equal(h.line(), undefined);
});

test('top-level scoped child approval/run_wait and multiple answered questions keep correct state', () => {
  const h = setup();
  const send = event => { h.view.event(event); h.flush(); };
  const childQuestion = id => ({ id, answered: false, turn: { parentTurn: h.turn } });
  send({ type: 'subagent', id: 'a', state: 'start', model: 'astra' });
  send({ type: 'confirm', scope: 'subagent', subagent_id: 'a', id: 'qa', tool: 'shell_exec' });
  h.turn.questions.qa = childQuestion('qa');
  h.view.waiting(h.turn.questions.qa); h.flush();
  assert.equal(h.text().textContent, 'GPT 6.2 Astra 子代理等待你的操作');
  send({ type: 'run_wait', pending: { type: 'confirm', scope: 'subagent', subagent_id: 'a', id: 'qa', tool: 'shell_exec' } });
  assert.equal(h.text().textContent, 'GPT 6.2 Astra 子代理等待你的操作');
  send({ type: 'subagent', id: 'b', state: 'start', model: 'other' });
  send({ type: 'question', scope: 'subagent', subagent_id: 'b', id: 'qb' });
  h.turn.questions.qb = childQuestion('qb');
  send({ type: 'question_answered', id: 'qa' });
  h.turn.questions.qa.answered = true;
  h.view.refresh();
  assert.equal(h.text().textContent, '2 个子代理正在工作');
  h.toggle().click();
  assert.deepEqual(h.list().children.map(row => row.textContent), ['GPT 6.2 Astra 正在执行命令……', 'Other Model 等待你的操作']);
  send({ type: 'question_answered', id: 'qb' });
  h.turn.questions.qb.answered = true;
  h.view.resume(h.turn.questions.qb); h.flush();
  assert.equal(h.text().textContent, '2 个子代理正在工作');
  assert.equal(h.list().children[1].textContent, 'Other Model 正在执行工具……');
  send({ type: 'subagent', id: 'b', state: 'done' });
  assert.equal(h.text().textContent, '1 个子代理正在工作');
  assert.equal(h.list().children[1].textContent, 'Other Model 已完工');
});

test('replayed children survive mode changes; failed and aborted children leave the count only once', () => {
  const h = setup('detailed');
  const sub = (id, data) => h.view.event({ type: 'subagent', id, ...data });
  h.view.event({ type: 'reasoning', content: 'main trace' });
  sub('a', { state: 'start', model: 'astra' });
  sub('b', { state: 'start', model: 'other' });
  sub('c', { state: 'start', model: 'third' });
  sub('a', { sub: { type: 'error', content: 'SECRET error' } });
  h.flush();
  assert.equal(h.line(), undefined);
  h.mode('concise');
  assert.equal(h.text().textContent, '2 个子代理正在工作');
  const line = h.line(), toggle = h.toggle(), list = h.list();
  toggle.click();
  const [a, b, c] = list.children;
  assert.equal(a.textContent, 'GPT 6.2 Astra 未完成');
  h.mode('standard');
  assert.equal(h.text().textContent, 'main trace');
  assert.equal(toggle.hidden, true);
  assert.equal(list.hidden, true);
  sub('a', { state: 'done', model: 'last attempt' });
  sub('b', { state: 'done', aborted: true, model: '' });
  sub('c', { sub: { type: 'retry' } });
  h.flush();
  h.mode('detailed');
  h.mode('concise');
  assert.equal(h.line(), line);
  assert.equal(h.toggle(), toggle);
  assert.equal(toggle.attrs['aria-expanded'], 'true');
  assert.equal(list.hidden, false);
  assert.equal(h.text().textContent, '1 个子代理正在工作');
  assert.deepEqual(list.children, [a, b, c]);
  assert.deepEqual(list.children.map(row => row.textContent), ['last attempt 未完成', 'Other Model 未完成', 'third 重试中……']);
  sub('c', { state: 'done' }); h.flush();
  assert.equal(h.text().textContent, 'main trace');
  assert.equal(toggle.hidden, true);
  assert.equal(list.hidden, true);
});

test('standard keeps body/tool node order and detailed mode restores the same objects', () => {
  const h = setup('standard');
  const first = new Element('div', 'content', 'first');
  const tool = new Element('button', 'tool-chip', 'failed'); tool.dataset.detailError = 'true';
  const next = new Element('div', 'content', 'next');
  const artifact = new Element('iframe', 'app-block-card');
  const nodes = [first, tool, next, artifact];
  h.turn.inner.append(...nodes);
  h.observers[0].fn(); h.flush();
  for (const mode of ['concise', 'standard', 'detailed', 'standard']) {
    h.mode(mode);
    assert.deepEqual(h.turn.inner.children.filter(item => item !== h.line()), nodes);
  }
  h.view.event({ type: 'reasoning', content: 'main trace' }); h.flush();
  h.view.event({ type: 'tool', name: 'read_file' }); h.flush();
  assert.equal(h.line().classList.contains('is-fading'), true);
  assert.equal(h.text().textContent, 'main trace', 'standard does not echo the tool label');
  assert.deepEqual(h.turn.inner.children.filter(item => item !== h.line()), nodes);
});

test('subagent events do not replace primary trace/body fade or leak to standard mode', () => {
  const h = setup();
  h.view.event({ type: 'reasoning', content: 'main trace' }); h.flush();
  h.view.event({ type: 'subagent', id: 'a', state: 'start', model: 'astra' }); h.flush();
  assert.equal(h.text().textContent, 'main trace');
  h.mode('standard');
  for (const ev of [{ type: 'reasoning', content: 'SECRET' }, { type: 'tool', name: 'read_file' }, { type: 'question' }, { type: 'retry' }]) {
    h.view.event({ type: 'subagent', id: 'a', sub: ev }); h.flush();
    assert.equal(h.text().textContent, 'main trace');
    assert.equal(h.line().classList.contains('is-fading'), false);
  }
  h.mode('concise');
  h.view.event({ type: 'content', content: 'body' }); h.flush();
  const before = h.text().textContent;
  const child = { id: 'q', turn: { parentTurn: h.turn } };
  h.turn.questions.q = { ...child, answered: false };
  for (const ev of [{ type: 'question', id: 'q' }, { type: 'tool', name: 'shell_exec' }, { type: 'retry' }]) {
    h.view.event({ type: 'subagent', id: 'a', sub: ev }); h.view.waiting(child); h.flush();
    assert.equal(h.line().classList.contains('is-fading'), true);
    assert.equal(h.text().textContent, before);
  }
  h.view.event({ type: 'run_wait', pending: { type: 'confirm', scope: 'subagent', subagent_id: 'a', id: 'q' } }); h.flush();
  assert.equal(h.line().classList.contains('is-fading'), true);
  assert.equal(h.text().textContent, before);
  h.turn.questions.q.answered = true;
  h.view.event({ type: 'question_answered', id: 'q' }); h.view.resume(child); h.flush();
  h.view.event({ type: 'subagent', id: 'a', state: 'done' }); h.flush();
  assert.equal(h.line().classList.contains('is-fading'), true);
  assert.equal(h.text().textContent, before);
});

test('CSS is thread-only, keeps child interaction/media ancestors visible and honors reduced motion', () => {
  assert.match(css, /data-chat-detail="standard"[\s\S]*#thread \.reasoning-summary/);
  assert.match(css, /\[data-chat-detail="concise"\] #thread \.tool-chip,/);
  assert.doesNotMatch(css, /\.tool-chip:not/);
  assert.match(css, /:is\(\[data-chat-detail="standard"\], \[data-chat-detail="concise"\]\) #thread \.round-timing,/);
  assert.match(css, /\.subagent-card\.collapsed \.subagent-body\s*\{\s*display: contents !important/);
  assert.doesNotMatch(css, /#(?:agentProgress|wb|workbench)/);
  assert.match(css, /prefers-reduced-motion: reduce/);
  assert.match(css, /animation: none/);
  assert.match(app, /turn\.detailView\?\.event\(seg\)/);
  assert.match(app, /turn\.detailView = chatDetailProjection\.bind\(turn\)/);
  assert.match(app, /if \(verdict === "fail"\) chip\.dataset\.detailError = "true"/);
});
