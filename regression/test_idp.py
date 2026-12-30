# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""idp: federated sign-ins against a deployment, as an application and a browser do them.

Tokens are checked with PyJWT, an independent library, using the published key set. Tests that
only add to a provider share one per worker, because making its RSA key takes a second or so;
tests that change or delete one make their own. Each is deleted afterwards.
"""
import base64
import hashlib
import html
import itertools
import json
import re
import secrets
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import jwt as pyjwt
import pytest

CALLBACK = 'https://app.example.com/callback'
LOGOUT = 'https://app.example.com/bye'
FORM = {'Content-Type': 'application/x-www-form-urlencoded'}
SLACK = 120          # seconds between this machine's clock and the deployment's
CLAIMS = {'email': 'ann@example.com', 'email_verified': True, 'name': 'Ann Test', 'roles': ['tester', 'admin'],
          'address': {'country': 'AU', 'lines': ['1 Main St', None]}, 'nickname': 'Zoë 李', 'level': 3}


def b64(obj):
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip('=')


def s256(verifier):
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')


def location(r):
    """Where a 302 goes: (address without its parameters, query or fragment parameters)."""
    assert r.status == 302, r.describe()
    u = urllib.parse.urlsplit(r.headers['Location'])
    return f'{u.scheme}://{u.netloc}{u.path}', dict(urllib.parse.parse_qsl(u.query or u.fragment)), 'fragment' if u.fragment else 'query'


class Idp:
    """A provider with the user ann and the client crm, and what an application does with it."""

    def __init__(self, api, **params):
        self.api = api
        self.p = api.ok('idp/create', params)
        self.ref, self.id, self.issuer = self.p['ref'], self.p['id'], self.p['issuer']
        self.password = secrets.token_hex(8)
        try:
            self.user = self.add('ann', self.password, CLAIMS)
            self.client = self.save('crm', redirect=CALLBACK, logout=LOGOUT)
        except BaseException:
            self.delete()
            raise

    def delete(self):
        self.api.call('GET', 'idp/delete', {'ref': self.ref}, contract=False)

    def add(self, user, password=None, claims=None, **params):
        q = {'ref': self.ref, 'user': user, **params, **({'password': password} if password else {})}
        return self.api.ok('idp/users/save', q, method='POST', data=json.dumps(claims) if claims is not None else None,
                           headers={'Content-Type': 'application/json'})

    def save(self, client, **kw):
        return self.api.ok('idp/clients/save', {'ref': self.ref, 'client': client, **kw})

    def post(self, action, form, client=None, how='post'):
        """An application's POST, with the client secret in the form, or as Basic."""
        c = client or self.client
        headers = dict(FORM)
        if how == 'basic':
            pair = f"{urllib.parse.quote(c['client'], safe='')}:{urllib.parse.quote(c['secret'], safe='')}"
            headers['Authorization'] = 'Basic ' + base64.b64encode(pair.encode()).decode()
        else:
            form = {**form, 'client_id': c['client'], **({'client_secret': c['secret']} if c['secret'] else {})}
        return self.api.call('POST', f'idp/{self.id}/{action}', data=urllib.parse.urlencode(form), headers=headers)

    def request(self, **over):
        q = {'client_id': 'crm', 'redirect_uri': CALLBACK, 'response_type': 'code', 'scope': 'openid email',
             'state': 's 1&2', 'nonce': 'n1', **over}
        return {k: v for k, v in q.items() if v is not None}

    def page(self, **over):
        return self.api.get(f'idp/{self.id}/authorize', self.request(**over))

    def sign_in(self, **over):
        """The sign-in form, submitted. The redirect is not followed: it goes to a made-up application."""
        form = self.request(**{'username': 'ann', 'password': self.password, **over})
        return self.api.call('POST', f'idp/{self.id}/authorize', data=urllib.parse.urlencode(form), headers=FORM)

    def code(self, **over):
        return location(self.sign_in(**over))[1]['code']

    def swap(self, code, client=None, how='post', **extra):
        return self.post('token', {'grant_type': 'authorization_code', 'code': code, 'redirect_uri': CALLBACK, **extra}, client, how)

    def tokens(self, **over):
        r = self.swap(self.code(**over))
        assert r.status == 200, r.describe()
        return r.json

    def refresh(self, token, client=None, **extra):
        return self.post('token', {'grant_type': 'refresh_token', 'refresh_token': token, **extra}, client)

    def by_password(self, user='ann', password=None, **extra):
        return self.post('token', {'grant_type': 'password', 'username': user, 'password': password or self.password, **extra})

    def userinfo(self, token):
        return self.api.get(f'idp/{self.id}/userinfo', headers={'Authorization': 'Bearer ' + token})

    def active(self, token, client=None):
        r = self.post('introspect', {'token': token}, client)
        assert r.status == 200, r.describe()
        return r.json['active']

    def check(self, token, aud='crm', **kw):
        """What an application does: find the key the token names, then check everything."""
        keys = {k['kid']: k for k in self.api.ok(self.p['jwksUrl'])['keys']}
        key = pyjwt.PyJWK(keys[pyjwt.get_unverified_header(token)['kid']]).key
        return pyjwt.decode(token, key, algorithms=['RS256'], audience=aud, issuer=self.issuer, leeway=SLACK, **kw)


@pytest.fixture
def idp(api):
    x = Idp(api)
    yield x
    x.delete()


