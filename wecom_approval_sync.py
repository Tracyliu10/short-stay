"""Discover WeCom approvals and create validated Short Stay orders."""
import argparse
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from wecom_approval_pilot import (
    BEIJING, SYDNEY, ORDINARY, CHANNEL, FIELDS, Review, api,
    calendar_day, cancelled, money, names, read_state, selection, words,
)
from portal_store import exchange

PLATFORM = "C4c4fgZTeTebuvURh42fWSckhQA2owAs7wBB49FmQ"
TEMPLATES = (PLATFORM, ORDINARY, CHANNEL)
ROOT = Path(__file__).resolve().parent
BUSINESS = ROOT / ".test-data" / "portal.sqlite3"
CENT = Decimal(".01")
FORMAT_ERRORS = (KeyError, TypeError, ValueError, AttributeError, OverflowError)
WINDOW = 7 * 86400
MAX_REVIEW_ALERTS = 3
REVIEW_ALERT_INTERVAL = 30 * 60


def emit(**report):
    print(json.dumps(report, ensure_ascii=False), flush=True)


def object_env(key):
    data = json.loads(os.environ.get(key, "{}"))
    if not isinstance(data, dict) or not all(isinstance(v, str) and v.strip() for v in data.values()):
        raise Review(f"{key} 格式无效")
    return data


def token():
    corp = os.environ.get("SHORT_STAY_APPROVAL_CORP_ID", "").strip()
    secret = os.environ.get("SHORT_STAY_APPROVAL_SECRET", "").strip()
    if not corp or not secret:
        raise Review("缺少审批应用 CorpID 或 Secret")
    return api("gettoken", {"corpid": corp, "corpsecret": secret})["access_token"]


def detail(access, number):
    return api("oa/getapprovaldetail", {"access_token": access}, {"sp_no": number})["info"]


def options_text(value):
    options = selection(value)
    if len(options) != 1:
        return []
    return [item["text"].strip() for item in options[0].get("value", []) if item.get("text")]


def party(fields, key):
    members = fields[key].get("members", [])
    if len(members) != 1 or not members[0].get("userid"):
        raise Review("审批销售或渠道经理无法唯一识别")
    return members[0]["userid"]


STREET_SUFFIXES = {
    "avenue": "ave", "boulevard": "blvd", "bvd": "blvd",
    "circuit": "cct", "circle": "cir", "close": "cl",
    "corner": "cnr", "court": "ct", "cove": "cv",
    "crescent": "cres", "cr": "cres", "crs": "cres",
    "drive": "dr", "dri": "dr", "drv": "dr",
    "esplanade": "esp", "freeway": "fwy", "garden": "gdn", "gardens": "gdns",
    "grove": "gr", "highway": "hwy", "lane": "ln", "laneway": "lway",
    "parade": "pde", "parkway": "pkwy", "place": "pl",
    "promenade": "prom", "quay": "qy", "ridge": "rdge", 
    "road": "rd", "square": "sq", "street": "st",
    "terrace": "tce", "ter": "tce", "track": "trk", "trail": "trl",
    "view": "vw",
}
STREET_NAME_ALIASES = {("mascot", "gardners", "rd"): "gardeners"}
STATE_POSTCODE = re.compile(r" (?:nsw|vic|qld|act|sa|wa|nt|tas)(?: [0-9]{4})?(?: australia)?$")


def address_key(address, suburb=""):
    key = words(address.replace("_", " ").replace("’", "").replace("'", ""))
    key = re.sub(r"^(?:unit|apartment|apt) ", "", key)
    key = re.sub(r"^unit(?=[0-9]+[a-z]? [0-9])", "", key)
    region = words(suburb)
    # Only strip a postcode from the suffix when it follows the known suburb.
    without_state = STATE_POSTCODE.sub("", key)
    if region:
        known_suffix = r" " + re.escape(region) + r"(?: [0-9]{4})?(?: australia)?$"
        key = re.sub(known_suffix, "", without_state)
    else:
        key = without_state
    tokens = key.split()
    if tokens:
        tokens[-1] = STREET_SUFFIXES.get(tokens[-1], tokens[-1])
    if len(tokens) >= 3 and re.fullmatch(r"[0-9]+[a-z]?", tokens[-3]):
        alias = (region, tokens[-2], tokens[-1])
        tokens[-2] = STREET_NAME_ALIASES.get(alias, tokens[-2])
    return " ".join(tokens)


def listing_matches(home, address, suburb):
    return (words(home.get("region") or "") == words(suburb)
            and address_key(home.get("address") or "", suburb) == address_key(address, suburb))


def same_home(order, home):
    moved = (order.get("relocationAddress") or "").strip()
    return (order.get("property") == home["id"] or moved == home["id"]
            or bool(moved and address_key(moved, home.get("region") or "")
                    == address_key(home["address"], home.get("region") or "")))


def existing_relocated_order(address, suburb, homes, candidates):
    parts = re.split(r"[,，;；]?\s*(?:换到|换至|换房至)\s*", address)
    if len(parts) != 2 or not all(part.strip() for part in parts):
        return None
    original_address, relocation_address = parts
    originals = [home for home in homes if listing_matches(home, original_address, suburb)]
    destinations = [
        home for home in homes
        if address_key(home["address"], home.get("region") or "")
        == address_key(relocation_address, home.get("region") or "")
    ]
    active = [order for order in candidates if not cancelled(order)]
    if len(originals) != 1 or len(destinations) != 1 or len(active) != 1:
        return None
    original, destination, order = originals[0], destinations[0], active[0]
    moved = (order.get("relocationAddress") or "").strip()
    if (order.get("property") == original["id"] and original["id"] != destination["id"]
            and moved and same_home(order, destination)):
        return original, destination, order
    return None


