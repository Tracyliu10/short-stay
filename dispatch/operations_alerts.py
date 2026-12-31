"""Operational deadlines, team statistics and durable staff notifications."""

from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
import json
import logging
import os
import sqlite3
import threading
from urllib.parse import parse_qs, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo


SITE_ZONE = ZoneInfo('Australia/Sydney')
ACTIVE_REWORK = {'待返工', '已排班', '清洁中'}
PORTAL_LINK = 'https://short-stay.inndeavor.com/?entry=login'


def local_time(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except (AttributeError, ValueError):
        return None
    return parsed.astimezone(SITE_ZONE) if parsed.tzinfo else parsed.replace(tzinfo=SITE_ZONE)


def rework_deadline(order, requested_at):
    first_limit = datetime.combine(requested_at.date() + timedelta(days=2), time.min, SITE_ZONE)
    arrival = [local_time(order.get(key)) for key in ('checkin', 'nextCheckinDate', 'currentNextCheckin')]
    return min([first_limit] + [value for value in arrival if value is not None])


def new_rework(order, now, reason):
    return {'requestedAt': now.isoformat(), 'preferredDate': now.date().isoformat(),
            'deadline': rework_deadline(order, now).isoformat(), 'reason': reason,
            'team': order.get('team', ''), 'completedAt': ''}


def active_rework(order):
    record = order.get('rework')
    if record is None and order.get('status') == '待返工':
        event = next((event for event in reversed(valid_history(order))
                      if event.get('action') == '要求返工'), None)
        requested = local_time(event.get('at')) if event else None
        record = new_rework(order, requested, '') if requested else None
    if not record or record.get('completedAt') or order.get('status') not in ACTIVE_REWORK:
        return None
    return record


def visible_rework(order):
    record = active_rework(order)
    if not record:
        return None
    requested = local_time(record['requestedAt'])
    due = rework_deadline(order, requested)
    preferred = min(requested.date(), due.date())
    return dict(record, deadline=due.isoformat(), preferredDate=preferred.isoformat(),
                overdue=datetime.now(SITE_ZONE) >= due)


def valid_history(order):
    history = []
    for event in order.get('history', ()):
        if event.get('action') == '撤回到上一步' and history and history[-1].get('action') == event.get('undid'):
            history.pop()
        else:
            history.append(event)
    return history


def team_rework_stats(records, start, end, *, zone=SITE_ZONE):
    finished = defaultdict(set)
    reworked = defaultdict(set)
    for order in records:
        completions = {}
        current_team = ''
        for event in valid_history(order):
            action = event.get('action')
            after = event.get('after') or {}
            before = event.get('before') or {}
            if action == '派工':
                current_team = after.get('team') or current_team
                continue
            explicit_team = before.get('team') or after.get('team')
            team = explicit_team or current_team or order.get('team', '')
            if action == '提交完工' and team:
                completed = local_time(event.get('at'))
                if completed:
                    completions.setdefault(team, completed.astimezone(zone).date())
                    current_team = team
            elif action == '要求返工':
                team = (event.get('rework') or {}).get('team') or team
                if team:
                    reworked[team].add(order['id'])
        if not completions and order.get('status') in ('待验收', '已完成', '待返工') and order.get('team'):
            completed = local_time(order.get('end'))
            if completed:
                completions[order['team']] = completed.astimezone(zone).date()
                if order.get('status') == '待返工':
                    reworked[order['team']].add(order['id'])
        for team, finished_on in completions.items():
            if start <= finished_on <= end:
                finished[team].add(order['id'])
    return [
        {'team': team, 'completed': len(ids), 'rework': len(ids & reworked[team]),
         'rate': round(len(ids & reworked[team]) * 100 / len(ids), 2)}
        for team, ids in sorted(finished.items())
    ]


def initialize_alerts(db):
    db.execute('''CREATE TABLE IF NOT EXISTS operations_alerts (
        id INTEGER PRIMARY KEY, event_key TEXT NOT NULL UNIQUE, created TEXT NOT NULL,
        kind TEXT NOT NULL, team TEXT NOT NULL, message TEXT NOT NULL,
        delivery TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, next_attempt INTEGER NOT NULL DEFAULT 0
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS operations_alerts_delivery ON operations_alerts(delivery, next_attempt)')
    db.execute('CREATE TABLE IF NOT EXISTS operations_seen_orders (source TEXT PRIMARY KEY)')
    db.execute('CREATE TABLE IF NOT EXISTS operations_alert_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)')


def add_alert(db, key, kind, message, team='', *, wecom=True):
    configured = wecom and bool(os.environ.get('SHORT_STAY_WECOM_WEBHOOK'))
    db.execute('INSERT OR IGNORE INTO operations_alerts(event_key,created,kind,team,message,delivery) VALUES (?,?,?,?,?,?)',
               (key, datetime.now(timezone.utc).isoformat(), kind, team, message, 'pending' if configured else 'disabled'))


def enqueue_rework(db, order_id, order, action, previous_team=''):
    if action=='要求返工' or (action=='派工' and previous_team!=order.get('team','')):
        current = visible_rework(order)
        if not current:
            return
        due = local_time(current['deadline']).strftime('%m-%d %H:%M')
        preferred = current['preferredDate'][5:]
        team = order.get('team', '')
        verb = '需要返工' if action=='要求返工' else '已改派返工'
        text = f'清洁订单 #{order_id} {verb} · {team or "未指定团队"} · 建议 {preferred} 完成，最迟 {due}（悉尼时间）'
    elif action=='撤回到上一步' and order['history'][-1].get('undid')=='要求返工':
        team = order.get('team', '')
        text = f'清洁订单 #{order_id} 的返工要求已撤回 · {team or "未指定团队"}'
    else:
        return
    add_alert(db, f'rework:{order_id}:{len(order["history"])}', 'rework', text, team)


def without_cancelled(order):
    return '取消' not in order.get('status', '')


def checkout_lead(nights):
    """Notify during short stays, with more time to schedule longer stays."""
    return min(nights, 2 if nights <= 3 else 3 if nights <= 6 else 5)


def scan_booking_alerts(db, state, now, destination, digest=True):
    today = now.date()
    orders = state['orders']
    active = [order for order in orders if without_cancelled(order)]
    by_home = {}
    for order in active:
        home = destination(order)
        if home and order.get('checkin'):
            cell = by_home.setdefault(home['id'], order)
            if (order['checkin'], order['id']) < (cell['checkin'], cell['id']):
                by_home[home['id']] = order
    baseline = db.execute("SELECT 1 FROM operations_alert_meta WHERE key='orders-initialized'").fetchone()
    cleaning_ids = {task.get('order') for task in state['tasks'] if task.get('type')=='退租清洁'}
    seen = {source for (source,) in db.execute('SELECT source FROM operations_seen_orders')}
    fresh_orders = {order['id'] for order in orders} - seen
    db.executemany('INSERT OR IGNORE INTO operations_seen_orders VALUES (?)', ((source,) for source in fresh_orders))
    homes = {home['id']: home for home in state['homes']}
    for order in orders:
        identifier = order['id']
        fresh = identifier in fresh_orders
        complaint = order.get('complaintNotice')
        if complaint:
            revision, kind = complaint
            home = destination(order) or homes.get(order.get('property'), {})
            subject = home.get('address') or f'短租订单 #{identifier}'
            add_alert(db, f'complaint:{identifier}:{revision}', 'complaint',
                      f'{subject} · {order.get("checkin", "")} 入住 · 新登记{kind}客诉，请在「客户投诉」中跟进。', wecom=False)
        if not without_cancelled(order):
            continue
        try:
            checkin = date.fromisoformat(order.get('checkin', ''))
            checkout = date.fromisoformat(order.get('checkout', ''))
        except (TypeError, ValueError):
            continue
        if baseline and fresh and checkin >= today:
            home = destination(order)
            preparation = ['提前核对钥匙交接']
            if home and by_home.get(home['id'], {}).get('id') == identifier:
                if home.get('软装') not in ('已布置','不需要'):
                    preparation.append('核对软装并提前安排布置')
                for service in ('能源','网络'):
                    if home.get(service) not in ('已开通','不需要'):
                        preparation.append('核对并安排'+service+'开通')
            if not home and order.get('listingType') == '引流房源':
                preparation.append('确认实际入住地址')
            add_alert(db,'booking:'+identifier,'booking',f'新短租订单 #{identifier} · {checkin} 入住 · {checkout} 退租 · '+'；'.join(preparation))
        if digest and now.time() >= time(8,30):
            days_to_arrive = (checkin-today).days
            if days_to_arrive in (1,2) and order.get('status') not in ('已入住','已退房','已完结','待定损'):
                add_alert(db,f'arrive:{identifier}:{checkin}:{days_to_arrive}','arrival',
                          f'还有 {days_to_arrive} 天入住 · 短租订单 #{identifier} · {checkin} · 请提前确认钥匙和交接。')
            nights = (checkout-checkin).days
            if (nights>0 and 0 < (checkout-today).days <= checkout_lead(nights)
                    and identifier not in cleaning_ids and order.get('status') not in ('已退房','已完结','待定损')):
                add_alert(db,f'cleaning:{identifier}:{checkout}','departure',
                          f'短租订单 #{identifier} 将于 {checkout} 退租 · 请核对可进场时间并派退租清洁。')
        track_claim(db,order,today,now.time() >= time(8,30))
    if not baseline:
        db.execute("INSERT INTO operations_alert_meta VALUES ('orders-initialized','1')")


def track_claim(db, order, today, allow_followup):
    identifier = order['id']
    details = order.get('claimDetails') or {}
    if not details and not order.get('claim'):
        return
    stage = details.get('damage') or order.get('claim') or ''
    track_key = 'claim-start:'+identifier
    tracked = db.execute('SELECT value FROM operations_alert_meta WHERE key=?', (track_key,)).fetchone()
    if stage in ('已到账','已结案') or details.get('arrival'):
        if tracked:
            if stage=='已到账' or details.get('arrival'):
                add_alert(db,'claim-paid:'+identifier,'claim',f'短租订单 #{identifier} 定损款已到账，请核对入账记录。')
        return
    platform_submitted = bool(details.get('caseNumber') or stage=='已提交平台')
    damaged = platform_submitted or stage=='定损跟进中'
    if not damaged and stage!='无损':
        try:
            damaged = float(details.get('amount') or 0)>0
        except (ValueError, TypeError):
            pass
    if not damaged:
        return
    if not platform_submitted:
        add_alert(db,'claim-file:'+identifier,'claim',
                  f'短租订单 #{identifier} 有定损 · 请准备查房反馈、照片和金额，并向下单平台申报。')
        return
    if not tracked:
        db.execute('INSERT INTO operations_alert_meta VALUES (?,?)',(track_key,today.isoformat()))
        add_alert(db,'claim-submitted:'+identifier,'claim',
                  f'短租订单 #{identifier} 定损已提交 · 请继续跟进平台处理和到账。')
        return
    interval = (today-date.fromisoformat(tracked[0])).days//3
    if allow_followup and interval>=1:
        add_alert(db,f'claim-followup:{identifier}:{interval}','claim',
                  f'短租订单 #{identifier} 定损待跟进 · 请核对平台进度和到账情况。')


def enqueue_cleaning_feedback(db, order_id, order, action):
    if action == '提交完工' and order.get('type') != '软装布置':
        recipient = '请租务前台当天完成交接查房。' if order.get('inspectionOwner') else '请当天催办查房反馈并核对是否有定损。'
        add_alert(db,f'inspection:{order_id}:{len(order.get("history",()))}','inspection',
                  f'清洁订单 #{order_id} 已提交完工 · {recipient}',order.get('team') or '')
    if action == '提交交接查房' and (order.get('handoverInspection') or {}).get('result') == '有定损':
        add_alert(db,f'handover-damage:{order_id}','claim',
                  f'清洁订单 #{order_id} 交接查房发现定损 · 请核对原订单渠道并准备申报资料。')


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def send_wecom(url, message):
    parsed = urlsplit(url)
    if (parsed.scheme, parsed.netloc, parsed.path) != ('https', 'qyapi.weixin.qq.com', '/cgi-bin/webhook/send'):
        raise ValueError('Invalid WeCom webhook configuration')
    keys = parse_qs(parsed.query)
    if set(keys) != {'key'} or len(keys['key']) != 1 or not keys['key'][0]:
        raise ValueError('Invalid WeCom webhook configuration')
    body = json.dumps({'msgtype':'text','text':{'content':message[:650]+'\n'+PORTAL_LINK}},ensure_ascii=False).encode()
    request = Request(url, data=body, headers={'Content-Type':'application/json'}, method='POST')
    with build_opener(NoRedirect()).open(request, timeout=5) as reply:
        if json.loads(reply.read(65536)).get('errcode') != 0:
            raise RuntimeError('WeCom rejected the notification')


def deliver_one(path, url, clock):
    with sqlite3.connect(path) as db:
        item = db.execute('SELECT id,message,attempts FROM operations_alerts '
                          "WHERE delivery='pending' AND next_attempt<=? ORDER BY id LIMIT 1", (clock,)).fetchone()
    if not item:
        return
    identifier, message, attempts = item
    try:
        send_wecom(url, message)
    except (OSError, ValueError, RuntimeError):
        with sqlite3.connect(path) as db:
            db.execute('UPDATE operations_alerts SET attempts=?, next_attempt=? WHERE id=?',
                       (attempts+1, clock + min(3600, 30 * (2**min(attempts, 7))), identifier))
    else:
        with sqlite3.connect(path) as db:
            db.execute("UPDATE operations_alerts SET delivery='sent' WHERE id=?", (identifier,))


def start_alert_worker(path, load_state, destination_factory, on_daily_scan=None, *, daily_zone=SITE_ZONE):
    from .wecom_reminders import WeCom, scan
    wecom = WeCom()

    def run():
        last_scan = 0
        last_daily_date = None
        while True:
            try:
                now = datetime.now(SITE_ZONE)
                clock = int(now.timestamp())
                personal = all(os.environ.get('SHORT_STAY_WECOM_' + key, '').strip()
                               for key in ('CORP_ID', 'SECRET', 'AGENT_ID', 'RECIPIENTS'))
                scan_due = clock - last_scan >= 45
                if personal and last_scan and not scan_due:
                    with sqlite3.connect(path) as db:
                        # A previously queued reminder may have been completed since the last scan.
                        scan_due = db.execute(
                            "SELECT 1 FROM wecom_queue WHERE sent=0 AND retry<=? LIMIT 1",
                            (clock,),
                        ).fetchone() is not None
                if scan_due:
                    state = load_state()
                    destination = destination_factory({home['id']:home for home in state['homes']})
                    with sqlite3.connect(path) as db:
                        scan_booking_alerts(db, state, now, destination)
                        if personal:
                            scan(db, state, now, destination, json.loads(os.environ['SHORT_STAY_WECOM_RECIPIENTS']))
                    last_scan = clock
                    daily_time = now.astimezone(daily_zone)
                    if on_daily_scan and state['homes'] and last_daily_date != daily_time.date():
                        try:
                            on_daily_scan(state, daily_time)
                            last_daily_date = daily_time.date()
                        except (sqlite3.Error, ValueError, TypeError, KeyError):
                            logging.exception('Unable to settle weekly reports')
                if personal and last_scan:
                    wecom.deliver(path, clock)
                url = os.environ.get('SHORT_STAY_WECOM_WEBHOOK', '').strip()
                if url:
                    deliver_one(path, url, clock)
            except (sqlite3.Error, ValueError, TypeError, KeyError):
                pass
            threading.Event().wait(4)
    threading.Thread(target=run, daemon=True, name='short-stay-staff-notices').start()
