// jwt - signs JSON Web Tokens with a kept private key, and publishes the public half,
// so a test can stand in for an identity provider. Handler 'jwt.handler'.
//
//   POST /v1/jwt/keys/save[?kid=..&alg=..]        private key in the body (PEM or JWK)
//        /v1/jwt/keys/create[?alg=RS256]          make a key pair and keep it
//        /v1/jwt/keys/get?ref=REF | id=ID         public details
//        /v1/jwt/keys/delete?ref=REF
//        /v1/jwt/keys/upload                      a page for people
//   POST /v1/jwt/sign?ref=REF[&life=3600]         claims in the body -> a signed token
//   POST /v1/jwt/verify[?id=ID]                   token in the body -> is it good, and why not
//        /v1/jwt/{id}/jwks.json                   the public key, as a relying party fetches it
//        /v1/jwt/{id}/.well-known/openid-configuration
//
// Two names per key, because the API is open to anyone:
//   ref   secret, 160 random bits. Whoever holds it can sign.
//   id    public, in the issuer and JWKS addresses. Made from ref one way (SHA-256),
//         so an address or a token gives nobody the means to sign.
// ref is never stored. The private key is kept encrypted under a key derived from it, so
// the table alone cannot sign either - and a lost ref cannot be recovered.
//
// Node, not Python: this runtime has RSA, ECDSA and EdDSA built in (see passkey_crypto.py
// for what the Python runtime makes of the same job).
const crypto = require('node:crypto');
const { DynamoDB } = require('@aws-sdk/client-dynamodb');
const { DynamoDBDocument } = require('@aws-sdk/lib-dynamodb');
const { ApiError, respond, raw, run, baseUrl, nowSeconds } = require('./common');
const { page } = require('./jwt_page');

const TABLE = () => process.env.JWT_TABLE || 'jwt';
const maxLife = () => Math.max(60, parseInt(process.env.JWT_MAX_LIFE_SECONDS || '86400', 10) || 86400);
const HOUR = 3600;
const defaultLife = () => Math.min(HOUR, maxLife());
const MAX_BODY = 64 * 1024;
const PART = 'key';                    // the table's range key: one item per key today

const REF_RE = /^j[0-9a-f]{40}$/;
const ID_RE = /^[0-9a-f]{20}$/;
const KID_RE = /^[\x21-\x7e]{1,200}$/;

const RSA_ALGS = ['RS256', 'RS384', 'RS512', 'PS256', 'PS384', 'PS512'];
const CURVE_ALG = { prime256v1: 'ES256', secp384r1: 'ES384', secp521r1: 'ES512' };
const ALG_CURVE = { ES256: 'P-256', ES384: 'P-384', ES512: 'P-521' };
const ALGS = [...RSA_ALGS, 'ES256', 'ES384', 'ES512', 'EdDSA'];
const CORRUPT = ['signature', 'key', 'payload', 'kid', 'none'];

let _dynamo;
const dynamo = () => { _dynamo = _dynamo || DynamoDBDocument.from(new DynamoDB({})); return _dynamo; };

const routes = {
  'keys/save': keysSave,
  'keys/create': keysCreate,
  'keys/get': keysGet,
  'keys/delete': keysDelete,
  'keys/upload': keysUpload,
  sign,
  verify,
  '{id}/jwks.json': jwks,
  '{id}/.well-known/openid-configuration': openidConfiguration,
};

const PUBLIC_RE = /^([^/]+)\/(jwks\.json|\.well-known\/openid-configuration)$/i;

exports.handler = async (event) => {
  // The addresses a relying party fetches carry the key's id in the path (OpenID Connect
  // Discovery fixes their form). Route them under their documented names.
  const m = PUBLIC_RE.exec(String((event.pathParameters || {}).proxy || '').replace(/^\/+|\/+$/g, ''));
  if (m) event = { ...event, jwtId: m[1].toLowerCase(), pathParameters: { ...event.pathParameters, proxy: `{id}/${m[2]}` } };
  return run(event, 'jwt', routes, {
    description: 'Signs JSON Web Tokens with a private key you save or have made here, and publishes the ' +
      'public key (JWKS, OpenID Connect discovery), with negative tests.',
    algorithms: ALGS,
    maxLifeSeconds: maxLife(),
  });
};

