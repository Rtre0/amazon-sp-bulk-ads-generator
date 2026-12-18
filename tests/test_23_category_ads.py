# -*- coding: utf-8 -*-
"""v2.28 验收测试：出单驱动 · 手动类目投放（后端）。

覆盖：
  1. 命名规范（末级类目、/ 与 _ 清洗、128 字符只截断末级类目名）
  2. 类目归一化 / 中文备注（复用现有词库）/ 亚马逊链接 / 去重
  3. 代表子体 ASIN 选择（在售优先 → 出单最高 → 首个在售）
  4. 活动名反解（防重：已投放类目 / 手动类目已开数）
  5. 创建请求体（category 投放、keywordTarget=False、过滤无 MSKU 子体）
  6. 批量创建：前置校验拦截（同名 / 已投放 / 批内重复 / 缺 ID / 无子体）
  7. 活动名索引（内存缓存 / cached_only 不碰网络）
  8. Bulk Excel 类目行（category="<id>" 表达式 + 白名单校验）
  9. 出单缓存表（按店铺 + 区间读写、最近一次）
 10. 概览数据：无缓存 qty=None（显示「—」），有缓存回填父体/子体出单
 11. 手动更新出单数据：无权限抛错且绝不写入 0 单
 12. 账号权限校验（缺店铺 / 无登录态 / 账号不含该店）

运行：venv/Scripts/python.exe tests/test_23_category_ads.py
"""
import contextlib
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE)
sys.stdout.reconfigure(encoding="utf-8")
# 隔离数据目录，避免测试写项目内 data/local_store.db
os.environ["SELLFOX_HOME"] = tempfile.mkdtemp(prefix="sellfox_cat_test_")

import pandas as pd  # noqa: E402

import core.category_ads as ca  # noqa: E402
import core.bulk_generator as bg  # noqa: E402
import core.database as db  # noqa: E402
import core.product_sales as ps  # noqa: E402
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
print("v2.28 验收：出单驱动 · 手动类目投放（后端）")
print("=" * 78)

# ---------------------------------------------------------------- 1. 命名规范
print("\n[1] 命名规范")
check("取末级类目名", ca.leaf_of_path("/スポーツ＆アウトドア/ゴルフ/ゴルフパット練習器具") == "ゴルフパット練習器具")
check("支持全角箭头", ca.leaf_of_path("A＞B＞C") == "C")
check("空路径返回空", ca.leaf_of_path("") == "")
check("末级 / 与 _ 替换为 -", ca.clean_leaf("A/B_C") == "A-B-C")
name = ca.build_campaign_name("ff061", "陈列架", "/ホーム＆キッチン/手動ロースター", date_str="20261010")
check("标准命名格式", name == "ff061_陈列架_手动类目_手動ロースター_20261010", name)
name2 = ca.build_campaign_name("ff061", "陈列架", "/x/A_B", date_str="20261010")
check("末级清洗后拼入活动名", name2 == "ff061_陈列架_手动类目_A-B_20261010", name2)
long_leaf = "あ" * 200
name3 = ca.build_campaign_name("ff061", "陈列架", "/x/" + long_leaf, date_str="20261010")
check("超长截断到 128 字符", len(name3) == 128, str(len(name3)))
check("截断保留父 SKU / 品名 / 标记", name3.startswith("ff061_陈列架_手动类目_"), name3[:24])
check("截断保留日期后缀", name3.endswith("_20261010"), name3[-12:])
check("品名为空回退「商品」",
      ca.build_campaign_name("sku1", "", "/x/leaf", date_str="20261010") == "sku1_商品_手动类目_leaf_20261010")
name4 = ca.build_campaign_name("s" * 100, "n" * 100, "/x/leaf", date_str="20261010")
check("极端超长整串截断 128", len(name4) == 128, str(len(name4)))

