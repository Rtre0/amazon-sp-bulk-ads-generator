# -*- coding: utf-8 -*-
"""判断「某个父 SKU 现在有没有已开启的广告」。

背景
----
自动广告工作台是按「父 SKU」铺商品的，但铺之前得知道这个父体**是不是已经开过
广告了**。以前只能靠人工去赛狐后台逐个翻，容易重复建活动、白烧预算。

数据来源
--------
赛狐里「父 SKU → 广告」的链路是：
``campaign/getAllCampaignData``（活动 + 状态 state）→
``multiple/adProduct/getAdProductList``（活动下挂的广告商品 sku/asin）

所以判定很简单：**广告商品 SKU 属于这个父体，且它所在活动的 state = enabled**。
paused / archived 一律不算（用户明确要求：只认已开启）。

兜底
----
万一某个活动查不到广告商品行（接口偶发空），再用活动名里是否包含父 SKU 兜一次，
避免「明明开着却显示未开启」。
"""

from __future__ import annotations

import re
import time
from typing import Any, Dict, Iterable, List, Optional

# 状态字段在不同接口/版本里叫法不一，按优先级依次取
_STATE_KEYS = ("state", "status", "campaignStatus")
_SKU_KEYS = ("sku", "sellerSku", "msku")
# 活动类型字段（赛狐实测返回 ``auto`` / ``manual``）
_TYPE_KEYS = ("targetingType", "targeting_type", "campaignType", "autoType")
_TYPE_AUTO = "auto"
_TYPE_MANUAL = "manual"
_ENABLED = "enabled"

# 广告活动站点（亚马逊后台的「站点」三选一，v2.15）
_SITE_KEYS = ("campaignSite", "campaign_site", "site")
_SITE_ALL = "amazonall"
_SITE_BUSINESS = "amazonbusiness"
_SITE_HAUL = "amazonhaul"

#: 单次批量查询广告商品的活动数（太大容易被接口截断）
CAMPAIGN_BATCH_SIZE = 80
#: 每批广告商品最多翻多少页（500/页，够覆盖单批 80 个活动的全部商品）
AD_PRODUCT_MAX_PAGES = 10
#: 一条活动覆盖多少个父体就算「大杂烩」。店铺里有把几十个父体的商品塞进
#: 一条活动的做法（`zln大杂烩6` 一条挂 43 个父体），它的名字是批次名、
#: 花费也没法按父体拆。这里不追求精确识别，超过 5 个就当共享活动忽略掉。
SHARED_CAMPAIGN_PARENT_LIMIT = 5


def _norm_sku(value: Any) -> str:
    """SKU 归一化：去空格、转大写（亚马逊 SKU 大小写不敏感）。"""
    return str(value or "").strip().upper()


def campaign_state(campaign: Dict[str, Any]) -> str:
    """读取活动状态，统一成小写字符串（enabled / paused / archived / ''）。"""
    for key in _STATE_KEYS:
        val = campaign.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def campaign_type(campaign: Dict[str, Any]) -> str:
    """判断活动是自动还是手动投放（v2.11）。

    优先用接口字段 ``targetingType``（赛狐实测返回 ``auto`` / ``manual``，
    对 2000 条活动抽样仅 1 条为空）；该字段缺失时再用活动名里的
    「自动 / 手动」兜底 —— 本工具生成的活动名固定为
    ``父SKU_品名_自动_YYYYMMDD`` / ``_手动_``。

    两者都判断不出来返回空串，前端计入「其他」，不会被误算进自动或手动。
    """
    for key in _TYPE_KEYS:
        val = campaign.get(key)
        if isinstance(val, str) and val.strip():
            low = val.strip().lower()
            if low in (_TYPE_AUTO, _TYPE_MANUAL):
                return low
    name = _campaign_name(campaign)
    if name:
        if "手动" in name or re.search(r"(?i)\bmanual\b", name):
            return _TYPE_MANUAL
        if "自动" in name or re.search(r"(?i)\bauto\b", name):
            return _TYPE_AUTO
    return ""


