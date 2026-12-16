"""父体历史平均竞价（v2.30）。

产品总览「开自动广告」的默认竞价预填口径（用户确认）：

- 同店铺、该父体名下的**自动广告活动**（含暂停 / 归档）；
- 近一年（365 天）；
- 广告花费为 0 的活动**剔除**，不参与计算；
- 每条活动取「广告组默认竞价 + 4 组竞价（紧密 / 宽泛 / 同类 / 关联）」的
  有效值一起求平均，保留 1 位小数；
- 没有任何可用竞价时返回 ``has_history=False``，由页面标红提示手动填写，
  **绝不自动开**。

数据来源与「产品总览展开行 / 出单复制广告」一致：``campaign/getAllCampaignData``
拿活动与花费，``multiple/search/getAllSearchData`` 拿竞价。活动花费一律以
活动级 ``adCost`` 为准（搜索词行只用来还原竞价，不拿来加总花费）。
"""
from __future__ import annotations

import contextlib
import datetime
import re
import time
from typing import Any, Dict, Iterable, List, Optional

HISTORY_DAYS = 365
CACHE_TTL = 600  # 10 分钟：同一店铺反复打开弹窗不再打 ERP

#: 4 组自动投放竞价在 build_campaign_index 里的 key
# 与 core.ad_copy._AUTO_BID_KEYS 的 value 保持一致（bid_sub / bid_comp）
_AUTO_KEYS = ("bid_close", "bid_loose", "bid_sub", "bid_comp")

#: 一次搜索词接口最多带多少个活动 ID，避免单次响应过大
_SEARCH_BATCH = 50

# shop_id -> (ts, campaigns)
_CAMPAIGN_CACHE: Dict[str, tuple] = {}
# (shop_id, parent_sku) -> (ts, summary)
_AVG_CACHE: Dict[tuple, tuple] = {}


def clear_cache(shop_id: str = "") -> None:
    """清空内存缓存（测试或手动刷新用）。"""
    if not shop_id:
        _CAMPAIGN_CACHE.clear()
        _AVG_CACHE.clear()
        return
    _CAMPAIGN_CACHE.pop(shop_id, None)
    for key in [k for k in _AVG_CACHE if k[0] == shop_id]:
        _AVG_CACHE.pop(key, None)


def _num(value: Any, default: float = 0.0) -> float:
    try:
        if value is None or value == "":
            return default
        return float(value)
    except (TypeError, ValueError):
        return default


def _pos_bid(value: Any) -> Optional[float]:
    n = _num(value, 0.0)
    return n if n > 0 else None


