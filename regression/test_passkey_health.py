# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""passkey and health: what each answers, from llms.txt sections 3.10 and 3.9.

Every passkey here is for localhost, the one relying party every deployment accepts. Signatures
are checked independently, with the cryptography package, as a relying party would.
Generic rules for every endpoint (missing parameters, keys, case, methods) are in test_spec_rules.py.
"""
import base64
import hashlib
import json

import pytest
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

RP = 'localhost'
ORIGIN = 'http://localhost'


def b64u(s):
    return base64.urlsafe_b64decode(s + '=' * (-len(s) % 4))


def b64e(b):
    return base64.urlsafe_b64encode(b).decode().rstrip('=')


@pytest.fixture
def pk(api, newkey):
    """A fresh passkey key, cleared afterwards."""
    k = newkey()
    yield k
    api.call('GET', 'passkey/clear', {'key': k}, contract=False)


def register(api, key, user='ann@example.com', challenge='Y2hhbGxlbmdlLXJlZw', **params):
    return api.ok('passkey/register', {'key': key, 'user': user, 'rpid': RP, 'challenge': challenge, **params})


def sign(api, key, challenge='Y2hhbGxlbmdlLXNpZ24', **params):
    return api.ok('passkey/sign', {'key': key, 'rpid': RP, 'challenge': challenge, **params})


def client_data(cred):
    return json.loads(b64u(cred['response']['clientDataJSON']))


def flags(auth_data):
    f = auth_data[32]
    return {'up': bool(f & 1), 'uv': bool(f & 4), 'be': bool(f & 8), 'bs': bool(f & 16), 'at': bool(f & 64)}


def verify(public_key_der, cred):
    """True if the sign-in signature is good, as a relying party checks it."""
    key = serialization.load_der_public_key(public_key_der)
    data = b64u(cred['response']['authenticatorData']) + hashlib.sha256(b64u(cred['response']['clientDataJSON'])).digest()
    sig = b64u(cred['response']['signature'])
    try:
        if isinstance(key, ec.EllipticCurvePublicKey):
            key.verify(sig, data, ec.ECDSA(hashes.SHA256()))
        elif isinstance(key, ed25519.Ed25519PublicKey):
            key.verify(sig, data)
        elif isinstance(key, rsa.RSAPublicKey):
            key.verify(sig, data, padding.PKCS1v15(), hashes.SHA256())
        return True
    except InvalidSignature:
        return False


# ================================================================ register
def test_index_lists_the_relying_parties_including_localhost(api):
    assert RP in api.ok('passkey')['rpIds']


def test_register_answers_a_credential_for_the_challenge(api, pk):
    r = register(api, pk)
    assert r['saved'] is True and r['rpId'] == RP and r['origin'] == ORIGIN and r['alg'] == 'es256'
    cred = r['credential']
    assert cred['id'] == cred['rawId'] == r['credentialId'] and cred['type'] == 'public-key'
    cd = client_data(cred)
    assert cd['type'] == 'webauthn.create' and cd['challenge'] == 'Y2hhbGxlbmdlLXJlZw' and cd['origin'] == ORIGIN
    auth = b64u(cred['response']['authenticatorData'])
    assert auth[:32] == hashlib.sha256(RP.encode()).digest()
    assert flags(auth) == {'up': True, 'uv': True, 'be': True, 'bs': True, 'at': True}


def test_register_from_options_in_the_body(api, pk):
    options = {'challenge': 'b3B0aW9ucw', 'rp': {'id': RP, 'name': 'Test'},
               'user': {'id': b64e(b'uid-ann'), 'name': 'ann@example.com', 'displayName': 'Ann'},
               'pubKeyCredParams': [{'type': 'public-key', 'alg': -8}]}
    r = api.ok('passkey/register', {'key': pk}, method='POST', data=json.dumps(options).encode(),
               headers={'Content-Type': 'application/json'})
    assert r['user'] == 'ann@example.com' and r['userId'] == b64e(b'uid-ann') and r['alg'] == 'eddsa'
    assert client_data(r['credential'])['challenge'] == 'b3B0aW9ucw'


def test_options64_is_the_same_as_the_body(api, pk):
    options = {'challenge': 'b3B0NjQ', 'rp': {'id': RP}, 'user': {'id': b64e(b'u'), 'name': 'bo'}}
    r = api.ok('passkey/register', {'key': pk, 'options64': b64e(json.dumps(options).encode())})
    assert r['user'] == 'bo' and client_data(r['credential'])['challenge'] == 'b3B0NjQ'


def test_a_relying_party_not_on_the_list_is_a_403(api, pk):
    r = api.get('passkey/register', {'key': pk, 'user': 'ann', 'rpid': 'evil.example.net', 'challenge': 'AAAA'})
    assert r.status == 403 and RP in r.json['allowed']


def test_device_bound_passkeys_have_no_backup_flags(api, pk):
    r = register(api, pk, synced='false')
    assert flags(b64u(r['credential']['response']['authenticatorData']))['be'] is False


# ================================================================ sign
@pytest.mark.parametrize('alg', ['es256', 'eddsa', 'rs256'])
def test_sign_in_signature_verifies_with_the_registered_public_key(api, pk, alg):
    r = register(api, pk, alg=alg)
    public = b64u(r['credential']['response']['publicKey'])
    s = sign(api, pk)
    cred = s['credential']
    assert verify(public, cred)
    cd = client_data(cred)
    assert cd['type'] == 'webauthn.get' and cd['challenge'] == 'Y2hhbGxlbmdlLXNpZ24'
    assert cred['response']['userHandle'] == r['userId']


def test_synced_counter_stays_0_and_device_bound_counts_up(api, pk, newkey):
    register(api, pk)
    assert [sign(api, pk)['signCount'] for _ in range(2)] == [0, 0]
    bound = newkey()
    try:
        register(api, bound, synced='false')
        assert [sign(api, bound)['signCount'] for _ in range(2)] == [1, 2]
        assert sign(api, bound, counter=1)['signCount'] == 1
    finally:
        api.call('GET', 'passkey/clear', {'key': bound}, contract=False)


def test_sign_with_no_passkey_is_a_404(api, pk):
    assert api.get('passkey/sign', {'key': pk, 'rpid': RP, 'challenge': 'AAAA'}).status == 404


def test_several_candidates_is_a_409_until_narrowed(api, pk):
    register(api, pk, user='ann'), register(api, pk, user='bob')
    r = api.get('passkey/sign', {'key': pk, 'rpid': RP, 'challenge': 'AAAA'})
    assert r.status == 409 and len(r.json['candidates']) == 2
    assert sign(api, pk, user='bob')['user'] == 'bob'


def test_allow_credentials_chooses_the_passkey(api, pk):
    register(api, pk, user='ann')
    bob = register(api, pk, user='bob')['credentialId']
    options = {'challenge': 'AAAA', 'rpId': RP, 'allowCredentials': [{'type': 'public-key', 'id': bob}]}
    r = api.ok('passkey/sign', {'key': pk}, method='POST', data=json.dumps(options).encode(),
               headers={'Content-Type': 'application/json'})
    assert r['credentialId'] == bob


@pytest.mark.parametrize('corrupt', ['signature', 'challenge', 'rpid', 'type', 'flags'])
def test_corrupt_sign_ins_are_still_200_with_a_warning(api, pk, corrupt):
    public = b64u(register(api, pk)['credential']['response']['publicKey'])
    s = sign(api, pk, corrupt=corrupt)
    assert s['warnings'] and s['corrupt'] == corrupt
    cred, cd = s['credential'], client_data(s['credential'])
    auth = b64u(cred['response']['authenticatorData'])
    if corrupt == 'signature':
        assert not verify(public, cred)
    elif corrupt == 'challenge':
        assert cd['challenge'] != 'Y2hhbGxlbmdlLXNpZ24'
    elif corrupt == 'rpid':
        assert auth[:32] != hashlib.sha256(RP.encode()).digest()
    elif corrupt == 'type':
        assert cd['type'] != 'webauthn.get'
    else:
        assert not flags(auth)['up']


def test_uv_false_clears_the_user_verified_flag(api, pk):
    register(api, pk)
    assert flags(b64u(sign(api, pk, uv='false')['credential']['response']['authenticatorData']))['uv'] is False


def test_format_credential_answers_only_the_credential(api, pk):
    register(api, pk)
    body = sign(api, pk, format='credential')
    assert set(body) >= {'id', 'rawId', 'type', 'response'} and 'key' not in body


# ================================================================ list, get, set, delete, clear
def test_list_and_get(api, pk):
    r = register(api, pk, user='ann')
    register(api, pk, user='bob')
    b = api.ok('passkey/list', {'key': pk})
    assert b['count'] == 2 and {c['user'] for c in b['credentials']} == {'ann', 'bob'}
    assert 'privateKey' not in json.dumps(b)
    assert api.ok('passkey/list', {'key': pk, 'user': 'ann'})['count'] == 1
    g = api.ok('passkey/get', {'key': pk, 'credentialid': r['credentialId']})
    assert g['privateKey'] and g['publicKeyPem'] and g['cdp']


def test_get_an_unknown_passkey_is_a_404(api, pk):
    assert api.get('passkey/get', {'key': pk, 'credentialid': 'bm9uZQ'}).status == 404


def test_set_imports_a_passkey_that_then_signs_in(api, pk):
    private = ec.generate_private_key(ec.SECP256R1())
    der = private.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
    cid = b64e(b'imported-1')
    api.ok('passkey/set', {'key': pk, 'user': 'cdp', 'credentialid': cid, 'rpid': RP,
                           'privatekey64': base64.b64encode(der).decode()})
    s = sign(api, pk, credentialid=cid)
    public = private.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    assert verify(public, s['credential'])


def test_delete_and_clear(api, pk):
    a = register(api, pk, user='ann')['credentialId']
    register(api, pk, user='bob')
    assert api.ok('passkey/delete', {'key': pk, 'credentialid': a})['deleted'] is True
    assert api.ok('passkey/delete', {'key': pk, 'credentialid': a})['deleted'] is False
    assert api.ok('passkey/clear', {'key': pk})['deleted'] == 1
    assert api.ok('passkey/list', {'key': pk})['count'] == 0


# ================================================================ health
def test_get_reports_the_build_and_its_services(api, spec):
    h = api.ok('health/get')
    assert h['version'] == spec.version and h['build'] and 'health' in h['services']
    assert h['checkUrl'].endswith('/health/check')


def test_every_response_carries_the_build(api):
    build = api.ok('health/get')['build']
    assert api.get('names/regions').headers['X-Build'] == build


def test_check_reports_every_probe(api):
    c = api.ok('health/check')
    assert c['status'] in ('ok', 'degraded', 'down')
    passed, total = (int(x) for x in c['summary'].split(' probes')[0].split(' of '))
    assert total == len(c['services']) and passed <= total
    for name, probe in c['services'].items():
        assert probe['status'] in ('ok', 'failed', 'timeout', 'skipped'), (name, probe)


def test_check_passes_on_a_healthy_deployment(api):
    c = api.ok('health/check')
    assert c['status'] == 'ok', json.dumps({n: p for n, p in c['services'].items() if p['status'] != 'ok'})


def test_check_is_cached(api):
    api.ok('health/check')
    again = api.ok('health/check')
    assert again['cached'] is True and again['ageSeconds'] <= 60


def test_strict_check_is_200_when_ok(api):
    r = api.get('health/check', {'strict': 'true'})
    assert r.status == (200 if r.json['status'] == 'ok' else 503)
