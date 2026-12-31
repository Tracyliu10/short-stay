"""Run the portal and the original dispatch console with isolated test data."""
import argparse
import base64
from export_orders import LABELS, dispatch_actual_homes, dispatch_sources, export_workbook, portal_destinations
from portal_store import (COMPLAINT_ROLES, COMPLAINT_VIEW_ROLES, PORTAL_WRITE_ROLES, ROLES, STATS_ROLES,
                          complaint_fields, update_complaint, exchange)
from portal_pages import read_home_page, read_order_page, read_panel_view, search_key
from import_orders import read_rows, sync_clean_orders
import json
from datetime import date, datetime
from zipfile import BadZipFile
import weekly_reports
from dispatch import operation_audit
import os
from pathlib import Path
import sqlite3
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parent
STATE = ROOT / '.test-data'
STATE.mkdir(mode=0o700, exist_ok=True)
os.environ['CLEANING_DB_PATH'] = str(STATE / 'dispatch.sqlite3')
os.environ['CLEANING_ADMIN_USER'] = 'admin'
TEST_PASSWORD = os.environ.get('SHORT_STAY_TEST_PASSWORD', 'demo123')
os.environ['CLEANING_ADMIN_PASSWORD'] = TEST_PASSWORD
os.environ['CLEANING_ACCOUNTS'] = json.dumps({
    name: {'name': name, 'role': role, 'password': TEST_PASSWORD}
    for name, role in {'ops':'ops', 'cm':'cm', 'sales':'sales', 'front':'viewer',
                       'rentaladmin':'viewer', 'energy':'viewer'}.items()
})

from dispatch import server
from dispatch.operations_alerts import SITE_ZONE, active_rework, scan_booking_alerts, start_alert_worker

DISPATCH_ROLES = {'admin', 'cm', 'juniorcm'}


class CleaningDuplicates:
    def __init__(self, db, state):
        self.addresses = {search_key(home.get('address')) for home in state['homes']
                          if home.get('address') and home.get('listingType') != '引流房源'}
        bookings = {order['id']: order for order in state['orders']}
        self.linked_dates = {row_id: bookings[source].get('checkout') for row_id, source in dispatch_sources(db).items()
                             if source in bookings}
        self.existing = {row_id: self.key(json.loads(body), row_id)
                         for row_id, body in db.execute('SELECT id,body FROM orders')}

    def key(self, order, order_id=None):
        if order.get('type') not in server.TYPES or order['type'] == '软装布置' or order.get('status') == '已取消':
            return None
        address = search_key(order.get('property'))
        if address not in self.addresses:
            return None
        value = (self.linked_dates.get(order_id) or order.get('vacatedDate') or order.get('checkout'))
        if not value:
            return None
        try:
            return address, date.fromisoformat(value[:10]).isoformat()
        except (TypeError, ValueError):
            return None

    def check(self, order, order_id=None, previous=None, *, batch_id=None):
        key = self.key(order, order_id)
        if not key:
            if batch_id is not None and order_id is not None:
                self.existing.pop(order_id, None)
            return
        if previous is not None and self.key(previous, order_id) == key:
            if (previous.get('status'), order.get('status')) != ('待派单', '已排班'):
                return
        for existing_id, existing in self.existing.items():
            if existing_id != order_id and existing == key:
                source = f'（调度单 #{existing_id}）' if isinstance(existing_id, int) else '（同一批导入）'
                raise ValueError(f'该直租房源在 {key[1]} 已有退租清洁工单{source}，请在原工单上派工或改期。')
        if batch_id is not None:
            self.existing[order_id if order_id is not None else batch_id] = key



def check_first_furnishing(state, order_id):
    orders = state['orders']
    order = next((row for row in orders if row['id'] == order_id), None)
    destination = portal_destinations({row['id']: row for row in state['homes']})
    home = destination(order) if order else None
    message = '仅实际入住房源的首笔有效订单可以派软装布置。'
    if not home:
        raise ValueError(message)
    candidates = (
        row for row in orders
        if row.get('checkin') and '取消' not in row.get('status', '') and destination(row) is home
    )
    first = min(candidates, key=lambda row: (row['checkin'], row['id']), default=None)
    if first is None or first['id'] != order_id or order.get('status') == '已完结':
        raise ValueError(message)
    if home.get('软装') in ('已布置', '不需要'):
        raise ValueError('此房源当前无需安排软装布置。')


