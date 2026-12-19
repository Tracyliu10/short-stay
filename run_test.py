"""Run the portal and the original dispatch console with isolated test data."""
import argparse
import base64
import hashlib
from export_orders import LABELS, dispatch_actual_homes, dispatch_sources, export_workbook, portal_destinations
from portal_store import ROLES, exchange
from import_orders import read_rows, clean_order
import json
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

DISPATCH_ROLES = {'admin', 'cm'}


def check_first_furnishing(state, order_id):
    orders = state['orders']
    order = next((row for row in orders if row['id'] == order_id), None)
    home = next((row for row in state['homes'] if order and row['id'] == order['property']), None)
    if not home or home.get('listingType') == '引流房源' or order.get('listingType') == '引流房源':
        raise ValueError('仅直租房源的首笔有效订单可以派软装布置。')
    candidates = (
        row for row in orders
        if row['property'] == home['id'] and row.get('listingType') != '引流房源'
        and row.get('checkin') and '取消' not in row.get('status', '')
    )
    first = min(candidates, key=lambda row: (row['checkin'], row['id']), default=None)
    if first is None or first['id'] != order_id or order.get('status') == '已完结':
        raise ValueError('仅直租房源的首笔有效订单可以派软装布置。')
    if home.get('软装') in ('已布置', '不需要'):
        raise ValueError('此房源当前无需安排软装布置。')


