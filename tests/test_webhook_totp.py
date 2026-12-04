"""Tests for the webhook and totp services (DynamoDB via moto)."""
import base64
import json
import os
import sys
import time

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
os.environ.update({
    'AWS_DEFAULT_REGION': 'ap-southeast-2', 'AWS_ACCESS_KEY_ID': 'testing',
    'AWS_SECRET_ACCESS_KEY': 'testing', 'AWS_SESSION_TOKEN': 'testing',
    'BASE_URL': 'https://api.example.com/v1',
    'WEBHOOK_TABLE': 'test-webhook', 'TOTP_TABLE': 'test-totp'})

import totp     # noqa: E402
import webhook  # noqa: E402


@pytest.fixture(autouse=True)
def aws():
    with mock_aws():
        webhook._table = None
        totp._table = None
        c = boto3.client('dynamodb')
        for name, sk in (('test-webhook', 'seq'), ('test-totp', 'user')):
            c.create_table(
                TableName=name, BillingMode='PAY_PER_REQUEST',
                AttributeDefinitions=[{'AttributeName': 'key', 'AttributeType': 'S'},
                                      {'AttributeName': sk, 'AttributeType': 'S'}],
                KeySchema=[{'AttributeName': 'key', 'KeyType': 'HASH'},
                           {'AttributeName': sk, 'KeyType': 'RANGE'}])
        yield


def event(service, action, qs=None, method='GET', body=None, headers=None, b64=False):
    return {
        'httpMethod': method, 'resource': f'/{service}/{{proxy+}}',
        'path': f'/v1/{service}/{action}',
        'pathParameters': {'proxy': action} if action else None,
        'queryStringParameters': qs,
        'headers': {'Host': 'api.example.com', **(headers or {})},
        'body': body, 'isBase64Encoded': b64,
        'requestContext': {'identity': {'sourceIp': '203.0.113.10'}},
    }


def call(mod, service, action, qs=None, **kw):
    res = mod.handler(event(service, action, qs, **kw), None)
    return res['statusCode'], (json.loads(res['body']) if res['body'] else None)


# ---------------------------------------------------------------- webhook
def test_webhook_receive_list_clear():
    s, b = call(webhook, 'webhook', 'receive', {'key': 'run1', 'orderId': '42'},
                method='POST', body='{"event":"paid","amount":10.50}',
                headers={'Content-Type': 'application/json',
                         'Authorization': 'Basic dXNlcjpwYXNz'})
    assert s == 200 and b['received'] is True and b['key'] == 'run1'
    call(webhook, 'webhook', 'receive', {'key': 'run1'}, method='GET')
    s, b = call(webhook, 'webhook', 'list', {'Key': 'run1'})     # case-insensitive name
    assert s == 200 and b['count'] == 2 and b['more'] is False
    newest, oldest = b['events']
    assert newest['method'] == 'GET'
    assert oldest['method'] == 'POST' and oldest['json'] == {'event': 'paid', 'amount': 10.5}
    assert oldest['query'] == {'orderId': '42'}
    assert oldest['headers']['authorization'] == 'Basic dXNlcjpwYXNz'
    assert oldest['receivedTime'] <= int(time.time())
    s, b = call(webhook, 'webhook', 'list', {'key': 'run1', 'limit': '1'})
    assert b['count'] == 1 and b['more'] is True
    s, b = call(webhook, 'webhook', 'clear', {'key': 'run1'})
    assert s == 200 and b['deleted'] == 2
    s, b = call(webhook, 'webhook', 'list', {'key': 'run1'})
    assert b['count'] == 0


def test_webhook_status_and_binary_and_since():
    s, b = call(webhook, 'webhook', 'receive', {'key': 'k', 'status': '503'}, method='PUT',
                body=base64.b64encode(b'\xff\xfe\x00bin').decode(), b64=True)
    assert s == 503 and b['status'] == 503
    s, _ = call(webhook, 'webhook', 'receive', {'key': 'k', 'status': '204'}, method='POST')
    assert s == 204
    s, b = call(webhook, 'webhook', 'list', {'key': 'k'})
    assert any('bodyBase64' in e for e in b['events'])
    future = int(time.time()) + 60
    s, b = call(webhook, 'webhook', 'list', {'key': 'k', 'since': str(future)})
    assert b['count'] == 0
    t0 = time.time()
    s, b = call(webhook, 'webhook', 'list', {'key': 'k', 'since': str(future), 'wait': '1'})
    assert b['count'] == 0 and time.time() - t0 >= 0.9


