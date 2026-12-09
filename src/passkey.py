"""passkey - a software authenticator for API-level passkey (WebAuthn) tests.

A browser test can use the browser's own virtual authenticator. A script that
talks HTTP (LoadRunner, k6, Postman, an LLM writing raw requests) cannot: it
would have to build clientDataJSON and authenticatorData, sign them and
encode the result exactly as the relying party's library expects. These
endpoints do that part. The script takes the options the application under
test returns from its "begin" step, passes them here, and posts what comes
back to the application's "finish" step.

  /v1/passkey/register?key=K&options64=<creation options JSON, base64>   (or POST the JSON)
  /v1/passkey/sign?key=K&options64=<request options JSON, base64>        (or POST the JSON)
  /v1/passkey/list?key=K[&user=U][&rpid=R]
  /v1/passkey/get?key=K&credentialid=C        public AND private key (PKCS#8), CDP form
  /v1/passkey/set?key=K&user=U&credentialid=C&privatekey64=..&rpid=R
  /v1/passkey/delete?key=K&credentialid=C
  /v1/passkey/clear?key=K

Only relying-party ids in PASSKEY_RP_IDS (plus localhost) are signed for. The
rpId hash is inside the signed authenticator data, so what this service
produces is useless to any other site.
"""
import base64
import hashlib
import json
import os
import secrets
import time
import urllib.parse

import boto3
from boto3.dynamodb.conditions import Key

from common import ApiError, b64decode, respond, run
from passkey_crypto import ALGS, KeyPair, b64url, b64url_decode, cbor

TABLE = os.environ.get('PASSKEY_TABLE', 'passkey')
RETENTION_DAYS = int(os.environ.get('PASSKEY_RETENTION_DAYS') or 30)
MAX_PER_KEY = int(os.environ.get('PASSKEY_MAX_PER_KEY') or 100)

FLAG_UP, FLAG_UV, FLAG_BE, FLAG_BS, FLAG_AT = 0x01, 0x04, 0x08, 0x10, 0x40
AAGUID = b'\x00' * 16                    # "none" attestation: no model is claimed
CORRUPT_REGISTER = ('challenge', 'rpid', 'type', 'flags')
CORRUPT_SIGN = ('signature', 'challenge', 'rpid', 'type', 'flags')
ALG_BY_COSE = {-7: 'es256', -8: 'eddsa', -257: 'rs256'}

_table = None


def table():
    global _table
    if _table is None:
        _table = boto3.resource('dynamodb').Table(TABLE)
    return _table


# ------------------------------------------------------------------ allow-list
def allowed_rp_ids():
    """PASSKEY_RP_IDS (comma-separated domains), always with localhost."""
    raw = os.environ.get('PASSKEY_RP_IDS') or ''
    out = []
    for part in raw.replace(';', ',').split(','):
        p = part.strip().lower().lstrip('*').lstrip('.')
        if p and p not in out:
            out.append(p)
    if 'localhost' not in out:
        out.append('localhost')
    return out


def _rp_allowed(rp_id):
    # Exact, or a subdomain on a dot boundary: evil-example.com never matches example.com.
    return any(rp_id == a or rp_id.endswith('.' + a) for a in allowed_rp_ids())


def _check_rp_id(rp_id):
    rp_id = (rp_id or '').strip().lower()
    if not rp_id:
        raise ApiError(400, "No relying-party id: pass 'rpid', or options that contain rp.id "
                            "(registration) or rpId (sign-in), or an 'origin'.")
    if (len(rp_id) > 253 or rp_id.startswith('.') or rp_id.endswith('.') or '..' in rp_id
            or not all(c.isascii() and (c.isalnum() or c in '.-') for c in rp_id)):
        raise ApiError(400, "'rpid' must be a domain name such as example.com.", received=rp_id)
    if not _rp_allowed(rp_id):
        raise ApiError(403, f"This deployment does not act as an authenticator for '{rp_id}'.",
                       allowed=allowed_rp_ids(),
                       hint='The relying-party ids are set when the API is deployed '
                            '(PasskeyRpIds); each also covers its subdomains. Deploy your own '
                            'copy to test another domain.')
    return rp_id


