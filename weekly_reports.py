"""Friday-to-Thursday financial snapshots for the order portal."""

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from io import BytesIO
import json
import re
import sqlite3
from zoneinfo import ZoneInfo

from portal_pages import read_state_record
from export_orders import dispatch_sources, portal_destinations
from dispatch.operations_alerts import team_rework_stats

REPORT_ZONE = ZoneInfo("Asia/Shanghai")
WEEK = timedelta(days=7)
COMPANY = '公司汇总'
COMPANY_AND_TEAMS = '公司及四个团队'
REPORT_TEAMS = tuple(f'Team {i}' for i in range(1, 5))
UNASSIGNED = '未分配团队'
INCOME_STOCKS = ('新拿房源', '存量房源')
PLATFORMS = {'Airbnb', 'Booking', 'Agoda', 'Trip'}
PLATFORM_FIELDS = ('booked', 'income', 'stockIncome', 'newIncome')
PLATFORM_STOCK_FIELDS = {'存量房源': 2, '新拿房源': 3}
HEADERS = ('周四结算日期', '公司或门店', '当期收入', '新增订单金额')


def week_start(day):
    return day - timedelta(days=(day.weekday() - 4) % 7)


def shop_name(name):
    name = str(name or '').strip()
    match = re.fullmatch(r'(?:team\s*|t)([1-4])(?:\s*[-–—].+)?', name, re.I)
    return f'Team {match[1]}' if match else name


def cents(value):
    try:
        amount = Decimal(str(value).strip().replace(',', '').removeprefix('AUD ').removeprefix('$'))
        if not amount.is_finite() or abs(amount) > 10**10:
            raise ValueError()
        return int((amount * 100 + Decimal('0.5')).to_integral_value(rounding=ROUND_FLOOR))
    except (InvalidOperation, ValueError):
        raise ValueError('金额必须是有效的澳币数字') from None


def totals_for_week(state, start, income_by_stock=None, platform_totals=None):
    end = start + WEEK
    homes = {home['id']: home for home in state['homes']}
    destination = portal_destinations(homes)
    shops = {shop_name(home.get('team')) or UNASSIGNED for home in homes.values()}
    totals = {shop: [0, 0] for shop in sorted(shops | set(REPORT_TEAMS))}
    for order in state['orders']:
        home = homes.get(order.get('property'))
        if home is None or '取消' in order.get('status', ''):
            continue
        actual = destination(order) or {}
        shop = shop_name(actual.get('team')) or UNASSIGNED
        stock = actual.get('stock')
        try:
            total = cents(order.get('total', 0))
            cleaning = cents(order.get('cleaning', 0))
            checkin = date.fromisoformat(order.get('checkin') or '')
            checkout = date.fromisoformat(order.get('checkout') or '')
        except ValueError:
            continue
        booked = order.get('booked_at') or ''
        checkout_end = checkout + timedelta(days=1) if order.get('platform') == '直销' else checkout
        charged_days = (checkout_end-checkin).days
        overlap = (min(end,checkout_end)-max(start,checkin)).days
        row = totals.setdefault(shop,[0,0])
        platform = (platform_totals.setdefault(shop, [0, 0, 0, 0])
                    if platform_totals is not None and order.get('platform') in PLATFORMS else None)
        if checkout > checkin and overlap > 0:
            income = (2*(total-cleaning)*overlap+charged_days)//(2*charged_days)
            row[0] += income
            if platform is not None:
                platform[1] += income
                if stock in PLATFORM_STOCK_FIELDS:
                    platform[PLATFORM_STOCK_FIELDS[stock]] += income
            if income_by_stock is not None and stock in INCOME_STOCKS:
                income_by_stock.setdefault(shop, defaultdict(int))[stock] += income
        if start.isoformat() <= booked < end.isoformat():
            row[1] += total
            if platform is not None:
                platform[0] += total
    if platform_totals is not None:
        for shop in totals:
            platform_totals.setdefault(shop, [0, 0, 0, 0])
        platform_totals[COMPANY] = [sum(row[i] for row in platform_totals.values()) for i in range(4)]
    totals[COMPANY] = [sum(row[i] for row in totals.values()) for i in (0,1)]
    if income_by_stock is not None:
        income_by_stock[COMPANY] = {
            stock: sum(values.get(stock, 0) for values in income_by_stock.values())
            for stock in INCOME_STOCKS
        }
    return totals