class UnmatchedHome(Review):
    def __init__(self, address, suburb, checkin, checkout):
        super().__init__("找不到对应房源，请核对审批地址或补录房源")
        self.address = address
        self.suburb = suburb
        self.checkin = checkin
        self.checkout = checkout

    def report(self, result):
        return {"result": result, "reason": str(self), "address": self.address,
                "suburb": self.suburb, "checkin": self.checkin, "checkout": self.checkout}


class OccupancyConflict(Review):
    def __init__(self, home, checkin, checkout, orders):
        super().__init__("同房源存在重叠订单，请人工核对")
        self.home = home
        self.checkin = checkin
        self.checkout = checkout
        self.orders = orders

    def report(self, result):
        return {"result": result, "reason": str(self), "home": self.home["address"],
                "checkin": self.checkin, "checkout": self.checkout,
                "overlaps": [{"order_id": order["id"], "checkin": order.get("checkin"),
                              "checkout": order.get("checkout")} for order in self.orders]}


def booking_field_ids(template):
    if template == PLATFORM:
        return ("Text-1748426903734", "Text-1748426982527",
                "Date-1748427029598", "Date-1748427040121",
                "Text-1748427199778", "Text-1748427239094")
    return ("Text-1718350600674", FIELDS[template]["suburb"],
            "Date-1706255891358", "Date-1717141617787",
            "Text-1708046979491", "Text-1718350892475")


def proposal(info, number, state, today, sales):
    if str(info.get("sp_no")) != number:
        raise Review("接口返回的审批编号不符")
    template = info.get("template_id")
    if template not in TEMPLATES:
        raise Review("审批模板不在配置范围")
    status = info.get("sp_status")
    if status in (3, 4, 6, 7):
        return {"result": "closed", "status": status}, None
    if status != 2:
        return {"result": "waiting", "status": status}, None
    existing = state["orders"]
    order_id = "wecom-approval-" + number
    for order in existing:
        if order["id"] == order_id or order.get("wecomApprovalNo") == number:
            return {"result": "already_synced", "order_id": order["id"], "template_id": template}, None
    fields = {item["id"]: item.get("value") or {}
              for item in info["apply_data"]["contents"] if "id" in item}
    address_key_id, suburb_key, start_key, end_key, tenant_key, phone_key = booking_field_ids(template)
    if template != PLATFORM:
        schema = FIELDS[template]
        for field, option in (
            ("Selector-1706255181932", "option-1731396749124"), schema["lease"],
        ):
            options = {item.get("key") for item in selection(fields.get(field, {}))}
            if not options:
                raise Review("出租内容或租期选项缺失")
            if options != {option}:
                return {"result": "skipped", "reason": "出租内容或租期不属于房源短租"}, None
    address = fields[address_key_id]["text"].strip()
    suburb = fields[suburb_key]["text"].strip()
    if not address or not suburb:
        raise Review("审批地址或区域为空")
    start, end = (calendar_day(fields[key]["date"]["s_timestamp"]) for key in (start_key, end_key))
    tenant = fields[tenant_key]["text"].strip()
    if start >= end or not names(tenant):
        raise Review("租期或租客字段无效")
    checkin, checkout = start.isoformat(), end.isoformat()
    matching = [home for home in state["homes"] if listing_matches(home, address, suburb)]
    exact_tenant_dates = [
        order for order in existing if order.get("checkin") == checkin and order.get("checkout") == checkout
        and names(order.get("tenant") or "") == names(tenant)
    ]
    if not matching:
        relocated = existing_relocated_order(address, suburb, state["homes"], exact_tenant_dates)
        if relocated:
            original, destination, order = relocated
            return {"result": "already_exists", "order_id": order["id"], "template_id": template,
                    "home": original["address"], "relocation_address": destination["address"],
                    "checkin": checkin, "checkout": checkout}, None
        raise UnmatchedHome(address, suburb, checkin, checkout)
    if len(matching) != 1:
        raise Review(f"房源匹配数 {len(matching)}，请核对地址和区域")
    home = matching[0]
    report = {"template_id": template, "home": home["address"], "checkin": checkin, "checkout": checkout}
    duplicates = [order for order in exact_tenant_dates if same_home(order, home)]
    if len(duplicates) == 1 and len(exact_tenant_dates) == 1:
        return {**report, "result": "already_exists", "order_id": duplicates[0]["id"]}, None
    if exact_tenant_dates:
        raise Review("同租客同租期存在候选订单，请人工核对")
    conflicts = [
        order for order in existing if not cancelled(order) and same_home(order, home)
        and order.get("checkin", "") < checkout and checkin < order.get("checkout", "")
    ]
    if conflicts:
        raise OccupancyConflict(home, checkin, checkout, conflicts)
    if start < today:
        raise Review("入住日已过，请人工核对，未补建订单")
    if (home.get("listingType") != "直租房源" or home.get("listingStatus") == "下架"
            or not all(home.get(key) for key in ("team", "operator", "adminName"))):
        raise Review("仅自动写入已配置 Team、CM、Admin 的在架直租房源")
    nights = (end - start).days

    if template == PLATFORM:
        labels = options_text(fields["Selector-1787544075673"])
        platforms = {"airbnb": "Airbnb", "booking": "Booking", "booking.com": "Booking",
                     "agoda": "Agoda", "trip": "Trip", "trip.com": "Trip"}
        mapped = {platforms[label.casefold()] for label in labels if label.casefold() in platforms}
        accounts = {match[1] for label in options_text(fields["Selector-1748598086386"])
                    if (match := re.fullmatch(r"(?:账号|account\s*)0*([1-9][0-9]*)", label, re.I))}
        if len(mapped) != 1 or len(accounts) != 1:
            raise Review("无法识别短租平台或接单账号")
        platform, account_number = next(iter(mapped)), next(iter(accounts))
        account = {"14": "账号14 BK", "16": "账号16 Agoda", "20": "账号20 Trip"}.get(
            account_number, "账号" + account_number)
        cleaning = money(fields["Number-1748427169606"].get("new_number"), "清洁费")
        total = money(fields["Number-1748427188927"].get("new_number"), "Host总价")
        nightly = money(fields["Number-1748427134971"].get("new_number"), "每晚价格")
        guests = fields["Number-1769386024918"]["new_number"]
        days = int(fields["Number-1748427106937"]["new_number"])
        if (days not in (nights, nights + 1) or total <= cleaning or nightly <= 0
                or abs(total - cleaning - nightly * nights) > Decimal(nights) * Decimal(".01")):
            raise Review("Host总价、清洁费与实际晚数金额不符")
        seller = sales.get(party(fields, "Contact-1748426881406"))
        booked = calendar_day(fields["Date-1748426865612"]["date"]["s_timestamp"])
        notes = fields.get("Textarea-1748427247193", {}).get("text", "").strip()
        furniture = fields.get("Textarea-1763708062750", {}).get("text", "").strip()
        weekly = None
    else:
        platform, account = "直销", ""
        if nights > 84:
            raise Review("租期超过短租范围")
        rent = money(fields[schema["rent"]].get("new_number"), "审批总租金")
        weekly = money(fields["Number-1710312474261"].get("new_number"), "周租金")
        cleaning = money(fields[schema["cleaning"]].get("new_number"), "清洁费")
        days = int(fields[schema["days"]]["new_number"])
        expected = (weekly * (nights + 1) / 7).quantize(CENT, rounding=ROUND_HALF_UP)
        if days != nights + 1 or rent <= 0 or rent != expected:
            raise Review("审批租金或计费日与后台直销计费规则不符")
        guest_choices = {match[1] for label in options_text(fields[schema["people"]])
                         if (match := re.fullmatch(r"([1-9][0-9]*)(?:\s*(?:人|guests?))?", label, re.I))}
        if len(guest_choices) != 1:
            raise Review("入住人数无法唯一识别")
        guests = next(iter(guest_choices))
        total = rent + cleaning
        seller = sales.get(party(fields, "Contact-1722477498552"))
        booked = calendar_day(info["apply_time"])
        notes = fields.get(schema["notes"], {}).get("text", "").strip()
        furniture = ""
    if not seller:
        raise Review("缺少该审批对应的后台销售映射")
    if not re.fullmatch(r"[1-9][0-9]*", str(guests)):
        raise Review("入住人数无效")

    order = {
        "id": order_id, "wecomApprovalNo": number, "property": home["id"], "status": "待入住",
        "checkin": checkin, "checkout": checkout, "platform": platform, "account": account,
        "tenant": tenant, "phone": fields.get(phone_key, {}).get("text", "").strip(),
        "guestCount": str(guests), "total": format(total, ".2f"), "cleaning": format(cleaning, ".2f"),
        "salesName": seller, "team": home["team"], "operator": home["operator"],
        "adminName": home["adminName"], "listingType": "直租房源",
        "booked_at": booked.isoformat(), "bookingType": "",
        "notes": "\n".join(part for part in (notes, furniture) if part), "furnitureNote": "",
        "relocationAddress": "", "relocationDate": "",
    }
    if weekly is not None:
        order["weeklyRent"] = format(weekly, ".2f")
    return {**report, "result": "ready", "sales": seller,
            "total": order["total"], "cleaning": order["cleaning"]}, order


