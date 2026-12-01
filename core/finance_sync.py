# -*- coding: utf-8 -*-
"""财务数据抓取：从赛狐「结算中心」拉亚马逊结算数据，落到 finance_* 表。

容错原则
--------
- **一店一事务**：单店超时 / 报错只记 ``finance_sync_log``，绝不阻塞其它店铺。
- **幂等**：重复同步只覆盖自动字段，手动录的成本一个字都不会动
  （保证在 ``core/finance.upsert_summary`` 的 SQL 里）。
- **可降级**：``FINANCE_MOCK=1`` 时用假数据跑通全流程，不碰赛狐。
"""

from __future__ import annotations

import datetime
import os
import time
import uuid
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import database as db
from core import finance
from core import sellfox_client as sf

#: 赛狐亚马逊财务网关（实测可用）
SF_BASE = "https://www.sellfox.com/api/gw/sellfox/sellfox-fin-amazon/sellfox/"

_PAGE_SIZE = 100
_MAX_PAGES = 40
#: 结算明细一个周期能上千行，单独给个上限
_DETAIL_MAX_PAGES = 30

#: 抓订单反查下单日期时，往前多看几天（结算滞后）
_ORDER_LOOKBACK_DAYS = 120
_ORDER_LOOKAHEAD_DAYS = 7


def _today() -> datetime.date:
    return datetime.date.today()


def _iso(day: datetime.date) -> str:
    return day.isoformat()


def _shift(day: str, days: int) -> str:
    d = datetime.date.fromisoformat(day)
    return _iso(d + datetime.timedelta(days=days))


def _day(value: Any) -> str:
    """把赛狐的时间串统一成 ``YYYY-MM-DD``。

    赛狐返回的是 ``2026/10/01 09:06:33``（斜杠），而库里和前端都用 ISO 横杠，
    直接 ``[:10]`` 会得到 ``2026/10/01``，跟 ``2026-10-01`` 永远比不相等
    —— 这是「同步明明有数据却报没数据」的根因，别改回去。
    """
    text = str(value or "").strip().replace("/", "-")
    return text[:10] if len(text) >= 10 else ""


def is_mock() -> bool:
    return os.environ.get("FINANCE_MOCK", "").strip() in ("1", "true", "yes")


# ---------------------------------------------------------------------------
# 赛狐接口
# ---------------------------------------------------------------------------
def _group_body(start: str, end: str, shop_ids: List[str], page: int) -> Dict[str, Any]:
    """结算汇总请求体。字段一个都不能少，少一个赛狐返回 ``code=-1``。"""
    return {
        "shopIds": shop_ids or [],
        "marketplaceIds": [],
        "currency": "",
        "status": "",
        "accountTypes": [],
        "timeType": "settlementStartTime",
        "startTime": start,
        "endTime": end,
        "fundTransferStatus": [],
        "arrivalStatus": [],
        "processingStatus": "",
        "searchContents": [],
        "searchType": "settlementIds",
        "searchMode": "exact",
        "negative": False,
        "orderBy": None,
        "desc": True,
        "pageNo": page,
        "pageSize": _PAGE_SIZE,
        "isSite": False,
    }


