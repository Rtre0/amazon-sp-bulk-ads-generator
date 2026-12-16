"""亚马逊 SP 批量操作（Bulk Operations）Excel 生成引擎。

输出符合亚马逊日本站 Sponsored Products 批量操作模板的单个工作表：
``Sponsored Products Campaigns``。

v2.0 新增：支持手动关键词广告的 Bulk 生成。

每种广告类型的行结构：
    **自动投放**（v1~v10）：
    Campaign -> [Bidding Adjustment(top) -> Bidding Adjustment(product page)]
    -> Ad Group -> Product Ad(每个子体一行) -> Product Targeting(4 组自动匹配)

    **手动关键词投放**（v2.0 新增）：
    Campaign -> [Bidding Adjustment]
    -> Ad Group -> Product Ad(每个子体一行) -> Keyword(每个关键词一行)

表头严格对齐亚马逊官方模板 ``AdvertisingBulksheetTemplate-seller.xlsx``
中「商品推广活动」工作表的 31 列（列名、顺序完全一致），末尾额外追加一列
``ASIN`` 便于人工复核（亚马逊按表头精确匹配列，未知列会被忽略）。

⚠️ v10 修复（关键）
--------------------------------------------------------------------
v9 修复后第三次上传，819 行 / 成功 0 行：

    7 行 Campaign -> ``输入错误 / 身份证无效``
                     ``此Create操作要求您指定临时"广告活动编号"（任何非数字文本）``
    812 行（Ad Group / Product Ad / Product Targeting）
          -> ``警告 / 未处理``（级联，非自身错误）

根因：**``campaign_id = parent_sku`` 没有做「非数字」校验**。亚马逊 Bulksheet
2.0 规定 ``Create`` 操作的实体编号必须是**临时 ID**，即「任何非数字文本」；
纯数字会被当成**已存在的真实活动 ID**，于是 Create 被拒、整表回滚。

该店铺有 7 个父 SKU 本身就是纯数字（``12`` ``13`` ``15`` ``18`` ``19``
``23`` ``25``），临时 ID 于是变成纯数字；同批另外 56 个活动是
``hua12`` / ``wyy005`` 这类字母数字混合，天然合规，所以只有那 7 个报错。

修复：新增 ``_temp_id()``，把任意业务编号规整成非数字文本（纯数字加 ``c``
前缀，``12`` -> ``c12``），并保证同一张表内临时 ID 唯一；``_validate_output()``
新增「临时 ID 非纯数字 / Campaign 编号唯一 / 引用完整性」三项断言。

⚠️ v9 修复（关键）
--------------------------------------------------------------------
v8 修复后第二次上传，19844 行 / 成功 0 行：

    5164 行 Product Targeting -> ``用户输入无效 / 以下列缺少值：拓展商品投放编号``
    14680 行（Campaign / Ad Group / Product Ad / Bidding Adjustment）
          -> ``由于其他行的错误，该行未得到处理``（级联，非自身错误）

根因：**我们把自动投放表达式写进了一列自己造的表头**。官方模板里承载
「Product Targeting Expression」的列，中文名是 **``拓展商品投放编号``**
（对照官方英文表头 ``Product Targeting Expression``，位于第 27 列，
紧跟 ``百分比`` 之后）。我们此前写的是 ``商品投放表达式``——亚马逊不认识
这个表头，于是整列被忽略，随后按模板规范报「该列缺少值」。

同时修正两处表头名称漂移（此前靠"值恰好为空"侥幸没报错）：

| 我们的旧表头   | 官方模板表头   | 官方英文                    |
|----------------|----------------|-----------------------------|
| 商品投放编号   | ``商品投放 ID``  | Product Targeting ID        |
| 关键词         | ``关键词文本``   | Keyword Text                |
| 商品投放表达式 | ``拓展商品投放编号`` | Product Targeting Expression |

并补齐官方模板中缺失的 6 列：``母语关键词`` ``母语区域`` ``受众编号``
``购物者群体占比`` ``购物者群体类型`` ``站点``（均留空）。

⚠️ v8 修复（对照亚马逊 Bulksheet 2.0 规范）
--------------------------------------------------------------------
上一版生成的表格被亚马逊后台整体拒绝（19853 行 / 成功 0 行），报错
``无效实体：“Targeting”`` 共 5168 行，其余 14685 行因级联而「未得到处理」。

根因是**自动投放四组的行结构写成了旧版格式**，共 4 处字段值不合规：

| 列           | 旧（错）                              | 新（对）                        |
|--------------|---------------------------------------|---------------------------------|
| 实体层级     | ``Targeting``                         | ``Product Targeting``           |
| 投放表达式   | ``targeting_expression = "close-match"`` | ``close-match``（裸值）      |
| 投放类型     | ``auto``                              | ``Auto``                        |
| 广告位       | ``placement top`` / ``placement product page`` | ``Placement Top`` / ``Placement Product Page`` |

要点：自动投放的四个投放组**不是**独立的 ``Targeting`` 实体，而是
``Product Targeting`` 实体下的四行，表达式取亚马逊受控值
``close-match`` / ``loose-match`` / ``substitutes`` / ``complements``，
每行可独立设置竞价与状态；``关键词文本`` 与 ``匹配类型`` 两列必须留空。
"""

