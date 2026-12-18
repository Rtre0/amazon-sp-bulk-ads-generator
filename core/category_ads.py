# -*- coding: utf-8 -*-
"""出单驱动 · 手动类目投放（v2.28）。

解决什么问题
------------
自动广告工作台按父 SKU 铺商品，但「哪些品出单了、值得按亚马逊类目去抢流量」
以前只能人工逐个去赛狐后台翻。这个模块：

1. **出单数据本地化**：按「店铺 + 时间区间」把父 SKU / 子 SKU 出单量写进
   SQLite（``category_sales_cache``），进页面只读本地缓存，**不自动全量拉取**；
   只有点「手动更新出单数据」才打赛狐覆盖。
2. **建议类目**：每个父体挑「出单最高的在售子体 ASIN」去请求赛狐
   「分类 → 建议」接口（``spTarget/suggestCategoryByAsin``），避免同父体
   多个子体重复请求；也支持「分类 → 搜索」手动补充类目。
3. **1 类目 = 1 独立活动**：每勾选一条类目子行，创建一个手动商品投放活动
   （1 广告组 + 1 条 category 投放），命名规范::

       {父SKU}_{清洗后品名}_手动类目_{末级类目名}_{YYYYMMDD}

   活动名超过亚马逊 128 字符上限时只截断末级类目名部分。
4. **防重**：同店铺同名活动、同一父体已投放过相同类目 → 前端标红禁止提交，
   后端创建前再校验一次。

复用的现有能力
--------------
- 商品聚合 / 图片 / 在售状态：``core.product_board.group_products`` / ``build_rows``
- 出单取数：``core.product_sales``（订单口径，按下单日期，排除取消单）
- 本地日中文词库：``core.translator.noun_matcher``（只做类目中文备注，不新建翻译库）
- 广告状态：``ad_coverage``（由 ``main._load_coverage`` 提供）
- 创建接口：``sellfox_client.build_manual_ad_payload`` + ``create_sp_ad``
- Bulk 导出：``bulk_generator.generate_manual_keyword_bulk``（v2.28 新增类目行）
"""

from __future__ import annotations

import datetime
import re
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core import database as db
from core import product_board as pb
from core import product_sales as ps
from core import sellfox_client as sf

#: 亚马逊 SP 广告活动名长度上限
AMAZON_NAME_LIMIT = 128
#: 建议类目并发与全局限速（秒）
_SUGGEST_WORKERS = 4
_SUGGEST_MIN_INTERVAL = 0.12
#: 单次创建请求之间的间隔（秒）—— 赛狐创建接口非幂等，串行限流避免撞限
CREATE_INTERVAL_SEC = 1.2

#: 非在售状态（与 portfolio_rename 同口径）
OFF_SALE = {"inactive", "offline", "offline_amazon", "incomplete", "incomplete_amazon"}

_MARKER = "_手动类目_"
_DATE_TAIL_RE = re.compile(r"_20\d{6}.*$")


class ShopAccessError(RuntimeError):
    """当前赛狐账号没有该店铺的访问权限 / 登录态不可用。"""


# ---------------------------------------------------------------------------
# 纯函数：命名 / 类目清洗 / 中文备注 / 选子体
# ---------------------------------------------------------------------------
def leaf_of_path(path: Any) -> str:
    """从完整类目路径取末级类目名。

    ``/スポーツ＆アウトドア/ゴルフ/ゴルフ練習用品/ゴルフパット練習器具``
    → ``ゴルフパット練習器具``
    """
    raw = str(path or "").strip()
    if not raw:
        return ""
    parts = [p.strip() for p in raw.replace("＞", "/").replace(">", "/").split("/")]
    parts = [p for p in parts if p]
    return parts[-1] if parts else ""


def clean_leaf(leaf: Any) -> str:
    """末级类目名清洗：``/`` 与 ``_`` 先替换成 ``-``，压缩空白。"""
    s = str(leaf or "").strip()
    s = s.replace("/", "-").replace("_", "-")
    s = re.sub(r"\s+", " ", s)
    return s.strip(" -")


