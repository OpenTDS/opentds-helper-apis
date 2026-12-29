// Tests for the jwt service (src/jwt.js) against moto_server. Tokens are checked with jose, an
// independent library, the way a relying party would: from the JWKS.
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');
const net = require('node:net');
const crypto = require('node:crypto');
const { spawn } = require('node:child_process');
const Module = require('node:module');

process.env.NODE_PATH = path.join(__dirname, 'node_modules');
Module._initPaths();
const jose = require('jose');

const SRC = path.resolve(__dirname, '..', '..', 'src');
const BASE = 'https://api.example.com/v1';
Object.assign(process.env, {
  AWS_ACCESS_KEY_ID: 'testing', AWS_SECRET_ACCESS_KEY: 'testing', AWS_SESSION_TOKEN: 'testing-token',
  AWS_DEFAULT_REGION: 'ap-southeast-2', AWS_REGION: 'ap-southeast-2',
  JWT_TABLE: 'jwt-keys', BASE_URL: BASE,
});

let moto; let jwt; let ddb;

const freePort = () => new Promise((resolve, reject) => {
  const srv = net.createServer();
  srv.listen(0, '127.0.0.1', () => { const { port } = srv.address(); srv.close(() => resolve(port)); });
  srv.on('error', reject);
});
async function waitForPort(port) {
  for (const end = Date.now() + 15000; Date.now() < end;) {
    const ok = await new Promise((r) => {
      const s = net.connect(port, '127.0.0.1', () => { s.end(); r(true); });
      s.on('error', () => r(false));
    });
    if (ok) return;
    await new Promise((r) => setTimeout(r, 150));
  }
  throw new Error('moto_server did not start');
}

test.before(async () => {
  const port = await freePort();
  moto = spawn(process.env.PYTHON || (process.platform === 'win32' ? 'python' : 'python3'),
    [path.join(__dirname, 'moto_serial.py'), String(port)], { stdio: 'ignore' });
  await waitForPort(port);
  process.env.AWS_ENDPOINT_URL = `http://127.0.0.1:${port}`;
  jwt = require(path.join(SRC, 'jwt.js'));
  const { DynamoDB } = require('@aws-sdk/client-dynamodb');
  ddb = new DynamoDB({});
  await ddb.createTable({
    TableName: 'jwt-keys', BillingMode: 'PAY_PER_REQUEST',
    AttributeDefinitions: [{ AttributeName: 'id', AttributeType: 'S' }, { AttributeName: 'part', AttributeType: 'S' }],
    KeySchema: [{ AttributeName: 'id', KeyType: 'HASH' }, { AttributeName: 'part', KeyType: 'RANGE' }],
  });
});
test.after(() => { if (moto) moto.kill(); });

async function http(action, qs = {}, body = null, method = body === null ? 'GET' : 'POST') {
  const r = await jwt.handler({
    httpMethod: method, resource: '/jwt/{proxy+}', pathParameters: action ? { proxy: action } : null,
    queryStringParameters: qs, headers: { Host: 'api.example.com' }, isBase64Encoded: false,
    body: body !== null && typeof body !== 'string' ? JSON.stringify(body) : body,
  });
  const json = r.headers['Content-Type'].startsWith('application/json');
  return { status: r.statusCode, headers: r.headers, body: json ? JSON.parse(r.body) : r.body };
}
async function ok(...a) { const r = await http(...a); assert.equal(r.status, 200, JSON.stringify(r.body)); return r.body; }
async function fails(status, ...a) { const r = await http(...a); assert.equal(r.status, status, JSON.stringify(r.body)); assert.equal(r.body.status, status); return r.body; }

// What a relying party does: fetch the discovery document, then the JWKS it names, then check.
async function relyingParty(issuer, token, options = {}) {
  const at = (url) => { assert.ok(url.startsWith(`${BASE}/jwt/`), url); return url.slice(`${BASE}/jwt/`.length); };
  const doc = await ok(at(`${issuer}/.well-known/openid-configuration`));
  assert.equal(doc.issuer, issuer);
  const set = jose.createLocalJWKSet(await ok(at(doc.jwks_uri)));
  return jose.jwtVerify(token, set, { algorithms: doc.id_token_signing_alg_values_supported, ...options });
}

const now = () => Math.floor(Date.now() / 1000);
const pemOf = (type, options, format = 'pkcs8', extra = {}) => crypto.generateKeyPairSync(type, options)
  .privateKey.export({ type: format, format: 'pem', ...extra });