def summarize_campaigns(cfgs: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    """把一批自动活动配置合成平均竞价摘要（纯函数，便于脱网单测）。

    入参每项至少包含 ``default_bid``、``auto_bids``、
    ``performance.ad_cost``（活动级花费）。
    """
    values: List[float] = []
    spend_total = 0.0
    used_campaigns = 0
    skipped_no_spend = 0
    skipped_no_bid = 0
    for cfg in cfgs or []:
        perf = cfg.get("performance") or {}
        spend = _num(perf.get("ad_cost"), 0.0)
        if spend <= 0:
            # 用户明确要求：花费为 0 的活动剔除，不参加计算
            skipped_no_spend += 1
            continue
        spend_total += spend
        bids: List[float] = []
        default_bid = _pos_bid(cfg.get("default_bid"))
        if default_bid:
            bids.append(default_bid)
        auto = cfg.get("auto_bids") or {}
        for key in _AUTO_KEYS:
            b = _pos_bid(auto.get(key))
            if b:
                bids.append(b)
        if not bids:
            skipped_no_bid += 1
            continue
        used_campaigns += 1
        values.extend(bids)

    if values:
        return {
            "has_history": True,
            "avg_bid": round(sum(values) / len(values), 1),
            "campaign_count": used_campaigns,
            "bid_count": len(values),
            "spend_total": round(spend_total, 2),
            "reason": "",
        }

    if skipped_no_bid:
        reason = "近一年有花费的自动广告没有读到竞价数据"
    elif skipped_no_spend:
        reason = "近一年没有花费大于 0 的自动广告"
    else:
        reason = "近一年没有自动广告记录"
    return {
        "has_history": False,
        "avg_bid": None,
        "campaign_count": 0,
        "bid_count": 0,
        "spend_total": round(spend_total, 2),
        "reason": reason,
    }


def _campaign_targeting(camp: Dict[str, Any]) -> str:
    return str(
        camp.get("targetingType") or camp.get("campaignTargetingType") or ""
    ).strip().lower()


def _campaign_spend(camp: Dict[str, Any]) -> float:
    return _num(camp.get("adCost"), 0.0)


def _build_owner_pattern(skus: List[str]):
    """一个正则认活动名里的父 SKU（长 SKU 优先，边界与 ad_copy 一致）。"""
    keys = sorted((s for s in skus if len(s) >= 2), key=len, reverse=True)
    if not keys:
        return None
    return re.compile(
        r"(?<![0-9A-Za-z])(" + "|".join(re.escape(k) for k in keys) + r")(?![0-9A-Za-z])",
        re.IGNORECASE,
    )


def _owner_of(name: str, pattern) -> str:
    if pattern is None:
        return ""
    m = pattern.search(str(name or ""))
    return m.group(1) if m else ""


def _load_year_campaigns(
    shop_id: str, start: str, end: str, refresh: bool = False
) -> List[Dict[str, Any]]:
    from core import sellfox_client as sf

    now = time.time()
    hit = _CAMPAIGN_CACHE.get(shop_id)
    if hit and not refresh and now - hit[0] < CACHE_TTL:
        return hit[1]
    campaigns = sf.fetch_all_campaigns(
        shop_id, start, end, status_list=["enabled", "paused", "archived"]
    )
    _CAMPAIGN_CACHE[shop_id] = (now, campaigns)
    return campaigns


def suggest_default_bids(
    shop_id: str,
    parent_skus: Iterable[str],
    refresh: bool = False,
    today: Optional[datetime.date] = None,
) -> Dict[str, Any]:
    """按用户确认的口径，计算每个父体的历史平均竞价。

    Returns:
        ``{"ok", "shop_id", "range", "items": [...], "warnings": [...]}``；
        每项 ``{"parent_sku", "has_history", "avg_bid", "campaign_count",
        "bid_count", "spend_total", "reason"}``。
    """
    from core import ad_copy as adc
    from core import database as db
    from core import sellfox_client as sf

    shop_id = str(shop_id or "").strip()
    skus: List[str] = []
    for s in parent_skus or []:
        s = str(s or "").strip()
        if s and s not in skus:
            skus.append(s)
    end_d = today or datetime.date.today()
    start_d = end_d - datetime.timedelta(days=HISTORY_DAYS)
    start, end = start_d.isoformat(), end_d.isoformat()
    payload: Dict[str, Any] = {
        "ok": True,
        "shop_id": shop_id,
        "range": {"start": start, "end": end, "days": HISTORY_DAYS},
        "items": [],
        "warnings": [],
    }
    if not shop_id or not skus:
        payload["ok"] = False
        payload["error"] = "缺少店铺或父 SKU"
        return payload
    if not db.get_shop(shop_id):
        payload["ok"] = False
        payload["error"] = f"店铺不存在：{shop_id}"
        return payload
    if not sf.has_valid_cookies():
        payload["ok"] = False
        payload["error"] = "ERP 登录态未配置或已过期，请先重新登录后再试"
        return payload

    now = time.time()
    results: Dict[str, Dict[str, Any]] = {}
    pending: List[str] = []
    for sku in skus:
        hit = _AVG_CACHE.get((shop_id, sku))
        if hit and not refresh and now - hit[0] < CACHE_TTL:
            results[sku] = hit[1]
        else:
            pending.append(sku)

    if pending:
        shop = db.get_shop(shop_id) or {}
        acc_id = str(shop.get("account_id") or "")

        def _account_ctx():
            # 店铺属于哪个账号就用哪个账号的登录态（与展开行 / 出单复制一致）
            return sf.use_account(acc_id) if acc_id else contextlib.nullcontext()

        try:
            with _account_ctx():
                campaigns = _load_year_campaigns(shop_id, start, end, refresh=refresh)
        except Exception as exc:  # noqa: BLE001 - 读不到就退回手动填写
            payload["ok"] = False
            payload["error"] = f"读取近一年广告活动失败：{exc}"
            return payload

        pattern = _build_owner_pattern(pending)
        spend_by_cid: Dict[str, float] = {}
        owner_campaigns: Dict[str, List[Dict[str, Any]]] = {s: [] for s in pending}
        for camp in campaigns or []:
            cid = str(camp.get("campaignId") or camp.get("campaign_id") or "").strip()
            if not cid:
                continue
            if _campaign_targeting(camp) != "auto":
                continue  # 只要自动广告活动
            spend = _campaign_spend(camp)
            if spend <= 0:
                continue  # 花费为 0 剔除
            name = str(camp.get("name") or camp.get("campaignName") or "")
            owner = _owner_of(name, pattern)
            if owner not in owner_campaigns:
                continue
            spend_by_cid[cid] = spend
            owner_campaigns[owner].append(camp)

        all_cids = list(spend_by_cid.keys())
        search_rows: List[Dict[str, Any]] = []
        for i in range(0, len(all_cids), _SEARCH_BATCH):
            chunk = all_cids[i:i + _SEARCH_BATCH]
            try:
                with _account_ctx():
                    search_rows.extend(
                        sf.fetch_search_terms(shop_id, chunk, start, end, "searchKeyword")
                    )
            except Exception as exc:  # noqa: BLE001 - 竞价读不到就按无历史处理
                payload["warnings"].append(f"读取自动广告竞价失败：{exc}")
                break
            if i + _SEARCH_BATCH < len(all_cids):
                time.sleep(0.2)

        for sku in pending:
            mine = owner_campaigns.get(sku) or []
            if not mine:
                summary = summarize_campaigns([])
            else:
                try:
                    index = adc.build_campaign_index(
                        mine, [], search_rows, {sku: []}
                    )
                    cfgs = []
                    for cid, cfg in (index.get(sku) or {}).items():
                        cfgs.append({
                            **cfg,
                            "performance": {
                                **(cfg.get("performance") or {}),
                                # 花费以活动级 adCost 为准，不用搜索词行加总
                                "ad_cost": spend_by_cid.get(cid, 0.0),
                            },
                        })
                    summary = summarize_campaigns(cfgs)
                except Exception as exc:  # noqa: BLE001 - 单父体失败不影响其余
                    summary = {
                        "has_history": False, "avg_bid": None,
                        "campaign_count": 0, "bid_count": 0, "spend_total": 0.0,
                        "reason": f"计算平均竞价失败：{exc}",
                    }
            results[sku] = summary
            _AVG_CACHE[(shop_id, sku)] = (now, summary)

    payload["items"] = [{"parent_sku": sku, **results[sku]} for sku in skus]
    return payload
