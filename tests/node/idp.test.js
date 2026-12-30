// Tests for the idp service (src/idp.js) against moto_server, driven as an application and a
// browser would. Tokens are checked with jose, an independent library, from the JWKS.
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
  IDP_TABLE: 'idp', BASE_URL: BASE,
});
const CALLBACK = 'https://app.example.com/services/authcallback/Test_IdP';

let moto; let idp; let ddb;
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
  idp = require(path.join(SRC, 'idp.js'));
  const { DynamoDB } = require('@aws-sdk/client-dynamodb');
  ddb = new DynamoDB({});
  await ddb.createTable({
    TableName: 'idp', BillingMode: 'PAY_PER_REQUEST',
    AttributeDefinitions: [{ AttributeName: 'id', AttributeType: 'S' }, { AttributeName: 'part', AttributeType: 'S' }],
    KeySchema: [{ AttributeName: 'id', KeyType: 'HASH' }, { AttributeName: 'part', KeyType: 'RANGE' }],
  });
});
test.after(() => { if (moto) moto.kill(); });

async function http(action, qs = {}, { method, body = null, form, headers = {} } = {}) {
  if (form) { body = new URLSearchParams(form).toString(); headers = { 'Content-Type': 'application/x-www-form-urlencoded', ...headers }; }
  const r = await idp.handler({
    httpMethod: method || (body === null ? 'GET' : 'POST'), resource: action ? '/idp/{proxy+}' : '/idp',
    pathParameters: action ? { proxy: action } : null, queryStringParameters: qs,
    headers: { Host: 'api.example.com', ...headers }, body, isBase64Encoded: false, requestContext: {},
  });
  const json = String(r.headers['Content-Type']).startsWith('application/json') && r.body ? JSON.parse(r.body) : null;
  return { status: r.statusCode, headers: r.headers, text: r.body, json };
}
async function ok(...a) { const r = await http(...a); assert.equal(r.status, 200, r.text); return r.json; }
const basic = (c, s) => ({ Authorization: 'Basic ' + Buffer.from(`${encodeURIComponent(c)}:${encodeURIComponent(s)}`).toString('base64') });
const shift = async (seconds, fn) => {
  const real = Date.now; Date.now = () => real() + seconds * 1000;
  try { return await fn(); } finally { Date.now = real; }
};

// A provider with ann and one client.
async function setUp(clientParams = {}, life) {
  const p = await ok('create', life ? { life } : {});
  const u = await ok('users/save', { ref: p.ref, user: 'ann', password: 'pw-1' },
    { body: JSON.stringify({ email: 'ann@example.com', name: 'Ann Test', groups: ['testers'] }) });
  const c = await ok('clients/save', { ref: p.ref, client: 'crm', redirect: CALLBACK, logout: 'https://app.example.com/bye', ...clientParams });
  return { p, u, c };
}
const request = (over = {}) => ({ client_id: 'crm', redirect_uri: CALLBACK, response_type: 'code', scope: 'openid email profile', state: 's/1 &x', nonce: 'n-1', ...over });
const login = (p, over = {}, who = {}) => http(`${p.id}/authorize`, {}, { form: { ...request(over), username: 'ann', password: 'pw-1', ...who } });
const landed = (r) => { assert.equal(r.status, 302, r.text); return new URL(r.headers.Location); };
async function code(p, over) { return landed(await login(p, over)).searchParams.get('code'); }
const token = (p, c, form, how = 'basic') => http(`${p.id}/token`, {}, how === 'basic'
  ? { form, headers: basic(c.client, c.secret) } : { form: { ...form, client_id: c.client, ...(c.secret ? { client_secret: c.secret } : {}) } });
