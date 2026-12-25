"""Tests for the recon service: count-based (multiset) reconciliation, DynamoDB via moto."""
import base64
import collections
import json
import os
import random
import sys
import threading

import boto3
import pytest
from moto import mock_aws

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
os.environ.update({'AWS_DEFAULT_REGION': 'ap-southeast-2', 'AWS_ACCESS_KEY_ID': 'testing',
                   'AWS_SECRET_ACCESS_KEY': 'testing', 'AWS_SECURITY_TOKEN': 'testing',
                   'AWS_SESSION_TOKEN': 'testing', 'BASE_URL': 'https://api.example.com/v1'})

import perf   # noqa: E402
import recon  # noqa: E402


@pytest.fixture(autouse=True)
def aws(monkeypatch):
    monkeypatch.setenv('RECON_TABLE', 'test-recon')
    monkeypatch.setenv('PERF_TABLE', 'test-recon-perf')
    monkeypatch.setattr(recon, 'POLL_S', 0.05)
    # One writer for batches: moto's updates are not atomic across threads (DynamoDB's
    # are). test_parallel_batch_writers covers the threaded path on distinct keys.
    monkeypatch.setattr(recon, 'WRITERS', 1)
    with mock_aws():
        recon._reset()
        perf._res = perf._tbl = None
        perf._registered.clear()
        c = boto3.client('dynamodb')
        c.create_table(
            TableName='test-recon', BillingMode='PAY_PER_REQUEST',
            AttributeDefinitions=[{'AttributeName': n, 'AttributeType': t}
                                  for n, t in (('PK', 'S'), ('SK', 'S'), ('gk', 'S'), ('gt', 'N'))],
            KeySchema=[{'AttributeName': 'PK', 'KeyType': 'HASH'},
                       {'AttributeName': 'SK', 'KeyType': 'RANGE'}],
            GlobalSecondaryIndexes=[{'IndexName': 'ByState', 'Projection': {'ProjectionType': 'ALL'},
                                     'KeySchema': [{'AttributeName': 'gk', 'KeyType': 'HASH'},
                                                   {'AttributeName': 'gt', 'KeyType': 'RANGE'}]}])
        c.create_table(
            TableName='test-recon-perf', BillingMode='PAY_PER_REQUEST',
            AttributeDefinitions=[{'AttributeName': 'PK', 'AttributeType': 'S'},
                                  {'AttributeName': 'SK', 'AttributeType': 'S'}],
            KeySchema=[{'AttributeName': 'PK', 'KeyType': 'HASH'},
                       {'AttributeName': 'SK', 'KeyType': 'RANGE'}])
        yield
        recon._reset()
        perf._res = perf._tbl = None


def event(action, qs=None, method='GET', body=None, ctype=None, b64=False):
    return {'httpMethod': method, 'resource': '/recon/{proxy+}', 'path': '/v1/recon/' + action,
            'pathParameters': {'proxy': action} if action else None,
            'queryStringParameters': qs,
            'headers': dict({'Host': 'api.example.com'}, **({'Content-Type': ctype} if ctype else {})),
            'body': body, 'isBase64Encoded': b64,
            'requestContext': {'identity': {'sourceIp': '203.0.113.10'}}}


def call_raw(action, qs=None, **kw):
    return recon.handler(event(action, qs, **kw), None)


def call(action, qs=None, **kw):
    res = call_raw(action, qs, **kw)
    return res['statusCode'], json.loads(res['body'])


def ok(action, qs=None, **kw):
    s, b = call(action, qs, **kw)
    assert s == 200, b
    return b


def post(action, key, values, **qs):
    return ok(action, dict({'key': key}, **{k: str(v) for k, v in qs.items()}), method='POST',
              body='\n'.join(values), ctype='text/plain')


def summary(key, **qs):
    return ok('get', dict({'key': key}, **{k: str(v) for k, v in qs.items()}))


def groups(key, status='all', **qs):
    return {g['value']: g for g in ok('list', dict({'key': key, 'status': status, 'limit': '1000'},
                                                    **qs))['groups']}


# ------------------------------------------------------------------ the simple case
def test_unique_values_three_ways():
    for v in ('a@x.com', 'b@x.com', 'c@x.com'):
        b = ok('expect', {'key': 'r1', 'value': v})
        assert b['status'] == 'short' and b['previousStatus'] is None and b['expected'] == 1
    b = ok('confirm', {'key': 'r1', 'value': 'a@x.com'})
    assert b['status'] == 'matched' and b['previousStatus'] == 'short' and b['latencyMs'] >= 0
    assert ok('confirm', {'key': 'r1', 'value': 'z@x.com'})['status'] == 'over'
    s = summary('r1')
    assert (s['expected'], s['confirmed'], s['matched'], s['outstanding'], s['unexpected'],
            s['mismatched'], s['ambiguousGroups']) == (3, 2, 1, 2, 1, 0, 0)
    assert s['groups'] == {'matched': 1, 'mismatched': 0, 'reconciledByCount': 0, 'short': 2, 'over': 1}
    assert s['reconciled'] is False and s['source'] == 'counters' and s['suffix'] == 0


def test_reconciled_and_strict():
    ok('expect', {'key': 'r2', 'value': 'one'})
    s, b = call('get', {'key': 'r2', 'strict': 'true'})
    assert s == 412 and b['reconciled'] is False and b['outstanding'] == 1
    ok('confirm', {'key': 'r2', 'value': 'one'})
    s, b = call('get', {'key': 'r2', 'strict': 'true'})
    assert s == 200 and b['reconciled'] is True


