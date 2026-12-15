# -*- coding: utf-8 -*-
"""父 SKU 出单量 / 历史广告花费（v2.14）。

解决什么问题
------------
自动广告工作台按父 SKU 铺商品，但「哪些品烧了钱却没出单」以前只能靠人工
去赛狐后台逐个翻。有了这两列就能一眼看出：

- 这个父体最近一段时间**卖了多少件**
- 它的广告**一共烧了多少钱**

两者一对比，「零出单 + 高花费」就是该关掉的广告。

数据来源
--------
赛狐「数据 → 产品分析」页背后的接口：

    POST https://www.sellfox.com/api/productAnalyze/new/pageList.json

它和广告接口不在同一个网关（广告走 ``/api/gw/sellfox/sellfox-cpc/...``），
用的是同一份 Cookie，不需要额外授权。

关键参数是 ``asinType``：

- ``1`` = 子 ASIN 维度
- ``2`` = **父 ASIN 维度**（本模块用这个，一个父体一行）

``asinType=2`` 返回的 ``productTotalNumThis`` / ``adCostThis`` 已实测等于
其全部子体之和（896 个父体逐一比对，0 差异），所以直接用父体行即可，
不用自己聚合子体。

口径
----
- ``productTotalNumThis`` 区间内**销量件数**（自然单 + 广告单）
- ``orderNumThis``        区间内**订单数**
- ``adCostThis``          区间内**广告花费**（含 SP / SB / SD）
- ``adTotalSalesThis``    区间内广告销售额
- ``sessionsThis``        区间内会话数
- ``cancelOrderNumThis``  区间内**已取消订单数**（不计入销量）
- ``refundNumThis``       区间内退款订单数

关于「明明出过单却显示 0」
----------------------------
亚马逊口径下**被买家取消的订单不算销量**：订单页里能看到这笔单，但
``productTotalNumThis`` 和 ``orderNumThis`` 都会是 0，只在
``cancelOrderNumThis`` 里留 1。所以单看「0 件」会让人以为数据漏了。
本模块把取消单数一起带出来（``cancelled``），前端在 0 单旁边标「取消 N」，
一眼就能分清「真没卖」和「卖了又被取消」。已实测对齐：某父体 1 笔订单
取消后，产品分析报表 ``cancelOrderNumThis=1``、订单接口 ``orderStatus=Canceled``，
两边一致。

报表是**父 ASIN** 维度，而工作台表格是**父 SKU** 维度，靠本地
``products`` 表的 ``parent_asin → parent_sku`` 映射对齐。

为什么「出单数量」最终改成按订单算（v2.14.2）
---------------------------------------------
产品分析报表的销量是按**发货**计的：一笔今天下单、还没发货的订单，
``productTotalNumThis`` 里不出现，要等发货后才计入。实测反例（利达-JP /
rs175）：区间内订单 5 件（3 件已发货 + 2 件 11-23 下单未发货），报表只给 3 件。
用户看到「今天有单却显示 0」，就会以为工具漏读。

所以现在 **出单数量 = 订单接口按「下单日期」聚合的件数**（排除取消单），
这与亚马逊后台订单页看到的日期口径一致；报表的销量另存为 ``report_qty``
（已发货口径），放在悬停提示里对照。广告花费 / 点击 / 会话仍取报表。
"""

from __future__ import annotations

import datetime
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Iterable, List, Optional

from core import database as db
from core import sellfox_client as sf

# 普通 web 网关（不是广告用的 /api/gw/sellfox/...）
WEB_API = "https://www.sellfox.com/api"
_REPORT_PATH = "productAnalyze/new/pageList.json"
#: 订单列表（赛狐「订单」模块，同属普通 web 网关）
_ORDER_PATH = "gw/sellfox/sellfox-stats/sellfox/order/pageList"
#: 订单接口一页 200 条最稳；单店一年最多一两千笔，40 页足够
_ORDER_PAGE_SIZE = 200
_ORDER_MAX_PAGES = 40
#: 这些状态算「已取消」，不计入出单
_DEAD_STATUS = {"canceled", "cancelled"}
#: 这些状态算「已成交但还没发货」——照样计入出单，单独标出来
_PENDING_STATUS = {"unshipped", "pending", "partiallyshipped", "invoiceunconfirmed"}

#: 父 ASIN 维度。改这个值会变成子 ASIN / 店铺维度，统计口径完全不同。
_ASIN_TYPE_PARENT = 2
#: 实测 1000 可用；单店 90 天通常一两百行，一页就够
_PAGE_SIZE = 1000
#: 一年数据单店最多几百行，20 页足够兜底
_MAX_PAGES = 20