# ---------------------------------------------------------------- 2. 类目归一化
print("\n[2] 类目归一化 / 中文备注 / 链接 / 去重")
cat = ca.normalize_category({"id": "251692011", "name": "手動ロースター", "path": "/ホーム＆キッチン/手動ロースター"})
check("标准类目字段", cat["category_id"] == "251692011" and cat["leaf"] == "手動ロースター", str(cat))
cat2 = ca.normalize_category({"categoryId": 123, "categoryPath": "/A/B"})
check("兼容 categoryId / categoryPath", cat2["category_id"] == "123" and cat2["leaf"] == "B", str(cat2))
cat3 = ca.normalize_category({"name": "単独"})
check("无 path 时补 /name", cat3["path"] == "/単独" and cat3["leaf"] == "単独", str(cat3))
enriched = ca.enrich_category({"id": "1", "path": "/ホーム＆キッチン/陳列棚"})
check("中文备注来自现有词库", enriched["zh_note"] == "陈列架", enriched["zh_note"])
check("类目 ID 生成亚马逊链接", enriched["amazon_url"] == "https://www.amazon.co.jp/s?rh=n%3A1", enriched["amazon_url"])
check("无 ID 降级为搜索链接",
      ca.amazon_category_url("", "ゴルフ") == "https://www.amazon.co.jp/s?k=%E3%82%B4%E3%83%AB%E3%83%95")
ded = ca.dedupe_categories([
    {"id": "1", "path": "/a/b"}, {"id": "1", "path": "/a/c"}, {"id": "2", "path": "/a/d"},
])
check("按类目 ID 去重且保序", len(ded) == 2 and ded[0]["leaf"] == "b" and ded[1]["leaf"] == "d")

# ---------------------------------------------------------------- 3. 代表 ASIN
print("\n[3] 代表子体 ASIN 选择")
children = [
    {"asin": "B01", "msku": "m1", "online_status": "online_amazon"},
    {"asin": "B02", "msku": "m2", "online_status": "online_amazon"},
    {"asin": "B03", "msku": "m3", "online_status": "offline_amazon"},
]
sales = {"by_asin": {"B01": {"qty": 2}, "B02": {"qty": 9}, "B03": {"qty": 99}}, "by_msku": {}}
picked = ca.choose_suggest_asin(children, sales)
check("取在售且出单最高的子体（排除非在售）",
      picked == {"asin": "B02", "source": "top_sale", "qty": 9}, str(picked))
picked2 = ca.choose_suggest_asin(children, {"by_asin": {}, "by_msku": {"M1": {"qty": 5}}})
check("按 MSKU 兜底命中出单", picked2["asin"] == "B01" and picked2["qty"] == 5, str(picked2))
picked3 = ca.choose_suggest_asin(children, {"by_asin": {}, "by_msku": {}})
check("无子体出单取首个在售", picked3 == {"asin": "B01", "source": "first_on_sale", "qty": 0}, str(picked3))
off_only = [
    {"asin": "B03", "online_status": "offline_amazon"},
    {"asin": "B04", "online_status": "inactive"},
]
picked4 = ca.choose_suggest_asin(off_only, None)
check("全部非在售取首个有 ASIN 子体",
      picked4["asin"] == "B03" and picked4["source"] == "first_child", str(picked4))
check("没有 ASIN 返回 none", ca.choose_suggest_asin([{"msku": "x"}], None)["source"] == "none")

# ---------------------------------------------------------------- 4. 活动名反解
print("\n[4] 活动名反解（已投放类目）")
known = ["ff061", "ab_cd", "ab_cd_x"]
check("标准名反解",
      ca.parse_manual_category_name("ff061_陈列架_手动类目_手動ロースター_20261010", known)
      == ("ff061", "手動ロースター"))
check("长父 SKU 优先匹配",
      ca.parse_manual_category_name("ab_cd_x_品名_手动类目_类目A_20261010", known)
      == ("ab_cd_x", "类目A"))
check("非手动类目活动返回空",
      ca.parse_manual_category_name("ff061_陈列架_手动_关键词_20261010", known) == ("", ""))
check("无日期尾也能解析",
      ca.parse_manual_category_name("ff061_品名_手动类目_类目B", known) == ("ff061", "类目B"))