// ------------------------------------------------------------------ parameters
// Out of range is a 400 here, not clamped: a token that quietly lives for less time than
// the test asked for fails later, somewhere else.
function whole(req, name, dflt, lo, hi) {
  const n = req.integer(name, { dflt, whole: true });
  if (n < lo || n > hi) throw new ApiError(400, `'${name}' must be from ${lo} to ${hi}.`, { received: n, minimum: lo, maximum: hi });
  return n;
}

function choice(req, name, allowed, dflt) {
  const v = req.text(name);
  if (v === undefined) return dflt;
  const hit = allowed.find((a) => a.toLowerCase() === v.toLowerCase());
  if (!hit) throw new ApiError(400, `'${name}' must be one of: ${allowed.join(', ')}.`, { received: v, allowed });
  return hit;
}

function kidParam(req) {
  const v = req.text('kid');
  if (v !== undefined && !KID_RE.test(v)) throw new ApiError(400, "'kid' must be 1-200 visible ASCII characters.", { received: v });
  return v;
}

function b64text(req, name) {
  const v = req.text(name);
  if (v === undefined) return undefined;
  const s = v.replace(/ /g, '+').replace(/-/g, '+').replace(/_/g, '/').replace(/=+$/, '');
  if (!/^[A-Za-z0-9+/]*$/.test(s) || s.length % 4 === 1) throw new ApiError(400, `'${name}' is not valid base64.`);
  return Buffer.from(s, 'base64');
}

// The POST body, or its base64 parameter on a GET.
function payload(req, name, what) {
  const body = req.bodyBuffer();
  const given = b64text(req, name);
  if (body.length && given !== undefined) throw new ApiError(400, `Send ${what} as the body or as '${name}', not both.`);
  const buf = body.length ? body : given;
  if (!buf || !buf.length) throw new ApiError(400, `Missing ${what}: POST it as the body, or pass it in '${name}' (base64).`);
  if (buf.length > MAX_BODY) throw new ApiError(400, `${what[0].toUpperCase()}${what.slice(1)} is over ${MAX_BODY / 1024} KB.`, { bytes: buf.length });
  return buf;
}

function jsonObject(buf, what) {
  let v;
  try { v = JSON.parse(buf.toString('utf8').replace(/^\uFEFF/, '')); } catch (e) {
    throw new ApiError(400, `${what} must be a JSON object.`, { hint: String(e.message).slice(0, 160) });
  }
  if (!v || typeof v !== 'object' || Array.isArray(v)) throw new ApiError(400, `${what} must be a JSON object, e.g. {"sub": "ann"}.`);
  return v;
}

function refParam(req) {
  const ref = req.text('ref', { required: true });
  if (!REF_RE.test(ref)) {
    throw new ApiError(400, "'ref' is not a signing reference: keys/save and keys/create return one (j and 40 hex digits).",
      ID_RE.test(ref) ? { hint: 'this looks like the public id, which cannot sign' } : {});
  }
  return ref;
}

// ------------------------------------------------------------------ keys
const idOf = (ref) => crypto.createHash('sha256').update('jwt-id:' + ref).digest('hex').slice(0, 20);
const wrapKey = (ref) => Buffer.from(crypto.hkdfSync('sha256', ref, '', 'jwt-private-key', 32));

function seal(ref, id, der) {
  const iv = crypto.randomBytes(12);
  const c = crypto.createCipheriv('aes-256-gcm', wrapKey(ref), iv).setAAD(Buffer.from(id));
  const body = Buffer.concat([c.update(der), c.final()]);
  return Buffer.concat([iv, c.getAuthTag(), body]).toString('base64');
}

function unseal(ref, id, sealed) {
  const b = Buffer.from(sealed, 'base64');
  const d = crypto.createDecipheriv('aes-256-gcm', wrapKey(ref), b.subarray(0, 12)).setAAD(Buffer.from(id));
  d.setAuthTag(b.subarray(12, 28));
  return crypto.createPrivateKey({ key: Buffer.concat([d.update(b.subarray(28)), d.final()]), format: 'der', type: 'pkcs8' });
}

