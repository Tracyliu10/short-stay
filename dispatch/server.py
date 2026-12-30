import base64
import binascii
import io
import json
import gzip
import unicodedata
import hmac
import hashlib
import os
import secrets
import time
import sys
import sqlite3
from datetime import date, datetime, time as clock_time, timezone
from decimal import Decimal, InvalidOperation
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import operation_audit
else:
    import operation_audit

if __package__:
    from .operations_alerts import (SITE_ZONE, active_rework, enqueue_cleaning_feedback, enqueue_rework, initialize_alerts, local_time,
                                    new_rework, rework_deadline, team_rework_stats, visible_rework)
else:
    from operations_alerts import (SITE_ZONE, active_rework, enqueue_cleaning_feedback, enqueue_rework, initialize_alerts, local_time,
                                   new_rework, rework_deadline, team_rework_stats, visible_rework)

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = ImageOps = None


def photo_bytes(photo):
    header, encoded = photo.split(",", 1)
    media_type = header.removeprefix("data:").removesuffix(";base64")
    if media_type not in ("image/png", "image/jpeg", "image/webp"):
        raise ValueError("无法读取查房照片")
    return media_type, base64.b64decode(encoded, validate=True)


def photo_preview(content, side=640):
    if Image is None:
        return None
    try:
        with Image.open(io.BytesIO(content)) as image:
            if image.width * image.height > 40_000_000:
                return None
            image.draft("RGB", (side, side))
            preview = ImageOps.exif_transpose(image)
            preview.thumbnail((side, side))
            with io.BytesIO() as buffer:
                preview.convert("RGB").save(buffer, format="JPEG", quality=65)
                return buffer.getvalue()
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


ROOT = Path(__file__).resolve().parent
DB = Path(os.environ.get("CLEANING_DB_PATH", str(ROOT / "orders.sqlite3")))
ACCOUNTS = json.loads(os.environ.get("CLEANING_ACCOUNTS", "{}"))
if os.environ.get("CLEANING_ADMIN_PASSWORD"):
    ACCOUNTS[os.environ.get("CLEANING_ADMIN_USER", "admin").lower()] = {
        "role": "admin", "password": os.environ["CLEANING_ADMIN_PASSWORD"]
    }
MEMBER_ROLES = ("cm", "juniorcm", "ops", "team", "ho", "sales", "viewer", "rentaladmin", "teamleader", "hrfinance")
INSPECTION_VIEW_ROLES = ("ops", "cm", "juniorcm", "ho", "sales", "viewer", "rentaladmin", "teamleader", "hrfinance")
SESSIONS = {}


def password_hash(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 600_000)

HANDOVER_TYPES = {
    "短租转长租": "短租转长租清洁",
    "短租结束退中介": "短租结束退中介清洁",
}
TYPES = ("长租退租", "直销短租", "直销短租清洁+软装布置", "Airbnb", "软装布置", *HANDOVER_TYPES.values())


def handover_details(kind):
    return next((dict(cleaningUse=use, cleaningStandard="长租退租清洁标准", inspectionOwner="租务前台")
                 for use, order_type in HANDOVER_TYPES.items() if order_type == kind), {})
PAYMENT_STATUSES = ("已支付", "押金抵扣")
FURNITURE_TYPES = ("直销短租清洁+软装布置", "软装布置")
INSPECTION_TYPES = (TYPES[1], TYPES[2], TYPES[3])
KEY_PICKUP = ("房屋抽屉", "大楼信箱", "找HO", "联系租客", "其他")
KEY_RETURN = ("放房屋抽屉&不锁门", "放大楼前台", "放大楼信箱", "放清洁工信箱", "还给HO", "其他")
LAYOUTS = ("single room", "studio", "1b1b", "2b1b", "2b2b", "3b2b", "4b2b", "4b3b")
LEGACY_DEFAULT_TEAMS = ("北区清洁组", "南区清洁组")
PROGRESS = {"到场开工": ("已排班", "清洁中"), "提交完工": ("清洁中", "待验收")}
UNDO_ACTIONS = {"派工", *PROGRESS, "验收通过", "要求返工"}
SCHEDULE_FIELDS = ("status", "team", "start", "end", "cleanerUsername")


def undo_step(order):
    history = order.get("history", [])
    if not history or history[-1].get("action") not in UNDO_ACTIONS:
        return None
    event = history[-1]
    action = event["action"]
    before = event.get("before")
    if before is None:
        # Old progress events record the action but not a schedule snapshot.
        # Their source and target statuses are known. Old dispatch details are not.
        legacy = {**PROGRESS, "验收通过": ("待验收", "已完成"), "要求返工": ("待验收", "待返工")}
        transition = legacy.get(action)
        if not transition or order["status"] != transition[1]:
            return None
        before = {"status": transition[0]}
    elif event.get("after") != {key: order.get(key, "") for key in before}:
        return None
    return {"action": action, "revision": len(history), "before": before}




def can_handover_inspect(session):
    return session.get("role") == "viewer" and session.get("username") not in ("energy", "rentaladmin", "ho")


def key_details(data):
    pickup, dropoff = data.get("keyPickup"), data.get("keyReturn")
    note = str(data.get("keyNote") or "").strip()
    if pickup not in KEY_PICKUP or dropoff not in KEY_RETURN:
        raise ValueError("请选择取钥匙和还钥匙方式")
    if (pickup == "其他" and not note) or len(note) > 500:
        raise ValueError("请选择其他时填写取钥匙备注（最多 500 字）")
    return_note = str(data.get("keyReturnNote") or "").strip()
    if (dropoff == "其他" and not return_note) or len(return_note) > 500:
        raise ValueError("请选择其他时填写还钥匙备注（最多 500 字）")
    return dict(keyPickup=pickup, keyReturn=dropoff, keyNote=note, keyReturnNote=return_note)

