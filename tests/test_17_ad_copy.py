# -*- coding: utf-8 -*-
"""v2.23 验收测试：出单复制广告的数据还原、本地快照与命名。

只测纯逻辑，不碰网络：
  1. 出单聚合：自然单 / 广告单不区分，取消单也算作出单，但件数单独记
  2. 父体归属：子 ASIN → MSKU → 父 ASIN → SKU 前缀
  3. 防重名：原名被占用时 _复制1 / _复制2 顺延，大小写不敏感
  4. 配置还原：活动级配置 + 关键词 / 商品投放 / 自动竞价，选区无数据时写提示
  5. 复制 payload：关键词与 ASIN 混投自动拆两条、过期结束日期改今天开始
"""
import datetime
import os
import sqlite3
import sys
import tempfile
from unittest.mock import patch

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core import ad_copy as ac  # noqa: E402
from core import ad_copy_store as acs  # noqa: E402
from core import sellfox_client as sf  # noqa: E402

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
print("v2.23 验收：出单复制广告")
print("=" * 78)

print("\n[1] 出单聚合（取消单也算作出单）")
orders = [
    {
        "amazonOrderId": "O-1", "orderStatus": "Shipped", "purchaseDate": "2026-12-01 01:16:49",
        "orderItemVoList": [
            {"asin": "B0CHILD01", "sellerSku": "rs175-a", "parentAsin": "B0PARENT1",
             "quantityOrdered": 2, "imageUrl": "https://img/1.jpg"},
        ],
    },
    {
        "amazonOrderId": "O-2", "orderStatus": "Canceled", "purchaseDate": "2026-12-02 09:20:00",
        "orderItemVoList": [
            {"asin": "B0CHILD02", "sellerSku": "rs175-b", "parentAsin": "B0PARENT1",
             "quantityOrdered": 0, "imageUrl": ""},
        ],
    },
    {
        "amazonOrderId": "O-3", "orderStatus": "Unshipped",
        "orderItemVoList": [
            {"asin": "B0GONE", "sellerSku": "rs122-80*50-A", "parentAsin": "B0OLD",
             "quantityOrdered": 1, "imageUrl": ""},
        ],
    },
    {
        "amazonOrderId": "O-4", "orderStatus": "Shipped",
        "orderItemVoList": [
            {"asin": "B0UNKNOWN", "sellerSku": "nope", "parentAsin": "B0NO",
             "quantityOrdered": 9, "imageUrl": ""},
        ],
    },
]
metrics, stats = ac.build_order_parents(
    orders,
    {"B0CHILD01": "rs175", "B0CHILD02": "rs175"},
    ["rs175", "rs122"],
    msku_to_parent={"RS175-A": "rs175", "RS175-B": "rs175"},
    parent_asin_to_parent={"B0PARENT1": "rs175"},
    sku_prefix_matcher=__import__("core.product_sales", fromlist=["_match_by_sku_prefix"])._match_by_sku_prefix,
)
check("命中 2 个父体（未映射行丢弃）", sorted(metrics) == ["rs122", "rs175"], str(sorted(metrics)))
check("取消单也计入订单数", metrics["rs175"]["orders"] == 2, str(metrics["rs175"]))
check("取消单单独记账", metrics["rs175"]["cancelled"] == 1)
check("取消单不计件数", metrics["rs175"]["qty"] == 2)
check("去重订单号", metrics["rs175"]["order_ids"] == 2)
check("保留商品图片", metrics["rs175"]["images"] == "https://img/1.jpg")
check("记录首次 / 最近出单日期",
      metrics["rs175"]["first_order_date"] == "2026-12-01" and
      metrics["rs175"]["last_order_date"] == "2026-12-02", str(metrics["rs175"]))
check("出单日期按最近优先",
      metrics["rs175"]["order_dates"][:2] == ["2026-12-02", "2026-12-01"],
      str(metrics["rs175"]["order_dates"]))
check("父 ASIN 变更后用 SKU 前缀兜底", metrics["rs122"]["orders"] == 1, str(metrics["rs122"]))
check("认不出的订单行计数", stats["unmapped_items"] == 1, str(stats))

print("\n[2] 防重名")
check("原名可用时原样返回", ac.next_copy_name("hch574矮桌-手动-广泛ちゃぶ台", []) ==
      "hch574矮桌-手动-广泛ちゃぶ台")
check("重名顺延 _复制1", ac.next_copy_name("A广告", ["A广告"]) == "A广告_复制1")
check("复制1也占用则顺延 _复制2",
      ac.next_copy_name("A广告", ["a广告", "A广告_复制1"]) == "A广告_复制2")
