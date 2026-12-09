"""Tests for the passkey service (DynamoDB via moto).

Every credential the service produces is checked by an independent relying-party
library (py_webauthn, the same checks SimpleWebAuthn and most servers make), so
these tests prove the output is accepted, not just that it looks plausible.
Without py_webauthn installed the cross-checks are skipped, not faked.
"""
import base64
import json
import os
import sys

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
os.environ.update({
    'AWS_DEFAULT_REGION': 'ap-southeast-2', 'AWS_ACCESS_KEY_ID': 'testing',
    'AWS_SECRET_ACCESS_KEY': 'testing', 'AWS_SESSION_TOKEN': 'testing',
    'BASE_URL': 'https://api.example.com/v1', 'PASSKEY_TABLE': 'test-passkey',
    'PASSKEY_RP_IDS': 'testthis.now, *.example.org'})

import passkey          # noqa: E402
import passkey_crypto as pc   # noqa: E402

webauthn = pytest.importorskip('webauthn')
from webauthn import (generate_authentication_options, generate_registration_options,  # noqa: E402
                      options_to_json, verify_authentication_response,
                      verify_registration_response)
from webauthn.helpers.structs import (AuthenticatorSelectionCriteria,  # noqa: E402
                                      PublicKeyCredentialDescriptor, ResidentKeyRequirement,
                                      UserVerificationRequirement)
from webauthn.helpers.cose import COSEAlgorithmIdentifier  # noqa: E402
from webauthn.helpers.exceptions import (InvalidAuthenticationResponse,  # noqa: E402
                                         InvalidRegistrationResponse)

RP = 'testthis.now'
ORIGIN = 'https://testthis.now'


@pytest.fixture(autouse=True)
def aws(monkeypatch):
    monkeypatch.setenv('PASSKEY_RP_IDS', 'testthis.now, *.example.org')
    with mock_aws():
        passkey._table = None
        boto3.client('dynamodb').create_table(
            TableName='test-passkey', BillingMode='PAY_PER_REQUEST',
            AttributeDefinitions=[{'AttributeName': 'key', 'AttributeType': 'S'},
                                  {'AttributeName': 'cred', 'AttributeType': 'S'}],
            KeySchema=[{'AttributeName': 'key', 'KeyType': 'HASH'},
                       {'AttributeName': 'cred', 'KeyType': 'RANGE'}])
        yield


def event(action, qs=None, method='GET', body=None):
    return {
        'httpMethod': method, 'resource': '/passkey/{proxy+}', 'path': f'/v1/passkey/{action}',
        'pathParameters': {'proxy': action} if action else None,
        'queryStringParameters': qs, 'headers': {'Host': 'api.example.com'},
        'body': body, 'isBase64Encoded': False,
        'requestContext': {'identity': {'sourceIp': '203.0.113.10'}},
    }


def call(action, qs=None, **kw):
    res = passkey.handler(event(action, qs, **kw), None)
    return res['statusCode'], (json.loads(res['body']) if res['body'] else None)


def b64(s):
    return base64.b64encode(s.encode()).decode()


def reg_options(user='ann', algs=None, uv='required', resident='required', rp=RP, exclude=None):
    o = generate_registration_options(
        rp_id=rp, rp_name='MedicalCentre', user_name=user, user_id=b'uid-' + user.encode(),
        supported_pub_key_algs=algs,
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement(resident),
            user_verification=UserVerificationRequirement(uv)),
        exclude_credentials=exclude)
    return o, options_to_json(o)


def auth_options(allow=None, rp=RP):
    o = generate_authentication_options(
        rp_id=rp, allow_credentials=allow,
        user_verification=UserVerificationRequirement.REQUIRED)
    return o, options_to_json(o)


def register(key='run1', user='ann', algs=None, qs=None, **kw):
    o, j = reg_options(user, algs, **kw)
    s, b = call('register', dict({'key': key}, **(qs or {})), method='POST', body=j)
    assert s == 200, b
    v = verify_registration_response(credential=b['credential'], expected_challenge=o.challenge,
                                      expected_origin=ORIGIN, expected_rp_id=RP,
                                      require_user_verification=True)
    return b, v