def test_empty_key_never_reconciles():
    s, b = call('get', {'key': 'nothing', 'strict': 'true'})
    assert s == 412 and b['expected'] == 0 and b['reconciled'] is False and 'comment' in b
    assert ok('list', {'key': 'nothing'})['groups'] == []
    assert ok('cyclepop', {'key': 'nothing'})['exhausted'] is True


# ------------------------------------------------------------------ count matching
def test_the_three_count_cases():
    """2 expected / 2 confirmed, 3 / 2 and 1 / 2 under one key - as the health probe does."""
    post('expect', 'cnt', ['A', 'A', 'B', 'B', 'B', 'C'])
    post('confirm', 'cnt', ['A', 'A', 'B', 'B', 'C', 'C'])
    g = groups('cnt')
    assert g['A']['status'] == 'reconciledByCount' and (g['A']['expected'], g['A']['confirmed']) == (2, 2)
    assert g['B']['status'] == 'short' and g['B']['shortBy'] == 1 and 'overBy' not in g['B']
    assert g['C']['status'] == 'over' and g['C']['overBy'] == 1
    s = summary('cnt')
    assert (s['expected'], s['confirmed'], s['matched'], s['outstanding'], s['unexpected']) == (6, 6, 5, 1, 1)
    assert s['ambiguousGroups'] == 3 and s['reconciled'] is False
    assert s['groups'] == {'matched': 0, 'mismatched': 0, 'reconciledByCount': 1, 'short': 1, 'over': 1}


def test_repeats_are_never_collapsed():
    ok('expect', {'key': 'rep', 'value': 'v'})
    b = ok('expect', {'key': 'rep', 'value': 'v'})
    assert b['expected'] == 2 and b['status'] == 'short'
    assert ok('confirm', {'key': 'rep', 'value': 'v'})['status'] == 'short'      # 2 vs 1: one missing
    b = ok('confirm', {'key': 'rep', 'value': 'v'})
    assert b['status'] == 'reconciledByCount' and b['previousStatus'] == 'short'
    assert ok('confirm', {'key': 'rep', 'value': 'v'})['status'] == 'over'       # a resent message
    s = summary('rep')
    assert (s['expected'], s['confirmed'], s['matched'], s['outstanding'], s['unexpected']) == (2, 3, 2, 0, 1)


def test_suffix_matches_full_values_with_masked_ones():
    post('expect', 'sfx', ['209841262', '209921262', '209850661'], suffix=4)
    b = ok('confirm', {'key': 'sfx', 'value': 'xxxxx1262'})
    assert b['match'] == '1262' and b['status'] == 'short' and b['suffix'] == 4
    b = ok('get', {'key': 'sfx', 'value': '209921262'})          # any value with that suffix
    g = b['group']
    assert b['match'] == '1262' and g['shortBy'] == 1
    assert g['candidates'] == ['209841262', '209921262'] and g['confirmedValues'] == ['xxxxx1262']
    ok('confirm', {'key': 'sfx', 'value': '1262'})               # a bare suffix works too
    g = ok('get', {'key': 'sfx', 'value': '1262'})['group']
    assert g['status'] == 'reconciledByCount' and g['confirmedValues'] == ['1262', 'xxxxx1262']
    short = groups('sfx', 'short')
    assert list(short) == ['0661'] and short['0661']['candidates'] == ['209850661']


def test_suffix_is_fixed_by_the_first_write():
    ok('expect', {'key': 'sf2', 'value': '123456', 'suffix': '4'})
    assert ok('confirm', {'key': 'sf2', 'value': '3456'})['status'] == 'matched'   # no suffix needed
    s, b = call('expect', {'key': 'sf2', 'value': 'x', 'suffix': '3'})
    assert s == 400 and 'last 4' in b['error'] and 'hint' in b
    assert call('expect', {'key': 'sf3', 'value': 'x', 'suffix': '-1'})[0] == 400
    assert call('expect', {'key': 'sf3', 'value': 'x', 'suffix': 'four'})[0] == 400
    assert ok('expect', {'key': 'sf4', 'value': '12', 'suffix': '4'})['match'] == '12'  # shorter than N


def test_whitespace_trimmed_and_value64():
    ok('expect', {'key': 'r5', 'value': '  jane+tag@x.com '})
    v64 = base64.b64encode(b'jane+tag@x.com').decode()
    assert ok('confirm', {'key': 'r5', 'value64': v64})['status'] == 'matched'


def test_ignorecase_fixed_by_first_write():
    b = ok('expect', {'key': 'r6', 'value': 'Jane.Doe@X.com', 'ignorecase': 'true'})
    assert b['ignorecase'] is True
    b = ok('confirm', {'key': 'r6', 'value': 'jane.doe@x.com'})
    assert b['status'] == 'matched' and b['match'] == 'jane.doe@x.com'
    g = ok('get', {'key': 'r6', 'value': 'JANE.DOE@x.COM'})['group']
    assert g['candidates'] == ['Jane.Doe@X.com'] and g['confirmedValues'] == ['jane.doe@x.com']
    s, b = call('expect', {'key': 'r6', 'value': 'x', 'ignorecase': 'false'})
    assert s == 400 and 'ignorecase' in b['error']
    ok('expect', {'key': 'r7', 'value': 'ABC'})
    assert ok('confirm', {'key': 'r7', 'value': 'abc'})['status'] == 'over'