// The algorithms a key can sign with, the first being its default.
function algsFor(key) {
  const d = key.asymmetricKeyDetails || {};
  if (key.asymmetricKeyType === 'rsa') {
    if (d.modulusLength < 2048 || d.modulusLength > 4096) {
      throw new ApiError(400, `RSA keys must be 2048 to 4096 bits; this one is ${d.modulusLength}.`);
    }
    return RSA_ALGS;
  }
  if (key.asymmetricKeyType === 'ec' && CURVE_ALG[d.namedCurve]) return [CURVE_ALG[d.namedCurve]];
  if (key.asymmetricKeyType === 'ed25519') return ['EdDSA'];
  throw new ApiError(400, 'Not a kind of key this service signs with.', {
    received: [key.asymmetricKeyType, d.namedCurve].filter(Boolean).join(' '),
    allowed: ['RSA 2048-4096', 'EC P-256', 'EC P-384', 'EC P-521', 'Ed25519'],
  });
}

const PEM_RE = /-----BEGIN ([A-Z0-9 ]+)-----([\s\S]*?)-----END \1-----/g;

// A private key as people hold them: PEM (PKCS#8, PKCS#1, SEC1, encrypted), a JWK, a JWKS
// with one private key, or DER in base64. Returns { key, kid, alg }.
function readPrivateKey(buf, password) {
  let text = buf.toString('utf8').replace(/^\uFEFF/, '').trim();
  const bad = (msg, extra) => { throw new ApiError(400, msg, extra); };
  if (text.startsWith('{')) {
    let jwk = jsonObject(Buffer.from(text), 'The JWK');
    if (Array.isArray(jwk.keys)) {
      const priv = jwk.keys.filter((k) => k && k.d);
      if (priv.length !== 1) bad(`The key set holds ${priv.length} private keys; send one.`);
      [jwk] = priv;
    }
    if (jwk.kty === 'oct') bad('This is a shared secret (kty oct), not a private key. Only key pairs are kept here.');
    if (!jwk.d) bad('This JWK is a public key: it has no "d". Signing needs the private key.');
    try { return { key: crypto.createPrivateKey({ key: jwk, format: 'jwk' }), kid: jwk.kid, alg: jwk.alg }; } catch (e) {
      return bad('The JWK is not a usable private key.', { hint: String(e.message).slice(0, 160) });
    }
  }
  if (!text.includes('-----BEGIN') && /^[A-Za-z0-9+/_=\s-]+$/.test(text)) {
    const der = Buffer.from(text.replace(/\s/g, '').replace(/-/g, '+').replace(/_/g, '/'), 'base64');
    if (der.toString('latin1').includes('-----BEGIN')) text = der.toString('utf8');      // PEM, in base64
    else {
      for (const type of ['pkcs8', 'pkcs1', 'sec1']) {
        try { return { key: crypto.createPrivateKey({ key: der, format: 'der', type }) }; } catch (e) { /* the next form */ }
      }
    }
  }
  text = text.replace(/\\r/g, '').replace(/\\n/g, '\n');       // "\n" written out, as in .env and JSON files
  const blocks = [...text.matchAll(PEM_RE)];
  const block = blocks.find((b) => b[1].includes('PRIVATE KEY'));
  if (!block) {
    const pub = blocks.find((b) => /PUBLIC KEY|CERTIFICATE/.test(b[1]));
    if (pub) bad(`This is a ${pub[1].toLowerCase()}, not a private key.`);
    bad('No private key found. Send the text of a PEM key file, or a JWK.', {
      hint: 'for a .pfx or .p12 file: openssl pkcs12 -in file.pfx -nocerts -nodes -out key.pem' });
  }
  // curl -d removes line breaks: put them back. (A legacy encrypted PEM has header lines: left alone.)
  const legacy = /Proc-Type|DEK-Info/.test(block[2]);
  const pem = legacy ? block[0]
    : `-----BEGIN ${block[1]}-----\n${block[2].replace(/\s/g, '').replace(/(.{64})/g, '$1\n').trim()}\n-----END ${block[1]}-----\n`;
  const encrypted = legacy || block[1].includes('ENCRYPTED');
  if (encrypted && password === undefined) {
    throw new ApiError(422, 'The private key is encrypted: pass its password.', { passwordRequired: true });
  }
  try { return { key: crypto.createPrivateKey({ key: pem, format: 'pem', passphrase: password }) }; } catch (e) {
    if (encrypted) throw new ApiError(422, 'The private key could not be decrypted with that password.', { passwordIncorrect: true });
    return bad('The PEM text is not a usable private key.', { hint: String(e.message).slice(0, 160) });
  }
}