from __future__ import annotations

import datetime
import io
import re
from typing import Any, Dict, List, Tuple

import pandas as pd

SHEET_NAME = "Sponsored Products Campaigns"

# ---------------------------------------------------------------------------
# 亚马逊 SP 批量操作模板列顺序
#   —— 与官方模板「商品推广活动」工作表 31 列表头逐字一致（v9 对齐）。
# ---------------------------------------------------------------------------
OFFICIAL_COLUMNS: List[str] = [
    "产品",              # 1  Product
    "实体层级",          # 2  Entity
    "操作",              # 3  Operation
    "广告活动编号",      # 4  Campaign ID
    "广告组编号",        # 5  Ad Group ID
    "广告组合编号",      # 6  Portfolio ID
    "广告编号",          # 7  Ad ID
    "关键词编号",        # 8  Keyword ID
    "商品投放 ID",       # 9  Product Targeting ID      （v9：原「商品投放编号」）
    "广告活动名称",      # 10 Campaign Name
    "广告组名称",        # 11 Ad Group Name
    "开始日期",          # 12 Start Date
    "结束日期",          # 13 End Date
    "投放类型",          # 14 Targeting Type
    "状态",              # 15 State
    "每日预算",          # 16 Daily Budget
    "SKU",               # 17 SKU
    "广告组默认竞价",    # 18 Ad Group Default Bid
    "竞价",              # 19 Bid
    "关键词文本",        # 20 Keyword Text             （v9：原「关键词」）
    "母语关键词",        # 21 Native Language Keyword   （v9 新增）
    "母语区域",          # 22 Native Language Locale    （v9 新增）
    "匹配类型",          # 23 Match Type
    "竞价方案",          # 24 Bidding Strategy
    "广告位",            # 25 Placement
    "百分比",            # 26 Percentage
    "拓展商品投放编号",  # 27 Product Targeting Expression ★ v9 关键列
    "受众编号",          # 28 Audience ID               （v9 新增）
    "购物者群体占比",    # 29 Shopper Cohort Percentage （v9 新增）
    "购物者群体类型",    # 30 Shopper Cohort Type       （v9 新增）
    "站点",              # 31 Sites                     （v9 新增）
]

# 非官方辅助列：仅供人工复核，亚马逊按表头精确匹配、会忽略未知列。
HELPER_COLUMNS: List[str] = ["ASIN"]

BULK_COLUMNS: List[str] = OFFICIAL_COLUMNS + HELPER_COLUMNS

# 承载自动投放表达式的官方列名（v9 关键）
TARGETING_EXPR_COLUMN = "拓展商品投放编号"

# ---------------------------------------------------------------------------
# 亚马逊 SP「实体层级」合法取值（Bulksheet 2.0）
#   注意：不存在 ``Targeting`` 这个实体；自动投放的四个投放组属于
#   ``Product Targeting`` 实体。生成后由 _validate_output() 自检。
# ---------------------------------------------------------------------------
VALID_ENTITIES = frozenset(
    {
        "Campaign",
        "Ad Group",
        "Product Ad",
        "Keyword",
        "Negative Keyword",
        "Product Targeting",
        "Negative Product Targeting",
        "Campaign Negative Keyword",
        "Campaign Negative Product Targeting",
        "Bidding Adjustment",
    }
)

# 自动投放的 4 组匹配类型（亚马逊受控值，写入「拓展商品投放编号」列的裸值）
AUTO_TARGETING = ["close-match", "loose-match", "substitutes", "complements"]

# 手动广告「ASIN 商品投放」的官方表达式：asin="B0XXXXXXXX"
# 与自动投放的 4 组裸受控值不同，但同样是亚马逊认可的合法值。
MANUAL_ASIN_EXPR_RE = re.compile(r'^asin="[A-Z0-9]{10}"$', re.IGNORECASE)
# 手动广告「类目投放」的官方表达式（v2.28）：category="<browseNodeId>"
# 赛狐分类建议 / 搜索接口返回的 id 即亚马逊类目节点号（纯数字）。
MANUAL_CATEGORY_EXPR_RE = re.compile(r'^category="\d+"$')
_ASIN_CODE_RE = re.compile(r"^[A-Z0-9]{10}$")


