"""v2.33 广告工具箱（只读）验收：3 个入口 + 重复活动主力保留修正。

运行：venv/Scripts/python.exe tests/test_29_toolbox.py
"""
import os
import sqlite3
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("SELLFOX_HOME", os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import toolbox  # noqa: E402

OK = 0
FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  [PASS] {name} {detail}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


# ---------------------------------------------------------------------------
# 合成库（只建工具箱会查询的 4 张表）
# ---------------------------------------------------------------------------
def make_conn():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE products (id INTEGER PRIMARY KEY, shop_id TEXT, parent_sku TEXT, asin TEXT, msku TEXT,
            sku TEXT, price REAL, raw_title TEXT, clean_zh_name TEXT, online_status TEXT);
        CREATE TABLE ad_search_terms_daily (id INTEGER PRIMARY KEY, report_date TEXT, shop_id TEXT,
            search_term TEXT, match_type TEXT, impressions INTEGER, clicks INTEGER, ad_cost REAL,
            ad_orders INTEGER, ad_sales REAL, msku TEXT, asin TEXT);
        CREATE TABLE ad_search_asin_daily (id INTEGER PRIMARY KEY, report_date TEXT, shop_id TEXT,
            target_asin TEXT, impressions INTEGER, clicks INTEGER, ad_cost REAL, ad_orders INTEGER,
            asin TEXT, msku TEXT);
        CREATE TABLE campaigns (id INTEGER PRIMARY KEY, name TEXT);
        """
    )
    # 本店 p1（主题 桌，毛利异常标记 true 但仍可推）
    conn.execute("INSERT INTO products (shop_id,parent_sku,asin,msku,sku,price,raw_title,clean_zh_name,online_status) "
                 "VALUES ('100001','p1','B0SELF0001','MS1','SK1',3000,'桌子A','桌','active')")
    conn.execute("INSERT INTO products (shop_id,parent_sku,asin,msku,sku,price,raw_title,clean_zh_name,online_status) "
                 "VALUES ('100001','p2','B0SELF0002','MS2','SK2',2000,'椅子B','椅子','active')")
    # 另一店同主题父体 p9
    conn.execute("INSERT INTO products (shop_id,parent_sku,asin,msku,sku,price,raw_title,clean_zh_name,online_status) "
                 "VALUES ('100002','p9','B0OTHER001','MS9','SK9',3200,'桌子C','桌','active')")

    # 本店近 30 天搜索词
    rows = [
        ("2026-12-10", "100001", "好词", "exact", 1000, 20, 500.0, 2, 2000.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "废词", "broad", 800, 12, 400.0, 0, 0.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "ベッセル バケツ", "broad", 100, 3, 50.0, 0, 0.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "小长尾", "broad", 20, 2, 50.0, 0, 0.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "桌 木", "broad", 900, 15, 300.0, 1, 800.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "已覆盖词", "exact", 300, 5, 100.0, 0, 0.0, "MS1", "B0SELF0001"),
        ("2026-12-10", "100001", "单单词", "broad", 200, 8, 500.0, 1, 400.0, "MS1", "B0SELF0001"),
        # 另一店同主题已验证出单词 → 应成为「新增推荐词」
        ("2026-12-10", "100002", "新品語", "exact", 500, 10, 200.0, 2, 1200.0, "MS9", "B0OTHER001"),
    ]
    conn.executemany(
        "INSERT INTO ad_search_terms_daily (report_date,shop_id,search_term,match_type,impressions,clicks,ad_cost,"
        "ad_orders,ad_sales,msku,asin) VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    # 已覆盖活动名
    conn.execute("INSERT INTO campaigns (name) VALUES ('p1-已覆盖词-精准-20261101')")
    # 已投放 ASIN（查重用）
    conn.execute("INSERT INTO ad_search_asin_daily (report_date,shop_id,target_asin,impressions,clicks,ad_cost,"
                 "ad_orders,asin,msku) VALUES ('2026-12-10','100001','B0COVERED1',100,1,20.0,0,'B0SELF0001','MS1')")
    return conn


CONN = make_conn()


def fake_scope(conn, shop_id, cache_dir, refresh, report_loader=None, metrics_loader=None, report_ttl_hours=6.0):
    products = toolbox.aq._load_products(conn)
    lookup, prices = toolbox.wq._load_parent_lookup(conn)
    board_fin = {
        ("100001", "p1"): {"qty": 10, "profit_rate": 0.97, "unit_profit": 2910.0, "estimated": False,
                           "margin_suspect": True, "target_acos": 0.5},
    }
    return {
        "shop_id": shop_id, "shop_ids": ["100001", "100002"],
        "names": {"100001": "测试店一", "100002": "测试店二"},
        "lookup": lookup, "prices": prices, "products": products, "board_fin": board_fin,
        "details_campaigns": {}, "campaigns30": {},
        "rolling": {"100001": {"p1": {"orders": 8, "qty": 10, "sales_ex": 30000.0, "tacos": 0.1,
                                      "cross_sku": False, "profit_ex": 9000.0, "acos": 0.2}},
                    "100002": {"p9": {"orders": 5, "qty": 5, "sales_ex": 16000.0}}},
        "window": {"start": "2026-12-07", "end": "2026-12-20", "days": 14, "note": "窗口测试"},
        "start30": "2026-11-21", "start90": "2026-09-22", "end": "2026-12-20",
        "end_d": toolbox.datetime.date(2026, 12, 20),
    }


toolbox._load_scope = fake_scope


KWINFO = {
    "好词": {"abaReport": {"weeklySearchVolume": 500, "searchFrequencyRank": 1000}, "costPerClick": {"value": 40.0},
             "searchTermZh": "好词中文"},
    "废词": {"abaReport": {"weeklySearchVolume": 800, "searchFrequencyRank": 800}, "costPerClick": {"value": 60.0},
             "searchTermZh": "废词中文"},
    "单单词": {"abaReport": {"weeklySearchVolume": 200, "searchFrequencyRank": 4000}, "costPerClick": {"value": 35.0},
               "searchTermZh": "单单词中文"},
    "ベッセル バケツ": {"abaReport": {"weeklySearchVolume": 300, "searchFrequencyRank": 3000}, "costPerClick": {"value": 50.0},
                        "searchTermZh": "VESSEL 水桶"},
    "新品語": {"abaReport": {"weeklySearchVolume": 300, "searchFrequencyRank": 2000}, "costPerClick": {"value": 40.0},
               "searchTermZh": "新品"},
    "ドッグラン フェンス 屋外": {"abaReport": {"weeklySearchVolume": 343, "searchFrequencyRank": 1230},
                                  "costPerClick": {"value": 55.35}, "searchTermZh": "狗狗跑步场 户外围栏"},
    "低量词": {"abaReport": {"weeklySearchVolume": 50, "searchFrequencyRank": 9000}, "costPerClick": {"value": 30.0}},
    "贵词": {"abaReport": {"weeklySearchVolume": 2000, "searchFrequencyRank": 300}, "costPerClick": {"value": 900.0}},
    "已覆盖词": {"abaReport": {"weeklySearchVolume": 300, "searchFrequencyRank": 1500}, "costPerClick": {"value": 30.0},
                 "searchTermZh": "已覆盖词中文"},
    "机会词": {"abaReport": {"weeklySearchVolume": 300, "searchFrequencyRank": 2000}, "costPerClick": {"value": 40.0},
               "searchTermZh": "机会中文"},
    "トラスコ 椅子": {"abaReport": {"weeklySearchVolume": 500, "searchFrequencyRank": 900}, "costPerClick": {"value": 60.0},
                      "searchTermZh": "TRUSCO 椅子"},
}


class FakeXiyou:
    def __init__(self):
        self.calls = []
        self.credits = 0.0
        self.cache_hits = 0

    def call(self, tool, args):
        self.calls.append((tool, args))
        self.credits += 1.0
        if tool == "get_asin_keywords":
            asin = str(args.get("asin") or "").upper()
            if asin == "B0SELF0002":
                # 竞品反查样例：机会词 / 贵词 / 已覆盖词 / 竞品品牌词
                return {"ok": True, "data": {"list": [
                    {"searchTerm": "机会词", "searchTermZh": "", "ranks": [{"position": "organic"}, {"position": "sp"}],
                     "trafficSummary": {"traffic": {"total": 20, "organic": 5, "advertising": 15}}},
                    {"searchTerm": "贵词", "searchTermZh": "贵词", "ranks": [{"position": "organic"}],
                     "trafficSummary": {"traffic": {"total": 10, "organic": 10, "advertising": 0}}},
                    {"searchTerm": "已覆盖词", "searchTermZh": "已覆盖词", "ranks": [{"position": "organic"}],
                     "trafficSummary": {"traffic": {"total": 3, "organic": 3, "advertising": 0}}},
                    {"searchTerm": "トラスコ 椅子", "searchTermZh": "TRUSCO 椅子", "ranks": [{"position": "sp"}],
                     "trafficSummary": {"traffic": {"total": 6, "organic": 0, "advertising": 6}}},
                ]}}
            return {"ok": True, "data": {"list": [
                {"searchTerm": "ドッグラン フェンス 屋外", "searchTermZh": "狗狗跑步场 户外围栏",
                 "trafficSummary": {"traffic": {"total": 20, "organic": 5, "advertising": 15}}},
                {"searchTerm": "低量词", "searchTermZh": "低量词", "trafficSummary": {"traffic": {"total": 2}}},
                {"searchTerm": "新品語", "searchTermZh": "新品", "trafficSummary": {"traffic": {"total": 8}}},
            ]}}
        if tool == "get_keyword_asin_analysis":
            return {"ok": True, "data": {"list": [
                {"asin": "B0COMP0001", "orders": 5, "asinInfo": {"title": "竞品A", "price": 5000.0, "stars": 3.8, "ratings": 20}},
                {"asin": "B0COMP0002", "orders": 2, "asinInfo": {"title": "竞品B", "price": 4800.0, "stars": 4.5, "ratings": 100}},
                {"asin": "B0COMP0003", "orders": 1, "asinInfo": {"title": "竞品C", "price": 4700.0, "stars": 4.8, "ratings": 500}},
            ]}}
        if tool == "get_asin_info":
            ents = []
            for code in args.get("asins") or []:
                if code == "B0COMP0001":
                    ents.append({"asin": code, "title": "竞品A", "brand": "BRANDA", "price": 5000.0,
                                 "fulfillmentType": "FBM", "stars": 3.8, "ratings": 20})
                elif code == "B0COMP0002":
                    ents.append({"asin": code, "title": "竞品B", "brand": "BRANDB", "price": 4800.0,
                                 "fulfillmentType": "FBM", "stars": 4.5, "ratings": 100})
                elif code == "B0COMP0003":
                    ents.append({"asin": code, "title": "竞品C", "brand": "BRANDC", "price": 4700.0,
                                 "fulfillmentType": "FBA", "stars": 4.8, "ratings": 500})
                elif code == "B0SELF0001":
                    ents.append({"asin": code, "title": "我的桌子", "brand": "Go-pe-ri", "price": 3000.0,
                                 "fulfillmentType": "FBM", "stars": 4.2, "ratings": 12})
                elif code == "B0SELF0002":
                    ents.append({"asin": code, "title": "竞品椅子", "brand": "BRANDX", "price": 2000.0,
                                 "fulfillmentType": "FBM", "stars": 4.5, "ratings": 50})
            return {"ok": True, "data": {"entities": ents}}
        if tool == "get_asin_traffic":
            return {"ok": True, "data": {"entities": [
                {"asin": str(a).upper(), "totalTraffic": 300} for a in (args.get("asins") or [])]}}
        if tool == "get_asin_orders_last_30_days":
            return {"ok": True, "data": {"entities": [
                {"asin": str(a).upper(), "orders": 3} for a in (args.get("asins") or [])]}}
        return {"ok": True, "data": {}}

    def translate(self, keywords):
        self.calls.append(("translate", list(keywords)))
        return {k: "译:" + k for k in keywords}

    def keyword_info(self, keywords, country="JP"):
        self.calls.append(("get_keyword_info", list(keywords)))
        self.credits += 1.0
        out = {}
        for k in keywords:
            info = KWINFO.get(k)
            if info:
                out[k.lower()] = info
        return out

    def stats(self):
        return {"calls": len(self.calls), "cache_hits": self.cache_hits, "credits_spent": self.credits,
                "credits_cached": 0.0, "errors": [], "usage": {"week_used": 10, "week_limit": 10000,
                                                               "month_used": 10, "month_limit": 30000}}

    def quota_remote(self):
        return {"ok": True, "data": {"totalAvailable": 9990, "planName": "free"}}


print("\n[1] 选项接口 list_options")
opt = toolbox.list_options(shop_id="100001", conn=CONN)
check("返回主题与父体列表", opt["ok"] and opt["parents_total"] == 2, str(opt["parents_total"]))
check("主题按父体数聚合", any(t["theme"] == "桌" and t["parents"] == 1 for t in opt["themes"]))
check("父体带均价与出单数", opt["parents"][0]["parent_sku"] == "p1" and opt["parents"][0]["our_price"] == 3000.0
      and opt["parents"][0]["orders"] == 10)
check("毛利异常父体仍返回（标 margin_suspect，不再踢品）", opt["parents"][0]["margin_suspect"] is True)

print("\n[2] 入口 ① 一键优化词库")
cli = FakeXiyou()
w = toolbox.optimize_words(shop_id="100001", theme="桌", client=cli, conn=CONN, enable_xiyou=True)
check("返回 ok 且只读", w["ok"] and w["readonly"] is True)
g = w["groups"]
keep_w = [r["word"] for r in g["keep"]]
del_w = [r["word"] for r in g["delete"]]
brand_w = [r["word"] for r in g["brand"]]
add_w = [r["word"] for r in g["add"]]
check("保留好词 = 好词 / 桌 木", "好词" in keep_w and "桌 木" in keep_w, str(keep_w))
check("建议删除废词 = 废词（0 单花 ¥400）+ 单单词（1 单 ACOS 125%）",
      "废词" in del_w and "单单词" in del_w and "小长尾" not in del_w, str(del_w))
check("竞品品牌词标红 = ベッセル バケツ（VESSEL）",
      "ベッセル バケツ" in brand_w and g["brand"][0]["brand_term"] == "VESSEL")
check("新增推荐词来自其他店同主题已验证出单词", "新品語" in add_w, str(add_w))
check("新增推荐词带中文 / 周搜索量 / FBM 折算 CPC（西柚投前体检）",
      any(r["word"] == "新品語" and r["zh"] == "新品" and r["weekly_search_volume"] == 300
          and r["suggested_bid"] == 40.0 and r["fbm_cpc_text"] == "¥20.0~¥24.0" for r in g["add"]),
      str(g["add"][:1]))
check("1 单词补周搜索量与建议出价（定生死）",
      any(r["word"] == "单单词" and r["zh"] == "单单词中文" and r["weekly_search_volume"] == 200
          and r["suggested_bid"] == 35.0 for r in g["delete"]),
      str([r for r in g["delete"] if r["word"] == "单单词"][:1]))
check("已出单好词 / 0 单废词 / 品牌词不调西柚（省额度）",
      all(r["weekly_search_volume"] is None for r in g["keep"])
      and all(r["weekly_search_volume"] is None for r in g["delete"] if r["word"] == "废词")
      and all(r["weekly_search_volume"] is None for r in g["brand"]))
check("不调西柚翻译、只对新增词 + 1 单词调 keyword_info（不调 ASIN 分析）",
      all(c[0] == "get_keyword_info" for c in cli.calls) and len(cli.calls) == 1
      and set(cli.calls[0][1]) == {"新品語", "单单词"}, str(cli.calls))
check("返回西柚用量块", w["xiyou"]["enabled"] is True and w["xiyou"]["calls"] > 0)
w_bad = toolbox.optimize_words(client=cli, conn=CONN)
check("未选店铺/主题时报错", w_bad["ok"] is False and "店铺或主题" in w_bad["error"])

print("\n[3] 入口 ② 给产品找 FBM 词 & 开广告")
cli2 = FakeXiyou()
f = toolbox.fbm_words(shop_id="100001", parent_skus=["p1"], margin=0.35, client=cli2, conn=CONN, enable_xiyou=True)
check("返回 ok 且只读", f["ok"] and f["readonly"] is True)
check("按填的毛利率算目标 ACOS（0.35×0.65=22.75%）", abs(f["target_acos"] - 0.2275) < 1e-4, str(f["target_acos"]))
p1 = f["parents"][0]
check("毛利异常父体不再被踢掉，照常出词", p1["parent_sku"] == "p1" and p1["assumed_margin"] == 0.35)
check("可承受 CPC = 目标 ACOS×均价×8%", abs(p1["affordable_cpc"] - round(0.2275 * 3000 * 0.08, 2)) < 0.02,
      str(p1["affordable_cpc"]))
kw = [x["keyword"] for x in p1["words"]]
check("推荐词命中 ドッグラン フェンス 屋外（西柚反查 + 周搜索量 343）",
      "ドッグラン フェンス 屋外" in kw and any(x["weekly_search_volume"] == 343 for x in p1["words"]), str(kw))
check("低搜索量词被过滤", "低量词" not in kw)
check("每个词带中文 / 建议出价 / 推荐理由",
      all(x.get("zh") and x.get("suggested_bid") is not None and x.get("reason") for x in p1["words"]))
check("推荐词数不超过 max_words=5", len(p1["words"]) <= 5)
asins = p1["asins_found"]
check("1 个合格竞品 ASIN 也列出来（不必凑满 3 个）", len(asins) >= 1 and asins[0]["asin"] == "B0COMP0001", str([a["asin"] for a in asins]))
check("ASIN 带配送 / 售价 / 价差 / 流量 / 单量",
      asins[0]["is_fbm"] is True and asins[0]["price"] == 5000.0 and asins[0]["traffic_7d"] == 300
      and asins[0]["orders_30d"] == 3 and abs(asins[0]["price_diff"] - 0.6667) < 0.01)
check("Prime 强势链接 / 无流量链接被过滤", all(a["asin"] != "B0COMP0003" for a in asins))
check("已投放 ASIN 被查重", all(a["asin"] != "B0COVERED1" for a in asins))
f_bad = toolbox.fbm_words(shop_id="100001", parent_skus=[], margin=0.35, client=cli2, conn=CONN)
check("未勾选父 SKU 报错", f_bad["ok"] is False and "父 SKU" in f_bad["error"])
f_bad2 = toolbox.fbm_words(shop_id="100001", parent_skus=["p1"], margin=0.95, client=cli2, conn=CONN)
check("毛利率越界报错", f_bad2["ok"] is False and "毛利率" in f_bad2["error"])

print("\n[4] 入口 ③ 反查竞品")
cli3 = FakeXiyou()
c = toolbox.competitor_lookup(query="B0SELF0002", shop_id="100001", margin=0.35, client=cli3, conn=CONN, enable_xiyou=True)
check("返回 ok 且只读", c["ok"] and c["readonly"] is True)
check("识别 ASIN 查询", c["query_type"] == "asin" and c["target"]["asin"] == "B0SELF0002")
check("竞品价格 / 配送 / 流量 / 30 天单量", c["target"]["fulfillment"] == "FBM" and c["target"]["price"] == 2000.0
      and c["target"]["traffic_7d"] == 300 and c["target"]["orders_30d"] == 3)
status = {t["word"]: t["status"] for t in c["terms"]}
check("未覆盖且 FBM 投得起 → opportunity",
      status.get("机会词") == "opportunity", str(status))
check("本地已投/活动名已含 → covered", status.get("已覆盖词") == "covered")
check("出价太高（FBM CPC > 可承受）→ too_expensive", status.get("贵词") == "too_expensive")
check("竞品品牌词单独标出", status.get("トラスコ 椅子") == "brand")
opp = c["opportunities"]
check("机会词带中文 / 周搜索量 / 建议出价 / FBM CPC / 理由",
      len(opp) == 1 and opp[0]["word"] == "机会词" and opp[0]["zh"] == "机会中文"
      and opp[0]["weekly_search_volume"] == 300 and opp[0]["fbm_cpc_text"] == "¥20.0~¥24.0"
      and "周搜索量 300" in opp[0]["reason"], str(opp[:1]))
check("返回可承受 CPC 口径说明", c["affordable_cpc"] > 0 and "目标 ACOS" in c["affordable_note"])
c_bad = toolbox.competitor_lookup(query="", shop_id="100001", client=cli3, conn=CONN)
check("空输入报错", c_bad["ok"] is False and "ASIN" in c_bad["error"])
c_kw = toolbox.competitor_lookup(query="桌 木", shop_id="100001", margin=0.35, client=cli3, conn=CONN, enable_xiyou=True)
check("核心词查询走 ASIN 分析并取首个竞品", c_kw["ok"] and c_kw["query_type"] == "keyword"
      and c_kw["target"]["asin"] == "B0COMP0001" and len(c_kw["competitor_candidates"]) == 3)

print("\n[5] 只读红线")
src = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "core", "toolbox.py"),
           encoding="utf-8").read()
for bad in ("create_manual", "pause_campaign", "update_listing", "create_auto", "delete_campaign"):
    check(f"工具箱代码不含写操作调用：{bad}", bad not in src)
check("工具箱模块声明只读红线", "只读，不创建/暂停任何广告" in src)
check("工具箱只读标记统一为 True", w["readonly"] and f["readonly"] and c["readonly"])

print("\n[6] 极简页面结构（已做进工作台 static/index.html，不再单独做 html）")
base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
html = open(os.path.join(base, "static", "index.html"), encoding="utf-8").read()
check("不再有独立工具箱 html 文件", not os.path.exists(os.path.join(base, "static", "toolbox.html")))
check("导航用「广告工具箱」替代原「每周预筛」",
      "广告工具箱" in html and "每周预筛\n        </button>" not in html)
check("只有 3 个干净入口 tab",
      ':data-tb-tab="t.key"' in html
      and all(t in html for t in ("① 一键优化词库", "② 给产品找 FBM 词 & 开广告", "③ 反查竞品"))
      and "tbTabs = [" in html and html.count("key: 'words'") == 1
      and html.count("key: 'fbm'") == 1 and html.count("key: 'comp'") == 1)
check("右上角有「高级 / 审计」抽屉入口", 'id="tb-open-audit"' in html and "高级 / 审计" in html)
check("漏斗/口径/账单/重复活动/毛利异常收进抽屉折叠区",
      all(t in html for t in ("① 本轮漏斗统计", "② 口径说明", "③ TACOS 观察", "④ MCP 账单",
                              "⑤ 重复活动排查", "⑥ 毛利异常父体", "⑦ 当前页面技术参数")))
check("前端只调 3 个工具箱接口 + options",
      all(x in html for x in ("/api/toolbox/options", "/api/toolbox/word-optimize",
                              "/api/toolbox/fbm-words", "/api/toolbox/competitor")))
check("底部固定勾选条与「勾选生成广告计划」出口", 'id="tb-gen-plan"' in html and "勾选生成广告计划" in html)
tb_js = html[html.index("// ---- 广告工具箱（只读，v2.33"):html.index("const switchTab = async (tab) => {")]
check("不直连西柚接口、不含线上广告写操作",
      "api.xiyou" not in html.lower() and "xiyou.com" not in html.lower()
      and all(x not in tb_js for x in ("/api/ad-copy", "/api/ads/", "/api/auto/", "/api/manual/", "/api/category", "/api/rename")))
check("抽屉写明西柚只干 4 件事的边界", "西柚只干 4 件事" in html and "日本站不调用" in html)

print("\n" + "=" * 70)
print(f"结果：PASS {OK}  FAIL {FAIL}")
print("=" * 70)
sys.exit(1 if FAIL else 0)
