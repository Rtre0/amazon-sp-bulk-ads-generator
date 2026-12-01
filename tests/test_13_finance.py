# -*- coding: utf-8 -*-
"""v2.17 验收测试：财务核算与利润统计。

只测逻辑与持久化，不碰网络（抓取用 mock / 打桩）。

  1. 税局口径表达式解析（白名单、括号、除零、未知字段）
  2. 行计算：回款折算 / 净利润 / 利润率 / 税基
  3. 幂等：重复同步**绝不覆盖**手动录入的成本与备注
  4. 同步失败不清零已有数字
  5. 单店失败不阻塞其它店铺
  6. 赛狐时间串 ``2026/10/01`` 必须归一成 ``2026-10-01``
  7. 汇总：利润率用总额重算，不是各行平均
  8. 行内编辑只改传入的字段
  9. 汇率一键应用到全部行
 10. 周期下拉
"""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

# 必须在 import core.* 之前指向临时数据目录，避免污染正式库
_HOME = tempfile.mkdtemp(prefix="fin-test-")
os.environ["SELLFOX_HOME"] = _HOME

import core.database as db  # noqa: E402
import core.finance as fin  # noqa: E402
import core.finance_sync as fsync  # noqa: E402

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def expect_raises(fn):
    try:
        fn()
        return False
    except fin.FormulaError:
        return True


print("=" * 78)
print("v2.17 验收：财务核算与利润统计")
print("=" * 78)

db.init_db()

# ---------------------------------------------------------------- 1. 表达式
print("\n[1] 税局口径表达式")
vals = {"gross_sales": 1136411, "tax_amount": 114895, "expense_total": 490970}
check("默认口径 = 收入 + 税金 - 支出",
      fin.eval_formula("gross_sales + tax_amount - expense_total", vals) == 760336)
check("支持括号", fin.eval_formula("(gross_sales - expense_total) * 2", vals) == 1290882)
check("支持除法", abs(fin.eval_formula("tax_amount / 10", vals) - 11489.5) < 1e-6)
check("支持一元负号", fin.eval_formula("-tax_amount", vals) == -114895)
check("未知字段直接报错（不当 0 混过去）",
      expect_raises(lambda: fin.eval_formula("gross_sales + os_system", vals)))
check("除零报错", expect_raises(lambda: fin.eval_formula("gross_sales / 0", vals)))
check("括号不配对报错", expect_raises(lambda: fin.eval_formula("(gross_sales + 1", vals)))
check("空表达式报错", expect_raises(lambda: fin.eval_formula("", vals)))
check("非法字符报错", expect_raises(lambda: fin.eval_formula("gross_sales & 1", vals)))
check("不执行代码（import 被当字段名拒绝）",
      expect_raises(lambda: fin.eval_formula("__import__('os')", vals)))

# ---------------------------------------------------------------- 2. 行计算
print("\n[2] 行计算")
row = {
    "gross_sales": 1000000.0, "tax_amount": 100000.0, "expense_total": 400000.0,
    "net_proceeds": 600000.0, "purchase_cost": 10000.0, "shipping_cost": 2000.0,
    "other_cost": 500.0, "exchange_rate": None,
}
c = fin.compute_row(row, rate=0.05,
                    formula="gross_sales + tax_amount - expense_total")
check("回款折算 = 净回款 × 汇率", c["net_rmb"] == 30000.0, c["net_rmb"])
check("成本合计 = 采购 + 运费 + 其它", c["cost_rmb"] == 12500.0, c["cost_rmb"])
check("净利润 = 回款 - 成本", c["profit_rmb"] == 17500.0, c["profit_rmb"])
check("利润率 = 净利润 / 销售额折算",
      abs(c["profit_rate"] - 0.35) < 1e-6, c["profit_rate"])
check("税基 = 收入 + 税金 - 支出", c["tax_base"] == 700000.0, c["tax_base"])
check("税基折算人民币", c["tax_base_rmb"] == 35000.0, c["tax_base_rmb"])

zero = fin.compute_row({"gross_sales": 0, "net_proceeds": 100}, rate=0.05)
check("销售额为 0 时利润率给 None（不是除零崩）", zero["profit_rate"] is None)
check("没传公式时税基为 None", zero["tax_base"] is None)
norate = fin.compute_row({"gross_sales": 100, "net_proceeds": 100})
check("没有汇率时回款折算给 None（不是 0，否则像真的没回款）", norate["net_rmb"] is None)
check("没有汇率时净利润也是 None", norate["profit_rmb"] is None)
check("没有汇率时利润率也是 None", norate["profit_rate"] is None)
check("没有汇率时 exchange_rate 为 None", norate["exchange_rate"] is None)
_total = fin.summarize([dict(norate, sync_status="ok")])
check("合计里人民币口径也是 None", _total["net_rmb"] is None and _total["gross_rmb"] is None)

