// idp - an OpenID Connect / OAuth 2.0 identity provider to federate an application with
// during a test: users, clients, a sign-in page and signed tokens. Handler 'idp.handler'.
//
//   /v1/idp/create[?life=3600]                       make a provider -> ref (secret), issuer
//   /v1/idp/get?ref=REF | id=ID                      its addresses
//   /v1/idp/delete?ref=REF                           and everything in it
//   /v1/idp/users/save?ref=REF&user=ann[&password=]  claims in the body
//   /v1/idp/users/list?ref=REF     /v1/idp/users/delete?ref=REF&user=ann
//   /v1/idp/clients/save?ref=REF&redirect=URL[&client=][&logout=][&public=]
//   /v1/idp/clients/list?ref=REF   /v1/idp/clients/delete?ref=REF&client=C
//   /v1/idp/methods/save?ref=REF&method=mfa[&amr=][&acr=][&age=][&error=]   how a user signed in
//   /v1/idp/methods/list?ref=REF   /v1/idp/methods/delete?ref=REF&method=M
//
// What the application and its browser use, under the issuer /v1/idp/{id}:
//   .well-known/openid-configuration  jwks.json  authorize  token  userinfo
//   introspect  revoke  logout
//
// Two names per provider, as in jwt.js, because the API is open to anyone:
//   ref   secret, 160 random bits. Whoever holds it can add users and clients.
//   id    public, in the issuer. Made from ref one way (SHA-256).
// Unlike a jwt key, the signing key is NOT encrypted under ref: the application calls
// token without knowing ref. So keys are only ever made here, never brought in.
const crypto = require('node:crypto');
const { DynamoDB } = require('@aws-sdk/client-dynamodb');
const { DynamoDBDocument } = require('@aws-sdk/lib-dynamodb');
const { ApiError, respond, raw, run, baseUrl, nowSeconds } = require('./common');
const pages = require('./idp_page');

const TABLE = () => process.env.IDP_TABLE || 'idp';
const maxLife = () => Math.max(60, parseInt(process.env.JWT_MAX_LIFE_SECONDS || '86400', 10) || 86400);
const defaultLife = () => Math.min(3600, maxLife());
const CODE_LIFE = 60;
const REFRESH_LIFE = 86400;
const MAX_CLAIMS = 8 * 1024;
const MAX_FORM = 32 * 1024;

const REF_RE = /^i[0-9a-f]{40}$/;
const ID_RE = /^[0-9a-f]{20}$/;
const VERIFIER_RE = /^[A-Za-z0-9._~-]{43,128}$/;

// Set by the provider, so not a user's to choose.
// (amr and acr are not here: without a sign-in method, a user can carry them as fixed claims.)
const RESERVED = ['iss', 'sub', 'aud', 'exp', 'nbf', 'iat', 'jti', 'auth_time', 'nonce', 'azp',
  'at_hash', 'c_hash', 'client_id', 'scope'];
const RESPONSE_TYPES = ['code', 'token', 'id_token', 'id_token token', 'code id_token', 'code token', 'code id_token token'];
const RESPONSE_MODES = ['query', 'fragment', 'form_post'];
const MAX_METHODS = 50;
const NONE = 'none';                   // the method name that means: no method
const GRANTS = ['authorization_code', 'implicit', 'password', 'client_credentials', 'refresh_token'];

let _dynamo;
const dynamo = () => {
  _dynamo = _dynamo || DynamoDBDocument.from(new DynamoDB({}), { marshallOptions: { removeUndefinedValues: true } });
  return _dynamo;
};
const read = async (id, part) => (await dynamo().get({ TableName: TABLE(), Key: { id, part }, ConsistentRead: true })).Item;
const write = (Item) => dynamo().put({ TableName: TABLE(), Item });
// false when it was there already: two callers may be making the same user or client.
async function writeNew(Item) {
  try {
    await dynamo().put({ TableName: TABLE(), Item, ConditionExpression: 'attribute_not_exists(id)' });
    return true;
  } catch (e) {
    if (e.name === 'ConditionalCheckFailedException') return false;
    throw e;
  }
}
const remove = (id, part) => dynamo().delete({ TableName: TABLE(), Key: { id, part } });
// Read and remove in one step: of two callers with the same code, one gets it.
const take = async (id, part) => (await dynamo().delete({ TableName: TABLE(), Key: { id, part }, ReturnValues: 'ALL_OLD' })).Attributes;

const routes = {
  create, get, delete: del,
  'users/save': usersSave, 'users/list': usersList, 'users/delete': usersDelete,
  'clients/save': clientsSave, 'clients/list': clientsList, 'clients/delete': clientsDelete,
  'methods/save': methodsSave, 'methods/list': methodsList, 'methods/delete': methodsDelete,
  '{id}/.well-known/openid-configuration': openidConfiguration,
  '{id}/jwks.json': jwks,
  '{id}/authorize': authorize,
  '{id}/token': oauth(token),
  '{id}/userinfo': oauth(userinfo),
  '{id}/introspect': oauth(introspect),
  '{id}/revoke': oauth(revoke),
  '{id}/logout': logout,
};

const PUBLIC_RE = /^([^/]+)\/(jwks\.json|authorize|token|userinfo|introspect|revoke|logout|\.well-known\/openid-configuration)$/i;

exports.handler = async (event) => {
  const m = PUBLIC_RE.exec(String((event.pathParameters || {}).proxy || '').replace(/^\/+|\/+$/g, ''));
  if (m) event = { ...event, idpId: m[1].toLowerCase(), pathParameters: { ...event.pathParameters, proxy: `{id}/${m[2]}` } };
  return run(event, 'idp', routes, {
    description: 'An OpenID Connect identity provider for tests: users, clients, a sign-in page and signed ' +
      'tokens. Point the application at its issuer.',
    grantTypes: GRANTS,
    responseTypes: RESPONSE_TYPES,
    responseModes: RESPONSE_MODES,
    maxLifeSeconds: maxLife(),
  });
};

