# -*- coding: utf-8 -*-
"""每周预筛队列（只读，不改广告）+ 西柚 MCP 候选补全。

SOP v2.1 的本地预筛：从本地数据里跑出「每周待人工审批」的清单。

1. 失血搜索词      —— 窗口内 0 单且花费 ≥ min(0.8×单件毛利, 1500 日元)；或单次出单但 ACOS 爆表
                      （ACOS > 目标×1.2 且花费 ≥ min(2×单件毛利, 3000 日元)）
2. 预算受限赢家    —— 已开启活动，ACOS ≤ 目标且日预算消耗 ≥ 80%（附近 30 天滚动 TACOS / 自然占比）
3. 死活动          —— 近 30 天 0 曝光且活动创建满 30 天；或 14 天 0 单且花费 ≥ min(2×单件毛利, 3000 日元)
                      （创建满 7 天未满 30 天的 0 曝光活动单独归入「冷启动观察」）
4. 新出单词待收割  —— 近 30 天出单 ≥ 2 次且 ACOS ≤ 目标×1.2（且无同词 Exact）；
                      仅出 1 单的单独归入「1 单潜力池」
5. TACOS 观察      —— 近 30 天滚动 ACOS 超标但 TACOS 达标（别误杀）；低 ACOS 但自然销售占比高（别乱加预算）
6. 父体级失血兜底  —— 14 天 0 单且活动报表花费 ≥ min(0.3×单件毛利, 2500 日元)
7. 店铺级熔断告警  —— 14 天 0 单且花费 ≥ 5000；或整店 ACOS > 100% 且花费 ≥ 15000
8. 重复复制活动清理 —— 同一父体下多条 enabled 的同名复制活动，保留 1 条主力，其余建议暂停

口径（v3 修订）
----------------
- 窗口：D-16 ~ D-3（默认 14 天，剔除最近 3 天归因期），按本地搜索词报表最新日期截断；
- 税：日本站总销售额含 10% 消费税、广告销售额不含税。统一折算税抜：
  ``sales_ex = sales / 1.1``，``profit_ex = profit - (sales - sales_ex)``，
  ``TACOS = ad_cost / sales_ex``，自然占比 = ``1 - ad_sales / sales_ex``；
  若 ``ad_sales > sales_ex×1.01``（跨 SKU 归因）则自然占比置空、不参与 TACOS 观察；
- 花费：父体级 / 活动级花费统一取【赛狐活动报表】（campaign/getAllCampaignData，enabled SP）；
  搜索词报表只用于词级明细行，两表口径差异在 warnings 与页面注明；
- TACOS：取近 30 天产品报表（productAnalyze 父 ASIN 维度）按日聚合，不再用 180/358 天总览缓存；
  缺少近 30 天报表时 TACOS 仅展示、不参与任何拦截判定；
- 毛利：来自产品总览缓存（税抜），实测赛狐利润未扣采购成本与 FBM 泡重运费，
  毛利率 > 65% 标 ``margin_suspect``；无缓存按 售价×默认毛利率 估算并标 ``estimated``；
- 0 曝光：必须校验活动真实创建日期（报表 createTime / startDate / 名称日期）满 30 天才判死；
- 优先级：活动级暂停 > 词级否词；已进入死活动待暂停的活动，其搜索词折叠到 folded_bleeding；
- 本模块本地部分只读：只做 SELECT 与读本地缓存文件，不写库、不调广告接口、不改任何广告；
  西柚补全（``enrich_with_xiyou``）由后端按需调用并把缓存落到 ``xiyou_cache`` / ``xiyou_usage``。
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
from core import translator as _tr

# ---- 默认阈值（与 SOP v2.1 第 05 节速查卡一致） ----
DEFAULT_DAYS = 14
DEFAULT_ATTRIBUTION_DAYS = 3
DEFAULT_MARGIN = 0.25
DEFAULT_TARGET_ACOS = 0.25

TAX_RATE = 0.10                  # 日本站消费税（总销售额含税、广告销售额不含税）
SPEND_RATIO_LINE = 0.8           # 相关词 0 单：花费 ≥ 0.8 倍毛利 → 进入降价/否词评估
SPEND_CAP_YEN = 1500.0           # 高客单绝对金额封顶：min(0.8×毛利, 1500 日元)
PROTECT_ORDERS = 2               # 出单 ≥ 2 次 → 保护
PROTECT_ACOS_MULT = 1.2          # 或 单次出单且 ACOS ≤ 目标×1.2 → 保护
BAD_SINGLE_MULT = 2.0            # 单次出单但 ACOS 爆表：花费 ≥ min(2×毛利, 3000) → 不保护
BAD_SINGLE_CAP_YEN = 3000.0
DEAD_SPEND_MULT = 2.0            # 14 天 0 单且花费 ≥ min(2×毛利, 3000) → 暂停候选
DEAD_SPEND_CAP_YEN = 3000.0
PARENT_BLEED_MULT = 0.3          # 父体级失血兜底：0 单且花费 ≥ min(0.3×毛利, 2500)
PARENT_BLEED_CAP_YEN = 2500.0
STORE_ZERO_ORDER_CAP_YEN = 5000.0   # 店铺级熔断：14 天 0 单且花费 ≥ 5000
STORE_HIGH_ACOS = 1.0               # 整店 ACOS > 100%
STORE_HIGH_ACOS_CAP_YEN = 15000.0   # 且花费 ≥ 15000
BUDGET_UTIL_LINE = 0.8           # 日预算消耗 ≥ 80% 且 ACOS 达标 → 预算受限赢家
DEAD_NO_EXPOSURE_DAYS = 30       # 创建满 30 天且 30 天 0 曝光 → 暂停候选
COLD_START_MIN_DAYS = 7          # 创建满 7 天未满 30 天且 0 曝光 → 冷启动观察
HARVEST_MIN_ORDERS = 2           # 近 30 天出单 ≥ 2 次才进「待收割新词」
HARVEST_WINDOW_DAYS = 30
TACOS_WINDOW_DAYS = 30
HIGH_MARGIN_LINE = 0.65          # 毛利率 > 65% 视为异常高（未扣采购成本/泡重运费）
TACOS_BAD_MULT = 1.3             # ACOS / TACOS 超过目标 1.3 倍视为超标
TACOS_PROTECT_NATURAL = 0.4      # 自然销售占比 ≥ 40% 才认为自然单在托底
HARVEST_NATURAL = 0.7            # 自然销售占比 ≥ 70% 视为收割型

# 日本站常见竞品品牌词（片假名/英文别名 → 品牌）；命中即视为竞品品牌词
BRAND_LEXICON: Dict[str, str] = {
    "ベッセル": "VESSEL", "ヴェッセル": "VESSEL", "vessel": "VESSEL",
    "トラスコ": "TRUSCO", "trusco": "TRUSCO",
    "アイリスオーヤマ": "IRIS OHYAMA", "アイリス": "IRIS OHYAMA",
    "パナソニック": "Panasonic", "panasonic": "Panasonic",
    "リンナイ": "Rinnai", "タカラスタンダード": "Takara Standard", "クリナップ": "Cleanup",
    "パール金属": "Pearl Metal", "和平フレイズ": "Wahei Freiz",
    "サーモス": "Thermos", "象印": "Zojirushi", "タイガー魔法瓶": "Tiger",
    "ダイソン": "Dyson", "ニトリ": "Nitori", "無印良品": "MUJI",
    "日立": "Hitachi", "東芝": "Toshiba", "シャープ": "Sharp", "三菱": "Mitsubishi",
    "ダイキン": "Daikin", "マキタ": "Makita", "ハイコーキ": "HiKOKI", "ボッシュ": "Bosch",
    "シンワ": "Shinwa", "タジマ": "Tajima", "ミドリ安全": "Midori",
    "オーエスジー": "OSG", "アストロ": "Astro", "エスコ": "Esco",
}

_HARVEST_MATCH_TYPES = {
    "close_match", "loose_match", "substitutes", "complements",
    "broad", "phrase", "theme", "auto", "",
}
_NON_HARVEST_MATCH_TYPES = {"exact", "category", "asinsameas", "asinexpandedfrom"}

_DETAIL_FILE_RE = re.compile(
    r"^board_campaign_details_(\d+)_(\d{4}-\d{2}-\d{2})_(\d{4}-\d{2}-\d{2})\.json$"
)
_NAME_DATE_RE = re.compile(r"(20\d{2})[-_]?(\d{2})[-_]?(\d{2})")
_COPY_SUFFIX_RE = re.compile(r"[\s\-_]*复制\s*[\d/、,，\s]*\d\s*$")
_REOPEN_SUFFIX_RE = re.compile(r"[\s\-_]*重开\s*\d+\s*$")
_BRACKET_SUFFIX_RE = re.compile(r"[\s\-_]*[（(]\s*\d+\s*[)）]\s*$")
_KEYWORD_IN_NAME_RE = re.compile(r"手动[_\-](.+?)(?:_(?:精准匹配|词组匹配|宽泛匹配|手動)|$)")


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


def _tax_exclusive(sales: Any, profit: Any = None) -> Tuple[float, Optional[float]]:
    """含税销售额 → 税抜销售额；含税利润 → 税抜利润（扣掉多计的消费税）。"""
    s = _num(sales)
    s_ex = s / (1.0 + TAX_RATE) if s > 0 else 0.0
    if profit is None:
        return s_ex, None
    return s_ex, _num(profit) - (s - s_ex)


def _natural_share(ad_sales: Any, sales_ex: float) -> Tuple[Optional[float], bool]:
    """自然销售占比 = 1 - 广告销售额/税抜总销售额；跨 SKU 归因（广告额 > 总销售额）返回 (None, True)。"""
    if sales_ex <= 0:
        return None, False
    a = _num(ad_sales)
    if a > sales_ex * 1.01:
        return None, True
    return _clamp(1.0 - a / sales_ex, 0.0, 1.0), False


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
def _load_parent_lookup(conn: Any) -> Tuple[Dict[str, Dict[Tuple[str, str], str]], Dict[Tuple[str, str], float]]:
    """``(shop_id, sku/msku) -> 父 SKU``、``(shop_id, asin) -> 父 SKU`` 与售价表。"""
    sku_map: Dict[Tuple[str, str], str] = {}
    asin_map: Dict[Tuple[str, str], str] = {}
    prices: Dict[Tuple[str, str], float] = {}
    try:
        rows = conn.execute(
            "SELECT shop_id, parent_sku, msku, sku, asin, price FROM products"
        ).fetchall()
    except Exception:  # noqa: BLE001
        return {"sku": {}, "asin": {}}, {}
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


def _shop_parents(conn: Any) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = defaultdict(list)
    try:
        for r in conn.execute("SELECT DISTINCT shop_id, parent_sku FROM products"):
            d = dict(r) if hasattr(r, "keys") else {}
            sid = str(d.get("shop_id") or "")
            parent = str(d.get("parent_sku") or "").strip()
            if sid and parent and parent not in out[sid]:
                out[sid].append(parent)
    except Exception:  # noqa: BLE001
        pass
    return dict(out)


def _load_board_metrics(
    conn: Any,
    shop_ids: Optional[Iterable[str]] = None,
    margin: float = DEFAULT_MARGIN,
) -> Tuple[Dict[Tuple[str, str], Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """从 ``product_board_cache`` 读最近一份「有指标」的缓存，按税抜口径算单件毛利 / 目标 ACOS。

    返回 ``(parent_fin, board_meta)``：
    - parent_fin[(shop_id, parent_sku)] = {unit_profit, estimated, profit_rate, margin_suspect,
      target_acos, sales, sales_ex, profit_ex, ad_cost, ad_sales, qty, ...}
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
            sales_ex, profit_ex = _tax_exclusive(sales, profit)
            unit_profit = None
            estimated = True
            if qty > 0 and profit_ex is not None:
                up = profit_ex / qty
                if up > 0:
                    unit_profit = up
                    estimated = False
            profit_rate = None
            if sales_ex > 0 and profit_ex is not None:
                profit_rate = profit_ex / sales_ex
            margin_suspect = bool(profit_rate is not None and profit_rate > HIGH_MARGIN_LINE)
            target_acos = None
            if profit_rate is not None and profit_rate > 0:
                target_acos = _clamp(profit_rate * 0.65, 0.08, 0.5)
            natural_share, cross_sku = _natural_share(ad_sales, sales_ex)
            acos = (ad_cost / ad_sales) if ad_sales > 0 else None
            parent_fin[(shop_id, str(parent))] = {
                "unit_profit": unit_profit,
                "estimated": estimated,
                "profit_rate": profit_rate,
                "margin_suspect": margin_suspect,
                "target_acos": target_acos,
                "natural_share": natural_share,
                "cross_sku": cross_sku,
                "acos": acos,
                "ad_cost": ad_cost,
                "ad_sales": ad_sales,
                "sales": sales,
                "sales_ex": sales_ex,
                "profit_ex": profit_ex,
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
                    "created_at": "",
                    "start_date": "",
                    "period_start": start,
                    "period_end": end,
                    "period_days": period_days,
                    "generated_at": info["generated_at"],
                    "source": "details_cache",
                }
    return campaigns, meta


