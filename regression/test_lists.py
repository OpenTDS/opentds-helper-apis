# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""lists: queues, cyclepop, random, paging, variables, counters, the cleanup register, import.

Every assertion is taken from llms.txt section 3.1 (and the universal rules in
section 1). Generic rules for every lists endpoint are in test_spec_rules.py.
"""
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

import pytest

NOW_SLACK = 300          # seconds between this machine's clock and the deployment's


def push(api, key, **fields):
    return api.ok('lists/push', {'key': key, **fields})


def pops(api, key, n, action='pop'):
    return [api.ok(f'lists/{action}', {'key': key}) for _ in range(n)]


def listing(api, key, **kw):
    return api.ok('lists/list', {'key': key, **kw})


# ================================================================ codes
def test_codes_are_five_upper_case_codes_of_the_documented_lengths(api):
    c = api.ok('lists/codes')
    for name, n in (('rand3', 3), ('rand4', 4), ('rand6', 6), ('rand8', 8), ('rand10', 10)):
        assert len(c[name]) == n and c[name].isalnum() and c[name] == c[name].upper(), c


def test_codes_differ_from_call_to_call(api):
    assert len({api.ok('lists/codes')['rand10'] for _ in range(5)}) == 5


# ================================================================ push
def test_push_returns_the_record_with_its_reserved_fields(api, key):
    b = push(api, key, email='ann@example.com', FirstName='Ann', plan='gold')
    assert b['key'] == key and b['index'] == 1 and b['count'] == 1
    assert abs(b['createdTime'] - time.time()) < NOW_SLACK
    assert b['record'] == {'email': 'ann@example.com', 'FirstName': 'Ann', 'plan': 'gold',
                           'key': key, 'index': 1, 'createdTime': b['createdTime']}


def test_push_numbers_index_and_count_from_one(api, key):
    got = [push(api, key, n=str(i)) for i in range(1, 4)]
    assert [b['index'] for b in got] == [1, 2, 3]
    assert [b['count'] for b in got] == [1, 2, 3]


def test_push_values_are_strings(api, key):
    assert push(api, key, n='5', flag='true')['record']['n'] == '5'


def test_push_empty_value_is_stored_as_empty_string(api, key):
    r = api.ok('lists/push', query=f'key={key}&middle=')
    assert r['record']['middle'] == ''


def test_push_field_names_keep_their_case(api, key):
    rec = push(api, key, FirstName='Ann', lastNAME='Lee')['record']
    assert rec['FirstName'] == 'Ann' and rec['lastNAME'] == 'Lee'


@pytest.mark.parametrize('field', ['index', 'createdTime', 'INDEX', 'createdtime', 'CreatedTime', 'Index'])
def test_push_reserved_field_name_is_400_with_the_reserved_list(api, key, field):
    r = api.get('lists/push', {'key': key, field: '1'})
    assert r.status == 400, r.describe()
    assert {'key', 'index', 'createdTime'} <= set(r.json.get('reserved', [])), r.json


ENCODED = [('plus', 'A%2BB', 'A+B'), ('space', 'a%20b', 'a b'), ('ampersand', 'A%26B', 'A&B'),
           ('percent', '100%25', '100%'), ('hash', '%231', '#1'), ('equals', 'a%3Db', 'a=b'),
           ('question', 'a%3Fb', 'a?b'), ('accents', '%C3%A9t%C3%A9', 'été'), ('emoji', '%F0%9F%98%80', '\U0001F600'),
           ('newline', 'a%0Ab', 'a\nb'), ('mixed', 'A%2BB%20%26%20C', 'A+B & C')]


@pytest.mark.parametrize('name,sent,stored', ENCODED, ids=[e[0] for e in ENCODED])
def test_push_stores_the_decoded_value(api, key, name, sent, stored):
    b = api.ok('lists/push', query=f'key={key}&note={sent}')
    assert b['record']['note'] == stored
    assert api.ok('lists/pop', {'key': key})['record']['note'] == stored


def test_push_onto_an_imported_key_appends_after_the_imported_records(api, key):
    imp(api, key, 'a\n1\n2\n')
    assert push(api, key, a='3')['index'] == 3


# ================================================================ pop
def test_pop_hands_out_records_in_order_then_reports_exhausted(api, key):
    for i in range(1, 4):
        push(api, key, n=str(i))
    got = pops(api, key, 3)
    assert [b['index'] for b in got] == [1, 2, 3]
    assert [b['remaining'] for b in got] == [2, 1, 0]
    assert [b['record']['n'] for b in got] == ['1', '2', '3']
    assert all(b['exhausted'] is False and b['count'] == 3 for b in got)
    end = api.ok('lists/pop', {'key': key})
    assert end['exhausted'] is True and end['record'] is None and end['index'] is None
    assert end.get('message')


def test_pop_on_a_key_never_used_is_exhausted_not_an_error(api, key):
    b = api.ok('lists/pop', {'key': key})
    assert b['exhausted'] is True and b['record'] is None


def test_records_pushed_after_exhaustion_are_still_popped_in_order(api, key):
    push(api, key, n='1')
    push(api, key, n='2')
    pops(api, key, 3)
    push(api, key, n='3')
    b = api.ok('lists/pop', {'key': key})
    assert b['index'] == 3 and b['record']['n'] == '3'


def test_pushes_do_not_move_the_pointer(api, key):
    push(api, key, n='1')
    push(api, key, n='2')
    assert api.ok('lists/pop', {'key': key})['index'] == 1
    push(api, key, n='3')
    assert api.ok('lists/pop', {'key': key})['index'] == 2


@pytest.mark.concurrency
def test_parallel_pops_never_hand_one_record_to_two_callers(api, key):
    n = 30
    for i in range(n):
        push(api, key, n=str(i))
    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(lambda _: api.ok('lists/pop', {'key': key}), range(n + 5)))
    indexes = [b['index'] for b in got if not b['exhausted']]
    assert sorted(indexes) == list(range(1, n + 1))
    assert sum(b['exhausted'] for b in got) == 5


# ================================================================ cyclepop
def test_cyclepop_on_an_empty_key(api, key):
    b = api.ok('lists/cyclepop', {'key': key})
    assert b['exhausted'] is True and b['empty'] is True and b['count'] == 0
    assert b['pass'] is None and b['record'] is None and b['index'] is None


def test_cyclepop_goes_round_with_pass_wrapped_and_remaining(api, key):
    for i in range(1, 4):
        push(api, key, n=str(i))
    got = pops(api, key, 7, 'cyclepop')
    assert [b['index'] for b in got] == [1, 2, 3, 1, 2, 3, 1]
    assert [b['pass'] for b in got] == [1, 1, 1, 2, 2, 2, 3]
    assert [bool(b.get('wrapped')) for b in got] == [False, False, False, True, False, False, True]
    assert [b['remaining'] for b in got] == [2, 1, 0, 2, 1, 0, 2]
    assert all(b['exhausted'] is False for b in got)


def test_cyclepop_cycle_grows_with_a_push(api, key):
    # llms.txt: after 7 calls on 3 records, a fourth record makes the 8th call return record 4
    for i in range(1, 4):
        push(api, key, n=str(i))
    pops(api, key, 7, 'cyclepop')
    push(api, key, n='4')
    assert api.ok('lists/cyclepop', {'key': key})['index'] == 4


def test_reset_starts_cyclepop_at_record_one(api, key):
    for i in range(1, 4):
        push(api, key, n=str(i))
    pops(api, key, 2, 'cyclepop')
    api.ok('lists/reset', {'key': key})
    assert api.ok('lists/cyclepop', {'key': key})['index'] == 1


def test_pop_after_cyclepop_has_gone_round_is_exhausted(api, key):
    push(api, key, n='1')
    push(api, key, n='2')
    pops(api, key, 3, 'cyclepop')
    assert api.ok('lists/pop', {'key': key})['exhausted'] is True


def test_list_shows_the_cyclepop_pointer_counting_past_count(api, key):
    for i in range(3):
        push(api, key, n=str(i))
    pops(api, key, 5, 'cyclepop')
    assert listing(api, key)['nextPop'] == 6


# ================================================================ random
def test_random_on_an_empty_key(api, key):
    b = api.ok('lists/random', {'key': key})
    assert b['empty'] is True and b['count'] == 0 and b['index'] is None and b['record'] is None


def test_random_does_not_consume(api, key):
    recs = {push(api, key, n=str(i))['index']: str(i) for i in range(3)}
    for _ in range(6):
        b = api.ok('lists/random', {'key': key})
        assert b['empty'] is False and b['count'] == 3
        assert b['record']['n'] == recs[b['index']]
    assert listing(api, key)['nextPop'] == 1


def test_random_still_returns_popped_records(api, key):
    push(api, key, n='only')
    api.ok('lists/pop', {'key': key})
    assert api.ok('lists/random', {'key': key})['record']['n'] == 'only'


# ================================================================ list
@pytest.fixture
def five(api, key):
    for i in range(1, 6):
        push(api, key, n=str(i))
    return key


def test_list_pages_with_start_limit_and_next_start(api, five):
    b = listing(api, five, start=2, limit=2)
    assert b['count'] == 5 and b['start'] == 2 and b['returned'] == 2 and b['nextStart'] == 4
    assert [r['index'] for r in b['records']] == [2, 3] and b['truncated'] is False
    assert b['importRef'] is None


def test_list_last_page_has_no_next_start(api, five):
    b = listing(api, five, start=4, limit=10)
    assert b['returned'] == 2 and b['nextStart'] is None


def test_list_start_beyond_count_is_empty_not_an_error(api, five):
    b = listing(api, five, start=99)
    assert b['returned'] == 0 and b['records'] == []


def test_list_without_paging_returns_every_record(api, five):
    assert [r['n'] for r in listing(api, five)['records']] == ['1', '2', '3', '4', '5']


@pytest.mark.parametrize('start', [
    pytest.param('1.5', marks=pytest.mark.xfail(strict=True, reason=(
        'KNOWN: lists/list truncates start=1.5 to 1; llms.txt says start must be a whole number. '
        'Fix the code (400) or the docs, then remove this mark.'))),
    '2x', '-'])
def test_list_start_must_be_a_whole_number(api, five, start):
    r = api.get('lists/list', {'key': five, 'start': start})
    assert r.status == 400, r.describe()


def test_list_next_pop_empty_partly_and_fully_consumed(api, key):
    assert listing(api, key)['nextPop'] is None
    push(api, key, n='1')
    push(api, key, n='2')
    assert listing(api, key)['nextPop'] == 1
    api.ok('lists/pop', {'key': key})
    assert listing(api, key)['nextPop'] == 2
    pops(api, key, 2)
    assert listing(api, key)['nextPop'] == 3


def test_list_does_not_include_variables(api, key):
    api.ok('lists/vars/set', {'key': key, 'name': 'v', 'value': '1'})
    assert listing(api, key)['count'] == 0


# ================================================================ reset / clear
def test_reset_rewinds_and_keeps_the_data(api, key):
    push(api, key, n='1')
    push(api, key, n='2')
    pops(api, key, 2)
    b = api.ok('lists/reset', {'key': key})
    assert b['reset'] is True and b['count'] == 2 and b['nextPop'] == 1 and b.get('message')
    assert api.ok('lists/pop', {'key': key})['index'] == 1


def test_reset_of_an_empty_key_is_not_an_error(api, key):
    b = api.ok('lists/reset', {'key': key})
    assert b['reset'] is False and b['count'] == 0 and b['nextPop'] is None


def test_clear_deletes_pushed_records_at_once(api, key):
    for i in range(3):
        push(api, key, n=str(i))
    b = api.ok('lists/clear', {'key': key})
    assert b['cleared'] is True and b['deleted'] == 3 and b['backgroundDelete'] == 0
    assert listing(api, key)['count'] == 0
    assert api.ok('lists/pop', {'key': key})['exhausted'] is True


def test_clear_of_an_empty_key_is_not_an_error(api, key):
    assert api.ok('lists/clear', {'key': key})['cleared'] is False


def test_clear_keeps_variables_counters_and_the_cleanup_register(api, key):
    push(api, key, n='1')
    api.ok('lists/vars/set', {'key': key, 'name': 'v', 'value': 'kept'})
    api.ok('lists/counters/add', {'key': key, 'name': 'c', 'increment': 7})
    api.ok('lists/cleanup/push', {'key': key, 'value': 'ORD-1'})
    api.ok('lists/clear', {'key': key})
    assert api.ok('lists/vars/get', {'key': key, 'name': 'v'})['value'] == 'kept'
    assert api.ok('lists/counters/get', {'key': key, 'name': 'c'})['value'] == 7
    assert api.ok('lists/cleanup/list', {'key': key})['pending'] == 1


def test_clear_of_an_imported_key_reads_empty_at_once(api, key):
    imp(api, key, 'a\n1\n2\n3\n')
    b = api.ok('lists/clear', {'key': key})
    assert b['cleared'] is True
    assert listing(api, key)['count'] == 0
    assert api.ok('lists/pop', {'key': key})['exhausted'] is True


# ================================================================ vars
def setv(api, key, name, value):
    return api.ok('lists/vars/set', {'key': key, 'name': name, 'value': value})


def getv(api, key, name, **kw):
    return api.get('lists/vars/get', {'key': key, 'name': name, **kw})


def test_vars_set_then_get(api, key):
    s = setv(api, key, 'orderId', 'SO-1001')
    assert s['key'] == key and s['name'] == 'orderId' and s['value'] == 'SO-1001'
    assert abs(s['savedTime'] - time.time()) < NOW_SLACK
    g = getv(api, key, 'orderId')
    assert g.status == 200 and g.json['value'] == 'SO-1001' and g.json['savedTime'] == s['savedTime']


def test_vars_value_is_stored_decoded(api, key):
    url = 'https://shop.example.com/a?b=1&c=2'
    api.ok('lists/vars/set', query=f'key={key}&name=baseUrl&value={urllib.parse.quote(url, safe="")}')
    assert getv(api, key, 'baseUrl').json['value'] == url


def test_vars_empty_value_is_allowed(api, key):
    api.ok('lists/vars/set', query=f'key={key}&name=v&value=')
    assert getv(api, key, 'v').json['value'] == ''


def test_vars_value_is_always_a_string(api, key):
    setv(api, key, 'n', '5')
    assert getv(api, key, 'n').json['value'] == '5'


def test_vars_set_overwrites(api, key):
    setv(api, key, 'v', 'first')
    setv(api, key, 'v', 'second')
    assert getv(api, key, 'v').json['value'] == 'second'


def test_vars_names_are_case_sensitive(api, key):
    setv(api, key, 'orderId', 'a')
    setv(api, key, 'OrderId', 'b')
    assert getv(api, key, 'orderId').json['value'] == 'a'
    assert getv(api, key, 'OrderId').json['value'] == 'b'


def test_vars_name_of_256_characters_is_allowed(api, key):
    name = 'n' * 256
    setv(api, key, name, 'x')
    assert getv(api, key, name).json['value'] == 'x'


def test_vars_name_over_256_characters_is_400(api, key):
    r = api.get('lists/vars/set', {'key': key, 'name': 'n' * 257, 'value': 'x'})
    assert r.status == 400, r.describe()


def test_vars_get_of_a_variable_never_set_is_404(api, key):
    r = getv(api, key, 'orderId')
    assert r.status == 404, r.describe()
    assert r.json['key'] == key and r.json['name'] == 'orderId'


def test_vars_get_equals_reports_matched(api, key):
    setv(api, key, 'ready', '1')
    yes = getv(api, key, 'ready', equals='1').json
    no = getv(api, key, 'ready', equals='2').json
    assert yes['matched'] is True and yes['exists'] is True and yes['equals'] == '1'
    assert no['matched'] is False and no['value'] == '1'


def test_vars_get_equals_is_exact_and_case_sensitive(api, key):
    setv(api, key, 'state', 'Ready')
    assert getv(api, key, 'state', equals='ready').json['matched'] is False


def test_vars_get_with_equals_on_a_variable_never_set_is_200(api, key):
    b = getv(api, key, 'ready', equals='1')
    assert b.status == 200 and b.json['exists'] is False and b.json['value'] is None
    assert b.json['matched'] is False and b.json['savedTime'] is None


@pytest.mark.slow
def test_vars_get_wait_on_a_variable_never_set_waits_then_answers_200(api, key):
    b = getv(api, key, 'ready', wait=2)
    assert b.status == 200 and b.json['exists'] is False
    assert 1500 <= b.json['waitedMs'] < 6000, b.json


def later(seconds, fn):
    t = threading.Timer(seconds, fn)
    t.start()
    return t


@pytest.mark.slow
def test_vars_get_wait_returns_as_soon_as_the_variable_is_set(api, key):
    later(1.5, lambda: setv(api, key, 'ns', 'published'))
    b = getv(api, key, 'ns', wait=15)
    assert b.status == 200 and b.json['exists'] is True and b.json['value'] == 'published'
    assert b.json['waitedMs'] < 10000, b.json


@pytest.mark.slow
def test_vars_get_equals_wait_returns_when_it_matches(api, key):
    setv(api, key, 'setupReady', '0')
    later(1.5, lambda: setv(api, key, 'setupReady', '1'))
    b = getv(api, key, 'setupReady', equals='1', wait=15).json
    assert b['matched'] is True and b['waitedMs'] < 10000, b


@pytest.mark.slow
def test_vars_get_equals_wait_returns_early_when_the_value_changes_to_something_else(api, key):
    setv(api, key, 'setupReady', '0')
    later(1.5, lambda: setv(api, key, 'setupReady', 'failed'))
    b = getv(api, key, 'setupReady', equals='1', wait=15).json
    assert b['matched'] is False and b['value'] == 'failed' and b['waitedMs'] < 10000, b


@pytest.mark.slow
def test_vars_get_wait_is_clamped_to_20_seconds(api, key):
    b = getv(api, key, 'never', equals='1', wait=60, timeout=40)
    assert b.status == 200 and b.json['matched'] is False
    assert 18000 <= b.json['waitedMs'] <= 24000, b.json


def test_vars_reads_are_strongly_consistent(api, key):
    for i in range(10):
        setv(api, key, 'v', str(i))
        assert getv(api, key, 'v').json['value'] == str(i)


def test_vars_list_is_sorted_by_name(api, key):
    setv(api, key, 'orderId', 'SO-1')
    setv(api, key, 'baseUrl', 'u')
    setv(api, key, 'Zeta', 'z')
    b = api.ok('lists/vars/list', {'key': key})
    assert b['count'] == 3
    names = [v['name'] for v in b['variables']]
    assert names == sorted(names)
    assert {v['name']: v['value'] for v in b['variables']} == {'orderId': 'SO-1', 'baseUrl': 'u', 'Zeta': 'z'}


def test_vars_list_of_an_empty_key(api, key):
    b = api.ok('lists/vars/list', {'key': key})
    assert b['count'] == 0 and b['variables'] == []


# ================================================================ counters
def add(api, key, **kw):
    return api.ok('lists/counters/add', {'key': key, **kw})


def test_counter_add_defaults_to_name_default_and_increment_one(api, key):
    b = add(api, key)
    assert b['name'] == 'default' and b['increment'] == 1 and b['value'] == 1
    assert abs(b['updatedTime'] - time.time()) < NOW_SLACK


def test_counter_add_returns_the_new_total(api, key):
    assert [add(api, key, name='orders', increment=i)['value'] for i in (5, -2, 0, 10)] == [5, 3, 3, 13]


def test_counter_increment_with_a_leading_plus(api, key):
    assert api.ok('lists/counters/add', query=f'key={key}&name=c&increment=%2B5')['value'] == 5


@pytest.mark.parametrize('inc', ['1.5', '0.1', '1e3', '--1', '5-'])
def test_counter_increment_must_be_a_whole_number(api, key, inc):
    r = api.get('lists/counters/add', {'key': key, 'increment': inc})
    assert r.status == 400, r.describe()


@pytest.mark.parametrize('inc', [10 ** 15, -10 ** 15])
def test_counter_increment_at_the_limit(api, key, inc):
    assert add(api, key, name='big', increment=inc)['value'] == inc


@pytest.mark.parametrize('inc', [10 ** 15 + 1, -10 ** 15 - 1])
def test_counter_increment_beyond_the_limit_is_400(api, key, inc):
    r = api.get('lists/counters/add', {'key': key, 'name': 'big', 'increment': inc})
    assert r.status == 400, r.describe()


@pytest.mark.parametrize('name', ['a', 'n' * 64, 'a.b_c-d', 'ABC123'])
def test_counter_name_inside_the_rules(api, key, name):
    assert add(api, key, name=name)['name'] == name


@pytest.mark.parametrize('name', ['n' * 65, 'a b', 'a/b', 'a:b', 'a@b', 'é'])
def test_counter_name_outside_the_rules_is_400(api, key, name):
    r = api.get('lists/counters/add', {'key': key, 'name': name})
    assert r.status == 400, r.describe()


def test_counter_never_used_is_zero_not_404(api, key):
    b = api.ok('lists/counters/get', {'key': key, 'name': 'orders'})
    assert b['value'] == 0 and b['exists'] is False and b['updatedTime'] is None


def test_counter_get_after_add(api, key):
    add(api, key, name='orders', increment=4)
    b = api.ok('lists/counters/get', {'key': key, 'name': 'orders'})
    assert b['value'] == 4 and b['exists'] is True


def test_counters_are_separate_per_name_and_key(api, newkey):
    a, b = newkey(), newkey()
    add(api, a, name='x', increment=1)
    add(api, a, name='y', increment=2)
    add(api, b, name='x', increment=3)
    assert api.ok('lists/counters/get', {'key': a, 'name': 'x'})['value'] == 1
    assert api.ok('lists/counters/get', {'key': a, 'name': 'y'})['value'] == 2
    assert api.ok('lists/counters/get', {'key': b, 'name': 'x'})['value'] == 3


@pytest.mark.concurrency
def test_parallel_counter_adds_are_atomic(api, key):
    n = 40
    with ThreadPoolExecutor(8) as ex:
        values = list(ex.map(lambda _: add(api, key, name='hits')['value'], range(n)))
    assert sorted(values) == list(range(1, n + 1))
    assert api.ok('lists/counters/get', {'key': key, 'name': 'hits'})['value'] == n


# ================================================================ cleanup register
def cpush(api, key, value, **kw):
    return api.ok('lists/cleanup/push', {'key': key, 'value': value, **kw})


def test_cleanup_push_registers_an_item(api, key):
    b = cpush(api, key, 'ORD-10021', note='order')
    assert b['index'] == 1 and b['value'] == 'ORD-10021' and b['note'] == 'order'
    assert b['registered'] is True and abs(b['savedTime'] - time.time()) < NOW_SLACK


def test_cleanup_note_is_null_when_omitted(api, key):
    assert cpush(api, key, 'X')['note'] is None


def test_cleanup_value_must_not_be_empty(api, key):
    r = api.get('lists/cleanup/push', query=f'key={key}&value=')
    assert r.status == 400, r.describe()


def test_cleanup_value_of_1024_characters_is_allowed(api, key):
    assert cpush(api, key, 'v' * 1024)['value'] == 'v' * 1024


def test_cleanup_value_over_1024_characters_is_400(api, key):
    r = api.get('lists/cleanup/push', {'key': key, 'value': 'v' * 1025})
    assert r.status == 400, r.describe()


def test_cleanup_the_same_value_twice_is_two_entries(api, key):
    assert [cpush(api, key, 'ORD-1')['index'] for _ in range(2)] == [1, 2]
    assert api.ok('lists/cleanup/list', {'key': key})['saved'] == 2


def test_cleanup_pop_hands_out_oldest_first_and_marks_removed(api, key):
    for v in ('A', 'B', 'C'):
        cpush(api, key, v)
    got = [api.ok('lists/cleanup/pop', {'key': key}) for _ in range(3)]
    assert [g['value'] for g in got] == ['A', 'B', 'C'] and [g['index'] for g in got] == [1, 2, 3]
    assert all(g['exhausted'] is False and g['removedTime'] for g in got)
    end = api.ok('lists/cleanup/pop', {'key': key})
    assert end['exhausted'] is True and end['value'] is None and end['index'] is None and end.get('message')


def test_cleanup_list_counts_and_filters(api, key):
    for v in ('ORD-1', 'ORD-2', 'ORD-3', 'cust/42?x=1&y=2'):
        cpush(api, key, v)
    api.ok('lists/cleanup/pop', {'key': key})
    allb = api.ok('lists/cleanup/list', {'key': key})
    assert (allb['saved'], allb['removed'], allb['pending'], allb['nextPop']) == (4, 1, 3, 2)
    assert allb['filter'] == 'all' and allb['returned'] == 4
    pend = api.ok('lists/cleanup/list', {'key': key, 'status': 'pending'})
    assert pend['filter'] == 'pending' and pend['returned'] == 3
    assert all(r['removedTime'] is None for r in pend['records'])
    assert pend['records'][-1]['value'] == 'cust/42?x=1&y=2'
    rem = api.ok('lists/cleanup/list', {'key': key, 'status': 'removed'})
    assert rem['returned'] == 1 and rem['records'][0]['value'] == 'ORD-1' and rem['records'][0]['removedTime']


@pytest.mark.concurrency
def test_parallel_cleanup_pops_hand_each_item_out_once(api, key):
    n = 20
    for i in range(n):
        cpush(api, key, f'item-{i}')
    with ThreadPoolExecutor(8) as ex:
        got = list(ex.map(lambda _: api.ok('lists/cleanup/pop', {'key': key}), range(n + 3)))
    values = [g['value'] for g in got if not g['exhausted']]
    assert sorted(values) == sorted(f'item-{i}' for i in range(n))
    assert sum(g['exhausted'] for g in got) == 3


# ================================================================ import
def imp(api, key, body, fmt='csv', ctype=None, expect=200, **kw):
    if isinstance(body, str):
        body = body.encode('utf-8')
    ctype = ctype or ('text/csv' if fmt == 'csv' else 'application/json')
    r = api.post('lists/import', {'key': key, 'format': fmt, **kw}, data=body, headers={'Content-Type': ctype})
    assert r.status == expect, r.describe()
    return r.json


def records(api, key):
    return [{k: v for k, v in r.items() if k not in ('key', 'index', 'createdTime')}
            for r in listing(api, key)['records']]


def test_import_csv(api, key):
    b = imp(api, key, 'email,name,tier\nann@example.com,Ann Lee,gold\nbob@example.com,"Ng, Bob",silver\n')
    assert b['state'] == 'done' and b['source'] == 'body' and b['loaded'] == 2 and b['total'] == 2
    assert b['columns'] == ['email', 'name', 'tier'] and b['delimiter'] == ','
    assert b['replaced'] is None and b['firstIndex'] == 1 and b['lastIndex'] == 2
    assert b['sample']['email'] == 'ann@example.com' and b['sample']['index'] == 1
    assert set(b['next']) >= {'pop', 'random', 'reset', 'list', 'reload'}
    assert records(api, key)[1] == {'email': 'bob@example.com', 'name': 'Ng, Bob', 'tier': 'silver'}


def test_import_csv_quotes_doubled_quotes_and_crlf(api, key):
    imp(api, key, 'a,b\r\n"x, y","say ""hi"""\r\n"line1\nline2",z\r\n')
    assert records(api, key) == [{'a': 'x, y', 'b': 'say "hi"'}, {'a': 'line1\nline2', 'b': 'z'}]