const RSA = { modulusLength: 2048 };

for (const alg of ['RS256', 'RS384', 'RS512', 'PS256', 'PS384', 'PS512', 'ES256', 'ES384', 'ES512', 'EdDSA']) {
  test(`create, sign and check with ${alg}`, async () => {
    const k = await ok('keys/create', { alg });
    assert.equal(k.alg, alg);
    assert.match(k.ref, /^j[0-9a-f]{40}$/);
    assert.match(k.privateKeyPem, /BEGIN[ ]PRIVATE KEY/);
    const s = await ok('sign', { ref: k.ref, life: '600' }, { sub: 'ann', aud: 'app', roles: ['tester'] });
    const v = await relyingParty(k.issuer, s.token, { issuer: k.issuer, audience: 'app' });
    assert.equal(v.protectedHeader.alg, alg);
    assert.equal(v.protectedHeader.kid, k.kid);
    assert.deepEqual(v.payload, s.claims);
    assert.deepEqual(v.payload.roles, ['tester']);
    assert.equal(v.payload.exp - v.payload.iat, 600);
    assert.equal(s.lifeSeconds, 600);
    assert.deepEqual(s.warnings, []);
    const own = await ok('verify', {}, s.token);
    assert.equal(own.valid, true, own.reasons.join());
  });
}

test('the private key is returned once, is the one kept, and the ref is never stored', async () => {
  const k = await ok('keys/create', { alg: 'ES256' });
  const token = await new jose.SignJWT({ sub: 'x' }).setProtectedHeader({ alg: 'ES256', kid: k.kid })
    .setExpirationTime('5m').sign(crypto.createPrivateKey(k.privateKeyPem));
  await relyingParty(k.issuer, token);
  for (const qs of [{ ref: k.ref }, { id: k.id }]) {
    const g = await ok('keys/get', qs);
    assert.equal(g.kid, k.kid);
    assert.equal(g.privateKeyPem, undefined);
    assert.equal(g.ref, undefined);
  }
  const row = JSON.stringify((await ddb.getItem({ TableName: 'jwt-keys', Key: { id: { S: k.id }, part: { S: 'key' } } })).Item);
  assert.ok(!row.includes(k.ref) && !row.includes('PRIVATE'), 'the table holds the secret');
  const der = crypto.createPrivateKey(k.privateKeyPem).export({ type: 'pkcs8', format: 'der' }).toString('base64');
  assert.ok(!row.includes(der.slice(20, 80)));
  assert.ok(!row.includes('ttl'), 'keys are kept until deleted');
});

test('neither the id nor a token lets anyone sign', async () => {
  const k = await ok('keys/create', { alg: 'EdDSA' });
  const s = await ok('sign', { ref: k.ref }, { sub: 'a', aud: 'b' });
  assert.ok(!JSON.stringify(s).includes(k.ref));
  assert.match((await fails(400, 'sign', { ref: k.id }, { sub: 'a' })).hint, /public id/);
  await fails(404, 'sign', { ref: 'j' + '0'.repeat(40) }, { sub: 'a' });
  await fails(400, 'sign', {}, { sub: 'a' });
});

test('save: every form people hold a key in', async () => {
  const rsa = crypto.generateKeyPairSync('rsa', RSA).privateKey;
  const pkcs8 = rsa.export({ type: 'pkcs8', format: 'pem' });
  const jwk = rsa.export({ format: 'jwk' });
  const forms = {
    'PKCS#8': pkcs8,
    'PKCS#1': rsa.export({ type: 'pkcs1', format: 'pem' }),
    'CRLF': pkcs8.replace(/\n/g, '\r\n'),
    'line breaks removed (curl -d)': pkcs8.replace(/\n/g, ''),
    'written-out \\n (.env)': pkcs8.replace(/\n/g, '\\n'),
    'with a certificate before it': '-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n' + pkcs8,
    'JWK': JSON.stringify(jwk),
    'JWKS': JSON.stringify({ keys: [{ kty: 'RSA', n: jwk.n, e: jwk.e }, jwk] }),
    'DER in base64': rsa.export({ type: 'pkcs8', format: 'der' }).toString('base64'),
    'PEM in base64': Buffer.from(pkcs8).toString('base64'),
  };
  const kids = new Set();
  for (const [name, text] of Object.entries(forms)) {
    const k = await ok('keys/save', {}, text);
    kids.add(k.kid);
    assert.equal(k.origin, 'saved', name);
    assert.equal(k.privateKeyPem, undefined, name);
    assert.equal(k.bits, 2048);
  }
  assert.equal(kids.size, 1, 'the same key always gets the same kid');
  assert.equal([...kids][0], await jose.calculateJwkThumbprint(jwk));
  const viaGet = await ok('keys/save', { privatekey64: Buffer.from(pkcs8).toString('base64url') });
  assert.ok(kids.has(viaGet.kid));
  const sec1 = await ok('keys/save', {}, pemOf('ec', { namedCurve: 'P-384' }, 'sec1'));
  assert.equal(sec1.alg, 'ES384');
});