# ---------------------------------------------------------------- 5. 创建请求体
print("\n[5] 创建请求体（1 类目 = 1 独立活动）")
payload = ca.build_category_payload(
    "100001",
    "ff061_陈列架_手动类目_手動ロースター_20261010",
    {"category_id": "251692011", "path": "/ホーム＆キッチン/手動ロースター", "name": "手動ロースター"},
    150, 30,
    [{"msku": "m1", "asin": "B01"}, {"msku": "", "asin": ""}],
    portfolio_id="P1", strategy="manual",
)
info = payload["spCampaignInfo"]
grp = payload["spGroupInfo"]
tgt = payload["spTargetInfo"]
check("活动名 / 日预算 / 组合",
      info["name"] == "ff061_陈列架_手动类目_手動ロースター_20261010"
      and info["dailyBudget"] == "150" and info["portfolioId"] == "P1")
check("投放类型 manual / 竞价策略透传",
      info["targetingType"] == "manual" and info["strategy"] == "manual")
check("商品投放面板（keywordTarget=False）",
      tgt["keywordTarget"] is False and tgt["autoTarget"] is False)
check("targetings 为 category 类型",
      len(tgt["targetings"]) == 1
      and tgt["targetings"][0]["type"] == "category"
      and tgt["targetings"][0]["categoryId"] == "251692011"
      and tgt["targetings"][0]["category"] == "/ホーム＆キッチン/手動ロースター"
      and tgt["targetings"][0]["bid"] == "30",
      str(tgt["targetings"]))
check("过滤无 MSKU 子体", grp["products"] == [{"sku": "m1", "asin": "B01"}], str(grp["products"]))
check("广告组默认竞价", grp["defaultBid"] == "30" and grp["name"] == info["name"])

# ---------------------------------------------------------------- 6. 批量创建校验
print("\n[6] 批量创建：前置校验拦截与成功回写")
_orig_resolve = ca.resolve_shop_account
_orig_index = ca.get_campaign_index
_orig_ctx = ca._use_account_ctx
_orig_create = sf.create_sp_ad
create_calls = []


def _fake_create(p):
    create_calls.append(p)
    return {
        "code": 0, "msg": "ok",
        "data": {
            "campaignResp": {"code": 0, "campaignId": "C1"},
            "groupResp": {"code": 0, "adGroupId": "G1"},
            "targetResp": {"targetList": [{"code": 0}]},
        },
    }


try:
    ca.resolve_shop_account = lambda sid: ({}, {"id": ""})
    ca.get_campaign_index = lambda sid, refresh=False, cached_only=False: {
        "ok": True,
        "names": ["p1_品名_手动类目_叶子B_20261010"],
        "manual_by_parent": {"p1": ["叶子A"]},
        "manual_enabled_counts": {"p1": 1},
    }
    ca._use_account_ctx = lambda acc: contextlib.nullcontext()
    sf.create_sp_ad = _fake_create
    ca.clear_campaign_cache()
    base = {
        "parent_sku": "p1", "product_name": "品名", "category_path": "/x/叶子C",
        "category_name": "叶子C", "budget": 100, "bid": 25,
        "children": [{"asin": "B01", "msku": "m1"}],
    }
    items = [
        {**base, "category_id": "111", "campaign_name": "p1_品名_手动类目_叶子C_20261010"},
        {**base, "category_id": "222", "campaign_name": "p1_品名_手动类目_叶子B_20261010"},
        {**base, "category_id": "333", "category_path": "/x/叶子A", "campaign_name": "p1_品名_手动类目_叶子A_20261010"},
        {**base, "category_id": "111", "campaign_name": "p1_品名_手动类目_叶子C2_20261010"},
        {**base, "category_id": "", "campaign_name": "p1_品名_手动类目_叶子D_20261010"},
        {**base, "category_id": "444", "children": [], "campaign_name": "p1_品名_手动类目_叶子E_20261010"},
    ]
    res = ca.create_campaigns("100001", items, portfolio_id="P1", strategy="manual", interval_sec=0)
    check("只有合法项调用赛狐", len(create_calls) == 1, str(len(create_calls)))
    check("合法项成功", res["results"][0]["success"] is True and res["results"][0]["campaign_id"] == "C1",
          str(res["results"][0]))
    check("summary 统计", res["summary"] == {"total": 6, "success": 1, "failed": 5}, str(res["summary"]))
    check("同名活动被拦截", "同名活动" in res["results"][1]["error"], res["results"][1]["error"])
    check("已投放同类目被拦截", "已投放" in res["results"][2]["error"], res["results"][2]["error"])
    check("批内重复类目被拦截", "重复" in res["results"][3]["error"], res["results"][3]["error"])
    check("缺有效类目 ID 被拦截", "类目 ID" in res["results"][4]["error"], res["results"][4]["error"])
    check("无子体被拦截", "子体" in res["results"][5]["error"], res["results"][5]["error"])
    check("调用赛狐的请求体是类目投放",
          create_calls[0]["spTargetInfo"]["targetings"][0]["categoryId"] == "111"
          and create_calls[0]["spTargetInfo"]["keywordTarget"] is False)