def campaign_site(campaign: Dict[str, Any]) -> str:
    """读取广告活动的「站点」（v2.15）。

    返回小写字符串：``amazonall`` / ``amazonbusiness`` / ``amazonhaul``，
    字段缺失时返回空串（按亚马逊及其他网站处理）。

    亚马逊后台建活动时这里是三选一，其中 ``amazonbusiness`` 就是
    「亚马逊企业购」—— 只触达 B2B 企业采购客户的那种活动。
    """
    for key in _SITE_KEYS:
        val = campaign.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip().lower()
    return ""


def ad_product_sku(row: Dict[str, Any]) -> str:
    """读取广告商品行里的 SKU。"""
    for key in _SKU_KEYS:
        val = row.get(key)
        if val:
            return _norm_sku(val)
    return ""


def _campaign_id(campaign: Dict[str, Any]) -> str:
    for key in ("campaignId", "campaign_id", "id"):
        val = campaign.get(key)
        if val not in (None, ""):
            return str(val)
    return ""


def _internal_id(campaign: Dict[str, Any]) -> str:
    """赛狐内部活动 ID（``id`` 字段，14 位）。

    和亚马逊的 ``campaignId``（15 位）不是一回事：暂停 / 开启 / 移动广告组合
    这些**写操作**用的都是这个内部 ID（实测 ``spCampaign/updateState`` 传的是它）。
    """
    val = campaign.get("id")
    if val not in (None, ""):
        return str(val)
    return ""


def _campaign_name(campaign: Dict[str, Any]) -> str:
    for key in ("campaignName", "campaign_name", "name"):
        val = campaign.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


# ---------------------------------------------------------------------------
# 活动名 → 品名（v2.25）
# ---------------------------------------------------------------------------
# 店铺里的活动名基本是「父SKU_品名_档位_日期」这么拼的，实测形态：
#
#   tt31_物置小屋_高客单_20261014
#   mj1010_柜子 展示架_高客单_20261014-重开1
#   TT95-花园桌椅-20260602-17:40:24_4
#   mj295 模特 - 2025/7/23 10:28:02.155 复制 1
#   tt80-高尔夫练习毯 高客单_手动_パターマッチ_精准匹配
#
# 商品库里的标题是亚马逊日文原名 + 机翻中文，经常又长又错；活动名是运营自己
# 手打的，短且准。所以表格优先显示活动名里的品名，商品库标题退到 tooltip。

#: 只有**整段就是**一个噪音词时才跳过。绝不能用「含子串」判噪音 ——
#: 店铺实测活动名 `bl107_手动浮漂_低客单_20261010`，品名就叫「手动浮漂」，
#: 早期规则见「手动」就扔，结果退回商品库标题「方向盘」，用户一眼看出不对。
#: 同理「手動ウインチ」「自動給餌器」都是真实品名。
_NOISE_WORD_RE = re.compile(
    r"^(?:sp|sb|sd|asin|auto|manual|copy|a|b|c|"
    r"自动|手动|自动投放|手动投放|自动广告|手动广告|广告|投放|关键词|"
    r"精准|广泛|词组|精准匹配|广泛匹配|词组匹配|匹配|"
    r"复制|跑量|新品|测试|重开|"
    r"高客单|中客单|低客单|客单|大单|中单|小单)\d*$",
    re.I,
)
#: 活动名里的日期 / 时间戳：8 位日期、2025/7/23、17:40:24、.155 等
_NAME_DATE_RE = re.compile(
    r"(\d{8}|\d{4}[/-]\d{1,2}[/-]\d{1,2}|\d{1,2}[:：]\d{2}(?:[:：]\d{2})?(?:\.\d+)?)"
)
#: 开头的 SKU（父 SKU 没传时兜底）：tt31 / mj1010 / hlx007 / TT95
_NAME_SKU_RE = re.compile(r"^[A-Za-z]{1,5}\d{1,6}(?=[-_—ー\s])")


def _part_is_noise(part: str) -> bool:
    """判断一个分隔段是不是噪音（日期、纯数字、客单档、投放类型…）。"""
    text = part.strip(" .·、,，|/\\()（）[]【】")
    if not text:
        return True
    if _NAME_DATE_RE.search(text):
        return True
    if re.fullmatch(r"[\d.]+", text):
        return True
    words = [w for w in text.split() if w]
    return bool(words) and all(_NOISE_WORD_RE.fullmatch(w) for w in words)


