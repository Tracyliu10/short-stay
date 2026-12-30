"""Build administrator-only Excel workbooks from saved portal and dispatch records."""

from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from io import BytesIO
from itertools import groupby
import json
import re
import sqlite3
import unicodedata
from zoneinfo import ZoneInfo


def columns(spec):
    return tuple(tuple(field.split(':', 1)) for field in spec.split('|'))


HOME = columns('地址:房源地址|region:区域|team:团队|operator:CM|adminName:Admin|layout:户型|listingType:房源类型|listingStatus:上线状态|stock:房源来源|licence:牌照编号|licenceExpiry:牌照到期日|家具家电:家具家电|软装:软装|能源:能源开通状态|网络:网络开通状态')
ORDER = columns('id:订单编号|地址:房源地址|region:区域|team:团队|operator:CM|adminName:Admin|salesName:销售|platform:订单来源|account:平台账号|bookingType:订单类型|listingType:房源类型|booked_at:接单日期|checkin:入住日期|checkout:退房日期|nights:住宿晚数|guestCount:入住人数|tenant:租客|phone:电话|total:订单总额|cleaning:清洁费|nightly:每晚净价|status:状态|relocationDate:沟通换房日期|relocationAddress:换房地址|furnitureState:家具家电|decoration:软装状态|setupProgress:软装进度|cleaningProgress:退租清洁进度|claimStage:定损情况|keyPickup:取钥匙方式|keyNote:取钥匙备注|keyReturn:还钥匙方式|keyReturnNote:还钥匙备注|notes:特殊要求')
CALENDAR = columns('地址:房源地址|region:区域|team:团队|listingStatus:上线状态|id:订单编号|checkin:入住日期|checkout:退房日期|nights:住宿晚数|tenant:租客|total:订单总额（AUD）|netRent:租金（AUD）|status:订单状态|relocationAddress:换房地址')
UTILITIES = columns('地址:房源地址|region:区域|team:团队|operator:CM|firstCheckin:首单入住日期|能源:能源开通状态|网络:网络开通状态|使用邮箱:使用邮箱|使用电话:使用电话|备注:备注|能源供应商:能源供应商|能源账户名:能源账户名|能源账号:能源账号|能源实际开通日期:能源实际开通日期|能源计划关闭日期:能源计划关闭日期|能源关闭状态:能源关闭状态|网络供应商:网络供应商|网络账户名:网络账户名|网络账号:网络账号|网络套餐:网络套餐|网络实际开通日期:网络实际开通日期|网络计划关闭日期:网络计划关闭日期|网络关闭状态:网络关闭状态')
CLAIMS = columns('id:订单编号|地址:房源地址|region:区域|team:团队|operator:CM|salesName:销售|tenant:租客|phone:电话|checkout:退房日期|inspection:查房反馈|feedback:查房反馈说明|damage:定损情况|amount:定损金额|detail:定损详情|platformStage:平台申报|caseNumber:平台案件号|received:到账金额|arrival:到账日期|photoNames:定损照片文件名|invoiceNames:维修账单文件名')
DISPATCH = columns('id:订单编号|property:房源地址|region:区域|layout:户型|type:订单类型|role:下单来源|status:订单状态|checkout:可进场时间|checkin:下次入住时间|start:计划开工|end:计划完工|team:清洁团队|tenantName:租客姓名|phone:租客电话|price:商定金额|paymentStatus:支付情况|furniture:是否进家具家电|keyPickup:取钥匙方式|keyNote:取钥匙备注|keyReturn:还钥匙方式|keyReturnNote:还钥匙备注|notes:备注|issue:异常说明|photos:查房照片数量|hasReceipt:付款凭证')
HISTORY = columns('id:订单编号|at:时间|action:操作|by:操作人|detail:详情')
LABELS = {'home':'短租房源','short':'短租订单','calendar':'房态看板','utility':'能源网络开通',
          'clean':'清洁和布置调度台','claims':'退租房源定损'}


def amount(value):
    try:
        result = Decimal(str(value))
        return result if result.is_finite() else None
    except (InvalidOperation, ValueError):
        return None


def duration(row):
    try:
        return (date.fromisoformat(row['checkout']) - date.fromisoformat(row['checkin'])).days
    except (KeyError, ValueError, TypeError):
        return None


