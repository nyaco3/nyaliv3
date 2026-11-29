'use strict';
// Workbench v2 前端离线回归：加载真实的 js/wb/*.js 模块与自托管 marked / KaTeX，
// 用极简假 DOM 驱动组件；另对 app.js / index.html 做静态契约检查。不启动浏览器、不访问网络。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');

const ROOT = path.join(__dirname, '..');
const STATIC = path.join(ROOT, 'server', 'static');
const read = (rel) => fs.readFileSync(path.join(ROOT, rel), 'utf8');
const APP = read('server/static/js/app.js');
const HTML = read('server/templates/index.html');

/* ---------- 极简假 DOM（只覆盖组件用到的接口） ---------- */
class FakeClassList {
  constructor(node) { this.node = node; }
  _set() { return new Set(String(this.node.className || '').split(/\s+/).filter(Boolean)); }
  _write(set) { this.node.className = Array.from(set).join(' '); }
  add(...names) { const s = this._set(); names.forEach((n) => s.add(n)); this._write(s); }
  remove(...names) { const s = this._set(); names.forEach((n) => s.delete(n)); this._write(s); }
  contains(name) { return this._set().has(name); }
  toggle(name, force) {
    const s = this._set();
    const on = force === undefined ? !s.has(name) : !!force;
    if (on) s.add(name); else s.delete(name);
    this._write(s);
    return on;
  }
}

class FakeNode {
  constructor(tag) {
    this.tagName = String(tag || 'div').toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.attributes = {};
    this.listeners = {};
    this.hidden = false;
    this.className = '';
    this.dataset = {};
    this.style = { setProperty() {} };
    this.disabled = false;
    this.value = '';
    this.checked = false;
    this._text = '';
    this.classList = new FakeClassList(this);
  }
  set textContent(v) { this.children.forEach((c) => { c.parentNode = null; }); this.children = []; this._text = String(v); }
  get textContent() { return this._text + this.children.map((c) => c.textContent).join(''); }
  get firstChild() { return this.children[0] || null; }
  get firstElementChild() { return this.firstChild; }
  get nextSibling() {
    if (!this.parentNode) return null;
    const list = this.parentNode.children;
    return list[list.indexOf(this) + 1] || null;
  }
  get childElementCount() { return this.children.length; }
  get options() { return this.querySelectorAll('option'); }
  get isConnected() { let n = this; while (n.parentNode) n = n.parentNode; return n === FakeNode.root; }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    this.children.push(child);
    return child;
  }
  append(...items) { items.forEach((c) => this.appendChild(typeof c === 'string' ? fakeText(c) : c)); }
  insertBefore(child, ref) {
    if (child.parentNode) child.parentNode.removeChild(child);
    child.parentNode = this;
    const i = ref ? this.children.indexOf(ref) : -1;
    if (i < 0) this.children.push(child); else this.children.splice(i, 0, child);
    return child;
  }
  removeChild(child) { this.children = this.children.filter((c) => c !== child); child.parentNode = null; return child; }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
  replaceChildren(...items) { this.textContent = ''; this.append(...items); }
  setAttribute(k, v) { this.attributes[k] = String(v); if (k === 'id') this.id = String(v); }
  getAttribute(k) { return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null; }
  removeAttribute(k) { delete this.attributes[k]; }
  addEventListener(type, fn) { (this.listeners[type] = this.listeners[type] || []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn); }
  dispatch(type, extra = {}) {
    const event = Object.assign({ defaultPrevented: false, target: this, key: '' }, extra);
    event.preventDefault = () => { event.defaultPrevented = true; };
    event.stopPropagation = () => {};
    (this.listeners[type] || []).slice().forEach((fn) => fn(event));
    return event;
  }
  click() { if (!this.disabled) this.dispatch('click'); }
  focus() { FakeNode.active = this; }
  setSelectionRange() {}
  scrollIntoView() {}
  getClientRects() { return [1]; }
  querySelectorAll(sel) {
    const parts = sel.split(',').map((s) => s.trim());
    const out = [];
    const walk = (node, depth) => node.children.forEach((child) => {
      if (parts.some((p) => (p.startsWith(':scope') ? depth === 0 : true) && matchSimple(child, p.replace(/^:scope\s*>\s*/, '')))) out.push(child);
      walk(child, depth + 1);
    });
    walk(this, 0);
    return out;
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
FakeNode.root = null;
FakeNode.active = null;

function matchSimple(node, sel) {
  if (!(node instanceof FakeNode)) return false;
  const attr = /^\[([\w-]+)\]$/.exec(sel);
  if (attr) return node.getAttribute(attr[1]) !== null;
  const tagCls = /^([a-z]*)((?:\.[\w-]+)*)$/i.exec(sel);
  if (!tagCls) return false;
  if (tagCls[1] && node.tagName !== tagCls[1].toUpperCase()) return false;
  const classes = tagCls[2].split('.').filter(Boolean);
  return classes.every((c) => node.classList.contains(c));
}

function fakeText(text) { const n = new FakeNode('#text'); n._text = String(text); return n; }
function el(tag, cls, text) {
  const node = new FakeNode(tag);
  if (cls) node.className = cls;
  if (text !== undefined) node.textContent = text;
  return node;
}

/* ---------- 加载模块 ---------- */
function loadModules(extra = {}) {
  const sandbox = { console, setTimeout, clearTimeout, Promise, FormData, ...extra };
  sandbox.window = sandbox;
  sandbox.document = extra.document || { activeElement: null, addEventListener() {}, removeEventListener() {} };
  vm.createContext(sandbox);
  for (const file of ['math', 'usage', 'slash', 'edit', 'files', 'attachments', 'rail', 'subagent']) {
    const src = fs.readFileSync(path.join(STATIC, 'js', 'wb', file + '.js'), 'utf8');
    vm.runInContext(src, sandbox, { filename: 'wb/' + file + '.js' });
  }
  return sandbox;
}

function loadVendor() {
  const sandbox = { console };
  sandbox.window = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC, 'vendor', 'marked.umd.js'), 'utf8'), sandbox);
  vm.runInContext(fs.readFileSync(path.join(STATIC, 'vendor', 'katex', 'katex.min.js'), 'utf8'), sandbox);
  return sandbox;
}

const WB = loadModules().NyaWorkbench;
const VENDOR = loadVendor();
// vm 沙箱里创建的对象原型属于另一个 realm，deepStrictEqual 前先转成本 realm 的普通数据。
const plain = (value) => JSON.parse(JSON.stringify(value));
const eq = (actual, expected, message) => assert.deepStrictEqual(plain(actual), plain(expected), message);
const md = (text, limits) => WB.math.render(VENDOR.marked, text, { breaks: true }, limits);
const tick = () => new Promise((r) => setTimeout(r, 0));

/* ---------- 公式 ---------- */
test('math: four delimiters are recognised; code and escaped dollars are skipped', () => {
  const r = md('行内 $x^2$ 与 \\(a+b\\)，块：\n\n$$\n\\int_0^1 f\n$$\n\n\\[E=mc^2\\]\n\n`$code$` 与\n```\n$fenced$\n```\n转义 \\$5 保留');
  const tex = r.ctx.items.map((i) => [i.tex, i.display]);
  eq(tex, [['x^2', false], ['a+b', false], ['\\int_0^1 f', true], ['E=mc^2', true]]);
  assert.match(r.html, /<code>\$code\$<\/code>/);
  assert.match(r.html, /\$fenced\$/);
  assert.match(r.html, /转义 \$5 保留/);
  assert.equal((r.html.match(/data-nya-math=/g) || []).length, 4);
  assert.ok(!r.html.includes('x^2'), 'TeX source must never be embedded in HTML');
});

test('math: currency-like dollars are not treated as math; underscores stay intact', () => {
  assert.equal(md('价格 $5 和 $10，区间 $5-$10').ctx.items.length, 0);
  assert.equal(md('a $ b $ c').ctx.items.length, 0);
  const r = md('$a_1 + b_1$ 与 $c_2$');
  eq(r.ctx.items.map((i) => i.tex), ['a_1 + b_1', 'c_2']);
  assert.ok(!r.html.includes('<em>'));
  const twoInline = md('$$a$$ 文字 $$b$$');
  eq(twoInline.ctx.items.map((i) => [i.tex, i.display]), [['a', true], ['b', true]]);
});

test('math: finite limits leave extra or oversized formulas as text', () => {
  const r = md('$a$ $b$ $c$', { maxItems: 2 });
  assert.equal(r.ctx.items.length, 2);
  assert.equal(r.ctx.skipped, 1);
  const long = md('$' + 'x'.repeat(30) + '$', { maxTexLength: 10 });
  assert.equal(long.ctx.items.length, 0);
});

test('math: hydrate renders only matching nonces with trust:false and bounded sizes', () => {
  const r = md('$x$');
  const root = el('div');
  const real = el('span', 'nya-math');
  real.setAttribute('data-nya-math', r.ctx.nonce + ':0');
  const forged = el('span', 'nya-math');
  forged.setAttribute('data-nya-math', 'forged:0');
  forged.textContent = 'x';
  root.append(real, forged);
  const calls = [];
  const katex = { render(tex, node, opts) { calls.push({ tex, opts }); node.textContent = 'K(' + tex + ')'; } };
  assert.equal(WB.math.hydrate(root, r.ctx, katex), 1);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].tex, 'x');
  assert.equal(calls[0].opts.trust, false);
  assert.equal(calls[0].opts.throwOnError, false);
  assert.ok(calls[0].opts.maxSize > 0 && Number.isFinite(calls[0].opts.maxSize));
  assert.ok(calls[0].opts.maxExpand > 0 && Number.isFinite(calls[0].opts.maxExpand));
  assert.equal(real.textContent, 'K(x)');
  assert.equal(forged.textContent, '', 'forged placeholders are emptied, never rendered');
  assert.equal(real.getAttribute('data-nya-math'), null);
  // KaTeX 不可用：显示原始分隔符
  const r2 = md('$y$');
  const host = el('div');
  const ph = el('span');
  ph.setAttribute('data-nya-math', r2.ctx.nonce + ':0');
  host.append(ph);
  WB.math.hydrate(host, r2.ctx, null);
  assert.equal(ph.textContent, '$y$');
});