def login(v, key='run1', qs=None, allow=True, count=0, require_uv=True):
    allow_list = [PublicKeyCredentialDescriptor(id=v.credential_id)] if allow else None
    o, j = auth_options(allow_list)
    s, b = call('sign', dict({'key': key}, **(qs or {})), method='POST', body=j)
    assert s == 200, b
    r = verify_authentication_response(
        credential=b['credential'], expected_challenge=o.challenge, expected_rp_id=RP,
        expected_origin=ORIGIN, credential_public_key=v.credential_public_key,
        credential_current_sign_count=count, require_user_verification=require_uv)
    return b, r


# ------------------------------------------------------------------ the happy paths
@pytest.mark.parametrize('alg', [COSEAlgorithmIdentifier.ECDSA_SHA_256, COSEAlgorithmIdentifier.EDDSA,
                                 COSEAlgorithmIdentifier.RSASSA_PKCS1_v1_5_SHA_256])
def test_register_then_sign_in_is_accepted_by_a_relying_party(alg):
    b, v = register(algs=[alg])
    assert b['coseAlg'] == alg and b['saved'] is True and b['rpId'] == RP
    assert b['origin'] == ORIGIN and b['user'] == 'ann'
    assert v.credential_backed_up is True            # synced by default
    assert base64.urlsafe_b64encode(v.credential_id).rstrip(b'=').decode() == b['credentialId']
    s, r = login(v)
    assert r.new_sign_count == 0 and s['signCount'] == 0     # synced passkeys report 0
    assert s['credentialId'] == b['credentialId']
    assert s['credential']['response']['userHandle'] == b['userId']
    assert base64.urlsafe_b64decode(b['userId'] + '==') == b'uid-ann'


def test_alg_follows_the_relying_partys_preference_and_can_be_forced():
    b, _ = register(algs=[COSEAlgorithmIdentifier.EDDSA, COSEAlgorithmIdentifier.ECDSA_SHA_256])
    assert b['alg'] == 'eddsa'
    o, j = reg_options('bob', [COSEAlgorithmIdentifier.ECDSA_SHA_256])
    s, b = call('register', {'key': 'run1', 'alg': 'rs256'}, method='POST', body=j)
    assert s == 200 and b['alg'] == 'rs256' and b['warnings']
    with pytest.raises(InvalidRegistrationResponse):
        verify_registration_response(credential=b['credential'], expected_challenge=o.challenge,
                                     expected_origin=ORIGIN, expected_rp_id=RP,
                                     supported_pub_key_algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256])
    assert call('register', {'key': 'run1', 'alg': 'ps256'}, method='POST', body=j)[0] == 400


def test_get_requests_with_options64_and_the_wrapped_form():
    o, j = reg_options()
    wrapped = json.dumps({'publicKey': json.loads(j)})
    s, b = call('register', {'key': 'g1', 'options64': b64(wrapped)})
    assert s == 200
    v = verify_registration_response(credential=b['credential'], expected_challenge=o.challenge,
                                     expected_origin=ORIGIN, expected_rp_id=RP)
    o2, j2 = auth_options([PublicKeyCredentialDescriptor(id=v.credential_id)])
    s, b = call('sign', {'key': 'g1', 'options64': b64(j2)})
    assert s == 200
    verify_authentication_response(credential=b['credential'], expected_challenge=o2.challenge,
                                   expected_rp_id=RP, expected_origin=ORIGIN,
                                   credential_public_key=v.credential_public_key,
                                   credential_current_sign_count=0)


def test_simple_get_form_without_options():
    challenge = pc.b64url(b'0123456789abcdef0123')
    s, b = call('register', {'key': 's1', 'user': 'cat', 'rpid': RP, 'challenge': challenge})
    assert s == 200 and b['alg'] == 'es256'
    v = verify_registration_response(credential=b['credential'], expected_challenge=b'0123456789abcdef0123',
                                     expected_origin=ORIGIN, expected_rp_id=RP)
    s, b = call('sign', {'key': 's1', 'rpid': RP, 'challenge': pc.b64url(b'x' * 32)})
    assert s == 200
    verify_authentication_response(credential=b['credential'], expected_challenge=b'x' * 32,
                                   expected_rp_id=RP, expected_origin=ORIGIN,
                                   credential_public_key=v.credential_public_key,
                                   credential_current_sign_count=0)
    # a standard-base64 challenge is re-encoded as base64url in clientDataJSON
    s, b = call('sign', {'key': 's1', 'rpid': RP,
                         'challenge': base64.b64encode(b'\xfb\xff' * 16).decode()})
    cdj = json.loads(base64.urlsafe_b64decode(b['credential']['response']['clientDataJSON'] + '=='))
    assert cdj['challenge'] == pc.b64url(b'\xfb\xff' * 16) and cdj['type'] == 'webauthn.get'