// RFC 7638: the same key always gets the same kid.
function thumbprint(jwk) {
  const fields = { RSA: ['e', 'kty', 'n'], EC: ['crv', 'kty', 'x', 'y'], OKP: ['crv', 'kty', 'x'] }[jwk.kty];
  return crypto.createHash('sha256').update(JSON.stringify(Object.fromEntries(fields.map((f) => [f, jwk[f]])))).digest('base64url');
}

async function keep(req, key, { kid, alg, origin }) {
  const allowed = algsFor(key);
  if (alg && !allowed.includes(alg)) throw new ApiError(400, `This key cannot sign with ${alg}.`, { received: alg, allowed });
  const pub = crypto.createPublicKey(key);
  const jwk = pub.export({ format: 'jwk' });
  const ref = 'j' + crypto.randomBytes(20).toString('hex');
  const id = idOf(ref);
  const item = {
    id, part: PART,
    kid: kid || thumbprint(jwk),
    alg: alg || allowed[0],
    origin,
    publicKeyPem: pub.export({ format: 'pem', type: 'spki' }),
    jwk: JSON.stringify(jwk),
    sealed: seal(ref, id, key.export({ format: 'der', type: 'pkcs8' })),
    createdTime: nowSeconds(),
  };
  await dynamo().put({ TableName: TABLE(), Item: item });
  return { ref, ...describe(req, item),
    comment: 'Keep ref: it is shown only now, cannot be recovered, and is all anyone needs to sign with this key.' };
}

function describe(req, item) {
  const issuer = `${baseUrl(req.event)}/jwt/${item.id}`;
  const jwk = JSON.parse(item.jwk);
  return {
    id: item.id, kid: item.kid, alg: item.alg,
    algorithms: algsFor(crypto.createPublicKey(item.publicKeyPem)),
    keyType: jwk.kty, curve: jwk.crv || null, bits: jwk.n ? Buffer.from(jwk.n, 'base64url').length * 8 : null,
    origin: item.origin, createdTime: item.createdTime,
    issuer, jwksUrl: `${issuer}/jwks.json`, openidConfigurationUrl: `${issuer}/.well-known/openid-configuration`,
    publicKeyJwk: publicJwk(item), publicKeyPem: item.publicKeyPem,
  };
}

const publicJwk = (item) => ({ ...JSON.parse(item.jwk), kid: item.kid, use: 'sig', alg: item.alg });

async function load(id) {
  const r = ID_RE.test(id) ? await dynamo().get({ TableName: TABLE(), Key: { id, part: PART }, ConsistentRead: true }) : {};
  if (!r.Item) throw new ApiError(404, 'No such key: it was deleted, or never existed.');
  return r.Item;
}

// The key a caller names by its public id or its ref. 400 when neither is given.
function idParam(req) {
  if (req.text('ref') !== undefined) return idOf(refParam(req));
  const id = req.text('id');
  if (id === undefined) return undefined;
  if (!ID_RE.test(id.toLowerCase())) throw new ApiError(400, "'id' must be a key's public id (20 hex digits).", { received: id });
  return id.toLowerCase();
}