def test_import_csv_values_stay_strings(api, key):
    imp(api, key, 'code,n\n0800,1.50\n')
    assert records(api, key) == [{'code': '0800', 'n': '1.50'}]


@pytest.mark.parametrize('name,char', [('semicolon', ';'), ('tab', '\t'), ('pipe', '|')])
def test_import_csv_detects_the_delimiter(api, key, name, char):
    b = imp(api, key, f'a{char}b\n1{char}2\n')
    assert b['delimiter'] in (char, name) and b['warnings'], b      # tab is reported as 'tab'
    assert records(api, key) == [{'a': '1', 'b': '2'}]


@pytest.mark.parametrize('name,char', [('semicolon', ';'), ('tab', '\t'), ('pipe', '|'), ('comma', ',')])
def test_import_csv_takes_the_delimiter_by_name(api, key, name, char):
    b = imp(api, key, f'a{char}b\n1{char}2\n', delimiter=name)
    assert b['delimiter'] in (char, name)
    assert records(api, key) == [{'a': '1', 'b': '2'}]


def test_import_csv_renames_reserved_headers(api, key):
    b = imp(api, key, 'key,index,createdTime,x\n1,2,3,4\n')
    assert b['warnings']
    assert records(api, key) == [{'key_2': '1', 'index_2': '2', 'createdTime_2': '3', 'x': '4'}]


