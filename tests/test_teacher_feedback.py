from datetime import datetime
import sqlite3
from uuid import uuid4

import pytest

import app as app_module
from backend.auth.profile import DELETED_NAME
from scripts.audit_schedule import find_conflicts
from tests.test_app import client, post
from tests.test_booking_details import SERVICE
from tests.test_weekly_schedule import book, schedule, slots


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    clock = [datetime(2030, 5, 6, 8)]
    monkeypatch.setattr(app_module, 'now', lambda: clock[0])
    app = app_module.create_app({'TESTING': True, 'DEMO_MODE': True,
                                 'DEMO_DATABASE': str(tmp_path / 'demo.sqlite'),
                                 'UPLOAD_FOLDER': str(tmp_path / 'images'),
                                 'SECRET_KEY': 'teacher-feedback'})
    return app, clock


def db(app):
    connection = sqlite3.connect(app.config['DATABASE'])
    connection.row_factory = sqlite3.Row
    connection.execute('PRAGMA foreign_keys=ON')
    return connection


def add_slot(master, service, starts):
    csrf = master.get('/api/session').json['csrf']
    return master.post('/api/master/slots', json={'service_id': service, 'starts_at': starts},
                       headers={'X-CSRF-Token': csrf, 'Idempotency-Key': uuid4().hex})


def booking_row(browser, ident):
    return next(row for row in browser.get('/api/dashboard').json['bookings'] if row['id'] == ident)


def test_manual_overlaps_across_services_boundaries_and_dates(scenario):
    app, _ = scenario
    master = client(app, 'master')
    assert add_slot(master, 1, '2030-05-22T23:30').status_code == 201
    for service, start in [(1, '2030-05-22T23:30'), (2, '2030-05-22T23:30'),
                           (2, '2030-05-22T23:00'), (1, '2030-05-23T00:00')]:
        assert add_slot(master, service, start).status_code == 409
    assert add_slot(master, 2, '2030-05-23T00:30').status_code == 201
    assert add_slot(master, 1, '2030-05-24T00:00').status_code == 201


def test_manual_creation_honors_confirmed_weekly_booking(scenario):
    app, _ = scenario
    master, customer = client(app, 'master'), client(app)
    assert schedule(master).status_code == 200
    created = book(customer, 'time', starts_at='2030-05-06T09:00')
    assert created.status_code == 201
    ident = created.json['id']
    assert schedule(master, 'manual').status_code == 200
    assert add_slot(master, 2, '2030-05-06T09:30').status_code == 409
    assert add_slot(master, 2, '2030-05-06T10:00').status_code == 201
    assert booking_row(customer, ident)['ends_at'] == '2030-05-06T10:00:00'
    assert post(customer, f'/bookings/{ident}/cancel', {}).status_code == 200
    assert add_slot(master, 1, '2030-05-06T09:00').status_code == 201


def test_day_uses_working_time_even_if_numeric_limit_has_room(scenario):
    app, _ = scenario
    master, first, second = client(app, 'master'), client(app), client(app, 'ivan')
    assert schedule(master, 'day', closes_at='10:30', daily_limit=5).status_code == 200
    created = book(first, 'day')
    assert created.status_code == 201
    ident = created.json['id']
    assert not any(row['date'] == '2030-05-06' for row in slots(second, 2))
    assert book(second, 'day', service=2).status_code == 409
    assert schedule(master, 'day', opens_at='08:30', closes_at='11:00', daily_limit=10).status_code == 200
    # The free 30 and 60-minute pieces cannot hold a 90-minute meeting.
    assert book(second, 'day', service=2).status_code == 409
    assert booking_row(first, ident)['starts_at'] == '2030-05-06T09:00'
    assert booking_row(first, ident)['ends_at'] == '2030-05-06T10:30:00'
    assert post(first, f'/bookings/{ident}/cancel', {}).status_code == 200
    assert book(second, 'day', service=2).status_code == 201