def test_keys_from_the_first_version_are_refused():
    boto3.resource('dynamodb').Table('test-recon').put_item(
        Item={'PK': 'old#M', 'SK': 'M', 'ic': False, 'created': 1, 'exp': 9999999999})
    s, b = call('expect', {'key': 'old', 'value': 'v'})
    assert s == 400 and 'earlier version' in b['error'] and 'hint' in b
    assert ok('clear', {'key': 'old'})['cleared'] is True
    assert ok('expect', {'key': 'old', 'value': 'v'})['status'] == 'short'


# ------------------------------------------------------------------ fields
def test_fields_compared_only_when_the_key_is_unique():
    ok('expect', {'key': 'f1', 'value': 'A1', 'amount': '120.00', 'state': 'lodged'})
    assert ok('confirm', {'key': 'f1', 'value': 'A1', 'amount': '120'})['status'] == 'matched'
    ok('expect', {'key': 'f1', 'value': 'A2', 'amount': '50'})
    b = ok('confirm', {'key': 'f1', 'value': 'A2', 'amount': '55'})
    assert b['status'] == 'mismatched'
    assert b['differences'] == [{'field': 'amount', 'expected': '50', 'confirmed': '55'}]
    # Two records share A3: which confirmation pairs with which is unknown, so no comparison.
    post('expect', 'f1', ['A3', 'A3'])
    ok('confirm', {'key': 'f1', 'value': 'A3', 'amount': '1'})
    assert ok('confirm', {'key': 'f1', 'value': 'A3', 'amount': '2'})['status'] == 'reconciledByCount'
    s = summary('f1')
    assert s['mismatched'] == 1 and s['groups']['mismatched'] == 1 and s['reconciled'] is False
    g = groups('f1', 'mismatched')['A2']
    assert g['expectedFields'] == {'amount': '50'} and g['confirmedFields'] == {'amount': '55'}


def test_mismatch_clears_when_more_records_arrive():
    ok('expect', {'key': 'f3', 'value': 'A', 'amount': '1'})
    assert ok('confirm', {'key': 'f3', 'value': 'A', 'amount': '2'})['status'] == 'mismatched'
    assert ok('expect', {'key': 'f3', 'value': 'A'})['status'] == 'short'
    s = summary('f3')
    assert s['mismatched'] == 0 and s['groups']['mismatched'] == 0 and s['groups']['short'] == 1


def test_fields_param_requires_named_fields():
    ok('expect', {'key': 'f2', 'value': 'A1', 'amount': '10', 'state': 'new'})
    ok('confirm', {'key': 'f2', 'value': 'A1', 'amount': '10'})
    assert summary('f2')['groups']['matched'] == 1
    s = summary('f2', fields='amount,state')
    assert s['source'] == 'scan' and s['groups']['mismatched'] == 1 and s['fields'] == ['amount', 'state']
    assert s['latencyMs']['p50'] is not None
    lst = ok('list', {'key': 'f2', 'status': 'mismatched', 'fields': 'state'})
    assert lst['total'] == 1
    assert lst['groups'][0]['differences'] == [{'field': 'state', 'expected': 'new', 'confirmed': None}]


def test_reserved_and_misplaced_parameters():
    s, b = call('expect', {'key': 'p', 'value': 'v', 'wait': '5'})
    assert s == 400 and 'wait' in b['error'] and 'reserved' in b
    assert call('expect', {'key': 'p'})[0] == 400
    assert call('expect', {'key': 'p', 'value': '   '})[0] == 400
    s, b = call('expect', {'key': 'p', 'value': 'x' * 1001})
    assert s == 400 and 'bytes' in b['error']
    assert call('list', {'key': 'p', 'status': 'done'})[0] == 400
    for old, new in (('outstanding', 'short'), ('unexpected', 'over')):
        s, b = call('list', {'key': 'p', 'status': old})
        assert s == 400 and ("'%s'" % new) in b['error']
    assert call('list', {'key': 'p', 'start': '9950', 'limit': '100'})[0] == 400
    assert call('get', {'key': 'p', 'fields': ' , '})[0] == 400


# ------------------------------------------------------------------ batches
def test_post_text_json_csv():
    b = post('expect', 'b1', ['a@x.com', 'b@x.com', '', '# note', 'c@x.com'])
    assert b['format'] == 'text' and b['received'] == 3 and b['recorded'] == 3 and b['groups'] == 3
    body = json.dumps([{'value': 'a@x.com', 'Amount': 5}, 'b@x.com', {'value': 'q@x.com'}])
    b = ok('confirm', {'key': 'b1'}, method='POST', body=body, ctype='application/json')
    assert b['format'] == 'json' and b['paired'] == 2
    csv_body = 'value,amount\nc@x.com,7\n,9\n'
    b = ok('confirm', {'key': 'b1'}, method='POST', body=base64.b64encode(csv_body.encode()).decode(),
           ctype='text/csv', b64=True)
    assert b['format'] == 'csv' and b['recorded'] == 1 and b['skipped'] == 1 and b['warnings']
    s = summary('b1')
    assert (s['expected'], s['matched'], s['unexpected'], s['outstanding']) == (3, 3, 1, 0)
    assert ok('get', {'key': 'b1', 'value': 'a@x.com'})['group']['confirmedFields'] == {'amount': '5'}