def portal_destinations(homes):
    by_address = defaultdict(list)
    for home in homes.values():
        if home.get('listingType') != '引流房源':
            by_address[str(home.get('address') or '').strip().lower()].append(home)

    def destination(order):
        home = homes.get(order.get('property'))
        if not home:
            return None
        address = (order.get('relocationAddress') or '').strip().lower()
        if address:
            return next((item for item in by_address.get(address, ()) if item['id'] != home['id']), None)
        if order.get('listingType') != '引流房源' and home.get('listingType') != '引流房源':
            return home

    return destination


def dispatch_sources(db):
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pilot_dispatch'").fetchone():
        return {}
    return dict(db.execute('SELECT order_id, source FROM pilot_dispatch'))


def dispatch_actual_homes(records, sources, state):
    if not sources:
        return records
    destination = portal_destinations({row['id']: row for row in state['homes']})
    source_ids = set(sources.values())
    actual = {row['id']: destination(row) for row in state['orders'] if row['id'] in source_ids}
    result = []
    for row in records:
        if row['id'] not in sources:
            result.append(row)
            continue
        home = actual.get(sources[row['id']])
        if home:
            result.append(dict(row, property=home['address'], region=home.get('region') or row.get('region')))
    return result


def dispatch_records(path, state=None):
    with sqlite3.connect(path) as db:
        db.execute('BEGIN')
        records = [dict(json.loads(body), id=identifier) for identifier, body in db.execute('SELECT id, body FROM orders ORDER BY id DESC')]
        photos = dict(db.execute('SELECT order_id, count(*) FROM inspection_photos GROUP BY order_id'))
        if state is not None:
            records = dispatch_actual_homes(records, dispatch_sources(db), state)
    return records, photos


def furniture_value(value):
    return {'待家具家电': '带家具家电', '不带家具家电': '待进家具家电'}.get(value, value)


def sales_display_name(name):
    value = (name or '').strip()
    if re.fullmatch(r'Pansy\s+Huang(?:\s*[黄黃][悦悅]晴)?(?:\s*[(（]\s*Pansy\s+Huang(?:\s*[黄黃][悦悅]晴)?\s*[)）])?', value, re.I):
        return 'Pansy Huang'
    return value


def portal_rows(state, dispatch_statuses):
    homes = {row['id']: row for row in state['homes']}
    tasks = {(row.get('order'), row.get('type')): dispatch_statuses.get(row.get('dispatchId'), row.get('status'))
             for row in state['tasks']}
    orders = []
    destination = portal_destinations(homes)
    for row in state['orders']:
        home = homes.get(row.get('property'), {})
        out = dict(row, 地址=home.get('address'), region=home.get('region'), salesName=sales_display_name(row.get('salesName')))
        for key in ('team', 'operator', 'adminName'):
            out[key] = home.get(key) or row.get(key)
        out['listingType'] = home.get('listingType') or row.get('listingType') or '直租房源'
        actual = destination(row) or home
        out['furnitureState'] = furniture_value(actual.get('家具家电'))
        out['decoration'] = actual.get('软装')
        out['notes'] = '\n'.join(dict.fromkeys(value.strip() for value in
                                               (row.get('notes') or '', row.get('furnitureNote') or '')
                                               if value.strip()))
        out['guestCount'] = int(row['guestCount']) if row.get('guestCount') else None
        out['nights'] = duration(row)
        out['total'], out['cleaning'] = amount(row.get('total')), amount(row.get('cleaning'))
        if out['total'] is not None and out['cleaning'] is not None:
            out['netRent'] = out['total'] - out['cleaning']
            if out['nights'] and out['nights'] > 0:
                out['nightly'] = round(out['netRent'] / out['nights'], 2)
        out['setupProgress'] = tasks.get((row['id'], '软装布置')) or actual.get('软装')
        out['cleaningProgress'] = tasks.get((row['id'], '退租清洁')) or '未派单'
        out['claimStage'] = (row.get('claimDetails') or {}).get('damage') or row.get('claim')
        orders.append(out)
    return homes, orders