finally:
    ca.resolve_shop_account = _orig_resolve
    ca.get_campaign_index = _orig_index
    ca._use_account_ctx = _orig_ctx
    sf.create_sp_ad = _orig_create

# ---------------------------------------------------------------- 7. 活动名索引
print("\n[7] 活动名索引（防重 / 已投放 / 已开数）")
_orig_fetch_names = sf.fetch_campaign_names
try:
    ca.resolve_shop_account = lambda sid: ({}, {"id": ""})
    ca._use_account_ctx = lambda acc: contextlib.nullcontext()
    ca.clear_campaign_cache()
    fetched = []
    sf.fetch_campaign_names = lambda *a, **k: fetched.append(1) or []
    res_cached = ca.get_campaign_index("100001", cached_only=True)
    check("cached_only 未命中不碰网络", res_cached["ok"] is False and fetched == [], str(res_cached))

    sf.fetch_campaign_names = lambda *a, **k: [
        {"campaignName": "p1_品名_手动类目_叶子A_20261010", "state": "enabled"},
        {"campaignName": "p1_品名_手动类目_叶子B_20261010", "state": "paused"},
        {"campaignName": "other_手动_20261010", "state": "enabled"},
    ]
    ca.clear_campaign_cache("100001")
    idx = ca.get_campaign_index("100001", refresh=True)
    check("活动名总数", idx["ok"] is True and idx["count"] == 3, str(idx["count"]))
    check("手动类目归属父体", idx["manual_by_parent"] == {"p1": ["叶子A", "叶子B"]}, str(idx["manual_by_parent"]))
    check("已开启手动类目计数（暂停不计）", idx["manual_enabled_counts"] == {"p1": 1}, str(idx["manual_enabled_counts"]))
    check("新拉取 cached=False", idx["cached"] is False)
    idx2 = ca.get_campaign_index("100001")
    check("二次读取命中内存缓存", idx2["cached"] is True and idx2["count"] == 3)
finally:
    sf.fetch_campaign_names = _orig_fetch_names
    ca.clear_campaign_cache()
    ca.resolve_shop_account = _orig_resolve
    ca._use_account_ctx = _orig_ctx

# ---------------------------------------------------------------- 8. Bulk 类目行
print("\n[8] Bulk Excel 类目投放行")
buf = bg.generate_manual_keyword_bulk([
    {
        "parent_sku": "ff061", "product_name": "陈列架",
        "campaign_name": "ff061_陈列架_手动类目_手動ロースター_20261010",
        "daily_budget": 150, "default_bid": 30,
        "children": [{"msku": "m1", "asin": "B01"}],
        "categories": [{"category_id": "251692011", "bid": 30}],
    }
], {"bidding_strategy": "Fixed bid", "portfolio_id": "P1"})
df = pd.read_excel(buf)
pt = df[df["实体层级"] == "Product Targeting"]
check("生成 1 行 Product Targeting", len(pt) == 1, str(len(pt)))
check("投放表达式 category=\"<id>\"",
      str(pt.iloc[0][bg.TARGETING_EXPR_COLUMN]) == 'category="251692011"',
      str(pt.iloc[0][bg.TARGETING_EXPR_COLUMN]))
