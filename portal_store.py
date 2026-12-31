"""Keep short-stay records separate from the dispatch tables."""

import json
from collections import Counter, defaultdict
from datetime import date, datetime, timezone
import os
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from dispatch import operation_audit
import sqlite3
import re

COLLECTIONS = ('homes', 'orders', 'tasks')
ROLES = {'admin', 'sales', 'cm', 'ops', 'energy', 'front', 'rentaladmin', 'ho', 'teamleader', 'hrfinance', 'juniorcm'}
UTILITY = {'使用邮箱', '使用电话', '备注', '能源', '网络'}
HOME_FIELDS = set('address region team layout licence licenceExpiry listingStatus listingType stock operator adminName 家具家电 软装 能源 网络'.split())
ORDER_FIELDS = set('id property platform account booked_at bookingType relocationDate relocationAddress furnitureState furnitureNote checkin checkout guestCount tenant phone total weeklyRent cleaning notes operator adminName salesName team listingType status keyPickup keyNote keyReturn keyReturnNote complaintType complaintDetail complaintStatus'.split())
RECORD_ID = re.compile(r'[A-Za-z0-9_-]{1,200}')
COMPLAINT_STATUSES = ('待处理', '处理中', '已解决')
COMPLAINT_TYPES = ('后勤', '租务', '销售', '其他')
COMPLAINT_VIEW_ROLES = {'admin', 'cm', 'sales', 'ops', 'front', 'ho', 'rentaladmin', 'teamleader', 'hrfinance', 'juniorcm'}
COMPLAINT_ROLES = {'admin', 'cm', 'sales', 'ops', 'juniorcm'}
STATS_ROLES = {'admin', 'teamleader', 'hrfinance'}
PORTAL_WRITE_ROLES = {'admin', 'cm', 'sales', 'ops', 'energy', 'teamleader', 'hrfinance', 'rentaladmin', 'juniorcm'}


def complaint_fields(kind, detail, status=""):
    if not isinstance(kind, str) or kind not in ('', *COMPLAINT_TYPES) or not isinstance(detail, str):
        raise ValueError('请选择有效的客诉类型')
    detail = detail.strip() if kind else ''
    if kind and not 0 < len(detail) <= 2000:
        raise ValueError('请填写具体客诉情况（最多 2000 字）')
    if status == '已处理':
        status = '已解决'
    if kind and status and status not in COMPLAINT_STATUSES:
        raise ValueError('请选择有效的客诉处理状态')
    return {'complaintType': kind, 'complaintDetail': detail,
            'complaintStatus': (status or '待处理') if kind else ''}


def update_complaint(path, identifier, previous, fields, actor=None):
    if not isinstance(identifier, str) or not RECORD_ID.fullmatch(identifier):
        raise ValueError('订单编号无效')
    with sqlite3.connect(path) as db:
        db.execute('BEGIN IMMEDIATE')
        record = db.execute('SELECT revision, content FROM portal_state WHERE id=1').fetchone()
        if record:
            revision, body = record
            state = json.loads(body)
            order = next((item for item in state['orders'] if item['id'] == identifier), None)
            if order:
                current = complaint_fields(order.get('complaintType',''), order.get('complaintDetail',''),
                                           order.get('complaintStatus',''))
                if current != previous and current != fields:
                    return 409, {'error': '这笔客诉已更新，请关闭窗口并刷新后重试。'}
                if current != fields:
                    addresses = [order.get('relocationAddress')]
                    addresses.extend(home.get('address') for home in state['homes'] if home['id'] == order['property'])
                    from export_orders import portal_destinations
                    actual = portal_destinations({home['id']: home for home in state['homes']})(order) or {}
                    operation_audit.append(db, actor, '客户投诉', 'order', identifier, current, fields,
                                           home_ids=(order['property'], actual.get('id')), booking_id=identifier,
                                           addresses=addresses, action='修改客诉')
                    order.update(fields)
                    if fields['complaintType'] and not current['complaintType']:
                        order['complaintNotice'] = [revision+1, fields['complaintType']]
                    db.execute('UPDATE portal_state SET revision=?,content=? WHERE id=1',
                               (revision+1,json.dumps(state,ensure_ascii=False,allow_nan=False)))
                    revision += 1
                return 200, dict(fields, revision=revision)
        return 404, {'error': '找不到订单'}


