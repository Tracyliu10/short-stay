"""Read an approved Leasing Report and optionally create one pilot order."""

import argparse
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import os
from pathlib import Path
import re
import sqlite3
import unicodedata
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from portal_store import exchange

BEIJING = ZoneInfo("Asia/Shanghai")
SYDNEY = ZoneInfo("Australia/Sydney")
ORDINARY = "3WLunbefMNYXvymRaGethoEqibKjhqbpDktnC7Ah"
CHANNEL = "3WN6BJcJg8kYzJSLpcQP1UN7VQLq4Bbyo2Txtgfz"
HISTORICAL_CHANNEL = "202612290068"
FIELDS = {
    ORDINARY: {
        "lease": ("Selector-1757462322908", "option-1757462322909"),
        "rent": "Number-1757482809071", "cleaning": "Number-1757487153477",
        "days": "Number-1757482596173", "people": "Selector-1764121691230",
        "notes": "Textarea-1757486760666", "suburb": "Text-1784169337523",
    },
    CHANNEL: {
        "lease": ("Selector-1757489953069", "option-1757489953070"),
        "rent": "Number-1757490111326", "cleaning": "Number-1757490585549",
        "days": "Number-1757490101215", "people": "Selector-1764139894941",
        "notes": "Textarea-1757490350651", "suburb": "Text-1784179405115",
    },
}
DB = Path(__file__).resolve().parent / ".test-data" / "portal.sqlite3"


class Review(Exception):
    """An approval cannot be safely applied."""


def api(path, query, body=None):
    url = "https://qyapi.weixin.qq.com/cgi-bin/" + path + "?" + urlencode(query)
    payload = None if body is None else json.dumps(body).encode()
    request = Request(url, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=20) as response:
            result = json.load(response)
    except HTTPError as error:
        raise Review(f"{path} HTTP {error.code}") from None
    except (OSError, ValueError):
        raise Review(f"{path} 连接失败或响应无效") from None
    code = result.get("errcode")
    if code != 0:
        raise Review(f"{path} 错误码 {code}")
    return result


def fetch(number):
    corp = os.environ.get("SHORT_STAY_APPROVAL_CORP_ID", "").strip()
    secret = os.environ.get("SHORT_STAY_APPROVAL_SECRET", "").strip()
    if not corp or not secret:
        raise Review("缺少审批应用 CorpID 或 Secret")
    auth = api("gettoken", {"corpid": corp, "corpsecret": secret})
    return api("oa/getapprovaldetail", {"access_token": auth["access_token"]},
               {"sp_no": number})["info"]


