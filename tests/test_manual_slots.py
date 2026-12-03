from datetime import timedelta
import sqlite3

from app import now
from tests.test_app import app, client, post


def test_reopen_preserves_slot_and_booking_history(app):
    master, customer = client(app, 'master'), client(app)
    path = '/api/slots/1?service_id=1'
    slot = customer.get(path).json['slots'][0]
    action = f"/master/slots/{slot['id']}"
    booking = post(customer, '/bookings', {'slot_id': slot['id'], 'address': 'Киров, Ленина 10'})
    assert booking.status_code == 201
    booking_id = booking.json['id']

    assert post(master, action + '/close', {}).status_code == 409
    assert post(customer, f'/bookings/{booking_id}/cancel', {}).status_code == 200
    assert post(master, action + '/close', {}).status_code == 200
    assert all(row['id'] != slot['id'] for row in customer.get(path).json['slots'])
    assert post(master, action + '/open', {}).status_code == 200
    assert post(master, action + '/open', {}).status_code == 200
    assert next(row for row in customer.get(path).json['slots'] if row['id'] == slot['id']) == slot

    history = next(row for row in customer.get('/api/dashboard').json['bookings'] if row['id'] == booking_id)
    assert history['slot_id'] == slot['id'] and history['status'] == 'cancelled'


def test_reopen_keeps_booked_places_on_existing_inactive_slot(app):
    teacher, customer = client(app, 'teacher'), client(app)
    path = '/api/slots/4'
    slot = next(row for row in customer.get(path).json['slots'] if row['capacity'] > 2)
    booking = post(customer, '/bookings', {'slot_id': slot['id'], 'quantity': 2})
    assert booking.status_code == 201
    # A legacy inactive slot can still have a confirmed booking.
    with sqlite3.connect(app.config['DATABASE']) as connection:
        connection.execute('UPDATE slots SET active=0 WHERE id=?', (slot['id'],))

    assert post(teacher, f"/master/slots/{slot['id']}/open", {}).status_code == 200
    reopened = next(row for row in customer.get(path).json['slots'] if row['id'] == slot['id'])
    assert reopened == {**slot, 'remaining': slot['capacity'] - 2}
    history = next(row for row in customer.get('/api/dashboard').json['bookings'] if row['id'] == booking.json['id'])
    assert history['status'] == 'confirmed' and history['quantity'] == 2


def test_reopen_rejects_foreign_past_and_overlapping_slots(app):
    master, teacher, customer = client(app, 'master'), client(app, 'teacher'), client(app)
    path = '/api/slots/1?service_id=1'
    slot = customer.get(path).json['slots'][0]
    action = f"/master/slots/{slot['id']}"
    assert post(master, action + '/close', {}).status_code == 200
    assert post(teacher, action + '/open', {}).status_code == 404
    assert post(customer, action + '/open', {}).status_code == 403
    replacement = post(master, '/master/slots', {'service_id': 1, 'starts_at': slot['starts_at']})
    assert replacement.status_code == 201
    conflict = post(master, action + '/open', {})
    assert conflict.status_code == 409 and 'пересекается' in conflict.json['error']
    assert all(row['id'] != slot['id'] for row in customer.get(path).json['slots'])

    with sqlite3.connect(app.config['DATABASE']) as connection:
        past = (now() - timedelta(days=1)).isoformat(timespec='minutes')
        connection.execute('UPDATE slots SET starts_at=?,ends_at=NULL WHERE id=?', (past, slot['id']))
    past_response = post(master, action + '/open', {})
    assert past_response.status_code == 409 and 'будущий' in past_response.json['error']


def test_reopen_respects_current_schedule_and_service_duration(app):
    master, admin, customer = client(app, 'master'), client(app, 'admin'), client(app)
    slot = customer.get('/api/slots/1?service_id=1').json['slots'][0]
    action = f"/master/slots/{slot['id']}"
    assert post(master, action + '/close', {}).status_code == 200
    assert post(master, '/master/schedule', {
        'mode': 'day', 'weekdays': [1], 'opens_at': '09:00', 'closes_at': '15:00', 'daily_limit': 2
    }).status_code == 200
    assert 'режим расписания' in post(master, action + '/open', {}).json['error']
    assert post(master, '/master/schedule', {'mode': 'manual'}).status_code == 200
    service = next(item for item in master.get('/api/master').json['services'] if item['id'] == 1)
    assert post(master, '/master/services/1/edit', {**service, 'duration': service['duration'] + 15}).status_code == 200
    assert post(admin, '/admin/service-applications/1/decision', {
        'status': 'approved', 'revision': service['revision'] + 1
    }).status_code == 200
    response = post(master, action + '/open', {})
    assert response.status_code == 409 and 'Добавьте новый слот' in response.json['error']
