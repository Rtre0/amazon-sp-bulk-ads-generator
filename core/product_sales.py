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

报表是**父 ASIN** 维度，而工作台表格是**父 SKU** 维度，靠本地
``products`` 表的 ``parent_asin → parent_sku`` 映射对齐。
"""

from __future__ import annotations

import datetime
from typing import Any, Dict, Iterable, List, Optional

from core import database as db
from core import sellfox_client as sf

# 普通 web 网关（不是广告用的 /api/gw/sellfox/...）
WEB_API = "https://www.sellfox.com/api"
_REPORT_PATH = "productAnalyze/new/pageList.json"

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
        "sessions", "parent_asin", "rows"}}``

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
                "sessions": 0,
                "parent_asin": asin,
                "rows": 0,
            },
        )
        entry["qty"] += _num(row.get("productTotalNumThis"), int)
        entry["orders"] += _num(row.get("orderNumThis"), int)
        entry["ad_cost"] += _num(row.get("adCostThis"), float)
        entry["ad_clicks"] += _num(row.get("adClicksThis"), int)
        entry["ad_sales"] += _num(row.get("adTotalSalesThis"), float)
        entry["sessions"] += _num(row.get("sessionsThis"), int)
        entry["rows"] += 1

    for entry in out.values():
        entry["ad_cost"] = round(entry["ad_cost"], 2)
        entry["ad_sales"] = round(entry["ad_sales"], 2)

    return out


def summarize(metrics: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """给出前端顶部汇总：多少个父体零出单、其中多少个还在烧钱。"""
    zero = [k for k, v in metrics.items() if v["qty"] <= 0]
    burn_no_sale = [
        k for k, v in metrics.items() if v["qty"] <= 0 and v["ad_cost"] > 0
    ]
    wasted = sum(metrics[k]["ad_cost"] for k in burn_no_sale)
    return {
        "total": len(metrics),
        "zero_qty": len(zero),
        "burn_no_sale": len(burn_no_sale),
        "wasted_cost": round(wasted, 2),
        "total_cost": round(sum(v["ad_cost"] for v in metrics.values()), 2),
    }


def fetch_shop_metrics(
    shop_id: str,
    days: int = 90,
    asin_to_parent: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """拉某店铺的出单量 / 广告花费，返回前端可直接消费的结构。

    ``no_data`` 为 True 表示赛狐一行都没返回 —— 最常见的原因是**该店铺不在
    当前登录的赛狐账号下**（多账号场景），而不是「真的零销量」。前端必须把
    这两种情况区分开：显示「—」而不是「0 单」，否则会误导用户去关一批其实
    只是没权限的广告。
    """
    start, end = resolve_range(days)
    mapping = asin_to_parent if asin_to_parent is not None else db.get_parent_asin_map(shop_id)

    rows = fetch_parent_rows(shop_id, start, end)
    metrics = build_metrics(rows, mapping)
    return {
        "shop_id": shop_id,
        "range": {"start": start, "end": end, "days": days},
        "report_rows": len(rows),
        "mapped": len(metrics),
        "unmapped_rows": len(rows) - sum(v["rows"] for v in metrics.values()),
        "no_data": len(rows) == 0,
        "metrics": metrics,
        "summary": summarize(metrics),
    }
