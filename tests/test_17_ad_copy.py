# -*- coding: utf-8 -*-
"""v2.22 验收测试：出单复制广告的数据还原与命名。

只测纯逻辑，不碰网络：
  1. 出单聚合：自然单 / 广告单不区分，取消单也算作出单，但件数单独记
  2. 父体归属：子 ASIN → MSKU → 父 ASIN → SKU 前缀
  3. 防重名：原名被占用时 _复制1 / _复制2 顺延，大小写不敏感
  4. 配置还原：活动级配置 + 关键词 / 商品投放 / 自动竞价，选区无数据时写提示
  5. 复制 payload：关键词与 ASIN 混投自动拆两条、过期结束日期改今天开始
"""
import datetime
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

from core import ad_copy as ac  # noqa: E402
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
print("v2.22 验收：出单复制广告")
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

print()
print(f"结果：PASS {OK}  FAIL {FAIL}")