class TestHandler(server.Handler):
    def dispatch_order_rows(self, db, rows):
        sources = dispatch_sources(db)
        if not sources:
            return rows
        _, portal = exchange(STATE / 'portal.sqlite3', 'admin')
        return dispatch_actual_homes(rows, sources, portal['data'])

    def do_GET(self):
        path = urlsplit(self.path).path
        if path.startswith('/portal-export/'):
            return self.portal_export(path.removeprefix('/portal-export/'), urlsplit(self.path).query)
        if path == '/date-range.js':
            return self.reply(200, (ROOT/'date-range.js').read_bytes(), 'text/javascript')
        if path == '/portal-state':
            return self.portal_state()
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
            if kind == '直销短租':
                amount = server.Decimal(str(data['price']))
                if not amount.is_finite() or not 0 < amount <= 999999:
                    raise ValueError('请填写有效的商定金额')
                if data.get('paymentStatus') not in server.PAYMENT_STATUSES:
                    raise ValueError('请选择支付情况')
                order.update(price=format(amount, '.2f'), paymentStatus=data['paymentStatus'])
            if clean and data.get('platform') == 'Airbnb':
                amount = server.Decimal(str(data['cleaning']))
                if not amount.is_finite() or not 0 <= amount <= 999999:
                    raise ValueError('请核对 Airbnb 订单的清洁费')
                order.update(price=format(amount, '.2f'), paymentStatus='已支付')
            if not all(isinstance(v, str) and len(v) <= 1000 for v in order.values() if not isinstance(v,list)):
                raise ValueError('请核对派单字段')
            with sqlite3.connect(server.DB, isolation_level=None) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS pilot_dispatch (source TEXT, kind TEXT, order_id INTEGER, PRIMARY KEY(source, kind))')
                row = db.execute('SELECT order_id FROM pilot_dispatch WHERE source=? AND kind=?', (data['id'],kind)).fetchone()
                if row:
                    return self.reply(200, {'id':row[0]})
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
                db.execute('UPDATE order_number SET last_id = max(last_id, (SELECT coalesce(max(id), 0) FROM orders)) + 1')
                order_id = db.execute('SELECT last_id FROM order_number').fetchone()[0]
                db.execute('INSERT INTO orders VALUES (?,?)', (order_id,json.dumps(order)))
                db.execute('INSERT INTO pilot_dispatch VALUES (?,?,?)', (data['id'],kind,order_id))
                db.commit()
            self.reply(200, {'id':order_id})
        except (ValueError, TypeError, KeyError, server.InvalidOperation) as error:
            self.reply(400, {'error':str(error) if isinstance(error, ValueError) else '派单资料不完整'})

    def portal_export(self, kind, query):
        session = self.session()
        if not session:
            return self.reply(401, {'error': '登录已过期，请重新登录。'})
        if session.get('role') != 'admin':
            return self.reply(403, {'error': '仅系统管理员可以导出。'})
        if kind not in LABELS:
            return self.reply(404, {'error': '找不到该导出板块。'})
        try:
            state = exchange(STATE / 'portal.sqlite3', 'admin')[1]['data']
            filters = {key: values[0] for key, values in parse_qs(query).items()} if kind == 'calendar' else None
            content = export_workbook(kind, state, server.DB, filters)
        except ModuleNotFoundError:
            return self.reply(503, {'error': '服务器缺少 Excel 导出依赖 openpyxl。'})
        except ValueError:
            return self.reply(400, {'error': '无法导出，请检查日期范围和记录格式。'})
        except (sqlite3.Error, TypeError, KeyError):
            return self.reply(503, {'error': '暂时无法生成 Excel，请稍后重试。'})
        self.reply(200, content, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')

    def portal_state(self, write=False):
        session = self.session()
        role = session.get('role')
        if not role:
            return self.reply(401, {'error': '登录已过期，请重新登录。'})
        if role == 'viewer':
            username = session.get('username')
            role = username if username in ('energy', 'rentaladmin') else 'front'
        if role not in ROLES:
            return self.reply(403, {'error': '此账号无权访问短租数据。'})
        try:
            request = None
            if write:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 32_000_000:
                    raise ValueError('数据超出单次保存上限。')
                request = json.loads(self.rfile.read(size))
                if not isinstance(request, dict) or not isinstance(request.get('data'), dict):
                    raise ValueError('数据格式无效。')
            status, result = exchange(STATE / 'portal.sqlite3', role, request)
            if not write and role in ('admin', 'sales'):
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
            report=[]
            with sqlite3.connect(server.DB,isolation_level=None) as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('CREATE TABLE IF NOT EXISTS pilot_import_keys (key TEXT PRIMARY KEY)')
                for entry in rows:
                    row=entry['row']
                    try:
                        order=clean_order(row,server)
                        original=row.get('原系统订单编号','')
                        key='clean:'+original if original else hashlib.sha256(json.dumps(order,sort_keys=True).encode()).hexdigest()
                        existing=db.execute('SELECT 1 FROM pilot_import_keys WHERE key=?',(key,)).fetchone()
                        if original.isdigit():
                            existing=existing or db.execute('SELECT 1 FROM orders WHERE id=?',(int(original),)).fetchone()
                        if existing:
                            raise ValueError('疑似重复，已跳过')
                        if order['team'] and not db.execute('SELECT 1 FROM teams WHERE name=?',(order['team'],)).fetchone():
                            raise ValueError('清洁团队尚未创建')
                        db.execute('INSERT INTO pilot_import_keys VALUES (?)',(key,))
                        if data.get('commit') is True:
                            db.execute('UPDATE order_number SET last_id=max(last_id,(SELECT coalesce(max(id),0) FROM orders))+1')
                            identifier=db.execute('SELECT last_id FROM order_number').fetchone()[0]
                            db.execute('INSERT INTO orders VALUES (?,?)',(identifier,json.dumps(order)))
                        report.append({'line':entry['line'],'status':'可导入'})
                    except (KeyError,ValueError) as error:
                        report.append({'line':entry['line'],'status':str(error)})
                if data.get('commit') is True:
                    db.commit()
                else:
                    db.rollback()
            self.reply(200, {'report':report})
        except ModuleNotFoundError:
            self.reply(503, {'error':'测试后台需安装 openpyxl 后才能读取 Excel'})
        except Exception:
            self.reply(400, {'error':'无法读取或处理导入模板，请核对文件及表头'})


if __name__ == '__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--bind', default='127.0.0.1')
    parser.add_argument('--port', default=8876, type=int)
    args=parser.parse_args()
    with sqlite3.connect(server.DB) as db:
        db.execute("INSERT OR IGNORE INTO teams(name) VALUES ('测试清洁团队')")
    server.ThreadingHTTPServer((args.bind,args.port),TestHandler).serve_forever()