def test_import_csv_with_only_a_header_is_422_and_leaves_the_key_alone(api, key):
    push(api, key, kept='yes')
    b = imp(api, key, 'a,b\n', expect=422)
    assert b['state'] == 'failed' and b.get('error')
    assert records(api, key) == [{'kept': 'yes'}]


def test_import_csv_single_column_warns_about_the_delimiter(api, key):
    b = imp(api, key, 'a\n1\n2\n')
    assert b['loaded'] == 2 and any('delimiter' in w for w in b['warnings']), b['warnings']


@pytest.mark.parametrize('ctype', ['text/csv', 'text/csv; charset=windows-1252', 'application/octet-stream'])
def test_import_csv_reads_windows_1252(api, key, ctype):
    # README "Known limitations": verify that a Windows-1252 CSV POSTed as
    # text/csv; charset=windows-1252 still imports correctly through the gateway.
    imp(api, key, 'name,city\nRen\xe9e,Cura\xe7ao\n'.encode('cp1252'), ctype=ctype)
    assert records(api, key) == [{'name': 'Renée', 'city': 'Curaçao'}]


def test_import_csv_reads_utf8(api, key):
    imp(api, key, 'name\nZoë Ångström 日本\n')
    assert records(api, key) == [{'name': 'Zoë Ångström 日本'}]


