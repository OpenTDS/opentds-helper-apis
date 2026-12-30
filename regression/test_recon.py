# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""recon: expect, confirm, the counts, the groups and cyclepop, from llms.txt section 3.8.

Generic rules for every endpoint (missing parameters, keys, case, methods) are in test_spec_rules.py.
"""
import base64
import json
import time
from concurrent.futures import ThreadPoolExecutor

import pytest


@pytest.fixture
def rkey(api, newkey):
    k = newkey()
    yield k
    for _ in range(5):
        r = api.call('GET', 'recon/clear', {'key': k}, contract=False)
        if r.status != 200 or not r.json.get('more'):
            break


def expect(api, key, value, **params):
    return api.ok('recon/expect', {'key': key, 'value': value, **params})


def confirm(api, key, value, **params):
    return api.ok('recon/confirm', {'key': key, 'value': value, **params})


def counts(api, key, **params):
    return api.ok('recon/get', {'key': key, **params})


def groups(api, key, status='all', **params):
    return api.ok('recon/list', {'key': key, 'status': status, **params})['groups']


def post(api, side, key, body, content_type, **params):
    return api.ok(f'recon/{side}', {'key': key, **params}, method='POST', data=body,
                  headers={'Content-Type': content_type})


# ================================================================ the simplest case
def test_expect_then_confirm_matches(api, rkey):
    e = expect(api, rkey, 'ORD-1')
    assert (e['status'], e['expected'], e['confirmed'], e['previousStatus']) == ('short', 1, 0, None)
    assert e['value'] == e['match'] == 'ORD-1' and e['suffix'] == 0 and e['ignorecase'] is False
    c = confirm(api, rkey, 'ORD-1')
    assert (c['status'], c['previousStatus'], c['expected'], c['confirmed']) == ('matched', 'short', 1, 1)
    assert c['latencyMs'] >= 0


def test_counts_balance(api, rkey):
    for v in ('a', 'b', 'c'):
        expect(api, rkey, v)
    confirm(api, rkey, 'a'), confirm(api, rkey, 'b'), confirm(api, rkey, 'zzz')
    g = counts(api, rkey)
    assert (g['expected'], g['confirmed'], g['matched'], g['outstanding'], g['unexpected']) == (3, 3, 2, 1, 1)
    assert g['matched'] + g['outstanding'] == g['expected'] and g['matched'] + g['unexpected'] == g['confirmed']
    assert g['groups'] == {'matched': 2, 'mismatched': 0, 'reconciledByCount': 0, 'short': 1, 'over': 1}
    assert g['reconciled'] is False


def test_reconciled_when_everything_is_confirmed(api, rkey):
    for v in ('a', 'b'):
        expect(api, rkey, v), confirm(api, rkey, v)
    assert counts(api, rkey)['reconciled'] is True


def test_strict_is_412_until_reconciled(api, rkey):
    expect(api, rkey, 'a')
    assert api.get('recon/get', {'key': rkey, 'strict': 'true'}).status == 412
    confirm(api, rkey, 'a')
    assert api.get('recon/get', {'key': rkey, 'strict': 'true'}).status == 200


def test_a_key_never_written_is_never_reconciled(api, rkey):
    g = counts(api, rkey)
    assert g['expected'] == 0 and g['reconciled'] is False
    assert api.get('recon/get', {'key': rkey, 'value': 'nothing'}).status == 404


def test_confirmation_first_is_over_until_the_expectation_arrives(api, rkey):
    assert confirm(api, rkey, 'early')['status'] == 'over'
    assert expect(api, rkey, 'early')['status'] == 'matched'


# ================================================================ counting
def test_nothing_is_deduplicated(api, rkey):
    expect(api, rkey, 'dup'), expect(api, rkey, 'dup')
    c = confirm(api, rkey, 'dup')
    assert (c['status'], c['expected'], c['confirmed']) == ('short', 2, 1)
    c = confirm(api, rkey, 'dup')
    assert c['status'] == 'reconciledByCount'
    g = counts(api, rkey)
    assert g['ambiguousGroups'] == 1 and g['reconciled'] is True


def test_over_and_short_report_by_how_many(api, rkey):
    expect(api, rkey, 'x')
    for _ in range(3):
        confirm(api, rkey, 'x')
    [grp] = groups(api, rkey, 'over')
    assert grp['overBy'] == 2
    expect(api, rkey, 'y'), expect(api, rkey, 'y')
    [grp] = groups(api, rkey, 'short')
    assert grp['value'] == 'y' and grp['shortBy'] == 2


# ================================================================ matching
def test_matching_is_case_sensitive_by_default(api, rkey):
    expect(api, rkey, 'Ann@Example.com')
    assert confirm(api, rkey, 'ann@example.com')['status'] == 'over'


def test_ignorecase_matches_any_case(api, rkey):
    expect(api, rkey, 'Ann@Example.com', ignorecase='true')
    assert confirm(api, rkey, 'ann@example.com')['status'] == 'matched'


def test_spaces_at_either_end_are_trimmed(api, rkey):
    expect(api, rkey, '  T-9  ')
    assert confirm(api, rkey, 'T-9')['status'] == 'matched'


def test_suffix_matches_masked_values_and_keeps_the_candidates(api, rkey):
    e = expect(api, rkey, '209829094', suffix=4)
    assert e['match'] == '9094' and e['suffix'] == 4
    expect(api, rkey, '209889094')
    [grp] = groups(api, rkey, 'short')
    assert grp['value'] == '9094' and sorted(grp['candidates']) == ['209829094', '209889094']
    c = confirm(api, rkey, 'xxxxx9094')
    assert c['status'] == 'short' and c['confirmed'] == 1


def test_the_first_write_fixes_suffix_and_ignorecase(api, rkey):
    expect(api, rkey, 'abc', suffix=2)
    assert api.get('recon/expect', {'key': rkey, 'value': 'abd', 'suffix': 3}).status == 400
    assert api.get('recon/confirm', {'key': rkey, 'value': 'bc', 'ignorecase': 'true'}).status == 400


def test_value64_carries_a_plus_sign(api, rkey):
    v = 'jane+test@example.com'
    expect(api, rkey, v)                   # the client sends + as %2B
    c = api.ok('recon/confirm', {'key': rkey, 'value64': base64.b64encode(v.encode()).decode()})
    assert c['value'] == v and c['status'] == 'matched'


# ================================================================ fields and info
def test_fields_on_both_sides_must_agree(api, rkey):
    expect(api, rkey, 'ORD-1001', amount='120.00', state='lodged')
    c = confirm(api, rkey, 'ORD-1001', amount='125.00')
    assert c['status'] == 'mismatched'
    assert c['differences'] == [{'field': 'amount', 'expected': '120.00', 'confirmed': '125.00'}]
    assert c['expectedFields'] == {'amount': '120.00', 'state': 'lodged'} and c['confirmedFields'] == {'amount': '125.00'}
    assert counts(api, rkey)['mismatched'] == 1


def test_numbers_compare_as_numbers(api, rkey):
    expect(api, rkey, 'ORD-1', amount='120.00')
    assert confirm(api, rkey, 'ORD-1', amount='120')['status'] == 'matched'


def test_info_is_kept_but_never_compared(api, rkey):
    expect(api, rkey, 'ORD-2', correlationid='7f3c9a', info='correlationid')
    c = confirm(api, rkey, 'ORD-2', correlationid='other', info='correlationid')
    assert c['status'] == 'matched' and c['expectedInfo'] == {'correlationid': '7f3c9a'}


def test_without_info_a_differing_value_is_a_mismatch(api, rkey):
    expect(api, rkey, 'ORD-3', correlationid='7f3c9a')
    assert confirm(api, rkey, 'ORD-3', correlationid='other')['status'] == 'mismatched'


def test_fields_are_only_compared_one_to_one(api, rkey):
    expect(api, rkey, 'S', amount='1'), expect(api, rkey, 'S', amount='2')
    confirm(api, rkey, 'S', amount='9'), confirm(api, rkey, 'S', amount='9')
    assert counts(api, rkey)['groups']['reconciledByCount'] == 1


def test_get_fields_requires_them_on_both_sides(api, rkey):
    expect(api, rkey, 'F1', amount='5'), confirm(api, rkey, 'F1')
    g = counts(api, rkey, fields='amount')
    assert g['source'] == 'scan' and g['reconciled'] is False


# ================================================================ bodies
def test_text_body_records_every_line(api, rkey):
    b = post(api, 'expect', rkey, b'a1\n# a comment\n\na2\na1\n', 'text/plain')
    assert b['received'] == 3 and b['recorded'] == 3 and b['groups'] == 2
    g = counts(api, rkey)
    assert g['expected'] == 3


def test_csv_body_takes_fields_from_columns(api, rkey):
    post(api, 'expect', rkey, b'value,amount\nORD-1,120.00\nORD-2,75.00\n', 'text/csv')
    b = post(api, 'confirm', rkey, b'value,amount\nORD-1,120\nORD-2,80\n', 'text/csv')
    assert b['paired'] == 2
    g = counts(api, rkey)
    assert g['groups']['matched'] == 1 and g['groups']['mismatched'] == 1


def test_json_body_in_each_form(api, rkey):
    post(api, 'expect', rkey, json.dumps(['j1', 'j2']).encode(), 'application/json')
    post(api, 'expect', rkey, json.dumps([{'value': 'j3', 'amount': '1'}]).encode(), 'application/json')
    post(api, 'expect', rkey, json.dumps({'values': ['j4']}).encode(), 'application/json')
    assert counts(api, rkey)['expected'] == 4


def test_a_body_without_a_value_column_is_a_400(api, rkey):
    r = api.call('POST', 'recon/expect', {'key': rkey}, data=b'id,amount\n1,2\n', headers={'Content-Type': 'text/csv'})
    assert r.status == 400


# ================================================================ list, cyclepop, clear
def test_list_by_status(api, rkey):
    expect(api, rkey, 'm'), confirm(api, rkey, 'm')
    expect(api, rkey, 's')
    confirm(api, rkey, 'o')
    assert [g['value'] for g in groups(api, rkey, 'matched')] == ['m']
    assert sorted(g['value'] for g in groups(api, rkey, 'unreconciled')) == ['o', 's']
    assert len(groups(api, rkey)) == 3


def test_list_pages(api, rkey):
    for i in range(5):
        expect(api, rkey, f'p{i}')
    b = api.ok('recon/list', {'key': rkey, 'start': 2, 'limit': 2})
    assert b['total'] == 5 and b['start'] == 2 and b['returned'] == 2


def test_list_csv(api, rkey):
    expect(api, rkey, 'c1')
    r = api.get('recon/list', {'key': rkey, 'format': 'csv'})
    assert r.headers['Content-Type'].startswith('text/csv')
    assert r.text.splitlines()[0].startswith('value,status,expected,confirmed,shortBy,overBy,candidates')


def test_get_value_reports_its_group(api, rkey):
    expect(api, rkey, 'v1')
    g = api.ok('recon/get', {'key': rkey, 'value': 'v1'})
    assert g['exists'] is True and g['status'] == 'short' and g['reconciled'] is False


def test_cyclepop_hands_out_short_groups_in_turn(api, rkey):
    for v in ('k1', 'k2'):
        expect(api, rkey, v)
    a, b, c = (api.ok('recon/cyclepop', {'key': rkey}) for _ in range(3))
    assert {a['value'], b['value']} == {'k1', 'k2'} and c['value'] == a['value'] and c['checks'] == 2
    confirm(api, rkey, 'k1'), confirm(api, rkey, 'k2')
    assert api.ok('recon/cyclepop', {'key': rkey})['exhausted'] is True


def test_clear_deletes_everything(api, rkey):
    expect(api, rkey, 'x', suffix=1)
    assert api.ok('recon/clear', {'key': rkey})['cleared'] is True
    e = expect(api, rkey, 'xy')            # the settings went too
    assert e['suffix'] == 0 and e['expected'] == 1


def test_perfkey_records_the_lag(api, rkey, newkey):
    pk = newkey()
    try:
        expect(api, rkey, 'L1')
        confirm(api, rkey, 'L1', perfkey=pk)
        assert api.ok('perf/stats', {'key': pk})['count'] == 1
    finally:
        api.call('GET', 'perf/clear', {'key': pk}, contract=False)


@pytest.mark.slow
def test_get_wait_returns_when_nothing_is_outstanding(api, rkey):
    import threading
    expect(api, rkey, 'w')
    threading.Timer(1.5, lambda: confirm(api, rkey, 'w')).start()
    t0 = time.monotonic()
    g = counts(api, rkey, wait=10)
    assert g['reconciled'] is True and time.monotonic() - t0 < 10


@pytest.mark.concurrency
def test_concurrent_writers_never_lose_a_record(api, rkey):
    with ThreadPoolExecutor(10) as ex:
        list(ex.map(lambda i: expect(api, rkey, f'c{i % 10}'), range(40)))
        list(ex.map(lambda i: confirm(api, rkey, f'c{i % 10}'), range(40)))
    g = counts(api, rkey)
    assert (g['expected'], g['confirmed'], g['reconciled']) == (40, 40, True)
