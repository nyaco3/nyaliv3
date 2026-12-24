// Offline smoke test: run the actual role settings code with a minimal DOM and mock transport.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const app = fs.readFileSync(require.resolve('../server/static/js/app.js'), 'utf8');
const code = app.slice(app.indexOf('const ROLE_PROMPT_FIELDS'), app.indexOf('/* ---------- 权限管理：工具授权'));

test('role cards: capability, preview, cancel, import once and binary export', async () => {
  let download, blob, enabled;
  const calls = [];
  const role = { key: 'a/b', display_name: '<img src=x>', tools: ['shell'], flags: {enable_browser: false} };
  const fields = ['self_identity', 'capability', 'behavior', 'chat_rules', 'boundaries', 'output_format'];
  for (const key of fields) role[key] = 'text:' + key;
  const roles = [role];
  const card = 'AP+A';
  function el(tag, cls, textContent) {
    return { tag, textContent, children: [], dataset: {}, style: {}, classList: {toggle() {}},
      append(...nodes) { this.children.push(...nodes); }, appendChild(n) { this.append(n); },
      replaceChildren(...nodes) { this.children = nodes; }, after() {}, focus() {}, setCustomValidity() {}, setAttribute() {},
      querySelector() { return null; }, querySelectorAll() { return []; }, addEventListener(k, fn) { this[k] = fn; },
      click() { if (tag === 'a') download = this.download; },
    };
  }
  const env = { el, $: el, Blob, atob, setTimeout() {}, state: {convId: 1}, announce() {}, renderAgentRail() {},
    URL: {createObjectURL(b) { blob = b; return 'blob:test'; }},
    FileReader: class { readAsDataURL() { this.result = 'data:application/octet-stream;base64,' + card; this.onload(); } },
    async sourceRequest(url, opts) {
      calls.push([url, opts]);
      if (url === '/api/settings/roles') return {roles, cards_enabled: enabled, tools: [], default_flags: role.flags};
      if (url === '/api/roles') return {roles: {}};
      if (url.endsWith('/preview')) return {role};
      if (url.endsWith('/import')) { roles.push({...role, key: 'fresh'}); return {key: 'fresh'}; }
      if (url === '/api/settings/roles/a%2Fb/export') return {card};
      throw Error(url);
    },
  };
  const ui = vm.runInNewContext(code + `\n({loadRoleCatalog, cardOpen, cardFile, cardConfirm, cardCancel,
    cardPanel, cardContent, cardExport, rolesUI, startRoleCreate})`, env);
  for (enabled of [undefined, false, 'true', true]) {
    await ui.loadRoleCatalog();
    assert.equal(ui.cardOpen.hidden, enabled !== true);
    assert.equal(ui.cardExport.hidden, enabled !== true);
  }
  await ui.cardExport.click();
  assert.equal(download, 'a_b.nyrole');
  assert.deepEqual([...new Uint8Array(await blob.arrayBuffer())], [0,255,128]);
  ui.startRoleCreate();
  assert.equal(ui.cardExport.hidden, true);
  ui.rolesUI.displayName.value = 'draft';
  ui.cardFile.files = [{name: 'a.nyrole', size: 1048577}];
  await ui.cardFile.change();
  assert.equal(calls.filter(([url]) => url.endsWith('/preview')).length, 0);
  ui.cardFile.files[0].size = 3;
  await ui.cardFile.change();
  assert.equal(ui.cardPanel.hidden, false);
  const values = ui.cardContent.children.slice(2).map(n => n.children[1].textContent);
  assert.deepEqual(values.slice(-6), fields.map(k => role[k]));
  assert.equal(values[0], role.display_name);
  assert.match(values[2], /shell/);
  assert.match(values[3], /enable_browser.*关/);
  ui.cardCancel.click();
  await ui.cardConfirm.click();
  assert.equal(ui.rolesUI.displayName.value, 'draft');
  await ui.cardFile.change();
  await Promise.all([ui.cardConfirm.click(), ui.cardConfirm.click()]);
  const posts = calls.filter(([,opts]) => opts);
  assert.deepEqual(posts.map(([url]) => url), ['preview','preview','import'].map(a => '/api/settings/role-cards/' + a));
  for (const [,opts] of posts) {
    assert.equal(opts.method, 'POST');
    assert.deepEqual(JSON.parse(opts.body), {card});
  }
  assert.equal(ui.rolesUI.keyBadge.textContent, 'fresh');
  assert.equal(ui.cardPanel.hidden, true);
});
