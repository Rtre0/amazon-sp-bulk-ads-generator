# -*- coding: utf-8 -*-
r"""广告组合客单价排名与批量改名（v2.26）。

解决什么问题
------------
店铺按客单价把广告活动分进不同广告组合（高客单 / 中客单 / 低客单…），运营
希望**在亚马逊后台按活动名排序时，客单价高的排在前面**，扫一眼就知道先顾哪
条。以前是手工改名：一个组合几十上百条，改一轮半小时，还容易撞名、把
「自动 / 精准」这些后缀改丢。

这个模块只做三件事：

1. 认出每条活动**实际**推的是哪个父 SKU（活动名开头的 SKU 经常是复制广告时
   带过来的旧值，和真实父体不一致）；
2. 算出该父体「子商品客单价中位数」；
3. 按组合内中位数从高到低生成 ``{排名}_{父SKU}_{产品名}_{隶属于}_{YYYYMMDD}``。

数据复用（不重复造轮子）
------------------------
============================  ===============================================
组合列表                       ``core.portfolio.list_portfolios``
组合下的活动                   ``sf.fetch_all_campaigns``（行内自带
                               ``portfolioId`` / ``state`` / ``startDate`` /
                               赛狐内部 ``id`` / 亚马逊 ``campaignId``）
活动 → 广告商品                ``sf.fetch_ad_products``
子 SKU → 父 SKU                ``db.get_parent_sku_map`` + ``ad_coverage`` 的
                               归一化口径（去空格转大写）
活动名 → 品名                  ``ad_coverage.product_name_from_campaign``
价格 / 在售状态                ``db.get_products_by_shop``
改名                           ``sf.rename_campaign``（``spCampaign/updateName``）
============================  ===============================================

名字解析的三条硬规则
--------------------
1. **先剥旧排名**：``^\d+_`` 一律去掉再解析，避免拼出 ``1_3_xxx``。
2. **按日期段锚定**：从右往左找第一个「8 位日期」段，它左边是
   ``SKU / 品名… / 隶属于``，右边是自定义尾缀。这样品名里带下划线也不会错位。
3. **尾缀原样保留**：日期后面跟着的 ``-重开1`` / ``_自动`` / ``_精准`` 原样
   拼回去 —— 同一父体挂了自动 + 手动两条活动时，全靠它区分，否则会重名。
"""

from __future__ import annotations

import datetime
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np

from core import ad_coverage
from core import database as db

#: 亚马逊广告活动名长度上限（后台超过会被截断 / 直接报错）
NAME_MAX_LEN = 128

#: 开头的旧排名：``12_`` / ``3_``。最多 4 位，且排除 4 位年份（``2026_``）。
_OLD_RANK_RE = re.compile(r"^\s*(\d{1,4})_")
#: 8 位日期段（只认 20xx 年，避免把 8 位数字编号当日期）
_DATE_FIELD_RE = re.compile(r"^(20\d{6})(.*)$")
#: 长得像 SKU：字母开头，只含字母数字和 ``._-``
_SKU_RE = re.compile(r"^[A-Za-z][A-Za-z0-9._\-]{0,40}$")

#: 非在售状态（小写）。这些子体的价格不能代表当前客单价。
_OFF_SALE = {
    "inactive", "offline", "offline_amazon",
    "incomplete", "incomplete_amazon",
}

#: 活动明细快照最多回看多少天。赛狐这个接口其实不按区间过滤（实测 1 天和
#: 365 天返回条数完全一样），给个短区间只是为了少传参数、快一点。
DETAIL_LOOKBACK_DAYS = 7


# ---------------------------------------------------------------------------
# 活动名解析
# ---------------------------------------------------------------------------
def strip_rank(name: str) -> Tuple[str, str]:
    """剥掉开头的旧排名，返回 ``(旧排名, 剩余部分)``。

    连着剥：``3_1_lyl26_…`` 这种叠了两层的也要剥干净，绝不能拼出 ``1_3_xxx``。

    >>> strip_rank("1_lyl26_手推车_老品出单再投放_20261210")
    ('1', 'lyl26_手推车_老品出单再投放_20261210')
    >>> strip_rank("3_1_lyl26_手推车")
    ('3', 'lyl26_手推车')
    """
    raw = str(name or "").strip()
    first = ""
    for _ in range(4):  # 最多剥 4 层，防止异常名字把整串数字吃光
        match = _OLD_RANK_RE.match(raw)
        if not match:
            break
        digits = match.group(1)
        # 4 位且像年份（1900-2099）的，不当排名，避免把「2026_xxx」吃掉
        if len(digits) == 4 and 1900 <= int(digits) <= 2099:
            break
        first = first or digits
        raw = raw[match.end():].strip()
    return first, raw