def is_noise_word(text: str) -> bool:
    """整段就是一个噪音词吗（``高客单`` / ``自动`` / ``复制2`` / 日期…）。

    对外暴露给「活动名解析」用：v2.26 的组合改名要判断名称里的
    「隶属于」段是不是真的组合名，还是运营顺手写的客单档 / 投放类型。
    和 :func:`_part_is_noise` 同源，避免两处规则漂移。
    """
    raw = str(text or "").strip()
    if not raw:
        return True
    return _part_is_noise(raw)


def _trim_noise_words(part: str) -> str:
    """段内再去一次尾缀噪音：「高尔夫练习毯 高客单」→「高尔夫练习毯」。"""
    words = [w for w in part.split() if w]
    while words and _NOISE_WORD_RE.fullmatch(words[-1]):
        words.pop()
    while words and _NOISE_WORD_RE.fullmatch(words[0]):
        words.pop(0)
    return " ".join(words).strip()


def product_name_from_campaign(name: str, parent_sku: str = "") -> str:
    """从广告活动名里抽出品名，抽不出来返回空串。

    >>> product_name_from_campaign("tt31_物置小屋_高客单_20261014", "tt31")
    '物置小屋'
    >>> product_name_from_campaign("TT95-花园桌椅-20260602-17:40:24_4")
    '花园桌椅'
    >>> product_name_from_campaign("mj1010_柜子 展示架_高客单_20261014-重开1")
    '柜子 展示架'
    """
    text = str(name or "").strip()
    if not text:
        return ""
    sku = str(parent_sku or "").strip()
    if sku:
        # 父 SKU 可能写在开头（`tt31_` / `mj295 ` / `TT95-`），也可能不写
        text = re.sub(
            r"^\s*" + re.escape(sku) + r"\s*[-_—ー\s]\s*", "", text, flags=re.I
        )
    text = _NAME_SKU_RE.sub("", text).strip()
    if not text:
        return ""

    # 分隔符只认 ASCII 的 `_ -`、破折号和逗号。**不能把日文长音符「ー」当分隔**：
    # 「マンホール蓋」会被切成「マンホ」+「ル蓋」，品名直接缺一半。
    parts = [
        p for p in re.split(r"[_\-—,，|/\\]+", text)
        if p and p.strip()
    ]
    for part in parts:
        if _part_is_noise(part):
            continue
        cleaned = _trim_noise_words(part.strip())
        if cleaned and not _part_is_noise(cleaned):
            return cleaned
    return ""