def process(info, number, path, sales, write, today):
    for _ in range(3):
        revision, state = read_state(path)
        report, order = proposal(info, number, state, today, sales)
        if not write or order is None:
            return report
        home = next(home for home in state["homes"] if home["id"] == order["property"])
        if home.get("能源") == "待确认" and not any(
            item.get("property") == home["id"] and not cancelled(item) for item in state["orders"]
        ):
            home["能源"] = "待开通"
        state["orders"].append(order)
        try:
            status, _ = exchange(path, "admin", {"revision": revision, "data": state},
                                 actor={"username": "wecom-approval-sync", "name": "企微审批同步"})
        except ValueError as error:
            raise Review("后台校验拒绝写入，请核对房态、直销接续和订单数据") from error
        if status == 200:
            return {**report, "result": "created", "order_id": order["id"]}
        if status != 409:
            raise Review(f"后台保存失败 HTTP {status}")
    raise Review("订单库并发修改，等待重试")


CANCELLATION_TYPES = ("客户取消", "房东取消", "平台介入取消", "外包取消", "付费取消")
CANCELLABLE = {"待入住", "已预订", "待沟通换房", "已沟通换房"}
CANCELLATION_PATTERN = re.compile(
    r"(?:取消类型[：:]\s*)?(" + "|".join(CANCELLATION_TYPES)
    + r")\s*[。；;，,：:、\-–—]\s*(.+)", re.S
)


REASON_PATTERNS = {
    "客户取消": r"(?:客户|租客|客人)(?:也|又)?(?:主动|自行|要求|申请|提出|确认)(?:要)?取消",
    "房东取消": r"(?:房东|业主)(?:也|又)?(?:主动|自行|要求|申请|提出|确认)(?:要)?取消",
    "平台介入取消": r"(?:平台|Airbnb|Booking|Agoda|Trip)(?:客服)?介入(?:后)?取消",
    "外包取消": r"外包(?:方|供应商)?(?:主动|要求|提出|确认)(?:要)?取消",
    "付费取消": r"(?:已|同意|确认)?付费取消",
}


class ManualCancellation(Review):
    """A confirmed withdrawal requires a human decision."""