async function keysSave(req) {
  const kid = kidParam(req);
  const alg = choice(req, 'alg', ALGS);
  const read = readPrivateKey(payload(req, 'privatekey64', 'the private key'), req.qs.password || undefined);
  const jwkAlg = ALGS.includes(read.alg) ? read.alg : undefined;
  const jwkKid = typeof read.kid === 'string' && KID_RE.test(read.kid) ? read.kid : undefined;
  return respond(200, await keep(req, read.key, { kid: kid || jwkKid, alg: alg || jwkAlg, origin: 'saved' }));
}

async function keysCreate(req) {
  const kid = kidParam(req);
  const alg = choice(req, 'alg', ALGS, 'RS256');
  const bits = Number(choice(req, 'bits', ['2048', '3072', '4096'], '2048'));
  if (req.text('bits') !== undefined && !RSA_ALGS.includes(alg)) throw new ApiError(400, `'bits' is for RSA keys; ${alg} has a fixed size.`);
  const key = await generate(alg, bits);
  const out = await keep(req, key, { kid, alg, origin: 'created' });
  return respond(200, { ...out, privateKeyPem: key.export({ format: 'pem', type: 'pkcs8' }) });
}

function generate(alg, bits = 2048) {
  const [type, options] = RSA_ALGS.includes(alg) ? ['rsa', { modulusLength: bits }]
    : ALG_CURVE[alg] ? ['ec', { namedCurve: ALG_CURVE[alg] }] : ['ed25519', {}];
  return new Promise((ok, fail) => crypto.generateKeyPair(type, options, (e, pub, priv) => (e ? fail(e) : ok(priv))));
}

async function keysGet(req) {
  const id = idParam(req);
  if (id === undefined) throw new ApiError(400, "Missing required query parameter 'id' (or 'ref').");
  return respond(200, describe(req, await load(id)));
}

async function keysDelete(req) {
  const id = idOf(refParam(req));
  await load(id);
  await dynamo().delete({ TableName: TABLE(), Key: { id, part: PART } });
  return respond(200, { id, deleted: true });
}

function keysUpload(req) {
  return raw(200, page(`${baseUrl(req.event)}/jwt`), 'text/html; charset=utf-8');
}

// ------------------------------------------------------------------ what a relying party fetches
const CACHE = { 'Cache-Control': 'public, max-age=300' };

async function jwks(req) {
  return respond(200, { keys: [publicJwk(await load(req.event.jwtId))] }, CACHE);
}

async function openidConfiguration(req) {
  const item = await load(req.event.jwtId);
  const issuer = `${baseUrl(req.event)}/jwt/${item.id}`;
  return respond(200, {
    issuer,
    jwks_uri: `${issuer}/jwks.json`,
    // Required by the specification, and some libraries refuse a document without it. Nothing
    // answers there: this service signs tokens, it has no sign-in page.
    authorization_endpoint: `${issuer}/authorize`,
    response_types_supported: ['id_token'],
    subject_types_supported: ['public'],
    id_token_signing_alg_values_supported: describe(req, item).algorithms,
    claims_supported: ['iss', 'sub', 'aud', 'exp', 'nbf', 'iat', 'jti'],
  }, CACHE);
}

// ------------------------------------------------------------------ sign
const b64json = (o) => Buffer.from(JSON.stringify(o)).toString('base64url');

function signature(alg, key, data) {
  if (alg === 'EdDSA') return crypto.sign(null, Buffer.from(data), key);
  return crypto.sign('sha' + alg.slice(2), Buffer.from(data), signOptions(alg, key));
}

function signOptions(alg, key) {
  if (alg.startsWith('PS')) return { key, padding: crypto.constants.RSA_PKCS1_PSS_PADDING, saltLength: crypto.constants.RSA_PSS_SALTLEN_DIGEST };
  if (alg.startsWith('ES')) return { key, dsaEncoding: 'ieee-p1363' };
  return { key };
}

function numericDate(claims, name) {
  const v = claims[name];
  if (typeof v !== 'number' || !Number.isFinite(v)) {
    throw new ApiError(400, `The claim '${name}' must be a number: UTC epoch seconds.`, { received: v });
  }
  return v;
}