// ------------------------------------------------------------------ providers
const sha = (s, enc = 'hex') => crypto.createHash('sha256').update(s).digest(enc);
const idOf = (ref) => sha('idp-id:' + ref).slice(0, 20);
const secret = () => crypto.randomBytes(32).toString('base64url');
const same = (a, b) => crypto.timingSafeEqual(Buffer.from(sha(String(a))), Buffer.from(sha(String(b))));

async function provider(id) {
  const p = ID_RE.test(id) ? await read(id, 'provider') : undefined;
  if (!p) throw new ApiError(404, 'No such identity provider: it was deleted, or never existed.');
  return p;
}

// Whoever has ref may change the provider: ref leads to its id, and nothing else does.
function refParam(req) {
  const ref = req.text('ref', { required: true });
  if (!REF_RE.test(ref)) {
    throw new ApiError(400, "'ref' is not a provider's reference: idp/create returns one (i and 40 hex digits).",
      ID_RE.test(ref) ? { hint: 'this looks like the public id, which cannot change anything' } : {});
  }
  return ref;
}
const owned = (req) => provider(idOf(refParam(req)));

const issuerOf = (req, id) => `${baseUrl(req.event)}/idp/${id}`;

function describe(req, p) {
  const issuer = issuerOf(req, p.id);
  return {
    id: p.id, issuer, kid: p.kid, lifeSeconds: p.life, createdTime: p.createdTime,
    openidConfigurationUrl: `${issuer}/.well-known/openid-configuration`,
    authorizeUrl: `${issuer}/authorize`, tokenUrl: `${issuer}/token`, userinfoUrl: `${issuer}/userinfo`,
    jwksUrl: `${issuer}/jwks.json`, introspectUrl: `${issuer}/introspect`, revokeUrl: `${issuer}/revoke`,
    logoutUrl: `${issuer}/logout`,
  };
}

async function create(req) {
  // A 400, not clamped: as for jwt/sign, a token that lasts less than asked fails later, elsewhere.
  const life = req.integer('life', { dflt: defaultLife(), whole: true });
  if (life < 60 || life > maxLife()) throw new ApiError(400, `'life' must be from 60 to ${maxLife()}.`, { received: life, minimum: 60, maximum: maxLife() });
  const { publicKey, privateKey } = await new Promise((ok, fail) => crypto.generateKeyPair('rsa', { modulusLength: 2048 },
    (e, pub, priv) => (e ? fail(e) : ok({ publicKey: pub, privateKey: priv }))));
  const { n, e } = publicKey.export({ format: 'jwk' });
  const ref = 'i' + crypto.randomBytes(20).toString('hex');
  const p = {
    id: idOf(ref), part: 'provider', life, n, e,
    kid: sha(JSON.stringify({ e, kty: 'RSA', n }), 'base64url'),             // RFC 7638
    privateKeyPem: privateKey.export({ format: 'pem', type: 'pkcs8' }),
    createdTime: nowSeconds(),
  };
  await write(p);
  return respond(200, { ref, ...describe(req, p),
    comment: 'Keep ref: it is shown only now, cannot be recovered, and is all anyone needs to add users who can sign in.' });
}

async function get(req) {
  if (req.text('ref') !== undefined) return respond(200, describe(req, await owned(req)));
  const id = req.text('id');
  if (id === undefined) throw new ApiError(400, "Missing required query parameter 'id' (or 'ref').");
  if (!ID_RE.test(id.toLowerCase())) throw new ApiError(400, "'id' must be a provider's public id (20 hex digits).", { received: id });
  return respond(200, describe(req, await provider(id.toLowerCase())));
}

