"""Database migrations and resumable demo data initialization."""
import json
from datetime import datetime, timedelta
from werkzeug.security import generate_password_hash

from backend.auth.phone import normalize_phone
from backend.auth.identity import available_username
from backend.database.booking_history import (backfill_booking_terms, enforce_profile_and_review_constraints,
                                               migrate_booking_terms)
from backend.support import initialize_support
from backend.bookings.payments import PAYMENT_SCHEMA

from backend.database.service_categories import (active_category_id, backfill_categories, backfill_profile_groups,
                                                infer_category, initialize_categories, profile_group)

SCHEMA = """
CREATE TABLE IF NOT EXISTS specialists(id INTEGER PRIMARY KEY,name TEXT,profession TEXT,category TEXT,experience INTEGER,education TEXT,skills TEXT,bio TEXT,photo TEXT,location TEXT,active INTEGER DEFAULT 1,deleted INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY,name TEXT,username TEXT,email TEXT UNIQUE,password TEXT,role TEXT,specialist_id INTEGER REFERENCES specialists(id),avatar TEXT);
CREATE TABLE IF NOT EXISTS services(id INTEGER PRIMARY KEY,specialist_id INTEGER REFERENCES specialists(id),title TEXT,price INTEGER,duration INTEGER,mode TEXT,active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS slots(id INTEGER PRIMARY KEY,service_id INTEGER REFERENCES services(id),starts_at TEXT,capacity INTEGER CHECK(capacity>0),active INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS specialist_photos(
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    specialist_id INTEGER NOT NULL UNIQUE REFERENCES specialists(id),
    user_id INTEGER NOT NULL REFERENCES users(id),
    url TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS specialist_schedules(
    specialist_id INTEGER PRIMARY KEY REFERENCES specialists(id) ON DELETE CASCADE,
    mode TEXT NOT NULL CHECK(mode IN ('time','day')),
    weekdays TEXT NOT NULL,
    opens_at TEXT NOT NULL,
    closes_at TEXT NOT NULL,
    lunch_start TEXT,
    lunch_end TEXT,
    daily_limit INTEGER
);
CREATE TABLE IF NOT EXISTS bookings(id INTEGER PRIMARY KEY,user_id INTEGER REFERENCES users(id),slot_id INTEGER REFERENCES slots(id),quantity INTEGER CHECK(quantity>0),address TEXT,note TEXT,status TEXT,created_at TEXT,total INTEGER);
CREATE TABLE IF NOT EXISTS reviews(id INTEGER PRIMARY KEY,user_id INTEGER REFERENCES users(id),specialist_id INTEGER REFERENCES specialists(id),booking_id INTEGER UNIQUE REFERENCES bookings(id),rating INTEGER CHECK(rating BETWEEN 1 AND 5),content TEXT,status TEXT,created_at TEXT);
CREATE TABLE IF NOT EXISTS searches(id INTEGER PRIMARY KEY,user_id INTEGER REFERENCES users(id),query TEXT,created_at TEXT);
CREATE TABLE IF NOT EXISTS password_reset_tokens(id INTEGER PRIMARY KEY,user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,token_hash TEXT NOT NULL UNIQUE,expires_at TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS password_reset_user ON password_reset_tokens(user_id);
CREATE TABLE IF NOT EXISTS password_reset_requests(id INTEGER PRIMARY KEY,ip_address TEXT NOT NULL,email_hash TEXT NOT NULL,created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS password_reset_rate_ip ON password_reset_requests(ip_address,created_at);
CREATE INDEX IF NOT EXISTS password_reset_rate_email ON password_reset_requests(email_hash,created_at);
CREATE INDEX IF NOT EXISTS booking_slot ON bookings(slot_id,status);
CREATE INDEX IF NOT EXISTS slot_service_start ON slots(service_id,starts_at);
CREATE INDEX IF NOT EXISTS service_specialist ON services(specialist_id);
CREATE TABLE IF NOT EXISTS outgoing_notifications(
    id INTEGER PRIMARY KEY,
    event_key TEXT NOT NULL UNIQUE,
    recipient_id INTEGER NOT NULL REFERENCES users(id),
    booking_id INTEGER REFERENCES bookings(id) ON DELETE CASCADE,
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','retry','delivered','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT,
    last_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);
CREATE INDEX IF NOT EXISTS outgoing_due ON outgoing_notifications(status,next_attempt_at,id);
CREATE TABLE IF NOT EXISTS audit_log(
    id INTEGER PRIMARY KEY,
    actor_id INTEGER REFERENCES users(id),
    action TEXT NOT NULL,
    object_type TEXT NOT NULL,
    object_id INTEGER,
    old_state TEXT,
    new_state TEXT,
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS audit_object ON audit_log(object_type,object_id,id DESC);
CREATE INDEX IF NOT EXISTS audit_actor ON audit_log(actor_id,id DESC);
CREATE TABLE IF NOT EXISTS notification_reminders(
    id INTEGER PRIMARY KEY,
    booking_id INTEGER NOT NULL REFERENCES bookings(id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    due_at TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'scheduled',
    UNIQUE(booking_id,kind)
);

CREATE TABLE IF NOT EXISTS specialist_applications(
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    profession TEXT NOT NULL,
    category TEXT NOT NULL,
    experience INTEGER NOT NULL CHECK(experience BETWEEN 0 AND 80),
    education TEXT NOT NULL,
    skills TEXT NOT NULL,
    bio TEXT NOT NULL,
    location TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','approved','rejected')),
    reason TEXT,
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS one_pending_specialist_application
    ON specialist_applications(user_id) WHERE status='pending';
CREATE INDEX IF NOT EXISTS specialist_application_history ON specialist_applications(user_id,id DESC);

CREATE TABLE IF NOT EXISTS revoked_sessions(
    sid TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS revoked_sessions_expiry ON revoked_sessions(expires_at);
CREATE TABLE IF NOT EXISTS idempotent_operations(
    user_id INTEGER NOT NULL REFERENCES users(id),
    operation TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    response TEXT NOT NULL,
    PRIMARY KEY(user_id,operation,operation_key)
);
CREATE TABLE IF NOT EXISTS seed_meta(name TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS seed_entities(seed_key TEXT PRIMARY KEY,table_name TEXT NOT NULL,entity_id INTEGER NOT NULL);
"""