# 「投放类型」受控值
TARGETING_TYPE_AUTO = "Auto"
TARGETING_TYPE_MANUAL = "Manual"

# 「广告位」受控值
PLACEMENT_TOP = "Placement Top"
PLACEMENT_PRODUCT_PAGE = "Placement Product Page"
PLACEMENT_REST_OF_SEARCH = "Placement Rest Of Search"

# 「百分比」合法区间（亚马逊受控范围）
PERCENTAGE_MIN = 0
PERCENTAGE_MAX = 900


def _to_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _pick_num(item: Dict[str, Any], key: str, default: float) -> float:
    """取「父体级覆盖值」，缺失 / 空串 / 非法值一律回落到顶部统一设置。

    v2.10：4 组竞价与广告位溢价支持逐个父体单独设置。前端留空即表示
    「跟随顶部」，因此这里必须把 ``None`` 和 ``""`` 都当成「未设置」，
    不能直接交给 ``float()``（``float("")`` 会抛异常、``float(None)`` 也是）。
    """
    if not isinstance(item, dict):
        return default
    raw = item.get(key)
    if raw is None or raw == "":
        return default
    return _to_float(raw, default)


# ---------------------------------------------------------------------------
# 临时 ID（v10 关键）
#   亚马逊 Bulksheet 2.0：``Create`` 操作的实体编号必须是「临时 ID」，
#   即**任何非数字文本**。纯数字会被当成已存在的真实实体 ID，报
#   ``此Create操作要求您指定临时"广告活动编号"（任何非数字文本）``。
# ---------------------------------------------------------------------------
_NUMERIC_ONLY_RE = re.compile(r"^[0-9]+$")
_TEMP_ID_PREFIX = "c"


def _temp_id(raw: Any, seq: int = 0) -> str:
    """把任意业务编号规整为亚马逊可接受的「临时 ID」。

    - 纯数字（父 SKU ``12``）-> 加前缀 ``c12``
    - 空值 -> ``row{seq}`` 兜底，避免生成空编号
    - 其余原样保留（``hua12`` / ``wyy005`` 等本就合规，行为不变）
    """
    text = "" if raw is None else str(raw).strip()
    if not text:
        return f"row{seq}"
    if _NUMERIC_ONLY_RE.match(text):
        return f"{_TEMP_ID_PREFIX}{text}"
    return text


def _plan_temp_ids(products: List[Dict[str, Any]]) -> Dict[str, Tuple[str, str]]:
    """预生成「父 SKU -> (活动临时 ID, 广告组临时 ID)」映射，保证表内唯一。

    唯一性不是理论问题：父 SKU ``12`` 加前缀得到 ``c12``，若另一父 SKU 恰好
    就叫 ``c12``，两者会撞车，亚马逊会认为是同一个活动。
    """
    plan: Dict[str, Tuple[str, str]] = {}
    used: set = set()
    for seq, item in enumerate(products, 1):
        key = str(item.get("parent_sku", "") or "")
        if key in plan:
            continue
        base = _temp_id(key, seq)
        campaign_id = base
        n = 1
        while campaign_id in used:
            n += 1
            campaign_id = f"{base}_{n}"
        used.add(campaign_id)
        plan[key] = (campaign_id, f"{campaign_id}_ag")
    return plan


