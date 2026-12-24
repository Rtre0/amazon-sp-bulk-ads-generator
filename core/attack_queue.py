# -*- coding: utf-8 -*-
"""进攻队列（SOP 第 1~2 步，只读预览，不建任何广告）。

A1 · 主力父 SKU 精准关键词（Exact）拓展流水线
   选品掐尖（orders ≥ 5、真实毛利率 ≥ 25%、TACOS 健康、enabled Exact 活动 < 3 条）
   → 找词先内后外（13 店同主题已验证出单词，0 credits；不足时西柚 ASIN 反查关键词）
   → 4 道硬过滤（搜索量下限 / FBM 胜率 / FBM 折算 CPC 红线 / 本地词级查重）
   → 每个父 SKU 最多 3~5 个 A 级词，只建 Exact，起步预算 ≥ 300 日元/天。

A2 · 狙击型 ASIN 截留流水线（不投低价 Prime，只挑高价有流量弱势竞品）
   候选 = 本地 ASIN 投放报表历史出过单的竞品 ASIN + 西柚关键词 ASIN 分析抓出的同词竞品
   → 4 道门槛（非 Prime / FBA 仅允许低星少评 / 售价 ≥ 我方均价×1.15 / 当前活跃有流量）
   → 本地 ASIN 查重 → 每个父 SKU 打包 1 条活动（3~5 个 ASIN，起步预算 ≥ 300 日元/天）。

所有西柚调用都由后端按需发起并落库缓存（core/xiyou_client.py），不从前端直调。
"""

from __future__ import annotations

import datetime
import json
import os
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import database as db
from core import paths
from core import weekly_queue as wq
from core import translator as _tr

# ---- 阈值（SOP v2.1 进攻端） ----
MIN_MAIN_ORDERS = 5             # 主力父 SKU：近 30 天出单 ≥ 5
MIN_REAL_MARGIN = 0.25          # 真实毛利率 ≥ 25%（必须有缓存，不估算）
MAX_EXACT_CAMPAIGNS = 3         # enabled 手动 Exact 活动 < 3 条
TOP_PARENTS_PER_SHOP = 30       # 掐尖 Top 20~30
MIN_WEEKLY_VOLUME = 100         # 西柚周搜索量下限（避免超长标题拼接词）
MIN_FBM_WIN_RATE = 0.30         # FBM 胜率参考下限（0.6×非 Prime + 0.4×低评分）
ASSUMED_CVR = 0.08              # 可承受 CPC 兜底公式里的假设转化率
MAX_WORDS_PER_PARENT = 5        # 每个父 SKU 最多推荐 3~5 个 A 级词
MIN_WORDS_PER_PARENT = 3
EXACT_START_BUDGET = 300.0      # Exact 活动起步预算（日元/天）
ASIN_START_BUDGET = 300.0       # ASIN 截留活动起步预算（日元/天）
ASIN_PRICE_PREMIUM = 1.15       # 目标 ASIN 售价 ≥ 我方均价 × 1.15
FBA_MAX_STARS = 3.9             # FBA 弱势链接：评分 < 3.9
FBA_MAX_RATINGS = 30            # 且评论数 < 30
MIN_ASINS_PER_BUNDLE = 3
MAX_ASINS_PER_BUNDLE = 5
LOCAL_REUSE_DAYS = 90
MAX_EXTRA_ASIN_PARENTS = 5      # 「历史出单 ASIN 池」里额外纳入的父体数

_EXACT_NAME_RE = re.compile(r"精准|exact", re.IGNORECASE)
_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")


def _r2(v: Any) -> float:
    return wq._r2(v)


def _r4(v: Any) -> float:
    return wq._r4(v)


def _int(v: Any) -> int:
    return wq._int(v)


def _num(v: Any) -> float:
    return wq._num(v)


