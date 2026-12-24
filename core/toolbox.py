"""广告工具箱（只读）：把西柚 MCP 包装成 3 个「点一下就能用」的入口。

1. ``optimize_words``    一键优化词库：按店铺 / 主题聚合搜索词，西柚补全中文 / 周搜索量 / FBM 折算 CPC，
                         直接分成「保留好词 / 建议删除废词 / 新增推荐词 / 竞品品牌词」四组。
2. ``fbm_words``         给产品找 FBM 词 & 开广告：用户勾选父 SKU + 填默认估算毛利率，
                         直接给出每个品最推荐的 3~5 个 Exact 词 + 1~5 个高价有流量非 Prime 竞品 ASIN。
3. ``competitor_lookup`` 反查竞品：输入竞品 ASIN 或核心词，西柚反查自然词 / 广告词 / 价格配送，
                         只标出「我还没覆盖且 FBM 投得起」的词。

红线：只读，不创建/暂停任何广告，不改 Listing / 主图；不产生「开发缺失变体」类建议。
所有西柚调用均走后端 ``XiyouClient``（带本地缓存与额度守卫），前端不直调。
"""
from __future__ import annotations

import datetime
import re
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import attack_queue as aq
from core import database as db
from core import weekly_queue as wq
from core import translator as _tr

_ASIN_RE = re.compile(r"^[A-Z0-9]{10}$")
_TASK_FBM = "按广告工具箱为选中的父 SKU 找 FBM 可投的 Exact 关键词与高价非 Prime 竞品 ASIN，只读"
_TASK_WORD = "按广告工具箱优化词库：补全中文翻译、周搜索量与 FBM 折算 CPC，只读"
_TASK_COMP = "按广告工具箱反查竞品 ASIN 的自然词/广告词/价格配送，只读"


def _r2(v: Any) -> float:
    try:
        return round(float(v), 2)
    except Exception:  # noqa: BLE001
        return 0.0


def _r4(v: Any) -> float:
    try:
        return round(float(v), 4)
    except Exception:  # noqa: BLE001
        return 0.0


def _int(v: Any) -> int:
    try:
        return int(float(v))
    except Exception:  # noqa: BLE001
        return 0


def _num(v: Any) -> float:
    try:
        return float(v)
    except Exception:  # noqa: BLE001
        return 0.0


def _cpc_text(bid: Any) -> str:
    b = _num(bid)
    if b <= 0:
        return ""
    return f"¥{b * 0.5:.1f}~¥{b * 0.6:.1f}"


