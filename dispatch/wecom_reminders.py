"""Generate and reliably deliver personal WeCom reminders."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
import json
import os
import re
import sqlite3
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

PORTAL = 'https://short-stay.inndeavor.com/?entry=login'
BASE = 'https://qyapi.weixin.qq.com/cgi-bin/'
CLOSED = {'已退房', '已退租', '已完结', '待定损'}
CLEAN_DONE = {'待验收', '已完成'}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def day(value):
    try:
        return date.fromisoformat((value or '')[:10])
    except (TypeError, ValueError):
        return None


def scan(db, state, now, destination, config):
    db.execute('CREATE TABLE IF NOT EXISTS wecom_seen (kind TEXT, id TEXT, PRIMARY KEY(kind,id))')
    db.execute('''CREATE TABLE IF NOT EXISTS wecom_queue (
        event TEXT, member TEXT, message TEXT, due TEXT, sent INTEGER DEFAULT 0,
        attempts INTEGER DEFAULT 0, retry INTEGER DEFAULT 0, PRIMARY KEY(event,member))''')
    db.execute('CREATE TABLE IF NOT EXISTS wecom_meta (id INTEGER PRIMARY KEY)')
    baseline = db.execute('SELECT 1 FROM wecom_meta').fetchone()
    today = now.date()
    daily = now.time() >= time(8, 30)
    active = set()

    def recipients(record, home, action):
        roles = {
            'sales': record.get('salesName') or home.get('salesName'),
            'cm': record.get('operator') or home.get('operator'),
            'juniorcm': record.get('juniorCM') or home.get('juniorCM'),
            'admin': record.get('adminName') or home.get('adminName'),
            'ho': record.get('ho') or home.get('ho') or home.get('HO'),
        }
        team = record.get('team') or home.get('team') or ''
        assigned = config.get('teams', {}).get(team, {})
        names = config.get('members', {})
        return {userid for role in action for userid in (
            [names.get(roles[role] or '')] if role in roles and roles[role]
            else assigned.get(role, [])
        ) if isinstance(userid, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', userid)}

    def enqueue(event, members, text, recurring=False):
        due = today.isoformat() if recurring else ''
        if recurring:
            event += ':' + due
        for member in members:
            active.add((event, member))
            db.execute('INSERT OR IGNORE INTO wecom_queue(event,member,message,due) VALUES (?,?,?,?)',
                       (event, member, text + '\n打开订单运营后台：' + PORTAL, due))

    def fresh(kind, identifier):
        inserted = db.execute('INSERT OR IGNORE INTO wecom_seen VALUES (?,?)', (kind, identifier))
        return bool(baseline and inserted.rowcount)

    homes = {home['id']: home for home in state['homes']}
    orders = {order['id']: order for order in state['orders']}
    group = ('sales', 'cm', 'juniorcm', 'admin', 'ho')
    cm = ('cm', 'juniorcm')
    for identifier, home in homes.items():
        if fresh('home', identifier):
            enqueue('home:' + identifier, recipients({}, home, group), '新增房源 · ' + home.get('address', ''))

    tracked = db.execute("SELECT 1 FROM sqlite_master WHERE name='pilot_dispatch'").fetchone()
    links = dict(db.execute('SELECT order_id,source FROM pilot_dispatch')) if tracked else {}
    jobs = defaultdict(list)
    first = {}
    for identifier, order in orders.items():
        actual = destination(order)
        if actual and day(order.get('checkin')) and '取消' not in order.get('status', ''):
            sort_key = (order['checkin'], identifier)
            first[actual['id']] = min(first.get(actual['id'], sort_key), sort_key)
    for identifier, body in db.execute('SELECT id,body FROM orders'):
        job = json.loads(body)
        if job.get('status') == '已取消':
            continue
        source = links.get(identifier)
        if source:
            jobs[source].append(job)
        access = day(job.get('checkout'))
        order = orders.get(source, {})
        actual = destination(order) if order else None
        home = actual or homes.get(order.get('property'), {})
        if not home:
            name = job.get('property', '').strip().casefold()
            matches = [h for h in homes.values() if name and h.get('address', '').strip().casefold() == name]
            home = matches[0] if len(matches) == 1 else {}
        start = day(job.get('start'))
        team = job.get('team')
        if daily and start and team and job.get('status') == '已排班' and today == start - timedelta(days=2):
            assigned = config.get('cleaning_teams', {}).get(team, [])
            cleaners = {userid for userid in assigned
                        if isinstance(userid, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', userid)}
            enqueue(f'cleaner:{identifier}:{job["start"]}', cleaners,
                    f'{str(job["start"]).replace("T", " ")} 作业 · 调度单 #{identifier} · '
                    f'{job.get("property", "")} · {job.get("type", "")}', True)
        if daily and access and today >= access - timedelta(days=2) and job.get('status') == '待派单':
            enqueue(f'schedule:{identifier}', recipients(order, home, ('ops',)),
                    f'{access} 可进场 · 调度单 #{identifier} · {job.get("property", "")} · 请派工并安排作业。', True)
    for identifier, order in orders.items():
        is_new = fresh('order', identifier)
        status = order.get('status', '')
        if '取消' in status or status == '取消预订':
            continue
        actual = destination(order)
        original = homes.get(order.get('property'), {})
        home = actual or original
        checkin, checkout = day(order.get('checkin')), day(order.get('checkout'))
        subject = f'{home.get("address", "")} · 短租订单 #{identifier}'
        if is_new:
            enqueue('order:' + identifier, recipients(order, home, group),
                    f'新增订单 · {subject} · {checkin or "待确认"} 入住 · {checkout or "待确认"} 退租')
        if not daily or not checkin or not checkout:
            continue
        members = recipients(order, home, cm)
        linked = jobs[identifier]
        setup = [job for job in linked if job.get('type') in ('软装布置', '直销短租清洁+软装布置')]
        clean = [job for job in linked if job.get('type') != '软装布置']
        if actual and checkin - timedelta(days=4) <= today <= checkout and status not in CLOSED:
            if home.get('能源') not in ('已开通', '不需要'):
                enqueue('energy:' + identifier, members, f'{subject} · {checkin} 入住 · 请开通能源。', True)
            if (home.get('软装') not in ('已布置', '不需要') and not setup
                    and first.get(home['id']) == (order['checkin'], identifier)):
                enqueue('setup:' + identifier, members, f'{subject} · {checkin} 入住 · 请派软装布置单。', True)
        if today >= checkout - timedelta(days=4) and status != '已完结' and not clean:
            enqueue('clean:' + identifier, members, f'{subject} · {checkout} 退租 · 请派退租清洁单。', True)
        inspection = (order.get('claimDetails') or {}).get('inspection')
        if inspection != '已反馈' and not any((j.get('handoverInspection') or {}).get('result') for j in clean):
            if today == checkout:
                enqueue('checkout-inspection:' + identifier, members, f'{subject} · 今日退租 · 请跟进清洁后的查房反馈。', True)
            completed = [day((event.get('at') or '')) for job in clean if job.get('status') in CLEAN_DONE
                         for event in job.get('history', []) if event.get('action') == '提交完工']
            if any(finished and today >= finished + timedelta(days=2) for finished in completed):
                enqueue('late-inspection:' + identifier, members, f'{subject} · 清洁完工后尚未收到查房反馈。', True)
        if today >= checkin + timedelta(days=1) and status not in CLOSED | {'已入住'}:
            enqueue('status:' + identifier, recipients(order, home, ('sales',)),
                    f'{subject} · {checkin} 起租 · 请核对并更新订单状态。', True)
    for event, member in db.execute("SELECT event,member FROM wecom_queue WHERE sent=0 AND due<>''").fetchall():
        if (event, member) not in active:
            db.execute('DELETE FROM wecom_queue WHERE event=? AND member=?', (event, member))
    db.execute('INSERT OR IGNORE INTO wecom_meta VALUES (1)')


class WeCom:
    def __init__(self):
        self.token = ''
        self.expires = 0
        self.opener = build_opener(NoRedirect())

    def request(self, endpoint, query, payload=None):
        request = Request(BASE + endpoint + '?' + urlencode(query), data=(
            None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')),
            headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=8) as response:
                result = json.loads(response.read(65536))
        except (OSError, ValueError):
            raise RuntimeError('WeCom request failed') from None
        if result.get('errcode') != 0:
            if result.get('errcode') in (40014, 42001):
                self.expires = 0
            raise RuntimeError('WeCom rejected request')
        return result

    def deliver(self, db_path, clock):
        with sqlite3.connect(db_path) as db:
            row = db.execute('SELECT event,member,message,attempts FROM wecom_queue '
                             'WHERE sent=0 AND retry<=? ORDER BY rowid LIMIT 1', (clock,)).fetchone()
        if not row:
            return
        event, member, message, attempts = row
        try:
            if clock >= self.expires:
                result = self.request('gettoken', {'corpid': os.environ['SHORT_STAY_WECOM_CORP_ID'],
                                                   'corpsecret': os.environ['SHORT_STAY_WECOM_SECRET']})
                self.token = result['access_token']
                self.expires = clock + max(30, result['expires_in'] - 120)
            result = self.request('message/send', {'access_token': self.token}, {
                'touser': member, 'agentid': int(os.environ['SHORT_STAY_WECOM_AGENT_ID']),
                'msgtype': 'text', 'text': {'content': message}, 'enable_duplicate_check': 1,
            })
            if result.get('invaliduser') or result.get('unlicenseduser'):
                raise RuntimeError('WeCom recipient unavailable')
        except (RuntimeError, ValueError, KeyError):
            with sqlite3.connect(db_path) as db:
                db.execute('UPDATE wecom_queue SET attempts=?,retry=? WHERE event=? AND member=?',
                           (attempts+1,clock+min(3600,30*2**min(attempts,7)),event,member))
        else:
            with sqlite3.connect(db_path) as db:
                db.execute('UPDATE wecom_queue SET sent=1 WHERE event=? AND member=?', (event,member))