_BODY_TMPL: Dict[str, Any] = {
    "pageNo": 1,
    "pageSize": _PAGE_SIZE,
    "tagId": "",
    "asinType": _ASIN_TYPE_PARENT,
    "currency": "",
    "devIds": "",
    "operatorIds": "",
    "marketplaceIds": "",
    "searchContent": "",
    "searchType": "asin",
    "searchMode": "exact",
    "shopIds": "",
    "statTimeType": 1,
    "fullCid": "",
    "brandIds": [],
    "compareType": 0,
    "labelIds": "",
    "userIdList": [],
    "shopIdList": [],
    "marketplaceIdList": [],
    "isNewOrMovingOrInStock": 0,
    "newDevIds": [],
    "newOperatorIds": [],
    "mergeAsin": False,
    "orderBy": "adCostThis",
    "desc": True,
}


def _num(value: Any, cast=float):
    try:
        if value is None or value == "":
            return cast(0)
        return cast(value)
    except (TypeError, ValueError):
        return cast(0)


#: 「区间销售额」在不同报表版本里的字段名。赛狐网页端那一列叫「销售额」，
#: 底层字段名没有稳定文档，这里按优先级逐个试，命中即用。
_SALES_KEYS = (
    "productTotalSalesThis",
    "totalSalesThis",
    "salesAmountThis",
    "orderTotalAmountThis",
    "productSalesThis",
    "salesThis",
)


def _pick(row: Dict[str, Any], keys: Iterable[str]) -> float:
    """按候选字段名取第一个非空数值（取不到返回 0）。"""
    for key in keys:
        val = row.get(key)
        if val not in (None, ""):
            return _num(val, float)
    return 0.0


def resolve_range(days: int, today: Optional[datetime.date] = None) -> tuple:
    """把「近 N 天」换算成闭区间 ``(start, end)``，均含当天。

    注意不能用 ``days or 90`` —— 传 0 会被当成「没填」而变成 90 天，
    这里显式区分 None 与 0。
    """
    end = today or datetime.date.today()
    raw = 90 if days is None else int(days)
    span = max(1, min(raw, 365))
    start = end - datetime.timedelta(days=span - 1)
    return start.isoformat(), end.isoformat()


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------
def fetch_parent_rows(
    shop_id: str,
    start: str,
    end: str,
    page_size: int = _PAGE_SIZE,
    max_pages: int = _MAX_PAGES,
) -> List[Dict[str, Any]]:
    """拉某店铺在区间内的**父 ASIN 维度**报表（自动翻页）。"""
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = dict(_BODY_TMPL)
        body["startDate"] = start
        body["endDate"] = end
        body["pageNo"] = page
        body["pageSize"] = page_size
        body["shopIdList"] = [shop_id] if shop_id else []

        resp = sf.post_json(_REPORT_PATH, body, base=WEB_API)
        pg = (resp.get("data") or {}).get("page") or {}
        rows = pg.get("rows") or []
        if not rows:
            break
        all_rows.extend(rows)

        total = pg.get("totalSize") or 0
        if total and len(all_rows) >= total:
            break
        if len(rows) < page_size:
            break

    return all_rows


