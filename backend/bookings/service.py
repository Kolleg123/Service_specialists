"""Availability and booking creation under the same SQLite write lock."""
import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta

from backend.bookings.notifications import notify_booking
from backend.bookings.schedule import (BOOKING_WINDOW_DAYS, free_gaps, reserve_first, schedule_for,
                                       schedule_windows)
from backend.moderation.services import BOOKING_PHONE, CONTACT_FIELDS, PUBLIC_DETAILS, PUBLIC_SERVICE


class BookingError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def parse_start(value):
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is not None:
            raise ValueError
        return result
    except (ValueError, TypeError):
        raise BookingError('Некорректная дата слота. Выберите другое время.', 409) from None


def slot_interval(slot):
    start = parse_start(slot['starts_at'])
    try:
        end = parse_start(slot['ends_at']) if slot['ends_at'] else start + timedelta(minutes=slot['duration'])
    except (TypeError, OverflowError):
        raise BookingError('Некорректная длительность слота', 409) from None
    if end <= start:
        raise BookingError('Некорректная длительность слота', 409)
    return start, end


def _occupied_intervals(connection, specialist_id):
    rows = connection.execute("""SELECT s.id,s.starts_at,s.ends_at,s.booking_mode,
        COALESCE(b.service_duration,v.duration) duration FROM bookings b
        JOIN slots s ON s.id=b.slot_id JOIN services v ON v.id=s.service_id
        WHERE v.specialist_id=? AND b.status='confirmed' GROUP BY s.id""", (specialist_id,))
    intervals = []
    for row in rows:
        start, end = slot_interval(row)
        if row['booking_mode'] == 'day':
            start = datetime.combine(start.date(), time.min)
            end = start + timedelta(days=1)
        intervals.append((row['id'], start, end))
    return intervals


def interval_is_free(intervals, start, end, shared_slot=None):
    return all(ident == shared_slot or start >= busy_end or end <= busy_start
               for ident, busy_start, busy_end in intervals)


def check_manual_slot(connection, specialist_id, start, end, *, shared_slot=None):
    manual = connection.execute("""SELECT s.id,s.starts_at,s.ends_at,v.duration
        FROM slots s JOIN services v ON v.id=s.service_id
        WHERE v.specialist_id=? AND v.deleted=0 AND s.active=1 AND s.booking_mode='manual'""",
        (specialist_id,))
    try:
        intervals = [(row['id'], *slot_interval(row)) for row in manual]
        intervals.extend(_occupied_intervals(connection, specialist_id))
    except BookingError:
        raise BookingError('В расписании специалиста обнаружена некорректная дата', 409) from None
    if not interval_is_free(intervals, start, end, shared_slot=shared_slot):
        raise BookingError('Этот интервал пересекается с другим слотом или записью', 409)


def _daily_bookings(connection, specialist_id):
    rows = connection.execute("""SELECT s.starts_at,s.ends_at,s.booking_mode,b.reserved_start,
        COALESCE(b.service_duration,v.duration) duration
        FROM bookings b JOIN slots s ON s.id=b.slot_id JOIN services v ON v.id=s.service_id
        WHERE v.specialist_id=? AND b.status IN ('confirmed','completed')""", (specialist_id,))
    usage, fixed, unassigned = Counter(), set(), defaultdict(list)
    for row in rows:
        start, end = slot_interval(row)
        day = start.date()
        usage[day] += 1
        if row['booking_mode'] != 'day':
            fixed.add((start, end))
        elif row['reserved_start']:
            reserved = parse_start(row['reserved_start'])
            fixed.add((reserved, reserved + timedelta(minutes=row['duration'])))
        else:
            unassigned[day].append((end, start, row['duration']))
    return usage, sorted(fixed), unassigned