def test_day_keeps_allocations_per_booking_in_shared_date_row(scenario):
    app, _ = scenario
    master, first, second = client(app, 'master'), client(app), client(app, 'ivan')
    assert schedule(master, 'day', daily_limit=3, closes_at='11:00').status_code == 200
    assert next(row for row in slots(first) if row['date'] == '2030-05-06')['remaining'] == 2
    assert book(first, 'day').status_code == 201
    assert book(second, 'day').status_code == 201
    with db(app) as con:
        rows = con.execute("SELECT slot_id,reserved_start FROM bookings WHERE status='confirmed' ORDER BY id").fetchall()
        assert rows[0]['slot_id'] == rows[1]['slot_id']
        assert [row['reserved_start'] for row in rows] == ['2030-05-06T09:00:00', '2030-05-06T10:00:00']
        assert find_conflicts(con, datetime(2030, 5, 6, 8)) == []


def test_history_survives_edit_and_retirement_with_payment(scenario):
    app, clock = scenario
    master, customer, admin = (client(app, role) for role in ('master', 'client', 'admin'))
    assert schedule(master, 'day', daily_limit=2).status_code == 200
    made = book(customer, 'day')
    assert made.status_code == 201
    ident = made.json['id']
    original = booking_row(customer, ident)
    patch = {**SERVICE, 'title': 'Другая услуга', 'duration': 90, 'mode': 'Онлайн', 'category_id': 'plumbing'}
    assert post(master, '/master/services/1/edit', patch).status_code == 200
    revision = next(service['revision'] for service in master.get('/api/master').json['services'] if service['id'] == 1)
    assert post(admin, '/admin/service-applications/1/decision', {'status': 'approved', 'revision': revision}).status_code == 200
    with db(app) as con:
        con.execute('UPDATE specialists SET name=? WHERE id=1', ('Новое имя',))
        con.execute("""INSERT INTO booking_payments(id,booking_id,shop_id,amount,return_url,created_at,status,provider_id)
            VALUES('test-attempt',?, '1',?,'https://example.test',1,'succeeded','test-provider')""", (ident, original['total']))
    after = booking_row(customer, ident)
    fields = ('service', 'specialist', 'total', 'duration', 'starts_at', 'ends_at', 'mode', 'address')
    assert {field: after[field] for field in fields} == {field: original[field] for field in fields}
    clock[0] = datetime(2030, 5, 6, 15)
    assert post(master, f'/bookings/{ident}/complete', {}).status_code == 200
    assert post(master, '/master/services/1/delete', {'confirm': True}).status_code == 200
    for browser in (customer, master):
        session = browser.get('/api/session').json
        assert browser.delete('/api/account', headers={'X-CSRF-Token': session['csrf']}).status_code == 200
    record = booking_row(admin, ident)
    assert record['status'] == 'completed' and record['payment']['status'] == 'succeeded'
    assert record['service'] == original['service'] and record['specialist'] == original['specialist']
    assert record['client'] == DELETED_NAME and 'address' not in record
    with db(app) as con:
        assert con.execute('SELECT provider_id FROM booking_payments WHERE booking_id=?', (ident,)).fetchone()[0] == 'test-provider'
        assert con.execute('PRAGMA foreign_key_check').fetchall() == []


@pytest.mark.parametrize('bad_rating', [None, 0, 6, 3.5, 'wrong'])
def test_review_range_at_database_boundary(scenario, bad_rating):
    app, _ = scenario
    with db(app) as con, pytest.raises(sqlite3.IntegrityError, match='integer from 1 to 5'):
        con.execute('INSERT INTO reviews(rating) VALUES(?)', (bad_rating,))