def _coverage_shared_ids(shop_id: str, cache_dir: Optional[str] = None) -> set:
    """从 ``ad_coverage_<shop>.json`` 读共享活动 ID（多父体共用的活动）。"""
    cache_dir = cache_dir or os.path.join(paths.DATA_DIR, "cache")
    out: set = set()
    path = os.path.join(cache_dir, f"ad_coverage_{shop_id}.json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:  # noqa: BLE001
        return out
    for info in (data.get("coverage") or {}).values():
        if not isinstance(info, dict):
            continue
        for cid in info.get("shared_campaign_ids") or []:
            out.add(str(cid))
    return out


# ---- 活动报表（父体/活动级花费唯一来源） ----
def _normalize_report_row(shop_id: str, row: Dict[str, Any], start: str, end: str) -> Dict[str, Any]:
    cid = str(row.get("campaignId") or row.get("id") or "")
    created = str(row.get("createTime") or row.get("creationDate") or row.get("siteCreationDate") or "").strip()
    if not created or created == "-":
        created = str(row.get("startDate") or "").strip()
    return {
        "campaign_id": cid,
        "shop_id": str(shop_id),
        "parent_sku": "",
        "name": str(row.get("name") or row.get("campaignName") or ""),
        "state": str(row.get("state") or "").strip().lower(),
        "targeting_type": str(row.get("campaignTargetingType") or row.get("targetingType") or "").strip().lower(),
        "type": str(row.get("type") or "sp").strip().lower(),
        "daily_budget": _num(row.get("dailyBudget")),
        "impressions": _int(row.get("impressions")),
        "clicks": _int(row.get("clicks")),
        "ad_cost": _num(row.get("adCost")),
        "ad_orders": _int(row.get("adOrderNum")),
        "ad_sales": _num(row.get("adSale") if row.get("adSale") is not None else row.get("adSales")),
        "created_at": created,
        "start_date": str(row.get("startDate") or "").strip()[:10],
        "shared": False,
        "parent_count": 1,
        "period_start": start,
        "period_end": end,
        "source": "campaign_report",
    }


def _default_report_loader(shop_id: str, start: str, end: str) -> List[Dict[str, Any]]:
    from core import sellfox_client as sf

    conn = db.get_conn()
    try:
        r = conn.execute("SELECT account_id FROM shops WHERE shop_id = ?", (str(shop_id),)).fetchone()
        account_id = str((dict(r) if r is not None else {}).get("account_id") or "")
    except Exception:  # noqa: BLE001
        account_id = ""
    if not sf.has_valid_cookies():
        raise RuntimeError("赛狐 Cookie 无效，无法拉取活动报表")
    ctx = sf.use_account(account_id) if account_id else _nullcontext()
    with ctx:
        rows = sf.fetch_all_campaigns(str(shop_id), start, end, status_list=["enabled"])
    out: List[Dict[str, Any]] = []
    for r in rows:
        typ = str(r.get("type") or "sp").strip().lower()
        if typ and typ != "sp":
            continue
        if str(r.get("state") or "").strip().lower() != "enabled":
            continue
        out.append(_normalize_report_row(shop_id, r, start, end))
    return out


class _nullcontext:
    def __enter__(self):
        return None

    def __exit__(self, *exc):
        return False


def _parent_from_name(name: str, parents_lower: Dict[str, str], parents_sorted: List[str]) -> str:
    low = str(name or "").lower()
    if not low:
        return ""
    for p in parents_sorted:
        if p.lower() in low:
            return parents_lower[p.lower()]
    return ""


def _load_campaign_report(
    conn: Any,
    shop_ids: Iterable[str],
    start: str,
    end: str,
    cache_dir: Optional[str] = None,
    refresh: bool = False,
    loader: Any = None,
    details_campaigns: Optional[Dict[str, Dict[str, Any]]] = None,
    ttl_hours: float = 6.0,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, Dict[str, Any]]]:
    """拉取（或读缓存）各店 enabled SP 活动报表，补齐父体 / 共享标记。

    返回 ``(campaigns{cid: camp}, meta{shop_id: {...}})``。
    """
    cache_dir = cache_dir or os.path.join(paths.DATA_DIR, "cache")
    loader = loader or _default_report_loader
    details_campaigns = details_campaigns or {}
    now = datetime.datetime.now()
    campaigns: Dict[str, Dict[str, Any]] = {}
    meta: Dict[str, Dict[str, Any]] = {}

    for shop_id in shop_ids:
        shop_id = str(shop_id)
        path = os.path.join(cache_dir, f"wq_campaign_report_{shop_id}_{start}_{end}.json")
        rows: Optional[List[Dict[str, Any]]] = None
        info: Dict[str, Any] = {
            "ok": False, "error": "", "generated_at": "", "count": 0,
            "cached": False, "fallback": False, "source": "campaign_report",
        }
        if not refresh:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cached = json.load(fh)
                gen = _parse_iso_dt(cached.get("generated_at"))
                if gen is not None and (now - gen).total_seconds() <= ttl_hours * 3600:
                    rows = cached.get("rows") or []
                    info.update({
                        "ok": True, "generated_at": str(cached.get("generated_at") or ""),
                        "count": len(rows), "cached": True,
                    })
            except Exception:  # noqa: BLE001
                rows = None
        if rows is None:
            try:
                rows = loader(shop_id, start, end)
                gen_iso = datetime.datetime.now().isoformat(timespec="seconds")
                info.update({"ok": True, "generated_at": gen_iso, "count": len(rows)})
                try:
                    os.makedirs(cache_dir, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump({"generated_at": gen_iso, "start": start, "end": end,
                                   "shop_id": shop_id, "rows": rows}, fh, ensure_ascii=False)
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                info["error"] = str(exc)
                # 退回活动明细缓存（周期不同，仅降级使用）
                fallback = [
                    dict(c, source="details_cache")
                    for c in details_campaigns.values()
                    if str(c.get("shop_id")) == shop_id
                ]
                rows = fallback
                info.update({
                    "ok": False, "fallback": True, "source": "details_cache",
                    "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
                    "count": len(rows),
                })

        shared_ids = _coverage_shared_ids(shop_id, cache_dir)
        for row in rows:
            cid = str(row.get("campaign_id") or "")
            if not cid:
                continue
            c = dict(row)
            det = details_campaigns.get(cid) or {}
            if not c.get("parent_sku") and det.get("parent_sku"):
                c["parent_sku"] = det["parent_sku"]
            if det.get("shared"):
                c["shared"] = True
            if cid in shared_ids:
                c["shared"] = True
            if c.get("source") == "campaign_report":
                c.setdefault("type_label", "")
                c.setdefault("generated_at", info["generated_at"])
                c.setdefault("period_days", max(1, (_parse_date(end) - _parse_date(start)).days + 1)
                             if _parse_date(start) and _parse_date(end) else 0)
            campaigns[cid] = c
        meta[shop_id] = info

    # 名称兜底归属父体
    parents_by_shop = _shop_parents(conn)
    for sid, plist in parents_by_shop.items():
        pl = sorted(plist, key=len, reverse=True)
        lower = {p.lower(): p for p in plist}
        for c in campaigns.values():
            if c.get("shop_id") == sid and not c.get("parent_sku"):
                p = _parent_from_name(c.get("name") or "", lower, pl)
                if p:
                    c["parent_sku"] = p
    return campaigns, meta


def _parse_iso_dt(value: Any) -> Optional[datetime.datetime]:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        return datetime.datetime.fromisoformat(text)
    except ValueError:
        return None


# ---- 近 30 天产品报表（滚动 TACOS） ----
def _default_metrics_loader(shop_id: str, start: str, end: str) -> Dict[str, Dict[str, Any]]:
    from core import sellfox_client as sf
    from core import product_sales as ps

    conn = db.get_conn()
    try:
        r = conn.execute("SELECT account_id FROM shops WHERE shop_id = ?", (str(shop_id),)).fetchone()
        account_id = str((dict(r) if r is not None else {}).get("account_id") or "")
    except Exception:  # noqa: BLE001
        account_id = ""
    if not sf.has_valid_cookies():
        raise RuntimeError("赛狐 Cookie 无效，无法拉取产品报表")
    ctx = sf.use_account(account_id) if account_id else _nullcontext()
    with ctx:
        rows = ps.fetch_parent_rows(str(shop_id), start, end)
    return ps.build_metrics(rows, db.get_parent_asin_map(str(shop_id)))


def _rolling_derived(raw: Dict[str, Any]) -> Dict[str, Any]:
    sales = _num(raw.get("sales"))
    ad_cost = _num(raw.get("ad_cost"))
    ad_sales = _num(raw.get("ad_sales"))
    profit_raw = raw.get("profit")
    qty = _int(raw.get("qty"))
    sales_ex, profit_ex = _tax_exclusive(sales, profit_raw)
    tacos = (ad_cost / sales_ex) if sales_ex > 0 else None
    acos = (ad_cost / ad_sales) if ad_sales > 0 else None
    natural_share, cross_sku = _natural_share(ad_sales, sales_ex)
    unit_profit = None
    if qty > 0 and profit_ex is not None and profit_ex > 0:
        unit_profit = profit_ex / qty
    return {
        "sales": _r2(sales),
        "sales_ex": _r2(sales_ex),
        "ad_cost": _r2(ad_cost),
        "ad_sales": _r2(ad_sales),
        "orders": _int(raw.get("orders")),
        "qty": qty,
        "profit_ex": _r2(profit_ex) if profit_ex is not None else None,
        "tacos": _r4(tacos) if tacos is not None else None,
        "acos": _r4(acos) if acos is not None else None,
        "natural_share": _r4(natural_share) if natural_share is not None else None,
        "cross_sku": cross_sku,
        "unit_profit": _r2(unit_profit) if unit_profit else None,
    }


def _load_rolling_metrics(
    shop_ids: Iterable[str],
    start: str,
    end: str,
    cache_dir: Optional[str] = None,
    refresh: bool = False,
    loader: Any = None,
    ttl_hours: float = 6.0,
) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Dict[str, Any]]]:
    """近 30 天产品报表（父 SKU 维度）→ ``{shop: {parent: 原始指标}}``，带本地缓存。"""
    cache_dir = cache_dir or os.path.join(paths.DATA_DIR, "cache")
    loader = loader or _default_metrics_loader
    now = datetime.datetime.now()
    metrics: Dict[str, Dict[str, Dict[str, Any]]] = {}
    meta: Dict[str, Dict[str, Any]] = {}
    for shop_id in shop_ids:
        shop_id = str(shop_id)
        path = os.path.join(cache_dir, f"wq_product_metrics_{shop_id}_{start}_{end}.json")
        data: Optional[Dict[str, Any]] = None
        info: Dict[str, Any] = {"ok": False, "error": "", "cached": False, "count": 0, "generated_at": ""}
        if not refresh:
            try:
                with open(path, "r", encoding="utf-8") as fh:
                    cached = json.load(fh)
                gen = _parse_iso_dt(cached.get("generated_at"))
                if gen is not None and (now - gen).total_seconds() <= ttl_hours * 3600:
                    data = cached.get("metrics") or {}
                    info.update({"ok": True, "cached": True, "count": len(data),
                                 "generated_at": str(cached.get("generated_at") or "")})
            except Exception:  # noqa: BLE001
                data = None
        if data is None:
            try:
                data = loader(shop_id, start, end) or {}
                gen_iso = datetime.datetime.now().isoformat(timespec="seconds")
                info.update({"ok": True, "count": len(data), "generated_at": gen_iso})
                try:
                    os.makedirs(cache_dir, exist_ok=True)
                    with open(path, "w", encoding="utf-8") as fh:
                        json.dump({"generated_at": gen_iso, "start": start, "end": end,
                                   "shop_id": shop_id, "metrics": data}, fh, ensure_ascii=False)
                except Exception:  # noqa: BLE001
                    pass
            except Exception as exc:  # noqa: BLE001
                info["error"] = str(exc)
                data = {}
        metrics[shop_id] = data
        meta[shop_id] = info
    return metrics, meta


