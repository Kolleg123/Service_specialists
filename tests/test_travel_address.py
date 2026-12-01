import json
from io import BytesIO
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from app import create_app
from backend.bookings import travel_address
from tests.test_app import client, post


ADDRESS = 'Россия, Киров, улица Ленина, 10'
POINT = [58.6, 49.7]


@pytest.fixture
def app(tmp_path):
    return create_app({'TESTING': True, 'DEMO_MODE': True, 'DEMO_DATABASE': str(tmp_path / 'maps.sqlite'),
                       'SECRET_KEY': 'map-tests', 'YANDEX_MAPS_JS_KEY': 'frontend-key',
                       'YANDEX_GEOCODER_KEY': 'server-only-key'})


def provider_response(precision='exact', kind='house', house=True):
    return {
        'response': {'GeoObjectCollection': {'featureMember': [{'GeoObject': {
            'Point': {'pos': '49.7 58.6'},
            'metaDataProperty': {'GeocoderMetaData': {
                'text': ADDRESS, 'precision': precision, 'kind': kind,
                'Address': {'Components': [{'kind': 'house', 'name': '10'}] if house else []},
            }},
        }}]}}
    }


def bookable_slot(browser):
    return browser.get('/api/slots/1?service_id=1').json['slots'][0]['id']


def test_server_verifies_and_saves_address_for_both_participants(app, monkeypatch):
    queries = []

    def fixture(url, timeout):
        parts = urlsplit(url)
        assert parts.hostname == 'geocode-maps.yandex.ru'
        queries.append(parse_qs(parts.query))
        return BytesIO(json.dumps(provider_response()).encode())

    monkeypatch.setattr(travel_address, 'urlopen', fixture)
    visitor, customer, master = app.test_client(), client(app), client(app, 'master')
    session = visitor.get('/api/session').json
    assert session['yandex_maps_key'] == 'frontend-key' and 'server-only-key' not in str(session)
    result = post(visitor, '/booking-address', {'query': 'Ленина, 10', 'near': POINT})
    assert result.status_code == 200 and result.json['coordinates'] == POINT
    assert queries[0]['geocode'] == ['Ленина, 10'] and queries[0]['rspn'] == ['0']
    reverse = post(visitor, '/booking-address', {'coordinates': POINT})
    assert reverse.json['address'] == ADDRESS
    assert queries[1]['geocode'] == ['49.7000000,58.6000000'] and queries[1]['kind'] == ['house']
    assert queries[1]['sco'] == ['longlat']
    payload = {'slot_id': bookable_slot(customer), 'address': ADDRESS}
    assert post(customer, '/bookings', payload).status_code == 400
    assert post(customer, '/bookings', {**payload, 'address_token': 'forged'}).status_code == 400
    assert post(customer, '/bookings', {**payload, 'address': ADDRESS + '0',
                                        'address_token': result.json['token']}).status_code == 400
    booked = post(customer, '/bookings', {**payload, 'address_token': result.json['token']})
    assert booked.status_code == 201
    for participant in (customer, master):
        row = next(item for item in participant.get('/api/dashboard').json['bookings'] if item['id'] == booked.json['id'])
        assert (row['address'], row['address_source']) == (ADDRESS, 'geocoded')


@pytest.mark.parametrize('reply', [provider_response('near'), provider_response(kind='street'),
                                   provider_response(house=False),
                                   {'response': {'GeoObjectCollection': {'featureMember': []}}}])
def test_inexact_addresses_do_not_enable_fallback(app, monkeypatch, reply):
    monkeypatch.setattr(travel_address, 'urlopen', lambda *args, **kwargs: BytesIO(json.dumps(reply).encode()))
    response = post(client(app), '/booking-address', {'query': 'Ленина, 10'})
    assert response.status_code == 400
    assert 'точный адрес' in response.json['error']
    assert 'token' not in response.json


@pytest.mark.parametrize('browser_failure', [False, True])
def test_maps_failure_allows_explicit_manual_address(app, monkeypatch, browser_failure):
    def offline(*args, **kwargs):
        raise TimeoutError

    monkeypatch.setattr(travel_address, 'urlopen', offline)
    customer = client(app)
    request = {'map_load_failed': True} if browser_failure else {'query': 'Ленина, 10'}
    fallback = post(customer, '/booking-address', request).json
    assert fallback['available'] is False
    payload = {'slot_id': bookable_slot(customer), 'address_token': fallback['token']}
    for address in ('', '00000000', 'Ленина', 'Киров <script>'):
        assert post(customer, '/bookings', {**payload, 'address': address}).status_code == 400
    booking = post(customer, '/bookings', {**payload, 'address': ADDRESS})
    assert booking.status_code == 201
    row = next(item for item in customer.get('/api/dashboard').json['bookings'] if item['id'] == booking.json['id'])
    assert row['address_source'] == 'manual'


def test_locality_centers_map_but_cannot_be_booked(app, monkeypatch):
    queries = []
    city = provider_response(kind='locality', house=False)
    item = city['response']['GeoObjectCollection']['featureMember'][0]['GeoObject']
    item['name'] = 'Казань'
    item['Point']['pos'] = '49.12 55.79'
    item['metaDataProperty']['GeocoderMetaData']['text'] = 'Россия, Республика Татарстан, Казань'

    def fixture(url, timeout):
        query = parse_qs(urlsplit(url).query)
        queries.append(query)
        reply = city if query['geocode'] == ['Казань'] else provider_response()
        return BytesIO(json.dumps(reply).encode())

    monkeypatch.setattr(travel_address, 'urlopen', fixture)
    visitor = app.test_client()
    result = post(visitor, '/booking-address', {'query': 'Казань'}).json
    assert result == {'available': True, 'kind': 'locality', 'locality': 'Казань', 'coordinates': [55.79, 49.12]}
    assert 'll' not in queries[0]
    house = post(visitor, '/booking-address', {'query': 'улица Баумана, 10', 'near': result['coordinates']})
    assert house.json['token']
    assert queries[1]['ll'] == ['49.12,55.79']
    assert queries[1]['rspn'] == ['0']


def test_reverse_house_can_lack_textual_precision(app, monkeypatch):
    reply = provider_response()
    item = reply['response']['GeoObjectCollection']['featureMember'][0]['GeoObject']
    del item['metaDataProperty']['GeocoderMetaData']['precision']
    monkeypatch.setattr(travel_address, 'urlopen', lambda *args, **kwargs: BytesIO(json.dumps(reply).encode()))
    visitor = app.test_client()
    assert post(visitor, '/booking-address', {'coordinates': POINT}).json['address'] == ADDRESS
    assert post(visitor, '/booking-address', {'query': ADDRESS}).status_code == 400
    assert post(visitor, '/booking-address', {'coordinates': [58.61, 49.7]}).status_code == 400


@pytest.mark.parametrize(('status', 'fallback'), [(400, False), (403, True), (429, True), (503, True)])
def test_geocoder_status_explains_fallback_without_leaking_keys(app, monkeypatch, caplog, status, fallback):
    def rejected(url, timeout):
        raise HTTPError(url, status, 'provider error', {}, None)

    monkeypatch.setattr(travel_address, 'urlopen', rejected)
    response = post(app.test_client(), '/booking-address', {'coordinates': POINT})
    assert response.status_code == (200 if fallback else 400)
    if fallback:
        assert response.json['available'] is False
        assert response.json['reason'] and response.json['token']
    assert f'HTTP {status}' in caplog.text
    assert 'server-only-key' not in caplog.text + response.get_data(as_text=True)