# ---------------------------------------------------------------- 3. 幂等
print("\n[3] 幂等：同步不覆盖手动成本")
for sid, name in (("111", "A店"), ("222", "B店")):
    db.upsert_shop(sid, name, "A1VC38T7YXB528", "acc1")

os.environ["FINANCE_MOCK"] = "1"
first = fsync.sync_period("month", "2026-11")
check("首轮同步两家店都成功", first["ok"] == 2, f"{first['ok']}/{first['total']}")

fin.update_costs("111", "month", "2026-11", {
    "purchase_cost": 20000, "shipping_cost": 3000, "other_cost": 500,
    "remark": "11 月补单",
})
before = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "111"][0]
check("成本已写入", before["purchase_cost"] == 20000)

second = fsync.sync_period("month", "2026-11")
check("第二轮同步仍然成功", second["ok"] == 2)
after = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "111"][0]
check("重跑同步后采购成本没被覆盖", after["purchase_cost"] == 20000, after["purchase_cost"])
check("重跑同步后运费没被覆盖", after["shipping_cost"] == 3000, after["shipping_cost"])
check("重跑同步后其他杂费没被覆盖", after["other_cost"] == 500)
check("重跑同步后备注没被覆盖", after["remark"] == "11 月补单", after["remark"])
check("自动字段确实被刷新了", after["gross_sales"] > 0)

# ---------------------------------------------------------------- 4. 失败不清零
print("\n[4] 同步失败不清零已有数字")
gross_before = after["gross_sales"]
fin.mark_failed("111", "month", "2026-11", "模拟超时")
failed = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "111"][0]
check("状态标成 failed", failed["sync_status"] == "failed")
check("失败原因留痕", "模拟超时" in (failed["sync_error"] or ""))
check("销售额没被清零", failed["gross_sales"] == gross_before, failed["gross_sales"])
check("手动成本没被清零", failed["purchase_cost"] == 20000)

# ---------------------------------------------------------------- 5. 单店失败不阻塞
print("\n[5] 单店失败不阻塞其它店铺")
os.environ.pop("FINANCE_MOCK", None)
_orig_groups = fsync.fetch_settlement_groups
_orig_details = fsync.fetch_settlement_details
_orig_sales = fsync._sale_dates


def _fake_groups(shop_id, start, end):
    if shop_id == "111":
        raise RuntimeError("赛狐接口超时")
    return [{
        "settlementId": "S1", "currency": "JPY", "marketplaceName": "日本",
        "groupStartStr": "2026/11/01 09:00:00", "groupEndStr": "2026/11/15 09:00:00",
        "accountIncome": 100000, "accountRefund": -1000,
        "accountExpenditure": -30000, "accountNetIncome": 69000,
        "transferAmount": 69000, "beginningBalance": 0,
    }]


fsync.fetch_settlement_groups = _fake_groups
fsync.fetch_settlement_details = lambda *a, **k: []
fsync._sale_dates = lambda *a, **k: {"sale_date_start": None, "sale_date_end": None,
                                     "sale_order_count": 0, "sale_order_matched": 0}
try:
    out = fsync.sync_period("month", "2026-11")
finally:
    fsync.fetch_settlement_groups = _orig_groups
    fsync.fetch_settlement_details = _orig_details
    fsync._sale_dates = _orig_sales

check("一家失败一家成功", (out["ok"], out["failed"]) == (1, 1), f"{out['ok']}/{out['failed']}")
b = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "222"][0]
check("成功那家写进去了", b["gross_sales"] == 100000, b["gross_sales"])
check("支出按正数存", b["expense_total"] == 30000, b["expense_total"])
check("周期起止归一成 ISO", b["period_start"] == "2026-11-01", b["period_start"])
a = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "111"][0]
check("失败那家标记原因", "赛狐接口超时" in (a["sync_error"] or ""), a["sync_error"])
check("失败那家的旧数字还在", a["gross_sales"] == gross_before)

