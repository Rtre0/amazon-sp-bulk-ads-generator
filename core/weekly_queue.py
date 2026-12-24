# -*- coding: utf-8 -*-
"""每周预筛队列（只读，不改广告）。

按 SOP v2 的阈值，从本地数据里跑出「每周待人工审批」的清单：

1. 失血搜索词      —— 窗口内 0 单且花费 ≥ 0.8 倍单件毛利；或单次出单但 ACOS 爆表
2. 预算受限赢家    —— 已开启活动，ACOS ≤ 目标且日预算消耗 ≥ 80%（附 TACOS / 自然占比）
3. 死活动          —— 30 天 0 曝光；或 14 天 0 单且花费 ≥ 2 倍毛利
4. 新出单词待收割  —— 自动/广泛/短语里出单达标（≥2 单，或 1 单且 ACOS ≤ 目标×1.2），尚未有 Exact
5. TACOS 观察      —— ACOS 超标但 TACOS 达标（别误杀）；低 ACOS 但自然销售占比高（别乱加预算）

口径
----
- 数据窗口：D-16 ~ D-3（默认 14 天，剔除最近 3 天归因期），按本地搜索词报表最新日期截断；
- 单件毛利：优先取「产品总览缓存」里该父体的 利润÷销量；没有缓存的按 售价×默认毛利率（25%）估算并标记；
- 目标 ACOS：优先 毛利率×0.65（夹在 8%~50%），否则 25%；
- 本模块只读：只做 SELECT 与读本地缓存文件，不写库、不调接口、不改任何广告。
"""

from __future__ import annotations

import datetime
import glob
import json
import os
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import database as db
from core import paths

# ---- 默认阈值（与 SOP v2 第 05 节速查卡一致） ----
DEFAULT_DAYS = 14
DEFAULT_ATTRIBUTION_DAYS = 3
DEFAULT_MARGIN = 0.25
DEFAULT_TARGET_ACOS = 0.25

SPEND_RATIO_LINE = 0.8          # 相关词 0 单：花费 ≥ 0.8 倍毛利 → 进入降价/否词评估
PROTECT_ORDERS = 2              # 出单 ≥ 2 次 → 保护
PROTECT_ACOS_MULT = 1.2         # 或 单次出单且 ACOS ≤ 目标×1.2 → 保护
BAD_SINGLE_MULT = 2.0           # 单次出单但 ACOS 爆表：花费 ≥ 2 倍毛利 → 不保护
DEAD_SPEND_MULT = 2.0           # 14 天 0 单且花费 ≥ 2 倍毛利 → 暂停候选
BUDGET_UTIL_LINE = 0.8          # 日预算消耗 ≥ 80% 且 ACOS 达标 → 预算受限赢家
DEAD_NO_EXPOSURE_DAYS = 30      # 30 天 0 曝光 → 暂停候选
TACOS_BAD_MULT = 1.3            # ACOS / TACOS 超过目标 1.3 倍视为超标
TACOS_PROTECT_NATURAL = 0.4     # 自然销售占比 ≥ 40% 才认为自然单在托底
HARVEST_NATURAL = 0.7           # 自然销售占比 ≥ 70% 视为收割型

_HARVEST_MATCH_TYPES = {
    "close_match", "loose_match", "substitutes", "complements",
    "broad", "phrase", "theme", "auto",
}
_NON_HARVEST_MATCH_TYPES = {"exact", "category", "asinsameas", "asinexpandedfrom"}

