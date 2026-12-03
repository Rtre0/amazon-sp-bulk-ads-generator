"""出单复制广告（v2.22）。

场景：某个父体出单了，想把它现在开着 / 暂停着的广告**再开一条**，靠复制快速放量。
赛狐没有「读取单活动完整配置」或「原生复制活动」接口，所以用现有三个接口拼出
一份可重建的配置：

* ``campaign/getAllCampaignData`` —— 活动级配置（预算 / 竞价策略 / 广告位 / 组合 / 站点）
* ``multiple/adProduct/getAdProductList`` —— 广告组里的商品（MSKU + ASIN）
* ``multiple/search/getAllSearchData`` —— 关键词 / 商品投放及竞价

⚠️ 最后一项是还原口径的硬限制：区间内零曝光 / 零投放的词不会被报表返回，
复制出来的活动会缺这些词。页面必须标出来，不能让用户以为 100% 一致。

已取消的订单按用户要求**也算作出单**：订单数按订单行计数，销量件数仍按
``quantityOrdered``（取消单通常是 0），两列分开显示，不能混为一谈。
"""

from __future__ import annotations

import copy
import datetime
import re
from typing import Any, Dict, Iterable, List, Optional, Set

# 赛狐报表里的匹配方式 → auto payload 的四组竞价
_AUTO_BID_KEYS = {
    "close_match": "bid_close", "close-match": "bid_close", "closematch": "bid_close",
    "loose_match": "bid_loose", "loose-match": "bid_loose", "loosematch": "bid_loose",
    "broad": "bid_loose", "broad_match": "bid_loose",
    "substitutes": "bid_sub", "asin_substitute": "bid_sub",
    "complements": "bid_comp", "asin_accessory": "bid_comp", "category": "bid_comp",
}
_EXACT = {
    "exact": "exact", "精准": "exact", "exact_match": "exact",
    "phrase": "phrase", "词组": "phrase", "phrase_match": "phrase",
    "broad": "broad", "广泛": "broad", "宽泛": "broad", "broad_match": "broad",
    "theme": "theme",
}
_ASIN_RE = re.compile(r"^B0[A-Z0-9]{8}$", re.IGNORECASE)


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def _date(value: Any) -> str:
    """赛狐日期可能是 ``YYYY-MM-DD`` / ``YYYYMMDD`` / ``YYYY/MM/DD``。"""
    s = _text(value)
    if not s:
        return ""
    if re.fullmatch(r"\d{8}", s):
        return f"{s[:4]}-{s[4:6]}-{s[6:]}"
    s = s.replace("/", "-")[:10]
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else ""


def _bid(value: Any, default: str = "") -> str:
    for key in ("originalBid", "defaultBid", "cpc", "adCostPerClick"):
        if isinstance(value, dict):
            v = _text(value.get(key))
        else:
            v = _text(value)
        if v and v not in ("0", "0.0", "0.00"):
            return v
    return default


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _blank_performance() -> Dict[str, float]:
    return {
        "impressions": 0, "clicks": 0, "ad_cost": 0.0,
        "ad_orders": 0, "ad_sales": 0.0,
        "ctr": 0.0, "cpc": 0.0, "acos": 0.0, "roas": 0.0,
    }


def ad_count_tier(count: int) -> Dict[str, str]:
    """按同一父体下的广告条数分级，帮用户先挑「少而精」的父体放量。"""
    n = int(count or 0)
    if n == 0:
        return {"tier": "none", "tier_label": "未开广告 · 优先新开"}
    if n <= 3:
        return {"tier": "low", "tier_label": "1-3 条 · 优先放量"}
    if n <= 7:
        return {"tier": "mid", "tier_label": "4-7 条 · 谨慎放量"}
    return {"tier": "high", "tier_label": "8 条以上 · 不建议复制"}