// iat, nbf, exp, jti and iss are filled in unless given; null leaves one out - except exp,
// because a token that never expires would get round the cap on life.
function buildClaims(req, given, issuer) {
  const now = nowSeconds();
  const max = maxLife();
  const life = whole(req, 'life', defaultLife(), -max, max);
  const delay = whole(req, 'delay', 0, 0, max);
  if (life === 0) throw new ApiError(400, "'life' cannot be 0: use a positive number, or a negative one for a token that has already expired.");
  let exp;
  if (given.exp !== undefined) {
    if (given.exp === null) throw new ApiError(400, 'A token must expire: exp cannot be left out.');
    if (req.text('life') !== undefined || delay) throw new ApiError(400, "Give the claim 'exp' or the parameters 'life' and 'delay', not both.");
    exp = numericDate(given, 'exp');
  } else {
    if (life < 0 && delay) throw new ApiError(400, "'delay' cannot be used with a negative 'life'.");
    exp = now + delay + life;
  }
  if (exp > now + max) {
    throw new ApiError(400, `This deployment signs tokens for at most ${max} seconds from now.`, { received: exp - now, maximum: max });
  }
  const start = exp <= now ? exp - HOUR : now;        // an expired token was valid once
  const filled = { iss: issuer, iat: start, nbf: exp <= now ? start : now + delay, exp, jti: crypto.randomUUID() };
  const claims = { ...filled, ...given, exp };
  for (const n of ['iat', 'nbf']) if (given[n] !== undefined && given[n] !== null) numericDate(given, n);
  for (const n of Object.keys(filled)) if (claims[n] === null) delete claims[n];
  return { claims, now };
}

const strangers = {};       // corrupt=key: a key pair per algorithm that no JWKS publishes

async function sign(req) {
  const ref = refParam(req);
  const wanted = choice(req, 'alg', ALGS);
  const corrupt = choice(req, 'corrupt', CORRUPT, null);
  const format = choice(req, 'format', ['json', 'token'], 'json');
  const typ = req.text('typ', { dflt: 'JWT' });
  whole(req, 'life', defaultLife(), -maxLife(), maxLife());    // a bad parameter is a 400 whatever ref is
  whole(req, 'delay', 0, 0, maxLife());
  const extra = b64text(req, 'header64');
  const header64 = extra === undefined ? {} : jsonObject(extra, "'header64'");
  if ('alg' in header64) throw new ApiError(400, "Set the algorithm with 'alg', not in 'header64'.");

  const id = idOf(ref);
  const item = await load(id);
  const allowed = algsFor(crypto.createPublicKey(item.publicKeyPem));
  const alg = wanted || item.alg;
  if (!allowed.includes(alg)) throw new ApiError(400, `This key cannot sign with ${alg}.`, { received: alg, allowed });

  const given = jsonObject(payload(req, 'claims64', 'the claims'), 'The claims');
  const { claims, now } = buildClaims(req, given, `${baseUrl(req.event)}/jwt/${id}`);

  const header = { alg, typ, kid: item.kid, ...header64 };
  for (const k of Object.keys(header)) if (header[k] === null) delete header[k];
  if (corrupt === 'kid') header.kid = 'unknown-' + crypto.randomBytes(6).toString('hex');
  if (corrupt === 'none') header.alg = 'none';

  let key = unseal(ref, id, item.sealed);
  if (corrupt === 'key') {
    strangers[alg] = strangers[alg] || await generate(alg);
    key = strangers[alg];
  }
  const signed = `${b64json(header)}.${b64json(claims)}`;
  let sig = corrupt === 'none' ? Buffer.alloc(0) : signature(alg, key, signed);
  if (corrupt === 'signature') { sig = Buffer.from(sig); sig[sig.length >> 1] ^= 0xff; }
  const sent = corrupt === 'payload' ? { ...claims, tampered: true } : claims;
  const token = `${b64json(header)}.${b64json(sent)}.${sig.toString('base64url')}`;
  if (format === 'token') return raw(200, token, 'text/plain; charset=utf-8');

  const warnings = [];
  if (corrupt) warnings.push(`corrupt=${corrupt}: the application must reject this token.`);
  if (claims.exp <= now) warnings.push('The token has already expired: the application must reject it.');
  if (typeof claims.nbf === 'number' && claims.nbf > now) warnings.push(`The token is not valid for another ${Math.ceil(claims.nbf - now)} seconds.`);
  if (alg !== item.alg) warnings.push(`Signed with ${alg}, but the JWKS lists this key for ${item.alg}: a strict application will refuse it.`);
  for (const n of ['sub', 'aud']) if (claims[n] === undefined) warnings.push(`No '${n}' claim: OpenID Connect ID tokens must have one.`);
  return respond(200, {
    id, kid: header.kid === undefined ? null : header.kid, alg: header.alg, token,
    header, claims: sent, issuedTime: now, expiresTime: claims.exp, lifeSeconds: claims.exp - now,
    corrupt, warnings,
  });
}

