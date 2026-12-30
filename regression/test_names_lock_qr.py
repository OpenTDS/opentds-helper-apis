# SPDX-License-Identifier: MIT
# Copyright (c) 2026 Test Data Services Pty. Ltd.
"""names, lock and qr: what each answers, from llms.txt sections 3.2, 3.3 and 3.6.

Generic rules for every endpoint (missing parameters, keys, case, methods) are in test_spec_rules.py.
"""
import base64
import time
import unicodedata
import uuid

import pytest

PERSONA = ('FirstName', 'MiddleName', 'LastName', 'FullName')


# ================================================================ names
@pytest.fixture(scope='module')
def regions(api):
    return api.ok('names/regions')


def test_regions_lists_every_region_once_with_its_counts(regions):
    codes = [r['region'] for r in regions['regions']]
    assert regions['count'] == len(codes) == len(set(codes)) > 0
    for r in regions['regions']:
        assert r['regionName'] and r['region'] == r['region'].upper()
        assert min(r['femaleFirstNames'], r['maleFirstNames'], r['lastNames']) > 0
        assert isinstance(r['familyNameFirst'], bool) and isinstance(r['genderedSurnames'], bool)


def test_get_returns_a_female_and_a_male_persona_for_the_region(api):
    p = api.ok('names/get', {'region': 'AU'})
    assert p['region'] == 'AU' and p['regionName']
    for sex in ('female', 'male'):
        assert all(p[sex + f] for f in ('FirstName', 'LastName', 'FullName'))
        assert p[sex + 'FirstName'] in p[sex + 'FullName'] and p[sex + 'LastName'] in p[sex + 'FullName']


def test_region_is_case_insensitive(api):
    assert api.ok('names/get', {'region': 'nz'})['region'] == 'NZ'


def test_any_region_draws_from_the_listed_regions(api, regions):
    codes = {r['region'] for r in regions['regions']}
    assert {api.ok('names/get', {'region': 'ANY'})['region'] for _ in range(5)} <= codes


def test_the_two_personas_share_a_surname(api):
    p = api.ok('names/get', {'region': 'GB', 'seed': 'rg-surname'})
    assert p['femaleLastName'] == p['maleLastName']


def test_a_gendered_surname_differs_only_in_its_ending(api):
    p = api.ok('names/get', {'region': 'PL', 'seed': 12})
    assert p['genderedSurname'] is True
    f, m = p['femaleLastName'], p['maleLastName']
    assert f != m and f[:-2] == m[:-2], (f, m)


def test_family_name_first_regions_put_the_surname_first(api, regions):
    first = [r['region'] for r in regions['regions'] if r['familyNameFirst']]
    if not first:
        pytest.skip('no region puts the family name first')
    p = api.ok('names/get', {'region': first[0], 'seed': 'rg-order'})
    assert p['familyNameFirst'] is True
    assert p['femaleFullName'].startswith(p['femaleLastName'])


def test_the_same_seed_gives_the_same_persona(api):
    a = api.ok('names/get', {'region': 'US', 'seed': 'rg-repeat'})
    b = api.ok('names/get', {'region': 'US', 'seed': 'rg-repeat'})
    assert a == b


def test_without_a_seed_personas_vary(api):
    got = {api.ok('names/get', {'region': 'US'})['femaleFullName'] for _ in range(6)}
    assert len(got) > 1


def test_ascii_copies_are_plain_ascii_versions_of_the_names(api):
    for seed in range(40):
        p = api.ok('names/get', {'region': 'PL', 'seed': seed})
        if p['hasDiacritics']:
            break
    else:
        pytest.skip('no persona with diacritics in 40 seeds')
    changed = 0
    for sex in ('female', 'male'):
        for f in PERSONA:
            name, plain = p[sex + f], p['ascii'][sex + f]
            assert plain.isascii(), plain
            if name.isascii():
                assert plain == name
            else:
                changed += 1
                assert unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().replace(' ', '')[:1] \
                    == plain[:1]
    assert changed


def test_notregion_never_draws_the_excluded_regions(api):
    for _ in range(8):
        assert api.ok('names/get', {'notregion': 'AU,NZ,GB,US'})['region'] not in ('AU', 'NZ', 'GB', 'US')


def test_an_unknown_region_is_a_404_listing_the_valid_ones(api, regions):
    r = api.get('names/get', {'region': 'ZZ'})
    assert r.status == 404, r.describe()
    assert {x['region'] for x in regions['regions']} <= set(r.json['allowed'])


def test_region_and_notregion_together_is_a_400(api):
    assert api.get('names/get', {'region': 'AU', 'notregion': 'NZ'}).status == 400


# ================================================================ lock
@pytest.fixture
def lock(api, newkey):
    """lock(name=None, **params) -> acquire; every lock it took is released afterwards."""
    refs = []

    def take(name=None, **params):
        body = api.ok('lock/acquire', {'key': name or newkey(), **params})
        if body.get('ref'):
            refs.append(body['ref'])
        return body
    yield take
    for ref in refs:
        api.call('GET', 'lock/release', {'ref': ref}, contract=False)


def test_acquire_a_free_lock(lock, key):
    b = lock(key)
    assert b['locked'] is True and b['key'] == key and b['ref'] and b['maxSeconds'] == 60