def generate_bulk_excel(
    products: List[Dict[str, Any]], settings: Dict[str, Any]
) -> io.BytesIO:
    """按亚马逊官方格式组装 Sponsored Products 批量操作表格。"""
    rows: List[Dict[str, Any]] = []
    today_str = datetime.datetime.now().strftime("%Y%m%d")

    bidding_strategy = settings.get("bidding_strategy", "Dynamic bids - down only")
    default_bid = _to_float(settings.get("default_bid", 25.0), 25.0)
    top_adj = _to_float(settings.get("placement_top_pct", 0.0))
    rest_adj = _to_float(settings.get("placement_rest_pct", 0.0))
    prod_adj = _to_float(settings.get("placement_product_pct", 0.0))

    bid_close = _to_float(settings.get("bid_close", 25.0), 25.0)
    bid_loose = _to_float(settings.get("bid_loose", 20.0), 20.0)
    bid_sub = _to_float(settings.get("bid_substitutes", 25.0), 25.0)
    bid_comp = _to_float(settings.get("bid_complements", 20.0), 20.0)
    # 是否显式生成 4 组自动匹配 Product Targeting 行（关闭则所有匹配类型继承
    # 广告组默认竞价，与不带 Targeting 行的历史 V3 文件保持一致）
    include_targeting = bool(settings.get("include_targeting", True))
    include_placement = bool(settings.get("include_placement", True))

    portfolio_id = settings.get("portfolio_id", "") or ""

    # 开始日期：亚马逊模板常见写法为 YYYYMMDD 数值
    try:
        start_date: Any = int(today_str)
    except ValueError:
        start_date = today_str

    # 临时 ID 预规划（v10）：保证非纯数字 + 表内唯一，与父 SKU 解耦
    id_plan = _plan_temp_ids(products)

    for item in products:
        parent_sku = item["parent_sku"]
        prod_name = item.get("product_name", "商品") or "商品"
        budget = _to_float(
            item.get(
                "assigned_budget",
                item.get("custom_budget", item.get("suggested_budget", 100.0)),
            ),
            100.0,
        )
        children = item.get("children", [])
        if not children:
            continue

        # ⚠️ v10：不能直接用 parent_sku 当临时 ID（纯数字父 SKU 会被亚马逊
        #    当成真实活动 ID，报「身份证无效」并整表回滚）
        campaign_id, ad_group_id = id_plan[str(parent_sku or "")]
        campaign_name = f"{parent_sku}_{prod_name}_自动_{today_str}"
        ad_group_name = campaign_name

        # 1. Campaign
        rows.append(
            {
                "产品": "Sponsored Products",
                "实体层级": "Campaign",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组合编号": portfolio_id,
                "广告活动名称": campaign_name,
                "开始日期": start_date,
                "投放类型": TARGETING_TYPE_AUTO,
                "状态": "enabled",
                "每日预算": budget,
                "竞价方案": bidding_strategy,
            }
        )

        # 2 & 3. Bidding Adjustment - 搜索顶部 / 其余搜索页 / 商品页面
        #    百分比为 0 等于「不做加成」，是一行空操作，只会平白增加被亚马逊
        #    校验的行数；因此 0 直接跳过，需要加成时填非 0 即可。
        #    v2.10：三个广告位都可被该父体单独覆盖，未填则跟随顶部统一值。
        if include_placement:
            for placement, pct in (
                (PLACEMENT_TOP, _pick_num(item, "placement_top_pct", top_adj)),
                (
                    PLACEMENT_REST_OF_SEARCH,
                    _pick_num(item, "placement_rest_pct", rest_adj),
                ),
                (
                    PLACEMENT_PRODUCT_PAGE,
                    _pick_num(item, "placement_product_pct", prod_adj),
                ),
            ):
                if pct <= 0:
                    continue
                rows.append(
                    {
                        "产品": "Sponsored Products",
                        "实体层级": "Bidding Adjustment",
                        "操作": "Create",
                        "广告活动编号": campaign_id,
                        "竞价方案": bidding_strategy,
                        "广告位": placement,
                        "百分比": pct,
                    }
                )

        # 4. Ad Group
        rows.append(
            {
                "产品": "Sponsored Products",
                "实体层级": "Ad Group",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组编号": ad_group_id,
                "广告组名称": ad_group_name,
                "状态": "enabled",
                "广告组默认竞价": default_bid,
            }
        )

        # 5. Product Ad - 挂载该父体下所有子体
        for child in children:
            rows.append(
                {
                    "产品": "Sponsored Products",
                    "实体层级": "Product Ad",
                    "操作": "Create",
                    "广告活动编号": campaign_id,
                    "广告组编号": ad_group_id,
                    "SKU": child.get("msku", ""),
                    "ASIN": child.get("asin", ""),
                    "状态": "enabled",
                }
            )

        # 6. Product Targeting - 4 组自动投放（可选）
        #    ⚠️ 三个关键点（缺一即被整体拒绝）：
        #    1) 实体层级必须是 ``Product Targeting``（不是 ``Targeting``）；
        #    2) 表达式必须写在官方列 ``拓展商品投放编号`` 里，取值是亚马逊
        #       受控裸值 close-match/loose-match/substitutes/complements；
        #    3) ``关键词文本`` 与 ``匹配类型`` 必须留空（这是投放组，不是关键词）。
        if include_targeting:
            # v2.10：每个父体可单独覆盖 4 组竞价，未填则跟随顶部统一值
            item_bids = {
                "close-match": _pick_num(item, "bid_close", bid_close),
                "loose-match": _pick_num(item, "bid_loose", bid_loose),
                "substitutes": _pick_num(item, "bid_substitutes", bid_sub),
                "complements": _pick_num(item, "bid_complements", bid_comp),
            }
            for pred in AUTO_TARGETING:
                rows.append(
                    {
                        "产品": "Sponsored Products",
                        "实体层级": "Product Targeting",
                        "操作": "Create",
                        "广告活动编号": campaign_id,
                        "广告组编号": ad_group_id,
                        "状态": "enabled",
                        "竞价": item_bids[pred],
                        TARGETING_EXPR_COLUMN: pred,
                    }
                )

    output_df = pd.DataFrame(rows)
    for col in BULK_COLUMNS:
        if col not in output_df.columns:
            output_df[col] = None
    output_df = output_df[BULK_COLUMNS]

    _validate_output(output_df)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        output_df.to_excel(writer, sheet_name=SHEET_NAME, index=False)
    buffer.seek(0)
    return buffer


