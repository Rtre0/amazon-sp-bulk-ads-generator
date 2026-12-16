# -*- coding: utf-8 -*-
"""v2.30 验收：产品总览「开自动广告」历史平均竞价 + 默认竞价策略仅降低。

  1. 平均竞价口径（纯函数）：只算有花费的自动活动、默认竞价 + 4 组竞价平均、
     0 / 空值忽略、保留 1 位小数、没有历史时给出原因
  2. suggest_default_bids：近一年 + 含暂停 / 归档 + 花费为 0 剔除 +
     手动广告不计入 + 无历史兜底 + 缓存 + 失败不崩
  3. 竞价策略默认仅降低：自动 / 手动 / 类目 / Bulk 导出
"""
import os
import sys
import tempfile

os.environ["SELLFOX_HOME"] = tempfile.mkdtemp(prefix="bidhist_test_")

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

import datetime  # noqa: E402

import core.bid_history as bh  # noqa: E402
import core.sellfox_client as sf  # noqa: E402
import core.ad_copy as adc  # noqa: E402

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
print("v2.30 验收：产品总览开自动广告 · 历史平均竞价与默认竞价策略")
print("=" * 78)

# ---------------------------------------------------------------- 1. 纯函数口径
print("\n[1] 平均竞价口径（summarize_campaigns）")
s = bh.summarize_campaigns([
    {"default_bid": "25", "auto_bids": {"bid_close": "30", "bid_loose": "20",
                                        "bid_sub": "25", "bid_comp": "20"},
     "performance": {"ad_cost": 120.5}},
    {"default_bid": "0", "auto_bids": {"bid_close": "15", "bid_loose": "", "bid_sub": "0"},
     "performance": {"ad_cost": 30}},
    # 花费为 0：整条剔除，99 不参与平均
    {"default_bid": "99", "auto_bids": {"bid_close": "99"}, "performance": {"ad_cost": 0}},
])
check("花费为 0 的活动整条剔除", s["has_history"] and s["campaign_count"] == 2,
      f"campaign_count={s['campaign_count']}")
check("默认竞价 + 4 组竞价有效值一起平均",
      s["avg_bid"] == round((25 + 30 + 20 + 25 + 20 + 15) / 6, 1), str(s["avg_bid"]))
check("空值 / 0 竞价不参与计算", s["bid_count"] == 6, f"bid_count={s['bid_count']}")
check("花费只算有花费的活动", s["spend_total"] == 150.5, str(s["spend_total"]))
check("结果保留 1 位小数", s["avg_bid"] == 22.5, str(s["avg_bid"]))

s = bh.summarize_campaigns([])
check("没有活动 → 无历史 + 原因", s["has_history"] is False and s["avg_bid"] is None
      and "没有自动广告记录" in s["reason"], s["reason"])
s = bh.summarize_campaigns([{"default_bid": "25", "auto_bids": {}, "performance": {"ad_cost": 0}}])
check("只有 0 花费活动 → 无历史 + 原因", s["has_history"] is False
      and "没有花费大于 0" in s["reason"], s["reason"])
s = bh.summarize_campaigns([{"default_bid": "", "auto_bids": {}, "performance": {"ad_cost": 10}}])
check("有花费但读不到竞价 → 无历史 + 原因", s["has_history"] is False
      and "没有读到竞价" in s["reason"], s["reason"])

# ---------------------------------------------------------------- 2. suggest_default_bids
print("\n[2] 历史平均竞价：近一年 + 自动 + 有花费")
bh.clear_cache()
calls = {"campaigns": [], "search": []}

CAMPAIGNS = [
    {"campaignId": "c1", "name": "rs175矮桌_自动_20260101", "state": "enabled",
     "targetingType": "auto", "campaignTargetingType": "auto", "adCost": "120.5"},
    {"campaignId": "c2", "name": "rs175矮桌_自动_20260601", "state": "archived",
     "targetingType": "auto", "campaignTargetingType": "auto", "adCost": "50"},
    # 花费为 0 的自动活动：剔除
    {"campaignId": "c3", "name": "rs175矮桌_自动_20261101", "state": "paused",
     "targetingType": "auto", "adCost": "0"},
    # 手动活动：不算
    {"campaignId": "c4", "name": "rs175矮桌_手动_精准", "state": "enabled",
     "targetingType": "manual", "adCost": "300"},
    # 别的父体：不算
    {"campaignId": "c5", "name": "rs888垃圾桶_自动_20260101", "state": "enabled",
     "targetingType": "auto", "adCost": "80"},
]
SEARCH_ROWS = [
    {"campaignId": "c1", "matchType": "close_match", "originalBid": "30",
     "defaultBid": "25", "adCost": "60", "query": "a"},
    {"campaignId": "c1", "matchType": "loose_match", "originalBid": "20",
     "defaultBid": "25", "adCost": "30", "query": "b"},
    {"campaignId": "c1", "matchType": "substitutes", "originalBid": "25",
     "defaultBid": "25", "adCost": "20", "query": "c"},
    {"campaignId": "c1", "matchType": "complements", "originalBid": "20",
     "defaultBid": "25", "adCost": "10", "query": "d"},
    {"campaignId": "c2", "matchType": "close_match", "originalBid": "20",
     "defaultBid": "20", "adCost": "50", "query": "e"},
    {"campaignId": "c3", "matchType": "close_match", "originalBid": "99",
     "defaultBid": "99", "adCost": "0", "query": "f"},
]