def build_order_parents(
    orders: Iterable[Dict[str, Any]],
    asin_to_parent: Dict[str, str],
    known_parents: Iterable[str],
    msku_to_parent: Optional[Dict[str, str]] = None,
    parent_asin_to_parent: Optional[Dict[str, str]] = None,
    sku_prefix_matcher=None,
) -> Dict[str, Dict[str, Any]]:
    """把赛狐订单行按父 SKU 聚合（含取消单）。

    归属顺序：子 ASIN → MSKU/SKU → 父 ASIN → SKU 前缀。商品重上架后父 ASIN
    会变，但老订单的 sellerSku 还在，最后一级能救回这类历史订单。

    Returns:
        ``(父体指标, 统计)``。父体指标含 ``orders / qty / cancelled / order_ids /
        first_order_date / last_order_date / order_dates``；下单时间取赛狐订单的
        ``purchaseDate``，用来回答「这个商品什么时候出过单」。
    """
    parents = {_text(p) for p in (known_parents or []) if _text(p)}
    lookup = {
        str(k or "").strip().upper(): _text(v)
        for k, v in (asin_to_parent or {}).items() if _text(v)
    }
    msku_lookup = {
        str(k or "").strip().upper(): _text(v)
        for k, v in (msku_to_parent or {}).items() if _text(v)
    }
    parent_lookup = {
        str(k or "").strip().upper(): _text(v)
        for k, v in (parent_asin_to_parent or {}).items() if _text(v)
    }
    out: Dict[str, Dict[str, Any]] = {}
    unmapped = 0

    for order in orders or []:
        status = _text(order.get("orderStatus")).lower()
        cancelled = status in ("canceled", "cancelled")
        oid = _text(order.get("amazonOrderId"))
        bought_at = _date(order.get("purchaseDate") or order.get("payTime"))
        for item in (order.get("orderItemVoList") or []):
            asin = str(item.get("asin") or "").strip().upper()
            seller = _text(item.get("sellerSku"))
            parent = (
                lookup.get(asin) or msku_lookup.get(seller.upper())
                or parent_lookup.get(str(item.get("parentAsin") or "").strip().upper())
            )
            if not parent and seller and sku_prefix_matcher:
                parent = _text(sku_prefix_matcher(seller, parents))
            if not parent:
                unmapped += 1
                continue

            bucket = out.setdefault(parent, {
                "parent_sku": parent, "orders": 0, "qty": 0,
                "cancelled": 0, "order_ids": set(), "images": set(), "dates": set(),
            })
            bucket["orders"] += 1
            if oid:
                bucket["order_ids"].add(oid)
            if bought_at:
                bucket["dates"].add(bought_at)
            if cancelled:
                bucket["cancelled"] += 1
            else:
                try:
                    bucket["qty"] += int(float(item.get("quantityOrdered") or 0))
                except (TypeError, ValueError):
                    pass
            img = _text(item.get("imageUrl"))
            if img and len(bucket["images"]) < 1:
                bucket["images"].add(img)

    for bucket in out.values():
        dates = sorted(bucket.pop("dates"))
        bucket["order_ids"] = len(bucket["order_ids"])
        bucket["images"] = next(iter(bucket["images"]), "")
        bucket["first_order_date"] = dates[0] if dates else ""
        bucket["last_order_date"] = dates[-1] if dates else ""
        bucket["order_dates"] = list(reversed(dates))[:5]
    return out, {"unmapped_items": unmapped}


def next_copy_name(base: str, existing: Iterable[str]) -> str:
    """原名被占用就顺延 ``原名_复制1`` / ``原名_复制2`` …（大小写不敏感）。"""
    base = _text(base) or "广告活动"
    used = {_text(x).lower() for x in (existing or []) if _text(x)}
    if base.lower() not in used:
        return base
    n = 1
    while f"{base}_复制{n}".lower() in used:
        n += 1
    return f"{base}_复制{n}"