def looks_like_sku(text: str, parent_sku: str = "") -> bool:
    """判断一段文字像不像父 SKU（``zln215`` / ``hyy0022`` / ``TT95``）。"""
    raw = str(text or "").strip()
    if not raw:
        return False
    parent = str(parent_sku or "").strip()
    if parent and raw.upper() == parent.upper():
        return True
    return bool(_SKU_RE.match(raw))


def parse_name(name: str, parent_sku: str = "") -> Dict[str, Any]:
    """把活动名拆成 ``排名 / SKU / 品名 / 隶属于 / 日期 / 尾缀``。

    ``structured=True`` 表示拆出来的字段可信（有日期段、首段像 SKU）；
    为 False 时调用方应该改用 :func:`ad_coverage.product_name_from_campaign`
    重新抽品名 —— 名字根本不是「下划线分段」那一套。

    >>> p = parse_name("1_zln105_桌子_老品出单再投放_20261204", "zln105")
    >>> p["rank"], p["sku"], p["product"], p["belongs"], p["date"]
    ('1', 'zln105', '桌子', '老品出单再投放', '20261204')
    >>> p = parse_name("zln254-厨房置物架-20260805-11:32:42_6 复制 2")
    >>> p["structured"]
    False
    """
    raw = str(name or "").strip()
    rank, body = strip_rank(raw)
    out: Dict[str, Any] = {
        "rank": rank, "body": body, "sku": "", "product": "",
        "belongs": "", "date": "", "suffix": "", "structured": False,
    }
    if not body:
        return out

    fields = [f.strip() for f in body.split("_")]
    date_idx = -1
    date = ""
    suffix = ""
    for i in range(len(fields) - 1, -1, -1):
        match = _DATE_FIELD_RE.match(fields[i])
        if not match:
            continue
        date_idx = i
        date = match.group(1)
        suffix = match.group(2).strip()
        tail = [f for f in fields[i + 1:] if f]
        if tail:
            suffix = f"{suffix}_{'_'.join(tail)}" if suffix else "_".join(tail)
        break

    if date_idx <= 0:
        return out

    head = [f for f in fields[:date_idx]]
    if not head:
        return out

    sku = head[0]
    if not looks_like_sku(sku, parent_sku):
        # 首段是品名（``厨房置物架_20260805``），不是 SKU：整体不可信，
        # 交给调用方用现成的品名解析器重抽。
        return out

    out["sku"] = sku
    out["date"] = date
    if suffix:
        # 尾缀统一带分隔符，拼名字时直接接在日期后面
        if suffix[0] not in "-_ ":
            suffix = "_" + suffix
        out["suffix"] = suffix
    if len(head) >= 3:
        out["belongs"] = head[-1]
        out["product"] = "_".join(head[1:-1])
    elif len(head) == 2:
        out["product"] = head[1]
    out["structured"] = True
    return out


def compose_name(
    rank: int,
    width: int,
    sku: str,
    product: str,
    belongs: str,
    date: str,
    suffix: str = "",
) -> str:
    """拼新活动名：``{排名}_{父SKU}_{产品名}_{隶属于}_{YYYYMMDD}{尾缀}``。

    >>> compose_name(1, 2, "lyl26", "手推车", "老品出单再投放", "20261210")
    '01_lyl26_手推车_老品出单再投放_20261210'
    """
    parts = [str(rank).zfill(max(1, int(width or 1)))]
    for value in (sku, product, belongs):
        text = _clean_field(value)
        if text:
            parts.append(text)
    if date:
        parts.append(str(date).strip())
    name = "_".join(parts)
    tail = str(suffix or "").strip()
    if tail:
        name += tail
    return name