def test_review_api_boundaries_and_optional_rating_aggregate(scenario):
    app, _ = scenario
    customer = client(app)
    completed = next(row for row in customer.get('/api/dashboard').json['bookings'] if row['status'] == 'completed')
    data = {'booking_id': completed['id'], 'content': 'Содержательный отзыв'}
    for payload in [data, *({**data, 'rating': rating} for rating in (0, 6, None, 2.5, True, '5'))]:
        assert post(customer, '/reviews', payload).status_code == 400
    assert post(customer, '/reviews', {**data, 'rating': 1}).status_code == 201
    catalog = customer.get('/api/catalog').json['specialists']
    assert any(p['rating'] is None for p in catalog)
    assert any(p['rating'] == 5 for p in catalog)


def test_profile_unique_and_rejected_legacy_duplicate_remains_intact(scenario):
    app, _ = scenario
    with db(app) as con:
        with pytest.raises(sqlite3.IntegrityError, match='users.specialist_id'):
            con.execute('INSERT INTO users(specialist_id) VALUES(1)')
        con.execute('DROP INDEX one_account_per_specialist')
        con.execute("INSERT INTO users(name,username,role,specialist_id) VALUES('Дубль','duplicate','master',1)")
    with pytest.raises(ValueError, match='несколько аккаунтов'):
        app_module.create_app(dict(app.config))
    with db(app) as con:
        assert con.execute('SELECT count(*) FROM users WHERE specialist_id=1').fetchone()[0] == 2


def test_legacy_invalid_rating_stops_migration_without_editing_review(scenario):
    app, _ = scenario
    with db(app) as con:
        con.execute('DROP TRIGGER reviews_rating_update')
        con.execute('UPDATE reviews SET rating=NULL WHERE id=1')
    with pytest.raises(ValueError, match='Проверьте отзывы: 1'):
        app_module.create_app(dict(app.config))
    with db(app) as con:
        assert con.execute('SELECT rating FROM reviews WHERE id=1').fetchone()[0] is None


def test_demo_roles_have_no_access_to_ordinary_database_and_services(tmp_path, monkeypatch):
    common = {'TESTING': True, 'DATABASE': str(tmp_path / 'ordinary.sqlite'),
              'DEMO_DATABASE': str(tmp_path / 'demo.sqlite'), 'SECRET_KEY': 'shared-test-secret',
              'APP_BASE_URL': 'https://example.test'}
    ordinary = app_module.create_app({**common, 'DEMO_MODE': False})
    person = ordinary.test_client()
    registration = {'email': 'private@example.test', 'username': 'private-person',
                    'name': 'Обычный клиент', 'password': 'PrivatePassword123'}
    assert post(person, '/register', registration).status_code == 200
    demo = app_module.create_app({**common, 'DEMO_MODE': True})
    for role in ('client', 'ivan', 'master', 'teacher'):
        browser = client(demo, role)
        for endpoint in ('/api/admin/users', '/api/admin/audit', '/api/admin/notifications',
                         '/api/admin/specialist-applications', '/api/admin/service-applications', '/api/admin/photos'):
            assert browser.get(endpoint).status_code == 403
        assert browser.get('/api/dashboard').headers['Cache-Control'] == 'no-store'

    admin = client(demo, 'admin')
    directory = admin.get('/api/admin/users')
    assert directory.status_code == 200
    assert registration['email'] not in directory.get_data(as_text=True)
    assert all(not ({'password', 'session_version', 'token', 'token_hash'} & row.keys())
               for row in directory.json['users'])
    source_cookie = admin.get_cookie(demo.config['SESSION_COOKIE_NAME'])
    other = ordinary.test_client()
    other.set_cookie(ordinary.config['SESSION_COOKIE_NAME'], source_cookie.value)
    assert other.get('/api/admin/users').status_code == 401
    assert post(other, '/login', {'username': 'admin', 'password': 'Demo2026!'}).status_code == 401

    sink = tmp_path / 'ordinary-notifications.ndjson'
    monkeypatch.setenv('TEST_NOTIFICATION_SINK', str(sink))
    demo_client = client(demo)
    assert post(demo_client, '/register', {
        **registration, 'email': 'demo-visitor@example.test', 'username': 'demo-visitor'}).status_code == 200
    assert post(demo_client, '/password-reset/request', {'email': 'demo-visitor@example.test'}).status_code == 200
    with db(demo) as con:
        assert con.execute('SELECT count(*) FROM password_reset_tokens').fetchone()[0] == 0
    assert post(admin, '/admin/notifications/deliver', {}).status_code == 200
    assert not sink.exists()
    with db(ordinary) as con:
        assert con.execute('SELECT email FROM users').fetchone()[0] == registration['email']
    with pytest.raises(ValueError, match='другого режима'):
        app_module.create_app({**common, 'DEMO_MODE': True, 'DATABASE': str(tmp_path / 'new.sqlite'),
                               'DEMO_DATABASE': ordinary.config['DATABASE']})


