// ============================================================================
// OpenTDS (opentdstest.com) - single-script DevWeb LOAD test
//
// One virtual user = one test engineer using the helper API the way an
// AI-generated end-to-end test would: every main path is exercised with
// several of its endpoints, in one fixed sequence, every iteration.
//
//   health -> lists -> names -> lock -> totp -> qr -> webhook -> sms -> recon
//          -> mail/attachments -> voice -> perf -> trace
//
// EXCLUDED on purpose: everything that sends or receives email
// (mail/send, mail/pop, mail/reset, mail/clear) - SES is still in sandbox.
// mail/attachments/* (PDF generation, text extraction, search, compare, store)
// sends no email and is included; switch it off with includeAttachments=false.
// Also excluded: sms/send (real texts, costs money) and sms/receive (needs the
// capture device key).
//
// Transaction names: <path with / as _>_<Action>, e.g. lists_push_Seed,
// mail_attachments_make_GeneratePdf, voice_listen_Transcribe.
//
// CONTINUES ON ERROR: a failed request fails only its own transaction (logged
// with method, URL, status and the start of the body). Steps that need a value
// from a failed step are skipped and counted, never crash the iteration.
//
// Settings (user arguments - user_args.json in this folder, or the scenario):
//   baseUrl            https://api.opentdstest.com/v1
//   runId              key prefix shared by all Vusers of a run
//                      (default: ld<UTC yyyymmddHH>, so generators started in
//                      the same hour share it - set it explicitly for a video)
//   thinkTime          seconds to sleep between services (default 0 = flat out)
//   longPollSeconds    wait= used on webhook/list and sms/get (default 5)
//   pdfKb              size of the generated PDF (default 40)
//   includeAttachments true | false (default true)
//   includeVoice       true | false (default true)
//   includeTrace       true | false (default true)
//   logFailures        true | false (default true)
// ============================================================================

// ---------------------------------------------------------------- settings
function arg(name, dflt) {
  const a = (load.config.user && load.config.user.args) || {};
  return a[name] !== undefined && a[name] !== null && a[name] !== '' ? a[name] : dflt;
}
function flag(name, dflt) {
  const v = arg(name, dflt);
  return v === true || String(v).toLowerCase() === 'true' || String(v) === '1';
}

const CONFIG = {
  baseUrl: String(arg('baseUrl', 'https://api.opentdstest.com/v1')).replace(/\/+$/, ''),
  runId: String(arg('runId', '')),
  thinkTime: Number(arg('thinkTime', 0)),
  longPoll: Number(arg('longPollSeconds', 5)),
  pdfKb: Number(arg('pdfKb', 40)),
  includeAttachments: flag('includeAttachments', true),
  includeVoice: flag('includeVoice', true),
  includeTrace: flag('includeTrace', true),
  logFailures: flag('logFailures', true),
};

// Fixed phrases: voice/say and voice/listen are content-addressed, so after the
// first synthesis/transcription of each phrase every Vuser reads the cached
// audio and words. Load stays on Lambda/S3/DynamoDB, and Polly/Transcribe
// spend stays at a few cents for the whole test.
const PHRASES = [
  'When is my next appointment?',
  'I would like to book a consultation for next Tuesday afternoon.',
  'Can you please confirm my reference number?',
  'I need to update my phone number and email address.',
  'Thank you, that is everything for today.',
];

const BASE32 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567';

// Every status is checked here, so DevWeb must not abort on a 4xx/5xx.
load.WebRequest.defaults.returnBody = true;
load.WebRequest.defaults.handleHTTPError = () => false;

// ---------------------------------------------------------------- state
const VU = {
  run: null,          // run prefix
  base: null,         // <run>.u<vuser>
  logins: null,       // per-Vuser cyclepop pool
  totpKey: null, totpUser: null, totpSecret: null,
  templateKey: null,  // saved PDF to compare against
  lastTraceId: null,  // from the previous iteration's health/get
  skipped: 0,
};
const userId = () => load.config.user.userId;
const iteration = () => load.config.runtime.iteration;