def test_post_errors():
    assert call('expect', {'key': 'b2', 'value': 'v'}, method='POST', body='x')[0] == 400
    assert call('expect', {'key': 'b2', 'amount': '1'}, method='POST', body='x')[0] == 400
    assert call('expect', {'key': 'b2'}, method='POST', body='{"a": 1}')[0] == 400
    s, b = call('expect', {'key': 'b2'}, method='POST', body='name,email\nx,y\n')
    assert s == 400 and 'value' in b['error']
    assert call('expect', {'key': 'b2'}, method='POST', body='\n\n')[0] == 400
    s, b = call('expect', {'key': 'b2'}, method='POST', body='\n'.join(str(i) for i in range(5001)))
    assert s == 400 and b['maximum'] == 5000


def test_parallel_batch_writers(monkeypatch):
    """The batch path with several writer threads, on distinct keys (no group is
    contended, so moto's lack of atomicity cannot matter)."""
    monkeypatch.setattr(recon, 'WRITERS', 8)
    b = post('expect', 'c2', ['p%d' % i for i in range(64)])
    assert b['recorded'] == 64 and b['groups'] == 64
    assert summary('c2', fields='none')['expected'] == 64


def test_counters_agree_with_an_independent_multiset_count():
    """Random repeats, both orders, interleaved: the running counters, a full recount
    from the groups, and a plain Counter must all agree."""
    rng = random.Random(7)
    vals = ['k%02d' % rng.randrange(25) for _ in range(300)]
    ops = [('expect', v) for v in vals[:170]] + [('confirm', v) for v in vals[130:]]
    rng.shuffle(ops)
    for side in ('expect', 'confirm'):
        mine = [v for s, v in ops if s == side]
        for i in range(0, len(mine), 37):
            post(side, 'mx', mine[i:i + 37])
    e = collections.Counter(v for s, v in ops if s == 'expect')
    c = collections.Counter(v for s, v in ops if s == 'confirm')
    keys = set(e) | set(c)
    want = {'expected': sum(e.values()), 'confirmed': sum(c.values()),
            'matched': sum(min(e[k], c[k]) for k in keys),
            'outstanding': sum(max(0, e[k] - c[k]) for k in keys),
            'unexpected': sum(max(0, c[k] - e[k]) for k in keys),
            'ambiguousGroups': sum(1 for k in keys if max(e[k], c[k]) > 1)}
    for s in (summary('mx'), summary('mx', fields='nothing-to-compare')):
        assert {k: s[k] for k in want} == want
    g = groups('mx')
    assert len(g) == len(keys)
    for k in keys:
        assert (g[k]['expected'], g[k]['confirmed']) == (e[k], c[k])


def test_a_lost_state_update_is_put_right_by_the_next_record(monkeypatch):
    """Record A's follow-up (pointing the state index at its new state) must fail when
    record B moved the counts between A's ADD and A's follow-up; B's follow-up then
    leaves the right state. B is injected at exactly that moment."""
    ok('expect', {'key': 'race', 'value': 'v'})
    real = recon._update_group
    fired = {'done': False}

    def add_then_interleave(*a, **kw):
        res = real(*a, **kw)                  # A's ADD: 1 vs 1
        if not fired['done']:
            fired['done'] = True
            cfg = recon.settings('race')
            recon.write_one('race', cfg, 'confirm', 'v', {}, recon.now_ms())   # B: 1 vs 2
        return res

    monkeypatch.setattr(recon, '_update_group', add_then_interleave)
    b = ok('confirm', {'key': 'race', 'value': 'v'})
    assert b['status'] == 'matched'           # what A saw
    monkeypatch.setattr(recon, '_update_group', real)
    assert set(groups('race', 'over')) == {'v'} and not groups('race', 'matched')


def test_candidate_list_is_capped_not_the_count(monkeypatch):
    monkeypatch.setattr(recon, 'MAX_CANDIDATES', 3)
    post('expect', 'cap', ['10%d1234' % i for i in range(6)], suffix=4)
    g = ok('get', {'key': 'cap', 'value': '1234'})['group']
    assert g['expected'] == 6 and len(g['candidates']) == 3


# ------------------------------------------------------------------ get one, wait
def test_get_one_value():
    s, b = call('get', {'key': 'g1', 'value': 'none'})
    assert s == 404 and 'hint' in b
    ok('expect', {'key': 'g1', 'value': 'v1'})
    b = ok('get', {'key': 'g1', 'value': 'v1'})
    assert b['exists'] is True and b['status'] == 'short' and b['reconciled'] is False
    assert call('get', {'key': 'g1', 'value': 'v1', 'strict': 'true'})[0] == 412
    b = ok('get', {'key': 'g1', 'value': 'nope', 'wait': '1'})
    assert b['exists'] is False and b['group'] is None and b['waitedMs'] >= 500


def test_wait_returns_when_confirmed():
    ok('expect', {'key': 'w1', 'value': 'v'})
    timer = threading.Timer(0.3, lambda: call('confirm', {'key': 'w1', 'value': 'v'}))
    timer.start()
    b = ok('get', {'key': 'w1', 'wait': '5'})
    timer.join()
    assert b['outstanding'] == 0 and b['reconciled'] is True and b['waitedMs'] < 4000
    ok('expect', {'key': 'w1', 'value': 'v2'})
    b = ok('get', {'key': 'w1', 'value': 'v2', 'wait': '1'})
    assert b['status'] == 'short' and b['waitedMs'] >= 500


