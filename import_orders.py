"""Read the two order-import worksheets and map them to test records."""
from collections import Counter
from datetime import date, datetime, time
from io import BytesIO
import json
from zipfile import ZipFile

CLEAN_TYPES = dict(zip(
    ('长租退租清洁','直销短租清洁','直销短租清洁+软装布置','Airbnb清洁','软装布置'),
    ('长租退租','直销短租','直销短租清洁+软装布置','Airbnb','软装布置')))


def read_rows(contents, kind):
    from openpyxl import load_workbook
    with ZipFile(BytesIO(contents)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 40_000_000:
            raise ValueError('解压后的表格过大')
    book = load_workbook(BytesIO(contents), read_only=True, data_only=True)
    try:
        title = {'home':'短租房源','short':'短租订单','clean':'清洁布置订单'}[kind]
        if title not in book.sheetnames:
            raise ValueError(f'找不到「{title}」工作表')
        rows = book[title].values
        headers = next(rows, ())
        required = {'home':'房源类型','short':'订单来源','clean':'订单类型'}[kind]
        if '房源地址' not in headers or required not in headers:
            raise ValueError('表头与导入模板不一致')
        result=[]
        for number, values in enumerate(rows,2):
            if number > 2001:
                raise ValueError('每次最多处理 2000 行')
            if not any(value is not None and value != '' for value in values):
                continue
            row={key:normalize(value) for key,value in zip(headers,values) if isinstance(key,str)}
            result.append({'line':number,'row':row})
        return result
    finally:
        book.close()


def normalize(value):
    if isinstance(value,datetime):
        return value.date().isoformat() if value.time()==time() else value.isoformat(timespec='minutes')
    if isinstance(value,date):
        return value.isoformat()
    if isinstance(value,time):
        return value.isoformat(timespec='minutes')
    return str(value).strip() if value is not None else ''


def clean_order(row, server):
    order_type=CLEAN_TYPES.get(row['订单类型'],row['订单类型'])
    if order_type not in server.TYPES:
        raise ValueError('订单类型无效')
    status=row['订单状态']
    if status not in ('待派单','已排班','清洁中','待验收','已完成','待返工','已取消'):
        raise ValueError('订单状态无效')
    def slot(prefix):
        day,hour=row.get(prefix+'日期',''),row.get(prefix+'时间','')
        if not day and not hour:
            return ''
        return datetime.fromisoformat(day+'T'+hour).isoformat(timespec='minutes')
    checkout=slot('可进场')
    if not all((checkout,row.get('房源地址'),row.get('区域'),row.get('户型'))):
        raise ValueError('房源地址、区域、户型、可进场时间为必填')
    order=dict(role='tenant' if row.get('下单来源')=='租客下单' else 'cm',
               property=row['房源地址'],region=row['区域'],layout=row['户型'].lower(),
               type=order_type,status=status,checkout=checkout,checkin=slot('下一位住客入住'),
               start=slot('计划开工'),end=slot('计划完工'),team=row.get('清洁团队',''),history=[],issue='')
    order.update(server.handover_details(order_type))
    for field,label in {'tenantName':'租客姓名','phone':'租客联系电话','price':'商定金额','paymentStatus':'支付情况',
                        'keyPickup':'取钥匙方式','keyNote':'取钥匙备注','keyReturn':'还钥匙方式','keyReturnNote':'还钥匙备注','notes':'备注'}.items():
        order[field]=row.get(label,'')
    if row.get('是否进家具家电') in ('是','否','yes','no'):
        order['furniture']='yes' if row['是否进家具家电'] in ('是','yes') else 'no'
    return order


def sync_clean_orders(db, rows, server, commit=False, actor=None, *, check_duplicates=None):
    from dispatch.operation_audit import dispatch_event, membership_event
    """Reconcile the Koala export by source ID, within the caller's transaction."""
    source_ids = Counter(entry['row'].get('原系统订单编号', '') for entry in rows)
    tables = {name for (name,) in db.execute(
        "SELECT name FROM sqlite_master WHERE name IN ('pilot_clean_sources', 'pilot_import_keys')"
    )}
    previous = {}
    if 'pilot_clean_sources' in tables:
        previous = {
            source_id: (order_id, json.loads(snapshot), json.loads(body) if body is not None else None)
            for source_id, order_id, snapshot, body in db.execute(
                'SELECT source_id, order_id, snapshot, body FROM pilot_clean_sources '
                'LEFT JOIN orders ON orders.id = pilot_clean_sources.order_id'
            )
        }
    legacy = set()
    if 'pilot_import_keys' in tables:
        legacy = {key[6:] for (key,) in db.execute("SELECT key FROM pilot_import_keys WHERE key LIKE 'clean:%'")}
    report, changes = [], []
    for entry in rows:
        row = entry['row']
        source_id = row.get('原系统订单编号', '')
        result = {'line': entry['line'], 'sourceId': source_id}
        try:
            if not source_id or len(source_id) > 120:
                raise ValueError('请填写有效的原系统订单编号')
            if source_ids[source_id] > 1:
                raise ValueError('同一文件内原系统订单编号重复')
            if source_id in legacy and source_id not in previous:
                raise ValueError('此编号由旧版导入，缺少关联记录，请先核对目标订单')
            snapshot = clean_order(row, server)
            snapshot.pop('history')
            snapshot.pop('issue')
            if '是否进家具家电' in row:
                snapshot['furniture'] = snapshot.get('furniture', '')
                snapshot['furnitureState'] = {'yes':'待进家具家电','no':'带家具家电'}.get(snapshot['furniture'], '')
            order_id, old_snapshot, current = previous.get(source_id, (None, {}, None))
            if order_id is not None and current is None:
                raise ValueError('此编号已关联的目标订单不存在，请先核对')
            changed_fields = {key: value for key, value in snapshot.items() if old_snapshot.get(key) != value}
            if order_id is None:
                action = 'insert'
                order = dict(snapshot, history=[], issue='')
            elif changed_fields:
                action = 'update'
                order = dict(current, **changed_fields)
            else:
                action = 'skip'
                order = None
            if order is not None:
                if check_duplicates:
                    check_duplicates(order, order_id, current, batch_id=source_id)
                changes.append((source_id, order_id, snapshot, order))
            result.update(action=action, status={'insert':'新增','update':'更新','skip':'无变化，跳过'}[action])
        except (KeyError, ValueError) as error:
            result.update(action='error', status='缺少字段：'+str(error.args[0]) if isinstance(error, KeyError) else str(error))
        report.append(result)

    blocked = any(row['action'] == 'error' for row in report)
    teams = {}
    for _, _, _, order in changes:
        name = order.get('team')
        if name and not db.execute('SELECT 1 FROM teams WHERE name=?', (name,)).fetchone():
            teams.setdefault(name.casefold(), name)
    if commit and not blocked and changes:
        db.execute(
            'CREATE TABLE IF NOT EXISTS pilot_clean_sources '
            '(source_id TEXT PRIMARY KEY, order_id INTEGER NOT NULL UNIQUE, snapshot TEXT NOT NULL)'
        )
        for name in teams.values():
            if db.execute('INSERT OR IGNORE INTO teams(name) VALUES (?)', (name,)).rowcount:
                membership_event(db, actor, 'team', name, {}, {'name': name}, '导入清洁团队')
        for source_id, order_id, snapshot, order in changes:
            body = json.dumps(order, ensure_ascii=False)
            source_body = json.dumps(snapshot, ensure_ascii=False)
            if order_id is None:
                db.execute('UPDATE order_number SET last_id=max(last_id,(SELECT coalesce(max(id),0) FROM orders))+1')
                order_id = db.execute('SELECT last_id FROM order_number').fetchone()[0]
                db.execute('INSERT INTO orders VALUES (?,?)', (order_id, body))
                db.execute('INSERT INTO pilot_clean_sources VALUES (?,?,?)', (source_id, order_id, source_body))
                dispatch_event(db, actor, order_id, {}, order, '导入清洁订单')
            else:
                db.execute('UPDATE orders SET body=? WHERE id=?', (body, order_id))
                db.execute('UPDATE pilot_clean_sources SET snapshot=? WHERE source_id=?', (source_body, source_id))
                dispatch_event(db, actor, order_id, previous[source_id][2], order, '更新清洁订单导入')
    return {'report':report, 'newTeams':list(teams.values()), 'blocked':blocked, 'committed':bool(commit and not blocked)}