// ---------------------------------------------------------------- HTTP
function enc(v) { return encodeURIComponent(String(v)); }
function qs(query) {
  if (!query) return '';
  const parts = [];
  for (const [k, v] of Object.entries(query)) {
    if (v === undefined || v === null) continue;
    parts.push(`${enc(k)}=${enc(v)}`);
  }
  return parts.length ? '?' + parts.join('&') : '';
}
function b64(s) { return load.utils.base64Encode(String(s)); }

function send(o) {
  const url = CONFIG.baseUrl + o.path + qs(o.query);
  const req = { url, method: o.method || 'GET', headers: o.headers || {}, returnBody: true,
                handleHTTPError: () => false };
  if (o.body !== undefined) req.body = o.body;
  const res = new load.WebRequest(req).sendSync();
  let json = res.jsonBody;
  if (json === undefined && typeof res.body === 'string') {
    try { json = JSON.parse(res.body); } catch (e) { json = undefined; }
  }
  return { status: res.status, body: res.body, json, url, method: req.method };
}

// ---------------------------------------------------------------- transactions
// One request = one transaction. Returns the parsed JSON (or {} for non-JSON)
// on success, null on failure. Never throws.
function tx(name, o, check) {
  const t = new load.Transaction(name);
  t.start();
  let r = null;
  try {
    r = send(o);
    const want = o.expect || [200];
    if (!want.includes(r.status)) throw new Error(`HTTP ${r.status}, expected ${want.join('/')}`);
    const b = r.json || {};
    if (check) check(b, r);
    t.stop(load.TransactionStatus.Passed);
    return b;
  } catch (e) {
    t.stop(load.TransactionStatus.Failed);
    if (CONFIG.logFailures) {
      const body = r && typeof r.body === 'string' ? r.body.slice(0, 300).replace(/\s+/g, ' ') : '';
      const where = r ? `[${r.method} ${r.url} -> ${r.status}]` : `[${o.method || 'GET'} ${o.path}]`;
      load.log(`FAILED ${name} u${userId()} i${iteration()}: ${e.message} ${where} ${body}`, load.LogLevel.warning);
    }
    return null;
  }
}
function must(cond, msg) { if (!cond) throw new Error('check failed: ' + msg); }
function skip(name, why) {
  VU.skipped++;
  load.log(`SKIPPED ${name} u${userId()} i${iteration()}: ${why}`, load.LogLevel.info);
}
// A service block: a bug in one block (or an unexpected body) never stops the
// rest of the iteration.
function block(label, fn) {
  try { fn(); } catch (e) { load.log(`BLOCK ${label} u${userId()} i${iteration()} error: ${e.message}`, load.LogLevel.error); }
  if (CONFIG.thinkTime > 0) load.sleep(CONFIG.thinkTime);
}

// ---------------------------------------------------------------- helpers
function utcStamp() {
  const d = new Date();
  const p = (n) => String(n).padStart(2, '0');
  return `${d.getUTCFullYear()}${p(d.getUTCMonth() + 1)}${p(d.getUTCDate())}${p(d.getUTCHours())}`;
}
function digits(n) { return load.utils.randomString(n, { letters: false, digits: true }); }
function base32(n) { let s = ''; for (let i = 0; i < n; i++) s += BASE32[Math.floor(Math.random() * 32)]; return s; }
function iterKey(label) { return `${VU.base}.i${iteration()}.${label}`; }
function nowMs() { return Date.now(); }