def test_format_credential_returns_just_the_credential():
    o, j = reg_options()
    s, b = call('register', {'key': 'f1', 'format': 'credential'}, method='POST', body=j)
    assert s == 200 and set(b) == {'id', 'rawId', 'type', 'authenticatorAttachment', 'response',
                                   'clientExtensionResults'}
    v = verify_registration_response(credential=b, expected_challenge=o.challenge,
                                     expected_origin=ORIGIN, expected_rp_id=RP)
    o2, j2 = auth_options()
    s, b = call('sign', {'key': 'f1', 'format': 'credential'}, method='POST', body=j2)
    assert s == 200 and 'signature' in b['response']
    verify_authentication_response(credential=b, expected_challenge=o2.challenge, expected_rp_id=RP,
                                   expected_origin=ORIGIN, credential_public_key=v.credential_public_key,
                                   credential_current_sign_count=0)
    assert call('sign', {'key': 'f1', 'format': 'xml'}, method='POST', body=j2)[0] == 400


def test_usernameless_sign_in_and_choosing_between_several():
    _, va = register(key='u1', user='ann')
    _, vb = register(key='u1', user='bob')
    o, j = auth_options()                                  # no allowCredentials
    s, b = call('sign', {'key': 'u1'}, method='POST', body=j)
    assert s == 409 and len(b['candidates']) == 2 and 'user' in b['hint']
    s, b = call('sign', {'key': 'u1', 'user': 'bob'}, method='POST', body=j)
    assert s == 200 and b['user'] == 'bob'
    assert base64.urlsafe_b64decode(b['credential']['response']['userHandle'] + '==') == b'uid-bob'
    verify_authentication_response(credential=b['credential'], expected_challenge=o.challenge,
                                   expected_rp_id=RP, expected_origin=ORIGIN,
                                   credential_public_key=vb.credential_public_key,
                                   credential_current_sign_count=0)
    # non-discoverable credentials are not offered without allowCredentials
    _, vc = register(key='u2', user='cat', qs={'discoverable': 'false'})
    assert call('sign', {'key': 'u2'}, method='POST', body=auth_options()[1])[0] == 404
    login(vc, key='u2')


def test_device_bound_counter_increments_and_clone_detection():
    _, v = register(key='c1', qs={'synced': 'false'})
    assert v.credential_backed_up is False
    b, r = login(v, key='c1')
    assert b['signCount'] == 1 and r.new_sign_count == 1
    b, r = login(v, key='c1', count=1)
    assert b['signCount'] == 2
    with pytest.raises(InvalidAuthenticationResponse):   # a cloned key: counter went back
        login(v, key='c1', count=2, qs={'counter': '1'})
    s, b = call('list', {'key': 'c1'})
    assert b['credentials'][0]['signCount'] == 2            # a lower counter is not stored
    b, _ = login(v, key='c1', count=2, qs={'counter': '50'})
    assert call('list', {'key': 'c1'})[1]['credentials'][0]['signCount'] == 50
    assert login(v, key='c1', count=50)[0]['signCount'] == 51
    assert call('sign', {'key': 'c1', 'counter': '-1', 'challenge': 'AAAA'})[0] == 400


# ------------------------------------------------------------------ negative tests
@pytest.mark.parametrize('corrupt', ['signature', 'challenge', 'rpid', 'type', 'flags'])
def test_corrupt_sign_in_is_rejected(corrupt):
    _, v = register(key='n1')
    with pytest.raises(InvalidAuthenticationResponse):
        login(v, key='n1', qs={'corrupt': corrupt})
    login(v, key='n1')                                      # the passkey still works