check("类目竞价", float(pt.iloc[0]["竞价"]) == 30, str(pt.iloc[0]["竞价"]))
check("活动行 1 条", int((df["实体层级"] == "Campaign").sum()) == 1)
check("广告组默认竞价", float(df[df["实体层级"] == "Ad Group"].iloc[0]["广告组默认竞价"]) == 30)
check("Product Ad 1 条", int((df["实体层级"] == "Product Ad").sum()) == 1)
check("不生成 Keyword 行", int((df["实体层级"] == "Keyword").sum()) == 0)
check("表达式白名单放行 category", bool(bg.MANUAL_CATEGORY_EXPR_RE.match('category="251692011"')))
check("表达式白名单拒绝非数字", not bg.MANUAL_CATEGORY_EXPR_RE.match('category="abc"'))

# ---------------------------------------------------------------- 9. 出单缓存表
print("\n[9] 出单数据本地缓存表")
db.init_db()
saved_at = db.save_category_sales_cache(
    "100001", "2026-09-11", "2026-10-10",
    {"metrics": {"p1": {"qty": 3}}, "children": {"by_asin": {}, "by_msku": {}}, "summary": {"total": 1}},
    updated_at="2026-10-10 10:00:00",
)
rec = db.get_category_sales_cache("100001", "2026-09-11", "2026-10-10")
check("按店铺 + 区间写入并读回", rec and rec["payload"]["metrics"]["p1"]["qty"] == 3, str(rec and rec["updated_at"]))
check("updated_at 原样返回", saved_at == "2026-10-10 10:00:00", saved_at)
latest = db.get_latest_category_sales_cache("100001")
check("读取最近一次缓存",
      latest and latest["start_date"] == "2026-09-11" and latest["end_date"] == "2026-10-10")
check("不存在的区间返回 None",
      db.get_category_sales_cache("100001", "2020-01-01", "2020-01-02") is None)
# 同店铺不同区间互不覆盖
db.save_category_sales_cache("100001", "2026-10-01", "2026-10-10", {"metrics": {}, "summary": {}}, updated_at="2026-10-11 09:00:00")
latest2 = db.get_latest_category_sales_cache("100001")
check("最近缓存取更新时间最新的", latest2["start_date"] == "2026-10-01", latest2["start_date"])