def test_webhook_errors():
    assert call(webhook, 'webhook', 'list', {})[0] == 400
    s, b = call(webhook, 'webhook', 'list', {'key': 'bad#key'})
    assert s == 400 and b['status'] == 400
    s, b = call(webhook, 'webhook', 'nope', {'key': 'k'})
    assert s == 404 and 'receive' in b['actions']
    s, b = call(webhook, 'webhook', '', None)
    assert s == 200 and b['service'] == 'webhook'


def _put(key, ms, n):
    """Store a captured event with a chosen receive time (ms), as receive would."""
    webhook.table().put_item(Item={
        'key': key, 'seq': f'{ms:015d}-{n:07d}', 'receivedTime': ms // 1000,
        'receivedTimeMs': ms, 'method': 'POST', 'query': {}, 'headers': {},
        'sourceIp': '', 'contentType': 'application/json', 'bytes': 9,
        'body': json.dumps({'n': n}), 'isJson': True})


def test_webhook_pop_steps_oldest_first_then_reset():
    base = int(time.time() * 1000) - 60_000
    for n in (3, 1, 2):                       # written out of order on purpose
        _put('p', base + n * 10, n)
    seen = []
    while True:
        s, b = call(webhook, 'webhook', 'pop', {'key': 'p'})
        assert s == 200
        if b['exhausted']:
            break
        seen.append((b['json']['n'], b['remaining']))
        assert b['remainingCapped'] is False and b['ageSeconds'] >= 59
    assert seen == [(1, 2), (2, 1), (3, 0)]
    assert b == {**b, 'body': None, 'remaining': 0, 'comment': 'no more events'}
    # list is unaffected by pop: events are not deleted, and the pointer row is invisible
    s, b = call(webhook, 'webhook', 'list', {'key': 'p'})
    assert b['count'] == 3 and [e['json']['n'] for e in b['events']] == [3, 2, 1]
    s, b = call(webhook, 'webhook', 'reset', {'key': 'p'})
    assert s == 200 and b['reset'] is True and b['remaining'] == 3
    assert call(webhook, 'webhook', 'pop', {'key': 'p'})[1]['json']['n'] == 1
    # reset to a time: starts at the first event received at or after it (ms)
    s, b = call(webhook, 'webhook', 'reset', {'key': 'p', 'since': str(base + 20)})
    assert b['remaining'] == 2 and b['sinceMs'] == base + 20
    assert call(webhook, 'webhook', 'pop', {'key': 'p'})[1]['json']['n'] == 2
    # clear removes the pointer too, and does not count it
    s, b = call(webhook, 'webhook', 'clear', {'key': 'p'})
    assert b['deleted'] == 3
    s, b = call(webhook, 'webhook', 'pop', {'key': 'p'})
    assert b['exhausted'] is True and b['comment'] == 'no events for this key'


def test_webhook_pop_same_ms_and_remaining_cap():
    base = int(time.time() * 1000) - 60_000
    for n in range(webhook.REMAINING_CAP + 5):
        _put('c', base, n)                    # all in one millisecond
    s, b = call(webhook, 'webhook', 'pop', {'key': 'c'})
    assert b['json']['n'] == 0 and b['remaining'] == webhook.REMAINING_CAP
    assert b['remainingCapped'] is True
    got = [0]
    while True:
        b = call(webhook, 'webhook', 'pop', {'key': 'c'})[1]
        if b['exhausted']:
            break
        got.append(b['json']['n'])
    assert got == list(range(webhook.REMAINING_CAP + 5))     # every one, once, in order


def test_webhook_pop_settle_and_wait():
    call(webhook, 'webhook', 'receive', {'key': 's'}, method='POST', body='{"a":1}',
         headers={'Content-Type': 'application/json'})
    s, b = call(webhook, 'webhook', 'pop', {'key': 's'})       # just arrived: not yet
    assert b['exhausted'] is True and b['pending'] is True
    t0 = time.time()
    s, b = call(webhook, 'webhook', 'pop', {'key': 's', 'wait': '5'})
    assert b['exhausted'] is False and b['json'] == {'a': 1} and b['waitedMs'] > 0
    assert time.time() - t0 < 4
    call(webhook, 'webhook', 'receive', {'key': 's'}, method='GET')
    s, b = call(webhook, 'webhook', 'pop', {'key': 's', 'settle': '0'})
    assert b['exhausted'] is False and b['method'] == 'GET'
    t0 = time.time()
    s, b = call(webhook, 'webhook', 'pop', {'key': 's', 'wait': '1'})
    assert b['exhausted'] is True and 'pending' not in b and time.time() - t0 >= 0.9