CM_ORDER_FIELDS = {'status', 'furnitureState', 'keyPickup', 'keyNote', 'keyReturn', 'keyReturnNote', 'claim', 'claimDetails'}


def utility_field(key):
    return key in UTILITY or key.startswith(('能源', '网络'))


def project(state, role):
    result = {name: [] for name in COLLECTIONS}
    for name in COLLECTIONS:
        for row in state[name]:
            if role == 'energy' and name == 'tasks':
                continue
            fields = row.copy()
            if name == 'homes' and role not in ('admin', 'cm', 'juniorcm', 'energy'):
                fields = {k: v for k, v in fields.items() if not utility_field(k) or k in ('能源', '网络')}
            if name == 'orders':
                if role == 'energy':
                    allowed = {'id', 'property', 'listingType', 'relocationAddress', 'operator', 'status', 'checkin'}
                    fields = {k: v for k, v in fields.items() if k in allowed}
                elif role in ('ops', 'front', 'rentaladmin', 'ho'):
                    hidden = {'total', 'cleaning'}
                    if role == 'front':
                        hidden |= {'claimDetails', 'claim'}
                    fields = {k: v for k, v in fields.items() if k not in hidden}
            result[name].append(fields)
    return result


def indexed(rows):
    if not isinstance(rows, list):
        raise ValueError('记录格式无效')
    records = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('记录格式无效')
        key = row.get('id')
        if not isinstance(key, str) or not RECORD_ID.fullmatch(key) or key in records:
            raise ValueError('记录编号无效或重复')
        records[key] = row
    return records


def permitted(role, name, old, new, keys):
    if role == 'juniorcm':
        if old is not None and new is not None:
            if name == 'homes':
                return all(key in HOME_FIELDS or utility_field(key) for key in keys)
            if name == 'orders':
                return keys <= ORDER_FIELDS | CM_ORDER_FIELDS
        return permitted('cm', name, old, new, keys) or permitted('rentaladmin', name, old, new, keys)
    if role == 'admin':
        return True
    if new is None:
        return False
    if name == 'homes':
        if role in ('teamleader', 'hrfinance', 'rentaladmin'):
            return old is None and keys <= HOME_FIELDS | {'id'}
        if role == 'sales':
            return keys <= HOME_FIELDS | {'id'}
        if old is None:
            return False
        if role in ('cm', 'energy'):
            return all(utility_field(key) or (role == 'cm' and key == '家具家电') for key in keys)
        return role == 'ops' and keys <= {'软装'}
    if name == 'orders':
        if role == 'rentaladmin':
            return old is None and keys <= ORDER_FIELDS
        if role == 'sales':
            return keys <= ORDER_FIELDS
        return role == 'cm' and old is not None and keys <= CM_ORDER_FIELDS
    return ((role == 'cm' and old is None and keys <= {'id', 'order', 'type', 'status', 'dispatchId'})
            or (role == 'ops' and old is not None and keys <= {'status'}))


def booking_identity(order):
    fields = tuple(str(order.get(key) or '').strip() for key in ('tenant', 'phone', 'checkin', 'checkout'))
    return fields if all(fields) else None


def direct_turnover_conflicts(homes, orders):
    from export_orders import portal_destinations
    destination = portal_destinations(homes)
    arrivals = defaultdict(set)
    departures = defaultdict(set)
    for order in orders.values():
        if '取消' in order['status']:
            continue
        home = destination(order)
        if not home:
            continue
        arrivals[home['id'], order['checkin']].add(order['id'])
        if order.get('platform') == '直销' and order['checkout']:
            departures[home['id'], order['checkout']].add(order['id'])
    return {(key, leaving, arriving)
            for key, leaving_ids in departures.items()
            for leaving in leaving_ids for arriving in arrivals[key] if leaving != arriving}


