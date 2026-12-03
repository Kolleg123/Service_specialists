from datetime import timedelta
import sqlite3

import pytest

from app import now
from tests.test_app import app, client, post
from tests.test_service_moderation import decision


SERVICE = {'title': 'Тест условий визита', 'category_id': 'plumbing', 'mode': 'У специалиста',
           'price': 500, 'duration': 60, 'service_address': 'Киров, ул. Тестовая, 15',
           'contact_phone': '+78332250000', 'contact_instructions': 'Позвонить перед визитом'}


def publish(master, admin, **changes):
    response = post(master, '/master/services', {**SERVICE, **changes})
    assert response.status_code == 201
    ident = response.json['id']
    assert post(admin, decision(ident), {'status': 'approved'}).status_code == 200
    return ident


def bookings(browser):
    response = browser.get('/api/dashboard')
    assert response.status_code == 200
    return response.json['bookings']


def test_booking_order_and_private_snapshot(app):
    master, admin, customer, stranger, stranger_master = (
        client(app, role) for role in ('master', 'admin', 'client', 'ivan', 'teacher')
    )
    ident = publish(master, admin)
    for endpoint in ('/api/catalog', f'/api/services/{ident}'):
        response = app.test_client().get(endpoint)
        assert response.status_code == 200
        assert SERVICE['service_address'] in str(response.json)
        assert SERVICE['contact_phone'] not in str(response.json)
        assert SERVICE['contact_instructions'] not in str(response.json)

    starts_at = (now() + timedelta(days=20)).replace(hour=10, minute=0)
    for start in (starts_at, starts_at - timedelta(days=1)):
        assert post(master, '/master/slots', {'service_id': ident, 'starts_at': start.isoformat(timespec='minutes')}).status_code == 201
    earlier, later = customer.get(f'/api/slots/1?service_id={ident}').json['slots']
    assert earlier['service_address'] == SERVICE['service_address']
    assert 'contact_phone' not in earlier and 'contact_instructions' not in earlier

    response = post(customer, '/bookings', {'slot_id': later['id']})
    assert response.status_code == 201
    older_id = response.json['id']
    with sqlite3.connect(app.config['DATABASE']) as connection:
        connection.execute("UPDATE bookings SET created_at='2001-01-01' WHERE id=?", (older_id,))
    response = post(customer, '/bookings', {'slot_id': earlier['id'], 'address': 'Чужой адрес'})
    assert response.status_code == 201
    new_id = response.json['id']
    for participant in (customer, master):
        row = bookings(participant)[0]
        assert row['id'] == new_id
        for field in ('service_address', 'mode', 'contact_phone', 'contact_instructions'):
            assert row[field] == SERVICE[field]
        assert not row['address']
    for outsider in (stranger, stranger_master):
        assert all(row['id'] not in (older_id, new_id) for row in bookings(outsider))
    admin_row = next(row for row in bookings(admin) if row['id'] == new_id)
    assert all(field not in admin_row for field in ('address', 'note', 'contact_phone',
                                                     'contact_instructions', 'service_details'))

    edit = {**SERVICE, 'mode': 'Онлайн', 'contact_instructions': 'Ссылка для подключения'}
    assert post(master, f'/master/services/{ident}/edit', edit).status_code == 200
    assert customer.get(f'/api/services/{ident}').json['service']['service_address'] == SERVICE['service_address']
    application = admin.get('/api/admin/service-applications').json['applications'][0]
    assert post(admin, decision(ident), {'status': 'approved', 'revision': application['revision']}).status_code == 200
    public = customer.get(f'/api/services/{ident}').json['service']
    assert public['mode'] == 'Онлайн' and public['service_address'] is None
    assert bookings(customer)[0]['service_address'] == SERVICE['service_address']
    assert bookings(customer)[0]['contact_instructions'] == SERVICE['contact_instructions']

    # Same visit times and IDs, reversed creation dates prove the list is ordered by created_at.
    with sqlite3.connect(app.config['DATABASE']) as connection:
        connection.execute("UPDATE bookings SET created_at='2099-01-01' WHERE id=?", (older_id,))
    assert bookings(customer)[0]['id'] == older_id
    assert bookings(master)[0]['id'] == older_id


def test_travel_address_validation_and_visibility(app):
    master, admin, customer, stranger = (client(app, role) for role in ('master', 'admin', 'client', 'ivan'))
    ident = publish(master, admin, mode='Выезд')
    starts_at = (now() + timedelta(days=20)).replace(hour=10, minute=0).isoformat(timespec='minutes')
    assert post(master, '/master/slots', {'service_id': ident, 'starts_at': starts_at}).status_code == 201
    slot, = customer.get(f'/api/slots/1?service_id={ident}').json['slots']
    assert slot['service_address'] is None
    for invalid in (None, {}, 123456, '123', 'а' * 251):
        assert post(customer, '/bookings', {'slot_id': slot['id'], 'address': invalid}).status_code == 400
    address = 'Киров, ул. Тестовая, 42'
    assert post(customer, '/bookings', {'slot_id': slot['id'], 'address': address,
                                        'mode': 'У специалиста'}).status_code == 409
    response = post(customer, '/bookings', {'slot_id': slot['id'], 'address': address})
    assert response.status_code == 201
    ident = response.json['id']
    assert bookings(customer)[0]['address'] == address
    assert bookings(master)[0]['address'] == address
    assert address not in str(bookings(stranger))
    assert address not in str(bookings(admin))
    assert address not in str(stranger.get('/api/catalog').json)
    assert address not in str(stranger.get('/api/slots/1').json['slots'])


