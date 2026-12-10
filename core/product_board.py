# -*- coding: utf-8 -*-
"""产品总览（v2.25）：一个父体一行，把「基础资料 + 区间经营数据 + 毛利」拼成一张表。

解决什么问题
------------
自动广告工作台是按「要铺哪些品」组织的，出单复制广告是按「哪个品出单了」组织的，
两者都不适合「按一段时间看全店每个品卖得怎么样」。这个模块补的就是这块：
一张表看全店，能按时间筛、按销量/花费排，然后直接批量关广告或复制广告。

数据复用（关键）
----------------
**不重复抓商品。** 图片 / 标题 / ASIN / MSKU / 在线状态全部来自本地
``products`` 表（同步商品时已经落库），零请求。

经营数据（销量、广告花费、销售额）复用 :mod:`core.product_sales` 的取数逻辑：
赛狐「产品分析」报表是**父 ASIN 维度**，一次请求返回全店所有父体，所以
一个店铺一个区间只要 1 次报表 + 1 次订单，不是逐个商品去抓。

「今日」「昨日」广告花费需要单独两个单日区间（报表只给区间聚合，拆不开），
所以打开一次页面的真实请求数是：

- 主区间：报表 + 订单（并行）
- 今日：1 次报表
- 昨日：1 次报表

共 3 轮。主区间如果本身就是今天 / 昨天，对应那次会跳过。

缓存
----
结果按 ``(店铺, 起, 止)`` 落 SQLite。历史区间 6 小时内直接读库，含今天的
区间 10 分钟（当天数据还在变）。点「刷新」才重新打接口。

毛利
----
赛狐产品分析报表并不稳定返回毛利字段，所以毛利由本地算：

    毛利润 = 销售额 − 广告花费 − 单件成本 × 销量

单件成本在表格里直接填（存 ``product_costs`` 表）。**没填成本的父体不猜**，
毛利显示为空，避免用「销售额 − 广告费」冒充利润误导决策。
销售额优先用报表字段，报表没给时退到「当前售价 × 销量」并在前端标「估算」。
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Any, Dict, Iterable, List, Optional

from core import database as db
from core import product_sales as ps

# ---------------------------------------------------------------------------
# 时间预设
# ---------------------------------------------------------------------------
#: 顺序即前端下拉的顺序，和赛狐「在线产品」的时间筛选一致。
PRESETS: List[Dict[str, str]] = [
    {"key": "today", "label": "今天"},
    {"key": "yesterday", "label": "昨天"},
    {"key": "last7", "label": "最近 7 天"},
    {"key": "last30", "label": "最近 30 天"},
    {"key": "this_month", "label": "本月"},
    {"key": "last_month", "label": "上月"},
    {"key": "last180", "label": "最近半年"},
    {"key": "ytd", "label": "本年至今"},
]

#: 自定义区间最多回看多少天（赛狐报表 365 天内稳定）
MAX_SPAN_DAYS = 365


def resolve_period(
    preset: str = "last30",
    start: str = "",
    end: str = "",
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """把预设名 / 自定义区间统一成 ``{preset, start, end, days, label}``。

    自定义区间的优先级高于预设：只要 ``start`` 和 ``end`` 都能解析成日期，
    就忽略 ``preset``。起止写反会自动交换，跨度超限会往前收，都不报错 ——
    用户在输入框里手打日期时不该被弹窗打断。
    """
    now = today or datetime.date.today()

    custom = _parse_custom(start, end, now)
    if custom:
        return custom

    key = (preset or "last30").strip() or "last30"
    if key == "today":
        s = e = now
    elif key == "yesterday":
        s = e = now - datetime.timedelta(days=1)
    elif key == "last7":
        s, e = now - datetime.timedelta(days=6), now
    elif key == "last30":
        s, e = now - datetime.timedelta(days=29), now
    elif key == "this_month":
        s, e = now.replace(day=1), now
    elif key == "last_month":
        first_this = now.replace(day=1)
        last_prev = first_this - datetime.timedelta(days=1)
        s, e = last_prev.replace(day=1), last_prev
    elif key == "last180":
        s, e = now - datetime.timedelta(days=179), now
    elif key == "ytd":
        s, e = now.replace(month=1, day=1), now
    else:
        # 未知预设按最近 30 天处理，不让页面空白
        key = "last30"
        s, e = now - datetime.timedelta(days=29), now

    return _period(key, s, e)


def _parse_custom(start: str, end: str, now: datetime.date) -> Optional[Dict[str, Any]]:
    """解析自定义区间；任一端缺失或非法就返回 None，交给预设兜底。"""
    s_raw = str(start or "").strip()
    e_raw = str(end or "").strip()
    if not s_raw or not e_raw:
        return None
    try:
        s = datetime.date.fromisoformat(s_raw)
        e = datetime.date.fromisoformat(e_raw)
    except ValueError:
        return None
    if e < s:
        s, e = e, s
    if (e - s).days + 1 > MAX_SPAN_DAYS:
        s = e - datetime.timedelta(days=MAX_SPAN_DAYS - 1)
    if e > now:
        # 未来日期没有意义，收到今天
        e = now
        s = min(s, e)
    return _period("custom", s, e)


def _period(key: str, s: datetime.date, e: datetime.date) -> Dict[str, Any]:
    return {
        "preset": key,
        "start": s.isoformat(),
        "end": e.isoformat(),
        "days": max(1, (e - s).days + 1),
        "label": _label(key, s, e),
    }


def _label(key: str, s: datetime.date, e: datetime.date) -> str:
    for item in PRESETS:
        if item["key"] == key:
            return item["label"]
    if s == e:
        return s.isoformat()
    return f"{s.isoformat()} ~ {e.isoformat()}"


# ---------------------------------------------------------------------------
# 缓存表 / 成本表
# ---------------------------------------------------------------------------
_CACHE_DDL = """
CREATE TABLE IF NOT EXISTS product_board_cache (
    shop_id      TEXT NOT NULL,
    start_date   TEXT NOT NULL,
    end_date     TEXT NOT NULL,
    payload      TEXT NOT NULL,
    generated_at TEXT NOT NULL,
    PRIMARY KEY (shop_id, start_date, end_date)
)
"""

_COST_DDL = """
CREATE TABLE IF NOT EXISTS product_costs (
    shop_id     TEXT NOT NULL,
    parent_sku  TEXT NOT NULL,
    unit_cost   REAL NOT NULL DEFAULT 0,
    updated_at  TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (shop_id, parent_sku)
)
"""

#: 历史区间缓存多久算过期。赛狐会回溯修正退款 / 取消，留 6 小时。
_CACHE_TTL_HISTORY = 6 * 3600
#: 含今天的区间缓存多久算过期。当天数据一直在变，10 分钟。
_CACHE_TTL_TODAY = 10 * 60


def ensure_tables() -> None:
    """建表（幂等）。"""
    conn = db.get_conn()
    conn.execute(_CACHE_DDL)
    conn.execute(_COST_DDL)
    conn.commit()


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def cache_get(shop_id: str, start: str, end: str) -> Optional[Dict[str, Any]]:
    """读缓存；过期返回 None。"""
    ensure_tables()
    conn = db.get_conn()
    row = conn.execute(
        "SELECT payload, generated_at FROM product_board_cache "
        "WHERE shop_id=? AND start_date=? AND end_date=?",
        (shop_id, start, end),
    ).fetchone()
    if not row:
        return None
    try:
        generated = datetime.datetime.fromisoformat(str(row["generated_at"]))
    except ValueError:
        return None
    age = (datetime.datetime.now() - generated).total_seconds()
    today = datetime.date.today().isoformat()
    ttl = _CACHE_TTL_TODAY if end >= today else _CACHE_TTL_HISTORY
    if age > ttl:
        return None
    try:
        data = json.loads(row["payload"])
    except (TypeError, ValueError):
        return None
    data["cached"] = True
    data["generated_at"] = row["generated_at"]
    return data


def cache_put(shop_id: str, start: str, end: str, payload: Dict[str, Any]) -> None:
    ensure_tables()
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO product_board_cache (shop_id, start_date, end_date, payload, generated_at) "
        "VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(shop_id, start_date, end_date) DO UPDATE SET "
        "payload=excluded.payload, generated_at=excluded.generated_at",
        (
            shop_id,
            start,
            end,
            json.dumps(payload, ensure_ascii=False),
            _now_iso(),
        ),
    )
    conn.commit()


def get_costs(shop_id: str) -> Dict[str, float]:
    """``{父SKU: 单件成本}``。"""
    ensure_tables()
    conn = db.get_conn()
    rows = conn.execute(
        "SELECT parent_sku, unit_cost FROM product_costs WHERE shop_id=?", (shop_id,)
    ).fetchall()
    return {str(r["parent_sku"]): float(r["unit_cost"] or 0) for r in rows}


def set_cost(shop_id: str, parent_sku: str, unit_cost: float) -> Dict[str, Any]:
    """写单个父体的单件成本；``unit_cost <= 0`` 视为清空。"""
    ensure_tables()
    conn = db.get_conn()
    sku = str(parent_sku or "").strip()
    if not sku:
        raise ValueError("parent_sku 不能为空")
    cost = round(float(unit_cost or 0), 2)
    if cost <= 0:
        conn.execute(
            "DELETE FROM product_costs WHERE shop_id=? AND parent_sku=?", (shop_id, sku)
        )
    else:
        conn.execute(
            "INSERT INTO product_costs (shop_id, parent_sku, unit_cost, updated_at) "
            "VALUES (?, ?, ?, ?) "
            "ON CONFLICT(shop_id, parent_sku) DO UPDATE SET "
            "unit_cost=excluded.unit_cost, updated_at=excluded.updated_at",
            (shop_id, sku, cost, _now_iso()),
        )
    conn.commit()
    return {"shop_id": shop_id, "parent_sku": sku, "unit_cost": cost}


# ---------------------------------------------------------------------------
# 商品聚合（纯本地，零请求）
# ---------------------------------------------------------------------------
#: 赛狐 ``dxmState`` / ``onlineStatus`` 的取值 → 中文。没命中的原样显示，
#: 免得赛狐新增一个状态就变成空白。
_STATUS_LABEL = {
    "online_amazon": "在售",
    "online": "在售",
    "active": "在售",
    "inactive": "停售",
    "offline": "停售",
    "offline_amazon": "停售",
    "incomplete": "信息不全",
    "incomplete_amazon": "信息不全",
}


def status_label(raw: Any) -> str:
    """把在线状态转成中文；空值给「未知」。"""
    val = str(raw or "").strip()
    if not val:
        return "未知"
    return _STATUS_LABEL.get(val.lower(), val)


def _bigger_image(url: str) -> str:
    """把亚马逊图床的 ``_SL75_`` 换成 ``_SL160_``。

    商品表里存的是列表页缩略图（75px），表格里显示 40px 够用，但点开放大
    就糊了。同一张图的 160px 版本路径完全一致，只改尺寸段，不用二次请求。
    """
    raw = str(url or "").strip()
    if not raw:
        return ""
    for token in ("_SL75_", "_SS75_", "_SX75_", "_SY75_", "_SL100_"):
        if token in raw:
            return raw.replace(token, "_SL160_")
    return raw


def group_products(rows: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """把 ``products`` 明细行聚合成「一个父体一行」。

    父 SKU 为空的行退回 ASIN / MSKU 当 key —— 单体商品没有 parentSku 时
    不能整条丢掉，否则表格里会少品。
    """
    groups: Dict[str, Dict[str, Any]] = {}
    for r in rows or []:
        pkey = str(
            r.get("parent_sku") or r.get("parent_asin") or r.get("asin") or r.get("msku") or ""
        ).strip()
        if not pkey:
            continue
        entry = groups.get(pkey)
        if entry is None:
            entry = groups[pkey] = {
                "parent_sku": pkey,
                "parent_asin": str(r.get("parent_asin") or r.get("asin") or "").strip(),
                "title": str(r.get("clean_zh_name") or "").strip(),
                "raw_title": str(r.get("raw_title") or "").strip(),
                "image_url": "",
                "online_status": str(r.get("online_status") or "").strip(),
                "children": [],
                "prices": [],
                "mskus": [],
            }

        child_asin = str(r.get("asin") or "").strip()
        child_msku = str(r.get("msku") or r.get("sku") or "").strip()
        if child_asin or child_msku:
            entry["children"].append({"asin": child_asin, "msku": child_msku})
        if child_msku and child_msku not in entry["mskus"]:
            entry["mskus"].append(child_msku)

        price = float(r.get("price") or 0)
        if price > 0:
            entry["prices"].append(price)

        if not entry["image_url"] and r.get("image_url"):
            entry["image_url"] = _bigger_image(str(r["image_url"]))
        if not entry["parent_asin"] and r.get("parent_asin"):
            entry["parent_asin"] = str(r["parent_asin"]).strip()
        # 中文名可能只在某个子体上匹配到，取第一个非空
        if not entry["title"] and r.get("clean_zh_name"):
            entry["title"] = str(r["clean_zh_name"]).strip()
        # 日文原名取最短的（列表页常见「标题 + 一堆卖点」的拼接）
        raw = str(r.get("raw_title") or "").strip()
        if raw and (not entry["raw_title"] or len(raw) < len(entry["raw_title"])):
            entry["raw_title"] = raw
        # 父体自身那行的状态更可信
        if str(r.get("item_type") or "") == "父体" and r.get("online_status"):
            entry["online_status"] = str(r["online_status"]).strip()

    out: List[Dict[str, Any]] = []
    for entry in groups.values():
        prices = entry.pop("prices")
        entry["price"] = round(sum(prices) / len(prices), 2) if prices else 0.0
        entry["child_count"] = len(entry["children"])
        entry["msku"] = entry["mskus"][0] if entry["mskus"] else ""
        entry["msku_count"] = len(entry["mskus"])
        entry["status_label"] = status_label(entry["online_status"])
        entry["title"] = entry["title"] or entry["raw_title"] or entry["parent_sku"]
        out.append(entry)

    out.sort(key=lambda x: x["parent_sku"].lower())
    return out


# ---------------------------------------------------------------------------
# 行合成（纯函数，便于单测）
# ---------------------------------------------------------------------------
def build_rows(
    products: Iterable[Dict[str, Any]],
    metrics: Optional[Dict[str, Dict[str, Any]]] = None,
    today_metrics: Optional[Dict[str, Dict[str, Any]]] = None,
    yday_metrics: Optional[Dict[str, Dict[str, Any]]] = None,
    costs: Optional[Dict[str, float]] = None,
    coverage: Optional[Dict[str, Dict[str, Any]]] = None,
    campaign_details: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> List[Dict[str, Any]]:
    """把商品行 + 区间指标 + 今日/昨日 + 成本 + 广告状态合成表格行。

    ``metrics`` 里可能有商品库里已经没有的父体（下架、重上架换了 SKU），
    这些也要补成行 —— 否则「烧了钱但商品下架」的品会从表里消失，正是最该
    关广告的那批。

    ``campaign_details`` 是 ``{父SKU: [活动行]}``（见
    :func:`build_all_campaign_details`）。传了才能算出「开启花费」；
    没传时该字段是 ``None``，前端显示「—」。
    """
    m_all = metrics or {}
    t_all = today_metrics or {}
    y_all = yday_metrics or {}
    cost_map = costs or {}
    cov_map = coverage or {}
    det_map = campaign_details or {}

    rows: List[Dict[str, Any]] = []
    seen = set()

    for p in products or []:
        sku = str(p.get("parent_sku") or "")
        seen.add(sku)
        rows.append(
            _merge_row(
                p, m_all.get(sku, {}), t_all.get(sku, {}), y_all.get(sku, {}),
                cost_map.get(sku, 0.0), cov_map.get(sku),
                # 明细里没有这个父体 = 它一条活动都没有 → 0，不是「没同步」
                det_map.get(sku, []) if campaign_details is not None else None,
            )
        )

    for sku, m in m_all.items():
        if sku in seen:
            continue
        rows.append(
            _merge_row(
                {
                    "parent_sku": sku,
                    "parent_asin": str(m.get("parent_asin") or ""),
                    "title": sku,
                    "raw_title": "",
                    "image_url": "",
                    "online_status": "",
                    "status_label": "不在库",
                    "price": 0.0,
                    "child_count": 0,
                    "msku": "",
                    "msku_count": 0,
                },
                m, t_all.get(sku, {}), y_all.get(sku, {}),
                cost_map.get(sku, 0.0), cov_map.get(sku),
                det_map.get(sku, []) if campaign_details is not None else None,
            )
        )

    return rows


def _merge_row(
    p: Dict[str, Any],
    m: Dict[str, Any],
    t: Dict[str, Any],
    y: Dict[str, Any],
    unit_cost: float,
    coverage: Optional[Dict[str, Any]],
    campaigns: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    qty = int(m.get("qty") or 0)
    orders = int(m.get("orders") or 0)
    ad_cost = round(float(m.get("ad_cost") or 0), 2)
    ad_sales = round(float(m.get("ad_sales") or 0), 2)
    sales = round(float(m.get("sales") or 0), 2)
    price = float(p.get("price") or 0)

    # 报表没给销售额时用「当前售价 × 销量」估算，并打标让前端显示「估算」
    sales_estimated = False
    if sales <= 0 and qty > 0 and price > 0:
        sales = round(price * qty, 2)
        sales_estimated = True

    # 毛利：默认直接用赛狐算好的（销售额 − 广告费 − 平台佣金/配送费），
    # 不再要求用户逐个填成本 —— 一千多个父体根本填不过来。
    # 填了单件成本的，在赛狐毛利基础上再扣掉采购成本（赛狐那边的采购成本
    # 基本都是 0，所以这相当于把「我们自己知道的成本」补进去）。
    cost = float(unit_cost or 0)
    sf_profit = float(m.get("profit") or 0)
    has_sf_profit = bool(m) and (abs(sf_profit) > 0 or float(m.get("sales") or 0) > 0)
    if cost > 0:
        profit = round(sf_profit - cost * max(qty, 0), 2) if has_sf_profit else None
        profit_source = "manual" if has_sf_profit else ""
    else:
        profit = round(sf_profit, 2) if has_sf_profit else None
        profit_source = "sellfox" if has_sf_profit else ""
    profit_rate = round(profit / sales, 4) if (profit is not None and sales > 0) else None

    acos = round(ad_cost / ad_sales, 4) if ad_sales > 0 else None
    tacos = round(ad_cost / sales, 4) if sales > 0 else None

    # 开启花费：只算「现在开着」的活动在**本区间**的花费。整段毛利是累计数
    # （含年初就关掉的活动），单看毛利会以为「亏了一万多，广告还在狂烧」；
    # 把这两列放一起才知道亏的钱到底是哪批活动烧的、现在这批要不要关。
    # campaigns 为 None = 明细还没同步（前端显示「—」）；空列表 = 确实没有活动，就是 0。
    ad_cost_on = None
    if campaigns is not None:
        on_sum = round(
            sum(
                float(c.get("ad_cost") or 0)
                for c in campaigns
                if str(c.get("state") or "").lower() == "enabled"
                # 大杂烩活动（一条挂多个父体）整条花费没法按父体拆，直接不计
                and not c.get("shared")
            ),
            2,
        )
        # 再兜一道上限：活动归属偶尔会认错，绝不能显示「开启花费 > 总花费」。
        ad_cost_on = min(on_sum, ad_cost)

    cov = coverage or {}
    return {
        "parent_sku": p.get("parent_sku") or "",
        "parent_asin": p.get("parent_asin") or "",
        "msku": p.get("msku") or "",
        "msku_count": int(p.get("msku_count") or 0),
        "child_count": int(p.get("child_count") or 0),
        "title": p.get("title") or "",
        "raw_title": p.get("raw_title") or "",
        # 品名：优先用广告活动名里抽出来的（运营手打的短名，比商品库的机翻
        # 标题准），没有活动名时前端退回 ``title``。
        "campaign_title": (cov.get("campaign_title") or "") if cov else "",
        "image_url": p.get("image_url") or "",
        "online_status": p.get("online_status") or "",
        "status_label": p.get("status_label") or status_label(p.get("online_status")),
        "price": round(price, 2),
        # 区间经营数据
        "qty": qty,
        "orders": orders,
        "ad_cost": ad_cost,
        # 只算还开着的活动花了多少（和展开子表里「已开启」那几条的花费一致）
        "ad_cost_on": ad_cost_on,
        "ad_sales": ad_sales,
        "sales": sales,
        "sales_estimated": sales_estimated,
        "sessions": int(m.get("sessions") or 0),
        "cancelled": int(m.get("cancelled") or 0),
        "pending": int(m.get("pending") or 0),
        "acos": acos,
        "tacos": tacos,
        # 今日 / 昨日广告花费
        "today_cost": round(float(t.get("ad_cost") or 0), 2),
        "yday_cost": round(float(y.get("ad_cost") or 0), 2),
        "today_qty": int(t.get("qty") or 0),
        "yday_qty": int(y.get("qty") or 0),
        # 毛利
        "unit_cost": round(cost, 2),
        "profit": profit,
        "profit_rate": profit_rate,
        # 赛狐口径的毛利（未扣采购成本）。前端改成本时以它为基数重算，
        # 不用再打一次接口。
        "profit_base": round(sf_profit, 2) if has_sf_profit else None,
        # sellfox = 直接用赛狐算好的；manual = 在赛狐毛利上又扣了你的单件成本
        "profit_source": profit_source,
        "has_cost": cost > 0,
        # 广告状态（可选，未拉取时为 None）
        "ad_state": (cov.get("state") if cov else None),
        "ad_enabled": bool(cov.get("enabled")) if cov else None,
        "auto_count": int(cov.get("auto_count") or 0) if cov else None,
        "manual_count": int(cov.get("manual_count") or 0) if cov else None,
        "other_count": int(cov.get("other_count") or 0) if cov else None,
        "business_count": int(cov.get("business_count") or 0) if cov else None,
        # 已开启活动总数：前端按这一列排序，单独给个数值字段免得前端到处加
        "ad_total": (
            sum(int(cov.get(k) or 0) for k in ("auto_count", "manual_count", "other_count"))
            if cov else None
        ),
        "campaigns": list(cov.get("campaigns") or []) if cov else [],
        # 数据是否缺失（店铺不在当前账号权限内时会整店为空）
        "has_data": bool(m),
    }


def summarize_rows(rows: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """顶部汇总：多少品、多少有单、多少零单还在烧钱、总花费 / 销售额 / 毛利。

    毛利来自赛狐报表，不再依赖用户填成本，所以这里对所有有毛利的行求和；
    ``with_cost`` 只统计「自己填过单件成本」的品，用来提示覆盖了多少。
    """
    rows = list(rows or [])
    zero = [r for r in rows if r["qty"] <= 0]
    # 出过单但取消的，不算「零单还在烧」：用户说得对，他出过单就不是 0 单那一类。
    # 有效销量仍按亚马逊口径为 0（取消单不计入销量），只是分类上单独看。
    zero_real = [r for r in zero if not (float(r.get("cancelled") or 0) > 0)]
    burn = [r for r in zero_real if r["ad_cost"] > 0]
    cancelled = [r for r in zero if float(r.get("cancelled") or 0) > 0]
    with_cost = [r for r in rows if r.get("has_cost")]
    priced = [r for r in rows if r.get("profit") is not None]
    profit = sum(float(r["profit"]) for r in priced)
    sales = sum(float(r["sales"] or 0) for r in rows)
    return {
        "total": len(rows),
        "sold": len(rows) - len(zero),
        "zero_qty": len(zero_real),
        "cancelled_only": len(cancelled),
        "burn_no_sale": len(burn),
        "wasted_cost": round(sum(float(r["ad_cost"]) for r in burn), 2),
        "total_cost": round(sum(float(r["ad_cost"]) for r in rows), 2),
        "total_sales": round(sales, 2),
        "total_qty": sum(int(r["qty"] or 0) for r in rows),
        "with_cost": len(with_cost),
        "profit": round(profit, 2) if priced else None,
        "profit_rate": round(profit / sales, 4) if (priced and sales > 0) else None,
        "today_cost": round(sum(float(r["today_cost"] or 0) for r in rows), 2),
        "yday_cost": round(sum(float(r["yday_cost"] or 0) for r in rows), 2),
    }


# ---------------------------------------------------------------------------
# 取数编排
# ---------------------------------------------------------------------------
def _day_metrics(shop_id: str, day: str, refresh: bool) -> Dict[str, Any]:
    """单日指标（今日 / 昨日广告花费用），带缓存。

    单日区间是最常被复用的：不管用户选哪个时间范围，今日和昨日都要显示。
    所以单独存一份，切区间时不用重抓。
    """
    if not refresh:
        hit = cache_get(shop_id, day, day)
        if hit:
            return hit
    data = ps.fetch_shop_metrics_range(shop_id, day, day)
    payload = {
        "shop_id": shop_id,
        "range": data["range"],
        "metrics": data["metrics"],
        "summary": data["summary"],
        "no_data": data["no_data"],
        "qty_source": data["qty_source"],
    }
    cache_put(shop_id, day, day, payload)
    return payload


def load_board(
    shop_id: str,
    start: str,
    end: str,
    refresh: bool = False,
    with_coverage: bool = False,
    coverage: Optional[Dict[str, Any]] = None,
    campaign_details: Optional[Dict[str, List[Dict[str, Any]]]] = None,
) -> Dict[str, Any]:
    """组装产品总览页需要的全部数据。

    Args:
        shop_id: 店铺 ID。
        start / end: 闭区间日期。
        refresh: 忽略缓存重新打接口。
        with_coverage: 是否顺带算「有没有开着广告」。这一步要拉全店活动 +
            广告商品，慢（成熟店铺 1~2 分钟），所以默认不做，只在用户点
            「读取广告状态」或执行批量关广告时才触发。
        coverage: 已经算好的 ``{父SKU: {...}}``。传了就直接用，不再打接口 ——
            主程序那边有 10 分钟缓存的 ``_load_coverage``，产品总览复用它，
            用户重复点「读取广告状态」或切回本页时就不用再等一分多钟。
        campaign_details: 已经分好父体的活动明细 ``{父SKU: [活动行]}``，
            用来算「开启花费」（只统计 state=enabled 的活动）。不传则该列
            为 ``None``，前端显示「—」。

    Returns:
        ``{"ok", "shop_id", "range", "rows", "summary", "sources", "warnings"}``
    """
    import contextlib

    from core import sellfox_client as sf

    start = str(start or "").strip()
    end = str(end or "").strip()
    if not shop_id:
        return {"ok": False, "error": "缺少 shop_id", "rows": [], "summary": None}
    if not start or not end:
        return {"ok": False, "error": "缺少时间区间", "rows": [], "summary": None}

    products = group_products(db.get_products_by_shop(shop_id))
    if not products:
        return {
            "ok": False,
            "error": "本地库暂无该店铺商品，请先到「同步与设置」同步商品",
            "shop_id": shop_id,
            "rows": [],
            "summary": None,
        }

    today = datetime.date.today().isoformat()
    yday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

    warnings: List[str] = []
    sources: Dict[str, Any] = {}

    # ---- 主区间 ----
    cached = None if refresh else cache_get(shop_id, start, end)
    if cached:
        main = cached
        sources["range"] = "cache"
    else:
        if not sf.has_valid_cookies():
            return {
                "ok": False,
                "error": "赛狐 Cookie 未配置或已过期，无法读取销量与广告花费",
                "shop_id": shop_id,
                "rows": [],
                "summary": None,
            }
        shop = db.get_shop(shop_id) or {}
        acc_id = shop.get("account_id") or ""
        ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
        try:
            with ctx:
                data = ps.fetch_shop_metrics_range(shop_id, start, end)
        except Exception as exc:  # noqa: BLE001 - 失败要能降级成「无数据」而不是白屏
            return {
                "ok": False,
                "error": f"读取赛狐经营数据失败：{exc}",
                "shop_id": shop_id,
                "rows": [],
                "summary": None,
            }
        main = {
            "shop_id": shop_id,
            "range": data["range"],
            "metrics": data["metrics"],
            "summary": data["summary"],
            "no_data": data["no_data"],
            "qty_source": data["qty_source"],
        }
        cache_put(shop_id, start, end, main)
        sources["range"] = "live"

    # ---- 今日 / 昨日（区间本身就是那一天时直接复用，不再多打两次） ----
    if start == end == today:
        today_m = main
        sources["today"] = "range"
    else:
        try:
            today_m = _day_metrics(shop_id, today, refresh)
            sources["today"] = "cache" if today_m.get("cached") else "live"
        except Exception as exc:  # noqa: BLE001 - 今日拉不到不影响主表
            today_m = {"metrics": {}}
            warnings.append(f"今日广告花费读取失败：{exc}")

    if start == end == yday:
        yday_m = main
        sources["yday"] = "range"
    else:
        try:
            yday_m = _day_metrics(shop_id, yday, refresh)
            sources["yday"] = "cache" if yday_m.get("cached") else "live"
        except Exception as exc:  # noqa: BLE001
            yday_m = {"metrics": {}}
            warnings.append(f"昨日广告花费读取失败：{exc}")

    # ---- 广告状态（可选） ----
    cov_map: Dict[str, Any] = {}
    if coverage:
        # 调用方已经把带缓存的覆盖结果算好了，直接用，不再打一次接口
        cov_map = coverage
        sources["coverage"] = "cache"
    elif with_coverage:
        try:
            from core import ad_coverage

            parents = db.get_parent_sku_map(shop_id)
            shop = db.get_shop(shop_id) or {}
            acc_id = shop.get("account_id") or ""
            ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()
            with ctx:
                cov = ad_coverage.fetch_coverage(shop_id, parents, days=60)
            cov_map = cov.get("coverage") or {}
            sources["coverage"] = "live"
        except Exception as exc:  # noqa: BLE001 - 广告状态读不到不影响经营数据
            warnings.append(f"广告状态读取失败：{exc}")
            sources["coverage"] = "error"

    if main.get("no_data"):
        warnings.append("赛狐该区间一行都没返回：可能是店铺不在当前登录账号权限内")

    rows = build_rows(
        products,
        metrics=main.get("metrics") or {},
        today_metrics=today_m.get("metrics") or {},
        yday_metrics=yday_m.get("metrics") or {},
        costs=get_costs(shop_id),
        coverage=cov_map or None,
        campaign_details=campaign_details,
    )

    return {
        "ok": True,
        "shop_id": shop_id,
        "range": {"start": start, "end": end, "days": ps._span_days(start, end)},
        "qty_source": main.get("qty_source") or "order",
        "generated_at": _now_iso(),
        "sources": sources,
        "warnings": warnings,
        "rows": rows,
        "summary": summarize_rows(rows),
        "cached": bool(cached),
    }


# ---------------------------------------------------------------------------
# 父体 → 广告活动明细（展开行用）
# ---------------------------------------------------------------------------
#: 全店活动列表缓存。展开某个父体要看它有哪些活动，但赛狐没有「按父体查
#: 活动」的接口，只能拉全店再按活动名匹配。成熟店铺 2000+ 活动拉一次要
#: 几秒，所以缓存 5 分钟：连续展开十几个父体只打一次接口。
_CAMPAIGN_CACHE: Dict[str, tuple] = {}
_CAMPAIGN_TTL = 300

_STATE_LABEL = {"enabled": "已开启", "paused": "已暂停", "archived": "已归档"}
_TYPE_LABEL = {"auto": "自动", "manual": "手动"}


def _shop_campaigns(
    shop_id: str, start: str, end: str, refresh: bool = False
) -> tuple:
    """取全店活动列表 + ``{campaignId: 内部id}``，带 5 分钟缓存。"""
    import time

    from core import sellfox_client as sf

    now = time.time()
    hit = _CAMPAIGN_CACHE.get(shop_id)
    if hit and not refresh and now - hit[0] < _CAMPAIGN_TTL:
        return hit[1], hit[2]

    campaigns = sf.fetch_all_campaigns(
        shop_id, start, end, status_list=["enabled", "paused"]
    )
    internal: Dict[str, str] = {}
    for camp in campaigns:
        cid = str(camp.get("campaignId") or "")
        iid = str(camp.get("id") or "")
        if cid and iid:
            internal[cid] = iid
    _CAMPAIGN_CACHE[shop_id] = (now, campaigns, internal)
    return campaigns, internal


def clear_campaign_cache(shop_id: str = "") -> None:
    """作废活动列表缓存（改过状态后调用）。"""
    if shop_id:
        _CAMPAIGN_CACHE.pop(shop_id, None)
    else:
        _CAMPAIGN_CACHE.clear()


def _campaign_row(cfg: Dict[str, Any]) -> Dict[str, Any]:
    """把 ad_copy 的配置字典转成前端展开行要的一行。

    单独抽出来是为了能脱网单测：ACOS / ROAS 在没出单时必须是 None，
    返回 0 会让人误以为「ACOS 极低、这条广告表现很好」，正好相反。
    """
    perf = cfg.get("performance") or {}
    state = str(cfg.get("state") or "").lower()
    ttype = str(cfg.get("targeting_type") or "").lower()
    ad_sales = float(perf.get("ad_sales") or 0)
    return {
        "campaign_id": str(cfg.get("campaign_id") or ""),
        "name": cfg.get("name") or "",
        "state": state,
        "state_label": _STATE_LABEL.get(state, state or "未知"),
        "type_label": _TYPE_LABEL.get(ttype, "其他"),
        "targeting_type": ttype,
        "strategy": cfg.get("strategy") or "",
        "daily_budget": cfg.get("daily_budget") or "",
        "default_bid": cfg.get("default_bid") or "",
        "product_count": len(cfg.get("products") or []),
        "keyword_count": len(cfg.get("keywords") or []),
        "targeting_count": len(cfg.get("targetings") or []),
        "impressions": int(perf.get("impressions") or 0),
        "clicks": int(perf.get("clicks") or 0),
        "ad_cost": round(float(perf.get("ad_cost") or 0), 2),
        "ad_orders": int(perf.get("ad_orders") or 0),
        "ad_sales": round(ad_sales, 2),
        "acos": round(float(perf.get("acos") or 0), 4) if ad_sales > 0 else None,
        "roas": round(float(perf.get("roas") or 0), 2) if ad_sales > 0 else None,
        "config_note": cfg.get("config_note") or "",
    }


def load_parent_campaigns(
    shop_id: str,
    parent_sku: str,
    start: str,
    end: str,
    refresh: bool = False,
) -> Dict[str, Any]:
    """返回某个父体在区间内的全部广告活动（含配置、花费、状态）。

    和「出单复制广告」用的是同一套配置抽取（:func:`core.ad_copy.build_campaign_index`），
    区别只是这里不要求父体出单 —— 没出单但开着广告的品，恰恰是最该看的。
    """
    import contextlib

    from core import ad_copy as adc
    from core import sellfox_client as sf

    sku = str(parent_sku or "").strip()
    if not sku:
        return {"ok": False, "error": "缺少 parent_sku", "campaigns": []}

    parents = db.get_parent_sku_map(shop_id)
    if sku not in parents:
        return {"ok": False, "error": f"本地库没有父 SKU「{sku}」", "campaigns": []}

    shop = db.get_shop(shop_id) or {}
    acc_id = str(shop.get("account_id") or "")
    ctx = sf.use_account(acc_id) if acc_id else contextlib.nullcontext()

    with ctx:
        campaigns, _internal = _shop_campaigns(shop_id, start, end, refresh)
        mine = [
            c for c in campaigns
            if adc.parent_from_campaign_name(
                str(c.get("name") or c.get("campaignName") or ""), [sku]
            ) == sku
        ]
        if not mine:
            return {"ok": True, "parent_sku": sku, "campaigns": [], "total": 0}

        cids = [str(c.get("campaignId") or "") for c in mine]
        cids = [c for c in cids if c]
        ad_products = sf.fetch_ad_products(
            shop_id=shop_id, campaign_ids=cids, start_date=start, end_date=end
        )
        try:
            search_rows = sf.fetch_search_terms(shop_id, cids, start, end, "searchKeyword")
        except Exception:  # noqa: BLE001 - 搜索词拉不到就少几个字段，不该整行失败
            search_rows = []

    index = adc.build_campaign_index(
        mine, ad_products, search_rows, {sku: parents.get(sku, [])}
    )
    out: List[Dict[str, Any]] = []
    for cfg in (index.get(sku) or {}).values():
        out.append(_campaign_row(cfg))

    # 花费高的排前面：用户展开就是为了看哪条在烧钱
    out.sort(key=lambda c: (-c["ad_cost"], c["name"]))
    return {
        "ok": True,
        "parent_sku": sku,
        "campaigns": out,
        "total": len(out),
        "enabled": sum(1 for c in out if c["state"] == "enabled"),
    }




# ---------------------------------------------------------------------------
# 全店广告活动明细（v2.25.1）：一次 sync，展开行本地秒开
# ---------------------------------------------------------------------------
#: 全店活动明细磁盘缓存。key = 店铺|起|止，值 = (时间戳, {父SKU: [活动行]})
_CAMPAIGN_DETAILS_DISK_TTL = 1800        # 30 分钟，和广告状态快照保持一致


def _campaign_details_path(shop_id: str, start: str, end: str) -> str:
    from core.paths import DATA_DIR

    safe = f"{shop_id}_{start}_{end}".replace("/", "-")
    return os.path.join(DATA_DIR, "cache", f"board_campaign_details_{safe}.json")


def _load_campaign_details(
    shop_id: str, start: str, end: str, refresh: bool = False
) -> Optional[Dict[str, Any]]:
    import json
    import time

    path = _campaign_details_path(shop_id, start, end)
    if not refresh and os.path.exists(path):
        try:
            if time.time() - os.path.getmtime(path) <= _CAMPAIGN_DETAILS_DISK_TTL:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and data.get("ok") and data.get("by_parent"):
                    return data
        except Exception:  # noqa: BLE001 - 快照坏了就重新拉
            pass
    return None


def _save_campaign_details(
    shop_id: str, start: str, end: str, payload: Dict[str, Any]
) -> None:
    import json

    try:
        path = _campaign_details_path(shop_id, start, end)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:  # noqa: BLE001 - 写不进去不影响使用
        pass


def build_all_campaign_details(
    shop_id: str,
    start: str,
    end: str,
    refresh: bool = False,
    coverage: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """一次拉全店活动明细，按父 SKU 分好，落本地快照（v2.25.1）。

    赛狐 ``campaign/getAllCampaignData`` 每条活动本身就带 ``adCost`` /
    ``adOrderNum`` / ``adSale`` / 曝光点击，所以展开行要的所有数字都在这一份
    列表里。**不需要**再逐父体去拉广告商品和搜索词 —— 那正是以前「点一行等
    十几秒」的原因。

    父体归属：优先用覆盖率里已经算好的 ``enabled_campaign_ids``；其余按活动名
    开头的父 SKU 认领（实测店铺 3510 条活动全部以父 SKU 开头）。

    Returns:
        ``{"ok", "by_parent": {父SKU: [活动行]}, "total", "cached",
        "generated_at"}``
    """
    import contextlib
    import datetime

    from core import ad_copy as adc
    from core import ad_coverage
    from core import sellfox_client as sf

    shop_id = str(shop_id or "").strip()
    start = str(start or "").strip()
    end = str(end or "").strip()
    if not shop_id or not start or not end:
        return {"ok": False, "error": "缺少 shop_id / 起止日期", "by_parent": {}}

    hit = _load_campaign_details(shop_id, start, end, refresh)
    if hit:
        return {**hit, "cached": True}

    parents = db.get_parent_sku_map(shop_id)
    if not parents:
        return {"ok": False, "error": "本地库暂无该店铺商品", "by_parent": {}}

    shop = db.get_shop(shop_id) or {}
    acc = str(shop.get("account_id") or "")
    ctx = sf.use_account(acc) if acc else contextlib.nullcontext()
    try:
        with ctx:
            campaigns = sf.fetch_all_campaigns(
                shop_id, start, end,
                status_list=["enabled", "paused", "archived"],
            )
    except Exception as exc:  # noqa: BLE001 - 拉不到就降级成空，不让整页白屏
        return {
            "ok": False,
            "error": f"读取全店广告活动失败：{exc}",
            "by_parent": {},
        }

    # campaignId → 父体：覆盖率里已算好的最准
    owners: Dict[str, set] = {}
    shared_ids: set = set()
    for sku, info in (coverage or {}).items():
        info = info or {}
        for cid in info.get("enabled_campaign_ids") or []:
            owners.setdefault(str(cid), set()).add(str(sku))
        shared_ids.update(str(c) for c in (info.get("shared_campaign_ids") or []))
    # 其余按活动名前缀认领
    for camp in campaigns:
        cid = str(camp.get("campaignId") or "")
        if not cid or cid in owners:
            continue
        name = str(camp.get("name") or camp.get("campaignName") or "")
        sku = adc.parent_from_campaign_name(name, parents.keys())
        if sku:
            owners.setdefault(cid, set()).add(sku)

    owner = {cid: sorted(skus)[0] for cid, skus in owners.items() if skus}
    # 一条活动挂超过 N 个父体就是「大杂烩」：名字是批次名、花费也没法按父体
    # 拆。用户明确说这类可以直接忽略，所以不参与品名、条数和「开启花费」。
    shared_ids.update(
        cid for cid, skus in owners.items()
        if len(skus) > ad_coverage.SHARED_CAMPAIGN_PARENT_LIMIT
    )

    def _f(value: Any, cast=float) -> Any:
        try:
            return cast(value)
        except (TypeError, ValueError):
            return cast(0)

    by_parent: Dict[str, List[Dict[str, Any]]] = {}
    for camp in campaigns:
        cid = str(camp.get("campaignId") or "")
        if cid in shared_ids:
            continue
        sku = owner.get(cid)
        if not sku or sku not in parents:
            continue
        state = str(camp.get("state") or "").strip().lower()
        ttype = str(camp.get("targetingType") or camp.get("campaignTargetingType") or "").lower()
        ad_sales = round(_f(camp.get("adSale")), 2)
        ad_cost = round(_f(camp.get("adCost")), 2)
        by_parent.setdefault(sku, []).append({
            "campaign_id": cid,
            "parent_sku": sku,
            "name": str(camp.get("name") or camp.get("campaignName") or ""),
            "state": state,
            "state_label": _STATE_LABEL.get(state, state or "未知"),
            "type_label": _TYPE_LABEL.get(ttype, "其他"),
            "targeting_type": ttype,
            # 大杂烩活动：一条挂多个父体，花费不按父体拆，前端不计入「开启花费」
            "shared": cid in shared_ids,
            "parent_count": len(owners.get(cid) or ()),
            "daily_budget": str(camp.get("dailyBudget") or ""),
            "impressions": int(_f(camp.get("impressions"), int)),
            "clicks": int(_f(camp.get("clicks"), int)),
            "ad_cost": ad_cost,
            "ad_orders": int(_f(camp.get("adOrderNum"), int)),
            "ad_sales": ad_sales,
            "acos": round(ad_cost / ad_sales, 4) if ad_sales > 0 else None,
            "roas": round(ad_sales / ad_cost, 2) if ad_cost > 0 else None,
        })

    for rows in by_parent.values():
        # 花费高的排前面：用户展开就是为了看哪条在烧钱；已开启的排更前
        rows.sort(key=lambda r: (r["state"] != "enabled", -r["ad_cost"], r["name"]))

    total = sum(len(v) for v in by_parent.values())
    payload = {
        "ok": True,
        "by_parent": by_parent,
        "total": total,
        "campaigns_fetched": len(campaigns),
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
    }
    _save_campaign_details(shop_id, start, end, payload)
    return {**payload, "cached": False}