// ============================================================================
// initialize - per Vuser seed data (runs once per Vuser)
// ============================================================================
load.initialize(async function () {
  VU.run = CONFIG.runId || `ld${utcStamp()}`;
  VU.base = `${VU.run}.u${userId()}`;
  VU.logins = `${VU.base}.logins`;
  VU.totpKey = `${VU.base}.totp`;
  VU.totpUser = `user${userId()}@example.com`;
  VU.totpSecret = base32(16);
  VU.templateKey = `${VU.base}.template.pdf`;

  tx('health_get_Connect', { path: '/health/get' }, (b) => must(b.build, 'build'));

  // 20 reusable logins for cyclepop, loaded with a CSV import.
  let csv = 'username,password,display\r\n';
  for (let i = 1; i <= 20; i++) csv += `vu${userId()}_user${String(i).padStart(2, '0')},Pw-${digits(6)},Load User ${i}\r\n`;
  tx('lists_import_SeedLogins', { method: 'POST', path: '/lists/import', query: { key: VU.logins, format: 'csv', wait: 20 },
    headers: { 'Content-Type': 'text/csv' }, body: csv }, (b) => must(b.state === 'done', `import state ${b.state}`));

  tx('totp_set_SeedSecret', { path: '/totp/set', query: { key: VU.totpKey, user: VU.totpUser, secret: VU.totpSecret } },
    (b) => must(b.saved === true, 'saved'));

  if (CONFIG.includeAttachments) {
    tx('mail_attachments_make_SeedTemplate', { path: '/mail/attachments/make',
      query: { key: VU.templateKey, pages: 3, seed: `tpl${userId()}`, title: 'Load test template',
               prepend64: b64('Reference: TEMPLATE'), filename: 'template.pdf' } },
      (b) => must(b.result === 'made', 'made'));
  }
  load.log(`opentds load: Vuser ${userId()} run ${VU.run} base ${CONFIG.baseUrl}`, load.LogLevel.info);
});