def _origin(req, rp_id):
    o = req.text('origin')
    if not o:
        return 'http://localhost' if rp_id == 'localhost' else f'https://{rp_id}'
    u = urllib.parse.urlsplit(o)
    if (u.scheme not in ('http', 'https') or not u.hostname or u.path not in ('', '/')
            or u.query or u.fragment):
        raise ApiError(400, "'origin' must be scheme://host[:port], e.g. https://app.example.com.",
                       received=o)
    return o.rstrip('/')


def _origin_host(req):
    o = req.text('origin')
    if not o:
        return None
    try:
        return urllib.parse.urlsplit(o).hostname
    except ValueError:
        return None


# ------------------------------------------------------------------ inputs
def _options(req, kind):
    """The options JSON from options64= or the POST body, unwrapped from {publicKey: ...}."""
    raw = None
    v = req.get('options64')
    if v not in (None, ''):
        try:
            raw = b64decode(v).decode('utf-8')
        except UnicodeDecodeError:
            raise ApiError(400, "'options64' does not decode to UTF-8 text.")
    elif req.method == 'POST' and req.body:
        raw = req.body_bytes().decode('utf-8', 'replace')
    if raw is None or not raw.strip():
        return {}
    try:
        o = json.loads(raw)
    except ValueError as e:
        raise ApiError(400, f'The {kind} options are not valid JSON.', detail=str(e))
    if not isinstance(o, dict):
        raise ApiError(400, f'The {kind} options must be a JSON object.')
    if isinstance(o.get('publicKey'), dict):
        o = o['publicKey']
    return o


def _bytes_param(value, name):
    """A base64url (or standard base64) string -> bytes."""
    if not isinstance(value, str):
        raise ApiError(400, f"'{name}' must be a base64url string.")
    try:
        b = b64url_decode(value)
    except Exception:     # noqa: BLE001
        raise ApiError(400, f"'{name}' is not valid base64url.", received=value[:80])
    if not b:
        raise ApiError(400, f"'{name}' is empty.")
    return b


def _ids(entries):
    out = []
    for a in entries or []:
        if isinstance(a, dict) and isinstance(a.get('id'), str):
            try:
                out.append(b64url(b64url_decode(a['id'])))
            except Exception:     # noqa: BLE001
                pass
    return out