# ---------------------------------------------------------------------------
# 搜索词聚合
# ---------------------------------------------------------------------------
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


def _term_summary(groups: Iterable[Dict[str, Any]]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """把 (shop, term, campaign) 分组汇总到 (shop, term) 维度。"""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for g in groups:
        key = (g["shop_id"], g["search_term"].lower())
        x = out.get(key)
        if x is None:
            x = {
                "shop_id": g["shop_id"],
                "shop_name": g["shop_name"],
                "search_term": g["search_term"],
                "impressions": 0,
                "clicks": 0,
                "ad_cost": 0.0,
                "ad_orders": 0,
                "ad_sales": 0.0,
                "campaigns": [],
                "campaign_names": [],
                "parents": set(),
                "match_types": set(),
                "exact": False,
                "harvestable": False,
            }
            out[key] = x
        x["impressions"] += g["impressions"]
        x["clicks"] += g["clicks"]
        x["ad_cost"] += g["ad_cost"]
        x["ad_orders"] += g["ad_orders"]
        x["ad_sales"] += g["ad_sales"]
        if g["campaign_id"] and g["campaign_id"] not in x["campaigns"]:
            x["campaigns"].append(g["campaign_id"])
            x["campaign_names"].append(g["campaign_name"])
        if g.get("parent_sku"):
            x["parents"].add(g["parent_sku"])
        mt = g.get("match_type") or ""
        if mt:
            x["match_types"].add(mt)
        if mt == "exact":
            x["exact"] = True
        if mt in _HARVEST_MATCH_TYPES:
            x["harvestable"] = True
    return out


# ---------------------------------------------------------------------------
# 活动名工具
# ---------------------------------------------------------------------------
def _campaign_keyword(name: Any) -> str:
    """从手动活动名抽关键词（``父SKU-产品名_手动_关键词_精准匹配``）；自动/ASIN 投放返回空。"""
    text = str(name or "")
    if not text:
        return ""
    low = text.lower()
    if "asin投放" in low or "商品投放" in text or "自动" in text:
        return ""
    m = _KEYWORD_IN_NAME_RE.search(text)
    if not m:
        return ""
    return m.group(1).strip()


def _norm_dup_name(name: Any) -> str:
    """去重归一化：剥掉 ``-复制4`` / `` 复制 3/4/5`` / ``-重开1`` / 尾部 ``(1)``。"""
    text = str(name or "").strip()
    prev = None
    while text and text != prev:
        prev = text
        text = _COPY_SUFFIX_RE.sub("", text)
        text = _REOPEN_SUFFIX_RE.sub("", text)
        text = _BRACKET_SUFFIX_RE.sub("", text)
        text = text.strip(" -_")
    return text.lower()


def _parse_created(camp: Dict[str, Any], today: datetime.date) -> Tuple[Optional[datetime.date], str]:
    """活动真实创建日期：报表 createTime → startDate → 名称日期。"""
    for key in ("created_at", "start_date"):
        d = _parse_date(camp.get(key))
        if d and d <= today + datetime.timedelta(days=1):
            return d, key
    d = _name_date(camp.get("name"))
    if d:
        return d, "name"
    return None, ""


def _parent_fin(
    parent_fin: Dict[Tuple[str, str], Dict[str, Any]],
    rolling: Dict[str, Dict[str, Dict[str, Any]]],
    prices: Dict[Tuple[str, str], float],
    shop_id: str,
    parent_sku: str,
    margin: float,
    target_acos_override: Optional[float],
) -> Dict[str, Any]:
    """补齐某个父体的毛利 / 目标 ACOS / 30 天 TACOS；缓存没有就用 售价×毛利率 估算。"""
    key = (shop_id, parent_sku)
    board = parent_fin.get(key) or {}
    roll = (rolling.get(shop_id) or {}).get(parent_sku) or {}
    unit_profit = board.get("unit_profit")
    estimated = True
    unit_profit_source = "none"
    if unit_profit and unit_profit > 0:
        estimated = False
        unit_profit_source = "board_cache"
    elif roll.get("unit_profit") and roll["unit_profit"] > 0:
        unit_profit = roll["unit_profit"]
        estimated = False
        unit_profit_source = "rolling30"
    else:
        price = prices.get(key, 0.0)
        unit_profit = price * margin if price > 0 else 0.0
        estimated = True
        unit_profit_source = "estimated" if price > 0 else "none"

    profit_rate = board.get("profit_rate")
    margin_suspect = bool(board.get("margin_suspect"))
    if profit_rate is None and roll.get("profit_ex") is not None and (roll.get("sales_ex") or 0) > 0:
        profit_rate = roll["profit_ex"] / roll["sales_ex"]
        margin_suspect = profit_rate > HIGH_MARGIN_LINE
    target = board.get("target_acos")
    if not target or target <= 0:
        if profit_rate and profit_rate > 0:
            target = _clamp(profit_rate * 0.65, 0.08, 0.5)
    if target_acos_override and target_acos_override > 0:
        target = target_acos_override
    if not target or target <= 0:
        target = DEFAULT_TARGET_ACOS

    return {
        "parent_sku": parent_sku,
        "unit_profit": _r2(unit_profit),
        "unit_profit_estimated": estimated,
        "unit_profit_source": unit_profit_source,
        "profit_rate": _r4(profit_rate) if profit_rate is not None else None,
        "margin_suspect": margin_suspect,
        "target_acos": _r4(target),
        "tacos": roll.get("tacos"),
        "acos": roll.get("acos"),
        "natural_share": roll.get("natural_share"),
        "cross_sku": bool(roll.get("cross_sku")),
        "tacos_source": "rolling30" if roll.get("tacos") is not None else "",
        "period_start": roll.get("period_start") or board.get("period_start") or "",
        "period_end": roll.get("period_end") or board.get("period_end") or "",
        "sales_ex": roll.get("sales_ex") if roll else None,
    }


def _thresholds_block(window: Dict[str, Any], target_acos: Optional[float], margin: float) -> Dict[str, Any]:
    return {
        "days": window["days"],
        "attribution_days": window["attribution_days"],
        "tax_rate": TAX_RATE,
        "spend_ratio_line": SPEND_RATIO_LINE,
        "spend_cap_yen": SPEND_CAP_YEN,
        "protect_orders": PROTECT_ORDERS,
        "protect_acos_mult": PROTECT_ACOS_MULT,
        "bad_single_mult": BAD_SINGLE_MULT,
        "bad_single_cap_yen": BAD_SINGLE_CAP_YEN,
        "dead_spend_mult": DEAD_SPEND_MULT,
        "dead_spend_cap_yen": DEAD_SPEND_CAP_YEN,
        "parent_bleed_mult": PARENT_BLEED_MULT,
        "parent_bleed_cap_yen": PARENT_BLEED_CAP_YEN,
        "store_zero_order_cap_yen": STORE_ZERO_ORDER_CAP_YEN,
        "store_high_acos": STORE_HIGH_ACOS,
        "store_high_acos_cap_yen": STORE_HIGH_ACOS_CAP_YEN,
        "dead_no_exposure_days": DEAD_NO_EXPOSURE_DAYS,
        "cold_start_min_days": COLD_START_MIN_DAYS,
        "budget_util_line": BUDGET_UTIL_LINE,
        "harvest_min_orders": HARVEST_MIN_ORDERS,
        "harvest_window_days": HARVEST_WINDOW_DAYS,
        "tacos_window_days": TACOS_WINDOW_DAYS,
        "high_margin_line": HIGH_MARGIN_LINE,
        "margin_fallback": margin,
        "target_acos_default": DEFAULT_TARGET_ACOS,
        "target_acos_override": target_acos if (target_acos and target_acos > 0) else None,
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
    refresh_reports: bool = False,
    report_loader: Any = None,
    metrics_loader: Any = None,
    report_ttl_hours: float = 6.0,
) -> Dict[str, Any]:
    """生成每周预筛队列（只读）。参数 ``conn`` / ``cache_dir`` / ``today`` / loader 便于测试注入。"""
    conn = conn or db.get_conn()
    limit = max(1, min(int(limit or 20), 200))
    margin = margin if (margin and margin > 0) else DEFAULT_MARGIN
    shop_id = str(shop_id or "").strip()
    shop_filter = [shop_id] if shop_id else None

    window = resolve_window(conn, today=today, days=days, attribution_days=attribution_days)
    start, end = window["start"], window["end"]
    end_d = _parse_date(end) or datetime.date.today()
    today_d = today or _parse_date(window["today"]) or datetime.date.today()
    start30 = (end_d - datetime.timedelta(days=TACOS_WINDOW_DAYS - 1)).isoformat()

    names = _shop_names(conn)
    lookup, prices = _load_parent_lookup(conn)
    parent_fin, board_meta = _load_board_metrics(conn, shop_ids=shop_filter, margin=margin)
    details_campaigns, details_meta = _load_campaign_details(cache_dir=cache_dir, shop_ids=shop_filter)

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
        ids |= {str(k) for k in details_meta.keys()}
        shop_ids = sorted(ids)

    campaigns14, rep_meta = _load_campaign_report(
        conn, shop_ids, start, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=report_loader, details_campaigns=details_campaigns, ttl_hours=report_ttl_hours,
    )
    campaigns30, rep_meta30 = _load_campaign_report(
        conn, shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=report_loader, details_campaigns=details_campaigns, ttl_hours=report_ttl_hours,
    )
    rolling_raw, roll_meta = _load_rolling_metrics(
        shop_ids, start30, end, cache_dir=cache_dir, refresh=refresh_reports,
        loader=metrics_loader, ttl_hours=report_ttl_hours,
    )
    rolling: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for sid, pmap in rolling_raw.items():
        rolling[sid] = {}
        for parent, raw in (pmap or {}).items():
            d = _rolling_derived(raw if isinstance(raw, dict) else {})
            d["period_start"] = start30
            d["period_end"] = end
            rolling[sid][str(parent)] = d

    term_groups = _search_term_groups(conn, start, end, campaigns14, lookup)
    if shop_filter:
        term_groups = [g for g in term_groups if g["shop_id"] == shop_filter[0]]
    term_groups30 = _search_term_groups(conn, start30, end, campaigns30, lookup)
    if shop_filter:
        term_groups30 = [g for g in term_groups30 if g["shop_id"] == shop_filter[0]]
    terms30 = _term_summary(term_groups30)

    fin_cache: Dict[Tuple[str, str], Dict[str, Any]] = {}

    def fin(shop: str, parent: str) -> Dict[str, Any]:
        key = (shop, parent)
        if key not in fin_cache:
            fin_cache[key] = _parent_fin(parent_fin, rolling, prices, shop, parent, margin, target_acos)
        return fin_cache[key]

    warnings: List[str] = []

    def _fin_extra(f: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "unit_profit": f["unit_profit"],
            "unit_profit_estimated": f["unit_profit_estimated"],
            "unit_profit_source": f["unit_profit_source"],
            "margin_suspect": f["margin_suspect"],
            "target_acos": f["target_acos"],
        }

    # ---------------- 1) 死活动（先算，供失血词折叠） ----------------
    dead_all: List[Dict[str, Any]] = []
    cold_start_all: List[Dict[str, Any]] = []
    dead_ids: set = set()
    dead_no_exposure_total = 0

    for cid, meta in campaigns14.items():
        if meta.get("state") != "enabled" or meta.get("shared"):
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        f = fin(meta["shop_id"], meta.get("parent_sku") or "")
        created, created_src = _parse_created(meta, today_d)
        age_days = (today_d - created).days if created else None
        m30 = campaigns30.get(cid) or {}
        if m30:
            imp30 = _int(m30.get("impressions"))
        else:
            imp30 = _int(meta.get("impressions"))
        cost14 = _num(meta.get("ad_cost"))
        orders14 = _int(meta.get("ad_orders"))
        keyword = _campaign_keyword(meta.get("name"))

        if imp30 == 0 and cost14 <= 0:
            if age_days is not None and age_days >= DEAD_NO_EXPOSURE_DAYS:
                dead_no_exposure_total += 1
                dead_ids.add(cid)
                dead_all.append({
                    "shop_id": meta["shop_id"],
                    "shop_name": names.get(meta["shop_id"], ""),
                    "parent_sku": meta.get("parent_sku") or "",
                    "campaign_id": cid,
                    "campaign_name": meta.get("name") or "",
                    "campaign_keyword": keyword,
                    "targeting_type": meta.get("targeting_type") or "",
                    "daily_budget": _r2(meta.get("daily_budget")),
                    "kind": "no_exposure",
                    "spend": 0.0,
                    "ad_orders": 0,
                    "period_start": start30,
                    "period_end": end,
                    "period_days": TACOS_WINDOW_DAYS,
                    "created_at": created.isoformat() if created else "",
                    "created_source": created_src,
                    "age_days": age_days,
                    "reason": f"创建满 {age_days} 天且近 {TACOS_WINDOW_DAYS} 天 0 曝光",
                    "tacos": f["tacos"],
                    "target_acos": f["target_acos"],
                    "tacos_protect": False,
                    "tacos_source": f["tacos_source"],
                    **_fin_extra(f),
                    "action_level": "pause",
                    "action": f"{DEAD_NO_EXPOSURE_DAYS} 天 0 曝光：暂停 / 归档",
                })
                continue
            if age_days is None or age_days >= COLD_START_MIN_DAYS:
                cold_start_all.append({
                    "shop_id": meta["shop_id"],
                    "shop_name": names.get(meta["shop_id"], ""),
                    "parent_sku": meta.get("parent_sku") or "",
                    "campaign_id": cid,
                    "campaign_name": meta.get("name") or "",
                    "campaign_keyword": keyword,
                    "targeting_type": meta.get("targeting_type") or "",
                    "daily_budget": _r2(meta.get("daily_budget")),
                    "kind": "cold_start",
                    "spend": 0.0,
                    "ad_orders": 0,
                    "period_start": start30,
                    "period_end": end,
                    "period_days": TACOS_WINDOW_DAYS,
                    "created_at": created.isoformat() if created else "",
                    "created_source": created_src,
                    "age_days": age_days,
                    "reason": (
                        f"创建 {age_days} 天、近 {TACOS_WINDOW_DAYS} 天 0 曝光（未满 {DEAD_NO_EXPOSURE_DAYS} 天，属冷启动）"
                        if age_days is not None
                        else f"创建日期未知、近 {TACOS_WINDOW_DAYS} 天 0 曝光（按冷启动观察）"
                    ),
                    "tacos": f["tacos"],
                    "target_acos": f["target_acos"],
                    "tacos_protect": False,
                    "tacos_source": f["tacos_source"],
                    **_fin_extra(f),
                    "action_level": "observe",
                    "action": "冷启动 0 曝光观察：先查西柚搜索量/竞价，不直接判死",
                })
                continue
            continue

        if cost14 > 0 and orders14 == 0 and f["unit_profit"] > 0:
            threshold = min(DEAD_SPEND_MULT * f["unit_profit"], DEAD_SPEND_CAP_YEN)
            if cost14 >= threshold:
                dead_ids.add(cid)
                tacos_ok = (
                    f["tacos"] is not None
                    and not f["cross_sku"]
                    and f["tacos"] <= f["target_acos"]
                )
                dead_all.append({
                    "shop_id": meta["shop_id"],
                    "shop_name": names.get(meta["shop_id"], ""),
                    "parent_sku": meta.get("parent_sku") or "",
                    "campaign_id": cid,
                    "campaign_name": meta.get("name") or "",
                    "campaign_keyword": keyword,
                    "targeting_type": meta.get("targeting_type") or "",
                    "daily_budget": _r2(meta.get("daily_budget")),
                    "kind": "loss_making",
                    "spend": _r2(cost14),
                    "ad_orders": 0,
                    "ad_sales": _r2(meta.get("ad_sales")),
                    "clicks": _int(meta.get("clicks")),
                    "impressions": _int(meta.get("impressions")),
                    "period_start": start,
                    "period_end": end,
                    "period_days": window["days"],
                    "created_at": created.isoformat() if created else "",
                    "created_source": created_src,
                    "age_days": age_days,
                    "threshold": _r2(threshold),
                    "reason": (
                        f"{window['days']} 天 0 单且花费 ¥{cost14:,.0f} ≥ 阈值 ¥{threshold:,.0f}"
                        f"（min({DEAD_SPEND_MULT:g}×单件毛利 ¥{f['unit_profit']:,.0f}, ¥{DEAD_SPEND_CAP_YEN:,.0f})）"
                    ),
                    "tacos": f["tacos"],
                    "target_acos": f["target_acos"],
                    "tacos_protect": tacos_ok,
                    "tacos_source": f["tacos_source"],
                    **_fin_extra(f),
                    "action_level": "optimize" if tacos_ok else "pause",
                    "action": (
                        "父 SKU 近 30 天 TACOS 达标：先降 bid / 限预算优化，不直接关"
                        if tacos_ok
                        else "暂停（14 天 0 单且花费达到止损阈值）"
                    ),
                })
    dead_all.sort(key=lambda x: (0 if x["kind"] == "loss_making" else 1, -x["spend"], x["campaign_name"]))
    cold_start_all.sort(key=lambda x: (x["age_days"] if x["age_days"] is not None else -1, x["campaign_name"]))

    # ---------------- 2) 失血搜索词（含折叠） ----------------
    bleeding_all: List[Dict[str, Any]] = []
    folded_bleeding: List[Dict[str, Any]] = []
    for g in term_groups:
        cost = g["ad_cost"]
        orders = g["ad_orders"]
        if cost <= 0:
            continue
        parent = g.get("parent_sku") or ""
        f = fin(g["shop_id"], parent)
        unit_profit = f["unit_profit"]
        if unit_profit <= 0:
            continue
        target = f["target_acos"]
        spend_ratio = cost / unit_profit
        acos = (cost / g["ad_sales"]) if g["ad_sales"] > 0 else None
        zero_cap = min(SPEND_RATIO_LINE * unit_profit, SPEND_CAP_YEN)
        bad_cap = min(BAD_SINGLE_MULT * unit_profit, BAD_SINGLE_CAP_YEN)
        kind = ""
        reason = ""
        threshold = 0.0
        if orders == 0 and cost >= zero_cap:
            kind = "zero_order"
            threshold = zero_cap
            reason = (
                f"0 单且花费 ¥{cost:,.0f} ≥ 阈值 ¥{zero_cap:,.0f}"
                f"（min(0.8×单件毛利 ¥{unit_profit:,.0f}, ¥{SPEND_CAP_YEN:,.0f})）"
            )
        elif (
            orders == 1
            and acos is not None
            and acos > target * PROTECT_ACOS_MULT
            and cost >= bad_cap
        ):
            kind = "bad_single_order"
            threshold = bad_cap
            reason = (
                f"仅 1 单、ACOS {acos:.0%} > 目标 {target:.0%}×{PROTECT_ACOS_MULT:g}，"
                f"且花费 ¥{cost:,.0f} ≥ 阈值 ¥{bad_cap:,.0f}"
            )
        if not kind:
            continue
        row = {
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
            "spend_ratio": _r4(spend_ratio),
            "threshold": _r2(threshold),
            "kind": kind,
            "reason": reason,
            **_fin_extra(f),
            "dead_campaign": g["campaign_id"] in dead_ids,
            "search_term_zh": "",
            "weekly_search_volume": None,
            "brand_term": "",
            "xiyou_matched": False,
            "action_level": "reduce_bid",
            "action": (
                "先降 bid 20%，7 天仍 0 单再否；明显不相关直接精准否定"
                if kind == "zero_order"
                else "不保护：按亏损词先降价/再否（先看是否已出 2 单或 ACOS 达标）"
            ),
        }
        if g["campaign_id"] in dead_ids:
            row["folded_reason"] = "所属活动已进入死活动待暂停（活动级暂停优先于词级否词）"
            row["action_level"] = "folded"
            row["action"] = "先暂停所属活动（词随活动中止）；若保留活动再处理该词"
            folded_bleeding.append(row)
        else:
            bleeding_all.append(row)
    bleeding_all.sort(key=lambda x: (-x["spend_ratio"], -x["ad_cost"]))
    folded_bleeding.sort(key=lambda x: (-x["spend_ratio"], -x["ad_cost"]))

    # ---------------- 3) 预算受限赢家 ----------------
    winners: List[Dict[str, Any]] = []
    for cid, meta in campaigns14.items():
        if meta.get("state") != "enabled" or meta.get("shared"):
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        cost = _num(meta.get("ad_cost"))
        sales = _num(meta.get("ad_sales"))
        budget = _num(meta.get("daily_budget"))
        if cost <= 0 or sales <= 0 or budget <= 0:
            continue
        f = fin(meta["shop_id"], meta.get("parent_sku") or "")
        target = f["target_acos"]
        acos = cost / sales
        util = cost / (budget * max(1, window["days"]))
        if acos > target or util < BUDGET_UTIL_LINE:
            continue
        tacos_ok = (
            f["tacos"] is not None
            and not f["cross_sku"]
            and f["tacos"] <= target
        )
        winners.append({
            "shop_id": meta["shop_id"],
            "shop_name": names.get(meta["shop_id"], ""),
            "parent_sku": meta.get("parent_sku") or "",
            "campaign_id": cid,
            "campaign_name": meta.get("name") or "",
            "daily_budget": _r2(budget),
            "spend": _r2(cost),
            "ad_sales": _r2(sales),
            "ad_orders": _int(meta.get("ad_orders")),
            "acos": _r4(acos),
            "target_acos": target,
            "utilization": _r4(util),
            "tacos": f["tacos"],
            "natural_share": f["natural_share"],
            "cross_sku": f["cross_sku"],
            "tacos_source": f["tacos_source"],
            "tacos_ok": tacos_ok,
            **_fin_extra(f),
            "action": (
                "预算 +20~30%（确认 30 天 TACOS 达标与发货能力）"
                if tacos_ok
                else "先查父 SKU 近 30 天 TACOS / 自然单占比：达标再加预算，不达标先不加"
            ),
        })
    winners.sort(key=lambda x: (-x["spend"], -x["ad_sales"]))

    # ---------------- 4) 父体级 / 店铺级花费聚合（活动报表口径） ----------------
    parent_agg: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for cid, meta in campaigns14.items():
        if meta.get("state") != "enabled" or meta.get("shared"):
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        parent = meta.get("parent_sku") or ""
        if not parent:
            continue
        key = (meta["shop_id"], parent)
        agg = parent_agg.get(key)
        if agg is None:
            agg = {
                "shop_id": meta["shop_id"],
                "parent_sku": parent,
                "spend": 0.0,
                "ad_sales": 0.0,
                "ad_orders": 0,
                "campaigns": 0,
                "top_campaigns": [],
            }
            parent_agg[key] = agg
        cost = _num(meta.get("ad_cost"))
        agg["spend"] += cost
        agg["ad_sales"] += _num(meta.get("ad_sales"))
        agg["ad_orders"] += _int(meta.get("ad_orders"))
        agg["campaigns"] += 1
        agg["top_campaigns"].append({
            "campaign_id": cid,
            "campaign_name": meta.get("name") or "",
            "spend": _r2(cost),
            "ad_orders": _int(meta.get("ad_orders")),
            "ad_sales": _r2(meta.get("ad_sales")),
            "in_dead": cid in dead_ids,
        })
    for agg in parent_agg.values():
        agg["top_campaigns"].sort(key=lambda x: -x["spend"])
        agg["top_campaigns"] = agg["top_campaigns"][:3]

    parent_bleeding: List[Dict[str, Any]] = []
    for (sid, parent), agg in parent_agg.items():
        cost = agg["spend"]
        if cost <= 0 or agg["ad_orders"] > 0:
            continue
        f = fin(sid, parent)
        if f["unit_profit"] <= 0:
            continue
        threshold = min(PARENT_BLEED_MULT * f["unit_profit"], PARENT_BLEED_CAP_YEN)
        if cost < threshold:
            continue
        parent_bleeding.append({
            "shop_id": sid,
            "shop_name": names.get(sid, ""),
            "parent_sku": parent,
            "spend": _r2(cost),
            "ad_sales": 0.0,
            "ad_orders": 0,
            "campaigns_count": agg["campaigns"],
            "top_campaigns": agg["top_campaigns"],
            "threshold": _r2(threshold),
            "reason": (
                f"父体 {window['days']} 天 0 单且活动报表花费 ¥{cost:,.0f} ≥ 阈值 ¥{threshold:,.0f}"
                f"（min(0.3×单件毛利 ¥{f['unit_profit']:,.0f}, ¥{PARENT_BLEED_CAP_YEN:,.0f})）"
            ),
            "tacos": f["tacos"],
            "cross_sku": f["cross_sku"],
            "tacos_source": f["tacos_source"],
            **_fin_extra(f),
            "action": "父体级失血兜底：核对该父体全部 enabled 活动，优先暂停 0 单高花费活动 / 降预算",
        })
    parent_bleeding.sort(key=lambda x: -x["spend"])

    store_agg: Dict[str, Dict[str, Any]] = {}
    for (sid, parent), agg in parent_agg.items():
        sa = store_agg.get(sid)
        if sa is None:
            sa = {"spend": 0.0, "ad_sales": 0.0, "ad_orders": 0, "parents": []}
            store_agg[sid] = sa
        sa["spend"] += agg["spend"]
        sa["ad_sales"] += agg["ad_sales"]
        sa["ad_orders"] += agg["ad_orders"]
        sa["parents"].append((parent, agg))
    store_alerts: List[Dict[str, Any]] = []
    for sid, sa in store_agg.items():
        cost = sa["spend"]
        sales = sa["ad_sales"]
        acos = (cost / sales) if sales > 0 else None
        reasons: List[str] = []
        if sa["ad_orders"] == 0 and cost >= STORE_ZERO_ORDER_CAP_YEN:
            reasons.append(
                f"整店近 {window['days']} 天 0 单且活动报表花费 ¥{cost:,.0f} ≥ ¥{STORE_ZERO_ORDER_CAP_YEN:,.0f}"
            )
        if cost >= STORE_HIGH_ACOS_CAP_YEN and (acos is None or acos > STORE_HIGH_ACOS):
            acos_txt = "∞（0 销售）" if acos is None else f"{acos:.0%}"
            reasons.append(
                f"整店广告 ACOS {acos_txt} > {STORE_HIGH_ACOS:.0%} 且花费 ¥{cost:,.0f} ≥ ¥{STORE_HIGH_ACOS_CAP_YEN:,.0f}"
            )
        if not reasons:
            continue
        ranked = sorted(sa["parents"], key=lambda x: -x[1]["spend"])[:20]
        top_parents = []
        for parent, agg in ranked:
            p_acos = (agg["spend"] / agg["ad_sales"]) if agg["ad_sales"] > 0 else None
            top_parents.append({
                "parent_sku": parent,
                "spend": _r2(agg["spend"]),
                "ad_sales": _r2(agg["ad_sales"]),
                "ad_orders": agg["ad_orders"],
                "acos": _r4(p_acos) if p_acos is not None else None,
                "campaigns_count": agg["campaigns"],
            })
        store_alerts.append({
            "shop_id": sid,
            "shop_name": names.get(sid, ""),
            "spend": _r2(cost),
            "ad_sales": _r2(sales),
            "ad_orders": sa["ad_orders"],
            "acos": _r4(acos) if acos is not None else None,
            "reasons": reasons,
            "top_parents": top_parents,
            "period_start": start,
            "period_end": end,
        })
    store_alerts.sort(key=lambda x: -x["spend"])

    # ---------------- 5) 重复复制活动清理 ----------------
    dup_groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = defaultdict(list)
    for cid, meta in campaigns14.items():
        if meta.get("state") != "enabled" or meta.get("shared"):
            continue
        if shop_filter and meta["shop_id"] != shop_filter[0]:
            continue
        parent = meta.get("parent_sku") or ""
        if not parent:
            continue
        key = (meta["shop_id"], parent, _norm_dup_name(meta.get("name")))
        dup_groups[key].append(meta)
    duplicate_rows: List[Dict[str, Any]] = []
    dup_group_count = 0
    for (sid, parent, base), members in dup_groups.items():
        if len(members) < 2:
            continue
        dup_group_count += 1
        def _dup_keep_key(m: Dict[str, Any]) -> Tuple[Any, ...]:
            """主力选择：先看是否已判死，再看真实出单/销售；全组无出单时看曝光/点击，最后保留最新创建的一条。

            原逻辑把 花费 升序 当最后一级，导致全组 0 单 0 销售时会保留「0 花费、甚至 0 曝光」的
            新建复制品当主力（真正的老活动反被建议暂停），这里修正。
            """
            created_d, _src = _parse_created(m, today_d)
            created_ord = created_d.toordinal() if created_d else 0
            return (
                0 if m["campaign_id"] not in dead_ids else 1,
                -_int(m.get("ad_orders")),
                -_num(m.get("ad_sales")),
                -_int(m.get("impressions")),
                -_int(m.get("clicks")),
                -created_ord,
                -_num(m.get("ad_cost")),
            )

        ordered = sorted(members, key=_dup_keep_key)
        keep = ordered[0]
        keep_id = keep["campaign_id"]
        keep_has_orders = _int(keep.get("ad_orders")) > 0
        keep_has_imp = _int(keep.get("impressions")) > 0
        if keep_has_orders:
            keep_action = "保留（主力：出单/销售最优）"
            drop_action = "建议暂停（重复复制活动，出单/销售不及主力）"
        elif keep_has_imp:
            keep_action = "保留（主力：组内均无出单，保留曝光最高的一条）"
            drop_action = "建议暂停（重复复制活动，组内均无出单）"
        else:
            keep_action = "保留（主力：组内均无投放数据，保留最新创建的一条）"
            drop_action = "建议暂停（重复复制活动，组内均无投放数据）"
        for idx, m in enumerate(ordered):
            cost = _num(m.get("ad_cost"))
            sales = _num(m.get("ad_sales"))
            acos = (cost / sales) if sales > 0 else None
            created, _src = _parse_created(m, today_d)
            duplicate_rows.append({
                "shop_id": sid,
                "shop_name": names.get(sid, ""),
                "parent_sku": parent,
                "group_name": keep.get("name") or "",
                "group_size": len(ordered),
                "campaign_id": m["campaign_id"],
                "campaign_name": m.get("name") or "",
                "created_at": created.isoformat() if created else "",
                "daily_budget": _r2(m.get("daily_budget")),
                "spend": _r2(cost),
                "ad_sales": _r2(sales),
                "ad_orders": _int(m.get("ad_orders")),
                "impressions": _int(m.get("impressions")),
                "clicks": _int(m.get("clicks")),
                "acos": _r4(acos) if acos is not None else None,
                "keep": idx == 0,
                "main_campaign_id": keep_id,
                "in_dead": m["campaign_id"] in dead_ids,
                "action": keep_action if idx == 0 else drop_action,
            })
    duplicate_rows.sort(key=lambda x: (x["parent_sku"], x["group_name"], 0 if x["keep"] else 1, -x["spend"]))

    # ---------------- 6) 新出单词待收割 + 1 单潜力池 ----------------
    exact_keys = {
        (g["shop_id"], g["search_term"].lower())
        for g in term_groups30
        if g["match_type"] == "exact"
    }
    harvest_all: List[Dict[str, Any]] = []
    one_order_pool: List[Dict[str, Any]] = []
    for (sid, _low), t in terms30.items():
        if t["ad_orders"] < 1:
            continue
        if t["exact"] or not t["harvestable"]:
            continue
        if len(t["parents"]) != 1:
            continue
        if (sid, t["search_term"].lower()) in exact_keys:
            continue
        parent = sorted(t["parents"])[0]
        f = fin(sid, parent)
        target = f["target_acos"]
        cost = t["ad_cost"]
        sales = t["ad_sales"]
        acos = (cost / sales) if sales > 0 else None
        if acos is None or acos > target * PROTECT_ACOS_MULT:
            continue
        row = {
            "shop_id": sid,
            "shop_name": t["shop_name"] or names.get(sid, ""),
            "parent_sku": parent,
            "search_term": t["search_term"],
            "campaigns": t["campaigns"][:5],
            "campaign_names": t["campaign_names"][:5],
            "match_types": sorted(t["match_types"]),
            "impressions": t["impressions"],
            "clicks": t["clicks"],
            "ad_cost": _r2(cost),
            "ad_orders": t["ad_orders"],
            "ad_sales": _r2(sales),
            "acos": _r4(acos),
            "window_days": HARVEST_WINDOW_DAYS,
            **_fin_extra(f),
            "search_term_zh": "",
            "weekly_search_volume": None,
            "xiyou_matched": False,
        }
        if t["ad_orders"] >= HARVEST_MIN_ORDERS:
            row["action"] = "新建 Exact 手动活动承接（独立预算 ≥ 300 日元/天）；原活动该词稳定前先不否"
            row["grade"] = "A"
            harvest_all.append(row)
        else:
            row["action"] = "仅 1 单样本：先补西柚搜索量 / FBM 胜率再人工决定是否建 Exact"
            row["grade"] = "B"
            one_order_pool.append(row)
    harvest_all.sort(key=lambda x: (-x["ad_orders"], -x["ad_cost"]))
    one_order_pool.sort(key=lambda x: (-x["ad_orders"], -x["ad_cost"]))

    # ---------------- 7) TACOS 观察（近 30 天滚动） ----------------
    tacos_rows: List[Dict[str, Any]] = []
    for sid in shop_ids:
        for parent, m in (rolling.get(sid) or {}).items():
            if m.get("cross_sku"):
                continue
            acos = m.get("acos")
            tacos = m.get("tacos")
            natural = m.get("natural_share")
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
                "ad_cost": _r2(m.get("ad_cost")),
                "ad_sales": _r2(m.get("ad_sales")),
                "sales": _r2(m.get("sales")),
                "sales_ex": _r2(m.get("sales_ex")),
                "profit_rate": _r4(f["profit_rate"]) if f.get("profit_rate") is not None else None,
                "period_start": start30,
                "period_end": end,
                "period_days": TACOS_WINDOW_DAYS,
                "tacos_source": "rolling30",
                "kind": kind,
                "action": action,
                **_fin_extra(f),
            })
    tacos_rows.sort(key=lambda x: -x["ad_cost"])

    # ---------------- 8) 毛利审计 ----------------
    high_margin: List[Dict[str, Any]] = []
    for (sid, parent), m in parent_fin.items():
        if not m.get("margin_suspect"):
            continue
        high_margin.append({
            "shop_id": sid,
            "shop_name": names.get(sid, ""),
            "parent_sku": parent,
            "profit_rate": _r4(m.get("profit_rate")),
            "sales": _r2(m.get("sales")),
            "sales_ex": _r2(m.get("sales_ex")),
            "profit_ex": _r2(m.get("profit_ex")),
            "qty": _int(m.get("qty")),
            "unit_profit": _r2(m.get("unit_profit")) if m.get("unit_profit") else None,
            "ad_cost": _r2(m.get("ad_cost")),
            "ad_sales": _r2(m.get("ad_sales")),
            "period_start": m.get("period_start") or "",
            "period_end": m.get("period_end") or "",
        })
    high_margin.sort(key=lambda x: -(x["profit_rate"] or 0))
    audit = {
        "tax_rate": TAX_RATE,
        "high_margin_line": HIGH_MARGIN_LINE,
        "high_margin_total": len(high_margin),
        "high_margin_parents": high_margin[:50],
        "note": (
            "实测赛狐产品报表的采购成本字段（purchaseCostThis）两店全为 0、FBM 泡重运费多为 0，"
            "利润只扣了广告费与平台费用，因此毛利率 > 65% 的父体单件毛利偏高、目标 ACOS 会顶到 50% 上限，"
            "本页已用 margin_suspect 醒目标记，阈值判定仍照算但请人工复核。"
        ),
    }

    # ---------------- 8b) 店铺级汇总（税抜口径，供顶栏指标卡） ----------------
    store_metrics: List[Dict[str, Any]] = []
    for sid in shop_ids:
        pm = rolling.get(sid) or {}
        sales_ex = sum(_num(v.get("sales_ex")) for v in pm.values())
        ad_cost30 = sum(_num(v.get("ad_cost")) for v in pm.values())
        ad_sales30 = sum(_num(v.get("ad_sales")) for v in pm.values())
        profit_ex = sum(_num(v.get("profit_ex")) for v in pm.values() if v.get("profit_ex") is not None)
        qty30 = sum(_int(v.get("qty")) for v in pm.values())
        orders30 = sum(_int(v.get("orders")) for v in pm.values())
        tacos = (ad_cost30 / sales_ex) if sales_ex > 0 else None
        acos = (ad_cost30 / ad_sales30) if ad_sales30 > 0 else None
        ns, cross = _natural_share(ad_sales30, sales_ex)
        sa = store_agg.get(sid) or {"spend": 0.0, "ad_sales": 0.0, "ad_orders": 0}
        enabled_cnt = sum(
            1 for c in campaigns14.values()
            if c.get("state") == "enabled" and not c.get("shared") and c.get("shop_id") == sid
        )
        store_metrics.append({
            "shop_id": sid,
            "shop_name": names.get(sid, ""),
            "sales_ex_30d": _r2(sales_ex),
            "ad_cost_30d": _r2(ad_cost30),
            "ad_sales_30d": _r2(ad_sales30),
            "profit_ex_30d": _r2(profit_ex),
            "qty_30d": qty30,
            "orders_30d": orders30,
            "tacos_30d": _r4(tacos) if tacos is not None else None,
            "acos_30d": _r4(acos) if acos is not None else None,
            "natural_share_30d": _r4(ns) if ns is not None else None,
            "cross_sku": cross,
            "parents_30d": len(pm),
            "ad_cost_14d": _r2(sa.get("spend")),
            "ad_sales_14d": _r2(sa.get("ad_sales")),
            "ad_orders_14d": _int(sa.get("ad_orders")),
            "enabled_campaigns": enabled_cnt,
            "period_start": start30,
            "period_end": end,
            "high_margin_parents": sum(
                1 for (s2, _p), m in parent_fin.items() if s2 == sid and m.get("margin_suspect")
            ),
        })

    # ---------------- 9) 数据源提示 ----------------
    for sid, info in rep_meta.items():
        if not info.get("ok") and info.get("fallback"):
            warnings.append(
                f"店铺 {names.get(sid, sid)} 活动报表拉取失败（{info.get('error') or '未知错误'}），"
                f"已退回活动明细缓存（周期可能不是近 {window['days']} 天），请核对花费口径"
            )
        elif not info.get("ok"):
            warnings.append(f"店铺 {names.get(sid, sid)} 活动报表不可用：{info.get('error') or '无数据'}")
    for sid, info in roll_meta.items():
        if not info.get("ok"):
            warnings.append(
                f"店铺 {names.get(sid, sid)} 近 {TACOS_WINDOW_DAYS} 天产品报表不可用（{info.get('error') or '无数据'}）："
                "TACOS 仅展示、不参与任何拦截判定"
            )
    if not campaigns14:
        warnings.append("未找到活动报表 / 活动明细缓存，预算赢家 / 死活动 / 重复活动无法生成")
    if not parent_fin and not rolling:
        warnings.append("未找到产品总览缓存与近 30 天产品报表，单件毛利按 售价×25% 估算")
    else:
        est_cnt = sum(
            1 for g in term_groups
            if fin(g["shop_id"], g.get("parent_sku") or "")["unit_profit_estimated"]
        )
        if est_cnt:
            warnings.append(f"部分父体没有毛利缓存（{est_cnt} 条搜索词按 售价×25% 估算毛利）")
    if high_margin:
        warnings.append(
            f"毛利异常高（毛利率 > {HIGH_MARGIN_LINE:.0%}）父体 {len(high_margin)} 个："
            "赛狐利润未扣采购成本/FBM 泡重运费，单件毛利与目标 ACOS 需人工复核"
        )
    warnings.append(
        "口径说明：父体级 / 活动级花费取自【赛狐活动报表】（enabled SP）；"
        "搜索词表只用于词级明细行，两表因归因与词级去重存在差异，页面不拿搜索词求和冒充父体总花费"
    )

    def block(rows: List[Dict[str, Any]], total: Optional[int] = None) -> Dict[str, Any]:
        return {"total": int(total if total is not None else len(rows)), "rows": rows[:limit]}

    bleeding_block = block(bleeding_all)
    folded_block = block(folded_bleeding)
    winners_block = block(winners)
    dead_block = block(dead_all)
    dead_block["no_exposure_total"] = dead_no_exposure_total
    cold_block = block(cold_start_all)
    harvest_block = block(harvest_all)
    pool_block = block(one_order_pool)
    parent_bleed_block = block(parent_bleeding)
    dup_block = block(duplicate_rows)
    dup_block["groups"] = dup_group_count
    store_block = block(store_alerts, total=len(store_alerts))
    tacos_block = block(tacos_rows)

    summary = {
        "shops": len(shop_ids),
        "bleeding_terms": bleeding_block["total"],
        "folded_bleeding": folded_block["total"],
        "budget_winners": winners_block["total"],
        "dead_campaigns": dead_block["total"],
        "dead_no_exposure": dead_no_exposure_total,
        "cold_start": cold_block["total"],
        "harvest_terms": harvest_block["total"],
        "one_order_pool": pool_block["total"],
        "parent_bleeding": parent_bleed_block["total"],
        "duplicate_groups": dup_group_count,
        "duplicate_campaigns": dup_block["total"],
        "store_alerts": store_block["total"],
        "tacos_watch": tacos_block["total"],
        "high_margin_parents": len(high_margin),
    }
    return {
        "ok": True,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "readonly": True,
        "window": window,
        "window_30d": {"start": start30, "end": end, "days": TACOS_WINDOW_DAYS},
        "thresholds": _thresholds_block(window, target_acos, margin),
        "summary": summary,
        "bleeding_terms": bleeding_block,
        "folded_bleeding": folded_block,
        "budget_winners": winners_block,
        "dead_campaigns": dead_block,
        "cold_start": cold_block,
        "harvest_terms": harvest_block,
        "one_order_pool": pool_block,
        "parent_bleeding": parent_bleed_block,
        "duplicate_campaigns": dup_block,
        "store_alerts": store_block,
        "tacos_watch": tacos_block,
        "store_metrics": store_metrics,
        "audit": audit,
        "sources": {
            "search_terms_max_date": window.get("data_max_date") or "",
            "board_cache_shops": len(board_meta),
            "board_meta": board_meta,
            "campaign_details_shops": len(details_meta),
            "campaign_details_meta": details_meta,
            "campaign_report": rep_meta,
            "campaign_report_30d": rep_meta30,
            "rolling_metrics": roll_meta,
        },
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# 西柚 MCP 补全（仅对候选清单，后端按需调用 + 本地缓存）
# ---------------------------------------------------------------------------
def _detect_brand(term: Any) -> str:
    low = str(term or "").lower()
    if not low:
        return ""
    for token, brand in BRAND_LEXICON.items():
        if token in low:
            return brand
    return ""


def _info_fields(info: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    if not info:
        return {
            "weekly_search_volume": None,
            "monthly_search_volume": None,
            "aba_rank": None,
            "suggested_bid": None,
            "suggested_bid_min": None,
            "suggested_bid_max": None,
            "competitive_difficulty": None,
            "click_conversion_rate": None,
            "xiyou_search_term_zh": "",
        }
    aba = info.get("abaReport") or {}
    cpc = info.get("costPerClick") or {}
    vol = _int(aba.get("weeklySearchVolume")) if aba else None
    return {
        "weekly_search_volume": vol,
        "monthly_search_volume": int(round(vol * 4.3)) if vol is not None else None,
        "aba_rank": _int(aba.get("searchFrequencyRank")) if aba and aba.get("searchFrequencyRank") is not None else None,
        "suggested_bid": _r2(cpc.get("value")) if cpc and cpc.get("value") is not None else None,
        "suggested_bid_min": _r2(cpc.get("minSuggestedBid")) if cpc and cpc.get("minSuggestedBid") is not None else None,
        "suggested_bid_max": _r2(cpc.get("maxSuggestedBid")) if cpc and cpc.get("maxSuggestedBid") is not None else None,
        "competitive_difficulty": info.get("competitiveDifficulty"),
        "click_conversion_rate": info.get("clickConversionRate"),
        "xiyou_search_term_zh": str(info.get("searchTermZh") or ""),
    }


def _has_info(info: Optional[Dict[str, Any]]) -> bool:
    if not info:
        return False
    return bool(info.get("abaReport") or info.get("costPerClick"))


def enrich_with_xiyou(
    result: Dict[str, Any],
    conn: Any = None,
    client: Any = None,
    country: str = "JP",
    run_budget: float = 800.0,
    top_asins: int = 5,
    max_pool_terms: int = 30,
) -> Dict[str, Any]:
    """对预筛结果里的候选清单补全西柚字段（就地修改 ``result``，写 ``result["xiyou"]``）。

    只补三类候选：
    - 失血搜索词（含 folded）：翻译 + 基础指标 → 中文译文 / 周搜索量 / 竞品品牌词判定；
    - 1 单潜力池（最多 ``max_pool_terms`` 条）：翻译 + 基础指标 + 关键词 ASIN 分析 + ASIN 信息
      → 月搜索量 / FBM 折算 CPC（建议竞价×0.5~0.6）/ FBM 胜率参考；
    - 0 曝光手动关键词活动（真死活动 + 冷启动观察）：基础指标 → 无搜索量才建议暂停，有搜索量建议 bid +15%。
    不产生任何「改 Listing 文案/主图」或「开发缺失变体」建议。
    """
    conn = conn or db.get_conn()
    from core import xiyou_client as xc

    usage_before = xc.usage_summary(conn)
    try:
        cli = client or xc.XiyouClient(conn, run_budget=run_budget)
        quota = cli.quota_remote()
        remote_quota = (quota.get("data") or {}) if quota.get("ok") else {"error": quota.get("error") or "查询额度失败"}

        bleeding_rows = list((result.get("bleeding_terms") or {}).get("rows") or [])
        folded_rows = list((result.get("folded_bleeding") or {}).get("rows") or [])
        pool_rows = list((result.get("one_order_pool") or {}).get("rows") or [])[:max_pool_terms]
        dead_rows = list((result.get("dead_campaigns") or {}).get("rows") or [])
        cold_rows = list((result.get("cold_start") or {}).get("rows") or [])
        exposure_rows = [r for r in dead_rows if r.get("kind") == "no_exposure"] + cold_rows

        keywords: List[str] = []
        seen_kw = set()

        def _add_kw(word: Any) -> None:
            w = str(word or "").strip()
            if w and w.lower() not in seen_kw:
                seen_kw.add(w.lower())
                keywords.append(w)

        for r in bleeding_rows + folded_rows + pool_rows:
            _add_kw(r.get("search_term"))
        for r in exposure_rows:
            _add_kw(r.get("campaign_keyword") or r.get("keyword"))

        trans: Dict[str, str] = {}
        kinfo: Dict[str, Dict[str, Any]] = {}
        if keywords:
            # 中文用本地词库 + keyword_info 自带的中文，不额外调西柚翻译（省额度）
            trans = {k: _tr.zh_of_term(k) for k in keywords}
            kinfo = cli.keyword_info(keywords, country=country) or {}

        def apply_common(row: Dict[str, Any], term: str) -> Optional[Dict[str, Any]]:
            low = str(term or "").lower()
            info = kinfo.get(low)
            fields = _info_fields(info)
            zh = fields.get("xiyou_search_term_zh") or trans.get(term) or ""
            row["search_term_zh"] = zh
            row["xiyou_search_term_zh"] = fields.pop("xiyou_search_term_zh", "")
            row.update(fields)
            row["xiyou_matched"] = _has_info(info)
            return info

        def _brand_action(row: Dict[str, Any], term: str, info: Optional[Dict[str, Any]], folded: bool) -> None:
            brand = _detect_brand(term)
            row["brand_term"] = brand
            has = _has_info(info)
            vol = row.get("weekly_search_volume")
            if brand:
                row["action_level"] = "negate_now"
                act = f"立即精准否定（竞品品牌词：{brand}）"
            elif has and (vol or 0) <= 0:
                row["action_level"] = "negate_now"
                act = "立即精准否定（西柚近一周无搜索量）"
            elif not has:
                row["action_level"] = "reduce_bid"
                act = "西柚暂无指标（超长尾/无搜索量）：先降 bid 20%，7 天仍 0 单直接精准否定"
            else:
                row["action_level"] = "reduce_bid"
                act = f"先降 bid 20%（周搜索量 {int(vol or 0):,}），7 天仍 0 单再否；明显不相关直接精准否定"
            if folded:
                act = "先暂停所属活动（词随活动中止）；若保留活动则：" + act
            row["action"] = act

        for r in bleeding_rows:
            term = r.get("search_term") or ""
            info = apply_common(r, term)
            _brand_action(r, term, info, folded=False)
        for r in folded_rows:
            term = r.get("search_term") or ""
            info = apply_common(r, term)
            _brand_action(r, term, info, folded=True)

        # 1 单潜力池
        for r in pool_rows:
            term = r.get("search_term") or ""
            info = apply_common(r, term)
            brand = _detect_brand(term)
            r["brand_term"] = brand
            bid = r.get("suggested_bid")
            if bid:
                low_b = round(float(bid) * 0.5, 2)
                high_b = round(float(bid) * 0.6, 2)
                r["fbm_cpc_low"] = low_b
                r["fbm_cpc_high"] = high_b
                r["fbm_cpc_text"] = f"¥{low_b:.1f}~¥{high_b:.1f}"
            else:
                r["fbm_cpc_low"] = None
                r["fbm_cpc_high"] = None
                r["fbm_cpc_text"] = ""
            vol = r.get("weekly_search_volume")
            has = _has_info(info)
            r["top_asins"] = []
            r["non_prime_share"] = None
            r["low_rating_share"] = None
            r["fbm_win_rate_ref"] = None
            r["fbm_win_rate_note"] = "参考值 = 0.6×非 Prime 占比 + 0.4×低评分(<4.0)占比（启发式参考，非西柚官方指标）"
            if brand:
                r["action_level"] = "block"
                r["action"] = f"竞品品牌词（{brand}）：不建议建 Exact，转防守端精准否定"
                continue
            if has and (vol or 0) <= 0:
                r["action_level"] = "block"
                r["action"] = "西柚近一周无搜索量：不建议建 Exact"
                continue
            if not has:
                r["action_level"] = "hold"
                r["action"] = "西柚暂无指标（超长尾/无搜索量）：暂不建 Exact，人工复核"
                continue
            analysis = cli.keyword_asin_analysis(term, country=country, page_size=top_asins) or {}
            items = analysis.get("items") or []
            asins = [str(it.get("asin") or "").strip().upper() for it in items if it.get("asin")]
            ainfo = cli.asin_info(asins, country=country) if asins else {}
            top: List[Dict[str, Any]] = []
            n = 0
            non_prime = 0
            low_rating = 0
            for it in items:
                code = str(it.get("asin") or "").strip().upper()
                ai = ainfo.get(code) or {}
                inner = it.get("asinInfo") or {}
                stars_v = ai.get("stars") if ai.get("stars") is not None else inner.get("stars")
                ratings_v = ai.get("ratings") if ai.get("ratings") is not None else inner.get("ratings")
                price_v = ai.get("price") if ai.get("price") is not None else inner.get("price")
                stars = _num(stars_v)
                ratings = _int(ratings_v)
                price = _num(price_v)
                ft = str(ai.get("fulfillmentType") or "").strip().upper()
                is_fbm = bool(ft) and ft not in ("AMZ", "FBA", "AMAZON")
                n += 1
                if is_fbm:
                    non_prime += 1
                if stars and stars < 4.0:
                    low_rating += 1
                top.append({
                    "asin": code,
                    "title": str(ai.get("title") or inner.get("title") or "")[:80],
                    "brand": str(ai.get("brand") or ""),
                    "price": _r2(price) if price else None,
                    "stars": _r2(stars) if stars else None,
                    "ratings": ratings,
                    "fulfillment": ft or "?",
                    "is_fbm": is_fbm,
                    "orders_30d": _int(it.get("orders")) if it.get("orders") is not None else _int(ai.get("orders")),
                })
            r["top_asins"] = top
            if n > 0:
                np_share = non_prime / n
                lr_share = low_rating / n
                win = 0.6 * np_share + 0.4 * lr_share
                r["non_prime_share"] = _r4(np_share)
                r["low_rating_share"] = _r4(lr_share)
                r["fbm_win_rate_ref"] = _r4(win)
                if win >= 0.3:
                    r["action_level"] = "build_exact"
                    r["action"] = f"可建 Exact（FBM 胜率参考 {win:.0%}，周搜索量 {int(vol or 0):,}）"
                else:
                    r["action_level"] = "test_only"
                    r["action"] = f"谨慎：前排以 Prime/高星为主（FBM 胜率参考 {win:.0%}），先低预算测试"
            else:
                r["action_level"] = "test_only"
                r["action"] = "西柚无前排竞品数据：可低预算测试，人工复核"

        # 0 曝光手动关键词活动（真死活动 + 冷启动）
        for r in exposure_rows:
            term = str(r.get("campaign_keyword") or r.get("keyword") or "").strip()
            r.setdefault("keyword", term)
            if not term:
                r["action_level"] = "manual_check"
                r["action"] = "非手动关键词活动（自动/ASIN 投放）：到广告后台核对投放/竞价后再决定"
                continue
            info = apply_common(r, term)
            has = _has_info(info)
            vol = r.get("weekly_search_volume")
            is_cold = r.get("kind") == "cold_start"
            if has and (vol or 0) > 0:
                r["action_level"] = "raise_bid"
                r["action"] = f"西柚有搜索量 {int(vol):,}/周：建议 bid +15% 观察 7 天"
            else:
                if is_cold:
                    r["action_level"] = "observe"
                    r["action"] = "西柚无搜索量/无数据：冷启动期内先观察或归档，不直接判死"
                else:
                    r["action_level"] = "pause"
                    r["action"] = "西柚无搜索量/无数据：建议暂停 / 归档"

        st = cli.stats()
        result["xiyou"] = {
            "enabled": True,
            "country": country,
            "calls": st.get("calls", 0),
            "cache_hits": st.get("cache_hits", 0),
            "credits_spent": st.get("credits_spent", 0.0),
            "credits_cached": st.get("credits_cached", 0.0),
            "skipped": st.get("skipped") or [],
            "errors": st.get("errors") or [],
            "usage_before": usage_before,
            "usage_after": st.get("usage") or {},
            "remote_quota": remote_quota,
            "keywords_total": len(keywords),
            "keywords_bleeding": len(bleeding_rows) + len(folded_rows),
            "keywords_pool": len(pool_rows),
            "keywords_dead": len(exposure_rows),
            "run_budget": run_budget,
            "note": (
                "西柚 MCP 由后端按需调用并落库缓存（xiyou_cache：翻译永久、词指标/ASIN 信息 14 天）；"
                "只补全候选清单，前端不直调。"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - 补全失败不影响本地预筛清单
        result["xiyou"] = {
            "enabled": False,
            "error": str(exc),
            "usage_before": usage_before,
            "note": "西柚补全失败，以下表格仅含本地预筛结果",
        }
    return result
