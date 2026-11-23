# -*- coding: utf-8 -*-
"""v2.14 验收测试：父 SKU 出单量 / 历史广告花费。

只测纯逻辑，不碰网络：
  1. 日期区间换算（近 N 天、边界钳制）
  2. 父 ASIN → 父 SKU 映射（大小写、单体兜底、未映射行丢弃）
  3. 同一父 SKU 命中多行时累加而不是覆盖
  4. 汇总口径：零出单 / 烧钱无单 / 浪费金额
  5. 数值兜底（None / "" / 非法字符串 → 0）
  6. 取消单：有订单但被买家取消时，销量为 0 但必须留痕
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import datetime  # noqa: E402

import core.product_sales as ps  # noqa: E402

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
print("v2.14 验收：出单量 / 历史广告花费")
print("=" * 78)

# ---------------------------------------------------------------- 1. 日期区间
print("\n[1] 日期区间换算")
today = datetime.date(2026, 11, 23)
s, e = ps.resolve_range(90, today)
check("近 90 天含当天", (s, e) == ("2026-08-26", "2026-11-23"), f"{s} ~ {e}")
check("近 1 天 = 当天", ps.resolve_range(1, today) == ("2026-11-23", "2026-11-23"))
check("0 天钳到 1 天", ps.resolve_range(0, today) == ("2026-11-23", "2026-11-23"))
check("超 365 钳到 365 天",
      ps.resolve_range(999, today)[0] == "2025-11-24",
      ps.resolve_range(999, today)[0])
check("None 走默认 90 天", ps.resolve_range(None, today) == (s, e))

# ---------------------------------------------------------------- 2. 映射
print("\n[2] 父 ASIN → 父 SKU 映射")

ROWS = [
    # 正常：父 ASIN 大写，映射表里也大写
    {"parentAsin": "B0AAA", "asin": "B0AAA", "productTotalNumThis": 5,
     "orderNumThis": 4, "adCostThis": 1000.5, "adClicksThis": 30,
     "adTotalSalesThis": 9000.0, "sessionsThis": 50},
    # 大小写不一致：映射表里是小写 asin，也要能命中
    {"parentAsin": "b0bbb", "asin": "b0bbb", "productTotalNumThis": 0,
     "orderNumThis": 0, "adCostThis": 250.0, "adClicksThis": 8,
     "adTotalSalesThis": 0.0, "sessionsThis": 10},
    # 单体商品：parentAsin 为空，退回 asin
    {"parentAsin": None, "asin": "B0CCC", "productTotalNumThis": 2,
     "orderNumThis": 2, "adCostThis": 0, "adClicksThis": 0,
     "adTotalSalesThis": 0.0, "sessionsThis": 3},
    # 映射表里没有 → 丢弃
    {"parentAsin": "B0ZZZ", "asin": "B0ZZZ", "productTotalNumThis": 99,
     "orderNumThis": 99, "adCostThis": 99999, "adClicksThis": 999,
     "adTotalSalesThis": 0.0, "sessionsThis": 999},
]

MAP = {"B0AAA": "hua001", "B0BBB": "hua002", "B0CCC": "hua003"}
m = ps.build_metrics(ROWS, MAP)

check("命中 3 个父 SKU（未映射的丢弃）", len(m) == 3, str(sorted(m)))
check("正常映射", m.get("hua001", {}).get("qty") == 5)
check("小写 ASIN 也能命中", m.get("hua002", {}).get("qty") == 0)
check("单体退回 asin", m.get("hua003", {}).get("qty") == 2)
check("未映射不出现", "hua999" not in m and len(m) == 3)
check("花费保留两位", m["hua001"]["ad_cost"] == 1000.5)
check("记录 parent_asin", m["hua003"]["parent_asin"] == "B0CCC")

# ---------------------------------------------------------------- 3. 累加
print("\n[3] 同一父 SKU 命中多行时累加")
ROWS2 = [
    {"parentAsin": "B0AAA", "productTotalNumThis": 1, "orderNumThis": 1,
     "adCostThis": 100, "adClicksThis": 5, "adTotalSalesThis": 500,
     "sessionsThis": 10},
    # 同一父 ASIN 出现第二行（接口异常 / 多市场）
    {"parentAsin": "B0AAA", "productTotalNumThis": 2, "orderNumThis": 1,
     "adCostThis": 250, "adClicksThis": 7, "adTotalSalesThis": 800,
     "sessionsThis": 20},
]
m2 = ps.build_metrics(ROWS2, {"B0AAA": "hua001"})
e = m2["hua001"]
check("销量累加", e["qty"] == 3, str(e["qty"]))
check("订单累加", e["orders"] == 2, str(e["orders"]))
check("花费累加（不覆盖）", e["ad_cost"] == 350.0, str(e["ad_cost"]))
check("点击累加", e["ad_clicks"] == 12, str(e["ad_clicks"]))
check("命中行数记录", e["rows"] == 2, str(e["rows"]))

# ---------------------------------------------------------------- 4. 汇总
print("\n[4] 汇总口径")
SUM_MAP = {
    "hua001": {"qty": 5, "ad_cost": 1000.0},     # 有单
    "hua002": {"qty": 0, "ad_cost": 250.0},      # 零单 + 烧钱
    "hua003": {"qty": 0, "ad_cost": 0.0},        # 零单不烧钱
    "hua004": {"qty": 2, "ad_cost": 0.0},        # 有单不烧钱
    "hua005": {"qty": 0, "ad_cost": 750.0},      # 零单 + 烧钱
}
summ = ps.summarize(SUM_MAP)
check("总数", summ["total"] == 5, str(summ["total"]))
check("零出单 3 个", summ["zero_qty"] == 3, str(summ["zero_qty"]))
check("烧钱无单 2 个", summ["burn_no_sale"] == 2, str(summ["burn_no_sale"]))
check("浪费金额只算烧钱无单", summ["wasted_cost"] == 1000.0, str(summ["wasted_cost"]))
check("总花费含全部", summ["total_cost"] == 2000.0, str(summ["total_cost"]))
check("空数据不报错", ps.summarize({})["total"] == 0)

# ---------------------------------------------------------------- 5. 兜底
print("\n[5] 数值兜底")
check("None → 0", ps._num(None) == 0)
check("空串 → 0", ps._num("") == 0)
check("非法串 → 0", ps._num("abc") == 0)
check("字符串数字可解析", ps._num("415") == 415)
check("int 转换", ps._num("415", int) == 415)

BAD = [{"parentAsin": "B0AAA", "productTotalNumThis": None, "orderNumThis": "",
        "adCostThis": "x", "adClicksThis": None, "adTotalSalesThis": "",
        "sessionsThis": None}]
mb = ps.build_metrics(BAD, {"B0AAA": "hua001"})
check("脏数据全按 0 计", mb["hua001"]["qty"] == 0 and mb["hua001"]["ad_cost"] == 0,
      str(mb["hua001"]))

# ---------------------------------------------------------------- 6. 取消单
print("\n[6] 取消单（有订单但被买家取消）")
# 亚马逊口径：被取消的订单不计入销量，只在 cancelOrderNumThis 里留痕。
# 现场案例：tt1 一年内只有一笔 249-3141517-0325446，状态 Canceled，
# 报表 productTotalNumThis=0 / cancelOrderNumThis=1 —— 必须标出来，
# 否则用户会以为「明明出过单，工具却没读到」。
CANCEL_ROWS = [
    {"parentAsin": "B0CXL", "productTotalNumThis": 0, "orderNumThis": 0,
     "cancelOrderNumThis": 1, "cancelOrderNumRateThis": 100.0, "adCostThis": 1430.45},
    {"parentAsin": "B0MIX", "productTotalNumThis": 2, "orderNumThis": 2,
     "cancelOrderNumThis": 1, "adCostThis": 50.0},
    {"parentAsin": "B0PURE", "productTotalNumThis": 3, "orderNumThis": 3,
     "adCostThis": 0.0},
]
mc = ps.build_metrics(CANCEL_ROWS, {"B0CXL": "tt1", "B0MIX": "hua001", "B0PURE": "hua002"})
check("取消单数被记录", mc["tt1"]["cancelled"] == 1, str(mc["tt1"]["cancelled"]))
check("取消单不计入销量", mc["tt1"]["qty"] == 0, str(mc["tt1"]["qty"]))
check("取消单不计入订单数", mc["tt1"]["orders"] == 0, str(mc["tt1"]["orders"]))
check("有单也有取消时销量照算", mc["hua001"]["qty"] == 2, str(mc["hua001"]["qty"]))
check("有单也有取消时取消数独立", mc["hua001"]["cancelled"] == 1, str(mc["hua001"]["cancelled"]))
check("字段缺失按 0", mc["hua002"]["cancelled"] == 0, str(mc["hua002"]["cancelled"]))

summ2 = ps.summarize(mc)
check("零单只算真正 0 件的那个", summ2["zero_qty"] == 1, str(summ2["zero_qty"]))
check("有取消单 1 个", summ2["cancelled_only"] == 1, str(summ2["cancelled_only"]))
check("取消单合计 2 笔", summ2["cancelled_total"] == 2, str(summ2["cancelled_total"]))
check("有单也有取消的父体不算零单",
      "hua001" not in [k for k, v in mc.items() if v["qty"] <= 0])
check("无取消字段时汇总不报错",
      ps.summarize({"x": {"qty": 0, "ad_cost": 0}})["cancelled_only"] == 0)

# ---------------------------------------------------------------- 7. 订单口径
print("\n[7] 订单口径（下单即算，排除取消）")


def _order(status, items):
    return {"orderStatus": status, "orderItemVoList": [
        {"asin": a, "sellerSku": s, "parentAsin": p, "quantityOrdered": q}
        for a, s, p, q in items
    ]}


ORDERS = [
    _order("Shipped", [("B0KID1", "tt1-上-12mm", "B0PAR", 2)]),
    _order("Unshipped", [("B0KID2", "tt1-下-16mm", "B0PAR", 1)]),
    _order("Canceled", [("B0KID3", "tt1-下-12mm", "B0PAR", 5)]),
    # 商品重上架：子 ASIN 不在库里，父 ASIN 也是旧的，只剩 sellerSku 能认
    _order("Shipped", [("B0OLD1", "rs122-80*50*80cm-A", "B0OLDPAR", 1)]),
    _order("Shipped", [("B0OLD2", "rs122-70*40*80cm-A", "B0OLDPAR", 1)]),
    # 前缀陷阱：rs12 不能抢走 rs122 的单
    _order("Shipped", [("B0OLD3", "rs1221-xx", "B0OLDPAR", 1)]),
]
om, st = ps.build_order_metrics(
    ORDERS,
    {"B0KID1": "tt1", "B0KID2": "tt1"},
    msku_to_parent={"TT1-上-12MM": "tt1"},
    parent_asin_to_sku={"B0PAR": "tt1", "RS122": "rs122", "RS12": "rs12"},
)
check("未发货也算出单", om["tt1"]["qty"] == 3, str(om["tt1"]["qty"]))
check("订单数按笔算", om["tt1"]["orders"] == 2, str(om["tt1"]["orders"]))
check("取消单不计入件数", om["tt1"]["qty"] == 3)
check("取消单单独计数", om["tt1"]["cancelled"] == 1, str(om["tt1"]["cancelled"]))
check("未发货件数单独标记", om["tt1"]["pending"] == 1, str(om["tt1"]["pending"]))
check("重上架订单靠 sellerSku 归到父体", om.get("rs122", {}).get("qty") == 2,
      str(om.get("rs122")))
check("最长前缀优先，rs12 不吃 rs1221", "rs12" not in om, str(list(om)))
check("无法归属的订单被统计", st["unmapped_orders"] == 1, str(st))

MULTI = [_order("Shipped", [("B0KID1", "a", "B0PAR", 1), ("B0KID2", "b", "B0PAR", 1)])]
om2, _ = ps.build_order_metrics(MULTI, {"B0KID1": "tt1", "B0KID2": "tt1"})
check("同一单两个子体只算 1 笔订单", om2["tt1"]["orders"] == 1, str(om2["tt1"]))
check("同一单两个子体件数累加", om2["tt1"]["qty"] == 2, str(om2["tt1"]["qty"]))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