def set_current_arrivals(rows, sources, state):
    by_id = {row['id']: row for row in state['orders']}
    destination = portal_destinations({home['id']:home for home in state['homes']})
    by_home = {}
    for booking in state['orders']:
        if '取消' in booking.get('status', '') or not booking.get('checkin'):
            continue
        home = destination(booking)
        if home:
            by_home.setdefault(home['id'], []).append(booking)
    for row in rows:
        source = by_id.get(sources.get(row['id']))
        actual = destination(source) if source else None
        if not actual or not source.get('checkout'):
            continue
        following = [booking['checkin'] for booking in by_home.get(actual['id'], ())
                     if booking['id'] != source['id'] and booking['checkin'] >= source['checkout']]
        if following:
            row['currentNextCheckin'] = min(following)


class TestHandler(server.Handler):
    def dispatch_order_rows(self, db, rows):
        sources = dispatch_sources(db)
        if not sources:
            return rows
        _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
        state = portal['data']
        projected = dispatch_actual_homes(rows, sources, state)
        for row in projected:
            if row['id'] in sources:
                row['linkedShortStay'] = True
        waiting = [row for row in projected if row['id'] in sources and active_rework(row)]
        if waiting:
            set_current_arrivals(waiting, sources, state)
        return projected

    def validate_dispatch_order(self, db, order, *, order_id=None, previous=None):
        if order.get('type') == '软装布置':
            return
        _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
        duplicates = CleaningDuplicates(db, portal['data'])
        duplicates.check(order, order_id, previous)

    def update_rework_context(self, db, order_id, order):
        if order.get('status') != '待验收' and not active_rework(order):
            return
        sources = dispatch_sources(db)
        if order_id in sources:
            _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
            row = dict(order, id=order_id)
            set_current_arrivals([row], sources, portal['data'])
            if row.get('currentNextCheckin'):
                order['currentNextCheckin'] = row['currentNextCheckin']

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ('/weekly-reports','/weekly-reports/template'):
            return self.weekly_report_get(path, parse_qs(urlsplit(self.path).query))
        if path.startswith('/portal-export/'):
            return self.portal_export(path.removeprefix('/portal-export/'), urlsplit(self.path).query)
        if path == '/date-range.js':
            return self.reply(200, (ROOT/'date-range.js').read_bytes(), 'text/javascript')
        if path == '/portal-audit':
            return self.portal_audit(parse_qs(urlsplit(self.path).query))
        if path == '/portal-state':
            return self.portal_state()
        if path in ('/portal-homes', '/portal-orders', '/portal-panel'):
            return self.portal_list(path, parse_qs(urlsplit(self.path).query))
        if path == '/import-template' and self.session().get('role') == 'admin':
            self.reply(200,(ROOT/'templates'/'订单批量导入模板.xlsx').read_bytes(),'application/octet-stream')
        elif path == '/':
            self.reply(200, (ROOT / 'index.html').read_bytes(), 'text/html')
        elif path == '/dispatch':
            self.path = '/'
            super().do_GET()
        else:
            super().do_GET()

    def do_POST(self):
        if self.path == '/portal-state':
            return self.portal_state(write=True)
        if self.path == '/pilot-import':
            return self.import_orders()
        if self.path == '/statistics/export':
            return self.statistics_export()
        if self.path == '/weekly-reports/import':
            return self.weekly_report_import()
        if self.path == '/portal-complaint':
            return self.portal_complaint()
        if self.path != '/pilot-dispatch':
            return super().do_POST()
        session = self.session()
        if session.get('role') not in DISPATCH_ROLES:
            return self.reply(403, {'error':'此测试账号无权派单'})
        try:
            size = int(self.headers['Content-Length'])
            if not 0 < size <= 16000:
                raise ValueError('提交内容超出限制')
            data = json.loads(self.rfile.read(size))
            kind = {'退租清洁': '直销短租' if data.get('platform') == '直销' else 'Airbnb',
                    '软装布置': '软装布置'}[data['taskType']]
            clean = kind != '软装布置'
            handover = data.get('cleaningUse', '')
            selected = server.HANDOVER_TYPES.get(handover, handover)
            if selected and (not clean or selected not in server.HANDOVER_TYPES.values()):
                raise ValueError('请选择有效的清洁订单类型')
            if selected:
                kind = selected

            slot = data['accessDate'] + 'T' + data['accessTime']
            access = server.datetime.fromisoformat(slot)
            earliest = data['checkout'] if clean else data['checkin']
            if clean and access.date().isoformat() < earliest:
                raise ValueError('清洁可进场时间不能早于退租日')
            if not server.clock_time(8) <= access.time() <= server.clock_time(22):
                raise ValueError('可进场时间须在 08:00 至 22:00 之间')
            next_checkin = data.get('nextCheckin', '') if clean else ''
            if next_checkin and access.date().isoformat() > next_checkin:
                raise ValueError('可进场日期晚于下一位住客入住日')
            layout = {'Room (House)':'single room','Room (APT)':'single room'}.get(
                data['layout'], data['layout'].lower())
            order = {
                'role':'cm', 'type':kind, 'status':'待派单', 'team':'', 'start':'', 'end':'',
                'history':[], 'issue':'', 'checkin':'', 'checkout':slot,
                'nextCheckinDate':next_checkin,
                'property':data['address'], 'region':data['region'], 'layout':layout,
                'phone':data.get('phone',''), 'tenantName':data.get('tenant',''),
                'notes':data.get('notes',''),
            }
            if clean:
                order.update(server.key_details(data))
                order.update(server.handover_details(kind))
                if next_checkin:
                    # Source bookings currently record dates only. Do not invent a time.
                    order['notes'] = (order['notes'] + '\n下一位住客入住日期：' + next_checkin).strip()
            else:
                order.update(server.key_details(data))
                furniture_state = data.get('furnitureState')
                if furniture_state in ('待确认', '带家具家电', '待进家具家电'):
                    order['furnitureState'] = furniture_state
                    legacy_flag = {'带家具家电': 'no', '待进家具家电': 'yes'}.get(furniture_state)
                    if legacy_flag:
                        order['furniture'] = legacy_flag
                elif data.get('furniture') in ('yes', 'no'):
                    order['furniture'] = data['furniture']
                order['phone'] = ''
            if not all(isinstance(v, str) and len(v) <= 1000 for v in order.values() if not isinstance(v,list)):
                raise ValueError('请核对派单字段')
            with sqlite3.connect(server.DB, isolation_level=None) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS pilot_dispatch (source TEXT, kind TEXT, order_id INTEGER, PRIMARY KEY(source, kind))')
                linked = db.execute(
                    "SELECT link.kind, link.order_id, json_extract(work.body, '$.status') "
                    "FROM pilot_dispatch AS link LEFT JOIN orders AS work ON work.id=link.order_id "
                    "WHERE link.source=? AND (link.kind=? OR (? AND link.kind<>?))",
                    (data['id'], kind, clean, '软装布置')
                ).fetchall()
                _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
                state = portal['data']
                if not clean:
                    check_first_furnishing(state, data['id'])
                source = next((row for row in state['orders'] if row['id'] == data['id']), None)
                destination = portal_destinations({row['id']: row for row in state['homes']})
                actual = destination(source) if source else None
                if not actual or actual['address'] != data['address']:
                    raise ValueError('请核对订单当前的实际入住地址，再重新派单。')
                if '取消' in source.get('status', ''):
                    raise ValueError('已取消的订单无法派单。')
                historic_ids = {task.get('dispatchId') for task in state['tasks']
                                if task.get('order') == source['id'] and task.get('superseded')}
                for _, linked_id, status in linked:
                    if status != '已取消' and not (status == '已完成' and linked_id in historic_ids):
                        return self.reply(200, {'id': linked_id})
                if clean:
                    if access.date().isoformat() < source['checkout']:
                        raise ValueError('清洁可进场时间不能早于订单退租日')
                    order['vacatedDate'] = source['checkout']
                    CleaningDuplicates(db, state).check(order)
                    amount = server.Decimal(str(source.get('cleaning', '')))
                    if not amount.is_finite() or not 0 <= amount <= 999999:
                        raise ValueError('请核对短租订单中的清洁费。')
                    order.update(price=format(amount, '.2f'), paymentStatus='已支付')
                db.execute('UPDATE order_number SET last_id = max(last_id, (SELECT coalesce(max(id), 0) FROM orders)) + 1')
                order_id = db.execute('SELECT last_id FROM order_number').fetchone()[0]
                db.execute('INSERT INTO orders VALUES (?,?)', (order_id,json.dumps(order)))
                # Replace the active link only after the new order passes all dispatch checks.
                db.executemany('DELETE FROM pilot_dispatch WHERE source=? AND kind=? AND order_id=?',
                               ((data['id'], old_kind, linked_id) for old_kind, linked_id, _ in linked))
                db.execute('INSERT INTO pilot_dispatch VALUES (?,?,?)', (data['id'],kind,order_id))
                operation_audit.dispatch_event(db, session, order_id, {}, order, '派单')
                db.commit()
            self.reply(200, {'id':order_id})
        except (ValueError, TypeError, KeyError, server.InvalidOperation) as error:
            self.reply(400, {'error':str(error) if isinstance(error, ValueError) else '派单资料不完整'})

    def portal_export(self, kind, query):
        session = self.session()
        if not session:
            return self.reply(401, {'error': '登录已过期，请重新登录。'})
        role = session.get('role')
        if role != 'admin' and not (role == 'hrfinance' and kind == 'short'):
            return self.reply(403, {'error': '此账号无权导出该板块。'})
        if kind not in LABELS:
            return self.reply(404, {'error': '找不到该导出板块。'})
        try:
            state = exchange(STATE / 'portal.sqlite3', role)[1]['data']
            filters = {key: values[0] for key, values in parse_qs(query).items()} if kind == 'calendar' else None
            content = export_workbook(kind, state, server.DB, filters)
        except ModuleNotFoundError:
            return self.reply(503, {'error': '服务器缺少 Excel 导出依赖 openpyxl。'})
        except ValueError:
            return self.reply(400, {'error': '无法导出，请检查日期范围和记录格式。'})
        except (sqlite3.Error, TypeError, KeyError):
            return self.reply(503, {'error': '暂时无法生成 Excel，请稍后重试。'})
        self.reply(200, content, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def statistics_export(self):
        role = self.session().get('role')
        if role not in STATS_ROLES:
            return self.reply(403, {'error':'此账号无权导出统计'})
        try:
            size = int(self.headers.get('Content-Length','0'))
            if not 0 < size <= 8_000_000:
                raise ValueError('统计结果过大，请缩小日期范围')
            payload = json.loads(self.rfile.read(size))
            sections = payload.get('sections',[])
            filters = payload.get('filters',{})
            titles = [section['title'] for section in sections]
            allowed = set(weekly_reports.STAT_SHEETS)
            if len(titles)!=len(set(titles)) or not set(titles)<=allowed:
                raise ValueError('包含无效的统计表')
            historical = None
            if payload.get('includeHistory'):
                historical = weekly_reports.history(
                    STATE / 'portal.sqlite3', datetime.now(weekly_reports.REPORT_ZONE).date(),
                    weekly_reports.COMPANY_AND_TEAMS, all_periods=True, dispatch_path=server.DB)
            result = weekly_reports.statistics_workbook(sections,filters,historical)
            return self.reply(200,result,'application/octet-stream')
        except (ValueError,KeyError,TypeError,AttributeError) as error:
            return self.reply(400, {'error':str(error)})
        except sqlite3.Error:
            return self.reply(503, {'error':'暂时无法导出统计，请稍后重试'})

    def weekly_report_get(self, path, query):
        role = self.session().get('role')
        if path.endswith('/template'):
            if role != 'admin':
                return self.reply(403, {'error':'仅管理员可以下载模板'})
            return self.reply(200, weekly_reports.template(), 'application/octet-stream')
        if role not in STATS_ROLES:
            return self.reply(403, {'error':'此账号无权查看历史周报'})
        try:
            shop = query.get('shop',[weekly_reports.COMPANY])[0]
            through = query.get('through',[''])[0]
            result = weekly_reports.history(STATE / 'portal.sqlite3', datetime.now(weekly_reports.REPORT_ZONE).date(),
                                            shop, date.fromisoformat(through) if through else None, dispatch_path=server.DB,
                                            stock=query.get('stock',[''])[0])
            return self.reply(200, result)
        except ValueError:
            return self.reply(400, {'error':'请选择有效的历史周报日期'})
        except sqlite3.Error:
            return self.reply(503, {'error':'暂时无法读取历史周报'})

    def weekly_report_import(self):
        session = self.session()
        if session.get('role') != 'admin':
            return self.reply(403, {'error':'仅管理员可以导入或更正历史周报'})
        try:
            size = int(self.headers.get('Content-Length','0'))
            if not 0 < size <= 4_000_000:
                raise ValueError('文件过大')
            data = json.loads(self.rfile.read(size))
            rows = weekly_reports.parse_workbook(base64.b64decode(data['file'],validate=True),datetime.now(weekly_reports.REPORT_ZONE).date())
            result = weekly_reports.import_history(STATE / 'portal.sqlite3', rows, session['username'],
                                                   replace=data.get('replace') is True, actor_session=session)
            return self.reply(200,result)
        except (ValueError,KeyError,TypeError,BadZipFile) as error:
            return self.reply(400, {'error':str(error)})
        except sqlite3.Error:
            return self.reply(503, {'error':'历史周报暂时无法保存，请稍后重试'})

    def portal_complaint(self):
        session = self.session()
        role = session.get('role')
        if role == 'viewer':
            role = session.get('username') if session.get('username') in ('energy', 'rentaladmin', 'ho') else 'front'
        if role not in COMPLAINT_ROLES:
            return self.reply(403, {'error': '此账号无权编辑客诉'})
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if not 0 < size <= 30000:
                raise ValueError('客诉内容过长')
            data = json.loads(self.rfile.read(size))
            fields = complaint_fields(data['complaintType'], data['complaintDetail'], data.get('complaintStatus',''))
            previous = data.get('previous') or {}
            previous = complaint_fields(previous.get('complaintType',''), previous.get('complaintDetail',''),
                                        previous.get('complaintStatus',''))
            status, reply = update_complaint(STATE / 'portal.sqlite3', data['id'], previous, fields, actor=session)
            return self.reply(status, reply)
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            return self.reply(400, {'error': str(error)})
        except sqlite3.Error:
            return self.reply(503, {'error': '暂时无法保存客诉，请稍后重试。'})

    def portal_list(self, path, query):
        session = self.session()
        role = session.get('role')
        if not role:
            return self.reply(401, {'error': '登录已过期，请重新登录。'})
        if role == 'viewer':
            role = session.get('username') if session.get('username') in ('energy', 'rentaladmin', 'ho') else 'front'
        module = query.get('module', [''])[0]
        if path == '/portal-panel':
            roles = {
                'utility': {'admin', 'cm', 'juniorcm', 'energy', 'sales', 'ho', 'rentaladmin', 'teamleader', 'hrfinance'},
                'claims': {'admin', 'sales', 'cm', 'juniorcm', 'ops', 'ho', 'rentaladmin', 'teamleader', 'hrfinance'},
                'board': ROLES - {'energy'},
                'statistics': STATS_ROLES,
                'complaints': COMPLAINT_VIEW_ROLES,
            }.get(module, set())
        else:
            roles = {'admin', 'sales', 'cm', 'juniorcm', 'ho', 'rentaladmin', 'teamleader', 'hrfinance'} if path == '/portal-homes' else ROLES - {'energy'}
        if role not in roles:
            return self.reply(403, {'error': '此账号无权查看该板块。'})
        try:
            if path == '/portal-homes':
                with sqlite3.connect(server.DB) as db:
                    dispatch_statuses = dict(db.execute(
                        "SELECT id, json_extract(body, '$.status') FROM orders "
                        "WHERE json_extract(body, '$.type') = '软装布置'"))
                return self.reply(200, read_home_page(STATE / 'portal.sqlite3', query, dispatch_statuses))
            if path == '/portal-panel':
                return self.reply(200, read_panel_view(STATE / 'portal.sqlite3', role, module, query,
                                                     dispatch_path=server.DB if module == 'complaints' else None))
            page = read_order_page(STATE / 'portal.sqlite3', role, query)
            ids = {task['dispatchId'] for task in page['tasks']
                   if isinstance(task.get('dispatchId'), int) and 0 < task['dispatchId'] < 2**63}
            if ids:
                identifiers = list(ids)
                statuses = {}
                with sqlite3.connect(server.DB) as db:
                    for start in range(0, len(identifiers), 500):
                        batch = identifiers[start:start + 500]
                        marks = ','.join('?' for _ in batch)
                        statuses.update((identifier, json.loads(body).get('status', ''))
                                        for identifier, body in db.execute(
                                            f'SELECT id, body FROM orders WHERE id IN ({marks})', batch))
                page['dispatchStatuses'] = statuses
            return self.reply(200, page)
        except ValueError:
            return self.reply(400, {'error': '订单页码或筛选参数无效。'})
        except sqlite3.Error:
            return self.reply(503, {'error': '短租数据库暂时不可用，请稍后重试。'})

    def portal_state(self, write=False):
        session = self.session()
        role = session.get('role')
        if not role:
            return self.reply(401, {'error': '登录已过期，请重新登录。'})
        if role == 'viewer':
            username = session.get('username')
            role = username if username in ('energy', 'rentaladmin', 'ho') else 'front'
        if role not in ROLES:
            return self.reply(403, {'error': '此账号无权访问短租数据。'})
        if write and role not in PORTAL_WRITE_ROLES:
            return self.reply(403, {'error': '此账号仅可浏览。'})
        try:
            request = None
            if write:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 32_000_000:
                    raise ValueError('数据超出单次保存上限。')
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict) or not isinstance(request.get('changes', request.get('data')), dict):
                    raise ValueError('数据格式无效。')
            status, result = exchange(STATE / 'portal.sqlite3', role, request, actor=session if write else None,
                                      dispatch_path=server.DB if write else None)
            if not write and role in ('admin', 'sales', 'rentaladmin', 'juniorcm'):
                names = {account['name'] for account in server.ACCOUNTS.values() if account.get('role') == 'sales'}
                with sqlite3.connect(server.DB) as db:
                    names.update(name for (name,) in db.execute("SELECT name FROM accounts WHERE role='sales' AND enabled=1"))
                names.update(order['salesName'] for order in result['data']['orders'] if order.get('salesName'))
                result['salesNames'] = sorted(name for name in names if name.strip().lower() != 'sales')
            return self.reply(status, result)
        except PermissionError:
            self.reply(403, {'error': '此账号无权保存这些记录。'})
        except (ValueError, TypeError, KeyError) as error:
            self.reply(400, {'error': str(error)})
        except sqlite3.Error:
            self.reply(503, {'error': '短租数据库暂时不可用，请稍后重试。'})

    def portal_audit(self, query):
        session = self.session()
        role = session.get('role')
        if role == 'viewer':
            username = session.get('username')
            role = username if username in ('energy', 'rentaladmin', 'ho') else 'front'
        if role not in ROLES | {'team'}:
            return self.reply(401, {'error': '请先登录。'})

        def value(name):
            return query.get(name, [''])[0][:250].strip()

        module, kind, identifier = value('module'), value('kind'), value('id')
        permissions = {
            '短租房源': ROLES - {'energy', 'ops', 'front'},
            '短租订单': ROLES - {'energy'},
            '清洁和布置调度台': (ROLES - {'energy'}) | {'team'},
            '能源网络开通': {'admin', 'cm', 'juniorcm', 'energy', 'sales', 'ho', 'rentaladmin', 'teamleader', 'hrfinance'},
            '退租房源定损': {'admin', 'sales', 'cm', 'juniorcm', 'ops', 'ho', 'rentaladmin', 'teamleader', 'hrfinance'},
            '客户投诉': COMPLAINT_VIEW_ROLES,
            '统计与历史周报': STATS_ROLES,
            '账号与团队': {'admin'},
            '': {'admin'},
        }
        if role not in permissions.get(module, ()):
            return self.reply(403, {'error': '此账号无权查看该范围的操作历史。'})
        try:
            if role == 'team':
                team = session.get('team')
                if (kind != 'dispatch' or not team or not identifier.isascii()
                        or not identifier.isdecimal() or len(identifier) > 18):
                    return self.reply(403, {'error': '清洁团队仅能查看本团队工单的操作历史。'})
                with sqlite3.connect(server.DB) as db:
                    own_order = db.execute(
                        "SELECT 1 FROM orders WHERE id=? AND json_extract(body, '$.team')=?",
                        (identifier, team),
                    ).fetchone()
                if not own_order:
                    return self.reply(403, {'error': '清洁团队仅能查看本团队工单的操作历史。'})
            result = operation_audit.read_history(
                (STATE / 'portal.sqlite3', server.DB), role, kind=kind,
                identifier=identifier, address=value('address'), module=module,
                person=value('person'), page=int(value('page') or 1))
            return self.reply(200, result)
        except ValueError:
            return self.reply(400, {'error': '历史查询参数无效。'})
        except sqlite3.Error:
            return self.reply(503, {'error': '暂时无法读取操作历史。'})

    def import_orders(self):
        if self.session().get('role') != 'admin':
            return self.reply(403, {'error':'仅系统管理员可以导入'})
        try:
            size=int(self.headers['Content-Length'])
            if not 0<size<=8_000_000:
                raise ValueError('文件过大')
            data=json.loads(self.rfile.read(size))
            kind=data['kind']
            rows=read_rows(base64.b64decode(data['file'],validate=True),kind)
            if kind in ('home','short'):
                return self.reply(200, {'rows':rows})
            commit=data.get('commit') is True
            with sqlite3.connect(server.DB) as db:
                db.execute('BEGIN IMMEDIATE' if commit else 'BEGIN')
                _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
                duplicates = CleaningDuplicates(db, portal['data'])
                result=sync_clean_orders(db,rows,server,commit=commit,actor=self.session(),
                                        check_duplicates=duplicates.check)
            self.reply(200,result)
        except ModuleNotFoundError:
            self.reply(503, {'error':'测试后台需安装 openpyxl 后才能读取 Excel'})
        except sqlite3.Error:
            self.reply(503, {'error':'暂时无法处理清洁订单，整批未保存，请稍后重试。'})
        except Exception:
            self.reply(400, {'error':'无法读取或处理导入模板，请核对文件及表头'})