def rank_width(total: int) -> int:
    """按组合内活动总数决定排名补零位数。

    ``>=10`` 用 ``01_``，``>=100`` 用 ``001_``，保证后台按名字排序时不出现
    ``1, 10, 2`` 这种错序。

    >>> [rank_width(n) for n in (0, 9, 10, 99, 100, 1000)]
    [1, 1, 2, 2, 3, 4]
    """
    return max(1, len(str(int(total or 0))))


def _clean_field(value: Any) -> str:
    """字段清洗：去首尾空白、压掉换行和连续空格。"""
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text).strip()


def _tidy_product(product: str, belongs: str) -> str:
    """把品名里的噪音段剔掉，顺便去掉和「隶属于」重复的段。

    ``zln185_物置小屋_高客单_自动_20261112`` 拆出来的品名是
    ``物置小屋_高客单``（因为最后一段 ``自动`` 被当成了隶属于），直接拼名字
    会变成 ``…_物置小屋_高客单_高客单_…``。这里把 ``高客单`` / ``自动`` 这类
    噪音段整段删掉，只留 ``物置小屋``。

    整段匹配才算噪音 —— ``手动浮漂``、``自動給餌器`` 是真实品名，不能误删。
    """
    parts = [p.strip() for p in str(product or "").split("_") if p.strip()]
    target = str(belongs or "").strip()
    kept: List[str] = []
    for part in parts:
        if ad_coverage.is_noise_word(part):
            continue
        if target and part == target:
            continue
        kept.append(part)
    return "_".join(kept)