def cancellation_note(info):
    allowed = {info.get("applyer", {}).get("userid")}
    member_key = ("Contact-1748426881406" if info["template_id"] == PLATFORM
                  else "Contact-1722477498552")
    for field in info.get("apply_data", {}).get("contents", []):
        if field.get("id") == member_key:
            allowed.update(member.get("userid") for member in
                           (field.get("value") or {}).get("members", []))
    allowed.discard(None)
    allowed.discard("")
    marked = []
    for comment in info.get("comments") or []:
        if comment.get("commentUserInfo", {}).get("userid") not in allowed:
            continue
        line = (comment.get("commentcontent") or "").strip()
        if line.startswith(("取消类型", "取消原因", *CANCELLATION_TYPES)):
            marked.append((int(comment.get("commenttime") or 0), line))
    if not marked:
        raise ManualCancellation("撤销后未读取到申请人、出单销售或渠道经理的取消备注")
    latest_time = max(stamp for stamp, _ in marked)
    latest = {line for stamp, line in marked if stamp == latest_time}
    if len(latest) != 1:
        raise ManualCancellation("最新取消备注存在冲突，请人工核对")
    line = next(iter(latest))
    match = CANCELLATION_PATTERN.fullmatch(line)
    if match:
        status, reason = match[1], match[2].strip()
    else:
        reason = re.sub(r"^取消原因[：:]\s*", "", line)
        categories = [status for status, pattern in REASON_PATTERNS.items()
                      if re.match(pattern + r"(?:[。；;，,：:、\s]|$)", reason, re.I)]
        if len(categories) != 1 or any(
                status not in categories and re.search(pattern, reason, re.I)
                for status, pattern in REASON_PATTERNS.items()
        ):
            raise ManualCancellation("取消原因无法唯一判定类型，请在审批备注补充取消类型")
        status = categories[0]
    if not reason or len(reason) > 1000:
        raise ManualCancellation("取消原因为空或超出长度限制")
    return status, reason


def sync_cancellation(info, number, path, dispatch_path, today, write):
    if str(info.get("sp_no")) != number or info.get("template_id") not in TEMPLATES:
        raise Review("撤销审批编号或模板不匹配")
    if info.get("sp_status") != 6:
        raise Review("审批尚未取得通过后撤销状态")
    for _ in range(3):
        revision, state = read_state(path)
        matches = [order for order in state["orders"] if
                   order["id"] == "wecom-approval-" + number or order.get("wecomApprovalNo") == number]
        if len(matches) != 1:
            raise ManualCancellation("撤销审批没有唯一绑定的短租订单，手工录入的订单请人工核对")
        order = matches[0]
        report = {"order_id": order["id"], "template_id": info["template_id"]}
        if cancelled(order):
            return {**report, "result": "already_cancelled", "status": order["status"]}
        if order.get("status") not in CANCELLABLE or date.fromisoformat(order["checkin"]) < today:
            raise ManualCancellation("订单已入住、已过入住日或当前状态不可自动取消")
        status, reason = cancellation_note(info)
        if not write:
            return {**report, "result": "cancel_ready", "status": status}
        if not dispatch_path or not dispatch_path.is_file() or dispatch_path.samefile(path):
            raise Review("未配置有效的调度库，暂停自动取消")
        order.update(status=status, wecomCancellationReason=reason)
        try:
            saved, _ = exchange(path, "admin", {"revision": revision, "data": state},
                                actor={"username": "wecom-approval-sync", "name": "企微审批同步"},
                                dispatch_path=dispatch_path)
        except ValueError as error:
            raise ManualCancellation("后台校验拒绝取消，请人工核对") from error
        if saved == 200:
            return {**report, "result": "cancelled", "status": status}
        if saved != 409:
            raise Review(f"后台取消失败 HTTP {saved}")
    raise Review("订单库并发修改，等待重试")


def alert_sales_user(info):
    field_id = ("Contact-1748426881406" if info["template_id"] == PLATFORM
                else "Contact-1722477498552")
    fields = {field.get("id"): field.get("value") or {}
              for field in ((info.get("apply_data") or {}).get("contents") or [])
              if isinstance(field, dict)}
    members = fields.get(field_id, {}).get("members") or []
    return members[0].get("userid", "") if len(members) == 1 and isinstance(members[0], dict) else ""


def valid_wecom_user(userid):
    return isinstance(userid, str) and bool(re.fullmatch(r"[A-Za-z0-9_.@-]{1,128}", userid)) and userid.casefold() != "@all"


def send_approval_alert(db, access, number, kind, recipients, message, missing, now):
    table = {
        "cancel": "cancellation_alerts", "occupancy": "occupancy_alerts",
        "unmatched_home": "unmatched_home_alerts", "approval_data": "approval_data_alerts",
    }[kind]
    keys = (number, f"{number}#2", f"{number}#3")
    sent, latest = db.execute(f"""
        SELECT COUNT(*), MAX(created_at) FROM {table} WHERE number IN (?, ?, ?)
    """, keys).fetchone()
    if sent >= MAX_REVIEW_ALERTS:
        return "limit_reached"
    if latest is not None and now - latest < REVIEW_ALERT_INTERVAL:
        return "waiting"
    attempt = sent + 1
    record_key = keys[sent]
    title, _, body = message.partition("\n")
    message = f"{title}\n第 {attempt}/{MAX_REVIEW_ALERTS} 次提醒\n{body}"
    agent = os.environ.get("SHORT_STAY_APPROVAL_ALERT_AGENT_ID", "").strip()
    if not re.fullmatch(r"[1-9][0-9]*", agent):
        raise Review("审批提醒未配置有效 AgentId")
    with db:
        claim = db.execute(f"""
            INSERT OR IGNORE INTO {table}(number,delivery,created_at)
            VALUES (?, 'claimed', ?)
        """, (record_key, now))
    if not claim.rowcount:
        return db.execute(f"SELECT delivery FROM {table} WHERE number=?", (record_key,)).fetchone()[0]

    try:
        response = api("message/send", {"access_token": access}, {
            "touser": "|".join(dict.fromkeys(recipients)), "agentid": int(agent), "msgtype": "text",
            "text": {"content": message}, "enable_duplicate_check": 1,
        })
        invalid = response.get("invaliduser") or response.get("unlicenseduser")
        delivery = "partial" if invalid or missing else "sent"
        note = "；".join(filter(None, ("企微返回无效或无权限接收人" if invalid else "", missing)))
    except Review as error:
        delivery, note = "failed_or_unknown", str(error)
    with db:
        db.execute(f"UPDATE {table} SET delivery=?, detail=? WHERE number=?", (delivery, note, record_key))
        if note:
            db.execute("INSERT INTO failure_log VALUES (?,?,?)", (now, number, note))
    emit(approval=number, result=f"{kind}_alert_{delivery}", reminder=attempt)
    return delivery


