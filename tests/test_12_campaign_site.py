# -*- coding: utf-8 -*-
"""v2.15 验收测试：广告活动站点（亚马逊及其他网站 / 企业购 / Haul）。

亚马逊后台的「站点」三选一，对应 ``spCampaignInfo.campaignSite``：
  - ``amazonAll``      亚马逊及其他网站（站内 + 站外精选网站/App）
  - ``amazonBusiness`` 亚马逊企业购，只投 B2B 企业买家
  - ``amazonHaul``     亚马逊 Haul 低价商城

广告位跟着站点走，这是亚马逊侧的硬规则：
  - amazonAll      → 顶部 / 商品页 / 其余搜索页 三个普通广告位
  - amazonBusiness → 只有「企业购」一个，三个普通广告位必须留空
  - amazonHaul     → 一个都不提交（Haul 商城没有这些位置）

  1. 默认站点
  2. 全站站点：三个普通广告位照常提交，企业购广告位不提交
  3. 企业购站点：三个普通广告位必须为 None，企业购广告位生效
  4. Haul 站点：一个广告位都不提交
  5. 企业购站点但没填溢价：不提交（None）
  6. 站点值原样透传（归一化在接口层做，payload 层不猜）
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

# ---------------------------------------------------------------- 4. Haul
print("\n[4] 亚马逊 Haul：一个广告位都不提交")
c = build(campaign_site="amazonHaul", placement_top="50", placement_product_page="40",
          placement_rest_of_search="20", placement_business="30")
check("campaignSite = amazonHaul", c["campaignSite"] == "amazonHaul", c["campaignSite"])
check("顶部被清空", c["placementTop"] is None, str(c["placementTop"]))
check("商品页被清空", c["placementProductPage"] is None, str(c["placementProductPage"]))
check("其余搜索页被清空", c["placementRestOfSearch"] is None, str(c["placementRestOfSearch"]))
check("企业购广告位也不提交", c["placementSiteAmazonBusiness"] is None,
      str(c["placementSiteAmazonBusiness"]))
_haul_full = sf.build_auto_ad_payload("560591", "haul_probe", campaign_site="amazonHaul")
check("Haul 不影响 4 组自动竞价",
      _haul_full["spTargetInfo"]["queryHighRelMatchesBid"] == "25")
check("Haul 不影响 targetingType",
      _haul_full["spCampaignInfo"]["targetingType"] == "auto")

# ---------------------------------------------------------------- 5. 企业购没填
print("\n[5] 企业购站点但没填溢价")
c = build(campaign_site="amazonBusiness")
check("不提交企业购广告位", c["placementSiteAmazonBusiness"] is None,
      str(c["placementSiteAmazonBusiness"]))
check("站点仍是企业购", c["campaignSite"] == "amazonBusiness", c["campaignSite"])

# ---------------------------------------------------------------- 6. 透传
print("\n[6] 站点值透传")
check("amazonHaul 原样透传（不猜、不拦）",
      build(campaign_site="amazonHaul")["campaignSite"] == "amazonHaul")
check("未知值原样透传（归一化由接口层负责）",
      build(campaign_site="__x__")["campaignSite"] == "__x__")
check("amazonHaul 清空普通广告位（Haul 商城没有这三个位置）",
      build(campaign_site="amazonHaul", placement_top="50")["placementTop"] is None)
check("未知站点按普通站点处理（广告位照常，不误清空）",
      build(campaign_site="__x__", placement_top="50")["placementTop"] == "50")

# ------------------------------------------------- 7. 登录态失效不能被当成空数据
# 实测：Cookie 过期后赛狐所有网关都返回 {"code":2001,"msg":"验证失败","data":null}，
# HTTP 依然是 200。如果把它当「空数据」处理，广告状态会全部显示「未开启」、
# 出单量会全部显示 0 —— 用户会照着假数据去批量建活动。必须显式抛错。
print("\n[7] 登录态失效（code=2001）必须抛错，不能当成「没有数据」")
check("2001 在失效码集合里", 2001 in sf.AUTH_ERROR_CODES)


def _raises(payload):
    try:
        sf._raise_if_auth_failed(payload, "campaign/getAllCampaignData")
        return False
    except RuntimeError as exc:
        return "重新登录" in str(exc)


check("2001 抛错", _raises({"code": 2001, "msg": "验证失败", "data": None}))
check("2001 抛错（403 也算）", _raises({"code": 403, "msg": "forbidden"}))
check("code=0 不抛错", not _raises({"code": 0, "data": {"rows": []}}))
check("code=200 不抛错（不是失效码）", not _raises({"code": 200, "data": {}}))
check("没有 code 字段不抛错", not _raises({"data": {"rows": []}}))
check("空响应不抛错", not _raises(None))

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(1 if FAIL else 0)