def _validate_output(df: "pd.DataFrame") -> None:
    """上传前自检：把亚马逊会拒绝的字段值挡在本地。

    覆盖五类高频上传失败：
    1. 表头与官方模板不一致（列名漂移，例如把 ``拓展商品投放编号`` 写成
       ``商品投放表达式``）——v9 事故的直接原因；
    2. 实体层级不在 ``VALID_ENTITIES`` 内——v8 事故的直接原因；
    3. 自动投放表达式缺失、写错或写成了 ``targeting_expression = "..."``；
    4. 广告位 / 投放类型 / 百分比用了非受控值；
    5. 临时 ID 为纯数字、Campaign 编号重复、子行引用了未定义的活动编号
       ——v10 事故的直接原因。
    """
    problems: List[str] = []

    # 1) 表头必须完整覆盖官方 31 列，且不得混入旧表头
    missing_cols = [c for c in OFFICIAL_COLUMNS if c not in df.columns]
    if missing_cols:
        problems.append(f"缺少官方模板列：{missing_cols}")
    legacy_cols = [c for c in ("商品投放表达式", "商品投放编号", "关键词") if c in df.columns]
    if legacy_cols:
        problems.append(f"存在已废弃的旧表头（应删除）：{legacy_cols}")

    if "实体层级" not in df.columns:
        problems.append("缺少「实体层级」列")
        raise ValueError(
            "生成的 Bulk 表格未通过亚马逊规范自检：\n  - " + "\n  - ".join(problems)
        )

    # 2) 实体层级合法
    entities = set(df["实体层级"].dropna().unique())
    bad_entities = sorted(entities - VALID_ENTITIES)
    if bad_entities:
        problems.append(f"非法实体层级：{bad_entities}")

    # 3) Product Targeting 行必须携带受控表达式
    if TARGETING_EXPR_COLUMN in df.columns:
        pt_mask = df["实体层级"] == "Product Targeting"
        expr = df.loc[pt_mask, TARGETING_EXPR_COLUMN]
        blank_rows = int(expr.isna().sum() + (expr.astype(str).str.strip() == "").sum())
        if blank_rows:
            problems.append(
                f"{blank_rows} 行 Product Targeting 的「{TARGETING_EXPR_COLUMN}」为空"
                "（亚马逊会报「以下列缺少值」）"
            )
        # 自动投放 = 4 组裸受控值；手动广告 = asin="B0XXXXXXXX" 商品投放，
        # 或 category="<类目节点ID>" 类目投放（v2.28）
        bad_expr = sorted({
            str(v).strip() for v in expr.dropna()
            if str(v).strip()
            and str(v).strip() not in AUTO_TARGETING
            and not MANUAL_ASIN_EXPR_RE.match(str(v).strip())
            and not MANUAL_CATEGORY_EXPR_RE.match(str(v).strip())
        })
        if bad_expr:
            problems.append(
                f"Product Targeting 的「{TARGETING_EXPR_COLUMN}」必须是裸受控值 "
                f"{AUTO_TARGETING}、手动 ASIN 表达式 asin=\"B0XXXXXXXX\" 或"
                "类目表达式 category=\"<类目ID>\"，发现：" + str(bad_expr)
            )
        # 投放行不得携带关键词字段
        if "关键词文本" in df.columns:
            kw_leak = int(
                df.loc[pt_mask, "关键词文本"].notna().sum()
                + df.loc[pt_mask, "匹配类型"].notna().sum()
            )
            if kw_leak:
                problems.append("Product Targeting 行的「关键词文本」「匹配类型」必须留空")

    # 4) 广告位 / 投放类型 / 百分比受控
    allowed_placements = {PLACEMENT_TOP, PLACEMENT_PRODUCT_PAGE, PLACEMENT_REST_OF_SEARCH}
    if "广告位" in df.columns:
        placements = df.loc[df["实体层级"] == "Bidding Adjustment", "广告位"].dropna()
        bad_placements = sorted({str(v) for v in placements if str(v) not in allowed_placements})
        if bad_placements:
            problems.append(f"非法广告位：{bad_placements}（应为 {sorted(allowed_placements)}）")

    if "百分比" in df.columns:
        pcts = df.loc[df["实体层级"] == "Bidding Adjustment", "百分比"].dropna()
        bad_pcts = sorted(
            {
                v
                for v in pcts
                if not (PERCENTAGE_MIN <= _to_float(v, -1) <= PERCENTAGE_MAX)
            }
        )
        if bad_pcts:
            problems.append(
                f"非法百分比：{bad_pcts}（应为 {PERCENTAGE_MIN}-{PERCENTAGE_MAX} 的数字）"
            )

    if "投放类型" in df.columns:
        ttypes = df.loc[df["实体层级"] == "Campaign", "投放类型"].dropna()
        bad_tt = sorted(
            {
                str(v)
                for v in ttypes
                if str(v) not in {TARGETING_TYPE_AUTO, TARGETING_TYPE_MANUAL}
            }
        )
        if bad_tt:
            problems.append(
                f"非法投放类型：{bad_tt}（应为 {TARGETING_TYPE_AUTO} 或 {TARGETING_TYPE_MANUAL}）"
            )

    # 5) 临时 ID：必须非纯数字、Campaign 编号唯一、引用完整（v10 事故回归）
    problems.extend(_check_temp_ids(df))

    if problems:
        raise ValueError("生成的 Bulk 表格未通过亚马逊规范自检：\n  - " + "\n  - ".join(problems))


