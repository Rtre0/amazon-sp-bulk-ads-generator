"""财务核算 v2.18：从赛狐拉「按自然月」和「按结算单」两套数据。

两个数据源是**分开的**，不再互相冒充：

* 月度利润 → ``finAmz/shopSummary/queryPage``，``startTime=202611``，返回
  ``bizDate`` 就是自然月，与 14 天结算周期无关。
* 结算对账 → ``settlementSummary/selectGroupPage``，一行一张结算单。

关键坑（都实测过）：

1. ``shopIds`` 传空数组时，赛狐返回的是「后台当前勾选的那组店铺」，不同时间
   调用会拿到**完全不同**的店。所以必须逐店显式传 ID。
2. 赛狐的 ``accountNetIncome`` 含期初余额，不能当「本期净收入」。
3. 日期串是 ``2026/11/12 18:06:33``（斜杠），必须统一成 ISO 横杠再入库。
"""

from __future__ import annotations

import time
from typing import Any, Dict, Iterable, List, Optional

from core import database as db
from core import finance_v2 as fin2
from core import sellfox_client as sf
from core.finance_sync import SF_BASE

#: 结算单分页大小
_PAGE_SIZE = 100
_MAX_PAGES = 20


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _day(value: Any) -> str:
    """``2026/11/12 18:06:33`` → ``2026-11-12``；空值返回空串。"""
    text = str(value or "").strip().replace("/", "-")
    return text[:10] if len(text) >= 10 else ""


def _num(*vals: Any) -> float:
    total = 0.0
    for v in vals:
        try:
            total += float(v or 0)
        except (TypeError, ValueError):
            continue
    return round(total, 2)


def _month_range(month: str) -> str:
    return str(month or "").replace("-", "")[:6]


# ---------------------------------------------------------------------------
# 月度利润：抓取 + 映射
# ---------------------------------------------------------------------------
def fetch_shop_month(shop_id: str, month: str) -> List[Dict[str, Any]]:
    """拉一店一个自然月的汇总。返回空列表 = 该店在当前账号下没有财务数据。"""
    ym = _month_range(month)
    body = {
        "marketplaceIds": [],
        "shopIds": [str(shop_id)] if shop_id else [],
        "currency": "",
        "checkStateList": [],
        "caliberType": "settlement",
        "startTime": ym,
        "endTime": ym,
        "pageSize": 50,
        "pageNo": 1,
        "orderBy": "",
        "desc": True,
    }
    resp = sf.post_json("finAmz/shopSummary/queryPage", body, base=SF_BASE, timeout=120)
    return (resp.get("data") or {}).get("rows") or []


def map_month_row(src: Dict[str, Any], shop: Dict[str, Any]) -> Dict[str, Any]:
    """把 shopSummary 的一行映射成月度表字段。

    **``other_fees`` 用净收入倒减，保证表格各列能加总到平台净收入**：

        销售额 + 退款 + 税费 + 佣金 + 广告费 + 其他杂费 = 平台净收入

    赛狐的 ``collection`` = ``incomeSumFee + expensesSumFee + taxSumFee``，其中
    ``incomeSumFee`` 里还埋着积分成本（``costOfPointsGranted``，负数）这类
    不单列的费用项。如果按「支出合计 − 佣金 − 广告费」算 ``other_fees``，
    积分成本就会凭空消失，列相加与净收入差一截（实测猛男科技差 10,489）。
    用净收入倒减后，任何没单列的费用项都自动落进「其他杂费」，永远对得上。
    """
    commission = _num(src.get("fbmCommission"), src.get("fbaCommission"),
                      src.get("commissionRefundSales"))
    ad_spend = _num(src.get("cpcCost"), src.get("cpcCostRefund"))
    gross_sales = _num(src.get("fbmSales"), src.get("fbaSales"))
    refunds = _num(src.get("fbmSalesRefund"), src.get("fbaSalesRefund"))
    sales_tax = _num(src.get("productTax"), src.get("productTaxRefund"))
    net_revenue = _num(src.get("collection"))

    if net_revenue:
        other_fees = round(
            net_revenue - gross_sales - refunds - sales_tax - commission - ad_spend, 2)
    else:
        # 净收入缺失时退回「支出合计 − 佣金 − 广告费」，至少不会算成 0
        other_fees = round(_num(src.get("expensesSumFee")) - commission - ad_spend, 2)

    return {
        "shop_name": shop.get("alias") or shop.get("shop_name") or src.get("shopName") or "",
        "currency": src.get("currency") or "JPY",
        "marketplace_id": src.get("marketplaceId") or shop.get("marketplace") or "",
        "marketplace": src.get("marketplaceName") or "",
        "gross_sales": gross_sales,
        "refunds": refunds,
        "sales_tax": sales_tax,
        "commission": commission,
        "ad_spend": ad_spend,
        "other_fees": other_fees,
        "shipping_credits": _num(src.get("shippingCredits")),
        "points_cost": _num(src.get("costOfPointsGranted"),
                            src.get("costOfPointsGrantedRefund")),
        "income_total": _num(src.get("incomeSumFee")),
        "expense_total": _num(src.get("expensesSumFee")),
        "tax_total": _num(src.get("taxSumFee")),
        "net_revenue": net_revenue,
        "transfer_total": _num(src.get("transferSumFee")),
        "check_state": src.get("checkState") or "",
        "sync_status": fin2.SYNC_OK,
        "sync_error": "",
        "raw_json": fin2._dumps(src),
    }