def notify_manual_cancellation(db, access, info, number, order, home, reason, now):
    seller = alert_sales_user(info)
    recipients = ["tracy_zero"]
    missing = ""
    if valid_wecom_user(seller):
        recipients.append(seller)
    else:
        missing = "未能识别销售，请管理员转交"
    message = (
        f"【待确认取消原因】\n审批编号：{number}\n"
        f"房源：{(home.get('address') or '请核对')[:180]}\n"
        f"入住／退租：{order.get('checkin') or '待核对'} 至 {order.get('checkout') or '待核对'}\n"
        f"待确认：{reason}\n请核对原审批及对应订单，确认后在短租后台手动取消。"
    )
    if missing:
        message += "\n" + missing
    return send_approval_alert(db, access, number, "cancel", recipients, message, missing, now)


def occupancy_members():
    config = json.loads(os.environ.get("SHORT_STAY_WECOM_RECIPIENTS", "{}"))
    members = config.get("members", {})
    if not isinstance(members, dict) or not members:
        raise Review("房态冲突提醒未加载现有企微成员映射")
    return members


def approval_booking_lines(info, address=None):
    address_id, suburb_id, checkin_id, checkout_id, tenant_id, _ = booking_field_ids(info["template_id"])
    fields = {field.get("id"): field.get("value")
              for field in ((info.get("apply_data") or {}).get("contents") or [])
              if isinstance(field, dict) and isinstance(field.get("value"), dict)}

    def format_text(value, limit):
        if not isinstance(value, str) or not value.strip():
            return "未填写" if value is None or value == "" or isinstance(value, str) else "格式无效"
        return " ".join(value.split()).translate(str.maketrans("<>&", "＜＞＆"))[:limit]

    def format_date(field_id):
        value = fields.get(field_id, {}).get("date")
        if not value:
            return "未填写"
        if not isinstance(value, dict):
            return "格式无效"
        timestamp = value.get("s_timestamp")
        if timestamp is None or timestamp == "":
            return "未填写"
        try:
            return calendar_day(timestamp).isoformat()
        except (ValueError, TypeError, OverflowError, OSError):
            return "格式无效"

    address_text = format_text(address or fields.get(address_id, {}).get("text"), 180)
    suburb = format_text(fields.get(suburb_id, {}).get("text"), 60)
    if suburb not in ("未填写", "格式无效") and words(suburb) not in words(address_text):
        address_text += f"（{suburb}）"
    tenant = format_text(fields.get(tenant_id, {}).get("text"), 100)
    return [f"房源地址：{address_text}", f"租客姓名：{tenant}",
            f"入住日：{format_date(checkin_id)}", f"退房日：{format_date(checkout_id)}"]


def notify_occupancy_conflict(db, access, info, number, conflict, now):
    seller = alert_sales_user(info)
    operator = (conflict.home.get("operator") or "").strip()
    members = occupancy_members()
    matches = ({userid for name, userid in members.items()
                if words(name) == words(operator) and valid_wecom_user(userid)} if operator else set())
    manager = next(iter(matches)) if len(matches) == 1 else None
    recipients = ["tracy_zero"]
    missing = []
    if valid_wecom_user(seller):
        recipients.append(seller)
    else:
        missing.append("未能识别销售，请管理员转交")
    if manager:
        recipients.append(manager)
    else:
        missing.append("未匹配房源CM的企微账号，请管理员转交")

    lines = ["【房态冲突待核对】", f"审批编号：{number}",
             *approval_booking_lines(info, conflict.home["address"])]
    for index, order in enumerate(conflict.orders[:8], 1):
        lines.append(f"现有订单 {index}：{order.get('checkin')} 至 {order.get('checkout')}")
    if len(conflict.orders) > 8:
        lines.append(f"另有 {len(conflict.orders) - 8} 笔重叠订单，请到房态看板核对。")
    lines.extend(["请核对后在后台处理。系统未建单，也未取消现有订单。", *missing])
    return send_approval_alert(db, access, number, "occupancy", recipients,
                               "\n".join(lines), "；".join(missing), now)


def notify_unmatched_home(db, access, info, number, issue, now):
    seller = alert_sales_user(info)
    recipients = ["tracy_zero"]
    missing = ""
    if valid_wecom_user(seller):
        recipients.append(seller)
    else:
        missing = "未能识别销售，请管理员转交"
    lines = ["【未匹配房源待核对】",
             f"审批编号：{number}",
             *approval_booking_lines(info),
             "请核对审批地址或补录房源，系统会自动重试。"]
    if missing:
        lines.append(missing)
    return send_approval_alert(db, access, number, "unmatched_home", recipients,
                               "\n".join(lines), missing, now)