def fetch_settlement_groups(shop_id: str, start: str, end: str) -> List[Dict[str, Any]]:
    """拉某店铺在 [start, end] 内**开始**的结算周期（一行一个结算）。

    ``shop_id`` 传空串 = 当前账号能访问的全部店铺（下拉选项用）。
    """
    rows: List[Dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        body = _group_body(start, end, [shop_id] if shop_id else [], page)
        resp = sf.post_json("settlementSummary/selectGroupPage", body,
                            base=SF_BASE, timeout=120)
        data = resp.get("data") or {}
        page_rows = data.get("rows") or []
        if not page_rows:
            break
        rows.extend(page_rows)
        total = int(data.get("totalSize") or 0)
        if total and len(rows) >= total:
            break
        if len(page_rows) < _PAGE_SIZE:
            break
        time.sleep(0.2)
    return rows


def fetch_available_periods(start: str, end: str) -> List[Dict[str, Any]]:
    """当前账号在 [start, end] 内**可选**的结算周期（去重后的起止日）。

    下拉框不能只列库里已有的周期 —— 第一次用的时候库是空的，会变成
    「没有周期可选 → 无法同步 → 永远没有周期」的死循环。
    """
    rows = fetch_settlement_groups("", start, end)
    buckets: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        s = _day(r.get("groupStartStr"))
        e = _day(r.get("groupEndStr"))
        if not s or not e:
            continue  # 还没结算完的周期（end 为空）不给选
        key = finance.settlement_period_key(s, e)
        b = buckets.setdefault(key, {"period_key": key, "start": s, "end": e,
                                     "shops": 0, "settlement_ids": []})
        b["shops"] += 1
        sid = str(r.get("settlementId") or "")
        if sid and sid not in b["settlement_ids"]:
            b["settlement_ids"].append(sid)
    out = list(buckets.values())
    for b in out:
        b["label"] = f"{b['start']} ~ {b['end']}"
        b["settlement_id"] = " / ".join(b["settlement_ids"][:3])
        b.pop("settlement_ids", None)
    return sorted(out, key=lambda x: x["start"], reverse=True)


def fetch_settlement_details(shop_id: str, start: str, end: str,
                             settlement_ids: Optional[Iterable[str]] = None
                             ) -> List[Dict[str, Any]]:
    """拉结算明细（逐笔费用，带 orderId）。"""
    ids = [str(x) for x in (settlement_ids or []) if str(x).strip()]
    rows: List[Dict[str, Any]] = []
    for page in range(1, _DETAIL_MAX_PAGES + 1):
        body = {
            "orderBy": None, "desc": True,
            "shopIds": [shop_id], "marketplaceIds": [],
            "currency": "", "status": "", "accountTypes": [],
            "endTime": end, "startTime": start,
            "amountTypes": [], "fulfillmentId": "", "transactionTypes": [],
            "searchContents": ids, "searchType": "settlementIds",
            "searchMode": "exact",
            "pageNo": page, "pageSize": 200, "isSite": False,
        }
        resp = sf.post_json("settlementDetail/selectSettlementDetailPage", body,
                            base=SF_BASE, timeout=120)
        data = resp.get("data") or {}
        page_rows = data.get("rows") or []
        if not page_rows:
            break
        rows.extend(page_rows)
        total = int(data.get("totalSize") or 0)
        if total and len(rows) >= total:
            break
        if len(page_rows) < 200:
            break
        time.sleep(0.2)
    return rows


# ---------------------------------------------------------------------------
# 卖货日期：结算周期 → 下单日期
# ---------------------------------------------------------------------------
def fetch_order_dates(shop_id: str, start: str, end: str) -> Dict[str, str]:
    """``{订单号: 下单日期}``，用于反查「这批结算对应哪几天卖出去的货」。

    订单接口的批量检索字段是 **``searchContent``（单数）**，传数组会被忽略并
    返回一批无关订单，所以这里按区间拉全量再本地匹配。
    """
    from core import product_sales as ps

    try:
        orders = ps.fetch_shop_orders(shop_id, start, end)
    except Exception:  # noqa: BLE001 - 拿不到就退化成「卖货日期未知」
        return {}
    out: Dict[str, str] = {}
    for o in orders:
        oid = str(o.get("amazonOrderId") or o.get("orderId") or "").strip()
        if not oid:
            continue
        day = str(o.get("purchaseDate") or o.get("orderDate") or "")[:10]
        if day:
            out[oid] = day
    return out


def _sale_dates(order_ids: Iterable[str], shop_id: str, start: str, end: str
                ) -> Dict[str, Any]:
    """给定订单号集合，算出下单日期区间与命中率。"""
    ids = [x for x in dict.fromkeys(order_ids) if x]
    if not ids:
        return {"sale_date_start": None, "sale_date_end": None,
                "sale_order_count": 0, "sale_order_matched": 0}
    mapping = fetch_order_dates(
        shop_id, _shift(start, -_ORDER_LOOKBACK_DAYS),
        _shift(end, _ORDER_LOOKAHEAD_DAYS),
    )
    hits = sorted(mapping[i] for i in ids if i in mapping)
    return {
        "sale_date_start": hits[0] if hits else None,
        "sale_date_end": hits[-1] if hits else None,
        "sale_order_count": len(ids),
        "sale_order_matched": len(hits),
    }


# ---------------------------------------------------------------------------
# 明细分类
# ---------------------------------------------------------------------------
def classify_detail(amount_type: str, description: str) -> Tuple[str, str]:
    """把赛狐的「费用类型 / 费用描述」归成 ``(item_code, group_name)``。

    各站点行项目不一样，这里只做粗分类，够算利润和税基就行；
    原始行全部留在 ``finance_period_detail`` 里，以后要细分不用重新抓。
    """
    a = (amount_type or "").strip()
    d = (description or "").strip()
    low = f"{a} {d}".lower()

    if "tax" in low or "税" in d:
        return f"TAX:{a}:{d}" if d else f"TAX:{a}", "税金"
    if "advertis" in low or "广告" in d:
        return f"AD:{a}:{d}" if d else f"AD:{a}", "广告费"
    if "commission" in low or "佣金" in d:
        return f"COMMISSION:{a}:{d}" if d else f"COMMISSION:{a}", "平台佣金"
    if a.lower() in ("itemprice", "itemfees", "points", "promotion"):
        return f"{a}:{d}" if d else a, "收入"
    return f"{a}:{d}" if d else (a or "OTHER"), "其它支出"


def aggregate_details(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """明细汇总成：分类小计 + 佣金 / 广告费 / 税 + 明细行清单。"""
    buckets: Dict[str, Dict[str, Any]] = {}
    commission = ad = tax = 0.0
    order_ids: List[str] = []

    for r in rows:
        amount = float(r.get("amount") or 0)
        code, group = classify_detail(r.get("amountType") or r.get("amount_type"),
                                      r.get("amountDescription")
                                      or r.get("amount_description"))
        b = buckets.setdefault(code, {"item_code": code, "item_name": "",
                                      "group_name": group, "amount": 0.0,
                                      "order_count": 0})
        b["item_name"] = r.get("amountDescription") or b["item_name"] or code
        b["amount"] += amount
        b["order_count"] += 1

        if group == "平台佣金":
            commission += amount
        elif group == "广告费":
            ad += amount
        elif group == "税金":
            tax += amount
        oid = str(r.get("orderId") or "").strip()
        if oid:
            order_ids.append(oid)

    return {
        "items": list(buckets.values()),
        "selling_fees": abs(commission),
        "ad_spend": abs(ad),
        "tax_amount": tax,
        "order_ids": order_ids,
    }


# ---------------------------------------------------------------------------
# 单店铺抓取
# ---------------------------------------------------------------------------
def _row_values(group_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """把一个店铺的 N 条结算记录合并成一行的自动字段。"""
    def _s(key: str) -> float:
        return sum(float(r.get(key) or 0) for r in group_rows)

    starts = [_day(r.get("groupStartStr")) for r in group_rows
              if r.get("groupStartStr")]
    ends = [_day(r.get("groupEndStr")) for r in group_rows
            if r.get("groupEndStr")]
    income = _s("accountIncome")
    refund = _s("accountRefund")
    expense = _s("accountExpenditure")
    return {
        "period_start": min(starts) if starts else None,
        "period_end": max(ends) if ends else None,
        "settlement_id": ",".join(
            str(r.get("settlementId")) for r in group_rows
            if r.get("settlementId")
        )[:500],
        "currency": group_rows[0].get("currency") or "JPY",
        "marketplace": group_rows[0].get("marketplaceName") or "",
        "gross_sales": round(income, 2),
        "refunds": round(refund, 2),
        "expense_total": round(abs(expense), 2),
        "net_proceeds": round(_s("accountNetIncome"), 2),
        "transfer_amount": round(_s("transferAmount"), 2),
        "beginning_balance": round(_s("beginningBalance"), 2),
    }


def sync_shop_period(shop: Dict[str, Any], period_type: str, period_key: str
                     ) -> Dict[str, Any]:
    """同步一个店铺的一个核算周期。返回结果字典（不抛异常）。"""
    shop_id = str(shop.get("shop_id") or "")
    shop_name = shop.get("alias") or shop.get("shop_name") or shop_id
    started = time.time()

    if period_type == finance.PERIOD_MONTH:
        month = period_key
        # 结算周期跨月，往前多看 45 天才不会漏掉「上月下单、本月结算」
        start = _shift(f"{month}-01", -45)
        end = finance._month_end(month)
    else:
        start, end = finance.parse_settlement_key(period_key)
        if not start:
            return {"ok": False, "error": f"结算周期格式不对：{period_key}"}

    if is_mock():
        return _mock_sync(shop, period_type, period_key, started)

    try:
        groups = fetch_settlement_groups(shop_id, start, end)
    except Exception as exc:  # noqa: BLE001 - 单店失败不阻塞
        msg = str(exc)[:300]
        finance.mark_failed(shop_id, period_type, period_key, msg, shop_name)
        _log(shop, period_type, period_key, "failed", msg, started)
        return {"ok": False, "error": msg}

    # 只保留落在目标周期里的结算记录
    if period_type == finance.PERIOD_MONTH:
        picked = [g for g in groups
                  if finance.month_of(_day(g.get("groupEndStr"))) == period_key]
    else:
        picked = [g for g in groups
                  if _day(g.get("groupStartStr")) == start
                  and _day(g.get("groupEndStr")) == end]

    if not picked:
        # 分清「这家店压根没数据」和「这家店的结算周期不是这一段」——
        # 后者不是错误（每家店的结算日不一样），标成红色失败会让人以为坏了。
        if groups:
            msg = (f"该店铺的结算周期不是这一段（区间内有 {len(groups)} 个周期），"
                   f"请选它自己的周期")
            finance.mark_status(shop_id, period_type, period_key, "skipped",
                                msg, shop_name)
            _log(shop, period_type, period_key, "skipped", msg, started)
            return {"ok": False, "skipped": True, "error": msg}
        msg = "赛狐没有该周期的结算数据（可能还没结算，或该店铺不在当前账号下）"
        finance.mark_status(shop_id, period_type, period_key, "no_data",
                            msg, shop_name)
        _log(shop, period_type, period_key, "no_data", msg, started)
        return {"ok": False, "no_data": True, "error": msg}

    values = _row_values(picked)

    # 明细：用于拆出佣金 / 广告费 / 税，以及反查卖货日期。
    # 按**已选中的结算 ID** 拉，而不是按月份过滤 —— 一个结算周期的明细可能
    # 记在相邻月份，按月份筛会把同一笔结算的明细切掉一半，佣金和广告费就偏小。
    detail_rows: List[Dict[str, Any]] = []
    picked_ids = [str(g.get("settlementId")) for g in picked if g.get("settlementId")]
    try:
        detail_rows = fetch_settlement_details(shop_id, start, end,
                                               settlement_ids=picked_ids)
    except Exception:  # noqa: BLE001 - 明细失败不影响主数据
        detail_rows = []

    if detail_rows:
        agg = aggregate_details(detail_rows)
        values["selling_fees"] = round(agg["selling_fees"], 2)
        values["ad_spend"] = round(agg["ad_spend"], 2)
        values["tax_amount"] = round(agg["tax_amount"], 2)
        rest = values["expense_total"] - values["selling_fees"] - values["ad_spend"]
        values["other_fees"] = round(max(rest, 0.0), 2)
        finance.replace_details(shop_id, period_type, period_key, agg["items"])
        values.update(_sale_dates(agg["order_ids"], shop_id, start, end))
    else:
        values.setdefault("selling_fees", 0)
        values["other_fees"] = values["expense_total"]
        values.update({"sale_date_start": None, "sale_date_end": None,
                       "sale_order_count": 0, "sale_order_matched": 0})

    finance.upsert_summary(shop_id, period_type, period_key, values,
                           shop_name=shop_name,
                           account_id=str(shop.get("account_id") or ""),
                           status="ok", raw=picked[:5])
    _log(shop, period_type, period_key, "ok", "", started)
    return {"ok": True, "settlements": len(picked), "details": len(detail_rows)}


def _log(shop: Dict[str, Any], period_type: str, period_key: str,
         status: str, message: str, started: float, batch_id: str = "") -> None:
    conn = db.get_conn()
    ts = finance.now()
    conn.execute(
        """
        INSERT INTO finance_sync_log
            (batch_id, shop_id, shop_name, period_type, period_key, status,
             message, started_at, finished_at, elapsed_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (batch_id, str(shop.get("shop_id") or ""),
         shop.get("alias") or shop.get("shop_name") or "", period_type, period_key,
         status, message[:500], ts, ts, int((time.time() - started) * 1000)),
    )
    conn.commit()


# ---------------------------------------------------------------------------
# 批量同步
# ---------------------------------------------------------------------------
def sync_period(period_type: str, period_key: str,
                shop_ids: Optional[Iterable[str]] = None,
                batch_id: str = "") -> Dict[str, Any]:
    """批量同步：逐店铺串行，单个失败只记录不中断。"""
    shops = db.list_shops()
    wanted = {str(x) for x in (shop_ids or []) if str(x).strip()}
    if wanted:
        shops = [s for s in shops if str(s.get("shop_id")) in wanted]

    batch = batch_id or uuid.uuid4().hex[:12]
    results = []
    for shop in shops:
        r = sync_shop_period(shop, period_type, period_key)
        results.append({
            "shop_id": str(shop.get("shop_id") or ""),
            "shop_name": shop.get("alias") or shop.get("shop_name") or "",
            **r,
        })
        time.sleep(0.3)  # 赛狐对并发敏感，串行 + 间隔

    ok = sum(1 for r in results if r.get("ok"))
    skipped = sum(1 for r in results if r.get("skipped"))
    no_data = sum(1 for r in results if r.get("no_data"))
    return {
        "batch_id": batch,
        "period_type": period_type,
        "period_key": period_key,
        "total": len(results),
        "ok": ok,
        # 只有真报错才算 failed；「周期对不上」和「没数据」单独计数
        "failed": len(results) - ok - skipped - no_data,
        "skipped": skipped,
        "no_data": no_data,
        "results": results,
    }


def latest_batch_status(batch_id: str) -> Dict[str, Any]:
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT * FROM finance_sync_log WHERE batch_id=? ORDER BY id",
        (batch_id,),
    ).fetchall()
    return {"batch_id": batch_id, "items": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Mock：不连赛狐也能跑通全流程
# ---------------------------------------------------------------------------
def _mock_sync(shop: Dict[str, Any], period_type: str, period_key: str,
               started: float) -> Dict[str, Any]:
    shop_id = str(shop.get("shop_id") or "")
    shop_name = shop.get("alias") or shop.get("shop_name") or shop_id
    seed = sum(ord(c) for c in shop_id) or 1
    income = 800000 + seed * 37 % 400000
    refund = -(2000 + seed % 9000)
    commission = -(income * 0.09)
    ad = -(income * 0.05)
    other = -(1200 + seed % 3000)
    expense = abs(commission + ad + other)
    # 净收入 = 销售额 + 退款(负) - 支出(正)
    net = income + refund - expense

    if period_type == finance.PERIOD_MONTH:
        start, end = f"{period_key}-01", finance._month_end(period_key)
    else:
        start, end = finance.parse_settlement_key(period_key)

    values = {
        "period_start": start, "period_end": end,
        "settlement_id": f"MOCK{seed}",
        "currency": "JPY", "marketplace": "日本",
        "gross_sales": float(income), "refunds": float(refund),
        "expense_total": round(float(expense), 2),
        "selling_fees": round(abs(commission), 2),
        "ad_spend": round(abs(ad), 2),
        "other_fees": round(abs(other), 2),
        "tax_amount": round(income * 0.1, 2),
        "net_proceeds": float(net),
        "transfer_amount": float(net),
        "beginning_balance": 0.0,
        "sale_date_start": start, "sale_date_end": end,
        "sale_order_count": 100, "sale_order_matched": 98,
    }
    finance.replace_details(shop_id, period_type, period_key, [
        {"item_code": "ItemPrice:Principal", "item_name": "Principal",
         "group_name": "收入", "amount": float(income), "order_count": 100},
        {"item_code": "ItemFees:Commission", "item_name": "Commission",
         "group_name": "平台佣金", "amount": round(commission, 2), "order_count": 100},
        {"item_code": "AD:ServiceFee:Cost of Advertising", "item_name": "Cost of Advertising",
         "group_name": "广告费", "amount": round(ad, 2), "order_count": 20},
    ])
    finance.upsert_summary(shop_id, period_type, period_key, values,
                           shop_name=shop_name,
                           account_id=str(shop.get("account_id") or ""),
                           status="ok", raw={"mock": True})
    _log(shop, period_type, period_key, "ok", "mock", started)
    return {"ok": True, "mock": True, "settlements": 1, "details": 3}
