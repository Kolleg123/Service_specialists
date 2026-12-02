"""Idempotent reminder scheduling for upcoming confirmed bookings."""
from datetime import datetime, timedelta
from backend.notifications_delivery import enqueue


def schedule_reminders(connection, current_time, lead_minutes=(1440, 60)):
    if not connection.in_transaction:
        connection.execute('BEGIN IMMEDIATE')
    window_end = current_time + timedelta(days=2)
    rows = connection.execute("""SELECT b.id,b.user_id,s.starts_at,b.status,COALESCE(b.service_title,v.title) title
        FROM bookings b JOIN slots s ON s.id=b.slot_id JOIN services v ON v.id=s.service_id
        WHERE b.status='confirmed' AND julianday(s.starts_at)>julianday(?)
          AND julianday(s.starts_at)<=julianday(?)
        ORDER BY s.starts_at""", (current_time.isoformat(), window_end.isoformat())).fetchall()
    created = 0
    for booking in rows:
        start = datetime.fromisoformat(booking[2])
        for minutes in lead_minutes:
            due = start - timedelta(minutes=minutes)
            if due < current_time:
                continue
            kind = f'reminder_{minutes}m'
            key = f'booking:{booking[0]}:{kind}'
            before = connection.total_changes
            enqueue(connection, key, booking[1], kind,
                    f'Напоминание о записи: {booking[4]} — {start:%d.%m.%Y %H:%M}',
                    due.isoformat(timespec='seconds'), booking_id=booking[0])
            created += connection.total_changes - before
    return created