NOTIFICATIONS_TABLE = """
CREATE TABLE notifications(
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    booking_id INTEGER REFERENCES bookings(id) ON DELETE CASCADE,
    service_id INTEGER REFERENCES services(id) ON DELETE CASCADE,
    specialist_application_id INTEGER REFERENCES specialist_applications(id) ON DELETE CASCADE,
    support_request_id INTEGER REFERENCES support_requests(id),
    payment_id TEXT REFERENCES booking_payments(id),
    event TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL,
    is_read INTEGER NOT NULL DEFAULT 0 CHECK(is_read IN (0,1)),
    CHECK(
        (booking_id IS NOT NULL AND service_id IS NULL AND specialist_application_id IS NULL
            AND support_request_id IS NULL AND (
                (payment_id IS NULL AND event IN ('confirmed','cancelled','completed'))
                OR (payment_id IS NOT NULL AND event IN ('payment_pending','payment_succeeded',
                    'payment_canceled','payment_failed','refund_pending','refund_succeeded','refund_canceled'))))
        OR
        (payment_id IS NULL AND booking_id IS NULL AND service_id IS NOT NULL AND specialist_application_id IS NULL
            AND support_request_id IS NULL AND event IN ('service_approved','service_rejected'))
        OR
        (payment_id IS NULL AND booking_id IS NULL AND service_id IS NULL AND specialist_application_id IS NOT NULL
            AND support_request_id IS NULL AND event IN ('specialist_approved','specialist_rejected'))
        OR
        (payment_id IS NULL AND booking_id IS NULL AND service_id IS NULL AND specialist_application_id IS NULL
            AND support_request_id IS NOT NULL AND event IN ('support_created','support_resolved'))
        OR
        (payment_id IS NULL AND booking_id IS NULL AND service_id IS NULL AND specialist_application_id IS NULL
            AND support_request_id IS NULL AND event IN ('specialist_revoked','admin_message'))
    ),
    UNIQUE(user_id,payment_id,event),
    UNIQUE(user_id,specialist_application_id),
    UNIQUE(user_id,support_request_id,event)
)
"""


