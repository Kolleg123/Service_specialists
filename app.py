import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from datetime import datetime, timedelta
from pathlib import Path
from functools import wraps
from contextlib import contextmanager
from zoneinfo import ZoneInfo

import click
from dotenv import load_dotenv
from flask import Flask, g, jsonify, request, session, send_from_directory
from werkzeug.security import generate_password_hash, check_password_hash
from backend.bookings.payments import Payments
from backend.bookings.travel_address import AddressError, TravelAddresses
from backend.bookings.schedule import save_schedule, schedule_for
from backend.bookings.service import BookingError, available_slots, check_manual_slot, create_booking, slot_interval
from backend.bookings.lifecycle import (CUSTOMER_ROLES, booking_interval, booking_policy, cancellation_reason,
                               store_transition, transition_booking, upcoming_master_bookings)
from backend.auth.password_recovery import RecoveryDelivery
from backend.auth.phone import normalize_phone
from backend.auth.runtime import allowed_account, configure, demo_email, env_flag, register_admin_command
from backend.database.idempotency import IdempotencyError, Operation

from backend.audit import audit
from backend.notifications_delivery import TestNotificationAdapter, deliver_pending
from backend.bookings.reminders import schedule_reminders
from backend.backup import backup_database, restore_database, check_database
from backend.auth.profile import (AVATAR_NAME, IMAGE_TYPES, ProfileError, account, remove_unused_avatars,
                                  photo_submission, retire_account, retire_specialist, set_avatar, update_details, validate_avatar)
from backend.database.category_management import admin_directory, remove_category, save_category
from backend.database.service_categories import active_category_id, category_groups
from backend.support import STATUSES, create_support, support_items, update_support
from backend.moderation.services import (ModerationError, PUBLIC_DETAILS, PUBLIC_SERVICE, decide_service, manage_service,
                                service_details, service_fields)
from backend.moderation.specialists import decide_application, latest_application, submit_application, profile_values, PROFILE_FIELDS

load_dotenv(Path(__file__).resolve().with_name('.env'))

TZ = ZoneInfo('Europe/Kirov')


def now():
    return datetime.now(TZ).replace(tzinfo=None)