def _flip(b):
    b = bytearray(b)
    b[len(b) // 2] ^= 0x01
    return bytes(b)


def _corrupt(req, allowed):
    c = (req.text('corrupt') or '').lower()
    if not c:
        return None
    if c not in allowed:
        raise ApiError(400, "'corrupt' must be one of: " + ', '.join(allowed) + '.',
                       received=c, allowed=list(allowed))
    return c


def _client_data(kind, challenge, origin, corrupt):
    t = kind
    if corrupt == 'type':
        t = 'webauthn.get' if kind == 'webauthn.create' else 'webauthn.create'
    if corrupt == 'challenge':
        challenge = _flip(challenge)
    # Field order as browsers serialise it (WebAuthn L3, 5.8.1.1).
    return json.dumps({'type': t, 'challenge': b64url(challenge), 'origin': origin,
                       'crossOrigin': False}, separators=(',', ':')).encode('utf-8')


def _auth_data(rp_id, flags, count, attested=b'', corrupt=None):
    h = hashlib.sha256(rp_id.encode('utf-8')).digest()
    if corrupt == 'rpid':
        h = _flip(h)
    if corrupt == 'flags':
        flags &= ~(FLAG_UP | FLAG_UV)
    return h + bytes([flags]) + (count & 0xffffffff).to_bytes(4, 'big') + attested


def _flags(uv, synced, attested=False):
    f = FLAG_UP | (FLAG_UV if uv else 0)
    if synced:
        f |= FLAG_BE | FLAG_BS
    if attested:
        f |= FLAG_AT
    return f


def _fmt(req):
    f = (req.text('format') or 'json').lower()
    if f not in ('json', 'credential'):
        raise ApiError(400, "'format' must be json or credential.", received=f,
                       allowed=['json', 'credential'])
    return f


def _now():
    return int(time.time())


def _ttl(t):
    return t + RETENTION_DAYS * 86400


# ------------------------------------------------------------------ storage
def _live(it, now):
    return int(it.get('ttl') or now + 1) > now     # TTL deletion can lag by a day or two


def _items(key):
    out, lek, now = [], None, _now()
    while True:
        kw = {'KeyConditionExpression': Key('key').eq(key)}
        if lek:
            kw['ExclusiveStartKey'] = lek
        page = table().query(**kw)
        out.extend(i for i in page.get('Items', []) if _live(i, now))
        lek = page.get('LastEvaluatedKey')
        if not lek:
            return out


def _item(key, cred_id):
    it = table().get_item(Key={'key': key, 'cred': cred_id}).get('Item')
    return it if it and _live(it, _now()) else None


def _keypair(it):
    return KeyPair.from_pkcs8(base64.b64decode(it['priv']))


def _summary(it):
    return {'credentialId': it['cred'], 'user': it.get('user'), 'userId': it.get('userId'),
            'rpId': it['rpId'], 'alg': it['alg'], 'coseAlg': ALGS[it['alg']],
            'synced': bool(it.get('synced')), 'discoverable': bool(it.get('discoverable')),
            'signCount': int(it.get('signCount') or 0),
            'createdTime': int(it['createdTime']),
            'lastUsedTime': int(it.get('lastUsedTime') or it['createdTime'])}


def _store(key, cred_id, kp, user, user_id, rp_id, synced, discoverable, count=0):
    now = _now()
    table().put_item(Item={
        'key': key, 'cred': cred_id, 'user': user, 'userId': user_id, 'rpId': rp_id,
        'alg': kp.alg, 'priv': base64.b64encode(kp.pkcs8()).decode('ascii'),
        'signCount': int(count), 'synced': bool(synced), 'discoverable': bool(discoverable),
        'createdTime': now, 'lastUsedTime': now, 'ttl': _ttl(now)})
    return now


def _room(held, replacing=None):
    n = len([i for i in held if i['cred'] != replacing])
    if n >= MAX_PER_KEY:
        raise ApiError(409, f'This key already holds {n} passkeys, the most one key may hold.',
                       limit=MAX_PER_KEY,
                       hint='Delete some with passkey/delete or passkey/clear, or use another key.')


# ------------------------------------------------------------------ register
def _pick_alg(req, opts, warnings):
    name = (req.text('alg') or '').lower()
    offered = [p.get('alg') for p in (opts.get('pubKeyCredParams') or []) if isinstance(p, dict)]
    if name:
        if name not in ALGS:
            raise ApiError(400, "'alg' must be es256, eddsa or rs256.", received=name,
                           allowed=sorted(ALGS))
        if offered and ALGS[name] not in offered:
            warnings.append(f"alg {name} ({ALGS[name]}) is not in the options' pubKeyCredParams "
                            f'{offered}: the application should refuse this credential.')
        return name
    for a in offered:                     # the relying party's order of preference
        if a in ALG_BY_COSE:
            return ALG_BY_COSE[a]
    if offered:
        raise ApiError(400, 'None of the algorithms the options offer can be used.',
                       offered=offered, hint='Supported: -7 (ES256), -8 (EdDSA), -257 (RS256).')
    return 'es256'


def register(req):
    key = req.key()
    opts = _options(req, 'creation')
    warnings = []
    corrupt = _corrupt(req, CORRUPT_REGISTER)
    rp = opts.get('rp') if isinstance(opts.get('rp'), dict) else {}
    ouser = opts.get('user') if isinstance(opts.get('user'), dict) else {}

    rp_id = _check_rp_id(req.text('rpid') or rp.get('id') or _origin_host(req))
    origin = _origin(req, rp_id)

    challenge = req.text('challenge') or opts.get('challenge')
    if not challenge:
        raise ApiError(400, "Missing the challenge: pass the application's creation options "
                            "(options64= or a POST body) or 'challenge'.")
    challenge = _bytes_param(challenge, 'challenge')

    user = req.text('user') or ouser.get('name')
    if not user or not isinstance(user, str):
        raise ApiError(400, "Missing 'user': pass it, or options whose user.name is set.")
    uid = req.text('userid') or ouser.get('id')
    user_id = b64url(_bytes_param(uid, 'userid')) if uid else b64url(secrets.token_bytes(16))

    alg = _pick_alg(req, opts, warnings)
    uv = req.boolean('uv', default=True)
    synced = req.boolean('synced', default=True)
    discoverable = req.boolean('discoverable', default=True)
    fmt = _fmt(req)

    held = _items(key)
    excluded = set(_ids(opts.get('excludeCredentials')))
    clash = [i['cred'] for i in held if i['cred'] in excluded and i['rpId'] == rp_id]
    if clash:
        raise ApiError(409, 'This key already holds a passkey the options exclude, so an '
                            'authenticator would refuse to make another (InvalidStateError).',
                       credentialId=clash[0], excluded=True,
                       hint='Use another key, or passkey/delete the existing one first.')
    if not corrupt:
        _room(held)

    kp = KeyPair.generate(alg)
    cred_raw = secrets.token_bytes(16)
    cred_id = b64url(cred_raw)
    attested = AAGUID + len(cred_raw).to_bytes(2, 'big') + cred_raw + kp.cose()
    auth = _auth_data(rp_id, _flags(uv, synced, attested=True), 0, attested, corrupt)
    cdj = _client_data('webauthn.create', challenge, origin, corrupt)
    att = cbor({'fmt': 'none', 'attStmt': {}, 'authData': auth})

    ext = {}
    if isinstance(opts.get('extensions'), dict) and opts['extensions'].get('credProps'):
        ext['credProps'] = {'rk': discoverable}
    credential = {
        'id': cred_id, 'rawId': cred_id, 'type': 'public-key',
        'authenticatorAttachment': 'platform',
        'response': {
            'clientDataJSON': b64url(cdj), 'attestationObject': b64url(att),
            'authenticatorData': b64url(auth), 'transports': ['hybrid', 'internal'],
            'publicKeyAlgorithm': kp.cose_alg, 'publicKey': b64url(kp.spki()),
        },
        'clientExtensionResults': ext,
    }

    now, saved = _now(), False
    if not corrupt:      # a deliberately broken credential is never kept
        now = _store(key, cred_id, kp, user, user_id, rp_id, synced, discoverable)
        saved = True
    else:
        warnings.append(f'corrupt={corrupt}: the application should reject this credential; '
                        'it was not kept.')
    if fmt == 'credential':
        return respond(200, credential)
    return respond(200, {
        'key': key, 'user': user, 'userId': user_id, 'credentialId': cred_id,
        'rpId': rp_id, 'origin': origin, 'alg': alg, 'coseAlg': kp.cose_alg,
        'uv': uv, 'synced': synced, 'discoverable': discoverable, 'signCount': 0,
        'saved': saved, 'createdTime': now, 'corrupt': corrupt, 'warnings': warnings,
        'credential': credential})


# ------------------------------------------------------------------ sign
def _choose(req, key, opts, rp_hint):
    """The credential to sign with -> (item, warnings). 404 / 409 when none / several fit."""
    warnings = []
    cred = req.text('credentialid')
    user = req.text('user')
    allowed = _ids(opts.get('allowCredentials'))
    if cred:
        cred = b64url(_bytes_param(cred, 'credentialid'))
        it = _item(key, cred)
        if not it:
            raise ApiError(404, 'No passkey with this credentialId under this key.',
                           key=key, credentialId=cred,
                           hint='passkey/list shows the credentials the key holds.')
        if allowed and cred not in allowed:
            warnings.append("credentialid is not in the options' allowCredentials: a real "
                            'authenticator would not offer it, and the application should refuse it.')
        return it, warnings

    held = _items(key)
    if rp_hint:
        held = [i for i in held if i['rpId'] == rp_hint]
    if allowed:
        cands = [i for i in held if i['cred'] in allowed]
    else:                        # usernameless sign-in: discoverable credentials only
        cands = [i for i in held if i.get('discoverable')]
    if user:
        cands = [i for i in cands if i.get('user') == user]
    if not cands:
        raise ApiError(404, 'No passkey under this key fits this sign-in.', key=key,
                       rpId=rp_hint, user=user, allowCredentials=len(allowed),
                       hint='Register one first with passkey/register (or import one with '
                            'passkey/set); passkey/list shows what the key holds.')
    if len(cands) > 1:
        raise ApiError(409, f'{len(cands)} passkeys under this key fit this sign-in: say which.',
                       key=key, candidates=[{'credentialId': i['cred'], 'user': i.get('user'),
                                             'rpId': i['rpId']} for i in cands[:20]],
                       hint="Add 'user' or 'credentialid'.")
    return cands[0], warnings


def _count(key, it, counter, synced, now):
    """Advance the stored counter the way an authenticator would -> the count to report."""
    k = {'key': key, 'cred': it['cred']}
    names = {'#t': 'ttl'}
    touch = {':n': now, ':e': _ttl(now)}
    if counter is None and not synced:
        r = table().update_item(
            Key=k, UpdateExpression='SET lastUsedTime = :n, #t = :e ADD signCount :one',
            ExpressionAttributeNames=names, ExpressionAttributeValues=dict(touch, **{':one': 1}),
            ReturnValues='UPDATED_NEW')
        return int(r['Attributes']['signCount'])
    table().update_item(Key=k, UpdateExpression='SET lastUsedTime = :n, #t = :e',
                        ExpressionAttributeNames=names, ExpressionAttributeValues=touch)
    if counter is None:
        return 0                 # synced passkeys report no counter
    try:   # the stored counter only moves forward: a lower one simulates a cloned key
        table().update_item(Key=k, UpdateExpression='SET signCount = :c',
                            ConditionExpression='signCount < :c',
                            ExpressionAttributeValues={':c': counter})
    except table().meta.client.exceptions.ConditionalCheckFailedException:
        pass
    return counter


def sign(req):
    key = req.key()
    opts = _options(req, 'request')
    corrupt = _corrupt(req, CORRUPT_SIGN)
    rp_hint = (req.text('rpid') or opts.get('rpId') or _origin_host(req) or '')
    rp_hint = rp_hint.strip().lower() if isinstance(rp_hint, str) else ''
    if rp_hint:
        _check_rp_id(rp_hint)
    challenge = req.text('challenge') or opts.get('challenge')
    if not challenge:
        raise ApiError(400, "Missing the challenge: pass the application's request options "
                            "(options64= or a POST body) or 'challenge'.")
    challenge = _bytes_param(challenge, 'challenge')
    counter = req.integer('counter', lo=0, hi=0xffffffff, clamp=False)
    uv = req.boolean('uv', default=True)
    fmt = _fmt(req)

    it, warnings = _choose(req, key, opts, rp_hint or None)
    rp_id = _check_rp_id(rp_hint or it['rpId'])
    if rp_id != it['rpId']:
        warnings.append(f"This passkey belongs to rpId '{it['rpId']}', not '{rp_id}': "
                        'a real authenticator would not offer it.')
    origin = _origin(req, rp_id)
    synced = bool(it.get('synced'))
    now = _now()
    count = _count(key, it, counter, synced, now)

    kp = _keypair(it)
    auth = _auth_data(rp_id, _flags(uv, synced), count, corrupt=corrupt)
    cdj = _client_data('webauthn.get', challenge, origin, corrupt)
    sig = kp.sign(auth + hashlib.sha256(cdj).digest())
    if corrupt == 'signature':
        sig = _flip(sig)
    credential = {
        'id': it['cred'], 'rawId': it['cred'], 'type': 'public-key',
        'authenticatorAttachment': 'platform',
        'response': {'clientDataJSON': b64url(cdj), 'authenticatorData': b64url(auth),
                     'signature': b64url(sig), 'userHandle': it.get('userId')},
        'clientExtensionResults': {},
    }
    if fmt == 'credential':
        return respond(200, credential)
    if corrupt:
        warnings.append(f'corrupt={corrupt}: the application should reject this sign-in.')
    return respond(200, {
        'key': key, 'user': it.get('user'), 'userId': it.get('userId'),
        'credentialId': it['cred'], 'rpId': rp_id, 'origin': origin, 'alg': it['alg'],
        'coseAlg': ALGS[it['alg']], 'uv': uv, 'synced': synced, 'signCount': count,
        'lastUsedTime': now, 'corrupt': corrupt, 'warnings': warnings,
        'credential': credential})


# ------------------------------------------------------------------ list / get / set / delete / clear
def list_credentials(req):
    key = req.key()
    user = req.text('user')
    rp_id = (req.text('rpid') or '').lower() or None
    items = _items(key)
    if user:
        items = [i for i in items if i.get('user') == user]
    if rp_id:
        items = [i for i in items if i['rpId'] == rp_id]
    items.sort(key=lambda i: (int(i['createdTime']), i['cred']))
    return respond(200, {'key': key, 'count': len(items),
                         'credentials': [_summary(i) for i in items]})


def _std(s):
    return base64.b64encode(b64url_decode(s)).decode('ascii') if s else None


def _pem(label, der_bytes):
    b = base64.b64encode(der_bytes).decode('ascii')
    return (f'-----BEGIN {label}-----\n' + '\n'.join(b[i:i + 64] for i in range(0, len(b), 64))
            + f'\n-----END {label}-----\n')


def get(req):
    key = req.key()
    cred = b64url(_bytes_param(req.text('credentialid', required=True), 'credentialid'))
    it = _item(key, cred)
    if not it:
        raise ApiError(404, 'No passkey with this credentialId under this key.',
                       key=key, credentialId=cred,
                       hint='passkey/list shows the credentials the key holds.')
    kp = _keypair(it)
    pk8 = base64.b64encode(kp.pkcs8()).decode('ascii')
    out = {'key': key}
    out.update(_summary(it))
    out.update({
        'publicKeyJwk': kp.jwk(),
        'publicKeyPem': kp.pem(),
        'publicKeyCose': b64url(kp.cose()),
        'privateKey': pk8,
        'privateKeyPem': _pem('PRIVATE KEY', kp.pkcs8()),
        # Chrome DevTools Protocol WebAuthn.Credential, ready for WebAuthn.addCredential.
        'cdp': {'credentialId': _std(it['cred']),
                'isResidentCredential': bool(it.get('discoverable')),
                'rpId': it['rpId'], 'privateKey': pk8, 'userHandle': _std(it.get('userId')),
                'signCount': int(it.get('signCount') or 0),
                'backupEligibility': bool(it.get('synced')),
                'backupState': bool(it.get('synced'))},
    })
    return respond(200, out)


def set_credential(req):
    key = req.key()
    user = req.text('user', required=True)
    cred = b64url(_bytes_param(req.text('credentialid', required=True), 'credentialid'))
    rp_id = _check_rp_id(req.text('rpid', required=True))
    raw = req.get('privatekey64')
    if raw in (None, ''):
        raise ApiError(400, "Missing required query parameter 'privatekey64' "
                            '(a PKCS#8 private key in base64; base64 of PEM text also works).')
    data = b64decode(raw)
    if data.lstrip().startswith(b'-----BEGIN'):
        body = b''.join(ln for ln in data.strip().splitlines() if not ln.startswith(b'-----'))
        try:
            data = base64.b64decode(body)
        except ValueError:
            raise ApiError(400, "'privatekey64' holds PEM text whose body is not base64.")
    try:
        kp = KeyPair.from_pkcs8(data)
    except ValueError as e:
        raise ApiError(400, "'privatekey64' is not a usable PKCS#8 private key.", detail=str(e))
    uid = req.text('userid')
    user_id = b64url(_bytes_param(uid, 'userid')) if uid else b64url(secrets.token_bytes(16))
    count = req.integer('counter', default=0, lo=0, hi=0xffffffff, clamp=False)
    synced = req.boolean('synced', default=True)
    discoverable = req.boolean('discoverable', default=True)
    _room(_items(key), replacing=cred)
    now = _store(key, cred, kp, user, user_id, rp_id, synced, discoverable, count)
    return respond(200, {'key': key, 'user': user, 'userId': user_id, 'credentialId': cred,
                         'rpId': rp_id, 'alg': kp.alg, 'coseAlg': kp.cose_alg,
                         'synced': synced, 'discoverable': discoverable, 'signCount': count,
                         'saved': True, 'createdTime': now})


def delete(req):
    key = req.key()
    cred = b64url(_bytes_param(req.text('credentialid', required=True), 'credentialid'))
    r = table().delete_item(Key={'key': key, 'cred': cred}, ReturnValues='ALL_OLD')
    return respond(200, {'key': key, 'credentialId': cred, 'deleted': bool(r.get('Attributes'))})


def clear(req):
    key = req.key()
    deleted, lek = 0, None
    with table().batch_writer() as bw:
        while True:
            kw = {'KeyConditionExpression': Key('key').eq(key),
                  'ProjectionExpression': '#k, cred', 'ExpressionAttributeNames': {'#k': 'key'}}
            if lek:
                kw['ExclusiveStartKey'] = lek
            page = table().query(**kw)
            for it in page.get('Items', []):
                bw.delete_item(Key={'key': it['key'], 'cred': it['cred']})
                deleted += 1
            lek = page.get('LastEvaluatedKey')
            if not lek:
                break
    return respond(200, {'key': key, 'deleted': deleted})


ROUTES = {'register': register, 'sign': sign, 'list': list_credentials, 'get': get,
          'set': set_credential, 'delete': delete, 'clear': clear}


def handler(event, context):
    return run(event, 'passkey', ROUTES, index={
        'description': 'A software authenticator: register passkeys and sign in with them from '
                       "scripts, for the relying parties on this deployment's allow-list.",
        'rpIds': allowed_rp_ids()})