test('save: encrypted keys need their password', async () => {
  const modern = pemOf('rsa', RSA, 'pkcs8', { cipher: 'aes-256-cbc', passphrase: 'pa ss+1' });
  const legacy = pemOf('rsa', RSA, 'pkcs1', { cipher: 'aes-256-cbc', passphrase: 'pa ss+1' });
  for (const pem of [modern, legacy]) {
    assert.equal((await fails(422, 'keys/save', {}, pem)).passwordRequired, true);
    assert.equal((await fails(422, 'keys/save', { password: 'no' }, pem)).passwordIncorrect, true);
    await ok('keys/save', { password: 'pa ss+1' }, pem);
  }
});

test('save: a shared environment key signs exactly as its own issuer does', async () => {
  const pem = pemOf('rsa', RSA);
  const k = await ok('keys/save', { kid: 'dev-idp-2026/1' }, pem);
  assert.equal(k.kid, 'dev-idp-2026/1');
  const s = await ok('sign', { ref: k.ref }, { iss: 'https://idp.dev.example.com/', sub: 'ann', aud: 'app' });
  // The environment's own JWKS, not this service's.
  const theirs = { ...crypto.createPublicKey(pem).export({ format: 'jwk' }), kid: 'dev-idp-2026/1' };
  const v = await jose.jwtVerify(s.token, jose.createLocalJWKSet({ keys: [theirs] }), { issuer: 'https://idp.dev.example.com/', audience: 'app' });
  assert.equal(v.payload.sub, 'ann');
  const jwk = { ...crypto.createPrivateKey(pem).export({ format: 'jwk' }), kid: 'from-jwk', alg: 'PS256' };
  const j = await ok('keys/save', {}, jwk);
  assert.deepEqual([j.kid, j.alg], ['from-jwk', 'PS256']);
});

test('save: what is not a usable private key is refused with a reason', async () => {
  const pair = crypto.generateKeyPairSync('rsa', RSA);
  const pub = pair.publicKey.export({ type: 'spki', format: 'pem' });
  assert.match((await fails(400, 'keys/save', {}, pub)).error, /public key, not a private key/);
  assert.match((await fails(400, 'keys/save', {}, pair.publicKey.export({ format: 'jwk' }))).error, /public key/);
  assert.match((await fails(400, 'keys/save', {}, { kty: 'oct', k: 'c2VjcmV0' })).error, /shared secret/);
  assert.match((await fails(400, 'keys/save', {}, 'hello')).hint, /openssl/);
  assert.match((await fails(400, 'keys/save', {}, pemOf('rsa', { modulusLength: 1024 }))).error, /2048 to 4096/);
  assert.ok((await fails(400, 'keys/save', {}, pemOf('ec', { namedCurve: 'secp256k1' }))).allowed);
  await fails(400, 'keys/save', { alg: 'ES256' }, pemOf('rsa', RSA));
  await fails(400, 'keys/save', { alg: 'HS256' }, pemOf('rsa', RSA));
  await fails(400, 'keys/save');
  await fails(400, 'keys/save', { kid: 'has space' }, pemOf('rsa', RSA));
  await fails(400, 'keys/create', { alg: 'ES256', bits: '2048' });
  await fails(400, 'keys/create', { bits: '1024' });
});