def test_import_json_array_keeps_types_and_nesting(api, key):
    imp(api, key, '[{"id": 1, "ok": true, "tags": ["a", "b"], "addr": {"city": "Torquay"}}, {"id": 2, "ok": false}]',
        fmt='json')
    assert records(api, key) == [{'id': 1, 'ok': True, 'tags': ['a', 'b'], 'addr': {'city': 'Torquay'}},
                                 {'id': 2, 'ok': False}]


def test_import_json_object_with_one_array_loads_the_array(api, key):
    b = imp(api, key, '{"meta": {"v": 1}, "rows": [{"a": "1"}, {"a": "2"}]}', fmt='json')
    assert b['loaded'] == 2 and b['warnings']
    assert records(api, key) == [{'a': '1'}, {'a': '2'}]


def test_import_json_lines_skips_a_bad_line_and_loads_the_rest(api, key):
    b = imp(api, key, '{"a": "1"}\n{"a": oops}\n{"a": "3"}\n', fmt='json')
    assert b['loaded'] == 2 and b['skippedCount'] == 1 and b['skipped']
    assert records(api, key) == [{'a': '1'}, {'a': '3'}]


def test_import_json_single_object_is_one_record_with_a_warning(api, key):
    b = imp(api, key, '{"a": "1", "b": "2"}', fmt='json')
    assert b['loaded'] == 1 and b['warnings']
    assert records(api, key) == [{'a': '1', 'b': '2'}]


