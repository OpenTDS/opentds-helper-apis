# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""A small HTTP client for the deployed API.

Every response is checked against the OpenAPI document as it arrives, so a
contract break fails the test that caused it. Pass contract=False for the few
requests that deliberately leave the documented surface.

Gateway throttling ({"gatewayError": "THROTTLED"}) is retried with a short
back-off and counted: the count is printed at the end of the run, because a run
that needed many retries is telling you about capacity, not about correctness.
An application 429 (sms/send, voice budgets) is never retried.
"""
import json
import re
import threading
import time
import urllib.parse

import requests
from requests.adapters import HTTPAdapter


class Resp:
    def __init__(self, method, url, r, ms):
        self.method, self.url, self.ms = method, url, ms
        self.status = r.status_code
        self.headers = r.headers
        self.content = r.content
        self._json = None

    @property
    def text(self):
        return self.content.decode('utf-8', 'replace')

    @property
    def json(self):
        if self._json is None:
            try:
                self._json = json.loads(self.content)
            except ValueError:
                raise AssertionError(f'not JSON: {self.describe()}') from None
        return self._json

    def describe(self, n=600):
        return f'{self.method} {self.url} -> {self.status} in {self.ms} ms\n{self.text[:n]}'

    def __repr__(self):
        return f'<{self.method} {self.url} {self.status}>'


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.requests = 0
        self.retries = 0
        self.builds = set()

    def add(self, build, retried):
        with self.lock:
            self.requests += 1
            self.retries += retried
            if build:
                self.builds.add(build)


class Api:
    def __init__(self, base, spec, timeout=40):
        self.base = base.rstrip('/')
        self.root = self.base.rsplit('/v1', 1)[0]
        self.spec = spec
        self.timeout = timeout
        self.stats = Stats()
        self.s = requests.Session()
        self.s.mount('https://', HTTPAdapter(pool_connections=8, pool_maxsize=64))
        self.s.mount('http://', HTTPAdapter(pool_connections=8, pool_maxsize=64))

    def url(self, path, params=None, query=None):
        u = self.base + '/' + path.lstrip('/') if not path.startswith('http') else path
        if query is not None:
            return u + ('?' + query if query else '')
        if params:
            items = params.items() if isinstance(params, dict) else params
            return u + '?' + urllib.parse.urlencode([(k, '' if v is None else str(v)) for k, v in items],
                                                     quote_via=urllib.parse.quote)
        return u

    def call(self, method, path, params=None, *, query=None, data=None, headers=None,
             contract=True, retry=True, timeout=None, allow_redirects=False):
        """One request. params: dict or list of pairs (encoded with %20, never '+');
        query: a raw query string, sent exactly as given."""
        url = self.url(path, params, query)
        retried = 0
        while True:
            t0 = time.monotonic()
            try:
                r = self.s.request(method, url, data=data, headers=headers, timeout=timeout or self.timeout,
                                   allow_redirects=allow_redirects)
            except requests.ConnectionError:
                if retry and retried < 2:
                    retried += 1
                    time.sleep(1)
                    continue
                raise
            ms = int((time.monotonic() - t0) * 1000)
            if retry and retried < 4 and self._throttled(r):
                retried += 1
                time.sleep(0.5 * 2 ** retried)
                continue
            break
        resp = Resp(method, url, r, ms)
        self.stats.add(r.headers.get('X-Build'), retried)
        if contract:
            self.check_contract(resp, path)
        return resp

    @staticmethod
    def _throttled(r):
        if r.status_code not in (429, 502, 503, 504):
            return False
        try:
            return 'gatewayError' in r.json()
        except ValueError:
            return r.status_code in (502, 503, 504)

    def spec_path(self, path):
        """The document's path for a request: 'lists/pop', or a full URL such as a 'next' link."""
        if path.startswith('http'):
            p = urllib.parse.urlsplit(path).path
            prefix = urllib.parse.urlsplit(self.base).path.rstrip('/')       # '/v1'
            if prefix and p.lower().startswith(prefix.lower() + '/'):
                p = p[len(prefix):]
        else:
            p = path
        # jwt/<id>/jwks.json, idp/<id>/token: the places an id is in the path
        return re.sub(r'^/(jwt|idp)/[0-9a-f]{20}/', r'/\1/{id}/', '/' + p.strip('/').lower())

    def check_contract(self, resp, path):
        problem = self.spec.check(self.spec_path(path), resp.method, resp.status, resp.headers, resp.content)
        if problem:
            raise AssertionError(f'contract: {problem}\n{resp.describe()}')

    def get(self, path, params=None, **kw):
        return self.call('GET', path, params, **kw)

    def post(self, path, params=None, **kw):
        return self.call('POST', path, params, **kw)

    def ok(self, path, params=None, method='GET', **kw):
        """A call that must succeed (2xx): returns the JSON body."""
        r = self.call(method, path, params, **kw)
        assert 200 <= r.status < 300, r.describe()
        return r.json