def test_grace_and_sla():
    ok('expect', {'key': 'g2', 'value': 'a'})
    ok('confirm', {'key': 'g2', 'value': 'a'})
    post('confirm', 'g2', ['stray', 'stray'])
    s = summary('g2')
    assert s['unexpected'] == 2 and s['reconciled'] is False and 'withinGrace' not in s
    s = summary('g2', grace=60)
    assert s['withinGrace'] == 2 and s['graceSeconds'] == 60 and s['reconciled'] is True
    post('expect', 'g2', ['late', 'late'])
    assert summary('g2', sla=3600)['overdue'] == 0
    t = boto3.resource('dynamodb').Table('test-recon')
    t.update_item(Key={'PK': recon.gpk('g2', recon.shard_of('late')), 'SK': 'late'},
                  UpdateExpression='SET et = :t', ExpressionAttributeValues={':t': 1000})
    assert summary('g2', sla=60)['overdue'] == 2


# ------------------------------------------------------------------ list
def test_list_by_status_unreconciled_and_paging():
    post('expect', 'l1', ['e%02d' % i for i in range(30)] + ['dup', 'dup'])
    post('confirm', 'l1', ['e%02d' % i for i in range(10)] + ['dup', 'dup', 'zz'])
    b = ok('list', {'key': 'l1', 'status': 'short', 'limit': '15'})
    assert b['total'] == 20 and b['returned'] == 15
    b2 = ok('list', {'key': 'l1', 'status': 'short', 'limit': '15', 'start': '16'})
    assert b2['returned'] == 5
    assert {g['value'] for g in b['groups'] + b2['groups']} == {'e%02d' % i for i in range(10, 30)}
    assert set(groups('l1', 'over')) == {'zz'} and groups('l1', 'over')['zz']['candidates'] == []
    assert set(groups('l1', 'reconciledByCount')) == {'dup'}
    assert len(groups('l1', 'unreconciled')) == 21
    b = ok('list', {'key': 'l1', 'status': 'all', 'limit': '1000'})
    assert b['total'] == 32 and b['returned'] == 32
    assert ok('list', {'key': 'l1', 'status': 'Short'})['status'] == 'short'      # case-insensitive


def test_list_csv_only_has_columns_in_use():
    ok('expect', {'key': 'l2', 'value': 'A1', 'amount': '5'})
    ok('confirm', {'key': 'l2', 'value': 'A1', 'amount': '6'})
    res = call_raw('list', {'key': 'l2', 'format': 'csv'})
    assert res['statusCode'] == 200 and res['headers']['Content-Type'].startswith('text/csv')
    lines = res['body'].strip().split('\n')
    assert lines[0] == ('value,status,expected,confirmed,shortBy,overBy,candidates,confirmedValues,'
                        'expectedTime,confirmedTime,latencyMs,differences,maxLatencyMs,expected.amount,confirmed.amount')
    row = lines[1].split(',')
    assert lines[1].startswith('A1,mismatched,1,1,,,A1,,') and row[11] == 'amount' and row[-2:] == ['5', '6']
    assert row[10] == row[12]                # one pairing: maxLatencyMs is latencyMs
    ok('expect', {'key': 'l3', 'value': 'B', 'note': 'x'})
    head = call_raw('list', {'key': 'l3', 'format': 'csv'})['body'].split('\n')[0]
    assert head.endswith(',differences,maxLatencyMs,expected.note')       # no empty confirmed.* columns


# ------------------------------------------------------------------ info=
def at(monkeypatch, ms):
    monkeypatch.setattr(recon, 'now_ms', lambda: ms)


def test_info_is_kept_and_shown_but_never_compared():
    ok('expect', {'key': 'i1', 'value': 'A', 'amount': '5', 'CorrelationId': 'req-1', 'info': 'CorrelationID'})
    b = ok('confirm', {'key': 'i1', 'value': 'A', 'amount': '5', 'correlationid': 'evt-9', 'host': 'h1',
                       'info': 'correlationid,host'})
    assert b['status'] == 'matched' and 'differences' not in b
    assert b['expectedInfo'] == {'correlationid': 'req-1'}            # the other side's, on the match
    assert b['confirmedInfo'] == {'correlationid': 'evt-9', 'host': 'h1'}
    assert b['expectedFields'] == {'amount': '5'} and b['confirmedFields'] == {'amount': '5'}
    assert 'expectedRecords' not in b
    g = groups('i1')['A']
    assert g['expectedInfo'] == {'correlationid': 'req-1'} and g['confirmedInfo']['host'] == 'h1'
    assert summary('i1')['reconciled'] is True
    # Named on one side only: still not compared.
    ok('expect', {'key': 'i1', 'value': 'B', 'cid': '1', 'info': 'cid'})
    assert ok('confirm', {'key': 'i1', 'value': 'B', 'cid': '2'})['status'] == 'matched'
    # Without info= it is a field, as before.
    ok('expect', {'key': 'i1', 'value': 'C', 'cid': '1'})
    assert ok('confirm', {'key': 'i1', 'value': 'C', 'cid': '2'})['status'] == 'mismatched'
    # Named in fields=, it is compared after all.
    assert set(groups('i1', 'mismatched', fields='cid')) == {'A', 'B', 'C'}
    assert groups('i1', 'mismatched', fields='cid')['B']['differences'] == [
        {'field': 'cid', 'expected': '1', 'confirmed': '2'}]