def create_app(test_config=None):
    app = Flask(__name__, static_folder='static')
    app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Lax',
                      SESSION_COOKIE_SECURE=env_flag('COOKIE_SECURE'), MAX_CONTENT_LENGTH=1024 * 1024,
                      SMTP_HOST=os.environ.get('SMTP_HOST', ''), SMTP_PORT=int(os.environ.get('SMTP_PORT', '587')),
                      SMTP_USERNAME=os.environ.get('SMTP_USERNAME', ''), SMTP_PASSWORD=os.environ.get('SMTP_PASSWORD', ''),
                      SMTP_FROM_EMAIL=os.environ.get('SMTP_FROM_EMAIL', ''), SMTP_FROM_NAME=os.environ.get('SMTP_FROM_NAME', 'Свободно.'),
                      APP_BASE_URL=os.environ.get('APP_BASE_URL', 'http://127.0.0.1:5000'),
                      PASSWORD_RESET_TTL_MINUTES=30, PASSWORD_RESET_LIMIT=30, PASSWORD_RESET_WINDOW_MINUTES=60,
                      PASSWORD_RESET_IP_LIMIT=30, PASSWORD_RESET_GLOBAL_LIMIT=150)
    app.config.update(YANDEX_MAPS_JS_KEY=os.environ.get('YANDEX_MAPS_JS_KEY', '').strip(),
                      YANDEX_GEOCODER_KEY=os.environ.get('YANDEX_GEOCODER_KEY', '').strip())
    Payments.configure(app)
    configure(app, test_config)
    demo_mode = app.config['DEMO_MODE']
    uploads = Path(app.config['UPLOAD_FOLDER'])
    backups = Path(app.config.get('BACKUP_ROOT', app.instance_path)) / ('backups-demo' if demo_mode else 'backups')

    @contextmanager
    def db():
        con = sqlite3.connect(app.config['DATABASE'], timeout=15)
        con.row_factory = sqlite3.Row
        con.execute('PRAGMA foreign_keys=ON')
        try:
            with con:
                yield con
        finally:
            con.close()

    def valid_sqlite_id(value):
        """Accept only positive SQLite INTEGER identifiers (never bool or coercible strings)."""
        return type(value) is int and 1 <= value < 2**63

    payments = Payments(app, db, now)
    travel_addresses = TravelAddresses(app)
    delivery = RecoveryDelivery(app, db)
    register_admin_command(app, db)

    def session_user(connection):
        user = account(connection, session.get('uid'))
        sid = session.get('sid')
        if (allowed_account(connection, user, demo_mode) and sid and session.get('version') == user['session_version']
                and not connection.execute('SELECT 1 FROM revoked_sessions WHERE sid=?', (sid,)).fetchone()):
            return user
        for field in ('uid', 'version', 'sid'):
            session.pop(field, None)
        return None

    def sign_in(user_id, version):
        session.clear()
        session.update(uid=user_id, version=version, sid=secrets.token_hex(24), csrf=secrets.token_hex(24))

    def require_current_role(connection, user):
        current_user = session_user(connection)
        if not current_user:
            raise IdempotencyError('Войдите в личный кабинет', 401)
        if (current_user['role'], current_user['specialist_id']) != (user['role'], user['specialist_id']):
            raise IdempotencyError('Права доступа изменились. Обновите страницу.', 403)

    def operation(connection, user, name):
        connection.execute('BEGIN IMMEDIATE')
        require_current_role(connection, user)
        return Operation(connection, user['id'], name, request.headers.get('Idempotency-Key'), request.get_json())

    def fail(message, status=400):
        return jsonify(error=message), status

    def auth(*roles):
        def deco(fn):
            @wraps(fn)
            def wrapped(*args, **kwargs):
                with db() as c:
                    user = session_user(c)
                if not user:
                    return fail('Войдите в личный кабинет', 401)
                if roles and user['role'] not in roles:
                    return fail('Недостаточно прав', 403)
                g.authenticated_api = True
                return fn(user, *args, **kwargs)
            return wrapped
        return deco

    @app.before_request
    def csrf():
        if request.endpoint == 'webhook':
            return None
        for value in (request.view_args or {}).values():
            if type(value) is int and not valid_sqlite_id(value):
                return fail('Некорректный идентификатор', 400)
        for field in ('id', 'ident', 'specialist_id', 'service_id', 'slot_id', 'booking_id',
                      'notification_id', 'application_id', 'review_id'):
            if field in request.args:
                raw = request.args.get(field, '')
                if not re.fullmatch(r'[0-9]{1,19}', raw) or not valid_sqlite_id(int(raw)):
                    return fail('Некорректный идентификатор', 400)
        if request.method in ('POST', 'PATCH', 'DELETE'):
            if not session.get('csrf') or request.headers.get('X-CSRF-Token') != session['csrf']:
                return fail('Обновите страницу и повторите действие', 403)
            if request.method == 'POST' and request.path == '/api/profile/avatar':
                if request.mimetype != 'multipart/form-data':
                    return fail('Ожидается файл изображения', 415)
                return None
            if request.method == 'DELETE':
                return None
            if not request.is_json:
                return fail('Ожидается JSON', 415)
            if not isinstance(request.get_json(), dict):
                return fail('Ожидается JSON-объект')
            data = request.get_json()
            for field in ('slot_id', 'service_id', 'booking_id', 'specialist_id', 'user_id',
                          'review_id', 'application_id', 'notification_id'):
                value = data.get(field)
                if value is not None and not valid_sqlite_id(value):
                    return fail('Некорректный идентификатор', 400)
            if 'ids' in data and (not isinstance(data['ids'], list) or
                                  any(not valid_sqlite_id(value) for value in data['ids'])):
                return fail('Список содержит некорректный идентификатор', 400)

    @app.after_request
    def response_headers(response):
        if g.get('authenticated_api'):
            response.headers['Cache-Control'] = 'no-store'
        if request.path == '/reset-password':
            response.headers['Cache-Control'] = 'no-store'
            response.headers['Referrer-Policy'] = 'no-referrer'
            response.headers['X-Robots-Tag'] = 'noindex, nofollow'
        return response

    @app.errorhandler(400)
    def bad_request(_):
        return fail('Некорректный запрос')

    @app.errorhandler(413)
    def request_too_large(_):
        return fail('Размер запроса не должен превышать 1 МБ', 413)

    @app.errorhandler(AddressError)
    @app.errorhandler(IdempotencyError)
    @app.errorhandler(ModerationError)
    @app.errorhandler(ProfileError)
    def profile_error(error):
        return fail(str(error), error.status)

    @app.route('/')
    @app.route('/reset-password')
    def index():
        return send_from_directory(app.static_folder, 'index.html')

    def user_payload(connection, user):
        fields = ('id', 'name', 'username', 'email', 'role', 'specialist_id', 'avatar')
        profile = {field: user[field] for field in fields}
        if user['role'] == 'master':
            photo = photo_submission(connection, user['specialist_id'])
            profile['photo_submission'] = dict(photo) if photo else None
        return profile

    @app.get('/api/session')
    def current():
        session.setdefault('csrf', secrets.token_hex(24))
        with db() as c:
            user = session_user(c)
            profile = user_payload(c, user) if user else None
        response = jsonify(user=profile,
                           csrf=session['csrf'], demo_mode=demo_mode, yandex_maps_key=travel_addresses.map_key)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/login')
    def login():
        data = request.get_json()
        raw_identifier = str(data.get('identifier') or data.get('username') or data.get('email') or '').strip()
        identifier = raw_identifier.lower()
        with db() as c:
            if '@' in identifier:
                # A legacy database may contain addresses differing only by case.
                user = c.execute('SELECT * FROM users WHERE email=?', (raw_identifier,)).fetchone()
                if not user:
                    matches = c.execute('SELECT * FROM users WHERE email=? COLLATE NOCASE LIMIT 2', (identifier,)).fetchall()
                    user = matches[0] if len(matches) == 1 else None
            else:
                user = c.execute('SELECT * FROM users WHERE username=? COLLATE NOCASE', (identifier,)).fetchone()
            permitted = allowed_account(c, user, demo_mode)
        if not permitted or not check_password_hash(user['password'], str(data.get('password', ''))):
            return fail('Неверный логин или пароль', 401)
        sign_in(user['id'], user['session_version'])
        return current()

    @app.post('/api/register')
    def register():
        d = request.get_json()
        name = str(d.get('name', '')).strip()
        username = str(d.get('username', '')).strip().lower()
        email = str(d.get('email', '')).strip().lower()
        password = str(d.get('password', ''))
        if demo_email(email):
            return fail('Этот почтовый домен зарезервирован для демонстрации')
        if not 2 <= len(name) <= 80 or not re.fullmatch(r'[a-z0-9_.-]{3,30}', username):
            return fail('Укажите имя и логин длиной 3–30 символов (латинские буквы, цифры, точка, дефис или подчёркивание)')
        if not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email) or len(email) > 120 or not 8 <= len(password) <= 128:
            return fail('Укажите корректную почту и пароль от 8 до 128 символов')
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if c.execute('SELECT 1 FROM users WHERE username=? COLLATE NOCASE', (username,)).fetchone():
                    return fail('Этот логин уже занят', 409)
                if c.execute('SELECT 1 FROM users WHERE email=? COLLATE NOCASE', (email,)).fetchone():
                    return fail('Эта почта уже зарегистрирована', 409)
                uid = c.execute('INSERT INTO users(name,username,email,password,role) VALUES(?,?,?,?,?)',
                                (name, username, email, generate_password_hash(password), 'client')).lastrowid
        except sqlite3.IntegrityError:
            return fail('Логин или почта уже используются', 409)
        sign_in(uid, 0)
        return current()

    @app.post('/api/password-reset/request')
    def request_password_reset():
        data = request.get_json()
        email = str(data.get('email', '')).strip().lower()
        if len(email) > 120 or not re.fullmatch(r'[^\s@]+@[^\s@]+\.[^\s@]+', email):
            return fail('Укажите корректный адрес электронной почты')
        try:
            address = ipaddress.ip_address(request.remote_addr or '')
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            ip = str(ipaddress.ip_network(f'{address}/64', strict=False)) if address.version == 6 else str(address)
        except ValueError:
            ip = 'unknown'
        email_hash = hashlib.sha256(email.encode()).hexdigest()
        current_time = now()
        cutoff = (current_time - timedelta(minutes=app.config['PASSWORD_RESET_WINDOW_MINUTES'])).isoformat()
        response = jsonify(message='Если адрес зарегистрирован, инструкция будет отправлена на почту')
        if demo_mode and not (app.testing and app.config.get('MAIL_SENDER')):
            return response
        with db() as c:
            c.execute('DELETE FROM password_reset_requests WHERE created_at < ?', (cutoff,))
            limits = (
                ("WHERE email_hash=?", (email_hash,), 'PASSWORD_RESET_LIMIT'),
                ("WHERE ip_address=?", (ip,), 'PASSWORD_RESET_IP_LIMIT'),
                ("", (), 'PASSWORD_RESET_GLOBAL_LIMIT'),
            )
            for where, args, limit in limits:
                count = c.execute(f'SELECT COUNT(*) FROM password_reset_requests {where}', args).fetchone()[0]
                if count >= app.config[limit]:
                    return response
            c.execute('INSERT INTO password_reset_requests(ip_address,email_hash,created_at) VALUES(?,?,?)',
                      (ip, email_hash, current_time.isoformat()))
            c.execute('DELETE FROM password_reset_tokens WHERE expires_at<=?', (current_time.isoformat(),))
            matches = c.execute('SELECT * FROM users WHERE email=? COLLATE NOCASE LIMIT 2', (email,)).fetchall()
            user = matches[0] if len(matches) == 1 else None
            if not allowed_account(c, user, demo_mode):
                return response
            raw_token = secrets.token_urlsafe(32)
            token_hash = hashlib.sha256(raw_token.encode()).hexdigest()
            expires = (current_time + timedelta(minutes=app.config['PASSWORD_RESET_TTL_MINUTES'])).isoformat()
            c.execute('INSERT INTO password_reset_tokens(user_id,token_hash,expires_at,created_at) VALUES(?,?,?,?)',
                      (user['id'], token_hash, expires, current_time.isoformat()))
        link = app.config['APP_BASE_URL'].rstrip('/') + '/reset-password#token=' + raw_token
        delivery.send(user['email'], user['name'], link, token_hash)
        return response

    @app.post('/api/password-reset/confirm')
    def confirm_password_reset():
        data = request.get_json()
        token, password = str(data.get('token', '')), str(data.get('password', ''))
        confirmation = str(data.get('confirmation', ''))
        if not token or len(token) > 256:
            return fail('Ссылка восстановления недействительна или устарела', 400)
        if not 8 <= len(password) <= 128 or password != confirmation:
            return fail('Пароль должен содержать от 8 до 128 символов, а подтверждение должно совпадать')
        token_hash = hashlib.sha256(token.encode('utf-8')).hexdigest()
        def reset_user(connection):
            user = connection.execute("""SELECT u.* FROM password_reset_tokens t JOIN users u ON u.id=t.user_id
                WHERE t.token_hash=? AND t.expires_at>?""", (token_hash, now().isoformat())).fetchone()
            return user if allowed_account(connection, user, demo_mode) else None

        invalid = 'Ссылка восстановления недействительна или устарела'
        with db() as c:
            if not reset_user(c):
                return fail(invalid)
        password_hash = generate_password_hash(password)
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            user = reset_user(c)
            if not user:
                return fail(invalid)
            c.execute('UPDATE users SET password=?,session_version=session_version+1 WHERE id=?',
                      (password_hash, user['id']))
            c.execute('DELETE FROM password_reset_tokens WHERE user_id=?', (user['id'],))
        session.clear()
        session['csrf'] = secrets.token_hex(24)
        return jsonify(ok=True, csrf=session['csrf'], message='Пароль успешно изменён. Теперь войдите с новым паролем')

    @app.post('/api/logout')
    def logout():
        sid = session.get('sid')
        if sid:
            timestamp = int(time.time())
            with db() as c:
                c.execute('DELETE FROM revoked_sessions WHERE expires_at<=?', (timestamp,))
                c.execute('INSERT OR IGNORE INTO revoked_sessions(sid,expires_at) VALUES(?,?)',
                          (sid, timestamp + int(app.permanent_session_lifetime.total_seconds())))
        session.clear()
        return current()

    def cleanup_avatars(candidates):
        try:
            with db() as c:
                remove_unused_avatars(c, uploads, candidates)
        except OSError:
            app.logger.warning('Could not remove an unused profile image', exc_info=True)

    @app.patch('/api/profile')
    @auth(*CUSTOMER_ROLES, 'admin')
    def update_profile(user):
        data = request.get_json()
        if not isinstance(data, dict):
            return fail('Некорректные данные профиля')
        if user['role'] == 'admin':
            fields = ('current_password', 'new_password', 'confirmation')
            if set(data) != set(fields) or not all(isinstance(data[key], str) and data[key] for key in fields):
                return fail('Заполните поля смены пароля')
            data = {**data, 'name': user['name']}
        if isinstance(data.get('email'), str) and demo_email(data['email']) and not demo_mode:
            return fail('Этот почтовый домен зарезервирован для демонстрации')
        with db() as c:
            update_details(c, user['id'], data)
            if data.get('new_password'):
                version = account(c, user['id'])['session_version']
        if data.get('new_password'):
            sign_in(user['id'], version)
        return current()

    @app.post('/api/profile/avatar')
    @auth(*CUSTOMER_ROLES)
    def update_avatar(user):
        image = request.files.get('avatar')
        extension, encoded = validate_avatar(image)
        filename = f"user-{user['id']}-{secrets.token_hex(12)}{extension}"
        path = uploads / filename
        uploads.mkdir(parents=True, exist_ok=True)
        created = False
        try:
            with path.open('xb') as target:
                created = True
                target.write(encoded)
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                owner = session_user(c)
                if not owner or owner['role'] not in CUSTOMER_ROLES:
                    raise ProfileError('Недостаточно прав', 403)
                previous = set_avatar(c, owner, f'/uploads/{filename}', now())
        except Exception:
            if created:
                path.unlink(missing_ok=True)
            raise
        cleanup_avatars(previous)
        return current()

    @app.delete('/api/profile/avatar')
    @auth(*CUSTOMER_ROLES)
    def delete_avatar(user):
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            owner = session_user(c)
            if not owner or owner['role'] not in CUSTOMER_ROLES:
                return fail('Недостаточно прав', 403)
            previous = set_avatar(c, owner, None, now())
        cleanup_avatars(previous)
        return current()

    @app.get('/uploads/<name>')
    def uploaded_file(name):
        if not AVATAR_NAME.fullmatch(name) or (uploads / name).is_symlink():
            return fail('Файл не найден', 404)
        with db() as c:
            url = f'/uploads/{name}'
            public = c.execute('SELECT 1 FROM specialists WHERE photo=? AND deleted=0', (url,)).fetchone()
            if not public:
                viewer = session_user(c)
                submission = c.execute('SELECT user_id FROM specialist_photos WHERE url=?', (url,)).fetchone()
                owns_avatar = viewer and viewer['avatar'] == url
                can_review = viewer and submission and (viewer['role'] == 'admin' or
                             viewer['role'] == 'master' and viewer['id'] == submission['user_id'])
                if not (owns_avatar or can_review):
                    return fail('Файл не найден', 404)
        response = send_from_directory(uploads, name, mimetype=IMAGE_TYPES[Path(name).suffix][1])
        response.headers['X-Content-Type-Options'] = 'nosniff'
        response.headers['Cache-Control'] = 'no-cache' if public else 'private, no-store'
        return response

    @app.get('/api/admin/photos')
    @auth('admin')
    def admin_photos(user):
        with db() as c:
            rows = c.execute('''SELECT f.id,f.url,f.status,f.reason,f.created_at,p.name specialist
                FROM specialist_photos f JOIN specialists p ON p.id=f.specialist_id
                ORDER BY (f.status='pending') DESC,f.id DESC''').fetchall()
        response = jsonify(photos=[dict(row) for row in rows])
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/admin/photos/<int:ident>/decision')
    @auth('admin')
    def review_photo(user, ident):
        data = request.get_json()
        status = data.get('status')
        reason = data.get('reason', '')
        if status not in ('approved', 'rejected'):
            return fail('Выберите решение по фотографии')
        if status == 'rejected' and (not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500):
            return fail('Укажите причину отклонения (до 500 символов)')
        reason = reason.strip() if status == 'rejected' else None
        previous = ()
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            admin = session_user(c)
            if not admin or admin['role'] != 'admin':
                return fail('Недостаточно прав', 403)
            photo = c.execute('''SELECT f.*,p.photo previous_photo,u.avatar FROM specialist_photos f
                JOIN specialists p ON p.id=f.specialist_id JOIN users u ON u.id=f.user_id
                WHERE f.id=? AND p.deleted=0 AND u.role='master' AND u.specialist_id=p.id''', (ident,)).fetchone()
            if not photo or photo['status'] != 'pending':
                return fail('Заявка на фото изменилась. Обновите список.', 409)
            if status == 'approved':
                c.execute('UPDATE specialists SET photo=? WHERE id=?', (photo['url'], photo['specialist_id']))
                c.execute('UPDATE users SET avatar=? WHERE id=?', (photo['url'], photo['user_id']))
                previous = (photo['previous_photo'], photo['avatar'])
            c.execute('UPDATE specialist_photos SET status=?,reason=? WHERE id=?', (status, reason, ident))
            message = 'Фотография опубликована.' if status == 'approved' else 'Фотография отклонена. Причина: ' + reason
            c.execute('INSERT INTO notifications(user_id,event,message,created_at) VALUES(?,?,?,?)',
                      (photo['user_id'], 'admin_message', json.dumps({'subject': 'Модерация фотографии', 'body': message},
                                                                   ensure_ascii=False), now().isoformat(timespec='seconds')))
            audit(c, user['id'], 'photo_' + status, 'specialist', photo['specialist_id'],
                  {'status': 'pending'}, {'status': status}, reason)
        cleanup_avatars(previous)
        return jsonify(ok=True)

    @app.delete('/api/account')
    @auth(*CUSTOMER_ROLES)
    def delete_account(user):
        with db() as c:
            previous = retire_account(c, user['id'], now())
        cleanup_avatars(previous)
        session.clear()
        return current()

    @app.delete('/api/admin/specialists/<int:ident>')
    @auth('admin')
    def delete_specialist(user, ident):
        if not 1 <= ident < 2**63:
            return fail('Специалист не найден', 404)
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            if c.execute("SELECT 1 FROM users WHERE specialist_id=? AND role='master'", (ident,)).fetchone():
                return fail('У профиля есть аккаунт. Снимите права в разделе «Пользователи» с указанием причины', 409)
            before = c.execute('SELECT id,name,active,deleted FROM specialists WHERE id=?', (ident,)).fetchone()
            photos = retire_specialist(c, ident)
            after = c.execute('SELECT id,name,active,deleted FROM specialists WHERE id=?', (ident,)).fetchone()
            audit(c, user['id'], 'specialist_deleted', 'specialist', ident,
                  dict(before) if before else None, dict(after) if after else None, None)
        cleanup_avatars(photos)
        return jsonify(ok=True)

    @app.get('/api/catalog')
    def catalog():
        current_time = now()
        category_id = request.args.get('category_id')
        with db() as c:
            c.execute('BEGIN')
            services = {}
            available = set()
            for row in c.execute(f'''SELECT v.id,v.specialist_id,v.title,v.price,v.duration,v.mode,v.active,
                    v.category_id,k.parent_id AS category_group_id,{PUBLIC_DETAILS}
                FROM services v JOIN specialists p ON p.id=v.specialist_id
                LEFT JOIN service_categories k ON k.id=v.category_id AND k.archived=0
                WHERE {PUBLIC_SERVICE} ORDER BY v.id'''):
                services.setdefault(row['specialist_id'], []).append(dict(row))
                if row['category_id'] is not None:
                    available.add(row['category_id'])
            categories = category_groups(c, available)

            category_labels = {item['id']: item['name'] for group in categories for item in group['categories']}
            for entries in services.values():
                for service in entries:
                    service['category_name'] = category_labels.get(service['category_id'])

            group_labels = {row['id']: row['name'] for row in c.execute(
                'SELECT id,name FROM service_categories WHERE parent_id IS NULL AND archived=0')}
            specialists = []
            for row in c.execute('''SELECT id,name,profession,category,experience,education,skills,bio,photo,
                    location,active,deleted,category_group_id FROM specialists WHERE active=1 ORDER BY id'''):
                s = dict(row)
                s['category_label'] = group_labels.get(s['category_group_id'], s['category'])
                s['services'] = services.get(s['id'], [])
                if category_id and not any(category_id in (v['category_id'], v['category_group_id'])
                                           for v in s['services']):
                    continue
                schedule = schedule_for(c, s['id'])
                s['booking_mode'] = schedule['mode'] if schedule else 'manual'
                s['reviews'] = [dict(r) for r in c.execute('SELECT r.*,u.name FROM reviews r JOIN users u ON r.user_id=u.id WHERE r.specialist_id=? AND r.status="approved" ORDER BY r.id DESC', (s['id'],))]
                s['rating'] = round(sum(r['rating'] for r in s['reviews']) / len(s['reviews']), 1) if s['reviews'] else None
                try:
                    next_slot = next((slot for slot in available_slots(c, s['id'], current_time) if slot['remaining'] > 0), None)
                except BookingError:
                    next_slot = None
                s['next_slot'] = next_slot['starts_at'] if next_slot else None
                s['next_slot_mode'] = next_slot['booking_mode'] if next_slot else None
                specialists.append(s)
        return jsonify(specialists=specialists, categories=categories, timezone='Europe/Kirov')

    @app.get('/api/services/<int:ident>')
    def public_service(ident):
        if not 1 <= ident < 2**63:
            return fail('Услуга не найдена', 404)
        with db() as c:
            service = c.execute(f'''SELECT v.id,v.specialist_id,v.title,v.price,v.duration,v.mode,v.active,v.category_id,
                {PUBLIC_DETAILS} FROM services v JOIN specialists p ON p.id=v.specialist_id
                WHERE v.id=? AND {PUBLIC_SERVICE}''', (ident,)).fetchone()
        return jsonify(service=dict(service)) if service else fail('Услуга не найдена', 404)

    @app.get('/api/slots/<int:specialist_id>')
    def slots(specialist_id):
        service_id = request.args.get('service_id')
        if service_id is not None:
            try:
                service_id = int(service_id)
                if not 1 <= service_id < 2**63:
                    raise ValueError
            except ValueError:
                return fail('Укажите корректную услугу')
        if specialist_id >= 2**63:
            return jsonify(slots=[])
        try:
            with db() as c:
                c.execute('BEGIN')
                rows = list(available_slots(c, specialist_id, now(), service_id))
        except BookingError as error:
            return fail(str(error), error.status)
        return jsonify(slots=rows)

    @app.post('/api/booking-address')
    def booking_address():
        response = jsonify(travel_addresses.lookup(request.get_json(), request.remote_addr or ''))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/bookings')
    @auth(*CUSTOMER_ROLES)
    def book(user):
        if request.headers.get('Idempotency-Key') is None:
            return fail('Для записи требуется Idempotency-Key')
        data = request.get_json()
        if not isinstance(data, dict):
            return fail('Некорректные данные записи')
        try:
            with db() as c:
                op = operation(c, user, 'booking')
                result = op.previous()
                if result is None:
                    ident = create_booking(c, user['id'], data, now, travel_addresses.validate)
                    result = op.save({'id': ident})
        except BookingError as error:
            return fail(str(error), error.status)
        return jsonify(result), 201

    @app.get('/api/bookings/attempt')
    @auth(*CUSTOMER_ROLES)
    def booking_attempt(user):
        key = request.headers.get('Idempotency-Key', '')
        if not re.fullmatch(r'[A-Za-z0-9._:-]{1,128}', key):
            return fail('Некорректный ключ операции')
        with db() as c:
            row = c.execute("SELECT response FROM idempotent_operations WHERE user_id=? AND operation='booking' AND operation_key=?",
                            (user['id'], key)).fetchone()
        response = jsonify(booking=json.loads(row['response']) if row else None)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.get('/api/notifications')
    @auth()
    def notifications(user):
        with db() as c:
            rows = c.execute(
                'SELECT id,booking_id,service_id,specialist_application_id,support_request_id,event,message,created_at,is_read FROM notifications WHERE user_id=? ORDER BY id DESC',
                (user['id'],)).fetchall()
        return jsonify(notifications=[{**dict(row), 'is_read': bool(row['is_read']),
                                      'message': json.loads(row['message'])['subject'] if row['event'] == 'admin_message' else row['message']}
                                     for row in rows])

    @app.post('/api/notifications/<int:ident>/read')
    @auth()
    def read_notification(user, ident):
        if ident > 2**63 - 1:
            return fail('Уведомление не найдено', 404)
        with db() as c:
            changed = c.execute('UPDATE notifications SET is_read=1 WHERE id=? AND user_id=?',
                                (ident, user['id'])).rowcount
        if not changed:
            return fail('Уведомление не найдено', 404)
        return jsonify(ok=True)

    @app.post('/api/notifications/<int:ident>/open')
    @auth()
    def open_notification(user, ident):
        if not 1 <= ident < 2**63:
            return fail('Уведомление не найдено', 404)
        with db() as c:
            notice = c.execute('SELECT * FROM notifications WHERE id=? AND user_id=?',
                               (ident, user['id'])).fetchone()
            if not notice:
                return fail('Уведомление не найдено', 404)
            c.execute('UPDATE notifications SET is_read=1 WHERE id=?', (ident,))
            target = notification_target(c, notice, user)
        message = notice['message']
        subject = None
        if notice['event'] == 'admin_message':
            content = json.loads(message)
            subject, message = content['subject'], content['body']
        return jsonify(message=message, subject=subject, event=notice['event'], created_at=notice['created_at'], target=target)

    def notification_target(c, notice, user):
        if notice['support_request_id'] is not None:
            items = support_items(c, user, notice['support_request_id'])
            if items:
                return dict(kind='support', mode='master' if user['role'] == 'master' else 'client',
                            tab='support', item=items[0])
        elif notice['booking_id'] is not None:
            row = c.execute("""SELECT b.id,b.user_id,b.status,b.cancel_reason,s.starts_at,s.booking_mode,
                COALESCE(b.service_title,v.title) title,COALESCE(b.specialist_name,p.name) specialist FROM bookings b JOIN slots s ON s.id=b.slot_id
                JOIN services v ON v.id=s.service_id JOIN specialists p ON p.id=v.specialist_id
                WHERE b.id=? AND (b.user_id=? OR v.specialist_id=?)""",
                            (notice['booking_id'], user['id'],
                             user['specialist_id'] if user['role'] == 'master' else None)).fetchone()
            if row:
                return dict(kind='booking', mode='client' if row['user_id'] == user['id'] else 'master',
                            tab='bookings', item=dict(row))
        elif notice['service_id'] is not None and user['role'] == 'master':
            row = c.execute('SELECT * FROM services WHERE id=? AND specialist_id=? AND deleted=0',
                            (notice['service_id'], user['specialist_id'])).fetchone()
            if row:
                return dict(kind='service', mode='master', tab='services', item=service_details(row))
        elif notice['specialist_application_id'] is not None:
            row = c.execute('SELECT * FROM specialist_applications WHERE id=? AND user_id=?',
                            (notice['specialist_application_id'], user['id'])).fetchone()
            if row:
                return dict(kind='application', mode='client', tab='specialist-application', item=dict(row))
        return None

    @app.get('/api/admin/audit')
    @auth('admin')
    def admin_audit(user):
        limit = min(max(request.args.get('limit', default=50, type=int), 1), 200)
        with db() as c:
            rows = c.execute("""SELECT a.*,u.name actor_name FROM audit_log a
                LEFT JOIN users u ON u.id=a.actor_id ORDER BY a.id DESC LIMIT ?""", (limit,)).fetchall()
        return jsonify(entries=[dict(row) for row in rows])

    def process_notifications():
        with db() as c:
            return deliver_pending(c, now(), delivery=TestNotificationAdapter(sink='') if demo_mode else None)

    @app.cli.command('process-notifications')
    def process_notification_queue():
        """Queue upcoming reminders and deliver due notifications once."""
        with db() as c:
            created = schedule_reminders(c, now())
        result = process_notifications()
        click.echo(json.dumps({'reminders_created': created, **result}))

    @app.post('/api/admin/notifications/deliver')
    @auth('admin')
    def deliver_notifications(user):
        return jsonify(result=process_notifications())

    @app.post('/api/admin/reminders/run')
    @auth('admin')
    def run_reminders(user):
        with db() as c:
            created = schedule_reminders(c, now())
        return jsonify(created=created)

    @app.post('/api/admin/backup')
    @auth('admin')
    def backup(user):
        path = backups / f'backup-{now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}.sqlite'
        return jsonify(path=backup_database(app.config['DATABASE'], path), integrity='ok')

    @app.post('/api/admin/restore-check')
    @auth('admin')
    def restore_check(user):
        name = request.get_json().get('path')
        if not isinstance(name, str) or not name.strip():
            return fail('Укажите путь к резервной копии')
        source = (backups / Path(name)).resolve()
        if (source.parent != backups.resolve() or not source.name.startswith('backup-')
                or source.suffix != '.sqlite' or not source.is_file()):
            return fail('Резервная копия не найдена', 404)
        restored = backups / f'restore-check-{secrets.token_hex(8)}.sqlite'
        try:
            restore_database(source, restored)
            return jsonify(path=str(restored), integrity=check_database(restored))
        except sqlite3.DatabaseError:
            restored.unlink(missing_ok=True)
            return fail('Проверка резервной копии не пройдена', 422)

    @app.get('/api/admin/notifications')
    @auth('admin')
    def outgoing_notifications(user):
        with db() as c:
            rows = c.execute("""SELECT id,event_key,recipient_id,booking_id,event,status,attempts,
                next_attempt_at,last_error,created_at,delivered_at
                FROM outgoing_notifications ORDER BY id DESC LIMIT 200""").fetchall()
        return jsonify(notifications=[dict(row) for row in rows])

    @app.get('/api/dashboard')
    @auth()
    def dashboard(user):
        role = user['role']
        client_view = role == 'client' or (role == 'master' and request.args.get('mode') == 'client')
        if client_view:
            where, params = 'b.user_id=?', (user['id'],)
        elif role == 'master':
            where, params = 'v.specialist_id=?', (user['specialist_id'],)
        elif role == 'admin':
            where, params = '1=1', ()
        else:
            return fail('Недостаточно прав', 403)
        if client_view or role == 'master':
            payments.due(where, params, limit=1)
        with db() as c:
            application = latest_application(c, user['id']) if client_view else None
            bookings = c.execute(f'''SELECT b.id,b.user_id,b.slot_id,b.quantity,b.address,b.address_source,b.note,
                b.status,b.created_at,b.total,b.cancel_reason,b.service_details,
                s.starts_at,s.ends_at slot_ends_at,s.booking_mode,v.specialist_id,s.capacity,
                COALESCE(b.service_title,v.title) service,COALESCE(b.service_mode,v.mode) mode,
                pay.status payment_status,pay.refund_status,pay.shop_id payment_shop,pay.created_at payment_created,
                pay.refund_started_at refund_started,pay.refund_id provider_refund_id,
                COALESCE(b.service_duration,v.duration) duration,
                COALESCE(b.specialist_name,p.name) specialist,p.photo,u.name client
                FROM bookings b JOIN slots s ON s.id=b.slot_id JOIN services v ON v.id=s.service_id
                JOIN specialists p ON p.id=v.specialist_id JOIN users u ON u.id=b.user_id
                LEFT JOIN booking_payments pay ON pay.rowid=(
                    SELECT rowid FROM booking_payments WHERE booking_id=b.id ORDER BY rowid DESC LIMIT 1)
                WHERE {where} ORDER BY datetime(b.created_at) DESC,b.id DESC''', params).fetchall()
            reviews = c.execute('SELECT r.*,p.name specialist,u.name author FROM reviews r JOIN specialists p ON p.id=r.specialist_id JOIN users u ON u.id=r.user_id ' + ('' if user['role'] == 'admin' else 'WHERE r.user_id=? ') + 'ORDER BY r.id DESC', () if user['role'] == 'admin' else (user['id'],)).fetchall()
            profile_groups = ([dict(row) for row in c.execute('''SELECT id,name FROM service_categories
                WHERE parent_id IS NULL AND archived=0 ORDER BY name,id''')] if client_view else [])
            pending = {}
            if role == 'admin':
                pending = {
                    'support': c.execute("SELECT count(*) FROM support_requests WHERE status='pending'").fetchone()[0],
                    'service-applications': c.execute("""SELECT count(*) FROM services
                        WHERE deleted=0 AND COALESCE(draft_status,moderation_status)='pending'""").fetchone()[0],
                    'photo-moderation': c.execute("SELECT count(*) FROM specialist_photos WHERE status='pending'").fetchone()[0],
                    'specialist-applications': c.execute("""SELECT count(*) FROM specialist_applications
                        WHERE status='pending'""").fetchone()[0],
                }
            profile = user_payload(c, user)
        current_time = now()
        reviewed_ids = {r['booking_id'] for r in reviews}
        rows = []
        payment_fields = ('payment_status', 'refund_status', 'payment_shop', 'payment_created', 'refund_started', 'provider_refund_id')
        timestamp = int(time.time())
        for booking in bookings:
            row = {**dict(booking), **booking_policy(booking, user, current_time, booking['id'] in reviewed_ids)}
            row['payment'] = payments.summary(row, user, timestamp)
            details = row.pop('service_details')
            if role == 'admin':
                row.pop('address')
                row.pop('address_source')
                row.pop('note')
            elif details is not None:
                row.update(json.loads(details))
            for field in payment_fields:
                del row[field]
            rows.append(row)
        return jsonify(bookings=rows, pending=pending, reviews=[dict(r) for r in reviews],
                       specialist_application=application, specialist_categories=profile_groups,
                       user=profile,
                       server_now=current_time.isoformat(timespec='seconds'))

    def apply_booking_transition(user, ident, action):
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                require_current_role(c, user)
                reason = cancellation_reason(request.get_json()) if action == 'cancel' and user['role'] == 'master' else None
                transition_booking(c, user, ident, action, now, reason)
        except BookingError as error:
            return fail(str(error), error.status)
        return jsonify(ok=True)

    @app.post('/api/bookings/<int:ident>/cancel')
    @auth()
    def cancel(user, ident):
        return apply_booking_transition(user, ident, 'cancel')

    @app.post('/api/bookings/<int:ident>/complete')
    @auth('master')
    def complete(user, ident):
        return apply_booking_transition(user, ident, 'complete')

    @app.get('/api/master/bookings/upcoming')
    @auth('master')
    def upcoming_bookings(user):
        try:
            with db() as c:
                return jsonify(ids=upcoming_master_bookings(c, user, now()))
        except BookingError as error:
            return fail(str(error), error.status)

    @app.post('/api/master/bookings/cancel-all')
    @auth('master')
    def cancel_all_bookings(user):
        data = request.get_json()
        if data.get('confirm') is not True:
            return fail('Подтвердите отмену записей')
        expected_ids = data.get('ids')
        if not isinstance(expected_ids, list) or any(type(ident) is not int for ident in expected_ids):
            return fail('Укажите список записей для подтверждения')
        try:
            reason = cancellation_reason(data)
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                require_current_role(c, user)
                current_time = now()
                ids = upcoming_master_bookings(c, user, current_time)
                if expected_ids != ids:
                    return fail('Список предстоящих записей изменился. Откройте подтверждение заново.', 409)
                for ident in ids:
                    store_transition(c, ident, 'cancelled', current_time, reason, user['id'])
        except BookingError as error:
            return fail(str(error), error.status)
        return jsonify(cancelled=len(ids))

    @app.post('/api/reviews')
    @auth(*CUSTOMER_ROLES)
    def review(user):
        d = request.get_json()
        rating, content = d.get('rating'), str(d.get('content', '')).strip()
        if type(rating) is not int or not 1 <= rating <= 5 or not 5 <= len(content) <= 1500:
            return fail('Оцените от 1 до 5 и напишите отзыв от 5 до 1500 символов')
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            require_current_role(c, user)
            b = c.execute('SELECT b.*,v.specialist_id,s.starts_at,s.ends_at slot_ends_at,COALESCE(b.service_duration,v.duration) duration FROM bookings b JOIN slots s ON s.id=b.slot_id JOIN services v ON v.id=s.service_id WHERE b.id=? AND b.user_id=? AND b.status="completed"', (d.get('booking_id'), user['id'])).fetchone()
            if not b:
                return fail('Отзыв доступен после завершённой встречи', 403)
            if now() < booking_interval(b)[1]:
                return fail('Отзыв недоступен до окончания услуги', 403)
            try:
                c.execute('INSERT INTO reviews(user_id,specialist_id,booking_id,rating,content,status,created_at) VALUES(?,?,?,?,?,"pending",?)', (user['id'], b['specialist_id'], b['id'], rating, content, now().date().isoformat()))
            except sqlite3.IntegrityError:
                return fail('Вы уже оставили отзыв об этой встрече', 409)
        return jsonify(ok=True), 201

    @app.post('/api/searches')
    @auth(*CUSTOMER_ROLES)
    def search_history(user):
        query = str(request.get_json().get('query', '')).strip()[:150]
        if query:
            with db() as c:
                c.execute("INSERT INTO searches(user_id,query,created_at) SELECT id,?,? FROM users WHERE id=? AND role!='deleted'",
                          (query, now().isoformat(timespec='minutes'), user['id']))
        return jsonify(ok=True)

    @app.post('/api/consult')
    def consult():
        data = request.get_json()
        message = str(data.get('message', '')).strip().lower()
        unavailable = ('Подходящего специалиста пока не нашли. Помощник ещё в разработке. '
                       'Попробуйте описать задачу другими словами или выберите услугу в каталоге.')
        if not 1 <= len(message) <= 1000:
            return fail('Опишите задачу в пределах 1000 символов')
        rules = [(['кран', 'теч', 'труба', 'сантех', 'унитаз', 'засор'], 1, ('plumbing',), 'Похоже, вам нужен сантехник. Если вода течёт, по возможности перекройте её подачу. Специалист поможет найти причину и устранить протечку.'),
                 (['розет', 'электрик', 'электромонтаж', 'проводк', 'выключател', 'не горит свет'], 2, ('electrical',), 'Рекомендую электрика. Не касайтесь оголённых проводов. При запахе гари отключите питание, если это безопасно, и обратитесь в аварийную службу.'),
                 (['стриж', 'волос', 'укладку волос', 'парикмахер'], 3, ('hair',), 'С новой стрижкой и уходом за волосами поможет стилист.'),
                 (['англий', 'разговорный клуб'], 4, ('english',), 'Для занятий английским рекомендую преподавателя. Можно выбрать индивидуальный урок или разговорный клуб.'),
                 (['массаж'], 5, ('massage',), 'По расслабляющему массажу можно обратиться к массажисту. При боли или травме сначала обратитесь к врачу: этот помощник не ставит диагнозов.'),
                 (['фото', 'фотосъём', 'портретную съёмку'], 6, ('portrait', 'photo-lessons'), 'Специалист проводит фотосессии и групповые мастер-классы. При записи на мастер-класс выберите количество мест.')]
        if any(x in message for x in ['газ', 'пожар', 'задыха', 'груд', 'искрит']):
            return jsonify(reply='Это может быть экстренная ситуация. При непосредственной опасности звоните 112. Обычная запись к специалисту не заменяет экстренную помощь.', specialist_id=None)
        for words, seed_id, category_ids, reply in rules:
            if any(w in message for w in words):
                with db() as c:
                    resolved_ids = tuple(active_category_id(c, ident) for ident in category_ids)
                    placeholders = ','.join('?' for _ in resolved_ids)
                    match = c.execute(f'''SELECT p.id AS specialist_id,v.id AS service_id,e.seed_key
                        FROM services v JOIN specialists p ON p.id=v.specialist_id
                        LEFT JOIN seed_entities e ON e.entity_id=p.id AND e.seed_key=?
                        WHERE v.category_id IN ({placeholders}) AND {PUBLIC_SERVICE}
                        ORDER BY e.seed_key IS NULL, v.id LIMIT 1''',
                                      (f'specialist:{seed_id}', *resolved_ids)).fetchone()
                if match:
                    if match['seed_key'] is None:
                        reply = 'В каталоге есть специалист с подходящей услугой.'
                    return jsonify(reply=reply, specialist_id=match['specialist_id'], service_id=match['service_id'])
                return jsonify(reply=unavailable, specialist_id=None)
        if data.get('clarified') is True:
            return jsonify(reply=unavailable, specialist_id=None)
        return jsonify(reply='Расскажите чуть подробнее: нужна помощь с ремонтом дома, стрижкой, английским, массажем или фотографией? Я подберу категорию и предложу специалиста.',
                       specialist_id=None, needs_clarification=True)

    @app.get('/api/master')
    @auth('master')
    def master(user):
        with db() as c:
            c.execute('BEGIN')
            services = c.execute('''SELECT v.*, (SELECT count(*) FROM bookings b JOIN slots s ON s.id=b.slot_id
                WHERE s.service_id=v.id AND b.status='confirmed' AND s.starts_at>?) upcoming_count
                FROM services v WHERE v.specialist_id=? AND v.deleted=0''',
                                 (now().isoformat(timespec='minutes'), user['specialist_id'])).fetchall()
            slots = c.execute('''SELECT s.*,v.specialist_id,v.title service,COALESCE((SELECT SUM(quantity) FROM bookings WHERE slot_id=s.id AND status='confirmed'),0) booked
                FROM slots s JOIN services v ON v.id=s.service_id WHERE v.specialist_id=? AND v.deleted=0 AND s.booking_mode='manual' AND s.starts_at>? ORDER BY s.starts_at''', (user['specialist_id'], now().isoformat(timespec='minutes'))).fetchall()
            schedule = schedule_for(c, user['specialist_id'])
            categories = category_groups(c)
            profile = c.execute('SELECT booking_phone FROM specialists WHERE id=?', (user['specialist_id'],)).fetchone()
        result = dict(services=[service_details(r) for r in services], slots=[dict(r) for r in slots],
                      categories=categories, booking_phone=profile['booking_phone'] if profile else None)
        if schedule:
            result['schedule'] = schedule
        return jsonify(result)

    @app.post('/api/master/schedule')
    @auth('master')
    def update_schedule(user):
        try:
            with db() as c:
                c.execute('BEGIN IMMEDIATE')
                if not c.execute('SELECT 1 FROM specialists WHERE id=? AND deleted=0', (user['specialist_id'],)).fetchone():
                    return fail('Профиль специалиста не найден', 404)
                require_current_role(c, user)
                save_schedule(c, user['specialist_id'], request.get_json())
                schedule = schedule_for(c, user['specialist_id'])
        except ValueError as error:
            return fail(str(error))
        return jsonify(schedule=schedule)

    @app.post('/api/master/services')
    @auth('master')
    def add_service(user):
        try:
            with db() as c:
                op = operation(c, user, 'service')
                result = op.previous()
                if result is not None:
                    return jsonify(result), 201
                profile = c.execute('SELECT booking_phone FROM specialists WHERE id=? AND deleted=0',
                                    (user['specialist_id'],)).fetchone()
                if not profile:
                    return fail('Профиль специалиста не найден', 404)
                fields = service_fields(c, request.get_json(), profile_phone=profile['booking_phone'])
                ident = c.execute('''INSERT INTO services(specialist_id,title,price,duration,mode,category_id,
                    service_address,contact_phone,contact_instructions,moderation_status)
                    VALUES(?,?,?,?,?,?,?,?,?,'pending')''', (user['specialist_id'], *fields.values())).lastrowid
                result = op.save(dict(ok=True, id=ident, moderation_status='pending'))
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(result), 201

    @app.post('/api/master/services/<int:ident>/<action>')
    @auth('master')
    def update_service(user, ident, action):
        if not 1 <= ident < 2**63 or action not in ('edit', 'delete'):
            return fail('Услуга не найдена', 404)
        try:
            with db() as c:
                manage_service(c, user['specialist_id'], ident, request.get_json(), action, now)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(ok=True)

    @app.post('/api/master/slots')
    @auth('master')
    def add_slot(user):
        d = request.get_json()
        with db() as c:
            op = operation(c, user, 'slot')
            result = op.previous()
            if result is not None:
                return jsonify(result), 201
            try:
                starts = datetime.fromisoformat(d.get('starts_at', ''))
                if starts.tzinfo is not None:
                    raise ValueError()
                starts = starts.replace(second=0, microsecond=0)
            except (ValueError, TypeError):
                return fail('Укажите корректные дату и время')
            cap = d.get('capacity', 1)
            current_time = now()
            if type(cap) is not int or not 1 <= cap <= 50 or starts <= current_time or starts > current_time + timedelta(days=365):
                return fail('Дата должна быть в ближайшем году, количество мест — от 1 до 50')
            if type(d.get('service_id')) is not int or not 1 <= d['service_id'] < 2**63:
                return fail('Услуга не найдена', 404)
            if schedule_for(c, user['specialist_id']) is not None:
                return fail('Для ручных слотов переключите режим расписания', 409)
            service = c.execute('SELECT * FROM services WHERE id=? AND specialist_id=? AND active=1 AND deleted=0', (d.get('service_id'), user['specialist_id'])).fetchone()
            if not service:
                return fail('Услуга не найдена', 404)
            if service['mode'] != 'Группа' and cap != 1:
                return fail('Несколько мест доступны только для групповой услуги')
            end = starts + timedelta(minutes=service['duration'])
            try:
                check_manual_slot(c, user['specialist_id'], starts, end)
            except BookingError as error:
                return fail(str(error), error.status)
            ident = c.execute('INSERT INTO slots(service_id,starts_at,ends_at,capacity) VALUES(?,?,?,?)',
                              (service['id'], starts.isoformat(timespec='minutes'),
                               end.isoformat(timespec='minutes'), cap)).lastrowid
            result = op.save(dict(ok=True, id=ident))
        return jsonify(result), 201

    @app.post('/api/master/slots/<int:ident>/<any(close,open):action>')
    @auth('master')
    def set_slot_state(user, ident, action):
        if not valid_sqlite_id(ident):
            return fail('Слот не найден', 404)
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            require_current_role(c, user)
            specialist_id = user['specialist_id']
            slot = c.execute("""SELECT s.*,v.duration,v.mode,v.active service_active,v.deleted service_deleted
                FROM slots s JOIN services v ON v.id=s.service_id
                WHERE s.id=? AND v.specialist_id=? AND s.booking_mode='manual'""",
                             (ident, specialist_id)).fetchone()
            if not slot:
                return fail('Слот не найден', 404)
            opening = action == 'open'
            if opening:
                try:
                    starts, ends = slot_interval(slot)
                    current_time = now()
                    if not current_time < starts <= current_time + timedelta(days=365):
                        return fail('Открыть можно только будущий слот в пределах ближайшего года', 409)
                    if schedule_for(c, specialist_id) is not None:
                        return fail('Для ручных слотов переключите режим расписания', 409)
                    if not slot['service_active'] or slot['service_deleted']:
                        return fail('Услуга недоступна', 409)
                    if (ends - starts != timedelta(minutes=slot['duration']) or not 1 <= slot['capacity'] <= 50
                            or slot['mode'] != 'Группа' and slot['capacity'] != 1):
                        return fail('Параметры услуги изменились. Добавьте новый слот.', 409)
                    check_manual_slot(c, specialist_id, starts, ends, shared_slot=ident)
                except BookingError as error:
                    return fail(str(error), error.status)
            elif c.execute("SELECT 1 FROM bookings WHERE slot_id=? AND status='confirmed'", (ident,)).fetchone():
                return fail('Сначала отмените активные записи на этот слот', 409)
            c.execute('UPDATE slots SET active=? WHERE id=?', (int(opening), ident))
        return jsonify(ok=True)

    @app.get('/api/support')
    @app.get('/api/support/<int:ident>')
    @auth('client', 'master', 'admin')
    def support(user, ident=None):
        status = request.args.get('status', 'all')
        order = request.args.get('order', 'newest')
        if status not in (*STATUSES, 'all') or order not in ('newest', 'oldest'):
            return fail('Некорректный фильтр или порядок сортировки')
        if ident is not None and not 1 <= ident < 2**63:
            return fail('Обращение не найдено', 404)
        with db() as c:
            items = support_items(c, user, ident, status, order)
        if ident is not None:
            return jsonify(item=items[0]) if items else fail('Обращение не найдено', 404)
        return jsonify(items=items)

    @app.post('/api/support')
    @auth('client', 'master')
    def send_support(user):
        try:
            with db() as c:
                ident, created = create_support(c, user, request.get_json(), now)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(id=ident), 201 if created else 200

    @app.post('/api/support/<int:ident>/<action>')
    @auth('client', 'master', 'admin')
    def change_support(user, ident, action):
        if not 1 <= ident < 2**63 or action not in ('cancel', 'resolve'):
            return fail('Обращение не найдено', 404)
        if (user['role'] == 'admin') != (action == 'resolve'):
            return fail('Недостаточно прав', 403)
        try:
            with db() as c:
                update_support(c, user, ident, action, request.get_json(), now)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(ok=True)

    @app.get('/api/admin/categories')
    @auth('admin')
    def list_categories(user):
        with db() as c:
            c.execute('BEGIN')
            return jsonify(groups=admin_directory(c))

    @app.post('/api/admin/categories')
    @app.post('/api/admin/categories/<ident>/<action>')
    @auth('admin')
    def change_category(user, ident=None, action='create'):
        if action not in ('create', 'edit', 'delete') or (action == 'create') != (ident is None):
            return fail('Действие не найдено', 404)
        try:
            with db() as c:
                if action == 'delete':
                    remove_category(c, ident, request.get_json())
                else:
                    ident = save_category(c, request.get_json(), ident)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(id=ident), 201 if action == 'create' else 200

    @app.route('/api/master/profile', methods=['GET', 'PATCH'])
    @auth('master')
    def professional_profile(user):
        with db() as c:
            if request.method == 'PATCH':
                c.execute('BEGIN IMMEDIATE')
                current_user = session_user(c)
                if not current_user or current_user['role'] != 'master':
                    return fail('Недостаточно прав', 403)
                data = request.get_json()
                if not isinstance(data, dict) or set(data) - ((set(PROFILE_FIELDS) - {'name', 'category_group_id'}) | {'booking_phone'}):
                    return fail('Некорректные поля профиля специалиста')
                values = profile_values(c, {**data, 'name': current_user['name']})
                values.pop('name')
                if 'booking_phone' in data:
                    raw_phone = data['booking_phone']
                    if raw_phone is not None and (not isinstance(raw_phone, str) or len(raw_phone) > 32):
                        return fail('Проверьте контактный телефон')
                    raw_phone = (raw_phone or '').strip()
                    phone = normalize_phone(raw_phone) if raw_phone else None
                    if raw_phone and not phone:
                        return fail('Укажите российский номер телефона в формате +7 (___) ___-__-__')
                    if not phone and c.execute('''SELECT 1 FROM services v JOIN specialists p ON p.id=v.specialist_id
                            WHERE v.specialist_id=? AND v.deleted=0 AND p.booking_phone IS NOT NULL
                            AND (NULLIF(v.contact_phone, '') IS NULL OR
                                (v.draft_status='pending' AND json_type(v.draft, '$.contact_phone')='null'))
                            LIMIT 1''', (current_user['specialist_id'],)).fetchone():
                        return fail('Укажите отдельные номера для услуг, которые используют телефон профиля')
                    values['booking_phone'] = phone
                assignments = ','.join(key + '=?' for key in values)
                changed = c.execute(f'UPDATE specialists SET {assignments} WHERE id=? AND deleted=0',
                                    (*values.values(), current_user['specialist_id'])).rowcount
                if not changed:
                    return fail('Профиль специалиста не найден', 404)
            profile = c.execute('SELECT * FROM specialists WHERE id=? AND deleted=0', (user['specialist_id'],)).fetchone()
            if not profile:
                return fail('Профиль специалиста не найден', 404)
            groups = c.execute('SELECT id,name FROM service_categories WHERE parent_id IS NULL AND archived=0').fetchall()
        return jsonify(profile={key: profile[key] for key in (*PROFILE_FIELDS, 'booking_phone')}, categories=[dict(group) for group in groups])

    @app.route('/api/admin/users/<int:ident>', methods=['DELETE'])
    @app.post('/api/admin/users/<int:ident>/role')
    @app.post('/api/admin/users/<int:ident>/message')
    @auth('admin')
    def manage_user(user, ident):
        return change_user(user, ident)

    def change_user(user, ident, revoke=False):
        if not 1 <= ident < 2**63:
            return fail('Пользователь не найден', 404)
        remove = request.method == 'DELETE'
        message = request.path.endswith('/message')
        if ident == user['id'] and not message:
            return fail('Действие над собственным аккаунтом недоступно', 403)
        data = {} if remove else request.get_json()
        if not isinstance(data, dict):
            return fail('Некорректные данные')
        previous_photos = ()
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            actor = session_user(c)
            if not actor or actor['role'] != 'admin':
                return fail('Недостаточно прав', 403)
            target = account(c, ident)
            if not target:
                return fail('Пользователь не найден', 404)
            old_role = target['role']
            if remove:
                previous_photos = retire_account(c, ident, now(), admin=True, locked=True)
                audit(c, user['id'], 'account_deleted', 'user', ident, {'role': old_role})
            elif message:
                subject, body = data.get('subject'), data.get('body')
                if not isinstance(subject, str) or not 1 <= len(subject.strip()) <= 120 or not isinstance(body, str) or not 1 <= len(body.strip()) <= 2000:
                    return fail('Укажите тему до 120 символов и текст до 2000 символов')
                key = request.headers.get('Idempotency-Key')
                if key is None:
                    return fail('Для сообщения требуется ключ операции')
                op = Operation(c, user['id'], f'admin-message:{ident}', key, data)
                if op.previous() is not None:
                    return jsonify(ok=True)
                c.execute('INSERT INTO notifications(user_id,event,message,created_at) VALUES(?,?,?,?)',
                          (ident, 'admin_message', json.dumps({'subject': subject.strip(), 'body': body.strip()}, ensure_ascii=False),
                           now().isoformat(timespec='seconds')))
                audit(c, user['id'], 'admin_message', 'user', ident)
                op.save({'ok': True})
            else:
                if revoke and old_role != 'master':
                    return fail('У пользователя нет прав специалиста', 409)
                role = 'client' if revoke else data.get('role')
                if role not in ('client', 'admin', 'master') or role == old_role:
                    return fail('Выберите другую доступную роль', 409)
                if role == 'admin' and data.get('confirm') is not True:
                    return fail('Подтвердите выдачу прав администратора')
                if role == 'master':
                    if old_role != 'client':
                        return fail('Сначала переведите аккаунт в роль клиента', 409)
                    application = latest_application(c, ident)
                    if not application or application['status'] != 'pending':
                        return fail('Нужна новая заявка пользователя на рассмотрении', 409)
                    decide_application(c, application['id'], {'status': 'approved'}, now, locked=True)
                else:
                    if role == 'admin' and c.execute("SELECT 1 FROM bookings WHERE user_id=? AND status='confirmed'", (ident,)).fetchone():
                        return fail('Сначала завершите или отмените незакрытые записи клиента', 409)
                    if old_role == 'master':
                        reason = data.get('reason')
                        if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 500:
                            return fail('Укажите причину снятия прав (до 500 символов)')
                        previous_photos = retire_specialist(c, target['specialist_id'])
                        c.execute('INSERT INTO notifications(user_id,event,message,created_at) VALUES(?,?,?,?)',
                                  (ident, 'specialist_revoked', 'Причина: ' + reason.strip(), now().isoformat(timespec='seconds')))
                    c.execute('UPDATE users SET role=? WHERE id=?', (role, ident))
                audit(c, user['id'], 'specialist_rights_revoked' if revoke else 'role_changed', 'user', ident, {'role': old_role}, {'role': role},
                      data['reason'].strip() if old_role == 'master' else None)
        cleanup_avatars(previous_photos)
        return jsonify(ok=True)

    @app.get('/api/admin/users')
    @auth('admin')
    def admin_users(user):
        with db() as c:
            services = {}
            for row in c.execute('SELECT specialist_id,title,active FROM services WHERE deleted=0 ORDER BY id'):
                services.setdefault(row['specialist_id'], []).append(dict(row))
            users = []
            for row in c.execute('''SELECT u.id,u.name,u.username,u.email,u.role,p.id specialist_id,
                    p.profession,COALESCE(cat.name,p.category) category,p.bio,p.active
                    FROM users u LEFT JOIN specialists p ON p.id=u.specialist_id AND p.deleted=0
                    LEFT JOIN service_categories cat ON cat.id=p.category_group_id
                    WHERE u.role IN ('client','master','admin') ORDER BY u.id'''):
                entry = {key: row[key] for key in ('id', 'name', 'username', 'email', 'role')}
                entry['specialist'] = None
                if row['specialist_id'] is not None:
                    entry['specialist'] = {
                        **{key: row[key] for key in ('profession', 'category', 'bio', 'active')},
                        'services': services.get(row['specialist_id'], []),
                    }
                users.append(entry)
        response = jsonify(users=users)
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/admin/users/<int:ident>/revoke-specialist')
    @auth('admin')
    def revoke_specialist(user, ident):
        return change_user(user, ident, revoke=True)

    @app.get('/api/admin')
    @auth('admin')
    def admin(user):
        with db() as c:
            return jsonify(specialists=[dict(r) for r in c.execute('''SELECT p.*,(SELECT u.id FROM users u WHERE u.specialist_id=p.id AND u.role='master'
                               ORDER BY u.id LIMIT 1) account_id FROM specialists p WHERE p.deleted=0''')],
                           services=[dict(r) for r in c.execute('SELECT v.*,p.name specialist FROM services v JOIN specialists p ON p.id=v.specialist_id WHERE v.deleted=0')])

    @app.post('/api/specialist-applications')
    @auth('client')
    def apply_for_specialist(user):
        try:
            with db() as c:
                application = submit_application(c, user['id'], request.get_json(), now)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(application=application), 201

    @app.get('/api/admin/specialist-applications')
    @auth('admin')
    def specialist_applications(user):
        with db() as c:
            rows = c.execute("""SELECT a.*,u.name account_name,u.email FROM specialist_applications a
                JOIN users u ON u.id=a.user_id ORDER BY a.id DESC""").fetchall()
        return jsonify(applications=[dict(row) for row in rows])

    @app.post('/api/admin/specialist-applications/<int:ident>/decision')
    @auth('admin')
    def specialist_decision(user, ident):
        if not 1 <= ident < 2**63:
            return fail('Заявка не найдена', 404)
        try:
            with db() as c:
                decide_application(c, ident, request.get_json(), now)
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(ok=True)

    @app.get('/api/admin/service-applications')
    @auth('admin')
    def service_applications(user):
        status = request.args.get('status', 'pending')
        if status not in ('pending', 'approved', 'rejected', 'all'):
            return fail('Некорректный статус заявки')
        with db() as c:
            applications = c.execute("""SELECT v.*,p.name specialist,p.booking_phone,
                    COALESCE(v.draft_status,v.moderation_status) application_status
                FROM services v JOIN specialists p ON p.id=v.specialist_id
                WHERE v.deleted=0 AND (?='all' OR COALESCE(v.draft_status,v.moderation_status)=?)
                ORDER BY v.id DESC""", (status, status)).fetchall()
            labels = {category['id']: (group['name'], category['name'])
                      for group in category_groups(c) for category in group['categories']}
        result = []
        for row in applications:
            service = {**dict(row), **(service_details(row)['draft'] or {})}
            profile_phone = service.pop('booking_phone')
            service['contact_phone'] = service['contact_phone'] or profile_phone
            service['category_direction'], service['category_name'] = labels.get(service['category_id'], (None, None))
            result.append(service)
        return jsonify(applications=result)

    @app.post('/api/admin/service-applications/<int:ident>/decision')
    @auth('admin')
    def service_decision(user, ident):
        if not 1 <= ident < 2**63:
            return fail('Услуга не найдена', 404)
        try:
            with db() as c:
                before = c.execute('SELECT moderation_status,draft_status,draft_reason,active,revision FROM services WHERE id=?', (ident,)).fetchone()
                service = decide_service(c, ident, request.get_json(), now)
                after = c.execute('SELECT moderation_status,draft_status,draft_reason,active,revision FROM services WHERE id=?', (ident,)).fetchone()
                audit(c, user['id'], 'service_moderation', 'service', ident,
                      dict(before) if before else None, dict(after) if after else None,
                      request.get_json().get('reason'))
        except ModerationError as error:
            return fail(str(error), error.status)
        return jsonify(service=service)

    @app.post('/api/admin/moderate')
    @auth('admin')
    def moderate(user):
        d = request.get_json()
        kind, ident = d.get('kind'), d.get('id')
        with db() as c:
            if kind == 'review' and d.get('status') in ['approved', 'rejected']:
                old_state = c.execute('SELECT status FROM reviews WHERE id=?', (ident,)).fetchone()
                cur = c.execute('UPDATE reviews SET status=? WHERE id=?', (d['status'], ident))
                new_state = {'status': d['status']}
            elif kind in ['specialist', 'service'] and type(d.get('active')) is bool:
                table = 'specialists' if kind == 'specialist' else 'services'
                scope = ' AND deleted=0'
                old_state = c.execute(f'SELECT active FROM {table} WHERE id=?{scope}', (ident,)).fetchone()
                cur = c.execute(f'UPDATE {table} SET active=? WHERE id=?{scope}', (int(d['active']), ident))
                new_state = {'active': bool(d['active'])}
            else:
                return fail('Некорректное действие модерации')
            if not cur.rowcount:
                return fail('Объект не найден', 404)
            audit(c, user['id'], 'moderation', kind, ident,
                  dict(old_state) if old_state else None, new_state,
                  d.get('reason') if isinstance(d.get('reason'), str) else None)
        return jsonify(ok=True)

    payments.register(auth)
    init_db(app, db)
    return app


def init_db(app, db):
    from backend.database.seed_data import initialize_database
    with db() as connection:
        initialize_database(connection, now(), app.config['DEMO_MODE'])


if __name__ == '__main__':
    create_app().run(host='0.0.0.0', port=int(os.environ.get('PORT', 5000)), debug=False)