def apply_direct_order_terms(order, previous, home):
    if order.get('platform') != '直销':
        return
    legacy = previous and previous.get('platform') == '直销'
    if not legacy and home.get('listingType') == '引流房源':
        raise ValueError('直销订单只能选择直租房源。')
    if not legacy:
        order.update(account='', relocationDate='', relocationAddress='', listingType='直租房源')
    weekly = order.get('weeklyRent')
    if legacy and all((order.get(key) or '') == (previous.get(key) or '')
                      for key in ('checkin', 'checkout', 'total', 'cleaning', 'weeklyRent')):
        return
    try:
        rent = Decimal(str(weekly))
        fee = Decimal(str(order.get('cleaning') or '0'))
        nights = (date.fromisoformat(order['checkout']) - date.fromisoformat(order['checkin'])).days
        if (not rent.is_finite() or not fee.is_finite() or rent <= 0 or fee < 0 or nights <= 0
                or rent != rent.quantize(Decimal('.01')) or fee != fee.quantize(Decimal('.01'))):
            raise ValueError()
        total = (rent * (nights + 1) / 7).quantize(Decimal('.01'), rounding=ROUND_HALF_UP) + fee
        order.update(total=format(total, '.2f'), cleaning=format(fee, '.2f'), weeklyRent=format(rent, '.2f'))
    except (ValueError, TypeError, InvalidOperation):
        raise ValueError('请填写有效的周租金、清洁费及入住和退房日期。') from None


def merge(state, incoming, role):
    visible = project(state, role)
    missing = object()
    result = {}
    for name in COLLECTIONS:
        original = {key: row.copy() for key, row in indexed(state[name]).items()}
        before = indexed(visible[name])
        after = indexed(incoming.get(name))
        for key, previous in before.items():
            if key not in after:
                if not permitted(role, name, previous, None, set()):
                    raise PermissionError
                del original[key]
        for key, updated in after.items():
            if key in original and key not in before:
                raise PermissionError
            previous = before.get(key, {})
            changed = {k for k in updated.keys() | previous.keys()
                       if updated.get(k, missing) != previous.get(k, missing)}
            if not changed:
                continue
            if not permitted(role, name, before.get(key), updated, changed):
                raise PermissionError
            record = original.setdefault(key, {})
            for field in changed:
                if field in updated:
                    record[field] = updated[field]
                else:
                    record.pop(field, None)
        result[name] = list(original.values())
    homes = indexed(result['homes'])
    previous_homes = indexed(state['homes'])
    for home_id, home in homes.items():
        previous = previous_homes.get(home_id)
        status = home.get('listingStatus')
        if previous is None:
            home['listingStatus'] = '上线'
        elif status != previous.get('listingStatus') and status != '上线':
            raise ValueError('房源不再下架，请改为引流房源。')
        if (previous is not None and previous.get('listingType') != '引流房源'
                and home.get('listingType') == '引流房源'):
            home['listingStatus'] = '上线'
    orders = indexed(result['orders'])
    for order in orders.values():
        if not all(isinstance(order.get(field), str) for field in ('status', 'checkin', 'checkout', 'property')):
            raise ValueError('订单缺少有效的状态、日期或房源')
    for order in orders.values():
        if 'complaintType' in order or 'complaintDetail' in order:
            order.update(complaint_fields(order.get('complaintType', ''), order.get('complaintDetail', ''), order.get('complaintStatus', '')))
        count = order.get('guestCount')
        if count not in (None, '') and (not isinstance(count, str) or not re.fullmatch(r'[1-9][0-9]*', count)):
            raise ValueError('入住人数须为正整数')
    if any(order['property'] not in homes for order in orders.values()):
        raise ValueError('有订单未关联到有效房源')
    previous_orders = indexed(state['orders'])
    identities = Counter(booking_identity(order) for order in orders.values())
    for order_id, order in orders.items():
        previous = previous_orders.get(order_id)
        identity = booking_identity(order)
        if identity and identities[identity] > 1 and (previous is None or identity != booking_identity(previous)):
            raise ValueError('系统已有此单')
        apply_direct_order_terms(order, previous, homes[order['property']])
        address = order.get('relocationAddress') or ''
        if not isinstance(address, str):
            raise ValueError('换房地址须为文字')
        listed = homes[order['property']]
        tracking_fields = ('property', 'listingType', 'status', 'relocationDate', 'relocationAddress')
        if (previous is None or any(order.get(key) != previous.get(key) for key in tracking_fields)):
            if ((listed.get('listingType') == '引流房源' or order.get('listingType') == '引流房源')
                    and '取消' not in order['status']):
                if not order.get('relocationDate'):
                    raise ValueError('请填写沟通换房日期')
                if order['status'] in ('已入住', '已退房', '待定损', '已完结') and not address.strip():
                    raise ValueError('引流房源须在确认入住前填写换房地址')
        if (previous is None or not address or
                (address == previous.get('relocationAddress') and order['property'] == previous['property'])):
            continue
        if not any(home['id'] != order['property']
                   and home.get('listingType') != '引流房源'
                   and home.get('listingStatus') != '下架'
                   and (home.get('address') or '').strip().lower() == address.strip().lower()
                   for home in homes.values()):
            raise ValueError('请从已上线的直租房源中选择换房地址')
    if direct_turnover_conflicts(homes, orders) - direct_turnover_conflicts(previous_homes, previous_orders):
        raise ValueError('直销订单退租当天不可安排下一笔入住，请改为退租日的次日或之后。')
    if any(home['id'] not in homes for home in state['homes']):
        for order in orders.values():
            listed = homes[order['property']]
            address = (order.get('relocationAddress') or '').strip().lower()
            if not address:
                continue
            destination = next((home for home in state['homes']
                                if home['id'] != listed['id']
                                and home.get('listingType') != '引流房源'
                                and (home.get('address') or '').strip().lower() == address), None)
            if destination and destination['id'] not in homes:
                raise ValueError('房源关联了换房记录，请先处理关联记录')
    if any(task.get('order') in previous_orders and task['order'] not in orders
           for task in state['tasks']):
        raise ValueError('订单已有派工记录，请先处理关联任务')
    if any(task.get('order') not in orders for task in result['tasks']):
        raise ValueError('有调度任务未关联到有效订单')
    return result