@pytest.fixture(scope='module')
def shared(api):
    """One provider for the tests that do not change ann or crm. They add what they need under new names."""
    x = Idp(api)
    yield x
    x.delete()


_n = itertools.count(1)


@pytest.fixture
def new():
    """new('user') -> a name no other test uses."""
    return lambda what: f'{what}-{next(_n)}-{secrets.token_hex(3)}'


def error(r, status, code):
    """An OAuth error, in the form of RFC 6749."""
    assert r.status == status and r.json['error'] == code and r.json['error_description'], r.describe()


# ================================================================ a whole sign-in
def test_a_whole_federated_sign_in(api, shared):
    doc = api.ok(shared.issuer + '/.well-known/openid-configuration')
    page = api.get(doc['authorization_endpoint'], shared.request())
    assert page.status == 200 and 'For software testing only' in page.text and 'app.example.com' in page.text
    fields = {html.unescape(a): html.unescape(b) for a, b in re.findall(r'type="hidden" name="([^"]*)" value="([^"]*)"', page.text)}
    assert fields == shared.request()                     # the form carries the whole request
    action = html.unescape(re.search(r'<form method="post" action="([^"]+)"', page.text).group(1))
    r = api.call('POST', action, data=urllib.parse.urlencode({**fields, 'username': 'ann', 'password': shared.password}), headers=FORM)
    to, q, _ = location(r)
    assert to == CALLBACK and q['state'] == 's 1&2' and set(q) == {'code', 'state'}
    t = shared.swap(q['code'])
    assert t.status == 200 and 'no-store' in t.headers['Cache-Control'], t.describe()
    claims = shared.check(t.json['id_token'])
    assert claims['sub'] == shared.user['sub'] and claims['nonce'] == 'n1' and {k: claims[k] for k in CLAIMS} == CLAIMS
    assert api.ok(doc['userinfo_endpoint'], headers={'Authorization': 'Bearer ' + t.json['access_token']}) == {**CLAIMS, 'sub': claims['sub']}


def test_discovery_agrees_with_the_addresses_create_returned(api, shared):
    r = api.get(shared.p['openidConfigurationUrl'])
    assert r.status == 200 and 'max-age=300' in r.headers['Cache-Control']
    for ours, theirs in (('issuer', 'issuer'), ('authorizeUrl', 'authorization_endpoint'), ('tokenUrl', 'token_endpoint'),
                         ('userinfoUrl', 'userinfo_endpoint'), ('jwksUrl', 'jwks_uri'), ('introspectUrl', 'introspection_endpoint'),
                         ('revokeUrl', 'revocation_endpoint'), ('logoutUrl', 'end_session_endpoint')):
        assert r.json[theirs] == shared.p[ours], ours
    index = api.ok('idp')
    assert r.json['grant_types_supported'] == index['grantTypes'] and r.json['response_types_supported'] == index['responseTypes']


def test_the_key_set_holds_one_public_rsa_key(api, shared):
    keys = api.ok(shared.p['jwksUrl'])['keys']
    assert [(k['kty'], k['alg'], k['use'], k['kid']) for k in keys] == [('RSA', 'RS256', 'sig', shared.p['kid'])]
    assert set(keys[0]) == {'kty', 'alg', 'use', 'kid', 'n', 'e'}


def test_id_token_claims(shared):
    t = shared.tokens()
    c = shared.check(t['id_token'])
    assert c['exp'] - c['iat'] == t['expires_in'] == shared.p['lifeSeconds'] and abs(c['iat'] - time.time()) < SLACK
    assert 0 <= c['iat'] - c['auth_time'] < SLACK
    half = hashlib.sha256(t['access_token'].encode()).digest()[:16]
    assert c['at_hash'] == base64.urlsafe_b64encode(half).decode().rstrip('=')
    a = shared.check(t['access_token'])
    assert (a['sub'], a['client_id'], a['scope']) == (c['sub'], 'crm', 'openid email') and a['jti'] and 'email' not in a


# ================================================================ the sign-in page
def test_the_page_cannot_be_framed_and_loads_nothing(shared):
    h = shared.page().headers
    assert "frame-ancestors 'none'" in h['Content-Security-Policy'] and "default-src 'none'" in h['Content-Security-Policy']
    assert h['X-Frame-Options'] == 'DENY' and 'no-store' in h['Cache-Control'] and h['Content-Type'].startswith('text/html')


@pytest.mark.parametrize('name', ['state', 'nonce', 'login_hint', 'client_id', 'redirect_uri', 'response_type'])
def test_the_page_escapes_what_it_is_sent(shared, name):
    r = shared.page(**{name: '"\'><script>alert(1)</script>'})
    assert r.status in (200, 400) and '<script' not in r.text.lower()


def test_login_hint_fills_in_the_user_name(shared):
    assert re.search(r'id="username"[^>]*value="ann"', shared.page(login_hint='ann').text)


@pytest.mark.parametrize('who', [{'password': 'wrong'}, {'username': 'nobody'}, {'username': 'ANN'}, {'password': ''}, {'username': ''}], ids=str)
def test_a_wrong_user_or_password_shows_the_page_again(shared, who):
    r = shared.sign_in(**who)
    assert r.status == 401 and 'Location' not in r.headers and 'id="password"' in r.text
    assert 'value="wrong"' not in r.text and shared.password not in r.text


def test_credentials_in_the_address_are_refused(api, shared):
    q = shared.request(username='ann', password=shared.password)
    for method in ('GET', 'POST'):
        r = api.call(method, f'idp/{shared.id}/authorize', q)
        assert r.status == 400 and 'Location' not in r.headers and shared.password not in r.text