def _info_fields(info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = {
        "weekly_search_volume": None,
        "monthly_search_volume": None,
        "aba_rank": None,
        "suggested_bid": None,
        "competitive_difficulty": None,
        "xiyou_zh": "",
    }
    if not info:
        return out
    aba = info.get("abaReport") or {}
    cpc = info.get("costPerClick") or {}
    vol = _int(aba.get("weeklySearchVolume")) if aba and aba.get("weeklySearchVolume") is not None else None
    out.update({
        "weekly_search_volume": vol,
        "monthly_search_volume": int(round(vol * 4.3)) if vol is not None else None,
        "aba_rank": _int(aba.get("searchFrequencyRank")) if aba and aba.get("searchFrequencyRank") is not None else None,
        "suggested_bid": _r2(cpc.get("value")) if cpc and cpc.get("value") is not None else None,
        "competitive_difficulty": info.get("competitiveDifficulty"),
        "xiyou_zh": str(info.get("searchTermZh") or info.get("translationZh") or ""),
    })
    return out


def _make_client(conn: Any, task: str, intent: str, run_budget: float, client: Any = None):
    if client is not None:
        return client
    try:
        from core import xiyou_client as xc
        return xc.XiyouClient(conn, run_budget=run_budget, user_task=task, intent_summary=intent)
    except Exception:  # noqa: BLE001
        return None


def _call(cli: Any, tool: str, args: Dict[str, Any], task: str, intent: str) -> Dict[str, Any]:
    if cli is None:
        return {"ok": False, "error": "xiyou disabled"}
    payload = dict(args)
    payload.setdefault("user_task", task)
    payload.setdefault("intent_summary", intent)
    try:
        return cli.call(tool, payload)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def _xiyou_block(cli: Any, conn: Any, usage_before: Dict[str, Any]) -> Dict[str, Any]:
    if cli is None:
        return {"enabled": False, "calls": 0, "cache_hits": 0, "credits_spent": 0.0,
                "credits_cached": 0.0, "errors": [], "usage_before": usage_before, "usage_after": usage_before}
    try:
        st = cli.stats()
    except Exception:  # noqa: BLE001
        st = {}
    return {
        "enabled": True,
        "calls": st.get("calls", 0),
        "cache_hits": st.get("cache_hits", 0),
        "credits_spent": st.get("credits_spent", 0.0),
        "credits_cached": st.get("credits_cached", 0.0),
        "errors": st.get("errors") or [],
        "usage_before": usage_before,
        "usage_after": st.get("usage") or {},
    }


def _load_scope(
    conn: Any,
    shop_id: str,
    cache_dir: Optional[str],
    refresh_reports: bool,
    report_loader: Any = None,
    metrics_loader: Any = None,
    report_ttl_hours: float = 6.0,
) -> Dict[str, Any]:
    """加载工具箱需要的公共数据（窗口 / 产品 / 活动报表 / 近 30 天滚动指标）。"""
    shop_id = str(shop_id or "").strip()
    shop_filter = [shop_id] if shop_id else None
    window = wq.resolve_window(conn, days=wq.DEFAULT_DAYS, attribution_days=wq.DEFAULT_ATTRIBUTION_DAYS)
    end = window["end"]
    end_d = wq._parse_date(end) or datetime.date.today()
    start30 = (end_d - datetime.timedelta(days=wq.TACOS_WINDOW_DAYS - 1)).isoformat()
    start90 = (end_d - datetime.timedelta(days=aq.LOCAL_REUSE_DAYS - 1)).isoformat()

    names = wq._shop_names(conn)
    lookup, prices = wq._load_parent_lookup(conn)
    products = aq._load_products(conn)
    board_fin, _ = wq._load_board_metrics(conn, shop_ids=shop_filter)
    details_campaigns, _ = wq._load_campaign_details(cache_dir=cache_dir, shop_ids=shop_filter)

    if shop_filter:
        shop_ids = shop_filter
    else:
        ids = set()
        for key, p in products.items():
            sid = str(p.get("shop_id") or "")
            if sid:
                ids.add(sid)
        shop_ids = sorted(ids)

    campaigns30, _ = wq._load_campaign_report(
        conn, shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=report_loader, details_campaigns=details_campaigns, ttl_hours=report_ttl_hours,
    )
    rolling_raw, _ = wq._load_rolling_metrics(
        shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=metrics_loader, ttl_hours=report_ttl_hours,
    )
    rolling: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for sid, pmap in (rolling_raw or {}).items():
        rolling[sid] = {}
        for parent, raw in (pmap or {}).items():
            rolling[sid][str(parent)] = wq._rolling_derived(raw if isinstance(raw, dict) else {})
    return {
        "shop_id": shop_id, "shop_ids": shop_ids, "names": names, "lookup": lookup,
        "prices": prices, "products": products, "board_fin": board_fin,
        "details_campaigns": details_campaigns, "campaigns30": campaigns30, "rolling": rolling,
        "window": window, "start30": start30, "start90": start90, "end": end, "end_d": end_d,
    }


def _parent_in_scope(p: Dict[str, Any], shop_id: str, theme: str) -> bool:
    if shop_id and str(p.get("shop_id") or "") != shop_id:
        return False
    if theme and str(p.get("theme") or "").strip() != theme:
        return False
    return True


# ---------------------------------------------------------------------------
# 0) 选项：主题 / 父 SKU 列表（给页面下拉与勾选面板用，不调西柚）
# ---------------------------------------------------------------------------
def list_options(shop_id: str = "", conn: Any = None, cache_dir: Optional[str] = None,
                 report_loader: Any = None, metrics_loader: Any = None) -> Dict[str, Any]:
    conn = conn or db.get_conn()
    ctx = _load_scope(conn, shop_id, cache_dir, False, report_loader, metrics_loader)
    themes: Dict[str, int] = defaultdict(int)
    parents: List[Dict[str, Any]] = []
    for key, p in ctx["products"].items():
        sid = str(p.get("shop_id") or "")
        if shop_id and sid != shop_id:
            continue
        theme = str(p.get("theme") or "").strip()
        if theme:
            themes[theme] += 1
    for key, p in ctx["products"].items():
        sid = str(p.get("shop_id") or "")
        if shop_id and sid != shop_id:
            continue
        parent = str(p.get("parent_sku") or "")
        if not parent:
            continue
        bf = ctx["board_fin"].get((sid, parent)) or {}
        m = (ctx["rolling"].get(sid) or {}).get(parent) or {}
        orders = max(_int(m.get("orders")), _int(bf.get("qty")))
        parents.append({
            "shop_id": sid,
            "shop_name": ctx["names"].get(sid, ""),
            "parent_sku": parent,
            "parent_name": str(p.get("title") or "")[:48],
            "theme": str(p.get("theme") or ""),
            "our_price": _r2(p.get("avg_price")),
            "orders": orders,
            "sales_ex_30d": _r2(m.get("sales_ex")),
            "margin_suspect": bool(bf.get("margin_suspect")),
            "profit_rate": bf.get("profit_rate"),
        })
    parents.sort(key=lambda x: (-x["orders"], -(x["sales_ex_30d"] or 0), x["parent_sku"]))
    return {
        "ok": True,
        "readonly": True,
        "shop_id": shop_id,
        "shop_name": ctx["names"].get(shop_id, ""),
        "window": ctx["window"],
        "window_30d": {"start": ctx["start30"], "end": ctx["end"]},
        "themes": [{"theme": k, "parents": v} for k, v in sorted(themes.items(), key=lambda kv: (-kv[1], kv[0]))],
        "parents": parents[:400],
        "parents_total": len(parents),
    }


# ---------------------------------------------------------------------------
# 1) 一键优化词库
# ---------------------------------------------------------------------------
def optimize_words(
    shop_id: str = "",
    theme: str = "",
    client: Any = None,
    conn: Any = None,
    cache_dir: Optional[str] = None,
    refresh_reports: bool = False,
    report_loader: Any = None,
    metrics_loader: Any = None,
    country: str = "JP",
    run_budget: float = 600.0,
    limit: int = 80,
    enable_xiyou: bool = True,
) -> Dict[str, Any]:
    """按店铺或主题优化词库：保留好词 / 建议删除废词 / 新增推荐词 / 竞品品牌词标红。"""
    conn = conn or db.get_conn()
    shop_id = str(shop_id or "").strip()
    theme = str(theme or "").strip()
    if not shop_id and not theme:
        return {"ok": False, "readonly": True, "error": "请选择一个店铺或主题"}

    ctx = _load_scope(conn, shop_id, cache_dir, refresh_reports, report_loader, metrics_loader)
    lookup = ctx["lookup"]
    products = ctx["products"]
    start30, end, start90 = ctx["start30"], ctx["end"], ctx["start90"]

    scope_parents: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for key, p in products.items():
        if _parent_in_scope(p, shop_id, theme):
            scope_parents[(str(p["shop_id"]), str(p["parent_sku"]))] = p

    warnings: List[str] = []
    if not scope_parents:
        return {"ok": False, "readonly": True, "error": "该店铺 / 主题下没有匹配的产品"}

    # ---- 当前在投搜索词聚合（近 30 天）----
    terms: Dict[str, Dict[str, Any]] = {}
    try:
        rows = conn.execute(
            "SELECT search_term, match_type, impressions, clicks, ad_cost, ad_orders, ad_sales, msku, asin, shop_id "
            "FROM ad_search_terms_daily WHERE report_date BETWEEN ? AND ?",
            (start30, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        sid = str(d.get("shop_id") or "")
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        parent = lookup["sku"].get((sid, msku), "") or lookup["asin"].get((sid, asin), "")
        if not parent or (sid, parent) not in scope_parents:
            continue
        term = str(d.get("search_term") or "").strip()
        if not term:
            continue
        low = term.lower()
        x = terms.get(low)
        if x is None:
            x = {"term": term, "impressions": 0, "clicks": 0, "cost": 0.0, "orders": 0,
                 "sales": 0.0, "match_types": set(), "parents": set()}
            terms[low] = x
        x["impressions"] += _int(d.get("impressions"))
        x["clicks"] += _int(d.get("clicks"))
        x["cost"] += _num(d.get("ad_cost"))
        x["orders"] += _int(d.get("ad_orders"))
        x["sales"] += _num(d.get("ad_sales"))
        mt = str(d.get("match_type") or "").strip()
        if mt:
            x["match_types"].add(mt)
        x["parents"].add(f"{sid}|{parent}")

    # ---- 已有活动关键词（enabled / paused）----
    existing_kw: Dict[Tuple[str, str], set] = aq._existing_keywords(
        ctx["details_campaigns"], ctx["campaigns30"], ctx["shop_ids"])
    covered_terms = set(terms.keys())
    for pair in scope_parents:
        covered_terms |= existing_kw.get(pair, set())

    # ---- 新增推荐词：跨 13 店同主题已验证出单词 ----
    themes_in_scope = {str(p.get("theme") or "").strip() for p in scope_parents.values()}
    themes_in_scope.discard("")
    theme_index: Dict[str, set] = defaultdict(set)
    for key, p in products.items():
        th = str(p.get("theme") or "").strip()
        if th in themes_in_scope:
            theme_index[th].add((str(p["shop_id"]), str(p["parent_sku"])))
    reuse = aq._local_theme_terms(conn, shop_id, theme_index, lookup, start90, end) if theme_index else {}
    add_cands: List[Dict[str, Any]] = []
    for low, x in reuse.items():
        if low in covered_terms:
            continue
        if wq._detect_brand(x["term"]):
            continue
        add_cands.append({
            "term": x["term"], "local_orders": x["orders"], "local_shops": len(x["shops"]),
            "source": "13店同主题复用",
        })
    add_cands.sort(key=lambda x: (-x["local_orders"], -x["local_shops"], x["term"]))
    add_cands = add_cands[:25]

    # ---- 西柚补全（翻译 + 词指标）----
    usage_before: Dict[str, Any] = {}
    cli = None
    if enable_xiyou:
        try:
            from core import xiyou_client as xc
            usage_before = xc.usage_summary(conn)
        except Exception:  # noqa: BLE001
            usage_before = {}
        cli = _make_client(conn, _TASK_WORD, "优化词库：补全词中文、周搜索量与 FBM 折算 CPC", run_budget, client)

    # 先粗分，再只对要展示的词调西柚，控制 credits
    def _classify(x: Dict[str, Any]) -> str:
        term = x["term"]
        if wq._detect_brand(term):
            return "brand"
        orders, cost, sales = x["orders"], x["cost"], x["sales"]
        acos = (cost / sales) if sales > 0 else None
        if orders >= 2:
            return "keep"
        if orders == 1 and (acos is None or acos <= 0.5):
            return "keep"
        if orders == 0:
            # 0 单：花费 ≥ ¥300 或点击 ≥ 10 才建议删除，避免把只花了几十日元的长尾词全列成废词
            if cost >= 300 or x["clicks"] >= 10:
                return "delete"
            return "skip"
        if orders == 1:
            return "delete"
        return "skip"

    buckets: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for low, x in terms.items():
        g = _classify(x)
        if g == "skip":
            continue
        buckets[g].append(x)

    for g in buckets:
        if g == "delete":
            buckets[g].sort(key=lambda x: -x["cost"])
        elif g == "keep":
            buckets[g].sort(key=lambda x: (-x["orders"], -x["sales"], x["cost"]))
        else:
            buckets[g].sort(key=lambda x: -x["cost"])

    show_terms: List[str] = []
    seen_show = set()
    for g in ("keep", "delete", "brand"):
        for x in buckets[g][:limit]:
            if x["term"].lower() not in seen_show:
                seen_show.add(x["term"].lower())
                show_terms.append(x["term"])
    for x in add_cands:
        if x["term"].lower() not in seen_show:
            seen_show.add(x["term"].lower())
            show_terms.append(x["term"])

    # 中文用本地词库补（语义翻译不占西柚额度，缺的由 AI 对话补）
    trans: Dict[str, str] = {t: _tr.zh_of_term(t) for t in show_terms}
    kinfo: Dict[str, Dict[str, Any]] = {}
    if cli is not None:
        # 西柚只给「新增推荐词」（投前体检）与「1 单词」（定生死）补指标；本地已出单好词 / 0 单废词不占额度
        enrich_terms: List[str] = []
        seen_enrich = set()
        for x in add_cands:
            low = x["term"].lower()
            if low not in seen_enrich:
                seen_enrich.add(low)
                enrich_terms.append(x["term"])
        for x in buckets["delete"][:limit]:
            if x["orders"] == 1:
                low = x["term"].lower()
                if low not in seen_enrich:
                    seen_enrich.add(low)
                    enrich_terms.append(x["term"])
        if enrich_terms:
            try:
                kinfo = cli.keyword_info(enrich_terms, country=country) or {}
            except Exception as exc:  # noqa: BLE001
                warnings.append(f"西柚词指标失败：{exc}")

    def _row(term: str, action: str, reason: str, base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        info = kinfo.get(term.lower())
        fields = _info_fields(info)
        brand = wq._detect_brand(term)
        zh = fields.get("xiyou_zh") or trans.get(term) or ""
        b = base or {}
        orders = b.get("orders", 0)
        cost = b.get("cost", 0.0)
        sales = b.get("sales", 0.0)
        acos = (cost / sales) if sales > 0 else None
        return {
            "word": term,
            "zh": zh,
            "weekly_search_volume": fields["weekly_search_volume"],
            "monthly_search_volume": fields["monthly_search_volume"],
            "suggested_bid": fields["suggested_bid"],
            "fbm_cpc_text": _cpc_text(fields["suggested_bid"]),
            "action": action,
            "reason": reason,
            "brand_term": brand,
            "orders": orders,
            "cost": _r2(cost),
            "acos": _r4(acos) if acos is not None else None,
            "local_orders": b.get("local_orders"),
            "local_shops": b.get("local_shops"),
            "source": b.get("source") or "本地搜索词",
        }

    keep_rows: List[Dict[str, Any]] = []
    for x in buckets["keep"][:limit]:
        acos = (x["cost"] / x["sales"]) if x["sales"] > 0 else None
        reason = f"已出 {x['orders']} 单" + (f" · ACOS {acos * 100:.0f}%" if acos is not None else "")
        keep_rows.append(_row(x["term"], "保留", reason, x))
    delete_rows: List[Dict[str, Any]] = []
    for x in buckets["delete"][:limit]:
        if x["orders"] == 0:
            reason = f"0 单已花 ¥{x['cost']:.0f}（{x['clicks']} 次点击）"
        else:
            acos = (x["cost"] / x["sales"]) if x["sales"] > 0 else None
            reason = f"仅 1 单" + (f" · ACOS {acos * 100:.0f}% 偏高" if acos is not None else "")
        delete_rows.append(_row(x["term"], "删除", reason, x))
    brand_rows: List[Dict[str, Any]] = []
    for x in buckets["brand"][:limit]:
        b = wq._detect_brand(x["term"])
        brand_rows.append(_row(x["term"], "精准否定", f"竞品品牌词：{b}", x))
    add_rows: List[Dict[str, Any]] = []
    for x in add_cands:
        r = _row(x["term"], "新增", f"其他 {x['local_shops']} 个店同主题已验证出单 {x['local_orders']} 单", x)
        add_rows.append(r)

    # 新增词二次过滤：西柚有指标且有搜索量才推荐
    filtered_add: List[Dict[str, Any]] = []
    for r in add_rows:
        vol = r.get("weekly_search_volume")
        if vol is None or vol < 100 or not r.get("suggested_bid"):
            continue
        filtered_add.append(r)
    add_rows = filtered_add[:15]

    if cli is not None:
        try:
            cli.quota_remote()
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "readonly": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "shop_id": shop_id,
        "shop_name": ctx["names"].get(shop_id, ""),
        "theme": theme,
        "window": ctx["window"],
        "window_30d": {"start": start30, "end": end},
        "groups": {
            "keep": keep_rows,
            "delete": delete_rows,
            "add": add_rows,
            "brand": brand_rows,
        },
        "counts": {
            "keep": len(buckets["keep"]),
            "delete": len(buckets["delete"]),
            "add": len(add_rows),
            "brand": len(buckets["brand"]),
            "terms_total": len(terms),
            "parents": len(scope_parents),
        },
        "xiyou": _xiyou_block(cli, conn, usage_before),
        "warnings": warnings,
        "note": "只读建议：勾选后生成广告计划，不会直接改线上广告。",
    }


# ---------------------------------------------------------------------------
# 2) 给产品找 FBM 词 & 开广告
# ---------------------------------------------------------------------------
def _existing_asins_30d(conn: Any, sid: str, parent: str, lookup: Dict[str, Any],
                        start: str, end: str) -> set:
    out = set()
    try:
        rows = conn.execute(
            "SELECT target_asin, impressions, ad_cost, asin, msku FROM ad_search_asin_daily "
            "WHERE shop_id = ? AND report_date BETWEEN ? AND ?",
            (sid, start, end),
        ).fetchall()
    except Exception:  # noqa: BLE001
        return out
    for r in rows:
        d = dict(r) if hasattr(r, "keys") else {}
        msku = str(d.get("msku") or "").strip().upper()
        asin = str(d.get("asin") or "").strip().upper()
        p = lookup["sku"].get((sid, msku), "") or lookup["asin"].get((sid, asin), "")
        if p != parent:
            continue
        if _int(d.get("impressions")) > 0 or _num(d.get("ad_cost")) > 0:
            ta = str(d.get("target_asin") or "").strip().upper()
            if ta:
                out.add(ta)
    return out


def fbm_words(
    shop_id: str,
    parent_skus: Iterable[str],
    margin: float = 0.35,
    client: Any = None,
    conn: Any = None,
    cache_dir: Optional[str] = None,
    refresh_reports: bool = False,
    report_loader: Any = None,
    metrics_loader: Any = None,
    country: str = "JP",
    run_budget: float = 1500.0,
    max_words: int = 5,
    max_asins: int = 5,
    enable_xiyou: bool = True,
) -> Dict[str, Any]:
    """给勾选的父 SKU 找 FBM 可投 Exact 词（3~5 个）+ 高价有流量非 Prime 竞品 ASIN（1~5 个）。"""
    conn = conn or db.get_conn()
    shop_id = str(shop_id or "").strip()
    parents = [str(x).strip() for x in (parent_skus or []) if str(x).strip()]
    if not shop_id:
        return {"ok": False, "readonly": True, "error": "请选择店铺"}
    if not parents:
        return {"ok": False, "readonly": True, "error": "请至少勾选一个父 SKU"}
    margin = float(margin)
    if not (0.05 <= margin <= 0.9):
        return {"ok": False, "readonly": True, "error": "估算毛利率应在 5% ~ 90% 之间"}
    max_words = max(1, min(5, _int(max_words) or 5))
    max_asins = max(1, min(5, _int(max_asins) or 5))

    ctx = _load_scope(conn, shop_id, cache_dir, refresh_reports, report_loader, metrics_loader)
    lookup = ctx["lookup"]
    products = ctx["products"]
    names = ctx["names"]
    start30, end, start90 = ctx["start30"], ctx["end"], ctx["start90"]
    warnings: List[str] = []

    usage_before: Dict[str, Any] = {}
    cli = None
    if enable_xiyou:
        try:
            from core import xiyou_client as xc
            usage_before = xc.usage_summary(conn)
        except Exception:  # noqa: BLE001
            usage_before = {}
        cli = _make_client(conn, _TASK_FBM, "给产品找 FBM 词 & 竞品 ASIN：勾选父 SKU 后推荐 Exact 词与截留目标", run_budget, client)

    # 主题索引（跨店复用词）
    theme_index: Dict[str, set] = defaultdict(set)
    for key, p in products.items():
        th = str(p.get("theme") or "").strip()
        if th:
            theme_index[th].add((str(p["shop_id"]), str(p["parent_sku"])))
    existing_kw = aq._existing_keywords(ctx["details_campaigns"], ctx["campaigns30"], ctx["shop_ids"])
    exact_counts = aq._parent_exact_counts(ctx["campaigns30"], ctx["shop_ids"])

    target_acos = min(0.5, max(0.08, margin * 0.65))
    out_parents: List[Dict[str, Any]] = []

    for parent in parents:
        key = f"{shop_id}|{parent}"
        p = products.get(key)
        if not p:
            warnings.append(f"{parent}：店铺 {shop_id} 下未找到该父 SKU，已跳过")
            continue
        our_price = _num(p.get("avg_price"))
        affordable = round(target_acos * our_price * aq.ASSUMED_CVR, 2) if our_price > 0 else 0.0
        theme = str(p.get("theme") or "").strip()
        own_asins = [a for a in (p.get("asins") or []) if _ASIN_RE.match(a or "")]
        cov_kw = set(existing_kw.get((shop_id, parent), set()))

        # ---------- 候选词 ----------
        cand: Dict[str, Dict[str, Any]] = {}
        if theme:
            reuse = aq._local_theme_terms(conn, shop_id, {theme: theme_index.get(theme, set())}, lookup, start90, end)
            for low, x in reuse.items():
                if low in cov_kw or wq._detect_brand(x["term"]):
                    continue
                cand[low] = {"term": x["term"], "source": "13店同主题复用",
                             "local_orders": x["orders"], "local_shops": len(x["shops"]),
                             "xiyou_traffic": 0}
        if cli is not None and own_asins:
            res = _call(cli, "get_asin_keywords", {
                "asin": own_asins[0], "country": country, "page_size": 20,
            }, _TASK_FBM, "ASIN 反查关键词：为勾选的父 SKU 补充候选 Exact 词")
            if res.get("ok"):
                for it in ((res.get("data") or {}).get("list") or []):
                    term = str(it.get("searchTerm") or "").strip()
                    if not term:
                        continue
                    low = term.lower()
                    if low in cov_kw or wq._detect_brand(term):
                        continue
                    tr = ((it.get("trafficSummary") or {}).get("traffic") or {})
                    traffic = _int(tr.get("total"))
                    if low not in cand:
                        cand[low] = {"term": term, "source": "西柚ASIN反查", "local_orders": 0,
                                     "local_shops": 0, "xiyou_traffic": traffic}
                    else:
                        cand[low]["xiyou_traffic"] = traffic
            else:
                warnings.append(f"{parent}：西柚 ASIN 反查失败（{res.get('error') or '未知错误'}）")

        word_rows: List[Dict[str, Any]] = []
        analysis_cache: Dict[str, List[Dict[str, Any]]] = {}
        if cand:
            cand_list = list(cand.values())
            terms_all = [c["term"] for c in cand_list]
            kinfo: Dict[str, Dict[str, Any]] = {}
            trans: Dict[str, str] = {t: _tr.zh_of_term(t) for t in terms_all}
            if cli is not None:
                try:
                    kinfo = cli.keyword_info(terms_all, country=country) or {}
                except Exception as exc:  # noqa: BLE001
                    warnings.append(f"{parent}：西柚词指标失败：{exc}")
            pool: List[Dict[str, Any]] = []
            for c in cand_list:
                info = kinfo.get(c["term"].lower())
                f = _info_fields(info)
                vol = f["weekly_search_volume"]
                bid = f["suggested_bid"]
                if vol is not None and vol < aq.MIN_WEEKLY_VOLUME:
                    continue
                if bid is None:
                    continue
                if affordable > 0 and bid * 0.5 > affordable:
                    continue
                c2 = dict(c)
                c2.update(f)
                c2["zh"] = f.get("xiyou_zh") or trans.get(c["term"]) or ""
                c2["affordable_cpc"] = affordable
                c2["fbm_cpc_text"] = _cpc_text(bid)
                pool.append(c2)
            # 排序：本地出单 + 搜索量 + 西柚反查流量
            pool.sort(key=lambda x: (-(x.get("local_orders") or 0), -(x.get("weekly_search_volume") or 0),
                                     -(x.get("xiyou_traffic") or 0)))
            pool = pool[:8]

            # 过 FBM 胜率检查（只对前 8 个词调分析）
            win_info: Dict[str, Dict[str, Any]] = {}
            if cli is not None and pool:
                need_asins: List[str] = []
                for item in pool:
                    res = _call(cli, "get_keyword_asin_analysis", {
                        "keyword": item["term"], "country": country, "page": 1, "page_size": 5,
                    }, _TASK_FBM, "关键词 ASIN 分析：判断 FBM 胜率（非 Prime / 低评分占比）")
                    items = aq._asin_items_from_analysis((res.get("data") or {}).get("list") or [], 5) if res.get("ok") else []
                    analysis_cache[item["term"].lower()] = items
                    for a in items[:3]:
                        if a["asin"] not in need_asins:
                            need_asins.append(a["asin"])
                ainfo: Dict[str, Dict[str, Any]] = {}
                if need_asins:
                    res = _call(cli, "get_asin_info", {
                        "asins": need_asins[:100], "country": country,
                    }, _TASK_FBM, "ASIN 信息：判定前排竞品配送方式、评分与评论数")
                    if res.get("ok"):
                        for ent in ((res.get("data") or {}).get("entities") or []):
                            code = str(ent.get("asin") or "").strip().upper()
                            if code:
                                ainfo[code] = ent
                for item in pool:
                    items = analysis_cache.get(item["term"].lower()) or []
                    win, np_share, lr_share, n = aq._compute_win_rate(items, ainfo)
                    win_info[item["term"].lower()] = {
                        "win_rate": win, "non_prime_share": np_share, "low_rating_share": lr_share, "n": n,
                    }
            for item in pool:
                wi = win_info.get(item["term"].lower()) or {}
                if cli is not None and wi.get("n", 0) > 0 and wi.get("win_rate", 0) < aq.MIN_FBM_WIN_RATE:
                    continue
                win_rate = wi.get("win_rate")
                reasons = []
                if item.get("local_orders"):
                    reasons.append(f"其他 {item.get('local_shops', 1)} 店同主题出单 {item['local_orders']} 单")
                if item.get("source") == "西柚ASIN反查":
                    reasons.append("西柚反查本店 ASIN 命中")
                if win_rate is not None:
                    reasons.append(f"FBM 胜率参考 {win_rate * 100:.0f}%")
                reasons.append(f"周搜索量 {item.get('weekly_search_volume')}")
                word_rows.append({
                    "keyword": item["term"],
                    "zh": item.get("zh") or "",
                    "weekly_search_volume": item.get("weekly_search_volume"),
                    "suggested_bid": item.get("suggested_bid"),
                    "fbm_cpc_text": item.get("fbm_cpc_text"),
                    "affordable_cpc": affordable,
                    "fbm_win_rate_ref": _r4(win_rate) if win_rate is not None else None,
                    "source": item.get("source"),
                    "reason": "；".join(reasons),
                    "action": "建 Exact（单活动 1 词）",
                })
                if len(word_rows) >= max_words:
                    break

        # ---------- 竞品 ASIN（1~5 个，不要求凑满 3 个）----------
        asin_rows: List[Dict[str, Any]] = []
        covered_asins = _existing_asins_30d(conn, shop_id, parent, lookup, start30, end)
        our_asins = set(own_asins)
        asin_cands: Dict[str, Dict[str, Any]] = {}
        picked_terms = aq._parent_top_terms(conn, shop_id, parent, lookup, start30, end, limit=2)
        for term in picked_terms:
            res = _call(cli, "get_keyword_asin_analysis", {
                "keyword": term, "country": country, "page": 1, "page_size": 10,
            }, _TASK_FBM, "关键词 ASIN 分析：为勾选的父 SKU 抓同词竞品 ASIN")
            if not res.get("ok"):
                continue
            for a in aq._asin_items_from_analysis((res.get("data") or {}).get("list") or [], 10):
                code = a["asin"]
                if code in our_asins or code in covered_asins or code in asin_cands:
                    continue
                if our_price > 0 and a["price"] and a["price"] < our_price * aq.ASIN_PRICE_PREMIUM:
                    continue
                asin_cands[code] = a
        if asin_cands:
            codes = list(asin_cands.keys())[:30]
            ainfo2: Dict[str, Dict[str, Any]] = {}
            if cli is not None:
                res = _call(cli, "get_asin_info", {"asins": codes, "country": country},
                            _TASK_FBM, "ASIN 信息：核对竞品配送方式、售价、评分与评论数")
                if res.get("ok"):
                    for ent in ((res.get("data") or {}).get("entities") or []):
                        code = str(ent.get("asin") or "").strip().upper()
                        if code:
                            ainfo2[code] = ent
            gated: List[Dict[str, Any]] = []
            for code in codes:
                a = asin_cands[code]
                ai = ainfo2.get(code) or {}
                ft = str(ai.get("fulfillmentType") or "").strip().upper()
                is_fbm = bool(ft) and ft not in ("AMZ", "FBA", "AMAZON")
                stars = _num(ai.get("stars")) if ai.get("stars") is not None else _num(a.get("stars"))
                ratings = _int(ai.get("ratings")) if ai.get("ratings") is not None else _int(a.get("ratings"))
                price = _num(ai.get("price")) if _num(ai.get("price")) > 0 else _num(a.get("price"))
                if cli is not None and not ai:
                    continue
                if cli is not None and not is_fbm:
                    if not (stars and stars < aq.FBA_MAX_STARS and ratings < aq.FBA_MAX_RATINGS):
                        continue
                if our_price > 0 and (price <= 0 or price < our_price * aq.ASIN_PRICE_PREMIUM):
                    continue
                gated.append({
                    "asin": code, "title": str(ai.get("title") or "")[:60],
                    "brand": str(ai.get("brand") or ""), "fulfillment": ft or "?",
                    "is_fbm": is_fbm, "price": _r2(price), "stars": stars, "ratings": ratings,
                    "price_diff": _r4(price / our_price - 1.0) if our_price > 0 else None,
                    "orders_30d": _int(a.get("orders")), "traffic_7d": 0,
                    "suggested_bid": None,
                })
            if gated and cli is not None:
                codes2 = [g["asin"] for g in gated]
                res_t = _call(cli, "get_asin_traffic", {"asins": codes2, "country": country},
                              _TASK_FBM, "ASIN 流量：确认竞品当前有真实流量")
                traffic_map: Dict[str, int] = {}
                if res_t.get("ok"):
                    for ent in ((res_t.get("data") or {}).get("entities") or []):
                        code = str(ent.get("asin") or "").strip().upper()
                        if code:
                            traffic_map[code] = _int(ent.get("totalTraffic"))
                res_o = _call(cli, "get_asin_orders_last_30_days", {"asins": codes2, "country": country},
                              _TASK_FBM, "ASIN 近 30 天订单：确认竞品有出单")
                orders_map: Dict[str, int] = {}
                if res_o.get("ok"):
                    for ent in ((res_o.get("data") or {}).get("entities") or []):
                        code = str(ent.get("asin") or "").strip().upper()
                        if code:
                            orders_map[code] = _int(ent.get("orders"))
                active: List[Dict[str, Any]] = []
                for g in gated:
                    tr = traffic_map.get(g["asin"], 0)
                    od = orders_map.get(g["asin"], g.get("orders_30d") or 0)
                    if tr <= 0 and od <= 0:
                        continue
                    g["traffic_7d"] = tr
                    g["orders_30d"] = od
                    active.append(g)
                gated = active
            # 排序：非 Prime 优先、流量高、价差大
            gated.sort(key=lambda g: (0 if g["is_fbm"] else 1, -g["traffic_7d"], -g["orders_30d"], -g["price_diff"] or 0))
            local_cpc = None
            try:
                r = conn.execute(
                    "SELECT AVG(NULLIF(cpc, 0)) FROM ad_search_terms_daily WHERE shop_id = ? AND report_date BETWEEN ? AND ? "
                    "AND ad_orders > 0 AND msku IN (SELECT msku FROM products WHERE shop_id = ? AND parent_sku = ?)",
                    (shop_id, start30, end, shop_id, parent),
                ).fetchone()
                local_cpc = _num(r[0]) if r and r[0] is not None else None
            except Exception:  # noqa: BLE001
                local_cpc = None
            for g in gated[:max_asins]:
                g["suggested_bid"] = _r2(local_cpc) if local_cpc else _r2(min(max(30.0, affordable), 80.0))
                why = []
                why.append("FBM 链接" if g["is_fbm"] else f"FBA 弱势（{g['stars']}★ / {g['ratings']} 评）")
                why.append(f"售价比我方高 {g['price_diff'] * 100:.0f}%")
                why.append(f"近 7 天流量 {g['traffic_7d']}" if g["traffic_7d"] else f"近 30 天出单 {g['orders_30d']}")
                g["reason"] = "；".join(why)
                g["action"] = "加入截留活动（同父体打包）"
                asin_rows.append(g)

        exact_n = exact_counts.get((shop_id, parent), 0)
        out_parents.append({
            "shop_id": shop_id,
            "shop_name": names.get(shop_id, ""),
            "parent_sku": parent,
            "parent_name": str(p.get("title") or "")[:60],
            "theme": theme,
            "our_price": _r2(our_price),
            "asins": own_asins[:3],
            "assumed_margin": _r4(margin),
            "target_acos": _r4(target_acos),
            "affordable_cpc": affordable,
            "exact_campaigns": exact_n,
            "words": word_rows,
            "word_count": len(word_rows),
            "asin_count": len(asin_rows),
            "asins_found": asin_rows,
        })

    if cli is not None:
        try:
            cli.quota_remote()
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "readonly": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "shop_id": shop_id,
        "shop_name": names.get(shop_id, ""),
        "margin": _r4(margin),
        "target_acos": _r4(target_acos),
        "window": ctx["window"],
        "window_30d": {"start": start30, "end": end},
        "thresholds": {
            "min_weekly_volume": aq.MIN_WEEKLY_VOLUME,
            "min_fbm_win_rate": aq.MIN_FBM_WIN_RATE,
            "assumed_cvr": aq.ASSUMED_CVR,
            "asin_price_premium": aq.ASIN_PRICE_PREMIUM,
            "fba_max_stars": aq.FBA_MAX_STARS,
            "fba_max_ratings": aq.FBA_MAX_RATINGS,
            "exact_start_budget": aq.EXACT_START_BUDGET,
            "asin_start_budget": aq.ASIN_START_BUDGET,
        },
        "parents": out_parents,
        "xiyou": _xiyou_block(cli, conn, usage_before),
        "warnings": warnings,
        "note": "只读建议：勾选后生成广告计划，不会直接改线上广告；毛利按你填的估算毛利率计算，不再用赛狐未扣成本的毛利踢品。",
    }


# ---------------------------------------------------------------------------
# 3) 反查竞品
# ---------------------------------------------------------------------------
def competitor_lookup(
    query: str,
    shop_id: str = "",
    parent_sku: str = "",
    margin: float = 0.35,
    client: Any = None,
    conn: Any = None,
    cache_dir: Optional[str] = None,
    report_loader: Any = None,
    metrics_loader: Any = None,
    country: str = "JP",
    run_budget: float = 500.0,
    enable_xiyou: bool = True,
) -> Dict[str, Any]:
    """输入竞品 ASIN 或核心词，反查自然词 / 广告词 / 价格配送，只标「未覆盖且 FBM 投得起」的词。"""
    conn = conn or db.get_conn()
    q = str(query or "").strip()
    shop_id = str(shop_id or "").strip()
    if not q:
        return {"ok": False, "readonly": True, "error": "请输入竞品 ASIN 或核心词"}
    margin = float(margin)
    if not (0.05 <= margin <= 0.9):
        return {"ok": False, "readonly": True, "error": "估算毛利率应在 5% ~ 90% 之间"}
    warnings: List[str] = []

    usage_before: Dict[str, Any] = {}
    cli = None
    if enable_xiyou:
        try:
            from core import xiyou_client as xc
            usage_before = xc.usage_summary(conn)
        except Exception:  # noqa: BLE001
            usage_before = {}
        cli = _make_client(conn, _TASK_COMP, "反查竞品：拉自然词/广告词/价格配送，并标记我未覆盖且 FBM 投得起的词", run_budget, client)
    if cli is None:
        return {"ok": False, "readonly": True, "error": "西柚未启用，无法反查竞品"}

    is_asin = bool(_ASIN_RE.match(q.upper()))
    target_asin = q.upper() if is_asin else ""
    keyword_info_block: Dict[str, Any] = {}
    candidates: List[Dict[str, Any]] = []
    if is_asin:
        candidates = [{"asin": target_asin}]
    else:
        res = _call(cli, "get_keyword_asin_analysis", {
            "keyword": q, "country": country, "page": 1, "page_size": 10,
        }, _TASK_COMP, "核心词 ASIN 分析：找出该词下排名靠前的竞品 ASIN")
        items = aq._asin_items_from_analysis((res.get("data") or {}).get("list") or [], 10) if res.get("ok") else []
        candidates = [{"asin": a["asin"], "price": a["price"], "stars": a["stars"], "ratings": a["ratings"],
                       "title": a["title"], "orders_30d": a["orders"]} for a in items]
        if not candidates:
            return {"ok": False, "readonly": True, "error": f"核心词「{q}」没有找到竞品 ASIN，换个词或直接填 ASIN"}
        target_asin = candidates[0]["asin"]
        try:
            kinfo = cli.keyword_info([q], country=country) or {}
            f = _info_fields(kinfo.get(q.lower()))
            keyword_info_block = {
                "keyword": q, "zh": f.get("xiyou_zh") or _tr.zh_of_term(q),
                "weekly_search_volume": f["weekly_search_volume"],
                "suggested_bid": f["suggested_bid"],
                "fbm_cpc_text": _cpc_text(f["suggested_bid"]),
            }
        except Exception:  # noqa: BLE001
            keyword_info_block = {"keyword": q}

    # ---- 竞品基础信息 / 流量 / 订单 ----
    res = _call(cli, "get_asin_info", {"asins": [target_asin], "country": country},
                _TASK_COMP, "ASIN 信息：竞品价格、配送方式、评分与评论数")
    ent = {}
    if res.get("ok"):
        ents = (res.get("data") or {}).get("entities") or []
        if ents:
            ent = ents[0]
    ft = str(ent.get("fulfillmentType") or "").strip().upper()
    is_fbm = bool(ft) and ft not in ("AMZ", "FBA", "AMAZON")
    res_t = _call(cli, "get_asin_traffic", {"asins": [target_asin], "country": country},
                  _TASK_COMP, "ASIN 流量：竞品近 7 天流量")
    traffic = 0
    if res_t.get("ok"):
        for e in ((res_t.get("data") or {}).get("entities") or []):
            if str(e.get("asin") or "").upper() == target_asin:
                traffic = _int(e.get("totalTraffic"))
    res_o = _call(cli, "get_asin_orders_last_30_days", {"asins": [target_asin], "country": country},
                  _TASK_COMP, "ASIN 近 30 天订单")
    orders30 = 0
    if res_o.get("ok"):
        for e in ((res_o.get("data") or {}).get("entities") or []):
            if str(e.get("asin") or "").upper() == target_asin:
                orders30 = _int(e.get("orders"))
    target = {
        "asin": target_asin,
        "title": str(ent.get("title") or "")[:80],
        "brand": str(ent.get("brand") or ""),
        "price": _r2(_num(ent.get("price"))),
        "fulfillment": ft or "?",
        "is_fbm": is_fbm,
        "stars": _num(ent.get("stars")) if ent.get("stars") is not None else None,
        "ratings": _int(ent.get("ratings")) if ent.get("ratings") is not None else None,
        "traffic_7d": traffic,
        "orders_30d": orders30,
    }

    # ---- 反查关键词（自然词 + 广告词）----
    res_k = _call(cli, "get_asin_keywords", {"asin": target_asin, "country": country, "page_size": 50},
                  _TASK_COMP, "ASIN 反查关键词：自然词与广告词")
    kw_items = ((res_k.get("data") or {}).get("list") or []) if res_k.get("ok") else []
    if not res_k.get("ok"):
        warnings.append(f"西柚 ASIN 反查失败：{res_k.get('error') or '未知错误'}")

    # 覆盖判定：本地近 90 天搜索词 + 本店活动名关键词
    covered: set = set()
    try:
        rows = conn.execute(
            "SELECT search_term FROM ad_search_terms_daily WHERE report_date BETWEEN ? AND ? "
            "AND (ad_cost > 0 OR clicks > 0 OR ad_orders > 0)",
            ((datetime.date.today() - datetime.timedelta(days=90)).isoformat(),
             datetime.date.today().isoformat()),
        ).fetchall()
        for r in rows:
            d = dict(r) if hasattr(r, "keys") else {}
            t = str(d.get("search_term") or "").strip().lower()
            if t:
                covered.add(t)
    except Exception:  # noqa: BLE001
        pass
    try:
        for r in conn.execute("SELECT name FROM campaigns").fetchall():
            d = dict(r) if hasattr(r, "keys") else {}
            kw = wq._campaign_keyword(str(d.get("name") or ""))
            if kw:
                covered.add(kw.lower())
    except Exception:  # noqa: BLE001
        pass

    # 可承受 CPC：优先用指定父 SKU 的均价；否则用店铺均价（有 shop_id）或全局中位价
    ref_price = 0.0
    ref_note = ""
    try:
        if shop_id and parent_sku:
            r = conn.execute(
                "SELECT AVG(price) FROM products WHERE shop_id = ? AND parent_sku = ? AND price > 0",
                (shop_id, parent_sku),
            ).fetchone()
            ref_price = _num(r[0]) if r else 0.0
            ref_note = f"父 SKU {parent_sku} 均价"
        elif shop_id:
            r = conn.execute(
                "SELECT AVG(price) FROM products WHERE shop_id = ? AND price > 0", (shop_id,)
            ).fetchone()
            ref_price = _num(r[0]) if r else 0.0
            ref_note = f"店铺 {shop_id} 均价"
        else:
            r = conn.execute("SELECT AVG(price) FROM products WHERE price > 0").fetchone()
            ref_price = _num(r[0]) if r else 0.0
            ref_note = "全店均价"
    except Exception:  # noqa: BLE001
        ref_price = 0.0
    target_acos = min(0.5, max(0.08, margin * 0.65))
    affordable = round(target_acos * ref_price * aq.ASSUMED_CVR, 2) if ref_price > 0 else 0.0

    terms: List[Dict[str, Any]] = []
    seen = set()
    for it in kw_items:
        term = str(it.get("searchTerm") or "").strip()
        if not term:
            continue
        low = term.lower()
        if low in seen:
            continue
        seen.add(low)
        tr = ((it.get("trafficSummary") or {}).get("traffic") or {})
        organic = _int(tr.get("organic"))
        ad = _int(tr.get("advertising"))
        ranks = it.get("ranks") or []
        pos = {str(r.get("position") or "") for r in ranks}
        terms.append({
            "word": term,
            "zh": str(it.get("searchTermZh") or ""),
            "organic_traffic": organic,
            "ad_traffic": ad,
            "total_traffic": _int(tr.get("total")),
            "positions": sorted(p for p in pos if p),
            "is_brand": bool(wq._detect_brand(term)),
        })
    if terms:
        words = [t["word"] for t in terms]
        trans = {w: _tr.zh_of_term(w) for w in words}
        kinfo = {}
        try:
            kinfo = cli.keyword_info(words, country=country) or {}
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"西柚词指标失败：{exc}")
        for t in terms:
            f = _info_fields(kinfo.get(t["word"].lower()))
            if not t["zh"]:
                t["zh"] = f.get("xiyou_zh") or trans.get(t["word"]) or ""
            t["weekly_search_volume"] = f["weekly_search_volume"]
            t["suggested_bid"] = f["suggested_bid"]
            t["fbm_cpc_text"] = _cpc_text(f["suggested_bid"])
            t["fbm_cpc_low"] = round(_num(f["suggested_bid"]) * 0.5, 2) if f["suggested_bid"] else None
            t["affordable_cpc"] = affordable
            bid = f["suggested_bid"]
            is_covered = t["word"].lower() in covered
            fbm_ok = bool(bid) and affordable > 0 and bid * 0.5 <= affordable
            if is_covered:
                status = "covered"
                label = "已覆盖"
            elif t["is_brand"]:
                status = "brand"
                label = "竞品品牌词"
            elif not bid:
                status = "no_data"
                label = "无出价数据"
            elif fbm_ok:
                status = "opportunity"
                label = "可投（未覆盖 · FBM 投得起）"
            else:
                status = "too_expensive"
                label = "投不起"
            t["status"] = status
            t["status_label"] = label
            if status == "opportunity":
                kind = []
                if t["organic_traffic"] > 0:
                    kind.append(f"自然流量 {t['organic_traffic']}")
                if t["ad_traffic"] > 0:
                    kind.append(f"广告流量 {t['ad_traffic']}")
                why = "；".join(kind) if kind else "西柚反查命中"
                if t["weekly_search_volume"] is not None:
                    why += f"；周搜索量 {t['weekly_search_volume']}"
                t["reason"] = why
                t["action"] = "建 Exact 测试（单活动 1 词，起步预算 ¥300/天）"
            elif status == "covered":
                t["reason"] = "本地近 90 天已投过 / 活动名已含该词"
                t["action"] = "无需新增"
            elif status == "brand":
                t["reason"] = f"竞品品牌词：{wq._detect_brand(t['word'])}"
                t["action"] = "精准否定"
            elif status == "too_expensive":
                t["reason"] = f"FBM 折算 CPC {t['fbm_cpc_text']} > 可承受 CPC ¥{affordable:.1f}"
                t["action"] = "暂不投"
            else:
                t["reason"] = "西柚暂无建议出价"
                t["action"] = "人工复核"

    order = {"opportunity": 0, "too_expensive": 1, "no_data": 2, "covered": 3, "brand": 4}
    terms.sort(key=lambda t: (order.get(t["status"], 9), -(t["total_traffic"] or 0), t["word"]))
    opp = [t for t in terms if t["status"] == "opportunity"]

    try:
        cli.quota_remote()
    except Exception:  # noqa: BLE001
        pass
    return {
        "ok": True,
        "readonly": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "query": q,
        "query_type": "asin" if is_asin else "keyword",
        "keyword": keyword_info_block or None,
        "competitor_candidates": candidates[:10] if not is_asin else [],
        "target": target,
        "target_acos": _r4(target_acos),
        "affordable_cpc": affordable,
        "affordable_note": f"{ref_note} ¥{ref_price:.0f} × 目标 ACOS {target_acos * 100:.0f}% × 假设 CVR {aq.ASSUMED_CVR * 100:.0f}%",
        "counts": {
            "keywords": len(terms),
            "opportunity": len(opp),
            "organic": sum(1 for t in terms if t["organic_traffic"] > 0),
            "ad": sum(1 for t in terms if t["ad_traffic"] > 0),
            "covered": sum(1 for t in terms if t["status"] == "covered"),
            "too_expensive": sum(1 for t in terms if t["status"] == "too_expensive"),
        },
        "terms": terms,
        "opportunities": opp,
        "xiyou": _xiyou_block(cli, conn, usage_before),
        "warnings": warnings,
        "note": "只读反查：只标出你还没覆盖且 FBM 折算 CPC ≤ 可承受 CPC 的词，不会直接改广告。",
    }