def build_campaign_name(
    parent_sku: Any,
    product_name: Any,
    category_path: Any,
    date_str: Optional[str] = None,
    limit: int = AMAZON_NAME_LIMIT,
) -> str:
    """拼装活动名：``{父SKU}_{品名}_手动类目_{末级类目名}_{YYYYMMDD}``。

    超过亚马逊字符上限时，**只截断末级类目名部分**，父 SKU / 品名 / 日期保留。
    """
    sku = str(parent_sku or "").strip()
    name = str(product_name or "").strip() or "商品"
    date = str(date_str or datetime.datetime.now().strftime("%Y%m%d")).strip()
    leaf = clean_leaf(leaf_of_path(category_path))
    head = f"{sku}_{name}_手动类目_"
    tail = f"_{date}"
    room = limit - len(head) - len(tail)
    if room <= 0:
        # 极端情况：父 SKU 或品名本身已经超长，退化为整串截断
        return (head + leaf + tail)[:limit]
    if len(leaf) > room:
        leaf = leaf[:room].rstrip("- ")
    return (head + leaf + tail)[:limit]


def normalize_category(raw: Dict[str, Any]) -> Dict[str, Any]:
    """把赛狐建议 / 搜索接口返回的一行统一成前端用的类目结构。"""
    if not isinstance(raw, dict):
        return {}
    cid = raw.get("id") if raw.get("id") not in (None, "") else raw.get("categoryId")
    if cid in (None, ""):
        cid = raw.get("category_id")
    path = str(
        raw.get("path") or raw.get("category") or raw.get("categoryPath")
        or raw.get("fullPath") or ""
    ).strip()
    name = str(raw.get("name") or raw.get("categoryName") or "").strip()
    if not name:
        name = leaf_of_path(path)
    if not path and name:
        path = f"/{name}"
    leaf = leaf_of_path(path) or name
    return {
        "category_id": str(cid or "").strip(),
        "name": name,
        "path": path,
        "leaf": leaf,
    }


def zh_note_for_category(path: Any, name: Any = "") -> str:
    """用现有本地日中文词库给类目拼一条中文备注（命中才返回，不命中返回空串）。

    只读 ``core.translator.noun_matcher`` 的离线词库，不新建类目翻译库。
    """
    try:
        from core.translator import noun_matcher

        hits = noun_matcher.keys_in(str(path or name or ""))
        out: List[str] = []
        for _ja, zh, _pos in hits:
            z = str(zh or "").strip()
            if z and z not in out:
                out.append(z)
        return " / ".join(out[:4])
    except Exception:  # noqa: BLE001 - 词库不可用不能影响主流程
        return ""


def amazon_category_url(category_id: Any, name: Any = "") -> str:
    """亚马逊日本站直达链接：有类目 ID 走类目筛选，无 ID 降级为类目名搜索。"""
    cid = str(category_id or "").strip()
    if cid:
        return f"https://www.amazon.co.jp/s?rh=n%3A{urllib.parse.quote(cid, safe='')}"
    kw = str(name or "").strip()
    return f"https://www.amazon.co.jp/s?k={urllib.parse.quote(kw)}"


def enrich_category(raw: Dict[str, Any]) -> Dict[str, Any]:
    """归一化 + 中文备注 + 亚马逊链接。"""
    cat = normalize_category(raw)
    if not cat:
        return cat
    cat["zh_note"] = zh_note_for_category(cat.get("path"), cat.get("name"))
    cat["amazon_url"] = amazon_category_url(cat.get("category_id"), cat.get("name"))
    return cat


