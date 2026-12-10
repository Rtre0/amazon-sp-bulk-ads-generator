# -*- coding: utf-8 -*-
"""用广告活动名反哺本地词库（v2.25）。

背景
----
商品库里的中文品名是「日文原标题 → 本地词库匹配」出来的，词库只有 400 多条
纯名词，所以经常出现两种毛病：

* **缺词**：词库里没有这个词，只能拿日文原文兜底（品名列显示一坨日文）。
* **错词**：词库把某个日文词翻错了，或者标题里先出现了另一个词库词
  （``防静電作業台…ワークベンチ`` 被扫成「长凳」），整批品的品名一起错。

而广告活动名是运营自己手打的，短、准、带中文品名（``tt31_物置小屋_高客单_20261014``）。
本模块把这些活动名当成「人工标注」，反过来检查词库：

====================  ================================================
分类                  含义 / 建议动作
====================  ================================================
``missing``           词库没命中，建议新增 ``日文词 → 活动名品名``
``wrong``             词库命中了但中文完全对不上，建议改词（默认不勾，人工确认）
``alias``             同一件东西的更具体说法（水壶 / 烧水壶），不算错，不处理
``pick``              标题里有更贴切的词库词，只是扫描位置选错，**不要改词库**
``midword``           日文词只是更长单词的一部分（ブラック 里的 ラック），**不要改词库**
``same``              一致，无需处理（不返回）
====================  ================================================

``missing`` 的日文词猜不准（词库都没收录，没有对齐依据），所以
:func:`guess_ja_key` 只做「最像产品名词」的启发式猜测，最终由用户在界面上
确认或改写 —— 宁可让用户改两个字，也不要往词库里塞脏词。
"""

from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Optional

from core.translator import NON_NOUN_BLACKLIST, noun_matcher

#: 切词用：空格、下划线、斜杠、竖线、逗号、括号
_TOKEN_SPLIT_RE = re.compile(r"[\s_/|,，、·()（）\[\]【】「」]+")
#: 纯 ASCII / 数字 / 规格（``2個`` ``A5`` ``50``）不是日文名词
_ASCII_ONLY_RE = re.compile(r"^[\x00-\x7f]+$")
_QTY_RE = re.compile(
    r"^\d+(\.\d+)?(個|枚|本|点|點|組|セット|パック|袋|箱|缶|束|玉|巻|双|対|台|膳|人前|ヶ|ケ)?$"
)
#: 猜出来的日文词最长留多少字（再长就不是名词了，是一句话）
_JA_MAX_LEN = 16
#: 结尾是这些字的日文词是修饰成分（引き出し式 / キャンプ用 / ステンレス鋼）
_MODIFIER_TAIL = tuple("式用型製付向対鋼")


def guess_ja_key(raw_title: str, zh_hint: str = "") -> str:
    """词库没命中时，从日文标题里猜一个「最像产品名词」的片段。

    日文 Listing 标题的惯例是「品牌 → 修饰 → 产品名词 → 卖点」，去掉品牌前缀
    和数量规格词后，前几个词里挑一个最像产品名的：和活动名品名有共同汉字
    （``足場台`` / ``踏台`` 共有「台」）的优先，修饰成分（``…式`` ``…用``）降权。

    这只是**猜测**：返回给用户确认，用户改了再入库。
    """
    text = str(raw_title or "").strip()
    if not text:
        return ""
    clean = noun_matcher.clean_title_noise(text) or text
    hint = str(zh_hint or "").strip()
    hint_chars = {ch for ch in hint if not ch.isascii() and not ch.isdigit()}

    best, best_score = "", None
    for idx, token in enumerate(_TOKEN_SPLIT_RE.split(clean)[:10]):
        # 注意别把日文长音符「ー」当标点削掉：マッシャー → マッシャ 就废了
        word = token.strip(" 　\t.。!！?？~〜*#")
        if word.startswith("-") or word.endswith("-"):
            word = word.strip("-")
        if len(word) < 2 or len(word) > _JA_MAX_LEN:
            continue
        if _ASCII_ONLY_RE.match(word) or _QTY_RE.match(word):
            continue
        if word in NON_NOUN_BLACKLIST:
            continue
        score = 10 - idx                      # 越靠前越可能是产品名词
        score += 3 * len(hint_chars & set(word))  # 和活动名共用的汉字
        score += 1 if len(word) >= 3 else 0
        if word.endswith(_MODIFIER_TAIL):
            score -= 6                        # 修饰成分，基本不是名词
        if best_score is None or score > best_score:
            best, best_score = word, score
    return best[:_JA_MAX_LEN]


