"""Operation history stored in the same transaction as a business update."""

from datetime import datetime, timezone
import json
import sqlite3
import unicodedata


LABELS = {
    'address': '房源地址', 'property': '关联房源', 'region': '区域', 'team': '团队',
    'listingType': '房源类型', 'listingStatus': '上线状态', 'stock': '房源来源',
    'layout': '户型', 'operator': 'CM', 'adminName': 'Admin', 'salesName': '销售',
    'licence': '短租牌照编号', 'licenceExpiry': '牌照到期日', 'platform': '订单来源',
    'account': '平台账号', 'bookingType': '订单类型', 'booked_at': '接单日期',
    'checkin': '入住时间', 'checkout': '退房或可进场时间', 'guestCount': '入住人数',
    'tenant': '租客姓名', 'tenantName': '租客姓名', 'phone': '联系电话',
    'total': '订单总额', 'cleaning': '清洁费', 'price': '清洁金额',
    'relocationAddress': '换房地址', 'relocationDate': '沟通换房日期',
    'status': '状态', 'type': '类型', 'order': '关联订单', 'notes': '备注',
    'start': '计划开工', 'end': '计划完工', 'paymentStatus': '支付状态',
    'requirements': '特殊要求', 'issue': '异常说明', 'claim': '定损状态',
    'claimDetails': '定损详情', 'complaintType': '客诉类型',
    'complaintDetail': '客诉详情', 'complaintStatus': '客诉状态',
    'keyPickup': '取钥匙方式', 'keyReturn': '还钥匙方式',
    'keyNote': '取钥匙备注', 'keyReturnNote': '还钥匙备注',
    'furnitureState': '家具家电', 'furniture': '家具家电', 'cmNotes': 'CM 备注',
    'handoverInspection': '交接查房反馈', 'name': '名称', 'username': '登录账号',
    'role': '角色', 'enabled': '启用状态', 'income': '当期收入',
    'booked': '新增订单金额',
}
SAFE_VALUES = {
    'address', 'region', 'team', 'listingType', 'listingStatus', 'stock', 'layout',
    'operator', 'adminName', 'salesName', 'licenceExpiry', 'platform', 'bookingType',
    'booked_at', 'checkin', 'checkout', 'guestCount', 'relocationAddress', 'relocationDate',
    'status', 'type', 'start', 'end', 'paymentStatus', 'furnitureState', 'furniture',
    'name', 'role', 'enabled', '家具家电', '软装', '能源', '网络', 'complaintStatus',
}
IGNORED = {'id', 'history', 'receipt', 'complaintNotice'}
PRIVATE_LABELS = {'salt', 'digest', 'password', 'token'}
PAGE_SIZE = 40


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS operation_audit (
        id INTEGER PRIMARY KEY, at TEXT NOT NULL, username TEXT NOT NULL,
        actor TEXT NOT NULL, module TEXT NOT NULL, kind TEXT NOT NULL,
        record_id TEXT NOT NULL, home_ids TEXT NOT NULL, booking_id TEXT NOT NULL,
        addresses TEXT NOT NULL, action TEXT NOT NULL, changes TEXT NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS operation_audit_record ON operation_audit(kind, record_id, id)')
    db.execute('CREATE INDEX IF NOT EXISTS operation_audit_booking ON operation_audit(booking_id, id)')


def as_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def search_key(value):
    return ''.join(unicodedata.normalize('NFKC', str(value or '')).lower().split())


def changes_for(before, after):
    result = []
    for key in sorted((before.keys() | after.keys()) - IGNORED - PRIVATE_LABELS):
        old, new = before.get(key), after.get(key)
        if old == new:
            continue
        field = LABELS.get(key, key if any('\u4e00' <= c <= '\u9fff' for c in key) else '其他信息')
        change = {'field': field}
        if key in SAFE_VALUES:
            change.update(before=old, after=new)
        result.append(change)
    return result


def append(db, actor, module, kind, record_id, before, after, *, home_ids=(),
           booking_id='', addresses=(), action='', extra=(), at=''):
    if not actor:
        return
    changes = changes_for(before, after) + [{'field': field} for field in extra]
    if not changes and (before == after or before and after):
        return
    initialize(db)
    db.execute('''INSERT INTO operation_audit
        (at,username,actor,module,kind,record_id,home_ids,booking_id,addresses,action,changes)
        VALUES (?,?,?,?,?,?,?,?,?,?,?)''', (
        at or datetime.now(timezone.utc).isoformat(), actor.get('username', ''), actor.get('name') or actor.get('username') or '租客自助',
        module, kind, str(record_id), as_json(sorted(set(filter(None, home_ids)))),
        str(booking_id or ''), as_json(sorted(set(filter(None, addresses)))),
        action or ('新增' if not before else '删除' if not after else '修改'), as_json(changes),
    ))


def portal_changes(db, actor, before, after):
    if not actor:
        return
    from export_orders import portal_destinations
    homes_before = {row['id']: row for row in before['homes']}
    homes_after = {row['id']: row for row in after['homes']}
    from portal_store import utility_field

    orders_before = {row['id']: row for row in before['orders']}
    orders_after = {row['id']: row for row in after['orders']}
    actual_before, actual_after = portal_destinations(homes_before), portal_destinations(homes_after)

    def links(order, homes, destination):
        if not order:
            return (), ()
        listed = homes.get(order.get('property')) or {}
        actual = destination(order) or {}
        return ((listed.get('id'), actual.get('id')),
                (listed.get('address'), actual.get('address'), order.get('relocationAddress')))

    def order_event(module, kind, identifier, booking, old, new):
        old_ids, old_addresses = links(orders_before.get(booking), homes_before, actual_before)
        new_ids, new_addresses = links(orders_after.get(booking), homes_after, actual_after)
        append(db, actor, module, kind, identifier, old, new,
               home_ids=old_ids + new_ids, booking_id=booking, addresses=old_addresses + new_addresses)

    def paired(old, new):
        for identifier in sorted(old.keys() | new.keys()):
            before_row, after_row = old.get(identifier, {}), new.get(identifier, {})
            if before_row != after_row:
                yield identifier, before_row, after_row

    for identifier, old, new in paired(homes_before, homes_after):
        # One save can update both the home and its utility fields.
        energy_fields = {key for key in old.keys() | new.keys() if utility_field(key)}
        if old and new:
            append(db, actor, '能源网络开通', 'home', identifier,
                   {key: old[key] for key in energy_fields if key in old},
                   {key: new[key] for key in energy_fields if key in new},
                   home_ids=(identifier,), addresses=(old.get('address'), new.get('address')), action='修改')
        append(db, actor, '短租房源', 'home', identifier,
               {key: value for key, value in old.items() if key not in energy_fields} if old and new else old,
               {key: value for key, value in new.items() if key not in energy_fields} if old and new else new,
               home_ids=(identifier,), addresses=(old.get('address'), new.get('address')))
    for identifier, old, new in paired(orders_before, orders_after):
        if old and new:
            for module, fields in [('客户投诉', {'complaintType', 'complaintDetail', 'complaintStatus'}),
                                   ('退租房源定损', {'claim', 'claimDetails'})]:
                if any(old.get(key) != new.get(key) for key in fields):
                    order_event(module, 'order', identifier, identifier,
                                {key: old.get(key) for key in fields}, {key: new.get(key) for key in fields})
                old = {key: val for key, val in old.items() if key not in fields}
                new = {key: val for key, val in new.items() if key not in fields}
        if old != new:
            order_event('短租订单', 'order', identifier, identifier, old, new)
    for identifier, old, new in paired({row['id']: row for row in before['tasks']},
                                        {row['id']: row for row in after['tasks']}):
        order_event('清洁和布置调度台', 'task', identifier, new.get('order') or old.get('order'), old, new)


def dispatch_event(db, actor, identifier, before, after, action, extra=()):
    tracked = db.execute("SELECT 1 FROM sqlite_master WHERE name='pilot_dispatch'").fetchone()
    source = db.execute('SELECT source FROM pilot_dispatch WHERE order_id=?', (identifier,)).fetchone() if tracked else None
    prior_history, history = before.get('history', []), after.get('history', [])
    event_at = history[-1].get('at', '') if len(history) > len(prior_history) else ''
    append(db, actor, '清洁和布置调度台', 'dispatch', identifier, before, after,
           booking_id=source[0] if source else '', addresses=(before.get('property'), after.get('property')),
           action=action, extra=extra, at=event_at)


def membership_event(db, actor, kind, identifier, before, after, action, password_changed=False):
    append(db, actor, '账号与团队', kind, identifier, before, after, action=action,
           extra=('登录密码',) if password_changed else ())


def read_history(paths, role, *, kind='', identifier='', address='', module='', person='', page=1):
    if kind not in ('', 'home', 'order', 'dispatch') or not 1 <= page <= 125:
        raise ValueError('历史查询参数无效')
    conditions, params = [], []
    if role != 'admin':
        conditions.append("module <> '账号与团队'")
    if module:
        conditions.append('module = ?')
        params.append(module)
    if kind == 'home':
        # Prefer the immutable home ID. Standalone cleaning jobs have an address only.
        conditions.append("""(EXISTS (SELECT 1 FROM json_each(home_ids) WHERE value = ?)
            OR (kind='dispatch' AND EXISTS (SELECT 1 FROM json_each(addresses) WHERE audit_key(value)=?)))""")
        params.extend([identifier, search_key(address)])
        address = ''
    elif kind == 'order':
        conditions.append("booking_id = ?")
        params.append(identifier)
    elif kind == 'dispatch':
        conditions.append("kind='dispatch' AND record_id = ?")
        params.append(identifier)
    if address:
        conditions.append('EXISTS (SELECT 1 FROM json_each(addresses) WHERE instr(audit_key(value), ?) > 0)')
        params.append(search_key(address))
    if person:
        conditions.append('instr(audit_key(actor), ?) > 0 OR instr(audit_key(username), ?) > 0')
        params.extend([search_key(person)] * 2)
    where = ' WHERE ' + ' AND '.join('(' + part + ')' for part in conditions) if conditions else ''
    limit = page * PAGE_SIZE + 1
    rows, people = [], set()
    for index, path in enumerate(paths):
        with sqlite3.connect(path) as db:
            has_audit = db.execute("SELECT 1 FROM sqlite_master WHERE name='operation_audit'").fetchone()
            db.create_function('audit_key', 1, search_key)
            db.row_factory = sqlite3.Row
            if has_audit:
                rows.extend(dict(row) for row in db.execute(
                    f'SELECT * FROM operation_audit{where} ORDER BY at DESC, id DESC LIMIT ?', (*params, limit)))
                people.update(row[0] for row in db.execute(
                    f"SELECT DISTINCT username FROM operation_audit{where}" +
                    (" AND username <> ''" if where else " WHERE username <> ''"), params))
            if index == 1 and kind == 'dispatch' and identifier.isascii() and identifier.isdecimal() and len(identifier) <= 18:
                if not module or module == '清洁和布置调度台':
                    legacy = legacy_dispatch_events(db, identifier, has_audit, person)
                    rows.extend(legacy)
                    people.update(row['username'] for row in legacy if row['username'])
    rows.sort(key=lambda row: (row['at'], row['id']), reverse=True)
    visible = rows[(page-1)*PAGE_SIZE:page*PAGE_SIZE]
    for row in visible:
        row['changes'] = json.loads(row['changes'])
        row['addresses'] = json.loads(row['addresses'])
        del row['home_ids']
    return {'rows': visible, 'people': len(people), 'more': len(rows) >= limit and page < 125}

def legacy_dispatch_events(db, identifier, has_audit, person):
    stored = db.execute('SELECT body FROM orders WHERE id=?', (identifier,)).fetchone()
    if not stored:
        return []
    order = json.loads(stored[0])
    # Existing workflow history and new audit entries overlap after the first audited change.
    cutoff = db.execute("SELECT min(at) FROM operation_audit WHERE kind='dispatch' AND record_id=?",
                        (identifier,)).fetchone()[0] if has_audit else None
    history = []
    for event in order.get('history', []):
        try:
            at = datetime.fromisoformat(event.get('at', '')).astimezone(timezone.utc)
        except (TypeError, ValueError):
            continue
        stamped = at.isoformat()
        action = event.get('action', '')
        if cutoff and stamped >= cutoff:
            continue
        username = event.get('by') or ''
        history.append((at, username, action, event))
    return [dict(at=at.isoformat(), id=-1, username=username, actor=username or '旧记录未标注人员',
                 module='清洁和布置调度台', kind='dispatch', record_id=identifier, booking_id='',
                 home_ids='[]', addresses=as_json([order.get('property', '')]), action='旧记录 · '+action,
                 changes=as_json(changes_for(event.get('before') or {}, event.get('after') or {})))
            for at, username, action, event in history
            if not person or search_key(person) in search_key(username)]
