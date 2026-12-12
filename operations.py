"""Isolated short-stay domain pilot. No production database access."""
import sqlite3
from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP

SCHEMA = """
CREATE TABLE IF NOT EXISTS properties (
  id INTEGER PRIMARY KEY, address TEXT NOT NULL UNIQUE, licence TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookings (
  id INTEGER PRIMARY KEY, property_id INTEGER NOT NULL REFERENCES properties(id),
  platform TEXT NOT NULL, account TEXT NOT NULL,
  checkin TEXT NOT NULL, checkout TEXT NOT NULL, total_cents INTEGER NOT NULL,
  cleaning_cents INTEGER NOT NULL, currency TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT '已预订',
  CHECK(checkout > checkin),
  CHECK(total_cents >= cleaning_cents AND cleaning_cents >= 0)
);
"""


def connect(path):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)
    return db


def weekly_period(day):
    last_friday = day - timedelta(days=(day.weekday() - 4) % 7)
    return last_friday, last_friday + timedelta(days=6)


def revenue_report(db, start, end):
    if end < start:
        raise ValueError("结束日期须等于或晚于起始日期")
    exclusive_end = end + timedelta(days=1)
    rows = db.execute("""
        SELECT b.*, p.address FROM bookings b
        JOIN properties p ON p.id=b.property_id
        WHERE status <> '已取消' AND checkin < ? AND checkout > ?
        ORDER BY checkin, b.id
    """, (exclusive_end.isoformat(), start.isoformat()))
    totals = {}
    details = []
    for row in rows:
        arrive, leave = date.fromisoformat(row['checkin']), date.fromisoformat(row['checkout'])
        total_nights = (leave - arrive).days
        nights = (min(leave, exclusive_end) - max(arrive, start)).days
        cents = int((Decimal(row['total_cents'] - row['cleaning_cents']) * nights
                     / total_nights).quantize(Decimal('1'), rounding=ROUND_HALF_UP))
        details.append(dict(id=row['id'], address=row['address'], platform=row['platform'],
                            total_nights=total_nights, effective_nights=nights,
                            revenue_cents=cents, currency=row['currency']))
        totals[row['currency']] = totals.get(row['currency'], 0) + cents
    return details, totals


CALENDAR_CONTROL_END = date(2027, 3, 31)


def calendar_days(bookings, start, end, *, control_end=CALENDAR_CONTROL_END):
    """Build one property's occupancy for the inclusive display range."""
    if end < start:
        raise ValueError("结束日期须等于或晚于起始日期")
    days = {start + timedelta(days=offset): [] for offset in range((end - start).days + 1)}
    for booking in bookings:
        if booking['status'] == '已取消':
            continue
        arrive = date.fromisoformat(booking['checkin'])
        leave = date.fromisoformat(booking['checkout'])
        summary = {
            'id': booking['id'],
            'tenant_name': booking.get('tenant_name'),
            'checkin': arrive.isoformat(),
            'checkout': leave.isoformat(),
            'nights': (leave - arrive).days,
        }
        day = max(start, arrive)
        while day <= end and day < leave:
            days[day].append(summary)
            day += timedelta(days=1)
    return [
        dict(date=day.isoformat(),
             state='' if day > control_end else '冲突' if len(orders) > 1 else '有订单' if orders else '空置',
             bookings=orders)
        for day, orders in days.items()
    ]


def new_booking_report(bookings, start, end, *, region=None, account=None):
    """Summarize orders by their local platform booking date."""
    if end < start:
        raise ValueError("结束日期须等于或晚于起始日期")
    totals, groups = {}, {}
    for booking in bookings:
        if not start <= date.fromisoformat(booking['booked_at'][:10]) <= end:
            continue
        if region and booking['region'] != region or account and booking['account'] != account:
            continue
        currency = booking['currency']
        key = (booking['region'], booking['platform'], booking['account'],
               booking['operator'], currency)
        cancelled = booking['status'] == '已取消'
        for bucket in (totals.setdefault(currency, {}), groups.setdefault(key, {})):
            count = 'cancelled_count' if cancelled else 'count'
            amount = 'cancelled_cents' if cancelled else 'total_cents'
            bucket[count] = bucket.get(count, 0) + 1
            bucket[amount] = bucket.get(amount, 0) + booking['total_cents']
    return totals, groups
