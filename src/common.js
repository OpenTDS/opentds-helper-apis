// Shared request/response helpers for the Node.js v1 services (lists).
// Mirrors common.py so both runtimes behave identically - see
// docs/CONVENTIONS.md.

// Universal namespace/item key rule. '#' is excluded on purpose: the lists
// storage layer uses it as its shard delimiter.
const KEY_RE = /^[A-Za-z0-9+][A-Za-z0-9._:@+=-]{0,127}$/;
const KEY_RULE = '1-128 characters: letters, digits and . _ - : @ + =, starting with ' +
  'a letter, digit or + (send + as %2B in a query string)';

const TRUE = ['1', 'true', 'yes', 'on', 'y', 't'];
const FALSE = ['0', 'false', 'no', 'off', 'n', 'f', ''];

const CORS = {
  'Access-Control-Allow-Origin': '*',
  'Access-Control-Allow-Methods': 'GET,POST,PUT,PATCH,DELETE,OPTIONS,HEAD',
  // '*' does not cover Authorization (Fetch standard): a page needs it named to call idp userinfo.
  'Access-Control-Allow-Headers': '*, Authorization',
  'Access-Control-Expose-Headers': '*',
};

// Build stamp: every function carries the same BUILD_ID / BUILD_COMMIT /
// DEPLOYED_TIME (deploy.ps1 or Terraform), returned as the X-Build header -
// mirrors build_info() in common.py. The contract version is in version.json.
let BUILD;
function buildInfo() {
  if (!BUILD) {
    let version = null;
    try { version = require('./version.json').version; } catch (e) { version = null; }
    const deployed = parseInt(process.env.DEPLOYED_TIME || '0', 10);
    BUILD = {
      version,
      build: process.env.BUILD_ID || 'dev',
      commit: process.env.BUILD_COMMIT || null,
      deployedTime: Number.isFinite(deployed) && deployed > 0 ? deployed : null,
    };
  }
  return { ...BUILD };
}

const buildHeaders = () => ({ 'X-Build': buildInfo().build });

class ApiError extends Error {
  constructor(status, message, extra = {}) {
    super(message);
    this.status = status;
    this.extra = extra;
  }
}

function respond(status, obj, headers = {}) {
  return {
    statusCode: status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...CORS,
      ...buildHeaders(),
      ...headers,
    },
    body: JSON.stringify(obj, null, 2),
  };
}

function raw(status, body, contentType, headers = {}) {
  return {
    statusCode: status,
    headers: { 'Content-Type': contentType, 'Cache-Control': 'no-store', ...CORS, ...buildHeaders(), ...headers },
    body,
  };
}