def build_coverage(
    parents: Dict[str, Iterable[str]],
    campaigns: List[Dict[str, Any]],
    ad_products: List[Dict[str, Any]],
) -> Dict[str, Dict[str, Any]]:
    """纯函数：算出每个父 SKU 的广告开启状态（便于单测，不碰网络/数据库）。

    Args:
        parents: ``{父SKU: [子体 MSKU, ...]}``；父 SKU 自身也会参与匹配。
        campaigns: 活动列表，需含 ``campaignId`` / ``state``（可选 ``campaignName``）。
        ad_products: 广告商品列表，需含 ``campaignId`` / ``sku``。

    Returns:
        ``{父SKU: {"enabled": bool, "state": "enabled"|"paused"|"none",
        "campaigns": [已开启的活动名], "paused_campaigns": [暂停的活动名],
        "auto_count": 已开启的自动活动数, "manual_count": 已开启的手动活动数,
        "other_count": 类型不明的已开启活动数,
        "business_count": 已开启的**企业购**活动数,
        "business_paused": 暂停的企业购活动数,
        "business_campaigns": [已开启的企业购活动名],
        "campaign_title": 从活动名里抽出来的品名（抽不出来是空串）}}``

    ``auto_count`` / ``manual_count`` / ``business_count`` 都按**活动**计数
    （同一父体多个子体挂在同一个活动里只算 1 条）。前两个依据 ``targetingType``，
    ``business_count`` 依据 ``campaignSite == amazonBusiness``。
    """
    # SKU → 父 SKU（一个 MSKU 理论上只属于一个父体，用 set 兜住脏数据）
    sku_to_parents: Dict[str, set] = {}
    for parent_sku, mskus in parents.items():
        pk = str(parent_sku or "").strip()
        if not pk:
            continue
        for sku in [pk, *(mskus or [])]:
            norm = _norm_sku(sku)
            if norm:
                sku_to_parents.setdefault(norm, set()).add(pk)

    state_by_cid: Dict[str, str] = {}
    name_by_cid: Dict[str, str] = {}
    type_by_cid: Dict[str, str] = {}
    site_by_cid: Dict[str, str] = {}
    for camp in campaigns or []:
        cid = _campaign_id(camp)
        if not cid:
            continue
        state_by_cid[cid] = campaign_state(camp)
        name_by_cid[cid] = _campaign_name(camp)
        type_by_cid[cid] = campaign_type(camp)
        site_by_cid[cid] = campaign_site(camp)

    result: Dict[str, Dict[str, Any]] = {
        str(pk): {"enabled": False, "state": "none",
                  "campaigns": [], "paused_campaigns": [],
                  "enabled_campaign_ids": [], "shared_campaign_ids": [],
                  "auto_count": 0, "manual_count": 0, "other_count": 0,
                  "business_count": 0, "business_paused": 0,
                  "business_campaigns": [],
                  "campaign_title": ""}
        for pk in parents.keys()
    }

    # 每个父体「已开启」的活动 ID 集合：按活动计数，先收集合再分类，
    # 避免同一活动下的多个子体把计数放大。
    enabled_cids: Dict[str, set] = {}
    paused_cids: Dict[str, set] = {}
    # 一条活动挂了几个父体：店铺里有「大杂烩」活动，一条活动投十几个父体的
    # 商品。这种活动的名字是「zln大杂烩6」之类的批次名，不是品名，不能拿去
    # 替换商品标题（否则沙发那一行会显示「zln大杂烩6」）。
    cid_parents: Dict[str, set] = {}

    def _mark(parent_sku: str, cid: str) -> None:
        entry = result.get(parent_sku)
        if entry is None:
            return
        state = state_by_cid.get(cid, "")
        label = name_by_cid.get(cid) or cid
        if state == _ENABLED:
            entry["enabled"] = True
            enabled_cids.setdefault(parent_sku, set()).add(cid)
            if label not in entry["campaigns"]:
                entry["campaigns"].append(label)
        elif state:
            paused_cids.setdefault(parent_sku, set()).add(cid)
            if label not in entry["paused_campaigns"]:
                entry["paused_campaigns"].append(label)

    # 1) 主判据：广告商品 SKU → 父体 + 活动状态
    for row in ad_products or []:
        cid = str(row.get("campaignId") or row.get("campaign_id") or "")
        if not cid:
            continue
        for parent_sku in sku_to_parents.get(ad_product_sku(row), ()):
            cid_parents.setdefault(cid, set()).add(parent_sku)
            _mark(parent_sku, cid)

    # 2) 兜底：活动名里含父 SKU（广告商品接口偶尔返回空）
    #    ⚠️ 不能写成「活动 × 父体」双循环：2000 活动 × 500 父体 = 100 万次正则，
    #    实测要跑几十秒。这里把全部父 SKU 编成**一个**交替正则，每条活动名扫一次。
    parent_keys = [str(pk) for pk in parents.keys() if len(str(pk)) >= 2]
    if parent_keys and name_by_cid:
        ordered = sorted(parent_keys, key=len, reverse=True)
        pattern = re.compile(
            r"(?<![0-9A-Za-z])(" + "|".join(re.escape(s) for s in ordered) + r")(?![0-9A-Za-z])",
            re.IGNORECASE,
        )
        upper_to_parent = {s.upper(): s for s in parent_keys}
        for cid, name in name_by_cid.items():
            if not name:
                continue
            for match in pattern.finditer(name):
                parent_sku = upper_to_parent.get(match.group(1).upper())
                if parent_sku:
                    _mark(parent_sku, cid)

    # 2.5) 剔掉「大杂烩」：一条活动挂超过 N 个父体。它的名字是批次名、花费
    # 也没法按父体拆，用户明确说可以直接忽略 —— 不计入广告条数 / 状态 /
    # 品名，也不进暂停名单（否则关一个父体会连带关掉别人几十个父体）。
    shared_cids = {
        cid for cid, cid_parent_set in cid_parents.items()
        if len(cid_parent_set) > SHARED_CAMPAIGN_PARENT_LIMIT
    }
    if shared_cids:
        for pk, entry in result.items():
            mine = sorted(
                cid for cid in shared_cids
                if cid in enabled_cids.get(pk, set()) or cid in paused_cids.get(pk, set())
            )
            for cid in shared_cids:
                enabled_cids.get(pk, set()).discard(cid)
                paused_cids.get(pk, set()).discard(cid)
            entry["shared_campaign_ids"] = mine
            entry["enabled"] = bool(enabled_cids.get(pk, set()))
            entry["campaigns"] = [
                name_by_cid.get(c) or c for c in sorted(enabled_cids.get(pk, set()))
            ][:3]
            entry["paused_campaigns"] = [
                name_by_cid.get(c) or c for c in sorted(paused_cids.get(pk, set()))
            ][:3]

    # 3) 汇总状态：只要有一个 enabled 就算开启；否则有活动记为 paused
    for pk, entry in result.items():
        cids = enabled_cids.get(pk, set())
        entry["enabled"] = bool(cids)
        auto = sum(1 for c in cids if type_by_cid.get(c) == _TYPE_AUTO)
        manual = sum(1 for c in cids if type_by_cid.get(c) == _TYPE_MANUAL)
        entry["auto_count"] = auto
        entry["manual_count"] = manual
        entry["other_count"] = len(cids) - auto - manual
        # 已开启活动的**亚马逊 campaignId**（移动广告组合用它；
        # 暂停接口 spCampaign/updateState 用的是内部 id，别混）
        entry["enabled_campaign_ids"] = sorted(cids)

        # 企业购活动（v2.15）：只统计 campaignSite = amazonBusiness 的活动。
        # 「有没有开过企业购」看的是**已开启**的数量；暂停的单独记，方便前端区分
        # 「从没开过」和「开过但关了」。
        biz_enabled = [c for c in cids if site_by_cid.get(c) == _SITE_BUSINESS]
        biz_paused = [
            c for c in paused_cids.get(pk, set())
            if site_by_cid.get(c) == _SITE_BUSINESS
        ]
        entry["business_count"] = len(biz_enabled)
        entry["business_paused"] = len(biz_paused)
        entry["business_campaigns"] = [
            name_by_cid.get(c) or c for c in sorted(biz_enabled)
        ][:3]

        if entry["enabled"]:
            entry["state"] = _ENABLED
        elif entry["paused_campaigns"]:
            entry["state"] = "paused"
        else:
            entry["state"] = "none"
        # 品名：从活动名里投票选一个（已开启的权重高）。商品库标题常是机翻的
        # 日文原名，活动名反而是运营手打的准称，所以表格优先显示它。
        # 「大杂烩」活动（一条挂超过 5 个父体）的名字是批次名，不参与投票。
        votes: Dict[str, int] = {}
        for cid in enabled_cids.get(pk, set()):
            if len(cid_parents.get(cid, ())) > SHARED_CAMPAIGN_PARENT_LIMIT:
                continue
            title = product_name_from_campaign(name_by_cid.get(cid, ""), pk)
            if title:
                votes[title] = votes.get(title, 0) + 3
        for cid in paused_cids.get(pk, set()):
            if len(cid_parents.get(cid, ())) > SHARED_CAMPAIGN_PARENT_LIMIT:
                continue
            title = product_name_from_campaign(name_by_cid.get(cid, ""), pk)
            if title:
                votes[title] = votes.get(title, 0) + 1
        if votes:
            # 票数多的优先；票数相同时取更短的那个（短名一般才是品名本体）
            entry["campaign_title"] = max(
                votes.items(), key=lambda kv: (kv[1], -len(kv[0]))
            )[0]
        # 只留前 3 个活动名，前端 tooltip 用
        entry["campaigns"] = entry["campaigns"][:3]
        entry["paused_campaigns"] = entry["paused_campaigns"][:3]
    return result