test('math: self-hosted KaTeX accepts the options and refuses \\href under trust:false', () => {
  const html = VENDOR.katex.renderToString('x^2', Object.assign({}, WB.math.KATEX_OPTIONS));
  assert.match(html, /class="katex"/);
  const unsafe = VENDOR.katex.renderToString('\\href{javascript:alert(1)}{x}', Object.assign({}, WB.math.KATEX_OPTIONS));
  assert.ok(!/href="javascript/i.test(unsafe));
});

/* ---------- 用量条 ---------- */
test('usage: three segments scaled by context limit, no "= x tokens", cumulative hit rate', () => {
  const bar = WB.usage.contextBar({ tokens: 1000, hit: 600, miss: 300, completion: 100, totalHit: 900, totalMiss: 100 }, 10000);
  eq(bar.segments.map((s) => [s.key, s.width]), [['hit', 6], ['miss', 3], ['out', 1]]);
  assert.equal(bar.detailText, '600 + 300 + 100');
  assert.ok(!bar.detailText.includes('=') && !/tokens/.test(bar.detailText));
  assert.equal(bar.hitRate.text, '90.0%');
  assert.equal(bar.usedText, '1K / 10K');
  assert.match(bar.valueText, /缓存命中 600/);
  const full = WB.usage.contextBar({ hit: 900, miss: 900, completion: 900 }, 1000);
  assert.ok(full.segments.reduce((s, x) => s + x.width, 0) <= 100.0001);
  assert.equal(full.warn, true);
  assert.equal(WB.usage.contextBar({}, 0).hitRate.text, '\u2014');
  assert.equal(WB.usage.formatBytes(512), '512 B');
  assert.equal(WB.usage.formatBytes(2048), '2.0 KB');
});

/* ---------- 斜杠命令 ---------- */
const SKILLS = [{ name: 'grilling', description: 'g' }, { name: 'frontend-design' }, { name: 'tdd' }];

test('slash: parse keeps the remainder; non-command drafts are plain text', () => {
  eq(WB.slash.parse('/'), { token: '', query: '', hasArgs: false, rest: '' });
  assert.equal(WB.slash.parse('/Gr').query, 'gr');
  const p = WB.slash.parse('/grilling 需求：\n保留余文');
  assert.equal(p.token, 'grilling');
  assert.equal(p.hasArgs, true);
  assert.equal(p.rest, '需求：\n保留余文');
  assert.equal(WB.slash.parse('/etc/hosts 是什么'), null);
  assert.equal(WB.slash.parse('你好 /fast'), null);
});

test('slash: prefix filtering lists builtins first, then skills (prefix only)', () => {
  eq(WB.slash.suggestions('f', SKILLS).map((i) => i.kind + ':' + i.name),
    ['command:fast', 'command:fold', 'skill:frontend-design']);
  eq(WB.slash.suggestions('', SKILLS).map((i) => i.name),
    ['model', 'effort', 'fast', 'fold', 'grilling', 'frontend-design', 'tdd']);
  assert.equal(WB.slash.suggestions('rill', SKILLS).length, 0, 'substring is not prefix');
});

test('slash: resolve commands / skills; arguments are validated', () => {
  eq(WB.slash.resolve('/fast off', SKILLS), { kind: 'command', name: 'fast', args: 'off' });
  const skill = WB.slash.resolve('/grilling 帮我拷问方案', SKILLS);
  assert.equal(skill.kind, 'skill');
  assert.equal(skill.rest, '帮我拷问方案');
  assert.equal(WB.slash.resolve('/unknown hi', SKILLS), null);
  eq(WB.slash.fastArgument(''), { mode: 'toggle' });
  eq(WB.slash.fastArgument('ON'), { mode: 'set', value: true });
  assert.equal(WB.slash.fastArgument('maybe').mode, 'error');
  const steps = [{ key: 'none', name: '飘絮' }, { key: 'high', name: '星野' }];
  eq(WB.slash.effortArgument('星野', steps, {}), { mode: 'set', key: 'high' });
  eq(WB.slash.effortArgument('fast', steps, { fast: 'none' }), { mode: 'set', key: 'none' });
  assert.equal(WB.slash.effortArgument('zzz', steps, {}).mode, 'error');
  const models = [{ id: 'a-1', display_name: 'Alpha' }, { id: 'b-2', display_name: 'Beta' }];
  assert.equal(WB.slash.modelArgument('beta', models).model.id, 'b-2');
  assert.equal(WB.slash.modelArgument('', models).mode, 'open');
  assert.equal(WB.slash.modelArgument('-', models).mode, 'open');
  assert.equal(WB.slash.isComposing({ isComposing: true }), true);
  assert.equal(WB.slash.isComposing({ keyCode: 229 }), true);
  assert.equal(WB.slash.isComposing({ key: 'Enter' }), false);
});

function slashFixture(loadSkills) {
  const input = el('textarea');
  const menu = el('div');
  menu.hidden = true;
  const chosen = [];
  const ctl = WB.slash.createController({ input, menu, el, loadSkills, onChoose: (item, parsed) => chosen.push([item, parsed]) });
  return { input, menu, chosen, ctl };
}

test('slash menu: Escape closes without touching the draft; IME composition is never intercepted', async () => {
  const { input, menu, ctl } = slashFixture(async () => SKILLS);
  input.value = '/gr';
  ctl.refresh();
  ctl.update();
  await tick();
  assert.equal(menu.hidden, false);
  const composing = { key: 'Enter', isComposing: true, preventDefault() {} };
  assert.equal(ctl.handleKeydown(composing), false, 'Enter during IME composition is left to the IME');
  assert.equal(ctl.handleKeydown({ key: 'Escape' }), true);
  assert.equal(menu.hidden, true);
  assert.equal(input.value, '/gr', 'Escape keeps the draft');
});

test('slash menu: choosing a skill passes the remainder; stale skill loads are ignored', async () => {
  let release;
  const slow = new Promise((r) => { release = r; });
  const { input, menu, chosen, ctl } = slashFixture(() => slow);
  input.value = '/';
  ctl.refresh();
  ctl.update();
  assert.equal(menu.hidden, false);
  input.value = '/gri';
  ctl.update(); // 草稿已变：读取完成后必须按「当前」草稿筛选
  release(SKILLS);
  await tick();
  await tick();
  const options = menu.querySelectorAll('.skill-slash-option');
  eq(options.map((o) => o.querySelector('strong').textContent), ['/grilling']);
  assert.equal(ctl.handleKeydown({ key: 'Enter' }), true);
  assert.equal(chosen.length, 1);
  assert.equal(chosen[0][0].name, 'grilling');
  assert.equal(chosen[0][1].rest, '');
  // 有参数（已输入空格）时菜单关闭，Enter 交给发送路径处理 “/skill 余文”
  input.value = '/grilling 写下需求';
  ctl.update();
  assert.equal(menu.hidden, true);
  assert.equal(ctl.handleKeydown({ key: 'Enter' }), false);
});

test('slash menu: a failed first load is reported as null so "/name text" is not sent blindly', async () => {
  const { ctl } = slashFixture(async () => { throw new Error('offline'); });
  const skills = await ctl.ensureSkills(false);
  assert.equal(skills, null);
  assert.equal(ctl.loadError, 'offline');
});

/* ---------- 原地编辑 ---------- */
const HISTORY = [
  { role: 'user', content: 'q1' },
  { role: 'assistant', content: '', tool_calls: [{ function: { name: 'shell_exec' } }, { function: { name: 'shell_exec' } }] },
  { role: 'tool', content: '{}' },
  { role: 'subagent', content: '{}' },
  { role: 'assistant', content: 'a1' },
  { role: 'user', content: 'q2' },
  { role: 'assistant', content: 'a2', tool_calls: [{ function: { name: 'http_request' } }] },
];

test('edit: impact counts truncated records and tool calls; copy warns external effects are not undone', () => {
  const info = WB.edit.impact(HISTORY, 0);
  assert.equal(info.removed, 6);
  assert.equal(info.users, 1);
  assert.equal(info.toolCalls, 3);
  eq(info.tools, [{ name: 'shell_exec', count: 2 }, { name: 'http_request', count: 1 }]);
  const lines = WB.edit.describe(info, (n) => (n === 'shell_exec' ? '执行命令' : n)).join('\n');
  assert.match(lines, /删除这条消息之后的 6 条记录/);
  assert.match(lines, /执行命令 ×2/);
  assert.match(lines, /不会被撤销/);
  assert.equal(WB.edit.impact(HISTORY, 6).removed, 0);
});

function editorFixture(onSubmit) {
  const inner = el('div', 'msg-inner');
  const bubble = el('div', 'msg-bubble', 'q1');
  const actions = el('div', 'response-actions user-actions');
  inner.append(bubble, actions);
  const events = [];
  const editor = WB.edit.createEditor({
    el, inner, bubble, text: 'q1', describeLines: ['line'], extras: [{ key: 'keepFiles', label: '沿用附件', checked: true }],
    onCancel: (reason) => events.push('cancel:' + reason),
    onSubmit: onSubmit || (async () => { events.push('submit'); return true; }),
  });
  const buttons = editor.root.querySelectorAll('.user-edit-btn');
  return { inner, bubble, actions, editor, events, cancelBtn: buttons[0], okBtn: buttons[1], area: editor.root.querySelector('.user-edit-input') };
}

test('edit: opening and cancelling never submits and restores the original bubble', () => {
  const f = editorFixture();
  assert.equal(f.bubble.hidden, true);
  assert.equal(f.actions.hidden, true);
  f.area.value = 'changed';
  f.cancelBtn.click();
  eq(f.events, ['cancel:cancel']);
  assert.equal(f.bubble.hidden, false);
  assert.equal(f.actions.hidden, false);
  assert.equal(f.bubble.textContent, 'q1');
  assert.equal(f.inner.querySelector('.user-edit'), null);
});

test('edit: first confirm only reveals the warning; submit happens on the second confirm', async () => {
  let submitted = null;
  const f = editorFixture(async (text, flags) => { submitted = { text, flags }; return true; });
  f.area.value = ' 新的问题 ';
  f.area.dispatch('input');
  f.okBtn.click();
  assert.equal(submitted, null, 'confirmation step must not submit');
  assert.equal(f.editor.stage, 'confirm');
  assert.equal(f.editor.root.querySelector('.user-edit-confirm').hidden, false);
  f.cancelBtn.click(); // 返回修改
  assert.equal(f.editor.stage, 'edit');
  f.okBtn.click();
  f.okBtn.click();
  await tick();
  eq(submitted, { text: '新的问题', flags: { keepFiles: true } });
  assert.equal(f.editor.stage, 'closed');
});

test('edit: a rejected submit keeps the editor open for another try; empty text cannot be confirmed', async () => {
  const f = editorFixture(async () => false);
  f.area.value = '';
  f.area.dispatch('input');
  assert.equal(f.okBtn.disabled, true);
  f.area.value = 'x';
  f.area.dispatch('input');
  f.okBtn.click();
  f.okBtn.click();
  await tick();
  assert.equal(f.editor.stage, 'confirm');
  f.editor.close('busy');
  assert.equal(f.editor.stage, 'closed');
  eq(f.events, ['cancel:busy']);
});

/* ---------- 附件 ---------- */
const MIB = 1024 * 1024;

test('attachments: contract limits are enforced before any upload', () => {
  const v = WB.attachments.validateUploads;
  assert.equal(v([{ name: 'a', size: 1 }], 0).ok, true);
  assert.match(v([{ name: 'big.bin', size: 20 * MIB + 1 }], 0).error, /20 MiB/);
  assert.match(v(Array.from({ length: 3 }, (_, i) => ({ name: 'f' + i, size: 18 * MIB })), 0).error, /50 MiB/);
  assert.match(v([{ name: 'x', size: 1 }], 10).error, /最多 10 个/);
  assert.equal(v([], 0).ok, false);
  assert.match(WB.attachments.validatePaths(['a', 'b'], 9).error, /最多 10 个/);
});

test('attachments: pasted images are picked up without blocking text', () => {
  const file = { type: 'image/png', name: 'image.png', size: 3 };
  const files = WB.attachments.clipboardImages({ clipboardData: { items: [
    { kind: 'string', type: 'text/plain' },
    { kind: 'file', type: 'image/png', getAsFile: () => file },
  ] } });
  assert.equal(files.length, 1);
  assert.equal(files[0], file);
  assert.equal(WB.attachments.clipboardImages({ clipboardData: { items: [{ kind: 'string', type: 'text/plain' }] } }).length, 0);
});

function trayFixture(fetchImpl, gate = { ok: true }) {
  const container = el('div');
  const calls = [];
  const fetch = async (url, options) => { calls.push({ url, options }); return fetchImpl(url, options); };
  const tray = WB.attachments.createTray({ el, container, fetch, announce() {}, canAttach: () => gate, onChange() {}, onPreview() {} });
  return { tray, container, calls };
}
const okJson = (data) => ({ ok: true, status: 201, json: async () => data });

test('attachments: uploads register per conversation; switching mid-upload never misroutes', async () => {
  let release;
  const pending = new Promise((r) => { release = r; });
  const { tray, calls } = trayFixture(() => pending);
  tray.setConversation('c1');
  const upload = tray.uploadFiles([new File(['hello'], 'a.txt', { type: 'text/plain' })]);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, '/api/conversations/c1/attachments');
  assert.equal(calls[0].options.method, 'POST');
  assert.ok(calls[0].options.body instanceof FormData);
  assert.equal(tray.isUploading(), true);
  tray.setConversation('c2');
  release(okJson({ attachments: [{ id: 'a1', name: 'a.txt', size: 5, is_image: false, inline: true }] }));
  await upload;
  eq(tray.ids(), [], 'result is not attached to the other conversation');
  tray.setConversation('c1');
  eq(tray.ids(), ['a1']);
  const taken = tray.take();
  eq(tray.ids(), []);
  tray.restore('c1', taken);
  eq(tray.ids(), ['a1'], 'rejected sends put attachments back');
});