def campaign_config(row: Dict[str, Any]) -> Dict[str, Any]:
    """从活动列表行抽出重建所需的活动级配置。"""
    def s(key: str, default: str = "") -> str:
        return _text(row.get(key)) or default

    site = s("campaignSite")
    if not site:
        site = "amazonBusiness" if s("placementSiteAmazonBusiness") not in ("", "0", "0.0") else "amazonAll"

    return {
        "campaign_id": s("campaignId"),
        "name": s("name"),
        "state": s("state"),
        "serving_status": s("servingStatus"),
        "serving_name": s("servingStatusName"),
        "targeting_type": s("campaignTargetingType") or s("targetingType") or "manual",
        "campaign_type": s("campaignType"),
        "strategy": s("strategy") or "manual",
        "daily_budget": s("dailyBudget") or "100",
        "default_bid": s("defaultBid"),
        "portfolio_id": s("portfolioId"),
        "start_date": _date(row.get("startDate")),
        "end_date": _date(row.get("endDate")),
        "campaign_site": site,
        "placement_top": s("placementTop") or "0",
        "placement_product_page": s("placementProductPage") or "0",
        "placement_rest_of_search": s("placementRestOfSearch") or "0",
        "placement_business": s("placementSiteAmazonBusiness") or "0",
        "keywords": [],
        "targetings": [],
        "auto_bids": {},
        "products": [],
        "performance": _blank_performance(),
        "config_note": "",
    }


def parent_from_campaign_name(name: str, parent_keys: Iterable[str]) -> str:
    """广告商品接口查不到时，用活动名兜底认父 SKU（长 SKU 优先）。"""
    keys = sorted((_text(k) for k in parent_keys if len(_text(k)) >= 2), key=len, reverse=True)
    if not keys:
        return ""
    pattern = re.compile(
        r"(?<![0-9A-Za-z])(" + "|".join(re.escape(k) for k in keys) + r")(?![0-9A-Za-z])",
        re.IGNORECASE,
    )
    m = pattern.search(_text(name))
    return m.group(1) if m else ""