def test_info_errors():
    s, b = call('expect', {'key': 'i2', 'value': 'A', 'info': 'value'})
    assert s == 400 and 'info' in b['error'] and 'hint' in b
    assert call('expect', {'key': 'i2', 'value': 'A', 'info': ' , '})[0] == 400
    assert call('expect', {'key': 'i2', 'value': 'A', 'slower': '5'})[0] == 400
    assert ok('expect', {'key': 'i2', 'value': 'A', 'info': 'absent'})['status'] == 'short'


def test_info_in_a_batch_and_records_of_a_shared_key():
    b = ok('expect', {'key': 'i3', 'suffix': '4', 'info': 'cid'}, method='POST', ctype='text/csv',
           body='value,cid,amount\n111230001,c1,5\n222230001,c2,6\n333330002,c3,7\n')
    assert b['recorded'] == 3
    b = ok('confirm', {'key': 'i3', 'value': 'xxxxx0001', 'cid': 'm1', 'info': 'cid'})
    assert [r['info']['cid'] for r in b['expectedRecords']] == ['c1', 'c2'] and 'confirmedRecords' not in b
    ok('confirm', {'key': 'i3', 'value': 'xxxxx0001', 'cid': 'm2', 'info': 'cid'})
    g = groups('i3')['0001']
    assert [(r['value'], r['fields'], r['info']) for r in g['expectedRecords']] == [
        ('111230001', {'amount': '5'}, {'cid': 'c1'}), ('222230001', {'amount': '6'}, {'cid': 'c2'})]
    assert [r['info'] for r in g['confirmedRecords']] == [{'cid': 'm1'}, {'cid': 'm2'}]
    assert all(r['timestampMs'] > 1e12 for r in g['confirmedRecords'])
    assert ok('get', {'key': 'i3', 'value': '0001'})['group'] == g
    lines = call_raw('list', {'key': 'i3', 'format': 'csv'})['body'].strip().split('\n')
    assert lines[0].endswith(',expected.amount,expectedInfo.cid,confirmedInfo.cid')
    assert any(l.startswith('0001,') and l.endswith(',5,c1 c2,m1 m2') for l in lines)


@pytest.mark.parametrize('vcap', [2, 100])
def test_records_are_capped_not_the_count(monkeypatch, vcap):
    monkeypatch.setattr(recon, 'MAX_RECORDS', 3)
    monkeypatch.setattr(recon, 'MAX_CANDIDATES', vcap)
    post('expect', 'i4', ['%d-1234' % i for i in range(6)], suffix=4)
    g = groups('i4')['1234']
    assert g['expected'] == 6 and len(g['candidates']) == min(6, vcap)
    assert len(g['expectedRecords']) == (2 if vcap == 2 else 3)
    assert summary('i4')['expected'] == 6
    ok('clear', {'key': 'i4'})


def test_a_full_record_list_is_not_tried_again(monkeypatch):
    monkeypatch.setattr(recon, 'MAX_RECORDS', 2)
    real, tried = recon._update_group, []
    monkeypatch.setattr(recon, '_update_group',
                        lambda *a, **k: tried.append(k['with_record']) or real(*a, **k))
    for _ in range(4):
        ok('expect', {'key': 'i5', 'value': 'v'})
    assert tried == [True, True, False, False]