class ConcurrentEdit(ValueError):
    pass


def apply_changes(state, changes, role):
    if not isinstance(changes, dict) or changes.keys() != set(COLLECTIONS):
        raise ValueError('修改记录格式无效。')
    visible = project(state, role)
    missing = object()
    for name in COLLECTIONS:
        rows = indexed(visible[name])
        identifiers = set()
        for entry in changes[name]:
            key, old, new = entry['id'], entry['before'], entry['after']
            if not isinstance(key, str) or not RECORD_ID.fullmatch(key) or key in identifiers:
                raise ValueError('修改记录编号无效或重复。')
            identifiers.add(key)
            current = rows.get(key)
            if old is None or new is None:
                if old is None and new is None:
                    raise ValueError('修改记录格式无效。')
                record = old if new is None else new
                if record.get('id') != key:
                    raise ValueError('修改记录编号不一致。')
                if current == new:
                    continue
                if current != old:
                    raise ConcurrentEdit
                if new is None:
                    del rows[key]
                else:
                    rows[key] = new
                continue
            if current is None or 'id' in old or 'id' in new:
                raise ConcurrentEdit
            for field in old.keys() | new.keys():
                saved = current.get(field, missing)
                desired = new.get(field, missing)
                if saved == desired:
                    continue
                if saved != old.get(field, missing):
                    raise ConcurrentEdit
                if desired is missing:
                    current.pop(field, None)
                else:
                    current[field] = desired
        visible[name] = list(rows.values())
    return merge(state, visible, role)


def dispatch_address_key(value):
    return re.sub(r"\s+", "", str(value or "")).casefold()


def booking_relocations(state, updated):
    from export_orders import portal_destinations

    previous = indexed(state['orders'])
    old_homes, new_homes = indexed(state['homes']), indexed(updated['homes'])
    old_destination, new_destination = portal_destinations(old_homes), portal_destinations(new_homes)
    moves = {}
    for order in updated['orders']:
        old = previous.get(order['id'])
        if not old or '取消' in order['status']:
            continue
        if all((order.get(key) or '') == (old.get(key) or '') for key in ('property', 'relocationAddress')):
            continue
        from_home = old_destination(old) or old_homes.get(old['property'], {})
        to_home = new_destination(order) or new_homes.get(order['property'], {})
        from_address, to_address = from_home.get('address'), to_home.get('address')
        if from_address and to_address and dispatch_address_key(from_address) != dispatch_address_key(to_address):
            moves[order['id']] = (from_home, to_home)
    return moves


