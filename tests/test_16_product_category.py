# -*- coding: utf-8 -*-
"""v2.20 验收测试：品类批量投放的匹配规则。

背景：手动广告要「把一个品类的所有父体找出来，每个父体开一个活动、都投同一个词」。
品类规则三件套 = 中文品名命中 + 日文原标题命中 + 排除词，粒度是父体。

这里把规则锁死，重点是**别把不是这个品类的东西拉进来**（桌布、椅子、厨房作业台
一旦混进去，就是要多花广告费）：

  1. 词表解析：逗号/顿号/分号/换行都能切，去重去空白，但**不按空格切**
     （日文「折りたたみ テーブル」本身带空格，切了就匹配不到）
  2. 中文品名命中、日文原标题命中互不干扰，各自记录命中的词
  3. 排除词按**行**生效：同一父体下「桌布」被挡掉、「桌子」照样入选
  4. 父体粒度：一个子体命中 → 整个父体入选，children 是**全部**子体
  5. 无命中不返回；父体下没有可用 MSKU 的子体不计入 child_count
  6. 排序：店铺 → 子体数降序 → 父 SKU
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core.product_category import (  # noqa: E402
    build_category_summary,
    match_parents,
    parse_terms,
    parse_title_terms,
)

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def row(shop="s1", parent="p1", msku="m1", asin="B0AAAAAAAA",
        title="", zh="", price=1000.0):
    return {
        "shop_id": shop, "parent_sku": parent, "msku": msku, "asin": asin,
        "raw_title": title, "clean_zh_name": zh, "price": price,
    }


print("[1] 词表解析")
check("逗号/顿号/分号/换行都能切",
      parse_terms("矮桌,茶几、边几;折叠桌\n咖啡桌") == ["矮桌", "茶几", "边几", "折叠桌", "咖啡桌"],
      str(parse_terms("矮桌,茶几、边几;折叠桌\n咖啡桌")))
check("去重（大小写不敏感）", parse_terms("A,a,B") == ["A", "B"], str(parse_terms("A,a,B")))
check("空项被丢掉", parse_terms(" , 矮桌 ,,") == ["矮桌"], str(parse_terms(" , 矮桌 ,,")))
check("不按空格切（日文词组要保留）",
      parse_terms("折りたたみ テーブル") == ["折りたたみ テーブル"],
      str(parse_terms("折りたたみ テーブル")))
check("空输入返回空表", parse_terms(None) == [] and parse_terms("") == [])

print("\n[2] 中文品名命中")
rows = [
    row(parent="hua01", msku="a1", title="Jireko ローテーブル 丸型", zh="矮桌"),
    row(parent="hua02", msku="a2", title="Jireko ステンレス作業台", zh="桌子"),
]
res = match_parents(rows, {"s1": "测试店"}, zh_keywords="矮桌", ja_keywords="")
check("只命中中文名符合的父体", [r["parent_sku"] for r in res] == ["hua01"],
      str([r["parent_sku"] for r in res]))
check("记录命中的中文词", res[0]["hit_zh"] == ["矮桌"], str(res[0]["hit_zh"]))
check("没有日文命中时 hit_ja 为空", res[0]["hit_ja"] == [], str(res[0]["hit_ja"]))

print("\n[3] 日文原标题命中")
res = match_parents(rows, {"s1": "测试店"}, zh_keywords="", ja_keywords="ローテーブル")
check("只命中日文标题含词的父体", [r["parent_sku"] for r in res] == ["hua01"],
      str([r["parent_sku"] for r in res]))
check("记录命中的日文词", res[0]["hit_ja"] == ["ローテーブル"], str(res[0]["hit_ja"]))
check("中文未命中时 hit_zh 为空", res[0]["hit_zh"] == [])

print("\n[4] 排除词按行生效，不毙整个父体")
rows = [
    row(parent="p9", msku="m1", title="ローテーブル 木製", zh="矮桌"),
    row(parent="p9", msku="m2", title="ローテーブル 用 カバー", zh="桌布"),
]
res = match_parents(rows, {}, zh_keywords="矮桌", ja_keywords="ローテーブル",
                    exclude_keywords="カバー")
check("父体仍然入选（有一个子体没被排除）", len(res) == 1, str(len(res)))
check("被排除的子体不进 children",
      [c["msku"] for c in res[0]["children"]] == ["m1"],
      str([c["msku"] for c in res[0]["children"]]))
check("excluded_count 记账", res[0]["excluded_count"] == 1, str(res[0]["excluded_count"]))

res = match_parents(rows[:1] + [row(parent="p9", msku="m3", title="テーブルカバー", zh="桌布")],
                    {}, zh_keywords="", ja_keywords="ローテーブル",
                    exclude_keywords="カバー")
check("整父体都被排除时不返回", len(res) == 1 and res[0]["parent_sku"] == "p9")

rows_all_ex = [
    row(parent="x1", msku="m1", title="ダイニングチェア 椅子", zh="椅子"),
]
check("全被排除 → 结果为空",
      match_parents(rows_all_ex, {}, zh_keywords="椅子", ja_keywords="",
                    exclude_keywords="椅子") == [])

print("\n[5] 父体粒度：一个子体命中，整父体铺开")
rows = [
    row(parent="hch", msku="HCH-红", asin="B0HCH00001", title="ローテーブル 60cm", zh="矮桌", price=5000),
    row(parent="hch", msku="HCH-白", asin="B0HCH00002", title="折りたたみ テーブル", zh="桌子", price=7000),
    row(parent="hch", msku="HCH-黑", asin="B0HCH00003", title="木製 テーブル", zh="桌子", price=6000),
]
res = match_parents(rows, {}, zh_keywords="矮桌", ja_keywords="")
check("父体只返回一次", len(res) == 1, str(len(res)))
check("children 是全部子体（不是只有命中的那个）",
      len(res[0]["children"]) == 3, str(len(res[0]["children"])))
check("child_count 一致", res[0]["child_count"] == 3, str(res[0]["child_count"]))
check("avg_price 按全部子体均价", res[0]["avg_price"] == 6000.0, str(res[0]["avg_price"]))
check("product_name 取第一个非空中文名", res[0]["product_name"] == "矮桌", res[0]["product_name"])

print("\n[6] 脏数据与边界")
rows = [
    row(parent="p1", msku="", asin="", title="ローテーブル", zh="矮桌"),
    row(parent="p1", msku="m2", asin="B0AAAAAAAA", title="ローテーブル", zh="矮桌"),
    row(parent="", msku="m3", asin="", title="ローテーブル", zh="矮桌"),
]
res = match_parents(rows, {}, zh_keywords="", ja_keywords="ローテーブル")
check("没有父 SKU 的行被丢掉", len(res) == 1, str(len(res)))
check("MSKU/ASIN 都空的子体不进 children",
      [c["msku"] for c in res[0]["children"]] == ["m2"],
      str([c["msku"] for c in res[0]["children"]]))

print("\n[7] 跨店铺同名父体不合并")
rows = [
    row(shop="s1", parent="abc", msku="m1", title="ローテーブル", zh="矮桌"),
    row(shop="s2", parent="abc", msku="m2", title="ローテーブル", zh="矮桌"),
]
res = match_parents(rows, {"s1": "A店", "s2": "B店"}, zh_keywords="矮桌")
check("同名父体按店铺分成两条", len(res) == 2, str(len(res)))
check("店铺名带上", {r["shop_name"] for r in res} == {"A店", "B店"},
      str({r["shop_name"] for r in res}))

print("\n[8] 排序与 limit")
rows = []
for shop, parent, n in [("s2", "b1", 2), ("s1", "a2", 1), ("s1", "a1", 5)]:
    for i in range(n):
        rows.append(row(shop=shop, parent=parent, msku=f"{parent}-{i}",
                        title="ローテーブル", zh="矮桌"))
res = match_parents(rows, {"s1": "A店", "s2": "B店"}, zh_keywords="矮桌")
check("店铺升序 → 子体数降序",
      [(r["shop_id"], r["parent_sku"]) for r in res] == [("s1", "a1"), ("s1", "a2"), ("s2", "b1")],
      str([(r["shop_id"], r["parent_sku"]) for r in res]))
check("limit 生效", len(match_parents(rows, {}, zh_keywords="矮桌", limit=2)) == 2)

print("\n[9] 统计摘要")
res = match_parents(rows, {"s1": "A店", "s2": "B店"}, zh_keywords="矮桌")
s = build_category_summary(res)
check("父体数 / 子体数 / 店铺数",
      (s["parents"], s["children"], s["shops"]) == (3, 8, 2), str(s))
check("空结果摘要全 0",
      build_category_summary([]) == {"parents": 0, "shops": 0, "children": 0, "empty": 0})

print("\n[10] 大小写与空格容错")
rows = [row(parent="p1", msku="m1", title="LOW TABLE Acrylic", zh="矮桌")]
check("英文词大小写不敏感",
      len(match_parents(rows, {}, ja_keywords="low table")) == 1)
check("词前后空格被清掉",
      len(match_parents(rows, {}, ja_keywords="  low table  ")) == 1)

print("\n[11] 标题检索词（空格也当分隔符，只查日文原标题）")
check("空格分隔「ちゃぶ台 座卓」",
      parse_title_terms("ちゃぶ台 座卓") == ["ちゃぶ台", "座卓"],
      str(parse_title_terms("ちゃぶ台 座卓")))
check("逗号 / 换行也能切",
      parse_title_terms("ローテーブル,ちゃぶ台\n座卓") == ["ローテーブル", "ちゃぶ台", "座卓"],
      str(parse_title_terms("ローテーブル,ちゃぶ台\n座卓")))
check("重复词去重", parse_title_terms("ちゃぶ台 ちゃぶ台,座卓") == ["ちゃぶ台", "座卓"])
title_rows = [
    row(parent="p1", msku="m1", title="FryWare ちゃぶ台 大きめ", zh="矮桌"),
    row(parent="p2", msku="m2", title="木製 座卓 ローテーブル", zh="桌子"),
    row(parent="p3", msku="m3", title="ダイニングテーブル", zh="矮桌"),
]
tres = match_parents(title_rows, {}, ja_keywords=parse_title_terms("ちゃぶ台 座卓"))
check("两个标题词各命中一个父体", [r["parent_sku"] for r in tres] == ["p1", "p2"],
      str([r["parent_sku"] for r in tres]))
check("中文名叫矮桌但标题没词的不入选", all(r["parent_sku"] != "p3" for r in tres))
check("命中词分别记录在 hit_ja",
      [r["hit_ja"] for r in tres] == [["ちゃぶ台"], ["座卓"]],
      str([r["hit_ja"] for r in tres]))

print(f"\n结果：PASS {OK}  FAIL {FAIL}")
sys.exit(1 if FAIL else 0)
