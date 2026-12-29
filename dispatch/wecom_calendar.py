"""Reconcile WeCom schedules against the authoritative operations records."""
import argparse
import json
import logging
import sqlite3
import time
from uuid import uuid4


def ensure_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS wecom_calendar_events (
        calendar_id TEXT NOT NULL, event TEXT NOT NULL, member TEXT NOT NULL,
        wanted TEXT NOT NULL DEFAULT '', applied TEXT NOT NULL DEFAULT '',
        schedule_id TEXT NOT NULL DEFAULT '', marker TEXT NOT NULL DEFAULT '',
        retry INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(calendar_id,event,member)
    )""")


def sync_desired(db, calendar_id, desired):
    ensure_schema(db)
    previous = {(event, member): wanted for event, member, wanted in db.execute(
        'SELECT event,member,wanted FROM wecom_calendar_events WHERE calendar_id=?', (calendar_id,))}
    changes = {}
    for key, payload in desired.items():
        value = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if previous.pop(key, None) != value:
            changes[key] = value
    changes.update((key, '') for key, value in previous.items() if value)
    db.executemany("""INSERT INTO wecom_calendar_events(calendar_id,event,member,wanted)
        VALUES(?,?,?,?) ON CONFLICT(calendar_id,event,member) DO UPDATE
        SET wanted=excluded.wanted, retry=CASE WHEN marker<>'' AND schedule_id='' THEN retry ELSE 0 END,
        attempts=0""", ((calendar_id, *key, payload) for key, payload in changes.items()))
    db.execute("""DELETE FROM wecom_calendar_events
        WHERE calendar_id=? AND wanted='' AND schedule_id='' AND marker=''""", (calendar_id,))


def with_sync_marker(payload, marker):
    details = payload.get('description') or ''
    return '\n\n'.join(filter(None, (details, marker)))


class WeComCalendar:
    def __init__(self, client):
        self.client = client

    def call(self, path, clock, payload):
        return self.client.request('oa/' + path, self.client.query(clock), payload)

    def recover_id(self, calendar_id, marker, clock):
        for offset in range(0, 100_000, 100):
            page = self.call('schedule/get_by_calendar', clock, {
                'cal_id': calendar_id, 'offset': offset, 'limit': 100,
            })['schedule_list']
            if not page:
                return ''
            for schedule in page:
                if marker in (schedule.get('description') or '').splitlines():
                    return schedule['schedule_id']
        raise RuntimeError('WeCom calendar recovery exceeded its page limit')

    def deliver(self, db_path, calendar_id, clock):
        with sqlite3.connect(db_path) as db:
            ensure_schema(db)
            row = db.execute("""SELECT event,member,wanted,applied,schedule_id,marker,attempts
                FROM wecom_calendar_events
                WHERE calendar_id=? AND retry<=?
                AND (wanted<>applied OR (schedule_id='' AND marker<>''))
                ORDER BY (wanted='') DESC, (schedule_id<>'') DESC, retry, rowid LIMIT 1""",
                (calendar_id, clock)).fetchone()
        if row is None:
            return
        event, member, wanted, applied, schedule_id, marker, attempts = row
        key = (calendar_id, event, member)
        where = ' WHERE calendar_id=? AND event=? AND member=?'
        try:
            if marker and not schedule_id:
                schedule_id = self.recover_id(calendar_id, marker, clock)
                if schedule_id:
                    with sqlite3.connect(db_path) as db:
                        db.execute('UPDATE wecom_calendar_events SET schedule_id=?' + where, (schedule_id, *key))
            if not wanted:
                if schedule_id:
                    try:
                        self.call('schedule/del', clock, {'schedule_id': schedule_id})
                    except RuntimeError as error:
                        if getattr(error, 'code', None) != 90460:
                            raise
                with sqlite3.connect(db_path) as db:
                    db.execute('DELETE FROM wecom_calendar_events' + where + " AND wanted=''", key)
                return

            payload = json.loads(wanted)
            payload['cal_id'] = calendar_id
            if schedule_id:
                payload.update(schedule_id=schedule_id, description=with_sync_marker(payload, marker))
                try:
                    self.call('schedule/update', clock, {'schedule': payload})
                except RuntimeError as error:
                    if getattr(error, 'code', None) != 90460:
                        raise
                    with sqlite3.connect(db_path) as db:
                        db.execute("""UPDATE wecom_calendar_events SET applied='',schedule_id='',marker='',retry=0""" +
                                   where, key)
                    return
            else:
                marker = marker or '短租运营同步 ' + uuid4().hex
                payload['description'] = with_sync_marker(payload, marker)
                with sqlite3.connect(db_path) as db:
                    db.execute('UPDATE wecom_calendar_events SET marker=?,retry=?' + where,
                               (marker, clock + 120, *key))
                try:
                    schedule_id = self.call('schedule/add', clock, {'schedule': payload})['schedule_id']
                except RuntimeError as error:
                    if hasattr(error, 'code'):
                        # An explicit rejection did not create a schedule.
                        with sqlite3.connect(db_path) as db:
                            db.execute("UPDATE wecom_calendar_events SET marker=''" + where, key)
                    raise
            with sqlite3.connect(db_path) as db:
                db.execute("""UPDATE wecom_calendar_events
                    SET applied=?,schedule_id=?,marker=?,retry=0,attempts=0""" + where,
                    (wanted, schedule_id, marker, *key))
        except (RuntimeError, KeyError, TypeError, ValueError) as error:
            delay = min(3600, 120 * 2**min(attempts, 5))
            logging.warning('WeCom calendar sync failed for %s: %s', event.split(':', 1)[0],
                            getattr(error, 'code', type(error).__name__))
            with sqlite3.connect(db_path) as db:
                db.execute('UPDATE wecom_calendar_events SET attempts=?,retry=?' + where,
                           (attempts + 1, clock + delay, *key))


def main():
    parser = argparse.ArgumentParser(description='管理短租运营企微日历')
    parser.add_argument('action', choices=('create-calendar',))
    parser.add_argument('admin_userid', help='日历管理员的企微 UserID')
    args = parser.parse_args()
    from .wecom_reminders import WeCom
    try:
        calendar = WeComCalendar(WeCom())
        result = calendar.call('calendar/add', int(time.time()), {'calendar': {
            'admins': [args.admin_userid], 'shares': [{'userid': args.admin_userid}],
            'summary': '短租运营工作日程',
            'color': '#006D60', 'is_public': 0, 'set_as_default': 0,
        }})
        print('CAL_ID=' + result['cal_id'])
    except (RuntimeError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f'创建日历失败，企微错误码或类型：{getattr(error, "code", type(error).__name__)}\n')


if __name__ == '__main__':
    main()