// AWS error messages name the account, roles, functions and tables
// ("User: arn:aws:sts::123456789012:assumed-role/..."). Scrub them from every
// error we return. 'received' and the like echo the caller's own input: left alone.
const ARN_RE = /arn:aws[a-z-]*:[A-Za-z0-9-]*:[A-Za-z0-9-]*:(\d{12})?:[^\s"',;)]*/g;
const ACCOUNT_RE = /(?<!\d)\d{12}(?!\d)/g;
const SCRUB_KEYS = new Set(['error', 'detail', 'hint', 'message']);

function scrub(text) {
  if (typeof text !== 'string') return text;
  return text.replace(ARN_RE, '<aws-resource>').replace(ACCOUNT_RE, '<account>');
}

function scrubValue(v) {
  if (typeof v === 'string') return scrub(v);
  if (Array.isArray(v)) return v.map(scrubValue);
  if (v && typeof v === 'object') return Object.fromEntries(Object.entries(v).map(([k, x]) => [k, scrubValue(x)]));
  return v;
}

function error(status, message, extra = {}) {
  const body = { error: scrub(message), status };
  for (const [k, v] of Object.entries(extra || {})) body[k] = SCRUB_KEYS.has(k) ? scrubValue(v) : v;
  return respond(status, body);
}

// The last-resort 500: full details to the log, none to the caller.
function internalError(event, e) {
  const rid = (event && event.requestContext && event.requestContext.requestId) || '';
  console.error(`INTERNAL_ERROR requestId=${rid}`, e);
  const extra = { errorType: (e && e.name) || 'Error' };
  const code = e && (e.Code || e.code || (e.$metadata && e.name));
  if (code && typeof code === 'string') extra.code = code;
  if (rid) extra.requestId = rid;
  return error(500, 'Internal error. The details are in the service log' + (rid ? ' under this requestId.' : '.'), extra);
}

// Request wrapper: lower-cased parameter names, typed accessors.
class Req {
  constructor(event, service) {
    this.event = event;
    this.service = service;
    this.method = String(event.httpMethod || 'GET').toUpperCase();
    let proxy = (event.pathParameters && event.pathParameters.proxy) || '';
    if (!proxy) {
      // Static resource (no {proxy+}): take the action from the resource path.
      const res = String(event.resource || '').split('/').filter(Boolean);
      if (res.length > 1 && res[0].toLowerCase() === service && !res[res.length - 1].includes('{')) {
        proxy = res.slice(1).join('/');
      }
    }
    this.action = proxy.toLowerCase().split('/').filter(Boolean).join('/');
    this.qs = {};
    for (const [k, v] of Object.entries(event.queryStringParameters || {})) {
      this.qs[String(k).toLowerCase()] = v;
    }
    this.headers = {};
    for (const [k, v] of Object.entries(event.headers || {})) {
      this.headers[String(k).toLowerCase()] = v;
    }
  }

  text(name, { required = false, dflt = undefined } = {}) {
    const v = this.qs[name];
    if (v === undefined || v === null || String(v).trim() === '') {
      if (required) throw new ApiError(400, `Missing required query parameter '${name}'.`);
      return dflt;
    }
    return String(v).trim();
  }

  key(name = 'key', { required = true } = {}) {
    const v = this.text(name, { required });
    if (v === undefined) return undefined;
    if (!KEY_RE.test(v)) throw new ApiError(400, `'${name}' must be ${KEY_RULE}.`, { received: v });
    return v;
  }

  boolean(name, dflt = false) {
    const v = this.qs[name];
    if (v === undefined || v === null) return dflt;
    const s = String(v).trim().toLowerCase();
    if (TRUE.includes(s)) return true;
    if (FALSE.includes(s)) return s ? false : dflt;
    throw new ApiError(400, `'${name}' must be true or false.`, { received: v });
  }

  // A fraction is truncated (wait=1.5 is 1) unless whole is set, which makes it a 400.
  integer(name, { dflt = undefined, lo = undefined, hi = undefined, whole = false } = {}) {
    const v = this.qs[name];
    if (v === undefined || v === null || String(v).trim() === '') return dflt;
    const given = Number(String(v).trim());
    const n = Math.trunc(given);
    if (!Number.isFinite(n) || (whole && n !== given)) throw new ApiError(400, `'${name}' must be a whole number.`, { received: v });
    if (lo !== undefined && n < lo) return lo;
    if (hi !== undefined && n > hi) return hi;
    return n;
  }

  bodyBuffer() {
    const b = this.event.body || '';
    return this.event.isBase64Encoded ? Buffer.from(b, 'base64') : Buffer.from(b, 'utf8');
  }
}

// Route an API Gateway proxy event. routes: { 'pop': fn(req), 'vars/get': fn, ... }
async function run(event, service, routes, index = {}) {
  const res = await runRoute(event, service, routes, index);
  contractLog(event, service, res);
  return res;
}

// Test-only: with CONTRACT_LOG set, append each response to that file so
// tests/test_zz_contract.py can check it against the OpenAPI document.
function contractLog(event, service, res) {
  const log = process.env.CONTRACT_LOG;
  if (!log) return;
  const proxy = String((event.pathParameters || {}).proxy || '');
  const path = '/' + [service, ...proxy.toLowerCase().split('/').filter(Boolean)].join('/');
  require('node:fs').appendFileSync(log, JSON.stringify({
    path, method: String(event.httpMethod || 'GET').toUpperCase(),
    status: res.statusCode, headers: res.headers || {},
    body: res.isBase64Encoded ? null : res.body,
  }) + '\n');
}

async function runRoute(event, service, routes, index = {}) {
  try {
    if (String(event.httpMethod || '').toUpperCase() === 'OPTIONS') return raw(204, '', 'text/plain');
    const req = new Req(event, service);
    if (!req.action) {
      return respond(200, { service, actions: Object.keys(routes).sort(), ...index });
    }
    const fn = routes[req.action];
    if (!fn) {
      return error(404, `Unknown action '${req.action}' for service '${service}'.`,
        { actions: Object.keys(routes).sort() });
    }
    return await fn(req);
  } catch (e) {
    if (e instanceof ApiError) return error(e.status, e.message, e.extra);
    return internalError(event, e);
  }
}

function baseUrl(event) {
  if (process.env.BASE_URL) return process.env.BASE_URL.replace(/\/+$/, '');
  const h = event.headers || {};
  const host = h.Host || h.host || '';
  return host ? `https://${host}/v1` : '/v1';
}

const nowSeconds = () => Math.floor(Date.now() / 1000);

module.exports = {
  scrub,
  KEY_RE, KEY_RULE, ApiError, Req, respond, raw, error, run, baseUrl, nowSeconds, buildInfo,
};