test('life: default, limits and expired tokens', async () => {
  const k = await ok('keys/create', { alg: 'ES256' });
  const c = { sub: 'a', aud: 'b' };
  assert.equal((await ok('sign', { ref: k.ref }, c)).lifeSeconds, 3600);
  assert.equal((await ok('sign', { ref: k.ref, life: '86400' }, c)).lifeSeconds, 86400);
  assert.equal((await fails(400, 'sign', { ref: k.ref, life: '86401' }, c)).maximum, 86400);
  for (const life of ['0', 'abc', '1.5', '-86401']) await fails(400, 'sign', { ref: k.ref, life }, c);
  await fails(400, 'sign', { ref: k.ref, life: '80000', delay: '10000' }, c);
  // The cap cannot be got round with a claim.
  await fails(400, 'sign', { ref: k.ref }, { ...c, exp: now() + 90000 });
  await fails(400, 'sign', { ref: k.ref }, { ...c, exp: null });
  await fails(400, 'sign', { ref: k.ref }, { ...c, exp: String(now() + 60) });
  await fails(400, 'sign', { ref: k.ref, life: '60' }, { ...c, exp: now() + 60 });
  const own = await ok('sign', { ref: k.ref }, { ...c, exp: now() + 120 });
  assert.ok(Math.abs(own.lifeSeconds - 120) <= 1);

  const old = await ok('sign', { ref: k.ref, life: '-60' }, c);
  assert.ok(old.claims.iat < old.claims.exp && old.claims.nbf < old.claims.exp);
  assert.match(old.warnings.join(), /expired/);
  await assert.rejects(relyingParty(k.issuer, old.token), { code: 'ERR_JWT_EXPIRED' });
  const later = await ok('sign', { ref: k.ref, delay: '300', life: '60' }, c);
  await assert.rejects(relyingParty(k.issuer, later.token), /nbf/);
  const checked = await ok('verify', {}, later.token);
  assert.deepEqual([checked.valid, checked.signatureValid], [false, true]);
});

test('claims: the caller\'s own are kept; null leaves one out', async () => {
  const k = await ok('keys/create', { alg: 'EdDSA' });
  const s = await ok('sign', { ref: k.ref }, { iss: 'me', sub: 'José 測試', iat: 5, nbf: null, jti: null, nested: { a: [1, null] } });
  assert.deepEqual([s.claims.iss, s.claims.iat, s.claims.sub], ['me', 5, 'José 測試']);
  assert.ok(!('nbf' in s.claims) && !('jti' in s.claims));
  assert.deepEqual(jose.decodeJwt(s.token), s.claims);
  assert.match(s.warnings.join(), /aud/);
  const viaGet = await ok('sign', { ref: k.ref, claims64: Buffer.from('{"sub":"g"}').toString('base64') });
  assert.equal(viaGet.claims.sub, 'g');
  for (const bad of ['[1]', 'nope', '"x"', '{"iat":"now"}']) await fails(400, 'sign', { ref: k.ref }, bad);
  await fails(400, 'sign', { ref: k.ref });
  await fails(400, 'sign', { ref: k.ref, claims64: 'e30' }, {});
  await fails(400, 'sign', { ref: k.ref }, { big: 'x'.repeat(70000) });
});

test('header: typ, extra fields, a chosen kid', async () => {
  const k = await ok('keys/create', { alg: 'ES256' });
  const h = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');
  const s = await ok('sign', { ref: k.ref, typ: 'at+jwt', header64: h({ x5t: 'abc', kid: null }) }, { sub: 'a' });
  assert.deepEqual(jose.decodeProtectedHeader(s.token), { alg: 'ES256', typ: 'at+jwt', x5t: 'abc' });
  assert.equal(s.kid, null);
  await fails(400, 'sign', { ref: k.ref, header64: h({ alg: 'none' }) }, { sub: 'a' });
});

test('format=token is the token and nothing else', async () => {
  const k = await ok('keys/create', { alg: 'ES256' });
  const r = await http('sign', { ref: k.ref, format: 'token' }, { sub: 'a' });
  assert.equal(r.status, 200);
  assert.match(r.headers['Content-Type'], /^text\/plain/);
  assert.match(r.body, /^[\w-]+\.[\w-]+\.[\w-]+$/);
  await relyingParty(k.issuer, r.body);
});

for (const alg of ['RS256', 'ES256', 'EdDSA']) {
  test(`corrupt: every kind is refused (${alg})`, async () => {
    const k = await ok('keys/create', { alg });
    for (const corrupt of ['signature', 'key', 'payload', 'kid', 'none']) {
      const s = await ok('sign', { ref: k.ref, corrupt }, { sub: 'a', aud: 'b' });
      assert.equal(s.corrupt, corrupt);
      await assert.rejects(relyingParty(k.issuer, s.token), undefined, `jose accepted corrupt=${corrupt}`);
      const v = await ok('verify', {}, s.token);
      assert.equal(v.valid, false, `verify accepted corrupt=${corrupt}`);
      assert.ok(v.reasons.length);
    }
    assert.ok((await ok('sign', { ref: k.ref, corrupt: 'none' }, { sub: 'a' })).token.endsWith('.'));
    await fails(400, 'sign', { ref: k.ref, corrupt: 'bogus' }, { sub: 'a' });
  });
}