# ---------------------------------------------------------------------------
# 结算对账：抓取 + 映射
# ---------------------------------------------------------------------------
def fetch_settlement_list(shop_id: str, start: str, end: str,
                          time_type: str = "settlementStartTime") -> List[Dict[str, Any]]:
    """拉一店在区间内的结算单。``time_type`` 支持开始日/转账日/结束日。"""
    rows: List[Dict[str, Any]] = []
    for page in range(1, _MAX_PAGES + 1):
        body = {
            "shopIds": [str(shop_id)] if shop_id else [],
            "marketplaceIds": [],
            "currency": "",
            "status": "",
            "accountTypes": [],
            "timeType": time_type,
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
        resp = sf.post_json("settlementSummary/selectGroupPage", body,
                            base=SF_BASE, timeout=120)
        data = resp.get("data") or {}
        page_rows = data.get("rows") or []
        if not page_rows:
            break
        rows.extend(page_rows)
        if len(page_rows) < _PAGE_SIZE:
            break
        time.sleep(0.2)
    return rows


def map_settlement_row(src: Dict[str, Any], shop: Dict[str, Any]) -> Dict[str, Any]:
    """把一张结算单映射成对账表字段。

    用 ``siteGroupStartStr`` / ``siteFundTransferDateStr``（站点时间）而不是
    UTC 版本——用户看的是亚马逊后台，后台显示的是站点时间。
    """
    start_full = src.get("siteGroupStartStr") or src.get("groupStartStr") or ""
    end_full = src.get("siteGroupEndStr") or src.get("groupEndStr") or ""
    transfer_full = (src.get("siteFundTransferDateStr")
                     or src.get("utcFundTransferDateStr") or "")

    row = {
        "shop_name": shop.get("alias") or shop.get("shop_name") or src.get("storeName") or "",
        "account_type": src.get("accountType") or "",
        "account_type_str": src.get("accountTypeStr") or "",
        "currency": src.get("currency") or "JPY",
        "marketplace_id": src.get("marketplaceId") or "",
        "period_start": _day(start_full),
        "period_end": _day(end_full),
        "period_start_full": str(start_full),
        "period_end_full": str(end_full),
        "processing_status": src.get("processingStatus") or "",
        "processing_status_str": src.get("processingStatusStr") or "",
        "beginning_balance": _num(src.get("beginningBalance")),
        "gross_sales": _num(src.get("accountIncome")),
        "refunds": _num(src.get("accountRefund")),
        "expenditure": _num(src.get("accountExpenditure")),
        "transfer_amount": _num(src.get("transferAmount")),
        "ending_balance": _num(src.get("endingBalance")),
        "transfer_status_str": src.get("fundTransferStatusStr") or "",
        "transfer_date": _day(transfer_full),
        "transfer_date_full": str(transfer_full),
        "sync_status": fin2.SYNC_OK,
        "sync_error": "",
        "raw_json": fin2._dumps(src),
    }
    computed = fin2.compute_settlement_row(row)
    row["net_income"] = computed["net_income"]
    row["reserve_amount"] = computed["reserve_amount"]
    row["reserve_is_derived"] = 1
    return row


# ---------------------------------------------------------------------------
# 资金勾稽
# ---------------------------------------------------------------------------
def fetch_board(start: str, end: str,
                time_type: str = "settlementStartTime") -> Dict[str, Any]:
    body = {
        "shopIds": [], "marketplaceIds": [], "currency": "",
        "timeType": time_type, "startTime": start, "endTime": end, "status": "",
    }
    resp = sf.post_json("settlement/getSettlementBoard", body, base=SF_BASE, timeout=120)
    return resp.get("data") or {}


def board_summary(start: str, end: str) -> Dict[str, Any]:
    """顶部资金勾稽条：在途资金 = 未结算净收入 + 延迟交易金额。"""
    try:
        data = fetch_board(start, end)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)[:200]}

    def _amount(node: Any, key: str = "totalAmount") -> float:
        if isinstance(node, dict):
            try:
                return float(node.get(key) or 0)
            except (TypeError, ValueError):
                return 0.0
        return 0.0

    unfinished = _amount(data.get("unfinishedSettlement"))
    finished = _amount(data.get("finishSettlement"))
    # delayFee 是数字；delayFeeMap / delayFeeShopList 是它的明细
    try:
        delay_fee = float(data.get("delayFee") or 0)
    except (TypeError, ValueError):
        delay_fee = 0.0

    shops = []
    for item in (data.get("unfinishedSettlementBoardShopList") or []):
        shops.append({
            "shop_id": str(item.get("shopId") or ""),
            "shop_name": item.get("shopName") or "",
            "amount": _amount(item),
            "currency": item.get("originalCurrency") or item.get("currency") or "",
        })

    return {
        "ok": True,
        "currency": data.get("currency") or "JPY",
        "in_transit": round(unfinished + delay_fee, 2),
        "unfinished": round(unfinished, 2),
        "delay_fee": round(delay_fee, 2),
        "finished": round(finished, 2),
        "shops": shops,
    }


