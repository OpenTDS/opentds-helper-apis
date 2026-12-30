# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Rules every endpoint promises (llms.txt section 1), generated from the OpenAPI document.

One test per operation, parameter or value, for the services in GENERATED.
Each rule is a documented promise, not a guess:

  example     the documented example request answers a documented status, with
              no-store (or its documented caching), open CORS and an X-Build header, and echoes its key (1.3, 1.8)
  missing     leaving out a required parameter is a 400 that names it (1.10)
  casefold    parameter names are matched case-insensitively (1.4)
  letters     letters where a whole number is expected are a 400 (1.4)
  enum        a value outside an enumeration is a 400 (1.10)
  post        a POST with query parameters behaves like the GET (1.2)
  options     OPTIONS is a 204 with CORS headers (1.2)
  path        action names are matched case-insensitively: /v1/lists/LIST (1.1)
  badkey      a key outside 1-128 of letters, digits and . _ - : @ + = (starting
  goodkey     with a letter, digit or +) is a 400; one inside the rules is not (1.6)
  unknown     an unknown action is a 404 that lists the valid actions (1.1)
"""
import base64
import json
import re
import time

import pytest
from cryptography.hazmat.primitives import serialization as ser
from cryptography.hazmat.primitives.asymmetric import ec

from conftest import get_spec

GENERATED = ['lists', 'names', 'lock', 'webhook', 'totp', 'passkey', 'jwt', 'idp', 'qr', 'perf', 'recon', 'health']

SPEC = get_spec()
# What an application calls follows OAuth and OpenID Connect instead of these rules (its errors,
# its methods, its pages): test_idp.py covers it.
OAUTH = {'idp/{id}/' + a for a in ('authorize', 'token', 'userinfo', 'introspect', 'revoke', 'logout')}
OPS = [o for o in SPEC.operations(GENERATED) if o.action not in OAUTH]


def sample(p, key):
    if p['name'] == 'key':
        return key
    if p['name'] == 'wait' and p.get('schema', {}).get('type') == 'integer':
        return 0                  # these rules are not about waiting; test_lists.py covers wait=
    s = p.get('schema', {})
    if 'example' in p:
        return p['example']
    if 'enum' in s:
        return s.get('default', s['enum'][0])
    if s.get('type') == 'integer':
        return s.get('minimum', 1)
    return 'x'


# ---- jwt: its documented examples are not real keys or tokens, so each request gets its own
class Jwt:
    """Real values for the jwt parameters. A new signing key for every request, because
    keys/delete uses one up; all of them are deleted when the test ends."""
    CLAIMS = {'sub': 'ann', 'aud': 'my-app'}         # aud as in the example for jwt/verify

    def __init__(self, api):
        self.api, self.refs, self.token = api, [], None

    def key(self):
        k = self.api.ok('jwt/keys/create', {'alg': 'ES256'})
        self.refs.append(k['ref'])
        return k

    def values(self, op):
        names = {p['name'] for p in op.params}
        out = {}
        if names & {'ref', 'id'} or op.action == 'jwt/verify':
            k = self.key()
            out.update(ref=k['ref'], id=k['id'])
            if op.action == 'jwt/verify':
                self.token = out['token'] = self.api.ok('jwt/sign', {
                    'ref': k['ref'], 'claims64': b64(json.dumps(self.CLAIMS).encode())})['token']
        if 'privatekey64' in names:
            out['privatekey64'] = b64(self.pem())
        if 'claims64' in names:
            out['claims64'] = b64(json.dumps(self.CLAIMS).encode())
        return {n: v for n, v in out.items() if n in names}

    @staticmethod
    def pem():
        return ec.generate_private_key(ec.SECP256R1()).private_bytes(
            ser.Encoding.PEM, ser.PrivateFormat.PKCS8, ser.NoEncryption())

    def body(self, op):
        if op.action == 'jwt/keys/save':
            return self.pem(), {'Content-Type': 'application/x-pem-file'}
        if op.action == 'jwt/sign':
            return json.dumps(self.CLAIMS).encode(), {'Content-Type': 'application/json'}
        return self.token.encode(), {'Content-Type': 'text/plain'}

    def keep(self, r):
        """Remember a key that the request under test made."""
        if r.status == 200 and r.headers.get('Content-Type', '').startswith('application/json'):
            if 'ref' in r.json:
                self.refs.append(r.json['ref'])


def b64(data):
    return base64.urlsafe_b64encode(data).decode().rstrip('=')


JWT = None
IDP = None
OTHER = None
KEY_RE = re.compile(r'[A-Za-z0-9+][A-Za-z0-9._:@+=-]{0,127}')     # a key the API accepts


class Other:
    """Real values for the other services, where the documented examples cannot be sent together
    as they are: some are alternatives to each other (region / notregion, text / text64, a body of
    values / value=), some need something to exist first (a TOTP secret), and some have no example
    at all (a perf/assert check, a recon value)."""
    SECRET = 'JBSWY3DPEHPK3PXP'
    VALUES = b'209829094\n209829095\n'

    def __init__(self, api):
        self.api = api

    def drop(self, op):
        """Example parameters to leave out: the other half of a pair the API takes one of."""
        return {
            'names/get': {'notregion'},
            'qr/get': {'text64'},
            'totp/get': {'secret'},                  # the secret is stored first: see values()
            # perfkey: the example names one perf key for every run; info: the body names no such column.
            'recon/expect': {'value64', 'perfkey', 'info'} | ({'value'} if op.has_body else set()),
            'recon/confirm': {'value64', 'perfkey', 'info'} | ({'value'} if op.has_body else set()),
        }.get(op.action, set())

    def values(self, op, key):
        if op.action == 'totp/get':
            # key + user reads a stored secret; secret= alone computes without one. Store it, so
            # the request is about the key and its parameters, as the rules are.
            self.api.ok('totp/set', {'key': key, 'user': 'alice@example.com', 'secret': self.SECRET})
            return {}
        if op.action == 'perf/assert':
            # A check is required. Give the key two data points a minute apart: with none, each check
            # is answered in a shorter form than the document describes, and with one the
            # throughput is null.
            if KEY_RE.fullmatch(key):
                now = int(time.time())
                for at in (now - 60, now):
                    self.api.call('GET', 'perf/add', {'key': key, 'value': 250, 'time': at}, contract=False)
            return {'p90lt': 1000}
        if op.action in ('recon/expect', 'recon/confirm') and not op.has_body:
            return {'value': '209829094'}
        if op.action == 'passkey/set':
            return {'privatekey64': base64.b64encode(ec.generate_private_key(ec.SECP256R1()).private_bytes(
                ser.Encoding.DER, ser.PrivateFormat.PKCS8, ser.NoEncryption())).decode()}
        return {}

    def body(self, op):
        if op.service == 'passkey':                 # the options from the relying party, as JSON
            return json.dumps({'challenge': 'kQ3n0x5gZbKkF0mSx2a4Rw'}).encode(), {'Content-Type': 'application/json'}
        if op.service == 'recon':                   # the example asks for format=csv
            return b'value\n' + self.VALUES, {'Content-Type': 'text/csv'}
        return None, None

    def keep(self, r):
        pass

    def alone(self, op, params):
        """totp/get computes from secret= only without a key: with key and user it reads the stored
        secret, and its digits, period and algorithm with it. Their rules are for that form."""
        if op.action == 'totp/get':
            params = {n: v for n, v in params.items() if n not in ('key', 'user')}
            params['secret'] = self.SECRET
        return params


class Idp:
    """Real values for the idp parameters: one provider for all of these tests, because its RSA key
    takes a second to make, and a new one only for idp/delete, which uses it up."""
    CLAIMS = {'email': 'ann@example.com', 'name': 'Ann Test'}

    def __init__(self, api):
        self.api, self.refs, self.shared = api, [], None

    def make(self):
        p = self.api.ok('idp/create')
        self.refs.append(p['ref'])
        return p

    def provider(self):
        self.shared = self.shared or self.make()
        return self.shared

    def values(self, op):
        names = {p['name'] for p in op.params}
        out = {}
        if names & {'ref', 'id'}:
            p = self.make() if op.action == 'idp/delete' else self.provider()
            out.update(ref=p['ref'], id=p['id'])
        if op.action == 'idp/users/delete':         # it must be there to be deleted
            self.api.ok('idp/users/save', {'ref': out['ref'], 'user': 'ann', 'password': 'pw'})
        if op.action == 'idp/clients/delete':
            self.api.ok('idp/clients/save', {'ref': out['ref'], 'client': 'crm'})
        if op.action == 'idp/methods/delete':
            self.api.ok('idp/methods/save', {'ref': out['ref'], 'method': 'mfa'})
        return {n: v for n, v in out.items() if n in names}

    def body(self, op):
        return json.dumps(self.CLAIMS).encode(), {'Content-Type': 'application/json'}

    def keep(self, r):
        if r.status == 200 and r.headers.get('Content-Type', '').startswith('application/json') and 'ref' in r.json:
            self.refs.append(r.json['ref'])


@pytest.fixture(scope='module', autouse=True)
def _idp(api):
    global IDP
    IDP = Idp(api)
    yield
    for ref in set(IDP.refs):
        api.call('GET', 'idp/delete', {'ref': ref}, contract=False)


@pytest.fixture(scope='module', autouse=True)
def _other(api):
    global OTHER
    OTHER = Other(api)


@pytest.fixture(autouse=True)
def _jwt(api):
    global JWT
    JWT = Jwt(api)
    yield
    for ref in set(JWT.refs):
        api.call('GET', 'jwt/keys/delete', {'ref': ref}, contract=False)


def action(op):
    """The path to request: with a real id where the document has {id}."""
    if '{id}' not in op.action:
        return op.action
    return op.action.replace('{id}', (IDP.provider() if op.service == 'idp' else JWT.key())['id'])


def params_for(op, key, only_required=False):
    maker = {'jwt': JWT, 'idp': IDP}.get(op.service)
    real = maker.values(op) if maker else OTHER.values(op, key)
    drop = set() if maker else OTHER.drop(op)
    out = {p['name']: real[p['name']] if p['name'] in real else sample(p, key)
           for p in op.params if p.get('required') or not only_required
           if (p.get('required') or 'example' in p) and p['name'] not in drop}
    known = {p['name'] for p in op.params}
    out.update({n: v for n, v in real.items() if n in known and n not in out and not only_required})
    return out


def send(api, op, params, method=None, path=None, query=None, contract=True):
    method = method or op.method.upper()
    data = headers = None
    maker = {'jwt': JWT, 'idp': IDP}.get(op.service)
    if op.has_body and maker:
        data, headers = maker.body(op)
    elif op.has_body:
        data, headers = OTHER.body(op)
        if data is None:
            data, headers = b'a,b\n1,2\n', {'Content-Type': 'text/csv'}
    r = api.call(method, path or action(op), params, query=query, data=data, headers=headers,
                 contract=contract)
    if maker:
        maker.keep(r)
    return r


def has_key(op):
    return op.param('key') is not None


def oid(op):
    return op.id


# ---------------------------------------------------------------- example
@pytest.mark.parametrize('op', OPS, ids=oid)
def test_example(api, newkey, op):
    k = newkey()
    r = send(api, op, params_for(op, k))
    assert r.status < 500, r.describe()
    assert r.headers.get('X-Build'), 'no X-Build header'
    cache = 'max-age=300' if '{id}' in op.action else 'no-store'     # the public addresses of jwt and idp
    assert cache in (r.headers.get('Cache-Control') or ''), r.headers.get('Cache-Control')
    assert r.headers.get('Access-Control-Allow-Origin') == '*'
    if has_key(op) and r.status == 200 and r.headers.get('Content-Type', '').startswith('application/json'):
        assert r.json.get('key') == k, f'the response does not echo its key: {r.describe()}'


# ---------------------------------------------------------------- missing
MISSING = [(op, p['name']) for op in OPS for p in op.required]


@pytest.mark.parametrize('op,name', MISSING, ids=[f'{o.id} -{n}' for o, n in MISSING])
def test_missing(api, newkey, op, name):
    params = params_for(op, newkey())
    params.pop(name)
    r = send(api, op, params)
    assert r.status == 400, r.describe()
    assert name.lower() in r.json['error'].lower(), f"the error does not name '{name}': {r.json['error']}"


# ---------------------------------------------------------------- casefold
CASEFOLD = [op for op in OPS if op.params]


@pytest.mark.parametrize('op', CASEFOLD, ids=oid)
def test_casefold(api, newkey, op):
    base = send(api, op, params_for(op, newkey()))
    assert base.status != 400, 'the baseline request itself is rejected: ' + base.describe(300)
    upper = send(api, op, {n.upper(): v for n, v in params_for(op, newkey()).items()})
    assert upper.status == base.status, f'{base.describe(300)}\n---\n{upper.describe(300)}'
    if base.status == 200 and base.headers.get('Content-Type', '').startswith('application/json'):
        assert set(upper.json) == set(base.json)


# ---------------------------------------------------------------- letters / enum
LETTERS = [(op, p['name']) for op in OPS for p in op.params if p.get('schema', {}).get('type') == 'integer']
ENUM = [(op, p['name']) for op in OPS for p in op.params if 'enum' in p.get('schema', {})]


@pytest.mark.parametrize('op,name', LETTERS, ids=[f'{o.id} {n}=abc' for o, n in LETTERS])
def test_letters(api, newkey, op, name):
    params = OTHER.alone(op, params_for(op, newkey()))
    params[name] = 'abc'
    r = send(api, op, params)
    assert r.status == 400, r.describe()


@pytest.mark.parametrize('op,name', ENUM, ids=[f'{o.id} {n}=bogus' for o, n in ENUM])
def test_enum(api, newkey, op, name):
    params = OTHER.alone(op, params_for(op, newkey()))
    params[name] = 'bogus'
    r = send(api, op, params)
    assert r.status == 400, r.describe()


# ---------------------------------------------------------------- post / options / path
PLAIN = [op for op in OPS if op.method == 'get' and not any(o.path == op.path and o.method == 'post' for o in OPS)]


@pytest.mark.parametrize('op', PLAIN, ids=oid)
def test_post(api, newkey, op):
    g = send(api, op, params_for(op, newkey()))
    assert g.status != 400, 'the baseline request itself is rejected: ' + g.describe(300)
    p = send(api, op, params_for(op, newkey()), method='POST')
    assert p.status == g.status, f'{g.describe(300)}\n---\n{p.describe(300)}'


@pytest.mark.parametrize('op', [o for o in OPS if o.method == 'get'], ids=oid)
def test_options(api, op):
    r = api.call('OPTIONS', action(op))
    assert r.status == 204, r.describe()
    assert r.headers.get('Access-Control-Allow-Origin') == '*'
    allowed = (r.headers.get('Access-Control-Allow-Methods') or '').upper()
    assert 'GET' in allowed and 'POST' in allowed, allowed


@pytest.mark.parametrize('op', [o for o in OPS if o.method == 'get' and '/' in o.action], ids=oid)
def test_path(api, newkey, op):
    lower = send(api, op, params_for(op, newkey()))
    assert lower.status != 400, 'the baseline request itself is rejected: ' + lower.describe(300)
    svc, act = action(op).split('/', 1)
    upper = send(api, op, params_for(op, newkey()), path=svc + '/' + act.upper())
    assert upper.status == lower.status, f'{lower.describe(300)}\n---\n{upper.describe(300)}'


# ---------------------------------------------------------------- keys
BAD_KEYS = {
    'empty': lambda k: '',
    '129 chars': lambda k: (k + 'x' * 129)[:129],
    'starts with -': lambda k: '-' + k,
    'starts with .': lambda k: '.' + k,
    'starts with _': lambda k: '_' + k,
    'space': lambda k: k + ' x',
    'slash': lambda k: k + '/x',
    'hash': lambda k: k + '#x',
    'percent': lambda k: k + '%x',
    'non-ascii': lambda k: k + 'é',
    'asterisk': lambda k: k + '*',
    'comma': lambda k: k + ',x',
}
GOOD_KEYS = {
    '128 chars': lambda k: (k + 'x' * 128)[:128],
    'every allowed symbol': lambda k: k + '._-:@+=',
    'starts with +': lambda k: '+' + k,
    'starts with a digit': lambda k: '9' + k,
}
KEYED = [op for op in OPS if has_key(op)]
BAD = [(op, n) for op in KEYED for n in BAD_KEYS]
GOOD = [(op, n) for op in KEYED for n in GOOD_KEYS]


@pytest.mark.parametrize('op,case', BAD, ids=[f'{o.id} [{n}]' for o, n in BAD])
def test_badkey(api, newkey, op, case):
    params = params_for(op, newkey())
    params['key'] = BAD_KEYS[case](newkey())
    r = send(api, op, params)
    assert r.status == 400, r.describe()


@pytest.mark.parametrize('op,case', GOOD, ids=[f'{o.id} [{n}]' for o, n in GOOD])
def test_goodkey(api, newkey, op, case):
    base = send(api, op, params_for(op, newkey()))
    assert base.status != 400, 'the baseline request itself is rejected: ' + base.describe(300)
    k = GOOD_KEYS[case](newkey())
    r = send(api, op, params_for(op, k))
    try:
        assert r.status == base.status, f'{base.describe(300)}\n---\n{r.describe(300)}'
        if r.status == 200 and r.headers.get('Content-Type', '').startswith('application/json'):
            assert r.json.get('key') == k
    finally:
        api.call('GET', 'lists/clear', {'key': k}, contract=False)


# ---------------------------------------------------------------- unknown action / index
@pytest.mark.parametrize('service', GENERATED)
def test_unknown(api, spec, service):
    r = api.get(f'{service}/nosuchaction')
    assert r.status == 404, r.describe()
    assert sorted(r.json['actions']) == spec.actions(service)


@pytest.mark.parametrize('service', GENERATED)
def test_index(api, spec, service):
    body = api.ok(service)
    assert sorted(body['actions']) == spec.actions(service)