# ---------------------------------------------------------------------------
# 父体客单价中位数
# ---------------------------------------------------------------------------
def parent_stats(rows: Iterable[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """按父 SKU 汇总「子商品客单价中位数」。

    口径（用户明确要求）：
    - **只算价格 > 0 的子体** —— 0 价多半是没填价 / 变体占位，会把中位数拉垮；
    - **排除非在售子体**（``inactive`` / ``offline`` / ``incomplete``）——
      停售的旧价格不代表现在卖多少钱；
    - 状态为空的行保留（老数据没状态，不能当成停售直接扔）。

    Returns:
        ``{父SKU: {"median", "count", "children", "skipped", "name"}}``；
        没有任何有效价格时 ``median`` 为 ``None``。
    """
    buckets: Dict[str, Dict[str, Any]] = {}
    for row in rows or []:
        parent = str(row.get("parent_sku") or "").strip()
        if not parent:
            continue
        bucket = buckets.setdefault(
            parent, {"prices": [], "children": 0, "skipped": 0, "name": ""}
        )
        bucket["children"] += 1
        if not bucket["name"]:
            name = str(row.get("clean_zh_name") or "").strip()
            if name:
                bucket["name"] = name
        price = float(row.get("price") or 0)
        status = str(row.get("online_status") or "").strip().lower()
        if price <= 0 or status in _OFF_SALE:
            bucket["skipped"] += 1
            continue
        bucket["prices"].append(price)

    out: Dict[str, Dict[str, Any]] = {}
    for parent, bucket in buckets.items():
        prices = bucket["prices"]
        out[parent] = {
            "median": round(float(np.median(prices)), 2) if prices else None,
            "count": len(prices),
            "children": bucket["children"],
            "skipped": bucket["skipped"],
            "name": bucket["name"],
        }
    return out


# ---------------------------------------------------------------------------
# 生成改名计划（纯函数）
# ---------------------------------------------------------------------------
def build_plan(
    campaigns: Iterable[Dict[str, Any]],
    parent_of: Dict[str, List[str]],
    stats: Dict[str, Dict[str, Any]],
    portfolio_names: Dict[str, str],
    keep_old_date: bool = False,
    today: str = "",
) -> List[Dict[str, Any]]:
    """生成预览行（不碰网络，便于单测）。

    Args:
        campaigns: 活动行（``campaignId`` / ``id`` / ``name`` / ``state`` /
            ``startDate`` / ``portfolioId`` / ``portfolioName``）
        parent_of: ``{亚马逊campaignId: [父SKU, ...]}``
        stats: :func:`parent_stats` 的结果
        portfolio_names: ``{组合ID: 组合名}``
        keep_old_date: True 时优先用原名里的 8 位日期，否则一律用 ``startDate``
    """
    today = today or datetime.date.today().strftime("%Y%m%d")
    upper_stats = {str(k).upper(): v for k, v in (stats or {}).items()}
    rows: List[Dict[str, Any]] = []

    for camp in campaigns or []:
        cid = str(camp.get("campaignId") or "").strip()
        old_name = str(camp.get("name") or camp.get("campaignName") or "").strip()
        pid = str(camp.get("portfolioId") or "").strip()
        pname = str(portfolio_names.get(pid) or camp.get("portfolioName") or "").strip()
        if not pname or pname == "-":
            pname = pid or "未分组"

        parents = [str(p).strip() for p in (parent_of.get(cid) or []) if str(p).strip()]
        parent = parents[0] if len(parents) == 1 else ""
        info = stats.get(parent) or {}
        median = info.get("median")
        start_date = _ymd(camp.get("startDate"))

        reasons: List[str] = []
        if not parents:
            # 名字开头的 SKU 常常是对的，只是商品库里没有这个父体（没同步 / 已下架）。
            # 把话说明白，用户才知道下一步该去同步商品，而不是以为工具坏了。
            guess = name_sku(old_name)
            if guess and guess.upper() not in upper_stats:
                reasons.append(f"未识别到父 SKU（商品库没有 {guess}，请先同步商品）")
            else:
                reasons.append("未识别到父 SKU")
        elif len(parents) > 1:
            limit = ad_coverage.SHARED_CAMPAIGN_PARENT_LIMIT
            if len(parents) > limit:
                reasons.append(f"大杂烩活动（挂了 {len(parents)} 个父体）")
            else:
                reasons.append(f"挂了 {len(parents)} 个父体，需人工确认")
        elif median is None:
            reasons.append("子商品没有有效价格，算不出中位数")

        parsed = parse_name(old_name, parent)
        sku = parent or str(parsed.get("sku") or "")

        product = str(parsed.get("product") or "") if parsed.get("structured") else ""
        belongs = str(parsed.get("belongs") or "") if parsed.get("structured") else ""

        if not belongs or ad_coverage.is_noise_word(belongs):
            # 名字里那一段其实是「高客单 / 自动 / 复制2」这类噪音，不是组合名
            belongs = pname
        # 品名里别再带噪音段：belongs 已经写了组合名，重复一遍会拼出
        # `…_高客单_高客单_…`
        product = _tidy_product(product, belongs)
        if not product:
            # 用「剥掉旧排名之后」的名字去抽品名：带着 `1_` 前缀会让解析器
            # 把 `1` 当噪音、把后面的 SKU 当品名。
            product = ad_coverage.product_name_from_campaign(
                parsed.get("body") or old_name, sku
            )
        if not product:
            # 本地词库（商品库里的 clean_zh_name 就是词库匹配结果）
            product = str(info.get("name") or "")

        date = ""
        if keep_old_date and parsed.get("date"):
            date = str(parsed["date"])
        date = date or start_date or today

        suffix = str(parsed.get("suffix") or "") if parsed.get("structured") else ""

        rows.append({
            "portfolio_id": pid,
            "portfolio_name": pname,
            "campaign_id": cid,
            "internal_id": str(camp.get("id") or "").strip(),
            "state": str(camp.get("state") or "").strip().lower(),
            "old_name": old_name,
            "parent_sku": sku,
            "parent_count": len(parents),
            "median_price": median,
            "price_samples": int(info.get("count") or 0),
            "start_date": start_date,
            "product_name": product,
            "belongs": belongs,
            "date": date,
            "suffix": suffix,
            "rank": 0,
            "rank_width": 1,
            "new_name": "",
            "ok": not reasons,
            "skip_reason": reasons[0] if reasons else "",
            "conflict": "",
            "unchanged": False,
            "selectable": False,
        })

    _assign_ranks(rows)

    for row in rows:
        if not row["ok"]:
            continue
        row["new_name"] = compose_name(
            row["rank"], row["rank_width"], row["parent_sku"],
            row["product_name"], row["belongs"], row["date"], row["suffix"],
        )
        if row["new_name"] == row["old_name"]:
            row["unchanged"] = True

    # 展示顺序：能改名的按「组合 → 排名」排，问题项一律沉到最后
    rows.sort(key=lambda r: (
        0 if r["ok"] else 1,
        str(r["portfolio_name"]),
        int(r["rank"] or 0),
        str(r["old_name"]),
    ))
    # 先给个默认值（能改名且不是「无变化」），重名 / 超长由 mark_conflicts 再收一次
    for row in rows:
        row["selectable"] = bool(row["ok"] and not row["unchanged"])
    return rows


def _assign_ranks(rows: List[Dict[str, Any]]) -> None:
    """组合内独立排名：中位数降序 → 开启时间降序 → 父 SKU 升序，不跳号。

    补零位数按**该组合的活动总数**算（不是只算能改名的那几条）：组合里 10 条
    活动、其中 9 条算得出中位数时，仍然用 ``01_``…``09_``，后台按名字排序才对；
    以后补上价格再排一次，位数也不会突然从 1 位变 2 位。
    """
    totals: Dict[str, int] = {}
    for row in rows:
        pid = row.get("portfolio_id") or ""
        totals[pid] = totals.get(pid, 0) + 1

    groups: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        if row.get("ok"):
            groups.setdefault(row["portfolio_id"], []).append(row)

    for pid, items in groups.items():
        # 两步排序（稳定排序）：先按父 SKU 升序打底，再按「中位数 + 开启时间」
        # 降序 —— 并列时自然保持父 SKU 升序，不用写复合 key。
        items.sort(key=lambda r: str(r["parent_sku"] or "").upper())
        items.sort(
            key=lambda r: (float(r["median_price"] or 0), str(r["start_date"] or "")),
            reverse=True,
        )
        width = rank_width(max(totals.get(pid, 0), len(items)))
        for idx, row in enumerate(items, start=1):
            row["rank"] = idx
            row["rank_width"] = width


def mark_conflicts(
    rows: List[Dict[str, Any]],
    existing_names: Iterable[str],
) -> List[Dict[str, Any]]:
    """标出重名 / 超长，返回同一批 rows（就地改）。

    ``existing_names`` 必须是**同店铺其它活动**的名字（不含本次要改的这些），
    否则自己跟自己撞名会全军覆没。
    """
    taken = {str(n or "").strip().lower() for n in existing_names if str(n or "").strip()}
    buckets: Dict[str, List[Dict[str, Any]]] = {}
    for row in rows:
        name = str(row.get("new_name") or "").strip()
        if not name:
            continue
        buckets.setdefault(name.lower(), []).append(row)

    for name, group in buckets.items():
        if len(group) > 1:
            for row in group:
                row["conflict"] = row.get("conflict") or "与本次改名的另一条重名"
        if name in taken:
            for row in group:
                row["conflict"] = row.get("conflict") or "同店铺已有同名活动"

    for row in rows:
        name = str(row.get("new_name") or "").strip()
        if row.get("ok") and len(name) > NAME_MAX_LEN:
            row["conflict"] = row.get("conflict") or f"超过 {NAME_MAX_LEN} 字符"
        row["selectable"] = bool(
            row.get("ok") and not row.get("conflict") and not row.get("unchanged")
        )
    return rows


def summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """预览统计（前端顶部那几个数字）。"""
    total = len(rows)
    ok = sum(1 for r in rows if r.get("ok"))
    return {
        "total": total,
        "ranked": ok,
        "selectable": sum(1 for r in rows if r.get("selectable")),
        "unchanged": sum(1 for r in rows if r.get("unchanged")),
        "conflict": sum(1 for r in rows if r.get("conflict")),
        "no_parent": sum(1 for r in rows if "父 SKU" in str(r.get("skip_reason") or "")),
        "multi_parent": sum(1 for r in rows if "个父体" in str(r.get("skip_reason") or "")),
        "no_price": sum(1 for r in rows if "中位数" in str(r.get("skip_reason") or "")),
        "paused": sum(1 for r in rows if r.get("state") == "paused"),
    }


def name_sku(name: str) -> str:
    """从活动名开头取一个「像 SKU」的 token，取不到返回空串。

    只用来做诊断提示（「商品库里没有 zln016」），不参与父体判定 ——
    名字里的 SKU 经常是复制广告时带过来的旧值，不能当准。

    >>> name_sku("zln016-水槽-20260317-22:16:06_14")
    'zln016'
    >>> name_sku("不锈钢厨房作业台组 - 2026/5/28")
    ''
    """
    body = strip_rank(name)[1]
    head = re.split(r"[-_—ー\s]", body, maxsplit=1)[0].strip()
    return head if looks_like_sku(head) else ""


def _ymd(value: Any) -> str:
    """``2026-05-28`` / ``2026/5/28`` / ``20260528`` → ``20260528``。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    digits = re.sub(r"[^0-9]", "", raw.split(" ")[0])
    if len(digits) >= 8:
        return digits[:8]
    return ""


# ---------------------------------------------------------------------------
# 取数：组合 → 活动 → 父体 → 中位数
# ---------------------------------------------------------------------------
def build_preview(
    shop_id: str,
    portfolios: List[Dict[str, str]],
    portfolio_ids: List[str],
    include_paused: bool = False,
    keep_old_date: bool = False,
    refresh: bool = False,
) -> Dict[str, Any]:
    """从赛狐 + 本地库算出整张预览表。

    网络请求数（单店铺）：1 次活动列表 + ⌈活动数 / 80⌉ 次广告商品。
    成熟店铺一个组合一两百条活动，通常 2~4 秒；一次选多个组合会线性增加。
    """
    from core import sellfox_client as sf  # noqa: WPS433 - 延迟导入避免循环

    wanted = [str(p) for p in (portfolio_ids or []) if str(p).strip()]
    if not wanted:
        return {"ok": False, "error": "请先勾选至少一个广告组合", "rows": []}

    name_by_id = {
        str(p.get("portfolio_id") or ""): str(p.get("portfolio_name") or "")
        for p in portfolios or []
    }

    today = datetime.date.today()
    end = (today - datetime.timedelta(days=1)).isoformat()
    start = (today - datetime.timedelta(days=DETAIL_LOOKBACK_DAYS)).isoformat()

    picked: List[Dict[str, Any]] = []
    seen_ids: set = set()
    for pid in wanted:
        # 按组合逐个拉：一个 117 条的组合只要 1 页 / 0.6 秒，全店 4295 条要 13 秒
        for camp in sf.fetch_campaigns_by_portfolio(shop_id, pid, start, end):
            cid = str(camp.get("campaignId") or "").strip()
            if not cid or cid in seen_ids:
                continue
            state = str(camp.get("state") or "").strip().lower()
            # 接口的 statusList 不生效，归档活动也会返回，只能自己筛
            if state == "archived":
                continue
            if not include_paused and state != "enabled":
                continue
            seen_ids.add(cid)
            picked.append(camp)

    if not picked:
        return {
            "ok": True, "rows": [], "campaigns": 0,
            "portfolios": _portfolio_counts(portfolios, wanted, name_by_id, {}),
            "summary": summarize([]),
            "warning": "所选组合下没有符合条件的活动（默认只看已开启，可勾选「含已暂停」）",
        }

    campaign_ids = [str(c.get("campaignId") or "") for c in picked]
    campaign_ids = [c for c in campaign_ids if c]

    ad_products: List[Dict[str, Any]] = []
    batch_size = ad_coverage.CAMPAIGN_BATCH_SIZE
    for i in range(0, len(campaign_ids), batch_size):
        batch = campaign_ids[i:i + batch_size]
        try:
            ad_products.extend(
                sf.fetch_ad_products(
                    shop_id=shop_id,
                    campaign_ids=batch,
                    start_date=start,
                    end_date=end,
                    max_pages=ad_coverage.AD_PRODUCT_MAX_PAGES,
                )
            )
        except Exception:  # noqa: BLE001 - 单批失败不影响其它批次
            continue

    parent_of = map_parents(ad_products, db.get_parent_sku_map(shop_id))
    stats = parent_stats(db.get_products_by_shop(shop_id))

    rows = build_plan(
        picked, parent_of, stats, name_by_id, keep_old_date=keep_old_date
    )

    # 同店铺「其它活动」的现名，用来判重名（本次要改的这些不算）。
    # 用轻量接口拉全店名字：3280 条 1 秒，比再拉一遍全量指标便宜得多。
    changing = {str(c.get("campaignId") or "") for c in picked}
    try:
        name_rows = sf.fetch_campaign_names(shop_id)
    except Exception:  # noqa: BLE001 - 拉不到名字就退化成「只查本批内部重名」
        name_rows = []
    existing = {
        str(r.get("campaignName") or r.get("name") or "").strip()
        for r in name_rows
        if str(r.get("campaignId") or "") not in changing
    }
    mark_conflicts(rows, existing)

    return {
        "ok": True,
        "shop_id": shop_id,
        "range": {"start": start, "end": end},
        "campaigns": len(picked),
        "ad_products": len(ad_products),
        "rows": rows,
        "portfolios": _portfolio_counts(portfolios, wanted, name_by_id, rows),
        "summary": summarize(rows),
        "warning": "",
    }


def _portfolio_counts(
    portfolios: List[Dict[str, str]],
    wanted: List[str],
    name_by_id: Dict[str, str],
    rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """所选组合的条数（含「能改名几条」），前端显示在勾选条上。"""
    per: Dict[str, Dict[str, int]] = {}
    for row in rows or []:
        item = per.setdefault(row["portfolio_id"], {"total": 0, "ranked": 0})
        item["total"] += 1
        if row.get("ok"):
            item["ranked"] += 1
    out: List[Dict[str, Any]] = []
    for pid in wanted:
        counts = per.get(pid, {"total": 0, "ranked": 0})
        out.append({
            "portfolio_id": pid,
            "portfolio_name": name_by_id.get(pid) or pid,
            "total": counts["total"],
            "ranked": counts["ranked"],
        })
    return out


def map_parents(
    ad_products: Iterable[Dict[str, Any]],
    parent_map: Dict[str, List[str]],
) -> Dict[str, List[str]]:
    """``{campaignId: [父SKU...]}``：广告商品 SKU 反查父体。

    一个 MSKU 理论上只属于一个父体，用 set 兜住脏数据；排序后再返回，
    这样「多父体」判定和展示都稳定。

    两级匹配（第二级很关键）：
    1. **精确匹配**：广告商品 SKU 等于父 SKU 或某个子体 MSKU；
    2. **前缀兜底**：广告里的 SKU 常写成 ``zln196-100*50*80cm-ダブルスロット``，
       商品库里的 MSKU 却是另一套写法，精确匹配会一个都对不上。这时按第一个
       分隔符切出前缀（``zln196``）再查一次 —— 实测某店铺「有成交」组合
       里 9 条「未识别父体」的活动，8 条靠这一步救回来。
    """
    sku_to_parent: Dict[str, set] = {}
    upper_to_parent: Dict[str, str] = {}
    for parent, mskus in (parent_map or {}).items():
        key = str(parent or "").strip()
        if not key:
            continue
        upper_to_parent[key.upper()] = key
        for sku in [key, *(mskus or [])]:
            norm = str(sku or "").strip().upper()
            if norm:
                sku_to_parent.setdefault(norm, set()).add(key)

    by_campaign: Dict[str, set] = {}
    for row in ad_products or []:
        cid = str(row.get("campaignId") or row.get("campaign_id") or "").strip()
        if not cid:
            continue
        sku = ad_coverage.ad_product_sku(row)
        parents = sku_to_parent.get(sku)
        if not parents:
            guess = parent_by_sku_prefix(sku, upper_to_parent)
            parents = {guess} if guess else None
        for parent in parents or ():
            by_campaign.setdefault(cid, set()).add(parent)

    return {cid: sorted(parents) for cid, parents in by_campaign.items()}


def parent_by_sku_prefix(sku: str, upper_to_parent: Dict[str, str]) -> str:
    """按「SKU 前缀 = 父 SKU」兜底匹配，返回原始大小写的父 SKU。

    只认第一个分隔符之前的那一段，且分隔符之后必须有内容 —— 否则
    ``zln0161-x`` 会被误判成父体 ``zln016``。

    >>> parent_by_sku_prefix("ZLN196-100*50*80CM-A", {"ZLN196": "zln196"})
    'zln196'
    >>> parent_by_sku_prefix("ZLN0161-X", {"ZLN016": "zln016"})
    ''
    """
    text = str(sku or "").strip().upper()
    if not text:
        return ""
    for idx, char in enumerate(text):
        if idx and char in "-_ ":
            head = text[:idx]
            if len(head) >= 2:
                return upper_to_parent.get(head, "")
            return ""
    return ""


# ---------------------------------------------------------------------------
# 执行改名 + 本地日志
# ---------------------------------------------------------------------------
_LOG_DDL = """
CREATE TABLE IF NOT EXISTS campaign_rename_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL DEFAULT '',
    shop_id TEXT NOT NULL DEFAULT '',
    campaign_id TEXT NOT NULL DEFAULT '',
    internal_id TEXT NOT NULL DEFAULT '',
    old_name TEXT NOT NULL DEFAULT '',
    new_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    error TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT ''
)
"""

_LOG_INDEX_DDL = (
    "CREATE INDEX IF NOT EXISTS idx_campaign_rename_log "
    "ON campaign_rename_log(shop_id, created_at)"
)


def ensure_tables() -> None:
    """建表（幂等）。"""
    conn = db.get_conn()
    conn.execute(_LOG_DDL)
    conn.execute(_LOG_INDEX_DDL)
    conn.commit()


def _now_iso() -> str:
    return datetime.datetime.now().isoformat(timespec="seconds")


def log_write(
    batch_id: str,
    shop_id: str,
    campaign_id: str,
    internal_id: str,
    old_name: str,
    new_name: str,
    status: str,
    error: str = "",
) -> None:
    """记一条改名前后的对照（成功 / 失败都记，方便排查和回滚）。"""
    ensure_tables()
    conn = db.get_conn()
    conn.execute(
        "INSERT INTO campaign_rename_log "
        "(batch_id, shop_id, campaign_id, internal_id, old_name, new_name, "
        " status, error, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (batch_id, shop_id, campaign_id, internal_id, old_name, new_name,
         status, error or "", _now_iso()),
    )
    conn.commit()


def log_list(shop_id: str = "", limit: int = 200) -> List[Dict[str, Any]]:
    """最近的改名记录（新的在前）。"""
    ensure_tables()
    conn = db.get_conn()
    limit = max(1, min(int(limit or 200), 2000))
    if shop_id:
        rows = conn.execute(
            "SELECT * FROM campaign_rename_log WHERE shop_id=? "
            "ORDER BY id DESC LIMIT ?",
            (shop_id, limit),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM campaign_rename_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def apply_renames(
    shop_id: str,
    items: Iterable[Dict[str, Any]],
    batch_id: str = "",
    interval_sec: float = 0.3,
) -> Dict[str, Any]:
    """校验 → 逐条改名 → 落日志。

    前端按 20 条一批调用，进度条走的是「已提交批数」，失败项可以整批重试。
    """
    from core import sellfox_client as sf  # noqa: WPS433

    batch_id = str(batch_id or "").strip() or datetime.datetime.now().strftime(
        "RN%Y%m%d%H%M%S"
    )
    valid: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []

    for item in items or []:
        cid = str(item.get("campaign_id") or "").strip()
        iid = str(item.get("internal_id") or "").strip()
        old_name = str(item.get("old_name") or "").strip()
        new_name = str(item.get("new_name") or "").strip()
        base = {
            "campaign_id": cid, "internal_id": iid,
            "old_name": old_name, "new_name": new_name,
        }
        error = ""
        if not cid or not iid:
            error = "缺少活动 ID（赛狐内部 ID 或亚马逊 ID）"
        elif not new_name:
            error = "新活动名为空"
        elif len(new_name) > NAME_MAX_LEN:
            error = f"超过 {NAME_MAX_LEN} 字符"
        elif new_name == old_name:
            error = "新名与原名一致，已跳过"
        if error:
            failed.append({**base, "ok": False, "error": error})
            continue
        valid.append({**base, "name": new_name})

    result = sf.rename_campaigns(shop_id, valid, interval_sec=interval_sec)
    success = list(result.get("success") or [])
    failed.extend(result.get("failed") or [])

    for row in success:
        log_write(batch_id, shop_id, row["campaign_id"], row["internal_id"],
                  row["old_name"], row["new_name"], "success")
    for row in failed:
        log_write(batch_id, shop_id, row.get("campaign_id", ""),
                  row.get("internal_id", ""), row.get("old_name", ""),
                  row.get("new_name", ""), "failed", row.get("error", ""))

    return {
        "ok": not failed,
        "batch_id": batch_id,
        "total": len(success) + len(failed),
        "success": success,
        "failed": failed,
    }