// ------------------------------------------------------------------ verify
function decodePart(s) {
  try {
    const v = JSON.parse(Buffer.from(s, 'base64url').toString('utf8'));
    return v && typeof v === 'object' && !Array.isArray(v) ? v : null;
  } catch (e) { return null; }
}

async function verify(req) {
  let id = idParam(req);
  const leeway = whole(req, 'leeway', 0, 0, 300);
  const body = req.bodyBuffer().toString('utf8').trim();
  const param = req.text('token');
  if (body && param !== undefined) throw new ApiError(400, "Send the token as the body or as 'token', not both.");
  const token = (body || param || '').replace(/^Bearer\s+/i, '');
  if (!token) throw new ApiError(400, "Missing the token: POST it as the body, or pass it in 'token'.");
  if (token.length > 2 * MAX_BODY) throw new ApiError(400, 'The token is too long.');

  const parts = token.split('.');
  const header = parts.length === 3 ? decodePart(parts[0]) : null;
  const claims = parts.length === 3 ? decodePart(parts[1]) : null;
  if (id === undefined) {
    const own = `${baseUrl(req.event)}/jwt/`;
    const iss = claims && typeof claims.iss === 'string' ? claims.iss : '';
    if (iss.startsWith(own) && ID_RE.test(iss.slice(own.length))) id = iss.slice(own.length);
    else throw new ApiError(400, "Missing required query parameter 'id' (or 'ref'): the token's issuer does not say which key to check it with.");
  }
  const item = await load(id);
  const reasons = [];
  let signatureValid = false;
  const now = nowSeconds();
  if (!header || !claims) reasons.push('malformed: not three base64url parts holding JSON objects');
  else {
    const pub = crypto.createPublicKey(item.publicKeyPem);
    if (!algsFor(pub).includes(header.alg)) reasons.push(`algorithm: ${JSON.stringify(header.alg)} is not one this key signs with`);
    else {
      const data = Buffer.from(`${parts[0]}.${parts[1]}`);
      const sig = Buffer.from(parts[2], 'base64url');
      signatureValid = header.alg === 'EdDSA' ? crypto.verify(null, data, pub, sig)
        : crypto.verify('sha' + header.alg.slice(2), data, signOptions(header.alg, pub), sig);
      if (!signatureValid) reasons.push('signature: not made by this key, or the token was changed');
    }
    if (header.kid !== undefined && header.kid !== item.kid) reasons.push('kid: the JWKS has no such key');
    if (typeof claims.exp !== 'number') reasons.push('exp: missing or not a number');
    else if (claims.exp + leeway <= now) reasons.push(`exp: expired ${Math.floor(now - claims.exp)} seconds ago`);
    if (typeof claims.nbf === 'number' && claims.nbf - leeway > now) reasons.push(`nbf: not valid for another ${Math.ceil(claims.nbf - now)} seconds`);
    const iss = req.text('iss');
    if (iss !== undefined && claims.iss !== iss) reasons.push('iss: not the issuer asked for');
    const aud = req.text('aud');
    if (aud !== undefined && ![].concat(claims.aud).includes(aud)) reasons.push('aud: does not include the audience asked for');
  }
  return respond(200, { id, valid: reasons.length === 0, signatureValid, reasons, header, claims, checkedTime: now });
}