def migrate_service_moderation(connection):
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(services)')}
    if 'moderation_status' not in columns:
        connection.execute("""ALTER TABLE services ADD COLUMN moderation_status TEXT NOT NULL
            DEFAULT 'approved' CHECK(moderation_status IN ('pending','approved','rejected'))""")
    if 'moderation_reason' not in columns:
        connection.execute('ALTER TABLE services ADD COLUMN moderation_reason TEXT')

    for name, definition in (
        ('deleted', 'INTEGER NOT NULL DEFAULT 0'),
        ('draft', 'TEXT'),
        ('draft_status', 'TEXT'),
        ('draft_reason', 'TEXT'),
        ('revision', 'INTEGER NOT NULL DEFAULT 0'),
    ):
        if name not in columns:
            connection.execute(f'ALTER TABLE services ADD COLUMN {name} {definition}')
    booking_columns = {row['name'] for row in connection.execute('PRAGMA table_info(bookings)')}
    if 'cancel_reason' not in booking_columns:
        connection.execute('ALTER TABLE bookings ADD COLUMN cancel_reason TEXT')


def migrate_service_phones(connection):
    if not connection.execute("INSERT OR IGNORE INTO seed_meta(name,value) VALUES('russian_service_phones','1')").rowcount:
        return
    for row in connection.execute('SELECT id,contact_phone,draft FROM services'):
        phone = row['contact_phone']
        if phone and (normalized := normalize_phone(phone)) and normalized != phone:
            connection.execute('UPDATE services SET contact_phone=? WHERE id=?', (normalized, row['id']))
        draft = json.loads(row['draft']) if row['draft'] else {}
        phone = draft.get('contact_phone')
        if phone and (normalized := normalize_phone(phone)) and normalized != phone:
            draft['contact_phone'] = normalized
            connection.execute('UPDATE services SET draft=? WHERE id=?', (json.dumps(draft, ensure_ascii=False), row['id']))


def migrate_booking_details(connection):
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(services)')}
    for name in ('service_address', 'contact_phone', 'contact_instructions'):
        if name not in columns:
            connection.execute(f'ALTER TABLE services ADD COLUMN {name} TEXT')
    booking_columns = {row['name'] for row in connection.execute('PRAGMA table_info(bookings)')}
    if 'service_details' not in booking_columns:
        connection.execute('ALTER TABLE bookings ADD COLUMN service_details TEXT')
    if 'address_source' not in booking_columns:
        connection.execute("""ALTER TABLE bookings ADD COLUMN address_source TEXT
            CHECK(address_source IN ('manual','geocoded'))""")