def test_import_json_big_integers_are_kept_exactly_as_strings(api, key):
    b = imp(api, key, '[{"id": 12345678901234567890}]', fmt='json')
    assert b['warnings']
    assert records(api, key) == [{'id': '12345678901234567890'}]


def test_import_json_array_of_scalars(api, key):
    imp(api, key, '[1, "two", null]', fmt='json')
    assert records(api, key) == [{'value': 1}, {'value': 'two'}, {'value': None}]


def test_import_invalid_json_is_422(api, key):
    b = imp(api, key, '[{"a": 1}, ', fmt='json', expect=422)
    assert b['state'] == 'failed'


def test_import_replaces_what_the_key_held(api, key):
    push(api, key, old='1')
    push(api, key, old='2')
    b = imp(api, key, 'new\na\nb\nc\n')
    assert b['replaced']['count'] == 2
    assert records(api, key) == [{'new': 'a'}, {'new': 'b'}, {'new': 'c'}]


def test_import_starts_the_pointer_at_record_one(api, key):
    push(api, key, n='1')
    push(api, key, n='2')
    api.ok('lists/pop', {'key': key})
    imp(api, key, 'n\na\nb\n')
    assert api.ok('lists/pop', {'key': key})['index'] == 1


def test_list_shows_the_import_ref(api, key):
    ref = imp(api, key, 'a\n1\n')['ref']
    assert listing(api, key)['importRef'] == ref