def read_state(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        row = db.execute("SELECT revision, content FROM portal_state WHERE id=1").fetchone()
    if row is None:
        raise Review("订单库未初始化")
    return row[0], json.loads(row[1])


def words(value):
    return " ".join(re.findall(r"[\w]+", unicodedata.normalize("NFKC", value).casefold()))


def address_key(address, suburb=""):
    key = words(address.replace("_", " "))
    key = re.sub(r"^unit ", "", key)
    key = re.sub(r"\bstreet\b", "st", key)
    key = re.sub(r"\bavenue\b", "ave", key)
    region = words(suburb)
    if region and key.endswith(" " + region):
        key = key[:-len(region) - 1]
    return key


def names(value):
    return sorted(words(name) for name in re.split(r"[,，;；]", value) if words(name))


def selection(value):
    return value.get("selector", {}).get("options", [])


def money(value, label):
    try:
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0 or amount != amount.quantize(Decimal("0.01")):
            raise InvalidOperation
    except InvalidOperation:
        raise Review(f"{label}不是有效金额") from None
    return amount


def calendar_day(value):
    return datetime.fromtimestamp(int(value), BEIJING).date()


def cancelled(order):
    return "取消" in order.get("status", "")


def plan(info, number, state, sales, today):
    if str(info.get("sp_no")) != number:
        raise Review("接口返回的审批编号不符")
    template = info.get("template_id")
    if template not in FIELDS:
        raise Review("模板不在试点范围")
    if info.get("sp_status") != 2:
        return {"result": "waiting", "status": info.get("sp_status")}, None

    fields = FIELDS[template]
    values = {item["id"]: item.get("value") or {}
              for item in info["apply_data"]["contents"] if "id" in item}
    for field, option in (
        ("Selector-1706255181932", "option-1731396749124"), fields["lease"],
    ):
        if {item.get("key") for item in selection(values.get(field, {}))} != {option}:
            return {"result": "skipped", "reason": "仅接受房源短租选项"}, None

    address = values["Text-1718350600674"]["text"].strip()
    suburb = values[fields["suburb"]]["text"].strip()
    if not address or not suburb:
        raise Review("房源地址或区域为空")
    candidates = [
        home for home in state["homes"]
        if words(home.get("region", "")) == words(suburb)
        and address_key(home.get("address", ""), suburb) == address_key(address, suburb)
    ]
    if len(candidates) != 1:
        raise Review(f"房源匹配数 {len(candidates)}，待人工核对")
    home = candidates[0]
    start = calendar_day(values["Date-1706255891358"]["date"]["s_timestamp"])
    end = calendar_day(values["Date-1717141617787"]["date"]["s_timestamp"])
    tenant = values["Text-1708046979491"]["text"].strip()
    if not tenant or start >= end or (end - start).days > 84:
        raise Review("租客或短租起止日期无效")

    existing = state["orders"]
    order_id = "wecom-approval-" + number
    summary = {"template_id": template, "home": home["address"],
               "checkin": start.isoformat(), "checkout": end.isoformat()}
    for order in existing:
        if order["id"] == order_id or order.get("wecomApprovalNo") == number:
            return {**summary, "result": "already_synced", "order_id": order["id"]}, None
    same_dates = [
        order for order in existing
        if order.get("checkin") == start.isoformat() and order.get("checkout") == end.isoformat()
    ]
    same_tenant = [order for order in same_dates if names(order.get("tenant") or "") == names(tenant)]
    duplicates = [order for order in same_tenant if order.get("property") == home["id"]]
    if len(duplicates) == 1 and template == ORDINARY:
        return {**summary, "result": "already_exists", "order_id": duplicates[0]["id"]}, None
    if same_tenant and len(duplicates) != 1:
        raise Review("发现同租客同租期候选订单，请人工核对")

    for order in existing:
        if cancelled(order) or order in duplicates:
            continue
        moved = (order.get("relocationAddress") or "").strip()
        involved = order.get("property") == home["id"] or moved == home["id"] or (
            moved and address_key(moved, suburb) == address_key(home["address"], suburb)
        )
        if involved and order.get("checkin", "") < end.isoformat() and start.isoformat() < order.get("checkout", ""):
            raise Review("房源已有重叠订单，请人工核对")

    rent = money(values[fields["rent"]].get("new_number"), "总租金")
    cleaning = money(values[fields["cleaning"]].get("new_number"), "清洁费")
    days = int(values[fields["days"]]["new_number"])
    if rent <= 0 or days not in {(end - start).days, (end - start).days + 1}:
        raise Review("总租金或计费天数与租期不符")
    people_options = selection(values[fields["people"]])
    labels = {label.get("text", "").strip() for option in people_options for label in option.get("value", [])}
    counts = {match[1] for label in labels
              if (match := re.fullmatch(r"([1-9][0-9]*)(?:\s*(?:人|guests?))?", label, re.I))}
    if len(counts) != 1:
        raise Review("入住人数无法唯一识别")
    summary.update(total=str(rent + cleaning), cleaning=str(cleaning),
                   billing_days=days, guests=next(iter(counts)))
    if template == CHANNEL:
        summary["rent"] = str(rent)
        summary["bond_review"] = "请核对审批押金与特批备注"
        if duplicates:
            return {**summary, "result": "already_exists", "order_id": duplicates[0]["id"]}, None
        return {**summary, "result": "channel_preview"}, None

    weekly = money(values.get("Number-1710312474261", {}).get("new_number"), "周租金")
    calculated_rent = (weekly * ((end - start).days + 1) / 7).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if weekly <= 0 or calculated_rent != rent:
        raise Review("审批总租金与后台按周租金和首尾计费日计算的总租金不一致")
    summary["weekly_rent"] = str(weekly)
    members = values["Contact-1722477498552"].get("members", [])
    seller = sales.get(members[0].get("userid")) if len(members) == 1 else None
    if not seller:
        raise Review("审批销售缺少企微 UserID 到后台销售名称的映射")
    if start < today:
        raise Review("入住日已过，试点不补建历史订单")
    if (home.get("listingType") != "直租房源" or home.get("listingStatus") == "下架"
            or not all(home.get(key) for key in ("team", "operator", "adminName"))):
        raise Review("试点仅支持已配置 Team、CM 和 Admin 的在架直租房源")
    note = values.get(fields["notes"], {}).get("text", "").strip()
    order = {
        "id": order_id, "wecomApprovalNo": number, "property": home["id"],
        "platform": "直销", "account": "", "status": "待入住",
        "checkin": start.isoformat(), "checkout": end.isoformat(),
        "booked_at": calendar_day(info["apply_time"]).isoformat(), "bookingType": "",
        "tenant": tenant, "phone": values.get("Text-1718350892475", {}).get("text", "").strip(),
        "guestCount": summary["guests"], "total": summary["total"], "cleaning": summary["cleaning"],
        "weeklyRent": summary["weekly_rent"],
        "salesName": seller, "team": home["team"], "operator": home["operator"],
        "adminName": home["adminName"], "listingType": home["listingType"],
        "relocationAddress": "", "relocationDate": "", "notes": note,
    }
    return {**summary, "result": "ready", "sales": seller}, order


def process(info, number, path, sales, write, today):
    # Revision-checked writes reuse the portal's validation and audit path.
    for _ in range(3):
        revision, state = read_state(path)
        report, order = plan(info, number, state, sales, today)
        if not write or order is None:
            return report
        if info["template_id"] != ORDINARY or number == HISTORICAL_CHANNEL:
            raise Review("仅普通 Leasing Report 可写入")
        home = next(home for home in state["homes"] if home["id"] == order["property"])
        if home.get("能源") == "待确认" and not any(
            item.get("property") == home["id"] and not cancelled(item) for item in state["orders"]
        ):
            home["能源"] = "待开通"
        state["orders"].append(order)
        try:
            status, _ = exchange(path, "admin", {"revision": revision, "data": state},
                                 actor={"username": "wecom-approval-pilot", "name": "企微审批试点"})
        except ValueError as error:
            raise Review("后台订单校验未通过") from error
        if status == 200:
            return {**report, "result": "created", "order_id": order["id"]}
        if status != 409:
            raise Review(f"后台订单保存失败，状态 {status}")
    raise Review("订单库并发更新，留待下次重试")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview", metavar="APPROVAL")
    parser.add_argument("--run-pilot", action="store_true")
    args = parser.parse_args()
    if bool(args.preview) == args.run_pilot:
        parser.error("请选择 --preview 或 --run-pilot")
    allowed = os.environ.get("SHORT_STAY_APPROVAL_PILOT_NO", "").strip()
    write = args.run_pilot and os.environ.get("SHORT_STAY_APPROVAL_WRITE") == "1"
    number = args.preview or allowed
    if not number and args.run_pilot:
        print("未配置试点审批编号")
        return 0
    if not re.fullmatch(r"[0-9]{12}", number):
        parser.error("请输入 12 位企微审批编号")
    try:
        sales = json.loads(os.environ.get("SHORT_STAY_APPROVAL_SALES", "{}"))
        if not isinstance(sales, dict) or not all(isinstance(v, str) and v.strip() for v in sales.values()):
            raise Review("销售映射格式无效")
        info = fetch(number)
        if write and (number == HISTORICAL_CHANNEL or info.get("template_id") != ORDINARY):
            raise Review("写入仅限指定的普通 Leasing Report 审批")
        path = Path(os.environ.get("SHORT_STAY_APPROVAL_DB") or DB)
        result = process(info, number, path, sales, write, datetime.now(SYDNEY).date())
        print(json.dumps({"approval": number, **result}, ensure_ascii=False))
    except Review as error:
        print(json.dumps({"approval": number, "result": "review", "reason": str(error)}, ensure_ascii=False))
        return 1
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError, sqlite3.Error):
        print(json.dumps({"approval": number, "result": "review",
                          "reason": "审批字段缺失、数据格式异常或订单库不可用"}, ensure_ascii=False))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
