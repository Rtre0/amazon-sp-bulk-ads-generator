"""品类批量投放（v2.20.0）。

场景：店铺里散着一堆「矮桌 / 茶几 / 座卓 / ちゃぶ台」这类同品类但不同父体的
商品，想把它们一次性找出来，**每个父体开一个活动、都投同一个词**
（例如 ``ちゃぶ台``），而不是靠搜索词报表一个一个拓。

匹配三件套：

* **中文品名命中**（``clean_zh_name``）—— 词库里清洗出来的中文名，最干净
* **日文原标题命中**（``raw_title``）—— 原标题里常带「ローテーブル」「座卓」
  这类中文名没覆盖到的说法
* **排除词**（两个字段都查）—— 命中即剔除，避免把「テーブルカバー（桌布）」
  「ダイニングチェア」当成桌子

粒度是**父体**：一个父体只要有一个子体命中，整个父体入选；投放时铺该父体
全部子体，与手动广告其他模式的「父体铺子体」口径保持一致。

⚠️ 排除词按**行**生效，不按父体：同一个父体下若「桌布」和「桌子」两个子体
共存，只忽略被排除的那一行，不会把整个父体毙掉。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

# 分隔符：中英文逗号 / 顿号 / 分号 / 竖线 / 换行 / 制表符。
# 不按空格切 —— 日文词「ローテーブル」这类本身可能带空格（「折りたたみ テーブル」），
# 切了反而匹配不到。
_TERM_SPLIT = re.compile(r"[,，、;；|\r\n\t]+")
# 标题检索框：用户习惯写「ちゃぶ台 座卓」这样的空格分隔，所以额外把空格也当分隔符。
# 这跟品类规则的「日文原标题命中」不同 —— 那边要保住「折りたたみ テーブル」这类带空格的
# 完整短语，所以只有标题检索这一路用 _TITLE_SPLIT。
_TITLE_SPLIT = re.compile(r"[,，、;；|\s]+")


def parse_terms(raw: Any) -> List[str]:
    """把「矮桌,茶几、边几」这类输入切成去重后的词表（保持原顺序）。"""
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items: Iterable[Any] = raw
    else:
        items = _TERM_SPLIT.split(str(raw))
    out: List[str] = []
    seen = set()
    for item in items:
        term = str(item or "").strip()
        if not term:
            continue
        key = term.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(term)
    return out


def parse_title_terms(raw: Any) -> List[str]:
    """标题检索框专用：逗号 / 顿号 / 空格 / 换行都当分隔符，词之间取「或」。

    例：``ちゃぶ台 座卓`` → ``["ちゃぶ台", "座卓"]``。
    """
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        items: Iterable[Any] = raw
    else:
        items = _TITLE_SPLIT.split(str(raw))
    out: List[str] = []
    seen = set()
    for item in items:
        term = str(item or "").strip()
        if not term or term.lower() in seen:
            continue
        seen.add(term.lower())
        out.append(term)
    return out


def _hit_terms(text: str, terms: List[str]) -> List[str]:
    """返回 ``terms`` 里出现在 ``text`` 中的那些（大小写不敏感）。"""
    if not text or not terms:
        return []
    low = text.lower()
    return [t for t in terms if t.lower() in low]


def _add_unique(bucket: List[str], items: Iterable[str]) -> None:
    for item in items:
        if item not in bucket:
            bucket.append(item)


def match_parents(
    rows: Iterable[Dict[str, Any]],
    shop_names: Optional[Dict[str, str]] = None,
    zh_keywords: Any = "",
    ja_keywords: Any = "",
    exclude_keywords: Any = "",
    limit: int = 2000,
) -> List[Dict[str, Any]]:
    """按品类规则匹配商品，返回**父体**粒度的结果。

    Args:
        rows: ``products`` 表的行（dict），至少要带 ``shop_id`` / ``parent_sku`` /
            ``raw_title`` / ``clean_zh_name`` / ``msku`` / ``asin`` / ``price``。
        shop_names: ``{shop_id: 店铺名}``，只用于展示。
        zh_keywords / ja_keywords / exclude_keywords: 逗号分隔的字符串或词列表。
        limit: 最多返回多少个父体（防呆，正常品类几百个）。

    Returns:
        每个父体一项::

            {
              "shop_id", "shop_name", "parent_sku", "product_name",
              "raw_title", "image_url", "avg_price", "child_count",
              "children": [{"msku", "asin", "price"}, ...],   # 全部子体
              "hit_zh": ["矮桌"], "hit_ja": ["ちゃぶ台"],      # 命中的词
              "excluded_count": 2,   # 该父体下因排除词被忽略的子体数
            }
    """
    zh_terms = parse_terms(zh_keywords)
    ja_terms = parse_terms(ja_keywords)
    ex_terms = parse_terms(exclude_keywords)
    names = shop_names or {}

    groups: Dict[str, Dict[str, Any]] = {}

    for row in rows:
        shop_id = str(row.get("shop_id") or "")
        parent_sku = str(row.get("parent_sku") or row.get("asin") or "").strip()
        if not parent_sku:
            continue

        key = f"{shop_id}|{parent_sku}"
        group = groups.get(key)
        if group is None:
            group = groups[key] = {
                "shop_id": shop_id,
                "shop_name": names.get(shop_id) or shop_id,
                "parent_sku": parent_sku,
                "product_name": "",
                "raw_title": "",
                "image_url": "",
                "children": [],
                "prices": [],
                "hit_zh": [],
                "hit_ja": [],
                "excluded_count": 0,
                "_matched": 0,
            }

        title = str(row.get("raw_title") or "")
        zh_name = str(row.get("clean_zh_name") or "")
        price = float(row.get("price") or 0)

        # —— 逐行判定：先看排除词 ——
        # 被排除的子体既不进 children、也不进均价：用户写「カバー」就是要它彻底消失，
        # 而不是「父体入选了但桌布还挂在广告组里」。
        if _hit_terms(title, ex_terms) or _hit_terms(zh_name, ex_terms):
            group["excluded_count"] += 1
            continue

        child = {
            "msku": str(row.get("msku") or row.get("sku") or "").strip(),
            "asin": str(row.get("asin") or "").strip().upper(),
            "price": price,
        }
        if child["msku"] or child["asin"]:
            group["children"].append(child)
        if price > 0:
            group["prices"].append(price)

        if not group["product_name"] and zh_name:
            group["product_name"] = zh_name
        if not group["image_url"] and row.get("image_url"):
            group["image_url"] = str(row["image_url"])
        # 展示用的原标题：先取最短的，读起来最干净
        if title and (not group["raw_title"] or len(title) < len(group["raw_title"])):
            group["raw_title"] = title

        hit_zh = _hit_terms(zh_name, zh_terms)
        hit_ja = _hit_terms(title, ja_terms)
        if not hit_zh and not hit_ja:
            continue

        group["_matched"] += 1
        _add_unique(group["hit_zh"], hit_zh)
        _add_unique(group["hit_ja"], hit_ja)
        # 命中行的标题更能说明「为什么被选中」，优先用它
        if title and (not group.get("_hit_title") or len(title) < len(group["_hit_title"])):
            group["_hit_title"] = title

    out: List[Dict[str, Any]] = []
    for group in groups.values():
        if not group["_matched"]:
            continue
        if group.get("_hit_title"):
            group["raw_title"] = group["_hit_title"]
        prices = group.pop("prices", [])
        group.pop("_matched", None)
        group.pop("_hit_title", None)
        group["avg_price"] = round(sum(prices) / len(prices), 2) if prices else 0.0
        group["child_count"] = len(group["children"])
        out.append(group)

    # 排序：店铺 → 子体多（SKU 丰富）→ 父 SKU，方便逐店扫一遍
    out.sort(key=lambda g: (
        str(g.get("shop_name") or ""),
        -int(g.get("child_count") or 0),
        str(g.get("parent_sku") or ""),
    ))
    if limit and limit > 0:
        out = out[: int(limit)]
    return out


def build_category_summary(parents: List[Dict[str, Any]]) -> Dict[str, Any]:
    """给前端的一句话统计（店铺数 / 父体数 / 子体数 / 无子体的父体数）。"""
    shops = {str(p.get("shop_id") or "") for p in parents}
    children = sum(int(p.get("child_count") or 0) for p in parents)
    empty = sum(1 for p in parents if not p.get("child_count"))
    return {
        "parents": len(parents),
        "shops": len(shops),
        "children": children,
        "empty": empty,
    }
