"""Preserve booking terms and add constraints without rebuilding SQLite tables."""


def migrate_booking_terms(connection):
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(bookings)')}
    added = False
    for name, kind in (
        ('service_title', 'TEXT'), ('specialist_name', 'TEXT'),
        ('service_duration', 'INTEGER'), ('service_mode', 'TEXT'),
    ):
        if name not in columns:
            connection.execute(f'ALTER TABLE bookings ADD COLUMN {name} {kind}')
            added = True
    return added


def backfill_booking_terms(connection):
    # Older bookings may already have changed with their service. Only freeze
    # what the database still knows, including previously stored slot lengths.
    connection.execute("""UPDATE bookings AS b SET
        service_title=COALESCE(b.service_title,v.title),
        specialist_name=COALESCE(b.specialist_name,p.name),
        service_duration=COALESCE(b.service_duration,
            CASE WHEN s.booking_mode!='day' AND s.ends_at IS NOT NULL
                 THEN CAST(ROUND((julianday(s.ends_at)-julianday(s.starts_at))*1440) AS INTEGER) END,
            v.duration),
        service_mode=COALESCE(b.service_mode,
            CASE WHEN json_valid(b.service_details) THEN json_extract(b.service_details,'$.mode') END,
            v.mode)
        FROM slots s JOIN services v ON v.id=s.service_id JOIN specialists p ON p.id=v.specialist_id
        WHERE s.id=b.slot_id AND (b.service_title IS NULL OR b.specialist_name IS NULL
            OR b.service_duration IS NULL OR b.service_mode IS NULL)""")


def enforce_profile_and_review_constraints(connection):
    if not connection.execute("""SELECT 1 FROM sqlite_master WHERE type='index'
        AND name='one_account_per_specialist'""").fetchone():
        duplicates = connection.execute("""SELECT specialist_id,group_concat(id) accounts FROM users
            WHERE specialist_id IS NOT NULL GROUP BY specialist_id HAVING count(*)>1 LIMIT 10""").fetchall()
        if duplicates:
            ids = ', '.join(f"{row['specialist_id']} (accounts {row['accounts']})" for row in duplicates)
            raise ValueError(f'На профили специалистов ссылаются несколько аккаунтов: {ids}')
        connection.execute("""CREATE UNIQUE INDEX one_account_per_specialist
            ON users(specialist_id) WHERE specialist_id IS NOT NULL""")
    invalid = connection.execute("""SELECT id FROM reviews
        WHERE typeof(rating)!='integer' OR rating NOT BETWEEN 1 AND 5 ORDER BY id LIMIT 10""").fetchall()
    if invalid:
        ids = ', '.join(str(row['id']) for row in invalid)
        raise ValueError(f'Найдены отзывы без целой оценки от 1 до 5. Проверьте отзывы: {ids}')
    for event in ('INSERT', 'UPDATE OF rating'):
        name = event.split()[0].lower()
        connection.execute(f"""CREATE TRIGGER IF NOT EXISTS reviews_rating_{name}
            BEFORE {event} ON reviews
            WHEN typeof(NEW.rating)!='integer' OR NEW.rating NOT BETWEEN 1 AND 5
            BEGIN SELECT RAISE(ABORT, 'rating must be an integer from 1 to 5'); END""")