# ---------------------------------------------------------------------------
# 同步编排
# ---------------------------------------------------------------------------
def _target_shops(shop_ids: Optional[Iterable[str]]) -> List[Dict[str, Any]]:
    shops = db.list_shops()
    ids = [str(x) for x in (shop_ids or []) if str(x).strip()]
    if ids:
        shops = [s for s in shops if str(s.get("shop_id")) in ids]
    return shops


def sync_month(month: str, shop_ids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """按自然月同步所有店铺。单店失败不阻塞。"""
    shops = _target_shops(shop_ids)
    results = []
    for shop in shops:
        sid = str(shop.get("shop_id"))
        name = shop.get("alias") or shop.get("shop_name") or sid
        try:
            rows = fetch_shop_month(sid, month)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:300]
            fin2.set_month_status(sid, name, month, fin2.SYNC_FAILED, msg)
            results.append({"shop_id": sid, "shop_name": name,
                            "status": fin2.SYNC_FAILED, "error": msg})
            continue

        if not rows:
            msg = "赛狐返回空：该店在当前账号下没有财务数据权限"
            fin2.set_month_status(sid, name, month, fin2.SYNC_NO_PERMISSION, msg)
            results.append({"shop_id": sid, "shop_name": name,
                            "status": fin2.SYNC_NO_PERMISSION, "error": msg})
            continue

        values = map_month_row(rows[0], shop)
        fin2.upsert_month(sid, month, values)
        results.append({"shop_id": sid, "shop_name": name,
                        "status": fin2.SYNC_OK, "error": "",
                        "net_revenue": values.get("net_revenue")})
        time.sleep(0.2)

    return _summarize_results(results)


def sync_settlements(start: str, end: str,
                     time_type: str = "settlementStartTime",
                     shop_ids: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """按区间同步结算单。一行 = 一张结算单。"""
    shops = _target_shops(shop_ids)
    results = []
    total_sheets = 0
    for shop in shops:
        sid = str(shop.get("shop_id"))
        name = shop.get("alias") or shop.get("shop_name") or sid
        try:
            rows = fetch_settlement_list(sid, start, end, time_type)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)[:300]
            results.append({"shop_id": sid, "shop_name": name,
                            "status": fin2.SYNC_FAILED, "error": msg})
            continue

        if not rows:
            msg = "赛狐返回空：该店在当前账号下没有财务数据权限"
            results.append({"shop_id": sid, "shop_name": name,
                            "status": fin2.SYNC_NO_PERMISSION, "error": msg})
            continue

        for g in rows:
            settlement_id = str(g.get("settlementId") or "").strip()
            if not settlement_id:
                continue
            values = map_settlement_row(g, shop)
            fin2.upsert_settlement(sid, settlement_id, values)
            total_sheets += 1
        results.append({"shop_id": sid, "shop_name": name,
                        "status": fin2.SYNC_OK, "error": "", "sheets": len(rows)})
        time.sleep(0.2)

    out = _summarize_results(results)
    out["sheets"] = total_sheets
    return out


def _summarize_results(results: List[Dict[str, Any]]) -> Dict[str, Any]:
    def _n(status: str) -> int:
        return sum(1 for r in results if r.get("status") == status)

    return {
        "total": len(results),
        "ok": _n(fin2.SYNC_OK),
        "no_permission": _n(fin2.SYNC_NO_PERMISSION),
        "failed": _n(fin2.SYNC_FAILED),
        "results": results,
    }
