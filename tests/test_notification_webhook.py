import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread

import pytest

import app as app_module
from backend.bookings.reminders import schedule_reminders
from backend.notifications_delivery import deliver_pending
from tests.test_app import app, client, post


@pytest.fixture
def receiver(monkeypatch):
    received = []
    failures = set()
    blocked = {}
    entered, release = Event(), Event()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            key = payload['event_key']
            received.append(key)
            if key == blocked.get('key'):
                entered.set()
                release.wait(timeout=5)
            self.send_response(503 if key in failures else 204)
            self.end_headers()

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        monkeypatch.setenv('NOTIFICATION_ADAPTER', 'webhook')
        monkeypatch.setenv('NOTIFICATION_WEBHOOK_URL', f'http://127.0.0.1:{server.server_port}')
        try:
            yield received, failures, blocked, entered, release
        finally:
            release.set()
            server.shutdown()
            thread.join()


def test_webhook_retry_and_reminder_lifecycle(app, receiver, monkeypatch):
    received, failures, _, _, _ = receiver
    start = datetime(2030, 5, 6, 12)
    initial = start - timedelta(hours=25)
    monkeypatch.setattr(app_module, 'now', lambda: initial)
    browser = client(app)
    with sqlite3.connect(app.config['DATABASE']) as con:
        con.execute("UPDATE slots SET starts_at=?,ends_at=NULL WHERE id=1", (start.isoformat(),))
        con.execute("UPDATE slots SET starts_at=?,ends_at=NULL WHERE id=2",
                    ((start + timedelta(hours=2)).isoformat(),))
        con.commit()
        confirmed = post(browser, '/bookings', {'slot_id': 1, 'address': 'Киров, Ленина 10'})
        cancelled = post(browser, '/bookings', {'slot_id': 2, 'address': 'Киров, Ленина 10'})
        assert confirmed.status_code == cancelled.status_code == 201
        booking = confirmed.json['id']
        with con:
            assert schedule_reminders(con, initial) == 4
        with con:
            assert schedule_reminders(con, initial) == 0
        assert post(browser, f"/bookings/{cancelled.json['id']}/cancel", {}).status_code == 200
        key = con.execute("SELECT event_key FROM outgoing_notifications WHERE booking_id=? AND event='confirmed'",
                          (booking,)).fetchone()[0]
        failures.add(key)
        assert deliver_pending(con, initial)['failed'] == 1
        assert deliver_pending(con, initial + timedelta(seconds=59))['processed'] == 0
        failures.clear()
        assert deliver_pending(con, initial + timedelta(minutes=1))['sent'] == 1
        assert deliver_pending(con, initial + timedelta(minutes=2))['processed'] == 0
        assert received.count(key) == 2
        daily = f'booking:{booking}:reminder_1440m'
        hourly = f'booking:{booking}:reminder_60m'
        assert deliver_pending(con, start - timedelta(days=1, seconds=1))['sent'] == 0
        assert deliver_pending(con, start - timedelta(days=1))['sent'] == 1
        assert received[-1] == daily
        assert deliver_pending(con, start - timedelta(hours=1))['sent'] == 1
        assert received[-1] == hourly
        assert deliver_pending(con, start + timedelta(minutes=30))['processed'] == 0
        assert [item for item in received if ':reminder_' in item] == [daily, hourly]


def test_simultaneous_workers_only_send_once(app, receiver):
    from backend.notifications_delivery import enqueue

    received, _, blocked, entered, release = receiver
    now = datetime(2030, 5, 6, 12)
    path = app.config['DATABASE']
    blocked['key'] = 'concurrent-test'
    with sqlite3.connect(path) as con:
        recipient = con.execute('SELECT id FROM users ORDER BY id LIMIT 1').fetchone()[0]
        enqueue(con, blocked['key'], recipient, 'confirmed', 'Test', now)

    second_read = Event()

    def run(observe=False):
        with sqlite3.connect(path) as con:
            if observe:
                con.set_trace_callback(lambda sql: second_read.set() if sql.startswith('SELECT id FROM outgoing') else None)
            return deliver_pending(con, now)['sent']

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        try:
            assert entered.wait(5)
            second = pool.submit(run, True)
            assert second_read.wait(5)
        finally:
            release.set()
        assert (first.result(), second.result()) == (1, 0)
    assert received == [blocked['key']]


def test_missed_reminder_is_not_sent_after_meeting_starts(app, receiver, monkeypatch):
    received, *_ = receiver
    start = datetime(2030, 5, 6, 12)
    initial = start - timedelta(hours=25)
    monkeypatch.setattr(app_module, 'now', lambda: initial)
    browser = client(app)
    with sqlite3.connect(app.config['DATABASE']) as con:
        con.execute("UPDATE slots SET starts_at=?,ends_at=NULL WHERE id=1", (start.isoformat(),))
    booking = post(browser, '/bookings', {'slot_id': 1, 'address': 'Киров, Ленина 10'})
    assert booking.status_code == 201
    with sqlite3.connect(app.config['DATABASE']) as con:
        assert schedule_reminders(con, initial) == 2
    with sqlite3.connect(app.config['DATABASE']) as con:
        assert deliver_pending(con, start)['failed'] == 2
        assert all(':reminder_' not in key for key in received)


def test_cli_processes_demo_queue_without_using_webhook(app, receiver):
    from backend.notifications_delivery import enqueue

    received, *_ = receiver
    with sqlite3.connect(app.config['DATABASE']) as con:
        recipient = con.execute('SELECT id FROM users ORDER BY id LIMIT 1').fetchone()[0]
        enqueue(con, 'demo-cli', recipient, 'confirmed', 'Test', app_module.now())
    result = app.test_cli_runner().invoke(args=['process-notifications'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['sent'] == 1
    assert received == []