def test_webhook_pop_never_hands_out_twice():
    base = int(time.time() * 1000) - 60_000
    _put('r', base, 1)
    _put('r', base + 1, 2)
    # Another caller moves the pointer between our read and our take.
    real = webhook._oldest_unread

    def racing(key, a):
        it = real(key, a)
        if it and it['seq'].endswith('0000001') and a is None:
            assert webhook._take(key, None, it['seq'], int(time.time()))
        return it
    webhook._oldest_unread = racing
    try:
        s, b = call(webhook, 'webhook', 'pop', {'key': 'r'})
    finally:
        webhook._oldest_unread = real
    assert b['json']['n'] == 2               # 1 went to the other caller
    assert call(webhook, 'webhook', 'pop', {'key': 'r'})[1]['exhausted'] is True


def test_internal_error_does_not_leak_account_details(monkeypatch, capsys):
    from botocore.exceptions import ClientError
    msg = ('User: arn:aws:sts::018481764206:assumed-role/testhelper-v1-WebhookRole-X/fn is not '
           'authorized to perform: dynamodb:GetItem on resource: arn:aws:dynamodb:us-west-1:'
           '018481764206:table/testhelper-v1-WebhookTable-Y')

    def denied(**kw):
        raise ClientError({'Error': {'Code': 'AccessDeniedException', 'Message': msg}}, 'GetItem')
    monkeypatch.setattr(webhook.table(), 'get_item', denied)
    ev = event('webhook', 'pop', {'key': 'k'})
    ev['requestContext']['requestId'] = 'req-123'
    res = webhook.handler(ev, None)
    assert res['statusCode'] == 500
    for leak in ('018481764206', 'arn:aws', 'WebhookRole', 'WebhookTable', 'GetItem'):
        assert leak not in res['body']
    b = json.loads(res['body'])
    assert b['code'] == 'AccessDeniedException' and b['errorType'] == 'ClientError'
    assert b['requestId'] == 'req-123'
    assert 'INTERNAL_ERROR requestId=req-123' in capsys.readouterr().out


def test_error_messages_are_scrubbed_but_received_is_not():
    import common
    res = common.error(502, 'SES refused: arn:aws:ses:us-west-1:018481764206:identity/x.com',
                       detail={'why': 'account 018481764206'}, received='018481764206')
    b = json.loads(res['body'])
    assert '018481764206' not in b['error'] and '018481764206' not in b['detail']['why']
    assert b['received'] == '018481764206'


# ------------------------------------------------------------------ totp
RFC_SECRET = 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ'   # RFC 6238 SHA1 seed


def test_totp_rfc_vectors():
    assert totp.totp(RFC_SECRET, 59, digits=8) == '94287082'
    assert totp.totp(RFC_SECRET, 1111111109, digits=8) == '07081804'
    assert totp.totp(RFC_SECRET, 20000000000, digits=8) == '65353130'


def test_totp_set_get():
    s, b = call(totp, 'totp', 'set', {'key': 'run1', 'user': 'alice', 'secret': RFC_SECRET})
    assert s == 200 and b['saved'] is True
    s, b = call(totp, 'totp', 'get', {'key': 'run1', 'user': 'alice'})
    assert s == 200 and len(b['code']) == 6 and len(b['nextCode']) == 6
    assert b['code'] == totp.totp(RFC_SECRET, time.time()) or b['secondsRemaining'] > 29
    assert 0 < b['secondsRemaining'] <= 30 and b['period'] == 30


def test_totp_stateless_and_options():
    s, b = call(totp, 'totp', 'get', {'secret': RFC_SECRET, 'digits': '8'})
    assert s == 200 and len(b['code']) == 8 and 'key' not in b
    s, b = call(totp, 'totp', 'set', {'key': 'k', 'user': 'u', 'secret': RFC_SECRET,
                                      'algorithm': 'SHA256', 'period': '60'})
    assert s == 200 and b['algorithm'] == 'sha256'
    s, b = call(totp, 'totp', 'get', {'key': 'k', 'user': 'u'})
    assert b['period'] == 60 and b['algorithm'] == 'sha256'


def test_totp_errors():
    assert call(totp, 'totp', 'get', {'key': 'k', 'user': 'nobody'})[0] == 404
    assert call(totp, 'totp', 'set', {'key': 'k', 'user': 'u', 'secret': '!!!'})[0] == 400
    assert call(totp, 'totp', 'set', {'key': 'k', 'user': 'u'})[0] == 400
    assert call(totp, 'totp', 'get', {'secret': RFC_SECRET, 'digits': '9'})[0] == 400