// ============================================================================
// action - one iteration: every service, in sequence
// ============================================================================
load.action('Action', async function () {
  const t0 = nowMs();
  const ref10 = { value: `R${digits(9)}` };   // replaced by lists/codes when it works

  // ---------------------------------------------------------------- health
  block('health', () => {
    const h = tx('health_get_Build', { path: '/health/get' }, (b) => { must(b.build, 'build'); must(Array.isArray(b.services), 'services'); });
    if (h && h.traceId) VU.lastTraceId = h.traceId;
    tx('health_check_Status', { path: '/health/check' }, (b) => must(['ok', 'degraded', 'down'].includes(b.status), `status ${b.status}`));
  });

  // ---------------------------------------------------------------- lists
  block('lists', () => {
    const codes = tx('lists_codes_Generate', { path: '/lists/codes' }, (b) => must(/^[A-Z0-9]{10}$/.test(b.rand10), 'rand10'));
    if (codes) ref10.value = codes.rand10;

    const q = iterKey('queue');
    for (let i = 1; i <= 3; i++) {
      tx('lists_push_Seed', { path: '/lists/push', query: { key: q, email: `c${i}.${ref10.value.toLowerCase()}@example.com`, plan: ['gold', 'silver', 'bronze'][i - 1], order: `${ref10.value}-${i}` } },
        (b) => must(b.index === i, `index ${b.index}`));
    }
    tx('lists_list_Browse', { path: '/lists/list', query: { key: q, limit: 10 } }, (b) => must(b.count === 3, `count ${b.count}`));
    tx('lists_pop_Consume', { path: '/lists/pop', query: { key: q } }, (b) => must(b.exhausted === false && b.record, 'a record'));
    tx('lists_random_Pick', { path: '/lists/random', query: { key: q } }, (b) => must(b.empty === false, 'not empty'));
    tx('lists_reset_Rewind', { path: '/lists/reset', query: { key: q } }, (b) => must(b.reset === true, 'reset'));
    tx('lists_cyclepop_Login', { path: '/lists/cyclepop', query: { key: VU.logins } }, (b) => must(b.record && b.record.username, 'login'));

    const vars = iterKey('vars');
    tx('lists_vars_set_Store', { path: '/lists/vars/set', query: { key: vars, name: 'orderRef', value: ref10.value } });
    tx('lists_vars_get_Match', { path: '/lists/vars/get', query: { key: vars, name: 'orderRef', equals: ref10.value } },
      (b) => must(b.matched === true, 'matched'));
    tx('lists_vars_list_Enumerate', { path: '/lists/vars/list', query: { key: vars } }, (b) => must(b.count >= 1, 'count'));

    // One counter item shared by every Vuser of the run: a deliberate hot key.
    tx('lists_counters_add_Increment', { path: '/lists/counters/add', query: { key: VU.run, name: 'iterations' } }, (b) => must(b.value >= 1, 'value'));
    tx('lists_counters_get_Read', { path: '/lists/counters/get', query: { key: VU.run, name: 'iterations' } }, (b) => must(b.exists === true, 'exists'));

    const imp = iterKey('import');
    let csv = 'email,amount,status\n';
    for (let i = 1; i <= 10; i++) csv += `imp${i}.${ref10.value.toLowerCase()}@example.com,${(i * 12.5).toFixed(2)},new\n`;
    const im = tx('lists_import_PostCsv', { method: 'POST', path: '/lists/import', query: { key: imp, format: 'csv', wait: 10 },
      headers: { 'Content-Type': 'text/csv' }, body: csv, expect: [200, 202] }, (b) => must(b.ref, 'ref'));
    if (im && im.ref) {
      tx('lists_import_status_Check', { path: '/lists/import/status', query: { key: imp, ref: im.ref }, expect: [200, 202] },
        (b) => must(['done', 'queued', 'running'].includes(b.state), `state ${b.state}`));
    } else skip('lists_import_status_Check', 'no import ref');
    tx('lists_upload_url_Presign', { path: '/lists/upload/url', query: { key: iterKey('upload'), format: 'csv' } }, (b) => must(b.url && b.fields, 'presigned POST'));

    const reg = iterKey('cleanup');
    tx('lists_cleanup_push_Register', { path: '/lists/cleanup/push', query: { key: reg, value: q, note: 'list' } }, (b) => must(b.registered === true, 'registered'));
    tx('lists_cleanup_push_Register', { path: '/lists/cleanup/push', query: { key: reg, value: imp, note: 'list' } }, (b) => must(b.registered === true, 'registered'));
    tx('lists_cleanup_list_Pending', { path: '/lists/cleanup/list', query: { key: reg, status: 'pending' } }, (b) => must(b.pending === 2, `pending ${b.pending}`));
    // Tear down what the register lists.
    for (let i = 0; i < 3; i++) {
      const p = tx('lists_cleanup_pop_Remove', { path: '/lists/cleanup/pop', query: { key: reg } });
      if (!p || p.exhausted) break;
      tx('lists_clear_Delete', { path: '/lists/clear', query: { key: p.value } }, (b) => must(b.cleared === true, 'cleared'));
    }
  });

  // ---------------------------------------------------------------- names
  let persona = null;
  block('names', () => {
    const regions = tx('names_regions_List', { path: '/names/regions' }, (b) => must(b.count > 0, 'regions'));
    const region = regions && regions.regions && regions.regions.length
      ? regions.regions[Math.floor(Math.random() * regions.regions.length)].region : 'ANY';
    persona = tx('names_get_Persona', { path: '/names/get', query: { region } }, (b) => must(b.femaleFullName, 'name'));
    tx('names_get_Seeded', { path: '/names/get', query: { region: 'AU', seed: `${VU.base}.i${iteration() % 50}` } }, (b) => must(b.region === 'AU', 'AU'));
  });

  // ---------------------------------------------------------------- lock
  block('lock', () => {
    const l = tx('lock_acquire_Hold', { path: '/lock/acquire', query: { key: iterKey('lock') } }, (b) => must(b.locked === true, 'locked'));
    if (l && l.ref) tx('lock_release_Free', { path: '/lock/release', query: { ref: l.ref } }, (b) => must(b.released === true, 'released'));
    else skip('lock_release_Free', 'no lock ref');
  });

  // ---------------------------------------------------------------- totp
  block('totp', () => {
    tx('totp_get_Stored', { path: '/totp/get', query: { key: VU.totpKey, user: VU.totpUser } }, (b) => must(/^\d{6}$/.test(b.code), 'code'));
    tx('totp_get_Stateless', { path: '/totp/get', query: { secret: VU.totpSecret, digits: 8, period: 60 } }, (b) => must(/^\d{8}$/.test(b.code), '8 digits'));
    tx('totp_set_Enrol', { path: '/totp/set', query: { key: VU.totpKey, user: `i${iteration()}.${VU.totpUser}`, secret: base32(32), algorithm: 'sha256' } },
      (b) => must(b.saved === true, 'saved'));
  });

  // ---------------------------------------------------------------- qr
  block('qr', () => {
    const otpauth = `otpauth://totp/OpenTDS:${VU.totpUser}?secret=${VU.totpSecret}&issuer=OpenTDS`;
    tx('qr_get_Png', { path: '/qr/get', query: { text64: b64(otpauth), scale: 4 } }, (b) => must(b.png && b.text === otpauth, 'png'));
    tx('qr_get_Svg', { path: '/qr/get', query: { text: `ORDER:${ref10.value}`, format: 'svg', ecc: 'H' } },
      (b, r) => must(String(r.body).indexOf('<svg') >= 0, 'svg'));
  });

  // ---------------------------------------------------------------- webhook
  block('webhook', () => {
    const hook = iterKey('hook');
    const since = nowMs() - 1000;
    const who = persona ? persona.ascii && persona.ascii.femaleFirstName : 'user';
    tx('webhook_receive_Post', { method: 'POST', path: '/webhook/receive', query: { key: hook }, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'customer.created', ref: ref10.value, name: who }) }, (b) => must(b.received === true, 'received'));
    tx('webhook_receive_Put', { method: 'PUT', path: '/webhook/receive', query: { key: hook, status: 202 }, headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'order.updated', ref: ref10.value, status: 'paid' }), expect: [202] });
    tx('webhook_receive_Get', { path: '/webhook/receive', query: { key: hook, event: 'ping', ref: ref10.value } }, (b) => must(b.received === true, 'received'));
    tx('webhook_list_Read', { path: '/webhook/list', query: { key: hook, since, wait: CONFIG.longPoll, limit: 10 } },
      (b) => must(b.events && b.events.length >= 3, `events ${b.events ? b.events.length : 'none'}`));
    tx('webhook_clear_Delete', { path: '/webhook/clear', query: { key: hook } }, (b) => must(b.deleted >= 0, 'deleted'));
  });

  // ---------------------------------------------------------------- sms (mocked only)
  block('sms', () => {
    const number = '+614' + digits(8);
    const sent = tx('sms_mocksend_Simulate', { path: '/sms/mocksend', query: { number, body: 'Your OpenTDS login code is {code}', from: 'LoadTest' } },
      (b) => must(b.sent === true && b.mocked === true, 'mock sent'));
    if (sent) {
      tx('sms_get_Read', { path: '/sms/get', query: { number, since: sent.sentTime - 1, wait: CONFIG.longPoll } },
        (b) => must(b.found === true && String(b.body).indexOf(sent.code) >= 0, 'code in text'));
    } else skip('sms_get_Read', 'mocksend failed');
    tx('sms_list_Recent', { path: '/sms/list', query: { number, seconds: 120 } }, (b) => must(b.count >= 1, `count ${b.count}`));
  });

  // ---------------------------------------------------------------- recon
  block('recon', () => {
    const rk = iterKey('recon');
    const values = [];
    for (let i = 1; i <= 10; i++) values.push(`${ref10.value}-${String(i).padStart(3, '0')}`);
    tx('recon_expect_PostBatch', { method: 'POST', path: '/recon/expect', query: { key: rk }, headers: { 'Content-Type': 'text/plain' },
      body: values.join('\n') + '\n' }, (b) => must(b.recorded === 10, `recorded ${b.recorded}`));
    tx('recon_expect_Single', { path: '/recon/expect', query: { key: rk, value: `${ref10.value}-011`, amount: '120.00' } },
      (b) => must(b.expected === 1, 'expected'));
    tx('recon_confirm_PostBatch', { method: 'POST', path: '/recon/confirm', query: { key: rk }, headers: { 'Content-Type': 'text/plain' },
      body: values.slice(0, 8).join('\n') + '\n' }, (b) => must(b.recorded === 8, `recorded ${b.recorded}`));
    tx('recon_confirm_Single', { path: '/recon/confirm', query: { key: rk, value: `${ref10.value}-011`, amount: '125.00', perfkey: `${VU.base}.reconlag` } },
      (b) => must(b.status === 'mismatched', `status ${b.status}`));
    tx('recon_get_Counts', { path: '/recon/get', query: { key: rk } },
      (b) => must(b.expected === 11 && b.outstanding === 2, `expected ${b.expected} outstanding ${b.outstanding}`));
    tx('recon_list_Unreconciled', { path: '/recon/list', query: { key: rk, status: 'unreconciled', limit: 20 } },
      (b) => must(b.total === 3, `total ${b.total}`));
    tx('recon_cyclepop_Check', { path: '/recon/cyclepop', query: { key: rk } }, (b) => must(b.exhausted === false && b.value, 'outstanding value'));
    tx('recon_clear_Delete', { path: '/recon/clear', query: { key: rk } }, (b) => must(b.cleared === true, 'cleared'));
  });

  // ---------------------------------------------------------------- mail/attachments (no email sent)
  if (CONFIG.includeAttachments) block('mail_attachments', () => {
    const marker = `Reference: ${ref10.value}`;
    const made = tx('mail_attachments_make_GeneratePdf', { path: '/mail/attachments/make',
      query: { pages: 3, kb: CONFIG.pdfKb, prepend64: b64(marker), append64: b64(`Total due: $${(Math.random() * 500).toFixed(2)}`),
               meta64: b64(JSON.stringify({ OrderRef: ref10.value })), filename: `${ref10.value}.pdf`, title: 'OpenTDS load test' } },
      (b) => must(b.ref && b.contentType === 'application/pdf', 'pdf ref'));
    const ref = made && made.ref;
    if (ref) {
      tx('mail_attachments_text_Extract', { path: '/mail/attachments/text', query: { ref } }, (b) => must(b.pages && b.pages.length === 3, 'three pages'));
      tx('mail_attachments_find_Text', { path: '/mail/attachments/find', query: { ref, text: marker } }, (b) => must(b.count >= 1, `count ${b.count}`));
      tx('mail_attachments_find_Metadata', { path: '/mail/attachments/find', query: { ref, in: 'metadata', left: 'OrderRef' } },
        (b) => must(b.values && b.values[0] === ref10.value, 'metadata value'));
      tx('mail_attachments_compare_Diff', { path: '/mail/attachments/compare', query: { ref, otherkey: VU.templateKey } },
        (b) => must(b.same === false && typeof b.verdict === 'string', 'different documents'));
      const keep = iterKey('pdf');
      tx('mail_attachments_save_Keep', { path: '/mail/attachments/save', query: { key: keep, ref, filename: `${ref10.value}.pdf` } },
        (b) => must(b.result === 'saved', 'saved'));
      tx('mail_attachments_get_Url', { path: '/mail/attachments/get', query: { key: keep, url: 'true' } }, (b) => must(b.url, 'presigned url'));
      tx('mail_attachments_delete_Remove', { path: '/mail/attachments/delete', query: { key: keep } }, (b) => must(b.deleted === true, 'deleted'));
    } else {
      ['mail_attachments_text_Extract', 'mail_attachments_find_Text', 'mail_attachments_find_Metadata', 'mail_attachments_compare_Diff',
       'mail_attachments_save_Keep', 'mail_attachments_get_Url', 'mail_attachments_delete_Remove'].forEach((n) => skip(n, 'no PDF ref'));
    }
    tx('mail_attachments_upload_url_Presign', { path: '/mail/attachments/upload/url', query: { key: iterKey('upload.pdf'), filename: 'upload.pdf' } },
      (b) => must(b.url && b.fields, 'presigned POST'));
  });

  // ---------------------------------------------------------------- voice
  if (CONFIG.includeVoice) block('voice', () => {
    const phrase = PHRASES[(userId() + iteration()) % PHRASES.length];
    tx('voice_tags_List', { path: '/voice/tags' }, (b) => must(Array.isArray(b.tags), 'tags'));
    tx('voice_voices_List', { path: '/voice/voices', query: { language: 'en-AU' } }, (b) => must(b.count > 0, 'voices'));
    const said = tx('voice_say_Generate', { path: '/voice/say', query: { text: phrase, format: 'wav', hz: 16000, url: 'true' } },
      (b) => must(b.ref && b.url, 'ref and url'));
    const ref = said && said.ref;
    if (!ref) {
      ['voice_get_Replay', 'voice_listen_Transcribe', 'voice_find_Words', 'voice_compare_Script', 'voice_save_Keep', 'voice_delete_Remove']
        .forEach((n) => skip(n, 'no utterance ref'));
      return;
    }
    tx('voice_get_Replay', { path: '/voice/get', query: { ref, url: 'true' } }, (b) => must(b.url, 'url'));
    // First listen of a phrase runs Amazon Transcribe (seconds); later ones are cached.
    let heard = tx('voice_listen_Transcribe', { path: '/voice/listen', query: { ref, wait: 20 } }, (b) => must(b.ref, 'heard ref'));
    if (heard && heard.pending) {
      heard = tx('voice_listen_Poll', { path: '/voice/listen', query: { ref, wait: 20 } }, (b) => must(b.pending === false, 'transcribed'));
    }
    const firstWords = phrase.split(' ').slice(0, 3).join(' ');
    tx('voice_find_Words', { path: '/voice/find', query: { ref, text: firstWords, wait: 20 } },
      (b) => must(b.pending === false && b.found === true, `found ${b.found}`));
    tx('voice_compare_Script', { path: '/voice/compare', query: { ref, text: phrase, min: 0.8, wait: 20 } },
      (b) => must(b.pending === false && typeof b.similarity === 'number', `similarity ${b.similarity}`));
    const vkey = iterKey('voice');
    tx('voice_save_Keep', { path: '/voice/save', query: { key: vkey, ref } }, (b) => must(b.saved === true, 'saved'));
    tx('voice_delete_Remove', { path: '/voice/delete', query: { key: vkey } }, (b) => must(b.deleted === true, 'deleted'));
  });

  // ---------------------------------------------------------------- perf
  // The iteration's own elapsed time goes into the perf service, so the API
  // reports on the load test that is hammering it.
  block('perf', () => {
    const pk = `${VU.base}.iteration`;
    tx('perf_add_Record', { path: '/perf/add', query: { key: pk, value: nowMs() - t0 } }, (b) => must(b.recorded === 1, 'recorded'));
    tx('perf_stats_Percentiles', { path: '/perf/stats', query: { key: pk, p: '50,90,95,99' } }, (b) => must(b.count >= 1, 'count'));
    tx('perf_series_Buckets', { path: '/perf/series', query: { key: pk, interval: 60 } }, (b) => must(Array.isArray(b.series), 'series'));
    tx('perf_assert_Gate', { path: '/perf/assert', query: { key: pk, p90lt: 60000, errorratelt: 0.5 } }, (b) => must(typeof b.pass === 'boolean', 'pass'));
    tx('perf_keys_List', { path: '/perf/keys', query: { prefix: VU.base } }, (b) => must(b.count >= 1, 'keys'));
    tx('perf_export_Json', { path: '/perf/export', query: { key: pk, format: 'json', limit: 100 } }, (b) => must(Array.isArray(b.points), 'points'));
  });

  // ---------------------------------------------------------------- trace
  // Reads the previous iteration's health/get trace (it takes a few seconds to
  // reach X-Ray). "pending" and 404 (not sampled / not arrived) are normal.
  if (CONFIG.includeTrace) block('trace', () => {
    if (!VU.lastTraceId) { skip('trace_get_Waterfall', 'no trace id yet'); return; }
    tx('trace_get_Waterfall', { path: '/trace/get', query: { ref: VU.lastTraceId }, expect: [200, 404] });
  });
});

// ============================================================================
// finalize - remove the per-Vuser seed data (perf keys are kept for reporting)
// ============================================================================
load.finalize(async function () {
  tx('lists_clear_Teardown', { path: '/lists/clear', query: { key: VU.logins } });
  if (CONFIG.includeAttachments) tx('mail_attachments_delete_Teardown', { path: '/mail/attachments/delete', query: { key: VU.templateKey } });
  tx('perf_stats_Summary', { path: '/perf/stats', query: { key: `${VU.base}.iteration` } }, (b) => {
    load.log(`Vuser ${userId()} iterations ${b.count}: p50 ${b.p50} ms, p90 ${b.p90} ms, p99 ${b.p99} ms; skipped steps ${VU.skipped}`, load.LogLevel.info);
  });
});