def calendar_rows(homes, orders):
    by_home = defaultdict(list)
    for order in orders:
        if '取消' not in order.get('status', ''):
            by_home[order['property']].append(order)
    for identifier, home in homes.items():
        for order in by_home.get(identifier) or [{}]:
            yield dict(order, 地址=home.get('address'), region=home.get('region'),
                       team=home.get('team'), listingStatus=home.get('listingStatus') or '上线')


def utility_rows(homes, orders):
    destination = portal_destinations(homes)
    operators = defaultdict(set)
    first_checkins = {}
    for order in orders:
        if '取消' in order.get('status', ''):
            continue
        home = destination(order)
        if home:
            identifier = home['id']
            operators[identifier].add(order.get('operator') or '')
            checkin = order.get('checkin')
            if checkin and (identifier not in first_checkins or checkin < first_checkins[identifier]):
                first_checkins[identifier] = checkin
    for identifier in sorted(operators, key=lambda key: (first_checkins.get(key, '9999-12-31'), homes[key].get('address', ''))):
        row = dict(homes[identifier], operator='、'.join(sorted(operators[identifier] - {''})),
                   firstCheckin=first_checkins.get(identifier))
        row['地址'] = row.get('address')
        for key, legacy in {
            '能源账户名': ('能源 Account Holder','能源 Account Name'), '能源账号': ('能源 Account Number',),
            '网络账户名': ('网络 Account Holder','网络 Account Name'), '网络账号': ('网络 Account Number',),
            '能源计划关闭日期': ('能源关闭日期',), '网络计划关闭日期': ('网络关闭日期',),
        }.items():
            if key not in row:
                row[key] = next((row[k] for k in legacy if row.get(k)), None)
        for key in ('能源关闭状态', '网络关闭状态'):
            row.setdefault(key, '待关闭')
        yield row


def claim_rows(orders, homes, source_orders):
    destination = portal_destinations(homes)
    sources = {order['id']: order for order in source_orders}
    for row in orders:
        if row['status'] not in ('已退房', '待定损', '已完结'):
            continue
        home = destination(sources[row['id']])
        if not home:
            continue
        row = dict(row, 地址=home.get('address'), region=home.get('region'),
                   team=home.get('team') or row.get('team'), operator=home.get('operator') or row.get('operator'))
        claim = row.get('claimDetails') or {}
        details = {key: claim.get(key) for key in ('inspection','feedback','detail','caseNumber','arrival')}
        details['inspection'] = details['inspection'] or '待查房反馈'
        stage = claim.get('damage') or row.get('claim') or '待确认'
        details['platformStage'] = (stage if stage in ('已到账','已结案') else '已提交平台'
                                    if claim.get('caseNumber') or stage == '已提交平台' else '不适用'
                                    if stage == '无损' else '进行中' if stage == '定损跟进中' else '未申报')
        yield dict(row, **details, damage=stage, amount=amount(claim.get('amount')), received=amount(claim.get('received')),
                   photoNames=', '.join(str(file.get('name', '')) for file in claim.get('photos') or []),
                   invoiceNames=', '.join(str(file.get('name', '')) for file in claim.get('invoice') or []))


AUD_FORMAT = '"AUD $"#,##0.00;"AUD $"-#,##0.00'


def is_money_field(label):
    return '（%）' not in label and any(word in label for word in
        ('金额','总额','清洁费','净价','租金','收入','差额')) and '单数' not in label


def write_sheet(book, title, fields, rows):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet = book.create_sheet(title)
    sheet.freeze_panes = 'A2'
    header = []
    for index, (_, label) in enumerate(fields, 1):
        sheet.column_dimensions[get_column_letter(index)].width = 34 if any(key in label for key in ('地址','备注','详情','文件名')) else 20
        cell = WriteOnlyCell(sheet, value=label)
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = PatternFill('solid', fgColor='123536')
        header.append(cell)
    sheet.append(header)
    count = 1
    for row in rows:
        cells = []
        for key, label in fields:
            value = row.get(key)
            if value not in (None,'') and is_money_field(label):
                number = amount(value)
                if number is not None:
                    cell = WriteOnlyCell(sheet, value=number)
                    cell.number_format = AUD_FORMAT
                    cells.append(cell)
                    continue
            if value is not None and not isinstance(value, (int, float, Decimal)):
                value = ILLEGAL_CHARACTERS_RE.sub('', str(value))[:32767]
                cell = WriteOnlyCell(sheet, value=value)
                cell.data_type = 's'
                cells.append(cell)
            else:
                cells.append(value)
        sheet.append(cells)
        count += 1
    sheet.auto_filter.ref = f'A1:{get_column_letter(len(fields))}{count}'