def _check_temp_ids(df: "pd.DataFrame") -> List[str]:
    """校验 Create 操作的临时 ID 是否合规。

    亚马逊规则：``Create`` 的实体编号必须是**非数字文本**的临时 ID。
    纯数字会被当成已存在的真实实体 ID，报 ``身份证无效``，导致整表回滚。
    """
    problems: List[str] = []
    entity = df["实体层级"]  # 调用方已保证该列存在

    def _clean(series: "pd.Series") -> "pd.Series":
        return series.dropna().astype(str).str.strip()

    for column, label in (("广告活动编号", "广告活动"), ("广告组编号", "广告组")):
        if column not in df.columns:
            continue
        values = _clean(df[column])
        numeric = sorted({v for v in values if _NUMERIC_ONLY_RE.match(v)})
        if numeric:
            problems.append(
                f"「{column}」出现纯数字临时 ID {numeric[:5]}"
                "（Create 要求非数字文本，否则报「身份证无效」）"
            )

    if "广告活动编号" in df.columns:
        campaign_ids = _clean(df.loc[entity == "Campaign", "广告活动编号"])
        dup = sorted({v for v in campaign_ids if int((campaign_ids == v).sum()) > 1})
        if dup:
            problems.append(f"Campaign 行的「广告活动编号」重复：{dup[:5]}")

        # 引用完整性：子行引用的活动编号必须在本表内有对应的 Campaign 行
        defined = set(campaign_ids)
        referenced = set(_clean(df["广告活动编号"])) - {""}
        orphan = sorted(referenced - defined)
        if orphan:
            problems.append(f"引用了未定义的「广告活动编号」：{orphan[:5]}")

    if "广告组编号" in df.columns:
        ad_group_ids = _clean(df.loc[entity == "Ad Group", "广告组编号"])
        dup_ag = sorted({v for v in ad_group_ids if int((ad_group_ids == v).sum()) > 1})
        if dup_ag:
            problems.append(f"Ad Group 行的「广告组编号」重复：{dup_ag[:5]}")

    return problems


# ===========================================================================
# v2.0 手动关键词广告 Bulk 生成
# ===========================================================================
# 关键词匹配类型映射（Bulk 表受控值）
KEYWORD_MATCH_TYPES = {
    "exact": "精准匹配",
    "phrase": "词组匹配",
    "broad": "广泛匹配",
}

# Bulk 表「匹配类型」列的受控值（手动关键词行使用）
MATCH_TYPE_EXACT = "精准匹配"
MATCH_TYPE_PHRASE = "词组匹配"
MATCH_TYPE_BROAD = "广泛匹配"

ALLOWED_MATCH_TYPES_BULK = {MATCH_TYPE_EXACT, MATCH_TYPE_PHRASE, MATCH_TYPE_BROAD}