def approval_data_problem(error, info):
    if isinstance(error, Review):
        return str(error)
    if isinstance(error, KeyError):
        missing = error.args[0]
        names_by_id = {
            "Text-1718350600674": "Full Address", "Text-1748426903734": "广告房源地址",
            "Text-1748426982527": "区域", "Date-1748427029598": "租期开始日期",
            "Date-1748427040121": "租期结束日期", "Date-1706255891358": "租约开始日",
            "Date-1717141617787": "租约结束日", "Text-1708046979491": "租客姓名",
            "Text-1748427199778": "租客姓名", "Contact-1748426881406": "出单销售",
            "Contact-1722477498552": "销售或渠道经理", "Selector-1787544075673": "短租平台",
            "Selector-1748598086386": "接单账号", "Number-1748427188927": "Host总价",
            "Number-1748427169606": "清洁费", "Number-1748427134971": "每晚价格",
            "Number-1748427106937": "计费天数", "Number-1769386024918": "实际入住人数",
        }
        schema = FIELDS.get(info["template_id"], {})
        names_by_id.update({schema[key]: label for key, label in (
            ("suburb", "区域"), ("rent", "总租金"), ("cleaning", "清洁费"),
            ("days", "计费天数"), ("people", "入住人数"),
        ) if key in schema})
        if missing in names_by_id:
            return "审批缺少字段：" + names_by_id[missing]
    return "审批缺少必填值或格式无效，请核对地址、租期、销售、人数和金额"


def notify_approval_data(db, access, info, number, reason, now):
    seller = alert_sales_user(info)
    recipients = ["tracy_zero"]
    missing = ""
    if valid_wecom_user(seller):
        recipients.append(seller)
    else:
        missing = "未能识别销售，请管理员转交"
    lines = ["【出单审批资料待核对】", f"审批编号：{number}",
             *approval_booking_lines(info), f"待核对：{reason}",
             "该审批尚未录入订单。请销售核对表单或联系对应负责人补齐配置，系统会继续重试。"]
    if missing:
        lines.append(missing)
    return send_approval_alert(db, access, number, "approval_data", recipients,
                               "\n".join(lines), missing, now)


def poll_cancellations(db, access, path, now, write, limit=25):
    today = datetime.now(SYDNEY).date()
    _, state = read_state(path)
    orders = {order["id"]: order for order in state["orders"]}
    homes = {home["id"]: home for home in state["homes"]}
    notify = write and os.environ.get("SHORT_STAY_APPROVAL_CANCEL_ALERT") == "1"
    dispatch_env = os.environ.get("SHORT_STAY_APPROVAL_DISPATCH_DB")
    dispatch_path = Path(dispatch_env).resolve() if dispatch_env else None
    due = db.execute("""
        SELECT number, template, result, order_id, reason FROM approvals
        WHERE result IN ('created','already_synced','already_exists','cancel_review','cancel_ready','cancel_manual')
          AND retry_at <= ?
        ORDER BY retry_at, number LIMIT ?
    """, (now, limit)).fetchall()
    for number, template, previous, order_id, previous_reason in due:
        report = {"result": previous}
        retry = now + 300
        order = orders.get(order_id)
        alert = db.execute("SELECT delivery FROM cancellation_alerts WHERE number=?", (number,)).fetchone()
        if order is None or (order.get("checkin", "") < today.isoformat()
                             and previous not in ("cancel_review", "cancel_ready", "cancel_manual")):
            report = {"result": "cancel_monitor_finished"}
        elif cancelled(order):
            report = {"result": "already_cancelled", "status": order["status"]}
        elif order.get("checkout") and order["checkout"] <= today.isoformat():
            report = {"result": "cancel_monitor_finished"}
        else:
            try:
                info = detail(access, number)
                if info.get("template_id") != template or str(info.get("sp_no")) != number:
                    raise Review("撤销审批编号或模板不匹配")
                if info.get("sp_status") == 6 and (alert or previous == "cancel_manual"):
                    reason = previous_reason or "已转人工确认取消类型"
                    report = {"result": "cancel_manual", "reason": reason}
                    if notify:
                        report["alert"] = notify_manual_cancellation(
                            db, access, info, number, order, homes.get(order.get("property"), {}), reason, now,
                        )
                elif info.get("sp_status") == 6:
                    report = sync_cancellation(info, number, path, dispatch_path, today, write)
                elif alert or previous == "cancel_manual":
                    report = {"result": "cancel_monitor_finished"}
                elif previous in ("cancel_review", "cancel_ready"):
                    report = {"result": "already_synced" if order.get("wecomApprovalNo") == number
                              or order["id"] == "wecom-approval-" + number else "already_exists"}
            except ManualCancellation as error:
                report = {"result": "cancel_review", "reason": str(error)}
                if notify:
                    delivery = notify_manual_cancellation(
                        db, access, info, number, order, homes.get(order.get("property"), {}), str(error), now,
                    )
                    report.update(result="cancel_manual", alert=delivery)
            except (Review, *FORMAT_ERRORS, sqlite3.Error) as error:
                report = {"result": "cancel_review", "reason": str(error) if isinstance(error, Review)
                          else "企微撤销状态或订单数据读取失败"}
        result = report["result"]
        with db:
            if result == "cancel_review" or (result == "cancel_manual" and result != previous):
                db.execute("INSERT INTO failure_log VALUES (?,?,?)", (now, number, report["reason"]))
            db.execute("""
                UPDATE approvals SET result=?, retry_at=?, updated_at=?, reason=?
                WHERE number=?
            """, (result, retry, now, report.get("reason", ""), number))
        if result != previous or result == "cancel_review":
            emit(approval=number, **report)
    return len(due)