def cancel_linked_dispatch(db, actor, previous_orders, updated, revision, *, moves=None):
    moves = moves or {}
    cancelled = {order['id']: order for order in updated['orders'] if '取消' in order['status']}
    newly_cancelled = {identifier for identifier in cancelled
                       if identifier in previous_orders and '取消' not in previous_orders[identifier]['status']}
    dispatch_status = {}
    retired = set()
    if (newly_cancelled or moves) and db.execute(
            "SELECT 1 FROM dispatch_db.sqlite_master WHERE name='pilot_dispatch'").fetchone():
        at = datetime.now(timezone.utc).isoformat()
        delivery = 'pending' if os.environ.get('SHORT_STAY_WECOM_WEBHOOK', '').strip() else 'disabled'
        for identifier in sorted(newly_cancelled | moves.keys()):
            move = moves.get(identifier)
            rows = db.execute(
                'SELECT orders.id, orders.body FROM dispatch_db.pilot_dispatch AS link '
                'JOIN dispatch_db.orders AS orders ON orders.id=link.order_id WHERE link.source=?',
                (identifier,),
            ).fetchall()
            for order_id, body in rows:
                before = json.loads(body)
                if move and dispatch_address_key(before.get('property')) != dispatch_address_key(move[0]['address']):
                    continue
                status = before.get('status')
                if move:
                    retired.add((identifier, order_id))
                if status in ('已取消', '已完成'):
                    dispatch_status[order_id] = status
                    continue
                action = '短租订单改址，自动取消原地址派单' if move else '短租订单取消，自动取消派单'
                record = dict(before, status='已取消', issue='', history=[
                    *before.get('history', []),
                    {'action': action, 'at': at, 'by': (actor or {}).get('username', ''), 'status': '已取消'},
                ])
                db.execute('UPDATE dispatch_db.orders SET body=? WHERE id=?',
                           (json.dumps(record, ensure_ascii=False), order_id))
                dispatch_status[order_id] = '已取消'
                operation_audit.append(db, actor, '清洁和布置调度台', 'dispatch', order_id, before, record,
                                       booking_id=identifier, addresses=(record.get('property'),), action=action, at=at)
                team = record.get('team') or ''
                assignment = f' · 清洁团队：{team}' if team else ''
                if move:
                    subject = f'短租订单已改址 · 原地址：{move[0]["address"]} · 新地址：{move[1]["address"]}'
                    recipient = move[0].get('operator') or previous_orders[identifier].get('operator')
                else:
                    subject = f'短租订单已取消 · {record.get("property", "")}'
                    recipient = cancelled[identifier].get('operator')
                message = (f'{subject} · {record.get("type", "")} #{order_id} 已取消'
                           f'{assignment}，请停止原工单作业。')
                event_key = f'booking-cancel:{order_id}:{revision}'
                db.execute(
                    'INSERT OR IGNORE INTO dispatch_db.operations_alerts '
                    '(event_key,created,kind,team,message,delivery) VALUES (?,?,?,?,?,?)',
                    (event_key, at, 'booking-cancel', team, message, delivery),
                )
                if recipient and recipient.strip():
                    db.execute('INSERT OR IGNORE INTO dispatch_db.cancellation_notice_cms VALUES (?,?)',
                               (event_key, recipient.strip().casefold()))
    for task in updated['tasks']:
        identifier = task.get('order')
        dispatch_id = task.get('dispatchId')
        if identifier in cancelled:
            status = dispatch_status.get(dispatch_id)
            if status or task.get('status') != '已完成':
                task['status'] = status or '已取消'
        elif (identifier, dispatch_id) in retired or (identifier in moves and not dispatch_id):
            task['superseded'] = True
            task['status'] = dispatch_status.get(dispatch_id) or (
                '已完成' if task.get('status') == '已完成' else '已取消')