def test_a_held_lock_is_refused_without_error(lock, key):
    lock(key)
    b = lock(key, wait=0)
    assert b['locked'] is False and b['ref'] is None
    assert 0 < b['freeInSeconds'] <= 60


def test_release_by_ref_frees_the_lock(api, lock, key):
    ref = lock(key)['ref']
    r = api.ok('lock/release', {'ref': ref})
    assert r['released'] is True and r['key'] == key and r['ref'] == ref and r['heldSeconds'] >= 0
    assert lock(key, wait=0)['locked'] is True


def test_releasing_twice_says_why_it_did_nothing(api, lock, key):
    ref = lock(key)['ref']
    api.ok('lock/release', {'ref': ref})
    again = api.ok('lock/release', {'ref': ref})
    assert again['released'] is False and again['reason']


def test_an_old_ref_cannot_release_the_next_holder(api, lock, key):
    first = lock(key)['ref']
    api.ok('lock/release', {'ref': first})
    second = lock(key)['ref']
    assert second != first
    assert api.ok('lock/release', {'ref': first})['released'] is False
    assert lock(key, wait=0)['locked'] is False          # the second holder still has it
    assert api.ok('lock/release', {'ref': second})['released'] is True


@pytest.mark.slow
def test_wait_takes_the_lock_once_it_is_released(api, lock, key):
    import threading
    ref = lock(key)['ref']
    threading.Timer(2, lambda: api.call('GET', 'lock/release', {'ref': ref}, contract=False)).start()
    t0 = time.monotonic()
    b = lock(key, wait=10)
    assert b['locked'] is True and 1 <= time.monotonic() - t0 < 10


@pytest.mark.slow
def test_wait_ends_with_locked_false_when_the_lock_stays_held(lock, key):
    lock(key)
    t0 = time.monotonic()
    b = lock(key, wait=2)
    assert b['locked'] is False and time.monotonic() - t0 >= 1.5


def test_wait_above_20_is_treated_as_20(lock, key):
    assert lock(key, wait=21)['locked'] is True          # free: taken at once, not refused


def test_locks_are_separate_by_key(lock, newkey):
    assert lock(newkey())['locked'] and lock(newkey())['locked']


# ================================================================ qr
def png_size(data):
    assert data[:8] == b'\x89PNG\r\n\x1a\n'
    return int.from_bytes(data[16:20], 'big'), int.from_bytes(data[20:24], 'big')


def test_json_form_carries_a_png_and_its_data_uri(api):
    b = api.ok('qr/get', {'text': 'hello world'})
    png = base64.b64decode(b['png'])
    assert b['dataUri'] == 'data:image/png;base64,' + b['png']
    assert b['text'] == 'hello world' and b['bytes'] == 11 and b['ecc'] == 'M'
    assert b['scale'] == 8 and b['border'] == 4
    assert b['modules'] == 17 + 4 * b['version']
    assert b['pixels'] == (b['modules'] + 2 * b['border']) * b['scale']
    assert png_size(png) == (b['pixels'], b['pixels'])


def test_text64_encodes_the_same_payload_as_text(api):
    url = 'https://example.com/join?code=1234&x=a+b#top'
    a = api.ok('qr/get', {'text': url})
    b = api.ok('qr/get', {'text64': base64.urlsafe_b64encode(url.encode()).decode().rstrip('=')})
    assert a['png'] == b['png'] and b['text'] == url


def test_scale_and_border_set_the_size(api):
    b = api.ok('qr/get', {'text': 'x', 'scale': 2, 'border': 0})
    assert b['pixels'] == b['modules'] * 2


def test_version_is_a_minimum(api):
    assert api.ok('qr/get', {'text': 'x', 'version': 5})['version'] == 5
    assert api.ok('qr/get', {'text': 'x' * 200, 'version': 1})['version'] > 1


def test_a_higher_ecc_needs_a_larger_code(api):
    text = 'error correction ' * 4
    low, high = (api.ok('qr/get', {'text': text, 'ecc': e})['version'] for e in ('L', 'H'))
    assert high > low


def test_svg_format_is_an_svg_image(api):
    r = api.get('qr/get', {'text': 'hello', 'format': 'svg'})
    assert r.status == 200 and r.headers['Content-Type'].startswith('image/svg+xml')
    assert '<svg' in r.text and '</svg>' in r.text


def test_html_format_is_a_page_showing_it(api):
    r = api.get('qr/get', {'text': 'hello', 'format': 'html'})
    assert r.status == 200 and r.headers['Content-Type'].startswith('text/html')
    assert '<img' in r.text or '<svg' in r.text


def test_the_same_request_gives_the_same_image(api):
    text = 'rg-' + uuid.uuid4().hex
    assert api.ok('qr/get', {'text': text})['png'] == api.ok('qr/get', {'text': text})['png']


def test_text_and_text64_together_is_a_400(api):
    assert api.get('qr/get', {'text': 'a', 'text64': 'YQ'}).status == 400


def test_scale_above_40_is_treated_as_40(api):
    assert api.ok('qr/get', {'text': 'a', 'scale': 41})['scale'] == 40