# ---------------------------------------------------------------------------
# 本地基础数据
# ---------------------------------------------------------------------------
def _load_products(conn: Any) -> Dict[str, Any]:
    """读 products 表：父体均价 / 标题 / 主题名 / ASIN 集合。"""
    out: Dict[str, Dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT shop_id, parent_sku, asin, msku, sku, price, raw_title, clean_zh_name, online_status "
            "FROM products"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        sid = str(d.get("shop_id") or "")
        parent = str(d.get("parent_sku") or "").strip()
        if not sid or not parent:
            continue
        key = f"{sid}|{parent}"
        p = out.get(key)
        if p is None:
            p = {
                "shop_id": sid, "parent_sku": parent, "asins": [], "prices": [],
                "title": "", "theme": "", "status": "",
            }
            out[key] = p
        asin = str(d.get("asin") or "").strip().upper()
        if asin and asin not in p["asins"]:
            p["asins"].append(asin)
        price = _num(d.get("price"))
        if price > 0:
            p["prices"].append(price)
        if not p["title"]:
            p["title"] = str(d.get("raw_title") or "")
        if not p["theme"]:
            p["theme"] = str(d.get("clean_zh_name") or "").strip()
        if not p["status"]:
            p["status"] = str(d.get("online_status") or "")
    for p in out.values():
        prices = p.pop("prices")
        p["avg_price"] = round(sum(prices) / len(prices), 2) if prices else 0.0
        p["max_price"] = round(max(prices), 2) if prices else 0.0
    return out


def _parent_exact_counts(campaigns: Dict[str, Dict[str, Any]], shop_ids: Iterable[str]) -> Dict[Tuple[str, str], int]:
    """每个父体 enabled 的手动 Exact 活动数（按活动名含 精准/exact）。"""
    out: Dict[Tuple[str, str], int] = defaultdict(int)
    wanted = {str(s) for s in shop_ids}
    for c in campaigns.values():
        if c.get("state") != "enabled" or c.get("shared"):
            continue
        if c.get("shop_id") not in wanted:
            continue
        parent = c.get("parent_sku") or ""
        if not parent:
            continue
        tt = str(c.get("targeting_type") or "").lower()
        name = str(c.get("name") or "")
        if tt == "manual" and _EXACT_NAME_RE.search(name):
            out[(c["shop_id"], parent)] += 1
    return out


def _existing_keywords(
    details_campaigns: Dict[str, Dict[str, Any]],
    campaigns: Dict[str, Dict[str, Any]],
    shop_ids: Iterable[str],
) -> Dict[Tuple[str, str], set]:
    """已存在 enabled 或 paused 的同词（按 父体 → 小写关键词集合）。"""
    out: Dict[Tuple[str, str], set] = defaultdict(set)
    wanted = {str(s) for s in shop_ids}
    for c in list(details_campaigns.values()) + list(campaigns.values()):
        if c.get("state") not in ("enabled", "paused"):
            continue
        if c.get("shop_id") not in wanted:
            continue
        parent = c.get("parent_sku") or ""
        if not parent:
            continue
        kw = wq._campaign_keyword(c.get("name") or "")
        if kw:
            out[(c["shop_id"], parent)].add(kw.lower())
    return out


def _local_theme_terms(
    conn: Any,
    shop_id: str,
    theme_parents: Dict[str, set],
    lookup: Dict[str, Dict[Tuple[str, str], str]],
    start: str,
    end: str,
) -> Dict[str, Dict[str, Any]]:
    """跨店同主题搜索词复用：其他店铺同主题父体已验证出单（orders ≥ 1）的搜索词。

    ``theme_parents`` = ``{clean_zh_name: {(shop, parent), ...}}``（仅其他店铺）。
    返回 ``{term_lower: {term, orders, sales, cost, clicks, impressions, shops, parents}}``。
    """
    targets: Dict[Tuple[str, str], str] = {}
    for theme, pairs in theme_parents.items():
        for sid, parent in pairs:
            if sid != shop_id:
                targets[(sid, parent)] = theme
    if not targets:
        return {}
    try:
        rows = conn.execute(
            "SELECT shop_id, search_term, impressions, clicks, ad_cost, ad_orders, ad_sales, msku, asin "
            "FROM ad_search_terms_daily WHERE report_date BETWEEN ? AND ?",
            (start, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        sid = str(d.get("shop_id") or "")
        if sid == shop_id:
            continue
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        parent = lookup["sku"].get((sid, msku), "") or lookup["asin"].get((sid, asin), "")
        if not parent or (sid, parent) not in targets:
            continue
        term = str(d.get("search_term") or "").strip()
        orders = _int(d.get("ad_orders"))
        if not term or orders < 1:
            continue
        low = term.lower()
        x = out.get(low)
        if x is None:
            x = {
                "term": term, "orders": 0, "sales": 0.0, "cost": 0.0,
                "clicks": 0, "impressions": 0, "shops": set(), "parents": set(),
            }
            out[low] = x
        x["orders"] += orders
        x["sales"] += _num(d.get("ad_sales"))
        x["cost"] += _num(d.get("ad_cost"))
        x["clicks"] += _int(d.get("clicks"))
        x["impressions"] += _int(d.get("impressions"))
        x["shops"].add(sid)
        x["parents"].add(parent)
    return out


# ---------------------------------------------------------------------------
# 西柚调用小封装
# ---------------------------------------------------------------------------
def _asin_items_from_analysis(items: List[Dict[str, Any]], page_size: int = 10) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for it in (items or [])[:page_size]:
        inner = it.get("asinInfo") or {}
        code = str(it.get("asin") or "").strip().upper()
        if not code:
            continue
        out.append({
            "asin": code,
            "title": str(inner.get("title") or ""),
            "price": _num(inner.get("price")),
            "stars": _num(inner.get("stars")),
            "ratings": _int(inner.get("ratings")),
            "orders": _int(it.get("orders")) if it.get("orders") is not None else 0,
        })
    return out


def _compute_win_rate(top_asins: List[Dict[str, Any]], ainfo: Dict[str, Dict[str, Any]]) -> Tuple[float, float, float, int]:
    """返回 (fbm_win_rate_ref, non_prime_share, low_rating_share, n)。"""
    n = 0
    non_prime = 0
    low_rating = 0
    for a in top_asins:
        ai = ainfo.get(a["asin"]) or {}
        n += 1
        ft = str(ai.get("fulfillmentType") or "").strip().upper()
        is_fbm = bool(ft) and ft not in ("AMZ", "FBA", "AMAZON")
        if is_fbm:
            non_prime += 1
        stars = _num(ai.get("stars") if ai.get("stars") is not None else a.get("stars"))
        if stars and stars < 4.0:
            low_rating += 1
    if n == 0:
        return 0.0, 0.0, 0.0, 0
    np_share = non_prime / n
    lr_share = low_rating / n
    return 0.6 * np_share + 0.4 * lr_share, np_share, lr_share, n


def _parent_top_terms(
    conn: Any, shop_id: str, parent: str, lookup: Dict[str, Dict[Tuple[str, str], str]],
    start: str, end: str, limit: int = 2,
) -> List[str]:
    """该父体在窗口内出单/曝光最高的搜索词（用于 A2 抓同词竞品 ASIN）。"""
    try:
        rows = conn.execute(
            "SELECT search_term, SUM(ad_orders) AS o, SUM(impressions) AS imp, msku, asin "
            "FROM ad_search_terms_daily WHERE shop_id = ? AND report_date BETWEEN ? AND ? "
            "GROUP BY search_term, msku, asin ORDER BY o DESC, imp DESC",
            (shop_id, start, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return []
    agg: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        p = lookup["sku"].get((shop_id, msku), "") or lookup["asin"].get((shop_id, asin), "")
        if p != parent:
            continue
        term = str(d.get("search_term") or "").strip()
        if not term or wq._detect_brand(term):
            continue
        low = term.lower()
        x = agg.get(low)
        if x is None:
            x = {"term": term, "orders": 0, "impressions": 0}
            agg[low] = x
        x["orders"] += _int(d.get("o"))
        x["impressions"] += _int(d.get("imp"))
    ordered = sorted(agg.values(), key=lambda x: (-x["orders"], -x["impressions"], x["term"]))
    return [x["term"] for x in ordered[:limit]]


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def build_attack(
    shop_id: str = "",
    today: Optional[datetime.date] = None,
    conn: Any = None,
    cache_dir: Optional[str] = None,
    refresh_reports: bool = False,
    client: Any = None,
    country: str = "JP",
    run_budget: float = 2500.0,
    report_loader: Any = None,
    metrics_loader: Any = None,
    report_ttl_hours: float = 6.0,
    top_parents: int = TOP_PARENTS_PER_SHOP,
    enable_xiyou: bool = True,
) -> Dict[str, Any]:
    """生成 A1（Exact 拓词）/ A2（ASIN 截留）只读待建清单。"""
    conn = conn or db.get_conn()
    shop_id = str(shop_id or "").strip()
    shop_filter = [shop_id] if shop_id else None
    window = wq.resolve_window(conn, today=today, days=wq.DEFAULT_DAYS, attribution_days=wq.DEFAULT_ATTRIBUTION_DAYS)
    end = window["end"]
    end_d = wq._parse_date(end) or datetime.date.today()
    today_d = today or wq._parse_date(window["today"]) or datetime.date.today()
    start30 = (end_d - datetime.timedelta(days=wq.TACOS_WINDOW_DAYS - 1)).isoformat()
    start90 = (end_d - datetime.timedelta(days=LOCAL_REUSE_DAYS - 1)).isoformat()

    names = wq._shop_names(conn)
    lookup, prices = wq._load_parent_lookup(conn)
    products = _load_products(conn)
    board_fin, _board_meta = wq._load_board_metrics(conn, shop_ids=shop_filter)
    details_campaigns, _details_meta = wq._load_campaign_details(cache_dir=cache_dir, shop_ids=shop_filter)

    if shop_filter:
        shop_ids = shop_filter
    else:
        ids = set()
        try:
            for r in conn.execute("SELECT DISTINCT shop_id FROM ad_search_terms_daily"):
                sid = str((r["shop_id"] if hasattr(r, "keys") else r[0]) or "")
                if sid:
                    ids.add(sid)
        except Exception:  # noqa: BLE001
            pass
        shop_ids = sorted(ids)

    campaigns30, _rep_meta = wq._load_campaign_report(
        conn, shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=report_loader, details_campaigns=details_campaigns, ttl_hours=report_ttl_hours,
    )
    rolling_raw, roll_meta = wq._load_rolling_metrics(
        shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=metrics_loader, ttl_hours=report_ttl_hours,
    )
    rolling: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for sid, pmap in rolling_raw.items():
        rolling[sid] = {}
        for parent, raw in (pmap or {}).items():
            d = wq._rolling_derived(raw if isinstance(raw, dict) else {})
            d["period_start"] = start30
            d["period_end"] = end
            rolling[sid][str(parent)] = d

    warnings: List[str] = []
    funnel: Dict[str, int] = defaultdict(int)

    # ---------------- 西柚客户端 ----------------
    xc = None
    cli = None
    usage_before: Dict[str, Any] = {}
    try:
        from core import xiyou_client as xc_mod
        xc = xc_mod
        usage_before = xc.usage_summary(conn)
        if enable_xiyou:
            cli = client or xc.XiyouClient(conn, run_budget=run_budget, user_task=(
                "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览"
            ), intent_summary="进攻队列 A1 拓词 / A2 ASIN 截留候选补全")
    except Exception as exc:  # noqa: BLE001
        warnings.append(f"西柚客户端初始化失败：{exc}（仅输出本地结果）")
        cli = None

    def _xiyou_call(tool: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if cli is None:
            return {"ok": False, "error": "xiyou disabled"}
        try:
            return cli.call(tool, args)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": str(exc)}

    # ---------------- A1 Step 1：选品掐尖 ----------------
    exact_counts = _parent_exact_counts(campaigns30, shop_ids)
    existing_kw = _existing_keywords(details_campaigns, campaigns30, shop_ids)

    selected: List[Dict[str, Any]] = []
    for sid in shop_ids:
        candidates: List[Dict[str, Any]] = []
        for parent, m in (rolling.get(sid) or {}).items():
            funnel["a1_parents_total"] += 1
            key = f"{sid}|{parent}"
            prod = products.get(key) or {}
            bf = board_fin.get((sid, parent)) or {}
            # 出单量：近 30 天产品报表订单 与 产品总览窗口销量(qty) 取大者
            # （近 30 天两店订单极稀疏，总览窗口销量才是「主力老品」的可靠口径）
            orders_30d = _int(m.get("orders"))
            board_qty = _int(bf.get("qty"))
            orders = max(orders_30d, board_qty)
            if orders < MIN_MAIN_ORDERS:
                continue
            funnel["a1_parents_orders_ge5"] += 1
            profit_rate = bf.get("profit_rate")
            est = bf.get("estimated", True)
            if bf.get("unit_profit") is None or est or profit_rate is None:
                funnel["a1_reject_margin_unverified"] += 1
                continue
            if profit_rate < MIN_REAL_MARGIN:
                funnel["a1_reject_margin_low"] += 1
                continue
            if bf.get("margin_suspect"):
                funnel["a1_reject_margin_suspect"] += 1
                continue
            funnel["a1_parents_margin_ok"] += 1
            target = bf.get("target_acos") or wq.DEFAULT_TARGET_ACOS
            tacos = m.get("tacos")
            if m.get("cross_sku") or tacos is None:
                funnel["a1_reject_tacos_unknown"] += 1
                continue
            if tacos > target:
                funnel["a1_reject_tacos_high"] += 1
                continue
            funnel["a1_parents_tacos_ok"] += 1
            exact_n = exact_counts.get((sid, parent), 0)
            if exact_n >= MAX_EXACT_CAMPAIGNS:
                funnel["a1_reject_exact_enough"] += 1
                continue
            funnel["a1_parents_exact_lt3"] += 1
            candidates.append({
                "shop_id": sid,
                "shop_name": names.get(sid, ""),
                "parent_sku": parent,
                "parent_name": prod.get("title", "")[:60],
                "theme": prod.get("theme", ""),
                "our_price": prod.get("avg_price") or 0.0,
                "asins": prod.get("asins") or [],
                "orders_30d": orders_30d,
                "board_qty": board_qty,
                "orders_basis": "近30天订单" if orders_30d >= board_qty else "产品总览窗口销量",
                "orders_total": orders,
                "qty_30d": _int(m.get("qty")),
                "sales_ex_30d": _r2(m.get("sales_ex")),
                "profit_ex_30d": m.get("profit_ex"),
                "profit_rate": _r4(profit_rate),
                "unit_profit": _r2(bf.get("unit_profit")),
                "target_acos": target,
                "tacos_30d": _r4(tacos),
                "acos_30d": m.get("acos"),
                "natural_share_30d": m.get("natural_share"),
                "exact_campaigns": exact_n,
                "keywords": [],
                "funnel": {},
            })
        candidates.sort(key=lambda x: (-x["orders_total"], -(x["profit_ex_30d"] or 0)))
        selected.extend(candidates[:top_parents])
    funnel["a1_parents_selected"] = len(selected)

    # ---------------- A1 Step 2：找词（先内后外） ----------------
    theme_index: Dict[str, set] = defaultdict(set)
    for key, p in products.items():
        theme = p.get("theme") or ""
        if theme:
            theme_index[theme].add((p["shop_id"], p["parent_sku"]))

    candidates_by_parent: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for p in selected:
        pkey = f"{p['shop_id']}|{p['parent_sku']}"
        cand: Dict[str, Dict[str, Any]] = {}
        if p.get("theme"):
            local_terms = _local_theme_terms(
                conn, p["shop_id"], {p["theme"]: theme_index.get(p["theme"], set())},
                lookup, start90, end,
            )
            for low, t in local_terms.items():
                cand[low] = {
                    "term": t["term"],
                    "source": "13店复用",
                    "local_orders": t["orders"],
                    "local_sales": _r2(t["sales"]),
                    "local_cost": _r2(t["cost"]),
                    "local_clicks": t["clicks"],
                    "local_avg_cpc": _r2(t["cost"] / t["clicks"]) if t["clicks"] > 0 else None,
                    "local_shops": len(t["shops"]),
                    "xiyou_traffic": None,
                }
        p["local_candidates"] = len(cand)
        funnel["a1_keywords_local_reuse"] += len(cand)
        candidates_by_parent[pkey] = cand

    # 西柚 ASIN 反查关键词：本地复用词不足（< 8 个）时补
    if cli is not None:
        for p in selected:
            pkey = f"{p['shop_id']}|{p['parent_sku']}"
            cand = candidates_by_parent[pkey]
            if len(cand) >= 8:
                p["xiyou_lookup"] = "skip_local_enough"
                continue
            own_asins = [a for a in (p.get("asins") or []) if _ASIN_RE.match(a or "")]
            if not own_asins:
                p["xiyou_lookup"] = "no_own_asin"
                continue
            res = _xiyou_call("get_asin_keywords", {
                "asin": own_asins[0], "country": country, "page_size": 20,
                "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                "intent_summary": "ASIN 反查关键词：为进攻队列 A1 补充候选关键词",
            })
            if not res.get("ok"):
                p["xiyou_lookup"] = "error"
                continue
            items = ((res.get("data") or {}).get("list") or [])
            added = 0
            for it in items:
                term = str(it.get("searchTerm") or "").strip()
                if not term:
                    continue
                low = term.lower()
                traffic = 0
                ts = it.get("trafficSummary") or {}
                tr = ts.get("traffic") or {}
                traffic = _int(tr.get("total"))
                if low not in cand:
                    cand[low] = {
                        "term": term,
                        "source": "西柚ASIN反查",
                        "local_orders": 0,
                        "local_sales": 0.0,
                        "local_cost": 0.0,
                        "local_clicks": 0,
                        "local_avg_cpc": None,
                        "local_shops": 0,
                        "xiyou_traffic": traffic,
                        "xiyou_zh": str(it.get("searchTermZh") or ""),
                    }
                    added += 1
                else:
                    cand[low]["xiyou_traffic"] = traffic
            p["xiyou_lookup"] = f"ok(+{added})"
            funnel["a1_keywords_xiyou_asin"] += added

    # 候选词去重后统一补基础指标
    all_terms: List[str] = []
    seen_terms = set()
    for cand in candidates_by_parent.values():
        for low, c in cand.items():
            if low not in seen_terms:
                seen_terms.add(low)
                all_terms.append(c["term"])
    funnel["a1_keywords_raw"] = len(all_terms)
    kinfo: Dict[str, Dict[str, Any]] = {}
    trans: Dict[str, str] = {}
    if cli is not None and all_terms:
        trans = {t: _tr.zh_of_term(t) for t in all_terms}
        try:
            kinfo = cli.keyword_info(all_terms, country=country) or {}
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"西柚关键词基础指标调用失败：{exc}")

    # ---------------- A1 Step 3：4 道硬过滤 ----------------
    def _affordable_cpc(p: Dict[str, Any], local_cpc: Optional[float]) -> float:
        if local_cpc and local_cpc > 0:
            return float(local_cpc)
        return float(p["target_acos"]) * float(p["our_price"] or 0) * ASSUMED_CVR

    a1_rows: List[Dict[str, Any]] = []
    for p in selected:
        pkey = f"{p['shop_id']}|{p['parent_sku']}"
        cand = candidates_by_parent[pkey]
        pf: Dict[str, int] = defaultdict(int)
        pf["candidates"] = len(cand)
        pool: List[Dict[str, Any]] = []
        ordered = sorted(
            cand.values(),
            key=lambda c: (-(c["local_orders"] or 0), -(c["xiyou_traffic"] or 0), c["term"]),
        )[:15]
        for c in ordered:
            term = c["term"]
            low = term.lower()
            brand = wq._detect_brand(term)
            if brand:
                pf["reject_brand"] += 1
                continue
            info = kinfo.get(low)
            aba = (info or {}).get("abaReport") or {}
            cpc = (info or {}).get("costPerClick") or {}
            if not info or not aba or not cpc:
                pf["reject_no_metrics"] += 1
                continue
            vol = _int(aba.get("weeklySearchVolume"))
            if vol < MIN_WEEKLY_VOLUME:
                pf["reject_volume_low"] += 1
                continue
            bid = _num(cpc.get("value"))
            if bid <= 0:
                pf["reject_no_cpc"] += 1
                continue
            affordable = _affordable_cpc(p, c.get("local_avg_cpc"))
            fbm_low = bid * 0.5
            fbm_high = bid * 0.6
            if fbm_low > affordable:
                pf["reject_cpc_over"] += 1
                continue
            if low in existing_kw.get((p["shop_id"], p["parent_sku"]), set()):
                pf["reject_dup_existing"] += 1
                continue
            pool.append({
                "term": term, "low": low, "source": c["source"], "vol": vol,
                "bid": bid, "fbm_low": fbm_low, "fbm_high": fbm_high,
                "affordable": affordable, "local_orders": c["local_orders"],
                "local_shops": c["local_shops"], "local_avg_cpc": c.get("local_avg_cpc"),
                "xiyou_traffic": c.get("xiyou_traffic"),
                "zh": (info.get("searchTermZh") if info else "") or trans.get(term) or c.get("xiyou_zh") or "",
                "aba_rank": _int(aba.get("searchFrequencyRank")) if aba.get("searchFrequencyRank") is not None else None,
                "difficulty": info.get("competitiveDifficulty"),
            })

        # 过 FBM 胜率检查：关键词 ASIN 分析（取前排 5 个）+ ASIN 信息（判定配送方式）
        win_info: Dict[str, Dict[str, Any]] = {}
        analysis_cache: Dict[str, List[Dict[str, Any]]] = {}
        if cli is not None and pool:
            need_asins: List[str] = []
            for item in pool:
                res = _xiyou_call("get_keyword_asin_analysis", {
                    "keyword": item["term"], "country": country, "page": 1, "page_size": 5,
                    "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                    "intent_summary": "关键词 ASIN 分析：统计前排竞品非 Prime / 低评分占比，做 FBM 胜率检查",
                })
                items = _asin_items_from_analysis((res.get("data") or {}).get("list") or [], 5) if res.get("ok") else []
                analysis_cache[item["low"]] = items
                for a in items[:3]:
                    if a["asin"] not in need_asins:
                        need_asins.append(a["asin"])
            ainfo: Dict[str, Dict[str, Any]] = {}
            if need_asins:
                for i in range(0, len(need_asins), 100):
                    chunk = need_asins[i:i + 100]
                    res = _xiyou_call("get_asin_info", {
                        "asins": chunk, "country": country,
                        "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                        "intent_summary": "ASIN 信息：判定前排竞品配送方式（FBM/FBA）、评分与评论数",
                    })
                    if res.get("ok"):
                        for ent in ((res.get("data") or {}).get("entities") or []):
                            code = str(ent.get("asin") or "").strip().upper()
                            if code:
                                ainfo[code] = ent
            for item in pool:
                items = analysis_cache.get(item["low"]) or []
                win, np_share, lr_share, n = _compute_win_rate(items, ainfo)
                win_info[item["low"]] = {
                    "win_rate": win, "non_prime_share": np_share, "low_rating_share": lr_share,
                    "n": n, "top_asins": items,
                }
        for item in pool:
            wi = win_info.get(item["low"]) or {"win_rate": 0.0, "non_prime_share": 0.0,
                                               "low_rating_share": 0.0, "n": 0, "top_asins": []}
            if cli is not None and wi["n"] > 0 and wi["win_rate"] < MIN_FBM_WIN_RATE:
                pf["reject_win_rate"] += 1
                continue
            if cli is not None and wi["n"] == 0:
                pf["reject_no_asin_data"] += 1
                continue
            headroom = min(1.0, wi["affordable_headroom"] if "affordable_headroom" in wi else (
                item["affordable"] / item["fbm_low"] if item["fbm_low"] > 0 else 0.0
            ))
            score = round(
                min(item["vol"], 5000) / 5000 * 40
                + wi["win_rate"] * 30
                + min(1.0, headroom) * 20
                + (10 if item["local_orders"] >= 1 else 0)
                + (5 if item["local_orders"] >= 2 else 0),
                2,
            )
            a1_rows.append({
                "shop_id": p["shop_id"],
                "shop_name": p["shop_name"],
                "parent_sku": p["parent_sku"],
                "parent_name": p["parent_name"],
                "our_price": p["our_price"],
                "our_profit_rate": p["profit_rate"],
                "our_unit_profit": p["unit_profit"],
                "our_target_acos": p["target_acos"],
                "our_tacos_30d": p["tacos_30d"],
                "our_exact_campaigns": p["exact_campaigns"],
                "keyword": item["term"],
                "search_term_zh": item["zh"],
                "source": item["source"],
                "weekly_search_volume": item["vol"],
                "monthly_search_volume": int(round(item["vol"] * 4.3)),
                "aba_rank": item["aba_rank"],
                "competitive_difficulty": item["difficulty"],
                "suggested_bid": _r2(item["bid"]),
                "fbm_cpc_low": _r2(item["fbm_low"]),
                "fbm_cpc_high": _r2(item["fbm_high"]),
                "fbm_cpc_text": f"¥{item['fbm_low']:.1f}~¥{item['fbm_high']:.1f}",
                "affordable_cpc": _r2(item["affordable"]),
                "affordable_source": "13店同主题真实 avg CPC" if item["local_avg_cpc"] else f"目标ACOS×售价×假设CVR({ASSUMED_CVR:.0%})",
                "fbm_win_rate_ref": _r4(wi["win_rate"]),
                "non_prime_share": _r4(wi["non_prime_share"]),
                "low_rating_share": _r4(wi["low_rating_share"]),
                "top_asins": [
                    {"asin": a["asin"], "price": _r2(a["price"]), "stars": _r2(a["stars"]),
                     "ratings": a["ratings"],
                     "fulfillment": str((ainfo.get(a["asin"]) or {}).get("fulfillmentType") or "?")}
                    for a in wi["top_asins"][:3]
                ],
                "local_orders": item["local_orders"],
                "local_shops": item["local_shops"],
                "start_budget": EXACT_START_BUDGET,
                "dedupe_status": "无同词 Exact（enabled / paused 均已查）",
                "score": score,
                "action": "建 Exact 精准活动（单活动 1 词，起步预算 ≥ 300 日元/天）",
            })
        a1_rows_sorted = sorted([r for r in a1_rows if r["parent_sku"] == p["parent_sku"] and r["shop_id"] == p["shop_id"]],
                                key=lambda r: -r["score"])
        keep_keys = {(r["shop_id"], r["parent_sku"], r["keyword"]) for r in a1_rows_sorted[:MAX_WORDS_PER_PARENT]}
        p["keywords"] = [r for r in a1_rows_sorted if (r["shop_id"], r["parent_sku"], r["keyword"]) in keep_keys]
        pf["selected"] = len(p["keywords"])
        p["funnel"] = dict(pf)
        p["xiyou_affordable_note"] = "FBM 折算 CPC = 西柚建议竞价 × 0.5~0.6；可承受 CPC 优先取 13 店同主题真实 avg CPC"
        for k in ("reject_brand", "reject_no_metrics", "reject_volume_low", "reject_no_cpc",
                  "reject_cpc_over", "reject_dup_existing", "reject_win_rate", "reject_no_asin_data", "selected"):
            funnel[f"a1_{k}"] += pf.get(k, 0)

    # 最终只保留每个父体前 3~5 个
    final_keys = set()
    for p in selected:
        for r in p["keywords"]:
            final_keys.add((r["shop_id"], r["parent_sku"], r["keyword"]))
    a1_rows = [r for r in a1_rows if (r["shop_id"], r["parent_sku"], r["keyword"]) in final_keys]
    a1_rows.sort(key=lambda r: (r["shop_id"], -r["score"]))

    # ---------------- A2：狙击型 ASIN 截留 ----------------
    # 目标父体 = A1 入选父体 + 历史出单 ASIN 池（额外最多 5 个/店）
    asin_parent_orders: Dict[Tuple[str, str], int] = defaultdict(int)
    local_asin_rows: Dict[Tuple[str, str], Dict[str, Dict[str, Any]]] = defaultdict(dict)
    try:
        rows = conn.execute(
            "SELECT shop_id, target_asin, campaign_name, impressions, clicks, ad_cost, ad_orders, ad_sales, "
            "price, asin_rating, rating_count, asin, msku FROM ad_search_asin_daily WHERE report_date BETWEEN ? AND ?",
            (start90, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        sid = str(d.get("shop_id") or "")
        if shop_filter and sid != shop_filter[0]:
            continue
        target_asin = str(d.get("target_asin") or "").strip().upper()
        if not _ASIN_RE.match(target_asin):
            continue
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        parent = lookup["sku"].get((sid, msku), "") or lookup["asin"].get((sid, asin), "")
        if not parent:
            continue
        agg = local_asin_rows[(sid, parent)].get(target_asin)
        if agg is None:
            agg = {
                "asin": target_asin, "orders": 0, "sales": 0.0, "cost": 0.0,
                "clicks": 0, "impressions": 0, "price": 0.0, "stars": 0.0,
                "ratings": 0, "campaign_names": set(), "sources": {"本地ASIN报表"},
            }
            local_asin_rows[(sid, parent)][target_asin] = agg
        agg["orders"] += _int(d.get("ad_orders"))
        agg["sales"] += _num(d.get("ad_sales"))
        agg["cost"] += _num(d.get("ad_cost"))
        agg["clicks"] += _int(d.get("clicks"))
        agg["impressions"] += _int(d.get("impressions"))
        if _num(d.get("price")) > 0:
            agg["price"] = _num(d.get("price"))
        if _num(d.get("asin_rating")) > 0:
            agg["stars"] = _num(d.get("asin_rating"))
        if _int(d.get("rating_count")) > 0:
            agg["ratings"] = _int(d.get("rating_count"))
        cn = str(d.get("campaign_name") or "")
        if cn:
            agg["campaign_names"].add(cn)
        if _int(d.get("ad_orders")) > 0:
            asin_parent_orders[(sid, parent)] += _int(d.get("ad_orders"))

    a2_parents: Dict[str, Dict[str, Any]] = {}
    for p in selected:
        a2_parents[f"{p['shop_id']}|{p['parent_sku']}"] = p
    for sid in shop_ids:
        extra = [
            (k, v) for k, v in asin_parent_orders.items()
            if k[0] == sid and f"{k[0]}|{k[1]}" not in a2_parents
        ]
        extra.sort(key=lambda kv: -kv[1])
        for (sid2, parent), _n in extra[:MAX_EXTRA_ASIN_PARENTS]:
            key = f"{sid2}|{parent}"
            prod = products.get(key) or {}
            bf = board_fin.get((sid2, parent)) or {}
            a2_parents[key] = {
                "shop_id": sid2, "shop_name": names.get(sid2, ""), "parent_sku": parent,
                "parent_name": prod.get("title", "")[:60], "our_price": prod.get("avg_price") or 0.0,
                "asins": prod.get("asins") or [], "from_a1": False,
                "target_acos": bf.get("target_acos") or wq.DEFAULT_TARGET_ACOS,
                "unit_profit": _r2(bf.get("unit_profit") or 0),
                "profit_rate": _r4(bf.get("profit_rate")) if bf.get("profit_rate") is not None else None,
            }

    # 本地 ASIN 查重：同一父体近 30 天仍在投放（有曝光/花费）的 ASIN，或活动名含该 ASIN
    # （90 天历史里出过单但近 30 天已停投的 ASIN 可重新纳入截留候选）
    existing_asins: Dict[Tuple[str, str], set] = defaultdict(set)
    try:
        recent_rows = conn.execute(
            "SELECT shop_id, target_asin, impressions, ad_cost, asin, msku FROM ad_search_asin_daily "
            "WHERE report_date BETWEEN ? AND ? AND (impressions > 0 OR ad_cost > 0)",
            (start30, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        recent_rows = []
    for r in recent_rows:
        d = dict(r) if hasattr(r, "keys") else {}
        sid = str(d.get("shop_id") or "")
        if shop_filter and sid != shop_filter[0]:
            continue
        target_asin = str(d.get("target_asin") or "").strip().upper()
        if not _ASIN_RE.match(target_asin):
            continue
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        parent = lookup["sku"].get((sid, msku), "") or lookup["asin"].get((sid, asin), "")
        if parent:
            existing_asins[(sid, parent)].add(target_asin)
    for c in list(details_campaigns.values()) + list(campaigns30.values()):
        if c.get("state") not in ("enabled", "paused"):
            continue
        parent = c.get("parent_sku") or ""
        name = str(c.get("name") or "").upper()
        if not parent:
            continue
        for m in re.findall(r"B0[A-Z0-9]{8}", name):
            existing_asins[(c["shop_id"], parent)].add(m)

    a2_candidates: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for pkey, p in a2_parents.items():
        sid, parent = p["shop_id"], p["parent_sku"]
        our_asins = {a.upper() for a in (p.get("asins") or [])}
        cand: Dict[str, Dict[str, Any]] = {}
        for code, agg in (local_asin_rows.get((sid, parent)) or {}).items():
            if code in our_asins:
                continue
            if agg["orders"] < 1:
                continue
            cand[code] = {
                "asin": code, "orders": agg["orders"], "sales": agg["sales"],
                "cost": agg["cost"], "clicks": agg["clicks"], "impressions": agg["impressions"],
                "price": agg["price"], "stars": agg["stars"], "ratings": agg["ratings"],
                "sources": {"本地ASIN报表"}, "avg_cpc": (agg["cost"] / agg["clicks"]) if agg["clicks"] > 0 else None,
            }
        # 西柚关键词 ASIN 分析：取该父体本地出单/高曝光 Top 2 搜索词抓同词竞品
        if cli is not None:
            picked_terms = _parent_top_terms(conn, sid, parent, lookup, start30, end, limit=2)
            for term in picked_terms:
                res = _xiyou_call("get_keyword_asin_analysis", {
                    "keyword": term, "country": country, "page": 1, "page_size": 10,
                    "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                    "intent_summary": "关键词 ASIN 分析：为 A2 截留队列抓取同词竞品 ASIN",
                })
                if not res.get("ok"):
                    continue
                for a in _asin_items_from_analysis((res.get("data") or {}).get("list") or [], 10):
                    if a["asin"] in our_asins:
                        continue
                    c = cand.get(a["asin"])
                    if c is None:
                        cand[a["asin"]] = {
                            "asin": a["asin"], "orders": a["orders"], "sales": 0.0, "cost": 0.0,
                            "clicks": 0, "impressions": 0, "price": a["price"], "stars": a["stars"],
                            "ratings": a["ratings"], "sources": {"西柚关键词ASIN分析"}, "avg_cpc": None,
                        }
                    else:
                        c["sources"].add("西柚关键词ASIN分析")
                        if not c.get("price") and a["price"]:
                            c["price"] = a["price"]
                        if not c.get("stars") and a["stars"]:
                            c["stars"] = a["stars"]
                        if not c.get("ratings") and a["ratings"]:
                            c["ratings"] = a["ratings"]
        a2_candidates[pkey] = cand

    # 预筛：本地价格门槛 + 查重 → 批量 ASIN 信息
    a2_pre: Dict[str, List[Dict[str, Any]]] = {}
    a2_funnel: Dict[str, int] = defaultdict(int)
    need_info: List[str] = []
    for pkey, p in a2_parents.items():
        our_price = float(p.get("our_price") or 0)
        passed: List[Dict[str, Any]] = []
        pf: Dict[str, int] = defaultdict(int)
        for code, c in (a2_candidates.get(pkey) or {}).items():
            pf["candidates"] += 1
            if code in existing_asins.get((p["shop_id"], p["parent_sku"]), set()):
                pf["reject_dup"] += 1
                continue
            if our_price > 0 and c.get("price") and c["price"] < our_price * ASIN_PRICE_PREMIUM:
                pf["reject_price_low_local"] += 1
                continue
            passed.append(c)
            if code not in need_info:
                need_info.append(code)
        a2_pre[pkey] = passed
        p["_a2_funnel"] = pf

    ainfo_all: Dict[str, Dict[str, Any]] = {}
    if cli is not None and need_info:
        for i in range(0, len(need_info), 100):
            chunk = need_info[i:i + 100]
            res = _xiyou_call("get_asin_info", {
                "asins": chunk, "country": country,
                "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                "intent_summary": "ASIN 信息：核对截留目标的配送方式、售价、评分与评论数",
            })
            if res.get("ok"):
                for ent in ((res.get("data") or {}).get("entities") or []):
                    code = str(ent.get("asin") or "").strip().upper()
                    if code:
                        ainfo_all[code] = ent
    elif not enable_xiyou:
        warnings.append("西柚未启用：A2 仅按本地 ASIN 报表数据筛选，配送方式/流量/30 天订单未补全")

    # 门槛 1（非 Prime/弱势）+ 门槛 2（价格 ≥ 我方×1.15）
    a2_gate: Dict[str, List[Dict[str, Any]]] = {}
    need_activity: List[str] = []
    for pkey, p in a2_parents.items():
        our_price = float(p.get("our_price") or 0)
        passed: List[Dict[str, Any]] = []
        pf = p["_a2_funnel"]
        for c in a2_pre.get(pkey) or []:
            ai = ainfo_all.get(c["asin"]) or {}
            ft = str(ai.get("fulfillmentType") or "").strip().upper()
            stars = _num(ai.get("stars")) if ai.get("stars") is not None else _num(c.get("stars"))
            ratings = _int(ai.get("ratings")) if ai.get("ratings") is not None else _int(c.get("ratings"))
            price = _num(ai.get("price")) if _num(ai.get("price")) > 0 else _num(c.get("price"))
            if cli is not None and not ai:
                pf["reject_no_asin_info"] += 1
                continue
            is_fbm = bool(ft) and ft not in ("AMZ", "FBA", "AMAZON")
            if cli is not None:
                if not is_fbm:
                    if not (stars and stars < FBA_MAX_STARS and ratings < FBA_MAX_RATINGS):
                        pf["reject_prime_strong"] += 1
                        continue
            if our_price > 0:
                if price <= 0 or price < our_price * ASIN_PRICE_PREMIUM:
                    pf["reject_price_low"] += 1
                    continue
            c2 = dict(c)
            c2.update({
                "fulfillment": ft or "?",
                "is_fbm": is_fbm,
                "stars": stars,
                "ratings": ratings,
                "price": price,
                "price_diff": (price / our_price - 1.0) if our_price > 0 else None,
                "title": str(ai.get("title") or c.get("title") or "")[:60],
                "brand": str(ai.get("brand") or ""),
            })
            passed.append(c2)
            if c2["asin"] not in need_activity:
                need_activity.append(c2["asin"])
        a2_gate[pkey] = passed

    # 门槛 3：当前活体且有真实流量（西柚 ASIN 流量 / 30 天订单，批量）
    traffic_map: Dict[str, Dict[str, Any]] = {}
    orders_map: Dict[str, int] = {}
    if cli is not None and need_activity:
        for i in range(0, len(need_activity), 100):
            chunk = need_activity[i:i + 100]
            res = _xiyou_call("get_asin_traffic", {
                "asins": chunk, "country": country,
                "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                "intent_summary": "ASIN 流量：确认截留目标当前在售且有真实流量",
            })
            if res.get("ok"):
                for ent in ((res.get("data") or {}).get("entities") or []):
                    code = str(ent.get("asin") or "").strip().upper()
                    if code:
                        traffic_map[code] = ent
            res = _xiyou_call("get_asin_orders_last_30_days", {
                "asins": chunk, "country": country,
                "user_task": "按 SOP 进攻队列为两店主推父 SKU 拓展 Exact 关键词并筛选高价有流量的 ASIN 截留目标，只做只读预览",
                "intent_summary": "ASIN 近 30 天订单：确认截留目标有稳定出单",
            })
            if res.get("ok"):
                for ent in ((res.get("data") or {}).get("entities") or []):
                    code = str(ent.get("asin") or "").strip().upper()
                    if code:
                        orders_map[code] = _int(ent.get("orders"))

    a2_rows: List[Dict[str, Any]] = []
    a2_bundles: List[Dict[str, Any]] = []
    for pkey, p in a2_parents.items():
        pf = p["_a2_funnel"]
        our_price = float(p.get("our_price") or 0)
        affordable = float(p.get("target_acos") or 0.25) * our_price * ASSUMED_CVR
        passed: List[Dict[str, Any]] = []
        for c in a2_gate.get(pkey) or []:
            tr = traffic_map.get(c["asin"]) or {}
            traffic = _int(tr.get("totalTraffic"))
            o30 = orders_map.get(c["asin"], 0)
            if cli is not None:
                if traffic <= 0 and o30 <= 0:
                    pf["reject_inactive"] += 1
                    continue
            bid = c.get("avg_cpc")
            if not bid or bid <= 0:
                bid = min(max(30.0, affordable), 80.0)
            c2 = dict(c)
            c2.update({
                "traffic_7d": traffic if cli is not None else None,
                "orders_30d": o30 if cli is not None else _int(c.get("orders")),
                "traffic_organic_7d": _int(tr.get("organicTraffic")) if tr else None,
                "traffic_ad_7d": _int(tr.get("advertisingTraffic")) if tr else None,
                "suggested_bid": _r2(bid),
            })
            passed.append(c2)
        passed.sort(key=lambda x: (-(x.get("orders_30d") or 0), -(x.get("traffic_7d") or 0), -(x.get("price_diff") or 0)))
        top = passed[:MAX_ASINS_PER_BUNDLE]
        p["_a2_passed"] = len(passed)
        if len(top) < MIN_ASINS_PER_BUNDLE:
            pf["reject_insufficient_bundle"] += 1
            p["_a2_bundle"] = None
            for c in top:
                c["bundle_ready"] = False
            p["_a2_rows"] = [
                _a2_row(p, c, our_price, False, f"合格 ASIN 仅 {len(top)} 个（<{MIN_ASINS_PER_BUNDLE}），暂不打包")
                for c in top
            ]
        else:
            budget = max(ASIN_START_BUDGET, 100.0 * len(top))
            p["_a2_bundle"] = {
                "shop_id": p["shop_id"],
                "shop_name": p["shop_name"],
                "parent_sku": p["parent_sku"],
                "parent_name": p.get("parent_name", ""),
                "our_price": our_price,
                "asin_count": len(top),
                "target_asins": [c["asin"] for c in top],
                "start_budget": budget,
                "action": f"建 1 条「高价截留 ASIN 活动」打包 {len(top)} 个目标 ASIN，起步预算 ¥{budget:g}/天",
                "from_a1": p.get("from_a1", True),
            }
            a2_bundles.append(p["_a2_bundle"])
            p["_a2_rows"] = [_a2_row(p, c, our_price, True, p["_a2_bundle"]["action"]) for c in top]
        p["_a2_pf"] = pf
        for k, v in pf.items():
            a2_funnel[f"a2_{k}"] += v
        a2_funnel["a2_selected_asins"] += len(p["_a2_rows"])
        if p["_a2_bundle"]:
            a2_funnel["a2_bundles"] += 1
        a2_rows.extend(p["_a2_rows"])

    a2_rows.sort(key=lambda r: (r["shop_id"], r["parent_sku"], -r["orders_30d"] if r["orders_30d"] is not None else 0))

    # ---------------- 西柚用量 ----------------
    xiyou_info: Dict[str, Any] = {
        "enabled": bool(cli is not None),
        "country": country,
        "usage_before": usage_before,
    }
    if cli is not None:
        try:
            st = cli.stats()
            quota = cli.quota_remote()
            xiyou_info.update({
                "calls": st.get("calls", 0),
                "cache_hits": st.get("cache_hits", 0),
                "credits_spent": st.get("credits_spent", 0.0),
                "credits_cached": st.get("credits_cached", 0.0),
                "skipped": st.get("skipped") or [],
                "errors": st.get("errors") or [],
                "usage_after": st.get("usage") or {},
                "remote_quota": (quota.get("data") or {}) if quota.get("ok") else {"error": quota.get("error")},
                "note": "西柚 MCP 由后端按需调用并落库缓存（翻译永久、词指标/ASIN 信息 14 天）；前端不直调。",
            })
        except Exception as exc:  # noqa: BLE001
            xiyou_info["error"] = str(exc)
    else:
        xiyou_info["note"] = "西柚未启用或初始化失败，仅本地数据"

    funnel_out = dict(funnel)
    funnel_out.update(dict(a2_funnel))
    warnings.append(
        "A1/A2 仅为只读待建清单：未创建任何广告、未改任何竞价/预算；建活动前请人工复核并走既有建活动接口"
    )
    if any(not info.get("ok") for info in roll_meta.values()):
        warnings.append("部分店铺近 30 天产品报表不可用，主力父 SKU 筛选可能偏少")
    return {
        "ok": True,
        "readonly": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "country": country,
        "window": window,
        "window_30d": {"start": start30, "end": end, "days": wq.TACOS_WINDOW_DAYS},
        "thresholds": {
            "min_main_orders": MIN_MAIN_ORDERS,
            "min_real_margin": MIN_REAL_MARGIN,
            "max_exact_campaigns": MAX_EXACT_CAMPAIGNS,
            "top_parents_per_shop": top_parents,
            "min_weekly_volume": MIN_WEEKLY_VOLUME,
            "min_fbm_win_rate": MIN_FBM_WIN_RATE,
            "assumed_cvr": ASSUMED_CVR,
            "exact_start_budget": EXACT_START_BUDGET,
            "asin_start_budget": ASIN_START_BUDGET,
            "asin_price_premium": ASIN_PRICE_PREMIUM,
            "fba_max_stars": FBA_MAX_STARS,
            "fba_max_ratings": FBA_MAX_RATINGS,
            "max_words_per_parent": MAX_WORDS_PER_PARENT,
            "max_asins_per_bundle": MAX_ASINS_PER_BUNDLE,
            "min_asins_per_bundle": MIN_ASINS_PER_BUNDLE,
            "fbm_win_rate_formula": "0.6×非 Prime 占比 + 0.4×低评分(<4.0)占比（启发式参考）",
        },
        "a1": {
            "total": len(a1_rows),
            "parents_total": len(selected),
            "parents": selected,
            "rows": a1_rows,
            "funnel": {k: v for k, v in funnel_out.items() if k.startswith("a1_")},
        },
        "a2": {
            "total": len(a2_rows),
            "parents_total": len(a2_parents),
            "bundles": a2_bundles,
            "bundles_total": len(a2_bundles),
            "rows": a2_rows,
            "parents": [
                {
                    "shop_id": p["shop_id"], "shop_name": p["shop_name"], "parent_sku": p["parent_sku"],
                    "parent_name": p.get("parent_name", ""), "our_price": p.get("our_price", 0),
                    "from_a1": p.get("from_a1", True),
                    "bundle": p.get("_a2_bundle"),
                    "funnel": dict(p.get("_a2_pf") or {}),
                    "passed": p.get("_a2_passed", 0),
                }
                for p in a2_parents.values()
            ],
            "funnel": {k: v for k, v in funnel_out.items() if k.startswith("a2_")},
        },
        "xiyou": xiyou_info,
        "warnings": warnings,
    }


def _a2_row(p: Dict[str, Any], c: Dict[str, Any], our_price: float, ready: bool, action: str) -> Dict[str, Any]:
    return {
        "shop_id": p["shop_id"],
        "shop_name": p["shop_name"],
        "parent_sku": p["parent_sku"],
        "parent_name": p.get("parent_name", ""),
        "our_price": our_price,
        "target_asin": c["asin"],
        "target_title": c.get("title", ""),
        "brand": c.get("brand", ""),
        "fulfillment": c.get("fulfillment", "?"),
        "is_fbm": bool(c.get("is_fbm")),
        "price": _r2(c.get("price")),
        "price_diff": _r4(c.get("price_diff")) if c.get("price_diff") is not None else None,
        "stars": _r2(c.get("stars")) if c.get("stars") else None,
        "ratings": _int(c.get("ratings")),
        "orders_30d": c.get("orders_30d"),
        "traffic_7d": c.get("traffic_7d"),
        "traffic_organic_7d": c.get("traffic_organic_7d"),
        "traffic_ad_7d": c.get("traffic_ad_7d"),
        "suggested_bid": c.get("suggested_bid"),
        "sources": sorted(c.get("sources") or []),
        "local_orders_90d": _int(c.get("orders")),
        "dedupe_status": "未投放（近 90 天该父体无该 ASIN 曝光/花费）",
        "bundle_ready": ready,
        "start_budget": ASIN_START_BUDGET if ready else None,
        "action": action,
    }