def test_import_wait_0_is_202_queued_then_status_reports_done(api, key):
    b = imp(api, key, 'a\n1\n2\n', expect=202, wait=0)
    assert b['state'] == 'queued'
    deadline = time.time() + 30
    while True:
        s = api.get('lists/import/status', {'key': key, 'ref': b['ref']})
        if s.status == 200 or time.time() > deadline:
            break
        assert s.status == 202 and s.json['state'] in ('queued', 'running'), s.describe()
        time.sleep(0.5)
    assert s.status == 200 and s.json['state'] == 'done' and s.json['loaded'] == 2, s.describe()


def test_import_reload_by_ref(api, key):
    ref = imp(api, key, 'a\n1\n2\n')['ref']
    api.ok('lists/clear', {'key': key})
    r = api.ok('lists/import', {'key': key, 'format': 'csv', 'ref': ref})
    assert r['source'] == 'reload' and r['loaded'] == 2
    assert len(records(api, key)) == 2


def test_import_ref_belongs_to_one_key(api, newkey):
    a, b = newkey(), newkey()
    ref = imp(api, a, 'x\n1\n')['ref']
    r = api.get('lists/import', {'key': b, 'format': 'csv', 'ref': ref})
    assert r.status == 404, r.describe()


def test_import_ref_belongs_to_one_format(api, key):
    ref = imp(api, key, 'x\n1\n')['ref']
    r = api.get('lists/import', {'key': key, 'format': 'json', 'ref': ref})
    assert r.status == 404, r.describe()