@pytest.mark.parametrize('uri', ['https://evil.example/', CALLBACK + '/', CALLBACK + '?x=1', CALLBACK.upper(), CALLBACK.replace('https', 'http'),
                                 CALLBACK.replace('.com', '.com:444'), 'https://app.example.com', '', None], ids=str)
def test_only_the_exact_redirect_address_will_do(shared, uri):
    for r in (shared.page(redirect_uri=uri), shared.sign_in(redirect_uri=uri)):
        assert r.status == 400 and 'Location' not in r.headers and 'href=' not in r.text, r.describe()


@pytest.mark.parametrize('client', ['nobody', '', None, 'CRM', 'x' * 200], ids=lambda c: str(c)[:10])
def test_an_unknown_client_is_an_error_page(shared, client):
    r = shared.page(client_id=client)
    assert r.status == 400 and 'Location' not in r.headers and 'href=' not in r.text


@pytest.mark.parametrize('over,code', [
    ({'response_type': 'code magic'}, 'unsupported_response_type'), ({'response_mode': 'web_message'}, 'invalid_request'),
    ({'response_type': 'code id_token', 'response_mode': 'query'}, 'invalid_request'), ({'response_type': 'code id_token', 'nonce': None}, 'invalid_request'), ({'response_type': None}, 'unsupported_response_type'),
    ({'response_type': 'id_token', 'nonce': None}, 'invalid_request'), ({'response_type': 'id_token', 'scope': 'email'}, 'invalid_scope'),
    ({'code_challenge': 'x' * 43, 'code_challenge_method': 'S512'}, 'invalid_request'), ({'prompt': 'none'}, 'login_required')], ids=str)
def test_an_error_is_a_page_with_a_link_and_never_a_redirect(shared, over, code):
    r = shared.sign_in(**over)
    assert r.status == 400 and 'Location' not in r.headers
    link = html.unescape(re.search(r'id="continue" href="([^"]+)"', r.text).group(1))
    assert link.startswith(CALLBACK) and f'error={code}' in link and 'state=s' in link


# ================================================================ codes, and who may use them
def test_a_code_works_once(shared):
    code = shared.code()
    assert shared.swap(code).status == 200
    error(shared.swap(code), 400, 'invalid_grant')


def test_a_code_is_for_its_own_client_and_address(shared, new):
    other = shared.save(new('client'), redirect=CALLBACK)
    error(shared.swap(shared.code(), other), 400, 'invalid_grant')
    code = shared.code()
    error(shared.swap(code, redirect_uri=LOGOUT), 400, 'invalid_grant')
    error(shared.swap(code), 400, 'invalid_grant')              # a failed attempt uses it up


@pytest.mark.parametrize('code', ['', 'made-up', 'x' * 2000], ids=['empty', 'made up', 'long'])
def test_a_made_up_code_is_refused(shared, code):
    error(shared.swap(code), 400, 'invalid_grant')


@pytest.mark.parametrize('method', ['S256', 'plain', None])
def test_pkce(shared, method):
    verifier = secrets.token_urlsafe(32)
    over = {'code_challenge': s256(verifier) if method == 'S256' else verifier, 'code_challenge_method': method}
    assert shared.swap(shared.code(**over), code_verifier=verifier).status == 200
    error(shared.swap(shared.code(**over), code_verifier=secrets.token_urlsafe(32)), 400, 'invalid_grant')
    error(shared.swap(shared.code(**over)), 400, 'invalid_grant')
    error(shared.swap(shared.code(), code_verifier=verifier), 400, 'invalid_grant')       # nobody asked for PKCE


def test_a_public_client_has_no_secret_and_must_use_pkce(shared, new):
    spa = shared.save(new('spa'), redirect=CALLBACK, public='true')
    assert spa['secret'] is None and spa['public'] is True
    assert shared.sign_in(client_id=spa['client']).status == 400
    verifier = secrets.token_urlsafe(32)
    code = shared.code(client_id=spa['client'], code_challenge=s256(verifier), code_challenge_method='S256')
    t = shared.swap(code, spa, code_verifier=verifier)
    assert t.status == 200 and shared.check(t.json['id_token'], aud=spa['client'])
    assert shared.refresh(t.json['refresh_token'], spa).status == 200
    error(shared.post('token', {'grant_type': 'client_credentials'}, spa), 400, 'unauthorized_client')


@pytest.mark.parametrize('how', ['post', 'basic'])
def test_the_client_secret_can_be_in_the_form_or_the_header(shared, how):
    assert shared.swap(shared.code(), how=how).status == 200
    error(shared.swap(shared.code(), {'client': 'crm', 'secret': 'wrong'}, how), 401, 'invalid_client')
    error(shared.swap(shared.code(), {'client': 'nobody', 'secret': shared.client['secret']}, how), 401, 'invalid_client')


@pytest.mark.parametrize('action', ['token', 'introspect', 'revoke'])
def test_the_application_endpoints_need_a_post_and_a_client(api, shared, action):
    error(api.get(f'idp/{shared.id}/{action}'), 405, 'invalid_request')
    form = {'grant_type': 'client_credentials', 'token': 'x', 'client_id': 'crm'}
    error(api.call('POST', f'idp/{shared.id}/{action}', data=urllib.parse.urlencode(form), headers=FORM), 401, 'invalid_client')