# ---------------------------------------------------------------- 6. 时间串归一
print("\n[6] 赛狐时间串归一（斜杠 → 横杠）")
check("2026/10/01 → 2026-10-01", fsync._day("2026/10/01 09:06:33") == "2026-10-01")
check("已是 ISO 不受影响", fsync._day("2026-10-01 09:06:33") == "2026-10-01")
check("None → 空串", fsync._day(None) == "")
check("月份可直接比", fin.month_of(fsync._day("2026/10/01 09:06:33")) == "2026-10")

# ---------------------------------------------------------------- 7. 汇总
print("\n[7] 汇总口径")
rows = [
    {"gross_sales": 1000, "net_proceeds": 100, "exchange_rate": 1,
     "profit_rmb": 100, "profit_rate": 0.5, "tax_base": 10, "sync_status": "ok"},
    {"gross_sales": 1000, "net_proceeds": 100, "exchange_rate": 1,
     "profit_rmb": -300, "profit_rate": -0.3, "tax_base": 10, "sync_status": "failed"},
]
s = fin.summarize(rows)
check("店铺数", s["shops"] == 2)
check("成功 / 失败计数", (s["ok"], s["failed"]) == (1, 1))
check("利润率用总额重算 = (100-300)/2000", abs(s["profit_rate"] + 0.1) < 1e-6,
      s["profit_rate"])
check("净利润合计", s["profit_rmb"] == -200)
check("销售额折算合计", s["gross_rmb"] == 2000)

# 合计行的手工成本三列：表格里显示的是原币，所以合计也按原币加总
rows_cost = [
    {"purchase_cost": 50000, "shipping_cost": 2500, "other_cost": 0, "sync_status": "ok"},
    {"purchase_cost": 12000, "shipping_cost": 800, "other_cost": 300, "sync_status": "ok"},
]
sc = fin.summarize(rows_cost)
check("采购成本合计（原币）", sc["purchase_cost"] == 62000, sc["purchase_cost"])
check("运费合计（原币）", sc["shipping_cost"] == 3300, sc["shipping_cost"])
check("其他线下合计（原币）", sc["other_cost"] == 300, sc["other_cost"])

# ---------------------------------------------------------------- 8. 行内编辑
print("\n[8] 行内编辑只改传入字段")
fin.update_costs("222", "month", "2026-11", {"remark": "只改备注"})
r2 = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "222"][0]
check("备注改了", r2["remark"] == "只改备注")
check("采购成本仍是 0（没被顺手清掉）", r2["purchase_cost"] == 0)
check("没这行时返回 None",
      fin.update_costs("999", "month", "2026-11", {"remark": "x"}) is None)

# ---------------------------------------------------------------- 9. 汇率
print("\n[9] 汇率")
fin.set_rate("month", "2026-11", "JPY", 0.047, apply_all=True)
check("周期汇率读得到", abs((fin.get_rate("month", "2026-11", "JPY") or 0) - 0.047) < 1e-9)
applied = fin.list_rows("month", "2026-11")
check("应用到全部行", all(abs(float(r["exchange_rate"]) - 0.047) < 1e-9 for r in applied))
check("回款折算跟着重算",
      any(float(r["net_rmb"]) != 0 for r in applied))
fin.update_costs("222", "month", "2026-11", {"exchange_rate": 0.05})
one = [r for r in fin.list_rows("month", "2026-11") if r["shop_id"] == "222"][0]
check("单行可以微调", abs(float(one["exchange_rate"]) - 0.05) < 1e-9)
fin.set_rate("month", "2026-11", "JPY", 0.048, apply_all=True, shop_ids=["222"])
check("按店铺设置只影响该店",
      abs(float(fin.get_rate("month", "2026-11", "JPY")) - 0.048) < 1e-9)

# ---------------------------------------------------------------- 10. 周期
print("\n[10] 周期下拉")
months = [p["period_key"] for p in fin.list_periods("month")]
check("包含已同步的月份", "2026-11" in months)
check("默认给满 24 个月", len(months) >= 24, len(months))
check("按月倒序", months == sorted(months, reverse=True))
check("月末日期正确", fin._month_end("2026-11") == "2026-11-30")
check("闰年 2 月末", fin._month_end("2024-02") == "2024-02-29")
settle = fin.parse_settlement_key("2026-11-17_2026-12-01")
check("结算周期 key 能拆开", settle == ("2026-11-17", "2026-12-01"))
check("结算周期 key 能拼回",
      fin.settlement_period_key("2026-11-17", "2026-12-01") == "2026-11-17_2026-12-01")
check("格式不对返回空", fin.parse_settlement_key("2026-11") == ("", ""))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
