# -*- coding: utf-8 -*-
"""v2.15 验收测试：广告活动站点（亚马逊 / 亚马逊企业购）。

赛狐的 ``spCampaignInfo.campaignSite`` 决定活动投给谁：
  - ``amazonAll``      亚马逊全站买家（默认）
  - ``amazonBusiness`` 亚马逊企业购，只投 B2B 企业买家

企业购活动在亚马逊侧只有「企业购」一个广告位，顶部 / 商品页 / 其余搜索页
三个普通广告位必须留空，否则亚马逊会判为不适用广告位。这里锁住这条规则。

  1. 默认站点
  2. 全站站点：三个普通广告位照常提交，企业购广告位不提交
  3. 企业购站点：三个普通广告位必须为 None，企业购广告位生效
  4. 企业购站点但没填溢价：不提交（None）
  5. 站点值原样透传（归一化在接口层做，payload 层不猜）
"""
import os
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")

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


def build(**kw):
    return sf.build_auto_ad_payload("560591", "hua001_猫爬架_自动_20261124", **kw)["spCampaignInfo"]


print("=" * 78)
print("v2.15 验收：广告活动站点（亚马逊 / 企业购）")
print("=" * 78)

# ---------------------------------------------------------------- 1. 默认
print("\n[1] 默认站点")
c = build()
check("默认 campaignSite = amazonAll", c["campaignSite"] == "amazonAll", c["campaignSite"])
check("默认不提交企业购广告位", c["placementSiteAmazonBusiness"] is None,
      str(c["placementSiteAmazonBusiness"]))
check("默认不提交三个普通广告位",
      c["placementTop"] is None and c["placementProductPage"] is None
      and c["placementRestOfSearch"] is None)
check("其它必填字段不受影响",
      c["targetingType"] == "auto" and c["dailyBudget"] == "100"
      and c["strategy"] == "legacyForSales")

# ---------------------------------------------------------------- 2. 全站
print("\n[2] 亚马逊全站：三个普通广告位照常提交")
c = build(placement_top="50", placement_product_page="40",
          placement_rest_of_search="20", placement_business="30")
check("顶部 50", c["placementTop"] == "50", str(c["placementTop"]))
check("商品页 40", c["placementProductPage"] == "40", str(c["placementProductPage"]))
check("其余 20", c["placementRestOfSearch"] == "20", str(c["placementRestOfSearch"]))
check("全站活动不提交企业购广告位（即使传了）",
      c["placementSiteAmazonBusiness"] is None, str(c["placementSiteAmazonBusiness"]))
check("campaignSite = amazonAll", c["campaignSite"] == "amazonAll", c["campaignSite"])

# ---------------------------------------------------------------- 3. 企业购
print("\n[3] 亚马逊企业购：只留企业购广告位")
c = build(campaign_site="amazonBusiness", placement_business="30",
          placement_top="50", placement_product_page="40",
          placement_rest_of_search="20")
check("campaignSite = amazonBusiness", c["campaignSite"] == "amazonBusiness", c["campaignSite"])
check("企业购广告位 30", c["placementSiteAmazonBusiness"] == "30",
      str(c["placementSiteAmazonBusiness"]))
check("顶部被清空", c["placementTop"] is None, str(c["placementTop"]))
check("商品页被清空", c["placementProductPage"] is None, str(c["placementProductPage"]))
check("其余搜索页被清空", c["placementRestOfSearch"] is None, str(c["placementRestOfSearch"]))
check("0 溢价也要原样提交（企业购只有这一个广告位，0 是合法值）",
      build(campaign_site="amazonBusiness", placement_business="0")["placementSiteAmazonBusiness"] == "0")

# ---------------------------------------------------------------- 4. 企业购没填
print("\n[4] 企业购站点但没填溢价")
c = build(campaign_site="amazonBusiness")
check("不提交企业购广告位", c["placementSiteAmazonBusiness"] is None,
      str(c["placementSiteAmazonBusiness"]))
check("站点仍是企业购", c["campaignSite"] == "amazonBusiness", c["campaignSite"])

# ---------------------------------------------------------------- 5. 透传
print("\n[5] 站点值透传")
check("amazonHaul 原样透传（不猜、不拦）",
      build(campaign_site="amazonHaul")["campaignSite"] == "amazonHaul")
check("未知值原样透传（归一化由接口层负责）",
      build(campaign_site="__x__")["campaignSite"] == "__x__")
check("amazonHaul 不当作企业购处理（广告位照常）",
      build(campaign_site="amazonHaul", placement_top="50")["placementTop"] == "50")

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