with sqlite3.connect(DB) as db:
    initialize_alerts(db)
    db.execute("CREATE TABLE IF NOT EXISTS cancellation_notice_cms "
               "(event_key TEXT PRIMARY KEY, recipient TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS orders (id INTEGER PRIMARY KEY, body TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS order_number (singleton INTEGER PRIMARY KEY CHECK(singleton=1), last_id INTEGER NOT NULL)")
    db.execute("INSERT OR IGNORE INTO order_number SELECT 1, coalesce(max(id), 0) FROM orders")
    db.execute("""CREATE TABLE IF NOT EXISTS accounts (
        username TEXT PRIMARY KEY, name TEXT NOT NULL, role TEXT NOT NULL, team TEXT,
        salt BLOB NOT NULL, digest BLOB NOT NULL
    )""")
    if "phone" not in {column[1] for column in db.execute("PRAGMA table_info(accounts)")}:
        db.execute("ALTER TABLE accounts ADD COLUMN phone TEXT NOT NULL DEFAULT ''")
    db.execute("CREATE TABLE IF NOT EXISTS teams (name TEXT PRIMARY KEY COLLATE NOCASE)")
    for table in ("teams", "accounts"):
        if "enabled" not in {column[1] for column in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1")
    # Retire the built-in teams without breaking existing assignments.
    legacy_teams = set(LEGACY_DEFAULT_TEAMS)
    for (team,) in db.execute("SELECT DISTINCT team FROM accounts WHERE role = 'team'"):
        legacy_teams.discard(team)
    for account in ACCOUNTS.values():
        if account.get("role") == "team":
            legacy_teams.discard(account.get("team"))
    if legacy_teams:
        for (body,) in db.execute("SELECT body FROM orders"):
            legacy_teams.discard(json.loads(body).get("team"))
            if not legacy_teams:
                break
        db.executemany("DELETE FROM teams WHERE name = ? COLLATE BINARY",
                       ((team,) for team in legacy_teams))

    db.execute("""CREATE TABLE IF NOT EXISTS inspection_photos (
        order_id INTEGER NOT NULL, position INTEGER NOT NULL, photo TEXT NOT NULL,
        PRIMARY KEY (order_id, position)
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS inspection_previews (
        order_id INTEGER NOT NULL, position INTEGER NOT NULL, content BLOB NOT NULL,
        PRIMARY KEY (order_id, position)
    )""")
    for order_id, body in db.execute("SELECT id, body FROM orders WHERE instr(body, ?) > 0",
                                     ('"inspectionPhotos":',)):
        order = json.loads(body)
        photos = order.pop("inspectionPhotos", None)
        if photos is None:
            continue
        db.executemany("INSERT INTO inspection_photos VALUES (?, ?, ?)",
                       ((order_id, index, photo) for index, photo in enumerate(photos)))
        db.execute("UPDATE orders SET body = ? WHERE id = ?", (json.dumps(order), order_id))


def build_inspection_preview(photo):
    try:
        return photo_preview(photo_bytes(photo)[1])
    except (ValueError, binascii.Error):
        return None


def prepare_inspection_photos(photos):
    if (not isinstance(photos, list) or not photos or len(photos) > 12
            or any(not isinstance(photo, str) or not photo.startswith(
                ("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,"))
                   for photo in photos)):
        raise ValueError("请上传 PNG、JPEG 或 WebP 查房照片")
    return [(photo, build_inspection_preview(photo)) for photo in photos]


def add_inspection_photos(db, order_id, order, prepared):
    if order["type"] not in INSPECTION_TYPES or order["status"] not in ("待验收", "已完成"):
        raise ValueError("当前状态无法执行这项操作")
    photos = [photo for photo, _ in prepared]
    count, size = db.execute("SELECT count(*), coalesce(sum(length(photo)), 0) "
                             "FROM inspection_photos WHERE order_id = ?", (order_id,)).fetchone()
    if count + len(photos) > 12 or size + sum(map(len, photos)) > 6_700_000:
        raise ValueError("每单查房照片最多 12 张，合计不超过 5 MB")
    db.executemany("INSERT INTO inspection_photos VALUES (?, ?, ?)",
                   ((order_id, index, photo) for index, photo in enumerate(photos, count)))
    db.executemany("INSERT INTO inspection_previews VALUES (?, ?, ?)",
                   ((order_id, index, preview) for index, (_, preview) in enumerate(prepared, count)
                    if preview is not None))
    order["history"].append({"action": "上传查房照片", "at": datetime.now(timezone.utc).isoformat()})
    return count + len(photos)


def dispatch_page(orders, query):
    limit = 50
    selected = {key: query.get(key, [''])[0] for key in ('region', 'type', 'status', 'team', 'from', 'to', 'nextCheckin')}

    def address_key(value):
        return ''.join(char for char in unicodedata.normalize('NFKC', value or '').lower() if char.isalnum())

    search = address_key(query.get('address', [''])[0])
    counts = {}
    matched = []
    for order in orders:
        date = (order.get('start') or order.get('checkout') or '')[:10]
        values = {key: order.get(key) for key in ('region', 'type', 'status', 'team')}
        if values['type'] == '软装布置' and values['status'] == '待派单':
            values['status'] = '已接单待布置'
        if any(selected[key] and selected[key] != value for key, value in values.items()):
            continue
        if (selected['from'] and date < selected['from'] or selected['to'] and date > selected['to']
                or selected['nextCheckin'] and (order.get('checkin') or '')[:10] != selected['nextCheckin']
                or search and search not in address_key(order.get('property'))):
            continue
        matched.append(order)
        kind = order.get('type', '')
        counts[kind] = counts.get(kind, 0) + 1
    matched.sort(key=lambda order: order.get('checkout') or '',
                 reverse=query.get('direction', ['ascending'])[0] == 'descending')
    pages = max(1, (len(matched) + limit - 1) // limit)
    number = min(pages, max(1, int(query.get('page', ['1'])[0])))
    return matched[(number - 1) * limit:number * limit], {
        'number': number, 'pages': pages, 'matched': len(matched), 'overall': len(orders),
        'regions': list(dict.fromkeys(order.get('region') or '' for order in orders)), 'counts': counts,
    }


def accepts_gzip(header):
    qualities = {}
    for entry in header.split(','):
        coding, *parameters = entry.strip().lower().split(';')
        if not coding:
            continue
        quality = 1.0
        for parameter in parameters:
            name, separator, value = parameter.strip().partition('=')
            if name == 'q' and separator:
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        qualities[coding.strip()] = quality
    return 0 < qualities.get('gzip', qualities.get('*', 0)) <= 1


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, content, kind="application/json"):
        compressible = kind == "application/json" and self.command == "GET" and status == 200
        compressed = False
        if kind == "application/json":
            content = json.dumps(content, ensure_ascii=False, separators=(',', ':')).encode()
        if compressible and len(content) >= 4096 and accepts_gzip(self.headers.get("Accept-Encoding", "")):
            candidate = gzip.compress(content, compresslevel=3, mtime=0)
            if len(candidate) < len(content):
                content = candidate
                compressed = True
        self.send_response(status)
        if compressible:
            self.send_header("Vary", "Accept-Encoding")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Type", kind if kind.startswith("image/") else kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(content)

    def session(self):
        token = self.headers.get("Authorization", "").removeprefix("Bearer ")
        entry = SESSIONS.get(token)
        if entry and entry["expires"] > time.monotonic():
            return entry
        SESSIONS.pop(token, None)
        return {}

    def dispatch_order_rows(self, db, rows):
        return rows

    def update_rework_context(self, db, order_id, order):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.reply(200, (ROOT / "index.html").read_bytes(), "text/html")
        elif path == "/session":
            session = self.session()
            if not session:
                self.reply(401, {"error": "请先登录"})
                return
            self.reply(200, {key: session[key] for key in ("username", "name", "role", "team")})
        elif path == "/teams":
            role = self.session().get("role")
            if role not in (*MEMBER_ROLES, "admin"):
                self.reply(401, {"error": "请先登录"})
                return
            with sqlite3.connect(DB) as db:
                self.reply(200, [name for (name,) in db.execute("SELECT name FROM teams WHERE enabled=1 ORDER BY name")])
        elif path == "/dispatch-cleaners":
            if self.session().get("role") not in ("admin", "ops"):
                return self.reply(403, {"error": "无权查看派工人员"})
            with sqlite3.connect(DB) as db:
                self.reply(200, [dict(username=username, name=name, team=team)
                                 for username, name, team in db.execute(
                                     "SELECT username,name,team FROM accounts "
                                     "WHERE role='team' AND enabled=1 ORDER BY name,username")])
        elif path == "/teams/manage":
            if self.session().get("role") not in ("admin", "ops"):
                return self.reply(403, {"error": "无权管理清洁团队"})
            with sqlite3.connect(DB) as db:
                self.reply(200, [dict(name=name, enabled=bool(enabled)) for name, enabled in
                                 db.execute("SELECT name, enabled FROM teams ORDER BY name")])
        elif path.startswith(("/receipts/", "/inspections/")):
            is_inspection = path.startswith("/inspections/")
            allowed = (*INSPECTION_VIEW_ROLES, "admin") if is_inspection else ("ops", "admin")
            if self.session().get("role") not in allowed:
                self.reply(403, {"error": "当前账号无权执行此操作"})
                return
            order_id = path.rsplit("/", 1)[-1]
            with sqlite3.connect(DB) as db:
                if is_inspection:
                    query = parse_qs(urlsplit(self.path).query)
                    index = query.get("index", ["0"])[0]
                    if not index.isascii() or not index.isdigit() or len(index) > 2:
                        self.reply(400, {"error": "请检查输入"})
                        return
                    key = (order_id, int(index))
                    variant = query.get("variant", [""])[0]
                    if variant == "preview":
                        cached = db.execute("SELECT content FROM inspection_previews WHERE order_id = ? AND position = ?", key).fetchone()
                        if cached:
                            self.reply(200, cached[0], "image/jpeg")
                            return
                    row = db.execute("SELECT photo FROM inspection_photos WHERE order_id = ? AND position = ?", key).fetchone()
                    if not row:
                        self.reply(404, {"error": "页面不存在"})
                        return
                    if variant in ("preview", "detail", "original"):
                        try:
                            mime, content = photo_bytes(row[0])
                        except (ValueError, binascii.Error):
                            self.reply(422, {"error": "无法读取查房照片"})
                            return
                        if variant == "preview":
                            preview = photo_preview(content)
                            if preview is not None:
                                db.execute("INSERT OR IGNORE INTO inspection_previews VALUES (?, ?, ?)", (*key, preview))
                                db.commit()
                                mime, content = "image/jpeg", preview
                        if variant == "detail":
                            preview = photo_preview(content, side=1440)
                            if preview is not None and len(preview) < len(content):
                                mime, content = "image/jpeg", preview
                        self.reply(200, content, mime)
                    else:
                        count = db.execute("SELECT count(*) FROM inspection_photos WHERE order_id = ?", (order_id,)).fetchone()[0]
                        self.reply(200, {"photo": row[0], "count": count})
                    return
                row = db.execute("SELECT body FROM orders WHERE id = ?", (order_id,)).fetchone()
            receipt = json.loads(row[0]).get("receipt") if row else None
            if receipt:
                self.reply(200, {"receipt": receipt})
            else:
                self.reply(404, {"error": "页面不存在"})
        elif path == "/accounts":
            actor = self.session().get("role")
            if actor not in ("admin", "ops"):
                return self.reply(403, {"error": "无权管理账号"})
            with sqlite3.connect(DB) as db:
                self.reply(200, [dict(username=u, name=n, role=r, team=t, phone=p, enabled=bool(e))
                                 for u,n,r,t,p,e in db.execute(
                                     "SELECT username,name,role,team,phone,enabled FROM accounts "
                                     "WHERE ?='admin' OR role='team' ORDER BY username", (actor,))])
        elif path == "/rework-stats":
            if self.session().get("role") not in ("admin", "teamleader", "hrfinance"):
                return self.reply(403, {"error": "当前账号无权查看后勤统计"})
            query = parse_qs(urlsplit(self.path).query)
            try:
                start = date.fromisoformat(query.get("from", [""])[0])
                end = date.fromisoformat(query.get("to", [""])[0])
                if start > end:
                    raise ValueError()
            except ValueError:
                return self.reply(400, {"error": "请选择有效日期范围"})
            with sqlite3.connect(DB) as db:
                orders = [dict(json.loads(body), id=identifier) for identifier, body in db.execute("SELECT id, body FROM orders")]
                teams = [name for (name,) in db.execute("SELECT name FROM teams ORDER BY name")]
            return self.reply(200, {"teams": teams, "rows": team_rework_stats(orders, start, end)})
        elif path == "/staff-notices":
            session = self.session()
            role = session.get("role")
            if role not in (*MEMBER_ROLES, "admin"):
                return self.reply(401, {"error": "请先登录"})
            cancellations = parse_qs(urlsplit(self.path).query).get("kind") == ["booking-cancel"]
            with sqlite3.connect(DB) as db:
                rows = db.execute(
                    "SELECT id,created,kind,message FROM operations_alerts "
                    "WHERE (NOT ? OR kind='booking-cancel') AND "
                    "((?<>'team' AND (kind<>'booking-cancel' OR ? IN ('admin', 'ops') OR "
                    "(? IN ('cm', 'juniorcm') AND NOT EXISTS (SELECT 1 FROM cancellation_notice_cms AS target "
                    "WHERE target.event_key=operations_alerts.event_key "
                    "AND target.recipient NOT IN (?, ?))))) "
                    "OR (?='team' AND kind IN ('rework', 'booking-cancel') AND team=? AND team<>'')) "
                    "ORDER BY id DESC LIMIT 30",
                    (cancellations, role, role, role, (session.get("name") or "").strip().casefold(),
                     (session.get("username") or "").strip().casefold(), role, session.get("team") or ""),
                ).fetchall()
            return self.reply(200, [{"id":i,"created":at,"kind":kind,"message":message} for i,at,kind,message in rows])
        elif path == "/orders":
            session = self.session()
            role = {"admin": "ops", "juniorcm": "cm"}.get(session.get("role"), session.get("role"))
            if role not in MEMBER_ROLES:
                self.reply(401, {"error": "请先登录"})
                return
            with sqlite3.connect(DB) as db:
                orders = [dict(json.loads(body), id=id) for id, body in
                          db.execute("SELECT id, body FROM orders ORDER BY id DESC")]
                orders = self.dispatch_order_rows(db, orders)
                photo_counts = dict(db.execute("SELECT order_id, count(*) FROM inspection_photos GROUP BY order_id")) if role in INSPECTION_VIEW_ROLES else {}
            if role == "team":
                orders = [order for order in orders if order["team"] == session["team"]]
            query = parse_qs(urlsplit(self.path).query)
            summary = None
            if query.get("paged") == ["1"]:
                try:
                    orders, summary = dispatch_page(orders, query)
                except ValueError:
                    return self.reply(400, {"error": "请选择有效页码。"})
            contacts = {}
            if role in ("ops", "cm", "ho", "sales", "viewer", "rentaladmin", "teamleader", "hrfinance"):
                with sqlite3.connect(DB) as db:
                    for team, name, phone in db.execute(
                        "SELECT team, name, phone FROM accounts WHERE role = 'team' "
                        "AND team IS NOT NULL AND phone <> '' ORDER BY name, username"
                    ):
                        contacts.setdefault(team, []).append({"name": name, "phone": phone})
            for order in orders:
                rework = visible_rework(order)
                if rework:
                    order["rework"] = rework
                else:
                    order.pop("rework", None)
                order.pop("currentNextCheckin", None)
                order["cleanerContacts"] = contacts.get(order["team"], [])
                if role == "ops":
                    step = undo_step(order)
                    if step:
                        order["undoStep"] = step
                if role in INSPECTION_VIEW_ROLES:
                    order["inspectionCount"] = photo_counts.get(order["id"], 0)
                receipt = order.pop("receipt", None)
                if role == "ops":
                    order["hasReceipt"] = bool(receipt)
                if role in ("team", "viewer"):
                    order.pop("phone", None)
                    order.pop("tenantName", None)
                if role in ("team", "viewer", "ho", "sales", "rentaladmin", "teamleader", "hrfinance"):
                    order.pop("price", None)
                    order.pop("paymentStatus", None)
                if role == "cm" and order["role"] == "tenant":
                    order.pop("price", None)
            self.reply(200, {**summary, 'orders': orders} if summary is not None else orders)
        else:
            self.reply(404, {"error": "页面不存在"})

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if size > 7_000_000:
                self.reply(413, {"error": "提交内容过大"})
                return
            if size < 1:
                raise ValueError("请检查输入")
            data = json.loads(self.rfile.read(size))
            if self.path == "/login":
                username = data["username"].strip().lower()
                password = data["password"]
                if len(password) > 256:
                    raise ValueError("密码过长")
                account = ACCOUNTS.get(username)
                if account:
                    valid = hmac.compare_digest(account.get("password", "").encode(), password.encode())
                else:
                    with sqlite3.connect(DB) as db:
                        row = db.execute("SELECT name, role, team, salt, digest FROM accounts WHERE username = ? AND enabled=1",
                                         (username,)).fetchone()
                    digest = password_hash(password, row[3] if row else bytes(16))
                    valid = bool(row and hmac.compare_digest(row[4], digest))
                    account = dict(name=row[0], role=row[1], team=row[2]) if row else {}
                if not valid or account.get("role") not in (*MEMBER_ROLES, "admin"):
                    self.reply(401, {"error": "账号或密码有误"})
                    return
                token = secrets.token_urlsafe(32)
                member = dict(username=username, name=account.get("name", username),
                              role=account["role"], team=account.get("team"))
                SESSIONS[token] = dict(member, expires=time.monotonic() + 28800)
                self.reply(200, dict(member, token=token))
                return
            if self.path == "/logout":
                SESSIONS.pop(self.headers.get("Authorization", "").removeprefix("Bearer "), None)
                self.reply(200, {})
                return
            session = self.session()
            if self.path == "/accounts/delete":
                if session.get("role") != "admin":
                    return self.reply(403, {"error": "仅系统管理员可以删除账号"})
                username = data.get("username", "")
                if not isinstance(username, str):
                    raise ValueError("账号无效")
                username = username.strip().lower()
                if not username or username == session.get("username") or username in ACCOUNTS:
                    raise ValueError("不能删除当前登录账号或系统预设账号")
                with sqlite3.connect(DB) as db:
                    db.execute("BEGIN IMMEDIATE")
                    fields = ("username", "name", "role", "team", "enabled")
                    previous = db.execute(
                        "SELECT username,name,role,team,enabled FROM accounts WHERE username=?",
                        (username,),
                    ).fetchone()
                    if previous is None:
                        return self.reply(404, {"error": "成员账号不存在"})
                    if previous[2] == "admin":
                        return self.reply(403, {"error": "不能删除系统管理员账号"})
                    db.execute("DELETE FROM accounts WHERE username=?", (username,))
                    operation_audit.membership_event(db, session, "account", username,
                                                     dict(zip(fields, previous)), {}, "删除账号")
                for token, active in list(SESSIONS.items()):
                    if active["username"] == username:
                        SESSIONS.pop(token, None)
                return self.reply(200, {"username": username})
            if self.path in ("/accounts", "/accounts/edit", "/accounts/status", "/teams", "/teams/edit", "/teams/status"):
                actor = session.get("role")
                if actor not in ("admin", "ops"):
                    self.reply(403, {"error": "仅管理员可以管理账号"})
                    return
                if self.path in ("/teams/status", "/accounts/status"):
                    enabled = data.get("enabled")
                    if not isinstance(enabled, bool):
                        raise ValueError("请选择有效状态")
                    with sqlite3.connect(DB) as db:
                        db.execute("BEGIN IMMEDIATE")
                        if self.path == "/teams/status":
                            key = data["name"]
                            kind = "team"
                            previous = db.execute("SELECT enabled FROM teams WHERE name=? COLLATE BINARY", (key,)).fetchone()
                            db.execute("UPDATE teams SET enabled=? WHERE name=? COLLATE BINARY", (enabled, key))
                        else:
                            username = data["username"].strip().lower()
                            key = username
                            kind = "account"
                            previous = db.execute("SELECT enabled FROM accounts WHERE username=? AND role='team'", (key,)).fetchone()
                            db.execute("UPDATE accounts SET enabled=? WHERE username=? AND role='team'", (enabled, key))
                        if not previous:
                            raise ValueError("清洁团队或成员不存在")
                        operation_audit.membership_event(db, session, kind, key, {"enabled": bool(previous[0])},
                                                         {"enabled": enabled}, "启用" if enabled else "停用")
                    if self.path == "/accounts/status" and not enabled:
                        for token, active in list(SESSIONS.items()):
                            if active["username"] == username:
                                SESSIONS.pop(token, None)
                    self.reply(200, {"enabled": enabled})
                    return
                if self.path == "/teams/edit":
                    original = data["original"].strip()
                    name = data["name"].strip()
                    if not 1 <= len(name) <= 80:
                        raise ValueError("请输入团队名称")
                    with sqlite3.connect(DB) as db:
                        db.execute("BEGIN IMMEDIATE")
                        result = db.execute("UPDATE teams SET name=? WHERE name=? COLLATE BINARY", (name, original))
                        if not result.rowcount:
                            raise ValueError("团队不存在")
                        members = db.execute("SELECT username FROM accounts WHERE team=?", (original,)).fetchall()
                        db.execute("UPDATE accounts SET team=? WHERE team=?", (name, original))
                        operation_audit.membership_event(db, session, "team", name,
                                                         {"name": original}, {"name": name}, "改名")
                        for (username,) in members:
                            operation_audit.membership_event(db, session, "account", username,
                                                             {"team": original}, {"team": name}, "更新所属团队")
                        for order_id, body in db.execute("SELECT id, body FROM orders").fetchall():
                            order = json.loads(body)
                            if order.get("team") == original:
                                previous = order.copy()
                                order["team"] = name
                                db.execute("UPDATE orders SET body=? WHERE id=?", (json.dumps(order), order_id))
                                operation_audit.dispatch_event(db, session, order_id, previous, order, "清洁团队改名")
                    for entry in SESSIONS.values():
                        if entry.get("team") == original:
                            entry["team"] = name
                    self.reply(200, {"name": name})
                    return
                if self.path == "/teams":
                    name = data["name"].strip()
                    if not 1 <= len(name) <= 80:
                        raise ValueError("请输入团队名称")
                    with sqlite3.connect(DB) as db:
                        db.execute("INSERT INTO teams(name) VALUES (?)", (name,))
                        operation_audit.membership_event(db, session, "team", name, {}, {"name": name}, "新增团队")
                    self.reply(201, {"name": name})
                    return
                editing = self.path == "/accounts/edit"
                original = data.get("original", "").strip().lower()
                username = data["username"].strip().lower()
                name, member_role = data["name"].strip(), data["role"]
                password = data.get("password", "")
                phone = data.get("phone", "").strip()
                if actor == "ops" and member_role != "team":
                    return self.reply(403, {"error": "后勤只能管理清洁工账号"})
                team = data.get("team") if member_role == "team" else None
                if not (1 <= len(username) <= 64 and all(c.isalnum() or c in "._-@" for c in username)
                        and 1 <= len(name) <= 80 and member_role in MEMBER_ROLES
                        and ((editing and not password) or 8 <= len(password) <= 256)):
                    raise ValueError("请检查账号资料、角色和密码长度")
                if member_role == "team" and not (7 <= sum(c.isdigit() for c in phone) <= 20
                                                  and len(phone) <= 40
                                                  and all(c.isdigit() or c in "+ ()-." for c in phone)):
                    raise ValueError("清洁团队成员须填写有效电话号码")
                if username in ACCOUNTS:
                    raise ValueError("此账号已存在")
                with sqlite3.connect(DB) as db:
                    db.execute("BEGIN IMMEDIATE")
                    if member_role == "team" and not db.execute("SELECT 1 FROM teams WHERE name = ? COLLATE BINARY AND (enabled=1 OR name=(SELECT team FROM accounts WHERE username=?))", (team, original if editing else "")).fetchone():
                        raise ValueError("请选择团队")
                    previous = {}
                    member_fields = ("username", "name", "role", "team", "phone")
                    if editing:
                        current = db.execute("SELECT salt, digest, username, name, role, team, phone FROM accounts "
                                             "WHERE username = ? AND (?='admin' OR role='team')", (original, actor)).fetchone()
                        if not current:
                            raise ValueError("成员账号不存在")
                        previous = dict(zip(member_fields, current[2:]))
                    if password:
                        salt = secrets.token_bytes(16)
                        digest = password_hash(password, salt)
                    else:
                        salt, digest = current[:2]
                    values = (username, name, member_role, team, salt, digest, phone if team else "")
                    if editing:
                        db.execute("UPDATE accounts SET username=?, name=?, role=?, team=?, salt=?, digest=?, phone=? WHERE username=?",
                                   (*values, original))
                    else:
                        db.execute("INSERT INTO accounts(username, name, role, team, salt, digest, phone) VALUES (?, ?, ?, ?, ?, ?, ?)", values)
                    operation_audit.membership_event(db, session, "account", username, previous,
                                                     dict(zip(member_fields, (*values[:4], values[-1]))),
                                                     "编辑账号" if editing else "新增账号",
                                                     password_changed=bool(password and editing))
                if editing:
                    for token, active in list(SESSIONS.items()):
                        if active["username"] == original:
                            SESSIONS.pop(token, None)
                self.reply(200 if editing else 201, {"username": username})
                return
            if self.path == "/orders" and data.get("role") == "cm" and session.get("role") not in ("admin", "ops", "cm", "juniorcm"):
                return self.reply(403, {"error": "请使用有内部下单权限的账号登录"})
            if self.path == "/update":
                role = {"admin": "ops", "juniorcm": "cm"}.get(session.get("role"), session.get("role"))
                action = data["action"]
                allowed = {"ops": ("派工", "更新异常", "验收通过", "要求返工", "到场开工", "提交完工", "上传查房照片", "撤回到上一步"),
                           "cm": ("添加 CM 备注", "填写钥匙交接", "编辑订单", "取消订单", "删除订单")}
                if action not in allowed.get(role, ()) and not (action == "提交交接查房" and can_handover_inspect(session)):
                    self.reply(403, {"error": "当前账号无权执行此操作"})
                    return
                data["author"] = session["username"]
            prepared = (prepare_inspection_photos(data.get("photos"))
                        if self.path == "/update" and data["action"] == "上传查房照片" else None)
            inspection_count = None
            with sqlite3.connect(DB, isolation_level=None) as db:
                db.execute("BEGIN IMMEDIATE")
                if self.path == "/orders":
                    order = self.create_order(data)
                    self.validate_dispatch_order(db, order)
                    db.execute("UPDATE order_number SET last_id = max(last_id, (SELECT coalesce(max(id), 0) FROM orders)) + 1")
                    id = db.execute("SELECT last_id FROM order_number").fetchone()[0]
                    db.execute("INSERT INTO orders(id, body) VALUES (?, ?)", (id, json.dumps(order)))
                    actor = session if order["role"] == "cm" else {"name": "租客自助"}
                    action = "内部下单" if order["role"] == "cm" else "新增调度订单"
                    operation_audit.dispatch_event(db, actor, id, {}, order, action)
                elif self.path == "/update":
                    id = int(data["id"])
                    row = db.execute("SELECT body FROM orders WHERE id = ?", (id,)).fetchone()
                    if not row:
                        raise ValueError("订单不存在")
                    if data["action"] == "删除订单":
                        db.execute("DELETE FROM inspection_previews WHERE order_id=?", (id,))
                        db.execute("DELETE FROM inspection_photos WHERE order_id=?", (id,))
                        db.execute("DELETE FROM orders WHERE id=?", (id,))
                        operation_audit.dispatch_event(db, session, id, json.loads(row[0]), {}, "删除订单")
                        db.commit()
                        self.reply(200, {"id": id})
                        return
                    order = json.loads(row[0])
                    if data["action"] == "上传查房照片":
                        inspection_count = add_inspection_photos(db, id, order, prepared)
                    else:
                        previous_team = order.get("team", "")
                        self.update_rework_context(db, id, order)
                        previous = order.copy()
                        self.update_order(order, data)
                        if data["action"] in ("编辑订单", "派工", "撤回到上一步"):
                            self.validate_dispatch_order(db, order, order_id=id, previous=previous)
                        enqueue_rework(db, id, order, data["action"], previous_team)
                        enqueue_cleaning_feedback(db, id, order, data["action"])
                        order.pop("currentNextCheckin", None)
                    db.execute("UPDATE orders SET body = ? WHERE id = ?", (json.dumps(order), id))
                    extra = ("查房照片",) if inspection_count is not None else ()
                    operation_audit.dispatch_event(db, session, id, json.loads(row[0]), order, data["action"], extra)
                else:
                    raise ValueError("操作不存在")
                db.commit()
            result = {"id": id}
            if inspection_count is not None:
                result["inspectionCount"] = inspection_count
            self.reply(200, result)
        except sqlite3.IntegrityError:
            self.reply(409, {"error": "此团队已存在" if self.path == "/teams" else "此账号已存在"})
        except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
            self.reply(400, {"error": str(exc) or "请检查输入"})

    def validate_dispatch_order(self, db, order, *, order_id=None, previous=None):
        """Portal installations can validate against their short-stay properties."""

    @staticmethod
    def vacated_date(data, access):
        value = data.get("vacatedDate") or ""
        if not isinstance(value, str):
            raise ValueError("请填写有效的退租日")
        if not value:
            return ""
        parsed = date.fromisoformat(value)
        if parsed.isoformat() != value or parsed > access.date():
            raise ValueError("退租日不能晚于可进场日期")
        return value

    @staticmethod
    def create_order(data):
        role, kind = data["role"], data["type"]
        if kind not in TYPES or role not in ("tenant", "cm") or (role == "tenant" and kind != TYPES[0]):
            raise ValueError("请选择可提交的订单类型")
        fields = ("property", "region", "checkout", "checkin", "requirements", "notes", "layout", "phone")
        order = {key: str(data.get(key, "")).strip() for key in fields}
        for key in ("property", "region", "checkout", "layout") + (() if kind == "软装布置" else ("phone",)):
            if not order[key]:
                raise ValueError("请填写房源、区域、可进场时间、户型和租客联系电话")
        if kind != "软装布置":
            name = data.get("tenantName")
            if not isinstance(name, str) or not 1 <= len(name.strip()) <= 80:
                raise ValueError("请填写租客姓名（最多80字）")
            order["tenantName"] = name.strip()
        if order["layout"] not in LAYOUTS:
            raise ValueError("请选择有效户型")
        start = datetime.fromisoformat(order["checkout"])
        if kind != "软装布置" and "vacatedDate" in data:
            order["vacatedDate"] = Handler.vacated_date(data, start)
        if not clock_time(8) <= start.time() <= clock_time(22):
            raise ValueError("可进场时间须在 08:00 至 22:00 之间")
        if order["checkin"] and datetime.fromisoformat(order["checkin"]) <= start:
            raise ValueError("入住时间须晚于退房时间")
        if kind in FURNITURE_TYPES:
            if data.get("furniture") not in ("yes", "no"):
                raise ValueError("请选择是否进家具")
            order["furniture"] = data["furniture"]
        if kind == "软装布置":
            order["phone"] = ""
        if role == "cm":
            order.update(key_details(data))
        order.update(role=role, type=kind, status="待派单", team="", start="", end="", history=[], issue="")
        order.update(handover_details(kind))
        if kind not in ("Airbnb", "软装布置"):
            amount = Decimal(data["price"])
            if not amount.is_finite() or not 0 < amount <= 999999 or amount != round(amount, 2):
                raise ValueError("请填写有效的商定金额")
            order["price"] = format(amount, ".2f")
            if role == "cm":
                if data.get("paymentStatus") not in PAYMENT_STATUSES:
                    raise ValueError("请选择支付情况")
                order["paymentStatus"] = data["paymentStatus"]
        if role == "tenant":
            receipt = data.get("receipt", "")
            if not receipt.startswith(("data:image/png;base64,", "data:image/jpeg;base64,", "data:image/webp;base64,")):
                raise ValueError("请上传 PNG、JPEG 或 WebP 付款截图")
            order["receipt"] = receipt
        return order

    @staticmethod
    def update_order(order, data):
        action = data["action"]
        now = datetime.now(SITE_ZONE)
        if action == "撤回到上一步":
            step = undo_step(order)
            if not step or data.get("undoRevision") != step["revision"]:
                raise ValueError("订单已有更新或上一步无法撤回，请刷新后重试")
            before = step["before"]
            if before.get("team"):
                with sqlite3.connect(DB) as db:
                    if not db.execute("SELECT 1 FROM teams WHERE name = ? COLLATE BINARY", (before["team"],)).fetchone():
                        raise ValueError("原清洁团队已不存在，请重新安排派工")
            order.update(before)
            order["history"].append({"action": action, "undid": step["action"], "status": order["status"],
                                     "by": data["author"], "at": datetime.now(timezone.utc).isoformat()})
            return
        before = {key: order.get(key, "") for key in SCHEDULE_FIELDS} if action in UNDO_ACTIONS else None
        if before is not None and (action == "要求返工" or order.get("rework") is not None):
            before["rework"] = order.get("rework")
        if before is not None and action == "要求返工" and order.get("inspectionOwner"):
            before["handoverInspection"] = order.get("handoverInspection")
        if action == "编辑订单":
            fields = ("property", "region", "layout", "phone", "checkout", "checkin", "notes")
            changes = {key: str(data.get(key, "")).strip() for key in fields}
            if not all(changes[key] for key in ("property", "region", "layout", "checkout")) or (order["type"] != "软装布置" and not changes["phone"]):
                raise ValueError("请填写房源、区域、可进场时间、户型和租客联系电话")
            if changes["layout"] not in LAYOUTS and changes["layout"] != order.get("layout"):
                raise ValueError("请选择有效户型")
            checkout = datetime.fromisoformat(changes["checkout"])
            if order["type"] != "软装布置" and ("vacatedDate" in data or order.get("vacatedDate")):
                changes["vacatedDate"] = Handler.vacated_date(dict(order, **data), checkout)
            if not clock_time(8) <= checkout.time() <= clock_time(22) and changes["checkout"] != order["checkout"]:
                raise ValueError("可进场时间须在 08:00 至 22:00 之间")
            checkin = datetime.fromisoformat(changes["checkin"]) if changes["checkin"] else None
            if checkin and checkin <= checkout:
                raise ValueError("入住时间须晚于退房时间")
            if order["status"] in ("已排班", "清洁中") and (
                    checkout > datetime.fromisoformat(order["start"]) or
                    (checkin and checkin < datetime.fromisoformat(order["end"]))):
                raise ValueError("现有作业时段超出新的可进场或入住时间")
            if "price" in data and order["role"] == "cm" and order["type"] not in ("Airbnb", "软装布置"):
                amount = Decimal(data["price"])
                if not amount.is_finite() or not 0 < amount <= 999999 or amount != round(amount, 2):
                    raise ValueError("请填写有效的商定金额")
                changes["price"] = format(amount, ".2f")
            if order["type"] in FURNITURE_TYPES and "furniture" in data:
                if data["furniture"] not in ("yes", "no"):
                    raise ValueError("请选择是否进家具")
                changes["furniture"] = data["furniture"]
            if order["type"] == "软装布置":
                changes["phone"] = ""
            elif "tenantName" in data:
                name = data["tenantName"]
                if not isinstance(name, str) or len(name.strip()) > 80 or (order.get("tenantName") and not name.strip()):
                    raise ValueError("请填写租客姓名（最多80字）")
                if name.strip():
                    changes["tenantName"] = name.strip()
            if order["role"] == "cm" and order["type"] not in ("Airbnb", "软装布置") and "paymentStatus" in data:
                payment_status = data["paymentStatus"]
                if payment_status not in PAYMENT_STATUSES and (payment_status != "" or order.get("paymentStatus")):
                    raise ValueError("请选择支付情况")
                if payment_status:
                    changes["paymentStatus"] = payment_status
            order.update(changes)
        elif action == "取消订单" and order["status"] not in ("已取消", "已完成"):
            order["status"] = "已取消"
            order["issue"] = ""
        elif action == "填写钥匙交接" and order["role"] == "tenant":
            order.update(key_details(data))
        elif action == "添加 CM 备注" and order["role"] == "tenant":
            note = data["text"].strip()
            if not note or len(note) > 1000:
                raise ValueError("请输入 1 至 1000 字的备注")
            order.setdefault("cmNotes", []).append({
                "text": note, "author": data["author"], "at": datetime.now(timezone.utc).isoformat()
            })
        elif action == "派工" and order["status"] in ("待派单", "已排班", "待返工"):
            team, start, end = (data[key] for key in ("team", "start", "end"))
            with sqlite3.connect(DB) as db:
                if not db.execute("SELECT 1 FROM teams WHERE name = ? COLLATE BINARY AND enabled=1", (team,)).fetchone():
                    raise ValueError("请选择团队")
                cleaner = data.get("cleanerUsername", order.get("cleanerUsername", "") if team == order.get("team") else "")
                if not isinstance(cleaner, str):
                    raise ValueError("请选择清洁工")
                if cleaner and not db.execute(
                        "SELECT 1 FROM accounts WHERE username=? AND team=? AND role='team' AND enabled=1",
                        (cleaner, team)).fetchone():
                    raise ValueError("请选择该清洁团队的启用清洁工")
            start, end = (datetime.fromisoformat(value) for value in (start, end))
            if end <= start or start < datetime.fromisoformat(order["checkout"]):
                raise ValueError("作业时段须在可进场时间之后")
            if order["checkin"] and end > datetime.fromisoformat(order["checkin"]):
                raise ValueError("计划完工晚于下次入住")
            rework = active_rework(order)
            if rework:
                requested = local_time(rework["requestedAt"])
                due = rework_deadline(order, requested)
                if local_time(data["start"]) < requested or local_time(data["end"]) > due:
                    raise ValueError("返工作业须在提出后开始，并于 " + due.strftime("%Y-%m-%d %H:%M") + "（悉尼时间）前完成")
                order["rework"] = dict(rework, deadline=due.isoformat())
            order.update(team=team, start=data["start"], end=data["end"], status="已排班",
                         cleanerUsername=cleaner)
        elif action in PROGRESS and order["status"] == PROGRESS[action][0]:
            rework = active_rework(order)
            if action == "提交完工" and rework:
                due = rework_deadline(order, local_time(rework["requestedAt"]))
                order["rework"] = dict(rework, completedAt=now.isoformat(), deadline=due.isoformat(), late=now>due)
            order["status"] = PROGRESS[action][1]
        elif action == "提交交接查房" and order.get("inspectionOwner") and order["status"] in ("待验收", "已完成"):
            result = data.get("inspectionResult")
            note = str(data.get("inspectionNote") or "").strip()
            if result not in ("无定损", "有定损", "待核实") or len(note)>600 or result=="有定损" and not note:
                raise ValueError("请选择查房结果。有定损时请填写说明（最多 600 字）。")
            order["handoverInspection"] = dict(result=result, note=note, at=now.isoformat(), by=data["author"])
        elif action in ("验收通过", "要求返工") and order["status"] == "待验收":
            if action == "验收通过" and order.get("inspectionOwner") and (order.get("handoverInspection") or {}).get("result") not in ("无定损", "有定损"):
                raise ValueError("请先由租务前台提交交接查房反馈。")
            if action == "要求返工":
                order.pop("handoverInspection",None)
                reason = str(data.get("reason") or "").strip()
                if len(reason)>300:
                    raise ValueError("返工说明最多 300 字")
                order["rework"] = new_rework(order, now, reason)
            order["status"] = {"验收通过": "已完成", "要求返工": "待返工"}[action]
        elif action == "更新异常":
            order["issue"] = data["issue"]
        else:
            raise ValueError("当前状态无法执行这项操作")
        event = {"action": action, "at": datetime.now(timezone.utc).isoformat()}
        if before is not None:
            event.update(before=before, after={key: order.get(key, "") for key in before}, by=data["author"])
        if action == "要求返工":
            event["rework"] = order["rework"]
        order["history"].append(event)


def warm_inspection_previews():
    if Image is None:
        raise SystemExit("Pillow is required. Install python3-pil before generating previews.")
    with sqlite3.connect(DB, timeout=15) as db:
        keys = db.execute("SELECT order_id, position FROM inspection_photos ORDER BY order_id, position").fetchall()
        ready = 0
        for key in keys:
            row = db.execute("SELECT photo FROM inspection_photos WHERE order_id=? AND position=?", key).fetchone()
            if not row:
                continue
            preview = build_inspection_preview(row[0])
            if preview is None:
                continue
            with db:
                db.execute("INSERT OR REPLACE INTO inspection_previews "
                           "SELECT order_id, position, ? FROM inspection_photos "
                           "WHERE order_id=? AND position=?", (preview, *key))
            ready += 1
    print(f"Inspection previews prepared: {ready}/{len(keys)}")


if __name__ == "__main__":
    if sys.argv[1:] == ["--warm-inspection-previews"]:
        warm_inspection_previews()
        raise SystemExit(0)
    host = os.environ.get("CLEANING_HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8765"))
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"Listening on {host}:{server.server_port}", flush=True)
    server.serve_forever()
