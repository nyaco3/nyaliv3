'use strict';
// 离线执行真实 app.js 的历史窗口与同步逻辑。
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const app = fs.readFileSync(path.join(__dirname, '../server/static/js/app.js'), 'utf8');
function section(start, end) {
  const a = app.indexOf(start), b = app.indexOf(end, a + start.length);
  assert.ok(a >= 0 && b > a, `missing boundary ${start}`);
  return app.slice(a, b);
}
function fixture() {
  const state = { convId: 'c/1', epoch: 1, historySeq: 0, historyStart: 0,
    historyBase: null, historyRevision: null, historyTotal: null, messages: [], conv: {}, segments: [], segmentStart: 0 };
  const calls = [];
  const ctx = { state, URLSearchParams, authBlocked: () => false,
    renderConversationInfo() {}, restoreUsage() {}, hydrateVisibleToolRaw() {},
    els: { thread: { scrollHeight: 100, scrollTop: 20, style: {} } },
    olderHistoryState: () => 'ready', syncOlderHistoryBar() {}, announce() {}, cancelInlineEdit() {},
    buildReplaySegments: () => [], loadOlderSegments() {}, replayHistory() {},
    fetch: async (...args) => { calls.push(args[0]); throw Error('unexpected fetch'); },
    normalizeMsg: m => ({ ...m }), parseJsonObject(text) { try { return JSON.parse(text); } catch (_) { return null; } } };
  vm.createContext(ctx);
  vm.runInContext(section('  const HISTORY_MODES =', '  /* 更早分页状态')
    + section('  async function loadOlderHistory(', '  function hasHistoryRevision(')
    + section('  async function syncMessages(', '  function renderEmpty(')
    + '\nthis.api = { adoptHistorySnapshot, loadOlderHistory, syncMessages, historyKeepsDom, setHistoryWindow };', ctx);
  const reply = conversation => ({ ok: true, status: 200, json: async () => ({ conversation }) });
  const page = (start, total, revision, mode, messages, subagent_resumes = {}) => ({ history_start: start, history_total: total,
    history_revision: revision, history_mode: mode, messages, subagent_resumes });
  return { state, ctx, api: ctx.api, calls, reply, page };
}
const msg = content => ({ role: 'user', content });
const contents = state => Array.from(state.messages, m => m.content);
const subagent = (id, resume_id = `token-${id}`, aborted = true) => ({ role: 'subagent', detail_deferred: true,
  content: JSON.stringify({ id, resume_id, aborted, events: [] }) });
const tool = id => ({ role: 'tool', tool_call_id: id, content: 'result', detail_deferred: true });
const resumes = state => ({ ...state.conv.subagent_resumes });

test('unchanged delta rolls optimistic append and truncation back to trusted base', async () => {
  for (const display of [[msg('persisted'), msg('optimistic')], []]) {
    const h = fixture();
    h.api.adoptHistorySnapshot(h.page(4, 5, 9, 'page', [msg('persisted')]));
    h.state.messages = display;
    const before = { start: 4, prefixEnd: 4, display };
    h.ctx.fetch = async url => { h.calls.push(url); return h.reply(h.page(5, 5, 9, 'delta', [])); };
    const outcome = await h.api.syncMessages();
    assert.deepEqual(h.calls, ['/api/conversations/c%2F1/history?since_revision=9&start=4']);
    assert.equal(outcome.unchanged, true);
    assert.deepEqual(contents(h.state), ['persisted']);
    assert.equal(h.api.historyKeepsDom(outcome, before), false);
    assert.equal(h.state.historyTotal, 5);
  }
});

test('delta splices trusted history, never optimistic tail; invalid delta falls back to latest page', async () => {
  const h = fixture();
  h.api.adoptHistorySnapshot(h.page(2, 4, 3, 'page', [msg('a'), msg('b')]));
  h.state.messages.push(msg('optimistic'));
  h.ctx.fetch = async url => { h.calls.push(url); return h.reply(h.page(3, 5, 4, 'delta', [msg('B'), msg('c')])); };
  const outcome = await h.api.syncMessages();
  assert.equal(outcome.splice, 3);
  assert.deepEqual(contents(h.state), ['a', 'B', 'c']);
  assert.equal(h.state.historyRevision, 4);
  h.ctx.fetch = async url => {
    h.calls.push(url);
    return h.calls.length === 2 ? h.reply(h.page(99, 100, 5, 'delta', [msg('gap')]))
      : h.reply(h.page(8, 9, 5, 'reset', [msg('latest')]));
  };
  const reset = await h.api.syncMessages();
  assert.equal(reset.mode, 'reset');
  assert.equal(h.calls[2], '/api/conversations/c%2F1/history');
  assert.equal(h.state.historyStart, 8);
  assert.deepEqual(contents(h.state), ['latest']);
});

