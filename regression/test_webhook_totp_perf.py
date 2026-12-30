# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""webhook, totp and perf: what each answers, from llms.txt sections 3.4, 3.5 and 3.7.

Generic rules for every endpoint (missing parameters, keys, case, methods) are in test_spec_rules.py.
"""
import base64
import hashlib
import hmac
import json
import struct
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

NOW_SLACK = 300          # seconds between this machine's clock and the deployment's


# ================================================================ webhook
@pytest.fixture
def hook(api, newkey):
    """A fresh webhook key, cleared afterwards."""
    k = newkey()
    yield k
    api.call('GET', 'webhook/clear', {'key': k}, contract=False)


def receive(api, key, body=None, method='POST', content_type='application/json', **params):
    data = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
    r = api.call(method, 'webhook/receive', {'key': key, **params}, data=data,
                 headers={'Content-Type': content_type} if data is not None else None)
    assert r.status < 300 or 'status' in params, r.describe()
    return r


def pop(api, key, **params):
    return api.ok('webhook/pop', {'key': key, 'settle': 0, **params})


def test_receive_stores_method_query_headers_and_body(api, hook):
    receive(api, hook, {'event': 'order.paid', 'n': 1}, order='A1')
    e = pop(api, hook)
    assert e['exhausted'] is False and e['method'] == 'POST'
    assert e['query'] == {'order': 'A1'}                      # never key or status
    assert e['json'] == {'event': 'order.paid', 'n': 1} and json.loads(e['body']) == e['json']
    assert e['headers']['content-type'].startswith('application/json')
    assert abs(e['receivedTime'] - time.time()) < NOW_SLACK and e['receivedTimeMs'] // 1000 == e['receivedTime']


@pytest.mark.parametrize('method', ['GET', 'PUT', 'PATCH', 'DELETE'])
def test_receive_takes_any_method(api, hook, method):
    receive(api, hook, b'x' if method in ('PUT', 'PATCH') else None, method=method, content_type='text/plain')
    assert pop(api, hook)['method'] == method


def test_status_sets_the_answer_but_the_event_is_still_kept(api, hook):
    r = receive(api, hook, {'n': 1}, status=503)
    assert r.status == 503
    assert pop(api, hook)['json'] == {'n': 1}


def test_a_non_utf8_body_comes_back_as_base64(api, hook):
    raw = bytes(range(256))
    receive(api, hook, raw, content_type='application/octet-stream')
    e = pop(api, hook)
    assert base64.b64decode(e['bodyBase64']) == raw


def test_pop_hands_out_events_oldest_first_then_exhausted(api, hook):
    for n in range(3):
        receive(api, hook, {'n': n})
    got = [pop(api, hook) for _ in range(4)]
    assert [g['json']['n'] for g in got[:3]] == [0, 1, 2]
    assert [g['remaining'] for g in got[:3]] == [2, 1, 0]
    assert got[3]['exhausted'] is True and got[3]['body'] is None and got[3]['remaining'] == 0


def test_list_is_newest_first_and_keeps_popped_events(api, hook):
    for n in range(3):
        receive(api, hook, {'n': n})
    pop(api, hook)
    b = api.ok('webhook/list', {'key': hook})
    assert b['count'] == 3 and [e['json']['n'] for e in b['events']] == [2, 1, 0]


def test_list_limit_keeps_the_newest_and_says_more(api, hook):
    for n in range(3):
        receive(api, hook, {'n': n})
    b = api.ok('webhook/list', {'key': hook, 'limit': 2})
    assert b['more'] is True and [e['json']['n'] for e in b['events']] == [2, 1]


def test_list_since_in_milliseconds_leaves_out_earlier_events(api, hook):
    receive(api, hook, {'n': 0})
    first = pop(api, hook)
    time.sleep(0.05)
    receive(api, hook, {'n': 1})
    b = api.ok('webhook/list', {'key': hook, 'since': first['receivedTimeMs'] + 1})
    assert [e['json']['n'] for e in b['events']] == [1]


def test_reset_rewinds_pop_and_keeps_the_events(api, hook):
    for n in range(2):
        receive(api, hook, {'n': n})
    pop(api, hook), pop(api, hook)
    r = api.ok('webhook/reset', {'key': hook})
    assert r['reset'] is True and r['remaining'] == 2
    assert pop(api, hook)['json'] == {'n': 0}


def test_reset_since_skips_older_events(api, hook):
    receive(api, hook, {'n': 0})
    first = pop(api, hook)
    time.sleep(0.05)
    receive(api, hook, {'n': 1})
    assert api.ok('webhook/reset', {'key': hook, 'since': first['receivedTimeMs'] + 1})['remaining'] == 1
    assert pop(api, hook)['json'] == {'n': 1}


def test_clear_deletes_the_events_and_the_pointer(api, hook):
    receive(api, hook, {'n': 0})
    assert api.ok('webhook/clear', {'key': hook})['deleted'] >= 1
    assert api.ok('webhook/list', {'key': hook})['count'] == 0
    assert pop(api, hook)['exhausted'] is True


def test_a_young_event_is_pending_not_consumed(api, hook):
    receive(api, hook, {'n': 0})
    e = api.ok('webhook/pop', {'key': hook, 'settle': 10})
    assert e['exhausted'] is True and e.get('pending') is True
    assert pop(api, hook)['json'] == {'n': 0}


@pytest.mark.slow
def test_pop_wait_returns_an_event_that_arrives_during_the_wait(api, hook):
    import threading
    threading.Timer(1.5, lambda: receive(api, hook, {'late': True})).start()
    e = pop(api, hook, wait=10)
    assert e['exhausted'] is False and e['json'] == {'late': True} and e['waitedMs'] >= 1000


@pytest.mark.concurrency
def test_concurrent_pops_hand_out_each_event_once(api, hook):
    for n in range(20):
        receive(api, hook, {'n': n})
    with ThreadPoolExecutor(10) as ex:
        got = list(ex.map(lambda _: pop(api, hook), range(30)))
    ns = sorted(g['json']['n'] for g in got if not g['exhausted'])
    assert ns == list(range(20))


def test_keys_are_separate(api, newkey):
    a, b = newkey(), newkey()
    try:
        receive(api, a, {'n': 1})
        assert api.ok('webhook/list', {'key': b})['count'] == 0
    finally:
        for k in (a, b):
            api.call('GET', 'webhook/clear', {'key': k}, contract=False)


# ================================================================ totp
RFC_SECRET = {      # RFC 6238 appendix B, as base32
    'sha1': 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ',
    'sha256': 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZA',
    'sha512': 'GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQGEZDGNA',
}
RFC_VECTORS = [(59, '94287082', '46119246', '90693936'), (1111111109, '07081804', '68084774', '25091201'),
               (1111111111, '14050471', '67062674', '99943326'), (1234567890, '89005924', '91819424', '93441116'),
               (2000000000, '69279037', '90698825', '38618901'), (20000000000, '65353130', '77737706', '47863826')]


def totp(secret, at, digits=6, period=30, algorithm='sha1'):
    key = base64.b32decode(secret + '=' * (-len(secret) % 8))
    mac = hmac.new(key, struct.pack('>Q', int(at // period)), algorithm).digest()
    off = mac[-1] & 15
    return str((struct.unpack('>I', mac[off:off + 4])[0] & 0x7fffffff) % 10 ** digits).zfill(digits)


@pytest.mark.parametrize('at,sha1,sha256,sha512', RFC_VECTORS)
def test_rfc6238_vectors(api, at, sha1, sha256, sha512):
    for alg, want in (('sha1', sha1), ('sha256', sha256), ('sha512', sha512)):
        b = api.ok('totp/get', {'secret': RFC_SECRET[alg], 'digits': 8, 'algorithm': alg, 'time': at})
        assert b['code'] == want, alg
        assert b['atTime'] == at and b['digits'] == 8 and b['algorithm'] == alg


def test_next_and_previous_codes_are_the_adjacent_periods(api):
    s, at = 'JBSWY3DPEHPK3PXP', 1_800_000_015
    b = api.ok('totp/get', {'secret': s, 'time': at})
    assert (b['previousCode'], b['code'], b['nextCode']) == (totp(s, at - 30), totp(s, at), totp(s, at + 30))
    assert b['secondsRemaining'] == 15 and b['period'] == 30


def test_a_code_for_now_is_the_current_one(api):
    s = 'JBSWY3DPEHPK3PXP'
    b = api.ok('totp/get', {'secret': s})
    assert b['code'] in {totp(s, time.time() + d) for d in (-30, 0, 30)}
    assert 0 < b['secondsRemaining'] <= 30


def test_period_changes_the_window(api):
    s, at = 'JBSWY3DPEHPK3PXP', 1_800_000_000
    assert api.ok('totp/get', {'secret': s, 'period': 60, 'time': at})['code'] == totp(s, at, period=60)


def test_stored_secret_gives_the_same_codes(api, key):
    s = 'JBSWY3DPEHPK3PXP'
    saved = api.ok('totp/set', {'key': key, 'user': 'ann+qa@example.com', 'secret': s, 'digits': 8, 'period': 60})
    assert saved['saved'] is True and saved['digits'] == 8 and saved['period'] == 60
    b = api.ok('totp/get', {'key': key, 'user': 'ann+qa@example.com', 'time': 1_800_000_000})
    assert b['key'] == key and b['user'] == 'ann+qa@example.com'
    assert b['code'] == totp(s, 1_800_000_000, digits=8, period=60)


def test_set_again_replaces_the_secret(api, key):
    api.ok('totp/set', {'key': key, 'user': 'ann', 'secret': 'JBSWY3DPEHPK3PXP'})
    api.ok('totp/set', {'key': key, 'user': 'ann', 'secret': RFC_SECRET['sha1']})
    assert api.ok('totp/get', {'key': key, 'user': 'ann', 'time': 59})['code'] == '287082'


def test_an_unknown_user_is_a_404(api, key):
    assert api.get('totp/get', {'key': key, 'user': 'nobody'}).status == 404


def test_a_secret_that_is_not_base32_is_a_400(api):
    assert api.get('totp/get', {'secret': 'not base32!'}).status == 400


def test_period_outside_10_to_300_is_a_400(api):
    for p in (9, 301):
        assert api.get('totp/get', {'secret': 'JBSWY3DPEHPK3PXP', 'period': p}).status == 400


# ================================================================ perf
@pytest.fixture
def pkey(api, newkey):
    k = newkey()
    yield k
    api.call('GET', 'perf/clear', {'key': k}, contract=False)


def add(api, key, values, **params):
    return api.ok('perf/add', {'key': key, 'value': ','.join(str(v) for v in values), **params})


def near(a, b, rel=0.05):
    return abs(a - b) <= rel * max(abs(b), 1)


def test_add_records_each_comma_separated_value(api, pkey):
    b = add(api, pkey, range(1, 11))
    assert b['key'] == pkey and b['recorded'] == 10 and b['ok'] is True


def test_stats_of_1_to_10(api, pkey):
    add(api, pkey, range(1, 11))
    s = api.ok('perf/stats', {'key': pkey, 'p': '50,90,99.5'})
    assert (s['count'], s['errors'], s['min'], s['max'], s['mean'], s['sum']) == (10, 0, 1, 10, 5.5, 55)
    assert near(s['stdDev'], 2.8723, 0.01)
    assert near(s['p50'], 5.5, 0.15) and near(s['p90'], 9.5, 0.1) and 'p99_5' in s


def test_failures_count_as_errors(api, pkey):
    add(api, pkey, [100, 200, 300])
    add(api, pkey, [5000], ok='false')
    s = api.ok('perf/stats', {'key': pkey})
    assert s['count'] == 4 and s['errors'] == 1 and s['errorRate'] == 0.25


def test_time_back_dates_a_sample_and_since_until_select_it(api, pkey):
    now = int(time.time())
    add(api, pkey, [10], time=now - 3600)
    add(api, pkey, [20], time=now)
    old = api.ok('perf/stats', {'key': pkey, 'since': now - 3700, 'until': now - 3500})
    assert old['count'] == 1 and old['max'] == 10
    assert api.ok('perf/stats', {'key': pkey})['count'] == 2


def test_series_buckets_by_interval(api, pkey):
    base = (int(time.time()) // 60) * 60 - 600
    add(api, pkey, [1, 2], time=base + 5)
    add(api, pkey, [3], time=base + 65)
    s = api.ok('perf/series', {'key': pkey, 'interval': 60, 'since': base, 'until': base + 119})
    assert s['intervalSeconds'] == 60
    counts = {b['startTime']: b['count'] for b in s['series']}
    assert counts == {base: 2, base + 60: 1}


def assertion(api, key, **checks):
    """perf/assert without the contract check: when every sample has one timestamp, the summary's
    throughput is null, which the document does not allow for (perf/stats is the same, and is allowed)."""
    return api.call('GET', 'perf/assert', {'key': key, **checks}, contract=False)


def test_assert_passes_and_fails_checks(api, pkey):
    add(api, pkey, range(1, 11))
    ok = assertion(api, pkey, maxle=10, meanlt=6, countge=10).json
    assert ok['pass'] is True and ok['failed'] == 0 and len(ok['checks']) == 3
    bad = assertion(api, pkey, maxlt=5, mingt=0).json
    assert bad['pass'] is False and bad['failed'] == 1
    assert {c['check']: c['pass'] for c in bad['checks']} == {'maxlt': False, 'mingt': True}


def test_assert_strict_fails_with_412(api, pkey):
    add(api, pkey, [900])
    assert assertion(api, pkey, p95lt=800, strict='true').status == 412
    assert assertion(api, pkey, p95lt=1000, strict='true').status == 200


def test_assert_on_a_key_with_no_data_fails(api, pkey):
    b = assertion(api, pkey, p90lt=1000)
    assert b.status == 200 and b.json['pass'] is False


def test_assert_an_unknown_check_is_a_400(api, pkey):
    r = api.get('perf/assert', {'key': pkey, 'avglt': 5})
    assert r.status == 400 and r.json.get('hint')


def test_keys_lists_by_prefix(api, pkey):
    add(api, pkey, [1])
    b = api.ok('perf/keys', {'prefix': pkey})
    assert [k['key'] for k in b['keys']] == [pkey] and b['count'] == 1


def test_export_returns_only_raw_points(api, pkey):
    add(api, pkey, [1])
    add(api, pkey, [2, 3], raw='true')
    b = api.ok('perf/export', {'key': pkey, 'format': 'json'})
    assert sorted(p['value'] for p in b['points']) == [2, 3]
    csv = api.get('perf/export', {'key': pkey, 'format': 'csv'})
    assert csv.headers['Content-Type'].startswith('text/csv') and len(csv.text.strip().splitlines()) == 3


def test_clear_deletes_the_results(api, pkey):
    add(api, pkey, [1, 2])
    api.ok('perf/clear', {'key': pkey})
    assert api.ok('perf/stats', {'key': pkey})['count'] == 0


def test_a_value_that_is_not_a_number_is_a_400(api, pkey):
    assert api.get('perf/add', {'key': pkey, 'value': 'fast'}).status == 400


@pytest.mark.concurrency
def test_concurrent_adds_are_all_counted(api, pkey):
    with ThreadPoolExecutor(10) as ex:
        list(ex.map(lambda i: add(api, pkey, [i]), range(50)))
    assert api.ok('perf/stats', {'key': pkey})['count'] == 50