def test_other_demo_client_and_specialist_cannot_manage_foreign_booking(scenario):
    app, _ = scenario
    master, owner, stranger, other_master = (client(app, role) for role in ('master', 'client', 'ivan', 'teacher'))
    assert schedule(master).status_code == 200
    ident = book(owner, 'time', starts_at='2030-05-06T09:00').json['id']
    for outsider in (stranger, other_master):
        assert all(row['id'] != ident for row in outsider.get('/api/dashboard').json['bookings'])
        assert post(outsider, f'/bookings/{ident}/cancel', {}).status_code == 403
    assert post(other_master, f'/bookings/{ident}/complete', {}).status_code == 404
    assert booking_row(owner, ident)['status'] == 'confirmed'


def test_client_avatar_visible_to_owner_only(scenario):
    from tests.test_profile import image_file, upload

    app, _ = scenario
    owner, other = client(app), client(app, 'ivan')
    response = upload(owner, image_file('PNG'), 'client.png')
    assert response.status_code == 200
    url = response.json['user']['avatar']
    assert owner.get(url).status_code == 200
    assert other.get(url).status_code == 404
    assert app.test_client().get(url).status_code == 404


def test_audit_reports_legacy_overlaps_without_changing_slots(scenario):
    app, clock = scenario
    with db(app) as con:
        con.execute("INSERT INTO slots(service_id, starts_at, capacity) VALUES(2, '2030-05-07T10:30', 1)")
        before = con.execute('SELECT * FROM slots').fetchall()
        assert any('Пересечение: специалист 1' in issue for issue in find_conflicts(con, clock[0]))
        assert con.execute('SELECT * FROM slots').fetchall() == before


def test_day_capacity_cannot_be_exceeded_by_parallel_requests(scenario):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    app, _ = scenario
    master, first, second = client(app, 'master'), client(app), client(app, 'ivan')
    assert schedule(master, 'day', closes_at='10:30', daily_limit=5).status_code == 200
    barrier = Barrier(2)

    def reserve(customer, service):
        barrier.wait(timeout=5)
        return book(customer, 'day', service=service).status_code

    with ThreadPoolExecutor(2) as pool:
        a = pool.submit(reserve, first, 1)
        b = pool.submit(reserve, second, 2)
        assert sorted((a.result(timeout=10), b.result(timeout=10))) == [201, 409]


def test_legacy_day_demand_uses_its_original_window(scenario):
    app, clock = scenario
    master, first, second = client(app, 'master'), client(app), client(app, 'ivan')
    assert schedule(master, 'day', closes_at='10:30', daily_limit=5).status_code == 200
    result = book(first, 'day', service=2)
    assert result.status_code == 201
    ident = result.json['id']
    with db(app) as con:
        con.execute('UPDATE bookings SET reserved_start=NULL WHERE id=?', (ident,))
        assert find_conflicts(con, clock[0]) == []
    assert schedule(master, 'day', closes_at='11:30', daily_limit=5).status_code == 200
    assert book(second, 'day').status_code == 201
    with db(app) as con:
        assert con.execute('SELECT reserved_start FROM bookings ORDER BY id DESC LIMIT 1').fetchone()[0] == '2030-05-06T10:30:00'
        assert find_conflicts(con, clock[0]) == []