@pytest.mark.parametrize('corrupt', ['challenge', 'rpid', 'type', 'flags'])
def test_corrupt_registration_is_rejected_and_not_kept(corrupt):
    o, j = reg_options()
    s, b = call('register', {'key': 'n2', 'corrupt': corrupt}, method='POST', body=j)
    assert s == 200 and b['saved'] is False and b['corrupt'] == corrupt and b['warnings']
    with pytest.raises(InvalidRegistrationResponse):
        verify_registration_response(credential=b['credential'], expected_challenge=o.challenge,
                                     expected_origin=ORIGIN, expected_rp_id=RP,
                                     require_user_verification=True)
    assert call('list', {'key': 'n2'})[1]['count'] == 0
    assert call('register', {'key': 'n2', 'corrupt': 'everything'}, method='POST', body=j)[0] == 400


def test_wrong_origin_and_missing_user_verification_are_rejected():
    _, v = register(key='n3')
    o, j = auth_options([PublicKeyCredentialDescriptor(id=v.credential_id)])
    s, b = call('sign', {'key': 'n3', 'origin': 'https://evil.example.net'}, method='POST', body=j)
    assert s == 200 and b['origin'] == 'https://evil.example.net'
    with pytest.raises(InvalidAuthenticationResponse):
        verify_authentication_response(credential=b['credential'], expected_challenge=o.challenge,
                                       expected_rp_id=RP, expected_origin=ORIGIN,
                                       credential_public_key=v.credential_public_key,
                                       credential_current_sign_count=0)
    with pytest.raises(InvalidAuthenticationResponse):
        login(v, key='n3', qs={'uv': 'false'})
    login(v, key='n3', qs={'uv': 'false'}, require_uv=False)       # fine where UV is optional
    assert call('sign', {'key': 'n3', 'origin': 'not a url', 'challenge': 'AAAA'})[0] == 400


# ------------------------------------------------------------------ the allow-list
def test_only_allowed_relying_parties_are_signed_for():
    for rp in ('bank.com', 'evil-testthis.now', 'testthis.now.evil.com', 'example.org.evil.com'):
        s, b = call('register', {'key': 'a1', 'user': 'x', 'rpid': rp, 'challenge': 'AAAAAAAA'})
        assert s == 403, rp
        assert set(b['allowed']) == {'testthis.now', 'example.org', 'localhost'}
    for rp in ('testthis.now', 'medicalcentre.testthis.now', 'example.org', 'a.b.example.org',
               'localhost'):
        s, b = call('register', {'key': 'a1', 'user': rp, 'rpid': rp, 'challenge': 'AAAAAAAA'})
        assert s == 200, (rp, b)
    assert call('register', {'key': 'a1', 'user': 'x', 'rpid': 'bad_host!', 'challenge': 'AAAA'})[0] == 400
    # options naming another site are refused the same way
    s, _ = call('register', {'key': 'a1'}, method='POST', body=reg_options(rp='bank.com')[1])
    assert s == 403
    # sign-in for a site off the list is refused even if a key held such a passkey
    s, _ = call('sign', {'key': 'a1', 'rpid': 'bank.com', 'challenge': 'AAAAAAAA'})
    assert s == 403
    s, b = call('', None)
    assert s == 200 and 'register' in b['actions'] and 'localhost' in b['rpIds']


def test_localhost_default_origin_and_origin_supplies_the_rp_id():
    s, b = call('register', {'key': 'l1', 'user': 'x', 'rpid': 'localhost', 'challenge': 'AAAAAAAA'})
    assert b['origin'] == 'http://localhost'
    s, b = call('register', {'key': 'l1', 'user': 'y', 'origin': 'https://mc.testthis.now:8443',
                             'challenge': 'AAAAAAAA'})
    assert s == 200 and b['rpId'] == 'mc.testthis.now' and b['origin'] == 'https://mc.testthis.now:8443'


# ------------------------------------------------------------------ exclude, limits, errors
def test_exclude_credentials_and_the_per_key_limit(monkeypatch):
    b, v = register(key='e1')
    o, j = reg_options(exclude=[PublicKeyCredentialDescriptor(id=v.credential_id)])
    s, e = call('register', {'key': 'e1'}, method='POST', body=j)
    assert s == 409 and e['excluded'] is True and e['credentialId'] == b['credentialId']
    assert call('register', {'key': 'e1-other'}, method='POST', body=j)[0] == 200
    monkeypatch.setattr(passkey, 'MAX_PER_KEY', 2)
    register(key='e1', user='bob')
    s, e = call('register', {'key': 'e1'}, method='POST', body=reg_options('cat')[1])
    assert s == 409 and e['limit'] == 2


