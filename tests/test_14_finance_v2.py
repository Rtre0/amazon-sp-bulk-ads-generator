# -*- coding: utf-8 -*-
"""v2.18 验收测试：财务核算双视图（自然月利润 / 结算回款对账）。

只测逻辑与持久化，不碰网络。

  1. 月度行计算：净销售额 / 开票金额（含税可切）/ 净利润 / 利润率
  2. 算不出来的一律 None，绝不按 0 算（没汇率、没权限）
  3. 月度表各列必须加总到「平台净收入」（含积分成本等暗项）
  4. 结算行计算：本期净收入不含期初余额 / 预留金额反推 / 进行中不给假数
  5. 幂等：重新同步**绝不覆盖**手工录入的成本、汇率、备注
  6. 幂等：重新同步**绝不覆盖**出纳录入的汇率、到账、核销状态
  7. 两表互不覆盖（同店同月 vs 结算单各写各的）
  8. 汇总：利润率用总额重算；没权限的店不计入
  9. 结算汇总：一张都没核销时 actual_rmb 给 None
 10. 时间串 ``2026/11/12`` 归一成 ``2026-11-12``
 11. 月份下拉带 has_data，默认补满 36 个月
 12. 结算单三种筛选维度（开始日 / 转账日 / 结束日）
 13. 旧表手动成本迁移：搬走、不覆盖已存在的
"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

# 必须在 import core.* 之前指向临时数据目录，避免污染正式库
_HOME = tempfile.mkdtemp(prefix="finv2-test-")
os.environ["SELLFOX_HOME"] = _HOME

import core.database as db  # noqa: E402
import core.finance as fin  # noqa: E402
import core.finance_v2 as fin2  # noqa: E402
import core.finance_sync_v2 as fs2  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def near(a, b, tol=0.01):
    if a is None or b is None:
        return a is b
    return abs(float(a) - float(b)) <= tol


print("=" * 78)
print("v2.18 验收：财务核算双视图")
print("=" * 78)

db.init_db()

# ---------------------------------------------------------------- 1. 月度行计算
print("\n[1] 月度行计算")
row = {"gross_sales": 1000000, "refunds": -20000, "sales_tax": 100000,
       "net_revenue": 700000, "exchange_rate": 0.05,
       "purchase_cost": 8000, "shipping_cost": 1500, "other_cost": 500}
c = fin2.compute_month_row(row)
check("净销售额 = 销售额 + 退款", near(c["net_sales"], 980000), c["net_sales"])
check("开票金额默认不含税", near(c["invoice_amount"], 980000), c["invoice_amount"])
c_tax = fin2.compute_month_row(row, include_tax_in_invoice=True)
check("勾选含税后开票 = 净销售额 + 税费", near(c_tax["invoice_amount"], 1080000),
      c_tax["invoice_amount"])
check("成本合计按人民币直接相加（不乘汇率）", near(c["cost_rmb"], 10000), c["cost_rmb"])
check("净收入折算 = 净收入 × 汇率", near(c["net_revenue_rmb"], 35000), c["net_revenue_rmb"])
check("净利润 = 净收入折算 − 成本", near(c["profit_rmb"], 25000), c["profit_rmb"])
check("利润率 = 净利润 ÷ 净销售额折算",
      near(c["profit_rate"], round(25000 / 49000, 4)), c["profit_rate"])

# ---------------------------------------------------------------- 2. 不给 0 给 None
print("\n[2] 算不出来的给 None，不给 0")
no_rate = fin2.compute_month_row({**row, "exchange_rate": None})
check("没汇率：净收入折算 None", no_rate["net_revenue_rmb"] is None)
check("没汇率：净利润 None", no_rate["profit_rmb"] is None)
check("没汇率：利润率 None", no_rate["profit_rate"] is None)
check("没汇率：成本照样算出来", near(no_rate["cost_rmb"], 10000))

no_perm = fin2.compute_month_row({**row, "net_revenue": 0,
                                  "sync_status": fin2.SYNC_NO_PERMISSION})
check("无权限店：净利润 None（不是 0.00）", no_perm["profit_rmb"] is None)
check("无权限店：利润率 None", no_perm["profit_rate"] is None)

fallback = fin2.compute_month_row({**row, "exchange_rate": 0})
check("汇率传 0 视为没汇率", fallback["profit_rmb"] is None)

# ---------------------------------------------------------------- 3. 列必须加总
print("\n[3] 月度表各列加总 = 平台净收入")
# 真实数据：猛男科技 2026-11。incomeSumFee 里埋着积分成本 -10,489，
# 如果 other_fees 只按「支出合计 − 佣金 − 广告费」算，列相加会差这一截。
mengnan = {
    "fbmSales": 958483, "fbaSales": 0,
    "fbmSalesRefund": -4480, "fbaSalesRefund": 0,
    "productTax": 95850, "productTaxRefund": -448,
    "fbmCommission": -46922, "fbaCommission": 0, "commissionRefundSales": 258,
    "cpcCost": 0, "cpcCostRefund": 0,
    "costOfPointsGranted": -10538, "costOfPointsGrantedRefund": 49,
    "shippingCredits": 0,
    "incomeSumFee": 943513, "expensesSumFee": -51590, "taxSumFee": 95402,
    "collection": 987325, "transferSumFee": -1316260,
    "serviceFee": -4900, "refundManagementFee": -26,
    "currency": "JPY", "bizDate": "2026-11", "checkState": "未对账",
}
m = fs2.map_month_row(mengnan, {"alias": "猛男科技-JP"})
check("销售额", near(m["gross_sales"], 958483), m["gross_sales"])
check("退款", near(m["refunds"], -4480), m["refunds"])
check("税费 = 正税 + 退票", near(m["sales_tax"], 95402), m["sales_tax"])
check("佣金 = FBM + FBA + 佣金退款", near(m["commission"], -46664), m["commission"])
check("广告费", near(m["ad_spend"], 0), m["ad_spend"])
check("杂费吃掉积分成本", near(m["other_fees"], -15416), m["other_fees"])
cols_sum = (m["gross_sales"] + m["refunds"] + m["sales_tax"]
            + m["commission"] + m["ad_spend"] + m["other_fees"])
check("销售额+退款+税费+佣金+广告+杂费 = 平台净收入",
      near(cols_sum, m["net_revenue"]), f"{cols_sum} vs {m['net_revenue']}")
check("状态标 ok", m["sync_status"] == fin2.SYNC_OK)

empty = fs2.map_month_row({"expensesSumFee": -5000, "fbmCommission": -1000,
                           "collection": 0}, {})
check("净收入缺失时杂费退回支出倒减", near(empty["other_fees"], -4000),
      empty["other_fees"])

# ---------------------------------------------------------------- 4. 结算行计算
print("\n[4] 结算行计算（本期净收入不含期初）")
st = {"beginning_balance": 657155, "gross_sales": 187189, "refunds": -4647,
      "expenditure": -10118, "transfer_amount": 829579,
      "processing_status_str": "已结算"}
cs = fin2.compute_settlement_row(st)
check("本期净收入 = 销售额 + 退款 + 支出", near(cs["net_income"], 172424), cs["net_income"])
check("净收入不等于 accountNetIncome（那是含期初的 829,579）",
      not near(cs["net_income"], 829579))
check("预留 = 期初 + 净收入 − 应转账", near(cs["reserve_amount"], 0), cs["reserve_amount"])
check("预留标记为推算值", cs["reserve_is_derived"] == 1)

neg = fin2.compute_settlement_row({"beginning_balance": 0, "gross_sales": 20000,
                                   "refunds": -3000, "expenditure": -76287,
                                   "transfer_amount": 0,
                                   "processing_status_str": "已结算"})
check("负余额结转：预留为负", near(neg["reserve_amount"], -59287), neg["reserve_amount"])

opening = fin2.compute_settlement_row({"beginning_balance": 0, "gross_sales": 314330,
                                       "refunds": -9637, "expenditure": -100782,
                                       "transfer_amount": 0,
                                       "processing_status_str": "未结算"})
check("进行中：净收入照算", near(opening["net_income"], 203911), opening["net_income"])
check("进行中：预留给 None 不造假数", opening["reserve_amount"] is None)

# ---------------------------------------------------------------- 5. 月度同步幂等
print("\n[5] 月度同步不覆盖手工字段")
fin2.upsert_month("S1", "2026-11", {
    "shop_name": "测试店", "currency": "JPY", "gross_sales": 100000,
    "refunds": -1000, "sales_tax": 9000, "commission": -5000, "ad_spend": -3000,
    "other_fees": -500, "net_revenue": 90000, "sync_status": fin2.SYNC_OK})
fin2.update_month_manual("S1", "2026-11", {
    "exchange_rate": 0.047, "purchase_cost": 5000, "shipping_cost": 800,
    "other_cost": 200, "remark": "十月采购"})
before = fin2.get_month_row("S1", "2026-11")
check("手动字段写进去了", (before["purchase_cost"], before["shipping_cost"],
                          before["other_cost"]) == (5000, 800, 200))

# 再同步一次，自动字段全变
fin2.upsert_month("S1", "2026-11", {
    "shop_name": "测试店", "currency": "JPY", "gross_sales": 222222,
    "refunds": -2222, "sales_tax": 20000, "commission": -11111, "ad_spend": -6666,
    "other_fees": -1000, "net_revenue": 190000, "sync_status": fin2.SYNC_OK})
after = fin2.get_month_row("S1", "2026-11")
check("自动字段更新了", near(after["gross_sales"], 222222), after["gross_sales"])
check("采购成本没被冲掉", near(after["purchase_cost"], 5000), after["purchase_cost"])
check("运费没被冲掉", near(after["shipping_cost"], 800), after["shipping_cost"])
check("其他线下没被冲掉", near(after["other_cost"], 200), after["other_cost"])
check("汇率没被冲掉", near(after["exchange_rate"], 0.047), after["exchange_rate"])
check("备注没被冲掉", after["remark"] == "十月采购", after["remark"])

fin2.set_month_status("S1", "测试店", "2026-11", fin2.SYNC_FAILED, "接口超时")
failed_row = fin2.get_month_row("S1", "2026-11")
check("同步失败只改状态，不清空已有数字", near(failed_row["gross_sales"], 222222),
      failed_row["gross_sales"])
check("失败原因记下来", "接口超时" in (failed_row["sync_error"] or ""))
check("失败也不清手工成本", near(failed_row["purchase_cost"], 5000))

# ---------------------------------------------------------------- 6. 结算同步幂等
print("\n[6] 结算同步不覆盖出纳字段")
fin2.upsert_settlement("S1", "12507180233", {
    "shop_name": "测试店", "settlement_id": "12507180233",
    "account_type_str": "标准订单", "currency": "JPY",
    "period_start": "2026-11-12", "period_end": "2026-11-26",
    "processing_status_str": "已结算", "beginning_balance": 0,
    "gross_sales": 206611, "refunds": -1000, "expenditure": -20000,
    "transfer_amount": 185611, "transfer_date": "2026-11-27",
    "sync_status": fin2.SYNC_OK})
fin2.update_settlement_manual("S1", "12507180233", {
    "actual_rate": 0.0471, "actual_rmb": 8742.5,
    "reconcile_status": "matched", "remark": "招行已到账"})
sb = [r for r in fin2.list_settlements("2026-11-01", "2026-11-30")][0]
check("出纳字段写进去了", near(sb["actual_rmb"], 8742.5), sb["actual_rmb"])
check("核销状态是已到账核销", sb["reconcile_status"] == "matched", sb["reconcile_status"])

fin2.upsert_settlement("S1", "12507180233", {
    "shop_name": "测试店", "settlement_id": "12507180233",
    "account_type_str": "标准订单", "currency": "JPY",
    "period_start": "2026-11-12", "period_end": "2026-11-26",
    "processing_status_str": "已结算", "beginning_balance": 0,
    "gross_sales": 300000, "refunds": -2000, "expenditure": -30000,
    "transfer_amount": 268000, "transfer_date": "2026-11-27",
    "sync_status": fin2.SYNC_OK})
sa = [r for r in fin2.list_settlements("2026-11-01", "2026-11-30")][0]
check("自动字段更新了", near(sa["gross_sales"], 300000), sa["gross_sales"])
check("实际汇率没被冲掉", near(sa["actual_rate"], 0.0471), sa["actual_rate"])
check("实际到账没被冲掉", near(sa["actual_rmb"], 8742.5), sa["actual_rmb"])
check("核销状态没被冲掉", sa["reconcile_status"] == "matched")
check("对账备注没被冲掉", sa["remark"] == "招行已到账", sa["remark"])

bad = fin2.update_settlement_manual("S1", "12507180233", {"reconcile_status": "乱填"})
check("非法核销状态回落成待打款",
      fin2.list_settlements("2026-11-01", "2026-11-30")[0]["reconcile_status"] == "pending")

# ---------------------------------------------------------------- 7. 两表互不覆盖
print("\n[7] 两张表互不覆盖")
fin2.upsert_month("S1", "2026-11", {"shop_name": "测试店", "gross_sales": 999,
                                    "net_revenue": 888, "sync_status": fin2.SYNC_OK})
month_row = fin2.get_month_row("S1", "2026-11")
settle_row = fin2.list_settlements("2026-11-01", "2026-11-30")[0]
check("月度表写自己的", near(month_row["gross_sales"], 999), month_row["gross_sales"])
check("结算表不受影响", near(settle_row["gross_sales"], 300000), settle_row["gross_sales"])
fin2.upsert_settlement("S1", "12507180233", {"gross_sales": 777, "shop_name": "测试店",
                                             "period_start": "2026-11-12",
                                             "sync_status": fin2.SYNC_OK})
check("结算表写自己的",
      near(fin2.list_settlements("2026-11-01", "2026-11-30")[0]["gross_sales"], 777))
check("月度表不受影响", near(fin2.get_month_row("S1", "2026-11")["gross_sales"], 999))

# ---------------------------------------------------------------- 8. 月度汇总
print("\n[8] 月度汇总口径")
fin2.set_month_rate("2026-11", 0.05, "JPY", apply_all=False)
rows = [
    {"gross_sales": 100000, "refunds": 0, "net_revenue": 80000,
     "exchange_rate": 0.05, "profit_rmb": 4000, "profit_rate": 0.8,
     "net_sales": 100000, "net_sales_rmb": 5000, "cost_rmb": 0,
     "sync_status": fin2.SYNC_OK},
    {"gross_sales": 100000, "refunds": 0, "net_revenue": 60000,
     "exchange_rate": 0.05, "profit_rmb": 3000, "profit_rate": 0.6,
     "net_sales": 100000, "net_sales_rmb": 5000, "cost_rmb": 0,
     "sync_status": fin2.SYNC_OK},
    {"gross_sales": 0, "refunds": 0, "net_revenue": 0, "exchange_rate": 0.05,
     "profit_rmb": None, "profit_rate": None, "net_sales": 0, "net_sales_rmb": None,
     "cost_rmb": 0, "sync_status": fin2.SYNC_NO_PERMISSION},
]
s = fin2.summarize_months(rows)
check("店铺数", s["shops"] == 3, s["shops"])
check("成功 / 无权限计数", (s["ok"], s["no_permission"]) == (2, 1))
check("净利润合计只加有数据的", near(s["profit_rmb"], 7000), s["profit_rmb"])
check("利润率用总额重算 = 7000/10000", near(s["profit_rate"], 0.7), s["profit_rate"])
check("销售额合计", near(s["gross_sales"], 200000), s["gross_sales"])

no_rate_rows = [{**r, "exchange_rate": None, "profit_rmb": None,
                 "net_sales_rmb": None} for r in rows[:2]]
sn = fin2.summarize_months(no_rate_rows)
check("全都没汇率时利润合计 None", sn["profit_rmb"] is None, sn["profit_rmb"])
check("全都没汇率时利润率 None", sn["profit_rate"] is None, sn["profit_rate"])

# ---------------------------------------------------------------- 9. 结算汇总
print("\n[9] 结算汇总")
# 用一张全新结算单，避免受前面已录过的到账金额影响
fin2.upsert_settlement("S1", "S-CLEAN", {
    "shop_name": "测试店", "settlement_id": "S-CLEAN", "currency": "JPY",
    "period_start": "2026-11-20", "period_end": "2026-11-30",
    "processing_status_str": "已结算", "gross_sales": 1000, "refunds": 0,
    "expenditure": 0, "transfer_amount": 1000, "transfer_date": "2026-12-01",
    "sync_status": fin2.SYNC_OK})
clean = [r for r in fin2.list_settlements("2026-11-01", "2026-11-30")
         if r["settlement_id"] == "S-CLEAN"]
t = fin2.summarize_settlements(clean)
check("一张都没核销 → actual_rmb 给 None", t["actual_rmb"] is None, t["actual_rmb"])
check("核销张数 0", t["reconciled"] == 0)
fin2.update_settlement_manual("S1", "S-CLEAN", {"actual_rmb": 1234.5})
clean2 = [r for r in fin2.list_settlements("2026-11-01", "2026-11-30")
          if r["settlement_id"] == "S-CLEAN"]
t2 = fin2.summarize_settlements(clean2)
check("核销一张后 actual_rmb 有值", near(t2["actual_rmb"], 1234.5), t2["actual_rmb"])
check("核销张数 1", t2["reconciled"] == 1, t2["reconciled"])

# ---------------------------------------------------------------- 10. 时间串归一
print("\n[10] 赛狐时间串归一（斜杠 → 横杠）")
check("2026/11/12 18:06:33 → 2026-11-12", fs2._day("2026/11/12 18:06:33") == "2026-11-12")
check("已是 ISO 不受影响", fs2._day("2026-11-12 18:06:33") == "2026-11-12")
check("None → 空串", fs2._day(None) == "")
check("只有日期", fs2._day("2026/11/12") == "2026-11-12")
check("月份转 YYYYMM", fs2._month_range("2026-11") == "202611")

# ---------------------------------------------------------------- 11. 月份下拉
print("\n[11] 月份下拉")
keys = fin2.list_month_keys(limit=36)
check("补满 36 个月", len(keys) == 36, len(keys))
check("按月倒序", [k["period_key"] for k in keys]
      == sorted([k["period_key"] for k in keys], reverse=True))
nov = [k for k in keys if k["period_key"] == "2026-11"]
check("2026-11 标了 has_data", bool(nov) and nov[0]["has_data"] is True,
      nov[0] if nov else None)
far = [k for k in keys if k["period_key"] == "2020-01"]
check("没同步过的月份 has_data=False", not far or far[0]["has_data"] is False)

# ---------------------------------------------------------------- 12. 三种筛选
print("\n[12] 结算单三种筛选维度")
fin2.upsert_settlement("S1", "S-OPEN", {
    "shop_name": "测试店", "settlement_id": "S-OPEN", "currency": "JPY",
    "period_start": "2026-11-26", "period_end": None,
    "processing_status_str": "未结算", "gross_sales": 5000, "refunds": 0,
    "expenditure": 0, "transfer_amount": 0, "transfer_date": None,
    "sync_status": fin2.SYNC_OK})
by_start = fin2.list_settlements("2026-11-01", "2026-11-30", "settlementStartTime")
check("按开始日：进行中的也在", any(r["settlement_id"] == "S-OPEN" for r in by_start))
by_transfer = fin2.list_settlements("2026-11-01", "2026-11-30", "transferTime")
check("按转账日：进行中的不在",
      not any(r["settlement_id"] == "S-OPEN" for r in by_transfer))
check("按转账日：已转账的在", any(r["settlement_id"] == "12507180233" for r in by_transfer))
by_end = fin2.list_settlements("2026-11-01", "2026-11-30", "settlementEndTime")
check("按结束日：进行中的不在（结束日未知）",
      not any(r["settlement_id"] == "S-OPEN" for r in by_end))
by_shop = fin2.list_settlements("2026-11-01", "2026-11-30", "settlementStartTime", ["S1"])
check("按店铺筛选", len(by_shop) == len(by_start), f"{len(by_shop)}/{len(by_start)}")
by_other = fin2.list_settlements("2026-11-01", "2026-11-30", "settlementStartTime", ["NOPE"])
check("别的店铺筛出 0 条", len(by_other) == 0, len(by_other))

# ---------------------------------------------------------------- 13. 旧数据迁移
print("\n[13] 旧表手动成本迁移")
conn = db.get_conn()
ts = fin.now()
conn.execute(
    "INSERT INTO finance_period_summary (shop_id, shop_name, period_type, period_key, "
    "currency, exchange_rate, purchase_cost, shipping_cost, other_cost, remark, "
    "created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
    ("S9", "老店", "month", "2026-09", "JPY", 0.048, 3000, 400, 100, "老数据", ts, ts))
conn.commit()
mv = fin2.migrate_legacy_costs()
check("扫到旧行", mv["scanned"] >= 1, mv)
migrated = fin2.get_month_row("S9", "2026-09")
check("成本搬过来了", migrated is not None and near(migrated["purchase_cost"], 3000),
      migrated["purchase_cost"] if migrated else None)
check("备注也搬过来了", migrated and migrated["remark"] == "老数据")
mv2 = fin2.migrate_legacy_costs()
check("再跑一次不重复搬（已存在的跳过）", mv2["moved"] == 0, mv2["moved"])

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