test('window replacement during delta request discards that delta and requests the latest page', async () => {
  const h = fixture();
  h.api.adoptHistorySnapshot(h.page(0, 1, 1, 'page', [msg('old')]));
  let resolve;
  h.ctx.fetch = url => {
    h.calls.push(url);
    if (h.calls.length === 1) return new Promise(r => { resolve = r; });
    return Promise.resolve(h.reply(h.page(5, 6, 3, 'page', [msg('latest')])));
  };
  const pending = h.api.syncMessages();
  h.api.adoptHistorySnapshot(h.page(2, 3, 2, 'page', [msg('replacement')]));
  resolve(h.reply(h.page(1, 2, 2, 'delta', [msg('stale')])));
  const outcome = await pending;
  assert.equal(outcome.mode, 'page');
  assert.equal(h.calls[1], '/api/conversations/c%2F1/history');
  assert.deepEqual(contents(h.state), ['latest']);
});

test('navigation during pending sync discards the stale response', async () => {
  const h = fixture();
  h.api.adoptHistorySnapshot(h.page(0, 1, 1, 'page', [msg('old')]));
  let resolve;
  h.ctx.fetch = () => new Promise(r => { resolve = r; });
  const pending = h.api.syncMessages();
  h.state.convId = 'other'; h.state.epoch++;
  h.api.adoptHistorySnapshot(h.page(0, 1, 7, 'page', [msg('other')]));
  resolve(h.reply(h.page(1, 2, 2, 'delta', [msg('stale')])));
  assert.equal(await pending, false);
  assert.deepEqual(contents(h.state), ['other']);
  assert.equal(h.state.historyRevision, 7);
});

test('older history incorporates matching resume entries before building or replaying; a card can end a page', async () => {
  for (const splitPair of [false, true]) {
    const h = fixture();
    h.api.adoptHistorySnapshot(h.page(4, 7, 9, 'page', [splitPair ? tool('older') : msg('recent'),
      subagent('recent'), tool('recent')], { recent: 'token-recent' }));
    const history = [subagent('wrong'), subagent('older')];
    if (!splitPair) history.push(tool('older'));
    const expected = { older: 'token-older', recent: 'token-recent' };
    let checked = 0;
    h.ctx[splitPair ? 'replayHistory' : 'buildReplaySegments'] = () => {
      checked++;
      assert.deepEqual(resumes(h.state), expected);
      return [];
    };
    h.ctx.fetch = async (url) => {
      h.calls.push(url);
      return h.reply(h.page(4 - history.length, 7, 9, 'page', history,
        { older: 'token-older', wrong: 'token-mismatch', absent: 'unrelated' }));
    };
    assert.equal(await h.api.loadOlderHistory(), true);
    assert.deepEqual(h.calls, ['/api/conversations/c%2F1/history?before=4&revision=9']);
    assert.equal(checked, 1);
    assert.deepEqual(resumes(h.state), expected);
  }
});

test('delta keeps untouched resume pairs, invalidates the splice predecessor, and replaces suffix entries', async () => {
  const h = fixture();
  h.api.adoptHistorySnapshot(h.page(5, 11, 9, 'page', [subagent('keep'), tool('keep'),
    subagent('boundary'), tool('boundary'), subagent('replace'), tool('replace')],
    { keep: 'token-keep', boundary: 'token-boundary', replace: 'token-replace' }));
  h.ctx.fetch = async () => h.reply(h.page(11, 11, 9, 'delta', []));
  assert.equal((await h.api.syncMessages()).unchanged, true);
  assert.deepEqual(resumes(h.state), { keep: 'token-keep', boundary: 'token-boundary', replace: 'token-replace' });

  const expected = { keep: 'token-keep', fresh: 'token-fresh' };
  let refreshed;
  h.state.subagentResumeCards = new Map([['keep', { controls: { refresh() { refreshed = resumes(h.state); } } }]]);
  h.ctx.fetch = async () => h.reply(h.page(8, 14, 10, 'delta', [tool('boundary'), subagent('replace'),
    tool('replace'), subagent('fresh'), tool('fresh'), subagent('done', 'token-done', false)],
    { boundary: 'token-boundary', fresh: 'token-fresh', done: 'token-done', absent: 'unrelated' }));
  assert.equal((await h.api.syncMessages()).splice, 8);
  assert.deepEqual(resumes(h.state), expected);
  assert.deepEqual(refreshed, expected);

  h.ctx.fetch = async () => h.reply(h.page(14, 15, 11, 'delta', [msg('append')]));
  assert.equal((await h.api.syncMessages()).splice, 14);
  assert.deepEqual(resumes(h.state), expected);

  h.ctx.fetch = async () => h.reply(h.page(12, 14, 12, 'reset', [subagent('latest'), tool('latest')],
    { latest: 'token-latest' }));
  assert.equal((await h.api.syncMessages()).mode, 'reset');
  assert.deepEqual(resumes(h.state), { latest: 'token-latest' });

  h.api.setHistoryWindow(12, null, null, null, h.state.messages); // unversioned recovery
  assert.deepEqual(resumes(h.state), {});
});