def generate_manual_keyword_bulk(
    campaigns: List[Dict[str, Any]],
    settings: Dict[str, Any],
) -> io.BytesIO:
    """生成手动关键词投放 SP 广告的 Bulk Excel。

    每个 campaign 生成一个手动投放活动，行结构：
        Campaign -> [Bidding Adjustment]
        -> Ad Group -> Product Ad(每个子体一行) -> Keyword / Product Targeting
    投放类型支持三种组合：纯关键词、纯 ASIN 商品投放、关键词 + ASIN 混合。
    「投放产生 ASIN」维度下 keywords 为空、只有 asins，会生成纯商品投放活动。

    Args:
        campaigns: 手动广告活动列表，每项格式::

            {
                "parent_sku": "ff061",
                "product_name": "陈列架",
                # 可选：自定义活动名，如「HL155 漏斗_手动_じょうご 広口_精准匹配」
                # 不传则沿用 f"{parent_sku}_{product_name}_手动_{日期}"
                "campaign_name": "HL155 漏斗_手动_じょうご 広口_精准匹配",
                "group_name": "",  # 可选，留空则与活动名一致
                "children": [{"msku": "...", "asin": "..."}],
                "keywords": [
                    {"keyword_text": "dog cage", "match_type": "exact", "bid": 15.0},
                    ...
                ],
                # 可选：手动 ASIN 商品投放，逐条生成 Product Targeting 行
                # 表达式固定为 asin="B0XXXXXXXX"，与 Keyword 行可共存于同一广告组
                "asins": ["B0FP582VLF"],
                "asin_bid": 25.0,  # 可选，留空用 default_bid
                "daily_budget": 100.0,
                "default_bid": 25.0,
            }

        支持多个 campaign 共用同一个 parent_sku（每词独立活动），
        每个活动会分配独立的临时编号。

        settings: 全局配置（bidding_strategy, portfolio_id, start_date 等）。
    """
    rows: List[Dict[str, Any]] = []
    today_str = datetime.datetime.now().strftime("%Y%m%d")

    bidding_strategy = settings.get("bidding_strategy", "Dynamic bids - down only")
    portfolio_id = settings.get("portfolio_id", "") or ""
    top_adj = _to_float(settings.get("placement_top_pct", 0.0))

    try:
        start_date: Any = int(today_str)
    except ValueError:
        start_date = today_str

    # 临时 ID 预规划。
    # 注意：这里不能用 _plan_temp_ids()——它以 parent_sku 为键去重，
    # 而手动拓词支持「同一个父体、每个搜索词一个独立活动」，
    # 用它会让多个活动共用一个编号，导致亚马逊把它们合并成一个活动。
    id_plan: List[Tuple[str, str]] = []
    used_ids: set = set()
    for seq, item in enumerate(campaigns, 1):
        base = _temp_id(item.get("parent_sku", ""), seq)
        campaign_id = base
        n = 1
        while campaign_id in used_ids:
            n += 1
            campaign_id = f"{base}_{n}"
        used_ids.add(campaign_id)
        id_plan.append((campaign_id, f"{campaign_id}_ag"))

    # 活动名去重（Amazon 不允许同一账号下重名活动）
    used_names: Dict[str, int] = {}

    for idx, item in enumerate(campaigns):
        parent_sku = item.get("parent_sku", "")
        prod_name = item.get("product_name", "商品") or "商品"
        budget = _to_float(
            item.get("daily_budget", item.get("assigned_budget", 100.0)), 100.0
        )
        children = item.get("children", [])
        keywords = [
            kw for kw in (item.get("keywords") or [])
            if str(kw.get("keyword_text", "") or "").strip()
        ]
        # 手动 ASIN 商品投放：先过滤出合法 ASIN 并去重（保持原顺序）。
        # 「投放产生 ASIN」维度下没有关键词、只有 asins，此时同样要生成活动，
        # 不能因为 not keywords 就整条跳过，否则导出的是一张空表。
        valid_asins = list(dict.fromkeys(
            a for a in (str(x or "").strip().upper()
                        for x in (item.get("asins") or []))
            if _ASIN_CODE_RE.match(a)
        ))
        # 手动类目投放（v2.28）：每条类目生成一行 Product Targeting，
        # 表达式 category="<类目节点ID>"，竞价优先取该类目自己的 bid。
        valid_categories: List[Dict[str, Any]] = []
        _seen_cat: set = set()
        for cat in item.get("categories") or []:
            if isinstance(cat, dict):
                cid = str(cat.get("category_id") or cat.get("categoryId") or cat.get("id") or "").strip()
                cbid = cat.get("bid")
            else:
                cid = str(cat or "").strip()
                cbid = None
            if not cid or not cid.isdigit() or cid in _seen_cat:
                continue
            _seen_cat.add(cid)
            valid_categories.append({"category_id": cid, "bid": cbid})
        if not children:
            continue
        if not keywords and not valid_asins and not valid_categories:
            continue

        campaign_id, ad_group_id = id_plan[idx]
        # 前端可自定义活动名（如「来源活动_手动_搜索词_匹配类型」）；
        # 未传时保持 v2.0 原有兜底，行为不变。
        campaign_name = str(item.get("campaign_name") or "").strip() or \
            f"{parent_sku}_{prod_name}_手动_{today_str}"
        used_names[campaign_name] = used_names.get(campaign_name, 0) + 1
        if used_names[campaign_name] > 1:
            campaign_name = f"{campaign_name}_{used_names[campaign_name]}"
        ad_group_name = str(item.get("group_name") or "").strip() or campaign_name
        default_bid = _to_float(item.get("default_bid", 25.0), 25.0)

        # 1. Campaign（手动投放）
        rows.append({
            "产品": "Sponsored Products",
            "实体层级": "Campaign",
            "操作": "Create",
            "广告活动编号": campaign_id,
            "广告组合编号": portfolio_id,
            "广告活动名称": campaign_name,
            "开始日期": start_date,
            "投放类型": TARGETING_TYPE_MANUAL,
            "状态": "enabled",
            "每日预算": budget,
            "竞价方案": bidding_strategy,
        })

        # 2. Bidding Adjustment - 搜索顶部
        if top_adj > 0:
            rows.append({
                "产品": "Sponsored Products",
                "实体层级": "Bidding Adjustment",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "竞价方案": bidding_strategy,
                "广告位": PLACEMENT_TOP,
                "百分比": top_adj,
            })

        # 3. Ad Group
        rows.append({
            "产品": "Sponsored Products",
            "实体层级": "Ad Group",
            "操作": "Create",
            "广告活动编号": campaign_id,
            "广告组编号": ad_group_id,
            "广告组名称": ad_group_name,
            "状态": "enabled",
            "广告组默认竞价": default_bid,
        })

        # 4. Product Ad
        for child in children:
            rows.append({
                "产品": "Sponsored Products",
                "实体层级": "Product Ad",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组编号": ad_group_id,
                "SKU": child.get("msku", ""),
                "ASIN": child.get("asin", ""),
                "状态": "enabled",
            })

        # 5. Keyword 行（每个关键词一行）
        for kw in keywords:
            kw_text = str(kw.get("keyword_text", "") or "").strip()
            if not kw_text:
                continue
            match_type_raw = str(kw.get("match_type", "exact")).lower().strip()
            match_type_bulk = KEYWORD_MATCH_TYPES.get(match_type_raw, MATCH_TYPE_EXACT)
            kw_bid = _to_float(kw.get("bid", default_bid), default_bid)

            rows.append({
                "产品": "Sponsored Products",
                "实体层级": "Keyword",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组编号": ad_group_id,
                "状态": "enabled",
                "竞价": kw_bid,
                "关键词文本": kw_text,
                "匹配类型": match_type_bulk,
            })

        # 6. Product Targeting 行（手动 ASIN 商品投放）
        #    亚马逊 Bulk 允许同一广告组里同时存在 Keyword 与 Product Targeting 行。
        #    表达式必须写成官方受控格式 asin="B0XXXXXXXX"（见 21.2.2 实测）。
        asin_bid = _to_float(item.get("asin_bid", default_bid), default_bid)
        for asin in valid_asins:
            rows.append({
                "产品": "Sponsored Products",
                "实体层级": "Product Targeting",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组编号": ad_group_id,
                "状态": "enabled",
                "竞价": asin_bid,
                TARGETING_EXPR_COLUMN: f'asin="{asin}"',
                "ASIN": asin,  # 辅助列，仅供人工复核
            })

        # 7. Product Targeting 行（手动类目投放，v2.28）
        #    亚马逊 Bulk 的类目投放表达式为 category="<类目节点ID>"；
        #    1 条类目对应 1 个独立活动时，每个活动只会有一行。
        for cat in valid_categories:
            cat_bid = _to_float(cat.get("bid", default_bid), default_bid)
            rows.append({
                "产品": "Sponsored Products",
                "实体层级": "Product Targeting",
                "操作": "Create",
                "广告活动编号": campaign_id,
                "广告组编号": ad_group_id,
                "状态": "enabled",
                "竞价": cat_bid,
                TARGETING_EXPR_COLUMN: f'category="{cat["category_id"]}"',
            })

    output_df = pd.DataFrame(rows)
    for col in BULK_COLUMNS:
        if col not in output_df.columns:
            output_df[col] = None
    output_df = output_df[BULK_COLUMNS]

    _validate_output(output_df)

    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        output_df.to_excel(writer, sheet_name=SHEET_NAME, index=False)
    buffer.seek(0)
    return buffer