def _search_rows(
    campaigns: Iterable[Dict[str, Any]],
    ad_products: Iterable[Dict[str, Any]],
    search_rows: Iterable[Dict[str, Any]],
    parents: Dict[str, Iterable[str]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """把关键词 / 商品投放 / 自动竞价补进配置，并按父体分组。"""
    sku_to_parents: Dict[str, Set[str]] = {}
    for parent, mskus in (parents or {}).items():
        pk = _text(parent)
        if not pk:
            continue
        for sku in [pk, *(mskus or [])]:
            s = _text(sku).upper()
            if s:
                sku_to_parents.setdefault(s, set()).add(pk)

    cfg: Dict[str, Dict[str, Any]] = {}
    for row in campaigns or []:
        c = campaign_config(row)
        if c["campaign_id"]:
            cfg[c["campaign_id"]] = c

    by_parent: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for row in ad_products or []:
        cid = _text(row.get("campaignId") or row.get("campaign_id"))
        c = cfg.get(cid)
        if not c:
            continue
        sku = _text(row.get("sku") or row.get("msku"))
        asin = _text(row.get("asin")).upper()
        if not sku and not asin:
            continue
        product = {"sku": sku, "asin": asin}
        if product not in c["products"]:
            c["products"].append(product)
        for parent in sku_to_parents.get(sku.upper(), ()):
            by_parent.setdefault(parent, {})[cid] = c

    # 活动名兜底：只补还没被广告商品映射认领的活动
    for cid, c in cfg.items():
        if any(c is entry for entries in by_parent.values() for entry in entries.values()):
            continue
        parent = parent_from_campaign_name(c["name"], parents.keys())
        if parent:
            by_parent.setdefault(parent, {})[cid] = c

    for row in search_rows or []:
        cid = _text(row.get("campaignId"))
        c = cfg.get(cid)
        if not c:
            continue
        if not c["default_bid"]:
            c["default_bid"] = _text(row.get("defaultBid"))

        is_asin_dim = _text(row.get("_ad_copy_dimension")) == "asin"
        mt = _text(row.get("matchType") or row.get("queryType")).lower()
        expression = _text(row.get("targetingExpression"))
        word = _text(row.get("keywordText")) if not is_asin_dim else ""
        if not word and not is_asin_dim:
            word = _text(row.get("query"))
        bid = _bid(row, "15")
        is_auto = c["targeting_type"].lower() == "auto" or _text(row.get("adGroupType")).lower() == "auto"

        # 报表行同时拉了「用户搜索词」和「投放产生 ASIN」两个维度，
        # 后者是同一批流量的另一个切面，不能相加，否则花费 / 订单翻倍。
        if _text(row.get("_ad_copy_dimension")) != "asin":
            perf = c["performance"]
            perf["impressions"] += int(_num(row.get("impressions")))
            perf["clicks"] += int(_num(row.get("clicks")))
            perf["ad_cost"] += _num(row.get("adCost"))
            perf["ad_orders"] += int(_num(row.get("adOrderNum")))
            perf["ad_sales"] += _num(row.get("adSale"))

        if is_auto:
            key = _AUTO_BID_KEYS.get(mt) or _AUTO_BID_KEYS.get(expression.lower())
            if key and bid not in ("", "0.00"):
                c["auto_bids"][key] = bid
            continue

        if is_asin_dim:
            target = word or (
                _text(row.get("query")).upper() if _ASIN_RE.match(_text(row.get("query")))
                else ""
            )
            if _ASIN_RE.match(target):
                entry = {"type": "asin", "asin": target.upper(), "bid": bid,
                         "expression": expression}
                if entry not in c["targetings"]:
                    c["targetings"].append(entry)
            continue

        # 搜索词接口会带上广告商品自身的 ASIN，那不是投放关键词，别复制成空词
        if word and mt in _EXACT and not _ASIN_RE.match(word.upper()):
            entry = {"keywordText": word, "matchType": _EXACT[mt], "bid": bid}
            if entry not in c["keywords"]:
                c["keywords"].append(entry)

    for entries in by_parent.values():
        for c in entries.values():
            notes = []
            if not c["products"]:
                notes.append("广告商品接口未返回商品，复制前需确认广告组商品")
            has_target = bool(c["keywords"] or c["targetings"] or c["auto_bids"])
            if not has_target:
                notes.append("投放词无数据：所选范围内没有曝光，复制后需手动补词")
            c["config_note"] = "；".join(notes)

            perf = c["performance"]
            perf["ad_cost"] = round(perf["ad_cost"], 2)
            perf["ad_sales"] = round(perf["ad_sales"], 2)
            perf["ctr"] = round(perf["clicks"] * 100.0 / perf["impressions"], 2) if perf["impressions"] else 0.0
            perf["cpc"] = round(perf["ad_cost"] / perf["clicks"], 2) if perf["clicks"] else 0.0
            perf["acos"] = round(perf["ad_cost"] * 100.0 / perf["ad_sales"], 2) if perf["ad_sales"] else 0.0
            perf["roas"] = round(perf["ad_sales"] / perf["ad_cost"], 2) if perf["ad_cost"] else 0.0
    return by_parent


def build_campaign_index(
    campaigns: Iterable[Dict[str, Any]],
    ad_products: Iterable[Dict[str, Any]],
    search_rows: Iterable[Dict[str, Any]],
    parents: Dict[str, Iterable[str]],
) -> Dict[str, Dict[str, Dict[str, Any]]]:
    """建 ``{父SKU: {campaignId: 配置}}``，每个活动只出现一次。"""
    return _search_rows(campaigns, ad_products, search_rows, parents)


def copy_dates(cfg: Dict[str, Any], today: Optional[datetime.date] = None) -> tuple:
    """原活动结束日期已过期时改成今天开始、不设结束日期，避免建活动被拒。"""
    today = today or datetime.date.today()
    start = _date(cfg.get("start_date"))
    end = _date(cfg.get("end_date"))
    if end and end < today.isoformat():
        return today.isoformat(), ""
    if start and start < today.isoformat():
        return today.isoformat(), end
    return start or today.isoformat(), end


def _apply_site(payload: Dict[str, Any], cfg: Dict[str, Any]) -> Dict[str, Any]:
    """还原活动站点 / 广告位（手工 payload 构建器默认是全站）。"""
    info = payload.setdefault("spCampaignInfo", {})
    site = _text(cfg.get("campaign_site")) or "amazonAll"
    info["campaignSite"] = site
    if site == "amazonBusiness":
        info["placementTop"] = None
        info["placementProductPage"] = None
        info["placementRestOfSearch"] = None
        info["placementSiteAmazonBusiness"] = _text(cfg.get("placement_business")) or "0"
    elif site == "amazonHaul":
        info["placementTop"] = None
        info["placementProductPage"] = None
        info["placementRestOfSearch"] = None
        info["placementSiteAmazonBusiness"] = None
    else:
        info["placementTop"] = _text(cfg.get("placement_top")) or "0"
        info["placementProductPage"] = _text(cfg.get("placement_product_page")) or "0"
        info["placementRestOfSearch"] = _text(cfg.get("placement_rest_of_search")) or "0"
        info["placementSiteAmazonBusiness"] = None
    return payload


def copy_payloads(
    cfg: Dict[str, Any],
    shop_id: str,
    new_name: str,
    sf=None,
    today: Optional[datetime.date] = None,
) -> List[Dict[str, Any]]:
    """把一份原活动配置转成一条或多条 ``ad/sp/create`` 请求体。

    赛狐 ``keywordTarget`` 是二选一：关键词和商品投放同时存在时拆成两个活动，
    第二个带 ``_ASIN`` 后缀（与手动广告接口直推一致）。
    """
    if sf is None:
        from core import sellfox_client as sf  # noqa: WPS433

    products = [
        {"sku": _text(p.get("sku") or p.get("msku")), "asin": _text(p.get("asin")).upper()}
        for p in (cfg.get("products") or []) if isinstance(p, dict)
    ]
    products = [p for p in products if p["sku"]]
    if not products:
        raise ValueError("原广告没有可复制的商品，赛狐会建出「不完整」活动，已跳过")

    start_date, end_date = copy_dates(cfg, today)
    common = dict(
        shop_id=shop_id,
        daily_budget=_text(cfg.get("daily_budget")) or "100",
        start_date=start_date,
        end_date=end_date,
        portfolio_id=_text(cfg.get("portfolio_id")),
        strategy=_text(cfg.get("strategy")) or "manual",
        default_bid=_text(cfg.get("default_bid")) or "25",
        products=products,
        placement_top=_text(cfg.get("placement_top")) or "0",
        placement_product_page=_text(cfg.get("placement_product_page")) or "0",
        placement_rest_of_search=_text(cfg.get("placement_rest_of_search")) or "0",
    )

    if _text(cfg.get("targeting_type")).lower() == "auto":
        bids = cfg.get("auto_bids") or {}
        payload = sf.build_auto_ad_payload(
            **common,
            campaign_name=new_name,
            campaign_site=_text(cfg.get("campaign_site")) or "amazonAll",
            placement_business=_text(cfg.get("placement_business")) or "0",
            bid_close=_text(bids.get("bid_close")) or "25",
            bid_loose=_text(bids.get("bid_loose")) or "20",
            bid_sub=_text(bids.get("bid_sub")) or "25",
            bid_comp=_text(bids.get("bid_comp")) or "20",
        )
        return [_apply_site(payload, cfg)]

    kws = list(cfg.get("keywords") or [])
    tgs = list(cfg.get("targetings") or [])
    if not kws and not tgs:
        raise ValueError("原广告在所选范围内没有可还原的投放词，复制后只会是空广告，已跳过")

    payloads: List[Dict[str, Any]] = []
    if kws:
        payload = sf.build_manual_ad_payload(
            **common, campaign_name=new_name, group_name=new_name,
            keywords=kws, keyword_target=True,
        )
        payloads.append(_apply_site(payload, cfg))
    if tgs:
        sub_name = new_name + ("_ASIN" if kws else "")
        payload = sf.build_manual_ad_payload(
            **common, campaign_name=sub_name, group_name=sub_name,
            keywords=[], targetings=tgs, keyword_target=False,
        )
        payloads.append(_apply_site(payload, cfg))
    return payloads


def apply_copy_to_preview(
    preview: Dict[str, Any],
    results: Iterable[Dict[str, Any]],
    now: Optional[datetime.datetime] = None,
) -> Dict[str, Any]:
    """把一次复制结果写回预览快照（纯函数，方便测试）。

    * 原活动标 ``copied=True`` 并取消勾选，防止重复复制；
    * 新活动插入对应父体，标 ``just_created / pending_verify``；
    * 重算父体广告条数与分级，保证下次读本地时不是旧数量；
    * 在 ``sync`` 里记录「本地更新了几条、还有几条待赛狐确认」。

    ``results`` 里的 ``campaign_id`` 必须是**原活动 ID**；新建出来的活动 ID
    放在 ``new_campaign_id``（``create_ad_copy`` 已按这个口径返回）。
    """
    out = copy.deepcopy(preview or {})
    rows = out.get("rows") or []
    by_id: Dict[str, tuple] = {}
    for row in rows:
        for cfg in row.get("campaigns") or []:
            cid = _text(cfg.get("campaign_id"))
            if cid:
                by_id[cid] = (row, cfg)

    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d%H%M%S")
    created = 0
    for idx, res in enumerate(results or []):
        if not res.get("success"):
            continue
        source_id = _text(res.get("source_campaign_id") or res.get("campaign_id"))
        hit = by_id.get(source_id)
        if not hit:
            continue
        parent, source = hit
        source["copied"] = True
        source["selected"] = False

        new_cfg = copy.deepcopy(source)
        new_id = _text(res.get("new_campaign_id"))
        if not new_id:
            new_id = f"pending_{stamp}_{idx + 1}"
        new_cfg.update({
            "campaign_id": new_id,
            "name": _text(res.get("campaign_name")) or _text(source.get("name")),
            "state": "enabled",
            "state_label": "刚刚创建",
            "serving_status": "",
            "serving_name": "",
            "selected": False,
            "copied": False,
            "just_created": True,
            "pending_verify": True,
            "source_campaign_id": source_id,
            "config_note": "刚刚复制创建，等待同步确认",
            "performance": _blank_performance(),
        })
        target_type = _text(res.get("target_type"))
        if target_type == "auto":
            new_cfg["keyword_count"] = 0
            new_cfg["targeting_count"] = 0
            new_cfg["auto_bid_count"] = len(source.get("auto_bids") or [])
        elif target_type == "asin":
            new_cfg["keyword_count"] = 0
            new_cfg["targeting_count"] = len(source.get("targetings") or [])
            new_cfg["auto_bid_count"] = 0
        elif target_type == "keyword":
            new_cfg["keyword_count"] = len(source.get("keywords") or [])
            new_cfg["targeting_count"] = 0
            new_cfg["auto_bid_count"] = 0
        parent.setdefault("campaigns", []).append(new_cfg)
        created += 1

    if not created:
        return out

    tier_order = {"none": 0, "low": 1, "mid": 2, "high": 3}
    for row in rows:
        items = row.get("campaigns") or []
        row["campaign_count"] = len(items)
        row["enabled_count"] = sum(1 for c in items if c.get("state") == "enabled")
        row["paused_count"] = sum(1 for c in items if c.get("state") == "paused")
        row.update(ad_count_tier(len(items)))
    rows.sort(key=lambda r: (
        tier_order.get(r.get("tier"), 9), -int(r.get("orders") or 0),
        -int(r.get("qty") or 0), _text(r.get("parent_sku")),
    ))

    summary = out.setdefault("summary", {})
    summary["campaigns"] = sum(len(r.get("campaigns") or []) for r in rows)
    summary["tiers"] = {
        tier: sum(1 for r in rows if r.get("tier") == tier)
        for tier in ("none", "low", "mid", "high")
    }
    sync = out.setdefault("sync", {})
    sync["pending_verify"] = int(sync.get("pending_verify") or 0) + created
    sync["local_update_count"] = int(sync.get("local_update_count") or 0) + created
    sync["local_update_at"] = (now or datetime.datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    return out