# ================================================================ the other ways to a token
@pytest.mark.parametrize('kind', ['token', 'id_token', 'id_token token', 'token id_token'])
def test_implicit_sign_ins_return_tokens_in_the_fragment(shared, kind):
    to, q, where = location(shared.sign_in(response_type=kind))
    assert to == CALLBACK and where == 'fragment' and q['state'] == 's 1&2'
    assert ('access_token' in q, 'id_token' in q) == (kind != 'id_token', kind != 'token')
    assert 'refresh_token' not in q
    if 'id_token' in q:
        c = shared.check(q['id_token'])
        assert c['nonce'] == 'n1' and ('at_hash' in c) == ('access_token' in q)
    if 'access_token' in q:
        assert shared.userinfo(q['access_token']).json['sub'] == shared.user['sub']


def posted(r):
    """What the form_post page would send, and where."""
    assert r.status == 200 and 'Location' not in r.headers and "script-src 'sha256-" in r.headers['Content-Security-Policy'], r.describe()
    fields = {html.unescape(a): html.unescape(b) for a, b in re.findall(r'type="hidden" name="([^"]*)" value="([^"]*)"', r.text)}
    return html.unescape(re.search(r'<form method="post" action="([^"]+)"', r.text).group(1)), fields


@pytest.mark.parametrize('kind,has', [('code id_token', {'code', 'id_token'}), ('code', {'code'}), ('id_token', {'id_token'}),
                                      ('code token', {'code', 'access_token'}), ('code id_token token', {'code', 'id_token', 'access_token'})])
def test_form_post_as_a_portal_uses_it(shared, kind, has):
    to, q = posted(shared.sign_in(response_type=kind, response_mode='form_post'))
    assert to == CALLBACK and q['state'] == 's 1&2' and set(q) & {'code', 'id_token', 'access_token'} == has
    if 'id_token' in has:
        c = shared.check(q['id_token'])
        assert c['nonce'] == 'n1' and ('c_hash' in c, 'at_hash' in c) == ('code' in has, 'access_token' in has)
        if 'code' in has:
            half = hashlib.sha256(q['code'].encode()).digest()[:16]
            assert c['c_hash'] == base64.urlsafe_b64encode(half).decode().rstrip('=')
    if 'code' in has:
        assert shared.check(shared.swap(q['code']).json['id_token'])['sub'] == shared.user['sub']


def test_with_form_post_errors_and_cancel_are_buttons(shared):
    page = shared.page(response_mode='form_post')
    assert re.search(r'name="error" value="access_denied"', page.text) and 'id="cancel"' in page.text
    r = shared.page(response_mode='form_post', prompt='none')
    assert r.status == 400 and 'name="error" value="login_required"' in r.text and '<script' not in r.text


# ================================================================ how the user signed in
@pytest.fixture(scope='module')
def methods(shared):
    """The sign-in methods of the shared provider."""
    for q in ({'method': 'pw', 'amr': 'pwd', 'acr': 'urn:x:1'}, {'method': 'mfa', 'amr': 'pwd otp mfa', 'acr': 'urn:x:2'},
              {'method': 'stale', 'amr': 'pwd', 'age': 7200}, {'method': 'bare'}, {'method': 'refused', 'error': 'unmet_authentication_requirements'}):
        shared.api.ok('idp/methods/save', {'ref': shared.ref, **q})
    return shared


@pytest.mark.parametrize('method,amr,acr,age', [('pw', ['pwd'], 'urn:x:1', 0), ('mfa', ['pwd', 'otp', 'mfa'], 'urn:x:2', 0),
                                                ('stale', ['pwd'], None, 7200), ('bare', None, None, 0), ('none', None, None, 0)])
def test_a_method_chosen_at_the_sign_in(methods, method, amr, acr, age):
    first = methods.tokens(method=method)
    for t in (first, methods.refresh(first['refresh_token']).json, methods.by_password(method=method).json):
        c = methods.check(t['id_token'])
        assert (c.get('amr'), c.get('acr')) == (amr, acr)
        a = methods.check(t['access_token'])
        assert (a.get('amr'), a.get('acr'), a.get('auth_time')) == (amr, acr, None if method == 'none' else c['auth_time'])
        who = methods.userinfo(t['access_token']).json
        assert (who.get('amr'), who.get('acr')) == (amr, acr)
    c = methods.check(first['id_token'])
    assert abs(c['iat'] - c['auth_time'] - age) < SLACK
    assert methods.post('introspect', {'token': first['access_token']}).json.get('acr') == acr


@pytest.mark.parametrize('asked,acr', [('urn:x:2', 'urn:x:2'), ('urn:x:9 urn:x:1 urn:x:2', 'urn:x:1'), ('urn:x:9', None)])
def test_what_the_application_asks_for_is_met_if_it_can_be(methods, asked, acr):
    page = methods.page(acr_values=asked)
    assert page.status == 200 and asked in page.text
    assert methods.check(methods.tokens(acr_values=asked)['id_token']).get('acr') == acr


def test_a_users_own_method_comes_before_what_is_asked(api, methods, new):
    name = new('user')
    u = methods.add(name, 'pw', {'amr': ['fixed'], 'acr': 'fixed'}, method='pw')
    assert u['method'] == 'pw'
    acr = lambda **q: methods.check(methods.by_password(name, 'pw', **q).json['id_token']).get('acr')
    assert (acr(acr_values='urn:x:2'), acr(method='mfa'), acr(method='bare'), acr(method='none')) == ('urn:x:1', 'urn:x:2', None, 'fixed')
    assert api.ok('idp/users/save', {'ref': methods.ref, 'user': name})['method'] == 'pw'           # kept
    assert api.ok('idp/users/save', {'ref': methods.ref, 'user': name, 'method': 'none'})['method'] is None
    assert acr() == 'fixed'