check("空名称兜底", ac.next_copy_name("", []) == "广告活动")
check("0 条广告归为优先新开", ac.ad_count_tier(0)["tier"] == "none")
check("1-3 条归为优先放量", ac.ad_count_tier(3)["tier"] == "low")
check("8 条以上归为不建议复制", "不建议" in ac.ad_count_tier(8)["tier_label"])

print("\n[3] 活动配置还原")
row = {
    "campaignId": "123456789012345", "name": "hch574矮桌-手动-广泛ちゃぶ台_20261201",
    "state": "enabled", "campaignTargetingType": "manual", "strategy": "legacyForSales",
    "dailyBudget": "800", "defaultBid": "22", "portfolioId": "P-1",
    "startDate": "20261201", "endDate": "2026-12-31", "campaignSite": "amazonAll",
    "placementTop": "30", "placementProductPage": "0", "placementRestOfSearch": "10",
}
cfg = ac.campaign_config(row)
check("活动 ID / 名称", cfg["campaign_id"] == "123456789012345" and cfg["name"].startswith("hch574"))
check("20261201 归一化成 2026-12-01", cfg["start_date"] == "2026-12-01", cfg["start_date"])
check("预算 / 策略 / 广告位", cfg["daily_budget"] == "800" and
      cfg["strategy"] == "legacyForSales" and cfg["placement_top"] == "30")
check("全站活动", cfg["campaign_site"] == "amazonAll")

ads = [
    {"campaignId": "123456789012345", "sku": "hch574-a", "asin": "B0OWN01"},
    {"campaignId": "999", "sku": "other-a", "asin": "B0OTHER"},
]
terms = [
    {"campaignId": "123456789012345", "query": "ちゃぶ台", "matchType": "broad",
     "originalBid": "18", "adGroupType": "manual",
     "impressions": 1000, "clicks": 50, "adCost": 900, "adOrderNum": 5, "adSale": 6000},
    {"campaignId": "123456789012345", "query": "B0RIVAL001", "targetingExpression": "asin=B0RIVAL001",
     "originalBid": "25", "_ad_copy_dimension": "asin",
     "impressions": 9999, "clicks": 999, "adCost": 8888, "adOrderNum": 99, "adSale": 99999},
    # 搜索词维度里的自家商品 ASIN 不能当成商品投放词
    {"campaignId": "123456789012345", "query": "B0OWN00001", "matchType": "exact",
     "originalBid": "20", "adGroupType": "manual"},
]
index = ac.build_campaign_index([row], ads, terms, {"hch574": ["hch574-a", "hch574-b"]})
check("按广告商品认到父体", list(index) == ["hch574"], str(list(index)))
c = index["hch574"]["123456789012345"]
check("还原关键词（query 字段）", len(c["keywords"]) == 1 and
      c["keywords"][0]["keywordText"] == "ちゃぶ台", str(c["keywords"]))
check("还原商品投放（只认 B0 开头）", len(c["targetings"]) == 1 and
      c["targetings"][0]["asin"] == "B0RIVAL001", str(c["targetings"]))
check("广告商品进入 payload", c["products"][0]["sku"] == "hch574-a")
check("有投放数据时没有缺词提示", c["config_note"] == "", c["config_note"])
perf = c["performance"]
check("还原广告花费（两个维度不重复相加）", perf["ad_cost"] == 900, str(perf))
check("还原广告订单", perf["ad_orders"] == 5, str(perf))
check("算出 ACOS / CPC / CTR", perf["acos"] == 15.0 and perf["cpc"] == 18.0 and perf["ctr"] == 5.0, str(perf))

auto_row = {**row, "campaignId": "222", "name": "rs122-自动", "campaignTargetingType": "auto"}
auto_terms = [
    {"campaignId": "222", "matchType": "close-match", "originalBid": "31", "adGroupType": "auto"},
    {"campaignId": "222", "targetingExpression": "substitutes", "originalBid": "26", "adGroupType": "auto"},
]
auto_index = ac.build_campaign_index([auto_row], [{"campaignId": "222", "sku": "rs122-a"}],
                                     auto_terms, {"rs122": ["rs122-a"]})
ab = auto_index["rs122"]["222"]["auto_bids"]
check("自动广告精准竞价还原", ab.get("bid_close") == "31", str(ab))
check("自动广告竞品竞价还原", ab.get("bid_sub") == "26", str(ab))

empty_index = ac.build_campaign_index([row], [], [], {"rs175": []})
check("认不到父体时不硬塞", empty_index == {}, str(empty_index))