def migrate_notifications(connection):
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(notifications)')}
    schema = connection.execute("SELECT sql FROM sqlite_master WHERE name='notifications'").fetchone()
    if columns and ('support_request_id' not in columns or 'specialist_application_id' not in columns or
                    'payment_id' not in columns or 'admin_message' not in schema['sql'] or
                    'UNIQUE(user_id,service_id)' in schema['sql']):
        connection.execute('ALTER TABLE notifications RENAME TO previous_notifications')
        connection.execute(NOTIFICATIONS_TABLE)
        fields = 'id,user_id,booking_id,event,message,created_at,is_read'
        for field in ('service_id', 'specialist_application_id', 'support_request_id', 'payment_id'):
            if field in columns:
                fields += ',' + field
        connection.execute(f"INSERT INTO notifications({fields}) SELECT {fields} FROM previous_notifications")
        connection.execute('DROP TABLE previous_notifications')
    elif not columns:
        connection.execute(NOTIFICATIONS_TABLE)
    connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS notification_booking_event
        ON notifications(user_id,booking_id,event) WHERE payment_id IS NULL''')
    connection.execute('CREATE INDEX IF NOT EXISTS notification_inbox ON notifications(user_id,id DESC)')


PEOPLE = [('Алексей Морозов',
  'Сантехник',
  'Дом и ремонт',
  12,
  'Колледж архитектуры и строительства, инженерные системы',
  'Сантехника,Поиск протечек,Монтаж оборудования',
  'Помогу вернуть дому комфорт. Аккуратно устраняю протечки, устанавливаю сантехнику и всегда объясняю, что '
  'и зачем делаю.',
  'photo-1500648767791-00dcc994a43e',
  'Киров · выезд по городу'),
 ('Михаил Волков',
  'Электрик',
  'Дом и ремонт',
  9,
  'ВятГУ, электроэнергетика',
  'Электромонтаж,Диагностика,Умный дом',
  'От одной розетки до домашнего освещения. Работаю внимательно и оставляю после себя порядок.',
  'photo-1560250097-0b93528c311a',
  'Киров · выезд по городу'),
 ('Мария Соколова',
  'Стилист по волосам',
  'Красота',
  7,
  'Академия парикмахерского искусства, колористика',
  'Стрижки,Укладки,Уход за волосами',
  'Нахожу форму и стиль, которые подходят именно вам. Спокойная атмосфера, внимание к деталям и вашим '
  'пожеланиям.',
  'photo-1580489944761-15a19d654956',
  'Киров · ул. Ленина, 54'),
 ('Анна Лебедева',
  'Преподаватель английского',
  'Обучение',
  8,
  'ВятГУ, лингвистика; сертификат CELTA',
  'Разговорный английский,Подготовка к экзаменам,Speaking club',
  'Помогаю заговорить уверенно. Живые темы, понятные объяснения и занятия в вашем темпе — онлайн и в '
  'небольших группах.',
  'photo-1438761681033-6461ffad8d80',
  'Онлайн · Киров'),
 ('Дмитрий Орлов',
  'Массажист',
  'Здоровье',
  6,
  'Кировский медицинский колледж, курсы оздоровительного массажа',
  'Расслабляющий массаж,Восстановление,Забота о теле',
  'Бережный оздоровительный массаж для отдыха после насыщенной недели. При медицинских жалобах рекомендую '
  'консультацию врача.',
  'photo-1519085360753-af0119f7cbe7',
  'Киров · ул. Карла Маркса, 18'),
 ('Елена Павлова',
  'Фотограф',
  'Мероприятия',
  10,
  'Школа фотографии, портрет и композиция',
  'Портреты,Семейные съёмки,Мастер-классы',
  'Сохраняю настоящие эмоции в кадре и учу видеть красоту в повседневном. Приглашаю на съёмки и практические '
  'мастер-классы.',
  'photo-1494790108377-be9c29b29330',
  'Киров · студия «Свет»')]

SERVICES = [(1, 'Устранение протечки', 1500, 60, 'Выезд'),
 (1, 'Установка смесителя', 2200, 90, 'Выезд'),
 (2, 'Диагностика электрики', 1800, 60, 'Выезд'),
 (2, 'Установка розетки', 1200, 60, 'Выезд'),
 (3, 'Стрижка и укладка', 2500, 90, 'У специалиста'),
 (3, 'Вечерняя укладка', 2000, 60, 'У специалиста'),
 (4, 'Английский индивидуально', 1600, 60, 'Онлайн'),
 (4, 'Разговорный клуб', 700, 90, 'Группа'),
 (5, 'Расслабляющий массаж', 2800, 60, 'У специалиста'),
 (6, 'Портретная фотосессия', 5000, 60, 'У специалиста'),
 (6, 'Мастер-класс по фотографии', 1200, 120, 'Группа')]

DEMO_SERVICE_ADDRESSES = {
    3: 'Киров, вымышленная ул. Локонная, 14',
    4: 'Киров, вымышленная ул. Словарная, 7',
    5: 'Киров, вымышленный пер. Тишины, 5',
    6: 'Киров, вымышленная ул. Фотокадров, 21',
}
DEMO_CONTACT_INSTRUCTIONS = 'Демонстрационная услуга. Запись используется для знакомства с сервисом.'


def ensure(connection, key, table, match, values, preferred_id=None):
    """Match old installs by natural key, then use persistent IDs to keep edits.

    The SQL identifiers are constants from this module, never request input.
    Occupied preferred IDs belong to existing data and are not overwritten.
    """
    tracked = connection.execute('SELECT entity_id FROM seed_entities WHERE seed_key=?', (key,)).fetchone()
    if tracked:
        row = connection.execute(f'SELECT id FROM {table} WHERE id=?', (tracked['entity_id'],)).fetchone()
        if row:
            return row['id']
        preferred_id = tracked['entity_id']
    where = ' AND '.join(f'{column} IS ?' for column in match)
    row = connection.execute(f'SELECT id FROM {table} WHERE {where} ORDER BY id LIMIT 1', tuple(match.values())).fetchone()
    if row:
        ident = row['id']
    else:
        values = dict(values() if callable(values) else values)
        if preferred_id is not None and not connection.execute(f'SELECT id FROM {table} WHERE id=?', (preferred_id,)).fetchone():
            values['id'] = preferred_id
        columns = ','.join(values)
        placeholders = ','.join('?' for _ in values)
        ident = connection.execute(f'INSERT INTO {table}({columns}) VALUES({placeholders})', tuple(values.values())).lastrowid
    connection.execute('''INSERT INTO seed_entities(seed_key,table_name,entity_id) VALUES(?,?,?)
        ON CONFLICT(seed_key) DO UPDATE SET table_name=excluded.table_name,entity_id=excluded.entity_id''', (key, table, ident))
    return ident


def initialize_database(connection, current_time, demo_mode):
    connection.executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
    mode = 'demo' if demo_mode else 'ordinary'
    previous = connection.execute("SELECT value FROM seed_meta WHERE name='database_mode'").fetchone()
    if previous and previous['value'] != mode:
        raise ValueError('База создана для другого режима работы')
    if demo_mode and not previous and connection.execute(
            'SELECT 1 FROM users UNION ALL SELECT 1 FROM specialists LIMIT 1').fetchone():
        raise ValueError('Для демо укажите новый файл SQLite. Существующую базу сохраните отдельно.')
    connection.execute("INSERT OR IGNORE INTO seed_meta(name,value) VALUES('database_mode',?)", (mode,))
    for table, field, definition in (
        ('users', 'session_version', 'INTEGER NOT NULL DEFAULT 0'),
        ('users', 'username', 'TEXT'), ('users', 'avatar', 'TEXT'), ('specialists', 'deleted', 'INTEGER NOT NULL DEFAULT 0'),
        ('specialists', 'booking_phone', 'TEXT')
    ):
        if field not in {row['name'] for row in connection.execute(f'PRAGMA table_info({table})')}:
            connection.execute(f'ALTER TABLE {table} ADD COLUMN {field} {definition}')
    for row in connection.execute("SELECT id,email FROM users WHERE username IS NULL AND role!='deleted' ORDER BY id"):
        username = available_username(connection, row['email'], f"user{row['id']}")
        connection.execute('UPDATE users SET username=? WHERE id=?', (username, row['id']))
    connection.execute('CREATE UNIQUE INDEX IF NOT EXISTS users_username_nocase ON users(username COLLATE NOCASE)')
    connection.execute('CREATE INDEX IF NOT EXISTS users_email_nocase ON users(email COLLATE NOCASE)')
    slot_columns = {row['name'] for row in connection.execute('PRAGMA table_info(slots)')}
    if 'specialist_id' in slot_columns:
        conflicts = connection.execute('''SELECT s.id FROM slots s LEFT JOIN services v ON v.id=s.service_id
            LEFT JOIN specialists p ON p.id=v.specialist_id
            WHERE p.id IS NULL OR s.specialist_id IS NOT v.specialist_id ORDER BY s.id LIMIT 10''').fetchall()
        if conflicts:
            ids = ', '.join(str(row['id']) for row in conflicts)
            raise ValueError(f'В слотах расходятся данные о специалисте или отсутствует услуга. Проверьте слоты: {ids}')
        connection.execute('DROP INDEX IF EXISTS slot_specialist')
        connection.execute('ALTER TABLE slots DROP COLUMN specialist_id')
        if connection.execute('PRAGMA foreign_key_check').fetchone():
            raise ValueError('Нарушена ссылочная целостность SQLite. Проверьте базу перед обновлением.')
    if 'booking_mode' not in slot_columns:
        connection.execute("ALTER TABLE slots ADD COLUMN booking_mode TEXT NOT NULL DEFAULT 'manual'")
    if 'ends_at' not in slot_columns:
        connection.execute('ALTER TABLE slots ADD COLUMN ends_at TEXT')
    migrate_service_moderation(connection)
    duplicates = connection.execute('''SELECT user_id,slot_id,group_concat(id) ids FROM bookings
        WHERE status='confirmed' GROUP BY user_id,slot_id HAVING count(*)>1 LIMIT 10''').fetchall()
    if duplicates:
        conflicts = ', '.join(f"user={row['user_id']} slot={row['slot_id']} bookings={row['ids']}" for row in duplicates)
        raise ValueError('Найдены дубли активных записей. Сверьте историю и платежи до миграции: ' + conflicts)
    connection.execute('''CREATE UNIQUE INDEX IF NOT EXISTS booking_active_user_slot
        ON bookings(user_id,slot_id) WHERE status='confirmed' ''')
    migrate_booking_details(connection)
    migrate_terms = migrate_booking_terms(connection)
    if 'reserved_start' not in {row['name'] for row in connection.execute('PRAGMA table_info(bookings)')}:
        connection.execute('ALTER TABLE bookings ADD COLUMN reserved_start TEXT')
    enforce_profile_and_review_constraints(connection)
    migrate_service_phones(connection)
    initialize_support(connection)
    connection.execute(PAYMENT_SCHEMA)
    connection.execute('CREATE INDEX IF NOT EXISTS payment_by_booking ON booking_payments(booking_id)')
    connection.execute('CREATE INDEX IF NOT EXISTS payment_due ON booking_payments(shop_id,next_check_at)')
    migrate_notifications(connection)
    initialize_categories(connection)
    if demo_mode:
        seed_demo(connection, current_time)
    backfill_categories(connection)
    backfill_profile_groups(connection)
    if migrate_terms:
        backfill_booking_terms(connection)


def seed_demo(connection, current_time):
    # Fill pre-existing fixtures once so cleared or edited contacts stay as set on later starts.
    upgrade_contacts = connection.execute(
        "INSERT OR IGNORE INTO seed_meta(name,value) VALUES('sample_service_contacts','1')"
    ).rowcount == 1
    specialist_ids = {}
    for index, person in enumerate(PEOPLE, 1):
        keys = ['name','profession','category','experience','education','skills','bio']
        values = dict(zip(keys, person[:7]))
        values.update(photo=f'/static/photos/{index}.jpg', location=DEMO_SERVICE_ADDRESSES.get(index, person[8]),
                      category_group_id=profile_group(connection, person[2]))
        specialist_ids[index] = ensure(connection, f'specialist:{index}', 'specialists',
                                       {'name': person[0], 'profession': person[1]}, values, index)
        if upgrade_contacts and values['location'] != person[8]:
            connection.execute('''UPDATE specialists SET location=?
                WHERE id=? AND location=? AND deleted=0''',
                               (values['location'], specialist_ids[index], person[8]))

    deleted_specialists = {row['id'] for row in connection.execute('SELECT id FROM specialists WHERE deleted=1')}
    user_ids = {}
    users = [('Александра Смирнова', 'client', 'client', None), ('Алексей Морозов', 'master', 'master', 1),
             ('Администратор', 'admin', 'admin', None), ('Анна Лебедева', 'teacher', 'master', 4),
             ('Иван Петров', 'ivan', 'client', None)]
    for name, alias, role, specialist in users:
        email = alias + '@svobodno.demo'
        if specialist_ids.get(specialist) in deleted_specialists:
            continue
        user_ids[alias] = ensure(connection, f'user:{alias}', 'users', {'email': email},
            lambda: dict(name=name, username=available_username(connection, email, alias), email=email, role=role, specialist_id=specialist_ids.get(specialist),
                         password=generate_password_hash('Demo2026!')))

    deleted_users = {row['id'] for row in connection.execute("SELECT id FROM users WHERE role='deleted'")}
    service_ids = {}
    for index, (specialist, title, price, duration, mode) in enumerate(SERVICES, 1):
        if specialist_ids[specialist] in deleted_specialists:
            continue
        person = PEOPLE[specialist - 1]
        address = DEMO_SERVICE_ADDRESSES[specialist] if mode in ('У специалиста', 'Группа') else None
        # 555-0100 through 555-0199 are reserved for fictional North American numbers.
        phone = f'+1 (202) 555-{100 + specialist:04d}'
        values = dict(specialist_id=specialist_ids[specialist], title=title, price=price, duration=duration,
                      mode=mode, category_id=active_category_id(connection, infer_category(title, person[1])),
                      service_address=address, contact_phone=phone, contact_instructions=DEMO_CONTACT_INSTRUCTIONS)
        service_ids[index] = ensure(connection, f'service:{index}', 'services',
                                    {'specialist_id': values['specialist_id'], 'title': title}, values, index)
        if upgrade_contacts:
            connection.execute('''UPDATE services SET
                service_address=CASE WHEN service_address IS NULL OR service_address=? THEN ? ELSE service_address END,
                contact_phone=COALESCE(contact_phone,?),
                contact_instructions=COALESCE(contact_instructions,?)
                WHERE id=? AND specialist_id=? AND title=? AND mode=? AND deleted=0''',
                               (person[8], address, phone, DEMO_CONTACT_INSTRUCTIONS, service_ids[index],
                                values['specialist_id'], title, mode))

    anchor_row = connection.execute("SELECT value FROM seed_meta WHERE name='anchor_date'").fetchone()
    if anchor_row:
        anchor = datetime.fromisoformat(anchor_row['value'])
    else:
        # Legacy installs have no manifest. Reuse their original schedule instead
        # of rolling it forward at every startup. The historical sample has its
        # own marker and must not be mistaken for the first scheduled day.
        ids = tuple(service_ids.values())
        existing = connection.execute(f'''SELECT MIN(s.starts_at) start FROM slots s
            WHERE s.booking_mode='manual' AND s.service_id IN ({','.join('?' for _ in ids)})
              AND NOT EXISTS(SELECT 1 FROM bookings b WHERE b.slot_id=s.id
                  AND b.note='Демонстрационная завершённая запись')''', ids).fetchone()['start']
        history = connection.execute(f"""SELECT MIN(s.starts_at) start FROM slots s
            JOIN bookings b ON b.slot_id=s.id
            WHERE s.booking_mode='manual' AND s.service_id IN ({','.join('?' for _ in ids)})
              AND b.note='Демонстрационная завершённая запись'""", ids).fetchone()['start']
        if existing:
            anchor = datetime.fromisoformat(existing) - timedelta(days=1)
        elif history:
            anchor = datetime.fromisoformat(history) + timedelta(days=7)
        else:
            anchor = current_time
        anchor = anchor.replace(hour=0, minute=0, second=0, microsecond=0)
        connection.execute("INSERT INTO seed_meta(name,value) VALUES('anchor_date',?)", (anchor.isoformat(),))

    for index, definition in enumerate(SERVICES, 1):
        _, _, _, _, mode = definition
        if index not in service_ids:
            continue
        service_id = service_ids[index]
        hour = 10 if index in [1, 3, 5, 7, 9, 10] else 14
        for day in range(1, 15):
            start = (anchor + timedelta(days=day)).replace(hour=hour).isoformat(timespec='minutes')
            values = dict(service_id=service_id,
                          starts_at=start, capacity=6 if mode == 'Группа' else 1)
            ensure(connection, f'slot:{index}:{day}', 'slots', {'service_id': service_id, 'starts_at': start, 'booking_mode': 'manual'}, values)

    for specialist, index in [(1, 1), (3, 5), (4, 7), (5, 9), (6, 10), (2, 3)]:
        user_id = user_ids.get('client' if specialist == 1 else 'ivan')
        if index not in service_ids or user_id is None or user_id in deleted_users:
            continue
        start = (anchor - timedelta(days=7)).replace(hour=10).isoformat(timespec='minutes')
        slot_id = ensure(connection, f'history-slot:{index}', 'slots',
                         {'service_id': service_ids[index], 'starts_at': start, 'booking_mode': 'manual'},
                         dict(service_id=service_ids[index], starts_at=start, capacity=1))
        booking_id = ensure(connection, f'history-booking:{index}', 'bookings', {'slot_id': slot_id, 'user_id': user_id},
            dict(user_id=user_id, slot_id=slot_id, quantity=1, address='Киров, ул. Московская, 10',
                 note='Демонстрационная завершённая запись', status='completed', created_at=start, total=SERVICES[index-1][2],
                 service_title=SERVICES[index-1][1], specialist_name=PEOPLE[specialist-1][0],
                 service_duration=SERVICES[index-1][3], service_mode=SERVICES[index-1][4]))
        if specialist != 1:
            ensure(connection, f'history-review:{index}', 'reviews', {'booking_id': booking_id},
                dict(user_id=user_id, specialist_id=specialist_ids[specialist], booking_id=booking_id, rating=5,
                     content='Всё прошло отлично! Внимательное отношение, пунктуальность и отличный результат. Рекомендую.',
                     status='approved', created_at=start[:10]))
    if user_ids['client'] not in deleted_users:
        ensure(connection, 'search:client', 'searches', {'user_id': user_ids['client'], 'query': 'Сантехник'},
               dict(user_id=user_ids['client'], query='Сантехник', created_at=anchor.isoformat(timespec='minutes')))
    connection.execute("INSERT INTO seed_meta(name,value) VALUES('version','1') ON CONFLICT(name) DO UPDATE SET value=excluded.value")