def dedupe_categories(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按 category_id 去重，保持顺序；已带 zh_note / amazon_url。"""
    seen: set = set()
    out: List[Dict[str, Any]] = []
    for item in items or []:
        cat = enrich_category(item)
        cid = str(cat.get("category_id") or "")
        if not cid or cid in seen:
            continue
        seen.add(cid)
        out.append(cat)
    return out


def is_on_sale(status: Any) -> bool:
    s = str(status or "").strip().lower()
    return s not in OFF_SALE


def child_qty_of(child: Dict[str, Any], child_sales: Optional[Dict[str, Any]]) -> int:
    """取某个子体的出单件数（先 ASIN 后 MSKU）。"""
    sales = child_sales or {}
    by_asin = sales.get("by_asin") or {}
    by_msku = sales.get("by_msku") or {}
    asin = str(child.get("asin") or "").strip().upper()
    msku = str(child.get("msku") or child.get("sku") or "").strip().upper()
    entry = by_asin.get(asin) if asin else None
    if not entry and msku:
        entry = by_msku.get(msku)
    try:
        return int((entry or {}).get("qty") or 0)
    except (TypeError, ValueError):
        return 0


def choose_suggest_asin(
    children: Iterable[Dict[str, Any]],
    child_sales: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """选代表子体去请求建议类目。

    规则（用户要求）：优先在售子体；取**出单最高**的；没有子体出单数据时
    取首个在售子体。返回 ``{"asin", "source", "qty"}``。
    """
    rows = [c for c in (children or []) if str(c.get("asin") or "").strip()]
    if not rows:
        return {"asin": "", "source": "none", "qty": 0}
    on_sale = [c for c in rows if is_on_sale(c.get("online_status"))]
    pool = on_sale or rows
    best = None
    best_qty = 0
    for c in pool:
        q = child_qty_of(c, child_sales)
        if q > best_qty:
            best, best_qty = c, q
    if best is not None:
        return {
            "asin": str(best.get("asin") or "").strip().upper(),
            "source": "top_sale",
            "qty": best_qty,
        }
    first = pool[0]
    return {
        "asin": str(first.get("asin") or "").strip().upper(),
        "source": "first_on_sale" if on_sale else "first_child",
        "qty": 0,
    }


def parse_manual_category_name(
    name: Any, known_parents: Iterable[str] = ()
) -> Tuple[str, str]:
    """从活动名反解 ``(父SKU, 末级类目名)``；不是手动类目活动返回 ``("", "")``。

    命名格式：``{父SKU}_{品名}_手动类目_{末级类目名}_{YYYYMMDD}``。
    父 SKU 可能含下划线/品名含空格，所以用已知父 SKU 前缀匹配（长 SKU 优先）。
    """
    raw = str(name or "").strip()
    if _MARKER not in raw:
        return "", ""
    prefix, rest = raw.split(_MARKER, 1)
    rest = _DATE_TAIL_RE.sub("", rest).strip()
    leaf = rest.strip()
    parent = ""
    upper = prefix.upper()
    for sku in sorted({str(p or "").strip() for p in (known_parents or []) if str(p or "").strip()},
                      key=len, reverse=True):
        u = sku.upper()
        if upper == u or upper.startswith(u + "_"):
            parent = sku
            break
    if not parent:
        # 兜底：取第一个下划线前的前缀
        parent = prefix.split("_", 1)[0].strip()
    return parent, leaf


def normalize_name_key(name: Any) -> str:
    return str(name or "").strip().lower()


# ---------------------------------------------------------------------------
# 账号 / 权限
# ---------------------------------------------------------------------------
def resolve_shop_account(shop_id: str) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """定位店铺所属赛狐账号并校验访问权限。

    ⚠️ 不能只看全局 active 账号：多账号场景下店铺归属各自账号，拿错 Cookie
    会返回空数据，看起来就像「0 单」。这里显式校验：
    - 店铺必须存在
    - 所属账号必须存在且有 Cookie
    - 账号记录的 ``shops`` 里有该店铺（列表为空时无法校验，放行）
    """
    shop = db.get_shop(str(shop_id or "")) or {}
    if not shop:
        raise ShopAccessError(f"本地库没有店铺 {shop_id}，请先同步商品")
    acc_id = str(shop.get("account_id") or "")
    acc = sf.get_account(acc_id) if acc_id else sf.get_account()
    if not acc:
        raise ShopAccessError("找不到该店铺所属的赛狐账号，请到「同步与设置」重新添加账号")
    if not (acc.get("cookies") or {}):
        raise ShopAccessError(
            f"赛狐账号「{acc.get('label') or acc.get('id')}」没有可用登录态，请先重新登录"
        )
    shops = acc.get("shops") or []
    ids = {str(s.get("shop_id")) for s in shops if isinstance(s, dict) and s.get("shop_id")}
    if ids and str(shop_id) not in ids:
        label = acc.get("label") or acc.get("id")
        raise ShopAccessError(
            f"当前赛狐账号「{label}」没有店铺 {shop_id}（{shop.get('shop_name') or ''}）的访问权限，"
            "无法读取该店铺数据。请切换到对应账号，或重新检测账号店铺后再试。"
        )
    return shop, acc


def _use_account_ctx(acc: Dict[str, Any]):
    import contextlib

    acc_id = str((acc or {}).get("id") or "")
    return sf.use_account(acc_id) if acc_id else contextlib.nullcontext()


# ---------------------------------------------------------------------------
# 商品分组（带子体在售状态 / 价格）
# ---------------------------------------------------------------------------
def load_parent_groups(shop_id: str) -> Tuple[List[Dict[str, Any]], Dict[str, List[Dict[str, Any]]]]:
    """返回 ``(父体聚合行, {父SKU: [带状态的子体]})``。

    父体行复用 ``product_board.group_products``；子体补充 ``online_status``
    与 ``price``，用于选代表 ASIN 和「仅挂载有出单的子体」。
    """
    products = db.get_products_by_shop(shop_id)
    groups = pb.group_products(products)
    child_map: Dict[str, Dict[str, Dict[str, Any]]] = {}
    for r in products:
        parent = str(
            r.get("parent_sku") or r.get("parent_asin") or r.get("asin") or r.get("msku") or ""
        ).strip()
        if not parent:
            continue
        asin = str(r.get("asin") or "").strip().upper()
        msku = str(r.get("msku") or r.get("sku") or "").strip()
        key = asin or msku.upper()
        if not key:
            continue
        bucket = child_map.setdefault(parent, {})
        entry = bucket.get(key)
        if entry is None:
            entry = bucket[key] = {
                "asin": asin,
                "msku": msku,
                "price": float(r.get("price") or 0),
                "online_status": str(r.get("online_status") or "").strip(),
            }
        else:
            # 同一 ASIN 多行：优先取在售状态与非零价格
            if not entry.get("msku") and msku:
                entry["msku"] = msku
            if float(r.get("price") or 0) > 0 and entry.get("price", 0) <= 0:
                entry["price"] = float(r.get("price") or 0)
            if is_on_sale(r.get("online_status")) and not is_on_sale(entry.get("online_status")):
                entry["online_status"] = str(r.get("online_status") or "").strip()
    child_map_out = {p: list(v.values()) for p, v in child_map.items()}
    return groups, child_map_out


# ---------------------------------------------------------------------------
# 出单缓存读取 / 更新
# ---------------------------------------------------------------------------
def _cache_payload(
    shop_id: str, start: str, end: str
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    """读本地缓存，返回 ``(cache_record, cache_meta)``（不碰网络）。"""
    rec = db.get_category_sales_cache(shop_id, start, end)
    latest = db.get_latest_category_sales_cache(shop_id)
    meta: Dict[str, Any] = {
        "exists": bool(rec),
        "updated_at": rec["updated_at"] if rec else "",
        "start": start,
        "end": end,
        "qty_source": "",
        "no_data": False,
        "error": "",
        "summary": None,
    }
    if rec:
        payload = rec.get("payload") or {}
        meta.update({
            "qty_source": payload.get("qty_source") or "",
            "no_data": bool(payload.get("no_data")),
            "summary": payload.get("summary"),
        })
    meta["latest"] = None
    if latest:
        meta["latest"] = {
            "updated_at": latest["updated_at"],
            "start": latest["start_date"],
            "end": latest["end_date"],
        }
    return rec, meta


def sync_sales(shop_id: str, start: str, end: str) -> Dict[str, Any]:
    """手动更新出单数据：拉赛狐 → 写本地缓存 → 返回结果。

    权限/登录失败会抛 :class:`ShopAccessError`，**不会写入任何 0 单数据**。
    """
    start, end = str(start or "").strip(), str(end or "").strip()
    if not start or not end:
        raise ValueError("请先选择统计起止日期")
    try:
        datetime.date.fromisoformat(start)
        datetime.date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError("统计日期格式应为 YYYY-MM-DD") from exc
    if start > end:
        raise ValueError("开始日期不能晚于结束日期")

    _shop, acc = resolve_shop_account(shop_id)
    try:
        with _use_account_ctx(acc):
            data = ps.fetch_shop_sales_bundle(shop_id, start, end)
    except ShopAccessError:
        raise
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if "访问权限" in msg or "权限" in msg:
            raise ShopAccessError(f"赛狐拒绝读取该店铺出单数据：{msg}") from exc
        raise

    payload = {
        "range": data.get("range"),
        "metrics": data.get("metrics") or {},
        "children": data.get("children") or {"by_asin": {}, "by_msku": {}},
        "has_children": bool(data.get("has_children")),
        "summary": data.get("summary") or {},
        "qty_source": data.get("qty_source") or "order",
        "no_data": bool(data.get("no_data")),
        "report_rows": data.get("report_rows", 0),
        "order_rows": data.get("order_rows", 0),
        "order_error": data.get("order_error") or "",
        "unmapped_orders": data.get("unmapped_orders", 0),
        "mapped": data.get("mapped", 0),
        "unmapped_rows": data.get("unmapped_rows", 0),
    }
    updated_at = db.save_category_sales_cache(shop_id, start, end, payload)
    return {
        "ok": True,
        "shop_id": shop_id,
        "start": start,
        "end": end,
        "updated_at": updated_at,
        "payload": payload,
    }


def build_overview_rows(
    shop_id: str,
    start: str,
    end: str,
    coverage: Optional[Dict[str, Any]] = None,
    manual_by_parent: Optional[Dict[str, List[str]]] = None,
    manual_enabled_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    """组装主表数据：父体行 + 本地出单 + 广告状态（纯本地，不碰网络）。"""
    rec, meta = _cache_payload(shop_id, start, end)
    payload = (rec or {}).get("payload") or {}
    metrics = payload.get("metrics") or {}
    child_sales = payload.get("children") or {"by_asin": {}, "by_msku": {}}
    has_cache = bool(rec)

    groups, child_map = load_parent_groups(shop_id)
    rows = pb.build_rows(groups, metrics=metrics if has_cache else None, coverage=coverage or None)
    group_keys = {g["parent_sku"] for g in groups}
    rows = [r for r in rows if r["parent_sku"] in group_keys]

    for r in rows:
        sku = r["parent_sku"]
        r["sales_available"] = has_cache
        r["sales_error"] = meta.get("error") or ""
        r["cat_manual_count"] = int((manual_enabled_counts or {}).get(sku, 0))
        r["manual_leaves"] = list((manual_by_parent or {}).get(sku, []))
        r["children"] = [
            {
                "asin": c.get("asin") or "",
                "msku": c.get("msku") or "",
                "price": round(float(c.get("price") or 0), 2),
                "online_status": c.get("online_status") or "",
                "on_sale": is_on_sale(c.get("online_status")),
                "qty": child_qty_of(c, child_sales) if has_cache else None,
            }
            for c in (child_map.get(sku) or [])
        ]
        if not has_cache:
            # 没有本地缓存 → 出单量不可用，前端显示「—」而不是 0
            r["qty"] = None
            r["orders"] = None
            r["cancelled"] = None

    return {
        "ok": True,
        "shop_id": shop_id,
        "range": {"start": start, "end": end},
        "cache": meta,
        "rows": rows,
        "total": len(rows),
    }


# ---------------------------------------------------------------------------
# 建议类目 / 搜索类目
# ---------------------------------------------------------------------------
_SUGGEST_LOCK = threading.Lock()
_SUGGEST_LAST = [0.0]


def _throttle_suggest() -> None:
    """全局最小间隔限速（多线程共享），避免并发打爆赛狐。"""
    with _SUGGEST_LOCK:
        now = time.time()
        wait = _SUGGEST_MIN_INTERVAL - (now - _SUGGEST_LAST[0])
        if wait > 0:
            time.sleep(wait)
            now = time.time()
        _SUGGEST_LAST[0] = now


def fetch_suggestions(
    shop_id: str,
    parent_skus: Iterable[str],
    start: str = "",
    end: str = "",
) -> Dict[str, Any]:
    """批量拉建议类目：每个父体挑代表子体 ASIN，并发 + 限速请求。

    返回 ``{"ok": True, "shop_id": ..., "results": {父SKU: {...}}}``。
    """
    parents = []
    for p in parent_skus or []:
        s = str(p or "").strip()
        if s and s not in parents:
            parents.append(s)
    if not parents:
        return {"ok": True, "shop_id": shop_id, "results": {}}

    _shop, acc = resolve_shop_account(shop_id)
    groups, child_map = load_parent_groups(shop_id)
    rec = db.get_category_sales_cache(shop_id, start, end) if (start and end) else None
    child_sales = ((rec or {}).get("payload") or {}).get("children") or {"by_asin": {}, "by_msku": {}}
    group_index = {g["parent_sku"]: g for g in groups}

    results: Dict[str, Any] = {}
    tasks: List[Tuple[str, str, str, int]] = []
    for parent in parents:
        g = group_index.get(parent)
        children = child_map.get(parent) or (g or {}).get("children") or []
        if not g and not children:
            results[parent] = {
                "asin": "", "asin_source": "none", "child_qty": 0,
                "categories": [], "error": "商品库没有该父体，请先同步商品",
            }
            continue
        picked = choose_suggest_asin(children, child_sales)
        asin = picked["asin"]
        if not asin:
            results[parent] = {
                "asin": "", "asin_source": picked["source"], "child_qty": 0,
                "categories": [], "error": "该父体没有可用的子体 ASIN",
            }
            continue
        tasks.append((parent, asin, picked["source"], picked["qty"]))

    if tasks:
        workers = max(1, min(_SUGGEST_WORKERS, len(tasks)))
        with _use_account_ctx(acc):
            with ThreadPoolExecutor(max_workers=workers) as pool:
                future_map = {}
                for parent, asin, source, qty in tasks:
                    def _job(a=asin):
                        # v2.31：账号上下文是 ContextVar，线程池的工作线程不会自动继承，
                        # 必须在工作线程里重新进入，否则会落到全局 active 账号上，
                        # 非当前账号的店铺拉建议类目会返回空。
                        with _use_account_ctx(acc):
                            _throttle_suggest()
                            return sf.fetch_suggested_categories(shop_id, [a])
                    future_map[pool.submit(_job)] = (parent, asin, source, qty)
                for fut in as_completed(future_map):
                    parent, asin, source, qty = future_map[fut]
                    try:
                        raw_list = fut.result()
                        cats = dedupe_categories(raw_list)
                        results[parent] = {
                            "asin": asin,
                            "asin_source": source,
                            "child_qty": qty,
                            "categories": cats,
                            "error": "" if cats else "赛狐没有返回该 ASIN 的建议类目",
                        }
                    except Exception as exc:  # noqa: BLE001 - 单个父体失败不影响其余
                        results[parent] = {
                            "asin": asin,
                            "asin_source": source,
                            "child_qty": qty,
                            "categories": [],
                            "error": str(exc),
                        }
    return {"ok": True, "shop_id": shop_id, "results": results}


def search_categories(
    shop_id: str,
    keyword: str,
    page_no: int = 1,
    page_size: int = 20,
) -> Dict[str, Any]:
    """手动搜索类目（赛狐「分类 → 搜索」）。"""
    kw = str(keyword or "").strip()
    if not kw:
        return {"ok": True, "shop_id": shop_id, "rows": [], "total": 0, "page_no": 1}
    shop, acc = resolve_shop_account(shop_id)
    market = str(shop.get("marketplace") or sf.JP_MARKETPLACE_ID)
    with _use_account_ctx(acc):
        data = sf.search_categories(
            shop_id, kw, marketplace_id=market,
            page_no=int(page_no or 1), page_size=int(page_size or 20),
        )
    rows = dedupe_categories(data.get("rows") or [])
    return {
        "ok": True,
        "shop_id": shop_id,
        "keyword": kw,
        "rows": rows,
        "total": int(data.get("total") or len(rows)),
        "page_no": int(data.get("page_no") or page_no or 1),
    }


# ---------------------------------------------------------------------------
# 店铺现有活动索引（防重名 / 已投放类目 / 手动类目已开数）
# ---------------------------------------------------------------------------
_CAMPAIGN_CACHE: Dict[str, Dict[str, Any]] = {}
_CAMPAIGN_TTL = 600
_CAMPAIGN_LOCK = threading.Lock()


def get_campaign_index(
    shop_id: str, refresh: bool = False, cached_only: bool = False
) -> Dict[str, Any]:
    """拉店铺活动名并整理出防重索引（内存缓存 10 分钟）。

    ``cached_only=True`` 只读内存缓存，未命中时直接返回空索引不碰网络
    （页面首次打开用它，避免进页面就等一分钟拉全店活动）。

    返回::

        {
          "ok": True,
          "count": 3280,
          "names": [...],                       # 全部活动名（含暂停 / 归档）
          "manual_by_parent": {父SKU: [leaf...]},   # 任意状态的手动类目活动
          "manual_enabled_counts": {父SKU: 数量},   # 已开启的手动类目活动数
          "cached": True,
          "error": "",
        }
    """
    now = time.time()
    with _CAMPAIGN_LOCK:
        cached = _CAMPAIGN_CACHE.get(shop_id)
    if cached and not refresh and now - cached["ts"] < _CAMPAIGN_TTL:
        data = dict(cached["data"])
        data["cached"] = True
        return data
    if cached_only:
        return {
            "ok": False,
            "count": 0,
            "names": [],
            "manual_by_parent": {},
            "manual_enabled_counts": {},
            "cached": False,
            "error": "",
        }

    _shop, acc = resolve_shop_account(shop_id)
    try:
        with _use_account_ctx(acc):
            raw_rows = sf.fetch_campaign_names(shop_id, page_size=500, max_pages=20)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "count": 0,
            "names": [],
            "manual_by_parent": {},
            "manual_enabled_counts": {},
            "cached": False,
            "error": f"读取店铺活动列表失败：{exc}",
        }

    known_parents = list((db.get_parent_sku_map(shop_id) or {}).keys())
    names: List[str] = []
    manual_by_parent: Dict[str, List[str]] = {}
    manual_enabled_counts: Dict[str, int] = {}
    for row in raw_rows or []:
        name = str(
            row.get("campaignName") or row.get("name") or row.get("campaign_name") or ""
        ).strip()
        if not name:
            continue
        names.append(name)
        parent, leaf = parse_manual_category_name(name, known_parents)
        if not parent:
            continue
        bucket = manual_by_parent.setdefault(parent, [])
        if leaf and leaf.lower() not in {x.lower() for x in bucket}:
            bucket.append(leaf)
        state = str(row.get("state") or "").strip().lower()
        if state == "enabled" and leaf:
            manual_enabled_counts[parent] = manual_enabled_counts.get(parent, 0) + 1

    data = {
        "ok": True,
        "count": len(names),
        "names": names,
        "manual_by_parent": manual_by_parent,
        "manual_enabled_counts": manual_enabled_counts,
        "cached": False,
        "error": "",
    }
    with _CAMPAIGN_LOCK:
        _CAMPAIGN_CACHE[shop_id] = {"ts": now, "data": data}
    return data


def clear_campaign_cache(shop_id: str = "") -> None:
    with _CAMPAIGN_LOCK:
        if shop_id:
            _CAMPAIGN_CACHE.pop(shop_id, None)
        else:
            _CAMPAIGN_CACHE.clear()


def _remember_campaign(shop_id: str, name: str, parent: str, leaf: str) -> None:
    """创建成功后把新活动记进内存索引，同批次/紧接着的请求就能防重名。"""
    with _CAMPAIGN_LOCK:
        cached = _CAMPAIGN_CACHE.get(shop_id)
        if not cached:
            return
        data = cached["data"]
        if name and name not in data["names"]:
            data["names"].append(name)
            data["count"] = len(data["names"])
        if parent and leaf:
            bucket = data["manual_by_parent"].setdefault(parent, [])
            if leaf.lower() not in {x.lower() for x in bucket}:
                bucket.append(leaf)
            data["manual_enabled_counts"][parent] = (
                int(data["manual_enabled_counts"].get(parent, 0)) + 1
            )


# ---------------------------------------------------------------------------
# 创建活动（1 类目 = 1 独立活动）
# ---------------------------------------------------------------------------
_CREATE_LOCK = threading.Lock()


def build_category_payload(
    shop_id: str,
    campaign_name: str,
    category: Dict[str, Any],
    budget: Any,
    bid: Any,
    children: Iterable[Dict[str, Any]],
    portfolio_id: str = "",
    strategy: str = "legacyForSales",
    start_date: str = "",
) -> Dict[str, Any]:
    """构建单个类目活动的创建请求体（复用 build_manual_ad_payload）。"""
    products: List[Dict[str, str]] = []
    seen: set = set()
    for c in children or []:
        sku = str(c.get("msku") or c.get("sku") or "").strip()
        asin = str(c.get("asin") or "").strip().upper()
        if not sku or (sku, asin) in seen:
            continue
        seen.add((sku, asin))
        products.append({"sku": sku, "asin": asin})
    cat_id = str(category.get("category_id") or category.get("categoryId") or "").strip()
    cat_path = str(category.get("path") or category.get("category") or "").strip()
    target = {
        "type": "category",
        "category": cat_path or category.get("name") or "",
        "categoryId": cat_id,
        "bid": str(bid if bid not in (None, "") else 25),
    }
    return sf.build_manual_ad_payload(
        shop_id=shop_id,
        campaign_name=campaign_name,
        group_name=campaign_name,
        daily_budget=str(budget if budget not in (None, "") else 100),
        start_date=start_date,
        portfolio_id=str(portfolio_id or ""),
        strategy=strategy or "legacyForSales",
        default_bid=str(bid if bid not in (None, "") else 25),
        products=products,
        keyword_target=False,
        targetings=[target],
    )


def create_campaigns(
    shop_id: str,
    items: List[Dict[str, Any]],
    portfolio_id: str = "",
    strategy: str = "legacyForSales",
    interval_sec: float = CREATE_INTERVAL_SEC,
    refresh_index: bool = True,
) -> Dict[str, Any]:
    """批量创建手动类目活动（串行限流 + 逐条结果）。

    每条 item 需要：``parent_sku / product_name / campaign_name /
    category_id / category_path / category_name / budget / bid / children``。
    冲突项（同名活动 / 同父体已投放同类目 / 缺参数）直接判失败，不调用赛狐。
    """
    _shop, acc = resolve_shop_account(shop_id)
    index = get_campaign_index(shop_id, refresh=refresh_index)
    existing_names = {normalize_name_key(n) for n in (index.get("names") or [])}
    manual_by_parent: Dict[str, List[str]] = {
        str(k): [str(x).lower() for x in (v or [])]
        for k, v in (index.get("manual_by_parent") or {}).items()
    }
    seen_cat: set = set()
    results: List[Dict[str, Any]] = []

    with _CREATE_LOCK:
        with _use_account_ctx(acc):
            for idx, item in enumerate(items or []):
                parent = str(item.get("parent_sku") or "").strip()
                cat_id = str(
                    item.get("category_id") or item.get("categoryId") or ""
                ).strip()
                cat_path = str(
                    item.get("category_path") or item.get("category") or ""
                ).strip()
                cat_name = str(item.get("category_name") or "").strip()
                leaf = leaf_of_path(cat_path) or cat_name
                campaign_name = str(item.get("campaign_name") or "").strip()
                base = {
                    "index": idx,
                    "key": item.get("key") or "",
                    "parent_sku": parent,
                    "category_id": cat_id,
                    "category_name": cat_name or leaf,
                    "campaign_name": campaign_name,
                }

                def _fail(msg: str) -> None:
                    results.append({
                        **base, "success": False, "campaign_id": "", "errors": [msg],
                        "error": msg,
                    })

                if not parent:
                    _fail("缺少父 SKU")
                    continue
                if not cat_id or not cat_id.isdigit():
                    _fail("缺少有效的类目 ID（categoryId 必须是纯数字）")
                    continue
                if not campaign_name:
                    _fail("缺少活动名称")
                    continue
                if len(campaign_name) > AMAZON_NAME_LIMIT:
                    _fail(f"活动名超过 {AMAZON_NAME_LIMIT} 字符上限")
                    continue
                if normalize_name_key(campaign_name) in existing_names:
                    _fail(f"同店铺已有同名活动：{campaign_name}")
                    continue
                leaves = manual_by_parent.get(parent, [])
                if leaf and leaf.lower() in leaves:
                    _fail(f"该父体已投放同类目活动（{leaf}），无需重复创建")
                    continue
                batch_key = (parent.lower(), cat_id)
                if batch_key in seen_cat:
                    _fail("同一父体下重复选择了相同类目 ID")
                    continue

                raw_children = item.get("children") or []
                products = []
                for c in raw_children:
                    sku = str(c.get("msku") or c.get("sku") or "").strip()
                    asin = str(c.get("asin") or "").strip().upper()
                    if sku:
                        products.append({"msku": sku, "asin": asin})
                if not products:
                    _fail("广告组没有可挂载的在售子体（缺 MSKU）")
                    continue

                try:
                    payload = build_category_payload(
                        shop_id=shop_id,
                        campaign_name=campaign_name,
                        category={
                            "category_id": cat_id,
                            "path": cat_path or f"/{cat_name or leaf}",
                            "name": cat_name or leaf,
                        },
                        budget=item.get("budget"),
                        bid=item.get("bid"),
                        children=products,
                        portfolio_id=portfolio_id,
                        strategy=strategy,
                    )
                    resp = sf.create_sp_ad(payload)
                    check = sf.check_create_result(resp)
                    success = bool(check.get("success"))
                    errs = list(check.get("errors") or [])
                    results.append({
                        **base,
                        "success": success,
                        "campaign_id": check.get("campaign_id") or "",
                        "ad_group_id": check.get("ad_group_id") or "",
                        "target_success": check.get("target_success", 0),
                        "errors": errs,
                        "error": "" if success else ("；".join(errs) or "创建失败"),
                    })
                    if success:
                        seen_cat.add(batch_key)
                        existing_names.add(normalize_name_key(campaign_name))
                        _remember_campaign(shop_id, campaign_name, parent, leaf)
                except Exception as exc:  # noqa: BLE001 - 单条失败不影响其余
                    results.append({
                        **base,
                        "success": False,
                        "campaign_id": "",
                        "errors": [str(exc)],
                        "error": str(exc),
                    })

                if idx < len(items) - 1 and interval_sec > 0:
                    time.sleep(interval_sec)

    ok = sum(1 for r in results if r.get("success"))
    return {
        "ok": True,
        "shop_id": shop_id,
        "summary": {"total": len(results), "success": ok, "failed": len(results) - ok},
        "results": results,
    }
