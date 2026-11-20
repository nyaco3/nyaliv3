/* Client-only credential operations. No private material leaves this module's callers. */
(function () {
  'use strict';
  const enc = new TextEncoder();
  const P256 = { name: 'ECDSA', namedCurve: 'P-256' };
  const MIN_ITER = 100000, MAX_ITER = 2000000, WRITE_ITER = 600000, MAX_FILE = 65536;
  const OID = {
    pbes2: '2a864886f70d01050d', pbkdf2: '2a864886f70d01050c',
    sha256: '2a864886f70d0209', aes256cbc: '60864801650304012a',
    ec: '2a8648ce3d0201', p256: '2a8648ce3d030107'
  };
  function cryptoAPI() {
    if (!window.isSecureContext || !window.crypto || !crypto.subtle) {
      throw new Error('此功能需要安全上下文：HTTPS 或受支持的本机回环地址。');
    }
    return crypto.subtle;
  }
  function bytes(value) { return value instanceof Uint8Array ? value : new Uint8Array(value); }
  function b64(value) {
    const a = bytes(value); let s = '';
    for (let i = 0; i < a.length; i++) s += String.fromCharCode(a[i]);
    return btoa(s).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
  }
  function unb64(s) {
    if (typeof s !== 'string' || !/^[A-Za-z0-9_-]+$/.test(s) || s.length > 90000 || s.length % 4 === 1) throw new Error('无效的 base64url 数据。');
    const raw = atob(s.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - s.length % 4) % 4));
    const result = Uint8Array.from(raw, c => c.charCodeAt(0));
    if (b64(result) !== s) throw new Error('非规范的 base64url 数据。');
    return result;
  }
  function concat(parts) {
    const n = parts.reduce((sum, p) => sum + p.length, 0);
    if (n > MAX_FILE) throw new Error('密钥数据过大。');
    const out = new Uint8Array(n); let offset = 0;
    parts.forEach(p => { out.set(p, offset); offset += p.length; });
    return out;
  }
  function hex(a) { return Array.from(a, n => n.toString(16).padStart(2, '0')).join(''); }
  function fromHex(s) { return Uint8Array.from(s.match(/../g), n => parseInt(n, 16)); }
  function der(tag, body) {
    let len = body.length, length;
    if (len < 128) length = Uint8Array.of(len);
    else if (len < 256) length = Uint8Array.of(129, len);
    else length = Uint8Array.of(130, len >>> 8, len & 255);
    return concat([Uint8Array.of(tag), length, body]);
  }
  const seq = (...parts) => der(48, concat(parts));
  const oid = key => der(6, fromHex(OID[key]));
  const octet = a => der(4, a);
  function integer(n) {
    const a = [];
    do { a.unshift(n & 255); n = Math.floor(n / 256); } while (n);
    if (a[0] & 128) a.unshift(0);
    return der(2, Uint8Array.from(a));
  }
  // Deliberately small DER reader: definite/minimal lengths only, bounded nesting by callers.
  class DER {
    constructor(a) { this.a = a; this.i = 0; }
    read(tag) {
      if (this.i + 2 > this.a.length || this.a[this.i++] !== tag) throw new Error('不支持的 DER 结构。');
      let n = this.a[this.i++];
      if (n & 128) {
        const count = n & 127;
        if (!count || count > 2 || this.i + count > this.a.length || this.a[this.i] === 0) throw new Error('无效的 DER 长度。');
        n = 0;
        for (let j = 0; j < count; j++) n = n * 256 + this.a[this.i++];
        if (n < 128 || (count === 2 && n < 256)) throw new Error('非最短 DER 长度。');
      }
      if (n > MAX_FILE || this.i + n > this.a.length) throw new Error('DER 数据截断。');
      const result = this.a.subarray(this.i, this.i + n); this.i += n; return result;
    }
    sequence() { return new DER(this.read(48)); }
    number() {
      const a = this.read(2);
      if (!a.length || a.length > 4 || (a[0] & 128) || (a.length > 1 && a[0] === 0 && !(a[1] & 128))) throw new Error('无效的 DER 整数。');
      return a.reduce((n, b) => n * 256 + b, 0);
    }
    oid(key) { if (hex(this.read(6)) !== OID[key]) throw new Error('不支持的私钥算法或加密参数。'); }
    done() { if (this.i !== this.a.length) throw new Error('DER 存在多余字段。'); }
    remaining() { return this.i < this.a.length; }
  }
  function parseEnvelope(a) {
    const root = new DER(a), top = root.sequence(); root.done();
    const algorithm = top.sequence(); algorithm.oid('pbes2');
    const params = algorithm.sequence(); algorithm.done();
    const kdf = params.sequence(); kdf.oid('pbkdf2');
    const kp = kdf.sequence(); kdf.done();
    const salt = kp.read(4);
    if (salt.length < 16 || salt.length > 64) throw new Error('PBKDF2 salt 长度必须为 16–64 字节。');
    const iterations = kp.number();
    if (iterations < MIN_ITER || iterations > MAX_ITER) throw new Error('PBKDF2 迭代次数必须在 100000–2000000 之间。');
    if (kp.a[kp.i] === 2 && kp.number() !== 32) throw new Error('仅支持 32 字节派生密钥。');
    const prf = kp.sequence(); prf.oid('sha256');
    if (prf.remaining()) { if (prf.read(5).length) throw new Error('无效的 PRF 参数。'); }
    prf.done(); kp.done();
    const cipher = params.sequence(); cipher.oid('aes256cbc'); const iv = cipher.read(4);
    cipher.done(); params.done();
    if (iv.length !== 16) throw new Error('AES-CBC IV 必须为 16 字节。');
    const ciphertext = top.read(4); top.done();
    if (ciphertext.length < 16 || ciphertext.length > 16384 || ciphertext.length % 16) throw new Error('无效的加密私钥长度。');
    return { salt, iterations, iv, ciphertext };
  }
  function validatePKCS8(a) {
    const root = new DER(a), top = root.sequence(); root.done();
    if (top.number() !== 0) throw new Error('仅支持 PKCS#8 v1。');
    const algorithm = top.sequence(); algorithm.oid('ec'); algorithm.oid('p256'); algorithm.done();
    const raw = top.read(4); top.done();
    const ecroot = new DER(raw), ec = ecroot.sequence(); ecroot.done();
    if (ec.number() !== 1 || ec.read(4).length !== 32) throw new Error('仅支持 P-256 私钥。');
    if (ec.a[ec.i] === 160) { const curve = new DER(ec.read(160)); curve.oid('p256'); curve.done(); }
    if (ec.a[ec.i] === 161) {
      const pub = new DER(ec.read(161)), point = pub.read(3); pub.done();
      if (point.length !== 66 || point[0] !== 0 || point[1] !== 4) throw new Error('无效的 EC 公钥。');
    }
    ec.done();
  }
  async function aesKey(password, salt, iterations, usages) {
    if (typeof password !== 'string' || password.length > 1024 || password.length < 1) throw new Error('请输入有效的私钥口令（最多 1024 字符）。');
    const input = enc.encode(password);
    try {
      const base = await cryptoAPI().importKey('raw', input, 'PBKDF2', false, ['deriveKey']);
      return await cryptoAPI().deriveKey({ name: 'PBKDF2', hash: 'SHA-256', salt, iterations }, base,
        { name: 'AES-CBC', length: 256 }, false, usages);
    } finally { input.fill(0); }
  }
  async function publicInfo(jwk) {
    if (jwk.kty !== 'EC' || jwk.crv !== 'P-256' || unb64(jwk.x).length !== 32 || unb64(jwk.y).length !== 32) throw new Error('不是有效的 P-256 公钥。');
    const publicKey = { crv: 'P-256', kty: 'EC', x: jwk.x, y: jwk.y };
    const id = 'p256-' + b64(await cryptoAPI().digest('SHA-256', enc.encode(JSON.stringify(publicKey))));
    return { id, publicKey };
  }
  async function describe(pair) { return Object.assign(await publicInfo(await cryptoAPI().exportKey('jwk', pair.publicKey)), { privateKey: pair.privateKey }); }
  async function openDB() {
    if (!window.indexedDB) throw new Error('浏览器不支持 IndexedDB；请使用 Passkey 或私钥文件。');
    return new Promise((resolve, reject) => {
      const req = indexedDB.open('nyaliv3-auth-keys', 1);
      req.onupgradeneeded = () => req.result.createObjectStore('keys', { keyPath: 'id' });
      req.onerror = () => reject(new Error('无法打开浏览器密钥存储。'));
      req.onblocked = () => reject(new Error('密钥存储被其他标签页占用，请关闭旧页面。'));
      req.onsuccess = () => resolve(req.result);
    });
  }
  async function dbAction(mode, operation) {
    const db = await openDB();
    try {
      return await new Promise((resolve, reject) => {
        const tx = db.transaction('keys', mode), request = operation(tx.objectStore('keys'));
        let result;
        request.onsuccess = () => { result = request.result; };
        tx.oncomplete = () => resolve(result);
        tx.onabort = tx.onerror = () => reject(new Error('浏览器密钥存储失败；请检查隐私模式或存储权限。'));
      });
    } finally { db.close(); }
  }
  async function browserKeys() {
    cryptoAPI();
    const rows = await dbAction('readonly', store => store.getAll());
    return rows.filter(row => row.privateKey && row.privateKey.type === 'private' && !row.privateKey.extractable);
  }
  async function createBrowser(name) {
    const pair = await cryptoAPI().generateKey(P256, false, ['sign', 'verify']);
    const info = await describe(pair);
    if (info.privateKey.extractable) throw new Error('浏览器未生成不可导出的私钥。');
    const row = Object.assign(info, { name, createdAt: Date.now() });
    await dbAction('readwrite', store => store.put(row));
    return row;
  }
  async function importFile(file, password) {
    if (!file || file.size > MAX_FILE) throw new Error('请选择不超过 64 KiB 的加密 PKCS#8 PEM 文件。');
    const text = await file.text();
    const match = /^\s*-----BEGIN ENCRYPTED PRIVATE KEY-----\r?\n([A-Za-z0-9+/=\r\n]+)\r?\n-----END ENCRYPTED PRIVATE KEY-----\s*$/.exec(text);
    if (!match) throw new Error('仅接受 ENCRYPTED PRIVATE KEY PEM；不支持明文或 OpenSSH 私钥。');
    const base64 = match[1].replace(/[\r\n]/g, '');
    if (!/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(base64)) throw new Error('无效的 PEM 编码。');
    const a = Uint8Array.from(atob(base64), c => c.charCodeAt(0));
    if (b64(a) !== base64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')) throw new Error('非规范的 PEM base64 编码。');
    const params = parseEnvelope(a);
    let plain;
    try {
      const key = await aesKey(password, params.salt, params.iterations, ['decrypt']);
      plain = new Uint8Array(await cryptoAPI().decrypt({ name: 'AES-CBC', iv: params.iv }, key, params.ciphertext));
      validatePKCS8(plain);
      // Temporarily extractable only to derive the public identity. Never persist it.
      const temporary = await cryptoAPI().importKey('pkcs8', plain, P256, true, ['sign']);
      const jwk = await cryptoAPI().exportKey('jwk', temporary);
      const info = await publicInfo(jwk); delete jwk.d;
      info.privateKey = await cryptoAPI().importKey('pkcs8', plain, P256, false, ['sign']);
      return info;
    } catch (error) {
      throw new Error('私钥解锁失败：口令错误、文件损坏或不支持的 P-256 PKCS#8 内容。');
    } finally { if (plain) plain.fill(0); }
  }
  async function createFile(password) {
    if (typeof password !== 'string' || password.length < 12 || password.length > 1024) throw new Error('新私钥口令请使用至少 12 字符。');
    const pair = await cryptoAPI().generateKey(P256, true, ['sign', 'verify']);
    const plain = new Uint8Array(await cryptoAPI().exportKey('pkcs8', pair.privateKey));
    try {
      validatePKCS8(plain);
      const salt = crypto.getRandomValues(new Uint8Array(16)), iv = crypto.getRandomValues(new Uint8Array(16));
      const aes = await aesKey(password, salt, WRITE_ITER, ['encrypt']);
      const ciphertext = new Uint8Array(await cryptoAPI().encrypt({ name: 'AES-CBC', iv }, aes, plain));
      const kdf = seq(oid('pbkdf2'), seq(octet(salt), integer(WRITE_ITER), integer(32), seq(oid('sha256'), der(5, new Uint8Array()))));
      const envelope = seq(seq(oid('pbes2'), seq(kdf, seq(oid('aes256cbc'), octet(iv)))), octet(ciphertext));
      const raw = b64(envelope).replace(/-/g, '+').replace(/_/g, '/');
      const padded = raw + '='.repeat((4 - raw.length % 4) % 4);
      const pem = '-----BEGIN ENCRYPTED PRIVATE KEY-----\n' + padded.match(/.{1,64}/g).join('\n') + '\n-----END ENCRYPTED PRIVATE KEY-----\n';
      const info = await describe(pair);
      info.privateKey = await cryptoAPI().importKey('pkcs8', plain, P256, false, ['sign']);
      return { key: info, pem };
    } finally { plain.fill(0); }
  }
  async function sign(key, payload) {
    return b64(await cryptoAPI().sign({ name: 'ECDSA', hash: 'SHA-256' }, key.privateKey, unb64(payload)));
  }
  function requestOptions(json) {
    if (window.PublicKeyCredential && typeof PublicKeyCredential.parseRequestOptionsFromJSON === 'function') return PublicKeyCredential.parseRequestOptionsFromJSON(json);
    const out = Object.assign({}, json, { challenge: unb64(json.challenge) });
    if (json.allowCredentials) out.allowCredentials = json.allowCredentials.map(c => Object.assign({}, c, { id: unb64(c.id) }));
    return out;
  }
  function creationOptions(json) {
    if (window.PublicKeyCredential && typeof PublicKeyCredential.parseCreationOptionsFromJSON === 'function') return PublicKeyCredential.parseCreationOptionsFromJSON(json);
    const out = Object.assign({}, json, { challenge: unb64(json.challenge), user: Object.assign({}, json.user, { id: unb64(json.user.id) }) });
    if (json.excludeCredentials) out.excludeCredentials = json.excludeCredentials.map(c => Object.assign({}, c, { id: unb64(c.id) }));
    return out;
  }
  function serialize(credential) {
    if (!credential) throw new Error('未取得 Passkey 响应。');
    if (typeof credential.toJSON === 'function') return credential.toJSON();
    const r = credential.response;
    const response = { clientDataJSON: b64(r.clientDataJSON) };
    if (r.attestationObject) {
      response.attestationObject = b64(r.attestationObject);
      if (typeof r.getTransports === 'function') response.transports = r.getTransports();
    } else {
      response.authenticatorData = b64(r.authenticatorData); response.signature = b64(r.signature);
      response.userHandle = r.userHandle ? b64(r.userHandle) : null;
    }
    return { id: credential.id, rawId: b64(credential.rawId), type: credential.type, response,
      authenticatorAttachment: credential.authenticatorAttachment || null,
      clientExtensionResults: credential.getClientExtensionResults() };
  }
  function download(text, filename, type) {
    const url = URL.createObjectURL(new Blob([text], { type: type || 'application/json' }));
    const a = document.createElement('a'); a.href = url; a.download = filename;
    document.body.appendChild(a); a.click(); a.remove(); setTimeout(() => URL.revokeObjectURL(url), 1000);
  }
  window.NyaliAuthKeys = Object.freeze({ b64, unb64, browserKeys, createBrowser, importFile, createFile, sign,
    requestOptions, creationOptions, serialize, download, removeBrowser: id => dbAction('readwrite', store => store.delete(id)) });
})();