_DETAIL_FILE_RE = re.compile(
    r"^board_campaign_details_(\d+)_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.json$"
)
_NAME_DATE_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _num(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _int(value: Any) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return 0


def _r2(value: Any) -> float:
    return round(_num(value), 2)


def _r4(value: Any) -> float:
    return round(_num(value), 4)


def _parse_date(value: Any) -> Optional[datetime.date]:
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return datetime.date.fromisoformat(text)
    except ValueError:
        return None


def _name_date(name: Any) -> Optional[datetime.date]:
    """从活动名里抽日期（``20261218`` / ``2026-12-18``）；抽不到返回 None。"""
    m = _NAME_DATE_RE.search(str(name or ""))
    if not m:
        return None
    try:
        return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


def resolve_window(
    conn: Any,
    today: Optional[datetime.date] = None,
    days: int = DEFAULT_DAYS,
    attribution_days: int = DEFAULT_ATTRIBUTION_DAYS,
) -> Dict[str, Any]:
    """算出预筛窗口：默认 D-16 ~ D-3，并按本地搜索词数据的最新日期截断。

    返回 ``{start, end, days, attribution_days, today, data_max_date, note}``。
    """
    today = today or datetime.date.today()
    days = max(1, int(days or DEFAULT_DAYS))
    attribution_days = max(0, int(attribution_days or 0))

    data_max = ""
    try:
        row = conn.execute(
            "SELECT MAX(report_date) AS m FROM ad_search_terms_daily"
        ).fetchone()
        if row is not None:
            data_max = str((row["m"] if hasattr(row, "keys") else row[0]) or "")
    except Exception:  # noqa: BLE001 - 表不存在时退回纯日期窗口
        data_max = ""

    max_date = _parse_date(data_max)
    end = today - datetime.timedelta(days=attribution_days)
    if max_date is not None and max_date < end:
        end = max_date
    start = end - datetime.timedelta(days=days - 1)

    note = f"窗口 {start.isoformat()} ~ {end.isoformat()}（{days} 天，剔除最近 {attribution_days} 天归因期）"
    if max_date is not None and max_date < today - datetime.timedelta(days=attribution_days):
        note += f"；本地搜索词数据最新到 {max_date.isoformat()}，已按数据截止日截断"
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "days": days,
        "attribution_days": attribution_days,
        "today": today.isoformat(),
        "data_max_date": max_date.isoformat() if max_date else "",
        "note": note,
    }


