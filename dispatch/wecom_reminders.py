"""Generate and reliably deliver personal WeCom reminders."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta
import json
import logging
import os
import re
import sqlite3
import unicodedata
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

from .wecom_calendar import WeComCalendar, sync_desired

PORTAL = 'https://short-stay.inndeavor.com/?entry=login'
BASE = 'https://qyapi.weixin.qq.com/cgi-bin/'
CLOSED = {'已退房', '已退租', '已完结', '待定损'}
CLEAN_DONE = {'待验收', '已完成'}
SETUP_TYPES = {'软装布置', '直销短租清洁+软装布置'}
SHORT_CLEAN_TYPES = {'Airbnb', '直销短租', '直销短租清洁+软装布置',
                     '短租转长租清洁', '短租结束退中介清洁'}


def property_key(value):
    text = unicodedata.normalize('NFKC', value or '').strip().casefold()
    return re.sub(r'\s*/\s*', '/', ' '.join(text.split()))


def standalone_matches(job, candidates):
    address = property_key(job.get('property'))
    if not address or job.get('status') == '已取消':
        return
    kind = job.get('type')
    for action, kinds, scheduled in (
        ('clean', SHORT_CLEAN_TYPES, job.get('checkout')),
        ('setup', SETUP_TYPES, job.get('nextCheckinDate') or job.get('checkin')),
    ):
        scheduled_day = day(scheduled)
        if kind not in kinds or scheduled_day is None:
            continue
        matches = candidates.get((action, address, scheduled_day), ())
        if len(matches) == 1:
            yield action, matches[0]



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
    baseline = db.execute('SELECT 1 FROM wecom_meta WHERE id=1').fetchone()
    dispatch_baseline = db.execute('SELECT 1 FROM wecom_meta WHERE id=2').fetchone()
    relocation_baseline = db.execute('SELECT 1 FROM wecom_meta WHERE id=3').fetchone()
    today = now.date()
    daily = now.time() >= time(8, 30)
    active = set()
    valid_one_off = set()
    calendar_id = os.environ.get('SHORT_STAY_WECOM_CALENDAR_ID', '').strip()
    pilot = os.environ.get('SHORT_STAY_WECOM_CALENDAR_PILOT', '')
    pilot_members = {value.strip() for value in pilot.split(',') if value.strip()}
    desired = {}
    observers = {userid for userid in config.get('notification_observers', [])
                 if isinstance(userid, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', userid)}

    def calendar_task(event, members, address, start=None, end=None, kind=None, booking=None, tenant=None):
        if not calendar_id:
            return
        if start is None:
            start = datetime.combine(today, time(8, 30), tzinfo=now.tzinfo)
            end = start + timedelta(minutes=15)
        title = kind or SECTIONS[event.split(':', 1)[0]]
        booking = booking or {}
        tenant = ' '.join((booking.get('tenant') or tenant or '').split())
        checkout = day(booking.get('checkout'))
        details = []
        if tenant:
            details.append('租客姓名：' + tenant)
        if checkout:
            details.append(f'订单退租日：{checkout}')
            title += f' · {checkout:%m-%d} 退租'
        if tenant:
            budget = max(0, 118 - len((title + ' · ').encode('utf-8')))
            short_name = tenant.encode('utf-8')[:budget].decode('utf-8', errors='ignore')
            if short_name:
                title += ' · ' + short_name
        for member in sorted(members):
            if not pilot_members or member in pilot_members:
                desired[event, member] = {
                    'summary': title[:70], 'location': (address or '')[:120],
                    'description': '\n'.join(details),
                    'start_time': int(start.timestamp()), 'end_time': int(end.timestamp()),
                    'attendees': [{'userid': member}],
                    'reminders': {'is_remind': 0},
                }

    def cleaner_members(job):
        username = job.get('cleanerUsername')
        if username:
            row = db.execute(
                "SELECT name FROM accounts WHERE username=? AND role='team' AND team=? AND enabled=1",
                (username, job.get('team')),
            ).fetchone()
            members = config.get('members', {})
            mapped = (config.get('cleaners', {}).get(username) or members.get(row[0])) if row else None
            assigned = [mapped]
        else:
            assigned = config.get('cleaning_teams', {}).get(job.get('team'), [])
        return {value for value in assigned
                if isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', value)}

    def recipients(record, home, action):
        moved = bool(home.get('id') and record.get('property') and
                     home['id'] != record['property'] and (record.get('relocationAddress') or '').strip())
        management = {} if moved else record
        roles = {
            'sales': record.get('salesName') or home.get('salesName'),
            'cm': management.get('operator') or home.get('operator'),
            'juniorcm': management.get('juniorCM') or home.get('juniorCM'),
            'admin': management.get('adminName') or home.get('adminName'),
            'ho': management.get('ho') or home.get('ho') or home.get('HO'),
        }
        team = (home.get('team') if moved else record.get('team') or home.get('team')) or ''
        assigned = config.get('teams', {}).get(team, {})
        names = config.get('members', {})
        store_team = home.get('team') or team
        store = config.get('teams', {}).get(store_team, {})
        region = ' '.join((home.get('region') or '').split()).casefold()
        ho_by_region = store.get('ho_by_region', {})
        store_ho = ho_by_region.get(region, store.get('ho'))
        if ho_by_region and not region:
            store_ho = []

        def assigned_members(role):
            if role == 'ho':
                if store_ho is not None:
                    return store_ho
                return [names.get(roles['ho'])] if roles['ho'] else []
            if roles.get(role):
                return [names.get(roles[role])]
            return assigned.get(role, [])

        return {userid for role in action for userid in assigned_members(role)
                if isinstance(userid, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', userid)}

    def dispatch_recipients(job, order, home):
        routing = config.get('dispatch_ops', {})
        members = routing.get('by_type', {}).get(job.get('type'), routing.get('default'))
        if members is None:
            return recipients(order, home, ('ops',))
        return {userid for userid in members
                if isinstance(userid, str) and re.fullmatch(r'[A-Za-z0-9_.@-]+', userid)}

    def enqueue(event, members, text, recurring=False, address=None, booking=None, tenant=None):
        if recurring:
            if address is not None:
                calendar_task(event, members, address, booking=booking, tenant=tenant)
            if not daily:
                return
        due = today.isoformat() if recurring else ''
        if recurring:
            event += ':' + due
        for member in members | observers:
            active.add((event, member))
            db.execute('INSERT OR IGNORE INTO wecom_queue(event,member,message,due) VALUES (?,?,?,?)',
                       (event, member, text, due))

    def fresh(kind, identifier):
        inserted = db.execute('INSERT OR IGNORE INTO wecom_seen VALUES (?,?)', (kind, identifier))
        return bool(baseline and inserted.rowcount)

    homes = {home['id']: home for home in state['homes']}
    orders = {order['id']: order for order in state['orders']}
    management_group = ('cm', 'juniorcm', 'admin', 'ho')
    group = ('sales', *management_group)
    cm = ('cm', 'juniorcm')
    for identifier, home in homes.items():
        if fresh('home', identifier):
            enqueue('home:' + identifier, recipients({}, home, group), '新增房源 · ' + home.get('address', ''))

    tracked = db.execute("SELECT 1 FROM sqlite_master WHERE name='pilot_dispatch'").fetchone()
    links = dict(db.execute('SELECT order_id,source FROM pilot_dispatch')) if tracked else {}
    jobs = defaultdict(list)
    first = {}
    arrivals = set()
    candidates = defaultdict(list)
    matched_standalone = defaultdict(set)
    for identifier, order in orders.items():
        actual = destination(order)
        checkin = day(order.get('checkin'))
        status = order.get('status', '')
        if actual and checkin and '取消' not in status:
            checkout = day(order.get('checkout'))
            if checkout and checkin < checkout and status not in CLOSED:
                arrivals.add((actual['id'], checkin))
            address = property_key(actual.get('address'))
            for action, field in (('clean', 'checkout'), ('setup', 'checkin')):
                scheduled = day(order.get(field))
                if address and scheduled:
                    candidates[action, address, scheduled].append(identifier)
            sort_key = (order['checkin'], identifier)
            first[actual['id']] = min(first.get(actual['id'], sort_key), sort_key)
    for identifier, body in db.execute('SELECT id,body FROM orders'):
        job = json.loads(body)
        is_new_job = fresh('dispatch-order', identifier)
        cancelled_job = job.get('status') == '已取消'
        is_first_cancellation = fresh('dispatch-cancel', identifier) if cancelled_job else False
        source = links.get(identifier)
        matched_bookings = set()
        if not cancelled_job:
            if source:
                jobs[source].append(job)
            else:
                for action, booking in standalone_matches(job, candidates):
                    matched_standalone[action].add(booking)
                    matched_bookings.add(booking)
        calendar_booking = orders.get(source)
        if calendar_booking is None and len(matched_bookings) == 1:
            calendar_booking = orders[next(iter(matched_bookings))]
        access = day(job.get('checkout'))
        order = orders.get(source, {})
        actual = destination(order) if order else None
        home = actual or homes.get(order.get('property'), {})
        if not home:
            name = job.get('property', '').strip().casefold()
            matches = [h for h in homes.values() if name and h.get('address', '').strip().casefold() == name]
            home = matches[0] if len(matches) == 1 else {}
        work_day = (day(job.get('end')) or day(job.get('start')) or access) if cancelled_job else access
        if work_day is None or work_day >= today:
            event = f'{"dispatch-cancel" if cancelled_job else "dispatch-order"}:{identifier}'
            valid_one_off.add(event)
            if dispatch_baseline and (is_first_cancellation if cancelled_job else is_new_job):
                address = job.get('property') or home.get('address') or '地址待确认'
                kind = job.get('type') or '清洁／布置'
                tenant = ' '.join((job.get('tenantName') or '').split())
                details = ' · '.join(filter(None, (kind, address, tenant, f'{access} 可进场' if access else '可进场日期待确认')))
                receivers = dispatch_recipients(job, order, home)
                if cancelled_job:
                    receivers |= cleaner_members(job)
                verb = '工单已取消' if cancelled_job else '新增工单'
                enqueue(event, receivers, f'{verb} · {details}')
        if cancelled_job:
            continue
        start = day(job.get('start'))
        team = job.get('team')
        if start and team and job.get('status') in ('已排班', '清洁中'):
            cleaners = cleaner_members(job)
            try:
                job_start = datetime.fromisoformat(job.get('start') or '')
                job_end = datetime.fromisoformat(job.get('end') or '')
                zone = ZoneInfo('Australia/Sydney')
                if job_start.tzinfo is None:
                    job_start = job_start.replace(tzinfo=zone)
                if job_end.tzinfo is None:
                    job_end = job_end.replace(tzinfo=zone)
                calendar_recipients = cleaners if job.get('cleanerUsername') or len(cleaners) == 1 else set()
                if job_end > job_start and job_end.timestamp() > now.timestamp():
                    calendar_task(f'cleaner:{identifier}', calendar_recipients, job.get('property', ''),
                                  job_start, job_end, job.get('type') or '清洁与布置',
                                  booking=calendar_booking, tenant=job.get('tenantName'))
            except (ValueError, TypeError):
                logging.warning('Unable to read dispatch schedule time for order %s', identifier)
            if job.get('status') == '已排班' and today == start - timedelta(days=2):
                enqueue(f'cleaner:{identifier}:{job["start"]}', cleaners,
                        f'{str(job["start"]).replace("T", " ")} 作业 · '
                        f'{job.get("property", "")} · {job.get("type", "")}', True)
        if access and access - timedelta(days=2) <= today <= access and job.get('status') == '待派单':
            enqueue(f'schedule:{identifier}', dispatch_recipients(job, order, home),
                    f'{access} 可进场 · {job.get("property", "")} · 请派工并安排作业。', True,
                    address=job.get('property', ''), booking=calendar_booking, tenant=job.get('tenantName'))
    for identifier, order in orders.items():
        is_new = fresh('order', identifier)
        status = order.get('status', '')
        cancelled = '取消' in status
        is_first_cancellation = fresh('order-cancel', identifier) if cancelled else False
        actual = destination(order)
        original = homes.get(order.get('property'), {})
        home = actual or original
        checkin, checkout = day(order.get('checkin')), day(order.get('checkout'))
        tenant = ' '.join((order.get('tenant') or '').split())
        subject = ' · '.join(filter(None, (home.get('address'), tenant))) or '短租订单'
        lead = original.get('listingType') == '引流房源' or order.get('listingType') == '引流房源'
        moved = bool(actual and (order.get('relocationAddress') or '').strip()
                     and actual['id'] != order.get('property'))
        order_group = ('sales',) if lead and not moved else group
        relocation_event = f'lead-relocation:{identifier}:{actual["id"]}' if lead and moved else None
        if lead or moved:
            applicable = recipients(order, home, order_group) | observers
            db.executemany('DELETE FROM wecom_queue WHERE event=? AND member=? AND sent=0', (
                (event, member)
                for event, member in db.execute(
                    'SELECT event,member FROM wecom_queue WHERE sent=0 AND event IN (?,?)',
                    ('order:' + identifier, 'order-cancel:' + identifier),
                ).fetchall()
                if member not in applicable
            ))
        if cancelled:
            if checkout is None or checkout >= today:
                event = 'order-cancel:' + identifier
                valid_one_off.add(event)
                if is_first_cancellation and not is_new:
                    enqueue(event, recipients(order, home, order_group),
                            f'订单已取消 · {subject} · {checkin or "待确认"} 入住 · {checkout or "待确认"} 退租')
            continue
        if is_new and (checkout is None or checkout >= today):
            enqueue('order:' + identifier, recipients(order, home, order_group),
                    f'新增订单 · {subject} · {checkin or "待确认"} 入住 · {checkout or "待确认"} 退租')
        address = home.get('address') or ''
        if relocation_event:
            first_at_address = fresh('lead-relocation', relocation_event)
            if checkout is None or checkout >= today:
                valid_one_off.add(relocation_event)
                if relocation_baseline and first_at_address and not is_new:
                    enqueue(relocation_event, recipients(order, home, management_group),
                            f'换房地址已确认 · {subject} · {checkin or "待确认"} 入住 · {checkout or "待确认"} 退租')
        if lead and not moved and checkin and checkin - timedelta(days=5) <= today <= checkin and status not in CLOSED:
            enqueue('relocation-needed:' + identifier, recipients(order, home, ('sales',)),
                    f'{subject} · {checkin} 入住 · 请确认并填写换房地址。', True,
                    address=address, booking=order)
        if ((checkout is None or checkout >= today) and order.get('complaintType')
                and order.get('complaintStatus') not in ('已解决', '已处理')):
            enqueue('complaint:' + identifier, recipients(order, home, cm),
                    f'{subject} · {order["complaintType"]}客诉 · 请跟进处理。', True, address=address, booking=order)
        if not checkin or not checkout:
            continue
        members = recipients(order, home, cm)
        linked = jobs[identifier]
        setup = [job for job in linked if job.get('type') in ('软装布置', '直销短租清洁+软装布置')]
        clean = [job for job in linked if job.get('type') != '软装布置']
        is_first_order = actual and first.get(actual['id']) == (order['checkin'], identifier)
        if is_first_order and checkin - timedelta(days=4) <= today <= checkin and status not in CLOSED:
            services = [service for service in ('能源', '网络')
                        if home.get(service) not in ('已开通', '不需要')]
            if services:
                pending = '、'.join(services)
                enqueue('energy:' + identifier, members, f'{subject} · {checkin} 入住 · 请开通{pending}。', True, address=address, booking=order)
            if (home.get('软装') not in ('已布置', '不需要') and not setup
                    and identifier not in matched_standalone['setup']):
                enqueue('setup:' + identifier, members, f'{subject} · {checkin} 入住 · 请派软装布置单。', True, address=address, booking=order)
        if (checkout - timedelta(days=4) <= today <= checkout and status != '已完结'
                and not clean and identifier not in matched_standalone['clean']):
            enqueue('clean:' + identifier, members, f'{subject} · {checkout} 退租 · 请派退租清洁单。', True, address=address, booking=order)
        if (actual and order.get('platform') == '直销' and status not in CLOSED
                and checkin < checkout and checkout - timedelta(days=4) <= today <= checkout
                and (actual['id'], checkout) in arrivals):
            enqueue('same-day-turnover:' + identifier, recipients(order, home, ('sales', *cm)),
                    f'{subject} · {checkout} 当天退租、当天有新租客入住。'
                    '请提前联系退租租客，协商并确认较早的退房时间，'
                    '预留清洁和交接时间，避免影响新租客入住。', True)
        inspection = (order.get('claimDetails') or {}).get('inspection')
        if inspection != '已反馈' and not any((j.get('handoverInspection') or {}).get('result') for j in clean):
            if today == checkout and status != '已完结':
                calendar_task('checkout-inspection:' + identifier, members, address, booking=order)
                enqueue('checkout-inspection:' + identifier, members, f'{subject} · 今日退租 · 请跟进清洁后的查房反馈。', True)
            completed = [day((event.get('at') or '')) for job in clean if job.get('status') in CLEAN_DONE
                         for event in job.get('history', []) if event.get('action') == '提交完工']
            latest = max((finished for finished in completed if finished), default=None)
            if status != '已完结' and latest and today == latest + timedelta(days=2):
                enqueue('late-inspection:' + identifier, members,
                        f'{subject} · 清洁完工后尚未收到查房反馈。', True, address=address, booking=order)
        if checkin + timedelta(days=1) <= today <= checkout and status not in CLOSED | {'已入住'}:
            enqueue('status:' + identifier, recipients(order, home, ('sales',)),
                    f'{subject} · {checkin} 起租 · 请核对并更新订单状态。', True, address=address, booking=order)
    for event, member in db.execute("SELECT event,member FROM wecom_queue WHERE sent=0 AND due<>''").fetchall():
        if (event, member) not in active:
            db.execute('DELETE FROM wecom_queue WHERE event=? AND member=?', (event, member))
    pending_one_off = db.execute(
        "SELECT DISTINCT event FROM wecom_queue WHERE sent=0 "
        "AND (event GLOB 'dispatch-order:*' OR event GLOB 'dispatch-cancel:*' OR event GLOB 'order-cancel:*' OR event GLOB 'lead-relocation:*')"
    ).fetchall()
    db.executemany('DELETE FROM wecom_queue WHERE event=? AND sent=0',
                   (row for row in pending_one_off if row[0] not in valid_one_off))
    if calendar_id:
        sync_desired(db, calendar_id, desired)
    db.execute('INSERT OR IGNORE INTO wecom_meta(id) VALUES (1), (2), (3)')


SECTIONS = {
    'home': '新增房源', 'order': '新增短租订单', 'order-cancel': '短租订单取消',
    'lead-relocation': '引流订单换房地址已确认', 'relocation-needed': '确认引流订单换房地址',
    'dispatch-order': '新增清洁／布置工单', 'dispatch-cancel': '清洁／布置工单取消',
    'energy': '开通能源网络',
    'setup': '派单软装布置', 'clean': '派单退租清洁',
    'same-day-turnover': '直销同日交接',
    'checkout-inspection': '跟进查房与定损', 'late-inspection': '跟进查房与定损',
    'complaint': '跟进处理客诉',
    'schedule': '安排清洁与布置', 'cleaner': '清洁工排班', 'status': '更新订单状态',
}
ORDER_ID = re.compile(r' · 短租订单 #[0-9a-f-]{36}(?= ·)', re.I)
PORTAL_FOOTER = '\n打开订单运营后台：' + PORTAL


def group_message(rows):
    sections = defaultdict(list)
    for event, message, _ in rows:
        label = SECTIONS.get(event.split(':', 1)[0], '其他提醒')
        line = ORDER_ID.sub('', message.removesuffix(PORTAL_FOOTER)).replace('\n', ' ')
        sections[label].append('• ' + line)
    return '\n\n'.join(
        f'【{label}】\n' + '\n'.join(sections[label])
        for label in dict.fromkeys((*SECTIONS.values(), '其他提醒')) if label in sections
    )


class WeComRejection(RuntimeError):
    def __init__(self, code):
        super().__init__(f'WeCom error {code}')
        self.code = code


class WeCom:
    def __init__(self):
        self.token = ''
        self.expires = 0
        self.opener = build_opener(NoRedirect())
        self.calendar = WeComCalendar(self)

    def request(self, endpoint, query, payload=None):
        request = Request(BASE + endpoint + '?' + urlencode(query), data=(
            None if payload is None else json.dumps(payload, ensure_ascii=False).encode('utf-8')),
            headers={'Content-Type': 'application/json'})
        try:
            with self.opener.open(request, timeout=8) as response:
                result = json.loads(response.read(2_000_000))
        except (OSError, ValueError):
            raise RuntimeError('WeCom request failed') from None
        if result.get('errcode') != 0:
            if result.get('errcode') in (40014, 42001):
                self.expires = 0
            raise WeComRejection(result.get('errcode'))
        return result

    def query(self, clock):
        if clock >= self.expires:
            result = self.request('gettoken', {'corpid': os.environ['SHORT_STAY_WECOM_CORP_ID'],
                                               'corpsecret': os.environ['SHORT_STAY_WECOM_SECRET']})
            self.token = result['access_token']
            self.expires = clock + max(30, result['expires_in'] - 120)
        return {'access_token': self.token}

    def deliver(self, db_path, clock):
        self.deliver_message(db_path, clock)
        calendar_id = os.environ.get('SHORT_STAY_WECOM_CALENDAR_ID', '').strip()
        if calendar_id:
            self.calendar.deliver(db_path, calendar_id, clock)

    def deliver_message(self, db_path, clock):
        with sqlite3.connect(db_path) as db:
            member_row = db.execute('SELECT member FROM wecom_queue WHERE sent=0 AND retry<=? '
                                    'ORDER BY rowid LIMIT 1', (clock,)).fetchone()
            if not member_row:
                return
            member = member_row[0]
            rows = db.execute('SELECT event,message,attempts FROM wecom_queue '
                              'WHERE member=? AND sent=0 AND retry<=? ORDER BY rowid LIMIT 100',
                              (member,clock)).fetchall()
        batch = []
        for row in rows:
            if len(group_message([*batch, row]).encode('utf-8')) > 2048:
                break
            batch.append(row)
        if batch:
            message = group_message(batch)
        else:
            batch = rows[:1]
            raw = group_message(batch)
            budget = 2048 - len('…'.encode('utf-8'))
            message = raw.encode('utf-8')[:budget].decode('utf-8', errors='ignore') + '…'
        try:
            result = self.request('message/send', self.query(clock), {
                'touser': member, 'agentid': int(os.environ['SHORT_STAY_WECOM_AGENT_ID']),
                'msgtype': 'text', 'text': {'content': message}, 'enable_duplicate_check': 1,
            })
            if result.get('invaliduser') or result.get('unlicenseduser'):
                raise RuntimeError('WeCom recipient unavailable')
        except (RuntimeError, ValueError, KeyError):
            with sqlite3.connect(db_path) as db:
                db.executemany('UPDATE wecom_queue SET attempts=?,retry=? WHERE event=? AND member=?',
                               ((attempts+1, clock+min(3600,30*2**min(attempts,7)), event, member)
                                for event, _, attempts in batch))
        else:
            with sqlite3.connect(db_path) as db:
                db.executemany('UPDATE wecom_queue SET sent=1 WHERE event=? AND member=?',
                               ((event, member) for event, _, _ in batch))