print("\n[4] 复制 payload")
payloads = ac.copy_payloads(c, "STORE1", "hch574-复制1", sf=sf,
                            today=datetime.date(2026, 12, 2))
check("关键词 + 商品投放拆成两条", len(payloads) == 2, str(len(payloads)))
names = [p["spCampaignInfo"]["name"] for p in payloads]
check("第二条带 _ASIN", names == ["hch574-复制1", "hch574-复制1_ASIN"], str(names))
check("关键词活动 keywordTarget=True", payloads[0]["spTargetInfo"]["keywordTarget"] is True)
check("商品投放活动 keywordTarget=False", payloads[1]["spTargetInfo"]["keywordTarget"] is False)
check("开始日期已过则改成今天开始", payloads[0]["spCampaignInfo"]["startDateStr"] == "2026-12-02" and
      payloads[0]["spCampaignInfo"]["endDateStr"] == "2026-12-31")
expired = ac.copy_payloads({**c, "end_date": "2026-11-30"}, "STORE1", "过期", sf=sf,
                           today=datetime.date(2026, 12, 2))[0]["spCampaignInfo"]
check("结束日期已过则清空", expired["startDateStr"] == "2026-12-02" and expired["endDateStr"] == "")
check("预算 / 广告位沿用原活动", payloads[0]["spCampaignInfo"]["dailyBudget"] == "800" and
      payloads[0]["spCampaignInfo"]["placementTop"] == "30")

auto_payload = ac.copy_payloads(auto_index["rs122"]["222"], "STORE1", "rs122-自动_复制1",
                                sf=sf, today=datetime.date(2026, 12, 2))[0]
check("自动广告复制四组竞价", auto_payload["spTargetInfo"]["queryHighRelMatchesBid"] == "31" and
      auto_payload["spTargetInfo"]["asinSubstituteRelatedBid"] == "26")
check("自动广告 targetingType=auto", auto_payload["spCampaignInfo"]["targetingType"] == "auto")

biz_cfg = {**c, "campaign_site": "amazonBusiness", "placement_business": "60"}
biz = ac.copy_payloads(biz_cfg, "STORE1", "企业购_复制1", sf=sf,
                       today=datetime.date(2026, 12, 2))[0]["spCampaignInfo"]
check("企业购站点还原", biz["campaignSite"] == "amazonBusiness" and
      biz["placementSiteAmazonBusiness"] == "60" and biz["placementTop"] is None)

for bad in ({"products": [], "keywords": c["keywords"]},
            {"products": c["products"], "keywords": [], "targetings": []}):
    try:
        ac.copy_payloads(bad, "STORE1", "空活动", sf=sf)
        check("残缺配置必须拒绝创建", False, str(bad))
    except ValueError:
        check("残缺配置必须拒绝创建", True)

print("\n[5] 本地快照")
tmpdir = tempfile.mkdtemp(prefix="adcopy_")
conn = sqlite3.connect(os.path.join(tmpdir, "snap.db"))
conn.row_factory = sqlite3.Row
acs.ensure_schema(conn)
now = datetime.datetime(2026, 12, 3, 9, 0, 0)
snap_preview = {
    "ok": True,
    "rows": [{"parent_sku": "rs175", "campaigns": [{"campaign_id": "111", "name": "A"}]}],
    "summary": {"parents": 1, "campaigns": 1},
    "warnings": [],
}
meta = acs.save_snapshot(
    "acc1", "STORE1", "2026-12-01", "2026-12-03",
    snap_preview, [{"campaignId": "111", "name": "A"}],
    ttl_seconds=3600, conn=conn, now=now,
)
check("快照写入返回同步时间", meta["synced_at"] == "2026-12-03 09:00:00", str(meta))
check("快照默认有效", meta["fresh"] is True and meta["ttl_seconds"] == 3600)
local = acs.load_snapshot("acc1", "STORE1", "2026-12-01", "2026-12-03",
                          conn=conn, now=now + datetime.timedelta(minutes=30))
check("能按账号/店铺/区间读回快照", local is not None and
      local["preview"]["rows"][0]["parent_sku"] == "rs175")
check("读回时标记为本地来源", local["sync"]["source"] == "local" and
      local["sync"]["fresh"] is True, str(local["sync"]))
check("快照带活动名列表供防重名", local["campaigns"][0]["name"] == "A")
expired = acs.load_snapshot("acc1", "STORE1", "2026-12-01", "2026-12-03",
                            conn=conn, now=now + datetime.timedelta(hours=2))
