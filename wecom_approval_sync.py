"""Discover WeCom approvals and create validated Short Stay orders."""
import argparse
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import sqlite3
import time

from wecom_approval_pilot import (
    BEIJING, SYDNEY, ORDINARY, CHANNEL, FIELDS, Review, api,
    address_key, calendar_day, cancelled, money, names, read_state, selection, words,
)
from portal_store import exchange

PLATFORM = "C4c4fgZTeTebuvURh42fWSckhQA2owAs7wBB49FmQ"
TEMPLATES = (PLATFORM, ORDINARY, CHANNEL)
ROOT = Path(__file__).resolve().parent
BUSINESS = ROOT / ".test-data" / "portal.sqlite3"
CENT = Decimal(".01")
FORMAT_ERRORS = (KeyError, TypeError, ValueError, AttributeError, OverflowError)
WINDOW = 7 * 86400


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


def listing_matches(home, address, suburb):
    return (words(home.get("region") or "") == words(suburb)
            and address_key(home.get("address") or "", suburb) == address_key(address, suburb))


def same_home(order, home):
    moved = (order.get("relocationAddress") or "").strip()
    return (order.get("property") == home["id"] or moved == home["id"]
            or bool(moved and address_key(moved, home.get("region") or "")
                    == address_key(home["address"], home.get("region") or "")))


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
    fields = {item["id"]: item.get("value") or {}
              for item in info["apply_data"]["contents"] if "id" in item}
    if template == PLATFORM:
        address = fields["Text-1748426903734"]["text"].strip()
        suburb = fields["Text-1748426982527"]["text"].strip()
        start_key, end_key = "Date-1748427029598", "Date-1748427040121"
        tenant_key, phone_key = "Text-1748427199778", "Text-1748427239094"
    else:
        schema = FIELDS[template]
        for field, option in (
            ("Selector-1706255181932", "option-1731396749124"), schema["lease"],
        ):
            options = {item.get("key") for item in selection(fields.get(field, {}))}
            if not options:
                raise Review("出租内容或租期选项缺失")
            if options != {option}:
                return {"result": "skipped", "reason": "出租内容或租期不属于房源短租"}, None
        address = fields["Text-1718350600674"]["text"].strip()
        suburb = fields[schema["suburb"]]["text"].strip()
        start_key, end_key = "Date-1706255891358", "Date-1717141617787"
        tenant_key, phone_key = "Text-1708046979491", "Text-1718350892475"
    if not address or not suburb:
        raise Review("审批地址或区域为空")
    matching = [home for home in state["homes"] if listing_matches(home, address, suburb)]
    if len(matching) != 1:
        raise Review(f"房源匹配数 {len(matching)}，请核对地址和区域")
    home = matching[0]
    start, end = (calendar_day(fields[key]["date"]["s_timestamp"]) for key in (start_key, end_key))
    tenant = fields[tenant_key]["text"].strip()
    if start >= end or not names(tenant):
        raise Review("租期或租客字段无效")
    checkin, checkout = start.isoformat(), end.isoformat()

    order_id = "wecom-approval-" + number
    report = {"template_id": template, "home": home["address"], "checkin": checkin, "checkout": checkout}
    existing = state["orders"]
    for order in existing:
        if order["id"] == order_id or order.get("wecomApprovalNo") == number:
            return {**report, "result": "already_synced", "order_id": order["id"]}, None
    exact_tenant_dates = [
        order for order in existing if order.get("checkin") == checkin and order.get("checkout") == checkout
        and names(order.get("tenant") or "") == names(tenant)
    ]
    duplicates = [order for order in exact_tenant_dates if same_home(order, home)]
    if len(duplicates) == 1 and len(exact_tenant_dates) == 1:
        return {**report, "result": "already_exists", "order_id": duplicates[0]["id"]}, None
    if exact_tenant_dates:
        raise Review("同租客同租期存在候选订单，请人工核对")
    if any(not cancelled(order) and same_home(order, home)
           and order.get("checkin", "") < checkout and checkin < order.get("checkout", "")
           for order in existing):
        raise Review("同房源存在重叠订单，请人工核对")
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
        WHERE result IN ('queued','waiting','review','ready') AND retry_at <= ?
        ORDER BY retry_at, number LIMIT 25
    """, (now,)).fetchall()
    for number, template, old_result in due:
        try:
            info = detail(access, number)
            if info.get("template_id") != template:
                raise Review("列表模板与详情模板不一致")
            if int(info["apply_time"]) < cutoff:
                report = {"result": "skipped", "reason": "早于正式同步起点"}
            else:
                report = process(info, number, path, sales, args.write,
                                 datetime.now(SYDNEY).date())
        except (Review, *FORMAT_ERRORS, sqlite3.Error) as error:
            report = {"result": "review", "reason": str(error) if isinstance(error, Review)
                      else "审批字段格式异常或订单库不可用"}
        result = report["result"]
        retry = 60 if result == "waiting" else 300 if result in ("review", "ready") else 0
        with db:
            if result == "review":
                db.execute("INSERT INTO failure_log VALUES (?,?,?)", (now, number, report["reason"]))
            db.execute("""
                UPDATE approvals SET result=?, attempts=attempts+1, retry_at=?,
                    updated_at=?, reason=?, order_id=? WHERE number=?
            """, (result, now + retry, now, report.get("reason", ""), report.get("order_id", ""), number))
        if result != old_result or result == "review":
            emit(approval=number, **report)
    errors = db.execute("SELECT COUNT(*) FROM sync_errors").fetchone()[0]
    emit(result="scan_finished", checked=len(due), discovery_errors=errors)
    return int(bool(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--sync", action="store_true")
    mode.add_argument("--probe", action="store_true")
    mode.add_argument("--preview")
    args = parser.parse_args()
    sales = object_env("SHORT_STAY_APPROVAL_SALES")
    path = Path(os.environ.get("SHORT_STAY_APPROVAL_DB") or BUSINESS).resolve()
    if args.preview:
        if not re.fullmatch(r"[0-9]{12}", args.preview):
            raise Review("请输入 12 位审批编号")
        report = process(detail(token(), args.preview), args.preview, path, sales,
                         False, datetime.now(SYDNEY).date())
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