test('attachments: server paths use JSON; errors surface and gates block requests', async () => {
  const { tray, calls, container } = trayFixture(async () => ({ ok: false, status: 400, json: async () => ({ error: '文件不存在' }) }));
  tray.setConversation('c1');
  await assert.rejects(() => tray.registerPaths(['D:\\x.txt']), /文件不存在/);
  assert.equal(JSON.parse(calls[0].options.body).paths[0], 'D:\\x.txt');
  assert.equal(calls[0].options.headers['Content-Type'], 'application/json');
  assert.match(container.textContent, /文件不存在/);
  const blocked = trayFixture(async () => okJson({ attachments: [] }), { ok: false, reason: '只读会话不能添加附件' });
  blocked.tray.setConversation('c9');
  await blocked.tray.uploadFiles([new File(['a'], 'a.txt')]);
  assert.equal(blocked.calls.length, 0);
  assert.match(blocked.container.textContent, /只读会话/);
});

/* ---------- 右栏 / 子代理 / 文件浏览 ---------- */
test('rail: schedule title is short (prompt only in details); countdown is local and shows awaiting at zero', () => {
  assert.equal(WB.rail.scheduleTitle({ title: '  每日 汇总 ', prompt: 'long' }), '每日 汇总');
  const derived = WB.rail.scheduleTitle({ prompt: '请'.repeat(60) });
  assert.equal(derived.length, 41);
  const now = 1_000_000_000_000;
  const due = WB.rail.countdown(now / 1000 - 1, now / 1000 - 100, now);
  assert.equal(due.text, '等待执行');
  assert.equal(due.due, true);
  const half = WB.rail.countdown(now / 1000 + 50, now / 1000 - 50, now);
  assert.equal(Math.round(half.pct), 50);
  assert.match(half.text, /距下次触发 50 秒/);
  assert.equal(WB.rail.countdown(null, null, now).idle, true);
  eq(WB.rail.todoProgress([
    { key: '1', value: { status: 'completed' } }, { key: '2', value: { status: 'cancelled' } }, { key: '3', value: { status: 'pending' } },
  ]), { done: 2, total: 3 });
});

test('rail: read-only conversations disable both schedule actions; writable ones route them', () => {
  const task = (id) => ({ key: id, value: { id, status: 'scheduled', title: 't', prompt: 'p', cron: '* * * * *', recurring: false } });
  const run = (readOnly) => {
    const box = el('div');
    const calls = [];
    WB.rail.renderSchedule(box, [task('a')], { el, readOnly, expanded: new Set(), onAction: (id, act) => calls.push([id, act]) });
    const buttons = box.querySelectorAll('button.wb-mini-btn');
    return { buttons, calls };
  };
  const ro = run(true);
  assert.equal(ro.buttons.length, 2);
  ro.buttons.forEach((b) => assert.equal(b.disabled, true, b.textContent + ' must be disabled'));
  const rw = run(false);
  rw.buttons.forEach((b) => assert.equal(!!b.disabled, false));
});

test('rail: tool descriptions are clamped with an expand toggle; switches reflect policy', () => {
  const box = el('div');
  const toggled = [];
  WB.rail.renderTools(box, { tools: [
    { name: 'shell_exec', display_name: '执行命令', description: 'x'.repeat(200), enabled: true },
    { name: 'read_file', display_name: 'read_file', description: 'short', enabled: false },
  ] }, { el, readOnly: false, pending: new Set(), expanded: new Set(), onToggle: (n, v) => toggled.push([n, v]) });
  const switches = box.querySelectorAll('.wb-switch');
  assert.equal(switches[0].getAttribute('aria-checked'), 'true');
  assert.equal(switches[1].getAttribute('aria-checked'), 'false');
  switches[0].click();
  eq(toggled, [['shell_exec', false]]);
  const desc = box.querySelector('.wb-tool-desc');
  assert.ok(desc.classList.contains('is-clamped'));
  const more = box.querySelector('.wb-tool-more');
  more.click();
  assert.equal(more.getAttribute('aria-expanded'), 'true');
  assert.ok(desc.classList.contains('is-open'));
  const ro = el('div');
  WB.rail.renderTools(ro, { tools: [{ name: 'a', enabled: true }] }, { el, readOnly: true, pending: new Set(), onToggle() {} });
  assert.equal(ro.querySelector('.wb-switch').disabled, true);
});

test('rail: context panel shows bytes (not tokens) and hides empty categories', () => {
  const box = el('div');
  WB.rail.renderContext(box, { available: true, total_bytes: 3072, updated_at: 0, categories: [
    { key: 'system', label: '系统指令', bytes: 2048, count: 1 },
    { key: 'reasoning', label: '推理状态', bytes: 1024, count: 2 },
    { key: 'images', label: '图片引用', bytes: 0, count: 0 },
  ] }, { el, formatBytes: WB.usage.formatBytes });
  assert.match(box.textContent, /3\.0 KB/);
  assert.match(box.textContent, /UTF-8 字节/);
  assert.ok(!/token/i.test(box.querySelector('.wb-ctx-total').textContent));
  assert.equal(box.querySelectorAll('.wb-ctx-row').length, 2);
  const empty = el('div');
  WB.rail.renderContext(empty, { available: false }, { el, formatBytes: WB.usage.formatBytes });
  assert.match(empty.textContent, /暂无快照/);
});

test('subagent: control results are reported honestly (unsupported / conflict / accepted)', () => {
  const d = WB.subagent.describeControlResult;
  assert.equal(d('stop', 404, null).ok, false);
  assert.match(d('stop', 404, null).text, /暂未提供子代理控制接口/);
  assert.match(d('switch_model', 409, { error: '不在安全边界' }).text, /不在安全边界（HTTP 409）/);
  assert.equal(d('stop', 202, { accepted: true, state: 'stopping' }).ok, true);
  assert.equal(d('stop', 200, {}).ok, false, 'a 2xx without accepted:true is not success');
  assert.equal(WB.subagent.controlUrl('c/1', 's 2'), '/api/conversations/c%2F1/subagents/s%202/control');
  eq(Array.from(WB.subagent.EFFORTS), ['low', 'medium', 'high', 'xhigh', 'max']);
});

function subagentCards(fetchControl) {
  const follow = [], events = {};
  const rows = el('div'), thread = el('div');
  const document = { documentElement: { dataset: { theme: 'classic' } }, activeElement: null,
    createElement: (tag) => el(tag), addEventListener() {}, removeEventListener() {} };
  const sandbox = loadModules({
    document, addEventListener: (type, fn) => (events[type] ||= []).push(fn),
    el, els: { thread }, saUI: { rows }, state: { convId: 'c', epoch: 1, models: [], conv: { subagent_resumes: {} } },
    authBlocked: () => false, ownsTurn: (turn) => !turn.historical,
    queueVisual: (_, update) => update(), updateSubagentCost() {}, clearRetryWait() {},
    finalizePhase() {}, followBottom() {},
    onContent: (turn, value) => turn.inner.appendChild(el('div', 'content', value)),
    fetch: fetchControl, attachRun: (cid, options) => follow.push({ cid, options }),
  });
  sandbox.WB = sandbox.NyaWorkbench;
  vm.runInContext(slice('  const EFFORT_STEPS = ', '  const prefersReducedMotion =')
    + '\nlet saEfforts = EFFORT_STEPS.map((step) => step.key).concat("future");\n'
    + slice('  function fillSaEffortSelect(', '  function addSaRow(')
    + slice('  const SUBAGENT_TYPES = ', '  function questionTurn(')
    + slice('  function mountSubagentReplay(', '  /* 历史回放期间把昂贵')
    + slice('  function collapseSubagent(', '  /* ---------- 状态卡')
    + '\nthis.cards = { onSubagent, mountSubagentReplay, settleSubagents, fillSaEffortSelect,'
    + ' refresh: () => state.subagentResumeCards.forEach((sa) => sa.controls.refresh()) };', sandbox);
  sandbox.setBusyUI = (busy) => { sandbox.state.busy = busy; sandbox.cards.refresh(); };
  const theme = (name) => {
    document.documentElement.dataset.theme = name;
    (events['nyali:personalization'] || []).forEach((fn) => fn({ detail: { theme: name } }));
  };
  return { ...sandbox.cards, follow, state: sandbox.state, setBusyUI: sandbox.setBusyUI, rows, thread, theme };
}