def _related(a: str, b: str) -> bool:
    """两个中文名是不是「同一个东西的不同说法」。

    ``水壶`` / ``烧水壶``、``桌子`` / ``和室矮桌`` 这种是运营写得更具体，不是词库
    翻错；真翻错的长这样：``ラック`` 被译成「置物架」，可这个标题里 ``ラック``
    其实是 ``ブラック``（黑色）的一部分，活动名写的是「绳子」。
    """
    a, b = str(a or "").strip(), str(b or "").strip()
    if not a or not b:
        return False
    if a in b or b in a:
        return True
    return bool(set(a) & set(b))


def _is_kata(ch: str) -> bool:
    """片假名 / 长音符（判断「这个词是不是被更长的片假名单词包住」）。"""
    return bool(ch) and ("\u30a1" <= ch <= "\u30fa" or ch == "\u30fc")


def _mid_word_note(raw_title: str, ja: str, matcher: Any) -> str:
    """日文词是不是只是某个更长片假名单词的一部分（ブラック 里的 ラック）。

    这种情况改词库没用 —— 词库里的 ラック 本身没错，是扫描时没做词边界判断。
    给个提示，让用户别被「ラック → 绳子」这种建议带偏。

    判定要在**保留空格**的标题上做：去掉空格后「マリンロープ ブラック」会连成
    一片，误报成「マリンロープブラック」的一部分。只要有一处是独立成词的，
    就说明这个词库词用对了，不给提示。
    """
    if not ja or not _is_kata(ja[0]):
        return ""
    text = matcher.clean_title_noise(raw_title) or raw_title
    mid = ""
    idx = text.find(ja)
    while idx >= 0:
        if idx > 0 and _is_kata(text[idx - 1]):
            start = idx - 1
            while start > 0 and _is_kata(text[start - 1]):
                start -= 1
            mid = mid or f"「{ja}」可能只是「{text[start:idx + len(ja)]}」的一部分，改词库没用"
        elif idx >= 0:
            # 有一处是独立成词的（前面不是片假名），说明词库这个词本身没问题
            return ""
        idx = text.find(ja, idx + 1)
    return mid


def _new_entry(kind: str, ja: str, zh: str, old_zh: str) -> Dict[str, Any]:
    return {
        "kind": kind,
        "ja": ja,
        "zh": zh,
        "old_zh": old_zh,
        "count": 0,
        "parents": [],
        "sample_title": "",
        "sample_sku": "",
        "note": "",
    }