check("超过 TTL 标记过期", expired["sync"]["fresh"] is False)
check("不同账号不会串快照",
      acs.load_snapshot("acc2", "STORE1", "2026-12-01", "2026-12-03",
                        conn=conn, now=now) is None)
acs.save_snapshot("acc1", "STORE1", "2026-10-01", "2026-10-02", {}, [],
                  conn=conn, now=now - datetime.timedelta(days=40))
acs.save_snapshot("acc1", "STORE1", "2026-12-01", "2026-12-03", snap_preview, [],
                  conn=conn, now=now)
check("超过 30 天的旧区间快照自动清理",
      acs.load_snapshot("acc1", "STORE1", "2026-10-01", "2026-10-02",
                        conn=conn, now=now) is None)

print("\n[6] 复制后写回本地快照")
base_campaigns = [
    {"campaign_id": str(100 + i), "name": f"A{i}", "state": "enabled",
     "keywords": [{"keywordText": "x", "matchType": "broad", "bid": "10"}],
     "targetings": [], "auto_bids": {}, "performance": {}}
    for i in range(3)
]
copy_preview = {
    "rows": [{"parent_sku": "rs175", "orders": 2, "qty": 3, "tier": "low",
              "tier_label": "1-3 条 · 优先放量", "campaigns": base_campaigns}],
    "summary": {"campaigns": 3, "tiers": {"none": 0, "low": 1, "mid": 0, "high": 0}},
    "sync": {"pending_verify": 0},
}
copy_results = [
    {"success": True, "campaign_id": "100", "source_campaign_id": "100",
     "new_campaign_id": "900", "campaign_name": "A0_复制1", "target_type": "keyword"},
    {"success": False, "campaign_id": "101", "campaign_name": "A1_复制1"},
]
updated = ac.apply_copy_to_preview(copy_preview, copy_results, now=now)
src0 = updated["rows"][0]["campaigns"][0]
new0 = updated["rows"][0]["campaigns"][-1]
check("原活动标记已复制", src0["copied"] is True and src0["selected"] is False)
check("新活动写入本地并标待核对",
      new0["campaign_id"] == "900" and new0["just_created"] is True and
      new0["pending_verify"] is True and new0["source_campaign_id"] == "100")
check("失败结果不会插进快照", len(updated["rows"][0]["campaigns"]) == 4)
check("父体广告条数重算并升级分级",
      updated["rows"][0]["campaign_count"] == 4 and updated["rows"][0]["tier"] == "mid",
      str(updated["rows"][0]))
check("汇总和待核对数量同步更新",
      updated["summary"]["campaigns"] == 4 and
      updated["sync"]["pending_verify"] == 1 and
      updated["sync"]["local_update_count"] == 1)
check("新活动表现清零", new0["performance"]["ad_cost"] == 0 and
      new0["performance"]["roas"] == 0)

acs.invalidate_snapshot("acc1", "STORE1", "2026-12-01", "2026-12-03", conn=conn)
check("可删除指定快照",
      acs.load_snapshot("acc1", "STORE1", "2026-12-01", "2026-12-03",
                        conn=conn, now=now) is None)
conn.close()

print("\n[7] 预览本地优先")
import main as app_main  # noqa: E402
local_preview = {
    "ok": True, "shop_id": "STORE1", "rows": [], "summary": {}, "warnings": [],
    "sync": {"synced_at": "2026-12-03 09:00:00", "fresh": True, "source": "local"},
}
with patch.object(app_main.db, "get_shop", return_value={"shop_id": "STORE1", "account_id": "acc1"}), \
     patch.object(app_main.adcs, "load_snapshot", return_value={
         "preview": local_preview, "campaigns": [], "sync": local_preview["sync"],
     }), \
     patch.object(app_main.sf, "has_valid_cookies", return_value=False):
    got, _ = app_main._ad_copy_snapshot("STORE1", "2026-12-01", "2026-12-03")
check("本地快照有效时不调用赛狐", got is local_preview and
      got["sync"]["source"] == "local")
slim = app_main._ad_copy_campaign_names([
    {"campaignId": "1", "name": "A", "adCost": "999", "raw": "x" * 100},
    {"campaignId": "2", "name": "B"},
])
check("本地只存活动 ID 和名称，避免快照膨胀",
      slim == [{"campaignId": "1", "name": "A"}, {"campaignId": "2", "name": "B"}],
      str(slim))