def test_missing_and_bad_parameters():
    assert call('register', {'user': 'x', 'rpid': RP, 'challenge': 'AAAA'})[0] == 400       # no key
    assert call('register', {'key': 'b1', 'rpid': RP, 'challenge': 'AAAA'})[0] == 400       # no user
    assert call('register', {'key': 'b1', 'user': 'x', 'rpid': RP})[0] == 400               # no challenge
    assert call('register', {'key': 'b1', 'user': 'x', 'challenge': 'AAAA'})[0] == 400      # no rp
    assert call('register', {'key': 'b1'}, method='POST', body='{not json')[0] == 400
    assert call('register', {'key': 'b1'}, method='POST', body='[1,2]')[0] == 400
    assert call('register', {'key': 'b1', 'options64': '!!!'})[0] == 400
    s, b = call('sign', {'key': 'nobody', 'rpid': RP, 'challenge': 'AAAAAAAA'})
    assert s == 404 and 'hint' in b
    s, b = call('sign', {'key': 'nobody', 'credentialid': 'AAAAAAAAAAAAAAAAAAAAAA',
                         'challenge': 'AAAAAAAA'})
    assert s == 404
    s, b = call('frobnicate', {'key': 'x'})
    assert s == 404 and 'sign' in b['actions']


# ------------------------------------------------------------------ list / get / set / delete / clear
def test_get_exports_keys_that_other_tools_can_load():
    from cryptography.hazmat.primitives import serialization
    b, v = register(key='k1', algs=[COSEAlgorithmIdentifier.ECDSA_SHA_256])
    s, g = call('get', {'key': 'k1', 'credentialid': b['credentialId']})
    assert s == 200 and g['alg'] == 'es256' and g['publicKeyJwk']['kty'] == 'EC'
    priv = serialization.load_der_private_key(base64.b64decode(g['privateKey']), None)
    pub = serialization.load_pem_public_key(g['publicKeyPem'].encode())
    spki = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    assert priv.public_key().public_bytes(*spki) == pub.public_bytes(*spki)
    assert serialization.load_pem_private_key(g['privateKeyPem'].encode(), None)
    assert base64.urlsafe_b64decode(g['publicKeyCose'] + '==') == v.credential_public_key
    cdp = g['cdp']
    assert base64.b64decode(cdp['credentialId']) == v.credential_id
    assert base64.b64decode(cdp['userHandle']) == b'uid-ann'
    assert cdp['rpId'] == RP and cdp['isResidentCredential'] is True and cdp['backupState'] is True
    assert call('get', {'key': 'k1', 'credentialid': 'AAAAAAAAAAAAAAAAAAAAAA'})[0] == 404


@pytest.mark.parametrize('kind', ['ec', 'ed25519', 'rsa', 'pem'])
def test_set_imports_a_key_made_elsewhere(kind):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa
    k = {'ec': lambda: ec.generate_private_key(ec.SECP256R1()), 'pem': lambda: ec.generate_private_key(ec.SECP256R1()),
         'ed25519': ed25519.Ed25519PrivateKey.generate,
         'rsa': lambda: rsa.generate_private_key(65537, 2048)}[kind]()
    enc = serialization.Encoding.PEM if kind == 'pem' else serialization.Encoding.DER
    raw = k.private_bytes(enc, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    cred = pc.b64url(b'imported-' + kind.encode())
    s, b = call('set', {'key': 'i1', 'user': 'dee', 'credentialid': cred, 'rpid': RP,
                        'privatekey64': base64.b64encode(raw).decode(), 'synced': 'false',
                        'counter': '7', 'userid': pc.b64url(b'uid-dee')})
    assert s == 200 and b['signCount'] == 7 and b['saved'] is True, b
    # sign with it, verify against the original key's COSE form
    from webauthn.helpers.structs import PublicKeyCredentialDescriptor as D
    s, g = call('get', {'key': 'i1', 'credentialid': cred})
    o, j = auth_options([D(id=b'imported-' + kind.encode())])
    s, r = call('sign', {'key': 'i1'}, method='POST', body=j)
    assert s == 200 and r['signCount'] == 8
    verify_authentication_response(
        credential=r['credential'], expected_challenge=o.challenge, expected_rp_id=RP,
        expected_origin=ORIGIN, credential_current_sign_count=7,
        credential_public_key=base64.urlsafe_b64decode(g['publicKeyCose'] + '=='))
    pub = k.public_key().public_bytes(serialization.Encoding.PEM,
                                      serialization.PublicFormat.SubjectPublicKeyInfo).decode()
    assert g['publicKeyPem'] == pub


def test_set_refuses_bad_keys_and_other_sites():
    base = {'key': 'i2', 'user': 'x', 'credentialid': 'AAAA', 'rpid': RP}
    assert call('set', dict(base, privatekey64=base64.b64encode(b'not a key').decode()))[0] == 400
    assert call('set', base)[0] == 400
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP384R1())
    raw = k.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                          serialization.NoEncryption())
    s, b = call('set', dict(base, privatekey64=base64.b64encode(raw).decode()))
    assert s == 400 and 'P-256' in b['detail']
    ok = pc.KeyPair.generate('es256').pkcs8()
    assert call('set', dict(base, rpid='bank.com', privatekey64=base64.b64encode(ok).decode()))[0] == 403