class FakeDb:
    @staticmethod
    def get_shop(shop_id):
        return {"shop_id": shop_id, "shop_name": "演示店-JP"} if shop_id == "563248" else None

    @staticmethod
    def get_parent_sku_map(shop_id):
        return {"rs175": ["rs175-A"], "rs888": ["rs888-A"]}


import core.database as dbmod  # noqa: E402
_orig = (dbmod.get_shop, dbmod.get_parent_sku_map, sf.has_valid_cookies,
         sf.fetch_all_campaigns, sf.fetch_search_terms)
dbmod.get_shop = FakeDb.get_shop
dbmod.get_parent_sku_map = FakeDb.get_parent_sku_map
sf.has_valid_cookies = lambda: True


def fake_campaigns(shop_id, start, end, status_list=None, **kw):
    calls["campaigns"].append({"shop_id": shop_id, "start": start, "end": end,
                               "status": status_list})
    return list(CAMPAIGNS)


def fake_search(shop_id, campaign_ids, start, end, query_type="searchKeyword", **kw):
    calls["search"].append({"ids": list(campaign_ids), "start": start, "end": end,
                            "type": query_type})
    return [r for r in SEARCH_ROWS if r["campaignId"] in campaign_ids]


sf.fetch_all_campaigns = fake_campaigns
sf.fetch_search_terms = fake_search

today = datetime.date(2026, 12, 16)
res = bh.suggest_default_bids("563248", ["rs175", "rs888"], today=today)
check("接口返回 ok", res.get("ok") is True, str(res.get("error", "")))
check("近一年 = 365 天区间",
      res["range"]["start"] == "2025-12-16" and res["range"]["end"] == "2026-12-16",
      str(res["range"]))
check("拉活动时包含暂停 / 归档",
      calls["campaigns"] and set(calls["campaigns"][0]["status"]) ==
      {"enabled", "paused", "archived"}, str(calls["campaigns"][0]["status"]))
by = {it["parent_sku"]: it for it in res["items"]}
it175 = by["rs175"]
# c1: 25 + 30/20/25/20 = 5 个值；c2: 20 + 20 = 2 个值 → 160 / 7 = 22.857 → 22.9
check("rs175 有历史竞价", it175["has_history"] is True, str(it175))
check("平均竞价 = 有花费自动活动的默认竞价 + 4 组竞价平均",
      it175["avg_bid"] == 22.9, str(it175["avg_bid"]))
check("参与计算的活动数 / 竞价数 / 花费",
      it175["campaign_count"] == 2 and it175["bid_count"] == 7
      and it175["spend_total"] == 170.5, str(it175))
check("手动活动 / 别的父体 / 0 花费活动不参与",
      it175["campaign_count"] == 2 and it175["bid_count"] == 7)
check("rs888 有花费自动活动但无搜索词竞价 → 无历史 + 原因",
      by["rs888"]["has_history"] is False and by["rs888"]["avg_bid"] is None,
      str(by["rs888"]))
check("只给有花费的活动请求搜索词",
      sorted(calls["search"][0]["ids"]) == ["c1", "c2", "c5"], str(calls["search"]))

# 缓存：同店铺同父体 10 分钟内不再打 ERP
n_camp = len(calls["campaigns"])
res2 = bh.suggest_default_bids("563248", ["rs175"], today=today)
check("命中缓存不再拉活动", len(calls["campaigns"]) == n_camp and
      res2["items"][0]["avg_bid"] == 22.9)
bh.suggest_default_bids("563248", ["rs175"], today=today, refresh=True)
check("refresh=True 强制重拉", len(calls["campaigns"]) == n_camp + 1)