def scan(
    products: Iterable[Dict[str, Any]],
    coverage: Optional[Dict[str, Dict[str, Any]]] = None,
    matcher: Any = None,
) -> Dict[str, Any]:
    """扫全店商品，给出词库改进建议（纯函数，不写库、不联网）。

    Args:
        products: ``products`` 明细行，需含 ``parent_sku`` / ``raw_title``。
        coverage: ``{父SKU: {"campaign_title": 活动名品名, ...}}``，
            就是「读取广告状态」那份结果。
        matcher: 便于测试注入，默认用全局 :data:`core.translator.noun_matcher`。

    Returns:
        ``{"suggestions": [...], "picks": [...], "alias": [...], "summary": {...}}``；
        ``suggestions`` 只放**可执行**的建议（补词 / 疑似错词），已按「影响父体数」
        降序，同一 ``(kind, ja)`` 合并成一条。
    """
    m = matcher or noun_matcher
    cov = coverage or {}
    groups: Dict[tuple, Dict[str, Any]] = {}
    picks: Dict[tuple, Dict[str, Any]] = {}
    alias: Dict[tuple, Dict[str, Any]] = {}
    misb: Dict[tuple, Dict[str, Any]] = {}
    stat = {"scanned": 0, "no_campaign_title": 0, "same": 0, "missing": 0,
            "wrong": 0, "pick": 0, "alias": 0, "midword": 0}

    for p in products or []:
        sku = str(p.get("parent_sku") or "").strip()
        if not sku:
            continue
        entry_cov = cov.get(sku) or {}
        zh_act = str(entry_cov.get("campaign_title") or "").strip()
        if not zh_act:
            stat["no_campaign_title"] += 1
            continue
        raw = str(p.get("raw_title") or "").strip()
        if not raw:
            continue
        stat["scanned"] += 1

        hit = m.match_noun_only(raw)
        if hit is None:
            ja = guess_ja_key(raw, zh_act)
            if not ja or ja == zh_act or ja in zh_act or zh_act in ja:
                # 运营直接拿日文原名当活动名（聖杯 / 長机），补了也是同义词，
                # 或者猜出来的片段和活动名互相包含，都说明没有新信息
                stat["same"] += 1
                continue
            kind, old = "missing", ""
        elif hit == zh_act:
            stat["same"] += 1
            continue
        else:
            ja = m.match_noun_key(raw) or ""
            if ja and ja == zh_act:
                # 运营直接用日文原名当活动名，等于没提供中文信息
                stat["same"] += 1
                continue
            # 活动名品名 = 标题里另一个词库词的中文？那只是扫描位置选错，
            # 改词库会把对的词改坏，所以单独归一类，不给导入按钮。
            alt = [k for k, z, _pos in m.keys_in(raw) if z == zh_act]
            if alt:
                kind, old, ja = "pick", hit, alt[0]
            elif _related(hit, zh_act):
                # 同一个东西的更具体说法（水壶 / 烧水壶），不算错
                kind, old = "alias", hit
            else:
                kind, old = "wrong", hit

        bucket = {"pick": picks, "alias": alias}.get(kind, groups)
        note = _mid_word_note(raw, ja, m) if kind == "wrong" else ""
        if note:
            # 「ラック」其实是「ブラック」的一部分：改词库会把所有杯子类改坏，
            # 所以从可执行建议里拿掉，单独列出来说明原因
            kind, bucket = "midword", misb
        key = (kind, ja, zh_act if kind != "wrong" else "")
        entry = bucket.get(key)
        if entry is None:
            entry = bucket[key] = _new_entry(kind, ja, zh_act, old)
            entry["sample_title"] = raw[:120]
            entry["sample_sku"] = sku
            entry["note"] = note
        entry["count"] += 1
        if sku not in entry["parents"]:
            entry["parents"].append(sku)
        stat[kind] += 1

    def _dump(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
        out = list(items)
        for e in out:
            e["parent_count"] = len(e["parents"])
            e["parents"] = e["parents"][:8]
        out.sort(key=lambda e: (-e["parent_count"], e["ja"]))
        return out

    suggestions = _dump(groups.values())
    return {
        "suggestions": suggestions,
        "picks": _dump(picks.values()),
        "alias": _dump(alias.values()),
        "midword": _dump(misb.values()),
        "summary": {
            **stat,
            "missing_groups": sum(1 for s in suggestions if s["kind"] == "missing"),
            "wrong_groups": sum(1 for s in suggestions if s["kind"] == "wrong"),
            "pick_groups": len(picks),
            "alias_groups": len(alias),
            "midword_groups": len(misb),
            "affected_parents": len({p for s in suggestions for p in s["parents"]}),
        },
    }


def entries_from_suggestions(items: Iterable[Dict[str, Any]]) -> Dict[str, str]:
    """把勾选的建议转成 ``{日文词: 中文词}``，供词库导入。

    空值、日文和中文相同、以及 ``pick`` / ``alias`` / ``midword``（不该改词库的
    那几类）都会被丢掉。
    """
    out: Dict[str, str] = {}
    for it in items or []:
        if str(it.get("kind") or "") in ("pick", "alias", "midword"):
            continue
        ja = str(it.get("ja") or "").strip()
        zh = str(it.get("zh") or "").strip()
        if not ja or not zh or ja == zh:
            continue
        out[ja] = zh
    return out