def matches_order_source(order, source):
    if not source:
        return True
    if source == '直销订单':
        return order.get('platform') == '直销'
    return source == '平台订单' and order.get('platform') in {'Airbnb', 'Booking', 'Agoda', 'Trip'}


BOARD_ORDER_DATE_FIELDS = (('checkin', 'inFrom', 'inTo'), ('checkout', 'outFrom', 'outTo'))


def board_date_bounds(filters):
    bounds = []
    for field, from_key, to_key in BOARD_ORDER_DATE_FIELDS:
        lower, upper = filters.get(from_key, ''), filters.get(to_key, '')
        if lower or upper:
            if lower:
                lower = date.fromisoformat(lower).isoformat()
            if upper:
                upper = date.fromisoformat(upper).isoformat()
            if lower and upper and lower > upper:
                raise ValueError('入住或退房筛选的开始日期不能晚于结束日期。')
            bounds.append((field, lower, upper))
    return bounds


def matches_board_dates(order, bounds):
    return all((value := order.get(field)) and (not lower or lower <= value)
               and (not upper or value <= upper) for field, lower, upper in bounds)


def board_data(state, filters):
    filters = filters or {}
    start = datetime.now(ZoneInfo('Australia/Sydney')).date()
    start = date.fromisoformat(filters['from']) if filters.get('from') else start
    end = date.fromisoformat(filters['to']) if filters.get('to') else start + timedelta(days=119)
    span = (end - start).days
    if not 0 <= span <= 366:
        raise ValueError('请选择有效日期范围，最多 367 天。')

    def normalize(value):
        return ''.join(unicodedata.normalize('NFKC', value or '').lower().split())

    homes, orders = portal_rows(state, {})
    query = normalize(filters.get('address'))
    homes = {key: home for key, home in homes.items()
             if query in normalize(home.get('address'))
             and (not filters.get('region') or home.get('region') == filters['region'])
             and (not filters.get('team') or home.get('team') == filters['team'])
             and (not filters.get('cm') or home.get('operator') == filters['cm'])
             and (not filters.get('listingType') or (home.get('listingType') or '直租房源') == filters['listingType'])}
    orders = [order for order in orders if order['property'] in homes
              and order['checkin'] <= end.isoformat() and order['checkout'] >= start.isoformat()]
    sales = sales_display_name(filters.get('sales'))
    source = filters.get('orderSource')
    bounds = board_date_bounds(filters)
    if sales or source or bounds:
        orders = [order for order in orders if (not sales or order.get('salesName') == sales)
                  and matches_order_source(order, source) and matches_board_dates(order, bounds)
                  and '取消' not in order.get('status', '')]
        booked_homes = {order['property'] for order in orders}
        homes = {key: home for key, home in homes.items() if key in booked_homes}
    return homes, orders, [start + timedelta(days=offset) for offset in range(span + 1)]


def calendar_booking_text(row):
    parts = [str(row.get('tenant') or row['id']), f"{row['checkin']} 至 {row['checkout']}"]
    if row.get('total') is not None:
        parts.append(f"总额 AUD ${row['total']:,.2f}")
    if row.get('netRent') is not None:
        parts.append(f"租金 AUD ${row['netRent']:,.2f}")
    return ' · '.join(parts)