@pytest.mark.parametrize('changes', [
    {'service_address': ' '}, {'service_address': '<5'}, {'service_address': ['Киров']},
    {'contact_phone': 'Позвоните позже'}, {'contact_phone': '+123'}, {'contact_phone': 89000000000},
    {'contact_instructions': 'а' * 1001},
])
def test_service_fields_are_validated(app, changes):
    assert post(client(app, 'master'), '/master/services', {**SERVICE, **changes}).status_code == 400


@pytest.mark.parametrize('phone', ['8 (8332) 25-00-00', '8332250000', '+7 (833) 225-00-00'])
def test_new_service_phone_is_stored_internationally(app, phone):
    master = client(app, 'master')
    response = post(master, '/master/services', {**SERVICE, 'contact_phone': phone})
    assert response.status_code == 201
    service = next(item for item in master.get('/api/master').json['services'] if item['id'] == response.json['id'])
    assert service['contact_phone'] == '+78332250000'


def test_legacy_international_phone_can_be_kept_during_edit(app):
    master = client(app, 'master')
    service = master.get('/api/master').json['services'][0]
    response = post(master, f"/master/services/{service['id']}/edit",
                    {**service, 'title': 'Изменённая услуга'})
    assert response.status_code == 200
    updated = next(item for item in master.get('/api/master').json['services'] if item['id'] == service['id'])
    assert updated['draft']['contact_phone'] == service['contact_phone']


@pytest.mark.parametrize('phone', [None, '', '   ', '+7 (833) 225'])
def test_phone_required_for_create_and_edit(app, phone):
    master = client(app, 'master')
    payload = {key: value for key, value in SERVICE.items() if key != 'contact_phone'}
    if phone is not None:
        payload['contact_phone'] = phone
    for route in ('/master/services', '/master/services/1/edit'):
        response = post(master, route, payload)
        if route.endswith('/edit') and phone is None:
            assert response.status_code == 200  # Older callers may omit the unchanged override.
        else:
            assert response.status_code == 400
            assert 'телефон' in response.json['error']


def test_profile_phone_inheritance_and_moderation(app):
    master, admin, customer = (client(app, role) for role in ('master', 'admin', 'client'))
    first, changed, override = '+78332251111', '+78332252222', '+78332253333'
    route = '/api/master/profile'
    initial = master.get(route).json['profile']
    assert initial['booking_phone'] is None
    data = {key: value for key, value in initial.items() if key not in ('name', 'category_group_id')}
    data['category'] = initial['category_group_id']

    def profile_phone(phone):
        csrf = master.get('/api/session').json['csrf']
        return master.patch(route, json={**data, 'booking_phone': phone}, headers={'X-CSRF-Token': csrf})

    assert profile_phone(first).status_code == 200
    ident = publish(master, admin, contact_phone=None, contact_instructions=None)
    for offset in range(20, 25):
        start = (now() + timedelta(days=offset)).replace(hour=10, minute=0)
        result = post(master, '/master/slots', {'service_id': ident, 'starts_at': start.isoformat(timespec='minutes')})
        assert result.status_code == 201
    public_paths = ('/api/catalog', f'/api/services/{ident}', f'/api/slots/1?service_id={ident}')
    for path in public_paths:
        result = customer.get(path)
        assert result.status_code == 200
        assert 'booking_phone' not in str(result.json) and first not in str(result.json)
    slots = customer.get(public_paths[-1]).json['slots']
    assert len(slots) == 5 and all(slot['has_contact'] for slot in slots)

    def book(index, phone):
        response = post(customer, '/bookings', {'slot_id': slots[index]['id']})
        assert response.status_code == 201
        booking = next(row for row in bookings(customer) if row['id'] == response.json['id'])
        assert booking['contact_phone'] == phone
        return booking['id']

    def edit(phone):
        assert post(master, f'/master/services/{ident}/edit', {**SERVICE, 'contact_phone': phone}).status_code == 200
        return next(row for row in master.get('/api/master').json['services'] if row['id'] == ident)

    def approve(service):
        assert post(admin, decision(ident), {'status': 'approved', 'revision': service['revision']}).status_code == 200

    old_booking = book(0, first)
    assert profile_phone(changed).status_code == 200
    assert profile_phone('').status_code == 400
    draft = edit(override)
    assert draft['contact_phone'] is None and draft['draft']['contact_phone'] == override
    book(1, changed)
    approve(draft)
    book(2, override)
    draft = edit(None)
    assert draft['contact_phone'] == override and draft['draft']['contact_phone'] is None
    assert profile_phone('').status_code == 400
    book(3, override)
    approve(draft)
    book(4, changed)
    assert next(row for row in bookings(customer) if row['id'] == old_booking)['contact_phone'] == first
