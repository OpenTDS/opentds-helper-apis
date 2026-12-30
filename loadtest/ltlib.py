# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""What the three load-test scripts share: the namespace, the state variable and a checked API call.

Everything a run writes is named from one namespace, so the scripts need nothing
from each other except that name. It is, in order:

    LOADTEST_NAMESPACE                      set it yourself (run.py does)
    lt-gh<GITHUB_RUN_ID>-<RUN_ATTEMPT>      GitHub sets both on every runner

Under it (lists/vars key = the namespace):
    state   setup -> names -> totp -> passkey -> webhook -> lock -> qr -> jwt -> idp -> finish
            (or: failed)
    load    running -> complete             written by b_load.py; tells c_recon.py to stop
and lists key <namespace>_lists holds the ids of the 20 lists; <namespace>_jwt the signing keys;
<namespace>_idp the identity provider's two clients. perf key <namespace>_names_get holds the
time of every names/get in the main load.
"""
import os
import re
import time
import urllib.parse

import gevent
import requests

ACTIVE = ('names', 'totp', 'passkey', 'webhook', 'lock', 'qr', 'jwt', 'idp')
SEQUENCE = ACTIVE + ('finish',)
ENDED = ('finish', 'failed')

LISTS = int(os.environ.get('LOADTEST_LISTS') or 20)
STATE_SECONDS = float(os.environ.get('LOADTEST_STATE_SECONDS') or 90)
SETUP_MAX_S = 300           # how long the other scripts wait for a_cycle.py to finish setting up


def base_url():
    url = (os.environ.get('OPENTDS_BASE_URL') or '').strip().rstrip('/')
    if not url:
        raise SystemExit('Set OPENTDS_BASE_URL, e.g. https://api.example.com/v1')
    return url


def namespace():
    ns = (os.environ.get('LOADTEST_NAMESPACE') or '').strip()
    if not ns and os.environ.get('GITHUB_RUN_ID'):
        ns = f"lt-gh{os.environ['GITHUB_RUN_ID']}-{os.environ.get('GITHUB_RUN_ATTEMPT') or 1}"
    if not ns:
        raise SystemExit('No namespace: set LOADTEST_NAMESPACE (the same value for all three '
                         'scripts), or use run.py, which makes one.')
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,99}', ns):
        raise SystemExit(f'LOADTEST_NAMESPACE {ns!r}: use 1-100 letters, digits and . _ -')
    return ns


BASE = base_url()
NS = namespace()
REGISTRY = NS + '_lists'
JWT_KEYS = NS + '_jwt'
IDP_CLIENTS = NS + '_idp'
PERF_KEY = NS + '_names_get'        # perf: the time of each names/get in the main load
IDP_METHODS = {'password': ['pwd'], 'mfa': ['pwd', 'otp', 'mfa']}      # sign-in methods, and their amr
JWT_ALGS = ('RS256', 'ES256')       # one signing key each: the two that applications use most


def query(path, params):
    """/path?a=b with spaces as %20 (never '+', which the API keeps as a plus sign)."""
    return path + '?' + urllib.parse.urlencode(params, quote_via=urllib.parse.quote)


def checked(client, name, path, params, check=None, method='GET', **kw):
    """One measured call. Returns the JSON body, or None after recording a failure.
    check(body) returns a description of what is wrong with a 200, or None."""
    with client.request(method, query(path, params), name=name, catch_response=True,
                        timeout=40, **kw) as r:
        if r.status_code != 200:
            r.failure(f'HTTP {r.status_code}: {(r.text or str(r.error))[:200]}')
            return None
        try:
            body = r.json()
        except ValueError:
            r.failure('the response is not JSON')
            return None
        problem = check(body) if check else None
        if problem:
            r.failure(problem)
            return None
        return body


# ---- control calls: how the scripts coordinate. Not measured: a 20 s long poll in the
# ---- statistics would hide the response times the test is about.
_control = requests.Session()


def control(path, params, attempts=6):
    error = None
    for i in range(attempts):
        if i:
            gevent.sleep(min(5, 0.5 * 2 ** i))
        try:
            r = _control.get(BASE + query(path, params), timeout=40)
            if r.status_code == 200:
                return r.json()
            error = f'HTTP {r.status_code}: {r.text[:200]}'
        except (requests.RequestException, ValueError) as e:
            error = repr(e)
    raise RuntimeError(f'{path} failed {attempts} times: {error}')


def set_var(name, value):
    control('/lists/vars/set', {'key': NS, 'name': name, 'value': value})


def get_var(name, equals, wait=0):
    """The value now, or as soon as it changes or equals `equals` (up to `wait` seconds)."""
    return control('/lists/vars/get', {'key': NS, 'name': name, 'equals': equals, 'wait': wait})['value']


def list_ids():
    ids = [r['id'] for r in control('/lists/list', {'key': REGISTRY})['records']]
    if len(ids) != LISTS:
        raise RuntimeError(f'{REGISTRY} holds {len(ids)} list ids, not {LISTS}')
    return ids


def jwt_keys():
    return control('/lists/list', {'key': JWT_KEYS})['records']


def idp_clients():
    return control('/lists/list', {'key': IDP_CLIENTS})['records']


class StateWatcher:
    """Follows the state variable for every user in this process, with one long poll."""

    def __init__(self):
        self.state = 'setup'
        self.lists = []
        self.keys = []
        self.clients = []
        self.error = None

    def run(self):
        try:
            deadline = time.monotonic() + SETUP_MAX_S
            while self.state not in ENDED:
                now = self.state
                following = 'names' if now == 'setup' else SEQUENCE[SEQUENCE.index(now) + 1]
                value = get_var('state', following, wait=20) or 'setup'
                if value != now:
                    if value not in SEQUENCE + ('failed',):
                        raise RuntimeError(f'unexpected state {value!r}')
                    if now == 'setup' and value == 'finish':
                        raise RuntimeError(f'the run {NS} is already over')
                    if not self.lists and value in ACTIVE:
                        self.lists = list_ids()          # before any user sees the state
                        self.keys = jwt_keys()
                        self.clients = idp_clients()
                    print(f'state: {now} -> {value}', flush=True)
                    self.state = value
                    deadline = time.monotonic() + STATE_SECONDS + 60
                elif time.monotonic() > deadline:
                    raise RuntimeError(f"the state stayed at '{now}' too long: did a_cycle.py stop?")
            if self.state == 'failed':
                self.error = 'a_cycle.py reported failed'
        except Exception as e:      # noqa: BLE001 - ends the run, and fails it
            self.error = str(e)
            self.state = 'failed'
        if self.error:
            print('ERROR: ' + self.error, flush=True)