def init(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS discovery (
            template TEXT PRIMARY KEY, scanned_until INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS approvals (
            number TEXT PRIMARY KEY, template TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'queued',
            attempts INTEGER NOT NULL DEFAULT 0, retry_at INTEGER NOT NULL DEFAULT 0,
            updated_at INTEGER NOT NULL DEFAULT 0, reason TEXT NOT NULL DEFAULT '',
            order_id TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS failure_log (
            failed_at INTEGER NOT NULL, scope TEXT NOT NULL, reason TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS cancellation_alerts (
            number TEXT PRIMARY KEY, delivery TEXT NOT NULL,
            created_at INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS occupancy_alerts (
            number TEXT PRIMARY KEY, delivery TEXT NOT NULL,
            created_at INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS unmatched_home_alerts (
            number TEXT PRIMARY KEY, delivery TEXT NOT NULL,
            created_at INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS approval_data_alerts (
            number TEXT PRIMARY KEY, delivery TEXT NOT NULL,
            created_at INTEGER NOT NULL, detail TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS sync_errors (
            scope TEXT PRIMARY KEY, failed_at INTEGER NOT NULL, reason TEXT NOT NULL
        );
    """)


def discover(db, access, template, cutoff, now):
    row = db.execute("SELECT scanned_until FROM discovery WHERE template=?", (template,)).fetchone()
    start = max(cutoff, row[0] - 300) if row else cutoff
    end = min(start + WINDOW, now - 60)
    if end <= start:
        return
    if row and end <= row[0]:
        return
    cursor = ""
    seen = {cursor}
    while True:
        result = api("oa/getapprovalinfo", {"access_token": access}, {
            "starttime": str(start), "endtime": str(end), "size": 100, "new_cursor": cursor,
            "filters": [{"key": "template_id", "value": template}],
        })
        numbers = result["sp_no_list"]
        if not isinstance(numbers, list) or any(not re.fullmatch(r"[0-9]{12}", str(n)) for n in numbers):
            raise Review("企微审批列表返回格式异常")
        with db:
            db.executemany("INSERT OR IGNORE INTO approvals(number,template) VALUES (?,?)",
                           ((str(number), template) for number in numbers))
        cursor = result.get("new_next_cursor")
        if not cursor:
            if "new_next_cursor" not in result and result.get("next_cursor"):
                raise Review("企微列表分页返回旧游标，暂停推进检查点")
            break
        if not isinstance(cursor, str) or cursor in seen:
            raise Review("企微列表分页游标重复或异常")
        seen.add(cursor)
    with db:
        db.execute("INSERT OR REPLACE INTO discovery VALUES (?,?)", (template, end))


def error_record(db, scope, now, reason):
    with db:
        db.execute("INSERT OR REPLACE INTO sync_errors VALUES (?,?,?)", (scope, now, reason))
        db.execute("INSERT INTO failure_log VALUES (?,?,?)", (now, scope, reason))
    emit(result="error", scope=scope, reason=reason)


def run(db, args, cutoff, path, sales):
    now = int(time.time())
    try:
        access = token()
    except (Review, *FORMAT_ERRORS) as error:
        error_record(db, "token", now, str(error) if isinstance(error, Review) else "取令牌响应格式异常")
        return 1
    with db:
        db.execute("DELETE FROM sync_errors WHERE scope='token'")
    if args.probe:
        for template in TEMPLATES:
            result = api("oa/getapprovalinfo", {"access_token": access}, {
                "starttime": str(now - 86400), "endtime": str(now), "size": 1, "new_cursor": "",
                "filters": [{"key": "template_id", "value": template}],
            })
            emit(result="list_ok", template_id=template, page_count=len(result["sp_no_list"]))
        return 0

    for template in TEMPLATES:
        try:
            discover(db, access, template, cutoff, now)
        except (Review, *FORMAT_ERRORS) as error:
            error_record(db, template, now, str(error) if isinstance(error, Review) else "列表响应格式异常")
        else:
            with db:
                db.execute("DELETE FROM sync_errors WHERE scope=?", (template,))

    due = db.execute("""
        SELECT number, template, result FROM approvals
        WHERE result IN ('queued','waiting','review','ready','withdrawn','occupancy_manual') AND retry_at <= ?
        ORDER BY retry_at, number LIMIT 25
    """, (now,)).fetchall()
    for number, template, old_result in due:
        held = db.execute("SELECT delivery FROM occupancy_alerts WHERE number=?", (number,)).fetchone()
        evaluating = False
        try:
            info = detail(access, number)
            if info.get("template_id") != template:
                raise Review("列表模板与详情模板不一致")
            if info.get("sp_status") == 6 and args.cancel:
                # A successful order write can precede the tracking transaction.
                _, state = read_state(path)
                bound = [o["id"] for o in state["orders"] if o["id"] == "wecom-approval-" + number
                         or o.get("wecomApprovalNo") == number]
                if len(bound) > 1:
                    raise Review("撤销审批关联多个订单，请人工核对")
                if bound:
                    report = {"result": "cancel_ready", "order_id": bound[0]}
                else:
                    match, _ = proposal({**info, "sp_status": 2}, number, state,
                                        datetime.now(SYDNEY).date(), sales)
                    report = ({"result": "cancel_ready", "order_id": match["order_id"]}
                              if match["result"] == "already_exists"
                              else {"result": "closed", "status": 6})
            elif info.get("sp_status") == 6:
                report = {"result": "withdrawn", "status": 6}
            elif int(info["apply_time"]) < cutoff:
                report = {"result": "skipped", "reason": "早于正式同步起点"}
            else:
                evaluating = info.get("sp_status") == 2
                report = process(info, number, path, sales, args.write and not held,
                                 datetime.now(SYDNEY).date())
                if held and report["result"] == "ready":
                    report.update(result="occupancy_manual", reason="房态已可用，等待人工确认录入")
        except UnmatchedHome as issue:
            report = issue.report("occupancy_manual" if held else "review")
            if not held and args.write and args.unmatched_home_alert and info.get("sp_status") == 2:
                report["alert"] = notify_unmatched_home(db, access, info, number, issue, now)
        except OccupancyConflict as conflict:
            report = conflict.report("occupancy_manual" if held else "review")
            if args.write and args.occupancy_alert and info.get("sp_status") == 2:
                delivery = notify_occupancy_conflict(db, access, info, number, conflict, now)
                report.update(result="occupancy_manual", alert=delivery)
        except (Review, *FORMAT_ERRORS, sqlite3.Error) as error:
            if evaluating and not isinstance(error, sqlite3.Error):
                reason = approval_data_problem(error, info)
                report = {"result": "review", "reason": reason}
                if args.write and args.approval_data_alert:
                    report["alert"] = notify_approval_data(db, access, info, number, reason, now)
            else:
                report = {"result": "review", "reason": str(error) if isinstance(error, Review)
                          else "审批字段格式异常或订单库不可用"}
        result = report["result"]
        retry = 60 if result == "waiting" else 300 if result in ("review", "ready", "withdrawn", "occupancy_manual") else 0
        with db:
            if result == "review" or (result == "occupancy_manual" and result != old_result):
                db.execute("INSERT INTO failure_log VALUES (?,?,?)", (now, number, report["reason"]))
            db.execute("""
                UPDATE approvals SET result=?, attempts=attempts+1, retry_at=?,
                    updated_at=?, reason=?, order_id=? WHERE number=?
            """, (result, now + retry, now, report.get("reason", ""), report.get("order_id", ""), number))
        if result != old_result or result == "review":
            emit(approval=number, **report)
    cancellation_checks = poll_cancellations(db, access, path, now, args.write) if args.cancel else 0
    errors = db.execute("SELECT COUNT(*) FROM sync_errors").fetchone()[0]
    emit(result="scan_finished", checked=len(due), cancellation_checks=cancellation_checks,
         discovery_errors=errors)
    return int(bool(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--preview")
    mode.add_argument("--preview-cancellation")
    args = parser.parse_args()
    sales = object_env("SHORT_STAY_APPROVAL_SALES")
    path = Path(os.environ.get("SHORT_STAY_APPROVAL_DB") or BUSINESS).resolve()
    if args.preview_cancellation:
        number = args.preview_cancellation
        if not re.fullmatch(r"[0-9]{12}", number):
            raise Review("请输入 12 位审批编号")
        report = sync_cancellation(detail(token(), number), number, path, None,
                                   datetime.now(SYDNEY).date(), False)
        emit(approval=number, **report)
        return 0
    if args.preview:
        if not re.fullmatch(r"[0-9]{12}", args.preview):
            raise Review("请输入 12 位审批编号")
        try:
            report = process(detail(token(), args.preview), args.preview, path, sales,
                             False, datetime.now(SYDNEY).date())
        except OccupancyConflict as conflict:
            report = conflict.report("occupancy_preview")
        except UnmatchedHome as issue:
            report = issue.report("unmatched_home_preview")
        emit(approval=args.preview, **report)
        return 0
    if args.probe:
        with sqlite3.connect(":memory:") as db:
            init(db)
            return run(db, args, 0, path, sales)
    cutoff = datetime.fromisoformat(os.environ.get("SHORT_STAY_APPROVAL_SINCE", ""))
    if cutoff.tzinfo is None:
        raise Review("正式同步起点必须包含时区")
    args.write = os.environ.get("SHORT_STAY_APPROVAL_WRITE") == "1"
    args.cancel = os.environ.get("SHORT_STAY_APPROVAL_CANCEL") == "1"
    args.occupancy_alert = os.environ.get("SHORT_STAY_APPROVAL_CONFLICT_ALERT") == "1"
    args.unmatched_home_alert = os.environ.get("SHORT_STAY_APPROVAL_UNMATCHED_HOME_ALERT") == "1"
    args.approval_data_alert = os.environ.get("SHORT_STAY_APPROVAL_DATA_ALERT", "1" if args.unmatched_home_alert else "0") == "1"
    cancel_alert = args.cancel and os.environ.get("SHORT_STAY_APPROVAL_CANCEL_ALERT") == "1"
    if args.write and (cancel_alert or args.occupancy_alert or args.unmatched_home_alert or args.approval_data_alert):
        if not re.fullmatch(r"[1-9][0-9]*", os.environ.get("SHORT_STAY_APPROVAL_ALERT_AGENT_ID", "").strip()):
            raise Review("审批提醒未配置有效 AgentId")
        if args.occupancy_alert:
            occupancy_members()
    if args.write and not os.environ.get("SHORT_STAY_APPROVAL_DB"):
        raise Review("开启写入时必须明确配置订单数据库路径")
    tracker = Path(os.environ["SHORT_STAY_APPROVAL_TRACKER"]).resolve()
    if tracker == path or (tracker.exists() and tracker.samefile(path)):
        raise Review("同步记录库必须与订单库分开")
    read_state(path)
    os.umask(0o077)
    with sqlite3.connect(tracker) as db:
        init(db)
        return run(db, args, int(cutoff.timestamp()), path, sales)


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (Review, *FORMAT_ERRORS, sqlite3.Error) as error:
        emit(result="error", reason=str(error) if isinstance(error, Review)
             else "配置、审批字段或数据库异常")
        raise SystemExit(1) from None