test('subagent: theme preview relabels settings, cards, drafts and feedback without writes', async () => {
  const calls = [];
  const h = subagentCards(async (url, opts) => {
    calls.push({ url, method: opts.method, payload: JSON.parse(opts.body) });
    return { status: 202, json: async () => ({ accepted: true }) };
  });
  h.state.models = [{ id: 'm1', display_name: 'Model 1' }, { id: 'm2' }];
  const setting = el('select', 'sa-effort'), inherit = el('select', 'sa-effort');
  h.rows.append(setting, inherit);
  h.fillSaEffortSelect(setting, 'xhigh');
  h.fillSaEffortSelect(inherit, '');
  let changes = 0;
  setting.addEventListener('change', () => changes++);
  setting.addEventListener('input', () => changes++);
  // Detached history with a duplicate id must not depend on the latest-card map.
  const history = { inner: el('div'), convId: 'c' };
  h.onSubagent(history, { id: 'child', state: 'start', effort: 'none' });
  h.state.segments = [{ els: [history.inner], mounted: false }];
  const turn = { inner: h.thread, convId: 'c' };
  h.onSubagent(turn, { id: 'child', state: 'start', model: 'm1', effort: 'high' });
  const card = turn.subagents.child.card;
  const chip = card.querySelector('.subagent-effort');
  card.querySelector('.subagent-menu-btn').click();
  card.querySelectorAll('.subagent-menu-item')[1].click();
  const form = card.querySelector('.subagent-switch');
  const model = form.querySelector('.subagent-switch-model');
  const effort = form.querySelector('.subagent-switch-effort');
  model.value = 'm2'; effort.value = 'max';
  effort.addEventListener('change', () => changes++);
  effort.addEventListener('input', () => changes++);
  const option = effort.options[4], settingOption = setting.options[6];
  h.onSubagent(turn, { id: 'child', state: 'model_changed', model: 'm1', effort: 'xhigh' });
  const status = card.querySelector('.subagent-control-status');
  assert.equal(chip.textContent, 'xhigh');
  assert.equal(status.textContent, '已切换到 Model 1 · xhigh');

  const suffixes = [' · none 不思考', ' · minimal', ' · low', ' · medium',
    ' · high', ' · xhigh', ' · max', ' · 深度推理'];
  for (const [theme, names, cardName, noThinking] of [
    ['dark', ['Non', 'Min', 'Low', 'Med', 'Hi', 'Ex', 'Max', 'Ultra'], 'Ex', 'Non'],
    ['prism', ['Easy', 'Basic', 'Advanced', 'Expert', 'Master', 'Re: Master', 'Strong', 'UTAGE'], 'Re: Master', 'Easy'],
    ['neo', ['飘絮', '微澜', '流云', '浮光', '星野', '银河', '极光', '星穹'], 'xhigh', '不思考'],
    ['classic', ['飘絮', '微澜', '流云', '浮光', '星野', '银河', '极光', '星穹'], 'xhigh', '不思考'],
  ]) {
    h.theme(theme);
    assert.deepEqual(setting.options.map((o) => o.textContent),
      ['沿用主代理强度', ...names.map((name, i) => name + suffixes[i]), 'future']);
    assert.equal(setting.value, 'xhigh');
    assert.equal(inherit.value, '');
    assert.equal(setting.options[6], settingOption);
    assert.equal(chip.textContent, cardName);
    assert.equal(chip.title, '子代理推理强度：' + cardName);
    assert.equal(status.textContent, '已切换到 Model 1 · ' + cardName);
    assert.equal(history.subagents.child.card.querySelector('.subagent-effort').textContent, noThinking);
    assert.equal(form.hidden, false);
    assert.equal(model.value, 'm2');
    assert.equal(effort.value, 'max');
    assert.equal(effort.options[4], option);
    assert.equal(option.textContent, cardName);
    assert.equal(effort.options[0].textContent, '保持当前强度');
    const expectedOptions = theme === 'dark' ? ['Low', 'Med', 'Hi', 'Ex', 'Max']
      : theme === 'prism' ? ['Advanced', 'Expert', 'Master', 'Re: Master', 'Strong']
      : ['low', 'medium', 'high', 'xhigh', 'max'];
    assert.deepEqual(effort.options.slice(1).map((o) => o.textContent), expectedOptions);
  }
  h.theme('prism');
  h.onSubagent(turn, { id: 'child', state: 'model_changed', model: 'm1', effort: 'ultra' });
  assert.equal(status.textContent, '已切换到 Model 1 · UTAGE');
  const pending = { inner: el('div'), convId: 'c' };
  h.onSubagent(pending, { id: 'queued', state: 'start', model: 'm1', effort: 'ultra' });
  const pendingCard = pending.subagents.queued.card;
  assert.equal(pendingCard.querySelector('.subagent-effort').textContent, 'UTAGE');
  pendingCard.querySelector('.subagent-menu-btn').click();
  pendingCard.querySelectorAll('.subagent-menu-item')[1].click();
  assert.deepEqual(pendingCard.querySelector('.subagent-switch-effort').options.slice(1).map((o) => o.textContent),
    ['Advanced', 'Expert', 'Master', 'Re: Master', 'Strong']);
  h.theme('classic');
  assert.equal(pendingCard.querySelector('.subagent-effort').textContent, '星穹');
  assert.equal(status.textContent, '已切换到 Model 1 · 星穹');
  assert.equal(changes, 0);
  assert.deepEqual(calls, []);

  form.dispatch('submit');
  await tick();
  assert.deepEqual(calls, [{ url: '/api/conversations/c/subagents/child/control', method: 'POST',
    payload: { action: 'switch_model', model: 'm2', effort: 'max' } }]);
  h.theme('dark');
  assert.match(status.textContent, /^已请求切换模型/);
  assert.equal(status.querySelector('.subagent-status-effort'), null);
});

test('subagent: server-confirmed interrupted history offers exactly one manual POST', async () => {
  let respond;
  const calls = [];
  const h = subagentCards((url, opts) => {
    calls.push({ url, method: opts.method, payload: JSON.parse(opts.body) });
    return new Promise((resolve) => { respond = resolve; });
  });
  h.state.conv.subagent_resumes = { interrupted: 'current-token', completed: 'outdated-token' };
  const history = { inner: el('div'), historical: true };
  for (const [id, aborted] of [['interrupted', true], ['completed', false], ['legacy', true]]) {
    h.mountSubagentReplay(history, {
      id, aborted, result: id, events: [{ type: 'content', content: 'earlier work' }],
    });
  }
  const button = id => history.subagents[id].card.querySelector('.subagent-resume');
  assert.equal(history.subagents.interrupted.card.classList.contains('collapsed'), true);
  assert.equal(button('interrupted').hidden, false);
  assert.equal(button('interrupted').disabled, false);
  assert.equal(button('completed').hidden, true);
  assert.equal(button('legacy').hidden, true);
  assert.equal(history.subagents.interrupted.card.querySelector('.subagent-menu-btn').disabled, true);
  assert.match(read('server/static/css/chat-detail.css'), /\[data-chat-detail="concise"\] #thread \.subagent-resume,/);
  assert.deepEqual(calls, []);
  h.setBusyUI(true);
  button('interrupted').click();
  assert.deepEqual(calls, []);
  h.setBusyUI(false);
  button('interrupted').click();
  button('interrupted').click();
  assert.deepEqual(calls, [{ url: '/api/conversations/c/subagents/interrupted/control', method: 'POST',
    payload: { action: 'resume', resume_id: 'current-token' } }]);
  respond({ status: 202, json: async () => ({ accepted: true }) });
  await tick();
  assert.deepEqual(h.follow.map(x => x.cid), ['c']);
  const live = { inner: el('div'), convId: 'c' };
  h.onSubagent(live, { id: 'interrupted', state: 'start', resumed: true });
  assert.equal(history.subagents.interrupted.card.parentNode, null);
  assert.equal(live.subagents.interrupted.card.querySelector('.subagent-resume').hidden, true);
  assert.equal(live.subagents.interrupted.card.querySelector('.subagent-menu-btn').disabled, false);
});

test('subagent: an interrupted live card waits for persisted eligibility; network loss never repeats POST', async () => {
  let posts = 0;
  const h = subagentCards(async () => { posts++; throw new Error('lost reply'); });
  const turn = { inner: el('div'), convId: 'c' };
  h.onSubagent(turn, { id: 'child', state: 'start' });
  h.settleSubagents(turn);
  const resume = turn.subagents.child.card.querySelector('.subagent-resume');
  assert.equal(resume.hidden, true);
  h.state.conv.subagent_resumes.child = 'saved-token';
  h.state.readOnly = true;
  h.refresh();
  assert.equal(resume.hidden, true);
  h.state.readOnly = false;
  h.refresh();
  assert.equal(resume.hidden, false);
  resume.click();
  await tick();
  assert.equal(posts, 1);
  assert.match(h.follow[0].options.notice, /待确认/);
});

test('files: listings from /api/files and /api/directories normalise to one shape', () => {
  const f = WB.files.normalizeListing({ path: 'D:\\w', parent: 'D:\\', roots: [{ name: 'D:', path: 'D:\\' }],
    entries: [{ name: 'a', path: 'D:\\w\\a', is_dir: true, size: 0 }, { name: 'b.txt', path: 'D:\\w\\b.txt', is_dir: false, size: 9 }] }, 'files');
  eq(f.entries.map((e) => [e.name, e.isDir, e.size]), [['a', true, 0], ['b.txt', false, 9]]);
  const d = WB.files.normalizeListing({ path: '/', parent: '', directories: [{ name: 'etc', path: '/etc' }] }, 'dirs');
  eq(d.entries.map((e) => e.isDir), [true]);
  assert.equal(WB.files.pathLabel('D:\\work\\proj\\'), 'proj');
});

/* ---------- app.js / index.html 静态契约 ---------- */
function slice(start, end) {
  const a = APP.indexOf(start);
  const b = APP.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, 'missing boundary ' + start);
  return APP.slice(a, b);
}