def test_a_refusal_reaches_the_application_after_the_right_password(methods):
    to, q, _ = location(methods.sign_in(method='refused'))
    assert to == CALLBACK and q['error'] == 'unmet_authentication_requirements' and q['state'] == 's 1&2' and 'code' not in q
    assert posted(methods.sign_in(method='refused', response_mode='form_post'))[1]['error'] == 'unmet_authentication_requirements'
    assert methods.sign_in(method='refused', password='wrong').status == 401
    error(methods.by_password(method='refused'), 400, 'unmet_authentication_requirements')


def test_the_page_offers_the_methods_and_discovery_the_levels(api, methods, idp):
    offered = re.findall(r'<option value="([^"]*)"', methods.page().text)
    assert offered == ['', 'bare', 'mfa', 'pw', 'refused', 'stale', 'none']
    assert '<select' not in idp.page().text                     # a provider without methods
    api.ok('idp/methods/save', {'ref': idp.ref, 'method': 'a', 'acr': 'urn:x:7'})
    assert api.ok(idp.p['openidConfigurationUrl'])['acr_values_supported'] == ['urn:x:7']


def test_methods_are_saved_whole_listed_and_deleted(api, idp):
    q = {'ref': idp.ref, 'method': 'm'}
    first = api.ok('idp/methods/save', {**q, 'amr': 'b a b', 'acr': 'x', 'age': 5})
    assert (first['amr'], first['acr'], first['age'], first['error'], first['created']) == (['b', 'a'], 'x', 5, None, True)
    t = idp.tokens(method='m')
    again = api.ok('idp/methods/save', {**q, 'amr': 'c'})
    assert (again['amr'], again['acr'], again['age'], again['created']) == (['c'], None, 0, False)
    assert idp.check(idp.refresh(t['refresh_token']).json['id_token'])['amr'] == ['b', 'a']        # as it was at the sign-in
    api.ok('idp/users/save', {'ref': idp.ref, 'user': 'ann', 'method': 'm'})
    assert [m['method'] for m in api.ok('idp/methods/list', {'ref': idp.ref})['methods']] == ['m']
    assert api.ok('idp/methods/delete', q)['deleted'] is True
    assert api.get('idp/methods/delete', q).status == 404
    error(idp.by_password(), 400, 'invalid_request')            # ann's own method is gone: said, not guessed
    assert idp.sign_in().status == 400


@pytest.mark.parametrize('q', [{'method': 'none'}, {'method': 'a b'}, {'age': -1}, {'age': 31536001}, {'age': 'old'}, {'acr': 'a b'}, {'error': 'No!'},
                               {'error': 'access_denied', 'amr': 'pwd'}, {'amr': ' '.join(f'a{n}' for n in range(21))}], ids=lambda q: str(q)[:30])
def test_a_method_that_cannot_be_saved_is_a_400(api, shared, q):
    assert api.get('idp/methods/save', {'ref': shared.ref, 'method': 'x', **q}).status == 400


def test_a_method_that_is_not_there(api, shared, new):
    assert api.get('idp/users/save', {'ref': shared.ref, 'user': new('user'), 'method': 'nosuch'}).status == 400
    assert shared.sign_in(method='nosuch').status == 400
    error(shared.by_password(method='nosuch'), 400, 'invalid_request')


# ================================================================ the other grants
def test_password_grant(shared):
    t = shared.by_password()
    assert t.status == 200 and shared.check(t.json['id_token'])['sub'] == shared.user['sub'] and t.json['scope'] == 'openid'
    error(shared.by_password(password='wrong'), 400, 'invalid_grant')
    error(shared.by_password(user='nobody'), 400, 'invalid_grant')


def test_client_credentials_are_for_the_application_itself(shared):
    t = shared.post('token', {'grant_type': 'client_credentials', 'scope': 'orders:read'})
    assert t.status == 200 and set(t.json) == {'access_token', 'token_type', 'expires_in', 'scope'}
    c = shared.check(t.json['access_token'])
    assert c['sub'] == 'crm' and c['scope'] == 'orders:read'
    error(shared.userinfo(t.json['access_token']), 401, 'invalid_token')          # there is no user


@pytest.mark.parametrize('grant', ['', 'implicit', 'magic'])
def test_an_unknown_grant_is_refused(shared, grant):
    error(shared.post('token', {'grant_type': grant}), 400, 'unsupported_grant_type')


def test_without_openid_there_is_no_id_token(shared):
    t = shared.by_password(scope='orders:read').json
    assert 'id_token' not in t and t['scope'] == 'orders:read'
    error(shared.userinfo(t['access_token']), 403, 'insufficient_scope')


# ================================================================ refresh, userinfo, introspect, revoke
def test_a_refresh_token_works_once_and_keeps_the_sign_in(shared):
    first = shared.tokens()
    second = shared.refresh(first['refresh_token'])
    assert second.status == 200 and second.json['refresh_token'] != first['refresh_token']
    a, b = shared.check(first['id_token']), shared.check(second.json['id_token'])
    assert (a['sub'], a['auth_time']) == (b['sub'], b['auth_time']) and 'nonce' not in b
    error(shared.refresh(first['refresh_token']), 400, 'invalid_grant')
    assert shared.refresh(second.json['refresh_token']).status == 200