@pytest.mark.parametrize('ref', ['nonsense', '2026-pnnwps', '20261010T212514Z', '../../etc'])
def test_import_malformed_ref_is_400_with_a_hint(api, key, ref):
    r = api.get('lists/import', {'key': key, 'format': 'csv', 'ref': ref})
    assert r.status == 400 and r.json.get('hint'), r.describe()


def test_import_status_without_ref_lists_recent_imports(api, key):
    ref = imp(api, key, 'a\n1\n')['ref']
    b = api.ok('lists/import/status', {'key': key})
    assert ref in [x['ref'] for x in b['recent']]


def test_import_status_of_a_key_with_no_imports_is_404(api, key):
    r = api.get('lists/import/status', {'key': key})
    assert r.status == 404, r.describe()


# ================================================================ upload
@pytest.mark.parametrize('fmt', ['csv', 'json'])
def test_upload_page_is_html(api, fmt):
    r = api.get('lists/upload', {'format': fmt})
    assert r.status == 200 and r.headers['Content-Type'].startswith('text/html')


def test_upload_url_returns_a_presigned_post(api, key):
    b = api.ok('lists/upload/url', {'key': key, 'format': 'csv', 'size': 52428800})
    assert b['method'] == 'POST' and b['url'].startswith('http') and b['maxKb'] == 51200
    assert b['expiresInSeconds'] == 900 and b['ref'] in b['next'] and 'policy' in b['fields']


@pytest.mark.parametrize('size', ['52428801', '10MB', '1.5'])
def test_upload_url_size_outside_the_rules_is_400(api, key, size):
    r = api.get('lists/upload/url', {'key': key, 'format': 'csv', 'size': size})
    assert r.status == 400, r.describe()


def test_upload_then_import_end_to_end(api, key):
    import requests
    u = api.ok('lists/upload/url', {'key': key, 'format': 'csv'})
    s3 = requests.post(u['url'], data=u['fields'], files={'file': ('d.csv', b'a,b\n1,2\n3,4\n', 'text/csv')},
                       timeout=60)
    assert s3.status_code == 201, s3.text[:400]
    st = api.ok('lists/import/status', {'key': key, 'ref': u['ref']})
    assert st['state'] == 'uploaded' and st.get('next')
    b = api.call('GET', u['next'])
    assert b.status == 200 and b.json['source'] == 'upload' and b.json['loaded'] == 2, b.describe()
    assert records(api, key) == [{'a': '1', 'b': '2'}, {'a': '3', 'b': '4'}]