def _daily_capacity(start, end, duration, remaining, busy):
    length = timedelta(minutes=duration)
    gaps = list(free_gaps(start, end, busy))
    places = sum((gap_end - gap_start) // length for gap_start, gap_end in gaps)
    first = next((gap_start for gap_start, gap_end in gaps if gap_end - gap_start >= length), None)
    return min(places, remaining), first


def _services(connection, specialist_id, service_id):
    return connection.execute(f'''SELECT v.id,v.title,v.duration,v.mode,v.price,{PUBLIC_DETAILS}
        FROM services v JOIN specialists p ON p.id=v.specialist_id
        WHERE p.id=? AND {PUBLIC_SERVICE} AND (? IS NULL OR v.id=?) ORDER BY v.id''',
        (specialist_id, service_id, service_id)).fetchall()


def _scheduled_slots(connection, schedule, services, current_time, requested_day=None):
    specialist_id = schedule['specialist_id']
    mode = schedule['mode']
    if mode == 'day':
        usage, fixed, unassigned = _daily_bookings(connection, specialist_id)
    else:
        intervals = _occupied_intervals(connection, specialist_id)
    first_day = current_time.date()
    last_day = first_day + timedelta(days=BOOKING_WINDOW_DAYS - 1)
    if requested_day is not None and not first_day <= requested_day <= last_day:
        return
    days = [requested_day] if requested_day else (first_day + timedelta(days=d) for d in range(BOOKING_WINDOW_DAYS))
    for day in days:
        date_key = day.isoformat()
        limit, busy = 1, None
        if mode == 'day':
            limit = schedule['daily_limit'] - usage[day]
            if limit <= 0:
                continue
            busy = fixed.copy()
            # Legacy day requests have a window but no internal allocation.
            # Fit them inside their original windows before accepting new ones.
            if not all(duration > 0 and reserve_first(busy, start, end, timedelta(minutes=duration)) is not None
                       for end, start, duration in sorted(unassigned[day])):
                continue
        slots = []
        for service in services:
            for start, end in schedule_windows(schedule, day, service['duration']):
                if start <= current_time:
                    continue
                remaining, reserved = 1, None
                if mode == 'day':
                    remaining, reserved = _daily_capacity(start, end, service['duration'], limit, busy)
                    if remaining <= 0:
                        continue
                elif not interval_is_free(intervals, start, end):
                    continue
                slot = dict(id=None, specialist_id=specialist_id, service_id=service['id'],
                            service=service['title'], starts_at=start.isoformat(timespec='minutes'),
                            ends_at=end.isoformat(timespec='minutes'), date=date_key, booking_mode=mode,
                            capacity=1, active=1, remaining=remaining, mode=service['mode'],
                            price=service['price'], duration=service['duration'],
                            service_address=service['service_address'],
                            has_contact=bool(service['has_contact']))
                if reserved is not None and requested_day is not None:
                    slot['reserved_start'] = reserved.isoformat(timespec='seconds')
                slots.append(slot)
        yield from sorted(slots, key=lambda slot: slot['starts_at'])


def _manual_slots(connection, specialist_id, current_time, service_id):
    rows = connection.execute(f'''SELECT s.*,v.specialist_id,v.title service,v.duration,v.price,v.mode,{PUBLIC_DETAILS},
        s.capacity-COALESCE((SELECT SUM(b.quantity) FROM bookings b
            WHERE b.slot_id=s.id AND b.status='confirmed'),0) remaining
        FROM slots s JOIN services v ON s.service_id=v.id
        JOIN specialists p ON p.id=v.specialist_id
        WHERE v.specialist_id=? AND s.booking_mode='manual' AND s.active=1 AND {PUBLIC_SERVICE}
          AND (? IS NULL OR v.id=?) ORDER BY s.starts_at''', (specialist_id, service_id, service_id))
    intervals = None
    for row in rows:
        try:
            if intervals is None:
                intervals = _occupied_intervals(connection, specialist_id)
            start, end = slot_interval(row)
            if start <= current_time:
                continue
            slot = dict(row)
            if not interval_is_free(intervals, start, end, shared_slot=slot['id']):
                slot['remaining'] = 0
            yield slot
        except BookingError:
            continue


def available_slots(connection, specialist_id, current_time, service_id=None):
    schedule = schedule_for(connection, specialist_id)
    if schedule is None:
        return _manual_slots(connection, specialist_id, current_time, service_id)
    services = _services(connection, specialist_id, service_id)
    return _scheduled_slots(connection, schedule, services, current_time) if services else iter(())


def _select_scheduled_slot(connection, service_id, data, current_time):
    try:
        day = date.fromisoformat(data.get('date'))
        if day.isoformat() != data['date']:
            raise ValueError
    except (TypeError, ValueError):
        raise BookingError('Укажите дату в формате ГГГГ-ММ-ДД') from None
    mode = data['booking_mode']
    specialist = connection.execute('SELECT specialist_id FROM services WHERE id=?', (service_id,)).fetchone()
    if specialist:
        specialist_id = specialist['specialist_id']
        schedule = schedule_for(connection, specialist_id)
        if schedule and schedule['mode'] == mode:
            services = _services(connection, specialist_id, service_id)
            for slot in _scheduled_slots(connection, schedule, services, current_time, day):
                if mode == 'day' or data.get('starts_at') == slot['starts_at']:
                    return slot
    raise BookingError('Выбранная дата или время больше недоступны. Обновите расписание.', 409)


def _persist_slot(connection, slot):
    keys = ('service_id', 'booking_mode', 'starts_at', 'ends_at')
    values = tuple(slot[key] for key in keys)
    existing = connection.execute('''SELECT id FROM slots WHERE service_id=?
        AND booking_mode=? AND starts_at=? AND ends_at=?''', values).fetchone()
    if existing:
        return existing['id']
    return connection.execute('''INSERT INTO slots
        (service_id,booking_mode,starts_at,ends_at,capacity) VALUES(?,?,?,?,1)''', values).lastrowid


def create_booking(connection, user_id, data, clock, validate_address):
    # The caller holds a write transaction across replay lookup, capacity and notifications.
    qty = data.get('quantity', 1)
    if type(qty) is not int or not 1 <= qty <= 50:
        raise BookingError('Количество мест должно быть от 1 до 50')
    mode = data.get('booking_mode', 'manual')
    if mode not in ('manual', 'time', 'day'):
        raise BookingError('Неизвестный режим записи')
    slot_id, service_id = data.get('slot_id'), data.get('service_id')
    if mode == 'manual' and (type(slot_id) is not int or not 1 <= slot_id < 2**63):
        raise BookingError('Укажите корректный слот записи')
    if (mode != 'manual' or service_id is not None) and (type(service_id) is not int or not 1 <= service_id < 2**63):
        raise BookingError('Укажите корректную услугу')
    address, note = data.get('address', ''), data.get('note', '')
    if not isinstance(address, str) or not isinstance(note, str):
        raise BookingError('Адрес и комментарий должны быть текстом')
    address, note = address.strip(), note.strip()
    if len(address) > 250 or len(note) > 1000:
        raise BookingError('Слишком длинный адрес или комментарий')

    user = connection.execute("SELECT specialist_id FROM users WHERE id=? AND role IN ('client','master')",
                              (user_id,)).fetchone()
    if not user:
        raise BookingError('Войдите в личный кабинет', 401)
    current_time = clock()
    if mode == 'manual':
        slot = connection.execute(f'''SELECT s.*,v.specialist_id,v.mode,v.price,v.duration,v.service_address FROM slots s
            JOIN services v ON v.id=s.service_id JOIN specialists p ON p.id=v.specialist_id
            WHERE s.id=? AND s.active=1 AND s.booking_mode='manual' AND {PUBLIC_SERVICE}''',
            (slot_id,)).fetchone()
        if not slot or schedule_for(connection, slot['specialist_id']) is not None:
            raise BookingError('Это время больше недоступно. Выберите другой слот.', 409)
        start, end = slot_interval(slot)
        if start <= current_time:
            raise BookingError('Дата записи уже прошла. Выберите другое время.', 409)
        if service_id is not None and service_id != slot['service_id']:
            raise BookingError('Услуга изменилась. Заново выберите дату и время.', 409)
        if not interval_is_free(_occupied_intervals(connection, slot['specialist_id']), start, end, shared_slot=slot_id):
            raise BookingError('Мастер уже занят в этом интервале. Выберите другое время.', 409)
    else:
        if qty != 1:
            raise BookingError('По рабочему расписанию доступно одно место на запись')
        slot = _select_scheduled_slot(connection, service_id, data, current_time)
        if mode == 'day' and connection.execute('''SELECT 1 FROM bookings b JOIN slots s ON s.id=b.slot_id
            WHERE b.user_id=? AND b.status='confirmed' AND s.service_id=? AND substr(s.starts_at,1,10)=?''',
            (user_id, service_id, slot['date'])).fetchone():
            raise BookingError('Вы уже записаны на эту услугу на выбранную дату', 409)

    if user['specialist_id'] == slot['specialist_id']:
        raise BookingError('Записаться на собственную услугу нельзя', 403)
    for key in ('starts_at', 'ends_at', 'duration', 'price', 'mode', 'service_address'):
        if key in data and data[key] != slot[key]:
            raise BookingError('Условия записи изменились. Проверьте услугу и время заново.', 409)
    if slot['mode'] == 'Выезд':
        address, address_source = validate_address(address, data.get('address_token'))
    else:
        address, address_source = '', None
    if mode == 'manual':
        used = connection.execute('''SELECT COALESCE(SUM(quantity),0) FROM bookings
            WHERE slot_id=? AND status='confirmed' ''', (slot_id,)).fetchone()[0]
        if used + qty > slot['capacity']:
            message = ('Этот слот уже занят. Выберите другое время.' if slot['capacity'] == 1
                       else 'Недостаточно свободных мест в группе. Выберите другое время или количество участников.')
            raise BookingError(message, 409)
        if connection.execute('''SELECT 1 FROM bookings WHERE slot_id=? AND user_id=?
            AND status='confirmed' ''', (slot_id, user_id)).fetchone():
            raise BookingError('Вы уже записаны на это время', 409)
    else:
        slot_id = _persist_slot(connection, slot)
    service = connection.execute(f'''SELECT v.title,v.mode,v.service_address,{BOOKING_PHONE} contact_phone,
        v.contact_instructions,p.name specialist_name FROM services v
        JOIN specialists p ON p.id=v.specialist_id WHERE v.id=?''', (slot['service_id'],)).fetchone()
    details = {key: service[key] for key in ('mode', *CONTACT_FIELDS)}
    duration = slot['duration'] if mode != 'manual' else round((end - start).total_seconds() / 60)
    booking_id = connection.execute('''INSERT INTO bookings
        (user_id,slot_id,quantity,address,address_source,note,status,created_at,total,service_details,
         service_title,specialist_name,service_duration,service_mode,reserved_start)
        VALUES(?,?,?,?,?,?,'confirmed',?,?,?,?,?,?,?,?)''',
        (user_id, slot_id, qty, address, address_source, note, current_time.isoformat(timespec='seconds'),
         slot['price'] * qty, json.dumps(details, ensure_ascii=False), service['title'],
         service['specialist_name'], duration, service['mode'],
         slot.get('reserved_start') if mode == 'day' else None)).lastrowid
    notify_booking(connection, booking_id, 'confirmed', current_time)
    return booking_id