# ---------------------------------------------------------------------------
# 纯函数：报表行 → 父 SKU 指标（便于单测，不碰网络）
# ---------------------------------------------------------------------------
def build_metrics(
    rows: Iterable[Dict[str, Any]],
    asin_to_parent: Dict[str, str],
) -> Dict[str, Dict[str, Any]]:
    """把父 ASIN 报表行汇总成 ``{父SKU: 指标}``。

    Args:
        rows: ``pageList`` 返回的父 ASIN 行。
        asin_to_parent: ``{父ASIN: 父SKU}``，来自 ``db.get_parent_asin_map``。

    Returns:
        ``{父SKU: {"qty", "orders", "ad_cost", "ad_clicks", "ad_sales",
        "sessions", "cancelled", "refunds", "parent_asin", "rows"}}``

    ``rows`` 是该父 SKU 命中的报表行数。一个父 ASIN 理论上只对应一个父 SKU，
    但库里有脏数据时可能多个父 ASIN 落到同一个父 SKU 上，这里按累加处理，
    避免互相覆盖导致少算花费。
    """
    lookup = {str(k or "").strip().upper(): v for k, v in (asin_to_parent or {}).items()}
    out: Dict[str, Dict[str, Any]] = {}

    for row in rows or []:
        # 单体商品的 parentAsin 可能为空，退回 asin
        asin = str(row.get("parentAsin") or row.get("asin") or "").strip().upper()
        if not asin:
            continue
        parent_sku = lookup.get(asin)
        if not parent_sku:
            continue

        entry = out.setdefault(
            parent_sku,
            {
                "qty": 0,
                "orders": 0,
                "ad_cost": 0.0,
                "ad_clicks": 0,
                "ad_sales": 0.0,
                "sales": 0.0,
                # 赛狐口径毛利：销售额 − 广告费 − 平台佣金 / 配送费（不含我们自己的采购成本）
                "profit": 0.0,
                # 赛狐里登记的采购成本。多数店铺没填，恒为 0，所以不能当唯一来源
                "purchase_cost": 0.0,
                "sessions": 0,
                "cancelled": 0,
                "refunds": 0,
                "parent_asin": asin,
                "rows": 0,
            },
        )
        entry["qty"] += _num(row.get("productTotalNumThis"), int)
        entry["orders"] += _num(row.get("orderNumThis"), int)
        entry["ad_cost"] += _num(row.get("adCostThis"), float)
        entry["ad_clicks"] += _num(row.get("adClicksThis"), int)
        entry["ad_sales"] += _num(row.get("adTotalSalesThis"), float)
        entry["sales"] += _pick(row, _SALES_KEYS)
        entry["profit"] += _num(row.get("profitPriceThis"), float)
        entry["purchase_cost"] += _num(row.get("purchaseCostThis"), float)
        entry["sessions"] += _num(row.get("sessionsThis"), int)
        # 取消单不计入 qty，但必须留痕 —— 否则「0 件」会让人以为数据漏了
        entry["cancelled"] += _num(row.get("cancelOrderNumThis"), int)
        entry["refunds"] += _num(row.get("refundNumThis"), int)
        entry["rows"] += 1

    for entry in out.values():
        entry["ad_cost"] = round(entry["ad_cost"], 2)
        entry["ad_sales"] = round(entry["ad_sales"], 2)
        entry["sales"] = round(entry["sales"], 2)
        entry["profit"] = round(entry["profit"], 2)
        entry["purchase_cost"] = round(entry["purchase_cost"], 2)

    return out


