# -*- coding: utf-8 -*-
"""v2.26 验收测试：广告组合客单价排名与批量改名。

只测纯逻辑，不碰网络、不写数据库：
  1. 旧排名剥离（含叠加排名、年份误判）
  2. 活动名结构化拆解（日期段锚定、尾缀保留、非规范名降级）
  3. 新名字合成与补零
  4. 父体客单价中位数（0 价 / 非在售 / 空价）
  5. 组合内排名（中位数降序 → 开启时间降序 → 父 SKU 升序）
  6. 异常识别（多父体 / 大杂烩 / 未识别 / 无价格）与「无变化」
  7. 重名 / 超长 / 可提交判定
  8. 广告商品 SKU → 父 SKU（精确 + 前缀兜底）
  9. 执行改名（成功 / 失败 / 前置校验）与日志落库（打桩）
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import core.portfolio_rename as prn  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


print("=" * 78)
print("v2.26 验收：广告组合客单价排名与批量改名")
print("=" * 78)

# ---------------------------------------------------------------- 1. 剥旧排名
print("\n[1] 旧排名剥离")
check("单个排名", prn.strip_rank("1_lyl26_手推车") == ("1", "lyl26_手推车"))
check("叠加排名一次剥干净", prn.strip_rank("3_1_lyl26_手推车") == ("3", "lyl26_手推车"))
check("三层叠加", prn.strip_rank("9_3_1_abc_x") == ("9", "abc_x"))
check("没有排名", prn.strip_rank("lyl26_手推车") == ("", "lyl26_手推车"))
check("空串", prn.strip_rank("") == ("", ""))
check("年份不当排名", prn.strip_rank("2026_某活动") == ("", "2026_某活动"))
check("排名后无内容", prn.strip_rank("12_") == ("12", ""))
check("数字不是前缀不剥", prn.strip_rank("1lyl26_手推车") == ("", "1lyl26_手推车"))

# ---------------------------------------------------------------- 2. 名称拆解
print("\n[2] 活动名拆解")
p = prn.parse_name("zln105_桌子_老品出单再投放_20261204", "zln105")
check("标准名 structured", p["structured"] is True)
check("标准名 SKU", p["sku"] == "zln105")
check("标准名 品名", p["product"] == "桌子", p["product"])
check("标准名 隶属于", p["belongs"] == "老品出单再投放")
check("标准名 日期", p["date"] == "20261204")
check("标准名 无尾缀", p["suffix"] == "")

p = prn.parse_name("1_lyl26_手推车_老品出单再投放_20261210", "lyl26")
check("带排名也能拆", p["rank"] == "1" and p["sku"] == "lyl26" and p["structured"] is True)

p = prn.parse_name("mj1010_柜子 展示架_高客单_20261014-重开1", "mj1010")
check("日期后尾缀保留", p["suffix"] == "-重开1", p["suffix"])
check("品名含空格", p["product"] == "柜子 展示架", p["product"])

p = prn.parse_name("zln254_厨房置物架_自动_老品出单再投放_20260805_重开2", "zln254")
check("尾缀在日期后单独一段", p["suffix"] == "_重开2", p["suffix"])
check("品名里的下划线段保留", p["product"] == "厨房置物架_自动", p["product"])

p = prn.parse_name("zln215-不锈钢网3-20260824-17:02:30_31 复制 3")
check("横杠命名不结构化", p["structured"] is False)
p = prn.parse_name("不锈钢厨房作业台组 - 2026/5/28 17:44:17.516")
check("无 SKU 不结构化", p["structured"] is False)
p = prn.parse_name("厨房置物架_20260805")
check("首段是品名不结构化", p["structured"] is False)
p = prn.parse_name("2026_某活动_20260101")
check("首段是年份不结构化", p["structured"] is False)

check("name_sku 取开头", prn.name_sku("zln016-水槽-20260317") == "zln016")
check("name_sku 中文名取不到", prn.name_sku("不锈钢厨房作业台组 - 2026/5/28") == "")
check("looks_like_sku 认父体", prn.looks_like_sku("hyy0022", "hyy0022") is True)
check("looks_like_sku 拒中文", prn.looks_like_sku("厨房置物架") is False)

# ---------------------------------------------------------------- 3. 名字合成
print("\n[3] 新名字合成")
check("补零 2 位", prn.compose_name(1, 2, "lyl26", "手推车", "老品出单再投放", "20261210")
      == "01_lyl26_手推车_老品出单再投放_20261210")
check("不补零", prn.compose_name(7, 1, "abc", "桌", "组", "20260101") == "7_abc_桌_组_20260101")
check("补零 3 位", prn.compose_name(5, 3, "abc", "桌", "组", "20260101") == "005_abc_桌_组_20260101")
check("尾缀直接接日期", prn.compose_name(1, 1, "abc", "桌", "组", "20260101", "-重开1")
      == "1_abc_桌_组_20260101-重开1")
check("空品名跳过", prn.compose_name(1, 1, "abc", "", "组", "20260101") == "1_abc_组_20260101")
check("空隶属于跳过", prn.compose_name(1, 1, "abc", "桌", "", "20260101") == "1_abc_桌_20260101")
check("补零位数 9", prn.rank_width(9) == 1)
check("补零位数 10", prn.rank_width(10) == 2)
check("补零位数 99", prn.rank_width(99) == 2)
check("补零位数 100", prn.rank_width(100) == 3)
check("补零位数 0", prn.rank_width(0) == 1)

# ---------------------------------------------------------------- 4. 中位数
print("\n[4] 父体客单价中位数")
rows = [
    {"parent_sku": "a", "price": 100, "online_status": "online_amazon", "clean_zh_name": "甲"},
    {"parent_sku": "a", "price": 300, "online_status": "online_amazon"},
    {"parent_sku": "a", "price": 200, "online_status": "online_amazon"},
    {"parent_sku": "a", "price": 0, "online_status": "online_amazon"},      # 0 价剔除
    {"parent_sku": "a", "price": 999, "online_status": "Inactive"},         # 停售剔除
    {"parent_sku": "b", "price": 500, "online_status": "", "clean_zh_name": "乙"},
    {"parent_sku": "c", "price": 0, "online_status": "online_amazon"},
    {"parent_sku": "", "price": 777, "online_status": "online_amazon"},     # 无父体跳过
]
stats = prn.parent_stats(rows)
check("中位数正确（100/200/300 → 200）", stats["a"]["median"] == 200.0, str(stats["a"]))
check("剔除 0 价与停售", stats["a"]["count"] == 3, str(stats["a"]))
check("子体总数仍统计", stats["a"]["children"] == 5)
check("剔除条数", stats["a"]["skipped"] == 2)
check("词库品名带出", stats["a"]["name"] == "甲")
check("空状态保留", stats["b"]["median"] == 500.0)
check("全无有效价 → None", stats["c"]["median"] is None)
check("空父体跳过", "" not in stats)
check("空输入", prn.parent_stats([]) == {})

# ---------------------------------------------------------------- 5/6. 排名与异常
print("\n[5] 组合内排名")
stats2 = {
    "aaa": {"median": 3000.0, "count": 2, "children": 2, "skipped": 0, "name": "甲"},
    "bbb": {"median": 3000.0, "count": 2, "children": 2, "skipped": 0, "name": "乙"},
    "ccc": {"median": 1200.0, "count": 2, "children": 2, "skipped": 0, "name": "丙"},
    "ddd": {"median": None, "count": 0, "children": 2, "skipped": 2, "name": "丁"},
    "zzz": {"median": 5000.0, "count": 1, "children": 1, "skipped": 0, "name": "子"},
}
camps = [
    {"campaignId": "c1", "id": "i1", "name": "aaa_甲_组一_20260101", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "c2", "id": "i2", "name": "1_bbb_乙_组一_20260301", "state": "enabled",
     "startDate": "2026-03-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "c3", "id": "i3", "name": "ccc-丙-20260201", "state": "paused",
     "startDate": "2026-02-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "c4", "id": "i4", "name": "ddd_丁_组一_20260101", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "c5", "id": "i5", "name": "aaa_甲_组二_20260101", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P2", "portfolioName": "组二"},
]
parent_of = {"c1": ["aaa"], "c2": ["bbb"], "c3": ["ccc"], "c4": ["ddd"], "c5": ["aaa"]}
plan = prn.build_plan(camps, parent_of, stats2, {"P1": "组一", "P2": "组二"}, today="20261210")
by_cid = {r["campaign_id"]: r for r in plan}

check("并列时开启时间新的排前面", by_cid["c2"]["rank"] == 1, str(by_cid["c2"]["rank"]))
check("并列时旧的顺延", by_cid["c1"]["rank"] == 2, str(by_cid["c1"]["rank"]))
check("中位数低的排后面", by_cid["c3"]["rank"] == 3, str(by_cid["c3"]["rank"]))
check("无中位数不参与排名", by_cid["c4"]["rank"] == 0)
check("另一组合独立从 1 开始", by_cid["c5"]["rank"] == 1, str(by_cid["c5"]["rank"]))
check("排名不跳号", sorted(r["rank"] for r in plan if r["rank"]) == [1, 1, 2, 3])
check("新名字带上排名", by_cid["c1"]["new_name"] == "2_aaa_甲_组一_20260101", by_cid["c1"]["new_name"])
check("无中位数的行没有新名字", by_cid["c4"]["new_name"] == "")
check("无中位数标原因", "中位数" in by_cid["c4"]["skip_reason"], by_cid["c4"]["skip_reason"])
check("无中位数不可勾选", by_cid["c4"]["selectable"] is False)
check("能排名的可勾选", by_cid["c1"]["selectable"] is True)
check("问题项沉到最后", plan[-1]["campaign_id"] == "c4", plan[-1]["campaign_id"])

print("\n[6] 补零按组合活动总数")
many = []
stats3 = {f"p{i:02d}": {"median": float(i), "count": 1, "children": 1, "skipped": 0, "name": ""}
          for i in range(10)}
for i in range(10):
    many.append({
        "campaignId": f"x{i}", "id": f"y{i}", "name": f"p{i:02d}_品_组_20260101",
        "state": "enabled", "startDate": "2026-01-01",
        "portfolioId": "PA", "portfolioName": "组",
    })
parent_many = {f"x{i}": [f"p{i:02d}"] for i in range(10)}
plan3 = prn.build_plan(many, parent_many, stats3, {"PA": "组"}, today="20260101")
names = sorted(r["new_name"] for r in plan3)
check("10 条活动补到 2 位", names[0].startswith("01_"), names[0])
check("最大排名是 10", any(n.startswith("10_") for n in names), names[-1])
check("排名连续 1..10", sorted(r["rank"] for r in plan3) == list(range(1, 11)))

print("\n[7] 异常识别")
anom = [
    {"campaignId": "m1", "id": "j1", "name": "aaa_甲_组_20260101", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "m2", "id": "j2", "name": "zln大杂烩6", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "m3", "id": "j3", "name": "bbb_乙_组_20260101", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "m4", "id": "j4", "name": "zln016-水槽-20260317", "state": "enabled",
     "startDate": "2026-03-17", "portfolioId": "P1", "portfolioName": "组一"},
    {"campaignId": "m5", "id": "j5", "name": "无父体活动", "state": "enabled",
     "startDate": "2026-01-01", "portfolioId": "P1", "portfolioName": "组一"},
]
parent_anom = {
    "m1": ["aaa"],
    "m2": [f"k{i}" for i in range(6)],       # 6 个父体 → 大杂烩
    "m3": ["bbb", "bbb2"],                   # 2 个父体 → 需人工确认
    "m4": [],                                # 商品库里没有 zln016
    "m5": [],
}
plan4 = prn.build_plan(anom, parent_anom, stats2, {"P1": "组一"}, today="20260101")
by4 = {r["campaign_id"]: r for r in plan4}
check("大杂烩识别", "大杂烩" in by4["m2"]["skip_reason"], by4["m2"]["skip_reason"])
check("大杂烩记录父体数", by4["m2"]["parent_count"] == 6)
check("大杂烩不可勾选", by4["m2"]["selectable"] is False)
check("多父体提示人工确认", "需人工确认" in by4["m3"]["skip_reason"], by4["m3"]["skip_reason"])
check("多父体不可勾选", by4["m3"]["selectable"] is False)
check("未识别父体提示同步商品", "zln016" in by4["m4"]["skip_reason"], by4["m4"]["skip_reason"])
check("完全没线索时的提示", by4["m5"]["skip_reason"] == "未识别到父 SKU", by4["m5"]["skip_reason"])
check("正常行不受影响", by4["m1"]["ok"] is True)
check("问题项数量", prn.summarize(plan4)["total"] - prn.summarize(plan4)["ranked"] == 4)

print("\n[8] 无变化 / 保留原名日期 / 兜底字段")
same = [{"campaignId": "s1", "id": "k1", "name": "1_aaa_甲_组一_20260101",
         "state": "enabled", "startDate": "2026-01-01",
         "portfolioId": "P1", "portfolioName": "组一"}]
plan5 = prn.build_plan(same, {"s1": ["aaa"]}, stats2, {"P1": "组一"}, today="20260101")
check("算出来和原名一致 → 无变化", plan5[0]["unchanged"] is True, plan5[0]["new_name"])
check("无变化不可勾选", plan5[0]["selectable"] is False)

keep = [{"campaignId": "s2", "id": "k2", "name": "aaa_甲_组一_20250101",
         "state": "enabled", "startDate": "2026-09-09",
         "portfolioId": "P1", "portfolioName": "组一"}]
p_keep = prn.build_plan(keep, {"s2": ["aaa"]}, stats2, {"P1": "组一"},
                        keep_old_date=True, today="20260101")
p_new = prn.build_plan(keep, {"s2": ["aaa"]}, stats2, {"P1": "组一"},
                       keep_old_date=False, today="20260101")
check("保留原名日期", p_keep[0]["new_name"].endswith("_20250101"), p_keep[0]["new_name"])
check("默认用开启日期", p_new[0]["new_name"].endswith("_20260909"), p_new[0]["new_name"])

noisy = [{"campaignId": "s3", "id": "k3", "name": "zzz_子_高客单_自动_20260101",
          "state": "enabled", "startDate": "2026-01-01",
          "portfolioId": "P1", "portfolioName": "高客单"}]
plan6 = prn.build_plan(noisy, {"s3": ["zzz"]}, stats2, {"P1": "高客单"}, today="20260101")
check("隶属于用组合名兜底", plan6[0]["belongs"] == "高客单", plan6[0]["belongs"])
check("品名里不重复组合名", plan6[0]["new_name"] == "1_zzz_子_高客单_20260101", plan6[0]["new_name"])

nofallback = [{"campaignId": "s4", "id": "k4", "name": "自动_20260101",
               "state": "enabled", "startDate": "2026-01-01",
               "portfolioId": "P1", "portfolioName": "组一"}]
plan7 = prn.build_plan(nofallback, {"s4": ["ccc"]}, stats2, {"P1": "组一"}, today="20260101")
check("名字里抽不出品名时走本地词库", plan7[0]["product_name"] == "丙", plan7[0]["product_name"])

# ---------------------------------------------------------------- 9. 冲突
print("\n[9] 重名 / 超长 / 可提交")
crow = [
    {"ok": True, "new_name": "1_abc_桌_组_20260101", "selectable": False},
    {"ok": True, "new_name": "1_abc_桌_组_20260101", "selectable": False},
    {"ok": True, "new_name": "2_def_椅_组_20260101", "selectable": False},
]
prn.mark_conflicts(crow, [])
check("本批内部重名被标记", crow[0]["conflict"] != "" and crow[1]["conflict"] != "")
check("内部重名不可提交", crow[0]["selectable"] is False)
check("不冲突的可提交", crow[2]["selectable"] is True)

crow2 = [{"ok": True, "new_name": "1_abc_桌_组_20260101", "selectable": False}]
prn.mark_conflicts(crow2, ["1_ABC_桌_组_20260101"])
check("同店铺已有同名（忽略大小写）", "同名" in crow2[0]["conflict"], crow2[0]["conflict"])
check("同店铺重名不可提交", crow2[0]["selectable"] is False)

crow3 = [{"ok": True, "new_name": "x" * (prn.NAME_MAX_LEN + 1), "selectable": False}]
prn.mark_conflicts(crow3, [])
check("超长被标记", "128" in crow3[0]["conflict"], crow3[0]["conflict"])

crow4 = [{"ok": False, "new_name": "", "selectable": False}]
prn.mark_conflicts(crow4, [])
check("异常行始终不可提交", crow4[0]["selectable"] is False)

# ---------------------------------------------------------------- 10. 父体映射
print("\n[10] 广告商品 SKU → 父 SKU")
pmap = {"zln196": ["zln196-100*50*80cm-A"], "hyy0022": ["131--hyy0022--1239"]}
ads = [
    {"campaignId": "k1", "sku": "zln196-100*50*80cm-A"},        # 精确匹配
    {"campaignId": "k2", "sku": "zln196-红-60cm"},              # 前缀兜底
    {"campaignId": "k3", "sku": "131--hyy0022--1239"},          # 精确匹配
    {"campaignId": "k4", "sku": "unknown-1"},                   # 认不出
    {"campaignId": "k5", "sku": "zln196-A"},
    {"campaignId": "k5", "sku": "hyy0022-B"},                   # 同一活动两个父体
]
mapped = prn.map_parents(ads, pmap)
check("精确匹配", mapped["k1"] == ["zln196"], str(mapped.get("k1")))
check("前缀兜底", mapped["k2"] == ["zln196"], str(mapped.get("k2")))
check("中间带 SKU 的 MSKU 精确匹配", mapped["k3"] == ["hyy0022"], str(mapped.get("k3")))
check("认不出的不产生父体", "k4" not in mapped)
check("多父体聚成两个", mapped["k5"] == ["hyy0022", "zln196"], str(mapped.get("k5")))
check("空输入", prn.map_parents([], pmap) == {})
check("前缀函数命中", prn.parent_by_sku_prefix("ZLN196-A", {"ZLN196": "zln196"}) == "zln196")
check("前缀函数不误判长 SKU", prn.parent_by_sku_prefix("ZLN0161-X", {"ZLN016": "zln016"}) == "")
check("前缀函数无分隔符返回空", prn.parent_by_sku_prefix("ZLN196A", {"ZLN196": "zln196"}) == "")

# ---------------------------------------------------------------- 11. 执行
print("\n[11] 执行改名")
LOGS = []
_orig_log = prn.log_write
_orig_rename = prn.sf.rename_campaigns if hasattr(prn, "sf") else None
prn.log_write = lambda *a, **kw: LOGS.append(a)

import core.sellfox_client as sfc  # noqa: E402
_orig_call = sfc.rename_campaigns


def _fake_rename(shop_id, items, interval_sec=0.3):
    success, failed = [], []
    for it in items:
        if "BAD" in it["name"]:
            failed.append({**it, "ok": False, "error": "对象不存在"})
        else:
            success.append({**it, "ok": True, "error": ""})
    return {"ok": not failed, "total": len(items), "success": success,
            "failed": failed, "results": success + failed}


sfc.rename_campaigns = _fake_rename
try:
    res = prn.apply_renames("100001", [
        {"campaign_id": "c1", "internal_id": "i1", "old_name": "old1", "new_name": "new1"},
        {"campaign_id": "c2", "internal_id": "i2", "old_name": "old2", "new_name": "BAD_new"},
        {"campaign_id": "c3", "internal_id": "", "old_name": "old3", "new_name": "new3"},
        {"campaign_id": "c4", "internal_id": "i4", "old_name": "old4", "new_name": "old4"},
        {"campaign_id": "c5", "internal_id": "i5", "old_name": "old5", "new_name": "x" * 200},
        {"campaign_id": "c6", "internal_id": "i6", "old_name": "old6", "new_name": ""},
    ], batch_id="BT1")
    check("整体 ok=False（有失败）", res["ok"] is False)
    check("成功 1 条", len(res["success"]) == 1, str(res["success"]))
    check("失败 5 条", len(res["failed"]) == 5, str(len(res["failed"])))
    errs = {f["campaign_id"]: f["error"] for f in res["failed"]}
    check("接口失败带原文", errs.get("c2") == "对象不存在", str(errs.get("c2")))
    check("缺内部 ID 被拦", "内部 ID" in errs.get("c3", ""), str(errs.get("c3")))
    check("同名被拦", "一致" in errs.get("c4", ""), str(errs.get("c4")))
    check("超长被拦", "128" in errs.get("c5", ""), str(errs.get("c5")))
    check("空名被拦", "为空" in errs.get("c6", ""), str(errs.get("c6")))
    check("日志逐条落库", len(LOGS) == 6, str(len(LOGS)))
    check("日志带批次号", all(row[0] == "BT1" for row in LOGS))
    check("成功日志状态", any(row[6] == "success" for row in LOGS))
    check("失败日志状态", sum(1 for row in LOGS if row[6] == "failed") == 5)

    LOGS.clear()
    res2 = prn.apply_renames("100001", [
        {"campaign_id": "d1", "internal_id": "j1", "old_name": "a", "new_name": "b"},
    ], batch_id="BT2")
    check("全成功 ok=True", res2["ok"] is True, str(res2))
    check("批次号透传", res2["batch_id"] == "BT2")

    res3 = prn.apply_renames("100001", [], batch_id="BT3")
    check("空列表不报错", res3["ok"] is True and res3["total"] == 0)
    check("空列表仍给批次号", res3["batch_id"] == "BT3")
finally:
    sfc.rename_campaigns = _orig_call
    prn.log_write = _orig_log

print("\n[12] 改名接口单条封装")
_calls = []


def _fake_post_form(url, body, timeout=60):
    _calls.append({"url": url, "body": body})
    if body.get("name") == "boom":
        raise RuntimeError("网络炸了")
    if body.get("name") == "bad":
        return {"code": 360000, "msg": "对象不存在", "data": None}
    return {"code": 0, "msg": "success", "data": None}


_orig_post_form = sfc.post_form
sfc.post_form = _fake_post_form
try:
    r = sfc.rename_campaign("100001", "camp1", "新名字", internal_id="999")
    check("单条成功", r["ok"] is True, str(r))
    check("走 spCampaign/updateName", _calls[-1]["url"].endswith("/spCampaign/updateName"), _calls[-1]["url"])
    check("入参用内部 id", _calls[-1]["body"]["id"] == "999", str(_calls[-1]["body"]))
    check("入参带 shopId", _calls[-1]["body"]["shopId"] == "100001")
    check("入参带 name", _calls[-1]["body"]["name"] == "新名字")

    r = sfc.rename_campaign("100001", "camp1", "新名字")
    check("缺内部 id 直接拒绝", r["ok"] is False and "内部" in r["error"], str(r))
    check("缺内部 id 不发请求", len(_calls) == 1)

    r = sfc.rename_campaign("100001", "camp1", "bad", internal_id="999")
    check("网关报错带原文", r["ok"] is False and "对象不存在" in r["error"], str(r))

    r = sfc.rename_campaign("100001", "camp1", "boom", internal_id="999")
    check("网络异常降级", r["ok"] is False and "网络炸了" in r["error"], str(r))

    batch = sfc.rename_campaigns("100001", [
        {"campaign_id": "a", "internal_id": "1", "name": "n1", "old_name": "o1"},
        {"campaign_id": "b", "internal_id": "2", "name": "bad", "old_name": "o2"},
    ], interval_sec=0)
    check("批量 ok=False", batch["ok"] is False)
    check("批量成功 1", len(batch["success"]) == 1)
    check("批量失败 1", len(batch["failed"]) == 1)
    check("批量回显旧名", batch["success"][0]["old_name"] == "o1")
finally:
    sfc.post_form = _orig_post_form

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