def validate_dispatch_before_booking_edit(db, state, updated, dispatch_attached, moves):
    previous = indexed(state['orders'])
    fields = ('property', 'checkin', 'checkout', 'relocationAddress')
    changed = {order['id'] for order in updated['orders']
               if order['id'] in previous and '取消' not in order['status']
               and (not dispatch_attached or order['id'] not in moves) and any(
                   (order.get(field) or '') != (previous[order['id']].get(field) or '')
                   for field in fields)}
    if not changed:
        return
    error = '订单还有未取消的关联派工，请在清洁和布置调度台核对后再更改房源或租期。'
    dispatch_ids, historical = set(), set()
    for task in state['tasks']:
        if task.get('order') not in changed:
            continue
        identifier = task.get('dispatchId')
        if task.get('superseded') and task.get('status') in ('已取消', '已完成'):
            if identifier:
                historical.add(identifier)
            continue
        if not identifier:
            if task.get('status') != '已取消':
                raise ValueError(error)
        else:
            dispatch_ids.add(identifier)
    if not dispatch_attached:
        if dispatch_ids:
            raise ValueError(error)
        return
    if db.execute("SELECT 1 FROM dispatch_db.sqlite_master WHERE name='pilot_dispatch'").fetchone():
        for order_id in changed:
            dispatch_ids.update(identifier for (identifier,) in db.execute(
                'SELECT order_id FROM dispatch_db.pilot_dispatch WHERE source=?', (order_id,))
                if identifier not in historical)
    for identifier in dispatch_ids:
        row = db.execute("SELECT json_extract(body, '$.status') FROM dispatch_db.orders WHERE id=?",
                         (identifier,)).fetchone()
        if not row or row[0] != '已取消':
            raise ValueError(error)


def exchange(path, role, request=None, actor=None, *, dispatch_path=None):
    with sqlite3.connect(path, isolation_level=None) as db:
        db.execute('CREATE TABLE IF NOT EXISTS portal_state (id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, content TEXT NOT NULL)')
        if request is not None:
            if dispatch_path is not None:
                db.execute('ATTACH DATABASE ? AS dispatch_db', (str(dispatch_path),))
            db.execute('BEGIN IMMEDIATE')
        stored = db.execute('SELECT revision, content FROM portal_state WHERE id=1').fetchone()
        revision, state = (stored[0], json.loads(stored[1])) if stored else (0, {name: [] for name in COLLECTIONS})
        if request is not None:
            if not stored and role != 'admin':
                raise PermissionError
            if 'changes' in request:
                try:
                    updated = apply_changes(state, request['changes'], role)
                except ConcurrentEdit:
                    return 409, {'error': '同一条记录的这项更改已被其他人更新，请核对后重新保存。'}
            else:
                if request.get('revision') != revision:
                    if stored and request['data'] == project(state, role):
                        return 200, {'revision': revision, 'data': request['data']}
                    return 409, {'error': '数据已被其他页面更新，请重新加载后重试。'}
                updated = merge(state, request['data'], role)
            if stored and updated == state:
                return 200, {'revision': revision, 'data': project(state, role)}
            moves = booking_relocations(state, updated)
            validate_dispatch_before_booking_edit(db, state, updated, dispatch_path is not None, moves)
            previous_orders = indexed(state['orders'])
            revision += 1
            for order in updated['orders']:
                previous = previous_orders.get(order['id'], {})
                if order.get('complaintType') and not previous.get('complaintType'):
                    order['complaintNotice'] = [revision, order['complaintType']]
                elif 'complaintNotice' in previous:
                    order['complaintNotice'] = previous['complaintNotice']
                else:
                    order.pop('complaintNotice', None)
            if dispatch_path is not None:
                cancel_linked_dispatch(db, actor, previous_orders, updated, revision, moves=moves)
            operation_audit.portal_changes(db, actor, state, updated)
            state = updated
            db.execute('INSERT OR REPLACE INTO portal_state VALUES (1, ?, ?)', (revision, json.dumps(state, ensure_ascii=False, allow_nan=False)))
            db.commit()
        return 200, {'revision': revision, 'data': project(state, role)}
