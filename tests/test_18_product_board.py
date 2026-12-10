# -*- coding: utf-8 -*-
"""v2.25 验收测试：产品总览。

只测纯逻辑，不碰网络、不写业务表：
  1. 时间预设换算（今天 / 昨天 / 近 N 天 / 本月 / 上月 / 半年 / 本年）
  2. 自定义区间：起止写反自动交换、超长收口、未来日期收到今天
  3. 商品聚合：一个父体一行、图片升到 160px、状态中文化
  4. 行合成：ACOS / TACOS / 毛利 / 销售额估算 / 无成本不算毛利
  5. 商品库已下架但报表里还有花费的父体，必须补成行（不能丢）
  6. 汇总口径：零单有花费 / 浪费金额 / 毛利汇总
  7. 暂停接口入参校验（空列表 / 非法状态，不触网）
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import datetime  # noqa: E402

import core.product_board as pb  # noqa: E402
import core.sellfox_client as sf  # noqa: E402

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
print("v2.25 验收：产品总览")
print("=" * 78)

# ---------------------------------------------------------------- 1. 时间预设
print("\n[1] 时间预设")
T = datetime.date(2026, 12, 9)          # 周三
p = pb.resolve_period("today", today=T)
check("今天 = 单日", (p["start"], p["end"], p["days"]) == ("2026-12-09", "2026-12-09", 1), str(p))
p = pb.resolve_period("yesterday", today=T)
check("昨天 = 单日", (p["start"], p["end"]) == ("2026-12-08", "2026-12-08"), str(p))
p = pb.resolve_period("last7", today=T)
check("近 7 天含今天", (p["start"], p["end"], p["days"]) == ("2026-12-03", "2026-12-09", 7), str(p))
p = pb.resolve_period("last30", today=T)
check("近 30 天", p["days"] == 30 and p["end"] == "2026-12-09", str(p))
p = pb.resolve_period("this_month", today=T)
check("本月从 1 号起", p["start"] == "2026-12-01", str(p))
p = pb.resolve_period("last_month", today=T)
check("上月整月", (p["start"], p["end"], p["days"]) == ("2026-11-01", "2026-11-30", 30), str(p))
p = pb.resolve_period("last180", today=T)
check("近半年 180 天", p["days"] == 180, str(p))
p = pb.resolve_period("ytd", today=T)
check("本年至今从 1/1 起", p["start"] == "2026-01-01" and p["days"] == 343, str(p))
p = pb.resolve_period("不存在的预设", today=T)
check("未知预设退回近 30 天", p["preset"] == "last30" and p["days"] == 30, str(p))

# ---------------------------------------------------------------- 2. 自定义区间
print("\n[2] 自定义区间")
p = pb.resolve_period("last7", "2026-11-01", "2026-11-15", today=T)
check("自定义优先于预设", (p["start"], p["end"], p["preset"]) ==
      ("2026-11-01", "2026-11-15", "custom"), str(p))
check("自定义天数含首尾", p["days"] == 15, str(p["days"]))
p = pb.resolve_period("", "2026-11-15", "2026-11-01", today=T)
check("起止写反自动交换", (p["start"], p["end"]) == ("2026-11-01", "2026-11-15"), str(p))
p = pb.resolve_period("last7", "2025-01-01", "2026-12-09", today=T)
check("超长区间收到 365 天", p["days"] == 365, str(p["days"]))
p = pb.resolve_period("last7", "2026-12-01", "2027-03-01", today=T)
check("未来结束日收到今天", p["end"] == "2026-12-09", str(p))
p = pb.resolve_period("last7", "abc", "", today=T)
check("非法日期退回预设", p["preset"] == "last7", str(p))

# ---------------------------------------------------------------- 3. 商品聚合
print("\n[3] 商品聚合")
PRODUCTS = [
    {"parent_sku": "hua1", "parent_asin": "B0P1", "asin": "B0C1", "msku": "hua1-R",
     "clean_zh_name": "", "raw_title": "長いタイトル" * 5, "price": 2000,
     "image_url": "https://m.media-amazon.com/images/I/x._SL75_.jpg",
     "online_status": "online_amazon", "item_type": "子体"},
    {"parent_sku": "hua1", "parent_asin": "B0P1", "asin": "B0C2", "msku": "hua1-B",
     "clean_zh_name": "猫爬架", "raw_title": "短い", "price": 3000,
     "image_url": "", "online_status": "online_amazon", "item_type": "子体"},
    {"parent_sku": "", "parent_asin": "", "asin": "B0SOLO", "msku": "solo1",
     "clean_zh_name": "单体", "raw_title": "", "price": 0,
     "image_url": "", "online_status": "Inactive", "item_type": "单体"},
]
g = pb.group_products(PRODUCTS)
check("2 个子体合成 1 行 + 单体 1 行", len(g) == 2, str([x["parent_sku"] for x in g]))
h = [x for x in g if x["parent_sku"] == "hua1"][0]
check("子体数 2", h["child_count"] == 2, str(h["child_count"]))
check("价格取均值", h["price"] == 2500.0, str(h["price"]))
check("图片从 75px 升到 160px", "_SL160_" in h["image_url"], h["image_url"])
check("中文名取非空的那个", h["title"] == "猫爬架", h["title"])
check("日文名取最短的", h["raw_title"] == "短い", h["raw_title"])
check("状态中文化", h["status_label"] == "在售", h["status_label"])
solo = [x for x in g if x["parent_sku"] == "B0SOLO"][0]
check("单体用 ASIN 兜底当父 SKU", solo["parent_sku"] == "B0SOLO")
check("Inactive → 停售", solo["status_label"] == "停售", solo["status_label"])
check("空状态 → 未知", pb.status_label("") == "未知")
check("未映射状态原样返回", pb.status_label("weird_state") == "weird_state")

# ---------------------------------------------------------------- 4. 行合成
print("\n[4] 行合成：ACOS / 毛利")
METRICS = {
    "hua1": {"qty": 10, "orders": 8, "ad_cost": 3000.0, "ad_sales": 12000.0,
             "sales": 30000.0, "profit": 27000.0, "purchase_cost": 0.0,
             "sessions": 500, "cancelled": 1, "pending": 2},
}
TODAY = {"hua1": {"ad_cost": 120.0, "qty": 1}}
YDAY = {"hua1": {"ad_cost": 480.0, "qty": 3}}
rows = pb.build_rows(g, METRICS, TODAY, YDAY, {"hua1": 1000.0})
r = [x for x in rows if x["parent_sku"] == "hua1"][0]
check("销量 / 订单", (r["qty"], r["orders"]) == (10, 8), str((r["qty"], r["orders"])))
check("ACOS = 花费 ÷ 广告销售额", r["acos"] == 0.25, str(r["acos"]))
check("TACOS = 花费 ÷ 总销售额", r["tacos"] == 0.1, str(r["tacos"]))
check("填了成本时 = 赛狐毛利 − 成本×销量",
      r["profit"] == 27000.0 - 1000.0 * 10, str(r["profit"]))
check("毛利率", r["profit_rate"] == 0.5667, str(r["profit_rate"]))
check("填了成本标记来源 manual", r["profit_source"] == "manual", r["profit_source"])
check("保留赛狐口径基数供前端重算", r["profit_base"] == 27000.0, str(r["profit_base"]))
check("今日 / 昨日花费", (r["today_cost"], r["yday_cost"]) == (120.0, 480.0),
      str((r["today_cost"], r["yday_cost"])))
check("销售额不是估算", r["sales_estimated"] is False)

rows2 = pb.build_rows(g, METRICS, {}, {}, {})
r2 = [x for x in rows2 if x["parent_sku"] == "hua1"][0]
check("没填成本时直接用赛狐毛利（不再要求填成本）",
      r2["profit"] == 27000.0 and r2["profit_rate"] == 0.9,
      f'{r2["profit"]}/{r2["profit_rate"]}')
check("没填成本标记来源 sellfox", r2["profit_source"] == "sellfox", r2["profit_source"])
check("没成本时 has_cost=False（只是没覆盖，不代表没毛利）", r2["has_cost"] is False)

# 赛狐一行都没返回毛利（比如店铺没权限）→ 不能凭空造毛利
MET_NO_PROFIT = {"hua1": {"qty": 0, "orders": 0, "ad_cost": 500.0,
                          "ad_sales": 0.0, "sales": 0.0}}
r_np = [x for x in pb.build_rows(g, MET_NO_PROFIT, {}, {}, {}) if x["parent_sku"] == "hua1"][0]
check("赛狐没给毛利时留空", r_np["profit"] is None and r_np["profit_rate"] is None,
      str(r_np["profit"]))
check("没毛利时基数也为空", r_np["profit_base"] is None)

# 报表没给销售额 → 用「售价 × 销量」估算并打标
MET_NO_SALES = {"hua1": {"qty": 4, "orders": 2, "ad_cost": 100.0,
                         "ad_sales": 0.0, "sales": 0.0}}
r3 = [x for x in pb.build_rows(g, MET_NO_SALES, {}, {}, {}) if x["parent_sku"] == "hua1"][0]
check("销售额缺失时按售价×销量估算", r3["sales"] == 10000.0, str(r3["sales"]))
check("估算要打标", r3["sales_estimated"] is True)
check("广告销售额为 0 时 ACOS 为空", r3["acos"] is None)

# ---------------------------------------------------------------- 5. 下架父体
print("\n[5] 商品库已下架、报表里还有花费的父体")
MET_GHOST = {"ghost1": {"qty": 0, "orders": 0, "ad_cost": 900.0,
                        "ad_sales": 0.0, "sales": 0.0, "parent_asin": "B0GHOST"}}
rows4 = pb.build_rows(g, MET_GHOST, {}, {}, {})
ghost = [x for x in rows4 if x["parent_sku"] == "ghost1"]
check("补成行（不能从表里消失）", len(ghost) == 1)
check("标记为「不在库」", ghost[0]["status_label"] == "不在库", ghost[0]["status_label"])
check("花费保留", ghost[0]["ad_cost"] == 900.0)
check("行数 = 商品行 + 幽灵行", len(rows4) == len(g) + 1, str(len(rows4)))

# ---------------------------------------------------------------- 6. 汇总
print("\n[6] 汇总口径")
ROWS = [
    {"qty": 5, "orders": 3, "ad_cost": 1000.0, "sales": 20000.0, "profit": 8000.0,
     "has_cost": True, "today_cost": 10.0, "yday_cost": 20.0},
    {"qty": 0, "orders": 0, "ad_cost": 250.0, "sales": 0.0, "profit": None,
     "has_cost": False, "today_cost": 0.0, "yday_cost": 5.0},
    {"qty": 0, "orders": 0, "ad_cost": 0.0, "sales": 0.0, "profit": None,
     "has_cost": False, "today_cost": 0.0, "yday_cost": 0.0},
    {"qty": 2, "orders": 2, "ad_cost": 750.0, "sales": 9000.0, "profit": 2000.0,
     "has_cost": True, "today_cost": 3.0, "yday_cost": 0.0},
]
sm = pb.summarize_rows(ROWS)
check("总数 4", sm["total"] == 4)
check("有单 2", sm["sold"] == 2, str(sm["sold"]))
check("零出单 2", sm["zero_qty"] == 2, str(sm["zero_qty"]))
check("零单有花费 1", sm["burn_no_sale"] == 1, str(sm["burn_no_sale"]))
check("浪费金额只算零单有花费", sm["wasted_cost"] == 250.0, str(sm["wasted_cost"]))
check("总花费含全部", sm["total_cost"] == 2000.0, str(sm["total_cost"]))
check("总销售额", sm["total_sales"] == 29000.0, str(sm["total_sales"]))
check("毛利只加有毛利的行（不要求填过成本）", sm["profit"] == 10000.0, str(sm["profit"]))
check("毛利率按总销售额算", sm["profit_rate"] == 0.3448, str(sm["profit_rate"]))
check("有毛利但没填成本的也计入汇总",
      pb.summarize_rows([{"qty": 2, "orders": 1, "ad_cost": 100.0, "sales": 5000.0,
                          "profit": 1800.0, "has_cost": False,
                          "today_cost": 0, "yday_cost": 0}])["profit"] == 1800.0)
check("今日 / 昨日花费汇总", (sm["today_cost"], sm["yday_cost"]) == (13.0, 25.0),
      str((sm["today_cost"], sm["yday_cost"])))
empty = pb.summarize_rows([])
check("空表不报错", empty["total"] == 0 and empty["profit"] is None)

# 出过单但被取消：有效销量仍是 0（亚马逊口径），但不再混进「零单还在烧」
ROWS_CANCEL = [
    {"qty": 0, "orders": 1, "cancelled": 1, "ad_cost": 600.0, "sales": 0.0,
     "profit": None, "has_cost": False, "today_cost": 0.0, "yday_cost": 0.0},
    {"qty": 0, "orders": 0, "cancelled": 0, "ad_cost": 150.0, "sales": 0.0,
     "profit": None, "has_cost": False, "today_cost": 0.0, "yday_cost": 0.0},
]
sm_cancel = pb.summarize_rows(ROWS_CANCEL)
check("有取消单的不算零单（分类上单独看）", sm_cancel["zero_qty"] == 1,
      str(sm_cancel["zero_qty"]))
check("有取消单单独计数", sm_cancel["cancelled_only"] == 1,
      str(sm_cancel["cancelled_only"]))
check("有取消单且还在花钱，也不算「零单还在烧」",
      sm_cancel["burn_no_sale"] == 1 and sm_cancel["wasted_cost"] == 150.0,
      f'{sm_cancel["burn_no_sale"]}/{sm_cancel["wasted_cost"]}')
check("取消单仍不计入有效销量", sm_cancel["sold"] == 0 and sm_cancel["total_qty"] == 0,
      f'sold={sm_cancel["sold"]} qty={sm_cancel["total_qty"]}')

# ---------------------------------------------------------------- 7. 暂停入参
print("\n[7] 暂停接口入参校验（不触网）")
r = sf.set_campaign_state([], state="paused")
check("空列表直接返回错误", r["ok"] is False and "没有" in r["error"], r.get("error", ""))
r = sf.set_campaign_state(["123"], state="deleted")
check("非法状态被拦下", r["ok"] is False and "不支持" in r["error"], r.get("error", ""))
check("暂停接口路径正确（不是 spCampaign）",
      sf._STATE_PATH == "adCampaign/sp/updateState", sf._STATE_PATH)

# ---------------------------------------------------------------- 8. 展开行活动组装
print("\n[8] 展开行：父体下活动列表的字段口径")
CFG_ON = {
    "campaign_id": "15721684109335", "name": "tt31_物置小屋_高客单_20261014",
    "state": "enabled", "targeting_type": "manual", "strategy": "manual",
    "daily_budget": "100.0000", "default_bid": "20.0000",
    "products": [{"asin": "B1"}, {"asin": "B2"}],
    "keywords": [{"k": "a"}, {"k": "b"}, {"k": "c"}], "targetings": [],
    "performance": {"impressions": 4290, "clicks": 49, "ad_cost": 1417.15,
                    "ad_orders": 4, "ad_sales": 6000.0, "acos": 23.62, "roas": 4.23},
}
row_on = pb._campaign_row(CFG_ON)
check("活动名与 ID 原样带出",
      row_on["name"] == CFG_ON["name"] and row_on["campaign_id"] == "15721684109335")
check("状态 / 类型翻成中文",
      row_on["state_label"] == "已开启" and row_on["type_label"] == "手动",
      f'{row_on["state_label"]}/{row_on["type_label"]}')
check("子体 / 关键词 / 定向条数分开统计",
      (row_on["product_count"], row_on["keyword_count"], row_on["targeting_count"]) == (2, 3, 0),
      str((row_on["product_count"], row_on["keyword_count"], row_on["targeting_count"])))
check("花费 / 订单 / 销售额原样带出",
      (row_on["ad_cost"], row_on["ad_orders"], row_on["ad_sales"]) == (1417.15, 4, 6000.0))
check("有销售额时 ACOS / ROAS 有值",
      row_on["acos"] == 23.62 and row_on["roas"] == 4.23,
      f'{row_on["acos"]}/{row_on["roas"]}')

# 关键：零出单的活动不能显示成 ACOS 0%（会被误读为「表现极好」）
CFG_ZERO = {
    "campaign_id": "999", "name": "tt31_零单活动", "state": "paused",
    "targeting_type": "auto", "daily_budget": "100.0000",
    "products": [], "keywords": [], "targetings": [],
    "performance": {"impressions": 100, "clicks": 5, "ad_cost": 320.0,
                    "ad_orders": 0, "ad_sales": 0.0, "acos": 0.0, "roas": 0.0},
}
row_zero = pb._campaign_row(CFG_ZERO)
check("零出单时 ACOS 为空而不是 0", row_zero["acos"] is None, str(row_zero["acos"]))
check("零出单时 ROAS 也为空", row_zero["roas"] is None, str(row_zero["roas"]))
check("零出单仍保留花费（这才是要看的）", row_zero["ad_cost"] == 320.0)
check("自动活动类型识别正确", row_zero["type_label"] == "自动", row_zero["type_label"])
check("缺 performance 不报错",
      pb._campaign_row({"campaign_id": "x", "name": "y"})["ad_cost"] == 0.0)

# ------------------------------------------------- 9. 活动名 → 品名 / 词库反哺
print("\n[9] 活动名里的品名 + 词库反哺")
import core.ad_coverage as ac  # noqa: E402
import core.dict_learn as dl  # noqa: E402

# 真实活动名形态（取自某店铺的 3510 条活动）
NAME_CASES = [
    ("tt31_物置小屋_高客单_20261014", "tt31", "物置小屋"),
    ("mj1010_柜子 展示架_高客单_20261014-重开1", "mj1010", "柜子 展示架"),
    ("TT95-花园桌椅-20260602-17:40:24_4", "TT95", "花园桌椅"),
    ("mj295 模特 - 2025/7/23 10:28:02.155 复制 1", "mj295", "模特"),
    ("tt80-高尔夫练习毯 高客单_手动_パターマッチ_精准匹配", "tt80", "高尔夫练习毯"),
    ("tt66_屏風 人工竹_自动_20261010", "tt66", "屏風 人工竹"),
    ("tt76_沙发_中客单_20261014-重开1", "tt76", "沙发"),
    ("5元组 - 2025/9/3 12:32:15.224", "", "5元组"),
    # 日文长音符「ー」不能当分隔符，否则「マンホール蓋」会被切掉一半
    ("tt4_マンホール蓋_低客单_20261010", "tt4", "マンホール蓋"),
    # 「手动 / 自动」只是修饰成分时不能整段丢掉：真实品名就叫「手动浮漂」
    ("bl107_手动浮漂_低客单_20261010", "bl107", "手动浮漂"),
    ("bl107_手动浮漂_低客单_20261010_复制1", "bl107", "手动浮漂"),
]
for _name, _sku, _want in NAME_CASES:
    _got = ac.product_name_from_campaign(_name, _sku)
    check(f"活动名解析「{_want}」", _got == _want, f"{_got!r} <- {_name}")
check("纯噪音活动名解析为空（前端退回商品库标题）",
      ac.product_name_from_campaign("自动广告") == "")
check("空活动名不报错", ac.product_name_from_campaign("", "tt31") == "")

# build_coverage 要给每个父体投票出一个品名：已开启的活动权重更高
COV_CAMPS = [
    {"campaignId": "c1", "campaignName": "tt31_物置小屋_自动_20261010",
     "state": "enabled", "targetingType": "auto"},
    {"campaignId": "c2", "campaignName": "tt31_物置小屋_高客单_20261014",
     "state": "paused", "targetingType": "manual"},
    {"campaignId": "c3", "campaignName": "tt31_旧名_手动_20261001",
     "state": "paused", "targetingType": "manual"},
]
_cov = ac.build_coverage({"tt31": []}, COV_CAMPS, [])
check("父体的品名来自活动名（已开启的优先）",
      _cov["tt31"]["campaign_title"] == "物置小屋", _cov["tt31"]["campaign_title"])
check("没有活动名的父体品名为空",
      ac.build_coverage({"xx1": []}, [], [])["xx1"]["campaign_title"] == "")

# 大杂烩活动（一条挂超过 5 个父体）的名字是批次名，不能拿去替换商品标题
SHARE_PARENTS = {f"p{i}": [] for i in range(6)}
SHARE_CAMPS = [{"campaignId": "big", "campaignName": "zln大杂烩6", "state": "enabled"}]
SHARE_AD = [{"campaignId": "big", "sku": f"p{i}"} for i in range(6)]
_cov_shared = ac.build_coverage(SHARE_PARENTS, SHARE_CAMPS, SHARE_AD)
check("大杂烩活动不参与品名投票",
      _cov_shared["p0"]["campaign_title"] == "", _cov_shared["p0"]["campaign_title"])
check("大杂烩活动不计入广告条数和开启状态",
      _cov_shared["p0"]["enabled"] is False and
      _cov_shared["p0"]["auto_count"] + _cov_shared["p0"]["manual_count"] +
      _cov_shared["p0"]["other_count"] == 0,
      f'enabled={_cov_shared["p0"]["enabled"]} auto={_cov_shared["p0"]["auto_count"]}')
check("大杂烩活动单独记下来，不混进暂停名单",
      _cov_shared["p0"]["shared_campaign_ids"] == ["big"] and
      _cov_shared["p0"]["enabled_campaign_ids"] == [],
      str(_cov_shared["p0"]["shared_campaign_ids"]))

# 只挂 2 个父体的活动不算大杂烩，品名照用
SMALL_CAMPS = [{"campaignId": "s1", "campaignName": "p0_沙发_高客单", "state": "enabled"}]
SMALL_AD = [{"campaignId": "s1", "sku": "p0"}, {"campaignId": "s1", "sku": "p1"}]
_cov_small = ac.build_coverage({"p0": [], "p1": []}, SMALL_CAMPS, SMALL_AD)
check("小范围共用活动仍按品名用",
      _cov_small["p0"]["campaign_title"] == "沙发", _cov_small["p0"]["campaign_title"])

# 词库没收录的词，靠标题猜一个日文词，再由用户确认
check("猜日文词：跳过修饰成分",
      dl.guess_ja_key("FryWare 折りたたみ 犬用グルーミングバスタブ 大容量", "宠物浴池")
      == "犬用グルーミングバスタブ",
      dl.guess_ja_key("FryWare 折りたたみ 犬用グルーミングバスタブ 大容量", "宠物浴池"))
check("猜日文词：跳过品牌与数量词",
      dl.guess_ja_key("FryWare 2個 マッシャー ステンレス製", "压泥器") == "マッシャー",
      dl.guess_ja_key("FryWare 2個 マッシャー ステンレス製", "压泥器"))
check("猜日文词：共用汉字优先",
      dl.guess_ja_key("調節可能 足場台 折りたたみ式 アルミ", "踏台") == "足場台",
      dl.guess_ja_key("調節可能 足場台 折りたたみ式 アルミ", "踏台"))

# 扫描分类：缺词 / 疑似错词 / 同义 / 扫错位置 / 一致
PRODS = [
    # 词库没有的词 -> missing
    {"parent_sku": "p1", "raw_title": "FryWare ドラゴンボール クリスタルボール 直径4.2cm"},
    # 词库命中且跟活动名一致 -> same
    {"parent_sku": "p2", "raw_title": "FryWare ダイニングテーブル 木製 幅120"},
    # 词库命中但活动名是更具体的说法 -> alias（不该改词库）
    {"parent_sku": "p3", "raw_title": "FryWare ネット バレーボール 折りたたみ"},
    # 没有活动名 -> 不参与
    {"parent_sku": "p4", "raw_title": "FryWare テーブル 折りたたみ"},
    # 词库词被更长片假名单词包住（ブラック 里的 ラック）-> midword，不改词库
    {"parent_sku": "p5", "raw_title": "FryWare マリンロープ ブラック ポリエステル"},
]
COV = {
    "p1": {"campaign_title": "龙珠"},
    "p2": {"campaign_title": "餐桌"},
    "p3": {"campaign_title": "排球网"},
    "p5": {"campaign_title": "绳子"},
}
_scan = dl.scan(PRODS, COV)
_kinds = {(s["kind"], s["ja"], s["zh"]) for s in _scan["suggestions"]}
check("缺词：日文词猜出来、中文名取活动名",
      ("missing", "ドラゴンボール", "龙珠") in _kinds, str(_kinds))
check("一致的不进建议列表",
      all(s["parent_count"] for s in _scan["suggestions"]) and
      _scan["summary"]["same"] >= 1, str(_scan["summary"]))
check("同义说法归到 alias，不混进可执行建议",
      _scan["summary"]["alias"] >= 1 and
      not any(s["kind"] == "alias" for s in _scan["suggestions"]),
      str(_scan["summary"]))
check("没有活动名的父体不参与统计",
      _scan["summary"]["no_campaign_title"] == 1, str(_scan["summary"]))
check("缺词条数统计", _scan["summary"]["missing_groups"] == 1,
      str(_scan["summary"]["missing_groups"]))
# 「ラック」只是「ブラック」的一部分：改词库会把所有置物架类改坏，所以不算错词
check("词被更长单词包住时归到 midword，不给导入",
      _scan["summary"]["midword_groups"] == 1 and
      not any(s["kind"] == "midword" for s in _scan["suggestions"]),
      str(_scan["summary"]))
check("midword 会写明被哪个词包住",
      "ブラック" in (_scan["midword"][0]["note"] if _scan["midword"] else ""),
      str(_scan["midword"][:1]))

# 导入前要过滤：pick / alias 不改词库，空值和日文==中文也要丢
_entries = dl.entries_from_suggestions([
    {"kind": "missing", "ja": "ドラゴンボール", "zh": "龙珠"},
    {"kind": "wrong", "ja": "ラック", "zh": "绳子"},
    {"kind": "pick", "ja": "ネット", "zh": "排球网"},
    {"kind": "alias", "ja": "ケトル", "zh": "水壶"},
    {"kind": "missing", "ja": "聖杯", "zh": "聖杯"},
    {"kind": "missing", "ja": "", "zh": "空词"},
])
check("导入只留缺词 / 错词，且丢掉同名同义词",
      _entries == {"ドラゴンボール": "龙珠", "ラック": "绳子"}, str(_entries))

# 行里要带上活动名品名，前端才能替换标题
_row_cov = pb._merge_row(
    {"parent_sku": "tt31", "title": "收纳小屋（机翻）", "price": 0},
    {"qty": 1}, {}, {}, 0.0,
    {"state": "enabled", "enabled": True, "campaign_title": "物置小屋"},
)
check("行数据带出活动名品名", _row_cov["campaign_title"] == "物置小屋",
      _row_cov["campaign_title"])
check("商品库标题仍然保留（tooltip 用）", _row_cov["title"] == "收纳小屋（机翻）")
check("没读广告状态时品名为空串，前端退回标题",
      pb._merge_row({"parent_sku": "x", "title": "桌子"}, {}, {}, {}, 0.0, None)
      ["campaign_title"] == "")

# ------------------------------------------- 10. 全店活动明细本地快照
print("\n[10] 全店活动明细：存本地，下次直接用")
import json  # noqa: E402
import tempfile  # noqa: E402
import core.paths as cpaths  # noqa: E402

SNAPSHOT = {
    "ok": True,
    "by_parent": {"bl107": [
        {"campaign_id": "c1", "parent_sku": "bl107", "name": "bl107_手动浮漂_低客单",
         "state": "enabled", "state_label": "已开启", "type_label": "手动",
         "targeting_type": "manual", "ad_cost": 120.0, "ad_orders": 0, "ad_sales": 0.0,
         "impressions": 10, "clicks": 2, "daily_budget": "100", "acos": None, "roas": None},
    ]},
    "total": 1,
    "campaigns_fetched": 1,
    "generated_at": "2026-12-09T10:30:00",
}
_tmpdir = tempfile.TemporaryDirectory()
_orig_data_dir = cpaths.DATA_DIR
try:
    cpaths.DATA_DIR = _tmpdir.name
    snap_path = pb._campaign_details_path("s1", "2026-10-01", "2026-10-31")
    check("快照按店铺 + 区间单独存", snap_path.endswith(
        "board_campaign_details_s1_2026-10-01_2026-10-31.json"), snap_path)
    pb._save_campaign_details("s1", "2026-10-01", "2026-10-31", SNAPSHOT)
    check("全店活动明细落盘", os.path.exists(snap_path))
    with open(snap_path, "r", encoding="utf-8") as f:
        check("落盘内容就是展开行要的活动数组",
              json.load(f)["by_parent"]["bl107"][0]["campaign_id"] == "c1")
    hit = pb._load_campaign_details("s1", "2026-10-01", "2026-10-31")
    check("30 分钟内命中本地快照", hit is not None and hit["total"] == 1, str(hit))
    check("强制刷新时忽略旧快照",
          pb._load_campaign_details("s1", "2026-10-01", "2026-10-31", True) is None)
finally:
    cpaths.DATA_DIR = _orig_data_dir
    _tmpdir.cleanup()

_orig_loader = pb._load_campaign_details
try:
    pb._load_campaign_details = lambda *a, **k: dict(SNAPSHOT, cached_source="disk")
    again = pb.build_all_campaign_details("s1", "2026-10-01", "2026-10-31")
    check("再次进同一店铺直接读本地，不重拉接口",
          again["cached"] is True and again["by_parent"]["bl107"][0]["campaign_id"] == "c1",
          f'cached={again.get("cached")}')
finally:
    pb._load_campaign_details = _orig_loader

# ---------------------------------------------------------------- 11. 开启花费
print("\n[11] 开启花费：只算还开着的活动")
DET = {"hua1": [
    {"campaign_id": "c1", "state": "enabled", "ad_cost": 800.0},
    {"campaign_id": "c2", "state": "enabled", "ad_cost": 233.6},
    {"campaign_id": "c3", "state": "paused", "ad_cost": 9999.0},
    {"campaign_id": "c4", "state": "archived", "ad_cost": 500.0},
]}
r_on = [x for x in pb.build_rows(g, METRICS, {}, {}, {}, campaign_details=DET)
        if x["parent_sku"] == "hua1"][0]
check("只累加已开启的活动（800 + 233.6）", r_on["ad_cost_on"] == 1033.6,
      str(r_on["ad_cost_on"]))
check("暂停 / 归档的花费不算进「还在花」", r_on["ad_cost_on"] < r_on["ad_cost"],
      f'{r_on["ad_cost_on"]} vs {r_on["ad_cost"]}')

# 一条活动挂多个父体（「大杂烩」）时，整条花费会被重复算到每个父体上。
# 用户明确说这类可以直接忽略：不计入「开启花费」。
DET_SHARED = {"hua1": [
    {"campaign_id": "c9", "state": "enabled", "ad_cost": 46686.15, "shared": True},
    {"campaign_id": "c10", "state": "enabled", "ad_cost": 500.0},
]}
r_shared = [x for x in pb.build_rows(g, METRICS, {}, {}, {}, campaign_details=DET_SHARED)
            if x["parent_sku"] == "hua1"][0]
check("大杂烩活动不计入开启花费", r_shared["ad_cost_on"] == 500.0,
      str(r_shared["ad_cost_on"]))

# 归属偶尔认错时也不能出现「开启花费 > 总花费」
DET_OVER = {"hua1": [{"campaign_id": "c11", "state": "enabled", "ad_cost": 5000.0}]}
r_over = [x for x in pb.build_rows(g, METRICS, {}, {}, {}, campaign_details=DET_OVER)
          if x["parent_sku"] == "hua1"][0]
check("开启花费不超过该父体总花费", r_over["ad_cost_on"] == r_over["ad_cost"],
      f'{r_over["ad_cost_on"]} vs {r_over["ad_cost"]}')

r_off = [x for x in pb.build_rows(g, METRICS, {}, {}, {}) if x["parent_sku"] == "hua1"][0]
check("没同步明细时留空，前端显示「—」", r_off["ad_cost_on"] is None,
      str(r_off["ad_cost_on"]))

r_none = [x for x in pb.build_rows(g, METRICS, {}, {}, {}, campaign_details={})
          if x["parent_sku"] == "hua1"][0]
check("明细里没有活动时是 0，不是空", r_none["ad_cost_on"] == 0,
      str(r_none["ad_cost_on"]))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