def test_a_refresh_can_narrow_the_scope_but_not_widen_it(shared, new):
    t = shared.tokens()
    error(shared.refresh(t['refresh_token'], scope='openid admin'), 400, 'invalid_scope')
    n = shared.refresh(shared.tokens()['refresh_token'], scope='openid')
    assert n.status == 200 and n.json['scope'] == 'openid'
    other = shared.save(new('client'), redirect=CALLBACK)
    t = shared.tokens()
    error(shared.refresh(t['refresh_token'], other), 400, 'invalid_grant')
    assert shared.refresh(t['refresh_token']).status == 200          # another client's attempt does not use it up


def test_userinfo_takes_only_a_good_access_token(api, shared):
    t = shared.tokens()
    good = t['access_token']
    assert api.call('POST', f'idp/{shared.id}/userinfo', data='access_token=' + good, headers=FORM).status == 200
    head, body, sig = good.split('.')
    unsigned = b64({'alg': 'none', 'typ': 'JWT'})
    for bad in (t['id_token'], t['refresh_token'], f'{head}.{body}.{"A" * len(sig)}', f'{unsigned}.{body}.', 'x', 'a.b.c'):
        error(shared.userinfo(bad), 401, 'invalid_token')
    error(api.get(f'idp/{shared.id}/userinfo'), 401, 'invalid_token')


def test_a_token_from_another_provider_is_refused(shared, idp):
    t = idp.tokens()
    error(shared.userinfo(t['access_token']), 401, 'invalid_token')
    assert shared.active(t['access_token']) is False and shared.active(t['refresh_token']) is False
    with pytest.raises(KeyError):               # the kid is not in the other key set
        shared.check(t['id_token'])
    error(shared.swap(idp.code(), idp.client), 401, 'invalid_client')


def test_introspect(shared):
    t = shared.tokens()
    a = shared.post('introspect', {'token': t['access_token']}).json
    assert a['active'] is True and a['sub'] == shared.user['sub'] and a['client_id'] == 'crm' and a['token_type'] == 'Bearer'
    r = shared.post('introspect', {'token': t['refresh_token']}).json
    assert r['active'] is True and r['token_type'] == 'refresh_token' and r['exp'] > a['exp']
    for bad in (t['id_token'], 'made-up'):
        assert shared.post('introspect', {'token': bad}).json == {'active': False}
    error(shared.post('introspect', {}), 400, 'invalid_request')


def test_revoke(shared, new):
    other = shared.save(new('client'), redirect=CALLBACK)
    t = shared.tokens()
    for token in (t['access_token'], t['refresh_token']):
        assert shared.post('revoke', {'token': token}, other).status == 200
        assert shared.active(token) is True                     # only its own client can revoke a token
        assert shared.post('revoke', {'token': token}).status == 200
        assert shared.active(token) is False
    error(shared.userinfo(t['access_token']), 401, 'invalid_token')
    error(shared.refresh(t['refresh_token']), 400, 'invalid_grant')
    assert shared.post('revoke', {'token': 'made-up'}).status == 200          # RFC 7009: the same answer


# ================================================================ logout
def test_logout_returns_with_an_id_token_and_links_without(api, shared):
    t = shared.tokens()['id_token']
    out = f'idp/{shared.id}/logout'
    r = api.get(out, {'post_logout_redirect_uri': LOGOUT, 'id_token_hint': t, 'state': 'z 1'})
    assert location(r)[:2] == (LOGOUT, {'state': 'z 1'})
    r = api.get(out, {'post_logout_redirect_uri': LOGOUT, 'client_id': 'crm'})
    assert r.status == 200 and f'href="{LOGOUT}"' in r.text
    r = api.get(out)
    assert r.status == 200 and 'href=' not in r.text


@pytest.mark.parametrize('q', [{'post_logout_redirect_uri': 'https://evil.example/'}, {'post_logout_redirect_uri': CALLBACK},
                               {'client_id': 'nobody', 'id_token_hint': 'x'}], ids=['unknown', 'the sign-in address', 'no client'])
def test_logout_goes_nowhere_else(api, shared, q):
    r = api.get(f'idp/{shared.id}/logout', {'post_logout_redirect_uri': LOGOUT, 'id_token_hint': shared.tokens()['id_token'], **q})
    assert r.status == 400 and 'Location' not in r.headers and 'href=' not in r.text


# ================================================================ users
def test_a_user_can_be_made_with_nothing_but_a_name(api, shared, new):
    name = new('user')
    u = api.ok('idp/users/save', {'ref': shared.ref, 'user': name})
    assert u['created'] is True and len(u['password']) >= 12 and u['sub'] and u['claims'] == {}
    assert shared.by_password(name, u['password']).status == 200


def test_saving_again_changes_only_what_is_given(api, shared, new):
    name = new('user')
    first = shared.add(name, 'one', {'email': 'a@example.com', 'x': 1})
    u = shared.add(name, claims={'email': 'b@example.com'})
    assert (u['created'], u['password'], u['sub'], u['claims']) == (False, None, first['sub'], {'email': 'b@example.com'})
    t = shared.by_password(name, 'one')
    assert t.status == 200 and shared.check(t.json['id_token'])['email'] == 'b@example.com'
    u = api.ok('idp/users/save', {'ref': shared.ref, 'user': name, 'password': 'two'})
    assert u['claims'] == {'email': 'b@example.com'}
    error(shared.by_password(name, 'one'), 400, 'invalid_grant')
    assert shared.by_password(name, 'two').status == 200