stale_preview = {
    **local_preview,
    "sync": {"synced_at": "2026-12-01 09:00:00", "fresh": False, "source": "local"},
}
with patch.object(app_main.db, "get_shop", return_value={"shop_id": "STORE1", "account_id": "acc1"}), \
     patch.object(app_main.adcs, "load_snapshot", return_value={
         "preview": stale_preview, "campaigns": [], "sync": stale_preview["sync"],
     }), \
     patch.object(app_main.sf, "has_valid_cookies", return_value=False):
    got, _ = app_main._ad_copy_snapshot("STORE1", "2026-12-01", "2026-12-03")
check("Cookie 失效时降级显示旧快照",
      got["sync"]["fresh"] is False and
      any("上次本地快照" in w for w in got["warnings"]), str(got.get("warnings")))

print("\n[8] 复制成功后写回本地并返回正确结果")
copy_cfg = ac.campaign_config({
    "campaignId": "111", "name": "rs175矮桌-手动", "state": "enabled",
    "campaignTargetingType": "manual", "strategy": "manual",
    "dailyBudget": "100", "defaultBid": "20",
    "startDate": "2026-12-01", "endDate": "2026-12-31",
})
copy_cfg["products"] = [{"sku": "rs175-a", "asin": "B0OWN00001"}]
copy_cfg["keywords"] = [{"keywordText": "x", "matchType": "broad", "bid": "10"}]
copy_preview = {
    "ok": True, "shop_id": "STORE1",
    "rows": [{"parent_sku": "rs175", "orders": 2, "qty": 2, "tier": "low",
              "campaigns": [copy_cfg]}],
    "summary": {"campaigns": 1, "tiers": {"none": 0, "low": 1, "mid": 0, "high": 0}},
    "warnings": [],
    "sync": {"synced_at": "2026-12-03 09:00:00", "fresh": True, "source": "remote"},
}
saved = {}


def fake_save(account_id, shop_id, start_date, end_date, preview, campaigns,
              ttl_seconds=0, **kwargs):
    saved.update({"preview": preview, "campaigns": campaigns})
    return {"synced_at": "2026-12-03 09:05:00", "expires_at": "2026-12-03 15:05:00",
            "ttl_seconds": ttl_seconds, "age_seconds": 0, "fresh": True,
            "pending_verify": 1}


with patch.object(app_main.db, "get_shop", return_value={"shop_id": "STORE1", "account_id": "acc1"}), \
     patch.object(app_main, "_ad_copy_snapshot", return_value=(copy_preview, [{"campaignId": "111", "name": "rs175矮桌-手动"}])), \
     patch.object(app_main.sf, "use_account", return_value=__import__("contextlib").nullcontext()), \
     patch.object(app_main.sf, "create_sp_ad", return_value={"code": 0}), \
     patch.object(app_main.sf, "check_create_result", return_value={
         "success": True, "campaign_id": "NEW1", "errors": [],
     }), \
     patch.object(app_main.adcs, "save_snapshot", side_effect=fake_save):
    resp = app_main.create_ad_copy(app_main.AdCopyCreateRequest(
        shop_id="STORE1", start_date="2026-12-01", end_date="2026-12-03",
        campaign_ids=["111"],
    ))
check("复制结果保留原活动 ID 供前端定位",
      resp["results"][0]["campaign_id"] == "111" and
      resp["results"][0]["source_campaign_id"] == "111", str(resp["results"][0]))
check("新活动 ID 单独返回", resp["results"][0]["new_campaign_id"] == "NEW1")
check("复制成功写回本地快照", resp["local_saved"] is True and
      saved["preview"]["rows"][0]["campaigns"][-1]["just_created"] is True)
check("本地快照补上新活动名", saved["campaigns"][-1]["campaignId"] == "NEW1")
check("返回同步状态供前端展示", resp["sync"]["source"] == "local_update")

# 创建失败的子模块错误文案字段名不统一（实测活动是 campaignErrMsg，投放是 errMsg）
_r = app_main.sf.check_create_result({"code": 0, "data": {
    "campaignResp": {"code": -1, "campaignErrMsg": "campaign name has invalid characters"},
    "groupResp": {"code": -1, "groupErrMsg": "bad group"},
    "targetResp": {"code": 0, "targetList": [{"code": -1, "index": 0, "errMsg": "关键词无效"}]},
}})
_all_err = " ".join(_r["errors"])
check("活动错误文案兼容 campaignErrMsg", "invalid characters" in _all_err, str(_r["errors"]))
check("广告组错误文案兼容 groupErrMsg", "bad group" in _all_err, str(_r["errors"]))
check("投放错误文案照旧读 errMsg", "关键词无效" in _all_err, str(_r["errors"]))
check("子模块失败时 success=False", _r["success"] is False)

print()
print(f"结果：PASS {OK}  FAIL {FAIL}")
