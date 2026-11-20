/* Client crypto interoperability tests using real Node WebCrypto/OpenSSL.
 * No browser automation, server, network, production config, or private fixture files.
 * Run: node --test tests/test_auth_keys.cjs
 */
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { webcrypto, createPrivateKey, createPublicKey, verify, createHash } = require('node:crypto');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

if (!global.crypto) Object.defineProperty(global, 'crypto', { value: webcrypto });
global.window = { isSecureContext: true, crypto: webcrypto };
global.fetch = () => { throw new Error('Auth-key utilities must never access the network'); };
vm.runInThisContext(fs.readFileSync(path.join(__dirname, '../server/static/js/auth-keys.js'), 'utf8'), { filename: 'auth-keys.js' });
const K = window.NyaliAuthKeys;
const PASSWORD = 'temporary-test-password-2026';
const file = text => ({ size: Buffer.byteLength(text), text: async () => text });
let generated;
test.before(async () => { generated = await K.createFile(PASSWORD); });

test('B output is standard encrypted PKCS#8 accepted by independent OpenSSL', () => {
  assert.match(generated.pem, /^-----BEGIN ENCRYPTED PRIVATE KEY-----/);
  const privateKey = createPrivateKey({ key: generated.pem, format: 'pem', passphrase: PASSWORD });
  const publicKey = createPublicKey(privateKey).export({ format: 'jwk' });
  const ordered = { crv: 'P-256', kty: 'EC', x: publicKey.x, y: publicKey.y };
  const expected = 'p256-' + createHash('sha256').update(JSON.stringify(ordered)).digest('base64url');
  assert.equal(generated.key.id, expected);
  assert.equal(generated.key.privateKey.extractable, false);
  assert.equal(Object.hasOwn(generated.key.publicKey, 'd'), false);
});

test('B import decrypts locally and P1363 signature verifies independently', async () => {
  const imported = await K.importFile(file(generated.pem), PASSWORD);
  assert.equal(imported.id, generated.key.id);
  assert.equal(imported.privateKey.extractable, false);
  const payload = Buffer.from('nyaliv3.auth.v1\n{"purpose":"test"}', 'utf8');
  const signature = Buffer.from(await K.sign(imported, payload.toString('base64url')), 'base64url');
  assert.equal(signature.length, 64);
  assert(verify('sha256', payload, { key: createPublicKey({ key: generated.pem, format: 'pem', passphrase: PASSWORD }), dsaEncoding: 'ieee-p1363' }, signature));
  await assert.rejects(webcrypto.subtle.exportKey('pkcs8', imported.privateKey));
});

test('B rejects wrong password, plaintext/OpenSSH, oversize and weak new password', async () => {
  await assert.rejects(K.importFile(file(generated.pem), 'wrong-password'));
  const plain = createPrivateKey({ key: generated.pem, passphrase: PASSWORD }).export({ format: 'pem', type: 'pkcs8' });
  await assert.rejects(K.importFile(file(plain), PASSWORD));
  await assert.rejects(K.importFile(file('-----BEGIN OPENSSH PRIVATE KEY-----\nAAAA\n-----END OPENSSH PRIVATE KEY-----'), PASSWORD));
  await assert.rejects(K.importFile({ size: 65537, text: async () => { throw new Error('must not read'); } }, PASSWORD));
  await assert.rejects(K.createFile('short'));
});

test('strict DER and PEM reader rejects trailing bytes and noncanonical encoding', async () => {
  const base = generated.pem.split('\n').slice(1, -2).join('');
  const badDER = Buffer.concat([Buffer.from(base, 'base64'), Buffer.from([0])]).toString('base64');
  const pem = '-----BEGIN ENCRYPTED PRIVATE KEY-----\n' + badDER + '\n-----END ENCRYPTED PRIVATE KEY-----\n';
  await assert.rejects(K.importFile(file(pem), PASSWORD));
  await assert.rejects(K.importFile(file(generated.pem + generated.pem), PASSWORD));
  assert.throws(() => K.unb64('AB'));
  assert.throws(() => K.unb64('a==='));
});

test('WebAuthn options and response fallback preserve binary fields', () => {
  const raw = new Uint8Array([1, 2, 3, 250]);
  const encoded = K.b64(raw);
  const requested = K.requestOptions({ challenge: encoded, allowCredentials: [{ id: encoded, type: 'public-key' }] });
  assert.deepEqual(requested.challenge, raw);
  assert.deepEqual(requested.allowCredentials[0].id, raw);
  const created = K.creationOptions({ challenge: encoded, user: { id: encoded }, excludeCredentials: [{ id: encoded }] });
  assert.deepEqual(created.user.id, raw);
  const response = K.serialize({ id: encoded, rawId: raw, type: 'public-key',
    response: { clientDataJSON: raw, authenticatorData: raw, signature: raw, userHandle: raw },
    getClientExtensionResults: () => ({}) });
  assert.equal(response.rawId, encoded);
  assert.equal(response.response.signature, encoded);
  assert.equal(response.response.userHandle, encoded);
});

test('crypto operations refuse unsafe contexts rather than weak random fallback', async () => {
  window.isSecureContext = false;
  try { await assert.rejects(K.createFile(PASSWORD), /安全上下文/); }
  finally { window.isSecureContext = true; }
});