# ---------------------------------------------------------------- 10. 概览数据
print("\n[10] 概览数据：无缓存显示「—」，有缓存回填")
_orig_products = db.get_products_by_shop
_orig_get_cache = db.get_category_sales_cache
_orig_latest = db.get_latest_category_sales_cache
_orig_products_by_shop = db.get_products_by_shop
try:
    db.get_products_by_shop = lambda sid: [{
        "parent_sku": "p1", "parent_asin": "PA", "asin": "B01", "msku": "m1",
        "clean_zh_name": "陈列架", "raw_title": "陈列架 原题",
        "online_status": "online_amazon", "price": 1000, "image_url": "",
    }]
    db.get_category_sales_cache = lambda sid, s, e: None
    db.get_latest_category_sales_cache = lambda sid: None
    data = ca.build_overview_rows("100001", "2026-09-11", "2026-10-10")
    row = data["rows"][0]
    check("无缓存 sales_available=False", row["sales_available"] is False)
    check("无缓存父体 qty=None（不误写 0）", row["qty"] is None, str(row["qty"]))
    check("无缓存子体 qty=None", row["children"][0]["qty"] is None, str(row["children"][0]["qty"]))
    check("无缓存标记 exists=False", data["cache"]["exists"] is False)

    payload = {
        "metrics": {"p1": {"qty": 7, "orders": 5, "sales": 7000}},
        "children": {"by_asin": {"B01": {"qty": 7}}, "by_msku": {}},
        "summary": {"total": 1},
    }
    db.get_category_sales_cache = lambda sid, s, e: {
        "shop_id": "100001", "start_date": s, "end_date": e,
        "updated_at": "2026-10-10 10:00:00", "payload": payload,
    }
    db.get_latest_category_sales_cache = lambda sid: {
        "shop_id": "100001", "start_date": "2026-09-11", "end_date": "2026-10-10",
        "updated_at": "2026-10-10 10:00:00", "payload": payload,
    }
    data2 = ca.build_overview_rows(
        "100001", "2026-09-11", "2026-10-10",
        coverage={"p1": {"enabled": True, "state": "enabled", "auto_count": 1, "manual_count": 2, "other_count": 0}},
        manual_by_parent={"p1": ["叶子A"]},
        manual_enabled_counts={"p1": 1},
    )
    row2 = data2["rows"][0]
    check("有缓存父体出单量", row2["qty"] == 7 and row2["sales_available"] is True, str(row2["qty"]))
    check("有缓存子体出单量回填", row2["children"][0]["qty"] == 7, str(row2["children"][0]["qty"]))
    check("已开手动类目数", row2["cat_manual_count"] == 1, str(row2["cat_manual_count"]))
    check("已投放末级类目", row2["manual_leaves"] == ["叶子A"], str(row2["manual_leaves"]))
    check("广告状态来自 coverage",
          row2["ad_enabled"] is True and row2["auto_count"] == 1 and row2["manual_count"] == 2)
finally:
    db.get_products_by_shop = _orig_products
    db.get_category_sales_cache = _orig_get_cache
    db.get_latest_category_sales_cache = _orig_latest
    db.get_products_by_shop = _orig_products_by_shop

# ---------------------------------------------------------------- 11. sync_sales
print("\n[11] 手动更新出单数据（无权限不写 0 单）")
_orig_resolve2 = ca.resolve_shop_account
_orig_fetch_bundle = ps.fetch_shop_sales_bundle
_orig_save_cache = db.save_category_sales_cache
save_calls = []
try:
    db.save_category_sales_cache = lambda *a, **k: save_calls.append(a) or "2026-10-10 11:00:00"
    ca.resolve_shop_account = lambda sid: (_ for _ in ()).throw(
        ca.ShopAccessError("当前赛狐账号没有店铺 100001 的访问权限，无法读取该店铺数据")
    )
    try:
        ca.sync_sales("100001", "2026-09-11", "2026-10-10")
        check("无权限应抛 ShopAccessError", False)
    except ca.ShopAccessError as exc:
        check("无权限抛 ShopAccessError 并带原因", "访问权限" in str(exc), str(exc))
    check("无权限绝不写缓存（不误写 0 单）", save_calls == [], str(save_calls))

    try:
        ca.sync_sales("100001", "2026-10-10", "2026-09-11")
        check("开始晚于结束应报错", False)
    except ValueError as exc:
        check("开始晚于结束报错", "开始日期" in str(exc), str(exc))
    try:
        ca.sync_sales("100001", "", "")
        check("空日期应报错", False)
    except ValueError as exc:
        check("空日期报错", "起止日期" in str(exc), str(exc))
    try:
        ca.sync_sales("100001", "2026/09/11", "2026-10-10")
        check("非法日期格式应报错", False)
    except ValueError as exc:
        check("非法日期格式报错", "YYYY-MM-DD" in str(exc), str(exc))

    ca.resolve_shop_account = lambda sid: ({"shop_id": "100001"}, {"id": ""})
    ca._use_account_ctx = lambda acc: contextlib.nullcontext()
    ps.fetch_shop_sales_bundle = lambda sid, s, e: {
        "metrics": {"p1": {"qty": 3, "orders": 2, "sales": 3000}},
        "children": {"by_asin": {"B01": {"qty": 3}}, "by_msku": {}},
        "has_children": True, "summary": {"total": 1},
        "qty_source": "order", "no_data": False, "report_rows": 1, "order_rows": 2,
    }
    res = ca.sync_sales("100001", "2026-09-11", "2026-10-10")
    check("同步成功写缓存", res["ok"] is True and len(save_calls) == 1, str(len(save_calls)))
    check("缓存内容含父体与子体出单",
          res["payload"]["metrics"]["p1"]["qty"] == 3
          and res["payload"]["children"]["by_asin"]["B01"]["qty"] == 3)
    check("返回更新时间", res["updated_at"] == "2026-10-10 11:00:00", res["updated_at"])