def write_calendar(book, homes, orders, dates):
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.comments import Comment
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    sheet = book.create_sheet(LABELS['calendar'])
    sheet.freeze_panes = 'C3'
    sheet.column_dimensions['A'].width = 34
    sheet.column_dimensions['B'].width = 16
    for col in range(3, len(dates) + 3):
        sheet.column_dimensions[get_column_letter(col)].width = 16
    fills = {name: PatternFill('solid', fgColor=color) for name, color in
             {'vacant':'FDD8D5','booked':'CDEED8','conflict':'FFE6AE','header':'123536'}.items()}

    def text_cell(value, style=None):
        value = ILLEGAL_CHARACTERS_RE.sub('', str(value or ''))[:32767]
        cell = WriteOnlyCell(sheet, value=value)
        cell.data_type = 's'
        cell.alignment = Alignment(horizontal='left', vertical='center', shrink_to_fit=True)
        if style:
            cell.fill = fills[style]
        if style == 'header':
            cell.font = Font(color='FFFFFF', bold=True)
        return cell

    sheet.append([text_cell('红色 · 待接单', 'vacant'), text_cell('绿色 · 有订单', 'booked'),
                  text_cell('黄色 · 冲突', 'conflict')])
    labels = [text_cell(label, 'header') for label in ('房源地址','区域')]
    for day in dates:
        cell = WriteOnlyCell(sheet, value=day)
        cell.number_format = 'yyyy-mm-dd'
        cell.fill = fills['header']
        cell.font = Font(color='FFFFFF', bold=True)
        labels.append(cell)
    sheet.append(labels)
    start_day, end_day = dates[0].isoformat(), dates[-1].isoformat()
    by_home = defaultdict(list)
    for order in orders:
        if '取消' not in order['status']:
            by_home[order['property']].append(order)
    for index, (identifier, home) in enumerate(homes.items(), 3):
        cells = [text_cell(home.get('address')), text_cell(home.get('region'))]
        daily = defaultdict(list)
        for order in by_home[identifier]:
            first = date.fromisoformat(max(order['checkin'], start_day))
            last = min(date.fromisoformat(order['checkout']) - timedelta(days=1), date.fromisoformat(end_day))
            for offset in range((last - first).days + 1):
                daily[first + timedelta(days=offset)].append(order)
        sheet.row_dimensions[index].height = 22
        column = 3
        for _, group in groupby(dates, key=lambda day: tuple(row['id'] for row in daily[day])):
            days = list(group)
            matches = daily[days[0]]
            span = len(days)
            style = 'conflict' if len(matches) > 1 else 'booked' if matches else 'vacant'
            title = '  /  '.join(calendar_booking_text(row) for row in matches)
            cell = text_cell(title, style)
            if matches and span < 4 * len(matches):
                cell.comment = Comment(title, '订单运营后台', width=460, height=75)
            if matches and span > 1:
                first_col = get_column_letter(column)
                last_col = get_column_letter(column + span - 1)
                sheet.merged_cells.add(f'{first_col}{index}:{last_col}{index}')
            cells.append(cell)
            cells.extend(text_cell('', style) for _ in range(span - 1))
            column += span
        sheet.append(cells)


def export_workbook(kind, state, dispatch_db, board_filters=None):
    from openpyxl import Workbook

    book = Workbook(write_only=True)
    dispatch, photo_counts = dispatch_records(dispatch_db, state if kind == 'clean' else None) if kind in ('short', 'clean') else ([], {})
    if kind == 'clean':
        rows = (dict(row, photos=photo_counts.get(row['id'], 0), hasReceipt='有' if row.get('receipt') else '无')
                for row in dispatch)
        write_sheet(book, LABELS[kind], DISPATCH, rows)
        history = (dict(id=row['id'], at=event.get('at'), action=event.get('action'),
                        by=event.get('by') or event.get('actor'),
                        detail={key: value for key, value in event.items() if key not in ('at','action','by','actor')})
                   for row in dispatch for event in row.get('history', []))
        write_sheet(book, '操作记录', HISTORY, history)
    elif kind == 'calendar':
        homes, orders, dates = board_data(state, board_filters)
        write_calendar(book, homes, orders, dates)
        write_sheet(book, '订单明细', CALENDAR, calendar_rows(homes, orders))
    else:
        homes, orders = portal_rows(state, {row['id']:row.get('status') for row in dispatch})
        fields, rows = {
            'home': (HOME, (dict(row, 地址=row.get('address'), listingStatus=row.get('listingStatus') or '上线', 家具家电=furniture_value(row.get('家具家电'))) for row in homes.values())),
            'short': (ORDER, orders),
            'utility': (UTILITIES, utility_rows(homes, state['orders'])),
            'claims': (CLAIMS, claim_rows(orders, homes, state['orders'])),
        }[kind]
        write_sheet(book, LABELS[kind], fields, rows)
    output = BytesIO()
    book.save(output)
    return output.getvalue()