// The provider itself goes last, so a delete that runs out of time can be called again.
async function del(req) {
  const p = await owned(req);
  const stop = Date.now() + 20000;
  let deleted = 0;
  for (;;) {
    const r = await dynamo().query({ TableName: TABLE(), KeyConditionExpression: 'id = :i',
      ExpressionAttributeValues: { ':i': p.id }, ProjectionExpression: 'part', Limit: 500, ConsistentRead: true });
    const parts = r.Items.map((x) => x.part).filter((x) => x !== 'provider');
    if (!parts.length && !r.LastEvaluatedKey) break;
    if (Date.now() > stop) return respond(200, { id: p.id, deleted: false, more: true });
    for (let i = 0; i < parts.length; i += 25) {
      let batch = parts.slice(i, i + 25).map((part) => ({ DeleteRequest: { Key: { id: p.id, part } } }));
      for (let wait = 50; batch.length; wait *= 2) {
        const out = await dynamo().batchWrite({ RequestItems: { [TABLE()]: batch } });
        batch = (out.UnprocessedItems || {})[TABLE()] || [];
        if (batch.length) await new Promise((ok) => setTimeout(ok, Math.min(wait, 1000)));
      }
    }
    deleted += parts.filter((x) => /^(user|client)#/.test(x)).length;
  }
  await remove(p.id, 'provider');
  return respond(200, { id: p.id, deleted: true, more: false, itemsDeleted: deleted });
}

// ------------------------------------------------------------------ users
const scrypt = (password, salt) => new Promise((ok, fail) => crypto.scrypt(String(password), salt, 32, { N: 4096 },
  (e, k) => (e ? fail(e) : ok(k.toString('base64')))));

function claimsParam(req) {
  const body = req.bodyBuffer();
  const given = req.text('claims64');
  if (body.length && given !== undefined) throw new ApiError(400, "Send the claims as the body or as 'claims64', not both.");
  if (!body.length && given === undefined) return undefined;
  const buf = body.length ? body : Buffer.from(given.replace(/ /g, '+'), 'base64');
  if (buf.length > MAX_CLAIMS) throw new ApiError(400, `The claims are over ${MAX_CLAIMS / 1024} KB.`, { bytes: buf.length });
  let v;
  try { v = JSON.parse(buf.toString('utf8').replace(/^\uFEFF/, '')); } catch (e) { v = undefined; }
  if (!v || typeof v !== 'object' || Array.isArray(v)) throw new ApiError(400, 'The claims must be a JSON object, e.g. {"email": "ann@example.com"}.');
  const bad = Object.keys(v).filter((k) => RESERVED.includes(k));
  if (bad.length) {
    throw new ApiError(400, `The provider sets these claims itself: ${bad.join(', ')}.`,
      bad.includes('sub') ? { hint: "give sub as the query parameter 'sub'" } : {});
  }
  if ('password' in v) throw new ApiError(400, "Claims go into tokens: give the password as the query parameter 'password'.");
  return v;
}

const describeUser = (u) => ({ user: u.user, sub: u.sub, method: u.method || null, claims: JSON.parse(u.claims), createdTime: u.createdTime });

async function usersSave(req) {
  const ref = refParam(req);
  const user = req.key('user');
  const sub = req.text('sub');
  if (sub !== undefined && !/^[\x21-\x7e]{1,255}$/.test(sub)) throw new ApiError(400, "'sub' must be 1-255 visible ASCII characters.", { received: sub });
  const claims = claimsParam(req);
  const given = req.qs.password || undefined;
  const method = req.key('method', { required: false });
  const p = await provider(idOf(ref));
  if (method && method !== NONE && !await read(p.id, `method#${method}`)) {
    throw new ApiError(400, "This provider has no such sign-in method: add it with idp/methods/save first.", { received: method });
  }
  const old = await read(p.id, `user#${user}`);
  if (old && sub !== undefined && sub !== old.sub) {
    throw new ApiError(409, "This user already has another 'sub', and an application knows it by that. Delete the user first.", { sub: old.sub });
  }
  const u = old || { id: p.id, part: `user#${user}`, user, sub: sub || crypto.randomUUID(), claims: '{}', createdTime: nowSeconds() };
  if (claims) u.claims = JSON.stringify(claims);
  if (method) u.method = method === NONE ? undefined : method;
  const password = given || (old ? undefined : crypto.randomBytes(12).toString('base64url'));
  if (password) {
    u.salt = crypto.randomBytes(16).toString('base64');
    u.hash = await scrypt(password, u.salt);
  }
  try {     // sub -> user, for userinfo; also what keeps sub unique
    await dynamo().put({ TableName: TABLE(), Item: { id: p.id, part: `sub#${u.sub}`, user },
      ConditionExpression: 'attribute_not_exists(id) OR #u = :u', ExpressionAttributeNames: { '#u': 'user' }, ExpressionAttributeValues: { ':u': user } });
  } catch (e) {
    if (e.name === 'ConditionalCheckFailedException') throw new ApiError(409, "Another user of this provider has this 'sub'.", { received: u.sub });
    throw e;
  }
  if (old) await write(u);
  else if (!await writeNew(u)) {       // another caller made this user meanwhile: change theirs
    const theirs = await read(p.id, u.part);
    if (!theirs || theirs.sub !== u.sub) await remove(p.id, `sub#${u.sub}`);
    return usersSave(req);
  }
  return respond(200, { id: p.id, ...describeUser(u), created: !old, password: password || null });
}

async function listing(req, prefix, name, shape) {
  const p = await owned(req);
  const limit = req.integer('limit', { dflt: 100, lo: 1, hi: 1000 });
  const items = []; let from;
  do {
    const r = await dynamo().query({ TableName: TABLE(), KeyConditionExpression: 'id = :i AND begins_with(part, :p)',
      ExpressionAttributeValues: { ':i': p.id, ':p': prefix }, Limit: limit + 1, ExclusiveStartKey: from });
    items.push(...r.Items); from = r.LastEvaluatedKey;
  } while (from && items.length <= limit);
  const page = items.slice(0, limit);
  return respond(200, { id: p.id, count: page.length, more: items.length > limit, [name]: page.map(shape) });
}
function usersList(req) { return listing(req, 'user#', 'users', describeUser); }

async function usersDelete(req) {
  const ref = refParam(req);
  const user = req.key('user');
  const p = await provider(idOf(ref));
  const u = await take(p.id, `user#${user}`);
  if (!u) throw new ApiError(404, 'No such user.', { received: user });
  await remove(p.id, `sub#${u.sub}`);
  return respond(200, { id: p.id, user, deleted: true });
}

const userBySub = async (id, sub) => {
  const s = await read(id, `sub#${sub}`);
  return s && read(id, `user#${s.user}`);
};

async function checkPassword(p, user, password) {
  const u = user && user.length <= 128 ? await read(p.id, `user#${user}`) : undefined;
  const hash = await scrypt(String(password || '').slice(0, 1024), u ? u.salt : 'none');    // as slow for an unknown user
  return u && same(hash, u.hash) ? u : null;
}

// ------------------------------------------------------------------ clients
// Exact addresses only. https, http on this machine, or a mobile application's own scheme
// (which RFC 8252 has them name after a domain, so it holds a dot: com.example.app:/cb).
function urls(req, name, required) {
  const v = req.text(name, { required });
  if (v === undefined) return undefined;
  const list = v.split(/\s+/);
  if (list.length > 10) throw new ApiError(400, `'${name}' takes at most 10 addresses, separated by spaces.`);
  for (const s of list) {
    let u;
    try { u = new URL(s); } catch (e) { u = null; }
    const local = u && u.protocol === 'http:' && ['localhost', '127.0.0.1', '[::1]'].includes(u.hostname);
    const app = u && /^[a-z][a-z0-9+-]*(\.[a-z0-9+-]+)+:$/.test(u.protocol);
    if (!u || !/^[\x21-\x7e]{1,2000}$/.test(s) || !(u.protocol === 'https:' || local || app) || u.username || u.password || s.includes('#')) {
      throw new ApiError(400, `'${name}' must be a full https address with no # part (http only for localhost).`, { received: s });
    }
  }
  return list;
}

const describeClient = (c) => ({ client: c.client, public: c.public, redirects: c.redirects, logouts: c.logouts, createdTime: c.createdTime });

async function clientsSave(req) {
  const ref = refParam(req);
  const client = req.key('client', { required: false }) || 'client-' + crypto.randomBytes(8).toString('hex');
  const redirects = urls(req, 'redirect');
  const logouts = urls(req, 'logout');
  const isPublic = req.text('public') === undefined ? undefined : req.boolean('public');
  const renew = req.boolean('newsecret', false);
  const p = await provider(idOf(ref));
  const old = await read(p.id, `client#${client}`);
  if (old && isPublic !== undefined && isPublic !== old.public) throw new ApiError(409, "A client cannot change between public and not. Delete it first.");
  const c = old || { id: p.id, part: `client#${client}`, client, public: !!isPublic, redirects: [], logouts: [], createdTime: nowSeconds() };
  if (redirects) c.redirects = redirects;
  if (logouts) c.logouts = logouts;
  if (c.public && renew) throw new ApiError(400, 'A public client has no secret.');
  const made = !c.public && (!old || renew) ? secret() : null;
  if (made) c.secretHash = sha(made);
  if (old) await write(c);
  else if (!await writeNew(c)) return clientsSave(req);      // as for users
  return respond(200, { id: p.id, issuer: issuerOf(req, p.id), ...describeClient(c), created: !old, secret: made,
    comment: made ? 'Keep secret: it is shown only now.' : c.public ? 'A public client has no secret: it must use PKCE.' : 'The secret has not changed.' });
}

function clientsList(req) { return listing(req, 'client#', 'clients', describeClient); }

async function clientsDelete(req) {
  const ref = refParam(req);
  const client = req.key('client');
  const p = await provider(idOf(ref));
  if (!await take(p.id, `client#${client}`)) throw new ApiError(404, 'No such client.', { received: client });
  return respond(200, { id: p.id, client, deleted: true });
}

// ------------------------------------------------------------------ sign-in methods
// A method is what the provider SAYS about how a user signed in: amr, acr and auth_time, or a
// refusal. Nothing more is asked of the user: the point is to see what the application does.
const describeMethod = (m) => ({ method: m.method, amr: m.amr || null, acr: m.acr || null, age: m.age, error: m.error || null, createdTime: m.createdTime });

async function methodsSave(req) {
  const ref = refParam(req);
  const method = req.key('method');
  if (method === NONE) throw new ApiError(400, "'none' means no sign-in method, so it cannot be the name of one.");
  const amr = req.text('amr');
  const list = amr === undefined ? undefined : [...new Set(amr.split(/\s+/))];
  if (list && (list.length > 20 || list.some((v) => !/^[\x21-\x7e]{1,100}$/.test(v)))) {
    throw new ApiError(400, "'amr' takes up to 20 values separated by spaces, each 1-100 visible ASCII characters.", { received: amr });
  }
  const acr = req.text('acr');
  if (acr !== undefined && !/^[\x21-\x7e]{1,255}$/.test(acr)) throw new ApiError(400, "'acr' must be 1-255 visible ASCII characters with no spaces.", { received: acr });
  const age = req.integer('age', { dflt: 0, whole: true });
  if (age < 0 || age > 31536000) throw new ApiError(400, "'age' must be from 0 to 31536000 seconds (a year).", { received: age });
  const error = req.text('error');
  if (error !== undefined && !/^[a-z_]{3,60}$/.test(error)) throw new ApiError(400, "'error' must be an OAuth error code, such as access_denied or unmet_authentication_requirements.", { received: error });
  if (error && (amr !== undefined || acr !== undefined || age)) throw new ApiError(400, "A method with 'error' refuses the sign-in, so it cannot have amr, acr or age.");
  const p = await provider(idOf(ref));
  const all = await methodsOf(p);
  const old = all.find((m) => m.method === method);
  if (!old && all.length >= MAX_METHODS) throw new ApiError(409, `A provider holds at most ${MAX_METHODS} sign-in methods.`);
  // Replaced as a whole: what is left out is left out of the token.
  const m = { id: p.id, part: `method#${method}`, method, amr: list, acr, age, error, createdTime: old ? old.createdTime : nowSeconds() };
  await write(m);
  return respond(200, { id: p.id, ...describeMethod(m), created: !old });
}

function methodsList(req) { return listing(req, 'method#', 'methods', describeMethod); }

async function methodsDelete(req) {
  const ref = refParam(req);
  const method = req.key('method');
  const p = await provider(idOf(ref));
  if (!await take(p.id, `method#${method}`)) throw new ApiError(404, 'No such sign-in method.', { received: method });
  return respond(200, { id: p.id, method, deleted: true });
}

async function methodsOf(p) {
  const r = await dynamo().query({ TableName: TABLE(), KeyConditionExpression: 'id = :i AND begins_with(part, :p)',
    ExpressionAttributeValues: { ':i': p.id, ':p': 'method#' }, ConsistentRead: true });
  return r.Items;
}

const wants = (acrValues) => String(acrValues || '').split(/\s+/).filter(Boolean);
const meeting = (methods, acrValues) => wants(acrValues).map((v) => methods.find((m) => m.acr === v)).find(Boolean);

// How this sign-in was made. In order: what was chosen for this sign-in; the user's own method;
// one with a level the application asks for (acr_values); or none, as acr_values is a wish.
// Returns { how, authTime } or { error, text }.
async function signedInWith(p, u, chosen, acrValues) {
  const now = nowSeconds();
  const name = chosen || u.method;
  let m;
  if (name && name !== NONE) {
    m = name.length <= 128 ? await read(p.id, `method#${name}`) : undefined;
    if (!m) return { bad: true, error: 'invalid_request', text: `This provider has no sign-in method '${name.slice(0, 128)}'.` };
  } else if (!name && wants(acrValues).length) m = meeting(await methodsOf(p), acrValues);
  if (!m) return { authTime: now };
  if (m.error) return { error: m.error, text: `The sign-in method '${m.method}' refuses the sign-in.` };
  return { how: { amr: m.amr, acr: m.acr }, authTime: now - m.age };
}

// amr and acr of a sign-in made with a method. The method decides both, so claims of the same
// name that the user carries are dropped, also when the method has none.
function withMethod(claims, how) {
  if (!how) return claims;
  const { amr, acr, ...rest } = claims;
  return { ...rest, ...(how.amr ? { amr: how.amr } : {}), ...(how.acr ? { acr: how.acr } : {}) };
}

// ------------------------------------------------------------------ what an application fetches
const CACHE = { 'Cache-Control': 'public, max-age=300' };

async function openidConfiguration(req) {
  const p = await provider(req.event.idpId);
  const i = issuerOf(req, p.id);
  const acrs = [...new Set((await methodsOf(p)).map((m) => m.acr).filter(Boolean))];
  return respond(200, {
    issuer: i,
    authorization_endpoint: `${i}/authorize`, token_endpoint: `${i}/token`, userinfo_endpoint: `${i}/userinfo`,
    jwks_uri: `${i}/jwks.json`, introspection_endpoint: `${i}/introspect`, revocation_endpoint: `${i}/revoke`,
    end_session_endpoint: `${i}/logout`,
    grant_types_supported: GRANTS,
    response_types_supported: RESPONSE_TYPES,
    response_modes_supported: RESPONSE_MODES,
    code_challenge_methods_supported: ['S256', 'plain'],
    subject_types_supported: ['public'],
    id_token_signing_alg_values_supported: ['RS256'],
    token_endpoint_auth_methods_supported: ['client_secret_basic', 'client_secret_post', 'none'],
    scopes_supported: ['openid', 'profile', 'email'],
    ...(acrs.length ? { acr_values_supported: acrs } : {}),
    claims_supported: ['iss', 'sub', 'aud', 'exp', 'iat', 'auth_time', 'nonce', 'acr', 'amr', 'email', 'email_verified', 'name',
      'given_name', 'family_name', 'preferred_username'],
  }, CACHE);
}

async function jwks(req) {
  const p = await provider(req.event.idpId);
  return respond(200, { keys: [{ kty: 'RSA', n: p.n, e: p.e, kid: p.kid, use: 'sig', alg: 'RS256' }] }, CACHE);
}

// ------------------------------------------------------------------ tokens
const b64json = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');

function jws(p, claims) {
  const signed = `${b64json({ alg: 'RS256', typ: 'JWT', kid: p.kid })}.${b64json(claims)}`;
  return `${signed}.${crypto.sign('sha256', Buffer.from(signed), p.privateKeyPem).toString('base64url')}`;
}

// The claims of an access token this provider signed and has not revoked, else null. An ID
// token is not one: only access tokens carry scope.
async function readToken(req, p, text, { allowExpired = false } = {}) {
  const [h, c, s, ...more] = String(text).split('.');
  if (!s || more.length) return null;
  let claims;
  try {
    if (JSON.parse(Buffer.from(h, 'base64url')).alg !== 'RS256') return null;
    const key = crypto.createPublicKey({ key: { kty: 'RSA', n: p.n, e: p.e }, format: 'jwk' });
    if (!crypto.verify('sha256', Buffer.from(`${h}.${c}`), key, Buffer.from(s, 'base64url'))) return null;
    claims = JSON.parse(Buffer.from(c, 'base64url'));
  } catch (e) { return null; }
  if (claims.iss !== issuerOf(req, p.id)) return null;
  if (!allowExpired && claims.exp <= nowSeconds()) return null;
  return claims;
}
async function readAccess(req, p, text) {
  const c = await readToken(req, p, text);
  return c && typeof c.scope === 'string' && !await read(`revoked:${c.jti}`, p.id) ? c : null;
}

// auth_time, amr and acr are in an access token only when a sign-in method was used (RFC 9068, 2.2.1).
function accessToken(req, p, { sub, client, scope, how, authTime }) {
  const now = nowSeconds();
  return jws(p, { iss: issuerOf(req, p.id), sub, aud: client, iat: now, exp: now + p.life, jti: crypto.randomUUID(), client_id: client, scope,
    ...(how ? withMethod({ auth_time: authTime }, how) : {}) });
}

const half = (s) => crypto.createHash('sha256').update(s).digest().subarray(0, 16).toString('base64url');

function idToken(req, p, u, { client, nonce, authTime, how, access, code }) {
  const now = nowSeconds();
  return jws(p, {
    ...withMethod(JSON.parse(u.claims), how),
    iss: issuerOf(req, p.id), sub: u.sub, aud: client, iat: now, exp: now + p.life, auth_time: authTime,
    ...(nonce ? { nonce } : {}),
    ...(access ? { at_hash: half(access) } : {}),
    ...(code ? { c_hash: half(code) } : {}),
  });
}

const hasOpenid = (scope) => scope.split(' ').includes('openid');

async function grant(req, p, u, { client, scope, nonce, authTime, how }) {
  const access = accessToken(req, p, { sub: u.sub, client, scope, how, authTime });
  const refresh = secret();
  await write({ id: `refresh:${sha(refresh)}`, part: p.id, client, sub: u.sub, scope, authTime, how, ttl: nowSeconds() + REFRESH_LIFE });
  return respond(200, {
    access_token: access, token_type: 'Bearer', expires_in: p.life, scope, refresh_token: refresh,
    ...(hasOpenid(scope) ? { id_token: idToken(req, p, u, { client, nonce, authTime, how, access }) } : {}),
  });
}

// ------------------------------------------------------------------ authorize: the sign-in page
const PAGE_HEADERS = {
  'Content-Security-Policy': "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
  'X-Frame-Options': 'DENY', 'X-Content-Type-Options': 'nosniff',
  // The origin only: 'no-referrer' would make it null when a page posts, and some applications refuse that.
  'Referrer-Policy': 'origin',
};
const html = (status, body) => raw(status, body, 'text/html; charset=utf-8', PAGE_HEADERS);
// The page that posts the answer to the application needs its one line of script.
const SUBMIT = 'document.forms[0].submit()';
const posting = (body) => raw(200, body, 'text/html; charset=utf-8', { ...PAGE_HEADERS,
  'Content-Security-Policy': `${PAGE_HEADERS['Content-Security-Policy']}; script-src 'sha256-${sha(SUBMIT, 'base64')}'` });
const redirect = (to) => raw(302, '', 'text/plain; charset=utf-8', { Location: to, 'Referrer-Policy': 'no-referrer' });

function form(req) {
  const buf = req.method === 'POST' ? req.bodyBuffer() : Buffer.alloc(0);
  if (buf.length > MAX_FORM) throw new ApiError(400, `The form is over ${MAX_FORM / 1024} KB.`);
  return Object.fromEntries(new URLSearchParams(buf.toString('utf8')));
}

function withParams(uri, params, sep) {
  const q = new URLSearchParams(Object.entries(params).filter(([, v]) => v !== undefined && v !== '')).toString();
  return uri + (sep === '#' ? '#' : uri.includes('?') ? '&' : '?') + q;
}
const hostOf = (uri) => { const u = new URL(uri); return u.host || u.protocol; };

const REQUEST = ['client_id', 'redirect_uri', 'response_type', 'scope', 'state', 'nonce', 'code_challenge', 'code_challenge_method',
  'response_mode', 'acr_values'];

async function authorize(req) {
  const p = await provider(req.event.idpId);
  const posted = form(req);
  const q = { ...req.qs, ...posted };
  const refuse = (text, detail) => html(400, pages.notice({ title: 'This sign-in cannot go on', text, detail }));
  if (req.qs.password !== undefined) return refuse('A password must not be in the address. POST username and password as a form.');
  const c = q.client_id && q.client_id.length <= 128 ? await read(p.id, `client#${q.client_id}`) : undefined;
  if (!c) return refuse('The client_id is not one of this provider\'s clients. Add it with idp/clients/save.', q.client_id);
  if (!q.redirect_uri || !c.redirects.includes(q.redirect_uri)) {
    return refuse('The redirect_uri is not one this client is registered with. It must match exactly. Add it with idp/clients/save.', q.redirect_uri || '(none)');
  }

  const type = String(q.response_type || '').split(' ').sort().join(' ');
  const mode = q.response_mode || (type.includes('token') ? 'fragment' : 'query');
  // The way back to the application, with an answer: an address, or a form for form_post.
  const back = (params) => {
    const fields = { ...params, state: q.state };
    return mode === 'form_post' ? { post: q.redirect_uri, fields: Object.fromEntries(Object.entries(fields).filter(([, v]) => v !== undefined && v !== '')) }
      : { url: withParams(q.redirect_uri, fields, mode === 'fragment' ? '#' : '?') };
  };
  const answer = (params) => {
    const to = back(params);
    return to.url ? redirect(to.url) : posting(pages.post({ ...to, host: hostOf(q.redirect_uri), script: SUBMIT }));
  };
  // Errors are shown, with a link back, not redirected to: anyone can register an address
  // here, and an automatic redirect would let them bounce people through this domain
  // (RFC 9700, 4.11.2). Only a successful sign-in redirects by itself.
  const fail = (error, text) => html(400, pages.notice({ title: 'This sign-in cannot go on', text, detail: error,
    link: { ...back({ error, error_description: text }), host: hostOf(q.redirect_uri) } }));

  if (!RESPONSE_TYPES.includes(type)) return fail('unsupported_response_type', `response_type must be one of: ${RESPONSE_TYPES.join(', ')}.`);
  if (!RESPONSE_MODES.includes(mode)) return fail('invalid_request', `response_mode must be one of: ${RESPONSE_MODES.join(', ')}.`);
  if (mode === 'query' && type.includes('token')) return fail('invalid_request', 'Tokens must not be in the query: use response_mode fragment or form_post.');
  const scope = String(q.scope || 'openid').trim().split(/\s+/).join(' ');
  if (type.includes('id_token') && !hasOpenid(scope)) return fail('invalid_scope', 'An ID token needs the scope openid.');
  if (type.includes('id_token') && !q.nonce) return fail('invalid_request', 'A response_type with id_token needs a nonce.');
  const method = q.code_challenge_method || 'plain';
  if (q.code_challenge && !['S256', 'plain'].includes(method)) return fail('invalid_request', 'code_challenge_method must be S256 or plain.');
  if (type.includes('code') && c.public && !q.code_challenge) return fail('invalid_request', 'A public client must use PKCE: code_challenge is missing.');
  if (String(q.prompt || '').split(' ').includes('none')) return fail('login_required', 'prompt=none: this provider keeps no sign-in session, so a user must always sign in.');

  const methods = await methodsOf(p);
  const asked = meeting(methods, q.acr_values);
  const show = (status, error) => html(status, pages.signIn({
    methods: methods.map((m) => ({ name: m.method, says: m.error ? `refuses: ${m.error}` : [m.amr && m.amr.join(' '), m.acr, m.age && `${m.age} s ago`].filter(Boolean).join(', ') || 'no amr or acr' })),
    chosen: posted.method, asks: wants(q.acr_values).join(' '), meets: asked && asked.method,
    action: `${issuerOf(req, p.id)}/authorize`, client: c.client, host: hostOf(q.redirect_uri), error,
    fields: Object.fromEntries(REQUEST.filter((k) => q[k] !== undefined).map((k) => [k, q[k]])),
    user: posted.username || q.login_hint, cancel: back({ error: 'access_denied', error_description: 'The user cancelled.' }),
  }));
  if (posted.username === undefined && posted.password === undefined) return show(200);
  const u = await checkPassword(p, posted.username, posted.password);
  if (!u) return show(401, 'Unknown user name, or wrong password.');

  const made = await signedInWith(p, u, posted.method, q.acr_values);
  if (made.bad) return fail(made.error, made.text);
  if (made.error) return answer({ error: made.error, error_description: made.text });      // what the method is for
  const { how, authTime } = made;
  let code;
  if (type.includes('code')) {
    code = secret();
    await write({ id: `code:${sha(code)}`, part: p.id, client: c.client, redirect: q.redirect_uri, sub: u.sub, scope,
      nonce: q.nonce, challenge: q.code_challenge || undefined, method, authTime, how, ttl: nowSeconds() + CODE_LIFE });
  }
  const access = type.split(' ').includes('token') ? accessToken(req, p, { sub: u.sub, client: c.client, scope, how, authTime }) : undefined;
  return answer({
    code,
    ...(access ? { access_token: access, token_type: 'Bearer', expires_in: p.life, scope } : {}),
    ...(type.includes('id_token') ? { id_token: idToken(req, p, u, { client: c.client, nonce: q.nonce, authTime, how, access, code }) } : {}),
  });
}

// ------------------------------------------------------------------ OAuth endpoints
// Their errors have the form RFC 6749 gives them: error is a code, error_description says why.
class OAuthError extends Error {
  constructor(status, code, text, headers) { super(text); Object.assign(this, { status, code, headers }); }
}
function oauth(fn) {
  return async (req) => {
    try { return await fn(req, await provider(req.event.idpId)); } catch (e) {
      if (e instanceof OAuthError) return respond(e.status, { error: e.code, error_description: e.message, status: e.status }, e.headers);
      throw e;
    }
  };
}
const invalidGrant = (text) => new OAuthError(400, 'invalid_grant', text);

function formOnly(req) {
  if (req.method !== 'POST') throw new OAuthError(405, 'invalid_request', 'POST a form (application/x-www-form-urlencoded).', { Allow: 'POST' });
  return form(req);
}

async function clientOf(req, p, d) {
  let id = d.client_id; let given = d.client_secret;
  const basic = /^Basic\s+(\S+)$/i.exec(req.headers.authorization || '');
  if (basic) {
    const text = Buffer.from(basic[1], 'base64').toString('utf8');
    const i = text.indexOf(':');
    const plain = (s) => { try { return decodeURIComponent(s.replace(/\+/g, ' ')); } catch (e) { return s; } };   // RFC 6749, 2.3.1
    [id, given] = [text.slice(0, i), text.slice(i + 1)];
    if (id.includes('%')) id = plain(id);
    given = plain(given);
  }
  const c = id && id.length <= 128 ? await read(p.id, `client#${id}`) : undefined;
  if (!c || (!c.public && !(given && same(sha(given), c.secretHash)))) {
    throw new OAuthError(401, 'invalid_client', 'Unknown client, or wrong client secret.', { 'WWW-Authenticate': 'Basic realm="idp"' });
  }
  return c;
}

async function token(req, p) {
  const d = formOnly(req);
  const c = await clientOf(req, p, d);
  const client = c.client;
  const now = nowSeconds();
  const scope = (dflt) => String(d.scope || dflt).trim().split(/\s+/).join(' ');

  if (d.grant_type === 'authorization_code') {
    const k = d.code ? await take(`code:${sha(d.code)}`, p.id) : undefined;     // one use, even a failed one
    if (!k || k.ttl <= now) throw invalidGrant('The code is unknown, already used, or older than 60 seconds.');
    if (k.client !== client) throw invalidGrant('The code was issued to another client.');
    if (k.redirect !== d.redirect_uri) throw invalidGrant('redirect_uri is not the one the sign-in used.');
    if (k.challenge) {
      const v = d.code_verifier || '';
      if (!VERIFIER_RE.test(v) || !same(k.method === 'S256' ? sha(v, 'base64url') : v, k.challenge)) throw invalidGrant('code_verifier does not match the code_challenge (PKCE).');
    } else if (d.code_verifier) throw invalidGrant('code_verifier was sent, but the sign-in had no code_challenge.');
    const u = await userBySub(p.id, k.sub);
    if (!u) throw invalidGrant('The user has been deleted.');
    return grant(req, p, u, { client, scope: k.scope, nonce: k.nonce, authTime: k.authTime, how: k.how });
  }

  if (d.grant_type === 'refresh_token') {
    const key = d.refresh_token ? `refresh:${sha(d.refresh_token)}` : undefined;
    const seen = key && await read(key, p.id);
    if (!seen || seen.ttl <= now || seen.client !== client) throw invalidGrant('The refresh token is unknown, already used, expired, or another client\'s.');
    if (!await take(key, p.id)) throw invalidGrant('The refresh token has already been used.');
    const u = await userBySub(p.id, seen.sub);
    if (!u) throw invalidGrant('The user has been deleted.');
    const want = scope(seen.scope);
    if (want.split(' ').some((s) => !seen.scope.split(' ').includes(s))) throw new OAuthError(400, 'invalid_scope', 'A refresh cannot add scopes.');
    return grant(req, p, u, { client, scope: want, authTime: seen.authTime, how: seen.how });
  }

  if (d.grant_type === 'password') {
    const u = await checkPassword(p, d.username, d.password);
    if (!u) throw invalidGrant('Unknown user name, or wrong password.');
    const made = await signedInWith(p, u, d.method, d.acr_values);
    if (made.error) throw new OAuthError(400, made.error, made.text);
    return grant(req, p, u, { client, scope: scope('openid'), authTime: made.authTime, how: made.how });
  }

  if (d.grant_type === 'client_credentials') {
    if (c.public) throw new OAuthError(400, 'unauthorized_client', 'A public client cannot use client_credentials: it has no secret.');
    const s = d.scope ? scope('') : '';
    return respond(200, { access_token: accessToken(req, p, { sub: client, client, scope: s }), token_type: 'Bearer', expires_in: p.life, scope: s });
  }
  throw new OAuthError(400, 'unsupported_grant_type', 'grant_type must be authorization_code, refresh_token, password or client_credentials.');
}

async function userinfo(req, p) {
  const bearer = /^Bearer\s+(\S+)$/i.exec(req.headers.authorization || '');
  const t = bearer ? bearer[1] : form(req).access_token;
  const no = (status, code, text) => new OAuthError(status, code, text, { 'WWW-Authenticate': `Bearer error="${code}"` });
  if (!t) throw no(401, 'invalid_token', 'Send the access token as Authorization: Bearer.');
  const c = await readAccess(req, p, t);
  const u = c && await userBySub(p.id, c.sub);
  if (!u) throw no(401, 'invalid_token', 'Not an access token of this provider\'s, or expired, revoked, or for no user.');
  if (!hasOpenid(c.scope)) throw no(403, 'insufficient_scope', 'The access token does not have the scope openid.');
  // auth_time is there when a sign-in method was used: then amr and acr are the token's.
  return respond(200, { ...withMethod(JSON.parse(u.claims), c.auth_time ? { amr: c.amr, acr: c.acr } : undefined), sub: u.sub });
}

async function introspect(req, p) {
  const d = formOnly(req);
  await clientOf(req, p, d);
  if (!d.token) throw new OAuthError(400, 'invalid_request', 'token is missing.');
  const r = await read(`refresh:${sha(d.token)}`, p.id);
  if (r && r.ttl > nowSeconds()) return respond(200, { active: true, token_type: 'refresh_token', sub: r.sub, client_id: r.client, scope: r.scope, exp: r.ttl });
  const c = await readAccess(req, p, d.token);
  return respond(200, c ? { active: true, token_type: 'Bearer', ...c } : { active: false });
}

async function revoke(req, p) {
  const d = formOnly(req);
  const c = await clientOf(req, p, d);
  if (!d.token) throw new OAuthError(400, 'invalid_request', 'token is missing.');
  const key = `refresh:${sha(d.token)}`;
  const r = await read(key, p.id);
  if (r && r.client === c.client) await remove(key, p.id);
  const a = await readToken(req, p, d.token);
  if (a && a.jti && a.client_id === c.client) await write({ id: `revoked:${a.jti}`, part: p.id, ttl: a.exp });
  return respond(200, {});           // the same answer for an unknown token (RFC 7009, 2.2)
}

// No session to end. The browser goes back by itself only with a current ID token of this
// provider's; otherwise the way back is a link, for the reason given in authorize.
async function logout(req) {
  const p = await provider(req.event.idpId);
  const q = { ...req.qs, ...form(req) };
  const to = q.post_logout_redirect_uri;
  const hint = q.id_token_hint ? await readToken(req, p, q.id_token_hint, { allowExpired: true }) : null;
  const done = { title: 'Signed out', text: 'You have been signed out.' };
  if (!to) return html(200, pages.notice(done));
  const id = q.client_id || (hint && hint.aud);
  const c = id && id.length <= 128 ? await read(p.id, `client#${id}`) : undefined;
  if (!c || !c.logouts.includes(to)) {
    return html(400, pages.notice({ title: 'Signed out, but not sent back', detail: to,
      text: 'The post_logout_redirect_uri is not registered for this client, or neither client_id nor a valid id_token_hint says which client it is. Add it with logout= in idp/clients/save.' }));
  }
  const url = withParams(to, { state: q.state }, '?').replace(/[?&]$/, '');
  if (hint && hint.aud === c.client && hint.exp > nowSeconds()) return redirect(url);
  return html(200, pages.notice({ ...done, link: { url, host: hostOf(to) } }));
}
