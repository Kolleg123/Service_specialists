"""List future schedule conflicts from an existing SQLite file, opened read-only."""
import argparse
from collections import defaultdict
from datetime import timedelta
from pathlib import Path
import sqlite3

from app import now
from backend.bookings.schedule import reserve_first
from backend.bookings.service import BookingError, parse_start, slot_interval


def find_conflicts(connection, current_time):
    intervals, daily, issues = defaultdict(list), defaultdict(list), []
    for row in connection.execute("""SELECT s.id,s.booking_mode,s.starts_at,s.ends_at,s.capacity,
        v.specialist_id,COALESCE(b.service_duration,v.duration) duration,b.id booking_id,
        b.quantity,b.reserved_start
        FROM slots s JOIN services v ON v.id=s.service_id
        LEFT JOIN bookings b ON b.slot_id=s.id AND b.status='confirmed'
        WHERE b.id IS NOT NULL OR (s.booking_mode='manual' AND s.active=1 AND v.deleted=0)
        ORDER BY s.id,b.id"""):
        ident, specialist = row['id'], row['specialist_id']
        try:
            start, end = slot_interval(row)
            if end <= start or type(row['duration']) is not int or row['duration'] <= 0:
                raise ValueError
            if end <= current_time:
                continue
            if row['booking_mode'] == 'day':
                length = timedelta(minutes=row['duration'])
                reserved = parse_start(row['reserved_start']) if row['reserved_start'] else None
                if reserved is None:
                    daily[specialist].append((end, start, length, row['booking_id']))
                    continue
                if not start <= reserved <= end - length:
                    raise ValueError
                start, end = reserved, reserved + length
        except (BookingError, ValueError, TypeError, OverflowError):
            issues.append(f'Некорректный интервал: специалист {specialist}, слот {ident}')
            continue
        intervals[specialist].append((start, end, ident, row['booking_id'], row['quantity'], row['capacity'], row['booking_mode']))

    for specialist, rows in intervals.items():
        places = defaultdict(int)
        for _, _, slot_id, booking_id, qty, capacity, mode in rows:
            if booking_id is not None and mode != 'day':
                places[slot_id] += qty
                if places[slot_id] > capacity:
                    issues.append(f'Превышено число мест: специалист {specialist}, слот {slot_id}')

        # Group bookings on one slot represent one meeting; distinct day
        # bookings sharing the date row still have separate reservations.
        unique = sorted({(start, end, slot_id, booking_id if mode == 'day' else 0)
                         for start, end, slot_id, booking_id, _, _, mode in rows})
        for i, (_, end, first, _) in enumerate(unique):
            for j in range(i + 1, len(unique)):
                other_start, _, second, _ = unique[j]
                if other_start >= end:
                    break
                issues.append(f'Пересечение: специалист {specialist}, слоты {first} и {second}')

    for specialist, requests in daily.items():
        fixed = sorted({(start, end) for start, end, _, booking_id, *_ in intervals[specialist]
                        if booking_id is not None})
        for end, start, length, booking_id in sorted(requests):
            if reserve_first(fixed, start, end, length) is None:
                issues.append(f'Запись на день не помещается: специалист {specialist}, запись {booking_id}')
    return sorted(set(issues))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    args = parser.parse_args()
    with sqlite3.connect(args.database.resolve().as_uri() + '?mode=ro', uri=True) as connection:
        connection.row_factory = sqlite3.Row
        conflicts = find_conflicts(connection, now())
    print('\n'.join(conflicts) if conflicts else 'Будущих конфликтов расписания не найдено')
    return bool(conflicts)


if __name__ == '__main__':
    raise SystemExit(main())