def operating_metrics(state, start, dispatch_path=None):
    end = start + WEEK
    left, right = start.isoformat(), end.isoformat()
    homes = {home['id']:home for home in state['homes']}
    bookings = {order['id']:order for order in state['orders']}
    destination = portal_destinations(homes)
    keys = ('orders','addedCount','complaints','resolved','bookedNights','capacity','completed','rework')
    metrics = defaultdict(lambda: dict.fromkeys(keys,0))
    for shop in (COMPANY, *(f'Team {i}' for i in range(1,5))):
        metrics[shop]
    per_home = defaultdict(list)

    def shop_for(home):
        return shop_name(home.get('team')) or UNASSIGNED

    def add(shop,key,amount=1):
        metrics[COMPANY][key] += amount
        if shop and shop != COMPANY:
            metrics[shop][key] += amount

    for order in bookings.values():
        home = homes.get(order.get('property'))
        if not home or '取消' in order.get('status',''):
            continue
        actual = destination(order)
        shop = shop_for(actual or {})
        checkin,checkout = order.get('checkin') or '',order.get('checkout') or ''
        if left <= (order.get('booked_at') or '') < right:
            add(shop,'addedCount')
        if left <= checkin < right:
            add(shop,'orders')
            if order.get('complaintType'):
                add(shop,'complaints')
                if order.get('complaintStatus') in ('已处理','已解决'):
                    add(shop,'resolved')
        if actual and checkin and checkout and max(left,checkin)<min(right,checkout):
            per_home[actual['id']].append((max(left,checkin),min(right,checkout)))
    for identifier,home in homes.items():
        if home.get('listingType')=='引流房源':
            continue
        shop = shop_for(home)
        add(shop,'capacity',7)
        previous = left
        for begin,finish in sorted(per_home[identifier]):
            if finish>previous:
                add(shop,'bookedNights',(date.fromisoformat(finish)-date.fromisoformat(max(previous,begin))).days)
                previous = finish
    if dispatch_path is not None:
        with sqlite3.connect(dispatch_path) as db:
            linked = dispatch_sources(db)
            records = [dict(json.loads(body),id=identifier) for identifier,body in db.execute('SELECT id,body FROM orders')]
        shops = defaultdict(list)
        exact = defaultdict(list)
        for home in homes.values():
            if home.get('listingType')!='引流房源':
                exact[(home.get('address','').strip().casefold(),home.get('region','').strip().casefold())].append(home)
        for record in records:
            original = bookings.get(linked.get(record['id']))
            candidates = exact[(record.get('property','').strip().casefold(),record.get('region','').strip().casefold())]
            home = destination(original) if original else candidates[0] if len(candidates)==1 else None
            if home:
                shops[shop_for(home)].append(record)
        shops[COMPANY] = records
        for shop,items in shops.items():
            rows = team_rework_stats(items,start,end-timedelta(days=1),zone=REPORT_ZONE)
            for key in ('completed','rework'):
                metrics[shop][key] = sum(row[key] for row in rows)
    for row in metrics.values():
        for key,num,den in [('occupancyRate','bookedNights','capacity'),('complaintRate','complaints','orders'),('reworkRate','rework','completed')]:
            row[key] = round(100*row[num]/row[den],2) if row[den] else None
    return metrics


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS weekly_reports (
        start TEXT NOT NULL, shop TEXT NOT NULL, income INTEGER NOT NULL, booked INTEGER NOT NULL,
        source TEXT NOT NULL, recorded TEXT NOT NULL, PRIMARY KEY(start,shop)
    )''')
    db.execute('''CREATE TABLE IF NOT EXISTS weekly_report_audit (
        id INTEGER PRIMARY KEY, start TEXT NOT NULL, shop TEXT NOT NULL, actor TEXT NOT NULL,
        replaced TEXT NOT NULL, replacement TEXT NOT NULL, recorded TEXT NOT NULL
    )''')
    db.execute('CREATE TABLE IF NOT EXISTS weekly_report_metrics (start TEXT NOT NULL, shop TEXT NOT NULL, body TEXT NOT NULL, PRIMARY KEY(start,shop))')
    db.execute('CREATE TABLE IF NOT EXISTS weekly_report_cycle (id INTEGER PRIMARY KEY, through TEXT NOT NULL)')
    db.execute('''CREATE TABLE IF NOT EXISTS weekly_report_stock_income (
        start TEXT NOT NULL, shop TEXT NOT NULL, stock TEXT NOT NULL, income INTEGER NOT NULL,
        PRIMARY KEY(start,shop,stock)
    )''')

    db.execute('''CREATE TABLE IF NOT EXISTS weekly_report_platform (
        start TEXT NOT NULL, shop TEXT NOT NULL, booked INTEGER NOT NULL,
        income INTEGER NOT NULL, stock_income INTEGER NOT NULL, new_income INTEGER NOT NULL,
        PRIMARY KEY(start,shop)
    )''')


def settle(path, state, now, dispatch_path=None):
    if not state['homes']:
        return
    now = now.astimezone(REPORT_ZONE)
    latest = week_start(now.date())-WEEK
    with sqlite3.connect(path) as db:
        initialize(db)
        db.execute('BEGIN IMMEDIATE')
        previous = db.execute('SELECT through FROM weekly_report_cycle WHERE id=1').fetchone()
        start = date.fromisoformat(previous[0])+WEEK if previous else latest
        while start <= latest:
            source = '自动结算' if previous and start == latest and now.date().weekday() == 4 else '订单回算'
            recorded = now.isoformat()
            by_stock, by_platform = {}, {}
            for shop, amounts in totals_for_week(state, start, by_stock, by_platform).items():
                inserted = db.execute('INSERT OR IGNORE INTO weekly_reports VALUES (?,?,?,?,?,?)',
                                      (start.isoformat(), shop, *amounts, source, recorded))
                if inserted.rowcount:
                    db.execute('INSERT INTO weekly_report_platform VALUES (?,?,?,?,?,?)',
                               (start.isoformat(), shop, *by_platform[shop]))
                    db.executemany('INSERT INTO weekly_report_stock_income VALUES (?,?,?,?)',
                                   ((start.isoformat(), shop, stock, by_stock.get(shop, {}).get(stock, 0))
                                    for stock in INCOME_STOCKS))
            db.executemany('INSERT OR IGNORE INTO weekly_report_metrics VALUES (?,?,?)',
                           ((start.isoformat(),shop,json.dumps(row)) for shop,row in operating_metrics(state,start,dispatch_path).items()))
            db.execute('INSERT OR REPLACE INTO weekly_report_cycle VALUES (1,?)',(start.isoformat(),))
            start += WEEK


def history(path, today, shop=COMPANY, through=None, *, all_periods=False, dispatch_path=None, stock=''):
    if stock and stock not in INCOME_STOCKS:
        raise ValueError('请选择有效的房源来源')
    if through and through.year < 1900:
        raise ValueError('请选择 1900 年之后的周报日期')
    current = week_start(today)
    anchor = min(current, week_start(through)) if through else current
    _, content = read_state_record(path)
    state = json.loads(content)
    live_by_stock, live_by_platform = {}, {}
    live = totals_for_week(state, current, live_by_stock, live_by_platform)
    recalculated = {}
    live_metrics = operating_metrics(state, current, dispatch_path)
    grouped = shop == COMPANY_AND_TEAMS
    requested = (COMPANY, *REPORT_TEAMS) if grouped else (shop,)
    oldest = date.min if all_periods else anchor - 104 * WEEK
    reports = {}
    with sqlite3.connect(path) as db:
        initialize(db)
        db.execute('BEGIN')
        scopes = {row[0] for row in db.execute('SELECT DISTINCT shop FROM weekly_reports')} | live.keys()
        for scope in requested:
            rows = {key: values for key, *values in db.execute(
                'SELECT start,income,booked,source,recorded FROM weekly_reports WHERE shop=? AND start BETWEEN ? AND ?',
                (scope, oldest.isoformat(), anchor.isoformat()))}
            metrics = {key: json.loads(body) for key, body in db.execute(
                'SELECT start,body FROM weekly_report_metrics WHERE shop=? AND start BETWEEN ? AND ?',
                (scope, oldest.isoformat(), anchor.isoformat()))}
            splits = defaultdict(dict)
            for key, kind, income in db.execute(
                'SELECT start,stock,income FROM weekly_report_stock_income WHERE shop=? AND start BETWEEN ? AND ?',
                (scope, oldest.isoformat(), anchor.isoformat())):
                splits[key][kind] = income
            platforms = {key: dict(zip(PLATFORM_FIELDS, values)) for key, *values in db.execute(
                'SELECT start,booked,income,stock_income,new_income FROM weekly_report_platform '
                'WHERE shop=? AND start BETWEEN ? AND ?', (scope, oldest.isoformat(), anchor.isoformat()))}
            for key, row in rows.items():
                if key in platforms or row[2] not in ('自动结算', '订单回算'):
                    continue
                if key not in recalculated:
                    by_platform = {}
                    totals = totals_for_week(state, date.fromisoformat(key), platform_totals=by_platform)
                    recalculated[key] = totals, by_platform
                totals, by_platform = recalculated[key]
                if scope in totals and list(row[:2]) == totals[scope]:
                    platforms[key] = dict(zip(PLATFORM_FIELDS, by_platform[scope]))
            if anchor == current and scope in live:
                key = current.isoformat()
                rows[key] = (*live[scope], '本周实时', '')
                metrics[key] = live_metrics.get(scope, {})
                splits[key] = {kind: live_by_stock.get(scope, {}).get(kind, 0) for kind in INCOME_STOCKS}
                platforms[key] = dict(zip(PLATFORM_FIELDS, live_by_platform[scope]))
            reports[scope] = rows, metrics, splits, platforms

    def change(amount, reference):
        if amount is None or reference is None:
            return None
        return {'amount': amount - reference,
                'percent': None if reference == 0 else round(100 * (amount - reference) / abs(reference), 2)}

    def report_row(scope, key, start):
        rows, metrics, splits, platforms = reports[scope]

        def income_for(week):
            return splits.get(week, {}).get(stock) if stock else (rows[week][0] if week in rows else None)

        row = rows.get(key)
        if not row:
            return {'shop':scope,'start':key,'end':(start+timedelta(days=6)).isoformat(),
                    'income':None,'booked':None,'incomeByStock':{},'platform':{},'source':'','operations':None}
        weekly_key = (start - WEEK).isoformat() if (start - date.min).days >= 7 else ''
        yearly_key = (start - 52 * WEEK).isoformat() if (start - date.min).days >= 364 else ''
        current_count = metrics.get(key, {}).get('addedCount')

        def comparison(reference):
            if start == current or reference not in rows:
                return None
            return [change(income_for(key), income_for(reference)), change(row[1], rows[reference][1])]

        def count_change(reference):
            return change(current_count, metrics.get(reference, {}).get('addedCount')) if start != current else None

        return {'shop':scope,'start':key,'end':(start+timedelta(days=6)).isoformat(),
                'income':income_for(key),'incomeByStock':dict(splits.get(key, {})),
                'booked':row[1],'platform':platforms.get(key, {}),'source':row[2],'recorded':row[3],'operations':metrics.get(key),
                'addedWeek':count_change(weekly_key),'addedYear':count_change(yearly_key),
                'week':comparison(weekly_key),'year':comparison(yearly_key)}

    keys = sorted({key for rows, _, _, _ in reports.values() for key in rows}, reverse=True)
    result = []
    for key in keys:
        start = date.fromisoformat(key)
        if not all_periods and start < anchor - 52 * WEEK:
            break
        result.extend(report_row(scope, key, start) for scope in requested)
    return {'scopes':[COMPANY_AND_TEAMS,COMPANY,*sorted((scopes | set(REPORT_TEAMS))-{COMPANY,COMPANY_AND_TEAMS})],
            'rows':result,'stock':stock,'grouped':grouped,
            'period':{'start':anchor.isoformat(),'end':(anchor+timedelta(days=6)).isoformat()}}


def template():
    from openpyxl import Workbook
    book = Workbook()
    sheet = book.active
    sheet.title = '历史周报'
    sheet.append(HEADERS)
    sheet.freeze_panes = 'A2'
    for column,width in zip('ABCD',(20,24,20,22)):
        sheet.column_dimensions[column].width = width
    output = BytesIO()
    book.save(output)
    return output.getvalue()


def parse_workbook(contents, today):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    from xml.etree.ElementTree import ParseError
    from zipfile import BadZipFile
    try:
        book = load_workbook(BytesIO(contents),read_only=True,data_only=True)
    except (InvalidFileException, BadZipFile, ParseError, OSError, KeyError) as error:
        raise ValueError('无法读取 Excel，请使用有效的 .xlsx 模板') from error
    try:
        rows = book['历史周报'].iter_rows(values_only=True)
        if tuple(next(rows,())[:4]) != HEADERS:
            raise ValueError('请使用历史周报模板')
        seen = set()
        parsed = []
        for line, values in enumerate(rows,2):
            if line > 5001:
                raise ValueError('单次最多导入 5000 行')
            if not any(value is not None and value != '' for value in values):
                continue
            try:
                end,shop,income,booked = values[:4]
                if isinstance(end,datetime):
                    end = end.date()
                elif not isinstance(end,date):
                    end = date.fromisoformat(str(end))
                shop = shop_name(shop)
                if not shop or len(shop)>80 or end.year<1900 or end.weekday()!=3 or end>=week_start(today):
                    raise ValueError('日期须是已结束周期的周四，且须填写公司或门店')
                key = ((end-timedelta(days=6)).isoformat(),shop)
                if key in seen:
                    raise ValueError('同一期、同一门店出现重复')
                parsed.append((*key,cents(income),cents(booked)))
                seen.add(key)
            except (TypeError,ValueError) as error:
                raise ValueError(f'第 {line} 行：{error}') from None
        if not parsed:
            raise ValueError('表里没有可导入的周报数据')
        return parsed
    except KeyError:
        raise ValueError('缺少「历史周报」工作表，请使用模板') from None
    finally:
        book.close()


def import_history(path, rows, actor, replace=False, actor_session=None):
    from dispatch.operation_audit import append
    now = datetime.now(timezone.utc).isoformat()
    counts = {'inserted':0,'unchanged':0,'conflicts':0,'replaced':0}
    with sqlite3.connect(path) as db:
        initialize(db)
        db.execute('BEGIN IMMEDIATE')
        for start,shop,income,booked in rows:
            old = db.execute('SELECT income,booked,source,recorded FROM weekly_reports WHERE start=? AND shop=?',
                             (start,shop)).fetchone()
            new = (income,booked,'历史导入',now)
            if old is None:
                db.execute('INSERT INTO weekly_reports VALUES (?,?,?,?,?,?)',(start,shop,*new))
                counts['inserted'] += 1
                append(db, actor_session, '统计与历史周报', 'weekly', f'{start} · {shop}', {},
                       {'income': income, 'booked': booked}, action='导入周报')
            elif old[:2] == new[:2]:
                counts['unchanged'] += 1
            elif not replace:
                counts['conflicts'] += 1
            else:
                db.execute('INSERT INTO weekly_report_audit(start,shop,actor,replaced,replacement,recorded) VALUES (?,?,?,?,?,?)',
                           (start,shop,actor,json.dumps(old,ensure_ascii=False),json.dumps(new,ensure_ascii=False),now))
                db.execute('UPDATE weekly_reports SET income=?,booked=?,source=?,recorded=? WHERE start=? AND shop=?',
                           (income,booked,'人工更正',now,start,shop))
                db.execute('DELETE FROM weekly_report_platform WHERE start=? AND shop=?', (start, shop))
                if old[0] != income:
                    db.execute('DELETE FROM weekly_report_stock_income WHERE start=? AND shop=?', (start, shop))
                counts['replaced'] += 1
                append(db, actor_session, '统计与历史周报', 'weekly', f'{start} · {shop}',
                       {'income': old[0], 'booked': old[1]}, {'income': income, 'booked': booked}, action='更正周报')
    return counts


STAT_SHEETS = {
    '新增订单（含清洁费）': '新增订单',
    '当期收入': '当期收入',
    '后勤返工统计': '后勤返工',
    '客户投诉统计': '客户投诉',
    '房源入住率': '房源入住率',
}


def statistics_workbook(sections, filters, historical=None, shop=COMPANY):
    from openpyxl import Workbook
    from export_orders import is_money_field, write_sheet

    book = Workbook(write_only=True)

    def sheet(title, headers, rows):
        write_sheet(book,title,list(enumerate(headers)),(dict(enumerate(row)) for row in rows))

    summaries = [['统计周期',f"{filters.get('from','')} 至 {filters.get('to','')}"],
                 ['周报时区','北京时间'],['币种','AUD']]
    for key,label in [('address','房源地址'),('region','区域'),('team','团队'),('stock','房源来源'),('orderSource','订单来源'),('account','账号'),('sales','销售')]:
        if filters.get(key):
            summaries.append([label,filters[key]])
    summaries.extend([item['title'],item.get('summary','')] for item in sections)
    sheet('统计说明',['项目','内容'],summaries)
    for item in sections:
        headers = item.get('headers',[])
        rows = item.get('rows',[])
        if not headers:
            continue
        if len(headers)>24 or len(rows)>20000 or any(len(row)!=len(headers) for row in rows):
            raise ValueError('统计明细过多或格式无效，请缩小日期范围')
        converted = []
        for row in rows:
            values = []
            for header, value in zip(headers,row):
                if not isinstance(value,str):
                    raise ValueError('统计明细格式无效')
                value = value.strip()
                if value in ('','—'):
                    value = None
                elif value.startswith('AUD ') and is_money_field(header):
                    value = cents(value)/100
                elif header.endswith('率') and value.endswith('%'):
                    value = float(value[:-1])
                elif (header.endswith('晚数') or header in ('完工订单','返工订单')) and value.isdecimal():
                    value = int(value)
                values.append(value)
            converted.append(values)
        sheet(STAT_SHEETS[item['title']],[label+'（%）' if label.endswith('率') else label for label in headers],converted)

    if historical is not None:
        def delta(change, currency=False):
            if not change:
                return (None,None)
            return (change['amount']/100 if currency else change['amount'],change['percent'])

        def report_row(row):
            m = row['operations'] or {}
            platform = row.get('platform', {})
            def platform_amount(key):
                return platform[key]/100 if key in platform else None
            week,year = row.get('week') or [None,None],row.get('year') or [None,None]
            return [row.get('shop', shop),row['start'],row['end'],m.get('addedCount'),*delta(row.get('addedWeek')),*delta(row.get('addedYear')),
                    row['booked']/100 if row['booked'] is not None else None,platform_amount('booked'),*delta(week[1],True),*delta(year[1],True),
                    row['income']/100 if row['income'] is not None else None,
                    *(row['incomeByStock'][kind]/100 if kind in row.get('incomeByStock', {}) else None
                      for kind in ('存量房源','新拿房源')),
                    *(platform_amount(key) for key in ('income','stockIncome','newIncome')),*delta(week[0],True),*delta(year[0],True),
                    *(m.get(key) for key in ('occupancyRate','bookedNights','capacity','complaintRate','complaints','orders','resolved')),
                    row['source'],*(m.get(key) for key in ('reworkRate','rework','completed'))]

        income_header = '本期收入总额'
        if historical.get('stock'):
            income_header += '（' + historical['stock'] + '）'
        sheet('历史周报', ['公司或团队','开始日期','周四结束','新增订单数','单数环比差额','单数环比（%）','单数同比差额','单数同比（%）',
              '新增订单总额','平台新增订单总额','金额环比差额','金额环比（%）','金额同比差额','金额同比（%）',
              income_header,'存量房源当期收入','新拿房源当期收入',
              '平台本期收入总额','平台存量房源收入总额','平台新拿房源收入总额','收入环比差额','收入环比（%）','收入同比差额','收入同比（%）',
              '入住率（%）','已订晚数','周期套晚','客诉率（%）','客诉单数','入住订单数','已解决客诉数',
              '来源','返工率（%）','返工单数','完工单数'],(report_row(row) for row in historical['rows']))

    output = BytesIO()
    book.save(output)
    return output.getvalue()