def fetch_coverage(
    shop_id: str,
    parents: Dict[str, Iterable[str]],
    days: int = 60,
    client: Optional[Any] = None,
) -> Dict[str, Any]:
    """从赛狐拉活动 + 广告商品，算出该店铺全部父体的广告开启状态。

    Args:
        shop_id: 店铺 ID
        parents: ``{父SKU: [子体 MSKU]}``
        days: 回看天数（活动列表按区间查，给宽一点才不会漏掉「近 60 天没花钱但还开着」的活动）
        client: 便于测试注入（默认用 ``core.sellfox_client``）
    """
    import datetime

    sf = client
    if sf is None:
        from core import sellfox_client as sf  # noqa: WPS433 - 延迟导入避免循环

    end = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    start = (datetime.date.today() - datetime.timedelta(days=max(1, days))).isoformat()

    campaigns = sf.fetch_all_campaigns(
        shop_id, start, end, status_list=["enabled", "paused", "archived"]
    )
    # 只查「已开启」活动下的广告商品：用户只关心这个父体有没有开着的广告。
    # 一个成熟店铺 60 天能有 2000+ 活动，全查一遍要 1~2 分钟；只查 enabled
    # 通常只剩三分之一。暂停/归档的父体用活动名兜底判断即可。
    enabled_ids = [
        _campaign_id(c) for c in campaigns if campaign_state(c) == _ENABLED
    ]
    enabled_ids = [cid for cid in enabled_ids if cid]

    ad_products: List[Dict[str, Any]] = []
    for i in range(0, len(enabled_ids), CAMPAIGN_BATCH_SIZE):
        batch = enabled_ids[i : i + CAMPAIGN_BATCH_SIZE]
        try:
            ad_products.extend(
                sf.fetch_ad_products(
                    shop_id=shop_id,
                    campaign_ids=batch,
                    start_date=start,
                    end_date=end,
                    max_pages=AD_PRODUCT_MAX_PAGES,
                )
            )
        except Exception:  # noqa: BLE001 - 单批失败不影响整体判定
            pass
        time.sleep(0.1)

    coverage = build_coverage(parents, campaigns, ad_products)
    enabled = sum(1 for v in coverage.values() if v["enabled"])
    paused = sum(1 for v in coverage.values() if v["state"] == "paused")
    # 亚马逊 campaignId → 赛狐内部 id 的映射。暂停 / 开启这类写操作必须用
    # 内部 id（14 位），而 coverage 里给的是亚马逊 id（15 位），两者不能混。
    # 放在顶层而不是每个父体里：同一个活动可能挂多个父体，重复存没意义。
    internal_ids = {}
    for camp in campaigns:
        cid = _campaign_id(camp)
        iid = _internal_id(camp)
        if cid and iid:
            internal_ids[cid] = iid
    return {
        "shop_id": shop_id,
        "range": {"start": start, "end": end},
        "campaigns": len(campaigns),
        "ad_products": len(ad_products),
        "coverage": coverage,
        "internal_ids": internal_ids,
        "summary": {

            "total": len(coverage),
            "enabled": enabled,
            "paused": paused,
            "none": len(coverage) - enabled - paused,
            # 有多少个父体至少开着 1 条自动 / 手动广告（v2.11）
            "auto_enabled": sum(1 for v in coverage.values() if v["auto_count"] > 0),
            "manual_enabled": sum(1 for v in coverage.values() if v["manual_count"] > 0),
            # 企业购覆盖（v2.15）：开了的 / 没开的（含只开过又暂停的）
            "business_enabled": sum(
                1 for v in coverage.values() if v.get("business_count", 0) > 0
            ),
            "business_none": sum(
                1 for v in coverage.values() if v.get("business_count", 0) == 0
            ),
        },
    }
