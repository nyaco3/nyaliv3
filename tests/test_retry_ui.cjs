'use strict';
// 执行真实前端函数的离线 DOM/HTTP 桩回归；不启动浏览器、不访问网络。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../server/static/js/app.js'), 'utf8');
function section(start, end) {
  const a = source.indexOf(start), b = source.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing function boundary: ${start}`);
  return source.slice(a, b);
}
function node() {
  const classes = new Set();
  return {
    children: [],
    classList: { add: (x) => classes.add(x), remove: (x) => classes.delete(x), contains: (x) => classes.has(x) },
    appendChild(x) { this.children.push(x); },
    querySelectorAll() { return this.children.map((x) => ({ remove: () => { this.children = this.children.filter((v) => v !== x); } })); },
  };
}
function setup() {
  const state = { run: { status: 'waiting_input' }, waiting: true };
  const ctx = {
    state, ownsTurn: () => true, authBlocked: () => false,
    announce: () => {}, renderError: () => {}, el: (_, cls, text) => ({ cls, text }),
    fetch: async () => ({ ok: true }),
    attachRun: () => { throw new Error('unexpected recovery request'); },
  };
  vm.createContext(ctx);
  vm.runInContext(section('  function setQuestionEnabled(', '  function registerQuestion(')
    + section('  function markAnswered(', '  /* 停止生成：')
    + '\nthis.api = { reopenQuestion, activateQuestion, markAnswered, handleAnswer };', ctx);
  const turn = { transport: 'runtime', controller: { signal: { aborted: false } }, convId: 'offline', questions: {} };
  const q = { id: 'qid', turn, card: node(), controls: [{ disabled: false }], resolved: false, answered: false };
  turn.questions.qid = q;
  return { ctx, api: ctx.api, state, turn, q };
}

test('same-qid reissue reopens existing card and removes stale answer', () => {
  const { api, q, turn, state } = setup();
  api.markAnswered(q, 'retry');
  assert.equal(q.answered, true);
  api.reopenQuestion(q);
  assert.equal(q.answered, false);
  assert.equal(q.resolved, false);
  assert.equal(q.enabled, true);
  assert.equal(q.controls[0].disabled, false);
  assert.equal(q.card.children.length, 0);
  assert.equal(q.card.classList.contains('answered'), false);
  assert.equal(turn.pendingQ, q);
  assert.equal(state.waiting, true);
});

test('snapshot replay does not activate historical reissued cards', () => {
  const { api, q, turn } = setup();
  turn.replaying = true;
  api.reopenQuestion(q);
  assert.equal(q.enabled, false);
  assert.equal(q.answered, false);
  turn.replaying = false;
  api.activateQuestion(q);
  assert.equal(q.enabled, true);
});

test('late POST success cannot overwrite a newer same-qid waiting state', async () => {
  const { api, ctx, q, turn, state } = setup();
  ctx.fetch = async () => {
    api.markAnswered(q, 'retry'); // runtime question_answered
    api.reopenQuestion(q); // prompt preparation failed: original question reissued
    return { ok: true };
  };
  await api.handleAnswer(turn, q, 'retry');
  assert.equal(q.answered, false);
  assert.equal(q.enabled, true);
  assert.equal(q.submitting, false);
  assert.equal(state.run.status, 'waiting_input');
});

test('normal retry action submits once and disables resolved card', async () => {
  const { api, ctx, q, turn, state } = setup();
  let calls = 0, body;
  ctx.fetch = async (url, options) => { calls++; body = JSON.parse(options.body); return { ok: true }; };
  await Promise.all([api.handleAnswer(turn, q, 'retry'), api.handleAnswer(turn, q, 'retry')]);
  assert.equal(calls, 1);
  assert.deepEqual(body, { question_id: 'qid', answer: 'retry', stream: false });
  assert.equal(q.answered, true);
  assert.equal(q.enabled, false);
  assert.equal(state.run.status, 'running');
});

test('retry countdown resumes against the original deadline and submits one wake', async () => {
  function el(tag, cls, textContent) {
    return {
      tag, cls, textContent, children: [],
      append(...items) { items.forEach(item => this.appendChild(item)); },
      appendChild(item) { item.parent = this; this.children.push(item); },
      remove() { this.parent.children = this.parent.children.filter(item => item !== this); },
      setAttribute() {},
      addEventListener(_, listener) { this.click = listener; },
    };
  }
  let now = 10_000, tick, calls = 0;
  const ctx = {
    Date: { now: () => now }, el, ownsTurn: () => true, followBottom() {},
    queueVisual: (_, action) => action(),
    setTimeout: handler => { tick = handler; return 1; },
    clearTimeout: id => { if (id) tick = null; },
    fetch: async (url, options) => {
      calls++;
      assert.equal(url, '/api/conversations/test/retry-now');
      assert.deepEqual(JSON.parse(options.body), { retry_id: 'wait-1' });
      return { ok: true };
    },
  };
  vm.createContext(ctx);
  vm.runInContext(section('  function onRetry(', '  function ensurePhase('), ctx);
  const turn = { convId: 'test', inner: el('div') };
  ctx.onRetry(turn, { delay: 327, retry_at: 330, retry_id: 'wait-1', can_retry_now: true });
  const [head, progress, actions] = turn.inner.children[0].children;
  const button = actions.children[0];
  assert.equal(head.children[1].textContent, '5:20');
  assert.equal(progress.value, 7);
  now += 1000;
  tick();
  assert.equal(progress.value, 8);
  await Promise.all([button.click(), button.click()]);
  assert.equal(calls, 1);
  assert.equal(button.disabled, true);
  ctx.clearRetryWait(turn, 'stale');
  assert.ok(tick);
  ctx.clearRetryWait(turn, 'wait-1');
  assert.equal(tick, null);
  assert.equal(turn.inner.children.length, 0);
});
