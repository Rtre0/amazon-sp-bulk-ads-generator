# -*- coding: utf-8 -*-
"""广告组合（Portfolio）：列表查询 + 把已有活动移动进去（v2.14）。

解决什么问题
------------
「筛出零出单还在烧钱的父 SKU」之后，下一步是把这些父体的广告活动归到
一个专门的广告组合里（比如「待关闭」），方便集中管理、单独设预算上限。

数据来源
--------
赛狐「广告 → 广告管理 → 调整 → 移动广告组合」背后是两个**普通网关**接口
（和广告网关 ``/api/gw/sellfox/sellfox-cpc/...`` 不是一回事，但共用 Cookie）：

- ``POST /api/portfolio/getAllPortfolioData.json``  → 组合列表
- ``POST /api/portfolio/movePortFolioData.json``    → 移动（form 编码）

移动接口的参数（前端实测）：

    shopId=560591
    type=sp                    # sp / sb / sd
    campaignIds=1,2,3          # **亚马逊 campaignId（15 位）**，逗号分隔
    portfolioId=154817190096001

返回值 ``data`` 是**失败的活动 ID 数组**：空数组 / null = 全部成功，部分成功时
只把失败的列出来。

⚠️ 这里用的是亚马逊 ``campaignId``（15 位，如 ``99918197947089``），
**不是**赛狐内部 ``id``（14 位）。传内部 ID 会报「广告活动不存在」。
（注意与 ``spCampaign/updateState`` 相反，那个暂停接口用的是内部 ID。）
"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List

from core import sellfox_client as sf

WEB_API = "https://www.sellfox.com/api"
_LIST_PATH = "portfolio/getAllPortfolioData.json"
_MOVE_PATH = "portfolio/movePortFolioData.json"
_REMOVE_PATH = "portfolio/removePortFolioData.json"


def list_portfolios(shop_id: str) -> List[Dict[str, str]]:
    """返回该店铺可用的广告组合：``[{"portfolio_id", "portfolio_name"}]``。"""
    resp = sf.post_json(_LIST_PATH, {"shopId": shop_id}, base=WEB_API)
    data = resp.get("data") or []
    out: List[Dict[str, str]] = []
    if isinstance(data, list):
        for row in data:
            if not isinstance(row, dict):
                continue
            pid = str(row.get("portfolioId") or "").strip()
            if not pid:
                continue
            out.append({
                "portfolio_id": pid,
                "portfolio_name": str(row.get("portfolioName") or "").strip() or pid,
            })
    return out


def _as_id_list(campaign_ids: Iterable[Any]) -> List[str]:
    """把各种入参（列表 / 逗号串 / 数字）统一成去重后的字符串列表。"""
    if isinstance(campaign_ids, str):
        raw = campaign_ids.replace("，", ",").split(",")
    else:
        raw = list(campaign_ids or [])
    out: List[str] = []
    seen = set()
    for item in raw:
        cid = str(item or "").strip()
        if cid and cid not in seen:
            seen.add(cid)
            out.append(cid)
    return out


def move_campaigns(
    shop_id: str,
    campaign_ids: Iterable[Any],
    portfolio_id: str,
    ad_type: str = "sp",
) -> Dict[str, Any]:
    """把一批活动移动到指定广告组合。

    Args:
        shop_id: 店铺 ID
        campaign_ids: 亚马逊 ``campaignId``（15 位，列表或逗号分隔字符串）
        portfolio_id: 目标组合 ID；传空串表示「移出组合」
        ad_type: 广告类型，默认 ``sp``

    Returns:
        ``{"ok": bool, "requested": N, "moved": N, "failed_ids": [...],
        "message": "..."}``

    赛狐返回的 ``data`` 是失败 ID 数组，所以 ``moved = requested - len(data)``。
    """
    ids = _as_id_list(campaign_ids)
    if not ids:
        return {"ok": False, "requested": 0, "moved": 0,
                "failed_ids": [], "message": "没有需要移动的活动"}

    body = {
        "shopId": shop_id,
        "type": ad_type or "sp",
        "campaignIds": ",".join(ids),
        "portfolioId": str(portfolio_id or ""),
    }
    try:
        resp = sf.post_form(f"{WEB_API}/{_MOVE_PATH}", body)
    except Exception as exc:  # noqa: BLE001 - 网络/网关异常统一降级
        return {"ok": False, "requested": len(ids), "moved": 0,
                "failed_ids": ids, "message": f"调用赛狐失败：{exc}"}

    code = resp.get("code")
    if code != 0:
        return {"ok": False, "requested": len(ids), "moved": 0,
                "failed_ids": ids, "message": str(resp.get("msg") or "赛狐返回失败")}

    data = resp.get("data")
    failed: List[str] = []
    if isinstance(data, list):
        failed = [str(x) for x in data]
    elif isinstance(data, str) and data:
        failed = _as_id_list(data)

    moved = len(ids) - len(failed)
    if not failed:
        message = f"已移动 {moved} 个活动"
    elif moved > 0:
        message = f"移动完成：成功 {moved} 个，失败 {len(failed)} 个"
    else:
        message = f"移动失败：{len(failed)} 个活动都没能移动"

    return {
        "ok": moved > 0,
        "requested": len(ids),
        "moved": moved,
        "failed_ids": failed,
        "message": message,
    }


def remove_from_portfolio(
    shop_id: str,
    campaign_ids: Iterable[Any],
    ad_type: str = "sp",
) -> Dict[str, Any]:
    """把活动从当前广告组合中移出（归到「无广告组合」）。"""
    ids = _as_id_list(campaign_ids)
    if not ids:
        return {"ok": False, "requested": 0, "moved": 0,
                "failed_ids": [], "message": "没有需要移除的活动"}

    body = {
        "shopId": shop_id,
        "type": ad_type or "sp",
        "campaignIds": ",".join(ids),
    }
    try:
        resp = sf.post_form(f"{WEB_API}/{_REMOVE_PATH}", body)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "requested": len(ids), "moved": 0,
                "failed_ids": ids, "message": f"调用赛狐失败：{exc}"}

    if resp.get("code") != 0:
        return {"ok": False, "requested": len(ids), "moved": 0,
                "failed_ids": ids, "message": str(resp.get("msg") or "赛狐返回失败")}

    data = resp.get("data")
    failed = [str(x) for x in data] if isinstance(data, list) else []
    moved = len(ids) - len(failed)
    return {
        "ok": moved > 0,
        "requested": len(ids),
        "moved": moved,
        "failed_ids": failed,
        "message": f"已从组合移除 {moved} 个活动",
    }