def test_sub_can_be_chosen_is_unique_and_cannot_change(api, shared, new):
    a, b, sub = new('user'), new('user'), new('sub')
    assert shared.add(a, 'pw', sub=sub)['sub'] == sub
    assert shared.check(shared.by_password(a, 'pw').json['id_token'])['sub'] == sub
    assert api.get('idp/users/save', {'ref': shared.ref, 'user': a, 'sub': sub}).status == 200
    assert api.get('idp/users/save', {'ref': shared.ref, 'user': a, 'sub': sub + 'x'}).status == 409
    assert api.get('idp/users/save', {'ref': shared.ref, 'user': b, 'sub': sub}).status == 409
    api.ok('idp/users/delete', {'ref': shared.ref, 'user': a})
    assert api.ok('idp/users/save', {'ref': shared.ref, 'user': b, 'sub': sub})['sub'] == sub


@pytest.mark.parametrize('claims', [{c: 'x'} for c in ('iss', 'sub', 'aud', 'exp', 'nonce', 'scope', 'password')]
                         + [[1], 'text', {'big': 'x' * 9000}], ids=lambda c: str(c)[:20])
def test_claims_that_cannot_be_saved_are_a_400(api, shared, new, claims):
    r = api.post('idp/users/save', {'ref': shared.ref, 'user': new('user')}, data=json.dumps(claims), headers={'Content-Type': 'application/json'})
    assert r.status == 400, r.describe()


def test_claims_as_base64_on_a_get(api, shared, new):
    q = {'ref': shared.ref, 'user': new('user'), 'claims64': b64(CLAIMS)}
    assert api.ok('idp/users/save', q)['claims'] == CLAIMS
    assert api.post('idp/users/save', q, data='{}', headers={'Content-Type': 'application/json'}).status == 400    # both


def test_a_deleted_user_is_out_at_once(api, shared, new):
    name = new('user')
    shared.add(name, 'pw')
    t = shared.by_password(name, 'pw').json
    code = shared.code(username=name, password='pw')
    assert api.ok('idp/users/delete', {'ref': shared.ref, 'user': name})['deleted'] is True
    error(shared.by_password(name, 'pw'), 400, 'invalid_grant')
    error(shared.swap(code), 400, 'invalid_grant')
    error(shared.refresh(t['refresh_token']), 400, 'invalid_grant')
    error(shared.userinfo(t['access_token']), 401, 'invalid_token')
    assert api.get('idp/users/delete', {'ref': shared.ref, 'user': name}).status == 404


def test_lists_show_what_there_is_and_no_secrets(api, idp):
    for n in range(4):
        idp.add(f'u{n}', 'pw')
        idp.save(f'c{n}', redirect=CALLBACK)
    r = api.get('idp/users/list', {'ref': idp.ref})
    assert [u['user'] for u in r.json['users']] == ['ann', 'u0', 'u1', 'u2', 'u3'] and r.json['count'] == 5 and r.json['more'] is False
    assert not re.search('hash|salt|password|private', r.text, re.I)
    r = api.get('idp/clients/list', {'ref': idp.ref})
    assert [c['client'] for c in r.json['clients']] == ['c0', 'c1', 'c2', 'c3', 'crm'] and 'secret' not in r.text.lower()
    r = api.ok('idp/users/list', {'ref': idp.ref, 'limit': 3})
    assert r['count'] == 3 and r['more'] is True


# ================================================================ clients
@pytest.mark.parametrize('uri', ['http://app.example.com/', 'javascript:alert(1)', 'data:text/html,x', '/callback', 'app.example.com',
                                 'https://a.example/#x', 'https://user:pw@a.example/', 'myapp:/cb', ' '.join(['https://a.example/'] * 11)],
                         ids=lambda u: u[:26])
def test_an_unsafe_redirect_address_is_a_400(api, shared, new, uri):
    for name in ('redirect', 'logout'):
        assert api.get('idp/clients/save', {'ref': shared.ref, 'client': new('client'), name: uri}).status == 400


@pytest.mark.parametrize('uri', ['https://a.example/cb?tenant=1', 'http://localhost:3000/cb', 'http://127.0.0.1/', 'com.example.app:/cb'])
def test_a_usable_redirect_address(shared, new, uri):
    c = shared.save(new('client'), redirect=f'https://first.example/ {uri}')
    assert c['redirects'] == ['https://first.example/', uri]
    r = shared.sign_in(client_id=c['client'], redirect_uri=uri)
    assert r.status == 302 and r.headers['Location'].startswith(uri + ('&' if '?' in uri else '?') + 'code='), r.describe()


def test_a_client_secret_can_be_replaced(shared, new):
    c = shared.save(new('client'), redirect=CALLBACK)
    f = {'grant_type': 'client_credentials'}
    kept = shared.save(c['client'], redirect=LOGOUT)
    assert kept['secret'] is None and kept['created'] is False and kept['redirects'] == [LOGOUT]
    assert shared.post('token', f, c).status == 200
    renewed = shared.save(c['client'], newsecret='true')
    error(shared.post('token', f, c), 401, 'invalid_client')
    assert shared.post('token', f, renewed).status == 200


