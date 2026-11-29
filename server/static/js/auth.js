/* Authentication UI/transport. No global fetch replacement, no automatic write retry. */
(function () {
  'use strict';
  const nativeFetch = window.fetch.bind(window), K = window.NyaliAuthKeys;
  const root = document.getElementById('auth-root');
  const panel = document.getElementById('auth-security-panel');
  const badge = document.getElementById('auth-mode-badge');
  let status = null, locked = true, booted = false, everReady = false, purpose = 'login';
  let resolveReady, readyPromise = new Promise(resolve => { resolveReady = resolve; });
  let revision = null, credentials = [], sessions = [], candidate = null, approval = null;
  let busy = false, camera = null, frame = null, cameraDeadline = null, cameraGeneration = 0;
  let lastActivity = 0, activityPending = false, modalPrevious = null;
  let channel = null, checkingStatus = false;
  const controllers = new Set();
  const drafts = new Set(); // callbacks only; never private files/passwords
  let messageBox, gateBody, securityMessage, candidateBox, approvalBox;

  class AuthBlockedError extends Error {
    constructor(message, code) { super(message || '请先完成认证。'); this.name = 'AuthBlockedError'; this.code = code || 'auth_required'; this.status = code === 'auth_config_unavailable' ? 503 : 401; }
  }
  function node(tag, text, className) {
    const e = document.createElement(tag);
    if (text !== undefined && text !== null) e.textContent = String(text);
    if (className) e.className = className;
    return e;
  }
  function append(parent, ...children) { children.forEach(c => parent.appendChild(c)); return parent; }
  function note(text) { return node('p', text, 'auth-note'); }
  function button(label, action, cls) {
    const b = node('button', label, 'auth-button' + (cls ? ' ' + cls : '')); b.type = 'button';
    b.addEventListener('click', () => { if (action === stopCamera) { stopCamera(); return; } void run(b, action); }); return b;
  }
  function input(type, placeholder) {
    const i = node('input'); i.type = type; i.placeholder = placeholder || ''; i.setAttribute('aria-label', placeholder || type);
    if (type === 'password') { i.autocomplete = 'off'; i.maxLength = 1024; }
    return i;
  }
  function field(label, control) { const l = node('label', null, 'auth-field'); return append(l, node('span', label), control); }
  function tell(message, error, target) {
    const box = target || (root.hidden ? securityMessage : messageBox);
    if (box) { box.textContent = message || ''; box.classList.toggle('is-error', !!error); }
  }
  function friendly(error) {
    if (error && error.name === 'NotAllowedError') return 'Passkey 操作已取消、超时或此设备不可用。可重试或使用其他方式。';
    if (error && error.name === 'AbortError') return '操作已中止。';
    return error && error.message || '操作未完成，请重试。';
  }
  async function run(b, action) {
    if (busy) return;
    busy = true; b.disabled = true; tell('正在处理…');
    try { await action(); }
    catch (error) { tell(friendly(error), true); }
    finally { busy = false; if (b.isConnected) b.disabled = false; }
  }
  function emit(name, detail) { window.dispatchEvent(new CustomEvent('nyaliauth:' + name, { detail })); }
  function updateBadge() {
    if (!badge) return;
    badge.textContent = !status ? '认证状态未就绪' : status.mode === 'local' ? '本地模式 · 未启用认证' : locked ? '认证模式 · 已锁定' : '认证模式 · 已登录';
    badge.dataset.mode = status ? status.mode : 'unknown';
    badge.title = status && status.mode === 'local' ? '任何可访问端口的程序都拥有完整 API 权限。禁止穿透或对外暴露；远程访问请启用认证模式。' : '打开登录与安全设置';
  }
  function setAppInert(value) {
    document.querySelectorAll('.app, #sourceDialog, #modelDialog').forEach(e => { e.inert = value; });
  }
  function closeGate() {
    root.hidden = true; setAppInert(false);
    root.querySelectorAll('input[type="password"],input[type="file"]').forEach(e => { e.value = ''; });
    if (modalPrevious && modalPrevious.isConnected) modalPrevious.focus();
  }
  function block(reason, code) {
    const wasLocked = locked;
    locked = true; purpose = 'login';
    controllers.forEach(c => c.abort()); controllers.clear(); stopCamera();
    panel.querySelectorAll('input[type="password"],input[type="file"]').forEach(e => { e.value = ''; });
    drafts.forEach(fn => { try { fn(); } catch (_) { /* draft callbacks are local only */ } });
    if (!wasLocked) {
      readyPromise = new Promise(resolve => { resolveReady = resolve; }); emit('blocked', { code });
      if (channel) channel.postMessage({ type: 'changed' }); // No session token, candidate token or key material.
    }
    updateBadge(); showGate(reason || '登录已失效，请重新认证。后台任务不会因此被取消；不会自动重发消息或工具操作。');
  }
  function allow() {
    const restoring = everReady;
    locked = false; everReady = true; purpose = 'login'; closeGate(); updateBadge();
    resolveReady(status);
    if (restoring) emit('restored', { status });
    if (channel) channel.postMessage({ type: 'changed' });
  }
  async function recheckStatus() {
    if (checkingStatus || !booted || !status) return;
    checkingStatus = true;
    const previous = status && status.session_id;
    try {
      await loadStatus();
      if (!status.authenticated) {
        if (!locked) block('当前浏览器的登录已退出或撤销。');
      } else if (locked) allow();
      else if (status.session_id !== previous) {
        block('其他标签页切换了登录会话，正在只读恢复；不会重发之前的操作。'); allow();
      }
    } catch (error) {
      if (!status || status.mode !== 'local') block(friendly(error));
    } finally { checkingStatus = false; }
  }
  async function parseResponse(response) {
    const data = await response.json().catch(() => ({}));
    if (!response.ok) {
      const error = new Error(data.error || 'HTTP ' + response.status); error.status = response.status; error.code = data.code;
      throw error;
    }
    return data;
  }
  async function loadStatus() {
    const response = await nativeFetch('/api/auth/status', { credentials: 'same-origin', cache: 'no-store' });
    status = await parseResponse(response);
    if (!status.csrf_token || !['local', 'authenticated'].includes(status.mode)) throw new Error('认证状态响应不完整，已阻止业务访问。');
    updateBadge(); return status;
  }
  // Explicit UI auth calls can operate while business access is locked.
  async function api(path, method, data, protectedCall) {
    if (protectedCall && locked) throw new AuthBlockedError();
    if (!status) await loadStatus();
    const options = { method: method || 'GET', credentials: 'same-origin', cache: 'no-store', headers: {} };
    if (options.method !== 'GET') {
      options.headers['Content-Type'] = 'application/json'; options.headers['X-CSRF-Token'] = status.csrf_token;
      options.body = JSON.stringify(data || {});
    }
    const response = await nativeFetch('/api/auth' + path, options);
    try { return await parseResponse(response); }
    catch (error) {
      if ((protectedCall && error.status === 401) || (error.code === 'auth_config_unavailable' && status.mode !== 'local')) block(error.message, error.code);
      if (error.code === 'reauth_required') {
        purpose = 'reauth'; showGate('此操作需要近期认证。请使用当前会话对应的凭据再次证明；认证后请手动重试原操作。');
      }
      if (error.code === 'revision_conflict') {
        const refreshed = await refreshSecurity().then(() => true, () => false);
        error.message = refreshed
          ? '公钥列表已被其他页面或文件编辑更新；已重新读取，原操作未重试。请核对后手动操作。'
          : '公钥列表存在版本冲突，且重新读取失败。原操作未重试；请手动刷新并核对后再操作。';
      }
      throw error;
    }
  }
  function isAPI(url) { return url.origin === location.origin && url.pathname.startsWith('/api/'); }
  async function guardedFetch(resource, init) {
    const isRequest = resource instanceof Request;
    const url = new URL(isRequest ? resource.url : resource, location.href);
    if (!isAPI(url)) return nativeFetch(resource, init);
    if (locked || !status) throw new AuthBlockedError();
    const opts = Object.assign({}, init), method = String(opts.method || (isRequest ? resource.method : 'GET')).toUpperCase();
    const headers = new Headers(opts.headers || (isRequest ? resource.headers : undefined));
    if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) headers.set('X-CSRF-Token', status.csrf_token);
    opts.headers = headers; opts.credentials = 'same-origin'; opts.cache = 'no-store';
    const controller = new AbortController(), external = opts.signal || (isRequest ? resource.signal : null);
    const abort = () => controller.abort();
    if (external) { if (external.aborted) abort(); else external.addEventListener('abort', abort, { once: true }); }
    opts.signal = controller.signal; controllers.add(controller);
    const cleanup = () => { controllers.delete(controller); if (external) external.removeEventListener('abort', abort); };
    let response;
    try {
      response = await nativeFetch(resource, opts);
      if (response.status === 401 || response.status === 503 || response.status === 403) {
        const error = await response.clone().json().catch(() => ({}));
        if (response.status === 401 || (error.code === 'auth_config_unavailable' && status.mode !== 'local')) {
          block(error.error, error.code); throw new AuthBlockedError(error.error, error.code);
        }
      }
      if (!response.ok || !response.body) { cleanup(); return response; }
      const reader = response.body.getReader();
      const body = new ReadableStream({
        async pull(stream) {
          try {
            const result = await reader.read();
            if (result.done) { cleanup(); reader.releaseLock(); stream.close(); }
            else stream.enqueue(result.value);
          } catch (error) { cleanup(); stream.error(error); }
        },
        async cancel(reason) { cleanup(); try { await reader.cancel(reason); } finally { reader.releaseLock(); } }
      });
      return new Response(body, { status: response.status, statusText: response.statusText, headers: response.headers });
    } catch (error) { cleanup(); throw error; }
  }
  async function login(kind, key) {
    if (kind === 'webauthn' && (!status.webauthn_available || !navigator.credentials || !window.PublicKeyCredential)) throw new Error('当前来源或浏览器不支持配置的 Passkey；请使用 HTTPS/正确 RP ID 或其他方式。');
    const request = { type: kind, purpose };
    if (key) request.credential_id = key.id;
    const challenge = await api('/challenge', 'POST', request, purpose === 'reauth');
    let proof;
    if (kind === 'webauthn') {
      const credential = await navigator.credentials.get({ publicKey: K.requestOptions(challenge.publicKey) });
      proof = { response: K.serialize(credential) };
    } else proof = { credential_id: key.id, signature: await K.sign(key, challenge.payload) };
    await api('/verify', 'POST', Object.assign({ challenge_id: challenge.id }, proof), purpose === 'reauth');
    const reauth = purpose === 'reauth';
    await loadStatus();
    if (!status.authenticated) throw new Error('认证响应未建立可用的浏览器会话。请检查 Cookie 设置。');
    if (reauth) { purpose = 'login'; closeGate(); tell('近期认证已完成。原操作没有自动重试，请核对后手动操作。', false, securityMessage); }
    else allow();
  }
  let drawerSeq = 0;
  async function localKeys(select, prefer) {
    const selected = select.value || prefer;
    select.replaceChildren();
    try {
      const keys = await K.browserKeys();
      if (!keys.length) append(select, new Option('此浏览器尚无独立密钥', ''));
      keys.forEach(k => append(select, new Option((k.name || '浏览器密钥') + ' · ' + k.id.slice(-10), k.id)));
      if (keys.some(k => k.id === selected)) select.value = selected;
      return keys;
    } catch (error) { append(select, new Option(friendly(error), '')); return []; }
  }
  // Low-emphasis text action. `sync` actions only toggle local UI and never go through run().
  function link(label, action, sync) {
    const b = node('button', label, 'auth-link'); b.type = 'button';
    b.addEventListener('click', () => { if (sync) action(); else void run(b, action); });
    return b;
  }
  // Row of small corner links; each drawer link opens exactly one pane below the row.
  function corner(items) {
    const wrap = node('div', null, 'auth-corner'), bar = node('div', null, 'auth-corner-bar'), panes = [];
    items.forEach(item => {
      if (item.action) { append(bar, link(item.label, item.action)); return; }
      const pane = node('div', null, 'auth-drawer'); pane.id = 'auth-drawer-' + (++drawerSeq); pane.hidden = !item.open;
      item.build(pane);
      const toggle = node('button', item.label, 'auth-link'); toggle.type = 'button';
      toggle.setAttribute('aria-expanded', String(!!item.open)); toggle.setAttribute('aria-controls', pane.id);
      toggle.addEventListener('click', () => {
        const open = pane.hidden;
        panes.forEach(p => { p.pane.hidden = true; p.toggle.setAttribute('aria-expanded', 'false'); });
        pane.hidden = !open; toggle.setAttribute('aria-expanded', String(open));
      });
      panes.push({ pane, toggle }); append(bar, toggle);
    });
    append(wrap, bar); panes.forEach(p => append(wrap, p.pane));
    return wrap;
  }
  function otherMethods(container, prefer) {
    const a = node('details', null, 'auth-method'); append(a, node('summary', 'A · 本浏览器独立密钥'));
    const select = node('select'); select.setAttribute('aria-label', '本浏览器凭据'); let keys = [];
    localKeys(select, prefer).then(rows => { keys = rows; });
    append(a, select, button('使用选中的浏览器密钥', async () => {
      const key = keys.find(k => k.id === select.value); if (!key) throw new Error('请先创建并登记本浏览器密钥。');
      await login('p256', key);
    }), button('刷新本浏览器密钥', async () => { keys = await localKeys(select); tell('本浏览器密钥列表已更新。'); }),
    note('私钥不可导出，清除站点数据后无法恢复。新挑战签名仅证明持有私钥，不代表指纹或本人在场。'));
    const b = node('details', null, 'auth-method'); append(b, node('summary', 'B · 本地加密私钥文件'));
    const file = input('file', '本地加密私钥文件'); file.accept = '.pem,.key'; const password = input('password', '文件解锁口令');
    append(b, field('加密 PKCS#8 PEM', file), field('口令（仅在本地使用）', password), button('解锁并登录', async () => {
      const selected = file.files[0]; let secret = password.value; password.value = ''; file.value = '';
      try { const key = await K.importFile(selected, secret); secret = ''; await login('p256', key); }
      finally { secret = ''; }
    }), note('文件和口令不上传、不持久保存。仅支持 P-256 / PBES2 / PBKDF2-HMAC-SHA256 / AES-256-CBC。请先核对站点地址；假站点或被替换的脚本仍可能窃取文件，文件登录不具有 Passkey 的抗钓鱼保证。'));
    append(container, a, b);
  }
  function showGate(message) {
    if (root.hidden) modalPrevious = document.activeElement;
    root.hidden = false; setAppInert(true); stopCamera();
    gateBody.replaceChildren();
    const reauth = purpose === 'reauth';
    const currentSession = reauth ? sessions.find(s => s.current) : null;
    const current = currentSession ? credentials.find(c => c.id === currentSession.credential_id) : null;
    const passkeyFirst = !current || current.type === 'webauthn';
    const passkeyReady = !!(status && status.webauthn_available && navigator.credentials && window.PublicKeyCredential);
    append(gateBody, node('p', reauth ? '安全确认' : '会客厅 · 已锁定', 'auth-eyebrow'),
      node('h2', reauth ? '再确认一次是你本人' : '解锁会客厅'),
      note(reauth ? '修改凭据或撤销登录需要 5 分钟内的验证。请使用当前登录所用的凭据。' : '用 Passkey 验证身份：指纹、面容、设备 PIN 或安全密钥都可以。'));
    if (message) append(gateBody, node('p', message, 'auth-notice'));
    const items = [];
    if (status && passkeyFirst) {
      const primary = button(reauth ? '使用 Passkey 验证' : '使用 Passkey 登录', () => login('webauthn'), 'auth-primary auth-passkey');
      if (!passkeyReady) primary.disabled = true;
      append(gateBody, primary);
      if (!passkeyReady) append(gateBody, node('p', '当前地址或浏览器无法使用 Passkey（需要 HTTPS、匹配的站点域名和浏览器支持）。请从下方“其他登录方式”继续。', 'auth-hint'));
    }
    if (status) {
      items.push({ label: reauth ? '其他验证方式' : '其他登录方式', open: !passkeyReady || !passkeyFirst,
        build: pane => otherMethods(pane, current && current.type === 'p256' ? current.id : null) });
      if (!reauth) items.push({ label: '这是新设备？', build: pane => {
        enrollmentControls(pane);
        const output = node('div', null, 'auth-candidate'); output.dataset.candidateOutput = 'true'; append(pane, output); renderCandidate();
      } });
    }
    items.push({ label: '重新读取状态', action: async () => {
      await loadStatus();
      if (status.authenticated && purpose !== 'reauth') allow();
      else { showGate('状态已更新。请继续认证；不会重发之前的操作。'); tell('状态已更新。'); }
    } });
    if (reauth) items.push({ label: '取消，暂不修改', action: () => { purpose = 'login'; closeGate(); } });
    append(gateBody, corner(items));
    requestAnimationFrame(() => { if (!root.hidden) (gateBody.querySelector('button:not(:disabled)') || gateBody.querySelector('button'))?.focus(); });
  }
  function enrollmentControls(container) {
    const name = input('text', '凭据名称，如「随身手机」'); name.maxLength = 80;
    append(container, note('先给凭据起个名字再创建。创建后不会自动获得访问权限，需要已登录的设备批准。'), field('凭据名称', name));
    function label() { const value = name.value.trim(); if (!value) throw new Error('请先填写凭据名称。'); return value; }
    append(container, button('创建 Passkey', async () => {
      const title = label();
      if (!status.webauthn_available || !navigator.credentials || !window.PublicKeyCredential) throw new Error('此来源不支持 Passkey。请检查 HTTPS 与 RP ID。');
      await enroll('webauthn', null, title);
    }, 'auth-primary'));
    const more = node('details', null, 'auth-method'); append(more, node('summary', '更多方式（浏览器密钥 / 私钥文件）'));
    append(more, button('创建 A · 浏览器密钥', async () => { const title = label(); const key = await K.createBrowser(title); await enroll('p256', key, title); }));
    const existing = node('select'); existing.setAttribute('aria-label', '登记已有浏览器密钥'); let rows = [];
    const refresh = async () => { rows = await localKeys(existing); };
    refresh();
    append(more, field('已有浏览器密钥（创建失败后可重新登记）', existing), button('刷新本地密钥', refresh), button('登记选中的 A 密钥', async () => {
      await refresh(); const key = rows.find(k => k.id === existing.value); if (!key) throw new Error('此浏览器没有可用密钥。');
      await enroll('p256', key, label());
    }));
    const create = node('details', null, 'auth-method'); append(create, node('summary', '生成 B · 下载加密私钥'));
    const pass = input('password', '至少 12 字符'), confirm = input('password', '再次输入口令');
    append(create, field('新私钥口令', pass), field('确认口令', confirm), button('生成、下载并登记', async () => {
      const title = label(); let secret = pass.value, second = confirm.value; pass.value = ''; confirm.value = '';
      try {
        if (secret !== second) throw new Error('两次口令不同。'); second = '';
        const result = await K.createFile(secret); secret = '';
        K.download(result.pem, 'nyaliv3-private-encrypted.pem', 'application/x-pem-file');
        result.pem = ''; await enroll('p256', result.key, title);
      } finally { secret = ''; second = ''; }
    }), note('请确认下载成功并妥善备份。若登记中断，可用下方「导入并登记」重新读取下载文件。忘记口令无法恢复。'));
    const importSection = node('details', null, 'auth-method'); append(importSection, node('summary', '导入 B · 已有加密私钥并登记'));
    const file = input('file', '本地加密私钥'); file.accept = '.pem,.key'; const password = input('password', '私钥解锁口令');
    append(importSection, field('文件', file), field('本地解锁口令', password), button('导入并登记公钥', async () => {
      const title = label(), selected = file.files[0]; let secret = password.value; password.value = ''; file.value = '';
      try { const key = await K.importFile(selected, secret); secret = ''; await enroll('p256', key, title); }
      finally { secret = ''; }
    }));
    append(more, create, importSection); append(container, more);
    append(container, node('p', '如果这是第一把凭据，请把下载的公钥登记包交给服务器管理员，用命令行批准。', 'auth-hint'));
  }
  async function enroll(type, key, name) {
    // Never show a previous candidate as the result of a new in-flight ceremony.
    candidate = null; renderCandidate();
    const request = { type, name }; if (key) request.public_key = key.publicKey;
    const created = await api('/enrollments', 'POST', request);
    const proof = { token: created.token };
    if (type === 'webauthn') proof.response = K.serialize(await navigator.credentials.create({ publicKey: K.creationOptions(created.publicKey) }));
    else proof.signature = await K.sign(key, created.payload);
    let result = await api('/enrollments/' + encodeURIComponent(created.id) + '/prove', 'POST', proof);
    if (type === 'webauthn') {
      if (result.status !== 'registered' || !result.publicKey) throw new Error('Passkey 登记未返回持有证明挑战；不会授信。');
      tell('Passkey 已创建。请再验证一次，以证明持有新凭据；完成前不能批准。');
      const assertion = await navigator.credentials.get({ publicKey: K.requestOptions(result.publicKey) });
      result = await api('/enrollments/' + encodeURIComponent(created.id) + '/assert', 'POST', {
        token: created.token, response: K.serialize(assertion)
      });
    }
    candidate = { id: created.id, token: created.token, result };
    renderCandidate(); tell('持有证明完成。请在已登录的设备上核对指纹并批准；批准后不会自动登录。');
  }
  const CANDIDATE_STATUS = { registered: '等待二次验证', proved: '等待批准', approved: '已批准', expired: '已过期' };
  function renderCandidate() {
    const boxes = Array.from(document.querySelectorAll('[data-candidate-output]'));
    boxes.forEach(box => {
      box.replaceChildren(); if (!candidate) return;
      const result = candidate.result;
      append(box, node('h4', '登记请求 · ' + (CANDIDATE_STATUS[result.status] || result.status)));
      if (result.package) {
        append(box, note('指纹（必须经可信渠道核对）'), node('code', result.fingerprint, 'auth-fingerprint'));
        if (result.qr_svg && typeof result.qr_svg === 'string' && result.qr_svg.length < 200000) {
          const img = node('img'); img.alt = '候选配对二维码，仅含站点链接、候选 ID 和指纹'; img.className = 'auth-qr';
          img.src = 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(result.qr_svg); append(box, img);
        }
        if (result.pairing_url) { const link = input('text', '配对链接'); link.readOnly = true; link.value = result.pairing_url; append(box, link); }
        const text = node('textarea'); text.readOnly = true; text.value = JSON.stringify(result.package, null, 2); text.rows = 5;
        text.setAttribute('aria-label', '仅含公钥的登记包'); append(box, text);
        append(box, button('下载公钥登记包', () => K.download(JSON.stringify(result.package, null, 2), 'nyaliv3-public-enrollment.json')));
      }
      append(box, button('检查批准状态（不会自动登录）', async () => {
        candidate.result = await api('/enrollments/' + encodeURIComponent(candidate.id) + '/status', 'POST', { token: candidate.token });
        renderCandidate(); tell(candidate.result.status === 'approved' ? '已批准。请手动选择对应方式登录。' : '当前状态：' + (CANDIDATE_STATUS[candidate.result.status] || candidate.result.status));
      }));
      if (!locked && result.package && result.status === 'proved') append(box, button('在本机打开审批', () => inspectPackage(JSON.stringify(result.package))));
    });
  }
  async function refreshSecurity() {
    if (locked) throw new AuthBlockedError();
    try {
      const [keys, active] = await Promise.all([api('/credentials', 'GET', null, true), api('/sessions', 'GET', null, true)]);
      revision = keys.revision; credentials = keys.credentials || []; sessions = active.sessions || [];
      renderSecurityLists();
    } catch (error) { tell(friendly(error), true, securityMessage); throw error; }
  }
  function date(value) { return value ? new Date(value * 1000).toLocaleString() : '—'; }
  function ago(value) {
    if (!value) return '—';
    const s = Math.max(0, Math.floor(Date.now() / 1000 - value));
    if (s < 60) return '刚刚';
    if (s < 3600) return Math.floor(s / 60) + ' 分钟前';
    if (s < 86400) return Math.floor(s / 3600) + ' 小时前';
    return Math.floor(s / 86400) + ' 天前';
  }
  function renderSecurityLists() {
    const keyList = panel.querySelector('[data-credential-list]'), sessionList = panel.querySelector('[data-session-list]');
    const localMode = status.mode === 'local';
    keyList.replaceChildren(); sessionList.replaceChildren();
    panel.querySelector('[data-auth-revision]').textContent = revision ? 'revision · ' + revision : '尚未读取';
    panel.querySelector('[data-auth-local]').hidden = !localMode;
    panel.querySelector('[data-auth-summary]').textContent = localMode ? '本地模式 · ' + credentials.length + ' 个凭据'
      : credentials.length + ' 个凭据 · ' + sessions.length + ' 个登录会话';
    if (!credentials.length) append(keyList, node('p', '还没有登录凭据。在下方创建第一把，再由服务器管理员批准。', 'auth-empty'));
    credentials.forEach(c => {
      const card = node('article', null, 'auth-record skill-item'), head = node('div', null, 'auth-record-head');
      const title = node('strong', c.name, 'auth-record-name');
      append(head, title, node('span', c.type === 'webauthn' ? 'Passkey' : '浏览器 / 文件密钥', 'auth-chip'));
      const used = sessions.some(s => s.credential_id === c.id);
      const meta = node('p', '添加于 ' + date(c.created_at) + (used ? ' · 正在使用' : ''), 'auth-record-meta');
      const more = node('details', null, 'auth-more'); append(more, node('summary', '查看完整标识'),
        node('code', c.id, 'auth-fingerprint'), node('code', c.fingerprint || '', 'auth-fingerprint'));
      const editor = node('div', null, 'auth-rename'); editor.hidden = true;
      const name = input('text', '凭据名称'); name.value = c.name; name.maxLength = 80;
      append(editor, name, button('保存名称', async () => {
        await api('/credentials/' + encodeURIComponent(c.id), 'PATCH', { expected_revision: revision, name: name.value.trim() }, true);
        await refreshSecurity(); tell('名称已保存。', false, securityMessage);
      }, 'auth-primary'), link('取消', () => { name.value = c.name; editor.hidden = true; }, true));
      const actions = node('div', null, 'auth-actions auth-actions-end');
      const rename = node('button', '重命名', 'auth-button'); rename.type = 'button';
      rename.addEventListener('click', () => { editor.hidden = !editor.hidden; if (!editor.hidden) name.focus(); });
      const remove = button('撤销此凭据', async () => {
        if (!window.confirm('撤销「' + c.name + '」？它建立的全部会话将失效；同步 Passkey 的所有副本都会受影响。')) return;
        await api('/credentials/' + encodeURIComponent(c.id), 'DELETE', { expected_revision: revision }, true);
        await loadStatus(); if (!status.authenticated) { block('当前会话凭据已撤销。'); return; }
        await refreshSecurity(); tell('凭据已撤销。', false, securityMessage);
      }, 'auth-danger');
      if (credentials.length < 2) { remove.disabled = true; remove.title = '至少保留一个凭据，否则会被锁在实例之外。'; }
      append(actions, rename, remove);
      append(card, head, meta, more, editor, actions); append(keyList, card);
    });
    if (!sessions.length) append(sessionList, node('p', localMode ? '本地免认证模式不创建登录会话。' : '目前没有登录中的设备。', 'auth-empty'));
    sessions.forEach(s => {
      const card = node('article', null, 'auth-record skill-item'), head = node('div', null, 'auth-record-head');
      append(head, node('strong', s.credential_name || s.credential_id, 'auth-record-name'));
      if (s.current) append(head, node('span', '当前设备', 'auth-chip auth-chip-on'));
      const meta = node('p', '登录于 ' + date(s.created_at) + ' · 最近活动 ' + ago(s.last_active_at) + ' · 最迟 ' + date(s.expires_at) + ' 到期', 'auth-record-meta');
      const actions = node('div', null, 'auth-actions auth-actions-end');
      append(actions, button(s.current ? '退出当前设备' : '撤销此会话', async () => {
        if (!window.confirm(s.current ? '退出当前设备？凭据仍可重新登录。' : '只撤销此会话？凭据仍可重新登录。')) return;
        await api('/sessions/' + encodeURIComponent(s.id), 'DELETE', {}, true);
        if (s.current) { block('当前会话已主动撤销。'); return; }
        await refreshSecurity(); tell('会话已撤销。', false, securityMessage);
      }, 'auth-danger'));
      append(card, head, meta, actions); append(sessionList, card);
    });
  }
  async function inspectPackage(text) {
    if (typeof text !== 'string' || text.length > 65536) throw new Error('登记包或配对链接过大。');
    let id, expected;
    if (text.trim().startsWith('{')) {
      const value = JSON.parse(text); if (!value || typeof value !== 'object' || Array.isArray(value) || value.version !== 1) throw new Error('登记包版本不支持。');
      id = value.enrollment_id; expected = value.fingerprint;
    } else {
      const url = new URL(text.trim());
      if (url.origin !== location.origin || url.pathname !== '/' || url.search || url.username || url.password) throw new Error('配对二维码必须属于当前站点的根路径。');
      const params = new URLSearchParams(url.hash.slice(1));
      if (params.getAll('enroll').length !== 1 || params.getAll('fingerprint').length !== 1 || Array.from(params.keys()).some(k => k !== 'enroll' && k !== 'fingerprint')) throw new Error('配对链接字段不符合 v1 契约。');
      id = params.get('enroll'); expected = params.get('fingerprint');
    }
    if (typeof id !== 'string' || !/^[A-Za-z0-9_-]{1,128}$/.test(id) || typeof expected !== 'string' || expected.length < 16 || expected.length > 256) throw new Error('登记 ID 或指纹无效。');
    if (locked) throw new Error('请先登录受信会话，再打开配对链接或导入登记包。');
    const result = await api('/enrollments/' + encodeURIComponent(id), 'GET', null, true);
    if (result.status !== 'proved' || !result.package) throw new Error('候选尚未完成证明、已批准或已过期。');
    if (result.fingerprint !== expected) throw new Error('指纹不匹配，拒绝审批。请经可信渠道重新核对。');
    approval = { id, result }; stopCamera(); renderApproval();
    tell('已从服务器读取候选。请独立核对指纹后勾选批准。', false, securityMessage);
  }
  function renderApproval() {
    approvalBox.replaceChildren(); if (!approval) return;
    const c = approval.result.package.credential, name = input('text', '凭据名称'); name.value = c.name; name.maxLength = 80;
    append(approvalBox, node('h4', '待批准 · ' + (c.type === 'webauthn' ? 'Passkey' : '浏览器 / 文件密钥')),
      note('请在新设备上核对下面的指纹是否完全一致，再批准。'), field('批准后的名称', name),
      node('code', approval.result.fingerprint, 'auth-fingerprint'), node('code', c.id, 'auth-fingerprint'));
    const checked = input('checkbox', '已通过可信渠道核对指纹'); checked.checked = false;
    const label = node('label', null, 'auth-check'); append(label, checked, node('span', '我已通过可信渠道核对候选名称、完整指纹及此站点地址'));
    const approve = button('批准此公钥', async () => {
      if (!checked.checked) throw new Error('请先核对完整指纹。');
      if (!revision) await refreshSecurity();
      const approvedId = approval.id;
      await api('/credentials', 'POST', { expected_revision: revision, enrollment_id: approvedId, name: name.value.trim() }, true);
      if (candidate && candidate.id === approvedId) { candidate.result.status = 'approved'; renderCandidate(); }
      approval = null; renderApproval(); await refreshSecurity(); tell('凭据已批准。新设备仍需手动登录。', false, securityMessage);
    }, 'auth-primary'); approve.disabled = true;
    checked.addEventListener('change', () => { approve.disabled = !checked.checked; });
    const decide = node('div', null, 'auth-actions');
    append(decide, approve, link('放弃此审批', () => { approval = null; renderApproval(); }, true));
    append(approvalBox, label, decide);
  }
  async function decodeCanvas(canvas) {
    if (typeof window.jsQR !== 'function') throw new Error('本地 jsQR 未加载；请改用粘贴链接 / 登记包。');
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    const data = ctx.getImageData(0, 0, canvas.width, canvas.height);
    const result = window.jsQR(data.data, canvas.width, canvas.height, { inversionAttempts: 'attemptBoth' });
    return result ? result.data : null;
  }
  function stopCamera() {
    cameraGeneration++;
    if (frame) cancelAnimationFrame(frame); frame = null;
    if (cameraDeadline) clearTimeout(cameraDeadline); cameraDeadline = null;
    if (camera) camera.getTracks().forEach(t => t.stop()); camera = null;
    const video = panel && panel.querySelector('video'); if (video) { video.pause(); video.srcObject = null; if (!video.hidden) video.hidden = true; }
  }
  async function startCamera(video) {
    stopCamera();
    if (locked) throw new AuthBlockedError();
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw new Error('此浏览器不支持安全摄像头访问。请使用图片或粘贴登记包。');
    if (typeof window.jsQR !== 'function') throw new Error('本地 jsQR 未加载，请使用粘贴登记包。');
    const generation = cameraGeneration;
    const stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' }, width: { ideal: 960 } }, audio: false });
    if (generation !== cameraGeneration || locked || panel.hidden || document.hidden) { stream.getTracks().forEach(t => t.stop()); return; }
    camera = stream; video.srcObject = stream; video.hidden = false; await video.play();
    if (generation !== cameraGeneration || !camera || locked || panel.hidden || document.hidden) { stream.getTracks().forEach(t => t.stop()); return; }
    const canvas = node('canvas'); let last = 0;
    cameraDeadline = setTimeout(() => { stopCamera(); tell('扫码已在 2 分钟后自动停止。可手动再次开启。', false, securityMessage); }, 120000);
    const tick = async now => {
      if (generation !== cameraGeneration || !camera) return;
      if (now - last > 250 && video.readyState >= 2) {
        last = now;
        const ratio = Math.min(1, 960 / Math.max(video.videoWidth, video.videoHeight));
        canvas.width = Math.max(1, Math.round(video.videoWidth * ratio)); canvas.height = Math.max(1, Math.round(video.videoHeight * ratio));
        canvas.getContext('2d').drawImage(video, 0, 0, canvas.width, canvas.height);
        try {
          const text = await decodeCanvas(canvas);
          if (text) { stopCamera(); await inspectPackage(text); return; }
        } catch (error) { stopCamera(); tell(friendly(error), true, securityMessage); return; }
      }
      frame = requestAnimationFrame(tick);
    };
    frame = requestAnimationFrame(tick);
  }
  async function scanImage(file) {
    if (!file || file.size > 10 * 1024 * 1024 || !['image/png', 'image/jpeg', 'image/webp'].includes(file.type)) throw new Error('请选择不超过 10 MiB 的 PNG/JPEG/WebP 二维码图片。');
    const url = URL.createObjectURL(file), image = new Image();
    try {
      image.src = url; await image.decode();
      if (!image.naturalWidth || image.naturalWidth * image.naturalHeight > 50000000) throw new Error('图片尺寸过大。');
      const ratio = Math.min(1, 1600 / Math.max(image.naturalWidth, image.naturalHeight)), canvas = node('canvas');
      canvas.width = Math.max(1, Math.round(image.naturalWidth * ratio)); canvas.height = Math.max(1, Math.round(image.naturalHeight * ratio));
      canvas.getContext('2d').drawImage(image, 0, 0, canvas.width, canvas.height);
      const text = await decodeCanvas(canvas); if (!text) throw new Error('未识别到二维码。可粘贴配对链接或登记包。');
      await inspectPackage(text);
    } finally { URL.revokeObjectURL(url); image.src = ''; }
  }
  function section(title, hint) {
    const s = node('section', null, 'auth-section'), h = node('div', null, 'auth-section-head');
    append(h, node('h5', title)); if (hint) append(h, node('p', hint));
    s.appendChild(h); return s;
  }
  function buildSecurity() {
    panel.replaceChildren();
    const head = node('header', null, 'skill-settings-head'), intro = node('div');
    const summary = node('span', '尚未读取'); summary.dataset.authSummary = 'true';
    append(intro, node('h4', '登录与安全'), node('p', '管理哪些设备和凭据可以进入这个实例。撤销后立即生效，后台任务不会被取消。'));
    append(head, intro, summary);
    securityMessage = node('p', '', 'auth-message'); securityMessage.setAttribute('role', 'status'); securityMessage.setAttribute('aria-live', 'polite');
    const callout = node('div', '本地模式不需要登录，也不会创建登录会话。你仍可以先为将来的认证模式准备凭据。', 'auth-callout');
    callout.dataset.authLocal = 'true'; callout.hidden = true;

    // 1 · Credentials: what can sign in.
    const keys = section('登录凭据', '任意一个凭据都能登录。建议至少保留两个，避免丢失设备后被锁在外面。');
    const keyList = node('div', null, 'auth-records'); keyList.dataset.credentialList = 'true';
    const create = node('details', null, 'auth-method'); append(create, node('summary', '在这台设备上创建新凭据')); enrollmentControls(create);
    candidateBox = node('div', null, 'auth-candidate'); candidateBox.dataset.candidateOutput = 'true';
    const add = node('button', '添加新凭据', 'auth-button auth-primary'); add.type = 'button';
    add.addEventListener('click', () => {
      create.open = true; create.scrollIntoView({ block: 'nearest', behavior: 'auto' });
      create.querySelector('input[type="text"]')?.focus();
    });
    keys.querySelector('.auth-section-head').appendChild(add);
    append(keys, keyList, create, candidateBox);

    // 2 · Approve another device.
    const pair = section('批准其他设备', '新设备在登录页选「这是新设备？」创建请求后，在这里核对指纹并批准。');
    const scan = node('details', null, 'auth-method'); append(scan, node('summary', '批准其他设备 · 扫码 / 图片 / 登记包'));
    const text = node('textarea'); text.rows = 4; text.maxLength = 65536; text.placeholder = '粘贴配对链接或仅含公钥的 JSON 登记包'; text.setAttribute('aria-label', text.placeholder);
    append(scan, text, button('读取并核对候选', () => inspectPackage(text.value)));
    const json = input('file', '导入公钥登记包'); json.accept = '.json,application/json';
    json.addEventListener('change', async () => { const f = json.files[0]; json.value = ''; try { if (!f || f.size > 65536) throw new Error('请选择不超过 64 KiB 的 JSON 公钥登记包。'); await inspectPackage(await f.text()); } catch (error) { tell(friendly(error), true, securityMessage); } });
    const image = input('file', '本地识别二维码图片'); image.accept = 'image/png,image/jpeg,image/webp';
    image.addEventListener('change', async () => { const f = image.files[0]; image.value = ''; try { await scanImage(f); } catch (error) { tell(friendly(error), true, securityMessage); } });
    const video = node('video'); video.muted = true; video.playsInline = true; video.hidden = true; video.className = 'auth-camera';
    append(scan, field('公钥登记包文件（不是私钥）', json), field('二维码图片（仅本地识别）', image),
      button('手动开启摄像头扫码', async () => { try { await startCamera(video); } catch (error) { stopCamera(); throw error; } }), button('停止摄像头', stopCamera), video,
      note('摄像头仅在点击后开启；停止、切换面板、锁定、后台或离开页面时释放轨道。无需上传图片。'));
    scan.addEventListener('toggle', () => { if (!scan.open) stopCamera(); });
    approvalBox = node('div', null, 'auth-candidate'); append(pair, scan, approvalBox);

    // 3 · Active sessions.
    const live = section('已登录的设备', '每次登录会产生一个会话，最长 30 天，7 天无操作自动失效。');
    const sessionList = node('div', null, 'auth-records'); sessionList.dataset.sessionList = 'true'; append(live, sessionList);

    // 4 · This session + advanced.
    const account = section('当前会话');
    const actions = node('div', null, 'auth-actions');
    append(actions, button('重新认证（5 分钟有效）', () => {
      if (status.mode === 'local') return tell('本地免认证模式无需近期认证。', false, securityMessage);
      purpose = 'reauth'; const current = sessions.find(s => s.current);
      showGate('请使用当前会话的同一凭据：' + (current ? current.credential_name : '当前登录凭据') + '。认证后请手动重试原操作。');
    }), button('退出当前登录', async () => {
      if (status.mode === 'local') return tell('本地模式没有登录会话；退出不会启用认证。', false, securityMessage);
      await api('/logout', 'POST', {}, true); block('已退出登录。后台任务不会被取消。');
    }, 'auth-danger'), button('刷新安全信息', async () => { await refreshSecurity(); tell('已读取最新安全信息。', false, securityMessage); }));
    append(account, actions);
    const advanced = node('details', null, 'auth-method auth-advanced'); append(advanced, node('summary', '高级 · 技术信息与本地密钥'));
    const revisionText = node('code', '尚未读取', 'auth-fingerprint'); revisionText.dataset.authRevision = 'true';
    const local = node('div', null, 'auth-local-keys'); append(local, node('p', '仅删除此浏览器保存的 A 密钥（不撤销服务器信任）', 'auth-note'));
    const localSelect = node('select'); localSelect.setAttribute('aria-label', '本地密钥'); localKeys(localSelect);
    append(local, localSelect, button('刷新本地列表', () => localKeys(localSelect)), button('永久删除选中的本地私钥', async () => {
      if (!localSelect.value) throw new Error('没有选中本地密钥。');
      if (!window.confirm('此私钥不可恢复。此操作不撤销服务器公钥或现有会话。确认删除本地私钥？')) return;
      await K.removeBrowser(localSelect.value); await localKeys(localSelect); tell('本地私钥已删除。服务器信任列表未改动。', false, securityMessage);
    }, 'auth-danger'));
    append(advanced, node('p', '凭据列表版本（用于并发修改保护）', 'auth-note'), revisionText, local);
    append(account, advanced);

    append(panel, head, securityMessage, callout, keys, pair, live, account);
    renderCandidate();
  }
  function openSecurity() {
    if (locked) { showGate('请先登录后管理安全设置。'); return; }
    emit('open-security');
    refreshSecurity().catch(error => tell(friendly(error), true, securityMessage));
  }
  function activity(event) {
    if (!event.isTrusted || document.hidden || locked || !status || status.mode === 'local' || activityPending || Date.now() - lastActivity < 60000) return;
    lastActivity = Date.now(); activityPending = true;
    // Foreground gestures only. No intervals and no synthetic user presence claim.
    api('/activity', 'POST', {}, true).catch(() => {}).finally(() => { activityPending = false; });
  }
  async function boot() {
    if (booted) return; booted = true;
    if (!root || !panel || !K) throw new Error('认证组件缺失，业务访问保持锁定。');
    const dialog = node('section', null, 'auth-gate-card'); dialog.setAttribute('role', 'dialog'); dialog.setAttribute('aria-modal', 'true'); dialog.setAttribute('aria-label', '登录认证'); dialog.tabIndex = -1;
    gateBody = node('div'); messageBox = node('p', '', 'auth-message'); messageBox.setAttribute('role', 'status'); messageBox.setAttribute('aria-live', 'polite');
    append(dialog, gateBody, messageBox); root.replaceChildren(dialog); buildSecurity();
    root.addEventListener('keydown', event => {
      if (event.key === 'Escape' && purpose === 'reauth') { event.preventDefault(); purpose = 'login'; closeGate(); }
      if (event.key === 'Tab') {
        const list = Array.from(root.querySelectorAll('button,input,textarea,select,summary')).filter(e => !e.disabled && e.getClientRects().length);
        if (!list.length) return;
        if (event.shiftKey && document.activeElement === list[0]) { event.preventDefault(); list[list.length - 1].focus(); }
        else if (!event.shiftKey && document.activeElement === list[list.length - 1]) { event.preventDefault(); list[0].focus(); }
      }
    });
    if (badge) badge.addEventListener('click', openSecurity);
    const settingsDialog = document.getElementById('sourceDialog');
    const visibilityObserver = new MutationObserver(() => { if (panel.hidden || (settingsDialog && settingsDialog.hidden)) stopCamera(); });
    // Observe only the two visibility owners, not video.hidden (avoids self-triggering loops).
    visibilityObserver.observe(panel, { attributes: true, attributeFilter: ['hidden'] });
    if (settingsDialog) visibilityObserver.observe(settingsDialog, { attributes: true, attributeFilter: ['hidden'] });
    try {
      if (typeof BroadcastChannel === 'function') {
        channel = new BroadcastChannel('nyaliv3-auth-state');
        channel.addEventListener('message', event => { if (event.data && event.data.type === 'changed') void recheckStatus(); });
      }
    } catch (_) { channel = null; } // Focus/status checks remain available in restricted browsers.
    document.addEventListener('visibilitychange', () => { if (document.hidden) stopCamera(); else void recheckStatus(); });
    window.addEventListener('focus', () => { void recheckStatus(); });
    window.addEventListener('pagehide', stopCamera);
    document.addEventListener('pointerdown', activity, { passive: true }); document.addEventListener('keydown', activity, { passive: true });
    try { await loadStatus(); if (status.authenticated) allow(); else showGate(); }
    catch (error) { showGate('认证服务未就绪，已阻止业务访问。'); tell(friendly(error), true); }
    const fragment = new URLSearchParams(location.hash.slice(1));
    if (fragment.has('enroll')) {
      const pairing = location.href;
      readyPromise.then(async () => { openSecurity(); try { await inspectPackage(pairing); } catch (error) { tell(friendly(error), true, securityMessage); } });
    }
  }
  window.NyaliAuth = Object.freeze({
    ready() { boot().catch(error => { if (root) { root.hidden = false; root.textContent = friendly(error); } }); return readyPromise; },
    fetch: guardedFetch, blocked: () => locked, openSecurity,
    handleStreamEvent(item) { if (!item || item.type !== 'auth_required') return false; block(item.content, item.code); return true; },
    refreshSecurity, stopCamera,
    onPreserveDraft(callback) { if (typeof callback === 'function') drafts.add(callback); return () => drafts.delete(callback); },
    isAuthError(error) { return locked || (error && (error.name === 'AuthBlockedError' || error.status === 401)); }
  });
})();