def summarize(metrics: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """给出前端顶部汇总：多少个父体零出单、其中多少个还在烧钱。

    ``cancelled_only`` 是「零有效销量、但有订单被取消」的父体数 —— 这批不是
    数据缺失，而是买家取消了，需要单独提示，不能混在「真没卖」里。
    """
    zero = [k for k, v in metrics.items() if v["qty"] <= 0]
    burn_no_sale = [
        k for k, v in metrics.items() if v["qty"] <= 0 and v["ad_cost"] > 0
    ]
    cancelled_only = [
        k for k, v in metrics.items() if v["qty"] <= 0 and v.get("cancelled", 0) > 0
    ]
    wasted = sum(metrics[k]["ad_cost"] for k in burn_no_sale)
    return {
        "total": len(metrics),
        "zero_qty": len(zero),
        "burn_no_sale": len(burn_no_sale),
        "cancelled_only": len(cancelled_only),
        "cancelled_total": sum(v.get("cancelled", 0) for v in metrics.values()),
        "wasted_cost": round(wasted, 2),
        "total_cost": round(sum(v["ad_cost"] for v in metrics.values()), 2),
        "total_sales": round(sum(float(v.get("sales") or 0) for v in metrics.values()), 2),
        "total_ad_sales": round(
            sum(float(v.get("ad_sales") or 0) for v in metrics.values()), 2
        ),
    }



def fetch_shop_orders(
    shop_id: str,
    start: str,
    end: str,
    page_size: int = _ORDER_PAGE_SIZE,
    max_pages: int = _ORDER_MAX_PAGES,
) -> List[Dict[str, Any]]:
    """拉某店铺在区间内的**订单列表**（按下单日期，含已取消 / 未发货）。

    和产品分析报表的区别：这里是订单原始数据，下单当天就能看到，
    不用等发货。``dateType=purchase`` 保证按「下单日期」而不是发货日期过滤。
    """
    all_rows: List[Dict[str, Any]] = []
    for page in range(1, max_pages + 1):
        body = {
            "dateType": "purchase",
            "dateStart": start,
            "dateEnd": end,
            "searchType": "amazonOrderId",
            "searchContent": "",
            "searchMode": "exact",
            "pageSize": page_size,
            "pageNo": page,
            "isHistory": 0,
            "unlimitedTime": True,
            "devIds": "",
            "currency": "",
            "refundOrder": "",
            "returnOrder": "",
            "replaceOrder": "",
            "promotion": "",
            "shopIdList": [shop_id] if shop_id else [],
        }
        data = sf.post_json(_ORDER_PATH, body, base=WEB_API, timeout=120).get("data") or {}
        rows = data.get("rows") or []
        if not rows:
            break
        all_rows.extend(rows)
        if len(rows) < page_size:
            break
    return all_rows


def _match_by_sku_prefix(seller_sku: str, known: Iterable[str]) -> str:
    """用 SKU 前缀兜底认父体。

    场景：商品重新上架后父 ASIN 变了、旧子 ASIN 下架，订单明细里的 ASIN
    在商品库里查不到，但 ``sellerSku`` 还是 ``rs122-80*50*80cm-A`` 这种命名。
    取**最长的、以分隔符结尾的**父 SKU 前缀，避免 ``rs12`` 抢走 ``rs122``。
    """
    s = str(seller_sku or "").strip().upper()
    if not s:
        return ""
    best = ""
    for sku in known:
        k = str(sku or "").strip().upper()
        if len(k) < 2 or len(k) <= len(best):
            continue
        if s == k:
            return sku
        if s.startswith(k) and not s[len(k)].isalnum():
            best = k
    if not best:
        return ""
    for sku in known:
        if str(sku or "").strip().upper() == best:
            return sku
    return ""


def build_order_metrics(
    orders: Iterable[Dict[str, Any]],
    asin_to_parent: Dict[str, str],
    msku_to_parent: Optional[Dict[str, str]] = None,
    parent_asin_to_sku: Optional[Dict[str, str]] = None,
) -> tuple:
    """把订单列表汇总成 ``({父SKU: 指标}, {统计})``。

    口径（与亚马逊后台订单页一致）：

    - **按下单日期**统计，下单当天就算，不等发货
    - ``Canceled`` 不计入 ``qty``，只累加 ``cancelled``（按笔数）
    - 未发货（Unshipped / Pending …）照常计入 ``qty``，另外累加 ``pending``，
      前端可以标「待发 N」，免得用户以为今天没出单

    归属顺序（越靠前越可信）：子 ASIN → sellerSku/msku → 父 ASIN → SKU 前缀。
    最后一级是为了救「商品重上架、父 ASIN 换了」的历史订单。

    一个订单可能同时含多个子体，所以先按订单内 SKU 归并再累加，
    避免同一笔单在同一个父体上被算成两笔订单。
    """
    asin_lookup = {str(k or "").strip().upper(): v for k, v in (asin_to_parent or {}).items()}
    msku_lookup = {str(k or "").strip().upper(): v for k, v in (msku_to_parent or {}).items()}
    parent_lookup = {
        str(k or "").strip().upper(): v for k, v in (parent_asin_to_sku or {}).items()
    }
    known = set(asin_lookup.values()) | set(msku_lookup.values()) | set(parent_lookup.values())

    out: Dict[str, Dict[str, Any]] = {}
    unmapped_items = 0
    unmapped_orders = 0

    for order in orders or []:
        status = str(order.get("orderStatus") or "").strip().lower()
        dead = status in _DEAD_STATUS
        pending = status in _PENDING_STATUS

        per_sku: Dict[str, int] = {}
        for item in order.get("orderItemVoList") or []:
            asin = str(item.get("asin") or "").strip().upper()
            sku = (
                asin_lookup.get(asin)
                or msku_lookup.get(str(item.get("sellerSku") or "").strip().upper())
                or parent_lookup.get(str(item.get("parentAsin") or "").strip().upper())
                or _match_by_sku_prefix(item.get("sellerSku"), known)
            )
            if not sku:
                unmapped_items += 1
                continue
            per_sku[sku] = per_sku.get(sku, 0) + _num(item.get("quantityOrdered"), int)

        if not per_sku:
            unmapped_orders += 1
            continue

        for sku, qty in per_sku.items():
            entry = out.setdefault(
                sku, {"qty": 0, "orders": 0, "cancelled": 0, "pending": 0, "rows": 0}
            )
            if dead:
                entry["cancelled"] += 1
                continue
            entry["qty"] += qty
            entry["orders"] += 1
            entry["pending"] += qty if pending else 0
            entry["rows"] += 1

    stats = {
        "unmapped_items": unmapped_items,
        "unmapped_orders": unmapped_orders,
    }
    return out, stats


def _blank_metric() -> Dict[str, Any]:
    return {
        "qty": 0,
        "orders": 0,
        "ad_cost": 0.0,
        "ad_clicks": 0,
        "ad_sales": 0.0,
        "sales": 0.0,
        "sessions": 0,
        "cancelled": 0,
        "refunds": 0,
        "pending": 0,
        "report_qty": 0,
        "parent_asin": "",
        "rows": 0,
        "qty_source": "order",
    }


def fetch_shop_metrics(
    shop_id: str,
    days: int = 90,
    asin_to_parent: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """拉某店铺的出单量 / 广告花费（「近 N 天」入口）。

    内部直接转给 :func:`fetch_shop_metrics_range`，保留这个签名是为了兼容
    自动广告工作台已有的 ``/api/shops/{id}/sales-metrics`` 调用。
    """
    start, end = resolve_range(days)
    data = fetch_shop_metrics_range(shop_id, start, end, asin_to_parent=asin_to_parent)
    data["range"]["days"] = days
    return data


def _fetch_raw(
    shop_id: str, start: str, end: str
) -> tuple:
    """并行拉产品分析报表 + 订单列表，返回 ``(rows, orders, order_error, mapping)``。"""
    mapping = db.get_parent_asin_map(shop_id)
    orders: Optional[List[Dict[str, Any]]] = None
    order_error = ""
    with ThreadPoolExecutor(max_workers=2) as pool:
        f_report = pool.submit(fetch_parent_rows, shop_id, start, end)
        f_orders = pool.submit(fetch_shop_orders, shop_id, start, end)
        rows = f_report.result()
        try:
            orders = f_orders.result()
        except Exception as exc:  # noqa: BLE001 - 订单接口挂了不能影响广告花费
            order_error = str(exc)
    return rows, orders, order_error, mapping


def _assemble_metrics(
    shop_id: str,
    start: str,
    end: str,
    rows: List[Dict[str, Any]],
    orders: Optional[List[Dict[str, Any]]],
    order_error: str,
    mapping: Dict[str, str],
) -> Dict[str, Any]:
    """把报表行 + 订单列表合成父 SKU 指标（``fetch_shop_metrics_range`` 的纯逻辑部分）。"""
    metrics = build_metrics(rows, mapping)
    order_stats: Dict[str, Any] = {}
    for entry in metrics.values():
        entry["report_qty"] = entry["qty"]
        entry["pending"] = 0
        entry["qty_source"] = "order"

    if orders is None:
        # 订单接口不可用：退回报表口径（已发货），前端会标「口径：已发货」
        for entry in metrics.values():
            entry["qty_source"] = "report"
    else:
        # 订单明细行给的是**子 ASIN**，必须用子 ASIN → 父 SKU 的映射，
        # 拿父 ASIN 的映射去查会一条都命中不了（出单量恒为 0）。
        # 再加 msku / 父 ASIN / SKU 前缀三层兜底，救「商品重上架、父 ASIN 变了」
        # 的历史订单（rs122 的 3 笔单就属于这种）。
        order_metrics, order_stats = build_order_metrics(
            orders,
            db.get_child_asin_map(shop_id),
            msku_to_parent=db.get_msku_sku_map(shop_id),
            parent_asin_to_sku=mapping,
        )
        for sku, om in order_metrics.items():
            entry = metrics.setdefault(sku, {**_blank_metric(), "parent_asin": ""})
            entry["qty"] = om["qty"]
            entry["orders"] = om["orders"]
            entry["cancelled"] = om["cancelled"]
            entry["pending"] = om["pending"]
            entry["qty_source"] = "order"
        # 报表里有、订单里没有的父体：区间内确实没下单，qty 归 0
        for sku, entry in metrics.items():
            if sku not in order_metrics:
                entry["qty"] = 0
                entry["orders"] = 0
                entry["cancelled"] = 0
                entry["pending"] = 0

    return {
        "shop_id": shop_id,
        "range": {"start": start, "end": end, "days": _span_days(start, end)},
        "report_rows": len(rows),
        "order_rows": len(orders or []),
        "order_error": order_error,
        "unmapped_orders": order_stats.get("unmapped_orders", 0) if orders is not None else 0,
        "qty_source": "report" if orders is None else "order",
        "mapped": len(metrics),
        "unmapped_rows": len(rows) - sum(v["rows"] for v in metrics.values()),
        "no_data": len(rows) == 0,
        "metrics": metrics,
        "summary": summarize(metrics),
    }


def build_child_order_metrics(
    orders: Iterable[Dict[str, Any]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """把订单明细汇总成**子 SKU / 子 ASIN 维度**的出单量（v2.28）。

    返回 ``{"by_asin": {ASIN: {...}}, "by_msku": {MSKU: {...}}}``，每项含
    ``qty`` / ``orders`` / ``cancelled``。取消单不计入 ``qty``，只记 ``cancelled``。

    用途：手动类目投放要「取该父体下出单最高的在售子体 ASIN 去请求建议类目」
    以及「仅挂载有出单的子体」，所以必须把出单量落到具体子体上。
    """
    by_asin: Dict[str, Dict[str, int]] = {}
    by_msku: Dict[str, Dict[str, int]] = {}

    def _entry(bucket: Dict[str, Dict[str, int]], key: str) -> Dict[str, int]:
        return bucket.setdefault(key, {"qty": 0, "orders": 0, "cancelled": 0})

    for order in orders or []:
        status = str(order.get("orderStatus") or "").strip().lower()
        dead = status in _DEAD_STATUS
        seen_keys: set = set()
        for item in order.get("orderItemVoList") or []:
            asin = str(item.get("asin") or "").strip().upper()
            msku = str(item.get("sellerSku") or item.get("msku") or "").strip().upper()
            qty = _num(item.get("quantityOrdered"), int)
            if dead:
                for kind, key in (("a", asin), ("m", msku)):
                    if not key or (kind, key) in seen_keys:
                        continue
                    seen_keys.add((kind, key))
                    bucket = by_asin if kind == "a" else by_msku
                    _entry(bucket, key)["cancelled"] += 1
                continue
            for kind, key in (("a", asin), ("m", msku)):
                if not key or (kind, key) in seen_keys:
                    continue
                seen_keys.add((kind, key))
                bucket = by_asin if kind == "a" else by_msku
                e = _entry(bucket, key)
                e["qty"] += qty
                e["orders"] += 1
    return {"by_asin": by_asin, "by_msku": by_msku}


def fetch_shop_sales_bundle(
    shop_id: str,
    start: str,
    end: str,
    asin_to_parent: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """拉某店铺任意闭区间的**父体 + 子体**出单数据（v2.28）。

    和 :func:`fetch_shop_metrics_range` 走同一套接口（只多算一份子体维度），
    供「出单驱动·手动类目投放」本地持久化使用。
    """
    rows, orders, order_error, mapping = _fetch_raw(shop_id, start, end)
    if asin_to_parent is not None:
        mapping = asin_to_parent
    data = _assemble_metrics(shop_id, start, end, rows, orders, order_error, mapping)
    data["children"] = (
        build_child_order_metrics(orders) if orders is not None else {"by_asin": {}, "by_msku": {}}
    )
    data["has_children"] = orders is not None
    return data


def fetch_shop_metrics_range(
    shop_id: str,
    start: str,
    end: str,
    asin_to_parent: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """拉某店铺在**任意闭区间**内的出单量 / 广告花费（产品总览用）。

    ``no_data`` 为 True 表示赛狐一行都没返回 —— 最常见的原因是**该店铺不在
    当前登录的赛狐账号下**（多账号场景），而不是「真的零销量」。前端必须把
    这两种情况区分开：显示「—」而不是「0 单」，否则会误导用户去关一批其实
    只是没权限的广告。

    ``qty_source`` 说明出单量取自哪里：

    - ``order``  —— 订单接口（默认，下单口径，含未发货，排除取消）
    - ``report`` —— 订单接口失败时退回报表口径（已发货），会在前端提示

    两个接口并行拉取，区间越长的总耗时按较慢的那个算，而不是相加。
    """
    rows, orders, order_error, mapping = _fetch_raw(shop_id, start, end)
    if asin_to_parent is not None:
        mapping = asin_to_parent
    return _assemble_metrics(shop_id, start, end, rows, orders, order_error, mapping)


def _span_days(start: str, end: str) -> int:
    """闭区间天数（含首尾）；参数非法时按 1 天算，不让页面崩。"""
    try:
        d0 = datetime.date.fromisoformat(str(start))
        d1 = datetime.date.fromisoformat(str(end))
    except (TypeError, ValueError):
        return 1
    return max(1, (d1 - d0).days + 1)