# ------------------------------------------------------------------ slower=
def test_slower_lists_the_slowest_first(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    post('expect', 's1', ['fast', 'edge', 'slow', 'slower', 'never', 'bad'])
    ok('confirm', {'key': 's1', 'value': 'early'})
    for v, d in (('fast', 100), ('edge', 5000), ('slow', 5001), ('slower', 60000)):
        at(monkeypatch, t0 + d)
        ok('confirm', {'key': 's1', 'value': v})
    at(monkeypatch, t0 + 9000)
    ok('confirm', {'key': 's1', 'value': 'early2'})
    at(monkeypatch, t0 + 9500)
    ok('expect', {'key': 's1', 'value': 'early2'})        # confirmed first: negative lag
    b = ok('list', {'key': 's1', 'slower': '5000'})
    assert [g['value'] for g in b['groups']] == ['slower', 'slow']       # more than, not equal
    assert b['total'] == 2 and b['slowerMs'] == 5000 and b['groups'][0]['maxLatencyMs'] == 60000
    assert ok('list', {'key': 's1', 'slower': '0'})['total'] == 4
    b = ok('list', {'key': 's1', 'slower': '5000', 'limit': '1', 'start': '2'})
    assert b['total'] == 2 and [g['value'] for g in b['groups']] == ['slow']
    b = ok('list', {'key': 's1', 'slower': '5000', 'status': 'unreconciled'})
    assert b['groups'] == [] and '5000 ms' in b['comment']
    lines = call_raw('list', {'key': 's1', 'slower': '5000', 'format': 'csv'})['body'].strip().split('\n')
    assert len(lines) == 3 and lines[1].startswith('slower,matched')
    for bad in ('abc', '-1', ''):
        assert call('list', {'key': 's1', 'slower': bad})[0] == 400


def test_slower_uses_the_slowest_pairing_of_a_shared_key(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    post('expect', 's2', ['v', 'v', 'v'])
    for d in (1000, 60000):
        at(monkeypatch, t0 + d)
        b = ok('confirm', {'key': 's2', 'value': 'v'})
    assert b['latencyMs'] == 60000
    g = ok('list', {'key': 's2', 'slower': '5000'})['groups'][0]
    assert g['status'] == 'short' and g['latencyMs'] == 1000 and g['maxLatencyMs'] == 60000
    assert summary('s2')['latencyMs']['max'] == 60000                  # the two reports agree
    # Confirmations beyond what was expected pair nothing, so they are not a lag.
    at(monkeypatch, t0 + 70000)
    ok('confirm', {'key': 's2', 'value': 'v'})
    at(monkeypatch, t0 + 900000)
    ok('confirm', {'key': 's2', 'value': 'v'})
    assert groups('s2', slower='5000')['v']['maxLatencyMs'] == 70000
    assert summary('s2')['latencyMs']['max'] == 70000


def test_slower_shows_the_whole_group_though_the_scan_reads_part_of_it(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    for cid in ('c1', 'c2'):
        ok('expect', {'key': 's3', 'value': 'v', 'amount': '5', 'cid': cid, 'info': 'cid'})
    ok('expect', {'key': 's3', 'value': 'w', 'amount': '5'})
    at(monkeypatch, t0 + 9000)
    ok('confirm', {'key': 's3', 'value': 'v', 'amount': '5'})
    ok('confirm', {'key': 's3', 'value': 'w', 'amount': '6'})
    plain = groups('s3')
    assert groups('s3', slower='5000') == plain and set(plain) == {'v', 'w'}
    assert len(plain['v']['expectedRecords']) == 2 and plain['v']['candidates'] == ['v']
    # The status is still judged from the fields.
    assert set(groups('s3', slower='5000', status='mismatched')) == {'w'}
    assert set(groups('s3', slower='5000', status='short')) == {'v'}
    assert groups('s3', fields='cid')['v']['expectedInfo'] == {'cid': 'c1'}


def test_slower_pages_hold_every_group_once_in_order(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    vals = ['v%03d' % i for i in range(250)]          # more than two BatchGetItem calls
    post('expect', 's4', vals)
    for n, i in enumerate(range(0, 250, 50)):
        at(monkeypatch, t0 + 1000 * (n + 1))
        post('confirm', 's4', vals[i:i + 50])
    want = [v for n in range(4, 0, -1) for v in vals[n * 50:n * 50 + 50]]
    b = ok('list', {'key': 's4', 'slower': '1000', 'limit': '1000'})
    assert b['total'] == 200 and [g['value'] for g in b['groups']] == want
    got = [g['value'] for s in (1, 71, 141) for g in
           ok('list', {'key': 's4', 'slower': '1000', 'start': str(s), 'limit': '70'})['groups']]
    assert got == want
    b = ok('list', {'key': 's4', 'slower': '1000', 'start': '500'})
    assert b['total'] == 200 and b['groups'] == []


def test_slower_above_the_slowest_does_not_scan(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    post('expect', 's5', ['a', 'b'])
    at(monkeypatch, t0 + 7000)
    ok('confirm', {'key': 's5', 'value': 'a'})
    scans = []
    real = recon.scan_groups
    monkeypatch.setattr(recon, 'scan_groups', lambda *a, **k: scans.append(1) or real(*a, **k))
    b = ok('list', {'key': 's5', 'slower': '7000'})
    assert b['total'] == 0 and b['slowerMs'] == 7000 and '7000 ms' in b['comment'] and not scans
    assert ok('list', {'key': 's5', 'slower': '6999'})['total'] == 1 and len(scans) == 1
    # Counters that could not all be read, or that lack the bound, prove nothing.
    counters = recon.read_counters
    for wrong in ({'complete': False, 'lmx': None, 'ln': 0}, {'lmx': None}):
        monkeypatch.setattr(recon, 'read_counters', lambda k, w=wrong: dict(counters(k), **w))
        assert not recon.nothing_slower('s5', 7000)


def test_a_scan_past_the_cap_says_so(monkeypatch):
    assert recon.MAX_SCAN == 250000
    monkeypatch.setattr(recon, 'MAX_SCAN', 20)
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    vals = ['v%d' % i for i in range(30)]
    post('expect', 's6', vals)
    at(monkeypatch, t0 + 2000)
    post('confirm', 's6', vals)
    b = ok('list', {'key': 's6', 'slower': '1000'})
    assert b['truncated'] is True and b['total'] == 20 and 'latencyMs' in b['comment']


def test_a_scan_reads_only_the_named_fields(monkeypatch):
    t0 = 1_800_000_000_000
    at(monkeypatch, t0)
    ok('expect', {'key': 's7', 'value': 'v', 'amount': '5', 'my-ref.no': 'A', 'cid': '1', 'info': 'cid'})
    ok('expect', {'key': 's7', 'value': 'w', 'amount': '5'})
    at(monkeypatch, t0 + 2000)
    ok('confirm', {'key': 's7', 'value': 'v', 'amount': '5.0', 'my-ref.no': 'A', 'cid': '2', 'info': 'cid'})
    ok('confirm', {'key': 's7', 'value': 'w', 'amount': '5'})
    it = next(i for i in recon.scan_groups('s7', fields=['my-ref.no', 'cid'])[0] if i['SK'] == 'v')
    assert it['ef'] == {'my-ref.no': 'A'} and it['ei'] == {'cid': '1'} and 'er' not in it
    assert ok('get', {'key': 's7', 'fields': 'my-ref.no'})['mismatched'] == 1       # w has none
    assert ok('get', {'key': 's7', 'fields': 'amount'})['mismatched'] == 0
    assert set(groups('s7', fields='cid', status='mismatched')) == {'v', 'w'}
    # More names than are read one by one: every field is read, with the same answer.
    many = ','.join(['amount'] + ['f%d' % i for i in range(recon.MAX_PATHS)])
    assert ok('get', {'key': 's7', 'fields': many})['mismatched'] == 2


def test_wait_does_not_start_a_scan_it_has_no_time_for(monkeypatch):
    ok('expect', {'key': 's8', 'value': 'v', 'amount': '5'})
    calls = []
    real = recon.scan_groups

    def slow(*a, **k):
        calls.append(1)
        recon.time.sleep(0.7)
        return real(*a, **k)
    monkeypatch.setattr(recon, 'scan_groups', slow)
    b = ok('get', {'key': 's8', 'fields': 'amount', 'wait': '1'})
    assert b['outstanding'] == 1 and len(calls) == 1


def test_groups_written_before_1_5_still_read(monkeypatch):
    """No er/cr/ei/ci/lm attributes: a key in use when the new version is deployed."""
    post('expect', 'old5', ['v', 'v'])
    ok('confirm', {'key': 'old5', 'value': 'v'})
    boto3.resource('dynamodb').Table('test-recon').update_item(
        Key={'PK': recon.gpk('old5', recon.shard_of('v')), 'SK': 'v'}, UpdateExpression='REMOVE er, cr')
    assert 'expectedRecords' not in groups('old5', slower='0').get('v', {})
    g = groups('old5')['v']
    assert g['maxLatencyMs'] == g['latencyMs'] and 'expectedRecords' not in g
    assert ok('confirm', {'key': 'old5', 'value': 'v', 'cid': '7', 'info': 'cid'})['status'] == 'reconciledByCount'


# ------------------------------------------------------------------ cyclepop
def test_cyclepop_rotates_short_groups_only():
    post('expect', 'cp', ['a', 'b', 'c', 'c'])
    ok('confirm', {'key': 'cp', 'value': 'b'})
    got = [ok('cyclepop', {'key': 'cp'})['value'] for _ in range(4)]
    assert set(got[:2]) == {'a', 'c'} and got[2] == got[0] and got[3] == got[1]
    b = ok('cyclepop', {'key': 'cp'})
    assert b['group']['checks'] == 3 and b['exhausted'] is False
    post('confirm', 'cp', ['a', 'c'])
    assert ok('cyclepop', {'key': 'cp'})['value'] == 'c'              # c is 2 vs 1: still short
    ok('confirm', {'key': 'cp', 'value': 'c'})
    assert ok('cyclepop', {'key': 'cp'})['exhausted'] is True
    s = summary('cp')
    assert s['matched'] == 4 and s['outstanding'] == 0


# ------------------------------------------------------------------ perfkey
def test_perfkey_records_lag():
    post('expect', 'pk', ['a', 'b', 'c'])
    post('confirm', 'pk', ['a', 'b'], perfkey='pk.lag')
    ok('confirm', {'key': 'pk', 'value': 'c', 'perfkey': 'pk.lag'})
    ok('confirm', {'key': 'pk', 'value': 'stray', 'perfkey': 'pk.lag'})   # pairs nothing: no lag
    s = perf.handler({'httpMethod': 'GET', 'resource': '/perf/{proxy+}', 'path': '/v1/perf/stats',
                      'pathParameters': {'proxy': 'stats'}, 'queryStringParameters': {'key': 'pk.lag'},
                      'headers': {}, 'body': None, 'isBase64Encoded': False}, None)
    assert json.loads(s['body'])['count'] == 3
    assert summary('pk')['latencyMs']['count'] == 3


def test_perfkey_unavailable(monkeypatch):
    monkeypatch.delenv('PERF_TABLE')
    s, b = call('confirm', {'key': 'pk2', 'value': 'v', 'perfkey': 'x'})
    assert s == 400 and 'perfkey' in b['error']


# ------------------------------------------------------------------ clear, index
def test_clear():
    post('expect', 'cl', ['a', 'b', 'c'], ignorecase='true', suffix=1)
    b = ok('clear', {'key': 'cl'})
    assert b['deleted'] >= 3 and b['cleared'] is True and b['more'] is False
    s = summary('cl')
    assert s['expected'] == 0 and 'ignorecase' not in s
    b = ok('expect', {'key': 'cl', 'value': 'A', 'ignorecase': 'false'})
    assert b['ignorecase'] is False and b['suffix'] == 0
    b = ok('clear', {'key': 'never'})
    assert b['cleared'] is False and b['comment'] == 'nothing to clear'


def test_clear_in_pieces(monkeypatch):
    monkeypatch.setattr(recon, 'MAX_CLEAR', 7)
    post('expect', 'cl2', [str(i) for i in range(20)])
    total, rounds = 0, 0
    while True:
        b = ok('clear', {'key': 'cl2'})
        total += b['deleted']
        rounds += 1
        if not b['more']:
            break
    assert total >= 20 and rounds >= 3 and summary('cl2')['expected'] == 0


def test_index_and_unknown_action():
    b = ok('')
    assert b['service'] == 'recon' and 'expect' in b['actions'] and 'count' in b['description']
    s, b = call('peek', {'key': 'x'})
    assert s == 404 and 'cyclepop' in b['actions']