def test_a_client_cannot_change_kind_and_can_be_deleted(api, shared, new):
    c = shared.save(new('client'), redirect=CALLBACK)
    assert api.get('idp/clients/save', {'ref': shared.ref, 'client': c['client'], 'public': 'true'}).status == 409
    assert api.ok('idp/clients/delete', {'ref': shared.ref, 'client': c['client']})['deleted'] is True
    error(shared.post('token', {'grant_type': 'client_credentials'}, c), 401, 'invalid_client')
    assert shared.page(client_id=c['client']).status == 400
    assert api.get('idp/clients/delete', {'ref': shared.ref, 'client': c['client']}).status == 404
    assert api.ok('idp/clients/save', {'ref': shared.ref})['client'].startswith('client-')          # a name is made up


# ================================================================ providers
@pytest.mark.parametrize('life', [59, 0, -60, 1.5, 'soon', 'over'])
def test_a_life_that_cannot_be_used_is_a_400(api, life):
    top = api.ok('idp')['maxLifeSeconds']
    assert api.get('idp/create', {'life': top + 1 if life == 'over' else life}).status == 400


ACTIONS = ['delete', 'users/save', 'users/list', 'users/delete', 'clients/save', 'clients/list', 'clients/delete',
           'methods/save', 'methods/list', 'methods/delete']


@pytest.mark.parametrize('action', ACTIONS)
def test_only_the_reference_opens_a_provider(api, shared, action):
    q = {'user': 'ann', 'client': 'crm', 'method': 'm'}
    for ref, status in ((shared.id, 400), ('i' + '0' * 40, 404), (shared.ref[:-1] + ('0' if shared.ref[-1] != '0' else '1'), 404), ('', 400)):
        assert api.get('idp/' + action, {**q, 'ref': ref}).status == status, ref
    assert shared.by_password().status == 200


def test_details_never_show_the_reference_or_the_private_key(api, shared):
    for q in ({'id': shared.id}, {'ref': shared.ref}, {'id': shared.id.upper()}):
        r = api.get('idp/get', q)
        assert r.status == 200 and r.json['issuer'] == shared.issuer
        assert shared.ref not in r.text and 'PRIVATE' not in r.text


def test_a_deleted_provider_is_gone_everywhere(api, idp):
    for n in range(30):                                     # more than one batch
        api.ok('idp/users/save', {'ref': idp.ref, 'user': f'u{n}', 'password': 'pw'})
    t = idp.tokens()
    d = api.ok('idp/delete', {'ref': idp.ref})
    assert d['deleted'] is True and d['more'] is False and d['itemsDeleted'] == 32
    for path in ('jwks.json', '.well-known/openid-configuration', 'authorize', 'logout'):
        assert api.get(f'idp/{idp.id}/{path}').status == 404, path
    assert idp.userinfo(t['access_token']).status == 404
    assert idp.refresh(t['refresh_token']).status == 404
    assert api.get('idp/get', {'id': idp.id}).status == 404
    assert api.get('idp/users/list', {'ref': idp.ref}).status == 404


# ================================================================ time
@pytest.mark.slow
def test_a_code_lasts_a_minute(shared):
    code = shared.code()
    time.sleep(62)
    error(shared.swap(code), 400, 'invalid_grant')


@pytest.mark.slow
def test_a_token_lasts_as_long_as_the_provider_says(api):
    x = Idp(api, life=60)
    try:
        t = x.tokens()
        assert t['expires_in'] == 60 and x.userinfo(t['access_token']).status == 200
        time.sleep(62)
        error(x.userinfo(t['access_token']), 401, 'invalid_token')
        assert x.active(t['access_token']) is False
        r = api.get(f'idp/{x.id}/logout', {'post_logout_redirect_uri': LOGOUT, 'id_token_hint': t['id_token']})
        assert r.status == 200 and f'href="{LOGOUT}"' in r.text         # an old hint: a link, not a redirect
        assert x.refresh(t['refresh_token']).status == 200              # what refresh tokens are for
    finally:
        x.delete()


# ================================================================ many at once
def at_once(n, fn):
    with ThreadPoolExecutor(n) as pool:
        return list(pool.map(lambda _: fn(), range(n)))


@pytest.mark.concurrency
def test_parallel_sign_ins(shared):
    with ThreadPoolExecutor(8) as pool:
        out = list(pool.map(lambda _: shared.tokens(), range(24)))
    assert len({t['refresh_token'] for t in out}) == 24
    assert {shared.check(t['id_token'])['sub'] for t in out} == {shared.user['sub']}


@pytest.mark.concurrency
def test_of_parallel_uses_of_one_code_or_refresh_token_one_wins(shared):
    code = shared.code()
    assert sorted(r.status for r in at_once(6, lambda: shared.swap(code))) == [200] + [400] * 5
    token = shared.tokens()['refresh_token']
    assert sorted(r.status for r in at_once(6, lambda: shared.refresh(token))) == [200] + [400] * 5


@pytest.mark.concurrency
def test_a_user_and_a_client_made_by_several_callers_at_once_are_made_once(shared, new):
    user, client = new('user'), new('client')
    users = at_once(6, lambda: shared.add(user, 'pw'))
    assert len({u['sub'] for u in users}) == 1 and [u['created'] for u in users].count(True) == 1
    assert shared.check(shared.by_password(user, 'pw').json['id_token'])['sub'] == users[0]['sub']
    made = [c for c in at_once(6, lambda: shared.save(client, redirect=CALLBACK)) if c['secret']]
    assert len(made) == 1 and shared.post('token', {'grant_type': 'client_credentials'}, made[0]).status == 200