finally:
    ca.resolve_shop_account = _orig_resolve2
    ca._use_account_ctx = _orig_ctx
    ps.fetch_shop_sales_bundle = _orig_fetch_bundle
    db.save_category_sales_cache = _orig_save_cache

# ---------------------------------------------------------------- 12. 账号权限
print("\n[12] 账号权限校验（错误原因明确）")
_orig_get_shop = db.get_shop
_orig_get_account = sf.get_account
try:
    db.get_shop = lambda sid: None
    try:
        ca.resolve_shop_account("100001")
        check("缺店铺应抛错", False)
    except ca.ShopAccessError as exc:
        check("缺店铺原因", "本地库没有店铺" in str(exc), str(exc))

    db.get_shop = lambda sid: {"shop_id": "100001", "shop_name": "演示店-JP", "account_id": "acc1"}
    sf.get_account = lambda *a: None
    try:
        ca.resolve_shop_account("100001")
        check("缺账号应抛错", False)
    except ca.ShopAccessError as exc:
        check("缺账号原因", "找不到该店铺所属的赛狐账号" in str(exc), str(exc))

    sf.get_account = lambda *a: {"id": "acc1", "label": "账号A", "cookies": {}, "shops": []}
    try:
        ca.resolve_shop_account("100001")
        check("无登录态应抛错", False)
    except ca.ShopAccessError as exc:
        check("无登录态原因", "没有可用登录态" in str(exc), str(exc))

    sf.get_account = lambda *a: {
        "id": "acc1", "label": "账号A", "cookies": {"sf_u": "x"},
        "shops": [{"shop_id": "200002"}],
    }
    try:
        ca.resolve_shop_account("100001")
        check("账号不含该店应抛错", False)
    except ca.ShopAccessError as exc:
        check("账号不含该店原因", "没有店铺 100001" in str(exc) and "访问权限" in str(exc), str(exc))

    sf.get_account = lambda *a: {
        "id": "acc1", "label": "账号A", "cookies": {"sf_u": "x"},
        "shops": [{"shop_id": "100001"}],
    }
    shop, acc = ca.resolve_shop_account("100001")
    check("有权限时返回店铺与账号", shop["shop_id"] == "100001" and acc["id"] == "acc1")
finally:
    db.get_shop = _orig_get_shop
    sf.get_account = _orig_get_account