test('todo progress renders one ordered segment per task with terminal count', () => {
  const box = el('div');
  const statuses = ['cancelled', 'pending', 'completed', 'in_progress'];
  const sandbox = {
    els: { wbTodoBody: box }, state: { convId: 'c1' },
    rail: { todo: statuses.map((status, i) => ({ key: String(i), value: { status } })) },
    WB, el, hideTodoTip() {}, buildTodoItem: () => el('li'),
  };
  vm.createContext(sandbox);
  vm.runInContext(slice('  function renderTodoPanel()', '  /* ---- 计划任务 ---- */') + '\nrenderTodoPanel();', sandbox);
  const bar = box.querySelector('.wb-todo-bar');
  assert.deepEqual(bar.children.map((segment) => segment.dataset.status), ['completed', 'in_progress', 'pending', 'cancelled']);
  assert.equal(bar.getAttribute('aria-valuenow'), '2');
  assert.equal(bar.getAttribute('aria-valuemax'), '4');
  assert.match(box.textContent, /2\/4/);
});

test('todo rows show ordered numbers and nonempty details without changing progress', () => {
  const box = el('div');
  const entries = [
    { title: 'A', status: 'completed', detail: '第一条详情' },
    { title: 'B', status: 'in_progress', detail: '' },
    { title: 'C', status: 'pending', detail: '  ' },
    { title: 'D', status: 'cancelled', detail: '最后一条详情' },
  ];
  const sandbox = {
    els: { wbTodoBody: box }, state: { convId: 'c1' },
    rail: { todo: entries.map((value, i) => ({ key: String(i), value })) },
    WB, el, hideTodoTip() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(slice('  function buildTodoItem(', '  /* 计划任务：') +
    slice('  function renderTodoPanel()', '  /* ---- 计划任务 ---- */') + '\nrenderTodoPanel();', sandbox);
  const rows = box.querySelector('.wb-todo-list').children;
  assert.deepEqual(rows.map((row) => row.querySelector('.todo-mark').textContent), ['1', '2', '3', '4']);
  assert.deepEqual(rows.map((row) => row.className), entries.map((entry) => 'todo-item todo-' + entry.status));
  assert.deepEqual(rows.map((row) => row.querySelector('.todo-detail')?.textContent || ''),
    ['第一条详情', '', '', '最后一条详情']);
  assert.equal(rows[0].classList.contains('has-detail'), false);
  assert.equal(box.querySelector('.wb-todo-bar').children.length, 4);
  assert.equal(box.querySelector('.wb-todo-bar').getAttribute('aria-valuenow'), '2');
});

test('todo motion and conversation sweep respect reduced motion and seamless endpoints', () => {
  const css = read('server/static/css/workbench.css');
  assert.match(css, /@keyframes conv-sweep\s*\{\s*from\s*\{\s*background-position:\s*-100% 0;\s*\}\s*to\s*\{\s*background-position:\s*200% 0;/);
  assert.match(css, /\.wb-todo-segment\[data-status="cancelled"\]\s*\{\s*background:\s*repeating-linear-gradient/);
  const reduced = css.slice(css.lastIndexOf('@media (prefers-reduced-motion: reduce)'));
  assert.match(reduced, /\.wb-todo-segment\[data-status="in_progress"\]/);
  assert.match(reduced, /\.conv-item\.is-running \.conv-main::before\s*\{\s*animation:\s*none/);
  const neo = read('server/static/css/cloudbell.css');
  assert.match(neo, /@media \(prefers-reduced-motion: reduce\)[\s\S]*?background-image:\s*none/);
});

test('static: the frontend never polls the schedule endpoint', () => {
  assert.ok(!/pollScheduleState/.test(APP));
  const intervals = APP.match(/setInterval\(/g) || [];
  assert.equal(intervals.length, 2, 'only local countdown and lightweight run-status intervals may exist');
  const timer = slice('function startLocalTimers()', 'window.NyaliAuth.onPreserveDraft');
  assert.match(timer, /refreshScheduleCountdowns\(\)/);
  assert.ok(!/fetch\(|namespace=schedule|loadSchedule/.test(timer));
  const scheduleFetches = APP.match(/namespace=schedule/g) || [];
  assert.equal(scheduleFetches.length, 1);
  const loader = slice('function loadSchedule()', 'function renderSchedulePanel()');
  assert.match(loader, /namespace=schedule/);
  assert.ok(!/setTimeout|setInterval/.test(loader));
});

test('static: composer tools row never swallows clicks meant for the send/stop buttons', () => {
  const css = read('server/static/css/workbench.css');
  const rule = /\.composer-tools\s*\{[^}]*\}/.exec(css);
  assert.ok(rule && /pointer-events:\s*none/.test(rule[0]), 'overlay row must be click-through');
  assert.match(css, /\.composer-tools\s*>\s*\*\s*\{\s*pointer-events:\s*auto/);
});

test('static: switching conversations refreshes run marks from the server (no stale idle row)', () => {
  const open = slice('async function openConversation(', '/* 删除会话');
  assert.match(open, /refreshRunMarks\(\)/);
  const refresh = slice('async function refreshRunMarks()', '/* 列表尾部');
  assert.match(refresh, /run_status/);
  assert.match(refresh, /syncConvRunMarks\(\)/);
  assert.ok(!/renderConvList\(\)|scrollTop/.test(refresh), 'must not re-render or scroll the list');
});

/* Run marks execute the real app.js functions, including in-flight/generation guards. */
function runMarksFixture() {
  const list = el('div');
  const rows = ['current', 'loaded-page-2', 'search-only'].map((id) => {
    const row = el('div', 'conv-item is-running');
    row.dataset = { id, serverRun: 'running' };
    /* 与会话卡真实结构一致：首行标题，次行「预览 + 时间」，运行徽标插在预览/时间之前 */
    const meta = el('div', 'conv-meta');
    meta.append(el('span', 'conv-preview', '上一句提问'), el('span', 'conv-time', '刚刚'));
    row.append(el('div', 'conv-head'), meta);
    list.append(row);
    return row;
  });
  let blocked = false, now = 0;
  const calls = [], intervals = [], cleared = [], listeners = {};
  const sandbox = {
    performance: { now: () => now },
    el, console, Object, Promise, authGeneration: 0, scheduleCountdownTimer: null,
    state: { convId: 'current', navigationSeq: 1, conversations: [
      { id: 'current', run_status: 'running' }, { id: 'loaded-page-2', run_status: 'running' },
    ], activeTurn: {}, controller: {}, run: { runId: 'root-run', status: 'waiting_input' } },
    els: { convList: list }, authBlocked: () => blocked,
    document: { visibilityState: 'visible', addEventListener: (name, fn) => { listeners[name] = fn; } },
    fetch: (url) => new Promise((resolve, reject) => { calls.push({ url, resolve, reject }); }),
    clearInterval: (id) => cleared.push(id),
    refreshScheduleCountdowns: () => { sandbox.countdowns += 1; }, countdowns: 0,
    window: { setInterval: (fn, ms) => { intervals.push({ fn, ms }); return intervals.length; } },
  };
  vm.createContext(sandbox);
  const marks = slice('  const ACTIVE_RUN_STATUSES', '  function convItem(');
  const refresh = slice('  const RUN_MARKS_INTERVAL_MS', '  /* 列表尾部');
  const timers = slice('  let runMarksTimer', '  window.NyaliAuth.onPreserveDraft');
  vm.runInContext(marks + refresh + timers + '\nthis.api = {refreshRunMarks, startLocalTimers, stopLocalTimers, syncConvRunMarks};', sandbox);
  const respond = (i, runs, ok = true) => calls[i].resolve({ ok, json: async () => ({ runs }) });
  return { sandbox, rows, calls, intervals, listeners, cleared, respond,
    advance: (ms = 60000) => { now += ms; },
    block: (value) => { blocked = value; }, ...sandbox.api };
}

test('run marks: all loaded/search rows get true status, current live stream takes priority', async () => {
  const f = runMarksFixture();
  const p = f.refreshRunMarks();
  assert.equal(f.calls[0].url, '/api/runs/active');
  f.respond(0, { current: 'queued', 'loaded-page-2': 'running', 'search-only': 'waiting_input' });
  await p;
  assert.equal(f.rows[0].dataset.runStatus, 'waiting_input', 'live stream wins over periodic snapshot');
  assert.equal(f.rows[1].dataset.runStatus, 'running');
  assert.equal(f.rows[2].dataset.runStatus, 'waiting_input', 'search result outside loaded conversations updates too');
  f.advance();
  const p2 = f.refreshRunMarks();
  f.respond(1, {});
  await p2;
  assert.equal(f.rows[0].dataset.runStatus, 'waiting_input');
  assert.equal(f.rows[1].classList.contains('is-running'), false);
  assert.equal(f.rows[2].classList.contains('is-running'), false);
  assert.equal(f.rows[1].dataset.serverRun, '');
  assert.equal(f.sandbox.state.conversations[1].run_status, '');
});

test('run marks: overlapping requests are suppressed; stale navigation/auth responses are ignored', async () => {
  const f = runMarksFixture();
  const p = f.refreshRunMarks();
  await f.refreshRunMarks();
  assert.equal(f.calls.length, 1);
  f.sandbox.state.navigationSeq += 1;
  f.respond(0, {});
  await p;
  assert.equal(f.rows[1].dataset.serverRun, 'running');
  f.advance();
  const p2 = f.refreshRunMarks();
  f.block(true);
  f.sandbox.authGeneration += 1;
  f.respond(1, {});
  await p2;
  assert.equal(f.rows[1].dataset.serverRun, 'running');
  f.block(false);
  f.advance();
  const p3 = f.refreshRunMarks();
  f.sandbox.authGeneration += 1; // blocked then restored before response arrives
  f.respond(2, {});
  await p3;
  assert.equal(f.rows[1].dataset.serverRun, 'running');
  f.advance();
  const p4 = f.refreshRunMarks();
  f.respond(3, {});
  await p4;
  assert.equal(f.rows[1].dataset.serverRun, '');
});

test('run marks: visibility/auth gates both request and adoption; errors release the in-flight guard', async () => {
  const f = runMarksFixture();
  f.sandbox.document.visibilityState = 'hidden';
  await f.refreshRunMarks();
  f.sandbox.document.visibilityState = 'visible';
  f.block(true);
  await f.refreshRunMarks();
  assert.equal(f.calls.length, 0);
  f.block(false);
  const p = f.refreshRunMarks();
  f.sandbox.document.visibilityState = 'hidden';
  f.respond(0, {});
  await p;
  assert.equal(f.rows[1].dataset.serverRun, 'running');
  f.sandbox.document.visibilityState = 'visible';
  f.advance();
  const p2 = f.refreshRunMarks();
  f.calls[1].reject(new Error('offline'));
  await p2;
  f.advance();
  const p3 = f.refreshRunMarks();
  f.respond(2, { 'loaded-page-2': 'failed', 'search-only': 'invented-status' });
  await p3;
  assert.equal(f.rows[1].dataset.serverRun, '');
  assert.equal(f.rows[2].dataset.serverRun, '');
});

test('run marks: 60-second minimum including navigation/visibility; no hidden/auth requests', async () => {
  const f = runMarksFixture();
  f.startLocalTimers();
  assert.deepEqual(f.intervals.map((i) => i.ms), [1000, 60000]);
  assert.equal(f.calls.length, 1, 'initial snapshot');
  f.respond(0, {});
  await tick();
  f.intervals[0].fn();
  assert.equal(f.sandbox.countdowns, 1);
  f.advance(59999);
  await f.refreshRunMarks(); // repeated navigation is throttled too
  f.listeners.visibilitychange();
  assert.equal(f.calls.length, 1);
  f.advance(1);
  f.sandbox.document.visibilityState = 'hidden';
  f.intervals[1].fn();
  assert.equal(f.calls.length, 1);
  f.sandbox.document.visibilityState = 'visible';
  f.listeners.visibilitychange();
  assert.equal(f.calls.length, 2);
  f.respond(1, {});
  await tick();
  f.listeners.visibilitychange();
  assert.equal(f.calls.length, 2, 'visibility changes cannot bypass the one-minute guard');
  f.stopLocalTimers();
  f.advance();
  f.listeners.visibilitychange();
  assert.equal(f.calls.length, 2);
  assert.ok(f.cleared.includes(1) && f.cleared.includes(2));
  f.block(true);
  f.intervals[1].fn();
  assert.equal(f.calls.length, 2);
  f.startLocalTimers();
  assert.equal(f.intervals.length, 2, 'blocked authentication cannot restart polling');
});

test('run marks: observed status survives leaving a conversation; terminal events clear it immediately', () => {
  const f = runMarksFixture();
  f.syncConvRunMarks();
  assert.equal(f.rows[0].dataset.serverRun, 'waiting_input');
  f.sandbox.state.controller = null;
  f.sandbox.state.activeTurn = null;
  f.sandbox.state.convId = 'loaded-page-2';
  f.syncConvRunMarks();
  assert.equal(f.rows[0].classList.contains('is-running'), true);
  assert.equal(f.rows[0].dataset.runStatus, 'waiting_input');
  f.sandbox.state.convId = 'current';
  f.sandbox.state.controller = {};
  f.sandbox.state.activeTurn = {};
  f.sandbox.state.run.status = 'done';
  f.syncConvRunMarks();
  assert.equal(f.rows[0].classList.contains('is-running'), false);
  assert.equal(f.sandbox.state.conversations[0].run_status, '');
});

test('static: schedule trigger/cancel is gated by read-only and auth before any request', () => {
  const action = slice('async function performScheduleAction(', '/* ---------- todo detail 悬浮卡片');
  const gate = action.indexOf('state.readOnly');
  assert.ok(gate > 0 && gate < action.indexOf('fetchJsonOrThrow('), 'readOnly gate precedes the request');
  assert.match(action, /authBlocked\(\)/);
});

test('static: retry UI slice boundaries and core DOM ids are preserved', () => {
  for (const boundary of ['  function setQuestionEnabled(', '  function registerQuestion(', '  function markAnswered(', '  /* 停止生成：']) {
    assert.ok(APP.includes(boundary), boundary);
  }
  for (const id of ['modelSelBtn', 'modelSelName', 'thread', 'input', 'sendBtn', 'stopBtn', 'settingsBtn', 'sourceFormStatus',
    'effortBtn', 'effortPop', 'ctxBlock', 'ctxUsed', 'ctxDetail', 'ctxCost', 'ctxHitRate', 'foldBtn', 'agentTools',
    'agentProgress', 'conversationInfo', 'composerSkillChip', 'skillSlashMenu', 'auth-mode-badge', 'auth-security-panel',
    'railHandle']) {
    assert.ok(HTML.includes('id="' + id + '"'), 'missing #' + id);
  }
});

/* 左栏收起暂时下线：列宽固定 320px（与右栏同宽），把手由 CSS 隐藏，
   Ctrl/Cmd+B 被 RAIL_COLLAPSE_ENABLED 闸住；模板按钮与收起逻辑保留便于恢复 */
test('static: rail collapse dormant — fixed 320px column, hidden handle, gated shortcut', () => {
  const CSS = read('server/static/css/style.css');
  const shell = CSS.slice(CSS.indexOf('.shell {'), CSS.indexOf('.rail {'));
  assert.match(shell, /--rail-col: 320px;/);
  assert.match(shell, /grid-template-columns: var\(--rail-col\) 1fr 320px;/);
  assert.match(CSS, /\.rail-handle \{\s*display: none;/);
  assert.match(HTML, /class="rail-handle" id="railHandle"[^>]*aria-controls="rail"/);
  assert.match(APP, /const RAIL_COLLAPSE_ENABLED = false;/);
  assert.match(APP, /return RAIL_COLLAPSE_ENABLED && !window\.matchMedia\("\(max-width: 760px\)"\)\.matches;/);
});

/* 新建对话按钮封顶 180px（贴图不随列宽膨胀）；被截断的标题 hover 往返滚动 */
test('static: new-chat button capped at 180px; truncated titles roll on hover', () => {
  const CSS = read('server/static/css/style.css');
  assert.match(CSS, /\.btn-new \{[^}]*width: min\(60%, 180px\);/);
  assert.match(CSS, /\.conv-head \{[^}]*overflow: hidden;/);
  assert.match(CSS, /\.conv-title\.rolling \{[^}]*animation: conv-title-roll/);
  assert.match(CSS, /@keyframes conv-title-roll \{[\s\S]*?translateX\(var\(--roll-x/);
  assert.match(CSS, /@media \(prefers-reduced-motion: reduce\) \{\s*\.conv-title\.rolling \{ animation: none;/);
  assert.match(APP, /title\.scrollWidth - title\.clientWidth/);
  assert.match(APP, /title\.classList\.add\("rolling"\)/);
  assert.match(APP, /els\.convList\.addEventListener\("mouseover"/);
  assert.match(APP, /els\.convList\.addEventListener\("mouseout"/);
});

test('static: layout contract — model trigger beside send, Fast is a lightning toggle, five rail tabs', () => {
  const start = HTML.indexOf('<form class="composer"');
  const composer = HTML.slice(start, HTML.indexOf('</form>', start));
  assert.ok(composer.includes('id="modelSelBtn"'), 'model trigger lives in the composer');
  assert.ok(composer.indexOf('id="modelSelBtn"') < composer.indexOf('id="sendBtn"'));
  assert.ok(!HTML.includes('id="fastCtl"'), 'no standalone Fast dropdown');
  const pop = HTML.slice(HTML.indexOf('id="effortPop"'), HTML.indexOf('id="effortSlider"'));
  assert.match(pop, /id="fastToggle"[^>]*aria-pressed="false"/);
  assert.ok(pop.indexOf('fastToggle') < pop.indexOf('effortPopName'), 'lightning sits left of the popup title');
  const tabs = HTML.slice(HTML.indexOf('id="wbTabs"'), HTML.indexOf('id="agentProgress"'));
  assert.equal((tabs.match(/role="tab"/g) || []).length, 5);
  for (const key of ['Tools', 'Context', 'Todo', 'Schedule', 'Async']) {
    assert.match(HTML, new RegExp('id="wbPanel' + key + '" role="tabpanel"'));
  }
  const usage = HTML.slice(HTML.indexOf('agent-model-card'), HTML.indexOf('id="foldBtn"'));
  assert.ok(!/=\s*0 tokens/.test(usage) && !/legend/i.test(usage), 'no "= x tokens", no legend');
  assert.equal((usage.match(/class="ctx-seg /g) || []).length, 3);
  const renderCtx = slice('  function renderCtx() {', '  /* ---------- 上下文折叠');
  assert.ok(!/" = "/.test(renderCtx));
});

test('static: no CDN dependencies; KaTeX and modules are self-hosted files that exist', () => {
  const refs = Array.from(HTML.matchAll(/(?:src|href)="([^"]+)"/g)).map((m) => m[1]);
  assert.ok(!refs.some((r) => /^https?:\/\//.test(r) || r.startsWith('//')), 'no external script/style');
  for (const rel of ['vendor/katex/katex.min.js', 'vendor/katex/katex.min.css', 'js/wb/math.js', 'js/wb/slash.js', 'css/workbench.css']) {
    assert.ok(HTML.includes("filename='" + rel + "'"), rel + ' referenced');
    assert.ok(fs.existsSync(path.join(STATIC, ...rel.split('/'))), rel + ' exists');
  }
  const css = fs.readFileSync(path.join(STATIC, 'vendor', 'katex', 'katex.min.css'), 'utf8');
  const fonts = Array.from(css.matchAll(/url\((fonts\/[^)]+\.woff2)\)/g)).map((m) => m[1]);
  assert.ok(fonts.length >= 20);
  const allUrls = Array.from(css.matchAll(/url\(([^)]*)\)/g)).map((m) => m[1]);
  assert.equal(allUrls.length, fonts.length, 'every KaTeX font source is a vendored woff2 (no missing woff/ttf)');
  const sha = require('crypto').createHash('sha256').update(fs.readFileSync(path.join(STATIC, 'vendor', 'katex', 'katex.min.css'))).digest('hex');
  const kx = JSON.parse(fs.readFileSync(path.join(STATIC, 'vendor', 'manifest.json'), 'utf8')).find((m) => m.package === 'katex');
  assert.equal(kx.files['katex/katex.min.css'], sha, 'manifest sha256 matches the local CSS');
  fonts.forEach((font) => assert.ok(fs.existsSync(path.join(STATIC, 'vendor', 'katex', ...font.split('/'))), font));
  const manifest = JSON.parse(fs.readFileSync(path.join(STATIC, 'vendor', 'manifest.json'), 'utf8'));
  assert.ok(manifest.some((m) => m.package === 'katex' && /^sha512-/.test(m.integrity)));
});

test('static: retired OHOS featured flow is gone; read-only conversations are guarded', () => {
  for (const source of [APP, HTML, read('server/static/css/style.css')]) {
    assert.ok(!/ohos|FEATURED_ROLE|openOhosBriefing|pick-card-featured/i.test(source));
  }
  assert.match(APP, /state\.readOnly = !!conv\.read_only/);
  const send = slice('  async function submitUserText(', '  // 订阅所有权与会话选择分开');
  assert.match(send, /state\.readOnly/);
  assert.match(slice('  function syncWriteLocks() {', '  function roleName('), /els\.input\.disabled = state\.readOnly/);
});

function appendFixture() {
  const input = el('textarea'), sendBtn = el('button'), stopBtn = el('button');
  const state = { convId: 'c/1', busy: true, readOnly: false, activeTurn: null, activeConversations: new Set(),
    historyStart: 0, historySeq: 0, historyBase: null, historyRevision: null, historyTotal: null,
    run: { runId: 'answer-segment', rootRunId: null, status: 'running' } };
  const notices = [], calls = [], actions = [];
  const thread = FakeNode.root = el('div');
  let id = 0;
  const sandbox = {
    state, el, els: { input, sendBtn, stopBtn, thread, composerExpandHint: el('span'), composerChips: el('div') },
    authBlocked: () => false, window: { NyaliAuth: { handleStreamEvent() {} } },
    document: { createElementNS: (_, tag) => el(tag) },
    announce: (text) => notices.push(text), flashComposerStatus: (text) => notices.push(text),
    streamErrorMessage: async (r) => 'HTTP ' + r.status,
    newTurnId: () => 'append-' + ++id,
    fetch: async (url, opts) => { calls.push([url, JSON.parse(opts.body)]); return { status: 202 }; },
    handleSlashOnSend: () => assert.fail('busy input is not a slash command'),
    submitUserText: () => assert.fail('busy input must not start another turn'),
    copyResponseMarkdown: (start, end) => actions.push(['response', sandbox.api.responseMarkdown(start, end)]),
    retryResponse: (cid, start) => actions.push(['retry', cid, start]),
    branchResponse: (cid, end) => actions.push(['branch', cid, end]),
    copyUserText: (text) => actions.push(['user', text]),
    openInlineEdit: (cid, index) => actions.push(['edit', cid, index]),
    queueVisual: (turn, fn) => turn.writer ? turn.writer.enqueueAction(fn) : fn(),
    followBottom() {}, syncConvRunMarks() {}, clearRunRetryWaits() {},
    normalizeMsg: (m) => m, replayHistory() {}, makeStreamWriter() {},
    historyInt: (n) => Number.isSafeInteger(n) && n >= 0,
    setHistoryWindow(start, base, revision, total, display) {
      Object.assign(state, { historyStart: start, historyBase: base, historyRevision: revision,
        historyTotal: total, messages: display || (base ? base.slice() : []), historySeq: state.historySeq + 1 });
    },
    bindTurn: (turn, cid) => Object.assign(turn, { convId: cid }),
    ownsTurn: (turn) => turn === state.activeTurn,
    pendingAuthDraft: null, endTurn() {}, syncMessages: async () => ({ mode: 'delta', splice: 1, unchanged: false, startChanged: false }), showConnectionState() {}, refreshConvs() {},
  };
  vm.createContext(sandbox);
  vm.runInContext(slice('  const composerDrafts =', '  async function submitUserText(')
    + slice('  const RESPONSE_ACTION_ICONS =', '  /* 写剪贴板')
    + slice('  function findResponseBounds(', '  async function retryResponse(')
    + slice('  function mountResponseActions(', '  /* ---------- 原地编辑用户消息')
    + slice('  function mountUserActions(', '  /* 用户消息附带信息')
    + slice('  const ROUND_TIME_MARKER =', '  function onRoundStart(')
    + slice('  function historyKeepsDom(', '  function renderEmpty(')
    + slice('  async function finalizeAfterStream(', '  /* 回合幂等键')
    + slice('  function dispatchRunEvent(', '  /* 问题/确认卡片收尾')
    + slice('  function rebuildRecovery(', '  async function followRun(')
    + '\nthis.api = { send, syncComposerButtons, switchComposerDraft, dispatchRunEvent, rebuildRecovery, makeTurn, finalizeAfterStream, responseMarkdown, markComposerDraftEdited };', sandbox);
  const api = sandbox.api;
  sandbox.autosize = api.syncComposerButtons;
  sandbox.setBusyUI = (busy) => {
    state.busy = busy;
    api.syncComposerButtons();
    thread.querySelectorAll('.response-action').forEach((btn) => { btn.disabled = busy && btn.dataset.action !== 'copy'; });
  };
  const turn = sandbox.bindTurn(api.makeTurn(), state.convId);
  turn.controller = new AbortController();
  state.activeTurn = turn;
  const editDraft = (text) => { input.value = text; api.markComposerDraftEdited(); api.syncComposerButtons(); };
  return { api, sandbox, turn, state, input, sendBtn, stopBtn, notices, calls, actions, editDraft };
}

test('busy composer switches buttons and submits only to the real root; 202 is not display confirmation', async () => {
  const { api, turn, input, sendBtn, stopBtn, calls, notices, editDraft } = appendFixture();
  input.value = ' \n ';
  api.syncComposerButtons();
  assert.equal(sendBtn.hidden, true);
  assert.equal(stopBtn.hidden, false);
  input.value = ' /plain text ';
  api.syncComposerButtons();
  assert.equal(sendBtn.hidden, false);
  assert.equal(stopBtn.hidden, true);
  assert.equal(sendBtn.disabled, true);
  await api.send();
  assert.equal(calls.length, 0);
  assert.match(notices.at(-1), /确认/);
  api.dispatchRunEvent(turn, { type: 'run_start', run_id: 'answer-segment', root_run_id: 'real-root' });
  assert.equal(sendBtn.disabled, false);
  await Promise.all([api.send(), api.send()]);
  await api.send();
  assert.deepEqual(calls, [['/api/conversations/c%2F1/run/messages', {
    root_run_id: 'real-root', client_message_id: 'append-1', content: '/plain text',
  }]]);
  assert.equal(input.value, '');
  assert.equal(sendBtn.hidden, true);
  assert.equal(stopBtn.hidden, false);
  assert.equal(turn.inner.children.length, 0);
  editDraft(' /plain text ');
  await api.send();
  assert.equal(calls[1][1].client_message_id, 'append-2', 'accepted identical text is a new append');
  assert.equal(calls[1][1].content, '/plain text');
  assert.equal(input.value, '');
  editDraft(' /plain text ');
  for (const id of ['append-1', 'append-2', 'append-2']) {
    api.dispatchRunEvent(turn, { type: 'user_message_appended', content: '/plain text', client_message_id: id });
  }
  assert.deepEqual(turn.inner.children.map((n) => n.textContent), ['/plain text', '/plain text']);
  assert.equal(input.value, ' /plain text ', 'confirmation cannot consume a later identical draft');
});

test('append 409 preserves its own conversation draft; replay renders foreign events once without clearing newer text', async () => {
  const { api, sandbox, turn, state, input, notices } = appendFixture();
  state.run.rootRunId = 'real-root';
  input.value = 'old draft';
  let reject;
  sandbox.fetch = () => new Promise((resolve) => { reject = resolve; });
  const post = api.send();
  api.switchComposerDraft('other');
  state.convId = 'other';
  input.value = 'other draft';
  reject({ status: 409 });
  await post;
  assert.equal(input.value, 'other draft');
  assert.equal(notices.length, 0);
  api.switchComposerDraft(turn.convId);
  state.convId = turn.convId;
  assert.equal(input.value, 'old draft');
  sandbox.fetch = async () => ({ status: 409 });
  await api.send();
  assert.equal(input.value, 'old draft');
  assert.match(notices.at(-1), /草稿已保留.*409/);
  input.value = 'newer draft';
  for (const event of [
    { type: 'user_message_appended', content: 'from another tab', client_message_id: 'from-other' },
    { type: 'user_message_unapplied', content: 'not applied', client_message_id: 'unapplied' },
  ]) {
    api.dispatchRunEvent(turn, event);
    api.dispatchRunEvent(turn, event);
  }
  assert.equal(input.value, 'newer draft');
  assert.equal(turn.inner.children.length, 2);
  assert.equal(turn.inner.children[0].textContent, 'from another tab');
  assert.match(turn.inner.children[1].textContent, /未应用.*not applied/);
});

test('202 clears only its own draft even if it arrives while another conversation is visible', async () => {
  const { api, sandbox, state, input, calls, editDraft } = appendFixture();
  state.run.rootRunId = 'real-root';
  editDraft('queued draft');
  const fetch = sandbox.fetch;
  let accept;
  sandbox.fetch = async (...args) => {
    await new Promise((resolve) => { accept = resolve; });
    return fetch(...args);
  };
  const post = api.send();
  const originalCid = state.convId;
  api.switchComposerDraft('other');
  state.convId = 'other';
  editDraft('other draft');
  accept();
  await post;
  assert.equal(input.value, 'other draft');
  api.switchComposerDraft(originalCid);
  state.convId = originalCid;
  assert.equal(input.value, '');
  sandbox.fetch = fetch;
  const applied = { type: 'user_message_appended', root_run_id: 'real-root', content: 'queued draft', client_message_id: 'append-1' };
  const pending = { type: 'user_message_unapplied', root_run_id: 'real-root', content: 'from another tab', client_message_id: 'external-1' };
  const turn = api.rebuildRecovery(originalCid, { status: 'waiting_input', run: {
    run_id: 'resumed-segment', root_run_id: 'real-root',
    recovery: { history_offset: 12, messages: [{ role: 'user', content: 'initial message' }], events: [applied, pending], cursor: 17 },
  }});
  api.dispatchRunEvent(turn, applied); // reconnect replay overlap
  assert.equal(input.value, '');
  assert.equal(state.run.runId, 'resumed-segment');
  assert.equal(state.historyStart, 12);
  assert.equal(state.historyBase, null, 'recovery without a version is not a trusted sync base');
  assert.equal(turn.responseSearchStart, 13, 'recovery response indices are absolute');
  assert.equal(turn.inner.children.length, 2);
  assert.equal(turn.inner.children[0].textContent, 'queued draft');
  assert.match(turn.inner.children[1].textContent, /未应用.*another tab/);
  input.value = 'next';
  await api.send();
  assert.equal(calls.length, 2);
  assert.equal(calls[1][1].root_run_id, 'real-root');
});

test('uncertain append only retries on user action with the same ID; early confirmation wins over 202', async () => {
  const { api, sandbox, turn, state, input, notices } = appendFixture();
  state.run.rootRunId = 'real-root';
  input.value = 'retry safely';
  const ids = [];
  sandbox.fetch = async (_, opts) => {
    const data = JSON.parse(opts.body);
    ids.push(data.client_message_id);
    if (ids.length === 1) throw new TypeError('lost network response');
    api.dispatchRunEvent(turn, { type: 'user_message_appended', ...data });
    return { status: 202 };
  };
  await api.send();
  assert.equal(input.value, 'retry safely');
  assert.deepEqual(ids, ['append-1']);
  await api.send();
  assert.deepEqual(ids, ['append-1', 'append-1']);
  assert.equal(input.value, '');
  assert.deepEqual(turn.inner.children.map((n) => n.textContent), ['retry safely']);
  assert.match(notices.at(-1), /已应用/);
});

test('202 and early application preserve newer drafts, even when edits return to the submitted text', async () => {
  for (const earlyApplied of [false, true]) {
    const { api, sandbox, turn, state, input, editDraft, notices } = appendFixture();
    state.run.rootRunId = 'real-root';
    editDraft('same');
    let accept;
    sandbox.fetch = () => new Promise((resolve) => { accept = resolve; });
    const post = api.send();
    editDraft('edited');
    if (!earlyApplied) editDraft('same');
    const event = { type: 'user_message_appended', content: 'same', client_message_id: 'append-1' };
    if (earlyApplied) api.dispatchRunEvent(turn, event);
    accept({ status: 202 });
    await post;
    if (!earlyApplied) api.dispatchRunEvent(turn, event);
    assert.equal(input.value, earlyApplied ? 'edited' : 'same');
    assert.match(notices.at(-1), /已应用/);
  }
});

test('unapplied restores the initiator’s exact text or keeps a newer draft and offers the original for copying', async () => {
  for (const [earlyUnapplied, hasNewDraft] of [[false, false], [false, true], [true, false], [true, true]]) {
    const { api, sandbox, state, turn, input, editDraft, actions } = appendFixture();
    state.run.rootRunId = 'real-root';
    const original = '  original text\n  ';
    editDraft(original);
    let accept;
    sandbox.fetch = () => new Promise((resolve) => { accept = resolve; });
    const post = api.send();
    if (!earlyUnapplied) {
      accept({ status: 202 });
      await post;
      assert.equal(input.value, '');
    }
    if (hasNewDraft) editDraft('keep this new draft');
    const event = { type: 'user_message_unapplied', content: 'original text', client_message_id: 'append-1' };
    api.dispatchRunEvent(turn, event);
    if (earlyUnapplied) {
      accept({ status: 202 });
      await post;
    }
    assert.equal(input.value, hasNewDraft ? 'keep this new draft' : original);
    const warning = turn.inner.firstChild;
    assert.match(warning.textContent, /未应用.*  original text\n  /);
    warning.querySelector('.response-action-copy')?.click();
    if (hasNewDraft) assert.deepEqual(actions, [['user', original]]);
    editDraft('still editing');
    api.dispatchRunEvent(turn, event);
    assert.equal(turn.inner.children.length, 1);
    assert.equal(input.value, 'still editing');
  }
});

test('terminal append mounts actions for each reply and the correct duplicate user indices without moving the live DOM', async () => {
  const { api, sandbox, state, turn, actions } = appendFixture();
  state.run.rootRunId = 'real-root';
  state.messages = [
    { role: 'user', content: 'initial' }, { role: 'assistant', content: 'before' },
    { role: 'tool', content: 'tool detail' }, { role: 'user', content: 'same' },
    { role: 'user', content: 'same' }, { role: 'assistant', content: 'between' },
    { role: 'user', content: 'last' }, { role: 'assistant', content: 'after' },
  ];
  turn.historyBefore = { start: 0, prefixEnd: 1, display: state.messages.slice(0, 1) };
  const frame = el('iframe'), between = el('div', 'content', 'between'), after = el('div', 'content', 'after');
  turn.inner.appendChild(frame);
  const removeChild = turn.inner.removeChild.bind(turn.inner);
  turn.inner.removeChild = (node) => {
    assert.notEqual(node, frame, 'terminal sync must not detach the iframe even temporarily');
    return removeChild(node);
  };
  const queued = [];
  turn.writer = {
    enqueueAction: (fn) => queued.push(fn),
    flush: () => queued.splice(0).forEach((fn) => fn()),
    drain: async () => {},
  };
  const append = (id, content) => api.dispatchRunEvent(turn, { type: 'user_message_appended', client_message_id: id, content });
  append('one', 'same');
  append('two', 'same');
  turn.writer.enqueueAction(() => turn.inner.appendChild(between));
  append('three', 'last');
  turn.writer.enqueueAction(() => turn.inner.appendChild(after));
  api.dispatchRunEvent(turn, { type: 'run_end', status: 'done' });
  sandbox.replayHistory = () => assert.fail('terminal sync must not replay the active DOM');
  await api.finalizeAfterStream(turn, 1);
  const bubbles = turn.inner.querySelectorAll('.msg-user');
  const toolbars = turn.inner.querySelectorAll('.response-actions').filter((n) => !n.classList.contains('user-actions'));
  assert.deepEqual(bubbles.map((n) => n.dataset.messageIndex), ['3', '4', '6']);
  assert.deepEqual(turn.inner.children, [frame, toolbars[0], bubbles[0], bubbles[1], between, toolbars[1], bubbles[2], after, toolbars[2]]);
  assert.equal(frame.isConnected, true);
  assert.equal(frame.parentNode, turn.inner);
  for (const toolbar of toolbars) toolbar.children.forEach((b) => b.click());
  for (const bubble of bubbles) bubble.querySelector('.user-actions').children.forEach((b) => b.click());
  assert.deepEqual(actions, [
    ['response', 'before'], ['retry', state.convId, 1], ['branch', state.convId, 2],
    ['response', 'between'], ['retry', state.convId, 5], ['branch', state.convId, 5],
    ['response', 'after'], ['retry', state.convId, 7], ['branch', state.convId, 7],
    ['user', 'same'], ['edit', state.convId, 3], ['user', 'same'], ['edit', state.convId, 4],
    ['user', 'last'], ['edit', state.convId, 6],
  ]);
});

test('static: branch requests a revision-checked history window and handles conflict', () => {
  const branch = slice('  async function branchResponse(', '  function mountResponseActions(');
  assert.match(branch, /!hasHistoryRevision\(\)/);
  assert.match(branch, /\/branch\?window=1/);
  assert.match(branch, /expected_history_revision: state\.historyRevision/);
  assert.match(branch, /data\.code === "history_conflict"/);
  assert.match(branch, /syncMessages\(conversationId, epoch\)/);
});

test('static: chat submits operation and revision, while user_meta stays in normalized history', () => {
  const run = slice('  async function runTurn(', '  /* 服务端明确拒绝（4xx）');
  assert.match(run, /attachment_ids: attachmentIds/);
  assert.match(run, /timezone_offset: new Date\(\)\.getTimezoneOffset\(\)/);
  assert.match(run, /expected_history_revision: state\.historyRevision/);
  assert.match(run, /content: last\.content/);
  assert.match(run, /message_index: turn\.extras\.messageIndex/);
  const payload = run.slice(run.indexOf('const payload = {'), run.indexOf('\n    };', run.indexOf('const payload = {')));
  assert.doesNotMatch(payload, /user_meta|messages\s*:/, 'chat must not send client history or frozen metadata');
  assert.match(slice('  function normalizeMsg(', '  /* 渐进渲染'), /out\.user_meta = m\.user_meta/);
  const adopt = slice('  function adoptConversation(', '  /* 服务端消息');
  assert.match(adopt, /selectedManualSkill = null/, 'switching sessions clears the transient skill');
});

test('static: every #id queried by app.js exists in the template; WB members used by app.js exist', () => {
  const ids = new Set(Array.from(HTML.matchAll(/\bid="([^"]+)"/g)).map((m) => m[1]));
  const queried = Array.from(new Set(Array.from(APP.matchAll(/\$\("#([A-Za-z][\w-]*)"\)/g)).map((m) => m[1])));
  assert.ok(queried.length > 50);
  const missing = queried.filter((id) => !ids.has(id));
  assert.deepEqual(missing, [], 'ids missing from index.html: ' + missing.join(', '));
  const seen = new Set();
  const dup = Array.from(HTML.matchAll(/\bid="([^"]+)"/g)).map((m) => m[1]).filter((id) => seen.has(id) || !seen.add(id));
  assert.deepEqual(dup, [], 'duplicate ids');
  const used = Array.from(new Set(Array.from(APP.matchAll(/\bWB\.(\w+)\.(\w+)/g)).map((m) => m[1] + '.' + m[2])));
  assert.ok(used.length > 10);
  const absent = used.filter((name) => { const [ns, fn] = name.split('.'); return !(WB[ns] && fn in WB[ns]); });
  assert.deepEqual(absent, [], 'WB members referenced by app.js but not exported: ' + absent.join(', '));
});

test('static: scripts load in dependency order with unique versioned URLs; CSS parses with balanced braces', () => {
  const order = ['marked.umd.js', 'purify.min.js', 'auth-keys.js', 'auth.js', 'genui.js', 'katex.min.js', 'wb/math.js', 'wb/usage.js',
    'wb/slash.js', 'wb/edit.js', 'wb/files.js', 'wb/attachments.js', 'wb/rail.js', 'wb/subagent.js', 'js/app.js'];
  let last = -1;
  for (const name of order) {
    const at = HTML.indexOf(name);
    assert.ok(at > last, name + ' must load after the previous module');
    last = at;
  }
  for (const rel of ['css/workbench.css', 'css/style.css', 'css/extras.css', 'css/genui.css', 'css/auth.css']) {
    const css = read('server/static/' + rel).replace(/\/\*[\s\S]*?\*\//g, '').replace(/"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'/g, '""');
    let depth = 0;
    for (const ch of css) { if (ch === '{') depth += 1; else if (ch === '}') { depth -= 1; assert.ok(depth >= 0, rel + ' has an unmatched }'); } }
    assert.equal(depth, 0, rel + ' braces balanced');
  }
});