# ---------------------------------------------------------------------------
# 本地数据读取（全部只读）
# ---------------------------------------------------------------------------
def _load_parent_lookup(conn: Any) -> Tuple[Dict[Tuple[str, str], str], Dict[str, float]]:
    """``(shop_id, sku/msku) -> 父 SKU``、``(shop_id, asin) -> 父 SKU`` 与售价表。"""
    sku_map: Dict[Tuple[str, str], str] = {}
    asin_map: Dict[Tuple[str, str], str] = {}
    prices: Dict[Tuple[str, str], float] = {}
    try:
        rows = conn.execute(
            "SELECT shop_id, parent_sku, msku, sku, asin, price FROM products"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return {}, {}
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        shop_id = str(d.get("shop_id") or "")
        parent = str(d.get("parent_sku") or "").strip()
        if not shop_id or not parent:
            continue
        for key in (d.get("msku"), d.get("sku")):
            val = str(key or "").strip().upper()
            if val:
                sku_map.setdefault((shop_id, val), parent)
        asin = str(d.get("asin") or "").strip().upper()
        if asin:
            asin_map.setdefault((shop_id, asin), parent)
        price = _num(d.get("price"))
        if price > 0:
            key = (shop_id, parent)
            if price > prices.get(key, 0):
                prices[key] = price
    return {"sku": sku_map, "asin": asin_map}, prices


def _shop_names(conn: Any) -> Dict[str, str]:
    out: Dict[str, str] = {}
    try:
        for r in conn.execute("SELECT shop_id, shop_name FROM shops"):
            d = dict(r) if hasattr(r, "keys") else {}
            out[str(d.get("shop_id") or "")] = str(d.get("shop_name") or "")
    except Exception:  # noqa: BLE001
        pass
    return out


def _load_board_metrics(
    conn: Any,
    shop_ids: Optional[Iterable[str]] = None,
    margin: float = DEFAULT_MARGIN,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """从 ``product_board_cache`` 读最近一份「有指标」的缓存，算单件毛利 / 目标 ACOS / TACOS。

    返回 ``(parent_fin, board_meta)``：
    - parent_fin[(shop_id, parent_sku)] = {unit_profit, estimated, profit_rate,
      target_acos, tacos, natural_share, acos, ad_cost, sales, period_start, period_end}
    - board_meta[shop_id] = {period_start, period_end, period_days, generated_at}
    """
    wanted = {str(s) for s in (shop_ids or []) if str(s)}
    rows = []
    try:
        rows = conn.execute(
            "SELECT shop_id, start_date, end_date, payload, generated_at "
            "FROM product_board_cache ORDER BY generated_at DESC"
        ).fetchall()
    except Exception:  # noqa: BLE001 - 老库没有缓存表
        rows = []

    # 每个店铺选：最新、指标非空、区间 ≥ 7 天的缓存；否则退而求其次选任意有指标的
    picked: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        shop_id = str(d.get("shop_id") or "")
        if wanted and shop_id not in wanted:
            continue
        if shop_id in picked and picked[shop_id].get("good"):
            continue
        try:
            payload = json.loads(d.get("payload") or "{}")
        except (TypeError, ValueError):
            continue
        metrics = payload.get("metrics") or {}
        if not metrics:
            continue
        rng = payload.get("range") or {}
        start = str(rng.get("start") or d.get("start_date") or "")
        end = str(rng.get("end") or d.get("end_date") or "")
        s_d, e_d = _parse_date(start), _parse_date(end)
        period_days = (e_d - s_d).days + 1 if s_d and e_d else 0
        good = period_days >= 7
        if shop_id in picked and not good:
            continue
        picked[shop_id] = {
            "metrics": metrics,
            "period_start": start,
            "period_end": end,
            "period_days": period_days,
            "generated_at": str(d.get("generated_at") or ""),
            "good": good,
        }
        if all(v.get("good") for v in picked.values()) and len(picked) >= len(wanted or picked):
            # 已经全部选到合适区间，但还要继续扫同店更早的行没意义了
            pass

    parent_fin: Dict[Tuple[str, str], Dict[str, Any]] = {}
    board_meta: Dict[str, Dict[str, Any]] = {}
    for shop_id, info in picked.items():
        board_meta[shop_id] = {
            "period_start": info["period_start"],
            "period_end": info["period_end"],
            "period_days": info["period_days"],
            "generated_at": info["generated_at"],
        }
        for parent, m in (info["metrics"] or {}).items():
            if not isinstance(m, dict):
                continue
            qty = _int(m.get("qty"))
            sales = _num(m.get("sales"))
            ad_cost = _num(m.get("ad_cost"))
            ad_sales = _num(m.get("ad_sales"))
            profit = m.get("profit")
            unit_profit = None
            estimated = True
            if qty > 0 and profit is not None:
                up = _num(profit) / qty
                if up > 0:
                    unit_profit = up
                    estimated = False
            profit_rate = None
            if sales > 0 and profit is not None:
                profit_rate = _num(profit) / sales
            target_acos = None
            if profit_rate is not None and profit_rate > 0:
                target_acos = _clamp(profit_rate * 0.65, 0.08, 0.5)
            tacos = (ad_cost / sales) if sales > 0 else None
            natural_share = None
            if sales > 0:
                natural_share = _clamp(1.0 - (ad_sales / sales), 0.0, 1.0)
            acos = (ad_cost / ad_sales) if ad_sales > 0 else None
            parent_fin[(shop_id, str(parent))] = {
                "unit_profit": unit_profit,
                "estimated": estimated,
                "profit_rate": profit_rate,
                "target_acos": target_acos,
                "tacos": tacos,
                "natural_share": natural_share,
                "acos": acos,
                "ad_cost": ad_cost,
                "ad_sales": ad_sales,
                "sales": sales,
                "qty": qty,
                "period_start": info["period_start"],
                "period_end": info["period_end"],
                "period_days": info["period_days"],
            }
    return parent_fin, board_meta


def _load_campaign_details(
    cache_dir: Optional[str] = None,
    shop_ids: Optional[Iterable[str]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """读最新的 ``board_campaign_details_*.json`` 缓存（活动状态 / 预算 / 父体 / 周期表现）。"""
    cache_dir = cache_dir or os.path.join(paths.DATA_DIR, "cache")
    wanted = {str(s) for s in (shop_ids or []) if str(s)}
    best: Dict[str, Dict[str, Any]] = {}
    try:
        files = glob.glob(os.path.join(cache_dir, "board_campaign_details_*.json"))
    except Exception:  # noqa: BLE001
        files = []
    for path in files:
        m = _DETAIL_FILE_RE.match(os.path.basename(path))
        if not m:
            continue
        shop_id, start, end = m.group(1), m.group(2), m.group(3)
        if wanted and shop_id not in wanted:
            continue
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:  # noqa: BLE001
            continue
        generated = str(data.get("generated_at") or "")
        prev = best.get(shop_id)
        if prev and prev["generated_at"] >= generated:
            continue
        best[shop_id] = {
            "generated_at": generated,
            "period_start": start,
            "period_end": end,
            "data": data,
        }

    campaigns: Dict[str, Dict[str, Any]] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    for shop_id, info in best.items():
        start, end = info["period_start"], info["period_end"]
        s_d, e_d = _parse_date(start), _parse_date(end)
        period_days = (e_d - s_d).days + 1 if s_d and e_d else 0
        meta[shop_id] = {
            "generated_at": info["generated_at"],
            "period_start": start,
            "period_end": end,
            "period_days": period_days,
        }
        for parent, arr in ((info["data"].get("by_parent") or {}).items()):
            for x in arr or []:
                cid = str(x.get("campaign_id") or "")
                if not cid:
                    continue
                campaigns[cid] = {
                    "campaign_id": cid,
                    "shop_id": shop_id,
                    "parent_sku": str(x.get("parent_sku") or parent or ""),
                    "name": str(x.get("name") or ""),
                    "state": str(x.get("state") or "").strip().lower(),
                    "daily_budget": _num(x.get("daily_budget")),
                    "shared": bool(x.get("shared")) or _int(x.get("parent_count")) > 1,
                    "parent_count": _int(x.get("parent_count")) or 1,
                    "impressions": _int(x.get("impressions")),
                    "clicks": _int(x.get("clicks")),
                    "ad_cost": _num(x.get("ad_cost")),
                    "ad_orders": _int(x.get("ad_orders")),
                    "ad_sales": _num(x.get("ad_sales")),
                    "type_label": str(x.get("type_label") or ""),
                    "targeting_type": str(x.get("targeting_type") or ""),
                    "period_start": start,
                    "period_end": end,
                    "period_days": period_days,
                    "generated_at": info["generated_at"],
                }
    return campaigns, meta


def _campaign_metrics(conn: Any, start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """区间内每个活动的花费 / 订单 / 曝光 / 点击（搜索词表 + 商品投放表合计）。"""
    out: Dict[str, Dict[str, Any]] = defaultdict(
        lambda: {"impressions": 0, "clicks": 0, "ad_cost": 0.0, "ad_orders": 0, "ad_sales": 0.0}
    )
    for table in ("ad_search_terms_daily", "ad_search_asin_daily"):
        try:
            rows = conn.execute(
                f"SELECT campaign_id, SUM(impressions) AS imp, SUM(clicks) AS clicks, "
                f"SUM(ad_cost) AS cost, SUM(ad_orders) AS orders, SUM(ad_sales) AS sales "
                f"FROM {table} WHERE report_date BETWEEN ? AND ? GROUP BY campaign_id",
                (start, end),
            ).fetchall()
        except Exception:  # noqa: BLE001
            continue
        for r in rows:
            d = dict(r) if hasattr(r, "keys") else {}
            cid = str(d.get("campaign_id") or "")
            if not cid:
                continue
            x = out[cid]
            x["impressions"] += _int(d.get("imp"))
            x["clicks"] += _int(d.get("clicks"))
            x["ad_cost"] += _num(d.get("cost"))
            x["ad_orders"] += _int(d.get("orders"))
            x["ad_sales"] += _num(d.get("sales"))
    return dict(out)


def _search_term_groups(
    conn: Any,
    start: str,
    end: str,
    campaigns: Dict[str, Dict[str, Any]],
    lookup: Dict[str, Dict[Tuple[str, str], str]],
) -> List[Dict[str, Any]]:
    """按 ``(shop_id, search_term, campaign_id)`` 聚合搜索词报表。"""
    try:
        rows = conn.execute(
            "SELECT report_date, shop_id, shop_name, campaign_id, campaign_name, "
            "search_term, match_type, impressions, clicks, ad_cost, ad_orders, ad_sales, "
            "asin, msku FROM ad_search_terms_daily WHERE report_date BETWEEN ? AND ?",
            (start, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    groups: Dict[Tuple[str, str, str], Dict[str, Any]] = {}
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        shop_id = str(d.get("shop_id") or "")
        term = str(d.get("search_term") or "").strip()
        cid = str(d.get("campaign_id") or "")
        if not shop_id or not term:
            continue
        key = (shop_id, term, cid)
        g = groups.get(key)
        if g is None:
            g = {
                "shop_id": shop_id,
                "shop_name": str(d.get("shop_name") or ""),
                "search_term": term,
                "campaign_id": cid,
                "campaign_name": str(d.get("campaign_name") or ""),
                "match_type": str(d.get("match_type") or "").strip().lower(),
                "impressions": 0,
                "clicks": 0,
                "ad_cost": 0.0,
                "ad_orders": 0,
                "ad_sales": 0.0,
                "_parents": set(),
                "_last_date": "",
            }
            groups[key] = g
        g["impressions"] += _int(d.get("impressions"))
        g["clicks"] += _int(d.get("clicks"))
        g["ad_cost"] += _num(d.get("ad_cost"))
        g["ad_orders"] += _int(d.get("ad_orders"))
        g["ad_sales"] += _num(d.get("ad_sales"))
        if str(d.get("report_date") or "") > g["_last_date"]:
            g["_last_date"] = str(d.get("report_date") or "")
        # 父体归属：优先活动缓存，其次 msku / asin 映射
        meta = campaigns.get(cid) or {}
        parent = str(meta.get("parent_sku") or "").strip()
        if not parent:
            msku = str(d.get("msku") or "").strip().upper()
            asin = str(d.get("asin") or "").strip().upper()
            parent = lookup["sku"].get((shop_id, msku), "") or lookup["asin"].get((shop_id, asin), "")
        if parent:
            g["_parents"].add(parent)

    out: List[Dict[str, Any]] = []
    for g in groups.values():
        parents = g.pop("_parents")
        g["parent_sku"] = sorted(parents)[0] if len(parents) == 1 else ""
        g["shared_parent"] = len(parents) > 1
        out.append(g)
    return out


def _parent_fin(
    parent_fin: Dict[Tuple[str, str], Dict[str, Any]],
    prices: Dict[Tuple[str, str], float],
    shop_id: str,
    parent_sku: str,
    margin: float,
    target_acos_override: Optional[float],
) -> Dict[str, Any]:
    """补齐某个父体的毛利 / 目标 ACOS；缓存没有就用 售价×毛利率 估算。"""
    key = (shop_id, parent_sku)
    meta = parent_fin.get(key) or {}
    unit_profit = meta.get("unit_profit")
    estimated = True
    if unit_profit and unit_profit > 0:
        estimated = False
    else:
        price = prices.get(key, 0.0)
        unit_profit = price * margin if price > 0 else 0.0
        estimated = True
    target = meta.get("target_acos")
    if target_acos_override and target_acos_override > 0:
        target = target_acos_override
    if not target or target <= 0:
        target = DEFAULT_TARGET_ACOS
    return {
        "parent_sku": parent_sku,
        "unit_profit": _r2(unit_profit),
        "unit_profit_estimated": estimated,
        "profit_rate": _r4(meta["profit_rate"]) if meta.get("profit_rate") is not None else None,
        "target_acos": _r4(target),
        "tacos": _r4(meta["tacos"]) if meta.get("tacos") is not None else None,
        "natural_share": _r4(meta["natural_share"]) if meta.get("natural_share") is not None else None,
        "period_start": meta.get("period_start") or "",
        "period_end": meta.get("period_end") or "",
    }


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def build_queue(
    shop_id: str = "",
    days: int = DEFAULT_DAYS,
    attribution_days: int = DEFAULT_ATTRIBUTION_DAYS,
    limit: int = 20,
    target_acos: Optional[float] = None,
    margin: float = DEFAULT_MARGIN,
    today: Optional[datetime.date] = None,
    conn: Any = None,
    cache_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """生成每周预筛队列（只读）。参数 ``conn`` / ``cache_dir`` / ``today`` 便于测试注入。"""
    conn = conn or db.get_conn()
    limit = max(1, min(int(limit or 20), 200))
    margin = margin if (margin and margin > 0) else DEFAULT_MARGIN
    shop_id = str(shop_id or "").strip()
    shop_filter = [shop_id] if shop_id else None

    window = resolve_window(conn, today=today, days=days, attribution_days=attribution_days)
    start, end = window["start"], window["end"]
    names = _shop_names(conn)
    lookup, prices = _load_parent_lookup(conn)
    parent_fin, board_meta = _load_board_metrics(conn, shop_ids=shop_filter, margin=margin)
    campaigns, details_meta = _load_campaign_details(cache_dir=cache_dir, shop_ids=shop_filter)
    camp_m14 = _campaign_metrics(conn, start, end)
    start30 = (datetime.date.fromisoformat(end) - datetime.timedelta(days=29)).isoformat()
    camp_m30 = _campaign_metrics(conn, start30, end)
    term_groups = _search_term_groups(conn, start, end, campaigns, lookup)
    if shop_filter:
        term_groups = [g for g in term_groups if g["shop_id"] == shop_filter[0]]

    fin_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def fin(shop: str, parent: str) -> Dict[str, Any]:
        key = (shop, parent)
        if key not in fin_cache:
            fin_cache[key] = _parent_fin(parent_fin, prices, shop, parent, margin, target_acos)
        return fin_cache[key]

    warnings: List[str] = []

    # ---------------- 1) 失血搜索词 ----------------
    bleeding_all: List[Dict[str, Any]] = []
    for g in term_groups:
        cost = g["ad_cost"]
        orders = g["ad_orders"]
        if cost <= 0:
            continue
        parent = g.get("parent_sku") or ""
        f = fin(g["shop_id"], parent)
        unit_profit = f["unit_profit"]
        target = f["target_acos"]
        if unit_profit <= 0:
            continue
        spend_ratio = cost / unit_profit
        acos = (cost / g["ad_sales"]) if g["ad_sales"] > 0 else None
        kind = ""
        reason = ""
        if orders == 0 and cost >= SPEND_RATIO_LINE * unit_profit:
            kind = "zero_order"
            reason = f"0 单且花费达到毛利的 {spend_ratio:.2f} 倍（≥{SPEND_RATIO_LINE:g} 倍）"
        elif (
            orders == 1
            and acos is not None
            and acos > target * PROTECT_ACOS_MULT
            and cost >= BAD_SINGLE_MULT * unit_profit
        ):
            kind = "bad_single_order"
            reason = f"仅 1 单、ACOS {acos:.0%} > 目标 {target:.0%}×{PROTECT_ACOS_MULT:g}，且花费 ≥ {BAD_SINGLE_MULT:g} 倍毛利"
        if not kind:
            continue
        bleeding_all.append({
            "shop_id": g["shop_id"],
            "shop_name": g["shop_name"] or names.get(g["shop_id"], ""),
            "parent_sku": parent,
            "search_term": g["search_term"],
            "campaign_id": g["campaign_id"],
            "campaign_name": g["campaign_name"],
            "match_type": g["match_type"],
            "impressions": g["impressions"],
            "clicks": g["clicks"],
            "ad_cost": _r2(cost),
            "ad_orders": orders,
            "ad_sales": _r2(g["ad_sales"]),
            "acos": _r4(acos) if acos is not None else None,
            "unit_profit": unit_profit,
            "unit_profit_estimated": f["unit_profit_estimated"],
            "target_acos": target,
            "spend_ratio": _r4(spend_ratio),
            "kind": kind,
            "reason": reason,
            "action": (
                "先降 bid 20%，7 天仍 0 单再否；明显不相关直接精准否定"
                if kind == "zero_order"
                else "不保护：按亏损词先降价/再否（先看是否已出 2 单或 ACOS 达标）"
            ),
        })
    bleeding_all.sort(key=lambda x: (-x["spend_ratio"], -x["ad_cost"]))

    # ---------------- 2) 预算受限赢家 ----------------
    winners: List[Dict[str, Any]] = []
    for cid, meta in campaigns.items():
        if meta["state"] != "enabled" or meta["shared"]:
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        m = camp_m14.get(cid) or {}
        cost = _num(m.get("ad_cost"))
        sales = _num(m.get("ad_sales"))
        budget = _num(meta.get("daily_budget"))
        if cost <= 0 or sales <= 0 or budget <= 0:
            continue
        f = fin(meta["shop_id"], meta["parent_sku"])
        target = f["target_acos"]
        acos = cost / sales
        util = cost / (budget * max(1, window["days"]))
        if acos > target or util < BUDGET_UTIL_LINE:
            continue
        tacos_ok = f["tacos"] is not None and f["tacos"] <= target
        winners.append({
            "shop_id": meta["shop_id"],
            "shop_name": names.get(meta["shop_id"], ""),
            "parent_sku": meta["parent_sku"],
            "campaign_id": cid,
            "campaign_name": meta["name"],
            "daily_budget": _r2(budget),
            "spend": _r2(cost),
            "ad_sales": _r2(sales),
            "ad_orders": _int(m.get("ad_orders")),
            "acos": _r4(acos),
            "target_acos": target,
            "utilization": _r4(util),
            "tacos": f["tacos"],
            "natural_share": f["natural_share"],
            "tacos_ok": tacos_ok,
            "action": (
                "预算 +20~30%（确认 TACOS 达标与发货能力）"
                if tacos_ok
                else "先查父 SKU TACOS / 自然单占比：达标再加预算，不达标先不加"
            ),
        })
    winners.sort(key=lambda x: (-x["spend"], -x["ad_sales"]))

    # ---------------- 3) 死活动 ----------------
    dead_all: List[Dict[str, Any]] = []
    dead_no_exposure_total = 0
    for cid, meta in campaigns.items():
        if meta["state"] != "enabled" or meta["shared"]:
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        f = fin(meta["shop_id"], meta["parent_sku"])
        # 3a) 30 天 0 曝光（用活动明细缓存周期表现；周期需 ≥30 天；近期新建的跳过）
        name_d = _name_date(meta["name"])
        recent = bool(name_d and name_d > (today or datetime.date.today()) - datetime.timedelta(days=DEAD_NO_EXPOSURE_DAYS))
        period_days = _int(meta.get("period_days"))
        cache_imp = _int(meta.get("impressions"))
        if (
            not recent
            and period_days >= DEAD_NO_EXPOSURE_DAYS
            and cache_imp == 0
            and (name_d is not None or period_days >= 60)
        ):
            dead_no_exposure_total += 1
            dead_all.append({
                "shop_id": meta["shop_id"],
                "shop_name": names.get(meta["shop_id"], ""),
                "parent_sku": meta["parent_sku"],
                "campaign_id": cid,
                "campaign_name": meta["name"],
                "daily_budget": _r2(meta.get("daily_budget")),
                "kind": "no_exposure",
                "spend": 0.0,
                "ad_orders": 0,
                "period_start": meta["period_start"],
                "period_end": meta["period_end"],
                "period_days": period_days,
                "reason": f"{period_days} 天 0 曝光",
                "tacos": f["tacos"],
                "target_acos": f["target_acos"],
                "tacos_protect": False,
                "action": "30 天 0 曝光：暂停 / 归档",
            })
            continue
        # 3b) 14 天 0 单且花费 ≥ 2 倍毛利
        m = camp_m14.get(cid) or {}
        cost = _num(m.get("ad_cost"))
        orders = _int(m.get("ad_orders"))
        if cost > 0 and orders == 0 and f["unit_profit"] > 0 and cost >= DEAD_SPEND_MULT * f["unit_profit"]:
            tacos_ok = f["tacos"] is not None and f["tacos"] <= f["target_acos"]
            dead_all.append({
                "shop_id": meta["shop_id"],
                "shop_name": names.get(meta["shop_id"], ""),
                "parent_sku": meta["parent_sku"],
                "campaign_id": cid,
                "campaign_name": meta["name"],
                "daily_budget": _r2(meta.get("daily_budget")),
                "kind": "loss_making",
                "spend": _r2(cost),
                "ad_orders": 0,
                "period_start": start,
                "period_end": end,
                "period_days": window["days"],
                "reason": f"{window['days']} 天 0 单且花费 {cost / f['unit_profit']:.2f} 倍毛利（≥{DEAD_SPEND_MULT:g} 倍）",
                "tacos": f["tacos"],
                "target_acos": f["target_acos"],
                "tacos_protect": tacos_ok,
                "action": (
                    "父 SKU TACOS 达标：先降 bid / 限预算优化，不直接关"
                    if tacos_ok
                    else "暂停（14 天 0 单且花费 ≥ 2 倍毛利）"
                ),
            })
    dead_all.sort(key=lambda x: (0 if x["kind"] == "loss_making" else 1, -x["spend"], x["campaign_name"]))

    # ---------------- 4) 新出单词待收割 ----------------
    exact_terms = {
        (g["shop_id"], g["search_term"].lower())
        for g in term_groups
        if g["match_type"] == "exact"
    }
    harvest_all: List[Dict[str, Any]] = []
    for g in term_groups:
        mt = g["match_type"]
        if mt in _NON_HARVEST_MATCH_TYPES or mt == "exact":
            continue
        if mt not in _HARVEST_MATCH_TYPES and mt:
            continue
        if g["ad_orders"] < 1:
            continue
        if (g["shop_id"], g["search_term"].lower()) in exact_terms:
            continue
        parent = g.get("parent_sku") or ""
        f = fin(g["shop_id"], parent)
        target = f["target_acos"]
        cost = g["ad_cost"]
        acos = (cost / g["ad_sales"]) if g["ad_sales"] > 0 else None
        protected = g["ad_orders"] >= PROTECT_ORDERS or (
            g["ad_orders"] == 1 and acos is not None and acos <= target * PROTECT_ACOS_MULT
        )
        if not protected:
            continue
        harvest_all.append({
            "shop_id": g["shop_id"],
            "shop_name": g["shop_name"] or names.get(g["shop_id"], ""),
            "parent_sku": parent,
            "search_term": g["search_term"],
            "campaign_id": g["campaign_id"],
            "campaign_name": g["campaign_name"],
            "match_type": mt,
            "clicks": g["clicks"],
            "ad_cost": _r2(cost),
            "ad_orders": g["ad_orders"],
            "ad_sales": _r2(g["ad_sales"]),
            "acos": _r4(acos) if acos is not None else None,
            "target_acos": target,
            "unit_profit": f["unit_profit"],
            "action": "新建 Exact 手动活动承接（独立预算）；原活动该词稳定前先不否",
        })
    harvest_all.sort(key=lambda x: (-x["ad_orders"], -x["ad_cost"]))

    # ---------------- 5) TACOS 观察 ----------------
    tacos_rows: List[Dict[str, Any]] = []
    for (sid, parent), meta in parent_fin.items():
        if shop_filter and sid != shop_filter[0]:
            continue
        acos = meta.get("acos")
        tacos = meta.get("tacos")
        natural = meta.get("natural_share")
        if acos is None or tacos is None:
            continue
        f = fin(sid, parent)
        target = f["target_acos"]
        kind = ""
        action = ""
        if acos > target * TACOS_BAD_MULT and tacos <= target and (natural or 0) >= TACOS_PROTECT_NATURAL:
            kind = "protect"
            action = "广告 ACOS 超标但 TACOS 达标、自然单占比高：不关，降 bid / 限预算优化"
        elif acos <= target * 0.6 and (natural or 0) >= HARVEST_NATURAL:
            kind = "harvest_only"
            action = "低 ACOS 但自然销售占比高（收割型）：不加预算"
        elif tacos > target * TACOS_BAD_MULT and acos > target:
            kind = "tacos_bad"
            action = "TACOS 超标：优先优化 / 关停"
        if not kind:
            continue
        tacos_rows.append({
            "shop_id": sid,
            "shop_name": names.get(sid, ""),
            "parent_sku": parent,
            "acos": _r4(acos),
            "tacos": _r4(tacos),
            "target_acos": target,
            "natural_share": _r4(natural) if natural is not None else None,
            "ad_cost": _r2(meta.get("ad_cost")),
            "sales": _r2(meta.get("sales")),
            "profit_rate": _r4(meta["profit_rate"]) if meta.get("profit_rate") is not None else None,
            "period_start": meta.get("period_start") or "",
            "period_end": meta.get("period_end") or "",
            "kind": kind,
            "action": action,
        })
    tacos_rows.sort(key=lambda x: -x["ad_cost"])

    # ---------------- 数据源提示 ----------------
    if not campaigns:
        warnings.append("未找到本地活动明细缓存（board_campaign_details_*.json），预算赢家 / 死活动两类无法生成；请先打开一次产品总览同步活动明细")
    elif len(details_meta) < (1 if shop_filter else 13):
        warnings.append(f"活动明细缓存覆盖 {len(details_meta)} 家店铺，未覆盖的店铺不参与预算赢家 / 死活动")
    if not parent_fin:
        warnings.append("未找到产品总览缓存（product_board_cache），单件毛利按 售价×25% 估算")
    else:
        est_cnt = sum(1 for g in term_groups if fin(g["shop_id"], g.get("parent_sku") or "")["unit_profit_estimated"])
        if est_cnt:
            warnings.append(f"部分父体没有毛利缓存（{est_cnt} 条搜索词按 售价×25% 估算毛利）")

    def block(rows: List[Dict[str, Any]], total: Optional[int] = None) -> Dict[str, Any]:
        return {"total": int(total if total is not None else len(rows)), "rows": rows[:limit]}

    bleeding_block = block(bleeding_all)
    winners_block = block(winners)
    dead_block = block(dead_all, total=len(dead_all))
    dead_block["no_exposure_total"] = dead_no_exposure_total
    harvest_block = block(harvest_all)
    tacos_block = block(tacos_rows)

    summary = {
        "shops": len({g["shop_id"] for g in term_groups}) or (1 if shop_filter else len(details_meta)),
        "bleeding_terms": bleeding_block["total"],
        "budget_winners": winners_block["total"],
        "dead_campaigns": dead_block["total"],
        "dead_no_exposure": dead_no_exposure_total,
        "harvest_terms": harvest_block["total"],
        "tacos_watch": tacos_block["total"],
    }
    return {
        "ok": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "readonly": True,
        "window": window,
        "thresholds": {
            "days": window["days"],
            "attribution_days": window["attribution_days"],
            "spend_ratio_line": SPEND_RATIO_LINE,
            "protect_orders": PROTECT_ORDERS,
            "protect_acos_mult": PROTECT_ACOS_MULT,
            "bad_single_mult": BAD_SINGLE_MULT,
            "dead_spend_mult": DEAD_SPEND_MULT,
            "dead_no_exposure_days": DEAD_NO_EXPOSURE_DAYS,
            "budget_util_line": BUDGET_UTIL_LINE,
            "margin_fallback": margin,
            "target_acos_default": DEFAULT_TARGET_ACOS,
            "target_acos_override": target_acos if (target_acos and target_acos > 0) else None,
        },
        "summary": summary,
        "bleeding_terms": bleeding_block,
        "budget_winners": winners_block,
        "dead_campaigns": dead_block,
        "harvest_terms": harvest_block,
        "tacos_watch": tacos_block,
        "sources": {
            "search_terms_max_date": window.get("data_max_date") or "",
            "board_cache_shops": len(board_meta),
            "board_meta": board_meta,
            "campaign_details_shops": len(details_meta),
            "campaign_details_meta": details_meta,
        },
        "warnings": warnings,
    }
