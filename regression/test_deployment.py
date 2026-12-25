# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""The deployment as a whole: version, discovery documents, the service index."""
import pytest

from rglib import spec as specmod


def test_deployment_serves_the_version_this_suite_was_written_for(api):
    h = api.ok('health/get')
    assert h['version'] == specmod.version(), (
        f"deployed {h['version']}, suite written for {specmod.version()}: deploy this checkout first")


def test_index_lists_every_documented_service(api, spec):
    body = api.ok('')
    listed = {s if isinstance(s, str) else s.get('name') for s in body.get('services', [])}
    documented = set(spec.services())
    assert documented <= listed, f'missing from GET /v1: {sorted(documented - listed)}'


@pytest.mark.parametrize('path', ['/v1/openapi.json', '/v1/openapi-3.0.json', '/v1/llms.txt', '/llms.txt',
                                  '/.well-known/llms.txt', '/robots.txt'])
def test_discovery_document_is_served(api, path):
    r = api.call('GET', api.root + path, contract=False)
    assert r.status == 200, r.describe()
    assert len(r.content) > 200


def test_published_openapi_matches_this_checkout(api, spec):
    r = api.call('GET', api.root + '/v1/openapi.json', contract=False)
    live = r.json
    assert live['info']['version'] == spec.version
    assert sorted(live['paths']) == sorted(spec.doc['paths'])