# ---------------------------------------------------------------- 13. 接口参数
print("\n[13] 赛狐类目接口参数（建议 / 搜索）")
_orig_post_json = sf.post_json
_orig_post_form = sf.post_form
_api_calls = []
try:
    def _fake_post_json(path, body=None, **kwargs):
        _api_calls.append(("json", path, body))
        return {
            "code": 0,
            "data": [{"id": "251692011", "name": "手動ロースター", "path": "/ホーム＆キッチン/手動ロースター"}],
        }

    sf.post_json = _fake_post_json
    cats = sf.fetch_suggested_categories("100001", ["b01", "B01", "B02"])
    check("建议类目走 spTarget/suggestCategoryByAsin",
          _api_calls and _api_calls[0][1] == "spTarget/suggestCategoryByAsin", str(_api_calls[0][1]))
    check("建议类目入参 {shopId, asinList}（去重 + 大写）",
          _api_calls[0][2] == {"shopId": "100001", "asinList": ["B01", "B02"]}, str(_api_calls[0][2]))
    check("建议类目返回列表透传", len(cats) == 1 and cats[0]["id"] == "251692011", str(cats))
    check("空 ASIN 不发请求",
          sf.fetch_suggested_categories("100001", []) == [] and len(_api_calls) == 1)

    def _fake_post_json_dict(path, body=None, **kwargs):
        return {"code": 0, "data": {"rows": [{"id": "9", "name": "x", "path": "/a/x"}]}}

    sf.post_json = _fake_post_json_dict
    cats2 = sf.fetch_suggested_categories("100001", ["B01"])
    check("建议类目兼容 data.rows 结构", len(cats2) == 1 and cats2[0]["id"] == "9", str(cats2))

    def _fake_post_form(url, body=None, **kwargs):
        _api_calls.append(("form", url, body))
        return {
            "code": 0,
            "data": {"pageNo": 1, "pageSize": 20, "totalPage": 12, "totalSize": 118,
                     "rows": [{"id": "888", "name": "ゴルフ練習器具", "path": "/スポーツ/ゴルフ/ゴルフ練習器具"}]},
        }

    sf.post_form = _fake_post_form
    out = sf.search_categories("100001", "ゴルフ", page_no=1, page_size=20)
    form_call = [c for c in _api_calls if c[0] == "form"][-1]
    check("搜索类目走 cpc/targetCategory/searchCategoriesByKeyword（form）",
          form_call[1].endswith("/cpc/targetCategory/searchCategoriesByKeyword"), form_call[1])
    check("搜索类目入参完整",
          form_call[2]["pageNo"] == 1 and form_call[2]["pageSize"] == 20
          and form_call[2]["shopId"] == "100001" and form_call[2]["keyword"] == "ゴルフ"
          and form_call[2]["marketplaceId"] == sf.JP_MARKETPLACE_ID,
          str(form_call[2]))
    check("搜索类目解析 totalSize 与 rows",
          out["total"] == 118 and len(out["rows"]) == 1 and out["rows"][0]["id"] == "888", str(out))
    check("空关键词不发请求",
          sf.search_categories("100001", "  ")["rows"] == []
          and len([c for c in _api_calls if c[0] == "form"]) == 1)
finally:
    sf.post_json = _orig_post_json
    sf.post_form = _orig_post_form

print("\n[14] 批量拉建议类目：工作线程必须继承店铺账号上下文（v2.30.1）")
_orig_resolve = ca.resolve_shop_account
_orig_groups = ca.load_parent_groups
_orig_fetch_sug = sf.fetch_suggested_categories
_ctx_seen = []
try:
    ca.resolve_shop_account = lambda shop_id: (
        {"shop_id": shop_id, "shop_name": "演示店"}, {"id": "acc_x", "cookies": {"a": "1"}, "shops": []}
    )
    _child = {"asin": "B0TEST0001", "msku": "M1", "online_status": "online_amazon", "price": 10}
    ca.load_parent_groups = lambda shop_id: (
        [{"parent_sku": "P1", "children": [_child]}], {"P1": [_child]}
    )

    def _fake_fetch_sug(shop_id, asins, timeout=30):
        _ctx_seen.append(sf._ACCOUNT_CTX.get())
        return [{"id": "251692011", "name": "手動ロースター", "path": "/ホーム＆キッチン/手動ロースター"}]

    sf.fetch_suggested_categories = _fake_fetch_sug
    res_sug = ca.fetch_suggestions("100001", ["P1"])
    row = (res_sug.get("results") or {}).get("P1") or {}
    check("工作线程拿到建议类目（不再返回空）", len(row.get("categories") or []) == 1, str(row))
    check("工作线程内账号上下文 = 店铺所属账号", _ctx_seen and _ctx_seen[0] == "acc_x", str(_ctx_seen))
finally:
    ca.resolve_shop_account = _orig_resolve
    ca.load_parent_groups = _orig_groups
    sf.fetch_suggested_categories = _orig_fetch_sug

print("\n" + "=" * 78)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 78)
sys.exit(0 if FAIL == 0 else 1)
