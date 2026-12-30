# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""Script B - the main load. Users do nothing until the state is 'names', then the work of
whichever state is active, and stop at 'finish'.

Each user starts one iteration every PACE[state] seconds (or straight after the last one, if
that took longer), so the load is about users / PACE iterations a second.
"""
import base64
import hashlib
import json
import os
import time
import urllib.parse

import gevent
from locust import HttpUser, events, task
from locust.exception import StopUser
from locust.runners import WorkerRunner

import person
from ltlib import ACTIVE, BASE, IDP_CLIENTS, IDP_METHODS, JWT_KEYS, NS, PERF_KEY, StateWatcher, checked, control, idp_clients, jwt_keys, \
    query, set_var
from person import code, rnd

# webhook runs faster than names on purpose: it has the same time to take every event off the
# queues that names had to put them on. At equal rates it would finish with events left over,
# and recon would (rightly) report them as short.
# idp makes seven requests an iteration, so it runs slower: about 4 a second for each user, as in names.
PACE = {'names': 1.0, 'totp': 1.0, 'passkey': 1.0, 'webhook': 0.7, 'lock': 1.0, 'qr': 1.0,
        'jwt': 1.0, 'idp': 1.75}
MAX_ERROR_PERCENT = float(os.environ.get('LOADTEST_MAX_ERROR_PERCENT') or 1)

BASE32 = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'
TOTP_SECRET_CHARS = 20

watcher = StateWatcher()


def token():
    """32 random bytes as base64url: a challenge, state, nonce or PKCE verifier."""
    return base64.urlsafe_b64encode(os.urandom(32)).decode().rstrip('=')


def claims_of(jwt):
    part = jwt.split('.')[1]
    return json.loads(base64.urlsafe_b64decode(part + '=' * (-len(part) % 4)))


queues = set()          # webhook queues this process has not yet found empty


class Tester(HttpUser):
    host = BASE
    current = None

    def api(self, path, params, check=None, method='GET', **kw):
        return checked(self.client, f'{self.current} {path[1:]}', path, params, check, method, **kw)

    @task
    def iterate(self):
        state = watcher.state
        if state in ('finish', 'failed'):
            raise StopUser()
        if state not in ACTIVE:
            gevent.sleep(0.25)
            return
        if state != self.current:
            self.current = state
            gevent.sleep(rnd.random() * PACE[state])     # so the users do not move in step
        started = time.monotonic()
        getattr(self, 'do_' + state)()
        gevent.sleep(max(0, PACE[state] - (time.monotonic() - started)))

    def random_user(self, list_id):
        body = self.api('/lists/random', {'key': list_id},
                        lambda b: None if (b['record'] or {}).get('userid') else 'no user in the list')
        return body and body['record']['userid']

    # ---- the states
    def do_names(self):
        list_id = rnd.choice(watcher.lists)
        started = time.perf_counter()
        names = self.api('/names/get', {'region': 'ANY'})
        if not names:
            return
        # Each names/get, as this user saw it, goes to perf: run.py reads the statistics back.
        self.api('/perf/add', {'key': PERF_KEY, 'value': round((time.perf_counter() - started) * 1000, 1)},
                 lambda b: None if b.get('recorded') == 1 else f"perf/add did not record one value: {b}")
        who = person.make(names)
        if not self.api('/lists/push', {'key': list_id, **who}):
            return
        if not self.api('/webhook/receive', {'key': list_id}, method='POST', json=who):
            return
        self.api('/recon/expect', {'key': list_id, 'value': who['userid']})

    def do_totp(self):
        userid = self.random_user(rnd.choice(watcher.lists))
        if userid:
            self.api('/totp/set', {'key': NS + '_totp', 'user': userid,
                                   'secret': code(TOTP_SECRET_CHARS, BASE32)})

    def do_passkey(self):
        userid = self.random_user(rnd.choice(watcher.lists))
        if userid:
            # A new device (passkey key) every time: no clashes, and never the 100-per-key limit.
            # localhost is the one relying party every deployment accepts.
            self.api('/passkey/register', {'key': f'{NS}_device_{code(10)}', 'user': userid,
                                           'rpid': 'localhost', 'challenge': token()},
                     lambda b: None if b['saved'] and b['user'] == userid else 'the passkey was not saved')

    def do_webhook(self):
        # Nothing is added to the queues in this state, so one found empty stays empty: choose
        # at random from the others, and start on all of them again when none is left.
        if not queues:
            queues.update(watcher.lists)
        list_id = rnd.choice(sorted(queues))
        event = self.api('/webhook/pop', {'key': list_id})
        if event and not event['remaining']:        # that was the last one, or there was none
            queues.discard(list_id)
        if event and not event['exhausted']:
            self.api('/recon/confirm', {'key': list_id, 'value': event['json']['userid']},
                     lambda b: None if b['status'] == 'matched' else f"confirmed, but the status is {b['status']}")

    def do_lock(self):
        list_id = rnd.choice(watcher.lists)
        lock = self.api('/lock/acquire', {'key': list_id, 'wait': 20},
                        lambda b: None if b['locked'] else 'no lock within 20 s')
        if not lock:
            return
        try:
            start, seen = 1, 0
            while start:        # a long list comes in pages
                page = self.api('/lists/list', {'key': list_id, 'start': start})
                if not page:
                    break
                seen += page['returned']
                start = page['nextStart']
            else:
                if seen != page['count']:
                    self.environment.events.request.fire(
                        request_type='CHECK', name='lock full listing', response_time=0, response_length=0,
                        exception=AssertionError('the listing does not hold every record'), context={})
        finally:
            self.api('/lock/release', {'ref': lock['ref']},
                     lambda b: None if b['released'] else f"not released: {b.get('reason')}")

    def do_qr(self):
        fmt = rnd.choice(('json', 'svg', 'html'))
        params = {'text': f'https://example.com/{code(rnd.randint(10, 200))}', 'format': fmt,
                  'ecc': rnd.choice('LMQH')}
        if fmt == 'json':
            self.api('/qr/get', params, lambda b: None if b.get('png') else 'no image')
            return
        with self.client.get(query('/qr/get', params), name='qr qr/get', catch_response=True, timeout=40) as r:
            if r.status_code != 200:
                r.failure(f'HTTP {r.status_code}: {(r.text or str(r.error))[:200]}')
            elif '<svg' not in r.text and '<img' not in r.text:
                r.failure('no image')

    def do_jwt(self):
        # What a test does (sign a token for a user), then what the application does with it
        # (fetch the public key, check the token).
        userid = self.random_user(rnd.choice(watcher.lists))
        if not userid:
            return
        key = rnd.choice(watcher.keys)
        signed = self.api('/jwt/sign', {'ref': key['ref'], 'life': 900},
                          lambda b: None if b['alg'] == key['alg'] and b['claims']['sub'] == userid
                          else 'not the token that was asked for',
                          method='POST', json={'sub': userid, 'aud': NS, 'roles': ['tester']})
        if not signed:
            return
        checked(self.client, 'jwt jwt/{id}/jwks.json', f"/jwt/{key['id']}/jwks.json", {},
                lambda b: None if [k['kid'] for k in b['keys']] == [signed['kid']] else 'the wrong public key')
        self.api('/jwt/verify', {'id': key['id'], 'aud': NS},
                 lambda b: None if b['valid'] and b['claims']['sub'] == userid else f"not valid: {b['reasons']}",
                 method='POST', data=signed['token'], headers={'Content-Type': 'text/plain'})

    def do_idp(self):
        # A federated sign-in: the user is added, a browser signs in, and the application swaps
        # the code for tokens, reads the user and refreshes. Half the time the application has a
        # secret, half the time it uses PKCE. The provider checks its own signature at userinfo.
        userid = self.random_user(rnd.choice(watcher.lists))
        if not userid:
            return
        c = rnd.choice(watcher.clients)
        # The password is the user id, so users who picked the same person do not lock each other out.
        if not self.api('/idp/users/save', {'ref': c['ref'], 'user': userid, 'password': userid, 'sub': userid},
                        lambda b: None if b['sub'] == userid else 'not the user that was asked for',
                        method='POST', json={'email': f'{userid.lower()}@example.com', 'roles': ['tester']}):
            return
        state, nonce, verifier = token(), token(), token()
        request = {'client_id': c['client'], 'redirect_uri': c['redirect'], 'response_type': 'code',
                   'scope': 'openid email', 'state': state, 'nonce': nonce}
        if not c.get('secret'):
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip('=')
            request.update(code_challenge=challenge, code_challenge_method='S256')
        method = rnd.choice(sorted(IDP_METHODS))       # the tokens must say so, also after the refresh
        grant = self.sign_in(c, request, userid, method)
        if not grant:
            return
        tokens = self.oauth(c, {'grant_type': 'authorization_code', 'code': grant, 'redirect_uri': c['redirect'],
                                **({} if c.get('secret') else {'code_verifier': verifier})}, userid, method, nonce)
        if not tokens:
            return
        checked(self.client, 'idp idp/{id}/userinfo', f"/idp/{c['id']}/userinfo", {},
                lambda b: None if b['sub'] == userid and b['roles'] == ['tester'] else 'another user came back',
                headers={'Authorization': 'Bearer ' + tokens['access_token']})
        self.oauth(c, {'grant_type': 'refresh_token', 'refresh_token': tokens['refresh_token']}, userid, method)

    def sign_in(self, c, request, userid, method):
        """What the browser does: open the page, submit the form. Returns the code."""
        path = f"/idp/{c['id']}/authorize"
        with self.client.get(query(path, request), name='idp idp/{id}/authorize (page)', catch_response=True,
                             timeout=40) as r:
            if r.status_code != 200 or 'id="password"' not in r.text:
                r.failure(f'HTTP {r.status_code}, not the sign-in page: {(r.text or str(r.error))[:200]}')
                return None
        # The redirect goes to a made-up application, so it is read, not followed.
        with self.client.post(path, data={**request, 'username': userid, 'password': userid, 'method': method},
                             allow_redirects=False, name='idp idp/{id}/authorize (sign in)', catch_response=True, timeout=40) as r:
            if r.status_code != 302:
                r.failure(f'HTTP {r.status_code}, not a redirect: {(r.text or str(r.error))[:200]}')
                return None
            to = r.headers.get('Location') or ''
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(to).query))
            if not to.startswith(c['redirect'] + '?') or q.get('state') != request['state'] or not q.get('code'):
                r.failure('the redirect is not to the application with a code and its state')
                return None
            return q['code']

    def oauth(self, c, form, userid, method, nonce=None):
        """The token endpoint, as this client calls it. Returns the tokens."""
        form = {**form, 'client_id': c['client'], **({'client_secret': c['secret']} if c.get('secret') else {})}

        def good(b):
            try:
                claims = claims_of(b['id_token'])
            except (KeyError, IndexError, ValueError):
                return 'no readable ID token'
            if tuple(claims.get(k) for k in ('iss', 'aud', 'sub', 'nonce')) != (c['issuer'], c['client'], userid, nonce):
                return 'the ID token has the wrong issuer, client, user or nonce'
            if claims.get('amr') != IDP_METHODS[method]:
                return f"signed in with {method}, but amr is {claims.get('amr')}"
            return None
        return checked(self.client, f"idp idp/{{id}}/token ({form['grant_type']})", f"/idp/{c['id']}/token", {}, good,
                       method='POST', data=form)


# ---- start and stop
@events.test_start.add_listener
def _start(environment, **_):
    gevent.spawn(_follow, environment)


def _follow(environment):
    watcher.run()
    if isinstance(environment.runner, WorkerRunner):
        return
    for _ in range(90):                 # let every iteration in progress finish
        if environment.runner.user_count == 0:
            break
        gevent.sleep(1)
    environment.runner.quit()


@events.test_stop.add_listener
def _stopped(environment, **_):
    if not isinstance(environment.runner, WorkerRunner):
        set_var('load', 'complete')     # c_recon.py runs until it sees this
        try:                            # signing keys never expire, so do not leave them behind
            for key in jwt_keys():
                control('/jwt/keys/delete', {'ref': key['ref']})
            control('/lists/clear', {'key': JWT_KEYS})
        except RuntimeError as e:       # untidy, but no reason to fail the run
            print(f'WARNING: the signing keys were not all deleted: {e}', flush=True)
        try:                            # nor do identity providers
            for ref in {c['ref'] for c in idp_clients()}:
                while control('/idp/delete', {'ref': ref})['more']:
                    pass
            control('/lists/clear', {'key': IDP_CLIENTS})
        except RuntimeError as e:
            print(f'WARNING: the identity provider was not deleted: {e}', flush=True)


@events.quitting.add_listener
def _verdict(environment, **_):
    if isinstance(environment.runner, WorkerRunner):
        return
    stats = environment.stats
    problems = []
    if not watcher.error:           # already printed, and then some states never came
        done = {name.split(' ')[0] for (name, _m), s in stats.entries.items() if s.num_requests > s.num_failures}
        problems = [f'no successful requests in state {s}' for s in ACTIVE if s not in done]
    percent = 100 * stats.total.fail_ratio
    if percent > MAX_ERROR_PERCENT:
        problems.append(f'{percent:.2f}% of requests failed (limit {MAX_ERROR_PERCENT:g}%)')
    for p in problems:
        print('LOAD: ' + p, flush=True)
    environment.process_exit_code = 1 if problems or watcher.error else 0