test('an RSA key signs with another RSA algorithm, with a warning; no other family', async () => {
  const k = await ok('keys/create', {});
  const s = await ok('sign', { ref: k.ref, alg: 'ps256' }, { sub: 'a', aud: 'b' });
  assert.equal(s.alg, 'PS256');
  assert.match(s.warnings.join(), /JWKS lists this key for RS256/);
  assert.equal((await ok('verify', {}, s.token)).valid, true);
  await fails(400, 'sign', { ref: k.ref, alg: 'ES256' }, { sub: 'a' });
});

test('verify: other keys, claims asked for, leeway, junk', async () => {
  const a = await ok('keys/create', { alg: 'ES256' });
  const b = await ok('keys/create', { alg: 'ES256' });
  const s = await ok('sign', { ref: a.ref }, { sub: 'a', aud: ['x', 'y'] });
  assert.equal((await ok('verify', { id: b.id }, s.token)).signatureValid, false);
  assert.equal((await ok('verify', { ref: a.ref, aud: 'y', iss: a.issuer }, 'Bearer ' + s.token)).valid, true);
  assert.equal((await ok('verify', { aud: 'z' }, s.token)).valid, false);
  assert.equal((await ok('verify', { iss: 'other' }, s.token)).valid, false);
  assert.equal((await ok('verify', { token: s.token })).valid, true);
  const old = await ok('sign', { ref: a.ref, life: '-30' }, { sub: 'a' });
  assert.equal((await ok('verify', {}, old.token)).valid, false);
  assert.equal((await ok('verify', { leeway: '60' }, old.token)).valid, true);
  for (const junk of ['x', 'a.b.c', '..', 'e30.e30.', 'W10.e30.AA']) assert.equal((await ok('verify', { id: a.id }, junk)).valid, false, junk);
  await fails(400, 'verify', {}, 'a.b.c');
  await fails(400, 'verify', { id: a.id });
  await fails(404, 'verify', { id: '0'.repeat(20) }, s.token);
});

test('delete: the key stops signing and its JWKS goes', async () => {
  const k = await ok('keys/create', { alg: 'EdDSA' });
  await fails(400, 'keys/delete', { ref: k.id });
  assert.deepEqual(await ok('keys/delete', { ref: k.ref }), { id: k.id, deleted: true });
  await fails(404, 'keys/delete', { ref: k.ref });
  await fails(404, 'sign', { ref: k.ref }, { sub: 'a' });
  await fails(404, `${k.id}/jwks.json`);
  await fails(404, `${k.id}/.well-known/openid-configuration`);
  await fails(404, 'keys/get', { id: k.id });
});

test('public addresses hold nothing private, and may be cached', async () => {
  const k = await ok('keys/create', {});
  const r = await http(`${k.id}/jwks.json`);
  assert.deepEqual(Object.keys(r.body.keys[0]).sort(), ['alg', 'e', 'kid', 'kty', 'n', 'use']);
  assert.match(r.headers['Cache-Control'], /max-age/);
  assert.match((await http('sign', { ref: k.ref }, { sub: 'a' })).headers['Cache-Control'], /no-store/);
  await fails(404, 'nonsense/jwks.json');
  await fails(404, `${k.id}/authorize`);
  const page = await http('keys/upload');
  assert.match(page.headers['Content-Type'], /^text\/html/);
  assert.ok(page.body.includes(`"${BASE}/jwt"`) && !page.body.includes('{BASE_JSON}'));
  const index = await ok('');
  assert.equal(index.maxLifeSeconds, 86400);
  assert.ok(index.actions.includes('keys/create'));
});

test('JWT_MAX_LIFE_SECONDS sets the cap', async () => {
  const k = await ok('keys/create', { alg: 'EdDSA' });
  process.env.JWT_MAX_LIFE_SECONDS = '600';
  try {
    await fails(400, 'sign', { ref: k.ref, life: '601' }, { sub: 'a' });
    assert.equal((await ok('sign', { ref: k.ref, life: '600' }, { sub: 'a' })).lifeSeconds, 600);
    assert.equal((await ok('sign', { ref: k.ref }, { sub: 'a' })).lifeSeconds, 600, 'the default fits under a lower cap');
  } finally { delete process.env.JWT_MAX_LIFE_SECONDS; }
});