# 没有历史竞价的新品：rs888 已缓存；换一个新父体 rs999 没有任何活动
dbmod.get_parent_sku_map = lambda shop_id: {"rs175": [], "rs888": [], "rs999": []}
res3 = bh.suggest_default_bids("563248", ["rs999"], today=today)
check("新品 / 没开过广告 → 明确告知无历史竞价",
      res3["items"][0]["has_history"] is False
      and "没有自动广告记录" in res3["items"][0]["reason"], str(res3["items"][0]))

# 参数与失败兜底
res_bad = bh.suggest_default_bids("", [], today=today)
check("缺店铺 / 父体 → ok False", res_bad["ok"] is False and res_bad["error"])
res_noshop = bh.suggest_default_bids("__none__", ["rs175"], today=today)
check("店铺不存在 → ok False", res_noshop["ok"] is False and "店铺不存在" in res_noshop["error"])

bh.clear_cache()


def boom(*a, **kw):
    raise RuntimeError("ERP 连接失败")


sf.fetch_all_campaigns = boom
res_fail = bh.suggest_default_bids("563248", ["rs175"], today=today)
check("拉活动失败不崩、返回 ok False 并说明",
      res_fail["ok"] is False and "读取近一年广告活动失败" in res_fail["error"],
      str(res_fail.get("error")))

bh.clear_cache()
sf.fetch_all_campaigns = fake_campaigns
sf.fetch_search_terms = boom
res_fail2 = bh.suggest_default_bids("563248", ["rs175"], today=today)
it_fail = res_fail2["items"][0]
check("竞价拉取失败 → 无历史 + warning，页面会要求手动填",
      res_fail2["ok"] is True and it_fail["has_history"] is False
      and any("读取自动广告竞价失败" in w for w in res_fail2["warnings"]),
      f"{it_fail.get('reason')} / {res_fail2['warnings']}")

# 恢复打桩
dbmod.get_shop, dbmod.get_parent_sku_map, sf.has_valid_cookies, \
    sf.fetch_all_campaigns, sf.fetch_search_terms = _orig
bh.clear_cache()

# ---------------------------------------------------------------- 3. 默认竞价策略
print("\n[3] 竞价策略默认仅降低（自动 / 手动 / 类目 / Bulk）")
auto_c = sf.build_auto_ad_payload("560591", "rs175_自动_20261216")["spCampaignInfo"]
check("自动广告 payload 默认仅降低", auto_c["strategy"] == "legacyForSales", auto_c["strategy"])
man_c = sf.build_manual_ad_payload("560591", "rs175_手动", "rs175_手动")["spCampaignInfo"]
check("手动广告 payload 默认仅降低", man_c["strategy"] == "legacyForSales", man_c["strategy"])

import core.category_ads as ca  # noqa: E402
cat_payload = ca.build_category_payload(
    "560591", "rs175_手动类目_测试",
    {"category_id": "123", "path": "/a/b", "name": "测试"}, 100, 20,
    [{"msku": "rs175-A", "asin": "B0TEST0001"}],
)
check("类目广告默认仅降低",
      cat_payload["spCampaignInfo"]["strategy"] == "legacyForSales",
      cat_payload["spCampaignInfo"]["strategy"])

import main  # noqa: E402
check("手动广告接口直推策略归一：Bulk 文案 → 赛狐枚举",
      main._manual_strategy_of("Fixed bid") == "manual"
      and main._manual_strategy_of("Dynamic bids - down only") == "legacyForSales"
      and main._manual_strategy_of("legacyForSales") == "legacyForSales")
check("手动广告接口直推缺省仅降低",
      main._manual_strategy_of(None, "legacyForSales") == "legacyForSales")
check("开自动广告请求模型默认仅降低",
      main.AdCopyAutoAdRequest(shop_id="1", parent_sku="x").strategy
      == "Dynamic bids - down only")
check("类目广告创建请求模型默认仅降低",
      main.CategoryAdsCreateRequest(shop_id="1").strategy == "legacyForSales")

# Bulk 导出：不传 bidding_strategy 时默认仅降低
from core.bulk_generator import generate_bulk_excel  # noqa: E402
import pandas as pd  # noqa: E402
buf = generate_bulk_excel(
    [{"parent_sku": "rs175", "product_name": "矮桌", "assigned_budget": 100,
      "children": [{"msku": "rs175-A", "asin": "B0TEST0001"}]}],
    {"default_bid": 25, "include_targeting": True, "include_placement": False},
)
df = pd.read_excel(buf, sheet_name="Sponsored Products Campaigns", dtype=object)
plans = [str(v) for v in df["竞价方案"].dropna().unique()]
check("自动广告 Bulk 导出默认仅降低",
      plans == ["Dynamic bids - down only"], str(plans))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