def upgrade_handover_types(db):
    for identifier, body in db.execute('SELECT id, body FROM orders').fetchall():
        order = json.loads(body)
        kind = server.HANDOVER_TYPES.get(order.get('cleaningUse'))
        if order.get('type') == '长租退租' and kind:
            order['type'] = kind
            db.execute('UPDATE orders SET body=? WHERE id=?', (json.dumps(order, ensure_ascii=False), identifier))


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', default=8876, type=int)
    args=parser.parse_args()
    with sqlite3.connect(server.DB) as db:
        upgrade_handover_types(db)
        db.execute("INSERT OR IGNORE INTO teams(name) VALUES ('测试清洁团队')")
    def load_notification_state():
        _, result = exchange(STATE / 'portal.sqlite3', 'admin')
        return result['data']

    state = load_notification_state()
    destination = portal_destinations({home['id']: home for home in state['homes']})
    with sqlite3.connect(server.DB) as db:
        scan_booking_alerts(db, state, server.datetime.now(SITE_ZONE), destination, digest=False)
    httpd = server.ThreadingHTTPServer((args.bind,args.port),TestHandler)
    def settle_weekly(state, now):
        weekly_reports.settle(STATE / 'portal.sqlite3', state, now, server.DB)

    start_alert_worker(server.DB, load_notification_state, portal_destinations, settle_weekly,
                       daily_zone=weekly_reports.REPORT_ZONE)
    httpd.serve_forever()
