# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""The published OpenAPI document (src/discovery_openapi.json), and checks against it.

The suite reads the document from this checkout, not from the deployment, so the
set of generated tests (and their ids) does not depend on what is deployed.
test_deployment.py checks that the deployment serves the same version.
"""
import json
import os

from jsonschema import Draft202012Validator
from referencing import Registry, Resource
from referencing.jsonschema import DRAFT202012

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..'))
METHODS = ('get', 'put', 'post', 'delete', 'patch', 'head', 'options', 'trace')


def load(path=None):
    path = path or os.path.join(ROOT, 'src', 'discovery_openapi.json')
    text = open(path, encoding='utf-8').read()
    for k, v in (('{BASE_URL}', 'https://api.example.com/v1'), ('{ROOT_URL}', 'https://example.com'),
                 ('{MAIL_DOMAIN}', 'mail.example.com')):
        text = text.replace(k, v)
    return Spec(json.loads(text))


def version():
    with open(os.path.join(ROOT, 'src', 'version.json'), encoding='utf-8') as f:
        return json.load(f)['version']


def _ptr(*parts):
    return '/'.join(str(p).replace('~', '~0').replace('/', '~1') for p in parts)


class Op:
    """One documented operation: GET /lists/pop and so on."""

    def __init__(self, spec, path, method, op):
        self.spec, self.path, self.method, self.op = spec, path, method, op
        self.action = path.strip('/')                    # 'lists/vars/get'
        self.service = self.action.split('/')[0]
        self.id = f'{method.upper()} {path}'
        self.params = []
        self.freeform = False          # lists/push: every parameter becomes a record field
        for p in (spec.resolve(x) for x in op.get('parameters', [])):
            if p.get('in') == 'query':
                self.params.append(p)
            elif p.get('in') == 'querystring':
                self.freeform = True
                schema = next(iter(p.get('content', {}).values()), {}).get('schema', {})
                req = set(schema.get('required', []))
                for name, sch in schema.get('properties', {}).items():
                    self.params.append({'name': name, 'in': 'query', 'required': name in req, 'schema': sch})
        self.has_body = 'requestBody' in op

    def param(self, name):
        return next((p for p in self.params if p['name'] == name), None)

    @property
    def required(self):
        return [p for p in self.params if p.get('required')]

    def __repr__(self):
        return self.id


class Spec:
    def __init__(self, doc):
        self.doc = doc
        self.version = doc.get('info', {}).get('version')
        registry = Registry().with_resource('urn:oas', Resource.from_contents(doc, DRAFT202012))
        self._registry = registry

    def resolve(self, obj):
        while isinstance(obj, dict) and '$ref' in obj:
            parts = obj['$ref'][2:].split('/')
            cur = self.doc
            for p in parts:
                cur = cur[p.replace('~1', '/').replace('~0', '~')]
            obj = cur
        return obj

    def operations(self, services=None):
        ops = []
        for path, item in self.doc['paths'].items():
            for method, op in item.items():
                if method in METHODS and isinstance(op, dict):
                    o = Op(self, path, method, op)
                    if services is None or o.service in services:
                        ops.append(o)
        return ops

    def services(self):
        """The API's services (lists, mail, ...): not the discovery documents (/openapi.json, ...)."""
        return sorted({o.service for o in self.operations() if '/' in o.action and o.service.isalpha()})

    def actions(self, service):
        """The action names a service answers, as its index and its 404 list them."""
        return sorted({o.action.split('/', 1)[1] for o in self.operations([service]) if '/' in o.action})

    def validate(self, instance, ptr):
        v = Draft202012Validator({'$ref': 'urn:oas#/' + ptr}, registry=self._registry)
        return [f'{"/".join(map(str, e.absolute_path)) or "<body>"}: {e.message[:200]}'
                for e in v.iter_errors(instance)]

    def check(self, path, method, status, headers, body):
        """None if the response matches the document, else what is wrong.

        The same rules as tests/test_zz_contract.py: the status is documented for
        the operation (exactly, NXX, or default), the Content-Type is declared,
        declared headers are present and a JSON body validates against the schema.
        """
        method = method.lower()
        if method in ('options', 'head'):
            return None
        item = self.doc['paths'].get(path)
        if item is None:
            if status != 404:
                return f'undocumented path {path} answered {status}'
            try:
                errors = self.validate(json.loads(body), 'components/schemas/Error')
            except ValueError:
                return '404 body is not JSON'
            return '404: ' + '; '.join(errors[:3]) if errors else None
        if method not in item:
            method = 'get' if 'get' in item else next(m for m in item if m in METHODS)
        responses = item[method]['responses']
        key = next((k for k in (str(status), str(status)[0] + 'XX', 'default') if k in responses), None)
        if key is None:
            return f'status {status} is not documented for {method.upper()} {path} ({sorted(responses)})'
        resp = responses[key]
        rptr = ('paths', path, method, 'responses', key)
        if '$ref' in resp:
            rptr = tuple(resp['$ref'][2:].split('/'))
            resp = self.resolve(resp)
        for h in (resp.get('headers') or {}):
            if not any(k.lower() == h.lower() for k in headers):
                return f'{status}: documented header {h} is missing'
        if not body:
            return None
        ctype = (headers.get('Content-Type') or '').split(';')[0].strip()
        content = resp.get('content') or {}
        if ctype not in content and '*/*' not in content:
            return f'{status}: Content-Type {ctype!r} is not declared ({sorted(content)})'
        if ctype != 'application/json' or 'schema' not in content.get(ctype, {}):
            return None
        try:
            data = json.loads(body)
        except ValueError:
            return f'{status}: body is not JSON'
        errors = self.validate(data, _ptr(*rptr, 'content', ctype, 'schema'))
        return f'{status} ({key}): ' + '; '.join(errors[:3]) if errors else None