async function check(p, jwt, aud = 'crm') {
  const set = jose.createLocalJWKSet((await http(`${p.id}/jwks.json`)).json);
  return (await jose.jwtVerify(jwt, set, { issuer: p.issuer, audience: aud, algorithms: ['RS256'] })).payload;
}
const formOf = (page) => Object.fromEntries([...page.matchAll(/<input type="hidden" name="([^"]*)" value="([^"]*)">/g)]
  .map((m) => [m[1], m[2].replace(/&quot;/g, '"').replace(/&#39;/g, "'").replace(/&lt;/g, '<').replace(/&gt;/g, '>').replace(/&amp;/g, '&')]));

test('the whole browser sign-in, as an application federating with it does', async () => {
  const { p, u, c } = await setUp();
  const d = (await http(`${p.id}/.well-known/openid-configuration`)).json;
  assert.equal(d.issuer, p.issuer);
  assert.equal(p.issuer, `${BASE}/idp/${p.id}`);
  for (const k of ['authorization_endpoint', 'token_endpoint', 'userinfo_endpoint', 'jwks_uri']) assert.ok(d[k].startsWith(p.issuer + '/'), k);

  const page = await http(`${p.id}/authorize`, request());           // the application sends the browser here
  assert.equal(page.status, 200);
  assert.match(page.headers['Content-Type'], /^text\/html/);
  assert.match(page.text, /For software testing only/);
  assert.match(page.text, /app\.example\.com/);
  assert.match(page.headers['Content-Security-Policy'], /frame-ancestors 'none'/);
  const to = landed(await http(`${p.id}/authorize`, {}, { form: { ...formOf(page.text), username: 'ann', password: 'pw-1' } }));
  assert.equal(to.origin + to.pathname, CALLBACK);
  assert.equal(to.searchParams.get('state'), 's/1 &x');

  const t = await token(p, c, { grant_type: 'authorization_code', code: to.searchParams.get('code'), redirect_uri: CALLBACK });
  assert.equal(t.status, 200, t.text);
  assert.equal(t.headers['Cache-Control'], 'no-store');
  const id = await check(p, t.json.id_token);
  assert.equal(id.sub, u.sub); assert.equal(id.nonce, 'n-1'); assert.equal(id.email, 'ann@example.com');
  assert.deepEqual(id.groups, ['testers']);
  assert.equal(id.at_hash, crypto.createHash('sha256').update(t.json.access_token).digest().subarray(0, 16).toString('base64url'));
  await check(p, t.json.access_token);
  const info = await http(`${p.id}/userinfo`, {}, { headers: { Authorization: 'Bearer ' + t.json.access_token } });
  assert.deepEqual(info.json, { email: 'ann@example.com', name: 'Ann Test', groups: ['testers'], sub: u.sub });
});

test('client secrets go in the header or the form, and wrong ones are refused', async () => {
  const { p, c } = await setUp();
  const f = { grant_type: 'client_credentials', scope: 'api' };
  for (const how of ['basic', 'post']) assert.equal((await token(p, c, f, how)).status, 200, how);
  for (const bad of [{ ...c, secret: 'nope' }, { ...c, secret: '' }, { client: 'other', secret: c.secret }]) {
    const r = await token(p, bad, f);
    assert.equal(r.status, 401); assert.equal(r.json.error, 'invalid_client'); assert.ok(r.json.error_description);
  }
  const other = await setUp();
  assert.equal((await token(other.p, c, f)).status, 401);             // another provider's client
});

test('a code works once, for its own client and address, for a minute', async () => {
  const { p, c } = await setUp();
  const c2 = await ok('clients/save', { ref: p.ref, client: 'two', redirect: CALLBACK });
  const use = (cl, k, uri = CALLBACK) => token(p, cl, { grant_type: 'authorization_code', code: k, redirect_uri: uri });
  let k = await code(p);
  assert.equal((await use(c, k)).status, 200);
  assert.equal((await use(c, k)).json.error, 'invalid_grant');
  assert.equal((await use(c2, await code(p))).json.error, 'invalid_grant');
  k = await code(p);
  assert.equal((await use(c, k, CALLBACK + '/x')).json.error, 'invalid_grant');
  assert.equal((await use(c, k)).json.error, 'invalid_grant');         // burnt by the failed try
  k = await code(p);
  assert.equal((await shift(61, () => use(c, k))).json.error, 'invalid_grant');
  k = await code(p);
  const two = await Promise.all([use(c, k), use(c, k)]);
  assert.deepEqual(two.map((r) => r.status).sort(), [200, 400]);
});

test('PKCE: checked when used, and required of a public client', async () => {
  const { p, c } = await setUp();
  const v = crypto.randomBytes(32).toString('base64url');
  const s256 = crypto.createHash('sha256').update(v).digest('base64url');
  const f = (k, verifier) => ({ grant_type: 'authorization_code', code: k, redirect_uri: CALLBACK, ...(verifier ? { code_verifier: verifier } : {}) });
  for (const [challenge, method] of [[s256, 'S256'], [v, 'plain']]) {
    const over = { code_challenge: challenge, code_challenge_method: method };
    assert.equal((await token(p, c, f(await code(p, over), v))).status, 200, method);
    assert.equal((await token(p, c, f(await code(p, over), 'x'.repeat(43)))).json.error, 'invalid_grant');
    assert.equal((await token(p, c, f(await code(p, over)))).json.error, 'invalid_grant');
  }
  assert.equal((await token(p, c, f(await code(p), v))).json.error, 'invalid_grant');    // a verifier nobody asked for
  const spa = await ok('clients/save', { ref: p.ref, client: 'spa', redirect: 'http://localhost:3000/cb', public: 'true' });
  assert.equal(spa.secret, null);
  const over = { client_id: 'spa', redirect_uri: 'http://localhost:3000/cb' };
  assert.equal((await login(p, over)).status, 400);
  const k = await code(p, { ...over, code_challenge: s256, code_challenge_method: 'S256' });
  assert.equal((await token(p, spa, { ...f(k, v), redirect_uri: over.redirect_uri }, 'post')).status, 200);
  assert.equal((await token(p, spa, { grant_type: 'client_credentials' }, 'post')).json.error, 'unauthorized_client');
  assert.equal((await ok('clients/save', { ref: p.ref, client: 'spa', redirect: 'http://localhost:4000/cb' })).public, true);
});

test('refresh tokens rotate, and belong to their client', async () => {
  const { p, c } = await setUp();
  const c2 = await ok('clients/save', { ref: p.ref, client: 'two', redirect: CALLBACK });
  const first = (await token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1', scope: 'openid email' })).json;
  const use = (cl, rt, over) => token(p, cl, { grant_type: 'refresh_token', refresh_token: rt, ...over });
  assert.equal((await use(c2, first.refresh_token)).json.error, 'invalid_grant');
  assert.equal((await use(c, first.refresh_token, { scope: 'openid admin' })).status, 400);
  const again = (await token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1', scope: 'openid email' })).json;
  const second = await use(c, again.refresh_token);
  assert.equal(second.status, 200, second.text);
  await check(p, second.json.id_token);
  assert.equal((await use(c, again.refresh_token)).json.error, 'invalid_grant');
  assert.equal((await shift(86401, () => use(c, second.json.refresh_token))).json.error, 'invalid_grant');
  await ok('users/delete', { ref: p.ref, user: 'ann' });
  assert.equal((await use(c, second.json.refresh_token)).json.error, 'invalid_grant');
});

test('other grants and response types', async () => {
  const { p, c, u } = await setUp();
  assert.equal((await token(p, c, { grant_type: 'password', username: 'ann', password: 'no' })).json.error, 'invalid_grant');
  assert.equal((await token(p, c, { grant_type: 'password', username: 'bob', password: 'no' })).json.error, 'invalid_grant');
  assert.equal((await token(p, c, { grant_type: 'magic' })).json.error, 'unsupported_grant_type');
  const plain = (await token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1', scope: 'api' })).json;
  assert.equal(plain.id_token, undefined);
  for (const type of ['token', 'id_token', 'id_token token', 'token id_token']) {
    const to = landed(await login(p, { response_type: type }));
    const h = new URLSearchParams(to.hash.slice(1));
    assert.equal(h.has('access_token'), type !== 'id_token', type);
    assert.equal(h.has('id_token'), type !== 'token', type);
    assert.equal(h.get('state'), 's/1 &x');
    if (h.has('id_token')) { const id = await check(p, h.get('id_token')); assert.equal(id.sub, u.sub); assert.equal(id.nonce, 'n-1'); }
  }
});

test('nothing redirects by itself except a successful sign-in', async () => {
  const { p } = await setUp();
  const get = (over) => http(`${p.id}/authorize`, request(over));
  for (const over of [{ client_id: 'nobody' }, { client_id: '' }, { redirect_uri: 'https://evil.example/' }, { redirect_uri: CALLBACK + '?x=1' }]) {
    const r = await get(over);
    assert.equal(r.status, 400); assert.equal(r.headers.Location, undefined);
    assert.doesNotMatch(r.text, /href=/, JSON.stringify(over));      // no link to an address nobody registered
  }
  for (const [over, error] of [[{ prompt: 'none' }, 'login_required'], [{ response_type: 'code magic' }, 'unsupported_response_type'], [{ response_mode: 'web_message' }, 'invalid_request'],
    [{ response_type: 'code id_token', response_mode: 'query' }, 'invalid_request'],
    [{ response_type: 'id_token', nonce: '' }, 'invalid_request'], [{ response_type: 'id_token', scope: 'email' }, 'invalid_scope'],
    [{ code_challenge: 'x', code_challenge_method: 'S512' }, 'invalid_request']]) {
    const r = await get(over);
    assert.equal(r.status, 400, error); assert.equal(r.headers.Location, undefined);
    assert.match(r.text, new RegExp(`error=${error}`));
  }
  const bad = await login(p, {}, { password: 'wrong' });
  assert.equal(bad.status, 401); assert.match(bad.text, /wrong password/); assert.doesNotMatch(bad.text, /value="wrong"/);
  assert.match(bad.text, /error=access_denied/);
  const inUrl = await http(`${p.id}/authorize`, request({ username: 'ann', password: 'pw-1' }));
  assert.equal(inUrl.status, 400); assert.equal(inUrl.headers.Location, undefined);
});

test('the pages escape what the request holds', async () => {
  const { p } = await setUp();
  const x = '"><script>alert(1)</script>';
  for (const r of [await http(`${p.id}/authorize`, request({ state: x, login_hint: x, nonce: x })),
    await http(`${p.id}/authorize`, request({ client_id: x })), await http(`${p.id}/authorize`, request({ redirect_uri: x })),
    await http(`${p.id}/logout`, { post_logout_redirect_uri: x }), await login(p, { state: x }, { username: x })]) {
    assert.doesNotMatch(r.text, /<script/);
  }
  assert.equal(formOf((await http(`${p.id}/authorize`, request({ state: x }))).text).state, x);
});

test('redirect addresses must be safe ones', async () => {
  const { p } = await setUp();
  for (const redirect of ['http://app.example.com/cb', 'javascript:alert(1)', 'data:text/html,x', '/cb', 'https://a.example/#x',
    'https://user:pw@a.example/', 'app:/cb', Array(11).fill('https://a.example/').join(' ')]) {
    assert.equal((await http('clients/save', { ref: p.ref, client: 'x', redirect })).status, 400, redirect);
  }
  const c = await ok('clients/save', { ref: p.ref, client: 'x', redirect: 'https://a.example/cb?x=1 http://127.0.0.1:80/ com.example.app:/cb' });
  assert.equal(c.redirects.length, 3);
  const r = landed(await login(p, { client_id: 'x', redirect_uri: 'https://a.example/cb?x=1' }));
  assert.equal(r.searchParams.get('x'), '1'); assert.ok(r.searchParams.get('code'));
});

// What the page for response_mode=form_post would post, and where.
function posted(r) {
  assert.equal(r.status, 200, r.text); assert.equal(r.headers.Location, undefined);
  const script = /<script>([^<]*)<\/script>/.exec(r.text)[1];
  const hash = crypto.createHash('sha256').update(script).digest('base64');
  assert.ok(r.headers['Content-Security-Policy'].includes(`script-src 'sha256-${hash}'`));
  return { to: /<form method="post" action="([^"]*)"/.exec(r.text)[1], fields: formOf(r.text) };
}
const cHash = (s) => crypto.createHash('sha256').update(s).digest().subarray(0, 16).toString('base64url');

test('form_post and the hybrid response types, as a portal uses them', async () => {
  const { p, c, u } = await setUp();
  const { to, fields } = posted(await login(p, { response_type: 'code id_token', response_mode: 'form_post' }));
  assert.equal(to, CALLBACK); assert.deepEqual(Object.keys(fields).sort(), ['code', 'id_token', 'state']); assert.equal(fields.state, 's/1 &x');
  const id = await check(p, fields.id_token);
  assert.equal(id.sub, u.sub); assert.equal(id.nonce, 'n-1'); assert.equal(id.c_hash, cHash(fields.code)); assert.equal(id.at_hash, undefined);
  const t = await token(p, c, { grant_type: 'authorization_code', code: fields.code, redirect_uri: CALLBACK });
  assert.equal((await check(p, t.json.id_token)).sub, id.sub);
  assert.deepEqual(Object.keys(posted(await login(p, { response_mode: 'form_post' })).fields).sort(), ['code', 'state']);
  for (const [type, keys] of [['code token', ['access_token', 'code']], ['id_token code token', ['access_token', 'code', 'id_token']]]) {
    const h = new URLSearchParams(landed(await login(p, { response_type: type })).hash.slice(1));
    assert.deepEqual(['access_token', 'code', 'id_token'].filter((k) => h.has(k)), keys);
    if (h.has('id_token')) assert.equal((await check(p, h.get('id_token'))).at_hash, cHash(h.get('access_token')));
  }
  assert.equal((await login(p, { response_type: 'code id_token', nonce: '' })).status, 400);
  // The ways back other than signing in are posted too, by a button.
  const page = (await http(`${p.id}/authorize`, request({ response_mode: 'form_post' }))).text;
  assert.match(page, /<button type="submit" id="cancel">/); assert.match(page, /name="error" value="access_denied"/);
  assert.match((await http(`${p.id}/authorize`, request({ response_mode: 'form_post', prompt: 'none' }))).text, /name="error" value="login_required"/);
  const x = '"><script>alert(1)</script>';
  assert.doesNotMatch((await login(p, { response_mode: 'form_post', state: x })).text, /<script>alert/);
});

test('a sign-in method says how the user signed in, and stays with the sign-in', async () => {
  const { p, c, u } = await setUp();
  const save = (qs) => ok('methods/save', { ref: p.ref, ...qs });
  const pass = (over = {}) => token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1', ...over });
  const id = async (r) => { assert.equal(r.status, 200, r.text); return check(p, r.json.id_token); };
  const m = await save({ method: 'mfa', amr: 'pwd otp  mfa otp', acr: 'urn:x:2' });
  assert.deepEqual([m.amr, m.acr, m.age, m.error, m.created], [['pwd', 'otp', 'mfa'], 'urn:x:2', 0, null, true]);
  await save({ method: 'pw', amr: 'pwd', acr: 'urn:x:1' });
  await save({ method: 'old', amr: 'pwd', age: 7200 });
  await save({ method: 'bare' });
  await save({ method: 'no', error: 'unmet_authentication_requirements' });

  // nothing chosen, nothing asked: no amr or acr, unless the user carries them as claims
  assert.equal((await id(await pass())).amr, undefined);
  // chosen for one sign-in, through the page and all the way to a refresh
  const page = (await http(`${p.id}/authorize`, request())).text;
  assert.match(page, /<option value="mfa">mfa \(pwd otp mfa, urn:x:2\)<\/option>/);
  const t = await token(p, c, { grant_type: 'authorization_code', redirect_uri: CALLBACK, code: landed(await login(p, { method: 'mfa' })).searchParams.get('code') });
  for (const j of [t.json, null]) {
    const r = j || (await token(p, c, { grant_type: 'refresh_token', refresh_token: t.json.refresh_token })).json;
    const i = await check(p, r.id_token); const a = await check(p, r.access_token);
    assert.deepEqual([i.amr, i.acr, a.amr, a.acr, a.auth_time], [['pwd', 'otp', 'mfa'], 'urn:x:2', ['pwd', 'otp', 'mfa'], 'urn:x:2', i.auth_time]);
    if (j) await save({ method: 'mfa', amr: 'changed', acr: 'urn:x:2' });       // a later change does not touch it
  }
  const old = await id(await pass({ method: 'old' }));
  assert.ok(Math.abs(old.iat - old.auth_time - 7200) <= 1); assert.equal(old.acr, undefined);
  // what the application asks for is met, in its order of preference; a wish that nothing meets is not an error
  assert.equal((await id(await pass({ acr_values: 'urn:x:9 urn:x:1 urn:x:2' }))).acr, 'urn:x:1');
  assert.equal((await id(await pass({ acr_values: 'urn:x:9' }))).acr, undefined);
  assert.match((await http(`${p.id}/authorize`, request({ acr_values: 'urn:x:1' }))).text, /asks for the level <strong>urn:x:1<.*|pw as asked/);
  // the user's own method comes before what is asked, and what is chosen before both
  await ok('users/save', { ref: p.ref, user: 'ann', method: 'pw', claims64: Buffer.from('{"amr":["fixed"],"acr":"fixed"}').toString('base64') });
  assert.equal((await id(await pass({ acr_values: 'urn:x:2' }))).acr, 'urn:x:1');
  assert.deepEqual((await id(await pass({ method: 'none' }))).amr, ['fixed']);
  const bare = (await pass({ method: 'bare' })).json;
  assert.equal((await check(p, bare.id_token)).amr, undefined);                 // the method decides, not the claims
  const info = async (r) => (await http(`${p.id}/userinfo`, {}, { headers: { Authorization: 'Bearer ' + r.access_token } })).json;
  assert.deepEqual(await info(bare), { sub: u.sub });
  assert.deepEqual(await info((await pass()).json), { amr: ['pwd'], acr: 'urn:x:1', sub: u.sub });
  // refusals reach the application, after the password was right
  const no = landed(await login(p, { method: 'no' }));
  assert.equal(no.searchParams.get('error'), 'unmet_authentication_requirements'); assert.equal(no.searchParams.get('code'), null);
  assert.equal(posted(await login(p, { method: 'no', response_mode: 'form_post' })).fields.error, 'unmet_authentication_requirements');
  assert.equal((await login(p, { method: 'no' }, { password: 'wrong' })).status, 401);
  assert.equal((await pass({ method: 'no' })).json.error, 'unmet_authentication_requirements');
  assert.equal((await login(p, { method: 'nosuch' })).status, 400);
  assert.equal((await pass({ method: 'nosuch' })).json.error, 'invalid_request');

  assert.deepEqual((await http(`${p.id}/.well-known/openid-configuration`)).json.acr_values_supported, ['urn:x:2', 'urn:x:1']);
  assert.deepEqual((await ok('methods/list', { ref: p.ref })).methods.map((x) => x.method), ['bare', 'mfa', 'no', 'old', 'pw']);
  await ok('methods/delete', { ref: p.ref, method: 'pw' });
  assert.equal((await pass()).status, 400);                                     // ann's own method is gone: said, not guessed
  assert.equal((await ok('users/save', { ref: p.ref, user: 'ann', method: 'none' })).method, null);
  assert.equal((await pass()).status, 200);
  assert.equal((await http('methods/delete', { ref: p.ref, method: 'pw' })).status, 404);
  for (const qs of [{}, { method: 'none' }, { method: 'a b' }, { method: 'x', age: -1 }, { method: 'x', age: 31536001 }, { method: 'x', acr: 'a b' },
    { method: 'x', error: 'Bad!' }, { method: 'x', error: 'access_denied', amr: 'pwd' }, { method: 'x', amr: Array.from({ length: 21 }, (_, i) => `a${i}`).join(' ') }]) {
    assert.equal((await http('methods/save', { ref: p.ref, ...qs })).status, 400, JSON.stringify(qs));
  }
  assert.equal((await http('users/save', { ref: p.ref, user: 'bob', method: 'nosuch' })).status, 400);
});

test('userinfo, introspect and revoke', async () => {
  const { p, c } = await setUp({}, 120);
  const c2 = await ok('clients/save', { ref: p.ref, client: 'two', redirect: CALLBACK });
  const t = (await token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1' })).json;
  assert.equal(t.expires_in, 120);
  const info = (a) => http(`${p.id}/userinfo`, {}, { headers: { Authorization: 'Bearer ' + a } });
  const look = async (x) => (await http(`${p.id}/introspect`, {}, { form: { token: x }, headers: basic(c2.client, c2.secret) })).json;
  const revoke = (cl, x) => http(`${p.id}/revoke`, {}, { form: { token: x }, headers: basic(cl.client, cl.secret) });
  assert.equal((await info(t.access_token)).status, 200);
  assert.equal((await info(t.id_token)).status, 401);                  // an ID token is not an access token
  assert.equal((await info(t.access_token.slice(0, -6) + 'AAAAAA')).status, 401);
  assert.equal((await http(`${p.id}/userinfo`)).status, 401);
  assert.equal((await shift(121, () => info(t.access_token))).status, 401);
  assert.equal((await look(t.access_token)).client_id, 'crm');
  assert.equal((await look(t.refresh_token)).token_type, 'refresh_token');
  assert.deepEqual(await look('junk'), { active: false });
  assert.equal((await http(`${p.id}/introspect`, {}, { form: { token: 'x' } })).status, 401);
  for (const x of [t.access_token, t.refresh_token]) {
    assert.equal((await revoke(c2, x)).status, 200);                   // not its token: nothing happens
    assert.equal((await look(x)).active, true);
    assert.equal((await revoke(c, x)).status, 200);
    assert.equal((await look(x)).active, false);
  }
  assert.equal((await info(t.access_token)).status, 401);
  const cc = (await token(p, c, { grant_type: 'client_credentials', scope: 'openid' })).json;
  assert.equal((await info(cc.access_token)).status, 401);             // a client is not a user
  const other = await setUp();
  assert.equal((await http(`${other.p.id}/userinfo`, {}, { headers: { Authorization: 'Bearer ' + t.access_token } })).status, 401);
});

test('logout goes back only to a registered address, and by itself only with an ID token', async () => {
  const { p, c } = await setUp();
  const t = (await token(p, c, { grant_type: 'password', username: 'ann', password: 'pw-1' })).json;
  const out = (qs) => http(`${p.id}/logout`, qs);
  const uri = 'https://app.example.com/bye';
  assert.equal((await out({})).status, 200);
  const r = await out({ post_logout_redirect_uri: uri, id_token_hint: t.id_token, state: 'z' });
  assert.equal(r.status, 302); assert.equal(r.headers.Location, uri + '?state=z');
  assert.equal((await out({ post_logout_redirect_uri: uri, id_token_hint: t.id_token })).headers.Location, uri);
  const link = await out({ post_logout_redirect_uri: uri, client_id: 'crm' });
  assert.equal(link.status, 200); assert.match(link.text, /href="https:\/\/app\.example\.com\/bye"/);
  assert.equal((await shift(3601, () => out({ post_logout_redirect_uri: uri, id_token_hint: t.id_token }))).status, 200);
  for (const qs of [{ post_logout_redirect_uri: 'https://evil.example/', id_token_hint: t.id_token }, { post_logout_redirect_uri: uri }]) {
    const b = await out(qs);
    assert.equal(b.status, 400); assert.equal(b.headers.Location, undefined); assert.doesNotMatch(b.text, /href=/);
  }
});

test('users: made, changed, listed and deleted; only by whoever holds ref', async () => {
  const { p, u } = await setUp();
  assert.equal(u.created, true); assert.equal(u.password, 'pw-1');
  const bob = await ok('users/save', { ref: p.ref, user: 'bob', sub: '005-bob' });
  assert.equal(bob.sub, '005-bob'); assert.ok(bob.password.length >= 16);
  const same = await ok('users/save', { ref: p.ref, user: 'ann', claims64: Buffer.from('{"name":"New"}').toString('base64') });
  assert.equal(same.created, false); assert.equal(same.sub, u.sub); assert.equal(same.password, null); assert.deepEqual(same.claims, { name: 'New' });
  assert.equal((await login(p)).status, 302);                          // the password has not changed
  assert.equal((await http('users/save', { ref: p.ref, user: 'ann', sub: 'other' })).status, 409);
  assert.equal((await http('users/save', { ref: p.ref, user: 'cat', sub: '005-bob' })).status, 409);
  for (const claims of ['{"sub":"x"}', '{"aud":"x"}', '{"password":"x"}', '[1]', 'x', JSON.stringify({ a: 'x'.repeat(9000) })]) {
    assert.equal((await http('users/save', { ref: p.ref, user: 'dan' }, { body: claims })).status, 400, claims.slice(0, 20));
  }
  const l = await ok('users/list', { ref: p.ref });
  assert.deepEqual(l.users.map((x) => x.user), ['ann', 'bob']);
  assert.doesNotMatch(JSON.stringify(l), /hash|salt|pw-1/);
  assert.equal((await ok('users/list', { ref: p.ref, limit: 1 })).more, true);
  const forged = 'i' + '0'.repeat(40);
  for (const a of ['users/save', 'users/list', 'users/delete', 'clients/save', 'clients/list', 'clients/delete', 'delete']) {
    const qs = { user: 'eve', client: 'eve', redirect: CALLBACK };
    assert.equal((await http(a, { ...qs, ref: forged })).status, 404, a);
    assert.equal((await http(a, { ...qs, ref: p.id })).status, 400, a);
    assert.equal((await http(a, qs)).status, 400, a);
  }
  await ok('users/delete', { ref: p.ref, user: 'bob' });
  assert.equal((await http('users/delete', { ref: p.ref, user: 'bob' })).status, 404);
  await ok('users/save', { ref: p.ref, user: 'cat', sub: '005-bob' });  // free again
});

test('the same user or client made by several callers at once is made once', async () => {
  const { p } = await setUp();
  const many = (n, f) => Promise.all(Array.from({ length: n }, f));
  const users = await many(8, () => ok('users/save', { ref: p.ref, user: 'race', password: 'pw' }));
  assert.equal(new Set(users.map((u) => u.sub)).size, 1);
  assert.equal(users.filter((u) => u.created).length, 1);
  const rows = await ddb.query({ TableName: 'idp', KeyConditionExpression: 'id = :i AND begins_with(part, :s)',
    ExpressionAttributeValues: { ':i': { S: p.id }, ':s': { S: 'sub#' } } });
  assert.equal(rows.Count, 2);                                         // ann's and this one's: none left over
  const clients = await many(8, () => ok('clients/save', { ref: p.ref, client: 'race' }));
  const made = clients.filter((c) => c.secret);
  assert.equal(made.length, 1);
  assert.equal((await token(p, made[0], { grant_type: 'client_credentials' })).status, 200);
});

test('clients: the secret is shown once and can be replaced', async () => {
  const { p, c } = await setUp();
  const f = { grant_type: 'client_credentials' };
  const kept = await ok('clients/save', { ref: p.ref, client: 'crm', redirect: CALLBACK + '2' });
  assert.equal(kept.secret, null); assert.deepEqual(kept.logouts, ['https://app.example.com/bye']);
  assert.equal((await token(p, c, f)).status, 200);
  const renewed = await ok('clients/save', { ref: p.ref, client: 'crm', newsecret: 'true' });
  assert.equal((await token(p, c, f)).status, 401);
  assert.equal((await token(p, renewed, f)).status, 200);
  const l = await ok('clients/list', { ref: p.ref });
  assert.equal(l.count, 1); assert.doesNotMatch(JSON.stringify(l), /ecret/);
  await ok('clients/delete', { ref: p.ref, client: 'crm' });
  assert.equal((await token(p, renewed, f)).status, 401);
});

test('the reference is not stored; deleting a provider removes everything', async () => {
  const { p, c } = await setUp();
  for (let i = 0; i < 30; i += 1) await ok('users/save', { ref: p.ref, user: `u${i}`, password: 'x' });
  assert.ok(!JSON.stringify((await ddb.scan({ TableName: 'idp' })).Items).includes(p.ref));
  assert.equal((await ok('get', { id: p.id })).issuer, p.issuer);
  assert.equal((await ok('get', { ref: p.ref })).ref, undefined);
  const d = await ok('delete', { ref: p.ref });
  assert.equal(d.deleted, true); assert.equal(d.itemsDeleted, 32);
  const left = await ddb.query({ TableName: 'idp', KeyConditionExpression: 'id = :i', ExpressionAttributeValues: { ':i': { S: p.id } } });
  assert.equal(left.Count, 0);
  for (const a of ['jwks.json', 'authorize', 'userinfo', '.well-known/openid-configuration', 'logout']) assert.equal((await http(`${p.id}/${a}`)).status, 404, a);
  assert.equal((await token(p, c, { grant_type: 'client_credentials' })).status, 404);
});

test('a page on another site may send the access token: CORS names Authorization', async () => {
  const { p } = await setUp();
  const r = await http(`${p.id}/userinfo`, {}, { method: 'OPTIONS' });
  assert.equal(r.status, 204);
  assert.match(r.headers['Access-Control-Allow-Headers'], /Authorization/);     // '*' does not include it
});

test('life, methods and the index', async () => {
  for (const life of [59, 86401, 1.5, 'x']) assert.equal((await http('create', { life })).status, 400, String(life));
  const { p } = await setUp();
  for (const a of ['token', 'introspect', 'revoke']) assert.equal((await http(`${p.id}/${a}`)).status, 405, a);
  const i = await ok('');
  assert.ok(i.actions.includes('users/save') && i.actions.includes('{id}/token'));
});