def test_list_delete_clear():
    a, _ = register(key='d1', user='ann')
    register(key='d1', user='bob')
    call('register', {'key': 'd1', 'user': 'eve', 'rpid': 'example.org', 'challenge': 'AAAAAAAA'})
    s, b = call('list', {'key': 'd1'})
    assert s == 200 and b['count'] == 3 and [c['user'] for c in b['credentials']].count('ann') == 1
    assert 'priv' not in json.dumps(b) and 'privateKey' not in b['credentials'][0]
    assert call('list', {'key': 'd1', 'user': 'bob'})[1]['count'] == 1
    assert call('list', {'key': 'd1', 'rpid': 'example.org'})[1]['count'] == 1
    s, b = call('delete', {'key': 'd1', 'credentialid': a['credentialId']})
    assert s == 200 and b['deleted'] is True
    assert call('delete', {'key': 'd1', 'credentialid': a['credentialId']})[1]['deleted'] is False
    s, b = call('clear', {'key': 'd1'})
    assert s == 200 and b['deleted'] == 2
    assert call('list', {'key': 'd1'})[1]['count'] == 0


def test_expired_credentials_are_invisible(monkeypatch):
    b, _ = register(key='x1')
    passkey.table().update_item(Key={'key': 'x1', 'cred': b['credentialId']},
                                UpdateExpression='SET #t = :t', ExpressionAttributeNames={'#t': 'ttl'},
                                ExpressionAttributeValues={':t': 1})
    assert call('list', {'key': 'x1'})[1]['count'] == 0
    assert call('get', {'key': 'x1', 'credentialid': b['credentialId']})[0] == 404


# ------------------------------------------------------------------ crypto building blocks
def test_crypto_known_answers():
    import hashlib
    # RFC 6979 A.2.5, P-256 / SHA-256, message "sample"
    x = 0xC9AFA9D845BA75166B5C215767B1D6934E50C3DB36E89B127B8A622B120F6721
    assert pc._rfc6979_k(x, hashlib.sha256(b'sample').digest()) == \
        0xA6E3C57DD01ABE90086538398355DD4C3B17AA873382B0F24D6129493D8AAD60
    r, s = (int.from_bytes(c, 'big') for _, c in pc.der_children(pc.der_parse(pc.es256_sign(x, b'sample'))[1]))
    assert r == 0xEFD48B2AACB6A8FD1140DD9CD45E81D69D2C877B56AAF991C34D0EA84EAF3716
    assert s in (0xF7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8,
                 pc.N - 0xF7CB1C942D657C41D436C7A1B6E29F65F3E900DBB9AFF4064DC4AB2F843ACDA8)
    # RFC 8032 7.1 test 1
    seed = bytes.fromhex('9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60')
    assert pc.ed25519_public(seed).hex() == 'd75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a'
    assert pc.ed25519_sign(seed, b'').hex() == (
        'e5564300c360ac729086e2cc806e828a84877f1eb8e5d974d873e065224901555fb8821590a33bacc61e39701cf9b46bd25bf5f0595bbe24655141438e7a100b')
    # canonical CBOR: shorter keys first
    assert pc.cbor({'authData': b'', 'fmt': 'none', 'attStmt': {}})[:5] == b'\xa3cfmt'
