# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Rules every endpoint promises (llms.txt section 1), generated from the OpenAPI document.

One test per operation, parameter or value, for the services in GENERATED.
Each rule is a documented promise, not a guess:

  example     the documented example request answers a documented status, with
              no-store, open CORS and an X-Build header, and echoes its key (1.3, 1.8)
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
import pytest

from conftest import get_spec

GENERATED = ['lists']          # services whose rules are generated; more are added as they are covered

SPEC = get_spec()
OPS = SPEC.operations(GENERATED)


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


def params_for(op, key, only_required=False):
    return {p['name']: sample(p, key) for p in op.params if p.get('required') or not only_required
            if p.get('required') or 'example' in p}


def send(api, op, params, method=None, path=None, query=None, contract=True):
    method = method or op.method.upper()
    data = headers = None
    if op.has_body:
        data, headers = b'a,b\n1,2\n', {'Content-Type': 'text/csv'}
    return api.call(method, path or op.action, params, query=query, data=data, headers=headers,
                    contract=contract)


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
    assert 'no-store' in (r.headers.get('Cache-Control') or ''), r.headers.get('Cache-Control')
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
    params = params_for(op, newkey())
    params[name] = 'abc'
    r = send(api, op, params)
    assert r.status == 400, r.describe()


@pytest.mark.parametrize('op,name', ENUM, ids=[f'{o.id} {n}=bogus' for o, n in ENUM])
def test_enum(api, newkey, op, name):
    params = params_for(op, newkey())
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
    r = api.call('OPTIONS', op.action)
    assert r.status == 204, r.describe()
    assert r.headers.get('Access-Control-Allow-Origin') == '*'
    allowed = (r.headers.get('Access-Control-Allow-Methods') or '').upper()
    assert 'GET' in allowed and 'POST' in allowed, allowed


@pytest.mark.parametrize('op', [o for o in OPS if o.method == 'get' and '/' in o.action], ids=oid)
def test_path(api, newkey, op):
    lower = send(api, op, params_for(op, newkey()))
    assert lower.status != 400, 'the baseline request itself is rejected: ' + lower.describe(300)
    svc, act = op.action.split('/', 1)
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
